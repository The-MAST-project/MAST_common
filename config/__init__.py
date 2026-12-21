import contextlib
import json
import os
import socket
import threading
import warnings
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, ClassVar

import pymongo
import pymongo.database
from cachetools import TTLCache, cached
from pydantic import BaseModel, ValidationError
from pymongo import MongoClient

from common.deep import ABSENT, deep_dict_changes, deep_dict_get, deep_dict_update
from common.introspection import function_name
from common.mast_logging import get_logger

from . import _cache
from ._memo import by_generation, make_memo
from ._snapshot import ConfigSnapshot
from ._source import ConfigSource, MongoConfigSource
from ._unit_write import apply_changes, plan_unit_write, validate_unit_document
from ._watcher import ConfigWatcher
from .local import ConfigError, LocalConfig, load_local_config
from .safety import SafetyConfig
from .site import Site, SunLimits
from .unit import UnitConfig
from .vault import VaultConfig, load_vault

# The collections that make up the MAST configuration database. This is the DB
# schema/layout (not a per-deployment setting), so it stays a module constant.
DEFAULT_COLLECTIONS = ("services", "sites", "specs", "units", "safety")

#: What a boot cache must hold to be usable. `safety` is left out on purpose: it was added after
#: the others, so every cache written before it lacks it, and rejecting those would stop a machine
#: that boots while MongoDB is down. A missing `safety` is the same as an empty one (`get_safety`).
REQUIRED_COLLECTIONS = ("services", "sites", "specs", "units")

#: Fail fast rather than at pymongo's 30 s default. A unit whose controller is down
#: would otherwise block half a minute at startup discovering that, and every later
#: retry would cost the same again.
SERVER_SELECTION_TIMEOUT_MS = 5_000
CONNECT_TIMEOUT_MS = 5_000

#: A power switch's address does not change hourly, and `get_unit` resolves one. This
#: is the only remaining time-keyed cache in the module, and it caches DNS, not
#: configuration -- the distinction that makes a TTL the right tool here and the wrong
#: one for the configuration itself (see `_memo.py`).
DNS_CACHE_TTL_SECONDS = 3600

logger = get_logger(__name__)


#: Set to disable the watcher for a process that has no business holding a cursor --
#: a `manage.py` one-shot, a CLI, a test run.
NO_WATCH_ENV = "MAST_CONFIG_NO_WATCH"


class ServiceConfig(BaseModel):
    name: str
    listen_on: str = "0.0.0.0"
    port: int = 8000


class ConfigHealth(BaseModel):
    """What a service's status endpoint should say about its configuration.

    An operator needs to know they are looking at a stale view *before* they trust what
    it says. A unit running on a three-week-old boot cache looks entirely normal
    otherwise.
    """

    degraded: bool
    reason: str | None = None
    source: str = "mongodb"
    generation: int = 0
    watching: bool = False
    last_loaded: datetime | None = None
    age_seconds: float | None = None


@dataclass(frozen=True)
class ConfigChange:
    """What changed, handed to every `on_change` callback."""

    generation: int
    #: Only the collections whose documents actually differ, so a callback registered for
    #: `units` is not woken by an edit to `users`.
    collections: frozenset[str]
    degraded: bool
    reason: str | None = None


ChangeCallback = Callable[[ConfigChange], None]

#: Snapshot fields that a successful read asserts, whether or not documents moved: this
#: configuration is current and came from MongoDB.
_HEALTHY = {"degraded": False, "degraded_reason": None, "source": "mongodb"}


@dataclass
class _Subscription:
    callback: ChangeCallback
    collections: frozenset[str] | None
    name: str
    failures: int = 0


@cached(TTLCache(maxsize=64, ttl=DNS_CACHE_TTL_SECONDS), lock=threading.Lock())
def _resolve_host(hostname: str) -> str | None:
    """The IP for `hostname`, or None if it does not resolve. Never raises."""
    try:
        return socket.gethostbyname(hostname)
    except socket.gaierror:
        logger.warning(f"could not resolve {hostname=}")
        return None


def clear_mongo_ttl_cache() -> None:
    """Deprecated no-op, kept only so an out-of-tree caller does not break.

    It used to clear a `TTLCache` wrapping a loader that nothing called after startup,
    so clearing it never caused a re-read -- which is why `set_unit` calling this did
    not make a process see its own write. The caches it managed are gone; accessor
    results are now keyed on the configuration's generation instead (`_memo.py`).
    """
    warnings.warn(
        "clear_mongo_ttl_cache() is a no-op and will be removed; configuration caching "
        "is keyed on the config generation, not on time.",
        DeprecationWarning,
        stacklevel=2,
    )


def _make_client(mongo_uri: str, machine_role: str) -> MongoClient:
    """The one MongoClient this process uses for configuration.

    `directConnection=True` is load-bearing, not a tuning knob. The config DB is a
    single-member replica set (`rs0`), and that member advertises itself under the bare
    hostname `mast-ns-control:27017`, which does not resolve off the controller's own
    subnet -- the exact failure DECISIONS [2026-07-09] fixed by composing the FQDN. With
    replica-set discovery enabled the driver would replace our FQDN seed with that
    advertised bare name and every unit would lose the database. A direct connection has
    no discovery step to go wrong, and change streams work over it (verified against
    `rs0`: topology Single, is_primary True, resume token returned).

    Deliberately NOT `socketTimeoutMS`: a change stream's awaitData cursor blocks by
    design, and a socket timeout would tear it down on every quiet interval. That wait is
    bounded by `watch(max_await_time_ms=...)` instead.
    """
    return MongoClient(
        mongo_uri,
        serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS,
        connectTimeoutMS=CONNECT_TIMEOUT_MS,
        directConnection=True,
        # Which of the fleet's ~forty processes opened a given cursor is otherwise
        # unanswerable from `db.currentOp()`.
        appname=f"mast-{machine_role}-{socket.gethostname().split('.')[0]}",
    )


class ConfigOrigin:
    _instance = None
    _initialized = False
    _client_lock: ClassVar[threading.Lock] = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(
        self,
        mongo_uri: str | None = None,
        database_name: str | None = None,
        collections: tuple[str, ...] | None = None,
        machine_role: str = "unknown",
    ):
        if self._initialized:
            return

        self.mongo_uri = mongo_uri
        self.database_name = database_name
        self.collections = collections
        self.machine_role = machine_role
        self.query_filter: dict[str, Any] | None = None
        self.client: MongoClient | None = None
        self.db: pymongo.database.Database | None = None

        self._initialized = True

    def database(self) -> pymongo.database.Database:
        """The configuration database, connecting on first use.

        One client for the life of the process, shared by reads, `set_unit`'s write and
        (from phase 1) the change stream. The previous code built a fresh `MongoClient`
        on every cache miss and never closed the old one, so each miss leaked a
        connection pool and its monitor threads.
        """
        if self.db is not None:
            return self.db

        with ConfigOrigin._client_lock:
            if self.db is None:  # re-check: another thread may have connected
                if not (self.mongo_uri and self.database_name):
                    raise ConfigError("missing mongo_uri or database name; cannot reach the configuration database.")
                self.client = _make_client(self.mongo_uri, self.machine_role)
                self.db = self.client[self.database_name]
        return self.db

    def close(self) -> None:
        """Drop the connection. Safe to call more than once."""
        with ConfigOrigin._client_lock:
            if self.client is not None:
                self.client.close()
            self.client = None
            self.db = None


class Config:
    _instance = None
    _initialized: bool = False
    #: Lazily loaded on first access to `vault`; never populated in __init__,
    #: so constructing a Config does not reach for the share.
    _vault: "VaultConfig | None" = None

    #: The published configuration. Replaced wholesale, never mutated in place, so a
    #: reader needs no lock to obtain a self-consistent view (see `_snapshot.py`).
    _snapshot: ClassVar[ConfigSnapshot | None] = None
    #: Serialises publishers only. Readers never take it.
    _publish_lock: ClassVar[threading.Lock] = threading.Lock()

    _memo: ClassVar[Any]
    _memo_lock: ClassVar[threading.Lock]
    _memo, _memo_lock = make_memo()

    #: Change subscribers, and the thread that calls them.
    _subscriptions: ClassVar[list[_Subscription]] = []
    _notify_lock: ClassVar[threading.Lock] = threading.Lock()
    _notify_event: ClassVar[threading.Event] = threading.Event()
    _notify_thread: ClassVar[threading.Thread | None] = None
    #: One pending change, not a queue -- see `_enqueue_change`.
    _pending: ClassVar["ConfigChange | None"] = None
    _notify_stop: ClassVar[threading.Event] = threading.Event()

    _watcher: ClassVar[ConfigWatcher | None] = None
    _watcher_lock: ClassVar[threading.Lock] = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        """
        Loads the MAST configuration database from MongoDB.

        The bootstrap parameters (which site this machine is, and how to reach the
        MongoDB server) come from the local TOML configuration file (see
        `common.config.local`), which is the single source of truth. After loading,
        `_validate_local_identity()` cross-checks the local config against the DB
        'sites' document so the two cannot drift silently.
        """
        if self._initialized:
            return

        self.local: LocalConfig = load_local_config()

        self.origin = ConfigOrigin(
            mongo_uri=self.local.mongo_uri,
            database_name=self.local.database,
            collections=DEFAULT_COLLECTIONS,
            machine_role=self.local.machine_role,
        )
        self.source: ConfigSource = MongoConfigSource(self.origin.database, self.local.mongo_uri, self.local.database)

        if Config._snapshot is None:  # a test may have installed one already
            Config._snapshot = self._initial_snapshot()
        self._validate_local_identity()

        self._initialized = True

    def _initial_snapshot(self) -> ConfigSnapshot:
        """The configuration to start with: MongoDB, else the boot cache, else fail.

        The softening of "a configuration failure at startup is fatal" is deliberate and
        narrow: it is fatal only when *both* sources fail. A unit that can boot on last
        night's configuration and park its mount beats one that will not start at all --
        and the previous behaviour was not a clean refusal either, it was a service nssm
        restarted for ever with nothing listening (MAST_common#82).

        Degraded is loud, not quiet: one ERROR naming the MongoDB failure and the age of
        the cache, and `ConfigHealth` reports it for as long as it lasts.
        """
        try:
            return ConfigSnapshot.initial(self.source.read_all(DEFAULT_COLLECTIONS), loaded_at=datetime.now(UTC))
        except ConfigError as mongo_error:
            cached = _cache.load(
                self.local.config_cache_dir,
                mongo_uri=self.local.mongo_uri,
                database=self.local.database,
                required=REQUIRED_COLLECTIONS,
            )
            if cached is None:
                raise

            collections, written_at = cached
            age = datetime.now(UTC) - written_at
            reason = f"{mongo_error} -- running on a boot cache written {written_at.isoformat()} ({age} old)"
            logger.error(f"config: DEGRADED. {reason}")
            return ConfigSnapshot.initial(
                collections,
                loaded_at=written_at,
                degraded=True,
                degraded_reason=reason,
                source="local-cache",
            )

    # ------------ the published store ------------

    @property
    def snapshot(self) -> ConfigSnapshot:
        """The configuration currently in force."""
        snapshot = Config._snapshot
        if snapshot is None:
            raise ConfigError("the configuration has not been loaded yet.")
        return snapshot

    @property
    def generation(self) -> int:
        """Bumps whenever any collection changes. Per-process; not an identity."""
        return self.snapshot.generation

    @property
    def degraded(self) -> bool:
        """True while the configuration could not be refreshed from MongoDB."""
        return self.snapshot.degraded

    @property
    def degraded_reason(self) -> str | None:
        return self.snapshot.degraded_reason

    @property
    def health(self) -> ConfigHealth:
        snapshot = self.snapshot
        loaded = min(snapshot.loaded_at.values()) if snapshot.loaded_at else None
        return ConfigHealth(
            degraded=snapshot.degraded,
            reason=snapshot.degraded_reason,
            source=snapshot.source,
            generation=snapshot.generation,
            watching=Config._watcher is not None and Config._watcher.running,
            last_loaded=loaded,
            age_seconds=(datetime.now(UTC) - loaded).total_seconds() if loaded else None,
        )

    def _publish(self, collections: dict[str, list[dict[str, Any]]], **snapshot_fields) -> frozenset[str]:
        """Install re-read documents and return the collections that actually differ.

        The change test is a plain `!=` over the documents. No fingerprint: the obvious
        one -- `(count, max _id)`, which the fleet's own config-DB monitor uses -- cannot
        see an in-place edit to an existing document, which is the dominant case here.
        Both lists are already in hand, the whole database is ~18 KB, and `!=` is exact.

        That exactness depends on nothing ever editing the store, which is why `_section`
        hands out copies. A store that edited itself would differ from every fresh read
        for ever and republish on every poll.
        """
        with Config._publish_lock:
            old = self.snapshot
            changed = {name: docs for name, docs in collections.items() if docs != old.collections.get(name)}
            now = datetime.now(UTC)

            if not changed and not snapshot_fields:
                # Still record that we looked, so `health.age_seconds` reflects the read
                # rather than the last change.
                Config._snapshot = replace(old, loaded_at={**old.loaded_at, **dict.fromkeys(collections, now)})
                return frozenset()

            Config._snapshot = replace(
                old,
                collections={**old.collections, **changed},
                generations={**old.generations, **{n: old.generations.get(n, 0) + 1 for n in changed}},
                generation=old.generation + (1 if changed else 0),
                loaded_at={**old.loaded_at, **dict.fromkeys(collections, now)},
                **snapshot_fields,
            )

        return frozenset(changed)

    def _reload_all(self) -> None:
        """Re-read every collection and publish whatever moved."""
        was_degraded = self.snapshot.degraded
        changed = self._publish(self.source.read_all(DEFAULT_COLLECTIONS), **_HEALTHY)
        self._after_reload(changed, recovered=was_degraded)

    def _reload(self, names: Iterable[str]) -> None:
        """Re-read the named collections and publish whatever moved."""
        names = [n for n in names if n in DEFAULT_COLLECTIONS]
        if not names:
            return
        was_degraded = self.snapshot.degraded
        changed = self._publish({name: self.source.read_collection(name) for name in names}, **_HEALTHY)
        self._after_reload(changed, recovered=was_degraded)

    def _set_degraded(self, reason: str) -> None:
        """Flag the published configuration as stale. The documents stay usable."""
        if self.snapshot.degraded and self.snapshot.degraded_reason == reason:
            return
        with Config._publish_lock:
            Config._snapshot = replace(self.snapshot, degraded=True, degraded_reason=reason)
        self._enqueue_change(
            ConfigChange(generation=self.snapshot.generation, collections=frozenset(), degraded=True, reason=reason)
        )

    def _after_reload(self, changed: frozenset[str], *, recovered: bool = False) -> None:
        if not changed and not recovered:
            return

        snapshot = self.snapshot
        if changed:
            logger.info(f"config: generation {snapshot.generation}, changed: {', '.join(sorted(changed))}")
            self._write_cache(snapshot)
        if recovered:
            # Worth its own event even with nothing changed: a consumer that reported
            # itself degraded needs to know it no longer is.
            logger.info(f"config: recovered; {', '.join(sorted(changed)) if changed else 'nothing'} changed while degraded")

        self._enqueue_change(
            ConfigChange(
                generation=snapshot.generation,
                collections=changed,
                degraded=False,
                reason="recovered" if recovered else None,
            )
        )

    # ------------ change notification ------------

    def on_change(
        self,
        callback: ChangeCallback,
        *,
        collections: Iterable[str] | None = None,
        name: str | None = None,
    ) -> Callable[[], None]:
        """Call `callback` after the configuration changes. Returns an unsubscribe.

        `collections` filters: a callback registered for `("units",)` is not woken by an
        edit to `users`. `None` means every change, degraded/recovered transitions
        included.

        Callbacks run on a dedicated `config-notify` thread -- never the caller's, and
        never the watcher's. One that re-applies a setting to a focuser can block for
        seconds, and blocking the watcher would stall the change stream and the safety
        poll queued behind it.

        **Most consumers do not need this.** If a component only *reads* configuration, a
        property that calls the relevant `get_*()` is simpler and always current;
        `on_change` is for state a property cannot reach -- another process (PHD2's limit
        frame is an RPC), a device register, a broadcast to attached browsers. And since
        an operation uses the configuration it started with, no component needs a callback
        merely to stay up to date mid-operation.
        """
        subscription = _Subscription(
            callback=callback,
            collections=frozenset(collections) if collections is not None else None,
            name=name or getattr(callback, "__qualname__", repr(callback)),
        )
        with Config._notify_lock:
            Config._subscriptions.append(subscription)
        self._ensure_notify_thread()

        def unsubscribe() -> None:
            with Config._notify_lock:
                if subscription in Config._subscriptions:
                    Config._subscriptions.remove(subscription)

        return unsubscribe

    def _enqueue_change(self, change: ConfigChange) -> None:
        """Hand a change to the notify thread, merging with any still pending.

        One pending slot, not a queue. If generations 7, 8 and 9 land while a slow
        callback is running, the callback is next invoked once, at generation 9, with the
        union of the three collection sets. Coalescing by construction: no unbounded
        queue to grow, no backpressure to think about, and no possibility of a callback
        storm -- the failure mode `Notifier` guards against with a bounded deque, this one
        avoids by merging.
        """
        with Config._notify_lock:
            pending = Config._pending
            Config._pending = (
                change if pending is None else replace(change, collections=pending.collections | change.collections)
            )
        Config._notify_event.set()
        self._ensure_notify_thread()

    def _ensure_notify_thread(self) -> None:
        with Config._watcher_lock:
            if Config._notify_thread is not None and Config._notify_thread.is_alive():
                return
            Config._notify_stop.clear()
            Config._notify_thread = threading.Thread(target=self._notify_loop, name="config-notify", daemon=True)
            Config._notify_thread.start()

    def _notify_loop(self) -> None:
        while not Config._notify_stop.is_set():
            if not Config._notify_event.wait(timeout=1.0):
                continue
            with Config._notify_lock:
                Config._notify_event.clear()
                change = Config._pending
                Config._pending = None
                subscriptions = list(Config._subscriptions)
            if change is None:
                continue
            self._deliver(change, subscriptions)

    @staticmethod
    def _deliver(change: ConfigChange, subscriptions: list[_Subscription]) -> None:
        for subscription in subscriptions:
            if (
                subscription.collections is not None
                and change.collections
                and not (subscription.collections & change.collections)
            ):
                continue
            try:
                subscription.callback(change)
            except Exception:  # noqa: BLE001 -- one bad callback must not silence the rest
                subscription.failures += 1
                # Rate-limited rather than silenced, and never auto-unregistered:
                # quietly disabling an operator-visible behaviour after N failures is a
                # worse outcome than a noisy log.
                if subscription.failures == 1 or subscription.failures % 100 == 0:
                    logger.exception(
                        f"config: on_change callback '{subscription.name}' failed "
                        f"(generation {change.generation}, failure {subscription.failures})"
                    )

    # ------------ watching ------------

    def start_watching(self) -> None:
        """Begin tracking the configuration database. Idempotent, and never fatal.

        Deliberately not called from `__init__`. A thread holding an open change-stream
        cursor needs an owner with a lifetime, and `Config()` is constructed by things
        that have none -- a `manage.py` one-shot, a `--help`, a test. Each long-running
        service calls this once from its startup path instead.
        """
        if os.getenv(NO_WATCH_ENV):
            logger.info(f"config: not watching ({NO_WATCH_ENV} is set)")
            return

        with Config._watcher_lock:
            if Config._watcher is not None and Config._watcher.running:
                return
            Config._watcher = ConfigWatcher(
                self.source,
                DEFAULT_COLLECTIONS,
                reload_all=self._reload_all,
                reload=self._reload,
                on_degraded=self._set_degraded,
                on_healthy=lambda: None,
            )
            Config._watcher.start()
        logger.info("config: watching the configuration database for changes")

    def stop_watching(self) -> None:
        """Stop the watcher and the notify thread. Safe to call when not watching."""
        with Config._watcher_lock:
            watcher, Config._watcher = Config._watcher, None
        if watcher is not None:
            watcher.stop()

        Config._notify_stop.set()
        Config._notify_event.set()
        thread, Config._notify_thread = Config._notify_thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def _write_cache(self, snapshot: ConfigSnapshot) -> None:
        """Refresh the on-disk boot cache. Best-effort; never raises."""
        if snapshot.source != "mongodb":
            return  # never write a cache-derived snapshot back over the cache
        _cache.write(
            self.local.config_cache_dir,
            snapshot.collections,
            mongo_uri=self.local.mongo_uri,
            database=self.local.database,
            generation=snapshot.generation,
            written_by=socket.gethostname().split(".")[0],
        )

    @classmethod
    def _reset_for_tests(cls, collections: dict[str, list[dict[str, Any]]] | None = None) -> None:
        """Drop the singleton and optionally install a configuration directly.

        Test-only; there is no production caller. It also addresses a standing problem
        with this class: `Config` is a process-wide singleton guarded by `_initialized`,
        so without a reset the first test to build one leaks it into every test that
        follows for the rest of the session.
        """
        if cls._watcher is not None or cls._notify_thread is not None:
            # Stop threads before dropping the state they touch, or a watcher from the
            # previous test keeps publishing into the next one's snapshot.
            with contextlib.suppress(Exception):
                object.__new__(cls).stop_watching()

        cls._instance = None
        cls._initialized = False
        cls._vault = None
        cls._snapshot = None if collections is None else ConfigSnapshot.initial(collections, datetime.now(UTC))
        cls._memo, cls._memo_lock = make_memo()
        cls._subscriptions = []
        cls._pending = None
        cls._notify_event.clear()
        cls._notify_stop.clear()
        cls._watcher = None
        cls._notify_thread = None
        ConfigOrigin._instance = None
        ConfigOrigin._initialized = False

    # ------------ MongoDB backend ------------

    def _section(self, name: str, snapshot: ConfigSnapshot | None = None) -> list[dict[str, Any]]:
        """A private copy of one collection's documents.

        A copy, not the stored list. The store is compared against a fresh read to decide
        whether anything actually changed, so a caller that edits what it was handed makes
        the store permanently differ from the database and every refresh would republish
        for ever. `get_specs` used to do exactly that -- see its comment. Handing out a
        copy makes that class of bug impossible rather than merely fixed.

        `ConfigError` rather than the previous bare `assert`: asserts vanish under `-O`,
        and an `AssertionError` naming nothing is not a diagnosis.
        """
        snapshot = snapshot or self.snapshot
        docs = snapshot.collections.get(name)
        if docs is None:
            raise ConfigError(f"the configuration has no '{name}' collection (loaded: {sorted(snapshot.collections)}).")
        return deepcopy(docs)

    def fetch_config_section(self, section: str) -> list[dict[str, Any]]:
        """Deprecated alias for the private `_section`.

        It used to return the stored list itself, so callers could (and did) edit the
        shared configuration. Kept briefly because this package is consumed unpinned;
        no in-tree caller remains.
        """
        warnings.warn(
            "fetch_config_section() is private to Config and will be removed; use the get_*() accessors instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._section(section)

    def _validate_local_identity(self) -> None:
        """Cross-check the local TOML config against the DB 'sites' document.

        `project`, `controller_host` and the geographic location are intentionally
        duplicated in both the config file and the MongoDB 'sites' collection. They
        MUST agree; if they don't, raise `ConfigError` with the exact diff so the
        drift fails the application loudly at startup instead of going unnoticed.
        """
        db_site = next((s for s in self.get_sites() if s.name == self.local.site), None)
        if db_site is None:
            raise ConfigError(
                f"site '{self.local.site}' (from the config file) is not present in "
                f"the 'sites' collection of database '{self.local.database}' on "
                f"{self.local.mongo_uri}."
            )

        mismatches: list[str] = []
        for field in ("project", "controller_host"):
            local_value = getattr(self.local, field)
            db_value = getattr(db_site, field)
            if local_value != db_value:
                mismatches.append(f"  - {field}: config file = {local_value!r}, DB site = {db_value!r}")
        for attr in ("latitude", "longitude", "elevation"):
            local_value = getattr(self.local.location, attr)
            db_value = getattr(db_site.location, attr)
            if local_value != db_value:
                mismatches.append(f"  - location.{attr}: config file = {local_value!r}, DB site = {db_value!r}")
        if mismatches:
            raise ConfigError(
                f"local configuration for site '{self.local.site}' disagrees with the "
                "DB 'sites' document (these must match):\n" + "\n".join(mismatches)
            )

    # ------------ accessors ------------

    def _verify_unit_site_membership(self, site_name: str, unit_name: str, snapshot: ConfigSnapshot | None = None) -> bool:
        unit_name = unit_name.lower()
        sites = self.get_sites(_snapshot=snapshot)
        site = [s for s in sites if s.name == site_name]
        if not site:
            logger.error(f"{function_name()}: no site named '{site_name}'")
            return False
        if unit_name not in site[0].unit_ids:
            logger.error(f"{function_name()}: site '{site_name}' has no unit named '{unit_name}'")
            return False
        return True

    def site_name_from_unit_name(self, unit_name: str, snapshot: ConfigSnapshot | None = None) -> str | None:
        unit_name = unit_name.lower()
        for site in self.get_sites(_snapshot=snapshot):
            if unit_name in site.unit_ids:
                return site.name
        return None

    @by_generation("units", "sites")
    def get_unit(
        self,
        site_name: str | None = None,
        unit_name: str | None = None,
        *,
        _snapshot: ConfigSnapshot | None = None,
    ) -> UnitConfig | None:
        """
        Gets a unit's configuration.  By default, this is the ['config']['units']['common']
         entry. If a unit-specific entry exists it overrides the 'common' entry.

        Note: The current database layout has all the units in a single 'units' collection.
         In the future we may want to separate them by site.  For sanity we lookup the unit name
            within the specified site.
        """

        local_unit = unit_name is None
        if unit_name is None:
            unit_name = socket.gethostname().split(".")[0]
        unit_name = unit_name.lower()

        if site_name is None:
            # For the local machine the site is the config-file site (source of
            # truth); for an explicitly-named unit, look it up by DB membership.
            site_name = self.local.site if local_unit else self.site_name_from_unit_name(unit_name, _snapshot)
            if site_name is None:
                logger.error(f"{function_name()}: cannot determine site for unit '{unit_name}'")
                return None

        if not self._verify_unit_site_membership(site_name, unit_name or "", _snapshot):
            return None

        units = self._section("units", _snapshot)
        if unit_name not in [unit["name"] for unit in units]:
            return None

        common_config = next((unit for unit in units if unit.get("name") == "common"), None)
        if common_config is None:
            raise ValueError("get_unit: 'common' unit configuration not found")

        # None is legitimate here: a unit may have no unit-specific entry in the DB,
        # in which case it is entirely described by 'common'.
        unit_config = next((unit for unit in units if unit.get("name") == unit_name), None)

        combined_dict: dict = deepcopy(common_config)
        if unit_config:
            deep_dict_update(combined_dict, unit_config)

        # resolve power-switch name and ipaddr
        combined_dict["name"] = unit_name
        if combined_dict["power_switch"]["network"]["host"] == "auto":
            switch_host_name = unit_name.replace("mast", "mastps") + "." + self.local.domain
            combined_dict["power_switch"]["network"]["host"] = switch_host_name
            if "ipaddr" not in combined_dict["power_switch"]["network"]:
                ipaddr = _resolve_host(switch_host_name)
                if ipaddr is not None:
                    combined_dict["power_switch"]["network"]["ipaddr"] = ipaddr

        try:
            ret = UnitConfig(**combined_dict)
        except Exception as ex:
            logger.error(f"get_unit: failed to parse unit configuration for {unit_name=}: {ex}")
            raise
        return ret

    def set_unit(
        self,
        site_name: str | None = None,
        unit_name: str | None = None,
        unit_conf: UnitConfig | None = None,
        *,
        base: UnitConfig | None = None,
    ):
        """Store `unit_conf`, writing only the places where it differs from `base`.

        `base` is the configuration the caller started from -- what `get_unit()` returned
        before it edited. Default: `get_unit()` now, which is right when the caller read it a
        moment ago and wrong for one that read it long ago; a caller that kept its copy should
        say so. It is never modified.

        A stored key this process's `UnitConfig` does not model is left alone, and a field
        `unit_conf` leaves as `base` had it is not written at all (MAST_common#143, #234).
        """
        if unit_conf is None:
            raise ValueError(f"{function_name()}: unit_conf cannot be None")
        if self.degraded:
            # The store is a boot cache with nothing behind it. Diffing a new value
            # against it and calling that a save would lose an autofocus result silently.
            raise ConfigError(
                "the configuration is degraded (the database is unreachable); "
                f"refusing to save the configuration for unit '{unit_name}'. {self.degraded_reason}"
            )
        unit_dict = unit_conf.model_dump()

        local_unit = unit_name is None
        if unit_name is None:
            unit_name = socket.gethostname().split(".")[0]
        if site_name is None:
            # Local machine -> config-file site; explicit unit -> DB membership.
            site_name = self.local.site if local_unit else self.site_name_from_unit_name(unit_name)
            if site_name is None:
                raise ValueError(f"{function_name()}: cannot determine site for unit '{unit_name}'")
        if not self._verify_unit_site_membership(site_name, unit_name):
            raise ValueError(f"{function_name()}: cannot set unit config, invalid site/unit membership")

        common_conf_dict = next((unit for unit in self._section("units") if unit.get("name") == "common"), None)
        if common_conf_dict is None:
            logger.error(f"{function_name()}: 'common' unit configuration not found")
            raise ValueError(f"{function_name()}: 'common' unit configuration not found")

        # What the caller started from. Both readings go through the same model, so a field the
        # model defaults is on both sides and never differs; a stored key the model does not
        # carry is on neither and is never touched.
        if base is None:
            base = self.get_unit(site_name=site_name, unit_name=unit_name)
        if base is unit_conf:
            # `get_unit()` hands out one shared object per generation. Edited in place and passed
            # back, it is its own baseline: the diff is empty and the save would vanish silently.
            raise ConfigError(
                f"{function_name()}: unit '{unit_name}': `unit_conf` is the shared configuration object itself, "
                "so there is nothing to compare it with. Edit a copy -- `Config().update_unit()` does."
            )
        # A unit with no document of its own: everything it differs from `common` in is new.
        before = base.model_dump() if base is not None else deepcopy(common_conf_dict)

        set_paths, unset_paths = plan_unit_write(before, unit_dict, common_conf_dict, unit_name=unit_name)
        if not set_paths and not unset_paths:
            return

        # Validate the document as it will be stored, before anything is written: the unit's
        # stored document with these changes applied, over `common`. A bad value in `unit_conf`
        # (no model validates assignment) or a change that is valid alone and not in its place
        # is refused here, not met by every reader after the reload (MAST_common#219, #175).
        stored = next((doc for doc in self._section("units") if doc.get("name") == unit_name), {"name": unit_name})
        self._validate_unit_document(common_conf_dict, apply_changes(stored, set_paths, unset_paths), unit_name)

        # Raises ConfigError rather than logging. This used to log and return, so the
        # call reported success to a caller whose write had been lost -- and all three
        # callers go on to log "saved ...". A lost focus position is worse than a
        # surprised caller, and every caller already handles exceptions.
        self.source.write_unit_changes(unit_name, set_paths, unset_paths)

        # Re-read 'units' before returning, so the writing process sees its own write
        # immediately rather than waiting on the change stream -- and so it works with
        # the watcher off.
        self._reload(["units"])

    @staticmethod
    def _validate_unit_document(common: dict, unit_document: dict, unit_name: str) -> None:
        """Seam for `set_unit`; tests that stand in for the models replace it."""
        validate_unit_document(common, unit_document, unit_name=unit_name)

    def update_unit(
        self,
        mutate: Callable[[UnitConfig], None],
        *,
        site_name: str | None = None,
        unit_name: str | None = None,
    ) -> UnitConfig:
        """Read-modify-write a unit's configuration, safely.

        `mutate` is handed a private deep copy, so it cannot touch the model every other
        component is reading. That matters more than it used to: accessors are memoized
        per generation, so editing what `get_unit()` returned would change it for every
        reader in the process and then be silently reverted at the next generation --
        possibly mid-operation, with nothing raised anywhere.

        The three in-tree read-modify-write sites (`unit.py`'s autofocus result,
        `autofocusing.py`'s known-good position, `stage_geometry.py`'s calibration) should
        move to this. Prefer a named function over a lambda: these are the writes an
        operator later has to trace.
        """
        current = self.get_unit(site_name=site_name, unit_name=unit_name)
        if current is None:
            raise ConfigError(
                f"no configuration for unit '{unit_name or socket.gethostname().split('.')[0]}'; nothing to update."
            )

        draft = current.model_copy(deep=True)
        mutate(draft)
        self.set_unit(site_name=site_name, unit_name=unit_name, unit_conf=draft, base=current)
        return draft

    def patch_unit(
        self,
        patch: dict[str, Any],
        *,
        site_name: str | None = None,
        unit_name: str | None = None,
    ) -> UnitConfig:
        """Change the named fields of a unit, whatever the caller last saw of the rest.

        `patch` is a nested dict of the fields to set, as `UnitConfig.model_dump()` would spell
        them: `{"focuser": {"known_as_good_position": 90}}`. It is applied to the unit as it is
        *now*, so a field the caller does not name is never written, however stale the caller's
        own copy of it is -- the failure `set_unit` cannot prevent when it is handed a whole
        configuration from a client (MAST_common#143, S3 for an HTTP caller).

        - A dict merges into the stored dict; anything else (a scalar, a list, `None`) replaces it.
        - Setting a field to `common`'s value removes the unit's override, as in `set_unit`.
        - `name` and `in_maintenance` cannot be patched (`set_in_maintenance` owns the flag).
        - Nothing is written unless the result is a valid `UnitConfig` and every named field
          exists in it: a misspelt key is an error, not a silent no-op.

        Raises `ConfigError` for any of those, and `ValueError` for a bad site/unit pair.
        Returns the new configuration.
        """
        if not isinstance(patch, dict):
            raise ConfigError(f"{function_name()}: the patch must be a JSON object, not {type(patch).__name__}")
        forbidden = sorted(set(patch) & {"name", "in_maintenance"})
        if forbidden:
            raise ConfigError(f"{function_name()}: {', '.join(forbidden)} cannot be patched")

        current = self.get_unit(site_name=site_name, unit_name=unit_name)
        if current is None:
            raise ConfigError(
                f"no configuration for unit '{unit_name or socket.gethostname().split('.')[0]}'; nothing to patch."
            )

        merged = current.model_dump()
        deep_dict_update(merged, deepcopy(patch))
        try:
            patched = UnitConfig(**merged)
        except ValidationError as ex:
            first = ex.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise ConfigError(f"{function_name()}: the patch is not valid: {where}: {first['msg']}") from ex

        kept = patched.model_dump()
        for path in deep_dict_changes({}, patch):
            if deep_dict_get(kept, path) is ABSENT:
                raise ConfigError(f"{function_name()}: '{path}' is not a field of a unit configuration")

        self.set_unit(site_name=site_name, unit_name=unit_name, unit_conf=patched, base=current)
        return patched

    @by_generation("sites", "safety", "units")
    def get_sites(self, *, _snapshot: ConfigSnapshot | None = None) -> list[Site]:
        """
        Get all sites from MongoDB configuration
        Returns list of Site objects

        A site's `location.sun_limits` is not in its `sites` document: it is filled in from the
        site's `safety` document (`sun_elevation.dusk` / `.dawn`), which is where those limits live.
        A site whose safety document has none keeps `sun_limits = None`.
        """
        snapshot = _snapshot or self.snapshot
        sites = []
        for doc in self._section("sites", snapshot):
            site = Site(**doc)
            site.location.sun_limits = self._sun_limits(site.name, snapshot)
            site.units_in_maintenance = self._units_in_maintenance(site, snapshot)
            sites.append(site)
        return sites

    def _units_in_maintenance(self, site: Site, snapshot: ConfigSnapshot) -> list[str]:
        """The site's units whose own `in_maintenance` is true (`common`'s value where a unit has none).

        Plus whatever the `sites` document still lists: until the migration has removed that list a
        unit in it stays in maintenance, so deploying this ahead of the migration releases nobody.
        """
        units = snapshot.collections.get("units") or []
        common = next((u for u in units if u.get("name") == "common"), {})
        by_name = {u.get("name"): u for u in units}
        flagged = [
            name
            for name in site.unit_ids
            if (by_name.get(name, {}).get("in_maintenance", common.get("in_maintenance", False))) is True
        ]
        legacy = [name for name in site.units_in_maintenance if name not in flagged]
        if legacy:
            logger.warning(
                f"site '{site.name}': units_in_maintenance in the sites document is deprecated; still honoured "
                f"for {legacy}. Run `python -m common.config.migrate_maintenance` to move it to the units."
            )
        return sorted({*flagged, *site.units_in_maintenance})

    def units_in_maintenance(self, site_name: str | None = None) -> list[str]:
        """The units of `site_name` (default: this machine's site) that are in maintenance."""
        site_name = site_name or self.local.site
        site = next((s for s in self.get_sites() if s.name == site_name), None)
        if site is None:
            raise ConfigError(f"no site named '{site_name}'")
        return list(site.units_in_maintenance)

    def set_in_maintenance(self, unit_name: str, in_maintenance: bool) -> None:
        """Put a unit in or out of maintenance: one targeted write of that one field, nothing else.

        The flag's only writer. It is not part of `set_unit`'s diff, and this never builds a whole
        `UnitConfig`, so there is no copy of the document that can be stale.
        """
        if self.degraded:
            raise ConfigError(
                "the configuration is degraded (the database is unreachable); "
                f"refusing to change maintenance for unit '{unit_name}'. {self.degraded_reason}"
            )
        unit_name = unit_name.lower()
        site_name = self.site_name_from_unit_name(unit_name)
        if site_name is None:
            raise ConfigError(f"unit '{unit_name}' is in no site; cannot change its maintenance")
        common = next((u for u in self._section("units") if u.get("name") == "common"), {})
        if in_maintenance == bool(common.get("in_maintenance", False)):
            # The unit follows common again, as `set_unit` does for any field set back to common's value.
            self.source.write_unit_changes(unit_name, {}, ["in_maintenance"])
        else:
            self.source.write_unit_changes(unit_name, {"in_maintenance": in_maintenance}, [])
        self._reload(["units"])

    def _sun_limits(self, site_name: str, snapshot: ConfigSnapshot) -> SunLimits | None:
        # Not through `get_safety`: an invalid safety document must not take every site down with
        # it. It is reported by `get_safety` itself, to the one consumer that asks for it.
        try:
            safety = self.get_safety(site_name, _snapshot=snapshot)
        except ConfigError as e:
            logger.error(f"sun limits of site '{site_name}' unavailable: {e}")
            return None
        if safety is None or safety.sun_elevation is None:
            return None
        return SunLimits(dusk=safety.sun_elevation.dusk, dawn=safety.sun_elevation.dawn)

    @by_generation("specs")
    def get_thar_filters(self, *, _snapshot: ConfigSnapshot | None = None) -> list[str]:
        doc = self._section("specs", _snapshot)[0]
        return [v for k, v in doc["wheels"]["ThAr"]["filters"].items() if isinstance(v, str) and k != "default"]

    @by_generation("specs")
    def get_qth_filters(self, *, _snapshot: ConfigSnapshot | None = None) -> list[str]:
        doc = self._section("specs", _snapshot)[0]
        return [v for k, v in doc["wheels"]["qTh"]["filters"].items() if isinstance(v, str) and k != "default"]

    @by_generation("specs")
    def get_specs(self, *, _snapshot: ConfigSnapshot | None = None) -> "SpecsConfig":  # type: ignore # noqa: F821
        from .specs import SpecsConfig

        doc = self._section("specs", _snapshot)[0]

        #
        # For the individual deepspec cameras we merge the camera-specific configuration
        #  with the 'common' configuration
        #
        # Built into a new dict rather than assigned back into `doc["deepspec"][band]`.
        # `doc` is this call's private copy now, so writing into it would no longer reach
        # the store -- but the old shape read as though the merge were meant to persist,
        # which is exactly the habit that made the store diverge from the database.
        deepspec_dict = doc["deepspec"]
        common_dict = deepspec_dict["common"]
        merged: dict[str, Any] = {"common": common_dict}
        for band, band_dict in deepspec_dict.items():
            if band == "common":
                continue
            d = deepcopy(common_dict)
            deep_dict_update(d, band_dict)
            merged[band] = d
        doc["deepspec"] = merged

        return SpecsConfig(**doc)

    @by_generation("services")
    def get_services(self, *, _snapshot: ConfigSnapshot | None = None) -> list[ServiceConfig] | None:
        services = self._section("services", _snapshot)
        if not isinstance(services, list):
            logger.error(f"get_service: expected list, got {type(services)}")
            return None
        return [ServiceConfig(**service) for service in services]

    def get_service(self, service_name: str) -> ServiceConfig | None:
        services = self.get_services()

        assert services is not None
        found = [service for service in services if service.name == service_name]
        if not found:
            logger.error(f"no service named '{service_name}'")
            return None

        return found[0]

    @by_generation("safety")
    def get_safety(self, site_name: str | None = None, *, _snapshot: ConfigSnapshot | None = None) -> SafetyConfig | None:
        """The safety settings of `site_name` (default: this machine's site), or None if it has none.

        A missing `safety` collection is the same as an empty one -- a boot cache written before the
        collection existed has no such key -- so this does not go through `_section`, which refuses.
        An invalid document raises `ConfigError` naming the problem.
        """
        snapshot = _snapshot or self.snapshot
        site_name = site_name or self.local.site
        for doc in deepcopy(snapshot.collections.get("safety") or []):
            if doc.get("site") != site_name:
                continue
            try:
                return SafetyConfig(**doc)
            except ValueError as e:
                raise ConfigError(f"the 'safety' document for site '{site_name}' is invalid: {e}") from e
        return None

    @property
    def vault(self) -> "VaultConfig":
        """Credentials from the share, read once and cached.

        Deliberately unlike the rest of this class in three ways, each for a reason
        recorded in `config/vault.py`: it is NOT reachable from any model that gets
        dumped, it loads on first access rather than in `__init__` (so the share is not
        a startup dependency), and it never raises -- a missing vault degrades whatever
        needed the credential instead of stopping a telescope.
        """
        if Config._vault is None:
            Config._vault = load_vault()
        return Config._vault

    @property
    def sites(self) -> list[Site]:
        return self.get_sites()

    @property
    def local_site(self) -> Site | None:
        # The local site is whatever the config file declares (source of truth),
        # resolved against the DB 'sites' collection by name.
        return next((s for s in self.sites if s.name == self.local.site), None)


def test_specs_config():
    print(json.dumps(Config().get_specs().model_dump(), indent=2))


def test_sites_config():
    sites: list[Site] = Config().sites
    for site in sites:
        print(json.dumps(site.model_dump(), indent=2))


def test_local_site():
    local_site = Config().local_site
    print(json.dumps(local_site.model_dump() if local_site else None, indent=2))


def test_services_config():
    result = Config().get_services()
    assert result is not None
    [print(json.dumps(service.model_dump(), indent=2)) for service in result]


def test_service_config(service_name: str | None):
    result = Config().get_services()
    assert result is not None
    [print(json.dumps(service.model_dump(), indent=2)) for service in result if service.name == service_name]


def test_unit_config(site_name: str | None = None, unit_name: str | None = None):
    unit_conf = Config().get_unit(site_name=site_name, unit_name=unit_name)
    assert unit_conf is not None
    print(json.dumps(unit_conf.model_dump(), indent=1))


def main():
    # test_specs_config()

    # test_service_config("control")
    # test_service_config("spec")
    # test_services_config()

    # test_sites_config()
    # test_local_site()
    # test_unit_config(site_name="wis", unit_name="mastw")
    pass


if __name__ == "__main__":
    main()

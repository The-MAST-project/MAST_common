import asyncio
import datetime
import math
import threading
from collections.abc import Callable

import humanfriendly
from pydantic import BaseModel

from common.api import RawSafetyApi
from common.config.safety import SafetyConfig
from common.config.site import Site
from common.mast_logging import get_logger


class SensorSettingsBaseModel(BaseModel):
    enabled: bool
    project: str
    source: str
    station: str
    datum: str


class SensorReadingModel(BaseModel):
    time: str  # ISO-8601 Zulu timestamp
    value: float


class SunElevationSettingsModel(SensorSettingsBaseModel):
    dawn: float | None = None
    dusk: float | None = None


class MinMaxSettingsModel(SensorSettingsBaseModel):
    min: float | None = None
    max: float | None = None
    settling: float | None = None


class HumanInterventionSettingsModel(SensorSettingsBaseModel):
    human_intervention_file: str | None = None


class SensorModel(BaseModel):
    name: str
    station: str | None = None
    safe: bool
    settings: SunElevationSettingsModel | MinMaxSettingsModel | HumanInterventionSettingsModel | None = None
    last_update: str | None = None  # ISO-8601 Zulu
    readings: list[SensorReadingModel] = []
    reasons_for_not_safe: list[str] | None = None
    started_settling: datetime.datetime | None = None
    state: str = ""  # "safe", "not safe", "initializing", "stabilizing" or "disabled"
    wait_s: float | None = None  # initializing / stabilizing: seconds until it can be safe, if nothing changes


class SafetySensorModel(BaseModel):
    project: str
    sensor: SensorModel
    interval: float


logger = get_logger(__name__)


def safety_get_sensor(
    weather_station_name: str,
    sensor_name: str,
    timeout: float = 1.0,
    max_age: datetime.timedelta = datetime.timedelta(seconds=3),
) -> float | None:
    """One sensor's latest value from the observatory's data service, or None.

    - `weather_station_name`: the device, e.g. "davis" (`/observatory/data/api/devices` lists them)
    - `sensor_name`: its sensor, e.g. "wind_speed", "outside_humidity", "dew_point"
      (`/observatory/data/api/device/<device>/sensors` lists them)
    - `timeout`: seconds for the request
    - `max_age`: a reading older than this is ignored

    None when the reading cannot be had or is too old, logged. The service gives values, not
    a safety verdict: there is no `is_safe` or `reasons_for_not_safe` any more.
    """
    op = "safety_get_sensor"
    try:
        safety_api = RawSafetyApi(ipaddr="10.23.1.25", port=80, timeout=timeout)
        result = asyncio.run(safety_api.get(device=weather_station_name, sensor=sensor_name, timeout=timeout))
        if result is None:
            for error in safety_api.errors:
                logger.error(f"{op}: {error}")
            return None

        value, age = result
        if age > max_age:
            logger.warning(
                f"{op}: ignoring {weather_station_name}/{sensor_name}, too old "
                f"'{humanfriendly.format_timespan(age.total_seconds())}' > "
                f"'{humanfriendly.format_timespan(max_age.total_seconds())}'"
            )
            return None
        return value
    except Exception:
        # Broad on purpose -- a sensor read must never take the caller down -- but it
        # used to return None in silence, so a malformed reading looked exactly like a
        # sensor that had nothing to say. logger.exception keeps the traceback.
        logger.exception(f"{op}: failed")
        return None


# --- Stabilization ---------------------------------------------------------------------------
#
# The weather service gives raw values; whether they are safe is decided here, from a per-sensor
# list of readings.  See `SensorState` and `Safety` for the rules.

STALE_LIMIT = datetime.timedelta(seconds=10)  # a reading older than this is never stored
MAX_GAP = datetime.timedelta(seconds=15)  # longest tolerated silence, inside a window or at its edges
POLL_INTERVAL = datetime.timedelta(seconds=5)  # how often the owner (MAST_control) should poll
READING_TOLERANCE = datetime.timedelta(milliseconds=500)  # closer than this to the last one: same reading

UTC = datetime.UTC


class SafetyVerdictModel(BaseModel):
    """The answer to "is it safe?": `reasons` is present only when it is not."""

    is_safe: bool
    reasons: list[str] | None = None


class SensorStabilizationModel(BaseModel):
    """Where one sensor stands in its stabilization window -- `Safety.stabilization`.

    `window_s` is its `settling` (0: no window, the newest reading decides). `observed_s` is how
    much of the window the readings held cover, counted back from the oldest one, and `remaining_s`
    is what is left of it; both are None for a sensor with no readings or no window. `reasons` is
    the same list `is_safe` reports for the sensor, so it also says why a full window is not safe.
    """

    name: str
    enabled: bool
    safe: bool
    window_s: float
    observed_s: float | None = None
    remaining_s: float | None = None
    readings: int
    last_reading_age_s: float | None = None
    reasons: list[str] | None = None


def _fmt(seconds: float) -> str:
    return humanfriendly.format_timespan(round(seconds))


def _in_seconds(seconds: float) -> str:
    """`in 45 seconds`: whole seconds, rounded up so it never says 0 while there is still time to wait."""
    n = max(1, math.ceil(seconds))
    return f"in {n} second" if n == 1 else f"in {n} seconds"


def _iso(when: datetime.datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class SensorState:
    """One windowed sensor: its raw readings, and a verdict computed from them on demand.

    The verdict is never stored, so a changed limit or window re-judges the history. A sensor is
    safe only when every one of these holds at `now`:

    - the newest reading is no more than `MAX_GAP` old;
    - no gap between consecutive readings in the window, nor between the window's start and its
      first reading, exceeds `MAX_GAP`  (so the window really was observed, end to end);
    - every reading in the window is within `min`..`max` (both inclusive).

    Anything less -- including no readings at all, as after a restart -- is not safe. A sensor with
    no `settling` has no window: the newest reading alone decides.

    Not thread-safe by itself; `Safety` serialises access.
    """

    def __init__(self, name: str, settings: MinMaxSettingsModel):
        self.name = name
        self.settings = settings
        self._readings: list[tuple[datetime.datetime, float]] = []
        self.last_rejection: str | None = None

    @property
    def window(self) -> datetime.timedelta:
        return datetime.timedelta(seconds=self.settings.settling or 0)

    def add_reading(self, taken: datetime.datetime, value: float, age: datetime.timedelta) -> bool:
        """Store one reading, taken at `taken` and `age` old now. False (and `last_rejection`) if refused."""
        if not math.isfinite(value):
            self.last_rejection = f"non-finite value {value!r}"
            return False
        if age > STALE_LIMIT:
            self.last_rejection = f"reading is {_fmt(age.total_seconds())} old (limit {_fmt(STALE_LIMIT.total_seconds())})"
            return False
        if age < datetime.timedelta(0):
            self.last_rejection = f"reading is from the future ({_fmt(-age.total_seconds())}), clock skew?"
            return False
        if self._readings and taken - self._readings[-1][0] < READING_TOLERANCE:
            return False  # the same reading, polled twice -- not a rejection, nothing to report
        self._readings.append((taken, value))
        self.last_rejection = None
        self._prune(taken)
        return True

    def _prune(self, now: datetime.datetime) -> None:
        if self.window <= datetime.timedelta(0):
            del self._readings[:-1]
            return
        start = now - self.window
        self._readings = [r for r in self._readings if r[0] >= start]

    def _is_ok(self, value: float) -> bool:
        s = self.settings
        return (s.min is None or value >= s.min) and (s.max is None or value <= s.max)

    def _why_not(self, value: float) -> str:
        s = self.settings
        if s.min is not None and value < s.min:
            return f"{value:g} < {s.min:g}"
        return f"{value:g} > {s.max:g}"

    def evaluate(self, now: datetime.datetime) -> SensorModel:
        s = self.settings
        reasons: list[str] = []
        started: datetime.datetime | None = None
        phase = ""  # "initializing" or "stabilizing" when that is what the sensor is waiting for
        wait: float | None = None  # the seconds that phase has left
        window = self.window
        readings = [r for r in self._readings if window <= datetime.timedelta(0) or r[0] >= now - window]

        if not s.enabled:
            reasons.append("disabled")
        elif not readings:
            if self.last_rejection:
                reasons.append(f"no usable reading ({self.last_rejection})")
            elif window > MAX_GAP:
                # Just started. The window counts as observed once its first reading lies no more than
                # MAX_GAP behind its start, so a first reading arriving now needs `window - MAX_GAP`.
                wait = (window - MAX_GAP).total_seconds()
                reasons.append(f"initializing {_in_seconds(wait)}")
                phase = "initializing"
            else:
                reasons.append("no readings yet")
        else:
            silence = now - readings[-1][0]
            if silence > MAX_GAP:
                reasons.append(f"no reading for {_fmt(silence.total_seconds())}")
            bad = [(t, v) for t, v in readings if not self._is_ok(v)]
            init_wait = 0.0  # seconds until the window counts as observed
            if window > datetime.timedelta(0):
                lead = readings[0][0] - (now - window)
                init_wait = max((lead - MAX_GAP).total_seconds(), 0.0)
            if bad and bad[-1][0] == readings[-1][0]:
                t, v = bad[-1]
                extra = f" (+{len(bad) - 1} earlier)" if len(bad) > 1 else ""
                reasons.append(f"{self._why_not(v)} at {_iso(t)}{extra}")
            elif bad:
                # Back inside the limits, but the window still holds an out-of-limit reading: not safe until
                # the last of them has left it.
                wait = max(init_wait, (bad[-1][0] + window - now).total_seconds())
                reasons.append(f"stabilizing {_in_seconds(wait)}")
                phase = "stabilizing"
            elif init_wait > 0:
                wait = init_wait
                reasons.append(f"initializing {_in_seconds(wait)}")
                phase = "initializing"
            if window > datetime.timedelta(0):
                for (t0, _), (t1, _) in zip(readings, readings[1:], strict=False):
                    if t1 - t0 > MAX_GAP:
                        reasons.append(f"gap of {_fmt((t1 - t0).total_seconds())} at {_iso(t0)}")
                        break
                if reasons and not bad:
                    started = readings[0][0]  # settling: the oldest reading we trust so far

        return SensorModel(
            name=self.name,
            station=s.station,
            safe=not reasons,
            settings=s,
            last_update=_iso(readings[-1][0]) if readings else None,
            readings=[SensorReadingModel(time=_iso(t), value=v) for t, v in readings],
            reasons_for_not_safe=reasons or None,
            started_settling=started,
            state="disabled" if not s.enabled else phase or ("safe" if not reasons else "not safe"),
            wait_s=None if wait is None else round(wait, 1),
        )

    def stabilization(self, now: datetime.datetime) -> SensorStabilizationModel:
        window = self.window
        held = [r for r in self._readings if window <= datetime.timedelta(0) or r[0] >= now - window]
        model = self.evaluate(now)
        observed = remaining = None
        if held and window > datetime.timedelta(0):
            observed = min((now - held[0][0]).total_seconds(), window.total_seconds())
            remaining = window.total_seconds() - observed
        return SensorStabilizationModel(
            name=self.name,
            enabled=self.settings.enabled,
            safe=model.safe,
            window_s=window.total_seconds(),
            observed_s=None if observed is None else round(observed, 1),
            remaining_s=None if remaining is None else round(remaining, 1),
            readings=len(held),
            last_reading_age_s=round((now - held[-1][0]).total_seconds(), 1) if held else None,
            reasons=model.reasons_for_not_safe,
        )


class SunElevationState:
    """The internal sun-elevation sensor: computed, never read, and with no window.

    `elevation(when)` gives the sun's elevation in degrees at the site. While the sun is rising the
    `dawn` limit applies, while it is setting the `dusk` limit; elevation above the limit is not safe.
    A limit left unset is not applied, but at least one must be set -- a sensor that checks nothing
    must not read as safe.
    """

    NAME = "sun_elevation"

    def __init__(self, settings: SunElevationSettingsModel, elevation: Callable[[datetime.datetime], float]):
        self.name = self.NAME
        self.settings = settings
        self._elevation = elevation

    def evaluate(self, now: datetime.datetime) -> SensorModel:
        s = self.settings
        reasons: list[str] = []
        readings: list[SensorReadingModel] = []
        if not s.enabled:
            reasons.append("disabled")
        elif s.dawn is None and s.dusk is None:
            reasons.append("neither dawn nor dusk limit is set")
        else:
            try:
                elevation = self._elevation(now)
                rising = self._elevation(now + datetime.timedelta(minutes=1)) > elevation
            except Exception as e:  # noqa: BLE001 -- a failed computation must read as not safe, not crash
                reasons.append(f"cannot compute: {e!r}")
            else:
                readings.append(SensorReadingModel(time=_iso(now), value=elevation))
                limit = s.dawn if rising else s.dusk
                if limit is not None and elevation > limit:
                    reasons.append(f"{elevation:.1f} > {limit:g} ({'dawn' if rising else 'dusk'})")
        return SensorModel(
            name=self.name,
            station="internal",
            safe=not reasons,
            settings=s,
            last_update=readings[-1].time if readings else None,
            readings=readings,
            reasons_for_not_safe=reasons or None,
            state="disabled" if not s.enabled else ("safe" if not reasons else "not safe"),
        )


class Safety:
    """All the sensors, and the one question the enclosure decision asks: `is_safe()`.

    `is_safe` is an in-memory evaluation -- it never touches the weather service -- so callers may
    ask as often as they like. The owner (MAST_control) feeds it from polling threads, one or
    several, every `POLL_INTERVAL` via `ingest`; one lock serialises them against the readers.

    Safe means *no enabled sensor says otherwise*: with a `safety` document whose sensors are all
    disabled it is safe -- a decision, not an oversight: an observatory that has switched every check
    off has asked not to be second-guessed. But with no information to decide on it is *not* safe:
    before the settings are loaded (`awaiting_config`), and for a site with no `safety` document.
    `is_safe()` is exactly "`reasons()` is empty".
    """

    def __init__(self, sun: SunElevationState | None = None, *, awaiting_config: bool = False):
        """`awaiting_config`: not safe until `apply_config` has been called -- with no settings at all there
        is not enough information to say it is safe, and an empty sensor list would otherwise read as safe."""
        self.sun = sun
        self.sensors: dict[str, SensorState] = {}
        self._lock = threading.RLock()
        self._unconfigured: str | None = "safety settings not loaded yet" if awaiting_config else None

    def add_sensor(self, name: str, settings: MinMaxSettingsModel) -> SensorState:
        with self._lock:
            self.sensors[name] = SensorState(name, settings)
            return self.sensors[name]

    def ingest(
        self,
        sensor: str,
        result: tuple[float, datetime.timedelta] | None,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Feed one `RawSafetyApi.get` result -- `(value, age)`, or None for a failed read -- to `sensor`."""
        if result is None:
            return False
        now = now or datetime.datetime.now(UTC)
        value, age = result
        with self._lock:
            return self.sensors[sensor].add_reading(now - age, value, age)

    def report_failure(self, sensor: str, reason: str) -> None:
        """Note why `sensor` got no reading this time (it shows in the reasons while it has none)."""
        with self._lock:
            if sensor in self.sensors:
                self.sensors[sensor].last_rejection = reason

    def apply_config(self, config: "SafetyConfig | None", *, project: str, site: "Site | None" = None) -> None:
        """Make the sensors match the `safety` document (None: no sensors at all).

        Settings of a sensor that stays are replaced in place, so its readings are kept and re-judged
        against the new limits; a sensor that is gone is dropped, a new one starts empty. The sun
        sensor takes its dawn/dusk from the document and needs `site` for the coordinates.
        """
        with self._lock:
            self._unconfigured = None if config else "no safety configuration for this site"
            wanted = config.sensors if config else {}
            for name in [n for n in self.sensors if n not in wanted]:
                del self.sensors[name]
            for name, limits in wanted.items():
                settings = MinMaxSettingsModel(
                    enabled=limits.enabled,
                    project=project,
                    source="davis",
                    station="davis",
                    datum=name,
                    min=limits.min,
                    max=limits.max,
                    settling=limits.settling,
                )
                if name in self.sensors:
                    self.sensors[name].settings = settings
                else:
                    self.add_sensor(name, settings)

            sun = config.sun_elevation if config else None
            if sun is None or site is None:
                self.sun = None
                return
            self.sun = SunElevationState(
                SunElevationSettingsModel(
                    enabled=sun.enabled,
                    project=project,
                    source="internal",
                    station=site.name,
                    datum=SunElevationState.NAME,
                    dawn=sun.dawn,
                    dusk=sun.dusk,
                ),
                site.sun_elevation,
            )

    def status(self, now: datetime.datetime | None = None) -> list[SensorModel]:
        """Every sensor, with its readings and verdict -- for diagnosis, not for deciding."""
        now = now or datetime.datetime.now(UTC)
        with self._lock:
            models = [state.evaluate(now) for state in self.sensors.values()]
            if self.sun:
                models.append(self.sun.evaluate(now))
        return models

    def sensor_names(self, *, enabled_only: bool) -> list[str]:
        """The names of the configured sensors -- only the enabled ones, which are what count, or all of them.
        The internal sun elevation is included when it is configured (and, if `enabled_only`, enabled)."""
        with self._lock:
            names = [name for name, state in self.sensors.items() if state.settings.enabled or not enabled_only]
            if self.sun and (self.sun.settings.enabled or not enabled_only):
                names.append(self.sun.name)
        return names

    def sensor(self, name: str, now: datetime.datetime | None = None) -> SensorModel | None:
        """One sensor with its readings and verdict, or None if there is no sensor of that name."""
        now = now or datetime.datetime.now(UTC)
        with self._lock:
            if name in self.sensors:
                return self.sensors[name].evaluate(now)
            if self.sun and name == self.sun.name:
                return self.sun.evaluate(now)
        return None

    def stabilization(self, now: datetime.datetime | None = None) -> list[SensorStabilizationModel]:
        """Every sensor's progress through its stabilization window -- for diagnosis, not for deciding."""
        now = now or datetime.datetime.now(UTC)
        with self._lock:
            models = [state.stabilization(now) for state in self.sensors.values()]
            if self.sun:
                sun = self.sun.evaluate(now)
                models.append(
                    SensorStabilizationModel(
                        name=sun.name,
                        enabled=self.sun.settings.enabled,
                        safe=sun.safe,
                        window_s=0,
                        readings=len(sun.readings),
                        reasons=sun.reasons_for_not_safe,
                    )
                )
        return models

    def reasons(self, now: datetime.datetime | None = None) -> list[str]:
        """Why it is not safe, as `<sensor>: <reason>` lines; empty when safe."""
        if self._unconfigured:
            return [f"safety: {self._unconfigured}"]
        models = [m for m in self.status(now) if m.settings is None or m.settings.enabled]
        return [f"{m.name}: {r}" for m in models for r in (m.reasons_for_not_safe or [])]

    def is_safe(self, now: datetime.datetime | None = None) -> bool:
        return not self.reasons(now)

    def verdict(self, now: datetime.datetime | None = None) -> SafetyVerdictModel:
        reasons = self.reasons(now)
        return SafetyVerdictModel(is_safe=not reasons, reasons=reasons or None)


if __name__ == "__main__":
    for station, sensor_name in [("davis", "wind_speed"), ("davis", "outside_humidity"), ("davis", "dew_point")]:
        value = safety_get_sensor(station, sensor_name, timeout=60, max_age=datetime.timedelta(minutes=10))
        print(f"{station}/{sensor_name}: {value=}")

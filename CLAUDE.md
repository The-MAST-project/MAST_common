# MAST Common — Shared Claude Guidance

This file is part of `MAST_common`, which each MAST project consumes. It is imported by each project's own `CLAUDE.md` via `@../common/CLAUDE.md`.

**Operational how-tos live in the [MAST wiki](https://github.com/The-MAST-project/MAST/wiki), not in the repos.** A file carrying a `# How-to:` pointer, or covered by a wiki page's `triggers`, updates that page in the same change; run `/wiki-sweep` before opening a PR. The wiki is public.

## What is MAST?

**MAsters of Spectra** — a distributed telescope control system for the Multiple Aperture Spectroscopic Telescope. Several Python services communicate over HTTP (FastAPI), coordinated by a central controller.

## Project Structure

| Project | Role | Runs on |
|---|---|---|
| `MAST_common` | Shared library (sibling clone in every project) | — |
| `MAST_control` | Central backend orchestrator | `mast-ns-control` |
| `MAST_spec` | Spectrograph control backend | `mast-ns-spec` |
| `MAST_unit.*` | Per-unit backend (telescope hardware) | Each unit machine (`mast01`…`mast20`) |
| `MAST_gui` | Django web frontend | `mast-ns-control` |

The active site is **`ns`** (Neot Smadar), which is where those names come from. They are
recorded here for orientation only — **never read a hostname out of this table in code.**
The config DB is the source of truth: `Config().get_sites()` gives `controller_host` and
`spec_host` per site, and `Filer` builds the shared root from `socket.gethostname()`. This
table previously said `mast-wis-control` / `mast-wis-spec`, and that error was copied into
three other repos' `CLAUDE.md` files and into live code (MAST_control#21, MAST_gui#20).

### How each project gets `MAST_common`

**Every project consumes it as a sibling clone, in a flat layout. There is no submodule
anywhere any more.**

| Project | Path |
|---|---|
| `MAST_unit.*` | `<top>/common/`, beside `<top>/unit/` |
| `MAST_control` | `<top>/common/`, beside `<top>/control/` |
| `MAST_spec` | `<top>/common/`, beside `<top>/spec/` |
| `MAST_gui` | `<top>/common/`, beside `<top>/gui/` |

`import common` is satisfied by the `mast.pth` that MAST_provisioning writes into the venv,
which puts `<top>` on `sys.path`. **A clone of any single repo is therefore not runnable on
its own** — it needs the flat layout and that `.pth`.

The submodule was retired in MAST_unit#94 (2026-08-06), then MAST_spec#33, MAST_control#19
and MAST_gui#18. In every case the gitlink was **resolving nothing**: the `.pth` already
provided `common`, so the submodule was a second, stale mechanism shadowing the one actually
in use — `MAST_control` and `MAST_spec` were both pinned at the same commit, several merges
behind. An *uninitialised* submodule directory is also a live hazard: it is an empty
directory that Python can treat as a namespace-package portion named `common`, and it makes
ruff's first-party classification machine-dependent.

Keep `known-first-party = ["common"]` in each `ruff.toml`. It matters **more** now, not
less: the package lives outside every repo, where ruff's path-based resolver cannot classify
it at all. It is not cosmetic — adding it cleared 9 pre-existing `I001` findings in
`MAST_spec`, 3 in `MAST_gui` and 2 in `MAST_control`.

**Nothing now records which `MAST_common` commit a consumer was built against.** The gitlink
was that record, for all its faults. See MAST_common#34 for the gap and the options; #11
(publish as a versioned package) is the eventual answer.

## Configuration System (`common/config/`)

Two layers:

1. **Bootstrap — `common/config/local.py`.** A per-machine TOML file is the single
   source of truth for the machine's identity and how to reach the database. It is
   read from the fixed path `C:\WIS\config.toml` (Windows) / `/etc/wis/config.toml`
   (*nix); set `MAST_CONFIG` to override the path (dev/VM/tests). There is **no**
   `MAST_PROJECT` / `MAST_ROLE` env var — the machine's role is the required
   `machine_role` field (`unit`, `spec`, or `control`; distinct from a person's
   permissions, which are MAST_gui's Django accounts), validated against `VALID_MACHINE_ROLES`.
   `load_local_config()` parses it into a `LocalConfig` (`site`, `project`,
   `machine_role`, `controller_host`, `database`, `domain`, `location`, `mongo_port`)
   — cached and MongoDB-free. On any problem it raises `ConfigError` with a detailed
   reason; apps should fail startup on that. Every `Z:` string in the file, in any table or
   list, is rewritten on load to the share by UNC (`share_path`: `Z:\MAST\x` →
   `//<controller_host>/mast-share/MAST/x`); `Filer.share_root` is built through the same
   function, so the drive-letter-to-share mapping is spelled once.

2. **Config DB — `Config` (`common/config/__init__.py`), a singleton.** Loads the
   configuration collections from **MongoDB only** (no local-file fallback), at
   `local.mongo_uri` / `local.database`. At startup `Config` cross-checks the local
   config against the DB `sites` document (`project`, `controller_host`, `location`
   are intentionally duplicated) and raises `ConfigError` on any mismatch, so the two
   sources cannot drift.

The site is **never** derived from the hostname — it comes from the config file. The
DNS `domain` likewise has a single source (`local.domain`).

Key `Config` methods: `get_unit()`, `get_sites()`, `get_service()`, `get_specs()`,
`local_site`.

**The specs configuration is overlaid like `units.common`, and nothing writes it.** `get_specs()`
builds each greateyes camera band (`G`, `I`, `U`, `R`) by copying `deepspec.common` and overlaying
the band's own dict with `deep_dict_update`; `SpecsConfig` then checks the pieces (`common` must not
carry `network`, `power` or `device`; each band must). No writer exists in any repo, and none is
planned (2026-12-20), so the write-side defects of the old `set_unit` (#143, #234: whole-section
`$set` deleting unmodeled keys, frozen defaults, a stale `common` copied in) cannot occur there. A
band holding `null` where `deepspec.common` has a dict would still block that whole section on read.
If a writer is ever added, do not copy the old `set_unit` shape: reuse `deep_dict_changes` /
`apply_changes` (`common/deep.py`, `config/_unit_write.py`) and the path diff of `plan_unit_write`
(#253), generalized to take the common subtree and a path prefix -- "equals common" is relative to
`deepspec.common` at the same subpath -- and add a `validate_specs_document` beside
`validate_unit_document`. Common and bands are one `specs` document, so one `update_one` is atomic
across both.

### Operating mode (`common/opmode.py`)

`resolve_opmode()` is the one place a machine's `opmode` is decided: `MAST_OPMODE`, then
`UnitConfig.opmode` / `SpecsConfig.opmode` by `machine_role`, then `development`. An
unrecognized `MAST_OPMODE` raises; an unreadable configuration defaults with a WARNING.
The modes are named for what the machine is used for: `development` -- an engineer runs the
app from VSCode, it starts the machine immediately, and component endpoints are open;
`production` -- the control machine's supervisor runs the app, it waits for `startup`, and the
machine is governed only through its unit-level endpoints. (`automatic` / `controlled` until
2026-10-06, then `operated` / `controlled` until 2026-10-12. The old values are still accepted
with a WARNING, and `is_operated` / `is_controlled` / `OpMode.OPERATED` / `OpMode.CONTROLLED`
remain as deprecated aliases.) Do not re-implement the chain in a consumer.

## API Conventions

### URL paths (defined in `common/const.py`)
- Units: `/mast/api/v1/unit/...`
- Control: `/mast/api/v1/control/...`
- Spec: `/mast/api/v1/spec/...`

### `CanonicalResponse` (`common/canonical.py`)
All API endpoints return a `CanonicalResponse`:
```python
class CanonicalResponse(BaseModel):
    api_version: str = "1.0"
    value: Any | None = None  # present on success
    errors: list[str] | None = None  # present on failure
```
Use `response.succeeded` / `response.failed` / `response.is_error`. `CanonicalResponse_Ok` is a convenience constant for `value="ok"`.

### `BaseApi` (`common/api.py`)
Wraps `httpx` for inter-service HTTP calls. `UnitApi`, `SpecApi`, `ControllerApi`, `NotificationApi` and `SafetyApi` (MAST_control's `/safety` verdict) subclass it, each fixing its own host and base path; `RawSafetyApi` is not a `BaseApi` -- it reads the weather data service's raw sensor values, with no verdict; `ApiDomain` enumerates the addressable services. `ApiResponse` converts JSON dicts to attribute-access objects. Endpoint names are passed as string literals: `spec_api.put(method="abort")`.

## Component Architecture (`common/interfaces/components.py`)

All hardware components (Mount, Focuser, Camera, Covers, Stage, Spectrographs) implement the `Component` ABC which combines:
- `ABC` — requires `startup()`, `shutdown()`, `powerdown()`, `abort()`, `status()`, and the
  properties `name`, `operational`, `why_not_operational`, `detected`, `connected`,
  `is_shutting_down`, `was_shut_down`
- `Activities` — bitflag-based activity tracking (`IntFlag`) with timing

`ComponentStatus` is the Pydantic status model: `detected`, `connected`, `operational`, `activities`, `why_not_operational`.

Each component exposes a `FastAPI` `APIRouter` (`api_router`) that is included in the main app.

## Logging (`common/mast_logging.py`)

Call `init_log()` **once per process, on the root logger**, from the application entry point;
every `mast.*` logger then inherits the level and both handlers by propagation. The
per-module `init_log(logger)` form is the pre-centralisation shape, kept only until its
callers are converted.

Two handlers: a Rich console (on by default) and `DailyFileHandler`, which writes

```
<base>/<observing-night>/mast-<machine_role>-log.txt              (LogProgram.APP, the default)
<base>/<observing-night>/mast-<machine_role>-supervisor-log.txt   (LogProgram.SUPERVISOR)
```

A second long-lived program on a machine passes `program=` to `configure_logging()` /
`init_log()`. Name the program, never the file: the role stays from config.toml (see the
2026-10-11 `DECISIONS.md` entry). Asking for a different program than the daily file
already attached raises.

**`<base>` follows this machine's `SHARE` filing area** (`init_log` builds the handler with
`follow_share=True`): its folder on the operational share (`//<controller_host>/mast-share/MAST/<hostname>/` by UNC on Windows,
`/Storage/mast-share/MAST/<hostname>` on Linux), asked for on **every record** — not fixed at
start-up. So a unit's log lands beside its products on the share, **not** on the machine
that produced it. While the share is demoted (unreachable) the file is
`C:/MAST/share-fallback/<night>/mast-<role>-log.fallback.txt` — its own name, so it never
collides with the share's file of the night when it is drained back — and while the local
disk is at its 90% ceiling there is no file at all, the console keeping every record. A
failed open or write demotes the share itself (`Filer.report_failure`). A record logged from
inside the handler's own emit goes to stderr and is written to the file next time.
(plans/filing-areas-design.md 10.)

`Filer().shared` is this machine's folder on the share **on every platform**, and
`Filer().share_root` is the share itself; whatever belongs to the share as a whole (plans,
runs, the vault) is under `share_root`. Until 2026-10 `shared.root` *was* the share root on
Linux, so a Linux host writing under it put its night folders at the top of the share
instead of in its own folder. mast-ns-control — the only Linux machine, and the share's
owner — did that for 89 nights, 2025-10-28 to 2026-08-06. Those `Z:/MAST/<date>/` folders
are **control's logs, not any unit's**, despite 67 of them being named
`mast-unit-log.txt`: the role resolved wrongly until `machine_role` landed (#16,
2026-08-03). They have since been moved under `mast-ns-control/`. (`Filer.machine`, which
existed for that asymmetry, is now an alias of `shared` and is going.)

Do not go looking under `%LOCALAPPDATA%`: that is
`DailyFileHandler.default_base_dir()`, used only when a caller supplies no `base_dir`, and
`init_log` always supplies one. Nothing in production takes that path, and on mast00 the
directory does not exist at all. (This entry previously documented the default as though it
were the real location; that error had already been copied into three plan documents in
`mast-claude-config`.)

`<observing-night>` is the night label, not the calendar date -- it turns at 12:00 UTC, so a
night's records stay in one file. `<machine_role>` comes from the bootstrap config; a file
named `mast-STARTUP-log.txt` means the record was written before the config could be read,
which is a marker, not an error.

The daily file is opened **UTF-8**. It used to take the locale encoding, which on these
Windows machines is cp1252 -- so any degree sign, prime or arrow was dropped from the file
while the console showed it, with only a `UnicodeEncodeError` traceback on stderr to say so.
The two sinks disagreeing is the hazard: the file is what gets read the morning after. Fixed
in MAST_common#63, but note the console will accept characters the file's consumers may not,
so prefer ASCII in log messages regardless.

## Notifications (`common/notifications.py`)

`Notifier` / `UiUpdateNotifications` push WebSocket events to the Django GUI. The `NotificationInitiator` is built lazily from the config file (`local.site`, `local.project`, `local.machine_role` for the machine type) — not from the hostname. The hostname is used only as the initiator's own machine name.

**A notification can never fail the operation it announces.** `start_activity` / `end_activity` call `Notifier().ui_notification()`, which only builds the message and queues it. Everything that can fail, from constructing `NotificationApi` (which resolves the control machine's name) to the HTTPS send, happens on the `NotificationWorker` thread, which retries on its next cycle. With the control machine unreachable, the caller's flag is still raised and the call returns. The worker logs one WARNING when delivery starts failing and one INFO when it recovers, not one line per notification.

## Plans (`common/models/plans.py`)

Plans are observation jobs stored as TOML files named `PLAN_<ULID>.toml`. State is represented by which **subfolder** the file lives in under the plans directory — transitions physically move the file.

### States and allowed transitions
```
pending → in-progress → completed
                      → failed
        → postponed
        → deleted
expired / failed / completed / canceled / postponed / deleted → pending  (revive)
in-progress → canceled
```

`Planner` (singleton) owns one `PlansFolder` per state. File-system watching is **not yet implemented** — folders are only refreshed explicitly after each transition.

### `Plan` model fields
- `ulid` — auto-generated ULID, also encoded in the filename; enforced on load
- `target` — celestial target
- `spec` — `SpectrographModel` describing the spectrograph configuration, and the
  exposure series (`requested_exposure_duration`, required with an `instrument`;
  `requested_number_of_exposures`, `max_exposure_duration`, `repeats`)
- `requested_units` — unit specifiers (`mast01`, `ns:1,3,5`, `ns:10-17`), or `"any"`; never
  empty. `requested_unit_names()` expands them to hostnames (`None` for `"any"`)
- `scheduled_units` — the scheduler's choice, empty until it chooses
- `quorum` — the fewest units the plan needs to continue (default: 1). It does not start with
  fewer eligible units; it succeeds once that many are guiding; and it is aborted when fewer
  remain -- while units are still on their way, or during the spectrograph's exposure
- `timeout_to_guiding` — seconds to wait for all units to reach guiding (default: 600)
- `autofocus`, `too` (Target of Opportunity), `approved`, `production`
- `constraints` — scheduling constraints
- `events` — audit log appended back into the TOML file as `[[events]]`

Write a plan file only through `plan_to_toml`, and resolve a target's name only when a plan is
written (`resolve_target`), never in a validator. Executing a plan is MAST_control's
`PlanExecution`; each execution's products are linked under `plans/products/PLAN_<ulid>/<UTC
start>/` (`PlanProducts`). See `plans/control_acquisition_design.md` in mast-claude-config.

## Coordinates (`common/parsers.py`)

Never write a coordinate regex or an astropy `Angle` call in a consumer. `RA_PATTERN` /
`DEC_PATTERN` are the grammar (FastAPI `Query(pattern=...)`, `Target.ui.pattern`, and through it
the GUI's JS `RegExp`) and `sexagesimal_hours_to_decimal` / `sexagesimal_degrees_to_decimal` /
`parse_target` / `target_coordinates` are the parsers; they agree, and `tests/test_coordinate_patterns.py`
holds them to it, JS engine included. Forms: `5:34:32.5`, `05 34 32.5` (one separator, used twice),
`5h34m32.5s` / `+22d00m52.5s` (all lower or all upper case), `5.575`; leading and trailing whitespace
is ignored. Minutes and seconds `>= 60` are rejected, never rolled over, and the total is range-checked
by us (RA [0, 24), Dec [-90, 90]). Keep the patterns inside what Python `re`, JS `RegExp` and Pydantic's Rust regex engine share
(no inline flags, no named groups, no lookaround, no backreferences -- Pydantic v2 compiles `pattern=`
with Rust, so FastAPI `Query(pattern=...)` fails at schema build on a backreference); the
"same separator twice" rule is two alternatives.
Range belongs to `parse_angle`, not to the patterns.

## Conventions

### Activity flags (`common/activities.py`)

The `*Activities` enums are **shared across the unit, the spectrograph and control**, and their
members are numbered by `auto()`. The raw bitmask goes on the wire as `ComponentStatus.activities`,
alongside the names in `activities_verbal`. Two rules follow:

- **Add new members at the end.** Inserting one anywhere else renumbers every member after it, and
  any consumer comparing `activities` numerically silently starts reading a different flag.
- **Removing a member is a cross-repo change**, not a tidy-up — same renumbering, plus whatever
  read the flag. Check `MAST_control` and `MAST_gui` for numeric comparisons first; if a member has
  to go, consider replacing `auto()` with explicit powers of two in that enum so the question never
  arises again.

**Do not declare a flag before something sets it.** A member nobody starts reads, to anyone scanning
the enum, like a completion signal a consumer can wait on — and a waiter on it never returns. An
enum is also co-owned: a flag unused by the unit may be load-bearing for the spectrograph, so
"nothing sets it" has to be checked fleet-wide before concluding it is dead.

### `json_schema_extra` formatting
In `json_schema_extra` dicts on Pydantic model fields, put one key-value entry per line, and never wrap a `"tooltip": "..."` value across lines — keep the whole tooltip pair on a single line regardless of length (prevents auto-formatter line-wrapping of tooltip content).

### Syncing `common/` across checkouts

Each machine has **one** `common/` clone, shared by every project beside it in the flat
layout — there is no longer a separate copy per superproject. If you do have more than one
checkout (say a second workspace), they are independent clones of the same repository, so
after changing any file under a `common/`, apply the same change to (or re-sync) the others
so they don't diverge.

### Updating `common/`

```bash
git -C <top>/common pull
```

That is the whole procedure. There is no gitlink to bump, no `git submodule update --remote`,
and no detached-HEAD trap — the clone sits on `master` like any ordinary repository.

Two consequences worth remembering:

- **A pull updates every consumer on that machine at once**, since they all share the clone.
  There is no per-project pin.
- **A consumer can reference an API the local clone does not have yet**, and nothing reports
  it — the import simply fails at runtime. This has already happened once on a dev box: a
  `common/` 24 commits behind, against a `MAST_control/app.py` already using
  `configure_logging` / `get_logger`. If a consumer raises `ImportError` or `NameError` on a
  `common` symbol, check the clone is current before anything else. See MAST_common#34.

## Project-wide LLM guidance

Cross-repo LLM guidance for MAST lives in the **`mast-claude-config`** repo (`github.com/The-MAST-project/mast-claude-config`) — the overarching home for project-wide instructions (shared coding standards, team working-style, global environment facts), deployed into `~/.claude/` by its `setup.sh`. Keep repo-specific guidance in the per-repo `CLAUDE.md`; put genuinely cross-repo guidance there. See `mast-claude-config/CLAUDE.md` for what belongs where.

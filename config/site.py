from datetime import UTC, date, datetime

import astropy.units as u
from astroplan import Observer
from astropy.coordinates import EarthLocation
from astropy.time import Time
from pydantic import BaseModel, ConfigDict, model_validator

from common import iers_policy
from common.mast_logging import get_logger, observing_night_date
from common.models.constraints import TimeWindow

logger = get_logger(__name__)


class EnclosureLink(BaseModel):
    """Where to read an enclosure's state: the base URL of the HTTP API in front of its PLC, e.g.
    ``http://10.23.1.201/plc/104``.

    The API answers ``GET <api_url>/api/state`` (see `common.models.enclosure`). It is a read-only service
    on ocs-storage, not the PLC, which is reachable only over Modbus. A building with no link has no
    enclosure to read yet.
    """

    model_config = ConfigDict(extra="forbid")

    api_url: str

    @model_validator(mode="after")
    def _check(self):
        if not self.api_url.startswith(("http://", "https://")):
            raise ValueError(f"api_url must be an http(s) URL, got {self.api_url!r}")
        self.api_url = self.api_url.rstrip("/")
        return self


class Building(BaseModel):
    names: list[str]
    unit_ids: str | list[str]
    units: list[str] | None = None
    #: A building named `north` or `south` is an enclosure; this is how its state is read. Absent for one
    #: that is not built yet (and for any building that is not an enclosure).
    enclosure: EnclosureLink | None = None
    model_config = ConfigDict(extra="allow")

    @model_validator(mode="after")
    def validate_building(self):
        # self.unit_ids = normalize_unit_specifier(self.unit_ids)
        return self


class SunLimits(BaseModel):
    """The sun's elevation, in degrees, at which the observing night starts (dusk) and ends (dawn)."""

    dusk: float
    dawn: float


class Location(BaseModel):
    name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    elevation: float | None = None
    #: Not part of the `sites` document. `Config.get_sites()` fills it from the site's `safety`
    #: document (`sun_elevation.dusk` / `.dawn`), the one place those limits are kept. None when
    #: that document has none -- there is deliberately no default: the old -18 was applied silently.
    sun_limits: SunLimits | None = None


class Site(BaseModel):
    name: str
    project: str
    deployed_units: list[str] = []
    planned_units: list[str] = []
    #: Derived. `Config.get_sites()` fills it from the units' own `in_maintenance` flag. A list still
    #: stored in the `sites` document (the old home of this) is read as well, as a union, until the
    #: migration (`config.migrate_maintenance`) has removed it; a warning says so.
    units_in_maintenance: list[str] = []
    controller_host: str
    spec_host: str
    location: Location = Location()
    buildings: list[Building] = []
    unit_ids: str | list[str]

    def normalize_unit_specifier(self, spec) -> list[str]:
        ret = []
        specs = []
        if isinstance(spec, list):
            specs = spec
        elif isinstance(spec, str) and "," in spec:
            specs = spec.split(",")
        elif isinstance(spec, str) and "-" in spec:
            low, high = spec.split("-")
            if low.isdigit() and high.isdigit():
                for i in range(int(low), int(high) + 1):
                    specs.append(str(i))
        else:
            specs = [spec]

        for specifier in specs:
            if isinstance(specifier, int):
                ret.append(f"{self.project}{specifier:02}")
            else:
                if not specifier.startswith(self.project):
                    ret.append(f"{self.project}{int(specifier):02}" if specifier.isdigit() else f"{self.project}{specifier}")
                else:
                    ret.append(specifier)
        return ret

    @model_validator(mode="after")
    def validate_site(self):
        self.deployed_units = self.normalize_unit_specifier(self.deployed_units)
        self.planned_units = self.normalize_unit_specifier(self.planned_units)
        self.units_in_maintenance = self.normalize_unit_specifier(self.units_in_maintenance)
        self.unit_ids = self.normalize_unit_specifier(self.unit_ids)
        for building in self.buildings:
            building.units = self.normalize_unit_specifier(building.unit_ids)
        return self

        # "wheels": doc["wheels"],
        # "gratings": doc["gratings"],
        # "power_switch": doc["power_switch"],
        # "stage": doc["stage"],
        # "chiller": doc["chiller"],
        # "deepspec": doc["deepspec"],
        # "highspec": doc["highspec"],
        # "lamps": doc["lamps"],

    def sun_elevation(self, when: datetime) -> float:
        """The sun's elevation above the horizon at this site, in degrees, at `when`.

        Needs the site's coordinates (`ValueError` without them) and, like `observing_window`, the
        IERS policy, which it applies if the application has not.
        """
        if self.location.latitude is None or self.location.longitude is None:
            raise ValueError(f"site '{self.name}' has no latitude/longitude")
        if not iers_policy.is_configured():
            iers_policy.configure_astropy()
        observer = Observer(
            location=EarthLocation(
                lat=self.location.latitude * u.deg,  # type: ignore
                lon=self.location.longitude * u.deg,  # type: ignore
                height=(self.location.elevation or 0) * u.m,  # type: ignore
            )
        )
        return float(observer.sun_altaz(Time(when)).alt.deg)

    def observing_window(self, day: date | None = None) -> TimeWindow | None:
        """
        The dusk-to-dawn window of an observing night, or None without coordinates.

        `day` is an observing night, not a calendar date: the window is the first
        sunset after its 12:00 UTC anchor and the sunrise that follows.

        The default was `datetime.now(UTC).date()`, the calendar date, which is the
        night in progress only until 00:00 UTC. Past that -- 02:00-03:00 local, with
        hours of the run still to go -- it named the *next* night, so this returned a
        window starting the better part of a day out while the telescopes were
        observing. From 00:00 UTC to dawn, roughly the last 1.5 hours of an August
        night and 4 of a winter one, MAST_gui's session tile therefore reported the
        observatory idle (MAST_common#28).

        **This is the only frame transform in `common`, and therefore the only place that
        needs the IERS guard below.** Everything else here that touches astropy parses
        `Angle` strings, which needs no Earth-orientation data. (`fswatcher`'s `Observer` is
        `watchdog`'s, an unrelated name collision.)
        """
        if self.location.latitude is None or self.location.longitude is None:
            return None
        if self.location.sun_limits is None:
            logger.error(
                f"observing_window: site '{self.name}' has no sun limits; they come from the "
                f"'sun_elevation' entry (dusk, dawn) of the site's document in the 'safety' collection"
            )
            return None

        # Apply the IERS policy if the application has not. `sun_set_time` transforms the Sun
        # into the horizon frame, so it needs UT1-UTC, and astropy's default is to RAISE once
        # the table's predictions are more than 30 days old -- which is what stopped a mount
        # on 2026-10-01 (MAST_common#139). astroplan is reached by every `import
        # common.config`, so guarding this one function covers every MAST service at once,
        # whether or not its entry point remembered to call `configure_astropy()`.
        #
        # Idempotent, so it cannot fight that explicit call -- but loud when it has to act,
        # because the alternative is a service that is silently exposed until the night its
        # table ages out. `configure_astropy()` only (microseconds, in memory); deliberately
        # NOT `load_into_astropy()`, which parses ~20k rows and swaps a process-global table.
        # Asking for tonight's dusk time must not cost that. The guard's job is "nothing
        # raises"; accuracy is the lifespan's job.
        if not iers_policy.is_configured():
            logger.warning(
                "observing_window: the IERS policy was not applied by this application; "
                "applying it here. A service should call common.iers_policy.configure_astropy() "
                "from its app lifespan, before any coordinate transform."
            )
            iers_policy.configure_astropy()

        if day is None:
            day = observing_night_date(datetime.now(UTC))

        observer = Observer(
            location=EarthLocation(
                lat=self.location.latitude * u.deg,  # type: ignore
                lon=self.location.longitude * u.deg,  # type: ignore
                height=(self.location.elevation or 0) * u.m,  # type: ignore
            )
        )

        noon = Time(datetime(day.year, day.month, day.day, 12, 0, 0, tzinfo=UTC))

        dusk = observer.sun_set_time(
            noon,
            which="next",
            horizon=self.location.sun_limits.dusk * u.deg,  # type: ignore
        )
        dawn = observer.sun_rise_time(
            dusk,
            which="next",
            horizon=self.location.sun_limits.dawn * u.deg,  # type: ignore
        )

        assert isinstance(dusk, Time) and isinstance(dawn, Time)
        window_start = dusk.to_datetime(timezone=UTC)
        window_end = dawn.to_datetime(timezone=UTC)

        assert isinstance(window_start, datetime) and isinstance(window_end, datetime)
        return TimeWindow(start=window_start, end=window_end)

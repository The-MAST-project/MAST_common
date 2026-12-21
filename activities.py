import datetime
import socket
import threading
import time
from enum import IntFlag, auto

import humanfriendly

from common.mast_logging import get_logger
from common.notifications import CardUpdateSpec, Notifier, UiUpdateSpec
from common.utils import caller_name

# from src.common.utils import function_name

logger = get_logger(__name__)
hostname = socket.gethostname()

ActivitiesVerbal = list[str] | None


class Timing:
    start_time: datetime.datetime
    end_time: datetime.datetime
    duration: datetime.timedelta

    def __init__(self):
        self.start_time = datetime.datetime.now(datetime.UTC)
        # Duration is measured on the monotonic clock, not by subtracting the two
        # timestamps: an NTP step or a DST change between start and end would otherwise
        # skew it, and can make it negative. The timestamps stay for reporting; only the
        # elapsed measurement needs a clock that cannot move.
        self._start_monotonic = time.monotonic()

    def end(self):
        self.end_time = datetime.datetime.now(datetime.UTC)
        self.duration = datetime.timedelta(seconds=time.monotonic() - self._start_monotonic)


class Activity(IntFlag):
    Idle = 0


class Activities:
    """
    An activity consists of:
    * A flag bit (ON when the activity is in-progress, OFF when not)
    * A timing construct that monitors the start, end and duration of the activity

    The activity can be started, ended and checked if in-progress
    """

    Idle = 0

    def __init__(self):
        self.activities = Activity.Idle
        self.timings = {}
        self.details = {}
        self.data = {}
        self.lock = threading.Lock()

    @property
    def activities_type_to_component(self) -> str | None:
        """
        Converts an activity type to a component name
        :param activity_type:
        :return:
        """

        match type(self.activities).__name__:
            case "UnitActivities":
                return "unit"
            case "FocuserActivities":
                return "focuser"
            case "ImagerActivities":
                return "imager"
            case "CoverActivities":
                return "covers"
            case "MountActivities":
                return "mount"
            case "StageActivities":
                return "stage"
            case "DeepspecActivities":
                return "deepspec"
            case "HighspecActivities":
                return "highspec"
            case "PHD2Activities":
                return "phd2"
            case "GreatEyesActivities":
                return "greateyes"
            case "CalibrationLampActivities":
                return "calibration-lamp"
            case "QHYActivities":
                return "highspec"
            case "WheelActivities":
                return "wheel"
            case "NewtonActivities":
                return "highspec"
            case "SpecActivities":
                return "spec"
            case _:
                logger.error(f"Unknown activities type '{type(self.activities).__name__}'")
                return "unknown-component"

    @property
    def activities_type_to_notification_path(self) -> list[str]:
        """
        The path of this component's `activities_verbal` inside the status of the machine it runs on.

        A notification's cache path is `[site, ("unit",) hostname, *path]`, and the GUI walks `path`
        from the sender's own status (`UnitStatus`, `SpecStatus`) one attribute -- or, in a `dict`,
        one key -- at a time. So `path` is a real path into the status model, with no component name
        of its own at the top for the machine itself (`UnitActivities`, `SpecActivities`).
        A component that lives in a `dict` (`deepspec.cameras`, `wheels`) is found by its key.
        """

        match type(self.activities).__name__:
            case "UnitActivities" | "SpecActivities":
                return ["activities_verbal"]
            case "FocuserActivities":
                return ["focuser", "activities_verbal"]
            case "ImagerActivities":
                return ["imager", "activities_verbal"]
            case "CoverActivities":
                return ["covers", "activities_verbal"]
            case "MountActivities":
                return ["mount", "activities_verbal"]
            case "StageActivities":
                return ["stage", "activities_verbal"]
            case "DeepspecActivities":
                return ["deepspec", "activities_verbal"]
            case "HighspecActivities":
                return ["highspec", "activities_verbal"]
            case "PHD2Activities":
                return ["imager", "activities_verbal"]
            case "GreatEyesActivities":
                # DeepspecStatus.cameras: dict[band, GreateyesStatus]
                band = getattr(self, "band", None)
                if band:
                    return ["deepspec", "cameras", str(band), "activities_verbal"]
            case "QHYActivities" | "NewtonActivities":
                # HighspecStatus.camera_status: NewtonStatus | QHY600Status
                return ["highspec", "camera_status", "activities_verbal"]
            case "WheelActivities":
                # SpecStatus.wheels: dict[WheelNames, WheelStatus]
                wheel = getattr(self, "name", None)
                if wheel:
                    return ["wheels", str(wheel), "activities_verbal"]
            case "CalibrationLampActivities":
                # SpecStatus.lamps: dict[WheelNames, CalibrationLampStatus]
                lamp = getattr(self, "name", None)
                if lamp:
                    return ["lamps", str(lamp), "activities_verbal"]

        # No place in the status for these, so nothing can apply the notification to the cache.
        return ["unknown-component", "activities"]

    def start_activity(
        self,
        activity: IntFlag,
        existing_ok: bool = False,
        label: str | None = None,
        details: list[str] | None = None,
        data: dict | None = None,
    ):
        """
        Marks the start of an activity.
        :param activity:
        :param existing_ok: If already in progress don't create a new timing structure
        :param label: Optional label to prefix to log message
        :return:
        """
        if existing_ok and (self.activities & activity) != 0:
            return

        with self.lock:
            self.activities |= activity
        self.timings[activity] = Timing()
        info = ""
        if label:
            info += f"{label}: "
        info += f"started activity {activity.__repr__()}"
        if details:
            self.details[activity] = details
            info += f" details={details}"
        if data:
            self.data[activity] = data
        logger.info(info)

        details = self.details.get(activity, None)
        if details is not None and not isinstance(details, list):
            details = [str(details)]
        Notifier().ui_notification(
            UiUpdateSpec(
                path=self.activities_type_to_notification_path,
                value=self.activities_verbal,
                dom="badge",
                card=CardUpdateSpec(
                    component=self.activities_type_to_component,
                    type="start",
                    message=f"Started {activity._name_}",
                    details=details,
                    data=self.data.get(activity),
                ),
            )
        )

    def end_activity(self, activity: IntFlag, label: str | None = None):
        """
        Marks the end of an activity
        :param activity:
        :param label:
        :return:
        """
        if not self.is_active(activity):
            return
        with self.lock:
            self.activities &= ~activity

        if activity not in self.timings:
            logger.warning(f"Cannot end activity {activity}: timing not found.")
            return

        self.timings[activity].end()

        duration = humanfriendly.format_timespan(self.timings[activity].duration.total_seconds())

        label = label + ": " if label else ""
        info = f"{label}ended   activity {activity.__repr__()}"
        end_details = self.details.pop(activity, [])
        if not isinstance(end_details, list):
            logger.warning(f"Activity details for {activity.name} is not a list: {end_details} (from {caller_name()})")
            end_details = [str(end_details)]
        end_data = self.data.pop(activity, None)
        if end_details:
            info += f" details={end_details}"
        info += f", duration='{duration}'"
        logger.info(info)
        Notifier().ui_notification(
            UiUpdateSpec(
                path=self.activities_type_to_notification_path,
                value=self.activities_verbal,
                dom="badge",
                card=CardUpdateSpec(
                    component=self.activities_type_to_component,
                    type="end",
                    message=f"Ended {activity._name_}",
                    details=end_details,
                    duration=duration,
                    data=end_data,
                ),
            )
        )

    def is_active(self, activity):
        """
        Checks if an activity is active (in-progress)
        :param activity:
        :return:
        """
        with self.lock:
            bits = self.activities & activity
        return bits != 0

    def is_idle(self):
        """
        Checks if no activities are in-progress
        :return: True if no in-progress activities, False otherwise
        """
        with self.lock:
            idle = self.activities == 0
        return idle

    def await_activity_clear(self, activity: IntFlag, *, timeout: float, interval: float = 0.2) -> bool:
        """Wait, bounded, for `activity` to clear. True if it cleared, False if it timed out.

        On timeout the activity is **left set**, so the component still reports it in `status`
        and the caller can report the failure rather than hide it.
        """
        deadline = time.monotonic() + timeout
        while self.is_active(activity):
            if time.monotonic() >= deadline:
                logger.error(f"{caller_name()}: {activity!r} did not clear within {timeout} seconds")
                return False
            time.sleep(interval)
        return True

    def shutdown(self):
        pass

    @property
    def activities_verbal(self) -> ActivitiesVerbal:
        """
        Converts the activities IntFlag into a list of strings
        """
        if self.activities == 0:
            return None

        ret = self.activities.__repr__().rpartition(".")[2]
        ret = ret.partition(":")[0].split("|")
        return ret


class NewtonActivities(IntFlag):
    StartingUp = auto()
    ShuttingDown = auto()
    CoolingDown = auto()
    WarmingUp = auto()
    Acquiring = auto()
    Exposing = auto()
    ReadingOut = auto()
    Saving = auto()
    SettingParameters = auto()
    # At the end, per the rule above: auto() numbers by position, so inserting anywhere else
    # renumbers every member after it and any consumer comparing `activities` numerically
    # silently starts reading a different flag.
    Aborting = auto()
    # A set point given through `adjust_temperature`, until the camera reports it stabilized.
    # Not "busy": exposures are allowed meanwhile, so it stays out of `is_working`.
    AdjustingTemperature = auto()


class UnitActivities(IntFlag):
    Idle = 0
    AutofocusingPWI4 = auto()
    Autofocusing = auto()
    AutofocusAnalysis = auto()
    Calibrating = auto()  # umbrella: a /calibrate run is in progress
    PreGuiding = auto()  # getting ready for guiding
    Guiding = auto()
    StartingUp = auto()
    ShuttingDown = auto()
    Acquiring = auto()
    Positioning = auto()  # getting in position (e.g. for acquisition)
    Solving = auto()
    Correcting = auto()
    Dancing = auto()
    Exposing = auto()  # do_expose: the whole repeat series, not one frame
    # AFTER Exposing, deliberately. Both branches appended here and both claimed 8192;
    # Exposing keeps it because it is already on master and shared with MAST_control and
    # MAST_gui, where a renumbering would silently change what a numeric comparison means.
    # FluxMetering therefore moves 8192 -> 16384. Safe to move because it has never been on
    # master: the only records carrying it are engineering shakedown logs, and those name
    # the flag rather than printing the bare number.
    FluxMetering = auto()  # acquire_and_find_max_flux: spiralling for peak fibre throughput
    # AT THE END, per the rule above -- these were authored mid-enum, right after the
    # Calibrating umbrella, and a rebase onto master carried that position with them. That
    # shifted every member from PreGuiding on by three bits: 8192 stopped meaning Exposing
    # and started meaning Solving, which is precisely the silent renumbering the comment on
    # Exposing describes. Safe to place here instead: these flags have never been on master,
    # so nothing numeric has ever read them.
    CalibratingFocus = auto()
    CalibratingOpticalCenter = auto()
    CalibratingStage = auto()
    PoweringDown = auto()
    # Raised by Unit.abort(), ended by Unit.ontimer once nothing the abort reaches is still
    # running. Appended, per the rule above. Shutdown waits on it (opmode-design 5.3).
    Aborting = auto()
    # PUT /unit/focus_on_star: one isolated catalog star on the fibre pixel, then a
    # narrow-field HFD V-curve around it. Appended, per the rule above.
    FocusingOnStar = auto()
    # The plan umbrella: the unit works on behalf of `Unit.plan_id`, set by the first request
    # carrying it, and refuses state-changing requests for any other plan until an abort
    # releases it (plans/control_acquisition_design.md 6.6). Appended, per the rule above.
    ExecutingPlan = auto()
    # One stage of a control-coordinated synchronized dance (sync_dancing_design.md, the staged
    # API): raised before a `sync_dancing_start`/`_step`/`_end` endpoint answers and cleared when
    # that stage completes, so control can barrier on it across the participating units. Distinct
    # from `Dancing`, which the single-unit dance raises for the whole figure. Appended, per the
    # rule above. Abortable (see unit `_ABORTABLE_WORK`).
    SyncDancing = auto()


class ImagerActivities(IntFlag):
    Idle = 0
    CoolingDown = auto()
    WarmingUp = auto()
    Exposing = auto()
    ShuttingDown = auto()
    StartingUp = auto()
    ReadingOut = auto()
    Saving = auto()


class CoverActivities(IntFlag):
    Idle = 0
    Opening = auto()
    Closing = auto()
    StartingUp = auto()
    ShuttingDown = auto()
    Aborting = auto()


class FocuserActivities(IntFlag):
    Idle = 0
    Moving = auto()
    StartingUp = auto()
    ShuttingDown = auto()
    Aborting = auto()
    PoweringUp = auto()
    PoweringDown = auto()


class MountActivities(IntFlag):
    StartingUp = auto()
    ShuttingDown = auto()
    Slewing = auto()
    Parking = auto()
    Tracking = auto()
    FindingHome = auto()
    Dancing = auto()
    Moving = auto()
    Aborting = auto()
    PoweringUp = auto()
    PoweringDown = auto()


class StageActivities(IntFlag):
    Homing = auto()
    Moving = auto()
    StartingUp = auto()
    ShuttingDown = auto()
    Aborting = auto()
    Overheating = auto()


# The spectrograph's own activities are `common.spec.SpecActivities`. A second, unused
# `SpecActivities` lived here until 2026-10-26, with different members and numbers: importing
# it by mistake would decode the spectrograph's activity bitmask wrongly, without a word.


class DeepspecActivities(IntFlag):
    CoolingDown = auto()
    WarmingUp = auto()
    Acquiring = auto()
    Positioning = auto()


class HighspecActivities(IntFlag):
    CoolingDown = auto()
    WarmingUp = auto()
    Exposing = auto()
    AutoFocusing = auto()
    Positioning = auto()
    Acquiring = auto()


class PlanActivities(IntFlag):
    Idle = auto()
    Probing = auto()
    Dispatching = auto()
    Aborting = auto()
    WaitingForGuiding = auto()
    Exposing = auto()
    Executing = auto()
    WaitingForSpecDone = auto()


class BatchActivities(IntFlag):
    Idle = auto()
    Probing = auto()
    Dispatching = auto()
    Aborting = auto()
    WaitingForGuiding = auto()
    Exposing = auto()
    Executing = auto()
    WaitingForSpecDone = auto()


class PowerSwitchActivities(IntFlag):
    Idle = 0


class ControllerActivities(IntFlag):
    Idle = 0
    Controlling = auto()
    Executing = auto()
    StartingUp = auto()
    ShuttingDown = auto()


class ControlledUnitActivities(IntFlag):
    Idle = 0


class GreatEyesActivities(IntFlag):
    CoolingDown = auto()
    WarmingUp = auto()
    AdjustingTemperature = auto()
    Acquiring = auto()
    Exposing = auto()
    ReadingOut = auto()
    Saving = auto()
    StartingUp = auto()
    ShuttingDown = auto()
    SettingParameters = auto()
    Probing = auto()
    StoppingMeasurement = auto()
    # Appended, not inserted -- see NewtonActivities.Aborting. Distinct from
    # StoppingMeasurement, which is the SDK's own stop of an ongoing measurement: Aborting
    # spans the operator's request, and outlives that stop when a readout is already in
    # flight and has to be discarded.
    Aborting = auto()


class CalibrationLampActivities(IntFlag):
    Idle = 0
    On = auto()  # the lamp is lit; set and ended by CalibrationLamp.on_or_off


if __name__ == "__main__":
    a = Activities()
    a.start_activity(UnitActivities.Dancing, details=["foxtrot"])
    import time

    time.sleep(2)
    a.end_activity(UnitActivities.Dancing)

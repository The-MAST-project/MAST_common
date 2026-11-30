import asyncio
import re
import socket
import ssl
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from threading import Lock
from typing import Any, ClassVar

import httpx
import humanfriendly

from common.canonical import CanonicalResponse
from common.config import Config
from common.config.local import load_local_config
from common.config.site import Site
from common.const import Const
from common.mast_logging import get_logger
from common.utils import function_name

logger = get_logger(__name__)


def resolve_site(site_name: str | None) -> Site:
    """The `Site` named `site_name`, or the local site when no name is given.

    Raises `ValueError` naming the offender, rather than leaving the caller with a bare
    `IndexError`/`AssertionError` that says nothing about which site was wanted.
    """
    if not site_name:
        site = Config().local_site
        if site is None:
            raise ValueError(f"no site named '{Config().local.site}' (from the config file) in the 'sites' collection")
        return site

    sites = Config().get_sites()
    site = next((s for s in sites if s.name == site_name), None)
    if site is None:
        raise ValueError(f"unknown site '{site_name}', known sites: {[s.name for s in sites]}")
    return site


class ApiDomain(Enum):
    Unit = auto()
    Spec = auto()
    Control = auto()
    Safety = auto()


api_devices = {
    ApiDomain.Unit: ["mount", "focuser", "camera", "stage", "covers"],
    ApiDomain.Spec: [],
}


class ApiResponse:
    """
    Converts a hierarchical dictionary (received as an API response) into a hierarchical object
    """

    def __init__(self, dictionary: dict):
        for key, value in dictionary.items():
            if isinstance(value, dict):
                value = ApiResponse(value)
            elif isinstance(value, list):
                # Convert each item in the list if it's a dictionary
                value = [ApiResponse(item) if isinstance(item, dict) else item for item in value]
            setattr(self, key, value)

    def __repr__(self):
        attrs = ", ".join(f"{key}={value!r}" for key, value in self.__dict__.items())
        return f"{self.__class__.__name__}({attrs})"


MAST_CA_CERT = """
-----BEGIN CERTIFICATE-----
MIIFQTCCAymgAwIBAgIUAibXsKQFz88XDohuDGOhYKKFVKUwDQYJKoZIhvcNAQEL
BQAwMDEWMBQGA1UEAwwNTUFTVCBMb2NhbCBDQTEWMBQGA1UECgwNV2Vpem1hbm4g
TUFTVDAeFw0yNjA4MTEwODExMTdaFw0zNjA4MDgwODExMTdaMDAxFjAUBgNVBAMM
DU1BU1QgTG9jYWwgQ0ExFjAUBgNVBAoMDVdlaXptYW5uIE1BU1QwggIiMA0GCSqG
SIb3DQEBAQUAA4ICDwAwggIKAoICAQCjmT20s1en89HTbsROQYx+6GqHrQWW4d9M
K1ri/kph+OsghBW0ZwsOASC5h6Y9S4IHCZSnX7GGce0BEfqeCw0XPv/nJSf5PrTG
al8TjzjBfPk3sSisdqa5eqy96a2P7B3FmFxjCxjpe4OKfK2A2pB0yWGsWsYMAS9z
mzks8vEs9nXytKhF8mF6AHWoKs5FQ7yAW+fX46AnsgRpzSSXvbOygiFaj+TlVzUv
/5oykM/rsQFguxdDTqid5ykuLZxb8EpDMG5wBy0bL9iCM1K1rN8v2PEpd5G0tSBs
+nAerAYl88N0iXhOtUjp9ntNNEflExVzPLUbaTrBZ3Z4X2lpK+Y7JprxyznedfjW
CQlXLxhIBo3MeeFBi0JTDsf5V/VMfEF11qvsb5x44PKxV/bAV3I9LpsjOmeV3vtn
nBt09DnrqUjxKGZMee+2xWAjCv/sVZpVxa2UISG9aVMpSm6IUM/SWyopIztJzv05
rX0dvoYO1joeI3UEquuDJFpLcZjea+sNA1VQm6ri9XOjLwkprCaC7ald/1hSO+2W
tLXi31lu1gz47fSkyOyE6gbljbxyKoWHre1YT4PfOT3rRmOG0EybP+43ruS2Tl7y
l5hTeeZjFWyF/9Mtn5TqRtKvzGAfv/dokmIsklS5oOWhGt+ghEempYsBYWtBPfE7
KuykddDEXwIDAQABo1MwUTAdBgNVHQ4EFgQUYSCCKOOK90o+16qp0CFxW+T9FKcw
HwYDVR0jBBgwFoAUYSCCKOOK90o+16qp0CFxW+T9FKcwDwYDVR0TAQH/BAUwAwEB
/zANBgkqhkiG9w0BAQsFAAOCAgEAMaSMOA03VzjqIN2LfBzGg+IJpBi4XoBiO538
8iMUPeVayzD5EILVO3VEpvgd/r6mZmm4w09bz/lhukvmvZsZs/LTanuvYLIp31gd
7u13QEZbuBUy6EIhUPZDz1MTdzS0qwUHWr8/jWZMdy+A35eGH/s5dhY0TyEFrkTe
QcPDywLShE4Vtuf/XF8HoWFDv+MrtaefdOroFKkr66Ul/alHT1aDrD4Gxd2ZslK2
4HtEzgVif9vOrMjlboaiufhieHrw8cPXOjKpcOaexqsIJQEgU9AsiRPODZ+XQJLO
PFq9Qhy7X7ZsvYJdF+3Q8DI/47qaTx/si9EPoAr+fZS++g0/TO4C6+WBzTgZ/Cdd
h4jsmWOolEjM4dgOVCwzc/0mT7rQ/M12Vj2fcL2hZ6Id+Sm8W7Ckl4sOk1LwRSCh
TL/gZ3tps5vsUZbd1nzv9wKbAccYnrmMzP6tvUrHkZ21I8eTRnaKa95WVp+XsmQD
QjRUrTwDV4L7UG0U2V83yJpa+dlmQH32xLuMU0RiqkKh462nX4nSmKHcFIcFMvqR
5ySfWGlf2lWjJc/PhTAA574pyxH85WowS9Bkz2wCNrEszqnDMAfgbQYtrNZdwOHt
ZsZVqo+qU53DXBiUqEOQJo5ExGEdOIyJvU0fcL8z4Z+rD5W5/w1XLv939drkOYUC
yVF4JPw=
-----END CERTIFICATE-----
"""


class BaseApi:
    """
    Creates an API interface to a MAST entity living on a remote host.

    Parameters:
     - hostname Optional[str]: host name
     - ipaddr Optional[str]:  IPv4 address
     - device Optional[str]: A specific device.  If not specified, either 'spec' or 'unit' will be accessed
     - domain: ApiDomain: selects a Unit, Spec or Controller

    Examples:
        - spec = BaseApi(hostname='spec')
        - focuser01 = BaseApi(hostname='mast01', device='focuser')
        - unit17 = BaseApi(hostname='mast17')

    """

    TIMEOUT: float = 20

    def __init__(  # noqa: C901
        self,
        hostname: str | None = None,
        ipaddr: str | None = None,
        port: int | None = 8000,
        domain: ApiDomain | None = None,
        device: str | None = None,
        timeout: float | None = TIMEOUT,
    ):
        if hostname is None and ipaddr is None:
            raise ValueError("both 'hostname' and 'ipaddr' are None")

        if ipaddr is None and hostname is not None:
            if socket.gethostname() == hostname:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.connect(("10.255.255.255", 1))  # any routable address, no traffic sent
                    ipaddr = s.getsockname()[0]
            else:
                ipaddr = socket.gethostbyname(hostname)

        if ipaddr is not None and domain is None:
            raise ValueError("if 'ipaddr' is provided a 'domain' must be provided as well")

        domain_base = None

        if ipaddr is not None:
            self.domain = domain
            self.ipaddr = ipaddr
            domain_base = ""

            match domain:
                case ApiDomain.Safety:
                    pass
                case ApiDomain.Unit:
                    domain_base = Const.BASE_UNIT_PATH
                case ApiDomain.Spec:
                    domain_base = Const.BASE_SPEC_PATH
                case ApiDomain.Control:
                    domain_base = Const.BASE_CONTROL_PATH
        else:
            if hostname is None:
                raise ValueError("if 'ipaddr' is None, 'hostname' must be provided")

            if hostname.endswith("-spec"):
                self.domain = ApiDomain.Spec
                domain_base = Const.BASE_SPEC_PATH
            elif hostname.endswith("-control"):
                self.domain = ApiDomain.Control
                domain_base = Const.BASE_CONTROL_PATH
            else:
                mast_pattern = re.compile(r"^mast(0[1-9]|1[0-9]|20|w)$")
                if mast_pattern.match(hostname):
                    self.domain = ApiDomain.Unit
                    domain_base = Const.BASE_UNIT_PATH

            self.hostname = hostname
            try:
                self.ipaddr = socket.gethostbyname(hostname)
            except socket.gaierror:
                try:
                    self.ipaddr = socket.gethostbyname(hostname + "." + load_local_config().domain)
                except socket.gaierror as err:
                    raise ValueError(f"cannot get 'ipaddr' for {hostname=}") from err

        if self.ipaddr is not None and hostname is None:
            try:
                hostname = socket.gethostbyaddr(self.ipaddr)[0]
                self.hostname = hostname
            except socket.herror:
                self.hostname = None

        self.hostname = hostname
        self.base_url = f"http://{self.ipaddr}:{port}{domain_base}"
        if device:
            if self.domain is None:
                raise ValueError("domain cannot be None when device is specified")
            if device in api_devices[self.domain]:
                self.base_url += f"/{device}"
            else:
                raise Exception(f"bad {device=} for domain {self.domain}, allowed: {api_devices[self.domain]}")

        self.detected = False
        self.timeout = timeout
        self.errors = []

        self.ssl_ctx = ssl.create_default_context()
        self.ssl_ctx.load_verify_locations(cadata=MAST_CA_CERT)

    @property
    def operational(self) -> bool:
        return len(self.errors) == 0

    async def get(self, method: str, params: dict | None = None, timeout: float | None = None):
        url = f"{self.base_url}/{method}"
        op = f"{self.__class__.__name__}.get(hostname='{self.hostname}', {url=}, params={params})"
        self.errors = []
        timeout = timeout or self.timeout
        # logger.debug(op)
        async with httpx.AsyncClient(trust_env=False, verify=self.ssl_ctx) as client:
            try:
                response = await client.get(url=url, params=params, timeout=timeout)

            except httpx.TimeoutException:
                self.errors.append(f"{op}: timeout after {timeout} seconds")
                self.detected = False
                return CanonicalResponse(errors=self.errors)

            except httpx.HTTPError as e:
                self.errors.append(f"{op}: exception: {e}")
                self.detected = False
                return CanonicalResponse(errors=self.errors)

        return self._common_get_put(response)

    async def put(
        self,
        method: str,
        params: dict | None = None,
        data: dict | None = None,
        json: dict | None = None,
        timeout: float | None = None,
    ):
        url = f"{self.base_url}/{method}"
        op = f"{self.__class__.__name__}.put(hostname='{self.hostname}', {url=}, params={params}, data={data}, json={json})"
        self.errors = []
        timeout = timeout or self.timeout
        # logger.debug(op)
        async with httpx.AsyncClient(trust_env=False, verify=self.ssl_ctx) as client:
            try:
                response = await client.put(
                    url=f"{self.base_url}/{method}",
                    headers={"Content-Type": "application/json"},
                    params=params,
                    data=data,
                    json=json,
                    timeout=timeout,
                )
            except httpx.TimeoutException:
                self.append_error(f"{op}: timeout after {timeout} seconds, {url=}")
                self.detected = False
                return CanonicalResponse(errors=self.errors)

            except httpx.HTTPError as e:
                self.append_error(f"{op}: exception: {e}")
                self.detected = False
                return CanonicalResponse(errors=self.errors)

        return self._common_get_put(response)

    def append_error(self, err: str):
        self.errors.append(err)
        # logger.error(err)

    def _handle_canonical_response(self, canonical_response, op):
        if hasattr(canonical_response, "exception") and canonical_response.exception is not None:
            e = canonical_response.exception
            self.append_error(f"{op}: Remote Exception     type: {e.type}")
            self.append_error(f"{op}: Remote Exception  message: {e.message}")
            for arg in e.args:
                self.append_error(f"{op}: Remote Exception      arg: {arg}")
            if e.traceback:
                for line in e.traceback.split("\n"):
                    self.append_error(f"{op}: Remote Exception traceback: {line}")
                return None

        if hasattr(canonical_response, "errors") and canonical_response.errors is not None:
            for err in canonical_response.errors:
                self.append_error(err)
            return None

        if hasattr(canonical_response, "value") and canonical_response.value is not None:
            return canonical_response.value

        self.append_error(f"{op}: got a canonical response but fields " + "'exception', 'errors' and 'value' are all None")
        return None

    def _common_get_put(self, response: httpx.Response):
        value = None
        op = function_name()

        try:
            response.raise_for_status()
            response_dict = response.json()
            self.detected = True

            if "api_version" in response_dict and response_dict["api_version"] == "1.0":
                canonical_response = CanonicalResponse(**response_dict)
                value = self._handle_canonical_response(canonical_response, op)
                if value is None and self.errors:
                    return CanonicalResponse(errors=self.errors)
            else:
                value = response_dict
                logger.warning(f"{op}: received NON canonical response, returning it as 'value'")

        except httpx.HTTPStatusError as e:
            self.append_error(f"HTTP error (url={e.request.url}): {e.response.status_code} - {e.response.text}")
            return CanonicalResponse(errors=self.errors)
        except httpx.RequestError as e:
            self.append_error(f"{op}: Request error (url={e.request.url}): {e}")
            return CanonicalResponse(errors=self.errors)
        except ValueError as e:
            # Everything left in this body that can fail does so as a ValueError:
            # response.json() raises JSONDecodeError and CanonicalResponse(**...) raises
            # pydantic ValidationError, both of which derive from it. httpx failures are
            # taken by the two clauses above.
            self.append_error(f"{op}: An error occurred: {e}")
            return CanonicalResponse(errors=self.errors)

        self.detected = True
        return CanonicalResponse(value=value)


class UnitApi(BaseApi):
    """One instance per unit, keyed on the unit's name (or its `ipaddr`).

    `UnitApi(hostname="mast03")` is the same object wherever it is built, and a different
    one from `UnitApi(hostname="mast04")`. This used to be a single process-wide instance,
    like `SpecApi` and `ControllerApi`, so every call after the first was silently answered
    by the first unit's API: control's status cache polled one unit for all of them.

    Instances are shared between threads, so read a call's errors from the
    `CanonicalResponse` it returns, not from `self.errors`, which the next call resets.
    """

    _instances: ClassVar[dict[str, "UnitApi"]] = {}
    _instances_lock: ClassVar[Lock] = Lock()

    def __new__(cls, hostname: str | None = None, ipaddr: str | None = None):
        key = hostname or ipaddr
        if key is None:
            raise ValueError("UnitApi needs the unit's name ('hostname') or its 'ipaddr'")
        with cls._instances_lock:
            instance = cls._instances.get(key)
            if instance is None:
                instance = super().__new__(cls)
                instance._initialized = False
                cls._instances[key] = instance
            return instance

    def __init__(self, hostname: str | None = None, ipaddr: str | None = None):
        if self._initialized:
            return

        super().__init__(hostname=hostname, ipaddr=ipaddr, domain=ApiDomain.Unit)
        self._initialized = True


class SpecApi(BaseApi):
    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, site_name: str | None = None):
        if self._initialized:
            return

        site = resolve_site(site_name)

        service_conf = Config().get_service(service_name="spec")
        if service_conf is None:
            logger.error("Spec service configuration not found")
            return
        port = service_conf.port
        super().__init__(hostname=site.spec_host, port=port, domain=ApiDomain.Spec)
        self._initialized = True


class ControllerApi(BaseApi):
    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, site_name: str | None = None):
        if self._initialized:
            return

        site = resolve_site(site_name)

        service_conf = Config().get_service(service_name="control")
        if service_conf is None:
            logger.error("Control service configuration not found")
            return
        port = service_conf.port
        super().__init__(hostname=site.controller_host, port=port, domain=ApiDomain.Control)
        self._initialized = True


class NotificationApi(BaseApi):
    """
    Sends notifications to the controller via the nginx-proxied HTTPS URL,
    rather than the direct internal IP:port used by ControllerApi.
    """

    _instance = None
    _initialized = False
    NOTIFICATION_TIMEOUT = 2.0

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = object.__new__(cls)
        return cls._instance

    def __init__(self, site_name: str | None = None):
        if self._initialized:
            return
        site = resolve_site(site_name)

        service_conf = Config().get_service(service_name="control")
        if service_conf is None:
            logger.error("Control service configuration not found")
            return
        port = service_conf.port

        controller_fqdn = f"{site.controller_host}.{load_local_config().domain}"
        self.errors = []
        self.detected = False
        self.hostname = site.controller_host
        self.ipaddr = None
        self.domain = ApiDomain.Control
        super().__init__(
            hostname=site.controller_host, port=port, domain=ApiDomain.Control, timeout=self.NOTIFICATION_TIMEOUT
        )
        self.base_url = f"https://{controller_fqdn}/mast-backend/{Const.BASE_CONTROL_PATH}"
        self._initialized = True


class SafetyApi(BaseApi):
    """MAST_control's safety verdict: `<control>/safety/...`. Every method gives the endpoint's `value`, or
    None with the reason in `errors` -- so `if not await api.is_safe()` reads a failure as not safe.

    For the raw weather readings, which carry no verdict, see `RawSafetyApi`.
    """

    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, site_name: str | None = None):
        if self._initialized:
            return

        site = resolve_site(site_name)

        service_conf = Config().get_service(service_name="control")
        if service_conf is None:
            logger.error("Control service configuration not found")
            return
        super().__init__(hostname=site.controller_host, port=service_conf.port, domain=ApiDomain.Control)
        self.base_url += "/safety"
        self._initialized = True

    async def _value(self, method: str) -> Any:
        response = await self.get(method)
        if response.failed:
            return None  # the reasons are in `errors`
        if response.value is None:
            self.errors = [f"SafetyApi.{method}: no value in the response"]
        return response.value

    async def is_safe(self) -> bool | None:
        """Whether it is safe; None if control could not be asked."""
        return await self._value("is_safe")

    async def why_not_safe(self) -> list[str] | None:
        """The reasons it is not safe, `<sensor>: <reason>` -- empty when it is safe."""
        return await self._value("why_not_safe")

    async def config(self) -> dict | None:
        """The `safety` document `Config()` holds on the controller; `{}` when there is none."""
        return await self._value("config")

    async def enabled_sensors(self) -> list[str] | None:
        """The names of the sensors that count (the enabled ones)."""
        return await self._value("enabled_sensors")

    async def all_sensors(self) -> list[str] | None:
        """The names of every configured sensor, enabled or not."""
        return await self._value("all_sensors")

    async def sensor(self, name: str) -> dict | None:
        """One sensor: `name`, `state`, `safe`, `window_s`, `wait_s`, `readings`, `why_not_safe`, ..."""
        return await self._value(f"sensor/{name}")

    async def status(self) -> dict | None:
        """The verdict and each sensor's stabilization progress."""
        return await self._value("status")


class RawSafetyApi:
    """The observatory's weather data service: raw sensor values, and no verdict.

    The verdict -- `is_safe`, why not, each sensor's state -- is MAST_control's, asked through `SafetyApi`.
    """

    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(
        self,
        ipaddr: str | None = "10.23.1.25",
        port: int | None = 80,
        timeout: float | None = 0.5,
    ):
        if self._initialized:
            return

        self.ipaddr = ipaddr
        self.port = port
        self.timeout = timeout
        self.errors: list[str] = []
        self.detected = False
        self.base_url = "/observatory/data/api"

        self._initialized = True

    def append_error(self, err: str):
        self.errors.append(err)

    async def _fetch(self, path: str, op: str, timeout: float | None) -> dict | None:
        """GET ``path`` under the data API as a JSON object, or None with the reason in `errors`."""
        url = f"http://{self.ipaddr}:{self.port}{self.base_url}/{path}"
        self.errors = []
        timeout = timeout or self.timeout
        async with httpx.AsyncClient(trust_env=False) as client:
            try:
                response = await client.get(url=url, timeout=timeout)
                response.raise_for_status()
            except httpx.TimeoutException:
                self.append_error(f"{op}({url=}): timeout after {timeout} seconds")
                self.detected = False
                return None
            except httpx.HTTPStatusError as e:
                # A wrong device or sensor name is a 404 whose body says what was tried.
                self.append_error(f"{op}({url=}): HTTP {e.response.status_code} - {e.response.text[:300]}")
                self.detected = True
                return None
            except httpx.HTTPError as e:
                self.append_error(f"{op}({url=}): {e}")
                self.detected = False
                return None
        self.detected = True

        try:
            body = response.json()
        except ValueError as e:  # JSONDecodeError
            self.append_error(f"{op}({url=}): malformed response: {e!r} [{response.text[:300]}]")
            return None
        if not isinstance(body, dict):
            self.append_error(f"{op}({url=}): not a JSON object [{response.text[:300]}]")
            return None
        return body

    async def get(self, device: str, sensor: str, timeout: float | None = None) -> tuple[float, timedelta] | None:
        """One sensor of one station: ``(value, age)``, or None with the reason in `errors`.

        The service answers ``{"device_uid", "sensor_id", "data": {"timestamp", "value", ...}}``,
        not a `CanonicalResponse`. ``timestamp`` is epoch seconds and ``value`` a number, both
        as strings. The age is against this machine's clock, so it includes any skew between
        the two.
        """
        op = f"RawSafetyApi.get({device=}, {sensor=})"
        body = await self._fetch(f"device/{device}/sensor/{sensor}", op, timeout)
        if body is None:
            return None

        data = body.get("data")
        if not isinstance(data, dict):
            self.append_error(f"{op}: no 'data' in response [{str(body)[:300]}]")
            return None
        for key in ("value", "timestamp"):
            if key not in data:
                self.append_error(f"{op}: no '{key}' in response [{data}]")
                return None
        try:
            value = float(data["value"])
            taken = datetime.fromtimestamp(float(data["timestamp"]), tz=UTC)
        except (ValueError, TypeError) as e:
            self.append_error(f"{op}: malformed value or timestamp: {e!r} [{data}]")
            return None

        return value, datetime.now(UTC) - taken

    async def sensors(self, device: str, timeout: float | None = None) -> dict[str, dict] | None:
        """Every sensor of one station, by name -- each ``{"timestamp", "sensor_type",
        "sensor_unit", "value"}`` as the service gives it -- or None with the reason in `errors`.
        `/devices` lists the stations."""
        op = f"RawSafetyApi.sensors({device=})"
        body = await self._fetch(f"device/{device}/sensors", op, timeout)
        if body is None:
            return None
        sensors = body.get("sensors")
        if not isinstance(sensors, dict):
            self.append_error(f"{op}: no 'sensors' in response [{str(body)[:300]}]")
            return None
        return sensors


def test_bogus_unit_api():
    try:
        unit = BaseApi(hostname="mast01")
        response = unit.get("status")
        if response:
            print(f"unit.status(): {response=}")
    except Exception as e:  # noqa: BLE001 -- demo entry point: report whatever went wrong
        logger.error(f"Error accessing unit API: {e}")

    try:
        focuser = BaseApi(hostname="mast01", device="focuser")
        response = focuser.get("status")
        if response:
            print(f"focuser.status(): {response=}")
    except Exception as e:  # noqa: BLE001 -- demo entry point: report whatever went wrong
        logger.error(f"Error accessing unit API: {e}")

    try:
        BaseApi(hostname="mast01", device="screwdriver")
    except Exception as ex:  # noqa: BLE001 -- demo entry point: report whatever went wrong
        print(f"exception: {ex}")


def test_safety_wind_speed():
    safety = RawSafetyApi(ipaddr="10.23.1.25", port=80, timeout=10)
    result = asyncio.run(safety.get(device="davis", sensor="wind_speed"))
    if result is None:
        logger.error(f"Error accessing safety API: {safety.errors}")
        return
    wind_speed, age = result
    print(f"{wind_speed=}, age='{humanfriendly.format_timespan(age.total_seconds())}'")


def test_safety_sensors():
    safety = RawSafetyApi(ipaddr="10.23.1.25", port=80, timeout=10)
    sensors = asyncio.run(safety.sensors(device="davis"))
    if sensors is None:
        logger.error(f"Error accessing safety API: {safety.errors}")
        return
    for name, reading in sorted(sensors.items()):
        age = datetime.now(UTC) - datetime.fromtimestamp(float(reading["timestamp"]), tz=UTC)
        print(
            f"{name:28} {reading['value']:>22} {reading.get('sensor_unit', ''):8} "
            f"age={humanfriendly.format_timespan(age.total_seconds())}"
        )


if __name__ == "__main__":
    test_safety_sensors()


class RamdiskRestartAnswer(Enum):
    """What the supervisor said to ``PUT /ramdisk/restart`` (plans/filing-areas-design.md 8.1)."""

    RESTORED = 200  # D: is writable again, indexes present
    IN_PROGRESS = 202  # a restart is running; ask again for its outcome
    HEALTHY = 409  # D: was writable: nothing was done
    FAILED = 502  # this revival did not bring D: back; the supervisor keeps reviving on its own probe
    GIVING_UP = 503  # too many failed revivals within the hour
    NO_ANSWER = 0  # no supervisor listening, a timeout, or an answer this client does not know


class SupervisorApi:
    """The local supervisor's action routes -- ``127.0.0.1`` only, plain HTTP.

    Not a `BaseApi`: those address a remote host by name over TLS and fold the HTTP status
    into a `CanonicalResponse`, while here the status IS the answer (restored / in progress /
    healthy / giving up), and the listener is this machine's loopback by design.
    Synchronous: its callers are `Filer`'s background threads, never the event loop.
    """

    TIMEOUT: float = 10.0

    def __init__(self, port: int = Const.SUPERVISOR_ACTIONS_PORT, timeout: float = TIMEOUT):
        self.base_url = f"http://127.0.0.1:{port}{Const.BASE_SUPERVISOR_PATH}"
        self.timeout = timeout

    def restart_ramdisk(self, requested_by: str) -> tuple[RamdiskRestartAnswer, str]:
        """Ask for the RAM disk to be revived. The supervisor checks for itself before
        acting: a request is a hint, and a healthy D: is answered HEALTHY and left alone.
        ``requested_by`` is what the supervisor's status reports as having asked."""
        try:
            with httpx.Client(trust_env=False, timeout=self.timeout) as client:
                response = client.put(f"{self.base_url}/ramdisk/restart", params={"requested_by": requested_by})
        except httpx.HTTPError as e:
            return RamdiskRestartAnswer.NO_ANSWER, f"no answer from the supervisor: {e!r}"
        try:
            answer = RamdiskRestartAnswer(response.status_code)
        except ValueError:
            return RamdiskRestartAnswer.NO_ANSWER, f"unexpected HTTP {response.status_code}: {response.text[:200]}"
        return answer, response.text[:200]

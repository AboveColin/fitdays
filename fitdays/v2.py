"""
Async client for the Fitdays 2.0 cloud (``eu-api``/``us-api``/``cn-api.fitdays.com``).

The Fitdays 2.0 app (still package ``cn.fitdays.fitdays``) moves an account to
a new backend with ``/api/app/...`` paths and ``X-Wl-*`` headers. After the
move, the legacy cloud either answers ``code 11052`` or keeps answering without
any new weigh-in. This client speaks the new protocol and returns the same
models as :class:`~fitdays.FitdaysClient`.

The protocol comes from the measurements in HA-Fitdays issue #11 (China and US
accounts, app 2.0.4, 2026-11-30). Two of its rules shape this client:

* **One session per account.** A login signs the phone app out, and a login
  in the phone app invalidates this client's tokens. The client therefore
  never logs in on its own. It renews the access token with the refresh
  token, and when the server rejects the refresh token it raises
  :class:`~fitdays.FitdaysAuthError` so the caller can ask the user.
* **Refresh tokens rotate.** Each refresh returns a new refresh token and
  invalidates the old one, so ``token_updated`` must store the session every
  time it fires.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Union

import aiohttp

from .constants import (
    DEFAULT_COUNTRY,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_LANGUAGE,
    DEFAULT_TIMEOUT,
    DEVICE_MODEL,
    SUCCESS_CODE,
    V2_ACCESS_TOKEN_INVALID_CODE,
    V2_ACCESS_TOKEN_RENEW_MARGIN,
    V2_ACCOUNT_NOT_FOUND_CODE,
    V2_API_BASES,
    V2_APP_NAME,
    V2_APP_VERSION,
    V2_COUNTRY_REGIONS,
    V2_DEFAULT_REGION,
    V2_DEFAULT_TIMEZONE,
    V2_MISSING_PARAMETER_CODE,
    V2_PACKAGE_NAME,
    V2_PAGE_SIZE,
    V2_REFRESH_TOKEN_INVALID_CODE,
    V2_USER_AGENT,
)
from .exceptions import (
    FitdaysAPIError,
    FitdaysAuthError,
    FitdaysNetworkError,
    FitdaysValidationError,
)
from .models import (
    BodyCircumference,
    Measurement,
    ScaleDevice,
    SyncResult,
    UserProfile,
    V2Session,
)
from .signing import hash_password, md5_upper, new_client_id

_LOGGER = logging.getLogger(__name__)

V2TokenUpdatedCallback = Callable[[V2Session], Union[None, Awaitable[None]]]

LOGIN_PATH = "/api/app/account/login"
REFRESH_PATH = "/api/token/refreshAccessToken"
WEIGHT_RECORDS_PATH = "/api/app/module/weight/measureRecord/getList"
PROFILES_PATH = "/api/app/account/user/getList"
DEVICES_PATH = "/api/app/device/getList"
CIRCUMFERENCES_PATH = "/api/app/module/bodyCirc/measureRecord/getList"

#: Extra fields for the weigh-in list. The server adds them to the default
#: row, so one paged call returns every weigh-in with its body composition.
WEIGHT_RECORD_FIELDS = ["recordId", "bodyCompositionInfo", "hrInfo"]


def v2_password_hash(plaintext: str) -> str:
    """``MD5_upper(MD5_upper(password))``, the 2.0 login digest."""
    return md5_upper(md5_upper(plaintext))


def v2_region_order(country: str) -> list[str]:
    """
    The regions a login tries, the country's home region first.

    The server answers ``code 20001`` for an account that lives in another
    region, so the login moves on to the next one.
    """
    home = V2_COUNTRY_REGIONS.get((country or "").upper(), V2_DEFAULT_REGION)
    return [home] + [region for region in V2_API_BASES if region != home]


def v2_headers(
    *,
    client_id: str,
    country: str = DEFAULT_COUNTRY,
    language: str = DEFAULT_LANGUAGE,
    timezone: str = V2_DEFAULT_TIMEZONE,
    device_model: str = DEVICE_MODEL,
    access_token: str = "",
) -> dict[str, str]:
    """The headers every 2.0 request carries. The token only after login."""
    headers = {
        "Content-Type": "application/json",
        "User-Agent": V2_USER_AGENT,
        "X-Wl-App": V2_APP_NAME,
        "X-Wl-App-Ver": V2_APP_VERSION,
        "X-Wl-App-Package": V2_PACKAGE_NAME,
        "X-Wl-Device-Os": "android",
        "X-Wl-Device-Model": device_model,
        "X-Wl-Country": country or DEFAULT_COUNTRY,
        "X-Wl-Language": language or DEFAULT_LANGUAGE,
        "X-Wl-Timezone": timezone or V2_DEFAULT_TIMEZONE,
        "X-Wl-Client-Id": client_id,
    }
    if access_token:
        headers["X-Access-Token"] = access_token
    return headers


class FitdaysV2Client:
    """Talks to the Fitdays 2.0 cloud on behalf of one account."""

    def __init__(
        self,
        session: V2Session,
        *,
        http_session: Optional[aiohttp.ClientSession] = None,
        token_updated: Optional[V2TokenUpdatedCallback] = None,
        timeout: int = DEFAULT_TIMEOUT,
        device_model: str = DEVICE_MODEL,
    ):
        self.session = session
        self._http = http_session
        self._owns_http = http_session is None
        self._token_updated = token_updated
        self._timeout = timeout
        self._device_model = device_model
        self._refresh_lock = asyncio.Lock()

        if not session.country:
            session.country = DEFAULT_COUNTRY
        if not session.api_base:
            session.api_base = V2_API_BASES[v2_region_order(session.country)[0]]
        if not session.language:
            session.language = DEFAULT_LANGUAGE
        if not session.timezone:
            session.timezone = V2_DEFAULT_TIMEZONE
        if not session.client_id:
            session.client_id = new_client_id()

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------

    @classmethod
    async def login(
        cls,
        email: str,
        password: str,
        *,
        http_session: Optional[aiohttp.ClientSession] = None,
        token_updated: Optional[V2TokenUpdatedCallback] = None,
        country: str = DEFAULT_COUNTRY,
        language: str = DEFAULT_LANGUAGE,
        timezone: str = V2_DEFAULT_TIMEZONE,
        api_base: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        device_model: str = DEVICE_MODEL,
    ) -> "FitdaysV2Client":
        """
        Log in with email (or phone number) and password, and return a client.

        This signs the Fitdays phone app out of the account. Without
        ``api_base`` the login tries every region, the country's own first.
        The plaintext password is hashed here and not kept.
        """
        if not email or not password:
            raise FitdaysValidationError("email and password are required")

        client = cls(
            V2Session(
                email=email,
                api_base=api_base,
                country=country,
                language=language,
                timezone=timezone,
            ),
            http_session=http_session,
            token_updated=token_updated,
            timeout=timeout,
            device_model=device_model,
        )
        bases = [api_base] if api_base else [
            V2_API_BASES[region] for region in v2_region_order(country)
        ]
        try:
            await client._login_on_first_region(bases, password)
        except Exception:
            await client.aclose_if_owned()
            raise
        return client

    @classmethod
    def from_session(
        cls,
        session: Union[V2Session, dict[str, Any]],
        *,
        http_session: Optional[aiohttp.ClientSession] = None,
        token_updated: Optional[V2TokenUpdatedCallback] = None,
        timeout: int = DEFAULT_TIMEOUT,
        device_model: str = DEVICE_MODEL,
    ) -> "FitdaysV2Client":
        """Rebuild a client from a stored :class:`V2Session` (or its dict form)."""
        if isinstance(session, dict):
            session = V2Session.from_dict(session)
        if not session.access_token and not session.refresh_token:
            raise FitdaysValidationError("session needs an access token or a refresh token")
        return cls(
            session,
            http_session=http_session,
            token_updated=token_updated,
            timeout=timeout,
            device_model=device_model,
        )

    async def __aenter__(self) -> "FitdaysV2Client":
        return self

    async def __aexit__(self, *_exc_info: Any) -> None:
        await self.aclose_if_owned()

    async def aclose_if_owned(self) -> None:
        """Close the HTTP session, but only if this client created it."""
        if self._owns_http and self._http is not None and not self._http.closed:
            await self._http.close()
        if self._owns_http:
            self._http = None

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------

    def _http_session(self) -> aiohttp.ClientSession:
        """Lazily create an HTTP session when the caller did not supply one."""
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
            self._owns_http = True
        return self._http

    async def _post(self, path: str, body: dict[str, Any], *,
                    authenticated: bool) -> dict[str, Any]:
        """POST one request and return the decoded envelope."""
        headers = v2_headers(
            client_id=self.session.client_id or "",
            country=self.session.country or DEFAULT_COUNTRY,
            language=self.session.language or DEFAULT_LANGUAGE,
            timezone=self.session.timezone or V2_DEFAULT_TIMEZONE,
            device_model=self._device_model,
            access_token=(self.session.access_token or "") if authenticated else "",
        )
        try:
            async with self._http_session().post(
                f"{self.session.api_base}{path}",
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as response:
                if response.status >= 500:
                    raise FitdaysAPIError(
                        "Fitdays 2.0 cloud returned a server error",
                        status_code=response.status,
                    )
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError) as err:
                    raise FitdaysAPIError(
                        "Fitdays 2.0 returned a non-JSON response",
                        status_code=response.status,
                    ) from err
                if not isinstance(payload, dict):
                    raise FitdaysAPIError("Unexpected response shape from Fitdays 2.0")
                payload.setdefault("_http_status", response.status)
                return payload
        except asyncio.TimeoutError as err:
            raise FitdaysNetworkError(f"Timeout talking to Fitdays 2.0: {err}") from err
        except aiohttp.ClientError as err:
            raise FitdaysNetworkError(f"Network error talking to Fitdays 2.0: {err}") from err

    @staticmethod
    def _code(payload: dict[str, Any]) -> Optional[int]:
        """Pull the numeric ``code`` out of an envelope."""
        try:
            return int(str(payload.get("code")))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _api_error(payload: dict[str, Any], code: Optional[int]) -> FitdaysAPIError:
        message = payload.get("msg") or f"Fitdays 2.0 API error (code {code})"
        return FitdaysAPIError(message, code=code, status_code=payload.get("_http_status"))

    async def _request(self, path: str, body: dict[str, Any], *,
                       allow_refresh: bool = True) -> dict[str, Any]:
        """
        Authenticated request that renews an expired access token once.

        Returns the ``data`` block on success.
        """
        if self._access_token_expiring():
            await self._refresh(self.session.access_token)

        token_in_use = self.session.access_token
        payload = await self._post(path, body, authenticated=True)
        code = self._code(payload)
        if code == SUCCESS_CODE:
            data = payload.get("data")
            return data if isinstance(data, dict) else {}

        if code == V2_ACCESS_TOKEN_INVALID_CODE:
            if not allow_refresh:
                raise FitdaysAuthError(
                    "Fitdays 2.0 rejected the access token again right after a refresh"
                )
            _LOGGER.debug("Fitdays 2.0 access token rejected (code %s), refreshing", code)
            await self._refresh(token_in_use)
            return await self._request(path, body, allow_refresh=False)

        raise self._api_error(payload, code)

    def _access_token_expiring(self) -> bool:
        """True when the stored access token is missing or about to expire."""
        if not self.session.access_token:
            return True
        expires_at = self.session.access_token_expires_at
        return bool(expires_at) and expires_at - V2_ACCESS_TOKEN_RENEW_MARGIN <= time.time()

    # ------------------------------------------------------------------
    # auth
    # ------------------------------------------------------------------

    async def _login_on_first_region(self, bases: list[str], password: str) -> None:
        """Log in on the first base that knows the account."""
        body = {
            "type": 1,
            "credentials": {
                "identifier": self.session.email,
                "passwordHash": v2_password_hash(password),
                "passwordHashV1": hash_password(password),
            },
        }
        for base in bases:
            self.session.api_base = base
            payload = await self._post(LOGIN_PATH, body, authenticated=False)
            code = self._code(payload)
            if code == V2_ACCOUNT_NOT_FOUND_CODE:
                _LOGGER.debug("Fitdays 2.0 account not found on %s", base)
                continue
            if code == SUCCESS_CODE:
                data = payload.get("data")
                data = data if isinstance(data, dict) else {}
                account = data.get("accountInfo") or {}
                self.session.account_id = str(account.get("accountId") or "") or None
                await self._store_tokens(data)
                return
            if code == V2_MISSING_PARAMETER_CODE:
                # The server names the missing parameter. That is a protocol
                # change on its side, not a wrong password.
                raise self._api_error(payload, code)
            message = payload.get("msg") or "login refused"
            raise FitdaysAuthError(f"Fitdays 2.0 login failed: {message} (code {code})")

        raise FitdaysAuthError(
            "No Fitdays 2.0 region knows this account "
            f"(code {V2_ACCOUNT_NOT_FOUND_CODE} on {', '.join(bases)})"
        )

    async def _refresh(self, stale_access_token: Optional[str]) -> None:
        """
        Trade the refresh token for a new token pair.

        ``stale_access_token`` is the token that was rejected. When the session
        holds a different one after the lock, another request refreshed first.
        Two refreshes with the same refresh token would fail, because the
        first one invalidates it.
        """
        async with self._refresh_lock:
            if (self.session.access_token != stale_access_token
                    and not self._access_token_expiring()):
                return
            if not self.session.refresh_token:
                raise FitdaysAuthError(
                    "Fitdays 2.0 access token expired and no refresh token is stored"
                )
            payload = await self._post(
                REFRESH_PATH, {"refreshToken": self.session.refresh_token},
                authenticated=False,
            )
            code = self._code(payload)
            if code in (V2_REFRESH_TOKEN_INVALID_CODE, V2_ACCESS_TOKEN_INVALID_CODE) or (
                    code != SUCCESS_CODE and payload.get("_http_status") == 401):
                raise FitdaysAuthError(
                    f"Fitdays 2.0 rejected the refresh token (code {code}). The account "
                    "allows one session, so a login in the phone app ends this one. "
                    "Log in again"
                )
            if code != SUCCESS_CODE:
                raise self._api_error(payload, code)
            data = payload.get("data")
            await self._store_tokens(data if isinstance(data, dict) else {})

    async def _store_tokens(self, data: dict[str, Any]) -> None:
        """Keep the token pair from a login or refresh and tell the caller."""
        access = data.get("accessInfo") or {}
        refresh = data.get("refreshInfo") or {}
        if not access.get("accessToken") or not refresh.get("refreshToken"):
            raise FitdaysAuthError("Fitdays 2.0 answered without an access and refresh token")
        self.session.access_token = access["accessToken"]
        self.session.access_token_expires_at = _int_or_none(access.get("expireAt"))
        self.session.refresh_token = refresh["refreshToken"]
        self.session.refresh_token_expires_at = _int_or_none(refresh.get("expireAt"))
        await self._fire_token_updated()

    async def _fire_token_updated(self) -> None:
        """Notify the caller that the session changed, sync or async."""
        if self._token_updated is None:
            return
        result = self._token_updated(self.session)
        if asyncio.iscoroutine(result):
            await result

    async def async_verify(self) -> bool:
        """Cheap round-trip that proves the current token still works."""
        await self._request(PROFILES_PATH, _page_body(1, 1))
        return True

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------

    async def _all_rows(self, path: str, query: dict[str, Any], *,
                        stop_before: Optional[int] = None) -> list[dict[str, Any]]:
        """
        Walk a paged list until its last page.

        With ``stop_before`` (unix seconds) the walk also stops at the first
        page whose last row has ``dataAt`` before it. That only works for a
        list ordered by ``dataAt`` descending.
        """
        rows: list[dict[str, Any]] = []
        current = 1
        while True:
            data = await self._request(path, {**query, **_page_body(current, V2_PAGE_SIZE)})
            page_rows = [row for row in (data.get("list") or []) if isinstance(row, dict)]
            rows.extend(page_rows)
            pages = _int_or_none((data.get("page") or {}).get("pages")) or 0
            if not page_rows or current >= pages:
                return rows
            if stop_before is not None:
                oldest = _int_or_none(page_rows[-1].get("dataAt"))
                if oldest is not None and oldest < stop_before:
                    return rows
            current += 1

    async def get_weight_records(self, days: int = DEFAULT_HISTORY_DAYS) -> list[dict[str, Any]]:
        """Raw weigh-in rows of the last ``days`` days, body composition included."""
        if days <= 0:
            raise FitdaysValidationError("days must be positive")
        since = int(time.time()) - days * 86400
        rows = await self._all_rows(
            WEIGHT_RECORDS_PATH,
            {"where": {}, "orderBy": {"dataAt": "desc"}, "fields": WEIGHT_RECORD_FIELDS},
            stop_before=since,
        )
        return [row for row in rows if (_int_or_none(row.get("dataAt")) or 0) >= since]

    async def get_sync(self, days: int = DEFAULT_HISTORY_DAYS) -> SyncResult:
        """
        Weigh-ins of the last ``days`` days plus the account's profiles and devices.

        This costs one request per page of each list: weigh-ins, profiles and
        devices.
        """
        records = await self.get_weight_records(days)
        users = await self._all_rows(PROFILES_PATH, {"where": {}})
        devices = await self._all_rows(DEVICES_PATH, {"where": {}})
        return SyncResult.from_v2_api(
            records, users=users, devices=devices, account_id=self.session.account_id
        )

    async def get_measurements(
        self,
        suid: Optional[int] = None,
        days: int = DEFAULT_HISTORY_DAYS,
    ) -> list[Measurement]:
        """Measurement history, newest first, optionally for one profile."""
        records = await self.get_weight_records(days)
        return SyncResult.from_v2_api(records).for_profile(suid)

    async def get_latest(self, suid: Optional[int] = None,
                         days: int = DEFAULT_HISTORY_DAYS) -> Optional[Measurement]:
        """The most recent measurement, optionally for one profile."""
        rows = await self.get_measurements(suid, days)
        return rows[0] if rows else None

    async def get_body_circumferences(self) -> list[BodyCircumference]:
        """Every set of tape measurements on the account, newest first.

        The app calls this Body Circumference. ``suid`` says whose it is.
        """
        rows = await self._all_rows(CIRCUMFERENCES_PATH, {"where": {}})
        never = datetime.min.replace(tzinfo=timezone.utc)
        return sorted(
            (BodyCircumference.from_v2_api(row) for row in rows),
            key=lambda circumference: circumference.measured_at or never,
            reverse=True,
        )

    async def get_profiles(self) -> list[UserProfile]:
        """The member profiles on this account."""
        users = await self._all_rows(PROFILES_PATH, {"where": {}})
        return SyncResult.from_v2_api([], users=users,
                                      account_id=self.session.account_id).profiles

    async def get_devices(self) -> list[ScaleDevice]:
        """The scales bound to this account."""
        devices = await self._all_rows(DEVICES_PATH, {"where": {}})
        return SyncResult.from_v2_api([], devices=devices).devices


def _page_body(current: int, size: int) -> dict[str, Any]:
    return {"page": {"current": current, "size": size}}


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

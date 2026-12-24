"""Tests for the Fitdays 2.0 backend.

The client talks to the same loopback fake as the other tests. Fitdays 2.0
paths already start with ``/api/``, so its base is the fake's bare URL. The
response shapes follow the measurements in HA-Fitdays issue #11.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web

from fitdays import (
    FitdaysAPIError,
    FitdaysAuthError,
    FitdaysClient,
    FitdaysNetworkError,
    FitdaysV2Client,
    FitdaysValidationError,
    SyncResult,
    V2Session,
)
from fitdays.constants import V2_API_BASES, V2_PAGE_SIZE
from fitdays.signing import hash_password, md5_upper
from fitdays.v2 import WEIGHT_RECORD_FIELDS, v2_headers, v2_password_hash, v2_region_order

from .conftest import EMAIL, PASSWORD, FakeFitdays

LOGIN = "app/account/login"
REFRESH = "token/refreshAccessToken"
WEIGHTS = "app/module/weight/measureRecord/getList"
PROFILES = "app/account/user/getList"
DEVICES = "app/device/getList"
CIRCUMFERENCES = "app/module/bodyCirc/measureRecord/getList"


def token_data(access: str = "access-2", refresh: str = "refresh-2",
               access_expires_at: int | None = None) -> dict:
    """A login or refresh ``data`` block shaped like the live response."""
    now = int(time.time())
    return {
        "accessInfo": {"accessToken": access, "expire": 43200,
                       "expireAt": access_expires_at or now + 43200,
                       "dataSecretKey": "k"},
        "refreshInfo": {"refreshToken": refresh, "expire": 31536000,
                        "expireAt": now + 31536000},
        "accountInfo": {"accountId": "1000001", "accountIdV1": "1000001"},
    }


def weight_row(record_id: str = "123", data_at: int | None = None, **overrides: object) -> dict:
    """A weigh-in row with ``bodyCompositionInfo``, as ``fields`` returns it."""
    row: dict[str, object] = {
        "recordId": record_id,
        "accountId": "1000001",
        "accountUserId": "2000001",
        "iotDeviceId": "300",
        "weight": 70.5,
        "weightLb": 155.4,
        "displayUnit": 1,
        "dataAt": data_at if data_at is not None else int(time.time()) - 3600,
        "createdAt": int(time.time()),
        "bodyCompositionInfo": {
            "bmi": 22.4, "bodyFat": 18.4, "fatMass": 12.97, "muscle": 52.3,
            "muscleMass": 36.87, "skeletalMuscle": 46.0, "boneMass": 3.12,
            "protein": 17.9, "water": 58.7, "subcutaneousFat": 16.1,
            "visceralFat": 6, "bmr": 1688, "physicalAge": 31, "bodyScore": 88,
        },
        "hrInfo": None,
    }
    row.update(overrides)
    return row


def page(rows: list, pages: int = 1, current: int = 1) -> dict:
    return {"list": rows, "page": {"total": len(rows), "pages": pages,
                                   "current": current, "size": V2_PAGE_SIZE}}


@pytest.fixture(name="v2_session")
def fixture_v2_session(api: FakeFitdays) -> V2Session:
    """A session with a fresh access token and a refresh token."""
    return V2Session(
        access_token="access-1",
        access_token_expires_at=int(time.time()) + 43200,
        refresh_token="refresh-1",
        account_id="1000001",
        email=EMAIL,
        client_id="C" * 32,
        api_base=api.url,
        country="NL",
        timezone="Europe/Amsterdam",
    )


@pytest.fixture(name="v2")
async def fixture_v2(http, v2_session: V2Session) -> FitdaysV2Client:
    return FitdaysV2Client.from_session(v2_session, http_session=http)


class TestProtocol:
    def test_the_password_digests(self) -> None:
        assert v2_password_hash(PASSWORD) == md5_upper(md5_upper(PASSWORD))
        # The legacy digest is the Fitdays 1.x one, so migrated accounts match.
        assert hash_password(PASSWORD) == md5_upper(md5_upper(PASSWORD + "hx"))

    def test_the_headers_carry_the_token_only_when_given(self) -> None:
        anonymous = v2_headers(client_id="C", country="DE", language="de",
                               timezone="Europe/Berlin")
        assert anonymous["X-Wl-App"] == "Fitdays2"
        assert anonymous["X-Wl-Country"] == "DE"
        assert anonymous["X-Wl-Timezone"] == "Europe/Berlin"
        assert "X-Access-Token" not in anonymous
        assert "X-Sign" not in anonymous
        assert v2_headers(client_id="C", access_token="t")["X-Access-Token"] == "t"

    @pytest.mark.parametrize(
        ("country", "first"), [("CN", "cn"), ("us", "us"), ("NL", "eu"), ("", "eu")]
    )
    def test_the_home_region_comes_first(self, country: str, first: str) -> None:
        order = v2_region_order(country)
        assert order[0] == first
        assert sorted(order) == sorted(V2_API_BASES)


class TestModels:
    def test_a_weight_row_is_parsed(self) -> None:
        measurement = SyncResult.from_v2_api([weight_row(data_at=1800000000)]).measurements[0]
        assert measurement.suid == 2000001
        assert measurement.measured_at.timestamp() == 1800000000
        assert measurement.weight_kg == 70.5
        assert measurement.weight_lb == 155.4
        assert measurement.bmi == 22.4
        assert measurement.body_fat_pct == 18.4
        assert measurement.subcutaneous_fat_pct == 16.1
        assert measurement.visceral_fat == 6
        assert measurement.muscle_pct == 52.3
        assert measurement.skeletal_muscle_pct == 46.0
        assert measurement.bone_mass_kg == 3.12
        assert measurement.body_water_pct == 58.7
        assert measurement.protein_pct == 17.9
        assert measurement.bmr == 1688
        assert measurement.body_age == 31
        assert measurement.device_id == "300"
        assert measurement.data_id == "123"
        assert measurement.raw["bodyCompositionInfo"]["bodyScore"] == 88

    def test_a_row_without_composition_is_weight_only(self) -> None:
        measurement = SyncResult.from_v2_api(
            [weight_row(bodyCompositionInfo=None)]).measurements[0]
        assert measurement.weight_kg == 70.5
        assert measurement.body_fat_pct is None
        assert measurement.is_weight_only

    def test_profiles_devices_and_order(self) -> None:
        result = SyncResult.from_v2_api(
            [weight_row("old", 1700000000), weight_row("new", 1800000000)],
            users=[{"accountUserId": "2000001", "nickname": "Ada", "isAdmin": True}],
            devices=[{"iotDeviceId": "300", "model": "Robi S6", "bleName": "QN-Scale",
                      "mac": "AA:BB", "sn": "SN1"}],
            account_id="1000001",
        )
        assert [m.data_id for m in result.measurements] == ["new", "old"]
        assert result.profiles[0].suid == 2000001
        assert result.profiles[0].uid == 1000001
        assert result.profiles[0].display_name == "Ada"
        device = result.devices[0]
        assert (device.device_id, device.name, device.model, device.serial) == (
            "300", "QN-Scale", "Robi S6", "SN1")

    def test_a_session_survives_a_round_trip(self, v2_session: V2Session) -> None:
        assert V2Session.from_dict(v2_session.to_dict()) == v2_session


class TestLogin:
    async def test_login_sends_both_digests_and_stores_the_tokens(
        self, api: FakeFitdays, http
    ) -> None:
        api.envelope(LOGIN, token_data())
        stored: list[V2Session] = []
        client = await FitdaysV2Client.login(
            EMAIL, PASSWORD, http_session=http, api_base=api.url,
            country="NL", token_updated=stored.append,
        )
        assert api.bodies[0] == {
            "type": 1,
            "credentials": {
                "identifier": EMAIL,
                "passwordHash": v2_password_hash(PASSWORD),
                "passwordHashV1": hash_password(PASSWORD),
            },
        }
        assert "X-Access-Token" not in api.requests[0].headers
        assert api.requests[0].headers["X-Wl-Country"] == "NL"
        assert client.session.access_token == "access-2"
        assert client.session.refresh_token == "refresh-2"
        assert client.session.account_id == "1000001"
        assert client.session.api_base == api.url
        assert stored == [client.session]

    async def test_an_unknown_account_moves_to_the_next_region(
        self, api: FakeFitdays, http, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The first base is the fake's second port, which answers 20001 for
        # the login; the second base is the fake's first port.
        monkeypatch.setattr("fitdays.v2.V2_API_BASES",
                            {"eu": api.other_url, "us": api.url, "cn": api.url})

        def login(request: web.Request) -> web.StreamResponse:
            if request.host.endswith(api.other_url.rsplit(":", 1)[1]):
                return web.json_response({"code": 20001, "msg": "账号不存在"}, status=404)
            return web.json_response({"code": 0, "data": token_data()})

        api.handle(LOGIN, login)
        client = await FitdaysV2Client.login(EMAIL, PASSWORD, http_session=http,
                                             country="NL")
        assert len(api.requests) == 2
        assert client.session.api_base == api.url

    async def test_an_account_unknown_everywhere_is_an_auth_error(
        self, api: FakeFitdays, http
    ) -> None:
        api.error(LOGIN, 20001, "账号不存在", status=404)
        with pytest.raises(FitdaysAuthError, match="No Fitdays 2.0 region"):
            await FitdaysV2Client.login(EMAIL, PASSWORD, http_session=http,
                                        api_base=api.url)

    async def test_a_wrong_password_is_an_auth_error(self, api: FakeFitdays, http) -> None:
        api.error(LOGIN, 20002, "密码错误", status=400)
        with pytest.raises(FitdaysAuthError, match="code 20002"):
            await FitdaysV2Client.login(EMAIL, PASSWORD, http_session=http,
                                        api_base=api.url)

    async def test_a_missing_parameter_is_an_api_error(self, api: FakeFitdays, http) -> None:
        api.error(LOGIN, 10303, "missing credentials.identifier", status=400)
        with pytest.raises(FitdaysAPIError) as caught:
            await FitdaysV2Client.login(EMAIL, PASSWORD, http_session=http,
                                        api_base=api.url)
        assert not isinstance(caught.value, FitdaysAuthError)
        assert caught.value.code == 10303

    async def test_login_requires_both_an_email_and_a_password(self, http) -> None:
        with pytest.raises(FitdaysValidationError):
            await FitdaysV2Client.login("", PASSWORD, http_session=http)

    def test_a_session_needs_a_token(self) -> None:
        with pytest.raises(FitdaysValidationError):
            FitdaysV2Client.from_session(V2Session(email=EMAIL))

    async def test_the_defaults_are_filled_in(self, http) -> None:
        client = FitdaysV2Client.from_session({"refresh_token": "r", "country": "US"},
                                              http_session=http)
        assert client.session.api_base == V2_API_BASES["us"]
        assert client.session.timezone == "UTC"
        assert len(client.session.client_id) == 32


class TestTokens:
    async def test_requests_carry_the_access_token(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.envelope(PROFILES, page([]))
        assert await v2.async_verify()
        assert api.requests[0].headers["X-Access-Token"] == "access-1"

    async def test_code_10604_refreshes_and_retries_once(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.sequence(
            PROFILES,
            {"code": 10604, "msg": "AccessToken 无效或过期"},
            {"code": 0, "data": page([])},
        )
        api.envelope(REFRESH, token_data("access-2", "refresh-2"))
        await v2.get_profiles()
        assert api.bodies[1] == {"refreshToken": "refresh-1"}
        assert api.requests[2].headers["X-Access-Token"] == "access-2"
        assert v2.session.refresh_token == "refresh-2"

    async def test_an_expiring_token_is_refreshed_before_the_request(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        v2.session.access_token_expires_at = int(time.time()) + 10
        api.envelope(REFRESH, token_data())
        api.envelope(PROFILES, page([]))
        await v2.get_profiles()
        assert [r.path for r in api.requests] == [f"/api/{REFRESH}", f"/api/{PROFILES}"]

    async def test_a_rejected_refresh_token_asks_for_a_login(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.error(PROFILES, 10604, "AccessToken 无效或过期", status=401)
        api.error(REFRESH, 10605, "RefreshToken 无效或过期", status=401)
        with pytest.raises(FitdaysAuthError, match="one session"):
            await v2.get_profiles()

    async def test_a_second_rejection_is_final(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.error(PROFILES, 10604, "AccessToken 无效或过期", status=401)
        api.envelope(REFRESH, token_data())
        with pytest.raises(FitdaysAuthError, match="again right after a refresh"):
            await v2.get_profiles()
        assert sum(r.path == f"/api/{REFRESH}" for r in api.requests) == 1

    async def test_concurrent_rejections_share_one_refresh(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        def profiles(request: web.Request) -> web.StreamResponse:
            if request.headers.get("X-Access-Token") == "access-1":
                return web.json_response({"code": 10604}, status=401)
            return web.json_response({"code": 0, "data": page([])})

        api.handle(PROFILES, profiles)
        api.envelope(REFRESH, token_data())
        await asyncio.gather(v2.get_profiles(), v2.get_profiles(), v2.get_profiles())
        assert sum(r.path == f"/api/{REFRESH}" for r in api.requests) == 1


class TestData:
    async def test_get_sync_asks_for_composition_and_merges_the_lists(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.envelope(WEIGHTS, page([weight_row()]))
        api.envelope(PROFILES, page([{"accountUserId": "2000001", "nickname": "Ada"}]))
        api.envelope(DEVICES, page([{"iotDeviceId": "300", "model": "Robi S6"}]))
        result = await v2.get_sync(days=30)
        assert api.bodies[0]["fields"] == WEIGHT_RECORD_FIELDS
        assert api.bodies[0]["orderBy"] == {"dataAt": "desc"}
        assert api.bodies[0]["page"] == {"current": 1, "size": V2_PAGE_SIZE}
        assert result.latest(2000001).body_fat_pct == 18.4
        assert result.profiles[0].display_name == "Ada"
        assert result.devices[0].model == "Robi S6"

    async def test_paging_stops_at_the_last_page(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        now = int(time.time())
        api.sequence(
            WEIGHTS,
            {"code": 0, "data": page([weight_row("a", now - 10)], pages=2)},
            {"code": 0, "data": page([weight_row("b", now - 20)], pages=2, current=2)},
        )
        rows = await v2.get_weight_records(days=30)
        assert [row["recordId"] for row in rows] == ["a", "b"]
        assert [body["page"]["current"] for body in api.bodies] == [1, 2]

    async def test_paging_stops_at_the_history_window(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        now = int(time.time())
        api.envelope(WEIGHTS, page(
            [weight_row("new", now - 10), weight_row("old", now - 40 * 86400)], pages=9))
        rows = await v2.get_weight_records(days=30)
        assert [row["recordId"] for row in rows] == ["new"]
        assert len(api.requests) == 1

    async def test_a_non_positive_window_is_refused(self, v2: FitdaysV2Client) -> None:
        with pytest.raises(FitdaysValidationError):
            await v2.get_weight_records(days=0)

    async def test_an_unknown_code_is_an_api_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.error(DEVICES, 12345, "nope", status=400)
        with pytest.raises(FitdaysAPIError) as caught:
            await v2.get_devices()
        assert caught.value.code == 12345
        assert caught.value.status_code == 400


class TestBodyCircumferences:
    async def test_rows_of_every_page_newest_first(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        old = {"accountUserId": "2000001", "dataAt": 1700000000, "createdAt": "1700000005",
               "waist": 84.5, "hip": 0, "lArm": 33, "rArm": 33.5}
        new = {**old, "dataAt": 1800000000, "waist": 82}
        api.sequence(
            CIRCUMFERENCES,
            {"code": 0, "data": page([old], pages=2)},
            {"code": 0, "data": page([new], pages=2, current=2)},
        )
        newest, oldest = await v2.get_body_circumferences()
        assert (newest.waist_cm, oldest.waist_cm) == (82, 84.5)
        assert newest.suid == 2000001
        assert newest.measured_at.timestamp() == 1800000000
        assert (newest.left_arm_cm, newest.right_arm_cm) == (33, 33.5)
        # 0 and a missing key both mean "not measured".
        assert newest.hip_cm is None
        assert newest.neck_cm is None
        assert [body["page"]["current"] for body in api.bodies] == [1, 2]

    async def test_the_creation_time_stands_in_for_a_missing_date(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.envelope(CIRCUMFERENCES, page([
            {"createdAt": "1800000000", "waist": 80}, {"createdAt": "2027-01-15", "waist": 81}]))
        dated, undated = await v2.get_body_circumferences()
        assert dated.measured_at.timestamp() == 1800000000
        assert undated.measured_at is None
        assert undated.waist_cm == 81

    async def test_an_account_without_tape_measurements(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.envelope(CIRCUMFERENCES, {"list": [], "page": {"pages": 0}})
        assert await v2.get_body_circumferences() == []


class TestLegacyMigration:
    async def test_code_11052_on_the_legacy_cloud_names_the_2_0_client(
        self, api: FakeFitdays, http
    ) -> None:
        api.error("users/login", 11052, "需升级到2.0以上版本app才能使用")
        with pytest.raises(FitdaysAuthError, match="FitdaysV2Client"):
            await FitdaysClient.login(EMAIL, PASSWORD, http_session=http,
                                      api_base=api.api_base)


class TestTransport:
    async def test_a_500_is_an_api_error(self, api: FakeFitdays, v2: FitdaysV2Client) -> None:
        api.raw(DEVICES, "boom", status=502)
        with pytest.raises(FitdaysAPIError, match="server error"):
            await v2.get_devices()

    async def test_a_non_json_body_is_an_api_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.raw(DEVICES, "<html>", status=200)
        with pytest.raises(FitdaysAPIError, match="non-JSON"):
            await v2.get_devices()

    async def test_a_json_list_is_an_api_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.raw(DEVICES, "[]", status=200)
        with pytest.raises(FitdaysAPIError, match="Unexpected response shape"):
            await v2.get_devices()

    async def test_a_missing_code_is_an_api_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.raw(DEVICES, '{"data": {}}', status=200)
        with pytest.raises(FitdaysAPIError):
            await v2.get_devices()

    async def test_an_unreachable_host_is_a_network_error(self, http) -> None:
        client = FitdaysV2Client.from_session(
            V2Session(access_token="t", api_base="http://127.0.0.1:9"), http_session=http)
        with pytest.raises(FitdaysNetworkError):
            await client.get_devices()

    async def test_a_timeout_is_a_network_error(self, api: FakeFitdays, http) -> None:
        async def slow(_request: web.Request) -> web.StreamResponse:
            await asyncio.sleep(2)
            return web.json_response({"code": 0})

        api.handle(DEVICES, slow)
        client = FitdaysV2Client.from_session(
            V2Session(access_token="t", api_base=api.url), http_session=http, timeout=0.2)
        with pytest.raises(FitdaysNetworkError, match="Timeout"):
            await client.get_devices()

    async def test_an_owned_session_is_closed(self, api: FakeFitdays) -> None:
        api.envelope(LOGIN, token_data())
        async with await FitdaysV2Client.login(EMAIL, PASSWORD, api_base=api.url) as client:
            http_session = client._http_session()  # pylint: disable=protected-access
        assert http_session.closed

    async def test_a_failed_login_closes_an_owned_session(self, api: FakeFitdays) -> None:
        api.error(LOGIN, 20002, "密码错误", status=400)
        with pytest.raises(FitdaysAuthError):
            await FitdaysV2Client.login(EMAIL, PASSWORD, api_base=api.url)

    def test_a_blank_country_falls_back_to_the_default(self) -> None:
        client = FitdaysV2Client.from_session(V2Session(access_token="t", country=""))
        assert client.session.country == "NL"
        assert client.session.api_base == V2_API_BASES["eu"]


class TestTokenEdges:
    async def test_without_a_refresh_token_an_expired_token_is_final(
        self, api: FakeFitdays, http
    ) -> None:
        client = FitdaysV2Client.from_session(
            V2Session(access_token="t", api_base=api.url), http_session=http)
        api.error(PROFILES, 10604, "AccessToken 无效或过期", status=401)
        with pytest.raises(FitdaysAuthError, match="no refresh token"):
            await client.get_profiles()

    async def test_a_refresh_server_error_is_an_api_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.error(PROFILES, 10604, "AccessToken 无效或过期", status=401)
        api.error(REFRESH, 12345, "nope", status=400)
        with pytest.raises(FitdaysAPIError) as caught:
            await v2.get_profiles()
        assert not isinstance(caught.value, FitdaysAuthError)

    async def test_a_refresh_without_tokens_is_an_auth_error(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.error(PROFILES, 10604, "AccessToken 无效或过期", status=401)
        api.envelope(REFRESH, {"accessInfo": {}})
        with pytest.raises(FitdaysAuthError, match="without an access"):
            await v2.get_profiles()

    async def test_an_async_callback_is_awaited(
        self, api: FakeFitdays, v2_session: V2Session, http
    ) -> None:
        stored: list[str] = []

        async def save(session: V2Session) -> None:
            stored.append(session.refresh_token)

        v2_session.access_token_expires_at = 1
        api.envelope(REFRESH, token_data(refresh="refresh-9"))
        api.envelope(PROFILES, page([]))
        client = FitdaysV2Client.from_session(v2_session, http_session=http,
                                              token_updated=save)
        await client.get_profiles()
        assert stored == ["refresh-9"]


class TestConvenience:
    async def test_latest_for_one_profile(self, api: FakeFitdays, v2: FitdaysV2Client) -> None:
        now = int(time.time())
        api.envelope(WEIGHTS, page([
            weight_row("a", now - 10, accountUserId="9"),
            weight_row("b", now - 20),
        ]))
        latest = await v2.get_latest(2000001, days=30)
        assert latest.data_id == "b"
        assert await v2.get_latest(555, days=30) is None

    async def test_a_page_without_a_page_count_ends_the_walk(
        self, api: FakeFitdays, v2: FitdaysV2Client
    ) -> None:
        api.envelope(DEVICES, {"list": [{"iotDeviceId": "300"}], "page": {"pages": "x"}})
        assert [d.device_id for d in await v2.get_devices()] == ["300"]
        assert len(api.requests) == 1

    async def test_a_session_with_only_a_refresh_token_refreshes_first(
        self, api: FakeFitdays, http
    ) -> None:
        client = FitdaysV2Client.from_session(
            V2Session(refresh_token="refresh-1", api_base=api.url), http_session=http)
        api.envelope(REFRESH, token_data())
        api.envelope(PROFILES, page([]))
        await client.get_profiles()
        assert api.requests[0].path == f"/api/{REFRESH}"
        assert client.session.access_token == "access-2"

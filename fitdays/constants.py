"""
Endpoints, client identifiers and signing salts for the Fitdays cloud API.

Every value here comes from the Fitdays Android app itself (package
``cn.fitdays.fitdays`` by GUANGDONG ICOMON) — none of it is personal data.
There is no public/documented API; these constants are what the app sends.
"""

from __future__ import annotations

#: Default (European) API root. The server may hand out a different host for
#: accounts registered in another region — see :data:`REGION_REDIRECT_CODE`.
API_BASE_EU = "https://online-eu.fitdays.cn/api"

#: Known regional roots, keyed by the short code the app uses.
API_BASES = {
    "eu": API_BASE_EU,
    "cn": "https://online.fitdays.cn/api",
    "us": "https://online-us.fitdays.cn/api",
}

DEFAULT_API_BASE = API_BASE_EU

#: App version string sent as ``app_ver``/``capp_ver``.
APP_VERSION = "1.27.6"

#: Salt appended to the sorted query string before hashing it into ``sign``.
SIGN_SALT = "hxsign"

#: Salt used by the login password hash (``MD5(MD5(password + PASSWORD_SALT))``).
PASSWORD_SALT = "hx"

#: Sent as ``device_model``. The server does not validate it.
DEVICE_MODEL = "HomeAssistant"

#: Query parameters that are *not* part of the signed string.
UNSIGNED_PARAMS = ("capp_ver", "sign")

#: The app talks OkHttp; a default urllib/aiohttp agent also works, but this
#: keeps requests indistinguishable from the real client.
USER_AGENT = "okhttp/4.9.1"

DEFAULT_HEADERS = {
    "Content-Type": "application/json;charset=UTF-8",
    "User-Agent": USER_AGENT,
}

#: ``code`` value returned on success.
SUCCESS_CODE = 0

#: ``code`` returned when the account belongs to another region; the payload
#: then carries a ``domain`` to retry against.
REGION_REDIRECT_CODE = 302

#: ``code`` values that mean "your token is no longer valid".
AUTH_ERROR_CODES = frozenset({401, 1002, 1003, 10001})

#: How far back :meth:`FitdaysClient.get_measurements` reaches by default.
DEFAULT_HISTORY_DAYS = 400

DEFAULT_TIMEOUT = 20

DEFAULT_COUNTRY = "NL"
DEFAULT_LANGUAGE = "en"


# ----------------------------------------------------------------------
# Fitdays+ (package ``cn.icomon.fitdayspro``), read from the 1.14.4 APK.
# Fitdays 1.28.5 moves accounts to this backend and freezes the old one, so a
# migrated account only logs in here.
# ----------------------------------------------------------------------

PLUS_API_BASE_EU = "https://plus-eu.fitdays.cn"
PLUS_API_BASES = {
    "eu": PLUS_API_BASE_EU,
    "cn": "https://plus-cn.fitdays.cn",
    "us": "https://plus-us.fitdays.cn",
    "global": "https://plus.fitdays.cn",
}
PLUS_DEFAULT_API_BASE = PLUS_API_BASE_EU

PLUS_APP_VERSION = "1.14.4"
PLUS_PACKAGE_NAME = "cn.icomon.fitdayspro"
PLUS_USER_AGENT = f"FitdaysPlus-{PLUS_APP_VERSION}"
# One salt serves both the request signature and the password digests.
PLUS_SALT = "fitdayspro"

PLUS_TOKEN_INVALID_CODE = 10000
PLUS_ACCOUNT_FROZEN_CODE = 11008
# 11000 and 11022 are a wrong account or password, 11010 an unknown account.
PLUS_LOGIN_ERROR_CODES = frozenset({11000, 11008, 11010, 11022})
# The app follows a region redirect at most 3 times per request (i0/d.java).
PLUS_MAX_REGION_REDIRECTS = 3


# ----------------------------------------------------------------------
# Fitdays 2.0 (still package ``cn.fitdays.fitdays``, rewritten in Flutter).
# Accounts the 2.0 app migrated only see new weigh-ins on this backend. The
# values below were measured by other users of the API on 2026-11-30 and
# reported in HA-Fitdays issue #11: China and US accounts log in without
# ``X-Sign``. An EU login was only probed with an unknown account.
# ----------------------------------------------------------------------

V2_API_BASES = {
    "eu": "https://eu-api.fitdays.com",
    "us": "https://us-api.fitdays.com",
    "cn": "https://cn-api.fitdays.com",
}
V2_DEFAULT_REGION = "eu"
#: Countries with a known home region. Every other country starts at
#: :data:`V2_DEFAULT_REGION`, and the login tries the other regions when the
#: account does not exist there.
V2_COUNTRY_REGIONS = {"CN": "cn", "US": "us"}

V2_APP_NAME = "Fitdays2"
V2_APP_VERSION = "2.0.4"
V2_PACKAGE_NAME = "cn.fitdays.fitdays"
V2_USER_AGENT = f"Fitdays/{V2_APP_VERSION}"
V2_DEFAULT_TIMEZONE = "UTC"

#: Rows per page for the paged list endpoints. 50 is the size measured
#: working in issue #11; larger sizes are untested.
V2_PAGE_SIZE = 50

V2_ACCOUNT_NOT_FOUND_CODE = 20001
V2_MISSING_PARAMETER_CODE = 10303
V2_ACCESS_TOKEN_INVALID_CODE = 10604
V2_REFRESH_TOKEN_INVALID_CODE = 10605
#: The access token is renewed this many seconds before ``expireAt``, so a
#: request never leaves with a token that expires in flight.
V2_ACCESS_TOKEN_RENEW_MARGIN = 300

#: The legacy cloud answers this code for an account the 2.0 app migrated:
#: "需升级到2.0以上版本app才能使用" (upgrade to app 2.0 or later).
LEGACY_ACCOUNT_MIGRATED_CODE = 11052

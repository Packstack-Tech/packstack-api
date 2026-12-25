import json
import logging
import os
import sys

DEVELOPMENT = os.getenv('DEVELOPMENT', 0)

POSTGRES_USER = os.getenv('POSTGRES_USER')
POSTGRES_PASSWORD = os.getenv('POSTGRES_PASSWORD')
POSTGRES_HOST = os.getenv('POSTGRES_HOST')
POSTGRES_DB = os.getenv('POSTGRES_DB')
POSTGRES_PORT = os.getenv('POSTGRES_PORT', '5432')
DATABASE_URL = f"postgresql://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
WORKER_DATABASE_URL = os.getenv('WORKER_DATABASE_URL') or DATABASE_URL

APP_HOST = os.getenv('APP_HOST')
JWT_SECRET = os.getenv('JWT_SECRET')
JWT_ALGORITHM = os.getenv('JWT_ALGORITHM')
RESEND_API_KEY = os.getenv('RESEND_API_KEY')

# DigitalOcean Spaces (utils/spaces.py). DO_CDN is the public base URL.
DO_REGION = os.getenv('DO_REGION')
DO_BUCKET = os.getenv('DO_BUCKET')
DO_CDN = os.getenv('DO_CDN')
DO_SPACES_KEY = os.getenv('DO_SPACES_KEY')
DO_SPACES_SECRET_KEY = os.getenv('DO_SPACES_SECRET_KEY')

GOOGLE_CLIENT_IDS = [
    cid.strip() for cid in os.getenv('GOOGLE_CLIENT_IDS', '').split(',') if cid.strip()
]

APPLE_CLIENT_IDS = [
    cid.strip() for cid in os.getenv('APPLE_CLIENT_IDS', '').split(',') if cid.strip()
]

APPLE_KEY_ID = os.getenv('APPLE_KEY_ID')
APPLE_TEAM_ID = os.getenv('APPLE_TEAM_ID')
_raw_apple_key = os.getenv('APPLE_PRIVATE_KEY')
APPLE_PRIVATE_KEY = _raw_apple_key.replace("\\n", "\n") if _raw_apple_key else None

GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET')

REVIEW_EMAIL = os.getenv('REVIEW_EMAIL')
REVIEW_OTP = os.getenv('REVIEW_OTP')

REVENUECAT_WEBHOOK_SECRET = os.getenv('REVENUECAT_WEBHOOK_SECRET')
# Secret (sk_) RevenueCat API key. Optional: when set, the webhook asks
# RevenueCat whether the entitlement below is active instead of inferring it
# from the event type (see utils/revenuecat.py).
REVENUECAT_SECRET_API_KEY = os.getenv('REVENUECAT_SECRET_API_KEY')
# The entitlement every paid product grants, on every store.
REVENUECAT_ENTITLEMENT_ID = os.getenv('REVENUECAT_ENTITLEMENT_ID', 'Full Access')


def _json_env(name: str) -> dict:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except ValueError:
        logging.getLogger(__name__).warning("%s is not valid JSON; ignoring it", name)
        return {}


# Optional {"<store product id>": "annual" | "monthly" | "lifetime" | ...} for
# products whose plan utils/user_sync.plan_for can't tell from the id or the
# period length. The workshop backfill prints every product id it saw with
# the plan it derived, which is the place to spot a wrong one.
REVENUECAT_PRODUCT_PLANS = _json_env('REVENUECAT_PRODUCT_PLANS')

# --- User attribute sync (utils/user_sync.py, tasks/sync_user.py) -----------
#
# Resend segments the sync keeps each contact in exactly one of. Created, and
# printed, by `python -m user_attribute_sync.run setup` in the workshop.
# Unset ids are skipped; with none set the sync only writes contact properties.
RESEND_SEGMENT_IDS = {
    key: value.strip()
    for key, value in {
        'free': os.getenv('RESEND_SEGMENT_FREE'),
        'pro': os.getenv('RESEND_SEGMENT_PRO'),
        'lapsed': os.getenv('RESEND_SEGMENT_LAPSED'),
    }.items()
    if value and value.strip()
}


# --- Free-tier limits -------------------------------------------------------
#
# A limit that is unset, blank, or negative means "no limit". That default is
# deliberate and load-bearing: these gates make endpoints return 402 where they
# previously always succeeded, and any client older than the release that
# handles 402 has no error path for it. So a gate must be switched on
# deliberately -- once the client that understands it has rolled out -- and
# never merely by deploying the backend.

FREE_TIER_UNLIMITED = sys.maxsize


def _free_limit(name: str) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return FREE_TIER_UNLIMITED
    try:
        value = int(raw)
    except ValueError:
        # Fall open rather than guess. Logged because a typo here is otherwise
        # invisible: the gate simply never engages.
        logging.getLogger(__name__).warning(
            "%s=%r is not an integer; treating the limit as unlimited", name, raw)
        return FREE_TIER_UNLIMITED

    if value <= 0:
        # Zero is rejected rather than honoured. It is one keystroke from the
        # intended 1, and it would mean "no free user may create ANY of these"
        # -- which on the pack gate blocks the first pack of every new trip,
        # i.e. a total lockout of the free tier. No legitimate deployment wants
        # that, so treat it like any other bad value: fall open and complain.
        if value == 0:
            logging.getLogger(__name__).warning(
                "%s=0 would lock out the free tier entirely; "
                "treating the limit as unlimited", name)
        return FREE_TIER_UNLIMITED

    return value


# Packs a non-subscribed user may have within a single trip. Not the "3 packs"
# limit users see on the Packs tab -- that one counts Trips (FREE_TRIP_LIMIT).
FREE_PACKS_PER_TRIP = _free_limit('FREE_PACKS_PER_TRIP')



# --- MCP server / OAuth authorization server --------------------------------
#
# Off unless MCP_ENABLED is truthy: nothing is mounted, no discovery documents
# are served, and the oauth_* tables are still created by create_all() (they
# are harmless when empty). MCP_ISSUER is the OAuth issuer and the origin the
# MCP endpoint lives on; the canonical MCP resource URI is derived from it and
# is what every issued token is bound to (RFC 8707). Changing MCP_ISSUER after
# launch invalidates every connected client — see claude/mcp-server-spec.md.

MCP_ENABLED = os.getenv('MCP_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')
MCP_ISSUER = os.getenv('MCP_ISSUER', 'https://api.packstack.io').rstrip('/')
MCP_RESOURCE_URL = f"{MCP_ISSUER}/mcp"
MCP_DOCS_URL = os.getenv('MCP_DOCS_URL', 'https://packstack.io/developers/mcp')

# Where the authorize endpoint sends the browser for login + consent. The web
# app renders it and calls back to POST /oauth/consent with its session cookie.
# Set MCP_CONSENT_URL explicitly in production. The fallback picks the first
# https origin in APP_HOST (a CORS list whose order is otherwise meaningless,
# and which in production starts with a localhost dev origin), then the first
# entry of any kind so local compose works without config.
def _default_consent_origin() -> str:
    origins = [o.strip().rstrip('/') for o in (APP_HOST or '').split(',') if o.strip()]
    for o in origins:
        if o.startswith('https://'):
            return o
    return origins[0] if origins else 'https://app.packstack.io'


MCP_CONSENT_URL = os.getenv('MCP_CONSENT_URL', f"{_default_consent_origin()}/connect/authorize")

MCP_ACCESS_TOKEN_TTL = int(os.getenv('MCP_ACCESS_TOKEN_TTL', 60 * 60))               # 1 h
MCP_REFRESH_TOKEN_IDLE_TTL = int(os.getenv('MCP_REFRESH_TOKEN_IDLE_TTL', 30 * 24 * 3600))   # 30 d
MCP_REFRESH_TOKEN_MAX_TTL = int(os.getenv('MCP_REFRESH_TOKEN_MAX_TTL', 365 * 24 * 3600))    # 1 y
MCP_AUTH_CODE_TTL = 10 * 60
MCP_AUTH_REQUEST_TTL = 10 * 60

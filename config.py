import os
import time
import asyncio
import logging
import threading
from contextlib import AsyncExitStack
from dotenv import load_dotenv

# Load .env file
load_dotenv()

logger = logging.getLogger(__name__)


def _parse_api_keys() -> list[str]:
    """Parses comma-separated Free Tier keys from GEMINI_API_KEYS plus GEMINI_API_KEY."""
    seen = set()
    keys = []
    raw_pool = os.getenv("GEMINI_API_KEYS", "")
    for part in raw_pool.split(","):
        k = part.strip().strip('"').strip("'")
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    single = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
    if single and single not in seen:
        seen.add(single)
        keys.append(single)
    return keys


def mask_key(api_key: str) -> str:
    """Returns a safe short preview for logs without exposing full secrets."""
    if not api_key:
        return "none"
    if len(api_key) <= 10:
        return f"...{api_key[-4:]}"
    return f"{api_key[:6]}...{api_key[-6:]}"


# LLM Config
GEMINI_API_KEYS = _parse_api_keys()
GEMINI_API_KEY = GEMINI_API_KEYS[0] if GEMINI_API_KEYS else ""

COMPANY = os.getenv("COMPANY", "deploymate").lower()
GEMINI_LIVE_VOICE = os.getenv("GEMINI_LIVE_VOICE", "Aoede")
AGENT_NAME = os.getenv("AGENT_NAME", "Kavya")
AGENTLINE_MODEL = os.getenv("AGENTLINE_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-live-1").strip() or "gemini-live-1"
GEMINI_LIVE_FALLBACK_MODEL = os.getenv("GEMINI_LIVE_FALLBACK_MODEL", "gemini-4-live").strip()

# Thread-safe round-robin index & per-(scope, key) cooldown tracker
_KEY_LOCK = threading.Lock()
_RR_INDEX = 0
_COOLDOWN_UNTIL: dict[tuple[str, str], float] = {}
_ALL_MODELS_SCOPE = "__ALL__"


# Map COMPANY directly to AGENT_MODE
if COMPANY == "bla_bli_blu":
    AGENT_MODE = "bla_bli_blu"
elif COMPANY == "coursewallah":
    AGENT_MODE = "coursewallah"
else:
    AGENT_MODE = "portfolio"  # Default to portfolio mode (DeployMate)


# Database Config
MONGO_URI = os.getenv("MONGO_URI", os.getenv("MONGODB_URI", "mongodb://localhost:27017/"))
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "agentline")

# Email Config
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
EMAIL_PROXY_URL = os.getenv("EMAIL_PROXY_URL", "https://email-service-five-orpin.vercel.app/api/send")

# Plivo Telephony Config
PLIVO_AUTH_ID = os.getenv("PLIVO_AUTH_ID", "")
PLIVO_AUTH_TOKEN = os.getenv("PLIVO_AUTH_TOKEN", "")
PLIVO_PHONE_NUMBER = os.getenv("PLIVO_PHONE_NUMBER", "")


def validate_config():
    """Validates that crucial environment variables are present."""
    missing = []
    if not GEMINI_API_KEYS:
        missing.append("GEMINI_API_KEYS / GEMINI_API_KEY")
    if not PLIVO_AUTH_ID or not PLIVO_AUTH_TOKEN:
        missing.append("PLIVO_AUTH_ID / PLIVO_AUTH_TOKEN")
    if missing:
        print(f"WARNING: Missing environment variables: {', '.join(missing)}")
        return False
    return True


def _clear_vertex_env_overrides():
    """Removes GCP/Vertex env vars so google-genai never hijacks direct API-key auth."""
    for env_var in [
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GCP_SERVICE_ACCOUNT_JSON",
        "GCP_PROJECT",
        "GCP_LOCATION",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
    ]:
        os.environ.pop(env_var, None)


def _advance_rr_index() -> int:
    """Atomically advances and returns the round-robin starting index."""
    global _RR_INDEX
    if not GEMINI_API_KEYS:
        return 0
    with _KEY_LOCK:
        idx = _RR_INDEX % len(GEMINI_API_KEYS)
        _RR_INDEX = (idx + 1) % len(GEMINI_API_KEYS)
        return idx


def _is_permanent_auth_error(exc: Exception | None) -> bool:
    """Returns True when an error indicates an invalid, blocked, or disabled key."""
    msg = str(exc or "").lower()
    markers = (
        "401",
        "403",
        "api_key_invalid",
        "api key not valid",
        "permission_denied",
        "forbidden",
        "has not been used in project",
        "disabled",
        "unauthenticated",
    )
    return any(m in msg for m in markers)


def mark_key_cooldown(
    api_key: str,
    model: str | None = None,
    exc: Exception | None = None,
    seconds: float | None = None,
):
    """Places (model, api_key) or all models for api_key into temporary cooldown."""
    if not api_key:
        return
    is_auth_err = _is_permanent_auth_error(exc)
    scope = _ALL_MODELS_SCOPE if is_auth_err or not model else model
    duration = seconds if seconds is not None else (3600.0 if is_auth_err else 65.0)
    until = time.monotonic() + max(1.0, float(duration))
    with _KEY_LOCK:
        prev = _COOLDOWN_UNTIL.get((scope, api_key), 0.0)
        if until > prev:
            _COOLDOWN_UNTIL[(scope, api_key)] = until
    logger.warning(
        f"[keypool] Cooldown {int(duration)}s on key={mask_key(api_key)} scope={scope}"
    )


def get_ordered_keys(
    model: str = _ALL_MODELS_SCOPE,
    start_idx: int | None = None,
) -> tuple[list[str], list[str]]:
    """Splits active pool into (healthy_keys, cooled_keys) rotated from start_idx."""
    if not GEMINI_API_KEYS:
        return [], []
    if start_idx is None:
        start_idx = _advance_rr_index()
    n = len(GEMINI_API_KEYS)
    rotated = [GEMINI_API_KEYS[(start_idx + offset) % n] for offset in range(n)]
    now = time.monotonic()
    healthy: list[str] = []
    cooled_entries: list[tuple[float, str]] = []
    with _KEY_LOCK:
        for key in rotated:
            global_exp = _COOLDOWN_UNTIL.get((_ALL_MODELS_SCOPE, key), 0.0)
            model_exp = _COOLDOWN_UNTIL.get((model, key), 0.0) if model != _ALL_MODELS_SCOPE else 0.0
            exp = max(global_exp, model_exp)
            if exp > now:
                cooled_entries.append((exp, key))
            else:
                healthy.append(key)
    cooled_entries.sort(key=lambda pair: pair[0])
    return healthy, [k for _, k in cooled_entries]


def get_gemini_client_with_key(
    api_key: str | None = None,
    scope: str = _ALL_MODELS_SCOPE,
):
    """Initializes a GenAI v1beta Client using an explicit key or next pool key.

    Returns:
        tuple: (client, is_vertex, chosen_key)
    """
    from google import genai
    from google.genai import types

    _clear_vertex_env_overrides()
    chosen_key = (api_key or "").strip()
    if not chosen_key:
        healthy, cooled = get_ordered_keys(model=scope)
        chosen_key = (healthy or cooled or [GEMINI_API_KEY])[0]

    # Force v1beta because google-genai >=3.x defaults to v1 where Live API
    # BidiGenerateContent WebSocket routes return HTTP 404.
    client = genai.Client(
        api_key=chosen_key,
        http_options=types.HttpOptions(api_version="v1beta"),
    )
    return client, False, chosen_key


def get_gemini_client(api_key: str | None = None):
    """Initializes and returns a load-balanced Google GenAI Client.

    Returns:
        tuple: (client, is_vertex)
    """
    client, is_vertex, _ = get_gemini_client_with_key(api_key=api_key)
    return client, is_vertex


def get_live_model_order(preferred_models: list[str] | None = None) -> list[str]:
    """Returns deduplicated Live model fallback order: primary first, fallback second."""
    raw = preferred_models if preferred_models is not None else [
        GEMINI_LIVE_MODEL,
        GEMINI_LIVE_FALLBACK_MODEL,
    ]
    seen = set()
    models = []
    for m in raw:
        name = (m or "").strip()
        if name and name not in seen:
            seen.add(name)
            models.append(name)
    return models or ["gemini-live-1", "gemini-4-live"]


async def _try_open_live_session(
    model: str,
    api_key: str,
    live_config,
    caller_tag: str,
    timeout_seconds: float,
):
    """Attempts a single Live WebSocket handshake with leak-safe AsyncExitStack cleanup."""
    client, _, _ = get_gemini_client_with_key(api_key=api_key, scope=model)
    attempt_stack = AsyncExitStack()
    try:
        session = await asyncio.wait_for(
            attempt_stack.enter_async_context(
                client.aio.live.connect(model=model, config=live_config)
            ),
            timeout=timeout_seconds,
        )
        logger.info(
            f"[{caller_tag}] Connected Live model={model} key={mask_key(api_key)}"
        )
        return attempt_stack, session, client, model, api_key
    except asyncio.CancelledError:
        try:
            await attempt_stack.aclose()
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            await attempt_stack.aclose()
        except Exception:
            pass
        mark_key_cooldown(api_key, model=model, exc=exc)
        logger.warning(
            f"[{caller_tag}] Live attempt failed model={model} key={mask_key(api_key)}: {exc}"
        )
        raise


async def connect_live_with_failover(
    live_config,
    preferred_models: list[str] | None = None,
    caller_tag: str = "live",
    timeout_seconds: float = 10.0,
):
    """Connects to Gemini Live across all Free Tier keys on primary model before fallback.

    Order of attempts:
      1. Pass 1 (healthy keys): try `gemini-live-1` across all non-cooled accounts
         (starting at the next round-robin slot), then fall back to `gemini-4-live`
         across all non-cooled accounts.
      2. Pass 2 (last-resort): if every account is currently in cooldown for both
         models, retry cooled keys ordered soonest-to-expire across the same model list.

    Returns:
        tuple: (exit_stack, session, client, model_name, api_key)
    """
    models = get_live_model_order(preferred_models)
    if not GEMINI_API_KEYS:
        raise RuntimeError("No Gemini API keys configured (GEMINI_API_KEYS / GEMINI_API_KEY).")

    start_idx = _advance_rr_index()
    last_error: Exception | None = None
    cooled_by_model: dict[str, list[str]] = {}

    # Pass 1: Exhaust all healthy keys on primary model before touching fallback model
    for model in models:
        healthy_keys, cooled_keys = get_ordered_keys(model=model, start_idx=start_idx)
        cooled_by_model[model] = cooled_keys
        for api_key in healthy_keys:
            try:
                return await _try_open_live_session(
                    model=model,
                    api_key=api_key,
                    live_config=live_config,
                    caller_tag=caller_tag,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                last_error = exc

    # Pass 2: Last-resort attempt over cooled keys if everything was in cooldown
    for model in models:
        for api_key in cooled_by_model.get(model, []):
            try:
                return await _try_open_live_session(
                    model=model,
                    api_key=api_key,
                    live_config=live_config,
                    caller_tag=caller_tag,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                last_error = exc

    raise RuntimeError(
        f"[{caller_tag}] All Gemini Live models/keys failed ({models}): {last_error}"
    )


def generate_content_with_failover(model: str, contents, max_attempts: int | None = None):
    """Calls client.models.generate_content across the key pool with cooldown failover."""
    if not GEMINI_API_KEYS:
        raise RuntimeError("No Gemini API keys configured (GEMINI_API_KEYS / GEMINI_API_KEY).")

    healthy, cooled = get_ordered_keys(model=model)
    candidates = healthy + cooled
    limit = min(len(candidates), max_attempts) if max_attempts else len(candidates)
    last_error: Exception | None = None
    for api_key in candidates[:limit]:
        client, _, _ = get_gemini_client_with_key(api_key=api_key, scope=model)
        try:
            return client.models.generate_content(model=model, contents=contents)
        except Exception as exc:
            last_error = exc
            mark_key_cooldown(api_key, model=model, exc=exc)
            logger.warning(
                f"[genai] generate_content failed model={model} key={mask_key(api_key)}: {exc}"
            )
    raise RuntimeError(f"All Gemini keys failed for model={model}: {last_error}")

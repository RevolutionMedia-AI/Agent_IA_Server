import asyncio
import json
import logging
import os
import re
import sys
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

# Importar routers
from STT_server.routes.auth import router as auth_router
from STT_server.routes.api import api_router, require_auth

from STT_server.adapters.deepgram_stt_realtime import run_realtime_stt as run_deepgram_realtime_stt
from STT_server.adapters.inworld_stt_realtime import run_realtime_stt as run_inworld_realtime_stt
from STT_server.adapters.assemblyai_stt_realtime import run_realtime_stt as run_assemblyai_realtime_stt
from STT_server.adapters.openai_llm import call_llm, list_models
from STT_server.adapters.openai_realtime import run_realtime_session
# ponytail: 2026-10-01 — imported at module scope, like every other STT
# adapter, on purpose. A lazy import meant a bad transcription-adapter
# import only raised inside media_stream, so the container could boot and
# then kill calls. Importing it here keeps adapter wiring near the other
# adapters; invalid adapter settings log loudly and fall back rather than
# crash-looping the whole server.
from STT_server.adapters.openai_stt_transcription import (
    TRANSCRIPTION_MODELS,
    run_realtime_stt as run_openai_transcription_stt,
)
# ponytail: M8 from the call-flow audit. Fail fast on missing critical
# env vars BEFORE any heavy import. Without this, if a downstream import
# (FastAPI, pydantic, etc.) fails, the operator sees a confusing
# ImportError instead of "PUBLIC_URL is missing". The check runs
# against os.environ directly (not the imported value) so it doesn't
# depend on STT_server.config being importable.
if not os.environ.get("PUBLIC_URL"):
    sys.exit("FATAL: PUBLIC_URL environment variable is required")
from STT_server.config import (
    DEEPGRAM_STT_LANGUAGE_HINT,
    PORT,
    PUBLIC_URL,
    TWILIO_SR,
)
from STT_server.domain.language import detect_language, split_tts_segments, sanitize_tts_text
from STT_server.domain.session import CallSession, VALID_TTS_PROVIDERS, VALID_LANGUAGES
from STT_server.domain.tenant import TenantConfig, tenant_store
from STT_server import db_tenants
from STT_server.db import is_postgres
from STT_server.services.audio_ingest import handle_incoming_media
from STT_server.services.common import require_debug_endpoints
from STT_server.services.db_async import db_call
from STT_server.services._instrumentation import Stages
from STT_server.services.reconnect import BackoffPolicy, with_backoff
from STT_server.services.playback_service import playback_loop
from STT_server.services.session_runtime import cleanup_session, monitor_idle_silence, monitor_max_call_duration, pop_handoff_history, register_session, track_task
from STT_server.services.turn_manager import announce_stt_failure_once, enqueue_transcript_event, process_transcripts
from STT_server.services.wait_signals import set_stream_ready
from STT_server.services.media_stream_security import seal_stream_parameters, verify_stream_start, validate_webhook_scope


# ponytail: was WARNING — the user reported "no more logs after matched
# phone" because every key step after that was at INFO and got
# suppressed. Bumped to INFO so the call lifecycle (WS connect,
# STT dispatch, agent config load, session.update, transcripts,
# LLM responses) is visible. Production log volume is fine on Railway
# at INFO; the third-party noise is still quieted below.
logging.basicConfig(level=logging.INFO)
# Reduce verbosity of commonly noisy third-party loggers (uvicorn/access, websockets)
# ponytail: 2026-10-02 — added httpx/httpcore/urllib3. httpx logs one
# "HTTP Request: POST <url> HTTP/1.1 200 OK" line per request at INFO, so
# every LLM turn and every STT turn printed a line carrying no information
# we don't already log (turn durations, mark RTTs, error bodies). Their
# errors still surface — we only raise the floor for INFO chatter.
for noisy in (
    "uvicorn", "uvicorn.access", "uvicorn.error", "websockets", "asyncio",
    "httpx", "httpcore", "urllib3",
):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("stt_server")
_WS_BACKOFF = BackoffPolicy(base_ms=250, max_ms=8000, factor=2.0)
# ponytail: P2 round-2 — the with_backoff helper is now imported but not
# yet wired around the Twilio WS accept. Activate it when prod logs show
# transient disconnect storms (call_handlers with `asyncio.CancelledError`
# or `WebSocketDisconnect`).

if not PUBLIC_URL:
    raise RuntimeError("Define PUBLIC_URL en las variables de entorno")
# ponytail: M6 from the call-flow audit. Twilio signs the URL it
# calls, and the verifier rebuilds the URL as PUBLIC_URL + path. A
# path on PUBLIC_URL ("https://host/be") would create a mismatch
# when Twilio hit "/be/voice" — the signature is computed against
# the path Twilio sees, not against the path on PUBLIC_URL. Force
# the operator to set PUBLIC_URL to scheme://host only.
from urllib.parse import urlparse
_parsed = urlparse(PUBLIC_URL)
if _parsed.path and _parsed.path not in ("", "/"):
    log.warning(
        "[VOICE] PUBLIC_URL has a path component (%r). Twilio signature "
        "verification will fail unless the proxy preserves that exact "
        "path on the way to this service. Recommended: set PUBLIC_URL "
        "to scheme://host (no path).",
        _parsed.path,
    )

# ponytail: OAuth providers (Salesforce) used to be validated at
# boot — a missing SALESFORCE_CLIENT_ID would crash the container.
# Now: lazy validation. A deployment that doesn't use Salesforce
# starts clean; the first /oauth/start for salesforce surfaces a
# 503 with a clear message naming the missing env var. The same
# pattern applies to any future OAuth provider.

# ponytail: removed the OPENAI_API_KEY / DEEPGRAM_API_KEY /
# ELEVENLABS_API_KEY boot-time logs entirely. The platform is
# a multi-tenant provider: every user configures their own keys
# via Settings → API (persisted in tools_integrations), and the
# env vars are an internal config knob, not something the operator
# needs to see on every boot. The actual error path (both env
# var and per-user key missing at the call site) is already
# surfaced clearly by credentials_resolver.


def _safe_float(v) -> float | None:
    """Coerce agent-config JSON values to float, returning None on
    empty / non-numeric / out-of-band inputs. The agent row may store
    these as null (no override), a number, or — if the FE ever sends
    a string — something we can't trust. The DB CHECK constraints are
    the real safety net; this is just belt + suspenders."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _safe_int(v) -> int | None:
    """See _safe_float. Same coercion for integers (llm_max_tokens)."""
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def _resolve_twilio_credential(called_to, account_sid=None):
    """Resolve the Twilio auth token that can verify a webhook for `called_to`.

    Returns (token, account_sid, source, row_id). Settings is the source of
    truth: when the phone row carries no inline token we fall back to
    twilio_credentials, preferring the row's explicit FK, then the account
    SID Twilio signed with, then the user's most recent credential.

    All three Twilio entry points (/voice, /voice/cascade,
    /voice/transfer-fallback) MUST go through here. They previously each
    had their own copy, and the two callback routes had a weaker one that
    only read the inline column — so any number whose credential lives in
    Settings authenticated on the inbound leg and then failed closed with
    503 on every cascade/chain callback. See commit 592f552's follow-up.

    ponytail: async because it reads the DB, and it runs inside the
    /voice webhook — the event loop that also serves live calls. The
    reads go to the DB thread pool instead of blocking the loop.
    """
    token = sid = None
    source = "per-number"
    row_id = None
    if not called_to:
        return None, None, source, None
    try:
        from STT_server.db_phone_numbers import find_by_number
        row = await db_call(find_by_number, called_to)
    except Exception as exc:
        log.warning("[TWILIO] could not look up phone row for To=%s: %s", called_to, exc)
        return None, None, source, None
    if not row:
        return None, None, source, None
    row_id = row.get("id")
    token = row.get("twilio_auth_token") or None
    sid = row.get("twilio_account_sid") or None
    user_id = row.get("user_id")
    if token:
        return token, sid, source, row_id
    if not user_id:
        return None, sid, source, row_id
    try:
        from STT_server import db_twilio_credentials as _twcreds
        cred = None
        cred_id = row.get("twilio_credential_id")
        if cred_id:
            cred = await db_call(_twcreds.find_for_phone_number, cred_id, user_id)
            if cred and cred.get("auth_token"):
                source = f"settings:{cred_id}"
        if not (cred and cred.get("auth_token")):
            cred = await db_call(_twcreds.resolve_for_user, user_id, account_sid)
            if cred and cred.get("auth_token"):
                source = f"settings:{cred.get('id')}"
        if cred and cred.get("auth_token"):
            token = cred.get("auth_token")
            if not sid and cred.get("account_sid"):
                sid = cred.get("account_sid")
    except Exception as exc:
        log.warning("[TWILIO] settings credential fallback failed: %s", exc)
    return token, sid, source, row_id


def _resume_copy(language, custom=None):
    """What the agent says when a handoff chain ends with nobody home.

    Returns (welcome_message, system_note). Extracted from the media-stream
    start handler so the language branch is testable without standing up a
    websocket, and so the caller-facing sentence and the LLM instruction can
    never drift apart — they used to be two copies of the same if/else in
    one 25-line block, and the whole complaint was that a fully Spanish
    agent got the English one.

    `custom` is agents.transfer_unavailable_message. It matters that this
    goes into the NOTE, not only into welcome_message: on the resume path
    the model is already connected and it is the model's own reply the
    caller hears, so a greeting that is never played cannot be the control
    surface. Production heard "Sorry we cant connect your call, i can help
    u?" — the model paraphrasing an English note in a Spanish voice.

    Spanish is the default: the platform default is `es` (config
    DEFAULT_CALL_LANGUAGE, tenants, sessions), so an unset language must
    not resolve to English here.
    """
    from STT_server.domain.language import normalize_supported_language
    lang = normalize_supported_language(language)
    if custom and custom.strip():
        line = custom.strip()
        if lang == "en":
            note = (
                "System note: you just tried to transfer this call, but nobody "
                "answered and the call returned to you. Tell the caller "
                f"exactly this, word for word, and nothing else: {line} Then "
                "continue helping. Do NOT immediately re-invoke a transfer tool."
            )
        else:
            note = (
                "Nota del sistema: acabas de intentar transferir esta llamada, "
                "pero nadie contestó y la llamada volvió contigo. Dile al "
                f"cliente exactamente esto, palabra por palabra y nada más: "
                f"{line} Después sigue ayudándolo. NO invoques de inmediato "
                "otra herramienta de transferencia."
            )
        return line, note
    if lang == "en":
        return (
            "Sorry, nobody answered the transfer. How else can I help you?",
            "System note: you just tried to transfer this call, but nobody "
            "answered and the call returned to you. Tell the caller briefly "
            "and continue helping. Do NOT immediately re-invoke a transfer tool.",
        )
    return (
        "Disculpa, nadie contestó la transferencia. ¿En qué más te puedo ayudar?",
        "Nota del sistema: acabas de intentar transferir esta llamada, pero "
        "nadie contestó y la llamada volvió contigo. Díselo brevemente al "
        "cliente y sigue ayudando. NO invoques de inmediato otra herramienta "
        "de transferencia.",
    )


# ponytail: startup hook. On Postgres deployments, backfill any tenants
# that exist in the local JSON file but not yet in the DB (the in-memory
# tenant_store was ephemeral, so on a greenfield this is a no-op; the
# moment a JSON file appears the rows get picked up automatically).
#
# Deliberately NOT calling db_call_sessions.list_open_sessions() here:
# session_runtime.py still uses its in-memory dict and never writes to
# the call_sessions table, so a recovery sweep would always return [].
# Add that hook in the same PR that migrates session_runtime to
# db_call_sessions — keeping the two coupled avoids the false signal
# of "we have crash recovery" when we don't.
@asynccontextmanager
async def lifespan(app: FastAPI):
    # ponytail: the backfill writes to Postgres, so it runs on the DB
    # thread pool — the event loop is already serving traffic by the
    # time a lifespan hook runs on a reload.
    await db_call(db_tenants.backfill_from_json)
    # ponytail: the `nullify_stale_tool_integration_pointers()` boot
    # backfill is GONE. It ran
    #   UPDATE agent_tools SET integration_id = NULL WHERE integration_id IS NOT NULL
    # on every start, on the premise (commit 623d4e8) that the column was
    # vestigial because "tools dispatch from their own webhook_url".
    #
    # That premise is false, and the backfill silently broke the product:
    # a generic_webhook keeps its URL in
    # integrations.configuration.webhook_url and NEVER on the tool row,
    # so nullifying the pointer left the tool with no way to resolve an
    # endpoint. Both dispatchers then raised "missing webhook_url" and
    # the agent told the caller it could not save their data. It recurred
    # on every restart, and the Test Connection button kept reporting
    # green because that path reads the URL off the integration row.
    #
    # The dispatchers now resolve the URL through the integration (see
    # tool_executor.execute_tool_call), so the pointer is load-bearing and
    # must survive restarts. Deleting an integration that still has tools
    # bound returns 409 with the count and a "View tools" link — the FE
    # already surfaces both — which is the honest outcome: delete the tool
    # first instead of orphaning it behind a wiped foreign key.

    # ponyy: log OAuth provider status at boot so the operator
    # can see in the Railway deploy log whether Salesforce (or
    # any future OAuth provider) is configured WITHOUT having to
    # click Connect + read the 503. Validates each provider's
    # required env vars and logs a per-provider OK / missing
    # line. A consolidated "[oauth.boot] X/Y providers configured"
    # line gives the operator the upshot at a glance.
    try:
        from STT_server.services import oauth_providers as _oauth_boot_diag
        configured = 0
        for pid in _oauth_boot_diag.known_oauth_providers():
            ok, missing = _oauth_boot_diag.validate_oauth_env(pid)
            if ok:
                log.info("[oauth.boot] %s: configured (all env vars present)", pid)
                configured += 1
            else:
                # ponytail: the hint must name THIS provider's vars.
                # It used to be hardcoded to Salesforce, so a missing
                # dynamics365 config told the operator to set
                # SALESFORCE_* — sending them to the wrong provider.
                # `missing` already lists the exact names to set.
                log.warning(
                    "[oauth.boot] %s: missing env vars %s — register the app "
                    "with the provider, set these on the Railway service, "
                    "then restart.",
                    pid, list(missing),
                )
        total = len(_oauth_boot_diag.known_oauth_providers())
        log.info("[oauth.boot] %d/%d OAuth providers configured", configured, total)
    except Exception as exc:
        # Diagnostic is best-effort; a bad env config must not
        # prevent the BE from starting. The /oauth/start call
        # surfaces a clearer error to the operator anyway.
        log.warning("[oauth.boot] diagnostic failed: %s", exc)

    # ponytail: 2026-08-14 — pre-generate the static greeting WAVs at
    # boot so the first call after deploy doesn't pay the TTS TTFB
    # (the operator reported "el saludo llega después de 28 Segundos
    # de iniciada la llamada" without this — most of those 28 s are
    # Twilio WS handshake + buffering, all of which we skip when
    # /voice returns TwiML ``<Play>`` of a pre-existing file).
    # Best-effort: if the TTS provider is unreachable at boot the
    # task logs and continues; the /voice handler will lazily
    # generate the file on the next call.
    import asyncio
    from pathlib import Path
    from STT_server.services.greeting import pregenerate_greeting_at_startup

    static_dir = Path(os.path.dirname(__file__)) / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    try:
        from STT_server.config import (
            DEFAULT_TTS_PROVIDER,
            INITIAL_GREETING_TEXT_EN,
            INITIAL_GREETING_TEXT_ES,
        )

        def _resolve_api_key_for_provider(provider: str) -> str:
            """Resolve the TTS API key for boot-time pre-generation.

            Tries the per-user resolver first (canonical path) and
            falls back to the env-var lookup. Returns '' if neither
            yields a key — the pre-generation then skips this
            provider and the in-band greeting fires as a fallback.
            """
            try:
                from STT_server.services.credentials_resolver import resolve_provider
                creds = resolve_provider(None, provider)
                key = (creds.get("api_key") or "").strip()
                if key:
                    return key
            except Exception:
                pass
            return os.getenv(f"{provider.upper()}_API_KEY", "").strip()

        pregenerate_greeting_at_startup(
            static_dir=static_dir,
            texts={
                "en": INITIAL_GREETING_TEXT_EN,
                "es": INITIAL_GREETING_TEXT_ES,
            },
            voice_ids={"en": "", "es": ""},
            api_key_resolver=lambda: _resolve_api_key_for_provider(
                DEFAULT_TTS_PROVIDER
            ),
            tts_provider=DEFAULT_TTS_PROVIDER,
        )
    except Exception as exc:
        log.warning(
            "[startup] greeting pre-generation bootstrap failed: %s", exc,
        )

    # ponytail: emit a heartbeat log every 60s so Railway's container
    # cycles (if any) are visible — every "container alive Ns" line is a
    # proof the worker is up. If you see two of these in a row without
    # any other logs in between, the container just restarted.
    import asyncio

    async def _heartbeat():
        counter = {"n": 0}
        while True:
            # found in audit; preserve unless you know why — 60s is the
            # cadence for the "[heartbeat] container alive" log; not a
            # first-turn wait.
            await asyncio.sleep(60)
            counter["n"] += 1
            try:
                # ponytail: 2026-10-02 — INFO→DEBUG. One line per minute
                # per container forever, i.e. pure noise once the call
                # lifecycle itself is being logged. Railway's own
                # healthcheck covers liveness.
                log.debug("[heartbeat] container alive t+%ds", counter["n"] * 60)
            except Exception:
                # Log handler itself blew up — don't let the heartbeat
                # itself crash the worker.
                pass

    heartbeat_task = asyncio.create_task(_heartbeat())
    try:
        yield
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan)


# ponyy: global exception handler. FastAPI's default exception
# handler returns a JSONResponse with the right status code, but
# in some middleware chains the response phase can race and the
# CORS headers don't get added — the browser then reports a
# generic "CORS error" that hides the actual cause. This handler
# catches any unhandled Exception (NOT HTTPException, which has
# its own path) and returns a 500 with explicit CORS headers so
# the FE can show a useful error to the operator. The
# CORSMiddleware would normally do this for us, but having an
# explicit fallback is cheap insurance for the disconnect /
# callback / oauth-start paths where a bug would otherwise show
# up as a misleading CORS error.
@app.exception_handler(Exception)
async def _unhandled_exception_handler(request, exc):
    log.exception(
        "[unhandled] %s %s raised %s",
        request.method, request.url.path, type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "message": f"{type(exc).__name__}: {str(exc)[:300]}",
        },
        headers={
            "Access-Control-Allow-Origin": ", ".join(ALLOWED_ORIGINS) if ALLOWED_ORIGINS else "*",
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        },
    )

# CORS allowlist — comma-separated env var. Defaults include both
# the local dev origins AND the production Railway frontend
# (agentiafrontend-production.up.railway.app) so the deploy works
# out of the box without an explicit env var. Operators can override
# the list by setting ALLOWED_ORIGINS to a comma-separated list.
# ponytail: when this list doesn't include the FE origin, the
# browser reports a CORS error on every response (4xx and 5xx) even
# though the BE itself is fine — the symptom looks like a 500 even
# when it's just 401. Defaulting to the live Railway origin is the
# practical fix; security still rests on bearer-token auth.
_DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173,"
    "http://localhost:3000,"
    "http://127.0.0.1:5173,"
    "https://agentiafrontend-production.up.railway.app"
)
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get(
        "ALLOWED_ORIGINS",
        _DEFAULT_CORS_ORIGINS,
    ).split(",") if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# ponytail: log the active CORS allowlist at startup so a missing
# origin shows up immediately in the deploy logs instead of as a
# cryptic "No Access-Control-Allow-Origin" error in the browser.
log.debug("[CORS] allowed origins: %s", ALLOWED_ORIGINS)


# ponytail: bearer-token → request.state.user middleware so ownership
# checks (`request.state.user["user_id"]`) work in route handlers that
# declare ``dependencies=[Depends(require_auth)]`` (which discards the
# dep's return value). The middleware is best-effort: a missing /
# expired / invalid token simply leaves request.state.user unset;
# require_auth still raises 401 for protected routes. Public routes
# (e.g. /health, /voice webhook) ignore the state. Per-request lookup
# is cheap (in-process dict read) and runs only when a Bearer header
# is present.
@app.middleware("http")
async def _attach_user_state(request: Request, call_next):
    try:
        authz = request.headers.get("authorization") or request.headers.get("Authorization")
        if authz and authz.lower().startswith("bearer "):
            token = authz[7:].strip()
            if token:
                # Lazy import — keeps STT_Server.py import cheap and
                # avoids a circular reference (api.py imports from
                # here too).
                from STT_server.routes.api import _parse_expires_at, _resolve_session_entry
                entry = _resolve_session_entry(token)
                if entry is not None:
                    try:
                        expires_at = _parse_expires_at(entry["expires_at"])
                    except Exception:
                        entry = None
                    else:
                        from datetime import datetime, timezone as _tz
                        if datetime.now(_tz.utc) > expires_at:
                            entry = None
                if entry is not None:
                    request.state.user = dict(entry)
    except Exception:
        # Never let the middleware fail the request — require_auth
        # still has the dependency-injection gate for protected routes.
        log.exception("[auth] user-state middleware failed (continuing without)")
    return await call_next(request)


# Serve static files (e.g. static/greeting.wav) at /static
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Warm-up TTS removed: initial greeting/warm-up generation disabled per request.


@app.post("/voice")
async def voice(
    tenant_id: str = Query(default=None),
    request: Request = None,
) -> Response:
    """Twilio voice webhook. Accepts optional ?tenant_id= to link the call
    to a specific tenant's configuration (prompt, TTS provider, language, etc.).

    Also reads the form-encoded `To` field (the called number) and
    looks up the matching phone number in phone_numbers.json. If it
    has an agent linked, the agent_id is added to the stream's
    custom parameters so media_stream can pick it up at call start.

    We verify the X-Twilio-Signature header against the Twilio auth
    token. Reject any request whose signature doesn't match. No env
    fallback — Settings → Twilio (twilio_credentials) is the source of
    truth: the per-number inline token wins when present, otherwise we
    resolve the number's twilio_credential_id / matching SID / most
    recent credential for that user.
    """
    # ponytail: read the form once. Twilio sends it as
    # application/x-www-form-urlencoded; the signature verifier and
    # the agent-lookup both need the same dict. Caching it here
    # means the second consumer (the agent lookup later in this
    # function) just reuses form_dict instead of re-parsing the
    # body. FastAPI caches the body, so the second .form() would
    # work, but it's wasteful and confusing.
    form_dict: dict = {}
    parse_exc: Exception | None = None
    if request is not None:
        try:
            form = await request.form()
            # Convert to plain dict (form items are multi-dict-aware
            # but Twilio sends each key once). Convert values to str so
            # the signature helper sees the same shape Twilio signed.
            form_dict = {k: str(v) if v is not None else "" for k, v in form.items()}
        except Exception as exc:
            parse_exc = exc
            form_dict = {}
    # ponytail: always log the inbound request at WARNING level so the
    # next "no agent_id in customParameters" regression doesn't go
    # silent. The earlier INFO log was being filtered out and the
    # operator couldn't tell whether /voice was even being called.
    log.warning(
        "[VOICE] hit form_keys=%s parse_ok=%s to=%s ct=%s parse_exc=%s",
        sorted(form_dict.keys()),
        parse_exc is None,
        form_dict.get("To") or form_dict.get("to") or "(missing)",
        request.headers.get("content-type", "(missing)") if request else "(no-request)",
        f"{type(parse_exc).__name__}: {parse_exc}" if parse_exc else "(none)",
    )

    # ponytail: FAIL-CLOSED on parse failure. The previous version
    # only ran the signature check `if form_dict:` — a missing or
    # unparseable form body silently bypassed authentication and
    # fell through to TwiML generation. A bot hitting /voice with
    # `Content-Length: 0` got the agent's TwiML for free. Refuse the
    # request before TwiML is generated; the operator sees the
    # warning and Twilio sees a non-2xx so it doesn't keep retrying.
    if parse_exc is not None or not form_dict:
        log.error(
            "[VOICE] refusing /voice: empty or unparseable form body "
            "from %s (parse_exc=%s). The previous code returned 200 "
            "TwiML anyway — that was a fail-open.",
            request.client.host if request and request.client else "?",
            parse_exc,
        )
        return Response(
            content="Bad Request: empty form body",
            status_code=400,
        )

    # ponytail: per-number Twilio auth token. Twilio signs each webhook
    # with the auth token of the Twilio account that owns the phone
    # number that's calling. The user enters that token via
    # ModalConnectNumber; if missing, REJECT the call — there's no
    # fallback to a global credential (removed per the spec).
    per_number_token, per_number_sid, token_source, per_number_row_id = await _resolve_twilio_credential(
        form_dict.get("To") or form_dict.get("to"),
        form_dict.get("AccountSid") or form_dict.get("accountsid"),
    )
    from STT_server.adapters.twilio_api import validate_twilio_signature
    called_to = form_dict.get("To") or form_dict.get("to")
    token_to_check = per_number_token
    # ponytail: refuse only when neither the row nor Settings has a
    # token. Settings (twilio_credentials) is the source of truth, so a
    # number without inline creds still routes when the user validated
    # the sub-account in Settings → Twilio.
    if not token_to_check:
        log.error(
            "[VOICE] phone row %s has no twilio_auth_token and no Settings "
            "credential — refusing inbound call to To=%s. Save the Twilio "
            "subaccount in Settings → Twilio.",
            per_number_row_id or "(unresolved)",
            called_to or "(missing)",
        )
        return Response(
            content="Phone number has no Twilio auth token configured. "
                   "Save the Twilio subaccount in Settings → Twilio.",
            status_code=503,
        )
    if token_source != "per-number":
        log.info("[VOICE] phone row %s using Settings credential (%s)", per_number_row_id, token_source)
    # Twilio always signs webhooks. A missing signature with a
    # configured token is suspicious (proxy stripping the header,
    # or someone bypassing the check).
    sig = request.headers.get("X-Twilio-Signature", "")
    if not sig:
        return Response(content="missing signature", status_code=403)
    # Twilio signs the URL the request hit. When the
    # request goes through a reverse proxy (Railway, Cloudflare)
    # the Host header reflects the public hostname but the path
    # the signature was computed against is the original
    # PUBLIC_URL path. We rebuild the URL from PUBLIC_URL +
    # request.url.path so signature verification works behind a
    # proxy.
    signature_url = f"{PUBLIC_URL.rstrip('/')}{request.url.path}"
    if request.url.query:
        signature_url += f"?{request.url.query}"
    # ponytail: log the ingredients so the next "invalid signature"
    # doesn't need a redeploy cycle to triage. Twilio signs the
    # URL exactly as it sent the webhook; if PUBLIC_URL diverges
    # (typo in env, trailing slash, http vs https) the signature
    # mismatch is silent.
    if not validate_twilio_signature(
        token_to_check, signature_url, sig, form_dict
    ):
        log.warning(
            "[VOICE] invalid Twilio signature from %s (per_number=%s) "
            "public_url=%r sig_url=%r tok_prefix=%s... recv_sig_prefix=%s...",
            request.client.host if request.client else "?",
            bool(per_number_token),
            PUBLIC_URL,
            signature_url,
            token_to_check[:8],
            sig[:8],
        )
        return Response(content="invalid signature", status_code=403)

    ws_url = PUBLIC_URL.rstrip("/")

    if ws_url.startswith("https://"):
        ws_url = "wss://" + ws_url[8:]
    elif ws_url.startswith("http://"):
        ws_url = "ws://" + ws_url[7:]
    else:
        ws_url = "wss://" + ws_url

    # Resolve agent_id from the called number (if any). Twilio POSTs
    # the called number as form-encoded 'To' (E.164, like +15551234567).
    # We look it up in phone_numbers.json and pass agent_id to the
    # stream so media_stream can read it from customParameters and
    # pull the per-agent prompt + welcome_message.
    stream_params = []
    if tenant_id:
        stream_params.append(f'<Parameter name="tenant_id" value="{tenant_id}" />')

    agent_id = None
    try:
        # M5: reuse form_dict instead of re-parsing the body.
        called_to = form_dict.get("To") or form_dict.get("to")
        if called_to:
            e164 = str(called_to).strip()
            from STT_server.db_phone_numbers import find_by_number as find_num
            num_row = await db_call(find_num, e164)
            if num_row:
                agent_id = num_row.get("agent") or None
                # ponytail: log at WARNING so it shows up in the same
                # stream the user reads for errors. INFO was being
                # filtered out and the operator couldn't tell whether
                # the lookup matched or just returned an empty row.
                log.warning(
                    "[VOICE] matched phone %s -> agent_id=%s (db=%s, row_id=%s)",
                    e164, agent_id, "postgres" if is_postgres() else "json",
                    num_row.get("id"),
                )
            else:
                # ponytail: loud "no match" log. Before this, a None
                # return silently dropped the call into the no-agent
                # branch and the user had no way to know whether the
                # lookup ran or failed. Same WARNING level so it sits
                # next to the AGENT/STT warnings they'll grep for.
                log.warning(
                    "[VOICE] no phone_numbers row matched 'To=%s' (digits=%s). "
                    "Either the number isn't in the table or its stored value "
                    "isn't comparable to the E.164 Twilio sent.",
                    called_to, re.sub(r"\D", "", e164),
                )
    except Exception as exc:
        log.warning("[VOICE] failed to look up phone number for agent: %s", exc)

    if agent_id:
        stream_params.append(f'<Parameter name="agent_id" value="{agent_id}" />')

    if not await db_call(validate_webhook_scope, called_to, agent_id, tenant_id):
        return Response(content="invalid call scope", status_code=403)
    stream_params_str = ''.join(stream_params)

    # ponytail: 2026-08-14 — TwiML ``<Play>`` of a pre-generated static
    # greeting is OPT-IN (default OFF). The previous default-permissive
    # behaviour caused the operator to see 30+ seconds of dead silence
    # on every call: when the boot pre-generation had failed (no TTS
    # API key was resolvable at user_id=None), the static file did
    # NOT exist, the URL was a 404, and Twilio waited for the
    # configured 404 timeout before opening the WebSocket. The WS
    # audio was lost during that wait and the user heard nothing.
    # With the opt-in default below, /voice returns plain
    # ``<Connect>`` TwiML unless the pre-generation is known to have
    # succeeded. The in-band greeting (which already has
    # INITIAL_GREETING_MAX_CHARS + MIN_UTTERANCE_VOICE_FRAMES
    # protecting it) fires after the WS opens — same behaviour the
    # operator had before commit fc4da91.
    from STT_server.config import INITIAL_GREETING_TWIML_PLAY
    play_section = ""
    if INITIAL_GREETING_TWIML_PLAY:
        try:
            from pathlib import Path
            from STT_server.services.greeting import static_greeting_path
            static_dir = Path(os.path.dirname(__file__)) / "static"
            static_dir.mkdir(parents=True, exist_ok=True)
            # The /voice webhook doesn't know which language the call
            # is yet — the agent's preferred_language is set later in
            # the start event. Default to ES (the operator's primary
            # market).
            lang = (os.getenv("DEFAULT_CALL_LANGUAGE", "es") or "es").strip().lower()
            if not lang.startswith("en"):
                lang = "es"
            greeting_path = static_greeting_path(static_dir, lang)
            if greeting_path.exists() and greeting_path.stat().st_size > 44:
                play_section = (
                    f'<Play>{PUBLIC_URL.rstrip("/")}/static/{greeting_path.name}</Play>'
                )
                log.info(
                    "[VOICE] including TwiML <Play> for greeting %s (%.1f KB)",
                    greeting_path.name,
                    greeting_path.stat().st_size / 1024,
                )
        except Exception as exc:
            log.warning("[VOICE] could not build TwiML <Play>: %s", exc)

    # ponytail: bug history. This template used {stream_params} (a
    # Python list), which rendered as ['<Parameter .../>', ...] inside
    # the <Stream> element. Twilio's TwiML parser treated that literal
    # text as a child text node, NOT as <Parameter> elements, and
    # silently dropped them. Net effect: the WebSocket 'start' event
    # arrived with customParameters={} and the call ran without an
    # agent_id (see [AGENT] has no agent_id in customParameters log).
    # stream_params_str was already joined above for exactly this
    # purpose; use it.
    from STT_server.services.transfer_cascade import (
        parse_cascade_with_ids, resolve_cascade_steps,
        dial_twiml, connect_stream_twiml, cascade_action_url, hangup_twiml,
        PHASE_PRE_AI, PHASE_POST_AI, ACTION_DIAL, ACTION_END_CALL,
        decide_routing,
        plan_from_steps, advance_plan, caller_alive_from_call_status,
    )
    from STT_server.services.call_plan import (
        seal_call_plan, open_call_plan, routing_limits as _routing_limits,
    )

    # ponytail: pre-AI transfer cascade (021). When the agent owns a
    # non-empty cascade, the caller hears ringing humans first — zero
    # STT/LLM/TTS runs until every step goes unanswered, then the
    # call falls through to the normal AI stream below. Empty cascade
    # = today's behaviour, byte-identical TwiML.
    if agent_id:
        try:
            from STT_server.db_agents import get_agent as _get_agent
            _agent_row = await db_call(_get_agent, agent_id)
            _raw_cascade = (_agent_row or {}).get("transfer_cascade")
            # ponytail: timeout atomicity (runtime half). Tool-linked
            # entries resolve destination + timeout from the live tool
            # rows, so a stale persisted snapshot (tool=37/snapshot=20
            # after an arbitrary failure) still rings 37. Raw entries
            # keep their snapshot values. A TECHNICAL lookup failure is
            # NOT a missing tool: we pass None so the resolver returns
            # snapshots verbatim AND log at error — degraded, explicit,
            # never mistaken for a legacy broken reference. Same pattern
            # (and cost: one indexed tools query per call) the
            # transfer-fallback path already pays.
            _tools_by_id: dict | None = {}
            try:
                if _agent_row and _agent_row.get("user_id"):
                    from STT_server.db_tools import list_tools as _list_tools
                    _tool_rows = await db_call(
                        _list_tools, _agent_row["user_id"], agent_id=agent_id
                    )
                    for _t in _tool_rows or []:
                        if isinstance(_t, dict) and _t.get("id"):
                            _tools_by_id[_t["id"]] = _t
            except Exception as _txc:
                log.error(
                    "[VOICE] cascade tool lookup FAILED for agent %s (%s) — "
                    "ringing snapshot timeouts, which may be stale",
                    agent_id, _txc,
                )
                _tools_by_id = None
            _steps = resolve_cascade_steps(parse_cascade_with_ids(_raw_cascade), _tools_by_id)
        except Exception as exc:
            log.warning("[VOICE] cascade lookup failed for agent %s: %s", agent_id, exc)
            _steps = []

        # ponytail: 026 · AI-first dates. On a date the operator flagged
        # (company holiday, special closure) the pre-AI cascade must not
        # ring anybody — the AI answers on the first ring and the humans
        # become the post-AI chain instead. Falling through to the
        # connect_stream_twiml below is the whole feature: the chain is
        # still there, turn_manager resolves it from live config the
        # moment the AI hands off, so nothing is lost but the initial
        # ringing. Checked AFTER the cascade is resolved so the flag and
        # the cascade are read from the same agent row.
        _ai_first = False
        if _agent_row and _agent_row.get("ai_first_dates"):
            try:
                from STT_server.services.ai_first_dates import agent_answers_ai_first

                _tz_name = None
                if _agent_row.get("user_id"):
                    from STT_server.db_settings import get_settings as _get_settings
                    _settings = await db_call(_get_settings, _agent_row["user_id"])
                    _tz_name = (_settings or {}).get("timezone")
                _ai_first = agent_answers_ai_first(_agent_row, _tz_name)
            except Exception as exc:
                # A holiday lookup must never cost us the call: degrade to
                # the configured handoff order, which is today's behaviour.
                log.error(
                    "[VOICE] ai_first_dates check failed for agent %s (%s) — "
                    "falling back to the normal handoff order",
                    agent_id, exc,
                )
                _ai_first = False

        if _steps and not _ai_first:
            first = _steps[0]
            # ponytail: Policy A. Freeze what THIS call will ring, then
            # seal it into the action URL. From here the call reads the
            # plan, not live config: a tool delete, a tool edit, a
            # re-assignment or a DB outage cannot move this call. The
            # next call reads the new config. Sealed (Fernet) so the
            # E.164s never land in an access log or a trace.
            #
            # ponytail: the plan holds the PENDING steps. The first
            # destination is dialed right now, so by the time the
            # callback arrives it is already gone. Sealing the WHOLE
            # list made the callback ring it a second time: the human
            # answered (or waited) twice, and the call burned another
            # ring budget. The callback reads the plan's steps as the
            # pending ones, so the first step must not be in it.
            _plan = plan_from_steps(
                PHASE_PRE_AI, _steps[1:],
                (form_dict.get("CallSid") or form_dict.get("callSid") or "").strip(),
            )
            _sealed = seal_call_plan(_plan)
            log.warning(
                "[VOICE] agent %s has %d-step cascade, dialing %s first "
                "(plan_sealed=%s)",
                agent_id, len(_steps), first["destination"], bool(_sealed),
            )
            return Response(
                content=dial_twiml(
                    first["destination"],
                    first["timeout_sec"],
                    cascade_action_url(
                        PUBLIC_URL, agent_id, 1,
                        tenant_id=tenant_id,
                        plan=_sealed,
                    ),
                ),
                media_type="application/xml",
            )

        if _ai_first and _steps:
            # Loud on purpose: the operator needs to see in the logs that
            # a flagged date swallowed the cascade, otherwise a holiday
            # that silently routes every call to the AI looks identical
            # to a misconfigured cascade.
            log.warning(
                "[VOICE] agent %s is on an AI-first date — skipping the "
                "%d-step cascade, the AI answers first", agent_id, len(_steps),
            )

    sealed_params = await db_call(seal_stream_parameters, stream_params_str, form_dict)
    twiml = connect_stream_twiml(ws_url, sealed_params, play_section)

    return Response(content=twiml, media_type="application/xml")


@app.post("/voice/cascade")
async def voice_cascade(
    agent_id: str = Query(default=None),
    step: int = Query(default=0),
    tenant_id: str = Query(default=None),
    plan: str = Query(default=""),
    request: Request = None,
) -> Response:
    """Next step of a pre-AI transfer cascade. Twilio POSTs here when a
    <Dial> step ends (DialCallStatus = no-answer / busy / failed /
    cancel / completed).

    Same signature model as /voice (per-number token from the `To`
    field). Missing agent/step or an empty cascade falls through to
    the AI stream so a misconfigured callback never dead-airs the
    caller.

    NOTE on ``completed``: it does NOT mean the caller hung up — it is
    the DIALED leg's status, and completed there means the human
    answered and then the leg ended. The caller is typically still
    connected, so this route keeps them and advances to the next step
    rather than hanging up. The webhook's separate CallStatus field is
    what would reveal a departed caller; this route does not read it yet
    (decide_routing receives caller_alive=None). See also
    decide_routing's docstring.
    """
    form_dict: dict = {}
    if request is not None:
        try:
            form = await request.form()
            form_dict = {k: str(v) if v is not None else "" for k, v in form.items()}
        except Exception:
            form_dict = {}
    status = (form_dict.get("DialCallStatus") or "").strip().lower()

    from STT_server.adapters.twilio_api import validate_twilio_signature
    called_to = form_dict.get("To") or form_dict.get("to")
    token_to_check, _cascade_sid, _cascade_src, _cascade_row = await _resolve_twilio_credential(
        called_to, form_dict.get("AccountSid") or form_dict.get("accountsid"),
    )
    if not token_to_check:
        # ponytail: same fail-closed rule as /voice — a cascade step
        # without a resolvable credential never dials. Without this a
        # number that lost its Settings credential would keep ringing
        # humans on an unauthenticated callback.
        log.warning(
            "[VOICE] cascade callback without resolvable credential "
            "(agent=%s step=%s) — refusing with 503",
            agent_id, step,
        )
        return Response(
            content="Phone number has no Twilio auth token configured.",
            status_code=503,
        )
    sig = request.headers.get("X-Twilio-Signature", "") if request else ""
    signature_url = f"{PUBLIC_URL.rstrip('/')}{request.url.path}"
    if request.url.query:
        signature_url += f"?{request.url.query}"
    if not sig or not validate_twilio_signature(
        token_to_check, signature_url, sig, form_dict
    ):
        log.warning(
            "[VOICE] cascade callback invalid signature (agent=%s step=%s) — 403",
            agent_id, step,
        )
        return Response(content="invalid signature", status_code=403)

    if not await db_call(validate_webhook_scope, called_to, agent_id, tenant_id):
        return Response(content="invalid call scope", status_code=403)
    call_sid_log = (form_dict.get("CallSid") or form_dict.get("callSid") or "")[:20]
    # ponytail: the FULL CallSid, for binding the sealed plan to this
    # call. call_sid_log is truncated to 20 chars for logging, and a
    # Twilio CallSid is ~34, so it cannot be used for an equality check.
    caller_sid = (form_dict.get("CallSid") or form_dict.get("callSid") or "").strip()
    # ponytail: completed = human answered then Dial leg completed. Keep
    # the caller — advance to next destination instead of Hangup. The
    # wording avoids claiming who hung up (Twilio only says completed).
    if status == "completed":
        log.warning(
            "[VOICE] cascade destination answered and Dial leg completed — advancing (agent=%s step=%s callSid=%s)",
            agent_id, step, call_sid_log or "?",
        )

    from STT_server.services.transfer_cascade import (
        parse_cascade_with_ids, resolve_cascade_steps,
        dial_twiml, connect_stream_twiml, cascade_action_url, hangup_twiml,
        PHASE_PRE_AI, PHASE_POST_AI, ACTION_DIAL, ACTION_END_CALL,
        decide_routing, plan_from_steps, advance_plan,
        caller_alive_from_call_status,
    )
    from STT_server.services.call_plan import (
        seal_call_plan, open_call_plan, routing_limits as _routing_limits,
    )
    from STT_server.db_agents import get_agent as _get_agent
    try:
        agent_row = await db_call(_get_agent, agent_id) if agent_id else None
    except Exception:
        agent_row = None
    # ponytail: same canonical resolution as /voice (see above) — every
    # cascade step re-resolves tool-linked entries from the live tool
    # rows so a new call never rings a stale snapshot timeout. Technical
    # lookup failure passes None (verbatim snapshots + error log), never
    # disguised as missing tools.
    try:
        _cascade_tools_by_id: dict | None = {}
        if agent_row and agent_row.get("user_id"):
            from STT_server.db_tools import list_tools as _list_tools
            _cascade_rows = await db_call(
                _list_tools, agent_row["user_id"], agent_id=agent_id
            )
            for _t in _cascade_rows or []:
                if isinstance(_t, dict) and _t.get("id"):
                    _cascade_tools_by_id[_t["id"]] = _t
    except Exception as exc:
        log.error(
            "[VOICE] cascade tool lookup FAILED for agent %s (%s) — "
            "ringing snapshot timeouts, which may be stale",
            agent_id, exc,
        )
        _cascade_tools_by_id = None
    try:
        steps = resolve_cascade_steps(
            parse_cascade_with_ids((agent_row or {}).get("transfer_cascade")),
            _cascade_tools_by_id,
        )
    except Exception as exc:
        log.warning("[VOICE] cascade resolve failed for agent %s: %s", agent_id, exc)
        steps = parse_cascade_with_ids((agent_row or {}).get("transfer_cascade"))

    ws_url = PUBLIC_URL.rstrip("/")
    if ws_url.startswith("https://"):
        ws_url = "wss://" + ws_url[8:]
    elif ws_url.startswith("http://"):
        ws_url = "ws://" + ws_url[7:]
    else:
        ws_url = "wss://" + ws_url
    stream_params = []
    if tenant_id:
        stream_params.append(f'<Parameter name="tenant_id" value="{tenant_id}" />')
    if agent_id:
        stream_params.append(f'<Parameter name="agent_id" value="{agent_id}" />')

    try:
        idx = int(step)
    except (TypeError, ValueError):
        idx = len(steps)
    # ponytail: Policy A. A sealed plan on the action URL is AUTHORITATIVE:
    # this call rings what /voice froze, so a tool delete/edit or a DB
    # outage cannot move it. No plan means the call started before this
    # shipped (mid-deploy) or sealing failed, and we fall back to live
    # config — today's behaviour, never silence.
    _plan = open_call_plan(plan, caller_sid)
    if _plan is not None:
        _pending = list(_plan.steps)
    else:
        _pending = steps[idx:] if 0 <= idx < len(steps) else []
    # ponytail: real caller liveness. CallStatus is the PARENT call's
    # state, distinct from DialCallStatus (the dialed leg). A terminal
    # parent means the caller is gone: never ring another number.
    _alive = caller_alive_from_call_status(form_dict.get("CallStatus"))
    _decision = decide_routing(
        PHASE_PRE_AI, status, _alive, _pending,
        rounds_used=_plan.rounds_used if _plan else 0,
        dial_attempts=_plan.dial_attempts if _plan else 0,
        handoff_disabled=_plan.handoff_disabled if _plan else False,
        limits=_routing_limits(),
    )
    if _decision.action == ACTION_END_CALL:
        # ponytail: the caller is gone (terminal CallStatus). Do NOT open
        # a stream — that bills a WebSocket talking to dead air until the
        # idle monitor fires. Explicit <Hangup/>.
        log.warning(
            "[VOICE] cascade ended for CallSid=%s agent=%s DialStatus=%s "
            "caller_alive=False reason=%s — hanging up",
            call_sid_log or "?", agent_id, status or "?", _decision.reason,
        )
        return Response(content=hangup_twiml(), media_type="application/xml")
    if _decision.action == ACTION_DIAL:
        _next_step = idx + _decision.chosen_index + 1
        # ponytail: _pending is RoutingStep objects when it came from the
        # sealed plan, and plain dicts on the legacy live-config path.
        # Read the destination without caring which, or the legacy path
        # dies on AttributeError and takes the call with it.
        _nxt_raw = (
            _pending[_decision.chosen_index + 1]
            if _decision.chosen_index + 1 < len(_pending) else None
        )
        if _nxt_raw is None:
            _next_dest = "AI"
        else:
            _next_dest = (
                getattr(_nxt_raw, "destination", None)
                or (_nxt_raw.get("destination") if isinstance(_nxt_raw, dict) else None)
                or "AI"
            )
        _next_plan = advance_plan(
            _plan or plan_from_steps(PHASE_PRE_AI, _pending), _decision,
        )
        log.warning(
            "[VOICE] routing next human for CallSid=%s pos=%d/%d agent=%s dest=%s type=human timeout=%s prev_status=%s caller_alive=%s reason=%s next=%s attempts=%d",
            call_sid_log or "?", _next_step, len(_pending), agent_id,
            _decision.destination, _decision.timeout_sec,
            _decision.dial_status or "?", _alive, _decision.reason,
            _next_dest, _next_plan.dial_attempts,
        )
        return Response(
            content=dial_twiml(
                _decision.destination,
                _decision.timeout_sec,
                cascade_action_url(
                    PUBLIC_URL, agent_id, _next_step,
                    tenant_id=tenant_id,
                    plan=seal_call_plan(_next_plan),
                ),
            ),
            media_type="application/xml",
        )
    log.warning(
        "[VOICE] routing cascade ended for CallSid=%s agent=%s pos=%d DialStatus=%s caller_alive=%s — falling through to AI (type=ai) reason=%s next=ai",
        call_sid_log or "?", agent_id, idx, status or "?", _alive,
        _decision.reason,
    )
    return Response(
        content=connect_stream_twiml(ws_url, await db_call(seal_stream_parameters, ''.join(stream_params), form_dict)),
        media_type="application/xml",
    )


@app.post("/voice/transfer-fallback")
async def voice_transfer_fallback(
    agent_id: str = Query(default=None),
    remaining: str = Query(default=""),
    tenant_id: str = Query(default=None),
    plan: str = Query(default=""),
    request: Request = None,
) -> Response:
    """Next link of an ordered transfer chain. Twilio POSTs here when a
    chain <Dial> ends (no-answer / busy / failed / cancel / completed).

    Same signature model as /voice/cascade (per-number token from the
    `To` field, fail-closed 503/403).

    NOTE on ``completed``: it does NOT mean the caller hung up. Twilio
    reports DialCallStatus (what happened to the DIALED leg) and
    CallStatus (what happened to the parent call) as two independent
    fields; ``completed`` on the dialed leg means the human answered and
    then the leg ended, with the caller typically still connected. This
    route keeps the caller and advances to the next link. It does NOT
    read CallStatus, so it cannot yet tell A (leg ended, caller alive)
    from B (caller gone) — see decide_routing's caller_alive, which
    currently receives None here.

    Otherwise Dial the next remaining tool id; when none remain, fall
    back to <Connect><Stream> so the AI resumes the call
    (transfer_resume=1 tells the stream setup to skip the greeting and
    carry the pre-transfer conversation back in).

    Stateless: remaining ids ride the query; destinations/timeouts are
    re-resolved from the tool rows so an edited tool applies to
    in-flight chains.
    """
    form_dict: dict = {}
    if request is not None:
        try:
            form = await request.form()
            form_dict = {k: str(v) if v is not None else "" for k, v in form.items()}
        except Exception:
            form_dict = {}
    status = (form_dict.get("DialCallStatus") or "").strip().lower()

    from STT_server.adapters.twilio_api import validate_twilio_signature
    called_to2 = form_dict.get("To") or form_dict.get("to")
    token_to_check, _fb_sid, _fb_src, _fb_row = await _resolve_twilio_credential(
        called_to2, form_dict.get("AccountSid") or form_dict.get("accountsid"),
    )
    if not token_to_check:
        log.warning(
            "[VOICE] transfer-fallback without resolvable credential "
            "(agent=%s) — refusing with 503",
            agent_id,
        )
        return Response(
            content="Phone number has no Twilio auth token configured.",
            status_code=503,
        )
    sig = request.headers.get("X-Twilio-Signature", "") if request else ""
    signature_url = f"{PUBLIC_URL.rstrip('/')}{request.url.path}"
    if request.url.query:
        signature_url += f"?{request.url.query}"
    if not sig or not validate_twilio_signature(
        token_to_check, signature_url, sig, form_dict
    ):
        log.warning(
            "[VOICE] transfer-fallback invalid signature (agent=%s) — 403",
            agent_id,
        )
        return Response(content="invalid signature", status_code=403)

    if not await db_call(validate_webhook_scope, called_to2, agent_id, tenant_id):
        return Response(content="invalid call scope", status_code=403)
    call_sid_log2 = (form_dict.get("CallSid") or form_dict.get("callSid") or "")[:20]
    # ponytail: FULL CallSid for binding the sealed plan to this call;
    # call_sid_log2 is truncated for logging only.
    caller_sid2 = (form_dict.get("CallSid") or form_dict.get("callSid") or "").strip()
    # ponytail: completed = Dial leg completed after answer. Keep caller.
    if status == "completed":
        log.warning(
            "[VOICE] transfer chain destination answered and Dial leg completed — advancing (agent=%s callSid=%s)",
            agent_id, call_sid_log2 or "?",
        )

    from STT_server.services.transfer_cascade import (
        dial_twiml, connect_stream_twiml, transfer_fallback_url,
        build_transfer_chain, hangup_twiml,
        PHASE_POST_AI, ACTION_DIAL, ACTION_END_CALL, decide_routing,
        plan_from_steps, advance_plan, caller_alive_from_call_status,
    )
    from STT_server.services.call_plan import (
        seal_call_plan, open_call_plan, routing_limits as _routing_limits,
    )
    from STT_server.db_agents import get_agent as _get_agent
    from STT_server.db_tools import list_tools as _list_tools
    try:
        agent_row = await db_call(_get_agent, agent_id) if agent_id else None
    except Exception:
        agent_row = None
    ids = [x.strip() for x in (remaining or "").split(",") if x.strip()]
    tools_by_id: dict = {}
    try:
        if agent_row and agent_row.get("user_id"):
            _fallback_rows = await db_call(
                _list_tools, agent_row["user_id"], agent_id=agent_id
            )
            for t in _fallback_rows or []:
                if isinstance(t, dict) and t.get("id"):
                    tools_by_id[t["id"]] = t
    except Exception as exc:
        log.warning("[VOICE] transfer-fallback tool lookup failed: %s", exc)

    ws_url = PUBLIC_URL.rstrip("/")
    if ws_url.startswith("https://"):
        ws_url = "wss://" + ws_url[8:]
    elif ws_url.startswith("http://"):
        ws_url = "ws://" + ws_url[7:]
    else:
        ws_url = "wss://" + ws_url
    stream_params = []
    if tenant_id:
        stream_params.append(f'<Parameter name="tenant_id" value="{tenant_id}" />')
    if agent_id:
        stream_params.append(f'<Parameter name="agent_id" value="{agent_id}" />')

    # A configured chain is authoritative: start at its first destination
    # regardless of which transfer tool the model invoked.
    chain = build_transfer_chain(ids[0] if ids else "", ids, tools_by_id)
    # ponytail: Policy A. The sealed plan is AUTHORITATIVE — it is what
    # turn_manager froze for this call, so a tool delete/edit or a DB
    # outage cannot move it. Absent plan = the call predates this feature
    # or sealing failed, and we resolve from live config as before.
    _plan = open_call_plan(plan, caller_sid2)
    _pending = list(_plan.steps) if _plan is not None else chain
    # ponytail: real caller liveness from the PARENT call status, which
    # is a different field from DialCallStatus (the dialed leg).
    _alive = caller_alive_from_call_status(form_dict.get("CallStatus"))
    _decision = decide_routing(
        PHASE_POST_AI, status, _alive, _pending,
        rounds_used=_plan.rounds_used if _plan else 0,
        dial_attempts=_plan.dial_attempts if _plan else 0,
        handoff_disabled=_plan.handoff_disabled if _plan else False,
        limits=_routing_limits(),
    )
    if _decision.action == ACTION_END_CALL:
        # ponytail: same reason as the cascade — a departed caller must
        # not get a <Connect><Stream>. See hangup_twiml().
        log.warning(
            "[VOICE] transfer ended for CallSid=%s agent=%s DialStatus=%s "
            "caller_alive=False reason=%s — hanging up",
            call_sid_log2 or "?", agent_id, status or "?", _decision.reason,
        )
        return Response(content=hangup_twiml(), media_type="application/xml")
    if _decision.action == ACTION_DIAL:
        _rest = _decision.rest
        _after = [
            s.get("tool_id") or s.get("id") for s in _rest
            if getattr(s, "tool_id", None) or (isinstance(s, dict) and s.get("id"))
        ]
        _next_label = _after[0] if _after else "AI"
        _next_plan = advance_plan(
            _plan or plan_from_steps(PHASE_POST_AI, _pending), _decision,
        )
        log.warning(
            "[VOICE] routing next human for CallSid=%s agent=%s dest=%s (%s) type=human timeout=%s prev_status=%s caller_alive=%s reason=%s next=%s remaining=%d round=%d/%d attempts=%d",
            call_sid_log2 or "?", agent_id, _decision.destination,
            _decision.label or "-", _decision.timeout_sec,
            _decision.dial_status or "?", _alive, _decision.reason,
            _next_label, len(_after), _next_plan.rounds_used,
            _routing_limits().max_handoff_rounds, _next_plan.dial_attempts,
        )
        return Response(
            content=dial_twiml(
                _decision.destination,
                _decision.timeout_sec,
                transfer_fallback_url(
                    PUBLIC_URL, agent_id, _after,
                    tenant_id=tenant_id,
                    plan=seal_call_plan(_next_plan),
                ),
            ),
            media_type="application/xml",
        )
    log.warning(
        "[VOICE] routing ended for CallSid=%s agent=%s DialStatus=%s caller_alive=%s — returning to AI (type=ai) reason=%s next=ai handoff_disabled=%s",
        call_sid_log2 or "?", agent_id, status or "?", _alive,
        _decision.reason, _decision.handoff_disabled,
    )
    stream_params.append('<Parameter name="transfer_resume" value="1" />')
    # ponytail: hand the loop counters to the AI session so the tool
    # executor can refuse a 4th handoff as a REAL guard, not a sentence
    # in the prompt. Also the sticky disabled flag when a limit was hit.
    _final = advance_plan(
        _plan or plan_from_steps(PHASE_POST_AI, _pending), _decision,
    )
    _sealed_final = seal_call_plan(_final)
    if _sealed_final:
        stream_params.append(
            f'<Parameter name="call_plan" value="{_sealed_final}" />'
        )
    if _final.handoff_disabled:
        stream_params.append('<Parameter name="handoff_disabled" value="1" />')
    return Response(
        content=connect_stream_twiml(ws_url, await db_call(seal_stream_parameters, ''.join(stream_params), form_dict)),
        media_type="application/xml",
    )

def _speaking_stuck_reason(session: CallSession, now: float) -> str | None:
    """Why assistant_speaking should be force-cleared, or None to leave it.

    Pure function of session state so it is unit-testable without running
    the watchdog loop. Two reasons, checked in order:

    1. "past-expected-end": playback counted N frames, so the audio should
       have finished at started_at + N * 20 ms + margin. If we are past
       that, the mark ack was lost. This unsticks a 2 s reply in ~5 s and
       a 9 s greeting in ~12 s.
    2. "over-absolute-cap": flat 30 s backstop for turns where no frames
       were ever counted.

    The expected_end > started_at guard makes this safe across turns: a
    fresh turn that has not sent its first frame yet still carries the
    previous turn's (past) expected_end, and without it we would kill the
    new turn instantly.
    """
    if not session.assistant_speaking:
        return None
    started_at = session.assistant_started_at
    if started_at is None:
        return None
    expected_end = session.assistant_expected_end_at
    if (
        expected_end is not None
        and expected_end > started_at
        and now > expected_end
    ):
        return "past-expected-end"
    if now - started_at > 30:
        return "over-absolute-cap"
    return None


async def _watchdog_assistant_speaking(session: CallSession) -> None:
    """H5 from the call-flow audit: force-reset assistant_speaking if
    it's been True too long without Twilio sending a mark event.

    Twilio sends a `mark` event when audio playback completes. If that
    never arrives (network blip, WS timeout, mark lost in transit,
    user mute, anything that drops the event but keeps the WS open),
    assistant_speaking stays True forever and STT barge-in stops
    working because the VAD treats the stuck state as "agent is
    talking, ignore user input". This watchdog catches that case.
    The decision lives in _speaking_stuck_reason (audio-length deadline
    first, flat 30 s backstop second) so it is unit-testable.
    """
    POLL_SEC = 5
    while not session.closed:
        try:
            # found in audit; preserve unless you know why — 5s cadence
            # for the H5 assistant_speaking watchdog; not a first-turn wait.
            await asyncio.sleep(POLL_SEC)
        except asyncio.CancelledError:
            return
        reason = _speaking_stuck_reason(session, time.perf_counter())
        if reason is None:
            continue
        elapsed = time.perf_counter() - (session.assistant_started_at or 0)
        # ponytail: 2026-10-02 — reason comes from _speaking_stuck_reason
        # (audio-length deadline first, flat 30 s backstop second). See
        # that function for why each exists.
        if reason == "past-expected-end":
            log.warning(
                "[WATCHDOG] assistant_speaking past expected end in %s "
                "(elapsed %.1fs), forcing False — mark ack likely lost",
                session.session_key, elapsed,
            )
        else:
            log.warning(
                "[WATCHDOG] assistant_speaking stuck for %.1fs in %s, forcing False",
                elapsed, session.session_key,
            )
        session.assistant_speaking = False
        session.assistant_started_at = None
        session.assistant_expected_end_at = None
        session.pending_marks.clear()


async def _pump_realtime_transcripts_to_central_queue(session: CallSession) -> None:
    """ponytail: P3 — OpenAI Realtime provider bypassed process_transcripts
    (memory updates, anti-loop, replace-current). This pump forwards
    realtime_text_queue events to session.transcript_queue so the central
    pipeline sees them."""
    from STT_server.services.common import enqueue_nowait_with_drop
    q = getattr(session, "realtime_text_queue", None)
    if q is None:
        return
    while not session.closed:
        try:
            ev = await q.get()
        except asyncio.CancelledError:
            return
        if ev is None:
            return
        # ponytail: realtime text event shape varies (depends on the
        # adapter); forward verbatim. process_transcripts recognises
        # dict events with at least 'text' and 'is_final' fields. Add
        # turn_id for correlation.
        if not isinstance(ev, dict):
            continue
        ev.setdefault("turn_id", getattr(session, "turn_counter", 0))
        # ponytail: only forward final transcripts to the central
        # pipeline; partials are handled in the adapter or ignored.
        if not ev.get("is_final"):
            continue
        if not enqueue_nowait_with_drop(
            session.transcript_queue,
            ev,
            "transcript_queue",
        ):
            log.warning("[REALTIME->TRANSCRIPT] queue full; dropped final transcript for session=%s",
                        session.session_key)


async def _ensure_cred_snapshot(session: CallSession) -> None:
    """Load this call's credential snapshot, once.

    ponytail: PERF-002. The user's provider credentials are read from
    Postgres and decrypted ONCE per call and then kept on the session.
    Without this, every provider lookup during the call re-read the
    user's whole integration set and re-ran the Fernet decrypt — once
    per TTS segment, per LLM turn, per STT session.

    Safe to call more than once: the second call is a no-op. The DB
    read runs on the DB thread pool so it never blocks the event loop
    that is serving the call's audio frames.
    """
    if getattr(session, "cred_snapshot", None) is not None:
        return
    from STT_server.services.credentials_resolver import load_credential_snapshot
    session.cred_snapshot = await db_call(
        load_credential_snapshot, getattr(session, "user_id", None)
    )


@app.websocket("/media-stream")
async def media_stream(ws: WebSocket) -> None:
    # TODO reconnect: wrap call accept with with_backoff when transient failures appear in prod logs
    await ws.accept()
    session = CallSession(session_key=f"ws-{id(ws)}")

    # ponytail: track errors that happen INSIDE the `start` event
    # handler (the bulk of the call setup) so the call can be torn
    # down cleanly. The user flagged: if a RuntimeError fires before
    # the WebSocket starts streaming, Twilio keeps the call open
    # charging minutes in a silent limbo. The except block below
    # catches every exception, plays a short error audio (if a TTS
    # provider is configured), and closes the WS. Twilio sees the
    # close frame and tears the call down — never a silent limbo.
    _call_setup_failed: list[Exception] = []

    try:
        # ponytail: process_transcripts is started exactly once, inside
        # the `start` event handler after the STT engine is wired up.
        # Previously it was also kicked off here unconditionally, which
        # caused two consumers to race on session.transcript_queue
        # whenever the session's STT engine dispatched into the same
        # queue (Deepgram, Inworld). The race produced inconsistent
        # transcript ordering - both consumers pulled from the same
        # queue and one could process partial finals while the other
        # held back. Single consumer only.
        track_task(session, asyncio.create_task(playback_loop(ws, session)))

        while True:
            try:
                message = await ws.receive_text()
            except RuntimeError as e:
                if "WebSocket is not connected" in str(e):
                    log.warning("WebSocket ya no está conectado (probablemente cerrado por timeout o cliente). Saliendo del bucle de media_stream para %s.", session.session_key)
                    break
                else:
                    raise
            except WebSocketDisconnect:
                log.info("WebSocket desconectado para %s", session.session_key)
                break

            msg = json.loads(message)
            event = msg.get("event")

            if event == "connected":
                continue

            if event == "start":
                start = msg.get("start", {})
                if not isinstance(start, dict) or not await verify_stream_start(
                    start, ws.headers.get("x-twilio-signature", ""), PUBLIC_URL,
                    _resolve_twilio_credential,
                ):
                    log.warning("[VOICE] rejected unauthenticated media stream")
                    await ws.close(code=1008)
                    break
                session.call_sid = start.get("callSid")
                session.stream_sid = start.get("streamSid") or msg.get("streamSid")
                # ponytail: AUDIO-006 — Twilio's contract guarantees
                # PCMU/8000/1 today, but we capture the actual envelope
                # so a future change is loud not silent. Validation runs
                # before register_session; metrics is None here so we
                # use getattr and increment if attach_metrics has run
                # (e.g. on a re-start event).
                media_format_in = start.get("mediaFormat")
                if isinstance(media_format_in, dict):
                    _mf_encoding = media_format_in.get("encoding")
                    _mf_sample_rate = media_format_in.get("sampleRate")
                    _mf_channels = media_format_in.get("channels")
                else:
                    _mf_encoding = _mf_sample_rate = _mf_channels = None
                _mf_valid = (
                    isinstance(_mf_encoding, str)
                    and (_mf_encoding.startswith("audio/x-mulaw") or _mf_encoding.startswith("audio/pcmu"))
                    and _mf_sample_rate == 8000
                    and _mf_channels == 1
                )
                if _mf_valid:
                    session.media_format = {
                        "encoding": _mf_encoding,
                        "sample_rate": _mf_sample_rate,
                        "channels": _mf_channels,
                    }
                    session.media_format_mismatch = False
                else:
                    session.media_format_mismatch = True
                    log.warning(
                        "[MEDIA] unexpected mediaFormat: encoding=%r sampleRate=%r channels=%r "
                        "(expected audio/x-mulaw or audio/pcmu @ 8000 Hz, mono) session=%s",
                        _mf_encoding, _mf_sample_rate, _mf_channels, session.session_key,
                    )
                    _mf_metrics = getattr(session, "metrics", None)
                    if _mf_metrics is not None:
                        _mf_metrics.incr("invalid_media_format_total", 1)
                if session.call_sid:
                    session.session_key = session.call_sid
                # ponytail: P0 from the call-flow audit. Now that stream_sid
                # is settled, wake any code that was waiting on the event
                # (the playback loop will switch from polling to waiting
                # in the next refactor). Idempotent: re-set is a no-op.
                set_stream_ready(session)
                # ponytail: usage tracking. wall-clock start so duration
                # is real seconds, not monotonic. agent_id is set
                # below from customParameters — initialise here so it's
                # always defined even if no agent is configured.
                session.started_at = time.time()
                session.agent_id = None

                # ── Apply tenant configuration ──
                # Twilio sends custom <Parameter> values in start.customParameters
                custom_params = start.get("customParameters") or {}
                tenant_id = custom_params.get("tenant_id") if isinstance(custom_params, dict) else None
                if tenant_id:
                    tenant = await db_call(tenant_store.get, tenant_id)
                    if tenant:
                        session.custom_prompt = tenant.custom_prompt
                        session.tts_provider = tenant.tts_provider
                        session.preferred_language = tenant.preferred_language
                        session.tenant_id = tenant_id
                        # tenant.user_id was added in 003_tenant_user_link.sql.
                        # Falls back to None for tenants created before that
                        # migration — they keep using system env-var defaults.
                        session.user_id = getattr(tenant, "user_id", None)
                        log.info(
                            "[TENANT] Applied tenant %s config to session %s (prompt=%s, tts=%s, lang=%s, user_id=%s)",
                            tenant_id, session.session_key,
                            bool(tenant.custom_prompt), tenant.tts_provider, tenant.preferred_language,
                            session.user_id,
                        )
                    else:
                        log.warning("[TENANT] tenant_id=%s not found, using defaults", tenant_id)

                await register_session(session)
                log.info("callSid=%s streamSid=%s tenant_id=%s", session.call_sid, session.stream_sid, tenant_id)

                # ── Apply agent config (system prompt + welcome message) ──
                # ponytail: look up the agent via the agent_id we passed
                # in customParameters from the voice() webhook. If found,
                # the agent's prompt overrides the tenant's, and its
                # welcome_message is stored on the session for the
                # initial greeting scheduled below.
                if isinstance(start.get('customParameters'), dict):
                    agent_id_from_params = start['customParameters'].get('agent_id')
                else:
                    agent_id_from_params = None

                agent_cfg = None
                if agent_id_from_params:
                    # ponytail: read the agent from Postgres (with JSON
                    # fallback for local dev). db_agents.get_agent
                    # returns the same shape the route layer sees, so
                    # the fields below don't need to change.
                    try:
                        from STT_server.db_agents import get_agent as _get_agent_db
                        agent_cfg = await db_call(_get_agent_db, agent_id_from_params)
                    except Exception as exc:
                        log.warning("[AGENT] db lookup failed for %s: %s", agent_id_from_params, exc)
                else:
                    # ponytail: this is the exact failure mode the user
                    # hit — phone was linked, TwiML included agent_id,
                    # but the WebSocket 'start' event didn't carry it
                    # (or the lookup silently failed). Make it loud so
                    # the next time this happens the operator sees the
                    # exact gap without having to grep the TwiML.
                    log.warning(
                        "[AGENT] session %s has no agent_id in customParameters "
                        "(tenant_id=%s, stream_sid=%s). The phone number may not "
                        "be linked to an agent in the agents table.",
                        session.session_key, tenant_id, session.stream_sid,
                    )
                    # returns the same shape the route layer sees, so
                    # the fields below don't need to change.
                    try:
                        from STT_server.db_agents import get_agent as _get_agent_db
                        agent_cfg = await db_call(_get_agent_db, agent_id_from_params)
                    except Exception as exc:
                        log.warning("[AGENT] db lookup failed for %s: %s", agent_id_from_params, exc)

                if agent_cfg:
                    # Agent's system_prompt overrides the tenant's.
                    if agent_cfg.get('prompt'):
                        session.custom_prompt = agent_cfg['prompt']
                        log.info("[AGENT] Overrode tenant prompt with agent %s prompt (len=%d)",
                                 agent_id_from_params, len(agent_cfg['prompt']))
                    # Stash the welcome_message for play_initial_greeting.
                    if agent_cfg.get('welcome_message'):
                        session.welcome_message = agent_cfg['welcome_message']
                        log.info("[AGENT] Stored welcome_message for agent %s (len=%d)",
                                 agent_id_from_params, len(agent_cfg['welcome_message']))
                    # ponytail: Bug 2026-09-04 — agent.language is the
                    # authoritative language for the session's TTS output.
                    # Tenant.preferred_language was the previous source,
                    # which meant an English agent in an otherwise Spanish
                    # tenant was overridden to Spanish and the operator
                    # couldn't fix it without editing the tenant row.
                    # The agent row wins; the tenant value is the
                    # fallback for calls without an agent.
                    if agent_cfg.get('language'):
                        # ponytail: normalize, don't just lowercase. Rows
                        # written before the API validator carry display
                        # words ('English', 'Spanish'); consumers want a
                        # canonical 'en'/'es'. Without this the session
                        # language was 'english', which is not a valid
                        # Inworld/OpenRealtime language code, and the
                        # post-handoff resume copy took its English
                        # branch for a fully Spanish agent.
                        from STT_server.domain.language import (
                            normalize_supported_language as _norm_lang,
                        )
                        _agent_lang = _norm_lang(agent_cfg['language'])
                        session.preferred_language = _agent_lang
                        if _agent_lang != str(agent_cfg['language']).strip().lower():
                            log.info(
                                "[AGENT] Normalized language for %s: %r -> %s",
                                agent_id_from_params, agent_cfg['language'], _agent_lang,
                            )
                        else:
                            log.info(
                                "[AGENT] Set preferred_language from agent %s: %s",
                                agent_id_from_params, session.preferred_language,
                            )
                    # ponytail: usage record needs to know which agent
                    # took this call so the per-agent totals are right.
                    session.agent_id = agent_cfg.get('id') or agent_id_from_params
                    # user_id flows from the agent row (FK to users.id).
                    # Used downstream by resolve_provider() to pick the
                    # right per-user credential.
                    session.user_id = agent_cfg.get('user_id') or session.user_id
                    # ponytail: PERF-002 — load the user's credentials ONCE
                    # per call, here, and keep them on the session. Before
                    # this, every provider lookup (three auto-detect scans
                    # right below, then one per TTS segment, per LLM turn
                    # and per STT session) re-read the user's whole
                    # integration set from Postgres and re-ran the Fernet
                    # decrypt. One read now, dict hits for the rest of the
                    # call. Loaded AFTER session.user_id is final.
                    from STT_server.services.credentials_resolver import (
                        find_first_configured_provider,
                    )
                    await _ensure_cred_snapshot(session)
                    # ponytail: provider resolution is per-agent > per-user
                    # auto-detect. The user explicitly asked for "no model
                    # or provider por defecto" — if the agent row has a
                    # provider pinned, we use that; otherwise we scan
                    # the user's per-user credentials and pick the first
                    # available one for the category. If neither, we
                    # fail loud (no env-var fallback) — the call adapter
                    # surfaces a clear error and the operator sees it.
                    _cfg_stt = (agent_cfg.get('stt_provider') or '').strip().lower() or None
                    _cfg_tts = (agent_cfg.get('tts_provider') or '').strip().lower() or None
                    _cfg_llm = (agent_cfg.get('llm_provider') or '').strip().lower() or None
                    session.stt_provider = _cfg_stt or find_first_configured_provider(session.user_id, 'stt', snapshot=session.cred_snapshot) or ''
                    session.tts_provider = _cfg_tts or find_first_configured_provider(session.user_id, 'tts', snapshot=session.cred_snapshot) or ''
                    session.llm_provider = _cfg_llm or find_first_configured_provider(session.user_id, 'llm', snapshot=session.cred_snapshot) or 'openai'
                    session.stt_model = (agent_cfg.get('stt_model') or None)
                    # ponytail: 027 — the STT latency/accuracy dial. Kept
                    # as the RAW stored value here; the transcription
                    # adapter normalizes it (a value that is not legal for
                    # the chosen model resolves to the platform default,
                    # and a committed-turn model always resolves to None
                    # so `delay` is never sent to gpt-transcribe).
                    session.stt_latency_mode = (agent_cfg.get('stt_latency_mode') or None)
                    session.tts_model = (agent_cfg.get('tts_model') or None)
                    session.llm_model = (agent_cfg.get('llm_model') or None)
                    session.voice_id = agent_cfg.get('voice_id') or None
                    session.tts_voice = agent_cfg.get('voice') or None
                    # ponytail: agent-level runtime knobs. None means "use
                    # the adapter default" — we don't substitute 0.2 / 150
                    # here so the adapter's existing fallback chain keeps
                    # working unchanged for legacy agents.
                    session.llm_temperature = _safe_float(agent_cfg.get('llm_temperature'))
                    # ponytail: hotfix for production bug where agent rows
                    # stored llm_temperature=-1 (a FE sentinel for "use
                    # default") were passed verbatim to OpenAI/Anthropic/
                    # Gemini/MiniMax. The adapters' `is not None` check
                    # let -1.0 through, which made providers default to ~1.0
                    # (their internal fallback), producing over-eager
                    # interpretations like "goodbye on first turn" when
                    # the user said only one short word. Treat any negative
                    # value as "no override" so the adapter default (0.2)
                    # applies. This is the ONLY conditional reset — the
                    # fields below (llm_max_tokens, tts_speed, TTS hint,
                    # tool loading) are independent and must ALWAYS apply
                    # when an agent row is present, regardless of the
                    # temperature value.
                    if session.llm_temperature is not None and session.llm_temperature < 0:
                        session.llm_temperature = None
                    # ponytail: llm_max_tokens + tts_speed are
                    # independent of llm_temperature. Apply them whenever
                    # the agent row is present (the previous code gated
                    # them on llm_temperature<0, so a legitimate
                    # temperature=0.7 agent row with
                    # llm_max_tokens=200 was silently ignored).
                    session.llm_max_tokens = _safe_int(agent_cfg.get('llm_max_tokens'))
                    session.tts_speed = _safe_float(agent_cfg.get('tts_speed'))
                    # ponytail: 028_agent_tts_instructions.sql. Free-text
                    # voice steering forwarded to the provider's
                    # `instructions` field. Empty/absent is valid — the
                    # adapter omits the field and TTS works without it.
                    # Only OpenAI gpt-4o-mini-tts honours it; the adapter
                    # drops it for tts-1/tts-1-hd, so we store it
                    # provider-agnostically here.
                    _tts_instr = agent_cfg.get('tts_instructions')
                    session.tts_instructions = (
                        str(_tts_instr).strip() or None
                    ) if _tts_instr else None
                    # ponytail: per-agent idle / silence detection
                    # (008_agent_idle_settings.sql). None on every field
                    # keeps the legacy global IDLE_SILENCE_TIMEOUT_SEC
                    # behaviour so existing agents are unaffected. The
                    # monitor in session_runtime.monitor_idle_silence
                    # reads these on every poll tick.
                    session.idle_enabled = agent_cfg.get('idle_enabled')
                    session.idle_first_timeout_sec = _safe_int(agent_cfg.get('idle_first_timeout_sec'))
                    session.idle_first_message = agent_cfg.get('idle_first_message')
                    session.idle_subsequent_timeout_sec = _safe_int(agent_cfg.get('idle_subsequent_timeout_sec'))
                    session.idle_final_message = agent_cfg.get('idle_final_message')
                    session.idle_disconnect_timeout_sec = _safe_int(agent_cfg.get('idle_disconnect_timeout_sec'))
                    session.idle_max_attempts = _safe_int(agent_cfg.get('idle_max_attempts'))
                    # ponytail: Twilio subaccount auth for the call_transfer
                    # tool executor. We look up the phone_numbers row that
                    # owns this agent (most recently created if multiple),
                    # copy the sid + token onto the session, and the
                    # executor reads from there at tool-call time. Missing
                    # either field is fine — the executor surfaces a clear
                    # error if the LLM tries to invoke a call_transfer tool
                    # on a session without Twilio auth.
                    if session.user_id and session.agent_id:
                        try:
                            from STT_server.db_phone_numbers import find_for_agent as _find_num_for_agent
                            num_row = await db_call(
                                _find_num_for_agent, session.user_id, session.agent_id
                            )
                            if num_row:
                                session.twilio_account_sid = num_row.get("twilio_account_sid") or None
                                session.twilio_auth_token = num_row.get("twilio_auth_token") or None
                                # ponytail: Settings fallback, same as /voice.
                                if not (session.twilio_account_sid and session.twilio_auth_token):
                                    try:
                                        from STT_server import db_twilio_credentials as _twcreds
                                        _cred = None
                                        _cid = num_row.get("twilio_credential_id")
                                        if _cid:
                                            _cred = await db_call(
                                                _twcreds.find_for_phone_number, _cid, session.user_id
                                            )
                                        if not (_cred and _cred.get("auth_token")):
                                            _cred = await db_call(
                                                _twcreds.resolve_for_user, session.user_id
                                            )
                                        if _cred and _cred.get("auth_token"):
                                            session.twilio_account_sid = session.twilio_account_sid or _cred.get("account_sid")
                                            session.twilio_auth_token = _cred.get("auth_token")
                                            log.info(
                                                "[TRANSFER] Twilio auth from Settings (%s) for %s",
                                                _cred.get("id"), session.session_key,
                                            )
                                    except Exception as exc:
                                        log.warning("[TRANSFER] settings credential fallback failed: %s", exc)
                                if session.twilio_account_sid and session.twilio_auth_token:
                                    log.info(
                                        "[TRANSFER] Twilio auth denormalized for %s (sid=%s...)",
                                        session.session_key,
                                        session.twilio_account_sid[:6] or "?",
                                    )
                                else:
                                    log.warning(
                                        "[TRANSFER] phone row %s has no twilio_account_sid/auth_token; "
                                        "call_transfer tools will be unavailable for session %s",
                                        num_row.get("id"), session.session_key,
                                    )
                        except Exception as exc:
                            log.warning(
                                "[TRANSFER] phone lookup failed for session=%s agent=%s: %s",
                                session.session_key, session.agent_id, exc,
                            )
                    # ponytail: credential-source toggle per slot
                    # (009_agent_use_own_key.sql). Denormalized alongside
                    # the rest of the agent_cfg so the TTS/STT/LLM
                    # adapters can pick the right resolver mode in one
                    # read. False = resolver may fall back to platform
                    # env; True = resolver ignores platform env.
                    session.stt_use_own_key = bool(agent_cfg.get("stt_use_own_key"))
                    session.llm_use_own_key = bool(agent_cfg.get("llm_use_own_key"))
                    session.tts_use_own_key = bool(agent_cfg.get("tts_use_own_key"))
                    # ponytail: prepend a per-TTS-provider hint to the
                    # system prompt so the LLM emits the right inline
                    # non-verbal tags (e.g. Inworld's steering). The
                    # previous version appended at the end; gpt-4o-mini
                    # treated end-of-prompt additions as low-priority
                    # context and rarely emitted the tags — the caller
                    # heard a flat delivery. Prepending puts the voice
                    # direction at the top of the system message where
                    # the LLM pays attention. Idempotent: a double
                    # prepend on WS reconnect is prevented by the
                    # has_tts_hint() check. Only runs when tts_provider
                    # is set and the agent has a non-empty custom_prompt;
                    # the in-memory session.custom_prompt is mutated
                    # in-place (not persisted to DB).
                    if session.custom_prompt and session.tts_provider:
                        from STT_server.domain.tts_hints import get_tts_hint, has_tts_hint
                        if not has_tts_hint(session.custom_prompt):
                            hint = get_tts_hint(session.tts_provider)
                            if hint:
                                # NOTE: the order is `hint + custom_prompt`,
                                # not `custom_prompt + hint`. The hint
                                # teaches the LLM that the voice
                                # supports steering and gives a worked
                                # example; placing it at the top of the
                                # system message makes the model
                                # consistently emit the tags. The
                                # agent's instructions stay in the
                                # dominant middle position.
                                session.custom_prompt = hint + session.custom_prompt
                                log.info(
                                    "[AGENT] Prepended TTS hint to custom_prompt for session %s "
                                    "(provider=%s, hint_len=%d, total_len=%d)",
                                    session.session_key, session.tts_provider,
                                    len(hint), len(session.custom_prompt),
                                )
                                # ponytail: dump the first 200 chars of the
                                # final custom_prompt so the operator can
                                # confirm in production that the hint is
                                # at the top of the system message (not
                                # buried after 10KB of Tessa's prompt).
                                # The "gesture vocabulary" line is the
                                # canonical marker; if you grep the
                                # session init log and don't see it in the
                                # first 200 chars, the prepend didn't run
                                # (likely tts_provider != 'inworld' or
                                # has_tts_hint() detected a double-prepend).
                                log.debug(
                                    "[AGENT] custom_prompt HEAD session=%s len=%d preview=%r",
                                    session.session_key,
                                    len(session.custom_prompt),
                                    session.custom_prompt[:200],
                                )
                    log.info("[AGENT] session %s stt=%s model=%s llm=%s/%s T=%.2f MT=%s tts=%s/%s voice=%s speed=%.2f",
                             session.session_key,
                             session.stt_provider or '-', session.stt_model or '-',
                             session.llm_provider, session.llm_model or '-',
                             session.llm_temperature if session.llm_temperature is not None else -1.0,
                             session.llm_max_tokens if session.llm_max_tokens is not None else -1,
                             session.tts_provider or '-', session.tts_model or '-',
                             session.tts_voice or '-',
                             session.tts_speed if session.tts_speed is not None else -1.0)
                    if session.user_id:
                        log.info("[AGENT] session %s user_id=%s (per-user keys)",
                                 session.session_key, session.user_id)
                    # Load agent tools for function calling
                    from STT_server.services.session_runtime import _load_agent_tools
                    # ponytail: pass user_id so shared tools owned by
                    # this user are also loaded (the marketplace
                    # pattern: shared tools live with agent_id=
                    # "__shared__" in the same JSON file).
                    session.agent_tools = await db_call(
                        _load_agent_tools, session.agent_id, session.user_id
                    )
                    if session.agent_tools:
                        # ponytail: 2026-10-02 — INFO→DEBUG. Tool count
                        # only changes when an operator edits the agent.
                        log.debug("[TOOLS] Loaded %d tools for agent %s", len(session.agent_tools), session.agent_id)
                    # ponytail: Ticket 3 finalization — guardrail. Tools
                    # that the model cannot call are silently invisible.
                    # The most common form of this in production was
                    # llm_provider=anthropic with a Reception tool: the
                    # tool got loaded, the dispatcher was never reached
                    # because the LLM adapter doesn't pass tools to
                    # Anthropic. The single source of truth lives in
                    # provider_capabilities; raise loud here so the
                    # operator sees the misconfiguration before the call
                    # starts.
                    if session.agent_tools:
                        from STT_server.services.provider_capabilities import (
                            assert_tool_provider_compatible,
                        )
                        llm_provider = (
                            getattr(session, "llm_provider", None) or "openai"
                        )
                        try:
                            assert_tool_provider_compatible(
                                llm_provider, has_tools=True,
                            )
                        except RuntimeError as exc:
                            log.error(
                                "[GUARDRAIL] session=%s agent=%s has %d tool(s) "
                                "but llm_provider=%r does not support tool "
                                "calling: %s",
                                session.session_key, session.agent_id,
                                len(session.agent_tools), llm_provider, exc,
                            )
                            # Fail closed: refuse to start the call. The
                            # operator sees this in the session init log
                            # and can fix the agent config before the next
                            # call. We do NOT auto-strip the tools here —
                            # silent degradation was the original 2026-09-22
                            # incident. Cleanup_session will record a
                            # graceful disconnect when the WS dies, which
                            # the operator can correlate with the log line.
                            raise
                    # ponytail: master handoff switch (024). Off =
                    # Full-AI: transfer tools never reach the LLM
                    # (tools[] in both adapters is built from this
                    # list) and the executor refuses them. None
                    # (legacy row) = on.
                    session.transfer_enabled = agent_cfg.get("transfer_enabled", True)
                    if session.transfer_enabled is None:
                        session.transfer_enabled = True
                    else:
                        session.transfer_enabled = bool(session.transfer_enabled)
                    if not session.transfer_enabled:
                        session.agent_tools = [
                            t for t in (session.agent_tools or [])
                            if isinstance(t, dict) and t.get("kind") != "call_transfer"
                        ]
                        log.info(
                            "[TRANSFER] handoff disabled for agent %s — transfer tools filtered",
                            session.agent_id,
                        )
                    # ponytail: tool/integration prompt instructions now
                    # live inside agents.prompt (see agent_prompt_tools.py).
                    # The runtime no longer concatenates anything at call
                    # start — the LLM reads the persisted sections as part
                    # of the system message. This block intentionally
                    # does nothing for prompt augmentation.
                    # ponytail: transfer-chain resume. This stream is the
                    # fallback tail of a transfer chain (nobody answered
                    # the Dialed numbers). Same callSid as the dead
                    # session — which cleanup_session() already popped, so
                    # the pre-transfer conversation lives in the handoff
                    # stash, NOT in `sessions`. Pull it back in before the
                    # failure note: the AI must know what the caller
                    # already said, not merely that a transfer failed.
                    # Then override the greeting (replaying "hello"
                    # mid-call is absurd) and seed the note so the LLM
                    # keeps helping instead of re-transferring in a loop.
                    _resume = (custom_params.get("transfer_resume") if isinstance(custom_params, dict) else None)
                    if _resume:
                        session.welcome_message, _note = _resume_copy(
                            session.preferred_language,
                            # ponytail: the operator's own sentence, if set
                            # (migration 025). agent_cfg is bound to None
                            # before the lookup above and never reassigned
                            # after, so this is a safe closure read.
                            (agent_cfg or {}).get("transfer_unavailable_message"),
                        )
                        # ponytail: this MUST stay inside `if _resume:`. An
                        # earlier revision dedented it by one level, so a
                        # NORMAL call (no transfer_resume) fell straight
                        # through to it and raised UnboundLocalError on
                        # `_note` — which killed every inbound call in
                        # production with "hubo un problema de
                        # configuracion". No test caught it because the
                        # failure needs the real start handler.
                        _carried = pop_handoff_history(session.call_sid)
                        session.history = _carried + [
                            {"role": "system", "content": _note}
                        ]
                        # ponytail: the loop counters and the sticky
                        # disabled flag come back on the <Stream> so the
                        # tool executor can refuse a further handoff as a
                        # real guard. The prompt note above is a
                        # courtesy, not the guard.
                        from STT_server.services.call_plan import open_call_plan
                        _sealed_plan = (
                            custom_params.get("call_plan")
                            if isinstance(custom_params, dict) else None
                        )
                        session.call_plan = open_call_plan(
                            _sealed_plan, session.call_sid or "",
                        )
                        session.handoff_disabled = bool(
                            (custom_params.get("handoff_disabled")
                             if isinstance(custom_params, dict) else None)
                        ) or bool(getattr(session.call_plan, "handoff_disabled", False))
                        if session.call_plan is not None or session.handoff_disabled:
                            log.info(
                                "[TRANSFER] resume %s: plan=%s rounds=%s attempts=%s disabled=%s",
                                session.session_key,
                                session.call_plan is not None,
                                getattr(session.call_plan, "rounds_used", None),
                                getattr(session.call_plan, "dial_attempts", None),
                                session.handoff_disabled,
                            )
                        log.info(
                            "[TRANSFER] resume session %s (agent=%s): carried %d prior "
                            "message(s), greeting overridden, history seeded",
                            session.session_key, session.agent_id, len(_carried),
                        )
                # ponytail: calls with no agent row never reached the
                # snapshot load inside the agent block above. Load it here
                # too (idempotent) so a tenant-scoped call without an
                # agent still resolves its per-user keys from memory
                # instead of one DB read per TTS segment.
                await _ensure_cred_snapshot(session)
                # AssemblyAI recommends opening the persistent TTS socket
                # when the call starts, before the first reply is ready.
                # This opens a session only (no generated warm-up audio);
                # a failed preconnect is retried by the first TTS segment.
                if session.tts_provider == "assemblyai":
                    from STT_server.adapters.assemblyai_tts import prepare_session
                    tts_prepare_task = asyncio.create_task(
                        prepare_session(session),
                        name=f"assemblyai-tts-connect-{session.session_key}",
                    )
                    session.tasks.append(tts_prepare_task)

                # ponytail: helper that closes over `session` so the
                # caller can `await _enqueue_transcript(item)` instead
                # of `await lambda item: enqueue_transcript_event(session, item)`.
                # The async-def makes it self-documenting (the IDE flags
                # missing await) and survives a refactor that drops the
                # outer `await` — the previous lambda silently lost the
                # transcript in that case.
                async def _enqueue_transcript(item: dict) -> None:
                    await enqueue_transcript_event(session, item)
                if session.stt_provider in ('openai_realtime', 'openai'):
                    # ponytail: 2026-10-01 — one provider id, two very
                    # different OpenAI STT paths, told apart by the
                    # agent's stt_model because the provider cannot:
                    #  - transcription ids (gpt-live-transcribe,
                    #    gpt-transcribe, gpt-realtime-whisper) are
                    #    CASCADE. Text only; the LLM turn, the tool calls
                    #    and TTS stay in turn_manager exactly like
                    #    Deepgram / Inworld / AssemblyAI.
                    #  - realtime ids (gpt-realtime*) are SPEECH-TO-SPEECH.
                    #    One model does STT+LLM+TTS on the same socket and
                    #    is what carries the tools. Kept so agent rows
                    #    already pointing at them keep working.
                    # The previous TODO here ("a real OpenAI batch STT
                    # path ... doesn't exist yet") is now adapters/
                    # openai_stt_transcription.py.
                    _openai_stt_model = (
                        getattr(session, "stt_model", "") or ""
                    ).strip()
                    if _openai_stt_model in TRANSCRIPTION_MODELS:
                        log.info(
                            "[STT] session %s using OpenAI transcription "
                            "session (cascade) model=%s",
                            session.session_key, _openai_stt_model,
                        )
                        track_task(
                            session,
                            asyncio.create_task(
                                run_openai_transcription_stt(
                                    session,
                                    _enqueue_transcript,
                                    announce_stt_failure_once,
                                )
                            ),
                        )
                        track_task(
                            session,
                            asyncio.create_task(
                                process_transcripts(session)
                            ),
                        )
                    else:
                        # ponytail: 'openai' is the user-facing name in the
                        # FE dropdown (matches the OpenAI STT option the FE
                        # shows); 'openai_realtime' is the historical path
                        # name. They route to the same speech-to-speech
                        # adapter. The agent's stt_model field is what
                        # tells the OpenAI Realtime API which model to use.
                        if session.stt_provider == 'openai':
                            log.info(
                                "[STT] session %s using 'openai' alias for "
                                "'openai_realtime' (speech-to-speech)",
                                session.session_key,
                            )
                        track_task(
                            session,
                            asyncio.create_task(
                                run_realtime_session(session)
                            ),
                        )
                        # ponytail: P3 — start the relay pump so realtime
                        # transcripts flow through process_transcripts
                        # (memory / anti-loop / replace-current / order
                        # escalation). Belt-and-suspenders: existing
                        # realtime dispatch path is untouched.
                        pump_task = asyncio.create_task(
                            _pump_realtime_transcripts_to_central_queue(session)
                        )
                        session.tasks.add(pump_task)
                        # ponytail: do NOT launch process_transcripts here.
                        # The pump already forwards realtime finals into the
                        # central pipeline; adding a second consumer races on
                        # transcript_queue and double-fires TTS turns.
                elif session.stt_provider == 'inworld':
                    track_task(
                        session,
                        asyncio.create_task(
                            run_inworld_realtime_stt(
                                session,
                                _enqueue_transcript,
                                announce_stt_failure_once,
                            )
                        ),
                    )
                    track_task(session, asyncio.create_task(process_transcripts(session)))
                elif session.stt_provider == 'deepgram':
                    track_task(
                        session,
                        asyncio.create_task(
                            run_deepgram_realtime_stt(
                                session,
                                _enqueue_transcript,
                                announce_stt_failure_once,
                            )
                        ),
                    )
                    track_task(session, asyncio.create_task(process_transcripts(session)))
                elif session.stt_provider == 'assemblyai':
                    track_task(
                        session,
                        asyncio.create_task(
                            run_assemblyai_realtime_stt(
                                session,
                                _enqueue_transcript,
                                announce_stt_failure_once,
                            )
                        ),
                    )
                    track_task(session, asyncio.create_task(process_transcripts(session)))
                else:
                    # No provider configured → no env-var fallback (the
                    # user explicitly asked to drop defaults). The call's
                    # STT path is a no-op without it; the user hears
                    # silence and we log the reason clearly. The most
                    # common cause after my Postgres migration is a
                    # broken agent→phone link (user_id=None cascades
                    # into "no per-user key resolved"), so lead with
                    # that — "Settings → API" alone was misleading
                    # because the agent modal also persists keys now.
                    log.error(
                        "[STT] session %s has no STT provider (agent=%s, user_id=%s). "
                        "Either link this phone number to an agent, set stt_provider on the "
                        "agent, or upload a per-user STT key (ModalAgents inline field or "
                        "Settings → API).",
                        session.session_key, session.agent_id, session.user_id,
                    )
                # ponytail: 2026-08-14 — fire the initial greeting as soon as the
                # call connects, so the caller hears the agent greet
                # them within ~300 ms (TTS TTFB) instead of dead-air
                # silence. The greeting text is resolved inside
                # ``play_initial_greeting`` with priority:
                #   1. session.welcome_message (per-agent override)
                #   2. INITIAL_GREETING_TEXT_ES / _EN (platform fallback
                #      picked by session.preferred_language)
                # If neither resolves, the function is a no-op and
                # the call starts silent (preserves opt-out for
                # agents that explicitly disable via
                # INITIAL_GREETING_ENABLED=false).
                from STT_server.services.playback_service import play_initial_greeting
                track_task(
                    session,
                    asyncio.create_task(play_initial_greeting(session))
                )
                track_task(session, asyncio.create_task(monitor_idle_silence(session, ws)))
                # Guardrail: hard-timeout to prevent phantom calls.
                # If the call runs longer than MAX_CALL_DURATION_SEC, we
                # force-close even if audio is still flowing.
                track_task(session, asyncio.create_task(monitor_max_call_duration(session, ws)))
                # ponytail: H5 from the call-flow audit. Force-reset
                # assistant_speaking if Twilio never sends the mark
                # event (network blip, WS timeout, mark lost in
                # transit). Without this, assistant_speaking stays
                # True forever and barge-in stops working.
                track_task(
                    session,
                    asyncio.create_task(_watchdog_assistant_speaking(session))
                )
                continue

            if event == "media":
                # ponytail: P2 round-2 — wire the sequence-number tracker from
                # twilio_media.py. Counts gaps, duplicates, reorders per stream_sid.
                try:
                    from STT_server.adapters.twilio_media import track_twilio_sequence
                    track_twilio_sequence(session, msg)
                except Exception:
                    log.exception("track_twilio_sequence failed")
                await handle_incoming_media(session, msg["media"]["payload"])
                continue

            if event == "mark":
                mark = msg.get("mark", {}).get("name") if isinstance(msg.get("mark"), dict) else msg.get("mark")
                pending = getattr(session, "pending_marks", None)
                if isinstance(pending, dict) and mark and mark in pending:
                    # ponytail: AUDIO echo gate — parse the generation
                    # out of the mark name so we can decrement the
                    # per-generation counter only when the mark belongs
                    # to the ACTIVE generation. The previous code
                    # compared ``not pending`` after every pop, which
                    # fired on every segment of a multi-segment reply
                    # (one at a time) and let VAD grab echo between
                    # segments. Counter only drops when ALL segments
                    # of the current generation have been acked.
                    _gen_match = re.match(r"^gen-(\d+)-seg-\d+$", mark)
                    _ack_generation = int(_gen_match.group(1)) if _gen_match else None
                    sent_at = pending.pop(mark, None)
                    if sent_at is not None:
                        rtt_ms = (time.monotonic() - sent_at) * 1000.0
                        # ponytail: 2026-10-02 — session._stage_timer, not
                        # session.stage_timer. audio_ingest rebinds the
                        # underscore name to a fresh per-turn timer at every
                        # VAD turn boundary; the bare name still points at the
                        # session-lifetime timer, so the mark ack was landing
                        # on a different object than tts_first_byte /
                        # first_160_frame_sent and its delta was measured
                        # from call start instead of from the turn.
                        timer = getattr(session, "_stage_timer", None)
                        if timer is not None:
                            try:
                                timer.mark(Stages.TWILIO_MARK_ACK)
                            except Exception:
                                pass
                        metrics = getattr(session, "metrics", None)
                        if metrics is not None:
                            try:
                                metrics.observe_ms("mark_ack_rtt_ms", rtt_ms)
                                metrics.incr("mark_acks")
                            except Exception:
                                pass
                        log.info("[MARK_ACK] session=%s mark=%s gen=%s rtt_ms=%.1f",
                                 session.session_key, mark, _ack_generation, rtt_ms)
                    # Decrement counter only when the mark belongs to
                    # the currently active generation; otherwise the
                    # counter is stale (we're in a new turn, the old
                    # turn's marks are racing in). Floor at zero so a
                    # leaked ack can never push the metric negative.
                    if _ack_generation is not None and _ack_generation == session.active_generation:
                        session.pending_playback_marks = max(0, session.pending_playback_marks - 1)
                        # The whole turn has finished playing when
                        # both conditions hold: the counter is zero
                        # AND we were actually speaking (so we don't
                        # fire on a stray ack from a generation we
                        # never sent audio for).
                        if session.pending_playback_marks == 0 and session.assistant_speaking:
                            session.assistant_speaking = False
                            session.assistant_started_at = None
                            # ponytail: 2026-09-23 — first generation fully
                            # played is the initial greeting (only one
                            # queued audio before the user speaks). Mark
                            # the moment Twilio confirms the caller heard
                            # it so the idle silence monitor can treat
                            # the time the user spent LISTENING as
                            # activity, not silence.
                            if getattr(session, "initial_greeting_ended_at", None) is None:
                                session.initial_greeting_ended_at = time.monotonic()
                            # ponytail: 2026-09-23 — every subsequent
                            # mark_ack on the active generation also
                            # stamps last_idle_prompt_ended_at so a long
                            # prompt's silence baseline doesn't start
                            # before the caller had a chance to think.
                            session.last_idle_prompt_ended_at = time.monotonic()
                            log.info(
                                "[MARK_ACK] generation=%s fully played — assistant_speaking -> False for session=%s",
                                _ack_generation, session.session_key,
                            )
                continue

            if event == "dtmf":
                log.info("DTMF recibido en %s: %s", session.session_key, msg.get("dtmf", {}).get("digit"))
                continue

            if event == "stop":
                log.info("Stream stop para %s", session.session_key)
                # ponytail: P2 round-3 — emit Twilio sequence-number summary
                # (gaps/dupes/reorders counted per stream). Idempotent if
                # session.metrics is missing.
                try:
                    from STT_server.adapters.twilio_media import summarize_twilio_sequence
                    summarize_twilio_sequence(session)
                except Exception:
                    log.exception("summarize_twilio_sequence failed")
                break

    except Exception as exc:
        log.exception("Error en media_stream (excepción no controlada)")
        _call_setup_failed.append(exc)
    finally:
        if _call_setup_failed and not session.closed:
            # ponytail: don't drop the call silently. Play a short
            # error TTS (when possible) so the caller hears "something
            # went wrong" instead of dead air, then close the WS so
            # Twilio tears the call down. play_error_and_hangup is
            # best-effort: it never raises, it just logs and closes.
            err = _call_setup_failed[0]
            try:
                from STT_server.services.playback_service import play_error_and_hangup
                # Map common RuntimeErrors to a short caller-facing
                # message. Everything else gets a generic "config
                # problem" so the user isn't left guessing.
                err_text = str(err)
                if "system_prompt" in err_text:
                    message = "Lo sentimos, este agente no tiene prompt configurado. Adios."
                elif "no STT provider" in err_text or "no TTS provider" in err_text or "no LLM provider" in err_text:
                    message = "Lo sentimos, falta una API key para esta llamada. Adios."
                else:
                    message = "Lo sentimos, hubo un problema de configuracion. Adios."
                await play_error_and_hangup(session, ws, message=message)
            except Exception as play_exc:
                # Last-ditch fallback: just close the WS so Twilio
                # hangs up. The call ends, no silent limbo.
                log.exception("play_error_and_hangup failed: %s", play_exc)
                try:
                    await ws.close()
                except Exception:
                    pass
        await cleanup_session(session, ws)


@app.get("/test-llm-tts")
async def test_llm_tts(q: str = Query(...)) -> dict:
    require_debug_endpoints()
    dummy_session = CallSession(session_key="test")
    dummy_session.preferred_language = detect_language(q)
    reply = await call_llm(dummy_session, q)
    safe_reply = sanitize_tts_text(reply)
    segments = split_tts_segments(safe_reply)
    return {
        "input": q,
        "reply": reply,
        "sanitized_reply": safe_reply,
        "tts_segments": len(segments),
        # ponytail: env fallback for tts_ready gone; this debug endpoint
        # used to confirm "system has TTS configured". Without env, the
        # caller must supply a key as a query param (caller is also
        # required_debug_endpoints so this isn't a public surface).
        "tts_ready": bool(getattr(dummy_session, "user_id", None)),
    }


@app.post("/test-stt")
async def test_stt(api_key: str = "") -> dict:
    require_debug_endpoints()
    from STT_server.adapters.deepgram_stt_batch import transcribe_block
    dummy_audio = b"\x00\x00" * TWILIO_SR
    # ponytail: deepgram key now comes from the query param or, if
    # absent, raises — env fallback gone.
    if not api_key:
        return {"error": "api_key query param is required (env fallback removed)"}
    texts, language = await transcribe_block(dummy_audio, api_key=api_key, language_hint=DEEPGRAM_STT_LANGUAGE_HINT)
    return {
        "text": " ".join(texts).strip(),
        "segments": texts,
        "language": language,
        "stt_ready": True,
        "model": "user-supplied",
    }


@app.get("/list-models")
async def list_available_models(api_key: str = "") -> dict:
    require_debug_endpoints()
    return await list_models(api_key=api_key or None)


# ── Session Configuration API ────────────────────────────────────────
# These endpoints allow the frontend to configure per-session settings
# such as TTS provider, language, and custom system prompt.


@app.get("/config")
async def get_available_config() -> dict:
    """Return available TTS providers and languages."""
    from STT_server.config import DEFAULT_TTS_PROVIDER, DEFAULT_CALL_LANGUAGE
    return {
        "tts_providers": sorted(VALID_TTS_PROVIDERS),
        "default_tts_provider": DEFAULT_TTS_PROVIDER,
        "languages": sorted(VALID_LANGUAGES),
        "default_language": DEFAULT_CALL_LANGUAGE,
    }


@app.get("/sessions", dependencies=[Depends(require_auth)])
async def list_sessions(request: Request) -> dict:
    """List active call sessions owned by the authenticated user.

    ponytail: the previous version returned every active session for
    every caller — any admin token could see (and PATCH) another
    admin's live calls. Now we filter by the session's resolved user
    (set from tenant_id at call start), with admin tokens able to
    see sessions whose owner is unset (legacy).
    """
    from STT_server.services.session_runtime import sessions as _sessions
    user = getattr(request.state, "user", None) or {}
    caller_id = user.get("user_id")
    caller_role = (user.get("role") or "").strip().lower()
    result = {}
    for key, s in _sessions.items():
        owner = getattr(s, "user_id", None)
        if owner and owner != caller_id and caller_role != "admin":
            continue
        if not owner and caller_role != "admin":
            continue
        result[key] = {
            "call_sid": s.call_sid,
            "preferred_language": s.preferred_language,
            "tts_provider": s.tts_provider,
            "custom_prompt": (s.custom_prompt[:80] + "...") if s.custom_prompt and len(s.custom_prompt) > 80 else s.custom_prompt,
            "assistant_speaking": s.assistant_speaking,
            "closed": s.closed,
        }
    return {"sessions": result, "count": len(result)}


class SessionConfigUpdate(BaseModel):
    """Request body for PATCH /sessions/{session_key}."""
    tts_provider: str | None = None
    preferred_language: str | None = None
    custom_prompt: str | None = None


def _require_session_owner(request: Request, session) -> "JSONResponse | None":
    user = getattr(request.state, "user", None) or {}
    caller_id = user.get("user_id")
    caller_role = (user.get("role") or "").strip().lower()
    owner = getattr(session, "user_id", None)
    if owner and owner == caller_id:
        return None
    if not owner and caller_role == "admin":
        return None
    return JSONResponse(
        status_code=404,
        content={"error": f"Session '{session.session_key}' not found"},
    )


@app.get("/sessions/{session_key}", dependencies=[Depends(require_auth)])
async def get_session_config(session_key: str, request: Request) -> dict:
    """Get the configuration of a specific session. 404 on owner mismatch."""
    from STT_server.services.session_runtime import sessions as _sessions
    session = _sessions.get(session_key)
    if not session:
        return JSONResponse(status_code=404, content={"error": f"Session '{session_key}' not found"})
    forbidden = _require_session_owner(request, session)
    if forbidden is not None:
        return forbidden
    return {
        "session_key": session.session_key,
        "call_sid": session.call_sid,
        "preferred_language": session.preferred_language,
        "tts_provider": session.tts_provider,
        "custom_prompt": session.custom_prompt,
        "assistant_speaking": session.assistant_speaking,
        "closed": session.closed,
    }


@app.patch("/sessions/{session_key}", dependencies=[Depends(require_auth)])
async def update_session_config(session_key: str, request: Request, body: SessionConfigUpdate = None) -> dict:
    """Update per-session configuration. 404 on owner mismatch."""
    from STT_server.services.session_runtime import sessions as _sessions
    session = _sessions.get(session_key)
    if not session:
        return JSONResponse(status_code=404, content={"error": f"Session '{session_key}' not found"})
    forbidden = _require_session_owner(request, session)
    if forbidden is not None:
        return forbidden

    if body is None:
        body = SessionConfigUpdate()

    updated = {}

    # Update TTS provider
    if body.tts_provider is not None:
        provider = body.tts_provider.strip().lower()
        if provider not in VALID_TTS_PROVIDERS:
            return JSONResponse(status_code=400, content={"error": f"Invalid tts_provider '{provider}'. Valid: {sorted(VALID_TTS_PROVIDERS)}"})
        session.tts_provider = provider
        updated["tts_provider"] = session.tts_provider
        log.info("[CONFIG] Updated tts_provider for %s: %s", session_key, session.tts_provider)

    # Update preferred language
    if body.preferred_language is not None:
        lang = body.preferred_language.strip().lower()
        if lang not in VALID_LANGUAGES:
            return JSONResponse(status_code=400, content={"error": f"Invalid preferred_language '{lang}'. Valid: {sorted(VALID_LANGUAGES)}"})
        session.preferred_language = lang
        updated["preferred_language"] = session.preferred_language
        log.info("[CONFIG] Updated preferred_language for %s: %s", session_key, session.preferred_language)

    # Update custom prompt
    if body.custom_prompt is not None:
        prompt = body.custom_prompt.strip() if body.custom_prompt else None
        session.custom_prompt = prompt
        updated["custom_prompt"] = session.custom_prompt
        log.info("[CONFIG] Updated custom_prompt for %s (len=%d)", session_key, len(session.custom_prompt) if session.custom_prompt else 0)

    return {
        "session_key": session.session_key,
        "updated": updated,
        "current": {
            "preferred_language": session.preferred_language,
            "tts_provider": session.tts_provider,
            "custom_prompt": session.custom_prompt,
        },
    }


# ── Tenant Management API ────────────────────────────────────────────
# These endpoints allow the frontend to manage tenants (clients) with
# their own Twilio credentials, phone numbers, and agent configuration.


class TenantCreateRequest(BaseModel):
    """Request body for creating/updating a tenant."""
    name: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_phone_number: str | None = None
    custom_prompt: str | None = None
    tts_provider: str | None = None
    preferred_language: str | None = None
    openai_api_key: str | None = None
    elevenlabs_api_key: str | None = None
    elevenlabs_voice_id: str | None = None
    deepgram_api_key: str | None = None


class OutboundCallRequest(BaseModel):
    """Request body for initiating an outbound call."""
    to_number: str  # E.164 format, e.g. "+15071234567"


@app.get("/tenants", dependencies=[Depends(require_auth)])
async def list_tenants(request: Request) -> dict:
    """List tenants owned by the authenticated user.

    ponytail: the previous version returned every tenant in the store
    regardless of who was calling. Any admin token could see every
    other admin's Twilio subaccount, phone numbers, and agent config.
    Now we filter by ``tenant.user_id == request.state.user['user_id']``
    so a user only sees their own. Tenants created before this field
    existed (no user_id) are only visible to admin tokens (role=admin).
    """
    user = getattr(request.state, "user", None) or {}
    caller_id = user.get("user_id")
    caller_role = (user.get("role") or "").strip().lower()
    tenants = await db_call(tenant_store.list_all)
    visible = []
    for t in tenants:
        owner = getattr(t, "user_id", None)
        if owner and owner == caller_id:
            visible.append(t)
        elif not owner and caller_role == "admin":
            visible.append(t)
    return {
        "tenants": [t.to_dict(include_secrets=False) for t in visible],
        "count": len(visible),
    }


def _require_tenant_owner(request: Request, tenant: "TenantConfig"):
    """Raise 404 (not 403, to avoid leaking existence) when the caller
    doesn't own the tenant. Returns None on success."""
    user = getattr(request.state, "user", None) or {}
    caller_id = user.get("user_id")
    caller_role = (user.get("role") or "").strip().lower()
    owner = getattr(tenant, "user_id", None)
    if owner and owner == caller_id:
        return None
    if not owner and caller_role == "admin":
        return None
    return JSONResponse(
        status_code=404,
        content={"error": f"Tenant '{tenant.tenant_id}' not found"},
    )


@app.post("/tenants", dependencies=[Depends(require_auth)])
async def create_tenant(request: Request, body: TenantCreateRequest) -> dict:
    """Create a new tenant with Twilio credentials and agent configuration.

    ponytail: stamp the creating user's id onto the tenant so subsequent
    list/get/patch/delete can scope to owner. Without this, the tenant
    becomes orphaned and is only visible to admin role tokens.
    """
    import uuid
    tenant_id = f"tenant-{uuid.uuid4().hex[:12]}"
    user = getattr(request.state, "user", None) or {}
    caller_id = user.get("user_id")

    tenant = TenantConfig(
        tenant_id=tenant_id,
        user_id=caller_id,
        name=body.name or "",
        twilio_account_sid=body.twilio_account_sid or "",
        twilio_auth_token=body.twilio_auth_token or "",
        twilio_phone_number=body.twilio_phone_number or "",
        custom_prompt=body.custom_prompt,
        tts_provider=body.tts_provider or "elevenlabs",
        preferred_language=body.preferred_language or "es",
        openai_api_key=body.openai_api_key,
        elevenlabs_api_key=body.elevenlabs_api_key,
        elevenlabs_voice_id=body.elevenlabs_voice_id,
        deepgram_api_key=body.deepgram_api_key,
    )

    await db_call(tenant_store.upsert, tenant)
    log.info("[TENANT] Created tenant %s (%s) owner=%s", tenant_id, body.name, caller_id or "(none)")

    return {
        "tenant_id": tenant_id,
        "config": tenant.to_dict(include_secrets=False),
    }


@app.get("/tenants/{tenant_id}", dependencies=[Depends(require_auth)])
async def get_tenant(tenant_id: str, request: Request) -> dict:
    """Get a tenant's configuration (secrets are masked). 404 on owner mismatch."""
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden
    return tenant.to_dict(include_secrets=False)


@app.patch("/tenants/{tenant_id}", dependencies=[Depends(require_auth)])
async def update_tenant(tenant_id: str, body: TenantCreateRequest, request: Request) -> dict:
    """Update a tenant's configuration. Only provided fields are updated.

    ponytail: ownership check added. PATCH on a tenant you don't own
    returns 404 (same shape as not-found) so we don't leak the existence
    of tenants belonging to other users.
    """
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden

    import time
    updated = {}

    if body.name is not None:
        tenant.name = body.name
        updated["name"] = tenant.name
    if body.twilio_account_sid is not None:
        tenant.twilio_account_sid = body.twilio_account_sid
        updated["twilio_account_sid"] = "updated"
    if body.twilio_auth_token is not None:
        tenant.twilio_auth_token = body.twilio_auth_token
        updated["twilio_auth_token"] = "updated"
    if body.twilio_phone_number is not None:
        tenant.twilio_phone_number = body.twilio_phone_number
        updated["twilio_phone_number"] = tenant.twilio_phone_number
    if body.custom_prompt is not None:
        tenant.custom_prompt = body.custom_prompt.strip() if body.custom_prompt else None
        updated["custom_prompt"] = f"len={len(tenant.custom_prompt)}" if tenant.custom_prompt else "cleared"
    if body.tts_provider is not None:
        provider = body.tts_provider.strip().lower()
        if provider not in VALID_TTS_PROVIDERS:
            return JSONResponse(status_code=400, content={"error": f"Invalid tts_provider '{provider}'. Valid: {sorted(VALID_TTS_PROVIDERS)}"})
        tenant.tts_provider = provider
        updated["tts_provider"] = tenant.tts_provider
    if body.preferred_language is not None:
        lang = body.preferred_language.strip().lower()
        if lang not in VALID_LANGUAGES:
            return JSONResponse(status_code=400, content={"error": f"Invalid preferred_language '{lang}'. Valid: {sorted(VALID_LANGUAGES)}"})
        tenant.preferred_language = lang
        updated["preferred_language"] = tenant.preferred_language
    if body.openai_api_key is not None:
        tenant.openai_api_key = body.openai_api_key
        updated["openai_api_key"] = "updated"
    if body.elevenlabs_api_key is not None:
        tenant.elevenlabs_api_key = body.elevenlabs_api_key
        updated["elevenlabs_api_key"] = "updated"
    if body.elevenlabs_voice_id is not None:
        tenant.elevenlabs_voice_id = body.elevenlabs_voice_id
        updated["elevenlabs_voice_id"] = tenant.elevenlabs_voice_id
    if body.deepgram_api_key is not None:
        tenant.deepgram_api_key = body.deepgram_api_key
        updated["deepgram_api_key"] = "updated"

    tenant.updated_at = time.time()
    await db_call(tenant_store.upsert, tenant)
    log.info("[TENANT] Updated tenant %s: %s", tenant_id, list(updated.keys()))

    return {
        "tenant_id": tenant_id,
        "updated": updated,
        "current": tenant.to_dict(include_secrets=False),
    }


@app.delete("/tenants/{tenant_id}", dependencies=[Depends(require_auth)])
async def delete_tenant(tenant_id: str, request: Request) -> dict:
    """Delete a tenant configuration. 404 on owner mismatch."""
    tenant = await db_call(tenant_store.get, tenant_id)
    if tenant is not None:
        forbidden = _require_tenant_owner(request, tenant)
        if forbidden is not None:
            return forbidden
    deleted = await db_call(tenant_store.delete, tenant_id)
    if not deleted:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    log.info("[TENANT] Deleted tenant %s", tenant_id)
    return {"deleted": True, "tenant_id": tenant_id}


@app.post("/tenants/{tenant_id}/validate-twilio", dependencies=[Depends(require_auth)])
async def validate_tenant_twilio(tenant_id: str, request: Request) -> dict:
    """Validate a tenant's Twilio credentials. 404 on owner mismatch."""
    from STT_server.adapters.twilio_api import validate_twilio_credentials
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden
    if not tenant.has_twilio_credentials:
        return JSONResponse(status_code=400, content={"error": "Tenant does not have Twilio credentials configured"})

    result = await validate_twilio_credentials(tenant.twilio_account_sid, tenant.twilio_auth_token)
    return result


@app.post("/tenants/{tenant_id}/configure-webhook", dependencies=[Depends(require_auth)])
async def configure_tenant_webhook(tenant_id: str, request: Request) -> dict:
    """Automatically configure the Twilio webhook on the tenant's phone number.

    This sets the voice URL to point to our /voice endpoint, so incoming
    calls are routed to this server. The client does NOT need to manually
    configure anything in the Twilio console.

    ponytail: ownership check added. This endpoint mutates the tenant's
    Twilio account (it rewrites the voice webhook on their number), so
    without the check any authenticated caller could reconfigure a
    tenant they do not own. 404 on owner mismatch, same as the other
    tenant endpoints.
    """
    from STT_server.adapters.twilio_api import configure_voice_webhook
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden
    if not tenant.has_twilio_credentials:
        return JSONResponse(status_code=400, content={"error": "Tenant does not have Twilio credentials configured"})

    webhook_url = f"{PUBLIC_URL.rstrip('/')}/voice?tenant_id={tenant_id}"
    result = await configure_voice_webhook(
        tenant.twilio_account_sid,
        tenant.twilio_auth_token,
        tenant.twilio_phone_number,
        webhook_url,
    )

    if result.get("success"):
        tenant.webhook_configured = True
        import time
        tenant.updated_at = time.time()
        await db_call(tenant_store.upsert, tenant)
        log.info("[TENANT] Webhook configured for %s -> %s", tenant_id, webhook_url)

    return result


@app.post("/tenants/{tenant_id}/list-numbers", dependencies=[Depends(require_auth)])
async def list_tenant_numbers(tenant_id: str, request: Request) -> dict:
    """List all phone numbers in the tenant's Twilio account.

    ponytail: ownership check added. This reads the tenant's Twilio
    subaccount and returns its phone numbers, so without the check any
    authenticated caller could enumerate another tenant's numbers.
    404 on owner mismatch, same as the other tenant endpoints.
    """
    from STT_server.adapters.twilio_api import list_phone_numbers
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden
    if not tenant.twilio_account_sid or not tenant.twilio_auth_token:
        return JSONResponse(status_code=400, content={"error": "Tenant does not have Twilio credentials configured"})

    return await list_phone_numbers(tenant.twilio_account_sid, tenant.twilio_auth_token)


@app.post("/tenants/{tenant_id}/call", dependencies=[Depends(require_auth)])
async def make_call(tenant_id: str, body: OutboundCallRequest, request: Request) -> dict:
    """Initiate an outbound call from the tenant's phone number.

    ponytail: ownership check added, and this one matters most. The
    call is placed with the TENANT's Twilio credentials and billed to
    their account, so without the check any authenticated caller could
    place calls through a tenant they do not own. 404 on owner
    mismatch, same as the other tenant endpoints.
    """
    from STT_server.adapters.twilio_api import make_outbound_call
    tenant = await db_call(tenant_store.get, tenant_id)
    if not tenant:
        return JSONResponse(status_code=404, content={"error": f"Tenant '{tenant_id}' not found"})
    forbidden = _require_tenant_owner(request, tenant)
    if forbidden is not None:
        return forbidden
    if not tenant.has_twilio_credentials:
        return JSONResponse(status_code=400, content={"error": "Tenant does not have Twilio credentials configured"})

    webhook_url = f"{PUBLIC_URL.rstrip('/')}/voice?tenant_id={tenant_id}"
    result = await make_outbound_call(
        tenant.twilio_account_sid,
        tenant.twilio_auth_token,
        tenant.twilio_phone_number,
        body.to_number,
        webhook_url,
    )

    if result.get("success"):
        log.info("[TENANT] Outbound call from %s: %s -> %s", tenant_id, tenant.twilio_phone_number, body.to_number)

    return result


@app.get("/")
async def root() -> dict:
    return {"status": "ok", "message": "STT server running"}


# ── Incluir routers ─────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(api_router)
from STT_server.routes.invitations import team_router, accept_router
app.include_router(team_router)
app.include_router(accept_router)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)

import asyncio
import hashlib
import hmac
import html
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import asynccontextmanager
from difflib import SequenceMatcher

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from telethon import Button, TelegramClient, events, utils
from telethon.errors import FileReferenceExpiredError, FloodWaitError
from telethon.sessions import MemorySession, StringSession
from telethon.tl.functions.channels import GetChannelsRequest
from telethon.tl.types import DocumentAttributeVideo, InputChannel, PeerChannel, PeerChat

# =========================================================
# CONFIGURACIÓN DE ENTORNO
# =========================================================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
STREAM_SECRET = os.environ["STREAM_SECRET"]
STREAM_SIGNING_SECRET = os.environ.get("STREAM_SIGNING_SECRET", "").strip() or STREAM_SECRET
REQUIRE_SIGNED_STREAM = os.environ.get("REQUIRE_SIGNED_STREAM", "").strip().lower() in ("1", "true", "yes")
ALLOWED_CHAT_ID = os.environ.get("ALLOWED_CHAT_ID", "").strip()
ALLOWED_CHAT_IDS = {c.strip() for c in ALLOWED_CHAT_ID.split(",") if c.strip()}
CORS_ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
UBOX_API_URL = os.environ.get("UBOX_API_URL", "").strip().rstrip("/")
BACKUP_CHAT_ID = os.environ.get("BACKUP_CHAT_ID", "").strip()
if ALLOWED_CHAT_IDS and BACKUP_CHAT_ID:
    ALLOWED_CHAT_IDS.add(BACKUP_CHAT_ID)
BACKUP_BOT_TOKEN = os.environ.get("BACKUP_BOT_TOKEN", "").strip()

# Bot 24/7 de IMDb y búsqueda (opcional para no romper el arranque si falta)
CONTROL_BOT_TOKEN = os.environ.get("CONTROL_BOT_TOKEN", "").strip()
USER_SESSION_STRING = os.environ.get("USER_SESSION_STRING", "").strip()
CONTROL_ALLOWED_CHAT_ID = os.environ.get("CONTROL_ALLOWED_CHAT_ID", "").strip()
_first_allowed_chat = ALLOWED_CHAT_ID.split(",")[0].strip() if ALLOWED_CHAT_ID else ""
DEST_CHAT_ID = int(os.environ.get("DEST_CHAT_ID") or _first_allowed_chat or 0)

DEFAULT_SEARCH_CHANNELS = [
    -1001618981774,  # Películas ⚔️
    -1003428488283,  # Mr Fox Peliseries 🥷🏾
    -1004322595056,  # Mr Fox RESPALDO!!! 🔥
    -1004407972722,  # ⚔️ Indestructibles: Series ⚔️
    -1001813539876,  # 💯🎬🇲🇽𝑴𝒊𝒔 𝑷𝒆𝒍𝒊𝒄𝒖𝒍𝒂𝒔
]
DEFAULT_IGNORED_CHANNELS = {
    -1003596386833,  # Los Indestructibles: Peticiones
}
CHANNELS_CFG_PATH = os.environ.get("CHANNELS_CFG_PATH", "/tmp/ubox_channels_cfg.json")

_raw_extra = os.environ.get("EXTRA_BOT_TOKENS", "")
EXTRA_BOT_TOKENS: list[str] = []
_seen_tokens = {BOT_TOKEN}
for _tok in re.split(r"[,\n]+", _raw_extra):
    _tok = _tok.strip()
    if _tok and _tok not in _seen_tokens:
        EXTRA_BOT_TOKENS.append(_tok)
        _seen_tokens.add(_tok)

CHUNK_SIZE = 512 * 1024  # 512 KiB
CACHE_TTL = 900  # 15 minutos
BATCH_DEBOUNCE_SECONDS = 2.5
CONTROL_BURST_DEBOUNCE = 3.5
SEARCH_CHANNEL_TIMEOUT = 10.0
MAX_UPLOAD_BYTES = 1990 * 1024 * 1024

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv")
DIRECT_COMPAT_EXTS = (".mp4", ".webm", ".m4v")

IMDB_RE = re.compile(r"(tt\d{6,10})", re.IGNORECASE)
EPISODE_RE = re.compile(
    r"(?:[ST](\d{1,2})\s*[-_.\s]*E(\d{1,3})|(\d{1,2})x(\d{1,3})|(?:cap(?:itulo|ítulo)?|ep(?:isodio)?)\s*\.?\s*(\d{1,3}))",
    re.IGNORECASE,
)
SEASON_EP_RE = re.compile(
    r"(?:\b[ST](\d{1,2})\s*[-_.\s]*E(\d{1,3})\b|\b(\d{1,2})x(\d{1,3})\b)",
    re.IGNORECASE,
)
EP_ONLY_RE = re.compile(
    r"(?:^|[\s._\-\[\(])(?:cap(?:itulo|ítulo)?|ep(?:isodio)?|part(?:e)?)\s*\.?\s*(\d{1,3})(?:$|[\s._\-\]\):])",
    re.IGNORECASE,
)
SEASON_ONLY_RE = re.compile(
    r"(?:^|[\s._\-\[\(])(?:temp(?:orada)?|season|temp\.?|t)\s*\.?\s*(\d{1,2})(?:$|[\s._\-\]\):])",
    re.IGNORECASE,
)
LEADING_NUM_RE = re.compile(r"^\s*0*(\d{1,3})(?:\s*[-._\)]\s*|\s+)")
DUAL_LANG_RE = re.compile(r"\b(dual|multi|lat[\s._-]*ing|esp[\s._-]*ing|spa[\s._-]*eng)\b", re.IGNORECASE)
SPA_LANG_RE = re.compile(r"\b(latino|lat|espa[nñ]ol|espanol|castellano|esp|spa|audio[\s._-]*lat)\b", re.IGNORECASE)
ENG_LANG_RE = re.compile(r"\b(ingles|ingl[eé]s|english|eng|subtitulad[oa]|sub[\s._-]*esp|vose|sub)\b", re.IGNORECASE)
TIER_RE = re.compile(r"\b(free|medium|premium)\b", re.IGNORECASE)
AUTOPUB_RE = re.compile(
    r"^/autopub\s+(#[a-z0-9]+)\s+(tt\d{6,10})\s+(free|medium|premium)\s+(.+)$",
    re.IGNORECASE,
)
W_INTERNAL_RE = re.compile(r"#w_(?:auto|stage|done)_[a-z0-9]+", re.IGNORECASE)

# =========================================================
# CLIENTES DE TELEGRAM
# =========================================================
client = TelegramClient(MemorySession(), API_ID, API_HASH)
backup_client = TelegramClient(MemorySession(), API_ID, API_HASH) if BACKUP_BOT_TOKEN else None
control_bot = TelegramClient(MemorySession(), API_ID, API_HASH) if CONTROL_BOT_TOKEN else None
user_client = (
    TelegramClient(StringSession(USER_SESSION_STRING), API_ID, API_HASH)
    if USER_SESSION_STRING
    else None
)

stream_pool: list[tuple[TelegramClient, str]] = [(client, BOT_TOKEN)]
for _tok in EXTRA_BOT_TOKENS:
    stream_pool.append((TelegramClient(MemorySession(), API_ID, API_HASH), _tok))

_pool_index = 0
message_cache: dict[tuple[int, int, int], tuple[object, float]] = {}

# =========================================================
# ESTADO DEL BRIDGE PRINCIPAL
# =========================================================
publish_lock = asyncio.Lock()
net_lock = asyncio.Lock()

pending_queue: dict[int, list[dict]] = {}
batch_timers: dict[int, asyncio.Task] = {}
chat_modes: dict[int, str] = {}
pending_jobs: dict[tuple[int, int], dict] = {}
pending_series_batches: dict[int, dict] = {}
backed_up_season_posters: set[tuple[str, int]] = set()
backed_up_msg_ids: dict[str, list[int]] = {}
autopub_claimed_ids: dict[tuple[int, int], float] = {}

# =========================================================
# ESTADO DEL CENTRO DE CONTROL 24/7 + COLA PARA COLAB
# =========================================================
SEARCH_CHANNELS: list[int] = list(DEFAULT_SEARCH_CHANNELS)
IGNORED_CHANNELS: set[int] = set(DEFAULT_IGNORED_CHANNELS)
channel_names: dict[int, str] = {}

chat_lang_pref: dict[int, str] = {}
control_chat_state: dict[int, str] = {}
control_incoming_burst: dict[int, list[dict]] = {}
control_burst_timers: dict[int, asyncio.Task] = {}
control_pending_burst_items: dict[int, list[dict]] = {}
control_pending_single_upload: dict[int, dict] = {}
control_pending_series_plan: dict[int, dict] = {}
pending_search_results: dict[str, dict] = {}
pending_series_search: dict[str, dict] = {}
pending_manual_prompts: dict[str, dict] = {}
control_pending_manual_search: dict[int, dict] = {}
pending_confirmations: dict[str, dict] = {}
pending_copy_helpers: dict[str, str] = {}
delivered_records: list[dict] = []

# Cola de conversión remota (MKV / AVI / MOV -> Colab Worker)
worker_lock = asyncio.Lock()
conversion_jobs: dict[str, dict] = {}
conversion_order: list[str] = []
worker_last_seen: float = 0.0
WORKER_ONLINE_WINDOW = 25.0
JOB_STALE_SECONDS = 1200.0  # 20 min sin progreso -> se reencola si Colab se cayó


def _worker_is_online() -> bool:
    return worker_last_seen > 0 and (time.monotonic() - worker_last_seen) <= WORKER_ONLINE_WINDOW


# =========================================================
# UTILIDADES COMPARTIDAS
# =========================================================
def _next_stream_client() -> tuple[int, TelegramClient]:
    global _pool_index
    connected = [(idx, c) for idx, (c, _) in enumerate(stream_pool) if c.is_connected()]
    if not connected:
        return 0, client
    choice = connected[_pool_index % len(connected)]
    _pool_index = (_pool_index + 1) % len(connected)
    return choice


def _is_allowed_chat(chat_id: int) -> bool:
    if not ALLOWED_CHAT_IDS:
        return True
    return str(chat_id) in ALLOWED_CHAT_IDS


def _is_control_allowed(chat_id: int | None) -> bool:
    if chat_id is None:
        return False
    if not CONTROL_ALLOWED_CHAT_ID:
        return True
    return str(chat_id) == CONTROL_ALLOWED_CHAT_ID


def _is_video_message(msg) -> bool:
    if not msg or not msg.file:
        return False
    if getattr(msg, "video", None):
        return True
    mime = (msg.file.mime_type or "").lower()
    if mime.startswith("video/"):
        return True
    name = (msg.file.name or "").lower()
    return name.endswith(VIDEO_EXTS)


def _is_direct_compatible(msg) -> bool:
    if not msg or not msg.file:
        return False
    name = (msg.file.name or "").lower()
    mime = (msg.file.mime_type or "").lower()
    if name.endswith(DIRECT_COMPAT_EXTS):
        return True
    return mime in ("video/mp4", "video/webm") and not name.endswith((".mkv", ".avi", ".mov", ".ts", ".flv"))


def _extract_clean_imdb(text: str | None) -> str | None:
    m = IMDB_RE.search(text or "")
    return m.group(1).lower() if m else None


def _clean_filename(name: str, msg_id: int) -> str:
    base = os.path.splitext(name or f"video_{msg_id}")[0]
    base = re.sub(r"[^\w\s.-]", "", base).strip() or f"video_{msg_id}"
    return f"{base[:85].strip()}.mp4"


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _fmt_gb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def _norm_text(text: str) -> str:
    text = (text or "").lower()
    text = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    text = re.sub(r"[^a-z0-9.\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _prune_claimed_ids():
    now = time.monotonic()
    expired = [k for k, ts in autopub_claimed_ids.items() if (now - ts) > 600]
    for k in expired:
        autopub_claimed_ids.pop(k, None)


def _trim_control_caches():
    for d in (pending_search_results, pending_series_search, pending_confirmations, pending_copy_helpers):
        while len(d) > 35:
            d.pop(next(iter(d)), None)
    if len(delivered_records) > 60:
        del delivered_records[:-60]
    # Limpia trabajos terminados antiguos
    done_ids = [
        jid for jid, j in conversion_jobs.items()
        if j["status"] in ("done", "failed", "cancelled") and (time.monotonic() - j["updated_at"]) > 3600
    ]
    for jid in done_ids:
        conversion_jobs.pop(jid, None)
        if jid in conversion_order:
            conversion_order.remove(jid)


def _detect_lang_info(text: str) -> tuple[str, str]:
    norm = _norm_text(text)
    if DUAL_LANG_RE.search(norm):
        return "dual", "🌐Dual"
    has_spa = bool(SPA_LANG_RE.search(norm))
    has_eng = bool(ENG_LANG_RE.search(norm))
    if has_spa and has_eng:
        return "dual", "🌐Dual"
    if has_spa:
        return "spa", "🇪🇸Esp"
    if has_eng:
        return "eng", "🇺🇸Ing"
    return "und", "❓N/D"


def _extract_episode(text: str) -> tuple[int | None, int | None]:
    m = EPISODE_RE.search(text or "")
    if not m:
        return None, None
    if m.group(1) and m.group(2):
        return int(m.group(1)), int(m.group(2))
    if m.group(3) and m.group(4):
        return int(m.group(3)), int(m.group(4))
    if m.group(5):
        return 1, int(m.group(5))
    return None, None


def _parse_episode_info(text: str, filename: str = "", allow_leading_num: bool = False) -> tuple[int | None, int | None]:
    for src in (text or "", filename or ""):
        if not src:
            continue
        m_se = SEASON_EP_RE.search(src)
        if m_se:
            s = int(m_se.group(1) or m_se.group(3))
            e = int(m_se.group(2) or m_se.group(4))
            if e > 0:
                return max(1, s), e

    for src in (text or "", filename or ""):
        if not src:
            continue
        m_ep = EP_ONLY_RE.search(src)
        if m_ep:
            ep = int(m_ep.group(1))
            if 0 < ep < 1000:
                m_s = SEASON_ONLY_RE.search(src)
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, ep

    if allow_leading_num and filename:
        stem = os.path.splitext(filename)[0]
        m_lead = LEADING_NUM_RE.match(stem)
        if m_lead:
            num = int(m_lead.group(1))
            if 0 < num < 500 and not (1900 <= num <= 2099):
                m_s = SEASON_ONLY_RE.search(f"{text} {stem}")
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, num

    for src in (text or "", filename or ""):
        m_e_tok = re.search(r"(?:^|[\s._\-])E(\d{1,3})(?:$|[\s._\-])", src, re.IGNORECASE)
        if m_e_tok:
            ep = int(m_e_tok.group(1))
            if 0 < ep < 1000:
                m_s_tok = re.search(r"(?:^|[\s._\-])[ST](\d{1,2})(?:$|[\s._\-])", src, re.IGNORECASE)
                s = max(1, int(m_s_tok.group(1))) if m_s_tok else None
                return s, ep

    if allow_leading_num and filename:
        stem = os.path.splitext(filename)[0]
        m_tail = re.search(r"(?:[\s._\-])0*(\d{1,3})$", stem)
        if m_tail:
            num = int(m_tail.group(1))
            if 0 < num < 500 and num not in (240, 360, 480):
                m_s = SEASON_ONLY_RE.search(f"{text} {stem}")
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, num

    return None, None


def _parse_start_season_episode(text: str) -> tuple[int, int]:
    s, e = _parse_episode_info(text, "", allow_leading_num=False)
    if e is not None:
        if s is None:
            m_s = SEASON_ONLY_RE.search(text or "")
            s = max(1, int(m_s.group(1))) if m_s else 1
        return s, e
    m_s = SEASON_ONLY_RE.search(text or "")
    if m_s:
        return max(1, int(m_s.group(1))), 1
    return 1, 1


def _format_ep_code(season: int | None, episode: int | None) -> str | None:
    if season is None or episode is None:
        return None
    return f"S{season:02d}E{episode:02d}"


def _build_video_caption(title: str, ep_tag: str | None, imdb_code: str | None = None, internal_tag: str | None = None) -> str:
    ep_badge = f" `{ep_tag.upper()}`" if ep_tag else ""
    clean_imdb = _extract_clean_imdb(imdb_code)
    imdb_line = f"\n🆔 `{clean_imdb}`" if clean_imdb else ""
    tag_line = f"\n{internal_tag}" if internal_tag else ""
    return f"🎬 **{title}**{ep_badge}{imdb_line}{tag_line}"


def _extract_metadata(text: str, filename: str = "", is_video_caption: bool = False) -> dict | None:
    raw = text or ""
    imdb_match = IMDB_RE.search(raw)
    if not imdb_match:
        return None

    data = {"imdb_id": imdb_match.group(1).lower()}
    season, episode = _extract_episode(raw)
    if season is None and filename:
        season, episode = _extract_episode(filename)
    if season is not None and episode is not None:
        data["season"] = season
        data["episode"] = episode

    tier_scope = raw[imdb_match.end():] if is_video_caption else raw
    tier_match = TIER_RE.search(tier_scope)
    if tier_match:
        data["tier"] = tier_match.group(1).lower()

    return data


def _post_ubox_api_sync(path: str, payload: dict) -> tuple[int, dict]:
    if not UBOX_API_URL:
        return 500, {"ok": False, "error": "Falta configurar UBOX_API_URL."}
    url = f"{UBOX_API_URL}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Stream-Secret": STREAM_SECRET,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=65) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:
            body = {"ok": False, "error": f"HTTP {exc.code}"}
        return exc.code, body
    except Exception as exc:
        return 500, {"ok": False, "error": str(exc)}


def _post_ingest_sync(payload: dict) -> tuple[int, dict]:
    return _post_ubox_api_sync("/api/telegram-ingest/", payload)


def _post_delete_sync(payload: dict) -> tuple[int, dict]:
    return _post_ubox_api_sync("/api/telegram-delete/", payload)


async def _resolve_chat_for(tg_client: TelegramClient, chat_id: int):
    try:
        return await tg_client.get_input_entity(chat_id)
    except Exception:
        pass

    s_id = str(chat_id)
    if s_id.startswith("-100"):
        cid = int(s_id[4:])
        try:
            res = await tg_client(GetChannelsRequest([InputChannel(cid, 0)]))
            if res.chats:
                return utils.get_input_peer(res.chats[0])
        except Exception:
            pass
        try:
            ent = await tg_client.get_entity(PeerChannel(cid))
            return await tg_client.get_input_entity(ent)
        except Exception:
            pass
    elif chat_id < 0:
        try:
            ent = await tg_client.get_entity(PeerChat(abs(chat_id)))
            return await tg_client.get_input_entity(ent)
        except Exception:
            pass

    if tg_client is user_client:
        try:
            await tg_client.get_dialogs(limit=200)
            return await tg_client.get_input_entity(chat_id)
        except Exception:
            pass

    raise HTTPException(
        status_code=404,
        detail="Canal aún no en caché. Envía un mensaje corto en tu canal de Telegram y recarga.",
    )


async def _safe_tg_call(coro_factory, retries: int = 2):
    for attempt in range(retries + 1):
        try:
            return await coro_factory()
        except FloodWaitError as fw:
            if attempt >= retries:
                raise
            wait_s = min(fw.seconds + 1, 60)
            print(f"[FLOODWAIT] Esperando {wait_s}s...", flush=True)
            await asyncio.sleep(wait_s)


# =========================================================
# RESPALDO Y PUBLICACIÓN EN U-BOX (UNEFLIX)
# =========================================================
async def _send_to_backup(
    source_chat_id: int,
    source_msg_id: int,
    result: dict,
    tier: str,
    season: int | None = None,
    episode: int | None = None,
) -> tuple[bool, str]:
    if not BACKUP_CHAT_ID:
        return False, "No configurado"

    tg_client = backup_client if backup_client else client
    try:
        backup_entity = await _resolve_chat_for(tg_client, int(BACKUP_CHAT_ID))
        source_entity = await _resolve_chat_for(tg_client, source_chat_id)
        src_msg = await _safe_tg_call(lambda: tg_client.get_messages(source_entity, ids=source_msg_id))
        if not src_msg or not src_msg.media:
            return False, "No se pudo leer el video origen desde el bot de respaldo"

        title = result.get("title", "Sin título")
        year = result.get("year") or ""
        genres = ", ".join(result.get("genres") or [])
        synopsis = (result.get("synopsis") or "").strip()
        if len(synopsis) > 650:
            synopsis = synopsis[:647] + "..."
        imdb_id = (result.get("imdb_id") or "").lower()
        poster_url = (result.get("poster_url") or "").strip()

        season_key = (imdb_id, season) if (imdb_id and season is not None) else None
        should_send_poster = (season_key is None) or (season_key not in backed_up_season_posters)

        if should_send_poster:
            header = f"🎬 **{title}**" + (f" ({year})" if year else "")
            lines = [header]
            if season is not None:
                lines.append(f"📺 **Temporada {season}**")
            if genres:
                lines.append(f"🎭 **Géneros:** {genres}")
            lines.append(f"🏷️ **Plan:** `{tier}` | 🆔 `{imdb_id}`")
            if synopsis:
                lines.append(f"\n📝 {synopsis}")
            caption = "\n".join(lines)

            if poster_url.startswith("http"):
                try:
                    sent_p = await _safe_tg_call(lambda: tg_client.send_file(backup_entity, poster_url, caption=caption))
                except Exception:
                    sent_p = await _safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))
            else:
                sent_p = await _safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))
            if imdb_id and getattr(sent_p, "id", None):
                backed_up_msg_ids.setdefault(imdb_id, []).append(sent_p.id)

            if season_key is not None:
                backed_up_season_posters.add(season_key)

        ep_part = f" — `T{season:02d}E{episode:02d}`" if (season is not None and episode is not None) else ""
        video_caption = f"▶️ **{title}**{ep_part} | `{imdb_id}`"
        sent_v = await _safe_tg_call(lambda: tg_client.send_file(backup_entity, src_msg.media, caption=video_caption))
        if imdb_id and getattr(sent_v, "id", None):
            backed_up_msg_ids.setdefault(imdb_id, []).append(sent_v.id)
        print(f"[BACKUP OK] {title}{ep_part} copiado a {BACKUP_CHAT_ID}", flush=True)
        return True, "Respaldado en canal secundario"
    except Exception as exc:
        print(f"[BACKUP ERROR] {exc}", flush=True)
        return False, str(exc)


async def _delete_from_backup(imdb_id: str) -> tuple[int, str | None]:
    clean = (imdb_id or "").strip().lower()
    if not BACKUP_CHAT_ID or not clean:
        return 0, None

    for key in [k for k in backed_up_season_posters if k[0] == clean]:
        backed_up_season_posters.discard(key)

    msg_ids: set[int] = set(backed_up_msg_ids.pop(clean, []))
    backup_cid = int(BACKUP_CHAT_ID)
    u_ent = None

    if user_client and user_client.is_connected():
        try:
            u_ent = await _resolve_chat_for(user_client, backup_cid)
            async for m in user_client.iter_messages(u_ent, search=clean, limit=200):
                if clean in (m.raw_text or "").lower():
                    msg_ids.add(m.id)
            if not msg_ids:
                async for m in user_client.iter_messages(u_ent, limit=300):
                    if clean in (m.raw_text or "").lower():
                        msg_ids.add(m.id)
        except Exception as exc:
            if not msg_ids:
                detail = getattr(exc, "detail", None) or str(exc)
                return 0, f"{detail} (verifica que la cuenta de USER_SESSION_STRING sea miembro del canal {backup_cid})"
    elif not msg_ids:
        return 0, "user_client desconectado (no puedo buscar en el canal de respaldo)"

    if not msg_ids:
        return 0, None

    deleter = backup_client if backup_client else client
    ids_list = sorted(msg_ids)
    deleted = 0
    try:
        b_ent = await _resolve_chat_for(deleter, backup_cid)
        for i in range(0, len(ids_list), 100):
            chunk = ids_list[i : i + 100]
            res = await _safe_tg_call(lambda c=chunk: deleter.delete_messages(b_ent, c))
            pts = getattr(res, "pts_count", None)
            if pts == 0 and user_client and user_client.is_connected():
                if u_ent is None:
                    u_ent = await _resolve_chat_for(user_client, backup_cid)
                res_u = await _safe_tg_call(lambda c=chunk: user_client.delete_messages(u_ent, c))
                deleted += getattr(res_u, "pts_count", 0) or len(chunk)
            else:
                deleted += len(chunk)
        return deleted, None
    except Exception as exc:
        if user_client and user_client.is_connected():
            try:
                if u_ent is None:
                    u_ent = await _resolve_chat_for(user_client, backup_cid)
                for i in range(0, len(ids_list), 100):
                    chunk = ids_list[i : i + 100]
                    await _safe_tg_call(lambda c=chunk: user_client.delete_messages(u_ent, c))
                    deleted += len(chunk)
                return deleted, None
            except Exception as exc2:
                return deleted, str(exc2)
        return deleted, str(exc)


async def _publish_payload_unlocked(chat_id: int, msg_id: int, meta: dict, tier: str) -> tuple[bool, str]:
    if not UBOX_API_URL:
        return False, "❌ Falta configurar la variable `UBOX_API_URL` en Northflank."

    payload = {
        "imdb_id": meta["imdb_id"],
        "telegram_chat_id": chat_id,
        "telegram_message_id": msg_id,
        "tier": tier,
    }
    if "season" in meta and "episode" in meta:
        payload["season"] = meta["season"]
        payload["episode"] = meta["episode"]

    status_code, result = await asyncio.to_thread(_post_ingest_sync, payload)
    print(f"[INGEST] msg={msg_id} imdb={payload['imdb_id']} tier={tier} -> HTTP {status_code}: {result}", flush=True)

    if not result.get("ok"):
        return False, f"❌ **Error en U-Box ({status_code})**\n{result.get('error', 'Error desconocido')}"

    state_label = "🆕 Nuevo en catálogo" if result.get("created") else "🔄 Actualizado (ya existía en U-Box)"
    backup_line = ""
    if BACKUP_CHAT_ID:
        ok_bk, bk_msg = await _send_to_backup(
            chat_id,
            msg_id,
            result,
            tier,
            season=meta.get("season"),
            episode=meta.get("episode"),
        )
        backup_line = f"\n💾 Respaldo: {'✅ OK' if ok_bk else f'⚠️ {bk_msg}'}"

    return True, (
        f"✅ **Publicado en U-Box** ({state_label})\n"
        f"🎬 {result.get('title')}\n"
        f"🏷️ Plan: `{tier}` | 🆔 Msg ID: `{msg_id}`"
        f"{backup_line}"
    )


async def _publish_payload(chat_id: int, msg_id: int, meta: dict, tier: str) -> tuple[bool, str]:
    async with publish_lock:
        return await _publish_payload_unlocked(chat_id, msg_id, meta, tier)


async def _publish_items_internal(
    dest_chat_id: int,
    imdb_id: str,
    tier: str,
    items: list[dict],
    progress_cb=None,
) -> str:
    """Publica 1 película o un lote de serie directamente desde app.py (sin pasar por /autopub)."""
    now = time.monotonic()
    for it in items:
        autopub_claimed_ids[(dest_chat_id, int(it["msg_id"]))] = now

    if len(items) == 1:
        it = items[0]
        meta = {"imdb_id": imdb_id}
        if int(it.get("s") or 0) > 0 and int(it.get("e") or 0) > 0:
            meta["season"] = int(it["s"])
            meta["episode"] = int(it["e"])
        _, res_text = await _publish_payload(dest_chat_id, int(it["msg_id"]), meta, tier)
        return res_text

    sorted_items = sorted(items, key=lambda x: (int(x.get("s") or 1), int(x.get("e") or 1)))
    total = len(sorted_items)
    ok_count = 0
    errors = []

    async with publish_lock:
        for idx, it in enumerate(sorted_items, start=1):
            s_num = int(it.get("s") or 1)
            e_num = int(it.get("e") or idx)
            meta = {"imdb_id": imdb_id, "season": s_num, "episode": e_num}
            ok, msg_txt = await _publish_payload_unlocked(dest_chat_id, int(it["msg_id"]), meta, tier)
            if ok:
                ok_count += 1
            else:
                errors.append(f"T{s_num:02d}E{e_num:02d}: {msg_txt}")

            if progress_cb and (idx % 3 == 0) and idx < total:
                try:
                    await progress_cb(f"⏳ Publicando **{idx}/{total}** episodios de `{imdb_id}` (plan `{tier}`)...")
                except Exception:
                    pass
            await asyncio.sleep(0.4)

    summary = (
        f"✅ **Lote de serie finalizado**\n"
        f"• IMDb: `{imdb_id}` | Plan: `{tier}`\n"
        f"• Publicados: **{ok_count}/{total}**"
    )
    if errors:
        summary += "\n\n⚠️ **Errores:**\n" + "\n".join(errors[:5])
    return summary


# =========================================================
# BOT DEL CANAL DESTINO (FLUJO MANUAL + /autopub)
# =========================================================
def _tier_buttons(prefix: str, target_id: int):
    return [
        [
            Button.inline("🆓 Unefista (Free)", data=f"{prefix}:{target_id}:free".encode()),
            Button.inline("🎬 Cinéfilo (Medium)", data=f"{prefix}:{target_id}:medium".encode()),
        ],
        [
            Button.inline("👑 Zerpanito (Premium)", data=f"{prefix}:{target_id}:premium".encode()),
            Button.inline("❌ Cancelar", data=f"cancel:{prefix}:{target_id}".encode()),
        ],
    ]


def _batch_mode_buttons():
    return [
        [Button.inline("📺 Es una Serie (Mismo IMDb)", data=b"mode:series")],
        [Button.inline("🎬 Son Películas distintas (1 por 1)", data=b"mode:movies")],
        [Button.inline("🗑️ Limpiar cola", data=b"mode:clear")],
    ]


async def _announce_queue(chat_id: int):
    try:
        await asyncio.sleep(BATCH_DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return
    finally:
        batch_timers.pop(chat_id, None)

    _prune_claimed_ids()
    raw_queue = pending_queue.get(chat_id, [])
    queue = [it for it in raw_queue if (chat_id, it["msg_id"]) not in autopub_claimed_ids]
    pending_queue[chat_id] = queue
    if not queue:
        pending_queue.pop(chat_id, None)
        return

    entity = await _resolve_chat_for(client, chat_id)

    if len(queue) == 1:
        item = queue[0]
        warn = "\n⚠️ *Aviso:* Archivo MKV/AVI (algunos navegadores o Chromecast pueden no reproducir el audio)." if item["warn_mkv"] else ""
        ep_hint = f"\n🔎 Detectado en nombre: `T{item['season']}E{item['episode']}`" if item["season"] else ""
        await client.send_message(
            entity,
            f"🎬 **Video detectado:** `{item['name']}` (ID `{item['msg_id']}`){ep_hint}{warn}\n\n"
            "Envía ahora el **enlace o código de IMDb** (ej. `tt21357150` o `tt0903747 S01E01`).\n"
            "*(Si vas a subir más videos de una serie, síguelos enviando ahora)*",
        )
        return

    preview_lines = []
    for i, item in enumerate(queue[:8], start=1):
        ep_tag = f" `[T{item['season']}E{item['episode']}]`" if item["season"] else ""
        mkv_tag = " ⚠️MKV" if item["warn_mkv"] else ""
        preview_lines.append(f"{i}. `{item['name'][:38]}`{ep_tag}{mkv_tag}")
    if len(queue) > 8:
        preview_lines.append(f"... y {len(queue) - 8} videos más.")

    await client.send_message(
        entity,
        f"📦 **Recibí {len(queue)} videos seguidos:**\n"
        + "\n".join(preview_lines)
        + "\n\n**¿Qué acabas de subir?** Elige una opción:",
        buttons=_batch_mode_buttons(),
    )


async def _prompt_next_movie_in_queue(chat_id: int):
    queue = pending_queue.get(chat_id, [])
    entity = await _resolve_chat_for(client, chat_id)
    if not queue:
        chat_modes.pop(chat_id, None)
        await client.send_message(entity, "🎉 **¡Cola terminada!** Todos los videos fueron procesados.")
        return

    nxt = queue[0]
    await client.send_message(
        entity,
        f"🎬 **Siguiente película en cola ({len(queue)} restantes):**\n"
        f"• Archivo: `{nxt['name']}` (ID `{nxt['msg_id']}`)\n\n"
        "Envía su **enlace o código de IMDb** (o escribe `/limpiar` para cancelar el resto).",
    )


@client.on(events.NewMessage(pattern=AUTOPUB_RE))
async def _cmd_autopub(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return

    tag = event.pattern_match.group(1).lower()
    imdb_id = event.pattern_match.group(2).lower()
    tier = event.pattern_match.group(3).lower()
    items_str = event.pattern_match.group(4).strip()

    parsed_items = []
    for tok in items_str.split(","):
        m_it = re.match(r"^(\d+):(\d+)x(\d+)$", tok.strip())
        if not m_it:
            continue
        parsed_items.append({"msg_id": int(m_it.group(1)), "s": int(m_it.group(2)), "e": int(m_it.group(3))})

    if not parsed_items:
        return

    now = time.monotonic()
    claimed_set = set()
    for it in parsed_items:
        autopub_claimed_ids[(event.chat_id, it["msg_id"])] = now
        claimed_set.add(it["msg_id"])

    if event.chat_id in pending_queue:
        pending_queue[event.chat_id] = [q for q in pending_queue[event.chat_id] if q["msg_id"] not in claimed_set]
        if not pending_queue[event.chat_id]:
            pending_queue.pop(event.chat_id, None)
            t = batch_timers.pop(event.chat_id, None)
            if t and not t.done():
                t.cancel()

    try:
        await event.delete()
    except Exception:
        pass

    entity = await _resolve_chat_for(client, event.chat_id)
    status_msg = await client.send_message(entity, f"⏳ Publicando `{imdb_id}` en U-Box (plan `{tier}`)...")
    summary = await _publish_items_internal(
        event.chat_id,
        imdb_id,
        tier,
        parsed_items,
        progress_cb=lambda txt: status_msg.edit(txt),
    )
    await status_msg.edit(f"{summary}\n🔖 `{tag}`")


@client.on(events.NewMessage(pattern=r"^/help(@\w+)?$"))
async def _cmd_help(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return
    await event.reply(
        "🎬 **U-Box Streamer — Guía rápida**\n\n"
        "**1. Una película o episodio (manual):**\n"
        "Sube el video con el enlace IMDb en el texto, o sube el video solo y luego envía el IMDb.\n"
        "• Película: `tt21357150` (o `tt21357150 free` para publicar directo)\n"
        "• Episodio: `tt0903747 S01E01`\n\n"
        "**2. Varios videos a la vez (manual):**\n"
        "Reenvía todos los videos seguidos. El bot los agrupa en 2 segundos y te pregunta si son Serie o Películas.\n\n"
        "**Comandos:** `/cola` | `/limpiar` | `/id` | `/status`"
    )


@client.on(events.NewMessage(pattern=r"^/id(@\w+)?$"))
async def _cmd_id(event):
    if event.out:
        return
    await event.reply(f"🆔 **ID de este chat:** `{event.chat_id}`")


@client.on(events.NewMessage(pattern=r"^/status(@\w+)?$"))
async def _cmd_status(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return
    active_workers = sum(1 for c, _ in stream_pool if c.is_connected())
    bk_bot_status = "✅ Bot independiente activo" if (backup_client and backup_client.is_connected()) else "Mismo bot principal"
    ctrl_status = "✅ Activo 24/7" if (control_bot and control_bot.is_connected()) else "No configurado"
    user_status = "✅ Conectado" if (user_client and user_client.is_connected()) else "No configurado"
    colab_status = "🟢 Conectado" if _worker_is_online() else "⚪ Apagado"
    pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
    q_len = len(pending_queue.get(event.chat_id, []))
    await event.reply(
        "📡 **Estado de U-Box Bridge**\n"
        f"• Chat ID actual: `{event.chat_id}`\n"
        f"• UBOX_API_URL: `{UBOX_API_URL or '❌ NO CONFIGURADA'}`\n"
        f"• BACKUP_CHAT_ID: `{BACKUP_CHAT_ID or 'No configurado'}`\n"
        f"• Bot de respaldo: {bk_bot_status}\n"
        f"• Bot IMDb 24/7: `{ctrl_status}` | Buscador: `{user_status}`\n"
        f"• Colab Worker (MKV/AVI): `{colab_status}` | Pendientes: `{pending_conv}`\n"
        f"• Pool de streaming: `{active_workers}/{len(stream_pool)}` bots activos\n"
        f"• Videos en cola manual: `{q_len}` (Modo: `{chat_modes.get(event.chat_id, 'normal')}`)"
    )


@client.on(events.NewMessage(pattern=r"^/cola(@\w+)?$"))
async def _cmd_queue(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return
    queue = pending_queue.get(event.chat_id, [])
    if not queue:
        await event.reply("📭 La cola está vacía. No hay videos pendientes.")
        return
    lines = [f"{i}. `{it['name']}` (ID `{it['msg_id']}`)" for i, it in enumerate(queue, start=1)]
    await event.reply(
        f"📦 **Videos en cola ({len(queue)}):**\n" + "\n".join(lines[:15]),
        buttons=_batch_mode_buttons() if len(queue) > 1 else None,
    )


@client.on(events.NewMessage(pattern=r"^/limpiar(@\w+)?$"))
async def _cmd_clear(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return
    pending_queue.pop(event.chat_id, None)
    chat_modes.pop(event.chat_id, None)
    pending_series_batches.pop(event.chat_id, None)
    task = batch_timers.pop(event.chat_id, None)
    if task:
        task.cancel()
    await event.reply("🧹 Cola limpiada y modos reiniciados.")


@client.on(events.NewMessage)
@client.on(events.MessageEdited)
async def _handle_channel_updates(event):
    if event.out:
        return

    msg = event.message
    text = (event.raw_text or "").strip()

    if text.startswith(("/help", "/status", "/cola", "/limpiar", "/id", "/autopub")):
        return
    if not _is_allowed_chat(event.chat_id):
        return
    if W_INTERNAL_RE.search(text):
        return

    _prune_claimed_ids()

    if msg and msg.file:
        if not _is_video_message(msg):
            return
        if (event.chat_id, msg.id) in autopub_claimed_ids:
            return

        filename = msg.file.name or f"video_{msg.id}.mp4"
        warn_mkv = filename.lower().endswith((".mkv", ".avi"))
        meta = _extract_metadata(text, filename, is_video_caption=True)

        if meta:
            if "tier" in meta:
                _, res_text = await _publish_payload(event.chat_id, msg.id, meta, meta["tier"])
                await event.reply(res_text)
                return

            pending_jobs[(event.chat_id, msg.id)] = meta
            ep_info = f" (T{meta['season']}E{meta['episode']})" if "season" in meta else ""
            warn_line = "\n⚠️ *Aviso:* Formato MKV/AVI." if warn_mkv else ""
            await event.reply(
                f"🎬 **Listo para publicar**\n"
                f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
                f"• Video: `{filename}` (ID `{msg.id}`){warn_line}\n\n"
                "Elige el plan para publicarlo en U-Box:",
                buttons=_tier_buttons("pub", msg.id),
            )
            return

        season, episode = _parse_episode_info(text, filename, allow_leading_num=True)

        queue = pending_queue.setdefault(event.chat_id, [])
        if not any(it["msg_id"] == msg.id for it in queue):
            queue.append({
                "msg_id": msg.id,
                "name": filename,
                "season": season,
                "episode": episode,
                "warn_mkv": warn_mkv,
            })

        old_task = batch_timers.get(event.chat_id)
        if old_task and not old_task.done():
            old_task.cancel()
        batch_timers[event.chat_id] = asyncio.create_task(_announce_queue(event.chat_id))
        return

    meta = _extract_metadata(text, is_video_caption=False)
    if not meta:
        return

    if chat_modes.get(event.chat_id) == "series_batch" and not event.is_reply:
        queue = pending_queue.get(event.chat_id, [])
        if not queue:
            chat_modes.pop(event.chat_id, None)
            await event.reply("⚠️ No hay videos en la cola para esta serie.")
            return

        start_season = meta.get("season") or 1
        start_ep = meta.get("episode") or 1
        assigned = []
        ordered_queue = sorted(
            queue,
            key=lambda it: (
                it["season"] if it["season"] is not None else start_season,
                it["episode"] if it["episode"] is not None else 999999,
                it["msg_id"],
            ),
        )
        next_ep = start_ep

        for item in ordered_queue:
            s = item["season"] if item["season"] is not None else start_season
            e = item["episode"] if item["episode"] is not None else next_ep
            if item["episode"] is None:
                next_ep += 1
            else:
                next_ep = e + 1
            assigned.append({"msg_id": item["msg_id"], "name": item["name"], "season": s, "episode": e})

        assigned.sort(key=lambda it: (it["season"], it["episode"]))
        pending_series_batches[event.chat_id] = {"imdb_id": meta["imdb_id"], "items": assigned}

        if "tier" in meta:
            await _execute_series_batch(event, event.chat_id, meta["tier"])
            return

        preview = "\n".join(
            f"• `T{it['season']:02d}E{it['episode']:02d}` ← `{it['name'][:34]}`"
            for it in assigned[:10]
        )
        if len(assigned) > 10:
            preview += f"\n... y {len(assigned) - 10} episodios más."

        await event.reply(
            f"📺 **Lote de Serie listo ({len(assigned)} episodios)**\n"
            f"• IMDb: `{meta['imdb_id']}`\n\n"
            f"{preview}\n\n"
            "Elige el plan para publicar todos en U-Box:",
            buttons=_tier_buttons("batch", event.chat_id),
        )
        return

    target_item = None
    if event.is_reply:
        replied = await event.get_reply_message()
        if _is_video_message(replied):
            fname = replied.file.name or f"video_{replied.id}.mp4"
            s, e = _parse_episode_info(replied.raw_text or "", fname, allow_leading_num=True)
            target_item = {"msg_id": replied.id, "name": fname, "season": s, "episode": e}

    if not target_item:
        queue = pending_queue.get(event.chat_id, [])
        if queue:
            target_item = queue.pop(0)

    if not target_item:
        await event.reply(
            f"⚠️ Detecté el IMDb `{meta['imdb_id']}`, pero no hay ningún video en espera.\n"
            "Sube primero el video o responde directamente al video con el enlace de IMDb."
        )
        return

    if "season" not in meta and target_item.get("episode") is not None:
        meta["season"] = target_item.get("season") or 1
        meta["episode"] = target_item["episode"]

    if "tier" in meta:
        _, res_text = await _publish_payload(event.chat_id, target_item["msg_id"], meta, meta["tier"])
        await event.reply(res_text)
        if chat_modes.get(event.chat_id) == "movie_one_by_one":
            await _prompt_next_movie_in_queue(event.chat_id)
        return

    pending_jobs[(event.chat_id, target_item["msg_id"])] = meta
    ep_info = f" (T{meta['season']}E{meta['episode']})" if "season" in meta else ""
    await event.reply(
        f"🔗 **Video vinculado**\n"
        f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
        f"• Archivo: `{target_item['name']}` (ID `{target_item['msg_id']}`)\n\n"
        "Elige el plan para publicarlo en U-Box:",
        buttons=_tier_buttons("pub", target_item["msg_id"]),
    )


async def _execute_series_batch(event, chat_id: int, tier: str):
    batch = pending_series_batches.pop(chat_id, None)
    if not batch:
        return
    pending_queue.pop(chat_id, None)
    chat_modes.pop(chat_id, None)

    items = [{"msg_id": it["msg_id"], "s": it["season"], "e": it["episode"]} for it in batch["items"]]
    imdb_id = batch["imdb_id"]
    status_msg = await event.reply(f"⏳ Publicando **0/{len(items)}** episodios de `{imdb_id}` en U-Box...")
    summary = await _publish_items_internal(
        chat_id,
        imdb_id,
        tier,
        items,
        progress_cb=lambda txt: status_msg.edit(txt),
    )
    await status_msg.edit(summary)


@client.on(events.CallbackQuery)
async def _handle_callbacks(event):
    if not _is_allowed_chat(event.chat_id):
        await event.answer("Canal no autorizado", alert=True)
        return

    parts = event.data.decode("utf-8", errors="ignore").split(":")
    action = parts[0]

    if action == "mode" and len(parts) == 2:
        mode = parts[1]
        if mode == "clear":
            pending_queue.pop(event.chat_id, None)
            chat_modes.pop(event.chat_id, None)
            pending_series_batches.pop(event.chat_id, None)
            await event.edit("🗑️ Cola limpiada.")
            await event.answer("Cola vacía")
            return
        if mode == "series":
            chat_modes[event.chat_id] = "series_batch"
            await event.edit(
                "📺 **Modo Serie activado.**\n\n"
                "Envía el **enlace o código IMDb de la serie**.\n"
                "• Con `S01E01` en el nombre: solo `tt0903747`\n"
                "• Sin número: `tt0903747 S01E01` y los numera en orden."
            )
            await event.answer("Modo Serie")
            return
        if mode == "movies":
            chat_modes[event.chat_id] = "movie_one_by_one"
            await event.edit("🎬 **Modo Películas distintas activado (1 por 1).**")
            await event.answer("Modo Películas")
            await _prompt_next_movie_in_queue(event.chat_id)
            return

    if action == "cancel" and len(parts) == 3:
        prefix, target_id = parts[1], int(parts[2])
        if prefix == "pub":
            pending_jobs.pop((event.chat_id, target_id), None)
        elif prefix == "batch":
            pending_series_batches.pop(event.chat_id, None)
        await event.edit("❌ Publicación cancelada.")
        await event.answer("Cancelado")
        if prefix == "pub" and chat_modes.get(event.chat_id) == "movie_one_by_one":
            await _prompt_next_movie_in_queue(event.chat_id)
        return

    if action == "batch" and len(parts) == 3:
        tier = parts[2]
        if event.chat_id not in pending_series_batches:
            await event.answer("Este lote ya expiró o fue procesado.", alert=True)
            return
        await event.answer("Publicando lote...")
        await event.edit("⏳ Procesando lote de episodios...")
        await _execute_series_batch(event, event.chat_id, tier)
        return

    if action == "pub" and len(parts) == 3:
        msg_id = int(parts[1])
        tier = parts[2]
        meta = pending_jobs.pop((event.chat_id, msg_id), None)
        if not meta:
            await event.answer("Esta solicitud ya expiró o fue procesada.", alert=True)
            return
        await event.answer("Publicando en U-Box...")
        await event.edit(f"⏳ Importando `{meta['imdb_id']}` desde TMDB y respaldando...")
        _, res_text = await _publish_payload(event.chat_id, msg_id, meta, tier)
        await event.edit(res_text)
        if chat_modes.get(event.chat_id) == "movie_one_by_one":
            await _prompt_next_movie_in_queue(event.chat_id)


# =========================================================
# CENTRO DE CONTROL 24/7 (IMDb + BÚSQUEDA + COLA MKV/AVI)
# =========================================================
def _save_channels_cfg():
    data = {
        "active": list(dict.fromkeys(SEARCH_CHANNELS)),
        "ignored": sorted(IGNORED_CHANNELS),
        "names": {str(k): v for k, v in channel_names.items()},
    }
    try:
        with open(CHANNELS_CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _load_channels_cfg():
    global SEARCH_CHANNELS, IGNORED_CHANNELS
    if os.path.exists(CHANNELS_CFG_PATH):
        try:
            with open(CHANNELS_CFG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_ign = {int(x) for x in data.get("ignored", [])}
            IGNORED_CHANNELS = set(DEFAULT_IGNORED_CHANNELS) | loaded_ign
            loaded_act = [int(x) for x in data.get("active", []) if int(x) not in IGNORED_CHANNELS]
            for cid in DEFAULT_SEARCH_CHANNELS:
                if cid not in IGNORED_CHANNELS and cid not in loaded_act:
                    loaded_act.append(cid)
            SEARCH_CHANNELS = [c for c in dict.fromkeys(loaded_act) if c != DEST_CHAT_ID]
            for k, v in (data.get("names") or {}).items():
                try:
                    channel_names[int(k)] = str(v)
                except ValueError:
                    pass
            return
        except Exception:
            pass
    SEARCH_CHANNELS = [c for c in DEFAULT_SEARCH_CHANNELS if c not in IGNORED_CHANNELS and c != DEST_CHAT_ID]


async def _sync_search_channels() -> list[tuple[int, str]]:
    if not user_client or not user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank para buscar en canales.")
    dialogs = await user_client.get_dialogs()
    actuales = set(SEARCH_CHANNELS)
    agregados: list[tuple[int, str]] = []

    for d in dialogs:
        if not d.is_channel:
            continue
        channel_names[d.id] = (d.name or str(d.id)).strip()
        if d.id == DEST_CHAT_ID or d.id in IGNORED_CHANNELS or d.id in actuales:
            continue
        SEARCH_CHANNELS.append(d.id)
        actuales.add(d.id)
        agregados.append((d.id, channel_names[d.id]))

    _save_channels_cfg()
    return agregados


def _render_channels_manager(page: int = 0, view: str = "active") -> tuple[str, list]:
    per_page = 7
    if view == "active":
        items = list(SEARCH_CHANNELS)
        total = len(items)
        max_page = max(0, (total - 1) // per_page)
        page = max(0, min(page, max_page))
        chunk = items[page * per_page : (page + 1) * per_page]

        lines = [f"📢 **Canales activos de búsqueda ({total})** — Pág. {page + 1}/{max_page + 1}"]
        lines.append("Toca un canal para **quitarlo**:\n")
        btns = []
        for idx, cid in enumerate(chunk, start=page * per_page + 1):
            cname = channel_names.get(cid, str(cid))
            lines.append(f"{idx}. **{cname}** (`{cid}`)")
            btns.append([Button.inline(f"❌ Quitar: {cname[:30]}", data=f"chmgr:del:{cid}:{page}".encode())])
        if not chunk:
            lines.append("*(No hay canales activos)*")

        nav = []
        if page > 0:
            nav.append(Button.inline("⬅️ Anterior", data=f"chmgr:act:{page - 1}".encode()))
        if page < max_page:
            nav.append(Button.inline("Siguiente ➡️", data=f"chmgr:act:{page + 1}".encode()))
        if nav:
            btns.append(nav)

        btns.append([
            Button.inline("🔄 Re-escanear nuevos", data=b"chmgr:rescan"),
            Button.inline(f"♻️ Ignorados ({len(IGNORED_CHANNELS)})", data=b"chmgr:ign:0"),
        ])
        btns.append([Button.inline("⬅️ Volver al menú", data=b"chmgr:home")])
        return "\n".join(lines), btns

    items = sorted(IGNORED_CHANNELS)
    total = len(items)
    max_page = max(0, (total - 1) // per_page)
    page = max(0, min(page, max_page))
    chunk = items[page * per_page : (page + 1) * per_page]

    lines = [f"♻️ **Canales ignorados ({total})** — Pág. {page + 1}/{max_page + 1}"]
    lines.append("Toca uno para **restaurarlo**:\n")
    btns = []
    for idx, cid in enumerate(chunk, start=page * per_page + 1):
        cname = channel_names.get(cid, str(cid))
        lines.append(f"{idx}. {cname} (`{cid}`)")
        btns.append([Button.inline(f"➕ Restaurar: {cname[:28]}", data=f"chmgr:add:{cid}:{page}".encode())])
    if not chunk:
        lines.append("*(No hay canales ignorados)*")

    nav = []
    if page > 0:
        nav.append(Button.inline("⬅️ Anterior", data=f"chmgr:ign:{page - 1}".encode()))
    if page < max_page:
        nav.append(Button.inline("Siguiente ➡️", data=f"chmgr:ign:{page + 1}".encode()))
    if nav:
        btns.append(nav)

    btns.append([Button.inline("📢 Ver canales activos", data=b"chmgr:act:0")])
    btns.append([Button.inline("⬅️ Volver al menú", data=b"chmgr:home")])
    return "\n".join(lines), btns


# --- Búsqueda de títulos IMDb (ES + EN) ---
def _clean_preview_title(raw: str | None) -> str | None:
    if not raw:
        return None
    t = html.unescape(raw).strip()
    t = re.sub(r"\s*-\s*IMDb.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*⭐.*$", "", t).strip()
    t = re.sub(r"\s*\((?:TV\s+Series\s+|Serie\s+de\s+TV\s+)?\d{4}.*$", "", t, flags=re.IGNORECASE).strip()
    return t if len(t) >= 2 else None


def _extract_title_from_tg_preview(msg) -> str | None:
    media = getattr(msg, "media", None)
    wp = getattr(media, "webpage", None) if media else None
    if wp and getattr(wp, "title", None):
        return _clean_preview_title(wp.title)
    return None


def _fetch_wikidata_spanish_title_sync(clean_id: str) -> str | None:
    sparql = (
        f'SELECT ?label WHERE {{ ?item wdt:P345 "{clean_id}" . '
        f'?item rdfs:label ?label . FILTER(LANG(?label) = "es") }} LIMIT 1'
    )
    url = "https://query.wikidata.org/sparql?format=json&query=" + urllib.parse.quote(sparql)
    req = urllib.request.Request(url, headers={"User-Agent": "UBoxBot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        bindings = (data.get("results") or {}).get("bindings") or []
        if bindings:
            val = (bindings[0].get("label") or {}).get("value")
            return _clean_preview_title(val)
    except Exception:
        pass
    return None


def _fetch_imdb_html_spanish_sync(clean_id: str) -> str | None:
    url = f"https://www.imdb.com/title/{clean_id}/"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "es-419,es;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            page = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', page, re.IGNORECASE)
        if m:
            return _clean_preview_title(m.group(1))
    except Exception:
        pass
    return None


def _fetch_imdb_info_sync(imdb_id: str, preview_title: str | None = None) -> tuple[list[str], int | None, bool]:
    clean_id = _extract_clean_imdb(imdb_id)
    if not clean_id:
        return [], None, False

    title_en = None
    year = None
    is_series = False

    url = f"https://v3.sg.media-imdb.com/suggestion/t/{clean_id}.json"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        picked = None
        for item in data.get("d", []):
            if str(item.get("id", "")).lower() == clean_id:
                picked = item
                break
        if not picked and data.get("d"):
            picked = data["d"][0]
        if picked:
            qid = (picked.get("qid") or "").lower()
            q = (picked.get("q") or "").lower()
            is_series = ("series" in qid) or ("series" in q) or (qid in ("tvseries", "tvminiseries"))
            title_en = picked.get("l")
            year = picked.get("y")
    except Exception:
        pass

    title_es = preview_title or _fetch_wikidata_spanish_title_sync(clean_id) or _fetch_imdb_html_spanish_sync(clean_id)
    titles: list[str] = []
    if title_es:
        titles.append(title_es)
    if title_en and _norm_text(title_en) not in {_norm_text(t) for t in titles}:
        titles.append(title_en)
    return titles, year, is_series


async def _resolve_imdb_info(imdb_id: str, preview_title: str | None = None) -> tuple[list[str], int | None, bool]:
    return await asyncio.to_thread(_fetch_imdb_info_sync, imdb_id, preview_title)


def _get_video_height(msg) -> int:
    doc = getattr(msg, "document", None)
    if not doc:
        return 0
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeVideo):
            return int(getattr(attr, "h", 0) or 0)
    return 0


def _score_candidate(titles: list[str], year: int | None, msg, lang_pref: str = "ask") -> dict:
    file_obj = getattr(msg, "file", None)
    fname = (getattr(file_obj, "name", "") or "").strip()
    caption = (msg.raw_text or "").strip()
    raw_label = fname or (caption.splitlines()[0] if caption else f"video_{msg.id}")

    full_txt = f"{fname} {caption}"
    haystack = _norm_text(full_txt)
    lang_code, lang_badge = _detect_lang_info(full_txt)

    best_pts_name = 0.0
    for t in titles:
        target = _norm_text(t)
        if not target:
            continue
        sim = SequenceMatcher(None, target, haystack).ratio()
        pts = sim * 28.0
        if target in haystack:
            pts += 10.0
        else:
            tokens = [w for w in target.split() if len(w) > 2]
            if tokens:
                hits = sum(1 for w in tokens if w in haystack)
                pts += 8.0 * (hits / len(tokens))
        best_pts_name = max(best_pts_name, pts)

    if year and str(year) in haystack:
        best_pts_name += 5.0
    if re.search(r"\b(camrip|hdcam|cam|\bts\b|telesync|hdts)\b", haystack):
        best_pts_name -= 18.0

    if lang_pref == "spa":
        if lang_code in ("spa", "dual"):
            best_pts_name += 8.0
        elif lang_code == "eng":
            best_pts_name -= 10.0
    elif lang_pref == "eng":
        if lang_code in ("eng", "dual"):
            best_pts_name += 8.0
        elif lang_code == "spa":
            best_pts_name -= 10.0

    pts_name = max(0.0, min(40.0, best_pts_name))
    vh = _get_video_height(msg)
    if re.search(r"\b(2160p|4k|remux)\b", haystack) or vh >= 2000:
        pts_qual, qual_tag = 35.0, "4K"
    elif re.search(r"\b(1080p|bluray|bdrip|web-?dl)\b", haystack) or vh >= 1000:
        pts_qual, qual_tag = 28.0, "1080p"
    elif re.search(r"\b(720p|webrip)\b", haystack) or vh >= 680:
        pts_qual, qual_tag = 18.0, "720p"
    elif re.search(r"\b480p\b", haystack) or (0 < vh < 680):
        pts_qual, qual_tag = 8.0, "480p"
    else:
        pts_qual, qual_tag = 10.0, "N/D"

    if fname.lower().endswith((".mp4", ".mkv")):
        pts_qual = min(35.0, pts_qual + 3.0)

    size_bytes = int(getattr(file_obj, "size", 0) or 0)
    gb = size_bytes / (1024 ** 3)
    if gb >= 2.5:
        pts_size = 25.0
    elif gb >= 1.2:
        pts_size = 18.0
    elif gb >= 0.7:
        pts_size = 12.0
    elif size_bytes > 0:
        pts_size = 5.0
    else:
        pts_size = 0.0

    return {
        "total": round(pts_name + pts_qual + pts_size, 1),
        "qual_tag": qual_tag,
        "lang_code": lang_code,
        "lang_badge": lang_badge,
        "size_bytes": size_bytes,
        "gb": round(gb, 2),
        "label": raw_label[:75],
        "msg": msg,
    }


def _make_search_queries(titles: list[str]) -> list[str]:
    queries: list[str] = []
    seen = set()
    for t in titles:
        main_part = t.split(":")[0].strip() if ":" in t else t
        norm_full = _norm_text(t)
        norm_main = _norm_text(main_part)
        for cand in (norm_main, norm_full):
            words = cand.split()
            if not words:
                continue
            q = " ".join(words[:4]) if len(words) <= 4 else " ".join([w for w in words if len(w) > 2][:3] or words[:3])
            if q and q not in seen:
                seen.add(q)
                queries.append(q)
    return queries[:3]


async def _iter_channel_safe(ch: int, query: str, limit: int) -> tuple[str, list]:
    async def _do():
        ent = await user_client.get_entity(ch)
        ch_name = getattr(ent, "title", str(ch))
        channel_names[ch] = ch_name
        msgs = []
        async for msg in user_client.iter_messages(ent, search=query, limit=limit):
            if _is_video_message(msg):
                msgs.append((ch, msg))
        return ch_name, msgs

    try:
        return await asyncio.wait_for(_do(), timeout=SEARCH_CHANNEL_TIMEOUT)
    except Exception as e:
        print(f"[Buscar] Timeout/Error canal {ch} '{query}': {e}", flush=True)
        return channel_names.get(ch, str(ch)), []


async def _search_top5_in_channels(titles: list[str], year: int | None, lang_pref: str = "ask") -> list[dict]:
    if not SEARCH_CHANNELS:
        raise RuntimeError("No hay canales configurados. Usa `/canales` o `/escanear`.")
    if not user_client or not user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank.")

    queries = _make_search_queries(titles)
    candidates = []
    seen = set()

    for q in queries:
        results = await asyncio.gather(*(_iter_channel_safe(ch, q, 25) for ch in SEARCH_CHANNELS))
        for ch_name, msgs in results:
            for ch_id, msg in msgs:
                key = (ch_id, msg.id)
                if key in seen:
                    continue
                seen.add(key)
                scored = _score_candidate(titles, year, msg, lang_pref=lang_pref)
                scored["channel_name"] = ch_name
                scored["channel_id"] = ch_id
                candidates.append(scored)

    candidates.sort(key=lambda x: (x["total"], x["size_bytes"]), reverse=True)
    return candidates[:5]


async def _search_series_in_channels(titles: list[str], year: int | None, lang_pref: str = "ask") -> dict[int, list[dict]]:
    if not SEARCH_CHANNELS:
        raise RuntimeError("No hay canales configurados. Usa `/canales` o `/escanear`.")
    if not user_client or not user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank.")

    queries = _make_search_queries(titles)
    best_by_ep: dict[tuple[int, int], dict] = {}
    seen = set()

    for q in queries:
        results = await asyncio.gather(*(_iter_channel_safe(ch, q, 120) for ch in SEARCH_CHANNELS))
        for ch_name, msgs in results:
            for ch_id, msg in msgs:
                key = (ch_id, msg.id)
                if key in seen:
                    continue
                seen.add(key)

                fname = getattr(msg.file, "name", "") or ""
                s, e = _parse_episode_info(msg.raw_text or "", fname, allow_leading_num=True)
                if s is None or e is None:
                    continue

                scored = _score_candidate(titles, year, msg, lang_pref=lang_pref)
                scored["channel_name"] = ch_name
                scored["channel_id"] = ch_id
                scored["season"] = s
                scored["episode"] = e
                scored["ep_code"] = _format_ep_code(s, e)

                ep_key = (s, e)
                prev = best_by_ep.get(ep_key)
                if prev is None or (scored["total"], scored["size_bytes"]) > (prev["total"], prev["size_bytes"]):
                    best_by_ep[ep_key] = scored

    seasons: dict[int, list[dict]] = {}
    for (s, _), item in sorted(best_by_ep.items()):
        seasons.setdefault(s, []).append(item)
    return seasons


async def _get_dest_sender() -> tuple[TelegramClient, object, str]:
    if not DEST_CHAT_ID:
        raise RuntimeError("Falta `ALLOWED_CHAT_ID` / `DEST_CHAT_ID` en Northflank.")
    if user_client and user_client.is_connected():
        try:
            u_ent = await _resolve_chat_for(user_client, DEST_CHAT_ID)
            return user_client, u_ent, "user"
        except Exception:
            pass
    if control_bot and control_bot.is_connected():
        b_ent = await _resolve_chat_for(control_bot, DEST_CHAT_ID)
        return control_bot, b_ent, "bot"
    c_ent = await _resolve_chat_for(client, DEST_CHAT_ID)
    return client, c_ent, "main_bot"


async def _enqueue_conversion_job(
    chat_id: int,
    label: str,
    imdb_id: str | None,
    tier: str | None,
    items: list[dict],
    cleanup_msg_ids: list[int] | None = None,
) -> dict:
    job_id = uuid.uuid4().hex[:8]
    lang_pref = chat_lang_pref.get(chat_id, "ask")
    conv_cnt = sum(1 for it in items if not it.get("is_direct"))
    online = _worker_is_online()

    note = (
        "🟢 **Colab Worker está conectado:** comenzará en segundos."
        if online
        else "⚪ **Colab Worker está apagado.** Enciende tu Celda 2 en Colab cuando quieras para convertir y publicar esto automáticamente."
    )
    status_msg = await control_bot.send_message(
        chat_id,
        f"📥 **En cola de conversión (`#{job_id}`)**\n"
        f"• Contenido: **{label}**\n"
        f"• Archivos: `{len(items)}` (`{conv_cnt}` ⚙️MKV/AVI a convertir)\n"
        f"• Plan: `{tier or 'Solo subir al canal'}` | Idioma: `{lang_pref}`\n\n"
        f"{note}",
        buttons=[[Button.inline("🛑 Cancelar trabajo", data=f"wjob:cancel:{job_id}".encode())]],
    )

    job = {
        "job_id": job_id,
        "status": "queued",
        "cancelled": False,
        "created_at": time.monotonic(),
        "updated_at": time.monotonic(),
        "chat_id": chat_id,
        "status_msg_id": status_msg.id,
        "label": label,
        "imdb_id": _extract_clean_imdb(imdb_id),
        "tier": tier,
        "lang_pref": lang_pref,
        "dest_chat_id": DEST_CHAT_ID,
        "items": items,
        "cleanup_msg_ids": list(cleanup_msg_ids or []),
    }
    async with worker_lock:
        conversion_jobs[job_id] = job
        conversion_order.append(job_id)
    return job


async def _stage_manual_msg_for_colab(msg, job_hint: str) -> int:
    """Copia sin descargar/subir un video manual del bot al canal destino para que Colab lo lea por ID global."""
    b_ent = await _resolve_chat_for(control_bot, DEST_CHAT_ID)
    async with net_lock:
        sent = await _safe_tg_call(
            lambda: control_bot.send_file(b_ent, msg.media, caption=f"#w_stage_{job_hint}")
        )
    return sent.id


async def _send_series_copy_prompt(chat_id: int, label: str, total_eps: int, imdb_id: str | None, first_ep_code: str | None):
    clean_imdb = _extract_clean_imdb(imdb_id)
    if not clean_imdb:
        await control_bot.send_message(
            chat_id,
            f"🏁 **{label} subida en orden ({total_eps} caps) a `{DEST_CHAT_ID}`.**\n"
            "👉 Ve al canal destino, toca **\"📺 Es una Serie (Mismo IMDb)\"** y pega el código IMDb.",
        )
        return

    paste_base = f"{clean_imdb} {first_ep_code}" if first_ep_code else clean_imdb
    ctok = uuid.uuid4().hex[:8]
    pending_copy_helpers[ctok] = paste_base

    await control_bot.send_message(
        chat_id,
        f"🏁 **{label} subida en orden ({total_eps} caps) a `{DEST_CHAT_ID}`.**\n\n"
        "👉 En el canal destino pulsa **\"📺 Es una Serie\"** y pega el código de abajo:",
        buttons=[
            [
                Button.inline("🆓 + Free", data=f"sercopy:{ctok}:free".encode()),
                Button.inline("🎬 + Medium", data=f"sercopy:{ctok}:medium".encode()),
                Button.inline("👑 + Premium", data=f"sercopy:{ctok}:premium".encode()),
            ]
        ],
    )
    await control_bot.send_message(chat_id, f"`{paste_base}`")


async def _process_picked_movie_247(chat_id: int, chosen: dict, bundle: dict, tier: str | None = None):
    msg_src = chosen["msg"]
    year_txt = f" ({bundle['year']})" if bundle.get("year") else ""
    title = f"{bundle['title']}{year_txt}" if bundle.get("title") else os.path.splitext(msg_src.file.name or f"video_{msg_src.id}")[0]
    clean_imdb = _extract_clean_imdb(bundle.get("imdb_id"))
    s_det, e_det = _parse_episode_info(msg_src.raw_text or "", msg_src.file.name or "", allow_leading_num=True)
    ep_val = _format_ep_code(s_det, e_det)

    # VÍA RÁPIDA 24/7: MP4/WEBM/M4V directo sin Colab
    if _is_direct_compatible(msg_src):
        try:
            sender, dest_entity, sender_kind = await _get_dest_sender()
            use_auto = bool(tier and clean_imdb)
            tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
            caption = _build_video_caption(title, ep_val, None if use_auto else clean_imdb, internal_tag=tag)

            status = await control_bot.send_message(chat_id, f"⚡ **Copiando directo (sin Colab):** `{title}`...")
            async with net_lock:
                sent_vid = await _safe_tg_call(lambda: sender.send_file(dest_entity, msg_src.media, caption=caption))
            vid_id = sent_vid.id

            if use_auto:
                await status.edit(f"📡 **Publicando en U-Box (`{title}` | `{tier}`)...**")
                res_txt = await _publish_items_internal(
                    DEST_CHAT_ID,
                    clean_imdb,
                    tier,
                    [{"msg_id": vid_id, "s": s_det or 0, "e": e_det or 0}],
                )
                await status.edit(res_txt)
                return

            ep_badge = f" (`{ep_val}`)" if ep_val else ""
            await status.edit(
                f"⚡ **Enviado directo a `{DEST_CHAT_ID}`:** `{title}`{ep_badge}\n"
                "👉 Ve al canal para elegir el plan (o escribe aquí un IMDb para cambiarlo).",
                buttons=[
                    [
                        Button.inline("✏️ Cambiar IMDb", data=f"imdb:add:{vid_id}".encode()),
                        Button.inline("👌 Listo", data=f"imdb:skip:{vid_id}".encode()),
                    ]
                ],
            )
            delivered_records.append({
                "kind": "single",
                "sender": sender_kind,
                "source_chat_id": chat_id,
                "dest_chat_id": DEST_CHAT_ID,
                "dest_card_id": vid_id,
                "prompt_msg_id": status.id,
                "title": title,
                "ep": ep_val,
                "imdb": clean_imdb,
            })
            return
        except Exception as exc:
            await control_bot.send_message(chat_id, f"❌ Error en envío directo: `{exc}`")
            return

    # VÍA COLAB: Requiere FFmpeg (MKV/AVI/MOV/etc.)
    if (msg_src.file.size or 0) > MAX_UPLOAD_BYTES:
        await control_bot.send_message(
            chat_id,
            f"⚠️ `{chosen['label']}` pesa **{_fmt_mb(msg_src.file.size or 0)}** y supera el límite de 2 GB para conversión.",
        )
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=title,
        imdb_id=clean_imdb,
        tier=tier,
        items=[{
            "src_chat_id": int(chosen["channel_id"]),
            "src_msg_id": int(msg_src.id),
            "filename": msg_src.file.name or f"video_{msg_src.id}.mkv",
            "title": title,
            "ep_code": ep_val,
            "s": s_det or 0,
            "e": e_det or 0,
            "is_direct": False,
        }],
    )


async def _process_picked_series_247(chat_id: int, bundle: dict, selected_seasons: list[int], tier: str | None = None):
    imdb_id = _extract_clean_imdb(bundle["imdb_id"])
    title = bundle["title"]
    seasons_map = bundle["seasons"]

    all_eps: list[dict] = []
    for s_num in sorted(selected_seasons):
        eps = sorted(seasons_map.get(s_num, []), key=lambda x: (x["season"], x["episode"]))
        all_eps.extend(eps)

    if not all_eps:
        await control_bot.send_message(chat_id, "⚠️ No quedaron capítulos válidos.")
        return

    if len(selected_seasons) == 1:
        batch_label = f"{title} — Temporada {selected_seasons[0]}"
    else:
        batch_label = f"{title} — Temporadas {', '.join(str(s) for s in sorted(selected_seasons))}"

    need_conv = [ep for ep in all_eps if not _is_direct_compatible(ep["msg"])]

    # VÍA RÁPIDA 24/7: Todos los capítulos ya son MP4/WEBM/M4V -> sube y publica sin Colab
    if not need_conv:
        try:
            sender, dest_entity, _ = await _get_dest_sender()
        except Exception as exc:
            await control_bot.send_message(chat_id, f"❌ {exc}")
            return

        use_auto = bool(tier and imdb_id)
        tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
        status = await control_bot.send_message(
            chat_id,
            f"⚡ **Enviando {batch_label} ({len(all_eps)} caps directos, sin Colab)...**",
        )

        uploaded_refs: list[dict] = []
        for start in range(0, len(all_eps), 10):
            chunk = all_eps[start : start + 10]
            medias = [ep["msg"].media for ep in chunk]
            captions = [
                f"🎬 **{title}** — `{ep['ep_code']}`" + (f"\n{tag}" if tag else "")
                for ep in chunk
            ]
            try:
                async with net_lock:
                    if len(medias) == 1:
                        sent = await _safe_tg_call(lambda: sender.send_file(dest_entity, medias[0], caption=captions[0]))
                        sent_msgs = [sent]
                    else:
                        sent = await _safe_tg_call(lambda: sender.send_file(dest_entity, medias, caption=captions))
                        sent_msgs = sent if isinstance(sent, list) else [sent]
                for sm, ep in zip(sent_msgs, chunk):
                    if hasattr(sm, "id"):
                        uploaded_refs.append({"msg_id": sm.id, "s": ep["season"], "e": ep["episode"]})
            except Exception:
                for ep, cap in zip(chunk, captions):
                    try:
                        async with net_lock:
                            sm = await _safe_tg_call(
                                lambda m=ep["msg"].media, c=cap: sender.send_file(dest_entity, m, caption=c)
                            )
                        if hasattr(sm, "id"):
                            uploaded_refs.append({"msg_id": sm.id, "s": ep["season"], "e": ep["episode"]})
                    except Exception:
                        pass

        if not uploaded_refs:
            await status.edit("❌ No se pudo enviar ningún capítulo al canal destino.")
            return

        if use_auto:
            await status.edit(f"📡 **Publicando {len(uploaded_refs)} episodios de `{batch_label}`...**")
            summary = await _publish_items_internal(
                DEST_CHAT_ID,
                imdb_id,
                tier,
                uploaded_refs,
                progress_cb=lambda txt: status.edit(txt),
            )
            await status.edit(summary)
        else:
            await status.delete()
            await _send_series_copy_prompt(chat_id, batch_label, len(uploaded_refs), imdb_id, all_eps[0]["ep_code"])
        return

    # VÍA COLAB: Hay capítulos MKV/AVI -> encola la serie completa en orden estricto
    job_items = []
    for ep in all_eps:
        m = ep["msg"]
        is_dir = _is_direct_compatible(m)
        if not is_dir and (m.file.size or 0) > MAX_UPLOAD_BYTES:
            await control_bot.send_message(
                chat_id,
                f"⚠️ Omitido `{ep['ep_code']}` porque pesa más de 2 GB y requiere conversión.",
            )
            continue
        job_items.append({
            "src_chat_id": int(ep["channel_id"]),
            "src_msg_id": int(m.id),
            "filename": m.file.name or f"{ep['ep_code']}.mkv",
            "title": f"{title} - {ep['ep_code']}",
            "ep_code": ep["ep_code"],
            "s": int(ep["season"]),
            "e": int(ep["episode"]),
            "is_direct": is_dir,
        })

    if not job_items:
        await control_bot.send_message(chat_id, "❌ No quedaron episodios válidos para encolar.")
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=batch_label,
        imdb_id=imdb_id,
        tier=tier,
        items=job_items,
    )


async def _process_manual_single_247(chat_id: int, entry: dict):
    msg = entry["msg"]
    fname = msg.file.name or f"video_{msg.id}.mp4"
    clean_imdb = _extract_clean_imdb(entry.get("imdb") or entry.get("raw_text"))
    tier = entry.get("tier")
    s_det, e_det = _parse_episode_info(entry.get("raw_text") or "", fname, allow_leading_num=False)
    s_use = entry.get("s_num") or s_det or (1 if e_det else 0)
    e_use = entry.get("e_num") or e_det or 0
    ep_val = entry.get("forced_ep") or _format_ep_code(s_use if s_use else None, e_use if e_use else None)
    title = os.path.splitext(_clean_filename(fname, msg.id))[0]

    # Si ya es MP4/WEBM/M4V -> directo 24/7 sin Colab
    if _is_direct_compatible(msg):
        try:
            dest_ent = await _resolve_chat_for(control_bot, DEST_CHAT_ID)
            use_auto = bool(tier and clean_imdb)
            tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
            caption = _build_video_caption(title, ep_val, None if use_auto else clean_imdb, internal_tag=tag)

            status = await control_bot.send_message(chat_id, f"⚡ **Enviando directo (sin Colab):** `{fname}`...")
            async with net_lock:
                sent_vid = await _safe_tg_call(lambda: control_bot.send_file(dest_ent, msg.media, caption=caption))
            vid_id = sent_vid.id

            if use_auto:
                await status.edit(f"📡 **Publicando `{title}` en U-Box (`{tier}`)...**")
                res_txt = await _publish_items_internal(
                    DEST_CHAT_ID,
                    clean_imdb,
                    tier,
                    [{"msg_id": vid_id, "s": s_use, "e": e_use}],
                )
                await status.edit(res_txt)
                return

            ep_badge = f" (`{ep_val}`)" if ep_val else ""
            await status.edit(
                f"✅ **Enviado a `{DEST_CHAT_ID}`:** `{title}`{ep_badge}\n"
                "👉 Ve al canal para elegir el plan (o escribe aquí el IMDb).",
                buttons=[
                    [
                        Button.inline("✏️ Poner / Cambiar IMDb", data=f"imdb:add:{vid_id}".encode()),
                        Button.inline("👌 Listo", data=f"imdb:skip:{vid_id}".encode()),
                    ]
                ],
            )
            delivered_records.append({
                "kind": "single",
                "sender": "bot",
                "source_chat_id": chat_id,
                "dest_chat_id": DEST_CHAT_ID,
                "dest_card_id": vid_id,
                "prompt_msg_id": status.id,
                "title": title,
                "ep": ep_val,
                "imdb": clean_imdb,
            })
            return
        except Exception as exc:
            await control_bot.send_message(chat_id, f"❌ Error al enviar MP4 manual: `{exc}`")
            return

    # MKV/AVI manual -> stage temporal en DEST_CHAT_ID (ignorado por el bot del canal) + encola para Colab
    if (msg.file.size or 0) > MAX_UPLOAD_BYTES:
        await control_bot.send_message(chat_id, f"⚠️ `{fname}` supera los 2 GB para conversión.")
        return

    hint = uuid.uuid4().hex[:6]
    try:
        staged_id = await _stage_manual_msg_for_colab(msg, hint)
    except Exception as exc:
        await control_bot.send_message(chat_id, f"❌ No pude preparar el archivo para Colab: `{exc}`")
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=title,
        imdb_id=clean_imdb,
        tier=tier,
        items=[{
            "src_chat_id": DEST_CHAT_ID,
            "src_msg_id": staged_id,
            "filename": fname,
            "title": title,
            "ep_code": ep_val,
            "s": s_use,
            "e": e_use,
            "is_direct": False,
        }],
        cleanup_msg_ids=[staged_id],
    )


async def _process_manual_batch_247(
    chat_id: int,
    items: list[dict],
    batch_label: str,
    imdb_code: str | None = None,
    tier: str | None = None,
):
    clean_imdb = _extract_clean_imdb(imdb_code)
    need_conv = any(not _is_direct_compatible(it["msg"]) for it in items)

    if not need_conv:
        dest_ent = await _resolve_chat_for(control_bot, DEST_CHAT_ID)
        use_auto = bool(tier and clean_imdb)
        tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
        status = await control_bot.send_message(
            chat_id,
            f"⚡ **Enviando lote directo ({len(items)} MP4, sin Colab)...**",
        )
        uploaded_refs = []
        for start in range(0, len(items), 10):
            chunk = items[start : start + 10]
            medias = [it["msg"].media for it in chunk]
            captions = [
                f"🎬 **{it['clean_base']}**"
                + (f" — `{it['ep_code']}`" if it.get("ep_code") else "")
                + (f"\n{tag}" if tag else "")
                for it in chunk
            ]
            async with net_lock:
                if len(medias) == 1:
                    sent = await _safe_tg_call(lambda: control_bot.send_file(dest_ent, medias[0], caption=captions[0]))
                    sent_msgs = [sent]
                else:
                    sent = await _safe_tg_call(lambda: control_bot.send_file(dest_ent, medias, caption=captions))
                    sent_msgs = sent if isinstance(sent, list) else [sent]
            for sm, it in zip(sent_msgs, chunk):
                if hasattr(sm, "id"):
                    uploaded_refs.append({"msg_id": sm.id, "s": it.get("s_num") or 1, "e": it.get("e_num") or 1})

        if use_auto and uploaded_refs:
            await status.edit(f"📡 **Publicando lote `{batch_label}`...**")
            summary = await _publish_items_internal(
                DEST_CHAT_ID,
                clean_imdb,
                tier,
                uploaded_refs,
                progress_cb=lambda txt: status.edit(txt),
            )
            await status.edit(summary)
        else:
            await status.delete()
            await _send_series_copy_prompt(chat_id, batch_label, len(uploaded_refs), clean_imdb, items[0].get("ep_code"))
        return

    # Lote con algún MKV/AVI -> stage en DEST_CHAT_ID y cola para Colab
    hint = uuid.uuid4().hex[:6]
    staged_ids = []
    job_items = []
    for idx, it in enumerate(items, start=1):
        msg = it["msg"]
        fname = msg.file.name or f"video_{msg.id}.mkv"
        is_dir = _is_direct_compatible(msg)
        if not is_dir and (msg.file.size or 0) > MAX_UPLOAD_BYTES:
            continue
        sid = await _stage_manual_msg_for_colab(msg, f"{hint}{idx}")
        staged_ids.append(sid)
        job_items.append({
            "src_chat_id": DEST_CHAT_ID,
            "src_msg_id": sid,
            "filename": fname,
            "title": f"{it['clean_base']} - {it['ep_code']}" if it.get("ep_code") else it["clean_base"],
            "ep_code": it.get("ep_code"),
            "s": int(it.get("s_num") or 1),
            "e": int(it.get("e_num") or idx),
            "is_direct": is_dir,
        })

    if not job_items:
        await control_bot.send_message(chat_id, "❌ No quedaron videos válidos en el lote.")
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=batch_label,
        imdb_id=clean_imdb,
        tier=tier,
        items=job_items,
        cleanup_msg_ids=staged_ids,
    )


def _control_menu_buttons(chat_id: int):
    pref = chat_lang_pref.get(chat_id, "ask")
    mark = lambda v: " ✅" if pref == v else ""
    pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return [
        [
            Button.inline(f"🇪🇸 Español{mark('spa')}", data=b"pref:spa"),
            Button.inline(f"🇺🇸 Inglés{mark('eng')}", data=b"pref:eng"),
            Button.inline(f"🎛️ Libre{mark('ask')}", data=b"pref:ask"),
        ],
        [
            Button.inline(f"📢 Canales ({len(SEARCH_CHANNELS)})", data=b"chmgr:act:0"),
            Button.inline("🔄 Re-escanear", data=b"act:rescan"),
        ],
        [
            Button.inline(f"⚙️ Cola MKV/AVI ({pending_conv})", data=b"act:pending"),
            Button.inline("📡 Probar destino", data=b"act:testdest"),
        ],
        [
            Button.inline("📊 Estado", data=b"act:status"),
            Button.inline("🧹 Limpiar cola", data=b"act:clean"),
        ],
        [
            Button.inline("🗑️ Eliminar de Uneflix", data=b"act:delete"),
        ],
    ]


def _control_tier_buttons(prefix: str, token: str):
    return [
        [
            Button.inline("🆓 Publicar Free", data=f"{prefix}:{token}:free".encode()),
            Button.inline("🎬 Publicar Medium", data=f"{prefix}:{token}:medium".encode()),
        ],
        [
            Button.inline("👑 Publicar Premium", data=f"{prefix}:{token}:premium".encode()),
            Button.inline("📥 Solo subir allá", data=f"{prefix}:{token}:ask".encode()),
        ],
        [Button.inline("❌ Cancelar", data=f"{prefix}:{token}:no".encode())],
    ]


def _control_batch_buttons(chat_id: int):
    return [
        [Button.inline("📺 Lote de Serie (Publicar desde aquí)", data=f"bmode:{chat_id}:series".encode())],
        [Button.inline("📦 Lote de Videos (Álbum en canal)", data=f"bmode:{chat_id}:album".encode())],
        [Button.inline("🎬 Películas 1 por 1", data=f"bmode:{chat_id}:singles".encode())],
        [Button.inline("🗑️ Descartar ráfaga", data=f"bmode:{chat_id}:clear".encode())],
    ]


def _control_help_text(chat_id: int) -> str:
    pref = chat_lang_pref.get(chat_id, "ask")
    colab_lbl = "🟢 Conectado" if _worker_is_online() else "⚪ Apagado (solo se abre para MKV/AVI)"
    pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return (
        "🎬 **Centro de Control U-Box (24/7 en Northflank)**\n\n"
        "Envíame un enlace/código **IMDb (`tt...`)**, `/buscar nombre` o un video/lote.\n"
        "• `.mp4`, `.webm` y `.m4v` se publican **al instante 24/7 sin Colab**.\n"
        "• `.mkv`, `.avi` y `.mov` quedan en la **Cola de Conversión** para cuando enciendas Colab.\n\n"
        f"• Colab Worker: **{colab_lbl}** | Pendientes: `{pending_conv}`\n"
        f"• Idioma: `{pref}` | Canales activos: `{len(SEARCH_CHANNELS)}`\n\n"
        "**Comandos:** `/help` | `/buscar` | `/eliminar` | `/canales` | `/escanear` | `/pendientes` | `/idioma` | `/status` | `/testcanal` | `/limpiar`"
    )


def _find_imdb_record(chat_id: int, reply_id: int | None) -> dict | None:
    if not delivered_records:
        return None
    if reply_id:
        for rec in reversed(delivered_records):
            if reply_id in (rec["prompt_msg_id"], rec["dest_card_id"]):
                return rec
    for rec in reversed(delivered_records):
        if rec["source_chat_id"] == chat_id and not rec["imdb"]:
            return rec
    return None


async def _run_imdb_search_flow(
    event,
    imdb_id: str | None,
    manual_title: str | None = None,
    force_movie_mode: bool = False,
    manual_year: int | None = None,
    manual_is_series: bool | None = None,
):
    _trim_control_caches()
    lang_pref = chat_lang_pref.get(event.chat_id, "ask")
    clean_imdb = _extract_clean_imdb(imdb_id)
    preview_title = _extract_title_from_tg_preview(getattr(event, "message", None))

    if manual_title:
        titles = [manual_title]
        year = manual_year
        is_series = bool(manual_is_series)
        imdb_note = f" (`{clean_imdb}`)" if clean_imdb else ""
        status = await event.reply(f"🔎 Buscando **{manual_title}**{imdb_note} en {len(SEARCH_CHANNELS)} canales...")
    elif clean_imdb:
        status = await event.reply(f"🔎 Consultando `{clean_imdb}` en IMDb (ES + EN)...")
        titles, year, is_series = await _resolve_imdb_info(clean_imdb, preview_title=preview_title)
        if not titles:
            mtok = uuid.uuid4().hex[:8]
            pending_manual_prompts[mtok] = {
                "imdb_id": clean_imdb,
                "year": None,
                "is_series": False,
                "force_movie_mode": force_movie_mode,
            }
            await status.edit(
                f"❌ No pude obtener el título para `{clean_imdb}`.",
                buttons=[[Button.inline("🔎 Buscar manualmente por nombre", data=f"ubox_manual:{mtok}".encode())]],
            )
            return
    else:
        return

    primary_title = titles[0]
    titles_display = " / ".join(titles)
    year_txt = f" ({year})" if year else ""
    lang_note = f" | Idioma: `{lang_pref}`" if lang_pref != "ask" else ""

    if is_series and not force_movie_mode:
        await status.edit(
            f"📺 Serie detectada: **{titles_display}{year_txt}**{lang_note}\n"
            f"🔎 Buscando temporadas en {len(SEARCH_CHANNELS)} canales..."
        )
        try:
            seasons = await _search_series_in_channels(titles, year, lang_pref=lang_pref)
        except Exception as e:
            await status.edit(f"❌ Error al buscar serie: `{e}`")
            return

        if seasons:
            token = uuid.uuid4().hex[:8]
            pending_series_search[token] = {
                "imdb_id": clean_imdb,
                "title": primary_title,
                "year": year,
                "chat_id": event.chat_id,
                "seasons": seasons,
            }

            lines = [f"📺 **Serie encontrada: {primary_title}{year_txt}** (`{clean_imdb}`){lang_note}\n"]
            season_btns = []
            row = []
            total_eps = 0
            for s_num, eps in sorted(seasons.items()):
                total_eps += len(eps)
                first_ep, last_ep = eps[0]["ep_code"], eps[-1]["ep_code"]
                langs = sorted({it["lang_badge"] for it in eps})
                ep_nums = {it["episode"] for it in eps}
                missing = [n for n in range(1, max(ep_nums) + 1) if n not in ep_nums]
                miss_txt = f" | ⚠️ Faltan: {', '.join(f'E{n:02d}' for n in missing[:4])}" if missing else ""
                lines.append(
                    f"• **Temporada {s_num}:** `{len(eps)}` caps (`{first_ep}`–`{last_ep}`) | {' '.join(langs[:2])}{miss_txt}"
                )
                row.append(Button.inline(f"📺 T{s_num} ({len(eps)} caps)", data=f"ubox_ser:{token}:{s_num}".encode()))
                if len(row) == 2:
                    season_btns.append(row)
                    row = []
            if row:
                season_btns.append(row)

            if len(seasons) > 1:
                season_btns.append([
                    Button.inline(f"📦 Subir TODAS ({total_eps} caps)", data=f"ubox_ser:{token}:all".encode())
                ])
            season_btns.append([
                Button.inline("🎬 Ver como Top 5", data=f"ubox_ser:{token}:top5".encode()),
                Button.inline("🔎 Buscar otro nombre", data=f"ubox_ser:{token}:manual".encode()),
            ])
            season_btns.append([
                Button.inline("❌ Cancelar", data=f"ubox_ser:{token}:cancel".encode()),
            ])

            lines.append("\n👇 **Elige qué temporada quieres publicar:**")
            await status.edit("\n".join(lines), buttons=season_btns)
            return

    if clean_imdb:
        await status.edit(f"🔎 Buscando **{titles_display}{year_txt}**{lang_note} en {len(SEARCH_CHANNELS)} canales...")

    try:
        top5 = await _search_top5_in_channels(titles, year, lang_pref=lang_pref)
    except Exception as e:
        await status.edit(f"❌ Error al buscar: `{e}`")
        return

    if not top5:
        mtok = uuid.uuid4().hex[:8]
        pending_manual_prompts[mtok] = {
            "imdb_id": clean_imdb,
            "year": year,
            "is_series": is_series,
            "force_movie_mode": force_movie_mode,
        }
        await status.edit(
            f"😕 No encontré videos para **{titles_display}{year_txt}** en los {len(SEARCH_CHANNELS)} canales activos.\n"
            "*(Si te acabas de unir a un canal nuevo, usa `/escanear` o prueba con otro nombre)*",
            buttons=[[Button.inline("🔎 Buscar otro nombre", data=f"ubox_manual:{mtok}".encode())]],
        )
        return

    token = uuid.uuid4().hex[:8]
    pending_search_results[token] = {
        "imdb_id": clean_imdb,
        "title": primary_title,
        "year": year,
        "chat_id": event.chat_id,
        "items": top5,
    }

    imdb_badge = f" (`{clean_imdb}`)" if clean_imdb else ""
    lines = [f"🎬 **Top {len(top5)} para {primary_title}{year_txt}**{imdb_badge}{lang_note}\n"]
    num_buttons = []
    for idx, it in enumerate(top5, start=1):
        compat_tag = "⚡Directo 24/7" if _is_direct_compatible(it["msg"]) else "⚙️Colab (MKV/AVI)"
        warn_2gb = " ⚠️>2GB" if (not _is_direct_compatible(it["msg"]) and it["size_bytes"] > MAX_UPLOAD_BYTES) else ""
        lines.append(
            f"**{idx}.** `{it['label']}`\n"
            f"   ⭐ **{it['total']}/100** | {it['lang_badge']} | 🎞 `{it['qual_tag']}` | 📦 `{it['gb']:.2f} GB` | {compat_tag}{warn_2gb} | 📢 {it['channel_name']}"
        )
        num_buttons.append(Button.inline(str(idx), data=f"ubox_pick:{token}:{idx - 1}".encode()))

    lines.append("\n👇 **Elige el número para publicar:**")
    await status.edit(
        "\n".join(lines),
        buttons=[
            num_buttons,
            [
                Button.inline("🔎 Buscar otro nombre", data=f"ubox_pick:{token}:manual".encode()),
                Button.inline("❌ Cancelar", data=f"ubox_pick:{token}:cancel".encode()),
            ],
        ],
    )


async def _flush_control_burst(chat_id: int):
    try:
        await asyncio.sleep(CONTROL_BURST_DEBOUNCE)
    except asyncio.CancelledError:
        return
    finally:
        control_burst_timers.pop(chat_id, None)

    items = control_incoming_burst.pop(chat_id, [])
    if not items:
        return

    if len(items) == 1:
        it = items[0]
        msg = it["msg"]
        fname = msg.file.name or f"video_{msg.id}.mkv"
        fsize = _fmt_mb(msg.file.size or 0)
        mode_txt = (
            "⚡ **Envío directo 24/7** (sin Colab)"
            if _is_direct_compatible(msg)
            else "⚙️ **Cola de conversión Colab** (MKV/AVI -> MP4)"
        )
        clean_imdb = _extract_clean_imdb(it["raw_text"])
        token = uuid.uuid4().hex[:8]
        pending_confirmations[token] = {"kind": "single_upload", "chat_id": chat_id, "entry": it}

        if clean_imdb:
            btns = _control_tier_buttons("conf", token)
            extra = f"\n• IMDb detectado: `{clean_imdb}`"
        else:
            btns = [
                [Button.inline("🔗 Poner IMDb y publicar desde aquí", data=f"conf:{token}:setimdb".encode())],
                [Button.inline("📥 Solo subir al canal (elegir allá)", data=f"conf:{token}:ask".encode())],
                [Button.inline("❌ Cancelar", data=f"conf:{token}:no".encode())],
            ]
            extra = ""

        await control_bot.send_message(
            chat_id,
            f"🎬 **¿Confirmas procesar este archivo?**\n"
            f"• Archivo: `{fname}` (`{fsize}`){extra}\n"
            f"• Acción: {mode_txt}",
            reply_to=msg.id,
            buttons=btns,
        )
        return

    lines = []
    for i, it in enumerate(items[:12], start=1):
        fname = it["msg"].file.name or f"video_{it['msg'].id}.mkv"
        s, e = _parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
        ep_txt = f" -> `{_format_ep_code(s, e)}`" if e else ""
        lines.append(f"{i}. `{fname[:36]}`{ep_txt}")
    if len(items) > 12:
        lines.append(f"... y {len(items) - 12} videos más.")

    control_pending_burst_items[chat_id] = items
    await control_bot.send_message(
        chat_id,
        f"📦 **Recibí un lote de {len(items)} videos:**\n"
        + "\n".join(lines)
        + "\n\n¿Cómo quieres procesarlos y publicarlos?",
        buttons=_control_batch_buttons(chat_id),
    )


def _render_pending_jobs_text() -> tuple[str, list]:
    active = [
        conversion_jobs[jid] for jid in conversion_order
        if jid in conversion_jobs and conversion_jobs[jid]["status"] in ("queued", "processing")
    ]
    colab_lbl = "🟢 Conectado" if _worker_is_online() else "⚪ Apagado"
    if not active:
        return f"📭 **No hay archivos MKV/AVI pendientes de conversión.**\n• Colab Worker: **{colab_lbl}**", []

    lines = [f"⚙️ **Cola de conversión MKV/AVI ({len(active)})** — Colab: **{colab_lbl}**\n"]
    btns = []
    for idx, j in enumerate(active[:10], start=1):
        icon = "🔄" if j["status"] == "processing" else "⏳"
        lines.append(f"{idx}. {icon} **{j['label']}** (`#{j['job_id']}` | `{len(j['items'])}` archivos | plan `{j['tier'] or 'manual'}`)")
        btns.append([Button.inline(f"🛑 Cancelar #{j['job_id']} ({j['label'][:20]})", data=f"wjob:cancel:{j['job_id']}".encode())])
    return "\n".join(lines), btns


def _register_control_handlers(bot_cli: TelegramClient):
    @bot_cli.on(events.NewMessage(pattern=r"^/(start|help)$"))
    async def c_help(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        await event.reply(_control_help_text(event.chat_id), buttons=_control_menu_buttons(event.chat_id))

    @bot_cli.on(events.NewMessage(pattern=r"^/canales$"))
    async def c_channels(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        txt, btns = _render_channels_manager(page=0, view="active")
        await event.reply(txt, buttons=btns)

    @bot_cli.on(events.NewMessage(pattern=r"^/eliminar(?:\s+(.+))?$"))
    async def c_eliminar(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        clean_imdb = _extract_clean_imdb(arg)
        if not clean_imdb:
            control_chat_state[event.chat_id] = "awaiting_delete_imdb"
            await event.reply("🗑️ **Eliminar de Uneflix**\nEnvíame el enlace o código IMDb (`tt...`) de la película o serie a eliminar.")
            return
        await event.reply(
            f"⚠️ **¿Eliminar `{clean_imdb}` de Uneflix?**\n*(Si es una serie, borrará también sus temporadas y episodios)*",
            buttons=[[
                Button.inline("🗑️ Sí, eliminar", data=f"ubox_del:{clean_imdb}:yes".encode()),
                Button.inline("❌ Cancelar", data=f"ubox_del:{clean_imdb}:no".encode()),
            ]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/escanear$"))
    async def c_rescan(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        m = await event.reply("🔄 Re-escaneando canales de tu cuenta...")
        try:
            agregados = await _sync_search_channels()
            if agregados:
                lista = "\n".join(f"• **{cname}** (`{cid}`)" for cid, cname in agregados[:15])
                await m.edit(
                    f"✅ **Se añadieron {len(agregados)} canales nuevos** (activos: `{len(SEARCH_CHANNELS)}`):\n{lista}",
                    buttons=[[Button.inline("📢 Gestionar canales", data=b"chmgr:act:0")]],
                )
            else:
                await m.edit(
                    f"ℹ️ No hay canales nuevos. Total activos: `{len(SEARCH_CHANNELS)}`.",
                    buttons=[[Button.inline("📢 Ver canales", data=b"chmgr:act:0")]],
                )
        except Exception as exc:
            await m.edit(f"❌ Error al re-escanear: `{exc}`")

    @bot_cli.on(events.NewMessage(pattern=r"^/buscar(?:\s+(.+))?$"))
    async def c_buscar(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply("Usa `/buscar https://www.imdb.com/title/tt...` o `/buscar Nombre`.")
            return
        clean_imdb = _extract_clean_imdb(arg)
        if clean_imdb:
            await _run_imdb_search_flow(event, imdb_id=clean_imdb)
        else:
            await _run_imdb_search_flow(event, imdb_id=None, manual_title=arg)

    @bot_cli.on(events.NewMessage(pattern=r"^/(pendientes|cola)$"))
    async def c_pending(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        txt, btns = _render_pending_jobs_text()
        await event.reply(txt, buttons=btns or None)

    @bot_cli.on(events.NewMessage(pattern=r"^/id$"))
    async def c_id(event):
        if event.out:
            return
        info = f"🆔 **ID de este chat:** `{event.chat_id}`"
        if event.is_reply:
            rep = await event.get_reply_message()
            if rep and rep.fwd_from and getattr(rep.fwd_from, "from_id", None):
                fid = utils.get_peer_id(rep.fwd_from.from_id)
                info += f"\n↪️ **ID del origen reenviado:** `{fid}`"
        await event.reply(info)

    @bot_cli.on(events.NewMessage(pattern=r"^/testcanal$"))
    async def c_test_dest(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        try:
            sender, ent, kind = await _get_dest_sender()
            m = await sender.send_message(ent, "✅ Conexión verificada desde U-Box 24/7. #w_auto_test")
            await asyncio.sleep(1.5)
            try:
                await sender.delete_messages(ent, [m.id])
            except Exception:
                pass
            await event.reply(f"✅ **Canal `{DEST_CHAT_ID}` conectado** (vía `{kind}`).")
        except Exception as exc:
            await event.reply(f"❌ {exc}")

    @bot_cli.on(events.NewMessage(pattern=r"^/status$"))
    async def c_status(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        pref = chat_lang_pref.get(event.chat_id, "ask")
        u_ok = "✅ Conectado" if (user_client and user_client.is_connected()) else "❌ Sin USER_SESSION_STRING"
        colab_lbl = "🟢 Conectado" if _worker_is_online() else "⚪ Apagado"
        pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
        active_stream = sum(1 for c, _ in stream_pool if c.is_connected())
        await event.reply(
            "📡 **Estado del Centro de Control 24/7**\n"
            f"• Destino: `{DEST_CHAT_ID}`\n"
            f"• Buscador (`user_client`): `{u_ok}`\n"
            f"• Canales activos: `{len(SEARCH_CHANNELS)}` | Ignorados: `{len(IGNORED_CHANNELS)}`\n"
            f"• Colab Worker (MKV/AVI): **{colab_lbl}** | Pendientes: `{pending_conv}`\n"
            f"• Stream Pool: `{active_stream}/{len(stream_pool)}` bots | Idioma: `{pref}`"
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/idioma(?:\s+(\w+))?$"))
    async def c_lang(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").lower()
        if arg in ("spa", "es", "lat", "espanol"):
            chat_lang_pref[event.chat_id] = "spa"
            await event.reply("✅ Idioma fijado en **Español/Latino (`spa`)**.")
        elif arg in ("eng", "en", "ingles"):
            chat_lang_pref[event.chat_id] = "eng"
            await event.reply("✅ Idioma fijado en **Inglés (`eng`)**.")
        elif arg in ("ask", "preguntar"):
            chat_lang_pref[event.chat_id] = "ask"
            await event.reply("✅ Modo **Libre / Preguntar** activado.")
        else:
            await event.reply("Usa `/idioma spa`, `/idioma eng` o `/idioma ask`.")

    @bot_cli.on(events.NewMessage(pattern=r"^/limpiar$"))
    async def c_clean(event):
        if event.out or not _is_control_allowed(event.chat_id):
            return
        control_incoming_burst.pop(event.chat_id, None)
        control_pending_burst_items.pop(event.chat_id, None)
        control_pending_single_upload.pop(event.chat_id, None)
        control_pending_series_plan.pop(event.chat_id, None)
        control_chat_state.pop(event.chat_id, None)
        pending_search_results.clear()
        pending_series_search.clear()
        pending_confirmations.clear()
        pending_copy_helpers.clear()
        canceled = 0
        async with worker_lock:
            for j in conversion_jobs.values():
                if j["status"] in ("queued", "processing"):
                    j["cancelled"] = True
                    if j["status"] == "queued":
                        j["status"] = "cancelled"
                    canceled += 1
        await event.reply(f"🧹 Estados limpiados y `{canceled}` trabajos de conversión cancelados.")

    @bot_cli.on(events.CallbackQuery)
    async def c_callbacks(event):
        if not _is_control_allowed(event.chat_id):
            await event.answer("Chat no autorizado.", alert=True)
            return

        parts = event.data.decode("utf-8", errors="ignore").split(":")
        head = parts[0]

        if head == "wjob" and len(parts) == 3 and parts[1] == "cancel":
            jid = parts[2]
            async with worker_lock:
                j = conversion_jobs.get(jid)
                if not j or j["status"] in ("done", "failed", "cancelled"):
                    await event.answer("Ese trabajo ya terminó.", alert=True)
                    return
                j["cancelled"] = True
                if j["status"] == "queued":
                    j["status"] = "cancelled"
                    j["updated_at"] = time.monotonic()
            await event.edit(f"🛑 **Trabajo `#{jid}` cancelado.**")
            await event.answer("Cancelado")
            return

        if head == "chmgr":
            sub = parts[1] if len(parts) > 1 else "act"
            if sub == "home":
                await event.edit(_control_help_text(event.chat_id), buttons=_control_menu_buttons(event.chat_id))
                await event.answer()
                return
            if sub == "act" and len(parts) == 3:
                txt, btns = _render_channels_manager(page=int(parts[2]), view="active")
                await event.edit(txt, buttons=btns)
                await event.answer()
                return
            if sub == "ign" and len(parts) == 3:
                txt, btns = _render_channels_manager(page=int(parts[2]), view="ignored")
                await event.edit(txt, buttons=btns)
                await event.answer()
                return
            if sub == "del" and len(parts) == 4:
                cid, page = int(parts[2]), int(parts[3])
                if cid in SEARCH_CHANNELS:
                    SEARCH_CHANNELS.remove(cid)
                IGNORED_CHANNELS.add(cid)
                _save_channels_cfg()
                txt, btns = _render_channels_manager(page=page, view="active")
                await event.edit(txt, buttons=btns)
                await event.answer(f"Quitado: {channel_names.get(cid, str(cid))[:25]}")
                return
            if sub == "add" and len(parts) == 4:
                cid, page = int(parts[2]), int(parts[3])
                IGNORED_CHANNELS.discard(cid)
                if cid not in SEARCH_CHANNELS and cid != DEST_CHAT_ID:
                    SEARCH_CHANNELS.append(cid)
                _save_channels_cfg()
                txt, btns = _render_channels_manager(page=page, view="ignored")
                await event.edit(txt, buttons=btns)
                await event.answer(f"Restaurado: {channel_names.get(cid, str(cid))[:25]}")
                return
            if sub == "rescan":
                await event.answer("🔄 Re-escaneando...")
                try:
                    agregados = await _sync_search_channels()
                    txt, btns = _render_channels_manager(page=0, view="active")
                    extra = f"\n\n✅ **+{len(agregados)} canales nuevos.**" if agregados else "\n\nℹ️ *Sin canales nuevos.*"
                    await event.edit(txt + extra, buttons=btns)
                except Exception as exc:
                    await event.answer(f"Error: {exc}", alert=True)
                return

        if head == "sercopy" and len(parts) == 3:
            _, token, tier = parts
            base_str = pending_copy_helpers.get(token)
            if not base_str:
                await event.answer("Este atajo ya expiró.", alert=True)
                return
            await event.answer(f"Texto con {tier} enviado abajo")
            await bot_cli.send_message(event.chat_id, f"`{base_str} {tier}`")
            return

        if head == "conf" and len(parts) == 3:
            _, token, ans = parts
            item = pending_confirmations.pop(token, None)
            if not item:
                await event.answer("Esta confirmación ya expiró.", alert=True)
                return
            if ans == "no":
                await event.edit("❌ Operación cancelada.")
                await event.answer("Cancelado")
                return
            if ans == "setimdb" and item["kind"] == "single_upload":
                control_pending_single_upload[item["chat_id"]] = item["entry"]
                control_chat_state[item["chat_id"]] = "awaiting_single_imdb"
                await event.edit(
                    "🔎 **Envíame ahora el enlace o código IMDb de este video**\n"
                    "• Película: `tt5727208`\n"
                    "• Episodio: `tt0903747 S01E01`"
                )
                await event.answer("Esperando IMDb")
                return

            tier_choice = ans if ans in ("free", "medium", "premium") else None
            await event.answer("Iniciando...")

            if item["kind"] == "single_upload":
                entry = dict(item["entry"])
                entry["tier"] = tier_choice
                await event.edit(f"✅ Confirmado{f' (plan `{tier_choice}`)' if tier_choice else ''}. Procesando...")
                asyncio.create_task(_process_manual_single_247(item["chat_id"], entry))
            elif item["kind"] == "picked_movie":
                ch = item["chosen"]
                await event.edit(
                    f"✅ Confirmado: `{ch['label']}` ({ch['gb']:.2f} GB)"
                    + (f" | Plan: `{tier_choice}`" if tier_choice else "")
                )
                asyncio.create_task(_process_picked_movie_247(item["chat_id"], ch, item["bundle"], tier=tier_choice))
            elif item["kind"] == "picked_series":
                await event.edit(
                    f"✅ **Iniciando {item['label']}**"
                    + (f" (plan `{tier_choice}`)" if tier_choice else "")
                    + "..."
                )
                asyncio.create_task(
                    _process_picked_series_247(item["chat_id"], item["bundle"], item["seasons"], tier=tier_choice)
                )
            return

        if head == "ubox_ser" and len(parts) == 3:
            _, token, choice = parts
            bundle = pending_series_search.pop(token, None)
            if not bundle:
                await event.answer("Esta búsqueda ya expiró.", alert=True)
                return
            if choice == "cancel":
                await event.edit(f"❌ Búsqueda cancelada para **{bundle['title']}**.")
                await event.answer("Cancelada")
                return
            if choice == "top5":
                await event.answer("Cambiando a Top 5...")
                await _run_imdb_search_flow(event, imdb_id=bundle["imdb_id"], force_movie_mode=True)
                return
            if choice == "manual":
                control_pending_manual_search[event.chat_id] = {
                    "imdb_id": bundle.get("imdb_id"),
                    "year": bundle.get("year"),
                    "is_series": True,
                    "force_movie_mode": False,
                }
                control_chat_state[event.chat_id] = "awaiting_manual_query"
                imdb_txt = f"\nMantendré el IMDb `{bundle['imdb_id']}` para publicarlo." if bundle.get("imdb_id") else ""
                await event.edit(
                    "🔎 **Búsqueda manual en canales**\n"
                    f"Escribe el nombre exacto o palabras clave (ej. `{bundle.get('title', 'Nombre')} {bundle.get('year') or ''}`)."
                    f"{imdb_txt}"
                )
                await event.answer("Escribe el nombre")
                return

            if choice == "all":
                sel = sorted(bundle["seasons"].keys())
                lbl = f"{bundle['title']} — Todas ({len(sel)} temps)"
            else:
                sel = [int(choice)]
                lbl = f"{bundle['title']} — Temporada {choice}"

            eps_sel = [ep for s in sel for ep in bundle["seasons"].get(s, [])]
            direct_cnt = sum(1 for ep in eps_sel if _is_direct_compatible(ep["msg"]))
            conv_cnt = len(eps_sel) - direct_cnt
            total_bytes = sum(ep["size_bytes"] for ep in eps_sel)
            note_colab = (
                "⚡ **100% directo 24/7 (sin Colab)**"
                if conv_cnt == 0
                else f"⚙️ **{conv_cnt} caps requieren Colab** (se encola en orden)"
            )

            ctok = uuid.uuid4().hex[:8]
            pending_confirmations[ctok] = {
                "kind": "picked_series",
                "chat_id": event.chat_id,
                "bundle": bundle,
                "seasons": sel,
                "label": lbl,
            }
            await event.answer("Elige el plan")
            await event.edit(
                f"📺 **¿Confirmas publicar {lbl}?**\n"
                f"• Capítulos: **{len(eps_sel)}** (`{eps_sel[0]['ep_code']}` – `{eps_sel[-1]['ep_code']}`)\n"
                f"• Formato: **{direct_cnt}** ⚡directos | **{conv_cnt}** ⚙️MKV/AVI\n"
                f"• Peso aprox.: `{_fmt_gb(total_bytes)}` | {note_colab}\n\n"
                "👇 **Elige el plan para publicarla en U-Box:**",
                buttons=_control_tier_buttons("conf", ctok),
            )
            return

        if head == "ubox_manual" and len(parts) == 2:
            mtok = parts[1]
            ctx = pending_manual_prompts.pop(mtok, None)
            if not ctx:
                await event.answer("Esta búsqueda ya expiró.", alert=True)
                return
            control_pending_manual_search[event.chat_id] = ctx
            control_chat_state[event.chat_id] = "awaiting_manual_query"
            imdb_txt = f"\nMantendré el IMDb `{ctx['imdb_id']}` para publicarlo." if ctx.get("imdb_id") else ""
            await event.edit(
                "🔎 **Búsqueda manual en canales**\n"
                "Escribe el nombre exacto o palabras clave (ej. `It 2017` o `Eso`)."
                f"{imdb_txt}"
            )
            await event.answer("Escribe el nombre")
            return

        if head == "ubox_pick" and len(parts) == 3:
            _, token, choice = parts
            bundle = pending_search_results.pop(token, None)
            if not bundle:
                await event.answer("Esta lista ya expiró.", alert=True)
                return
            if choice == "cancel":
                await event.edit(f"❌ Búsqueda cancelada para **{bundle['title']}**.")
                await event.answer("Cancelada")
                return
            if choice == "manual":
                control_pending_manual_search[event.chat_id] = {
                    "imdb_id": bundle.get("imdb_id"),
                    "year": bundle.get("year"),
                    "is_series": False,
                    "force_movie_mode": False,
                }
                control_chat_state[event.chat_id] = "awaiting_manual_query"
                imdb_txt = f"\nMantendré el IMDb `{bundle['imdb_id']}` para publicarlo." if bundle.get("imdb_id") else ""
                await event.edit(
                    "🔎 **Búsqueda manual en canales**\n"
                    f"Escribe el nombre exacto o palabras clave (ej. `It 2017` o `Eso`)."
                    f"{imdb_txt}"
                )
                await event.answer("Escribe el nombre")
                return

            idx = int(choice)
            chosen = bundle["items"][idx]
            mode_txt = (
                "⚡ **Envío directo 24/7** (sin Colab)"
                if _is_direct_compatible(chosen["msg"])
                else "⚙️ **Cola de conversión Colab** (MKV/AVI -> MP4)"
            )
            ctok = uuid.uuid4().hex[:8]
            pending_confirmations[ctok] = {
                "kind": "picked_movie",
                "chat_id": event.chat_id,
                "chosen": chosen,
                "bundle": bundle,
            }
            has_imdb = bool(_extract_clean_imdb(bundle.get("imdb_id")))
            btns = (
                _control_tier_buttons("conf", ctok)
                if has_imdb
                else [[Button.inline("✅ Sí, subir", data=f"conf:{ctok}:ask".encode()), Button.inline("❌ Cancelar", data=f"conf:{ctok}:no".encode())]]
            )
            await event.answer(f"Opción #{idx + 1}")
            await event.edit(
                f"🎬 **¿Confirmas publicar esta opción?**\n"
                f"• Archivo: `{chosen['label']}`\n"
                f"• Canal: **{chosen['channel_name']}** | {chosen['lang_badge']} | 📦 `{chosen['gb']:.2f} GB`\n"
                f"• Acción: {mode_txt}",
                buttons=btns,
            )
            return

        if head == "pref" and len(parts) == 2:
            chat_lang_pref[event.chat_id] = parts[1]
            await event.edit(_control_help_text(event.chat_id), buttons=_control_menu_buttons(event.chat_id))
            await event.answer(f"Idioma: {parts[1]}")
            return

        if head == "act" and len(parts) == 2:
            sub = parts[1]
            if sub == "status":
                pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
                await event.answer(
                    f"Canales: {len(SEARCH_CHANNELS)} | Colab: {'ON' if _worker_is_online() else 'OFF'} | Pendientes: {pending_conv}",
                    alert=True,
                )
            elif sub == "pending":
                txt, btns = _render_pending_jobs_text()
                await bot_cli.send_message(event.chat_id, txt, buttons=btns or None)
                await event.answer()
            elif sub == "testdest":
                try:
                    _, _, kind = await _get_dest_sender()
                    await event.answer(f"Canal {DEST_CHAT_ID} OK (vía {kind})", alert=True)
                except Exception:
                    await event.answer("No resuelto aún. Envía /testcanal.", alert=True)
            elif sub == "rescan":
                await event.answer("🔄 Re-escaneando...")
                try:
                    agregados = await _sync_search_channels()
                    await bot_cli.send_message(
                        event.chat_id,
                        f"✅ Canales activos: `{len(SEARCH_CHANNELS)}` (`+{len(agregados)}` nuevos).",
                        buttons=[[Button.inline("📢 Gestionar canales", data=b"chmgr:act:0")]],
                    )
                except Exception as exc:
                    await bot_cli.send_message(event.chat_id, f"❌ Error: `{exc}`")
            elif sub == "clean":
                async with worker_lock:
                    for j in conversion_jobs.values():
                        if j["status"] in ("queued", "processing"):
                            j["cancelled"] = True
                            if j["status"] == "queued":
                                j["status"] = "cancelled"
                await event.answer("🧹 Cola de conversión limpiada", alert=True)
            elif sub == "delete":
                control_chat_state[event.chat_id] = "awaiting_delete_imdb"
                await bot_cli.send_message(
                    event.chat_id,
                    "🗑️ **Eliminar de Uneflix**\nEnvíame el enlace o código IMDb (`tt...`) de la película o serie que quieres eliminar.",
                )
                await event.answer()
            return

        if head == "ubox_del" and len(parts) == 3:
            _, imdb_id, ans = parts
            if ans != "yes":
                await event.edit("❌ Eliminación cancelada.")
                await event.answer("Cancelado")
                return
            await event.answer("Eliminando...")
            await event.edit(f"⏳ Eliminando `{imdb_id}` de Uneflix...")
            status_code, result = await asyncio.to_thread(_post_delete_sync, {"imdb_id": imdb_id})
            if result.get("ok"):
                kind_lbl = "Serie" if result.get("type") == "series" else "Película"
                bk_line = ""
                if BACKUP_CHAT_ID:
                    del_cnt, bk_err = await _delete_from_backup(imdb_id)
                    if bk_err:
                        bk_line = f"\n💾 Respaldo: ⚠️ {del_cnt} borrado(s), error: `{bk_err}`"
                    else:
                        bk_line = f"\n💾 Respaldo: `{del_cnt}` mensaje(s) borrado(s) (vault intacto)"
                await event.edit(
                    f"🗑️ **{kind_lbl} eliminada de Uneflix:** `{result.get('title')}` (`{imdb_id}`){bk_line}"
                )
            else:
                await event.edit(f"❌ **Error ({status_code}):** {result.get('error', 'No se pudo eliminar')}")
            return

        if head == "bmode" and len(parts) == 3:
            cid, mode = int(parts[1]), parts[2]
            items = control_pending_burst_items.get(cid, [])
            if mode == "clear":
                control_pending_burst_items.pop(cid, None)
                control_pending_series_plan.pop(cid, None)
                control_chat_state.pop(cid, None)
                await event.edit("🗑️ Ráfaga descartada.")
                await event.answer("Descartada")
                return
            if not items:
                await event.answer("Ya no hay videos en esa ráfaga.", alert=True)
                return

            if mode == "series":
                control_chat_state[cid] = "awaiting_series_imdb"
                await event.edit(
                    f"📺 **Lote de Serie ({len(items)} videos).**\n"
                    "Envíame ahora el **código o enlace IMDb de la serie** (ej. `tt0903747` o `tt0903747 S02E01`)."
                )
                await event.answer("Esperando IMDb")
                return

            if mode == "album":
                control_pending_burst_items.pop(cid, None)
                control_chat_state.pop(cid, None)
                prepared = []
                for idx, it in enumerate(items, start=1):
                    fname = it["msg"].file.name or f"video_{it['msg'].id}.mkv"
                    s_det, e_det = _parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
                    prepared.append({
                        "msg": it["msg"],
                        "raw_text": it["raw_text"],
                        "clean_base": os.path.splitext(_clean_filename(fname, it["msg"].id))[0],
                        "ep_code": _format_ep_code(s_det, e_det),
                        "s_num": s_det or 1,
                        "e_num": e_det or idx,
                    })
                await event.edit(f"📦 **Lote de {len(prepared)} videos en marcha...**")
                await event.answer("Iniciando")
                asyncio.create_task(_process_manual_batch_247(cid, prepared, "Videos", imdb_code=None))
                return

            if mode == "singles":
                control_pending_burst_items.pop(cid, None)
                control_chat_state.pop(cid, None)
                await event.edit(f"🎬 **Procesando {len(items)} videos 1 por 1...**")
                await event.answer("Encolados")
                for it in items:
                    asyncio.create_task(_process_manual_single_247(cid, it))
                return

        if head == "sbatch" and len(parts) == 3:
            cid, act = int(parts[1]), parts[2]
            plan = control_pending_series_plan.pop(cid, None)
            control_pending_burst_items.pop(cid, None)
            control_chat_state.pop(cid, None)
            if act == "no" or not plan:
                await event.edit("❌ Lote de serie cancelado.")
                await event.answer("Cancelado")
                return
            tier_choice = act if act in ("free", "medium", "premium") else None
            await event.edit(
                f"✅ **Iniciando serie `{plan['imdb']}` ({len(plan['items'])} eps)**"
                + (f" — Plan: `{tier_choice}`" if tier_choice else "")
                + "..."
            )
            await event.answer("Iniciando")
            asyncio.create_task(
                _process_manual_batch_247(cid, plan["items"], f"Serie {plan['imdb']}", imdb_code=plan["imdb"], tier=tier_choice)
            )
            return

        if head == "imdb" and len(parts) == 3:
            sub, card_id = parts[1], int(parts[2])
            rec = next((x for x in delivered_records if x["dest_card_id"] == card_id), None)
            if sub == "skip":
                if rec and not rec["imdb"]:
                    rec["imdb"] = "SKIPPED"
                await event.edit("👌 Listo.")
                await event.answer("Listo")
            elif sub == "add":
                if rec:
                    rec["imdb"] = None
                    delivered_records.remove(rec)
                    delivered_records.append(rec)
                await event.edit("🔎 **Escribe aquí el código o enlace IMDb** (ej. `tt10872600` o `tt0903747 S01E01`).")
                await event.answer("Esperando IMDb")

    @bot_cli.on(events.NewMessage)
    async def c_messages(event):
        if event.out or event.chat_id == DEST_CHAT_ID:
            return
        if not _is_control_allowed(event.chat_id):
            return

        msg = event.message
        text = (event.raw_text or "").strip()
        state = control_chat_state.get(event.chat_id)

        if (not msg or not msg.file) and not text.startswith("/") and text:
            clean_imdb = _extract_clean_imdb(text)

            if state == "awaiting_delete_imdb":
                if not clean_imdb:
                    await event.reply("⚠️ Envíame un enlace o código IMDb válido (ej. `tt5727208`).")
                    return
                control_chat_state.pop(event.chat_id, None)
                await event.reply(
                    f"⚠️ **¿Eliminar `{clean_imdb}` de Uneflix?**\n*(Si es una serie, borrará también sus temporadas y episodios)*",
                    buttons=[[
                        Button.inline("🗑️ Sí, eliminar", data=f"ubox_del:{clean_imdb}:yes".encode()),
                        Button.inline("❌ Cancelar", data=f"ubox_del:{clean_imdb}:no".encode()),
                    ]],
                )
                return

            if state == "awaiting_manual_query":
                ctx = control_pending_manual_search.pop(event.chat_id, None) or {}
                control_chat_state.pop(event.chat_id, None)
                await _run_imdb_search_flow(
                    event,
                    imdb_id=ctx.get("imdb_id"),
                    manual_title=text,
                    force_movie_mode=bool(ctx.get("force_movie_mode")),
                    manual_year=ctx.get("year"),
                    manual_is_series=ctx.get("is_series"),
                )
                return

            if state == "awaiting_single_imdb":
                if not clean_imdb:
                    await event.reply("⚠️ Envíame un enlace o código IMDb válido (ej. `tt5727208`).")
                    return
                entry = control_pending_single_upload.pop(event.chat_id, None)
                control_chat_state.pop(event.chat_id, None)
                if not entry:
                    await event.reply("⚠️ Ya no hay un video esperando IMDb.")
                    return

                s_ep, e_ep = _parse_episode_info(text, "", allow_leading_num=False)
                entry = dict(entry)
                entry["imdb"] = clean_imdb
                if s_ep and e_ep:
                    entry["s_num"] = s_ep
                    entry["e_num"] = e_ep
                    entry["forced_ep"] = _format_ep_code(s_ep, e_ep)

                ctok = uuid.uuid4().hex[:8]
                pending_confirmations[ctok] = {"kind": "single_upload", "chat_id": event.chat_id, "entry": entry}
                ep_str = f" (`{entry['forced_ep']}`)" if entry.get("forced_ep") else ""
                fname = entry["msg"].file.name or "video"
                await event.reply(
                    f"🔗 **Video listo:** `{fname}`\n• IMDb: `{clean_imdb}`{ep_str}\n\n👇 **Elige el plan:**",
                    buttons=_control_tier_buttons("conf", ctok),
                )
                return

            if state == "awaiting_series_imdb":
                if not clean_imdb:
                    await event.reply("⚠️ Envíame un código o enlace de IMDb válido (ej. `tt0903747`).")
                    return
                raw_items = control_pending_burst_items.get(event.chat_id, [])
                if not raw_items:
                    control_chat_state.pop(event.chat_id, None)
                    await event.reply("⚠️ Ya no hay videos en el lote.")
                    return

                start_s, start_e = _parse_start_season_episode(text)
                parsed = []
                has_explicit_ep = False
                for it in raw_items:
                    fname = it["msg"].file.name or f"video_{it['msg'].id}.mkv"
                    s_det, e_det = _parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
                    if e_det is not None:
                        has_explicit_ep = True
                    parsed.append({
                        "msg": it["msg"],
                        "raw_text": it["raw_text"],
                        "clean_base": os.path.splitext(_clean_filename(fname, it["msg"].id))[0],
                        "det_s": s_det,
                        "det_e": e_det,
                    })

                final_items = []
                if has_explicit_ep:
                    parsed.sort(key=lambda x: (
                        x["det_s"] if x["det_s"] is not None else start_s,
                        x["det_e"] if x["det_e"] is not None else 999999,
                        x["msg"].id,
                    ))
                    cur_s, cur_e = start_s, start_e
                    for pe in parsed:
                        s_use = pe["det_s"] if pe["det_s"] is not None else cur_s
                        if pe["det_e"] is not None:
                            e_use = pe["det_e"]
                            cur_s, cur_e = s_use, e_use + 1
                        else:
                            e_use = cur_e
                            cur_e += 1
                        final_items.append({
                            "msg": pe["msg"],
                            "raw_text": pe["raw_text"],
                            "clean_base": pe["clean_base"],
                            "ep_code": _format_ep_code(s_use, e_use),
                            "s_num": s_use,
                            "e_num": e_use,
                        })
                else:
                    parsed.sort(key=lambda x: (
                        [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", x["clean_base"])],
                        x["msg"].id,
                    ))
                    for offset, pe in enumerate(parsed):
                        final_items.append({
                            "msg": pe["msg"],
                            "raw_text": pe["raw_text"],
                            "clean_base": pe["clean_base"],
                            "ep_code": _format_ep_code(start_s, start_e + offset),
                            "s_num": start_s,
                            "e_num": start_e + offset,
                        })

                control_pending_series_plan[event.chat_id] = {"imdb": clean_imdb, "items": final_items}
                control_chat_state[event.chat_id] = "confirming_series"
                preview_lines = [f"• `{fi['ep_code']}` <- `{fi['clean_base'][:34]}`" for fi in final_items[:12]]
                if len(final_items) > 12:
                    preview_lines.append(f"... y {len(final_items) - 12} episodios más.")
                await event.reply(
                    f"📺 **Plan de Serie (`{clean_imdb}` — {len(final_items)} episodios):**\n\n"
                    + "\n".join(preview_lines)
                    + "\n\n👇 **Elige el plan:**",
                    buttons=_control_tier_buttons("sbatch", str(event.chat_id)),
                )
                return

            if clean_imdb:
                reply_id = event.reply_to_msg_id if event.is_reply else None
                rec = _find_imdb_record(event.chat_id, reply_id)
                if rec:
                    s_ep, e_ep = _parse_episode_info(text, "", allow_leading_num=False)
                    ep_tag = _format_ep_code(s_ep, e_ep) or rec.get("ep")
                    rec["imdb"] = clean_imdb
                    rec["ep"] = ep_tag
                    new_caption = _build_video_caption(rec["title"], ep_tag, clean_imdb)
                    try:
                        editor = user_client if (rec.get("sender") == "user" and user_client) else bot_cli
                        dest_ent = await _resolve_chat_for(editor, rec["dest_chat_id"])
                        await editor.edit_message(dest_ent, rec["dest_card_id"], new_caption)
                        await event.reply(f"✅ Caption actualizado en `{rec['dest_chat_id']}` con **`{clean_imdb}`**.")
                    except Exception as exc:
                        await event.reply(f"⚠️ No pude editar el video: `{exc}`")
                    return

                await _run_imdb_search_flow(event, imdb_id=clean_imdb)
                return

        if text.startswith("/"):
            return

        if msg and msg.file and not _is_video_message(msg):
            await event.reply("⚠️ Ese archivo no es un video compatible (`.mp4`, `.mkv`, `.avi`, `.mov`, `.webm`).")
            return

        if _is_video_message(msg):
            bucket = control_incoming_burst.setdefault(event.chat_id, [])
            bucket.append({"msg": msg, "raw_text": text})
            old_timer = control_burst_timers.get(event.chat_id)
            if old_timer and not old_timer.done():
                old_timer.cancel()
            control_burst_timers[event.chat_id] = asyncio.create_task(_flush_control_burst(event.chat_id))


if control_bot is not None:
    _register_control_handlers(control_bot)


# =========================================================
# FASTAPI LIFESPAN + STREAMING + API PARA COLAB WORKER
# =========================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    _load_channels_cfg()

    for idx, (tg_client, token) in enumerate(stream_pool):
        try:
            await tg_client.start(bot_token=token)
            print(f"[BOOT] Stream bot #{idx} conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Stream bot #{idx} falló: {exc}", flush=True)

    if backup_client:
        try:
            await backup_client.start(bot_token=BACKUP_BOT_TOKEN)
            print("[BOOT] Bot de respaldo conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Bot de respaldo falló: {exc}", flush=True)

    if user_client:
        try:
            await user_client.connect()
            if await user_client.is_user_authorized():
                added = await _sync_search_channels()
                print(f"[BOOT] user_client conectado ({len(SEARCH_CHANNELS)} canales, +{len(added)} nuevos)", flush=True)
            else:
                print("[BOOT ERROR] USER_SESSION_STRING no autorizado o expirado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] user_client falló: {exc}", flush=True)

    if control_bot:
        try:
            await control_bot.start(bot_token=CONTROL_BOT_TOKEN)
            print("[BOOT] Control Bot 24/7 conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Control Bot falló: {exc}", flush=True)

    active = sum(1 for c, _ in stream_pool if c.is_connected())
    print(f"[BOOT] U-Box Stream Bridge iniciado ({active}/{len(stream_pool)} stream bots)", flush=True)
    yield

    if control_bot and control_bot.is_connected():
        await control_bot.disconnect()
    if user_client and user_client.is_connected():
        await user_client.disconnect()
    if backup_client and backup_client.is_connected():
        await backup_client.disconnect()
    for tg_client, _ in stream_pool:
        if tg_client.is_connected():
            await tg_client.disconnect()


app = FastAPI(title="U-Box Stream Bridge + 24/7 Control Bot", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS or ["*"],
    allow_methods=["GET", "HEAD", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def verify_token(token: str | None, request: Request):
    provided = token or request.headers.get("X-Stream-Token") or request.headers.get("X-Stream-Secret") or ""
    if not provided or not hmac.compare_digest(provided, STREAM_SECRET):
        raise HTTPException(status_code=403, detail="Token inválido")


def verify_stream_token(token: str | None, chat_id: int, message_id: int, request: Request):
    provided = (token or request.headers.get("X-Stream-Token") or request.headers.get("X-Stream-Secret") or "").strip()
    if not provided:
        raise HTTPException(status_code=403, detail="Token inválido")

    if ":" in provided:
        exp_str, sig = provided.split(":", 1)
        try:
            exp = int(exp_str)
        except ValueError:
            raise HTTPException(status_code=403, detail="Token inválido")
        if exp < int(time.time()):
            raise HTTPException(status_code=403, detail="Token expirado")
        payload = f"{chat_id}:{message_id}:{exp}".encode("utf-8")
        expected_sig = hmac.new(STREAM_SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected_sig):
            return
        raise HTTPException(status_code=403, detail="Token inválido")

    if not REQUIRE_SIGNED_STREAM and hmac.compare_digest(provided, STREAM_SECRET):
        return
    raise HTTPException(status_code=403, detail="Token inválido")


async def _cleanup_staged_messages(msg_ids: list[int]):
    if not msg_ids or not DEST_CHAT_ID:
        return
    try:
        ent = await _resolve_chat_for(client, DEST_CHAT_ID)
        await client.delete_messages(ent, msg_ids)
    except Exception:
        pass


# --- Endpoints para el Worker de Colab ---
@app.post("/worker/heartbeat")
async def worker_heartbeat(request: Request, token: str | None = Query(default=None)):
    global worker_last_seen
    verify_token(token, request)
    worker_last_seen = time.monotonic()
    queued = sum(1 for j in conversion_jobs.values() if j["status"] == "queued")
    return {"ok": True, "queued": queued}


@app.get("/worker/next")
async def worker_next(
    request: Request,
    token: str | None = Query(default=None),
    reset_stale: int = Query(default=0),
):
    global worker_last_seen
    verify_token(token, request)
    now = time.monotonic()
    worker_last_seen = now

    async with worker_lock:
        # Reencola trabajos colgados si Colab se desconectó bruscamente
        for j in conversion_jobs.values():
            if j["status"] == "processing" and not j["cancelled"]:
                if reset_stale or (now - j["updated_at"]) > JOB_STALE_SECONDS:
                    j["status"] = "queued"
                    j["updated_at"] = now

        for jid in conversion_order:
            j = conversion_jobs.get(jid)
            if j and j["status"] == "queued" and not j["cancelled"]:
                j["status"] = "processing"
                j["updated_at"] = now
                if control_bot and control_bot.is_connected():
                    try:
                        await control_bot.edit_message(
                            j["chat_id"],
                            j["status_msg_id"],
                            f"⚙️ **Colab Worker tomó el trabajo `#{jid}`**\n• **{j['label']}** (`{len(j['items'])}` archivos)...",
                            buttons=[[Button.inline("🛑 Cancelar trabajo", data=f"wjob:cancel:{jid}".encode())]],
                        )
                    except Exception:
                        pass
                return {
                    "job": {
                        "job_id": j["job_id"],
                        "label": j["label"],
                        "imdb_id": j["imdb_id"],
                        "tier": j["tier"],
                        "lang_pref": j["lang_pref"],
                        "dest_chat_id": j["dest_chat_id"],
                        "items": j["items"],
                    }
                }
    return {"job": None}


@app.post("/worker/progress/{job_id}")
async def worker_progress(job_id: str, request: Request, token: str | None = Query(default=None)):
    global worker_last_seen
    verify_token(token, request)
    worker_last_seen = time.monotonic()
    body = await request.json()
    text = str(body.get("text") or "").strip()

    j = conversion_jobs.get(job_id)
    if not j:
        return {"ok": False, "cancel": True}
    j["updated_at"] = time.monotonic()

    if text and control_bot and control_bot.is_connected() and not j["cancelled"]:
        try:
            await control_bot.edit_message(
                j["chat_id"],
                j["status_msg_id"],
                text,
                buttons=[[Button.inline("🛑 Cancelar trabajo", data=f"wjob:cancel:{job_id}".encode())]],
            )
        except Exception:
            pass
    return {"ok": True, "cancel": bool(j["cancelled"])}


@app.post("/worker/complete/{job_id}")
async def worker_complete(job_id: str, request: Request, token: str | None = Query(default=None)):
    global worker_last_seen
    verify_token(token, request)
    worker_last_seen = time.monotonic()
    body = await request.json()
    uploaded = body.get("uploaded") or []

    j = conversion_jobs.get(job_id)
    if not j:
        return {"ok": False, "error": "Job no encontrado"}

    j["status"] = "done"
    j["updated_at"] = time.monotonic()
    asyncio.create_task(_cleanup_staged_messages(j.get("cleanup_msg_ids") or []))

    if not uploaded:
        if control_bot and control_bot.is_connected():
            await control_bot.edit_message(j["chat_id"], j["status_msg_id"], f"⚠️ `#{job_id}` terminó sin videos subidos.")
        return {"ok": True}

    if j.get("imdb_id") and j.get("tier") in ("free", "medium", "premium"):
        if control_bot and control_bot.is_connected():
            try:
                await control_bot.edit_message(
                    j["chat_id"],
                    j["status_msg_id"],
                    f"📡 **Conversión lista (`{j['label']}`). Publicando en U-Box...**",
                )
            except Exception:
                pass
        summary = await _publish_items_internal(
            j["dest_chat_id"],
            j["imdb_id"],
            j["tier"],
            uploaded,
            progress_cb=(
                (lambda txt: control_bot.edit_message(j["chat_id"], j["status_msg_id"], txt))
                if (control_bot and control_bot.is_connected())
                else None
            ),
        )
        if control_bot and control_bot.is_connected():
            try:
                await control_bot.edit_message(j["chat_id"], j["status_msg_id"], summary)
            except Exception:
                await control_bot.send_message(j["chat_id"], summary)
    else:
        if control_bot and control_bot.is_connected():
            if len(uploaded) > 1:
                first_ep = _format_ep_code(uploaded[0].get("s"), uploaded[0].get("e")) if uploaded[0].get("e") else None
                await control_bot.edit_message(j["chat_id"], j["status_msg_id"], f"✅ **{j['label']} convertido y subido.**")
                await _send_series_copy_prompt(j["chat_id"], j["label"], len(uploaded), j.get("imdb_id"), first_ep)
            else:
                await control_bot.edit_message(
                    j["chat_id"],
                    j["status_msg_id"],
                    f"✅ **Convertido y enviado a `{j['dest_chat_id']}`:** `{j['label']}`.\n👉 Ve al canal para elegir el plan.",
                )

    remaining = sum(1 for x in conversion_jobs.values() if x["status"] in ("queued", "processing"))
    if remaining == 0 and control_bot and control_bot.is_connected():
        await control_bot.send_message(
            j["chat_id"],
            "✅ **Cola de conversión MKV/AVI vacía.** Ya puedes apagar Colab cuando quieras.",
        )

    return {"ok": True, "remaining": remaining}


@app.post("/worker/fail/{job_id}")
async def worker_fail(job_id: str, request: Request, token: str | None = Query(default=None)):
    global worker_last_seen
    verify_token(token, request)
    worker_last_seen = time.monotonic()
    body = await request.json()
    err = str(body.get("error") or "Error desconocido")
    was_cancelled = bool(body.get("cancelled"))

    j = conversion_jobs.get(job_id)
    if j:
        j["status"] = "cancelled" if was_cancelled else "failed"
        j["updated_at"] = time.monotonic()
        asyncio.create_task(_cleanup_staged_messages(j.get("cleanup_msg_ids") or []))
        if control_bot and control_bot.is_connected():
            msg = f"🛑 **Trabajo `#{job_id}` cancelado.**" if was_cancelled else f"❌ **Falló conversión `#{job_id}` ({j['label']}):**\n`{err[:400]}`"
            try:
                await control_bot.edit_message(j["chat_id"], j["status_msg_id"], msg)
            except Exception:
                await control_bot.send_message(j["chat_id"], msg)
    return {"ok": True}


# --- Streaming HTTP ---
async def get_cached_message(
    bot_idx: int,
    tg_client: TelegramClient,
    chat_id: int,
    message_id: int,
    force_refresh: bool = False,
):
    key = (bot_idx, chat_id, message_id)
    now = time.monotonic()

    if len(message_cache) > 500:
        expired = [k for k, (_, ts) in message_cache.items() if (now - ts) >= CACHE_TTL]
        for k in expired:
            message_cache.pop(k, None)

    if not force_refresh:
        cached = message_cache.get(key)
        if cached and (now - cached[1]) < CACHE_TTL:
            return cached[0]

    entity = await _resolve_chat_for(tg_client, chat_id)
    msg = await tg_client.get_messages(entity, ids=message_id)
    if not msg or not msg.file:
        raise HTTPException(status_code=404, detail="Video no encontrado en Telegram")

    message_cache[key] = (msg, now)
    return msg


def detect_mime_type(msg) -> str:
    name = (msg.file.name or "").lower()
    if name.endswith(".mp4"):
        return "video/mp4"
    if name.endswith(".webm"):
        return "video/webm"
    if name.endswith(".mkv"):
        return "video/x-matroska"
    return msg.file.mime_type or "video/mp4"


def parse_range_header(range_header: str, file_size: int) -> tuple[int, int]:
    if not range_header.startswith("bytes="):
        raise HTTPException(status_code=416, detail="Rango no válido")
    spec = range_header[6:].split(",")[0].strip()
    if "-" not in spec:
        raise HTTPException(status_code=416, detail="Rango no válido")
    start_str, end_str = spec.split("-", 1)
    try:
        if start_str == "":
            suffix = int(end_str)
            if suffix <= 0:
                raise ValueError
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
    except ValueError:
        raise HTTPException(status_code=416, detail="Rango no válido")

    if start < 0 or start >= file_size or end < start:
        raise HTTPException(
            status_code=416,
            detail="Rango fuera de límites",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    return start, min(end, file_size - 1)


@app.get("/health")
async def health():
    active_workers = sum(1 for c, _ in stream_pool if c.is_connected())
    pending_conv = sum(1 for j in conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return {
        "status": "ok",
        "connected": client.is_connected(),
        "pool_active": active_workers,
        "pool_total": len(stream_pool),
        "backup_bot": bool(backup_client and backup_client.is_connected()),
        "control_bot": bool(control_bot and control_bot.is_connected()),
        "user_client": bool(user_client and user_client.is_connected()),
        "colab_worker_online": _worker_is_online(),
        "pending_conversions": pending_conv,
    }


@app.api_route("/stream/{chat_id}/{message_id}", methods=["GET", "HEAD"])
async def stream_video(
    chat_id: int,
    message_id: int,
    request: Request,
    token: str | None = Query(default=None),
):
    verify_stream_token(token, chat_id, message_id, request)

    if not _is_allowed_chat(chat_id):
        raise HTTPException(status_code=403, detail="Canal no autorizado")

    bot_idx, tg_client = _next_stream_client()
    msg = await get_cached_message(bot_idx, tg_client, chat_id, message_id)
    file_size = msg.file.size
    mime_type = detect_mime_type(msg)
    range_header = request.headers.get("range")

    if range_header:
        start, end = parse_range_header(range_header, file_size)
        status_code = 206
    else:
        start, end = 0, file_size - 1
        status_code = 200

    content_length = (end - start) + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": "inline",
        "Cache-Control": "private, max-age=3600",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    async def video_generator():
        cur_idx, cur_client, cur_msg = bot_idx, tg_client, msg
        sent = 0
        retries = 0

        while sent < content_length:
            cur_pos = start + sent
            aligned_offset = (cur_pos // CHUNK_SIZE) * CHUNK_SIZE
            skip = cur_pos - aligned_offset
            remaining = content_length - sent

            try:
                async for chunk in cur_client.iter_download(
                    cur_msg.media,
                    offset=aligned_offset,
                    request_size=CHUNK_SIZE,
                ):
                    if skip > 0:
                        chunk = chunk[skip:]
                        skip = 0
                    if not chunk:
                        continue
                    if len(chunk) > remaining:
                        out = chunk[:remaining]
                        yield out
                        sent += len(out)
                        break
                    yield chunk
                    sent += len(chunk)
                    remaining -= len(chunk)
                    if remaining <= 0:
                        break
                break
            except FileReferenceExpiredError:
                if retries >= 2:
                    raise
                retries += 1
                message_cache.pop((cur_idx, chat_id, message_id), None)
                cur_msg = await get_cached_message(cur_idx, cur_client, chat_id, message_id, force_refresh=True)
            except FloodWaitError as fw:
                if retries >= 2 or fw.seconds > 10:
                    raise
                retries += 1
                if len(stream_pool) > 1:
                    cur_idx, cur_client = _next_stream_client()
                    cur_msg = await get_cached_message(cur_idx, cur_client, chat_id, message_id, force_refresh=True)
                else:
                    await asyncio.sleep(min(fw.seconds, 5))

    return StreamingResponse(
        video_generator(),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )
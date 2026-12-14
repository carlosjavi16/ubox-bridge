import asyncio
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

from fastapi import HTTPException
from telethon import Button, TelegramClient, utils
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import GetChannelsRequest
from telethon.tl.types import DocumentAttributeVideo, InputChannel, PeerChannel, PeerChat

import config
import state


# =========================================================
# VALIDACIONES Y FORMATO
# =========================================================
def is_allowed_chat(chat_id: int) -> bool:
    if not config.ALLOWED_CHAT_IDS:
        return True
    return str(chat_id) in config.ALLOWED_CHAT_IDS


def is_control_allowed(chat_id: int | None) -> bool:
    if chat_id is None:
        return False
    if not config.CONTROL_ALLOWED_CHAT_ID:
        return True
    return str(chat_id) == config.CONTROL_ALLOWED_CHAT_ID


def is_video_message(msg) -> bool:
    if not msg or not msg.file:
        return False
    if getattr(msg, "video", None):
        return True
    mime = (msg.file.mime_type or "").lower()
    if mime.startswith("video/"):
        return True
    name = (msg.file.name or "").lower()
    return name.endswith(config.VIDEO_EXTS)


def is_direct_compatible(msg) -> bool:
    if not msg or not msg.file:
        return False
    name = (msg.file.name or "").lower()
    mime = (msg.file.mime_type or "").lower()
    if name.endswith(config.DIRECT_COMPAT_EXTS):
        return True
    return mime in ("video/mp4", "video/webm") and not name.endswith((".mkv", ".avi", ".mov", ".ts", ".flv"))


def get_video_attributes(msg) -> tuple[int, int]:
    """Devuelve (height_px, duration_seconds) del DocumentAttributeVideo si existe."""
    doc = getattr(msg, "document", None)
    if not doc:
        return 0, 0
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeVideo):
            h = int(getattr(attr, "h", 0) or 0)
            dur = int(getattr(attr, "duration", 0) or 0)
            return h, dur
    return 0, 0


def get_video_height(msg) -> int:
    return get_video_attributes(msg)[0]


def get_video_duration(msg) -> int:
    return get_video_attributes(msg)[1]


def extract_clean_imdb(text: str | None) -> str | None:
    m = config.IMDB_RE.search(text or "")
    return m.group(1).lower() if m else None


def extract_all_imdbs(text: str | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in config.IMDB_RE.findall(text or ""):
        code = match.lower()
        if code not in seen:
            seen.add(code)
            found.append(code)
    return found


def clean_filename(name: str, msg_id: int) -> str:
    base = os.path.splitext(name or f"video_{msg_id}")[0]
    base = re.sub(r"[^\w\s.-]", "", base).strip() or f"video_{msg_id}"
    return f"{base[:85].strip()}.mp4"


def fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def fmt_gb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def norm_text(text: str) -> str:
    text = (text or "").lower()
    text = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    text = re.sub(r"[^a-z0-9.\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def norm_tokens(text: str) -> list[str]:
    clean = re.sub(r"[^a-z0-9\s]+", " ", norm_text(text))
    return [tok for tok in clean.split() if tok]


def detect_lang_info(text: str) -> tuple[str, str]:
    norm = norm_text(text)
    if config.DUAL_LANG_RE.search(norm):
        return "dual", "🌐Dual"
    has_spa = bool(config.SPA_LANG_RE.search(norm))
    has_eng = bool(config.ENG_LANG_RE.search(norm))
    if has_spa and has_eng:
        return "dual", "🌐Dual"
    if has_spa:
        return "spa", "🇪🇸Esp"
    if has_eng:
        return "eng", "🇺🇸Ing"
    return "und", "❓N/D"


# =========================================================
# LIMPIEZA DE CACHÉS EN MEMORIA
# =========================================================
def prune_claimed_ids():
    now = time.monotonic()
    expired = [k for k, ts in state.autopub_claimed_ids.items() if (now - ts) > 600]
    for k in expired:
        state.autopub_claimed_ids.pop(k, None)


def trim_control_caches():
    for d in (
        state.pending_search_results,
        state.pending_series_search,
        state.pending_manual_prompts,
        state.pending_confirmations,
        state.pending_copy_helpers,
    ):
        while len(d) > 35:
            d.pop(next(iter(d)), None)

    if len(state.delivered_records) > 60:
        del state.delivered_records[:-60]

    done_ids = [
        jid for jid, j in state.conversion_jobs.items()
        if j["status"] in ("done", "failed", "cancelled") and (time.monotonic() - j["updated_at"]) > 3600
    ]
    for jid in done_ids:
        state.conversion_jobs.pop(jid, None)
        if jid in state.conversion_order:
            state.conversion_order.remove(jid)


# =========================================================
# DETECCIÓN DE TEMPORADA / EPISODIO (CORREGIDA)
# =========================================================
def extract_episode(text: str) -> tuple[int | None, int | None]:
    """
    Extrae (temporada, episodio).
    Cuando solo aparece 'Cap 01' o 'Ep 05', devuelve (season_detectada_o_None, ep)
    sin forzar temporada 1, para no romper lotes de S02/S03/Temp N.
    """
    raw = text or ""
    m = config.EPISODE_RE.search(raw)
    if not m:
        return None, None
    if m.group(1) and m.group(2):
        return int(m.group(1)), int(m.group(2))
    if m.group(3) and m.group(4):
        return int(m.group(3)), int(m.group(4))
    if m.group(5):
        m_s = config.SEASON_ONLY_RE.search(raw)
        season = max(1, int(m_s.group(1))) if m_s else None
        return season, int(m.group(5))
    return None, None


def parse_episode_info(text: str, filename: str = "", allow_leading_num: bool = False) -> tuple[int | None, int | None]:
    for src in (text or "", filename or ""):
        if not src:
            continue
        m_se = config.SEASON_EP_RE.search(src)
        if m_se:
            s = int(m_se.group(1) or m_se.group(3))
            e = int(m_se.group(2) or m_se.group(4))
            if e > 0:
                return max(1, s), e

    for src in (text or "", filename or ""):
        if not src:
            continue
        m_ep = config.EP_ONLY_RE.search(src)
        if m_ep:
            ep = int(m_ep.group(1))
            if 0 < ep < 1000:
                m_s = config.SEASON_ONLY_RE.search(f"{text} {filename}")
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, ep

    if allow_leading_num and filename:
        stem = os.path.splitext(filename)[0]
        m_lead = config.LEADING_NUM_RE.match(stem)
        if m_lead:
            num = int(m_lead.group(1))
            if 0 < num < 500 and not (1900 <= num <= 2099):
                m_s = config.SEASON_ONLY_RE.search(f"{text} {stem}")
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, num

    for src in (text or "", filename or ""):
        m_e_tok = re.search(r"(?:^|[\s._\-])E(\d{1,3})(?:$|[\s._\-])", src, re.IGNORECASE)
        if m_e_tok:
            ep = int(m_e_tok.group(1))
            if 0 < ep < 1000:
                m_s_tok = re.search(r"(?:^|[\s._\-])[ST](\d{1,2})(?:$|[\s._\-])", src, re.IGNORECASE)
                if m_s_tok:
                    s = max(1, int(m_s_tok.group(1)))
                else:
                    m_s_word = config.SEASON_ONLY_RE.search(f"{text} {filename}")
                    s = max(1, int(m_s_word.group(1))) if m_s_word else None
                return s, ep

    if allow_leading_num and filename:
        stem = os.path.splitext(filename)[0]
        m_tail = re.search(r"(?:[\s._\-])0*(\d{1,3})$", stem)
        if m_tail:
            num = int(m_tail.group(1))
            if 0 < num < 500 and num not in (240, 360, 480):
                m_s = config.SEASON_ONLY_RE.search(f"{text} {stem}")
                s = max(1, int(m_s.group(1))) if m_s else None
                return s, num

    return None, None


def parse_start_season_episode(text: str) -> tuple[int, int]:
    s, e = parse_episode_info(text, "", allow_leading_num=False)
    if e is not None:
        if s is None:
            m_s = config.SEASON_ONLY_RE.search(text or "")
            s = max(1, int(m_s.group(1))) if m_s else 1
        return s, e
    m_s = config.SEASON_ONLY_RE.search(text or "")
    if m_s:
        return max(1, int(m_s.group(1))), 1
    return 1, 1


def format_ep_code(season: int | None, episode: int | None) -> str | None:
    if season is None or episode is None:
        return None
    return f"S{season:02d}E{episode:02d}"


def build_video_caption(
    title: str,
    ep_tag: str | None,
    imdb_code: str | None = None,
    internal_tag: str | None = None,
) -> str:
    ep_badge = f" `{ep_tag.upper()}`" if ep_tag else ""
    clean_imdb = extract_clean_imdb(imdb_code)
    imdb_line = f"\n🆔 `{clean_imdb}`" if clean_imdb else ""
    tag_line = f"\n{internal_tag}" if internal_tag else ""
    return f"🎬 **{title}**{ep_badge}{imdb_line}{tag_line}"


def extract_metadata(text: str, filename: str = "", is_video_caption: bool = False) -> dict | None:
    raw = text or ""
    imdb_match = config.IMDB_RE.search(raw)
    if not imdb_match:
        return None

    data: dict = {"imdb_id": imdb_match.group(1).lower()}
    season, episode = extract_episode(raw)
    if episode is None and filename:
        f_s, f_e = extract_episode(filename)
        if f_e is not None:
            season = season if season is not None else f_s
            episode = f_e

    if season is None:
        m_s = config.SEASON_ONLY_RE.search(raw) or (config.SEASON_ONLY_RE.search(filename) if filename else None)
        if m_s:
            season = max(1, int(m_s.group(1)))

    if season is not None:
        data["season"] = season
    if episode is not None:
        data["episode"] = episode

    tier_scope = raw[imdb_match.end():] if is_video_caption else raw
    tier_match = config.TIER_RE.search(tier_scope)
    if tier_match:
        data["tier"] = tier_match.group(1).lower()

    return data


# =========================================================
# DIVISOR DE MENSAJES LARGOS (~3400 CHARS PARA LISTAS DE EPISODIOS)
# =========================================================
def split_lines_for_telegram(header: str, lines: list[str], max_chars: int = config.MAX_TG_LIST_CHARS) -> list[str]:
    if not lines:
        return [header]

    chunks: list[str] = []
    cur_lines = [header]
    cur_len = len(header)

    for line in lines:
        add_len = len(line) + 1
        if cur_len + add_len > max_chars and len(cur_lines) > 1:
            chunks.append("\n".join(cur_lines))
            cur_lines = [line]
            cur_len = len(line)
        else:
            cur_lines.append(line)
            cur_len += add_len

    if cur_lines:
        chunks.append("\n".join(cur_lines))

    if len(chunks) > 1:
        total = len(chunks)
        chunks = [f"*(Parte {i}/{total})*\n{body}" for i, body in enumerate(chunks, start=1)]
    return chunks


async def send_chunked_list(tg_client: TelegramClient, entity, header: str, lines: list[str]):
    chunks = split_lines_for_telegram(header, lines)
    for chunk in chunks:
        await safe_tg_call(lambda txt=chunk: tg_client.send_message(entity, txt))
        if len(chunks) > 1:
            await asyncio.sleep(0.25)


# =========================================================
# API U-BOX (DJANGO)
# =========================================================
def post_ubox_api_sync(path: str, payload: dict, timeout: int = 65) -> tuple[int, dict]:
    if not config.UBOX_API_URL:
        return 500, {"ok": False, "error": "Falta configurar UBOX_API_URL."}
    base = config.UBOX_API_URL.rstrip("/")
    url = f"{base}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Stream-Secret": config.STREAM_SECRET,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def post_ingest_sync(payload: dict) -> tuple[int, dict]:
    return post_ubox_api_sync("/api/telegram-ingest/", payload)


def post_delete_sync(payload: dict) -> tuple[int, dict]:
    return post_ubox_api_sync("/api/telegram-delete/", payload)


def post_iptv_sync(payload: dict, timeout: int = 90) -> tuple[int, dict]:
    return post_ubox_api_sync("/api/telegram-iptv/", payload, timeout=timeout)


async def post_iptv_async(payload: dict, timeout: int = 90) -> tuple[int, dict]:
    return await asyncio.to_thread(post_iptv_sync, payload, timeout)


# =========================================================
# UTILIDADES TELETHON Y AUTO-WARMUP DE CANALES PRIVADOS
# =========================================================
_warmup_lock = asyncio.Lock()
_warmup_last_ts: dict[int, float] = {}
_WARMUP_COOLDOWN_SECONDS = 15.0


def get_bot_token_for(tg_client: TelegramClient) -> str | None:
    for c, tok in state.stream_pool:
        if c is tg_client:
            return tok
    if state.backup_client is not None and tg_client is state.backup_client:
        return config.BACKUP_BOT_TOKEN or None
    if state.control_bot is not None and tg_client is state.control_bot:
        return config.CONTROL_BOT_TOKEN or None
    return None


def _all_bot_tokens(exclude_token: str | None = None) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    candidates = [
        config.BOT_TOKEN,
        *config.EXTRA_BOT_TOKENS,
        config.BACKUP_BOT_TOKEN,
        config.CONTROL_BOT_TOKEN,
    ]
    for tok in candidates:
        tok = (tok or "").strip()
        if not tok or tok in seen or (exclude_token and tok == exclude_token):
            continue
        seen.add(tok)
        ordered.append(tok)
    if exclude_token and exclude_token not in seen:
        ordered.append(exclude_token)
    return ordered


def _bot_api_call_sync(bot_token: str, method: str, payload: dict) -> dict | None:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


async def _try_resolve_direct(tg_client: TelegramClient, chat_id: int):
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

    if tg_client is state.user_client:
        try:
            dialogs = await tg_client.get_dialogs(limit=None)
            for d in dialogs:
                if d.id == chat_id:
                    return d.input_entity
            return await tg_client.get_input_entity(chat_id)
        except Exception:
            pass

    return None


async def _wait_for_cached_entity(tg_client: TelegramClient | None, chat_id: int, timeout_s: float = 2.5):
    if tg_client is None:
        await asyncio.sleep(0.8)
        return None
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            return await tg_client.get_input_entity(chat_id)
        except Exception:
            await asyncio.sleep(0.25)
    return None


async def warm_channel_cache(chat_id: int, target_client: TelegramClient | None = None):
    """
    Fuerza a Telegram a entregar el Update del canal privado (con su access_hash)
    a los bots con MemorySession enviando un ping silencioso y borrándolo al instante.
    """
    async with _warmup_lock:
        if target_client is not None:
            ent = await _try_resolve_direct(target_client, chat_id)
            if ent is not None:
                return ent

        now = time.monotonic()
        last = _warmup_last_ts.get(chat_id, 0.0)
        if (now - last) < _WARMUP_COOLDOWN_SECONDS:
            return await _wait_for_cached_entity(target_client, chat_id, timeout_s=1.0)
        _warmup_last_ts[chat_id] = now

        # 1) Si user_client está conectado y en el canal, un mensaje suyo se difunde a TODOS los bots del canal
        if state.user_client and state.user_client.is_connected() and target_client is not state.user_client:
            try:
                u_ent = await _try_resolve_direct(state.user_client, chat_id)
                if u_ent is not None:
                    sent = await state.user_client.send_message(u_ent, "·", silent=True)
                    try:
                        ent = await _wait_for_cached_entity(target_client, chat_id, timeout_s=2.5)
                        if ent is not None or target_client is None:
                            print(f"[WARMUP] Canal {chat_id} cacheado vía user_client", flush=True)
                            return ent
                    finally:
                        try:
                            await state.user_client.delete_messages(u_ent, [sent.id])
                        except Exception:
                            pass
            except Exception as exc:
                print(f"[WARMUP] user_client no pudo calentar {chat_id}: {exc}", flush=True)

        # 2) Fallback: Bot HTTP API (no requiere access_hash). Probamos primero tokens distintos al bot destino
        own_token = get_bot_token_for(target_client) if target_client is not None else None
        for tok in _all_bot_tokens(exclude_token=own_token):
            res = await asyncio.to_thread(
                _bot_api_call_sync,
                tok,
                "sendMessage",
                {"chat_id": chat_id, "text": "·", "disable_notification": True},
            )
            if not res or not res.get("ok"):
                continue
            msg_id = (res.get("result") or {}).get("message_id")
            try:
                ent = await _wait_for_cached_entity(target_client, chat_id, timeout_s=2.5)
                if ent is not None or target_client is None:
                    print(f"[WARMUP] Canal {chat_id} cacheado vía Bot HTTP API", flush=True)
                    return ent
            finally:
                if msg_id:
                    await asyncio.to_thread(
                        _bot_api_call_sync,
                        tok,
                        "deleteMessage",
                        {"chat_id": chat_id, "message_id": msg_id},
                    )
        return None


async def warmup_configured_channels():
    """Precalienta en segundo plano el caché de entidades de los canales configurados al arrancar."""
    await asyncio.sleep(1.0)
    chat_ids: list[int] = []
    seen: set[int] = set()
    raw_ids = list(config.ALLOWED_CHAT_IDS)
    if config.DEST_CHAT_ID:
        raw_ids.append(str(config.DEST_CHAT_ID))
    if config.BACKUP_CHAT_ID:
        raw_ids.append(str(config.BACKUP_CHAT_ID))

    for raw in raw_ids:
        try:
            cid = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if cid and cid not in seen:
            seen.add(cid)
            chat_ids.append(cid)

    for cid in chat_ids:
        try:
            await warm_channel_cache(cid, target_client=state.client)
        except Exception as exc:
            print(f"[WARMUP] Error precalentando {cid}: {exc}", flush=True)


async def resolve_chat_for(tg_client: TelegramClient, chat_id: int, allow_warmup: bool = True):
    ent = await _try_resolve_direct(tg_client, chat_id)
    if ent is not None:
        return ent

    if allow_warmup and tg_client is not state.user_client:
        ent = await warm_channel_cache(chat_id, target_client=tg_client)
        if ent is not None:
            return ent

    raise HTTPException(
        status_code=404,
        detail="Canal aún no en caché. Envía un mensaje corto en tu canal de Telegram y recarga.",
    )


async def safe_tg_call(coro_factory, retries: int = 2):
    for attempt in range(retries + 1):
        try:
            return await coro_factory()
        except FloodWaitError as fw:
            if attempt >= retries:
                raise
            wait_s = min(fw.seconds + 1, 60)
            print(f"[FLOODWAIT] Esperando {wait_s}s...", flush=True)
            await asyncio.sleep(wait_s)


async def get_dest_sender() -> tuple[TelegramClient, object, str]:
    if not config.DEST_CHAT_ID:
        raise RuntimeError("Falta `ALLOWED_CHAT_ID` / `DEST_CHAT_ID` en Northflank.")
    if state.user_client and state.user_client.is_connected():
        try:
            u_ent = await resolve_chat_for(state.user_client, config.DEST_CHAT_ID)
            return state.user_client, u_ent, "user"
        except Exception:
            pass
    if state.control_bot and state.control_bot.is_connected():
        b_ent = await resolve_chat_for(state.control_bot, config.DEST_CHAT_ID)
        return state.control_bot, b_ent, "bot"
    c_ent = await resolve_chat_for(state.client, config.DEST_CHAT_ID)
    return state.client, c_ent, "main_bot"


async def sync_search_channels() -> list[tuple[int, str]]:
    if not state.user_client or not state.user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank para buscar en canales.")
    dialogs = await state.user_client.get_dialogs()
    actuales = set(state.SEARCH_CHANNELS)
    agregados: list[tuple[int, str]] = []

    for d in dialogs:
        if not d.is_channel:
            continue
        state.channel_names[d.id] = (d.name or str(d.id)).strip()
        if d.id == config.DEST_CHAT_ID or d.id in state.IGNORED_CHANNELS or d.id in actuales:
            continue
        state.SEARCH_CHANNELS.append(d.id)
        actuales.add(d.id)
        agregados.append((d.id, state.channel_names[d.id]))

    state.save_channels_cfg()
    return agregados


async def send_series_copy_prompt(
    chat_id: int,
    label: str,
    total_eps: int,
    imdb_id: str | None,
    first_ep_code: str | None,
):
    if not state.control_bot or not state.control_bot.is_connected():
        return
    clean_imdb = extract_clean_imdb(imdb_id)
    if not clean_imdb:
        await state.control_bot.send_message(
            chat_id,
            f"🏁 **{label} subida en orden ({total_eps} caps) a `{config.DEST_CHAT_ID}`.**\n"
            "👉 Ve al canal destino, toca **\"📺 Es una Serie (Mismo IMDb)\"** y pega el código IMDb.",
        )
        return

    paste_base = f"{clean_imdb} {first_ep_code}" if first_ep_code else clean_imdb
    ctok = uuid.uuid4().hex[:8]
    state.pending_copy_helpers[ctok] = paste_base

    await state.control_bot.send_message(
        chat_id,
        f"🏁 **{label} subida en orden ({total_eps} caps) a `{config.DEST_CHAT_ID}`.**\n\n"
        "👉 En el canal destino pulsa **\"📺 Es una Serie\"** y pega el código de abajo:",
        buttons=[
            [
                Button.inline("🆓 + Free", data=f"sercopy:{ctok}:free".encode()),
                Button.inline("🎬 + Medium", data=f"sercopy:{ctok}:medium".encode()),
                Button.inline("👑 + Premium", data=f"sercopy:{ctok}:premium".encode()),
            ]
        ],
    )
    await state.control_bot.send_message(chat_id, f"`{paste_base}`")

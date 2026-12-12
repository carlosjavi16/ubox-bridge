import asyncio
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from telethon import Button, TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession
from telethon.tl.functions.channels import GetChannelsRequest
from telethon.tl.types import InputChannel

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
STREAM_SECRET = os.environ["STREAM_SECRET"]
ALLOWED_CHAT_ID = os.environ.get("ALLOWED_CHAT_ID", "").strip()
UBOX_API_URL = os.environ.get("UBOX_API_URL", "").strip().rstrip("/")
BACKUP_CHAT_ID = os.environ.get("BACKUP_CHAT_ID", "").strip()
BACKUP_BOT_TOKEN = os.environ.get("BACKUP_BOT_TOKEN", "").strip()

# Acepta tokens separados por coma (o salto de línea), limpia espacios y evita duplicados
_raw_extra = os.environ.get("EXTRA_BOT_TOKENS", "")
EXTRA_BOT_TOKENS: list[str] = []
_seen_tokens = {BOT_TOKEN}
for _tok in re.split(r"[,\n]+", _raw_extra):
    _tok = _tok.strip()
    if _tok and _tok not in _seen_tokens:
        EXTRA_BOT_TOKENS.append(_tok)
        _seen_tokens.add(_tok)

CHUNK_SIZE = 512 * 1024  # 512 KiB (múltiplo exacto de 4096 bytes)
CACHE_TTL = 900  # 15 minutos
BATCH_DEBOUNCE_SECONDS = 2.5

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")
IMDB_RE = re.compile(r"(tt\d{6,10})", re.IGNORECASE)
EPISODE_RE = re.compile(
    r"(?:[ST](\d{1,2})\s*[-_.\s]*E(\d{1,3})|(\d{1,2})x(\d{1,3})|(?:cap(?:itulo|ítulo)?|ep(?:isodio)?)\s*\.?\s*(\d{1,3}))",
    re.IGNORECASE,
)
TIER_RE = re.compile(r"\b(free|medium|premium)\b", re.IGNORECASE)
AUTOPUB_RE = re.compile(
    r"^/autopub\s+(#[a-z0-9]+)\s+(tt\d{6,10})\s+(free|medium|premium)\s+(.+)$",
    re.IGNORECASE,
)

client = TelegramClient(MemorySession(), API_ID, API_HASH)
backup_client = TelegramClient(MemorySession(), API_ID, API_HASH) if BACKUP_BOT_TOKEN else None

# Pool de bots para streaming: bot principal (#0) + todos los de EXTRA_BOT_TOKENS
stream_pool: list[tuple[TelegramClient, str]] = [(client, BOT_TOKEN)]
for _tok in EXTRA_BOT_TOKENS:
    stream_pool.append((TelegramClient(MemorySession(), API_ID, API_HASH), _tok))

_pool_index = 0
message_cache: dict[tuple[int, int, int], tuple[object, float]] = {}

# Candado global de publicación para evitar carreras de pósters y desorden en respaldo
publish_lock = asyncio.Lock()

# Memoria temporal para flujo interactivo manual + coordinación con /autopub
pending_queue: dict[int, list[dict]] = {}
batch_timers: dict[int, asyncio.Task] = {}
chat_modes: dict[int, str] = {}  # chat_id -> "series_batch" | "movie_one_by_one"
pending_jobs: dict[tuple[int, int], dict] = {}  # (chat_id, msg_id) -> payload unitario
pending_series_batches: dict[int, dict] = {}  # chat_id -> {"imdb_id": str, "items": list[dict]}
backed_up_season_posters: set[tuple[str, int]] = set()  # (imdb_id, season) ya con póster enviado
autopub_claimed_ids: dict[tuple[int, int], float] = {}  # (chat_id, msg_id) -> ts reclamado por /autopub


def _next_stream_client() -> tuple[int, TelegramClient]:
    global _pool_index
    connected = [
        (idx, c) for idx, (c, _) in enumerate(stream_pool) if c.is_connected()
    ]
    if not connected:
        return 0, client
    choice = connected[_pool_index % len(connected)]
    _pool_index = (_pool_index + 1) % len(connected)
    return choice


def _is_allowed_chat(chat_id: int) -> bool:
    if not ALLOWED_CHAT_ID:
        return True
    return str(chat_id) == ALLOWED_CHAT_ID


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


def _prune_claimed_ids():
    now = time.monotonic()
    expired = [k for k, ts in autopub_claimed_ids.items() if (now - ts) > 300]
    for k in expired:
        autopub_claimed_ids.pop(k, None)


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

    # En captions de video, busca el plan solo DESPUÉS del código tt... (evita falsos positivos como "Free Guy")
    tier_scope = raw[imdb_match.end():] if is_video_caption else raw
    tier_match = TIER_RE.search(tier_scope)
    if tier_match:
        data["tier"] = tier_match.group(1).lower()

    return data


def _post_ingest_sync(payload: dict) -> tuple[int, dict]:
    url = f"{UBOX_API_URL}/api/telegram-ingest/"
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


async def _resolve_chat_for(tg_client: TelegramClient, chat_id: int):
    try:
        return await tg_client.get_input_entity(chat_id)
    except ValueError:
        real_id, _ = utils.resolve_id(chat_id)
        try:
            res = await tg_client(GetChannelsRequest([InputChannel(real_id, 0)]))
            if res.chats:
                return await tg_client.get_input_entity(res.chats[0])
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

        # Películas: siempre póster. Series: 1 solo póster por temporada.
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
                    await _safe_tg_call(lambda: tg_client.send_file(backup_entity, poster_url, caption=caption))
                except Exception:
                    await _safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))
            else:
                await _safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))

            if season_key is not None:
                backed_up_season_posters.add(season_key)

        ep_part = f" — `T{season:02d}E{episode:02d}`" if (season is not None and episode is not None) else ""
        video_caption = f"▶️ **{title}**{ep_part} | `{imdb_id}`"
        await _safe_tg_call(lambda: tg_client.send_file(backup_entity, src_msg.media, caption=video_caption))
        print(f"[BACKUP OK] {title}{ep_part} copiado a {BACKUP_CHAT_ID}", flush=True)
        return True, "Respaldado en canal secundario"
    except Exception as exc:
        print(f"[BACKUP ERROR] {exc}", flush=True)
        return False, str(exc)


async def _publish_payload_unlocked(chat_id: int, msg_id: int, meta: dict, tier: str) -> tuple[bool, str]:
    if not UBOX_API_URL:
        return False, "❌ Falta configurar la variable `UBOX_API_URL` en Render."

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


# =========================================================
# COMANDO INTERNO /autopub (CONTROL REMOTO DESDE COLAB)
# =========================================================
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
        parsed_items.append({
            "msg_id": int(m_it.group(1)),
            "season": int(m_it.group(2)),
            "episode": int(m_it.group(3)),
        })

    if not parsed_items:
        return

    # Reclamar IDs para que no aparezcan en el flujo manual ni disparen el debounce
    now = time.monotonic()
    claimed_set = set()
    for it in parsed_items:
        autopub_claimed_ids[(event.chat_id, it["msg_id"])] = now
        claimed_set.add(it["msg_id"])

    if event.chat_id in pending_queue:
        pending_queue[event.chat_id] = [
            q for q in pending_queue[event.chat_id] if q["msg_id"] not in claimed_set
        ]
        if not pending_queue[event.chat_id]:
            pending_queue.pop(event.chat_id, None)
            t = batch_timers.pop(event.chat_id, None)
            if t and not t.done():
                t.cancel()

    # Limpia el comando del canal para mantenerlo ordenado
    try:
        await event.delete()
    except Exception:
        pass

    entity = await _resolve_chat_for(client, event.chat_id)

    # Caso A: 1 película o 1 episodio suelto
    if len(parsed_items) == 1:
        it = parsed_items[0]
        meta = {"imdb_id": imdb_id}
        if it["season"] > 0 and it["episode"] > 0:
            meta["season"] = it["season"]
            meta["episode"] = it["episode"]

        status_msg = await client.send_message(
            entity,
            f"⏳ Publicando `{imdb_id}` en U-Box (plan `{tier}`)...",
        )
        _, res_text = await _publish_payload(event.chat_id, it["msg_id"], meta, tier)
        await status_msg.edit(f"{res_text}\n🔖 `{tag}`")
        return

    # Caso B: Lote de serie (en orden estricto, 1 solo póster por temporada en respaldo)
    parsed_items.sort(key=lambda x: (x["season"], x["episode"]))
    total = len(parsed_items)
    status_msg = await client.send_message(
        entity,
        f"⏳ Auto-publicando **0/{total}** episodios de `{imdb_id}` (plan `{tier}`)...",
    )

    ok_count = 0
    errors = []
    async with publish_lock:
        for idx, it in enumerate(parsed_items, start=1):
            meta = {"imdb_id": imdb_id, "season": it["season"], "episode": it["episode"]}
            ok, msg_txt = await _publish_payload_unlocked(event.chat_id, it["msg_id"], meta, tier)
            if ok:
                ok_count += 1
            else:
                errors.append(f"T{it['season']:02d}E{it['episode']:02d}: {msg_txt}")

            if idx % 3 == 0 and idx < total:
                try:
                    await status_msg.edit(
                        f"⏳ Auto-publicando **{idx}/{total}** episodios de `{imdb_id}` (plan `{tier}`)..."
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.5)

    summary = (
        f"✅ **Lote de serie finalizado**\n"
        f"• IMDb: `{imdb_id}` | Plan: `{tier}`\n"
        f"• Publicados: **{ok_count}/{total}**"
    )
    if errors:
        summary += "\n\n⚠️ **Errores:**\n" + "\n".join(errors[:5])
    summary += f"\n🔖 `{tag}`"
    await status_msg.edit(summary)


# =========================================================
# COMANDOS MANUALES DEL CANAL
# =========================================================
@client.on(events.NewMessage(pattern=r"^/help(@\w+)?$"))
async def _cmd_help(event):
    if event.out or not _is_allowed_chat(event.chat_id):
        return
    help_text = (
        "🎬 **U-Box Streamer — Guía rápida**\n\n"
        "**1. Una película o episodio (manual):**\n"
        "Sube el video con el enlace IMDb en el texto, o sube el video solo y luego envía el IMDb.\n"
        "• Película: `tt21357150` (o `tt21357150 free` para publicar directo)\n"
        "• Episodio: `tt0903747 S01E01`\n\n"
        "**2. Varios videos a la vez (manual):**\n"
        "Reenvía todos los videos seguidos. El bot los agrupa en 2 segundos y te pregunta con botones "
        "si son una **Serie** (1 solo póster por temporada en respaldo) o **Películas distintas** (1 por 1).\n\n"
        "**Comandos:**\n"
        "• `/cola` — Ver videos en espera\n"
        "• `/limpiar` — Vaciar la cola y cancelar pendientes\n"
        "• `/id` — Ver el ID de este chat\n"
        "• `/status` — Ver estado de U-Box, respaldo y pool de bots"
    )
    await event.reply(help_text)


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
    q_len = len(pending_queue.get(event.chat_id, []))
    status_text = (
        "📡 **Estado de U-Box Bridge**\n"
        f"• Chat ID actual: `{event.chat_id}`\n"
        f"• UBOX_API_URL: `{UBOX_API_URL or '❌ NO CONFIGURADA'}`\n"
        f"• BACKUP_CHAT_ID: `{BACKUP_CHAT_ID or 'No configurado'}`\n"
        f"• Bot de respaldo: {bk_bot_status}\n"
        f"• Pool de streaming: `{active_workers}/{len(stream_pool)}` bots activos\n"
        f"• Videos en cola: `{q_len}` (Modo: `{chat_modes.get(event.chat_id, 'normal')}`)"
    )
    await event.reply(status_text)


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

    _prune_claimed_ids()

    # Caso 1: Llega un archivo -> ignorar si NO es video o si ya fue reclamado por /autopub
    if msg and msg.file:
        if not _is_video_message(msg):
            return
        if (event.chat_id, msg.id) in autopub_claimed_ids:
            return

        filename = msg.file.name or f"video_{msg.id}.mp4"
        warn_mkv = filename.lower().endswith((".mkv", ".avi"))
        meta = _extract_metadata(text, filename, is_video_caption=True)

        # Si el video ya trae IMDb en el texto, se procesa directo sin entrar a la cola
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

        # Video sin IMDb -> entra a la cola con debounce
        season, episode = _extract_episode(text)
        if season is None:
            season, episode = _extract_episode(filename)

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

    # Caso 2: Llega texto con enlace/código IMDb
    meta = _extract_metadata(text, is_video_caption=False)
    if not meta:
        return

    # 2A: Modo "Serie en lote"
    if chat_modes.get(event.chat_id) == "series_batch" and not event.is_reply:
        queue = pending_queue.get(event.chat_id, [])
        if not queue:
            chat_modes.pop(event.chat_id, None)
            await event.reply("⚠️ No hay videos en la cola para esta serie.")
            return

        start_season = meta.get("season") or 1
        start_ep = meta.get("episode") or 1
        assigned = []
        next_ep = start_ep

        for item in queue:
            s = item["season"] if item["season"] is not None else start_season
            e = item["episode"] if item["episode"] is not None else next_ep
            if item["episode"] is None:
                next_ep += 1
            else:
                next_ep = e + 1
            assigned.append({
                "msg_id": item["msg_id"],
                "name": item["name"],
                "season": s,
                "episode": e,
            })

        assigned.sort(key=lambda it: (it["season"], it["episode"]))
        pending_series_batches[event.chat_id] = {
            "imdb_id": meta["imdb_id"],
            "items": assigned,
        }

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

    # 2B: Publicación unitaria (respuesta directa a un video o el primero de la cola)
    target_item = None
    if event.is_reply:
        replied = await event.get_reply_message()
        if _is_video_message(replied):
            fname = replied.file.name or f"video_{replied.id}.mp4"
            s, e = _extract_episode(fname)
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

    if "season" not in meta and target_item.get("season"):
        meta["season"] = target_item["season"]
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

    items = sorted(batch["items"], key=lambda it: (it["season"], it["episode"]))
    imdb_id = batch["imdb_id"]
    total = len(items)
    status_msg = await event.reply(f"⏳ Publicando **0/{total}** episodios de `{imdb_id}` en U-Box...")

    ok_count = 0
    errors = []
    async with publish_lock:
        for idx, it in enumerate(items, start=1):
            meta = {"imdb_id": imdb_id, "season": it["season"], "episode": it["episode"]}
            ok, msg_txt = await _publish_payload_unlocked(chat_id, it["msg_id"], meta, tier)
            if ok:
                ok_count += 1
            else:
                errors.append(f"T{it['season']:02d}E{it['episode']:02d}: {msg_txt}")

            if idx % 3 == 0 and idx < total:
                try:
                    await status_msg.edit(
                        f"⏳ Publicando **{idx}/{total}** episodios de `{imdb_id}` en U-Box..."
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.5)

    summary = (
        f"✅ **Lote de serie finalizado**\n"
        f"• IMDb: `{imdb_id}` | Plan: `{tier}`\n"
        f"• Publicados: **{ok_count}/{total}**"
    )
    if errors:
        summary += "\n\n⚠️ **Errores:**\n" + "\n".join(errors[:5])
    await status_msg.edit(summary)


@client.on(events.CallbackQuery)
async def _handle_callbacks(event):
    if not _is_allowed_chat(event.chat_id):
        await event.answer("Canal no autorizado", alert=True)
        return

    data = event.data.decode("utf-8", errors="ignore")
    parts = data.split(":")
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
                "• Si tus archivos ya tienen `S01E01` en el nombre, solo envía el IMDb (ej. `tt0903747`).\n"
                "• Si NO tienen número, indica desde cuál empezar (ej. `tt0903747 S01E01`) y el bot los numera en orden."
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    for idx, (tg_client, token) in enumerate(stream_pool):
        try:
            await tg_client.start(bot_token=token)
            print(f"[BOOT] Stream bot #{idx} conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Stream bot #{idx} falló: {exc}", flush=True)

    if backup_client:
        try:
            await backup_client.start(bot_token=BACKUP_BOT_TOKEN)
            print("[BOOT] Bot de respaldo independiente conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Bot de respaldo falló: {exc}", flush=True)

    active = sum(1 for c, _ in stream_pool if c.is_connected())
    print(f"[BOOT] U-Box Stream Bridge iniciado ({active}/{len(stream_pool)} bots activos)", flush=True)
    yield
    if backup_client:
        await backup_client.disconnect()
    for tg_client, _ in stream_pool:
        if tg_client.is_connected():
            await tg_client.disconnect()


app = FastAPI(title="U-Box Stream Bridge", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)


def verify_token(token: str | None, request: Request):
    provided = token or request.headers.get("X-Stream-Token", "")
    if not provided or not hmac.compare_digest(provided, STREAM_SECRET):
        raise HTTPException(status_code=403, detail="Token inválido")


async def get_cached_message(bot_idx: int, tg_client: TelegramClient, chat_id: int, message_id: int):
    key = (bot_idx, chat_id, message_id)
    now = time.monotonic()

    if len(message_cache) > 500:
        expired = [k for k, (_, ts) in message_cache.items() if (now - ts) >= CACHE_TTL]
        for k in expired:
            message_cache.pop(k, None)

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
    return {
        "status": "ok",
        "connected": client.is_connected(),
        "pool_active": active_workers,
        "pool_total": len(stream_pool),
        "backup_bot": bool(backup_client and backup_client.is_connected()),
    }


@app.api_route("/stream/{chat_id}/{message_id}", methods=["GET", "HEAD"])
async def stream_video(
    chat_id: int,
    message_id: int,
    request: Request,
    token: str | None = Query(default=None),
):
    verify_token(token, request)

    if ALLOWED_CHAT_ID and str(chat_id) != ALLOWED_CHAT_ID:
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
        aligned_offset = (start // CHUNK_SIZE) * CHUNK_SIZE
        skip = start - aligned_offset
        remaining = content_length

        async for chunk in tg_client.iter_download(
            msg.media,
            offset=aligned_offset,
            request_size=CHUNK_SIZE,
        ):
            if skip > 0:
                chunk = chunk[skip:]
                skip = 0
            if not chunk:
                continue
            if len(chunk) > remaining:
                yield chunk[:remaining]
                break
            yield chunk
            remaining -= len(chunk)
            if remaining <= 0:
                break

    return StreamingResponse(
        video_generator(),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )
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

IMDB_RE = re.compile(r"(tt\d{6,10})", re.IGNORECASE)
EPISODE_RE = re.compile(r"[ST](\d{1,2})\s*E(\d{1,3})", re.IGNORECASE)
TIER_RE = re.compile(r"\b(free|medium|premium)\b", re.IGNORECASE)

client = TelegramClient(MemorySession(), API_ID, API_HASH)
backup_client = TelegramClient(MemorySession(), API_ID, API_HASH) if BACKUP_BOT_TOKEN else None

# Pool de bots para streaming: bot principal (#0) + todos los de EXTRA_BOT_TOKENS
stream_pool: list[tuple[TelegramClient, str]] = [(client, BOT_TOKEN)]
for _tok in EXTRA_BOT_TOKENS:
    stream_pool.append((TelegramClient(MemorySession(), API_ID, API_HASH), _tok))

_pool_index = 0
# Caché por (bot_idx, chat_id, message_id) porque cada bot tiene su propia referencia de archivo
message_cache: dict[tuple[int, int, int], tuple[object, float]] = {}

# Memoria temporal para flujo interactivo (por chat)
pending_videos: dict[int, int] = {}  # chat_id -> último message_id de video sin IMDb
pending_jobs: dict[tuple[int, int], dict] = {}  # (chat_id, msg_id) -> payload listo para publicar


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
        with urllib.request.urlopen(req, timeout=45) as resp:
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


def _extract_metadata(text: str) -> dict | None:
    imdb_match = IMDB_RE.search(text or "")
    if not imdb_match:
        return None

    data = {"imdb_id": imdb_match.group(1).lower()}
    ep_match = EPISODE_RE.search(text or "")
    if ep_match:
        data["season"] = int(ep_match.group(1))
        data["episode"] = int(ep_match.group(2))

    tier_match = TIER_RE.search(text or "")
    if tier_match:
        data["tier"] = tier_match.group(1).lower()

    return data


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


async def _send_to_backup(source_chat_id: int, source_msg_id: int, result: dict, tier: str) -> tuple[bool, str]:
    if not BACKUP_CHAT_ID:
        return False, "No configurado"

    tg_client = backup_client if backup_client else client
    try:
        backup_entity = await _resolve_chat_for(tg_client, int(BACKUP_CHAT_ID))
        source_entity = await _resolve_chat_for(tg_client, source_chat_id)
        src_msg = await tg_client.get_messages(source_entity, ids=source_msg_id)
        if not src_msg or not src_msg.media:
            return False, "No se pudo leer el video origen desde el bot de respaldo"

        title = result.get("title", "Sin título")
        year = result.get("year") or ""
        genres = ", ".join(result.get("genres") or [])
        synopsis = (result.get("synopsis") or "").strip()
        if len(synopsis) > 650:
            synopsis = synopsis[:647] + "..."
        imdb_id = result.get("imdb_id", "")
        poster_url = (result.get("poster_url") or "").strip()

        header = f"🎬 **{title}**" + (f" ({year})" if year else "")
        lines = [header]
        if genres:
            lines.append(f"🎭 **Géneros:** {genres}")
        lines.append(f"🏷️ **Plan:** `{tier}` | 🆔 `{imdb_id}`")
        if synopsis:
            lines.append(f"\n📝 {synopsis}")
        caption = "\n".join(lines)

        # 1. Publicar ficha con póster (o texto si no hay póster)
        if poster_url.startswith("http"):
            try:
                await tg_client.send_file(backup_entity, poster_url, caption=caption)
            except Exception:
                await tg_client.send_message(backup_entity, caption)
        else:
            await tg_client.send_message(backup_entity, caption)

        # 2. Copiar el video limpio debajo de la ficha
        video_caption = f"▶️ **{title}** | `{imdb_id}`"
        await tg_client.send_file(backup_entity, src_msg.media, caption=video_caption)
        print(f"[BACKUP OK] {title} copiado a {BACKUP_CHAT_ID}", flush=True)
        return True, "Respaldado en canal secundario"
    except Exception as exc:
        print(f"[BACKUP ERROR] {exc}", flush=True)
        return False, str(exc)


async def _publish_payload(chat_id: int, msg_id: int, meta: dict, tier: str) -> str:
    if not UBOX_API_URL:
        return "❌ Falta configurar la variable `UBOX_API_URL` en Render."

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
        return f"❌ **Error en U-Box ({status_code})**\n{result.get('error', 'Error desconocido')}"

    backup_line = ""
    if BACKUP_CHAT_ID:
        ok_bk, bk_msg = await _send_to_backup(chat_id, msg_id, result, tier)
        backup_line = f"\n💾 Respaldo: {'✅ OK' if ok_bk else f'⚠️ {bk_msg}'}"

    return (
        f"✅ **Publicado en U-Box**\n"
        f"🎬 {result.get('title')}\n"
        f"🏷️ Plan: `{tier}`\n"
        f"🆔 Msg ID: `{msg_id}`"
        f"{backup_line}"
    )


def _tier_buttons(msg_id: int):
    return [
        [
            Button.inline("🆓 Unefista (Free)", data=f"pub:{msg_id}:free".encode()),
            Button.inline("🎬 Cinéfilo (Medium)", data=f"pub:{msg_id}:medium".encode()),
        ],
        [
            Button.inline("👑 Zerpanito (Premium)", data=f"pub:{msg_id}:premium".encode()),
            Button.inline("❌ Cancelar", data=f"cancel:{msg_id}".encode()),
        ],
    ]


@client.on(events.NewMessage(pattern=r"^/help(@\w+)?$"))
async def _cmd_help(event):
    if not _is_allowed_chat(event.chat_id):
        return
    help_text = (
        "🎬 **U-Box Streamer — Ayuda**\n\n"
        "**1. Subir todo junto:**\n"
        "Envía el video con el enlace o código IMDb en el texto.\n"
        "• Película: `https://www.imdb.com/title/tt21357150/`\n"
        "• Episodio: `tt0903747 S01E01`\n"
        "• Publicación directa sin botones: `tt21357150 free` (o `medium` / `premium`)\n\n"
        "**2. Subir por separado:**\n"
        "Primero envía el video solo. Luego envía el enlace de IMDb en el siguiente mensaje "
        "(o responde a cualquier video anterior con el enlace de IMDb).\n\n"
        "**Comandos:**\n"
        "• `/help` — Muestra esta guía\n"
        "• `/status` — Verifica la conexión con U-Box, respaldo y pool de bots"
    )
    await event.reply(help_text)


@client.on(events.NewMessage(pattern=r"^/status(@\w+)?$"))
async def _cmd_status(event):
    if not _is_allowed_chat(event.chat_id):
        return
    active_workers = sum(1 for c, _ in stream_pool if c.is_connected())
    bk_bot_status = "✅ Bot independiente activo" if (backup_client and backup_client.is_connected()) else "Mismo bot principal"
    status_text = (
        "📡 **Estado de U-Box Bridge**\n"
        f"• Chat ID actual: `{event.chat_id}`\n"
        f"• ALLOWED_CHAT_ID: `{ALLOWED_CHAT_ID or 'No restringido'}`\n"
        f"• UBOX_API_URL: `{UBOX_API_URL or '❌ NO CONFIGURADA'}`\n"
        f"• BACKUP_CHAT_ID: `{BACKUP_CHAT_ID or 'No configurado'}`\n"
        f"• Bot de respaldo: {bk_bot_status}\n"
        f"• Pool de streaming: `{active_workers}/{len(stream_pool)}` bots activos\n"
        f"• Video en espera: `{pending_videos.get(event.chat_id, 'Ninguno')}`"
    )
    await event.reply(status_text)


@client.on(events.NewMessage)
@client.on(events.MessageEdited)
async def _handle_channel_updates(event):
    msg = event.message
    text = (event.raw_text or "").strip()

    if text.startswith("/help") or text.startswith("/status"):
        return

    print(
        f"[TG] chat_id={event.chat_id} msg_id={getattr(msg, 'id', None)} "
        f"has_file={bool(msg and msg.file)} text={text[:60]!r}",
        flush=True,
    )

    if not _is_allowed_chat(event.chat_id):
        print(f"[INGEST SKIP] chat_id {event.chat_id} != ALLOWED_CHAT_ID ({ALLOWED_CHAT_ID})", flush=True)
        return

    meta = _extract_metadata(text)

    # Caso 1: Llega un video
    if msg and msg.file:
        if not meta:
            pending_videos[event.chat_id] = msg.id
            await event.reply(
                f"🎬 Video detectado (ID `{msg.id}`).\n"
                "Envía ahora el **enlace o código de IMDb** (ej. `tt21357150` o `tt0903747 S01E01`) "
                "para vincularlo y elegir el plan."
            )
            return

        # Video + IMDb juntos
        if "tier" in meta:
            res_text = await _publish_payload(event.chat_id, msg.id, meta, meta["tier"])
            await event.reply(res_text)
            return

        pending_jobs[(event.chat_id, msg.id)] = meta
        ep_info = f" (T{meta['season']}E{meta['episode']})" if "season" in meta else ""
        await event.reply(
            f"🎬 **Listo para publicar**\n"
            f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
            f"• Video ID: `{msg.id}`\n\n"
            "Elige el plan para publicarlo en U-Box:",
            buttons=_tier_buttons(msg.id),
        )
        return

    # Caso 2: Llega solo texto con enlace/código IMDb (por separado)
    if meta:
        target_msg_id = None

        # Si respondió a un mensaje anterior con video, usamos ese video
        if event.is_reply:
            replied = await event.get_reply_message()
            if replied and replied.file:
                target_msg_id = replied.id

        # Si no es respuesta, usamos el último video subido en espera
        if not target_msg_id:
            target_msg_id = pending_videos.pop(event.chat_id, None)

        if not target_msg_id:
            await event.reply(
                "⚠️ Detecté el IMDb `" + meta["imdb_id"] + "`, pero no hay ningún video en espera.\n"
                "Sube primero el video o responde directamente al mensaje del video con el enlace de IMDb."
            )
            return

        if "tier" in meta:
            res_text = await _publish_payload(event.chat_id, target_msg_id, meta, meta["tier"])
            await event.reply(res_text)
            return

        pending_jobs[(event.chat_id, target_msg_id)] = meta
        ep_info = f" (T{meta['season']}E{meta['episode']})" if "season" in meta else ""
        await event.reply(
            f"🔗 **Video vinculado**\n"
            f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
            f"• Video ID: `{target_msg_id}`\n\n"
            "Elige el plan para publicarlo en U-Box:",
            buttons=_tier_buttons(target_msg_id),
        )


@client.on(events.CallbackQuery)
async def _handle_callbacks(event):
    if not _is_allowed_chat(event.chat_id):
        await event.answer("Canal no autorizado", alert=True)
        return

    data = event.data.decode("utf-8", errors="ignore")
    parts = data.split(":")
    action = parts[0]

    if action == "cancel" and len(parts) == 2:
        msg_id = int(parts[1])
        pending_jobs.pop((event.chat_id, msg_id), None)
        await event.edit("❌ Publicación cancelada.")
        await event.answer("Cancelado")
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
        res_text = await _publish_payload(event.chat_id, msg_id, meta, tier)
        await event.edit(res_text)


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

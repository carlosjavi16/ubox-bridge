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
from telethon import TelegramClient, events, utils
from telethon.sessions import MemorySession
from telethon.tl.functions.channels import GetChannelsRequest
from telethon.tl.types import InputChannel

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
STREAM_SECRET = os.environ["STREAM_SECRET"]
ALLOWED_CHAT_ID = os.environ.get("ALLOWED_CHAT_ID", "").strip()
UBOX_API_URL = os.environ.get("UBOX_API_URL", "").strip().rstrip("/")

CHUNK_SIZE = 512 * 1024  # 512 KiB (múltiplo exacto de 4096 bytes)
CACHE_TTL = 900  # 15 minutos

IMDB_RE = re.compile(r"(tt\d{6,10})", re.IGNORECASE)
EPISODE_RE = re.compile(r"[ST](\d{1,2})\s*E(\d{1,3})", re.IGNORECASE)
TIER_RE = re.compile(r"\b(free|medium|premium)\b", re.IGNORECASE)

client = TelegramClient(MemorySession(), API_ID, API_HASH)
message_cache: dict[tuple[int, int], tuple[object, float]] = {}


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


@client.on(events.NewMessage)
async def _handle_channel_updates(event):
    # Siempre permite que Telethon registre el access_hash de canales nuevos
    if not UBOX_API_URL:
        return

    if ALLOWED_CHAT_ID and str(event.chat_id) != ALLOWED_CHAT_ID:
        return

    msg = event.message
    if not msg or not msg.file:
        return

    text = event.raw_text or ""
    imdb_match = IMDB_RE.search(text)
    if not imdb_match:
        return

    payload = {
        "imdb_id": imdb_match.group(1).lower(),
        "telegram_chat_id": event.chat_id,
        "telegram_message_id": msg.id,
    }

    ep_match = EPISODE_RE.search(text)
    if ep_match:
        payload["season"] = int(ep_match.group(1))
        payload["episode"] = int(ep_match.group(2))

    tier_match = TIER_RE.search(text)
    if tier_match:
        payload["tier"] = tier_match.group(1).lower()

    status_code, result = await asyncio.to_thread(_post_ingest_sync, payload)
    print(f"[INGEST] msg={msg.id} imdb={payload['imdb_id']} -> HTTP {status_code}: {result}")

    try:
        if result.get("ok"):
            await event.reply(f"✅ Publicado en U-Box: {result.get('title')}")
        else:
            await event.reply(f"❌ Error en U-Box ({status_code}): {result.get('error', 'Error desconocido')}")
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    await client.start(bot_token=BOT_TOKEN)
    yield
    await client.disconnect()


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


async def resolve_chat(chat_id: int):
    try:
        return await client.get_input_entity(chat_id)
    except ValueError:
        real_id, _ = utils.resolve_id(chat_id)
        try:
            res = await client(GetChannelsRequest([InputChannel(real_id, 0)]))
            if res.chats:
                return await client.get_input_entity(res.chats[0])
        except Exception:
            pass
        raise HTTPException(
            status_code=404,
            detail="Canal aún no en caché. Envía un mensaje corto en tu canal de Telegram y recarga.",
        )


async def get_cached_message(chat_id: int, message_id: int):
    key = (chat_id, message_id)
    now = time.monotonic()
    cached = message_cache.get(key)
    if cached and (now - cached[1]) < CACHE_TTL:
        return cached[0]

    entity = await resolve_chat(chat_id)
    msg = await client.get_messages(entity, ids=message_id)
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
    return {"status": "ok", "connected": client.is_connected()}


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

    msg = await get_cached_message(chat_id, message_id)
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

        async for chunk in client.iter_download(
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

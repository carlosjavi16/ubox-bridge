import asyncio
import hashlib
import hmac
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from telethon import Button, TelegramClient
from telethon.errors import FileReferenceExpiredError, FloodWaitError

import config
import publishing
import state
import utils

router = APIRouter()


# =========================================================
# AUTENTICACIÓN DE TOKENS
# =========================================================
def verify_token(token: str | None, request: Request):
    provided = token or request.headers.get("X-Stream-Token") or request.headers.get("X-Stream-Secret") or ""
    if not provided or not hmac.compare_digest(provided, config.STREAM_SECRET):
        raise HTTPException(status_code=403, detail="Token inválido")


def verify_stream_token(token: str | None, chat_id: int, message_id: int, request: Request):
    provided = (
        token or request.headers.get("X-Stream-Token") or request.headers.get("X-Stream-Secret") or ""
    ).strip()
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
        expected_sig = hmac.new(
            config.STREAM_SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(sig, expected_sig):
            return
        raise HTTPException(status_code=403, detail="Token inválido")

    if not config.REQUIRE_SIGNED_STREAM and hmac.compare_digest(provided, config.STREAM_SECRET):
        return
    raise HTTPException(status_code=403, detail="Token inválido")


# =========================================================
# ENDPOINTS PARA EL WORKER DE COLAB (/worker/*)
# =========================================================
@router.post("/worker/heartbeat")
async def worker_heartbeat(request: Request, token: str | None = Query(default=None)):
    verify_token(token, request)
    state.touch_worker_seen()
    queued = sum(1 for j in state.conversion_jobs.values() if j["status"] == "queued")
    return {"ok": True, "queued": queued}


@router.get("/worker/next")
async def worker_next(
    request: Request,
    token: str | None = Query(default=None),
    reset_stale: int = Query(default=0),
):
    verify_token(token, request)
    now = state.touch_worker_seen()

    async with state.worker_lock:
        for j in state.conversion_jobs.values():
            if j["status"] == "processing" and not j["cancelled"]:
                if reset_stale or (now - j["updated_at"]) > config.JOB_STALE_SECONDS:
                    j["status"] = "queued"
                    j["updated_at"] = now

        for jid in state.conversion_order:
            j = state.conversion_jobs.get(jid)
            if j and j["status"] == "queued" and not j["cancelled"]:
                j["status"] = "processing"
                j["updated_at"] = now
                if state.control_bot and state.control_bot.is_connected():
                    try:
                        await state.control_bot.edit_message(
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


@router.post("/worker/progress/{job_id}")
async def worker_progress(job_id: str, request: Request, token: str | None = Query(default=None)):
    verify_token(token, request)
    state.touch_worker_seen()
    body = await request.json()
    text = str(body.get("text") or "").strip()

    j = state.conversion_jobs.get(job_id)
    if not j:
        return {"ok": False, "cancel": True}
    j["updated_at"] = time.monotonic()

    if text and state.control_bot and state.control_bot.is_connected() and not j["cancelled"]:
        try:
            await state.control_bot.edit_message(
                j["chat_id"],
                j["status_msg_id"],
                text,
                buttons=[[Button.inline("🛑 Cancelar trabajo", data=f"wjob:cancel:{job_id}".encode())]],
            )
        except Exception:
            pass
    return {"ok": True, "cancel": bool(j["cancelled"])}


@router.post("/worker/complete/{job_id}")
async def worker_complete(job_id: str, request: Request, token: str | None = Query(default=None)):
    verify_token(token, request)
    state.touch_worker_seen()
    body = await request.json()
    uploaded = body.get("uploaded") or []

    j = state.conversion_jobs.get(job_id)
    if not j:
        return {"ok": False, "error": "Job no encontrado"}

    j["status"] = "done"
    j["updated_at"] = time.monotonic()
    asyncio.create_task(publishing.cleanup_staged_messages(j.get("cleanup_msg_ids") or []))

    if not uploaded:
        if state.control_bot and state.control_bot.is_connected():
            await state.control_bot.edit_message(
                j["chat_id"], j["status_msg_id"], f"⚠️ `#{job_id}` terminó sin videos subidos."
            )
        return {"ok": True}

    if j.get("imdb_id") and j.get("tier") in ("free", "medium", "premium"):
        if state.control_bot and state.control_bot.is_connected():
            try:
                await state.control_bot.edit_message(
                    j["chat_id"],
                    j["status_msg_id"],
                    f"📡 **Conversión lista (`{j['label']}`). Publicando en U-Box...**",
                )
            except Exception:
                pass
        summary = await publishing.publish_items_internal(
            j["dest_chat_id"],
            j["imdb_id"],
            j["tier"],
            uploaded,
            progress_cb=(
                (lambda txt: state.control_bot.edit_message(j["chat_id"], j["status_msg_id"], txt))
                if (state.control_bot and state.control_bot.is_connected())
                else None
            ),
        )
        if state.control_bot and state.control_bot.is_connected():
            try:
                await state.control_bot.edit_message(j["chat_id"], j["status_msg_id"], summary)
            except Exception:
                await state.control_bot.send_message(j["chat_id"], summary)
    else:
        if state.control_bot and state.control_bot.is_connected():
            if len(uploaded) > 1:
                first_ep = (
                    utils.format_ep_code(uploaded[0].get("s"), uploaded[0].get("e"))
                    if uploaded[0].get("e")
                    else None
                )
                await state.control_bot.edit_message(
                    j["chat_id"], j["status_msg_id"], f"✅ **{j['label']} convertido y subido.**"
                )
                await utils.send_series_copy_prompt(
                    j["chat_id"], j["label"], len(uploaded), j.get("imdb_id"), first_ep
                )
            else:
                await state.control_bot.edit_message(
                    j["chat_id"],
                    j["status_msg_id"],
                    f"✅ **Convertido y enviado a `{j['dest_chat_id']}`:** `{j['label']}`.\n👉 Ve al canal para elegir el plan.",
                )

    remaining = sum(1 for x in state.conversion_jobs.values() if x["status"] in ("queued", "processing"))
    if remaining == 0 and state.control_bot and state.control_bot.is_connected():
        await state.control_bot.send_message(
            j["chat_id"],
            "✅ **Cola de conversión MKV/AVI vacía.** Ya puedes apagar Colab cuando quieras.",
        )

    return {"ok": True, "remaining": remaining}


@router.post("/worker/fail/{job_id}")
async def worker_fail(job_id: str, request: Request, token: str | None = Query(default=None)):
    verify_token(token, request)
    state.touch_worker_seen()
    body = await request.json()
    err = str(body.get("error") or "Error desconocido")
    was_cancelled = bool(body.get("cancelled"))

    j = state.conversion_jobs.get(job_id)
    if j:
        j["status"] = "cancelled" if was_cancelled else "failed"
        j["updated_at"] = time.monotonic()
        asyncio.create_task(publishing.cleanup_staged_messages(j.get("cleanup_msg_ids") or []))
        if state.control_bot and state.control_bot.is_connected():
            msg = (
                f"🛑 **Trabajo `#{job_id}` cancelado.**"
                if was_cancelled
                else f"❌ **Falló conversión `#{job_id}` ({j['label']}):**\n`{err[:400]}`"
            )
            try:
                await state.control_bot.edit_message(j["chat_id"], j["status_msg_id"], msg)
            except Exception:
                await state.control_bot.send_message(j["chat_id"], msg)
    return {"ok": True}


# =========================================================
# STREAMING HTTP Y HEALTHCHECK
# =========================================================
async def get_cached_message(
    bot_idx: int,
    tg_client: TelegramClient,
    chat_id: int,
    message_id: int,
    force_refresh: bool = False,
):
    key = (bot_idx, chat_id, message_id)
    now = time.monotonic()

    if len(state.message_cache) > 500:
        expired = [k for k, (_, ts) in state.message_cache.items() if (now - ts) >= config.CACHE_TTL]
        for k in expired:
            state.message_cache.pop(k, None)

    if not force_refresh:
        cached = state.message_cache.get(key)
        if cached and (now - cached[1]) < config.CACHE_TTL:
            return cached[0]

    entity = await utils.resolve_chat_for(tg_client, chat_id)
    msg = await tg_client.get_messages(entity, ids=message_id)
    if not msg or not msg.file:
        raise HTTPException(status_code=404, detail="Video no encontrado en Telegram")

    state.message_cache[key] = (msg, now)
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


@router.get("/health")
async def health():
    active_workers = sum(1 for c, _ in state.stream_pool if c.is_connected())
    pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return {
        "status": "ok",
        "connected": state.client.is_connected(),
        "pool_active": active_workers,
        "pool_total": len(state.stream_pool),
        "backup_bot": bool(state.backup_client and state.backup_client.is_connected()),
        "control_bot": bool(state.control_bot and state.control_bot.is_connected()),
        "user_client": bool(state.user_client and state.user_client.is_connected()),
        "colab_worker_online": state.worker_is_online(),
        "pending_conversions": pending_conv,
        "tmdb_enabled": bool(config.TMDB_API_KEY),
        "metadata_cache_entries": len(state.metadata_cache),
    }


@router.api_route("/stream/{chat_id}/{message_id}", methods=["GET", "HEAD"])
async def stream_video(
    chat_id: int,
    message_id: int,
    request: Request,
    token: str | None = Query(default=None),
):
    verify_stream_token(token, chat_id, message_id, request)

    if not utils.is_allowed_chat(chat_id):
        raise HTTPException(status_code=403, detail="Canal no autorizado")

    bot_idx, tg_client = state.next_stream_client()
    msg = None
    last_exc: Exception | None = None
    tried: set[int] = set()
    candidates = [(bot_idx, tg_client)] + [
        (idx, c) for idx, (c, _) in enumerate(state.stream_pool) if c.is_connected() and idx != bot_idx
    ]
    for cand_idx, cand_client in candidates:
        if cand_idx in tried:
            continue
        tried.add(cand_idx)
        try:
            msg = await get_cached_message(cand_idx, cand_client, chat_id, message_id)
            bot_idx, tg_client = cand_idx, cand_client
            break
        except HTTPException as exc:
            last_exc = exc
            if exc.status_code != 404:
                raise
        except Exception as exc:
            last_exc = exc

    if msg is None:
        if isinstance(last_exc, HTTPException):
            raise last_exc
        raise HTTPException(status_code=503, detail=f"No se pudo leer el video desde el pool: {last_exc}")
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
            aligned_offset = (cur_pos // config.CHUNK_SIZE) * config.CHUNK_SIZE
            skip = cur_pos - aligned_offset
            remaining = content_length - sent

            try:
                async for chunk in cur_client.iter_download(
                    cur_msg.media,
                    offset=aligned_offset,
                    request_size=config.CHUNK_SIZE,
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
                state.message_cache.pop((cur_idx, chat_id, message_id), None)
                cur_msg = await get_cached_message(cur_idx, cur_client, chat_id, message_id, force_refresh=True)
            except FloodWaitError as fw:
                if retries >= 2 or fw.seconds > 10:
                    raise
                retries += 1
                if len(state.stream_pool) > 1:
                    cur_idx, cur_client = state.next_stream_client()
                    cur_msg = await get_cached_message(cur_idx, cur_client, chat_id, message_id, force_refresh=True)
                else:
                    await asyncio.sleep(min(fw.seconds, 5))

    return StreamingResponse(
        video_generator(),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )
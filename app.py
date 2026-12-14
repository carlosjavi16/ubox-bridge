import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import channel_bot
import config
import control_bot
import state
import streaming
import utils

# =========================================================
# REGISTRO DE HANDLERS DE TELEGRAM
# =========================================================
channel_bot.register_channel_handlers(state.client)
if state.control_bot is not None:
    control_bot.register_control_handlers(state.control_bot)


# =========================================================
# CICLO DE VIDA (ARRANQUE Y APAGADO LIMPIO)
# =========================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    state.load_channels_cfg()

    for idx, (tg_client, token) in enumerate(state.stream_pool):
        try:
            await tg_client.start(bot_token=token)
            print(f"[BOOT] Stream bot #{idx} conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Stream bot #{idx} falló: {exc}", flush=True)

    if state.backup_client:
        try:
            await state.backup_client.start(bot_token=config.BACKUP_BOT_TOKEN)
            print("[BOOT] Bot de respaldo conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Bot de respaldo falló: {exc}", flush=True)

    if state.user_client:
        try:
            await state.user_client.connect()
            if await state.user_client.is_user_authorized():
                added = await utils.sync_search_channels()
                print(
                    f"[BOOT] user_client conectado ({len(state.SEARCH_CHANNELS)} canales, +{len(added)} nuevos)",
                    flush=True,
                )
            else:
                print("[BOOT ERROR] USER_SESSION_STRING no autorizado o expirado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] user_client falló: {exc}", flush=True)

    if state.control_bot:
        try:
            await state.control_bot.start(bot_token=config.CONTROL_BOT_TOKEN)
            print("[BOOT] Control Bot 24/7 conectado", flush=True)
        except Exception as exc:
            print(f"[BOOT ERROR] Control Bot falló: {exc}", flush=True)

    active = sum(1 for c, _ in state.stream_pool if c.is_connected())
    meta_mode = "TMDB + TVMaze" if config.TMDB_API_KEY else "TVMaze + IMDb + Wikidata"
    print(
        f"[BOOT] U-Box Stream Bridge iniciado ({active}/{len(state.stream_pool)} stream bots | metadatos: {meta_mode})",
        flush=True,
    )
    asyncio.create_task(utils.warmup_configured_channels())
    yield

    if state.control_bot and state.control_bot.is_connected():
        await state.control_bot.disconnect()
    if state.user_client and state.user_client.is_connected():
        await state.user_client.disconnect()
    if state.backup_client and state.backup_client.is_connected():
        await state.backup_client.disconnect()
    for tg_client, _ in state.stream_pool:
        if tg_client.is_connected():
            await tg_client.disconnect()


# =========================================================
# APLICACIÓN FASTAPI
# =========================================================
app = FastAPI(title="U-Box Stream Bridge + 24/7 Control Bot", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ALLOWED_ORIGINS or ["*"],
    allow_methods=["GET", "HEAD", "POST", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(streaming.router)
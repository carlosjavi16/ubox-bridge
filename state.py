import asyncio
import json
import os
import time

from telethon import TelegramClient
from telethon.sessions import MemorySession, StringSession

import config

# =========================================================
# CLIENTES DE TELEGRAM
# =========================================================
client = TelegramClient(MemorySession(), config.API_ID, config.API_HASH)
backup_client = (
    TelegramClient(MemorySession(), config.API_ID, config.API_HASH)
    if config.BACKUP_BOT_TOKEN
    else None
)
control_bot = (
    TelegramClient(MemorySession(), config.API_ID, config.API_HASH)
    if config.CONTROL_BOT_TOKEN
    else None
)
user_client = (
    TelegramClient(StringSession(config.USER_SESSION_STRING), config.API_ID, config.API_HASH)
    if config.USER_SESSION_STRING
    else None
)

stream_pool: list[tuple[TelegramClient, str]] = [(client, config.BOT_TOKEN)]
for _tok in config.EXTRA_BOT_TOKENS:
    stream_pool.append((TelegramClient(MemorySession(), config.API_ID, config.API_HASH), _tok))

# Estado escalar mutable (evita problemas de referencias desactualizadas entre módulos)
runtime: dict[str, float | int] = {
    "pool_index": 0,
    "worker_last_seen": 0.0,
}

# =========================================================
# LOCKS Y CACHÉS COMPARTIDAS
# =========================================================
publish_lock = asyncio.Lock()
net_lock = asyncio.Lock()
worker_lock = asyncio.Lock()
iptv_check_lock = asyncio.Lock()

message_cache: dict[tuple[int, int, int], tuple[object, float]] = {}
metadata_cache: dict[str, tuple[dict, float]] = {}

# =========================================================
# ESTADO DEL MÓDULO IPTV
# =========================================================
iptv_check_state: dict[str, object] = {
    "running": False,
    "mode": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "cancel_requested": False,
    "last_summary": "",
}

# =========================================================
# ESTADO DEL BRIDGE DEL CANAL DESTINO
# =========================================================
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
SEARCH_CHANNELS: list[int] = list(config.DEFAULT_SEARCH_CHANNELS)
IGNORED_CHANNELS: set[int] = set(config.DEFAULT_IGNORED_CHANNELS)
channel_names: dict[int, str] = {}

chat_lang_pref: dict[int, str] = {}
control_chat_state: dict[int, str] = {}
control_incoming_burst: dict[int, list[dict]] = {}
control_burst_timers: dict[int, asyncio.Task] = {}
control_pending_burst_items: dict[int, list[dict]] = {}
control_pending_single_upload: dict[int, dict] = {}
control_pending_series_plan: dict[int, dict] = {}
control_imdb_batches: dict[int, dict] = {}
pending_search_results: dict[str, dict] = {}
pending_series_search: dict[str, dict] = {}
pending_manual_prompts: dict[str, dict] = {}
pending_cuevana_search: dict[str, dict] = {}
pending_cuevana_servers: dict[str, dict] = {}
control_pending_manual_search: dict[int, dict] = {}
pending_confirmations: dict[str, dict] = {}
pending_copy_helpers: dict[str, str] = {}
delivered_records: list[dict] = []

conversion_jobs: dict[str, dict] = {}
conversion_order: list[str] = []


# =========================================================
# HELPERS DE ESTADO GLOBAL
# =========================================================
def touch_worker_seen() -> float:
    now = time.monotonic()
    runtime["worker_last_seen"] = now
    return now


def worker_is_online() -> bool:
    last = float(runtime["worker_last_seen"])
    return last > 0 and (time.monotonic() - last) <= config.WORKER_ONLINE_WINDOW


def next_stream_client() -> tuple[int, TelegramClient]:
    connected = [(idx, c) for idx, (c, _) in enumerate(stream_pool) if c.is_connected()]
    if not connected:
        return 0, client
    idx = int(runtime["pool_index"])
    choice = connected[idx % len(connected)]
    runtime["pool_index"] = (idx + 1) % len(connected)
    return choice


def save_channels_cfg():
    data = {
        "active": list(dict.fromkeys(SEARCH_CHANNELS)),
        "ignored": sorted(IGNORED_CHANNELS),
        "names": {str(k): v for k, v in channel_names.items()},
    }
    try:
        with open(config.CHANNELS_CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_channels_cfg():
    if os.path.exists(config.CHANNELS_CFG_PATH):
        try:
            with open(config.CHANNELS_CFG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_ign = {int(x) for x in data.get("ignored", [])}
            IGNORED_CHANNELS.clear()
            IGNORED_CHANNELS.update(set(config.DEFAULT_IGNORED_CHANNELS) | loaded_ign)

            loaded_act = [int(x) for x in data.get("active", []) if int(x) not in IGNORED_CHANNELS]
            for cid in config.DEFAULT_SEARCH_CHANNELS:
                if cid not in IGNORED_CHANNELS and cid not in loaded_act:
                    loaded_act.append(cid)

            SEARCH_CHANNELS[:] = [c for c in dict.fromkeys(loaded_act) if c != config.DEST_CHAT_ID]
            for k, v in (data.get("names") or {}).items():
                try:
                    channel_names[int(k)] = str(v)
                except ValueError:
                    pass
            return
        except Exception:
            pass

    SEARCH_CHANNELS[:] = [
        c for c in config.DEFAULT_SEARCH_CHANNELS
        if c not in IGNORED_CHANNELS and c != config.DEST_CHAT_ID
    ]

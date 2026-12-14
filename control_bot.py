import asyncio
import html
import os
import re
import time
import urllib.parse
import urllib.request
import uuid

from telethon import Button, TelegramClient, events, utils as tg_utils

import config
import imdb_batch
import iptv_engine
import metadata_engine
import publishing
import search_engine
import state
import utils

_pending_filter_input: dict[int, str] = {}
PACKS_PER_PAGE = 3
CUEVANA_BASE_URL = os.environ.get("CUEVANA_BASE_URL", "https://cuevana3n.pro").strip().rstrip("/")


def _cuevana_fetch_html_sync(url: str, referer: str | None = None) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _cuevana_search_sync(query: str) -> list[dict]:
    search_url = f"{CUEVANA_BASE_URL}/explorar?s={urllib.parse.quote_plus(query)}"
    page = _cuevana_fetch_html_sync(search_url)
    items = []
    seen = set()
    pattern = re.compile(
        r'<div class="movie-item">\s*<a href="(https?://[^"]+/(pelicula|serie)/[^"]+)"[^>]*>.*?'
        r'(?:<span class="year[^"]*">(\d{4})</span>.*?)?'
        r'<div class="item-detail"><p>([^<]+)</p>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in pattern.finditer(page):
        url, kind, year, title = m.group(1), m.group(2).lower(), m.group(3) or "", html.unescape(m.group(4)).strip()
        if url in seen:
            continue
        seen.add(url)
        items.append({"url": url, "kind": kind, "year": year, "title": title})
        if len(items) >= 5:
            break
    return items


def _cuevana_servers_sync(page_url: str) -> tuple[str, list[dict]]:
    page = _cuevana_fetch_html_sync(page_url, referer=CUEVANA_BASE_URL)
    m_title = re.search(r"<h1[^>]*>([^<]+)</h1>", page, re.IGNORECASE)
    title = html.unescape(m_title.group(1)).strip() if m_title else page_url.rsplit("/", 1)[-1]
    servers = []
    tab_re = re.compile(
        r'<li class="tab-video-item">.*?<div class="tab-item-name">\s*([^<\n]+).*?<ul>(.*?)</ul>',
        re.IGNORECASE | re.DOTALL,
    )
    srv_re = re.compile(
        r'<li[^>]+data-server="([^"]+)"[^>]*>\s*<span>([^<]+)</span>',
        re.IGNORECASE | re.DOTALL,
    )
    for tm in tab_re.finditer(page):
        lang = html.unescape(re.sub(r"\s+", " ", tm.group(1))).strip()
        ul_html = tm.group(2)
        for sm in srv_re.finditer(ul_html):
            srv_url = html.unescape(sm.group(1)).strip()
            srv_name = html.unescape(sm.group(2)).strip()
            if srv_url:
                servers.append({"lang": lang, "server": srv_name, "url": srv_url})
    return title, servers


async def _run_cuevana_search_flow(event, query: str, imdb_id: str | None = None, edit_msg=None):
    clean_imdb = utils.extract_clean_imdb(imdb_id)
    msg_box = edit_msg or await event.reply(f"🌐 Buscando **{query}** en Cuevana...")
    if edit_msg:
        await msg_box.edit(f"🌐 Buscando **{query}** en Cuevana...")
    try:
        results = await asyncio.to_thread(_cuevana_search_sync, query)
    except Exception as exc:
        await msg_box.edit(f"❌ Error consultando Cuevana: `{exc}`")
        return

    if not results:
        await msg_box.edit(f"😕 No encontré **{query}** en Cuevana.")
        return

    ctok = uuid.uuid4().hex[:8]
    state.pending_cuevana_search[ctok] = {
        "chat_id": event.chat_id,
        "imdb_id": clean_imdb,
        "items": results,
    }
    lines = [f"🌐 **Resultados en Cuevana para {query}**" + (f" (`{clean_imdb}`)" if clean_imdb else "") + "\n"]
    num_btns = []
    for idx, it in enumerate(results, start=1):
        kind_tag = "📺 Serie" if it["kind"] == "serie" else "🎬 Película"
        yr = f" ({it['year']})" if it["year"] else ""
        lines.append(f"**{idx}.** {kind_tag} **{it['title']}**{yr}")
        num_btns.append(Button.inline(str(idx), data=f"cue_pick:{ctok}:{idx - 1}".encode()))

    lines.append("\n👇 **Elige el número para ver idiomas y servidores:**")
    await msg_box.edit(
        "\n".join(lines),
        buttons=[num_btns, [Button.inline("❌ Cancelar", data=f"cue_pick:{ctok}:cancel".encode())]],
    )


# =========================================================
# HELPERS DEL MÓDULO IPTV
# =========================================================
def _is_http_url(value: str) -> bool:
    return (value or "").strip().lower().startswith(("http://", "https://"))


def _parse_addpack_arg(raw_arg: str) -> dict | None:
    text = (raw_arg or "").strip()
    if not text:
        return None

    if "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) == 2 and _is_http_url(parts[1]):
            return {"name": parts[0][:150], "default_category": "General", "m3u_url": parts[1][:1000]}
        if len(parts) >= 3:
            if _is_http_url(parts[2]):
                return {"name": parts[0][:150], "default_category": parts[1][:100], "m3u_url": parts[2][:1000]}
            if _is_http_url(parts[1]):
                return {"name": parts[0][:150], "default_category": parts[2][:100], "m3u_url": parts[1][:1000]}
        return None

    tokens = text.split()
    url_idx = next((i for i, tok in enumerate(tokens) if _is_http_url(tok)), None)
    if url_idx is None:
        return None
    m3u_url = tokens[url_idx][:1000]
    remaining = " ".join(tokens[:url_idx] + tokens[url_idx + 1 :]).strip()
    if not remaining:
        parsed = urllib.parse.urlparse(m3u_url)
        remaining = (parsed.netloc or "Pack IPTV")[:150]
    return {"name": remaining[:150], "default_category": "General", "m3u_url": m3u_url}


def _parse_addcanal_arg(raw_arg: str) -> tuple[str, dict] | None:
    text = (raw_arg or "").strip()
    if not text:
        return None

    if "\n" in text or "#EXTINF" in text.upper():
        return "bulk", {"text": text, "default_category": "General"}

    if "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) == 2 and _is_http_url(parts[1]):
            return "single", {
                "name": parts[0][:150],
                "category": "General",
                "stream_url": parts[1][:1000],
                "logo_url": "",
            }
        if len(parts) == 3:
            if _is_http_url(parts[2]):
                return "single", {
                    "name": parts[0][:150],
                    "category": parts[1][:100],
                    "stream_url": parts[2][:1000],
                    "logo_url": "",
                }
            if _is_http_url(parts[1]):
                return "single", {
                    "name": parts[0][:150],
                    "category": parts[2][:100],
                    "stream_url": parts[1][:1000],
                    "logo_url": "",
                }
        if len(parts) >= 4 and _is_http_url(parts[2]):
            return "single", {
                "name": parts[0][:150],
                "category": parts[1][:100],
                "stream_url": parts[2][:1000],
                "logo_url": parts[3][:500] if _is_http_url(parts[3]) else "",
            }
        return None

    tokens = text.split()
    url_idx = next((i for i, tok in enumerate(tokens) if _is_http_url(tok)), None)
    if url_idx is None:
        return None
    stream_url = tokens[url_idx][:1000]
    name = " ".join(tokens[:url_idx] + tokens[url_idx + 1 :]).strip()
    if not name:
        return None
    return "single", {
        "name": name[:150],
        "category": "General",
        "stream_url": stream_url,
        "logo_url": "",
    }


def _build_delete_iptv_payload(action: str, raw_arg: str, url_field: str) -> dict | None:
    arg = (raw_arg or "").strip()
    if not arg:
        return None
    if arg.isdigit():
        return {"action": action, "id": int(arg)}
    if _is_http_url(arg):
        return {"action": action, url_field: arg}
    return {"action": action, "name": arg}


async def _get_sender_label(event) -> str:
    try:
        sender = await event.get_sender()
        if sender:
            uname = getattr(sender, "username", None)
            if uname:
                return f"@{uname}"
            fname = getattr(sender, "first_name", None)
            if fname:
                return str(fname)[:80]
    except Exception:
        pass
    return "Telegram Bot"


def _iptv_panel_buttons() -> list:
    if state.iptv_check_state.get("running"):
        return [[Button.inline("🛑 Detener verificación en curso", data=b"iptv:stop")]]
    return [
        [
            Button.inline("🔍 Verificar (Incremental)", data=b"iptv:check:inc"),
            Button.inline("♻️ Verificar Full", data=b"iptv:check:full"),
        ],
        [Button.inline("🗑️ Vaciar caché IPTV", data=b"iptv:clear:ask")],
    ]


async def _send_iptv_overview(bot_cli: TelegramClient, chat_id: int, reply_to_event=None):
    code, data = await utils.post_iptv_async({"action": "list"}, timeout=45)
    if code != 200 or not data.get("ok"):
        err = data.get("error") or f"HTTP {code}"
        txt = f"❌ Error consultando IPTV en Django (`{code}`): `{err}`"
        if reply_to_event is not None:
            await reply_to_event.reply(txt)
        else:
            await bot_cli.send_message(chat_id, txt)
        return

    packs = data.get("packs") or []
    channels = data.get("channels") or []
    cache = data.get("cache") or {}
    stats = cache.get("stats") or {}

    version = cache.get("version") or "sin caché"
    cached_count = int(cache.get("cached_count") or 0)
    web_ok = int(stats.get("web_ok") or 0)
    apk_ok = int(stats.get("apk_ok") or 0)
    updated_by = cache.get("updated_by") or "—"
    updated_at = (cache.get("updated_at") or "")[:19].replace("T", " ") or "—"

    lines = [
        "📺 **Estado IPTV — Uneflix**\n",
        "**Caché (`IPTVCache`):**",
        f"• Versión: `{version}` | Canales: **{cached_count}** (Web OK: **{web_ok}** | APK OK: **{apk_ok}**)",
        f"• Actualizado: `{updated_at}` por `{updated_by}`",
    ]
    if state.iptv_check_state.get("running"):
        elapsed = int(time.monotonic() - float(state.iptv_check_state.get("started_at") or time.monotonic()))
        lines.append(f"• 🔄 Verificación en curso (`{state.iptv_check_state.get('mode')}`, `{elapsed}s`)")
    elif state.iptv_check_state.get("last_summary"):
        lines.append(f"• Último check: `{state.iptv_check_state['last_summary']}`")

    lines.append(f"\n📦 **Packs M3U ({len(packs)}):**")
    if packs:
        for p in packs:
            icon = "✅" if p.get("is_active") else "⏸️"
            lines.append(f"• `#{p['id']}` {icon} **{p['name']}** (`{p.get('default_category') or 'General'}`)")
    else:
        lines.append("• *(Sin packs configurados)*")

    ch_lines = [
        f"• `#{c['id']}` {'✅' if c.get('is_active') else '⏸️'} **{c['name']}** (`{c.get('category') or 'General'}`)"
        for c in channels
    ]

    if len(ch_lines) <= 25:
        lines.append(f"\n📡 **Canales individuales ({len(channels)}):**")
        if ch_lines:
            lines.extend(ch_lines)
        else:
            lines.append("• *(Sin canales individuales)*")
        body = "\n".join(lines)
        if reply_to_event is not None:
            await reply_to_event.reply(body, buttons=_iptv_panel_buttons())
        else:
            await bot_cli.send_message(chat_id, body, buttons=_iptv_panel_buttons())
    else:
        lines.append(f"\n📡 **Canales individuales ({len(channels)}):** *(enviados en lista paginada abajo)*")
        body = "\n".join(lines)
        if reply_to_event is not None:
            await reply_to_event.reply(body, buttons=_iptv_panel_buttons())
        else:
            await bot_cli.send_message(chat_id, body, buttons=_iptv_panel_buttons())
        await utils.send_chunked_list(
            bot_cli,
            chat_id,
            f"📡 **Canales individuales IPTV ({len(channels)}):**",
            ch_lines,
        )


async def _launch_iptv_check(
    bot_cli: TelegramClient,
    chat_id: int,
    full: bool,
    updated_by: str,
    reply_to_event=None,
):
    if state.iptv_check_lock.locked():
        elapsed = int(time.monotonic() - float(state.iptv_check_state.get("started_at") or time.monotonic()))
        msg = (
            f"⏳ Ya hay una verificación IPTV en curso (`{state.iptv_check_state.get('mode')}`, `{elapsed}s`).\n"
            "Usa `/checkiptv stop` si deseas cancelarla."
        )
        if reply_to_event is not None:
            await reply_to_event.reply(msg, buttons=[[Button.inline("🛑 Detener verificación", data=b"iptv:stop")]])
        else:
            await bot_cli.send_message(chat_id, msg, buttons=[[Button.inline("🛑 Detener verificación", data=b"iptv:stop")]])
        return

    mode_txt = "FULL (desde cero)" if full else "INCREMENTAL (sin reescanear canales ya OK)"
    init_txt = f"🚀 **Iniciando verificación IPTV — {mode_txt}...**"
    stop_btns = [[Button.inline("🛑 Detener verificación", data=b"iptv:stop")]]

    if reply_to_event is not None:
        status_msg = await reply_to_event.reply(init_txt, buttons=stop_btns)
    else:
        status_msg = await bot_cli.send_message(chat_id, init_txt, buttons=stop_btns)

    async def _runner():
        last_sent = init_txt

        async def _progress(txt: str):
            nonlocal last_sent
            if txt == last_sent:
                return
            last_sent = txt
            try:
                await status_msg.edit(txt, buttons=stop_btns)
            except Exception:
                pass

        try:
            res = await iptv_engine.run_iptv_check(
                full=full,
                updated_by=updated_by,
                progress_cb=_progress,
            )
            if not res.get("ok"):
                err = res.get("error") or "Error desconocido"
                pack_errs = res.get("pack_errors") or []
                extra = ("\n\n⚠️ **Errores en packs:**\n" + "\n".join(f"• `{e}`" for e in pack_errs[:5])) if pack_errs else ""
                await status_msg.edit(f"❌ **Verificación IPTV detenida/fallida:**\n{err}{extra}")
                return

            pack_errs = res.get("pack_errors") or []
            err_block = ""
            if pack_errs:
                err_block = "\n⚠️ **Packs con error:**\n" + "\n".join(f"• `{e}`" for e in pack_errs[:5])

            final_txt = (
                f"✅ **Verificación IPTV completada (`{res['mode']}`)** en `{res['elapsed_s']}s`\n\n"
                f"• Versión `IPTVCache`: `{res['version']}`\n"
                f"• Canales agrupados: **{res['total_channels']}** (señales válidas: **{res['streams_ok']}**)\n"
                f"• Aptos **Web (HTTPS+CORS)**: **{res['web_ok']}** | **APK**: **{res['apk_ok']}**\n"
                f"• Packs OK: `{res['packs_ok']}/{res['packs_total']}`\n"
                f"• Streams en fuentes: `{res['candidates_total']}`\n"
                f"• Reutilizados de caché: **{res['reused_cached']}** | Escaneados: **{res['scanned']}** | Caídos: **{res['failed']}**"
                f"{err_block}"
            )
            await status_msg.edit(final_txt, buttons=_iptv_panel_buttons())
        except Exception as exc:
            try:
                await status_msg.edit(f"❌ Error inesperado en `/checkiptv`: `{exc}`")
            except Exception:
                pass

    asyncio.create_task(_runner())


# =========================================================
# GESTOR DE CANALES Y COLA DE CONVERSIÓN (COLAB)
# =========================================================
def _render_channels_manager(page: int = 0, view: str = "active") -> tuple[str, list]:
    per_page = 7
    if view == "active":
        items = list(state.SEARCH_CHANNELS)
        total = len(items)
        max_page = max(0, (total - 1) // per_page)
        page = max(0, min(page, max_page))
        chunk = items[page * per_page : (page + 1) * per_page]

        lines = [f"📢 **Canales activos de búsqueda ({total})** — Pág. {page + 1}/{max_page + 1}"]
        lines.append("Toca un canal para **quitarlo**:\n")
        btns = []
        for idx, cid in enumerate(chunk, start=page * per_page + 1):
            cname = state.channel_names.get(cid, str(cid))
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
            Button.inline(f"♻️ Ignorados ({len(state.IGNORED_CHANNELS)})", data=b"chmgr:ign:0"),
        ])
        btns.append([Button.inline("⬅️ Volver al menú", data=b"chmgr:home")])
        return "\n".join(lines), btns

    items = sorted(state.IGNORED_CHANNELS)
    total = len(items)
    max_page = max(0, (total - 1) // per_page)
    page = max(0, min(page, max_page))
    chunk = items[page * per_page : (page + 1) * per_page]

    lines = [f"♻️ **Canales ignorados ({total})** — Pág. {page + 1}/{max_page + 1}"]
    lines.append("Toca uno para **restaurarlo**:\n")
    btns = []
    for idx, cid in enumerate(chunk, start=page * per_page + 1):
        cname = state.channel_names.get(cid, str(cid))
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


def _render_pending_jobs_text() -> tuple[str, list]:
    active = [
        state.conversion_jobs[jid] for jid in state.conversion_order
        if jid in state.conversion_jobs and state.conversion_jobs[jid]["status"] in ("queued", "processing")
    ]
    colab_lbl = "🟢 Conectado" if state.worker_is_online() else "⚪ Apagado"
    if not active:
        return f"📭 **No hay archivos MKV/AVI pendientes de conversión.**\n• Colab Worker: **{colab_lbl}**", []

    lines = [f"⚙️ **Cola de conversión MKV/AVI ({len(active)})** — Colab: **{colab_lbl}**\n"]
    btns = []
    for idx, j in enumerate(active[:10], start=1):
        icon = "🔄" if j["status"] == "processing" else "⏳"
        lines.append(
            f"{idx}. {icon} **{j['label']}** (`#{j['job_id']}` | `{len(j['items'])}` archivos | plan `{j['tier'] or 'manual'}`)"
        )
        btns.append([
            Button.inline(f"🛑 Cancelar #{j['job_id']} ({j['label'][:20]})", data=f"wjob:cancel:{j['job_id']}".encode())
        ])
    return "\n".join(lines), btns


async def _enqueue_conversion_job(
    chat_id: int,
    label: str,
    imdb_id: str | None,
    tier: str | None,
    items: list[dict],
    cleanup_msg_ids: list[int] | None = None,
) -> dict:
    job_id = uuid.uuid4().hex[:8]
    lang_pref = state.chat_lang_pref.get(chat_id, "ask")
    conv_cnt = sum(1 for it in items if not it.get("is_direct"))
    online = state.worker_is_online()

    note = (
        "🟢 **Colab Worker está conectado:** comenzará en segundos."
        if online
        else "⚪ **Colab Worker está apagado.** Enciende tu celda en Colab cuando quieras para convertir y publicar esto automáticamente."
    )
    status_msg = await state.control_bot.send_message(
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
        "imdb_id": utils.extract_clean_imdb(imdb_id),
        "tier": tier,
        "lang_pref": lang_pref,
        "dest_chat_id": config.DEST_CHAT_ID,
        "items": items,
        "cleanup_msg_ids": list(cleanup_msg_ids or []),
    }
    async with state.worker_lock:
        state.conversion_jobs[job_id] = job
        state.conversion_order.append(job_id)
    return job


async def _stage_manual_msg_for_colab(msg, job_hint: str) -> int:
    b_ent = await utils.resolve_chat_for(state.control_bot, config.DEST_CHAT_ID)
    async with state.net_lock:
        sent = await utils.safe_tg_call(
            lambda: state.control_bot.send_file(b_ent, msg.media, caption=f"#w_stage_{job_hint}")
        )
    return sent.id


# =========================================================
# ENVÍO Y PUBLICACIÓN 24/7 (DIRECTO O COLA COLAB)
# =========================================================
async def _process_picked_movie_247(chat_id: int, chosen: dict, bundle: dict, tier: str | None = None):
    msg_src = chosen["msg"]
    year_txt = f" ({bundle['year']})" if bundle.get("year") else ""
    title = (
        f"{bundle['title']}{year_txt}"
        if bundle.get("title")
        else os.path.splitext(msg_src.file.name or f"video_{msg_src.id}")[0]
    )
    clean_imdb = utils.extract_clean_imdb(bundle.get("imdb_id"))
    if bundle.get("is_series"):
        s_det, e_det = utils.parse_episode_info(msg_src.raw_text or "", msg_src.file.name or "", allow_leading_num=True)
    else:
        s_det, e_det = None, None
    ep_val = utils.format_ep_code(s_det, e_det)

    if utils.is_direct_compatible(msg_src):
        try:
            sender, dest_entity, sender_kind = await utils.get_dest_sender()
            use_auto = bool(tier and clean_imdb)
            tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
            caption = utils.build_video_caption(title, ep_val, None if use_auto else clean_imdb, internal_tag=tag)

            status = await state.control_bot.send_message(chat_id, f"⚡ **Copiando directo (sin Colab):** `{title}`...")
            async with state.net_lock:
                sent_vid = await utils.safe_tg_call(
                    lambda: sender.send_file(dest_entity, msg_src.media, caption=caption)
                )
            vid_id = sent_vid.id

            if use_auto:
                await status.edit(f"📡 **Publicando en U-Box (`{title}` | `{tier}`)...**")
                res_txt = await publishing.publish_items_internal(
                    config.DEST_CHAT_ID,
                    clean_imdb,
                    tier,
                    [{"msg_id": vid_id, "s": s_det or 0, "e": e_det or 0}],
                )
                await status.edit(res_txt)
                return

            ep_badge = f" (`{ep_val}`)" if ep_val else ""
            await status.edit(
                f"⚡ **Enviado directo a `{config.DEST_CHAT_ID}`:** `{title}`{ep_badge}\n"
                "👉 Ve al canal para elegir el plan (o escribe aquí un IMDb para cambiarlo).",
                buttons=[
                    [
                        Button.inline("✏️ Cambiar IMDb", data=f"imdb:add:{vid_id}".encode()),
                        Button.inline("👌 Listo", data=f"imdb:skip:{vid_id}".encode()),
                    ]
                ],
            )
            state.delivered_records.append({
                "kind": "single",
                "sender": sender_kind,
                "source_chat_id": chat_id,
                "dest_chat_id": config.DEST_CHAT_ID,
                "dest_card_id": vid_id,
                "prompt_msg_id": status.id,
                "title": title,
                "ep": ep_val,
                "imdb": clean_imdb,
            })
            return
        except Exception as exc:
            await state.control_bot.send_message(chat_id, f"❌ Error en envío directo: `{exc}`")
            return

    if (msg_src.file.size or 0) > config.MAX_UPLOAD_BYTES:
        await state.control_bot.send_message(
            chat_id,
            f"⚠️ `{chosen['label']}` pesa **{utils.fmt_mb(msg_src.file.size or 0)}** y supera el límite de 2 GB para conversión.",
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


async def _process_picked_series_247(
    chat_id: int,
    bundle: dict,
    pack: dict,
    selected_seasons: list[int],
    tier: str | None = None,
):
    imdb_id = utils.extract_clean_imdb(bundle.get("imdb_id"))
    title = bundle["title"]
    seasons_map = pack["seasons"]

    all_eps: list[dict] = []
    for s_num in sorted(selected_seasons):
        eps = sorted(seasons_map.get(s_num, []), key=lambda x: (x["season"], x["episode"]))
        all_eps.extend(eps)

    if not all_eps:
        await state.control_bot.send_message(chat_id, "⚠️ No quedaron capítulos válidos.")
        return

    if len(selected_seasons) == 1:
        batch_label = f"{title} — Temporada {selected_seasons[0]}"
    else:
        batch_label = f"{title} — Temporadas {', '.join(str(s) for s in sorted(selected_seasons))}"

    need_conv = [ep for ep in all_eps if not utils.is_direct_compatible(ep["msg"])]

    if not need_conv:
        try:
            sender, dest_entity, _ = await utils.get_dest_sender()
        except Exception as exc:
            await state.control_bot.send_message(chat_id, f"❌ {exc}")
            return

        use_auto = bool(tier and imdb_id)
        tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
        status = await state.control_bot.send_message(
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
                async with state.net_lock:
                    if len(medias) == 1:
                        sent = await utils.safe_tg_call(
                            lambda: sender.send_file(dest_entity, medias[0], caption=captions[0])
                        )
                        sent_msgs = [sent]
                    else:
                        sent = await utils.safe_tg_call(
                            lambda: sender.send_file(dest_entity, medias, caption=captions)
                        )
                        sent_msgs = sent if isinstance(sent, list) else [sent]
                for sm, ep in zip(sent_msgs, chunk):
                    if hasattr(sm, "id"):
                        uploaded_refs.append({"msg_id": sm.id, "s": ep["season"], "e": ep["episode"]})
            except Exception:
                for ep, cap in zip(chunk, captions):
                    try:
                        async with state.net_lock:
                            sm = await utils.safe_tg_call(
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
            summary = await publishing.publish_items_internal(
                config.DEST_CHAT_ID,
                imdb_id,
                tier,
                uploaded_refs,
                progress_cb=lambda txt: status.edit(txt),
            )
            await status.edit(summary)
        else:
            await status.delete()
            await utils.send_series_copy_prompt(
                chat_id, batch_label, len(uploaded_refs), imdb_id, all_eps[0]["ep_code"]
            )
        return

    job_items = []
    for ep in all_eps:
        m = ep["msg"]
        is_dir = utils.is_direct_compatible(m)
        if not is_dir and (m.file.size or 0) > config.MAX_UPLOAD_BYTES:
            await state.control_bot.send_message(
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
        await state.control_bot.send_message(chat_id, "❌ No quedaron episodios válidos para encolar.")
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
    clean_imdb = utils.extract_clean_imdb(entry.get("imdb") or entry.get("raw_text"))
    tier = entry.get("tier")
    s_det, e_det = utils.parse_episode_info(entry.get("raw_text") or "", fname, allow_leading_num=False)
    s_use = entry.get("s_num") or s_det or (1 if e_det else 0)
    e_use = entry.get("e_num") or e_det or 0
    ep_val = entry.get("forced_ep") or utils.format_ep_code(s_use if s_use else None, e_use if e_use else None)
    title = os.path.splitext(utils.clean_filename(fname, msg.id))[0]

    if utils.is_direct_compatible(msg):
        try:
            dest_ent = await utils.resolve_chat_for(state.control_bot, config.DEST_CHAT_ID)
            use_auto = bool(tier and clean_imdb)
            tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
            caption = utils.build_video_caption(title, ep_val, None if use_auto else clean_imdb, internal_tag=tag)

            status = await state.control_bot.send_message(chat_id, f"⚡ **Enviando directo (sin Colab):** `{fname}`...")
            async with state.net_lock:
                sent_vid = await utils.safe_tg_call(
                    lambda: state.control_bot.send_file(dest_ent, msg.media, caption=caption)
                )
            vid_id = sent_vid.id

            if use_auto:
                await status.edit(f"📡 **Publicando `{title}` en U-Box (`{tier}`)...**")
                res_txt = await publishing.publish_items_internal(
                    config.DEST_CHAT_ID,
                    clean_imdb,
                    tier,
                    [{"msg_id": vid_id, "s": s_use, "e": e_use}],
                )
                await status.edit(res_txt)
                return

            ep_badge = f" (`{ep_val}`)" if ep_val else ""
            await status.edit(
                f"✅ **Enviado a `{config.DEST_CHAT_ID}`:** `{title}`{ep_badge}\n"
                "👉 Ve al canal para elegir el plan (o escribe aquí el IMDb).",
                buttons=[
                    [
                        Button.inline("✏️ Poner / Cambiar IMDb", data=f"imdb:add:{vid_id}".encode()),
                        Button.inline("👌 Listo", data=f"imdb:skip:{vid_id}".encode()),
                    ]
                ],
            )
            state.delivered_records.append({
                "kind": "single",
                "sender": "bot",
                "source_chat_id": chat_id,
                "dest_chat_id": config.DEST_CHAT_ID,
                "dest_card_id": vid_id,
                "prompt_msg_id": status.id,
                "title": title,
                "ep": ep_val,
                "imdb": clean_imdb,
            })
            return
        except Exception as exc:
            await state.control_bot.send_message(chat_id, f"❌ Error al enviar MP4 manual: `{exc}`")
            return

    if (msg.file.size or 0) > config.MAX_UPLOAD_BYTES:
        await state.control_bot.send_message(chat_id, f"⚠️ `{fname}` supera los 2 GB para conversión.")
        return

    hint = uuid.uuid4().hex[:6]
    try:
        staged_id = await _stage_manual_msg_for_colab(msg, hint)
    except Exception as exc:
        await state.control_bot.send_message(chat_id, f"❌ No pude preparar el archivo para Colab: `{exc}`")
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=title,
        imdb_id=clean_imdb,
        tier=tier,
        items=[{
            "src_chat_id": config.DEST_CHAT_ID,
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
    clean_imdb = utils.extract_clean_imdb(imdb_code)
    need_conv = any(not utils.is_direct_compatible(it["msg"]) for it in items)

    if not need_conv:
        dest_ent = await utils.resolve_chat_for(state.control_bot, config.DEST_CHAT_ID)
        use_auto = bool(tier and clean_imdb)
        tag = f"#w_auto_{uuid.uuid4().hex[:6]}" if use_auto else None
        status = await state.control_bot.send_message(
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
            async with state.net_lock:
                if len(medias) == 1:
                    sent = await utils.safe_tg_call(
                        lambda: state.control_bot.send_file(dest_ent, medias[0], caption=captions[0])
                    )
                    sent_msgs = [sent]
                else:
                    sent = await utils.safe_tg_call(
                        lambda: state.control_bot.send_file(dest_ent, medias, caption=captions)
                    )
                    sent_msgs = sent if isinstance(sent, list) else [sent]
            for sm, it in zip(sent_msgs, chunk):
                if hasattr(sm, "id"):
                    uploaded_refs.append({"msg_id": sm.id, "s": it.get("s_num") or 1, "e": it.get("e_num") or 1})

        if use_auto and uploaded_refs:
            await status.edit(f"📡 **Publicando lote `{batch_label}`...**")
            summary = await publishing.publish_items_internal(
                config.DEST_CHAT_ID,
                clean_imdb,
                tier,
                uploaded_refs,
                progress_cb=lambda txt: status.edit(txt),
            )
            await status.edit(summary)
        else:
            await status.delete()
            await utils.send_series_copy_prompt(
                chat_id, batch_label, len(uploaded_refs), clean_imdb, items[0].get("ep_code")
            )
        return

    hint = uuid.uuid4().hex[:6]
    staged_ids = []
    job_items = []
    for idx, it in enumerate(items, start=1):
        msg = it["msg"]
        fname = msg.file.name or f"video_{msg.id}.mkv"
        is_dir = utils.is_direct_compatible(msg)
        if not is_dir and (msg.file.size or 0) > config.MAX_UPLOAD_BYTES:
            continue
        sid = await _stage_manual_msg_for_colab(msg, f"{hint}{idx}")
        staged_ids.append(sid)
        job_items.append({
            "src_chat_id": config.DEST_CHAT_ID,
            "src_msg_id": sid,
            "filename": fname,
            "title": f"{it['clean_base']} - {it['ep_code']}" if it.get("ep_code") else it["clean_base"],
            "ep_code": it.get("ep_code"),
            "s": int(it.get("s_num") or 1),
            "e": int(it.get("e_num") or idx),
            "is_direct": is_dir,
        })

    if not job_items:
        await state.control_bot.send_message(chat_id, "❌ No quedaron videos válidos en el lote.")
        return

    await _enqueue_conversion_job(
        chat_id=chat_id,
        label=batch_label,
        imdb_id=clean_imdb,
        tier=tier,
        items=job_items,
        cleanup_msg_ids=staged_ids,
    )


# =========================================================
# RENDERIZADO DE SELECTORES (PACKS DE SERIES, FILTROS, MENÚ)
# =========================================================
def _control_menu_buttons(chat_id: int):
    pref = state.chat_lang_pref.get(chat_id, "ask")
    mark = lambda v: " ✅" if pref == v else ""
    pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return [
        [
            Button.inline(f"🇪🇸 Español{mark('spa')}", data=b"pref:spa"),
            Button.inline(f"🇺🇸 Inglés{mark('eng')}", data=b"pref:eng"),
            Button.inline(f"🎛️ Libre{mark('ask')}", data=b"pref:ask"),
        ],
        [
            Button.inline(f"📢 Canales ({len(state.SEARCH_CHANNELS)})", data=b"chmgr:act:0"),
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
            Button.inline("📺 IPTV", data=b"act:iptv"),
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
    pref = state.chat_lang_pref.get(chat_id, "ask")
    colab_lbl = "🟢 Conectado" if state.worker_is_online() else "⚪ Apagado (solo se abre para MKV/AVI)"
    meta_lbl = "TMDB + TVMaze" if config.TMDB_API_KEY else "TVMaze + IMDb"
    pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
    return (
        "🎬 **Centro de Control U-Box (24/7 en Northflank)**\n\n"
        "Envíame un enlace/código **IMDb (`tt...`)**, varios enlaces IMDb a la vez (análisis **1 por 1** con resumen final de canceladas y faltantes), `/buscar nombre` o un video/lote.\n"
        "• **Motor Anti-Franquicias:** Agrupa series en hasta **5 packs** con puntaje `0–100`, cobertura oficial, **🧩 Modo Híbrido**, **🚫 Filtro en memoria** y **👁️ Lista completa**.\n"
        "• `.mp4`, `.webm` y `.m4v` se publican **al instante 24/7 sin Colab**.\n"
        "• `.mkv`, `.avi` y `.mov` quedan en la **Cola de Conversión** para Colab.\n"
        "• `/eliminar tt...` o `/eliminar tt... T2` borra de Uneflix y del canal de respaldo.\n\n"
        f"• Colab Worker: **{colab_lbl}** | Pendientes: `{pending_conv}`\n"
        f"• Metadatos: `{meta_lbl}` | Idioma: `{pref}` | Canales: `{len(state.SEARCH_CHANNELS)}`\n\n"
        "**Comandos:** `/help` | `/buscar` | `/cuevana` | `/eliminar` | `/canales` | `/escanear` | `/pendientes` | `/idioma` | `/status` | `/testcanal` | `/limpiar`\n"
        "**IPTV:** `/iptv` | `/addpack` | `/addcanal` | `/delpack` | `/delcanal` | `/checkiptv` (`/checkiptv full`)"
    )


def _format_year_range(meta: dict) -> str:
    sy, ey = meta.get("start_year"), meta.get("end_year")
    if sy and ey and ey != sy:
        return f" ({sy}–{ey})"
    if sy:
        return f" ({sy})"
    return ""


def _filter_summary_line(fcfg: dict) -> str:
    parts = []
    if fcfg.get("clean_only"):
        parts.append("solo limpios")
    if fcfg.get("only_year"):
        parts.append(f"año {fcfg['only_year']}")
    if fcfg.get("exclude_tokens"):
        parts.append("excluir: " + ", ".join(fcfg["exclude_tokens"]))
    return f"🚫 **Filtro activo:** `{' | '.join(parts)}`\n" if parts else ""


def _render_series_packs_page(token: str, bundle: dict, page: int = 0) -> tuple[str, list]:
    meta = bundle["meta"]
    packs = bundle["packs"]
    total_packs = len(packs)
    max_page = max(0, (total_packs - 1) // PACKS_PER_PAGE)
    page = max(0, min(page, max_page))
    chunk = packs[page * PACKS_PER_PAGE : (page + 1) * PACKS_PER_PAGE]

    is_batch = bundle.get("batch_step") is not None
    b_prefix = imdb_batch.prefix_label(bundle["chat_id"]) if is_batch else ""

    year_txt = _format_year_range(meta)
    imdb_badge = f" (`{bundle['imdb_id']}`)" if bundle.get("imdb_id") else ""
    lang_note = f" | Idioma: `{bundle['lang_pref']}`" if bundle.get("lang_pref", "ask") != "ask" else ""
    src_note = meta.get("source", "imdb").upper()

    lines = [
        f"📺 {b_prefix}**Top {total_packs} Packs: {bundle['title']}{year_txt}**{imdb_badge}{lang_note}",
        f"*(Pág. {page + 1}/{max_page + 1} | Metadatos: {src_note})*\n",
    ]
    flt_line = _filter_summary_line(bundle.get("filter_cfg") or {})
    if flt_line:
        lines.append(flt_line)

    if not chunk:
        lines.append("😕 El filtro actual dejó 0 packs. Toca **🚫 Filtrar / Excluir** para quitar filtros o reiniciar.")

    pick_row = []
    for offset, pack in enumerate(chunk):
        idx = page * PACKS_PER_PAGE + offset
        num = idx + 1
        cov = " | ".join(pack["coverage_lines"][:4])
        if len(pack["coverage_lines"]) > 4:
            cov += f" (+{len(pack['coverage_lines']) - 4}T)"
        fmt_str = f"⚡{pack['direct_cnt']} MP4"
        if pack["conv_cnt"] > 0:
            fmt_str += f" / ⚙️{pack['conv_cnt']} MKV"
        warn_str = ("\n   " + " | ".join(pack["warnings"])) if pack["warnings"] else ""
        sample_block = f"\n   📄 1º: `{pack['sample_first']}`" if pack["sample_first"] else ""
        if pack["sample_last"]:
            sample_block += f"\n   📄 Últ: `{pack['sample_last']}`"

        lines.append(
            f"**{num}.** ⭐ **{pack['score']}/100** | 📢 **{pack['channel_name']}** (`{pack['signature']}`)\n"
            f"   📊 {cov}\n"
            f"   {pack['dominant_lang_badge']} | 🎞 `{pack['dominant_qual']}` | {fmt_str} | 📦 `{utils.fmt_gb(pack['total_bytes'])}`"
            f"{warn_str}{sample_block}\n"
        )
        pick_row.append(Button.inline(f"📦 Pack {num} ({pack['score']})", data=f"spack:{token}:pick:{idx}".encode()))

    btns = []
    if pick_row:
        btns.append(pick_row)

    nav = []
    if page > 0:
        nav.append(Button.inline("⬅️ Anterior", data=f"spack:{token}:page:{page - 1}".encode()))
    if page < max_page:
        nav.append(Button.inline("Siguiente ➡️", data=f"spack:{token}:page:{page + 1}".encode()))
    if nav:
        btns.append(nav)

    clean_count = sum(1 for p in packs if not p["has_conflict"])
    action_row = []
    if clean_count >= 2:
        action_row.append(Button.inline("🧩 Modo Híbrido", data=f"spack:{token}:hybrid".encode()))
    action_row.append(Button.inline("🚫 Filtrar / Excluir", data=f"spack:{token}:filter".encode()))
    btns.append(action_row)

    btns.append([
        Button.inline("🎬 Ver como Top 5", data=f"spack:{token}:top5".encode()),
        Button.inline("🔎 Buscar otro nombre", data=f"spack:{token}:manual".encode()),
    ])
    cancel_lbl = "⏭️ Saltar (No convence)" if is_batch else "❌ Cancelar"
    btns.append([Button.inline(cancel_lbl, data=f"spack:{token}:cancel".encode())])
    if is_batch:
        btns.append([Button.inline("🛑 Detener lote y ver resumen", data=b"imdbbatch:stop")])
    return "\n".join(lines), btns


def _render_filter_menu(token: str, bundle: dict) -> tuple[str, list]:
    meta = bundle["meta"]
    fcfg = bundle.get("filter_cfg") or {}
    suggested = search_engine.extract_suggested_exclusions(bundle["raw_candidates"], meta)
    cur_ex = set(fcfg.get("exclude_tokens") or [])

    lines = [
        f"🚫 **Filtro en memoria — {bundle['title']}**",
        "*(Refiltra instantáneamente sin volver a escanear Telegram)*\n",
        _filter_summary_line(fcfg) or "• Sin filtros activos.",
        f"• Packs visibles tras filtro: **{len(bundle['packs'])}**\n",
        "Toca una opción o escribe palabras a excluir:",
    ]

    btns = []
    row = []
    for tok in suggested:
        mark = "✅ " if tok in cur_ex else "🚫 "
        row.append(Button.inline(f"{mark}Excluir '{tok}'", data=f"sflt:{token}:ex:{tok[:18]}".encode()))
        if len(row) == 2:
            btns.append(row)
            row = []
    if row:
        btns.append(row)

    toggle_row = []
    clean_mark = "✅ " if fcfg.get("clean_only") else ""
    toggle_row.append(Button.inline(f"{clean_mark}🧹 Solo limpios", data=f"sflt:{token}:clean".encode()))
    if meta.get("start_year"):
        y_mark = "✅ " if fcfg.get("only_year") else ""
        toggle_row.append(Button.inline(f"{y_mark}📅 Solo {meta['start_year']}", data=f"sflt:{token}:year".encode()))
    btns.append(toggle_row)

    btns.append([
        Button.inline("✍️ Escribir palabra a excluir", data=f"sflt:{token}:custom".encode()),
        Button.inline("♻️ Reset filtros", data=f"sflt:{token}:reset".encode()),
    ])
    btns.append([Button.inline("⬅️ Volver a los packs", data=f"spack:{token}:page:0".encode())])
    return "\n".join(lines), btns


def _render_pack_seasons_view(token: str, bundle: dict, pack_key: str, pack: dict) -> tuple[str, list]:
    meta = bundle["meta"]
    year_txt = _format_year_range(meta)
    official_seasons = meta.get("official_seasons") or {}
    imdb_badge = f" (`{bundle['imdb_id']}`)" if bundle.get("imdb_id") else ""
    hybrid_hdr = "🧩 **PACK HÍBRIDO (solo packs limpios)**\n" if pack.get("is_hybrid") else ""
    is_batch = bundle.get("batch_step") is not None

    lines = [
        f"{hybrid_hdr}📺 **{bundle['title']}{year_txt}**{imdb_badge}",
        f"⭐ **{pack['score']}/100** | 📢 **{pack['channel_name']}** (`{pack['signature']}`)",
        f"{pack['dominant_lang_badge']} | 🎞 `{pack['dominant_qual']}` | ⚡{pack['direct_cnt']} MP4 / ⚙️{pack['conv_cnt']} MKV | 📦 `{utils.fmt_gb(pack['total_bytes'])}`",
    ]
    if pack.get("warnings"):
        lines.append(" | ".join(pack["warnings"]))
    lines.append("")

    season_btns = []
    row = []
    total_eps = 0
    for s_num, eps in sorted(pack["seasons"].items()):
        total_eps += len(eps)
        first_ep, last_ep = eps[0]["ep_code"], eps[-1]["ep_code"]
        langs = sorted({it["lang_badge"] for it in eps})
        ep_nums = {it["episode"] for it in eps}
        target_max = official_seasons.get(s_num) or max(ep_nums)
        missing = [n for n in range(1, target_max + 1) if n not in ep_nums]
        off_lbl = f"`{len(eps)}/{official_seasons[s_num]}`" if s_num in official_seasons else f"`{len(eps)}` caps"
        ok_icon = "✅" if not missing else f"⚠️ Faltan: {', '.join(f'E{n:02d}' for n in missing[:4])}"
        lines.append(
            f"• **T{s_num}:** {off_lbl} (`{first_ep}`–`{last_ep}`) | {' '.join(langs[:2])} | {ok_icon}"
        )
        row.append(Button.inline(f"📺 T{s_num} ({len(eps)} caps)", data=f"sview:{token}:{pack_key}:s{s_num}".encode()))
        if len(row) == 2:
            season_btns.append(row)
            row = []
    if row:
        season_btns.append(row)

    if len(pack["seasons"]) > 1:
        season_btns.append([
            Button.inline(f"📦 Subir TODAS ({total_eps} caps)", data=f"sview:{token}:{pack_key}:all".encode())
        ])

    season_btns.append([
        Button.inline(f"👁️ Ver lista completa ({total_eps} eps)", data=f"sview:{token}:{pack_key}:list".encode())
    ])
    cancel_lbl = "⏭️ Saltar" if is_batch else "❌ Cancelar"
    season_btns.append([
        Button.inline("⬅️ Volver a packs", data=f"spack:{token}:page:0".encode()),
        Button.inline(cancel_lbl, data=f"spack:{token}:cancel".encode()),
    ])

    lines.append("\n👇 **Elige temporada para publicar o inspecciona la lista completa:**")
    return "\n".join(lines), season_btns


def _find_imdb_record(chat_id: int, reply_id: int | None) -> dict | None:
    if not state.delivered_records:
        return None
    if reply_id:
        for rec in reversed(state.delivered_records):
            if reply_id in (rec["prompt_msg_id"], rec["dest_card_id"]):
                return rec
    for rec in reversed(state.delivered_records):
        if rec["source_chat_id"] == chat_id and not rec["imdb"]:
            return rec
    return None


def _parse_delete_arg(raw_arg: str) -> tuple[str | None, int | None]:
    clean_imdb = utils.extract_clean_imdb(raw_arg)
    if not clean_imdb:
        return None, None
    rest = re.sub(config.IMDB_RE, "", raw_arg or "", count=1).strip()
    season = None
    if rest:
        m_s = config.SEASON_ONLY_RE.search(rest) or re.search(r"\b[ST](\d{1,2})\b", rest, re.IGNORECASE)
        if m_s:
            season = max(1, int(m_s.group(1)))
        elif re.fullmatch(r"\d{1,2}", rest):
            season = max(1, int(rest))
    return clean_imdb, season


# =========================================================
# AVANCE DEL LOTE DE ENLACES / CÓDIGOS IMDB (1 POR 1)
# =========================================================
async def _finish_batch_step(bot_cli: TelegramClient, chat_id: int, expected_step: int | None = None):
    has_more, report = imdb_batch.advance(chat_id, expected_step=expected_step)
    if has_more:
        asyncio.create_task(_run_next_in_imdb_batch(bot_cli, chat_id))
    elif report:
        hdr, lines = report
        await utils.send_chunked_list(bot_cli, chat_id, hdr, lines)


async def _run_next_in_imdb_batch(bot_cli: TelegramClient, chat_id: int):
    while True:
        info = imdb_batch.current_info(chat_id)
        if not info:
            return
        _, _, next_imdb, step_idx = info
        presented = await _run_imdb_search_flow(
            event=None,
            imdb_id=next_imdb,
            chat_id_override=chat_id,
            batch_step=step_idx,
        )
        if presented:
            return
        has_more, report = imdb_batch.advance(chat_id, expected_step=step_idx)
        if not has_more:
            if report:
                hdr, lines = report
                await utils.send_chunked_list(bot_cli, chat_id, hdr, lines)
            return


# =========================================================
# FLUJO PRINCIPAL DE BÚSQUEDA (IMDB O MANUAL)
# =========================================================
async def _run_imdb_search_flow(
    event,
    imdb_id: str | None,
    manual_title: str | None = None,
    force_movie_mode: bool = False,
    manual_year: int | None = None,
    manual_is_series: bool | None = None,
    chat_id_override: int | None = None,
    batch_step: int | None = None,
) -> bool:
    utils.trim_control_caches()
    chat_id = chat_id_override if chat_id_override is not None else event.chat_id
    lang_pref = state.chat_lang_pref.get(chat_id, "ask")
    clean_imdb = utils.extract_clean_imdb(imdb_id)
    preview_title = (
        metadata_engine.extract_title_from_tg_preview(getattr(event, "message", None))
        if isinstance(event, events.NewMessage.Event)
        else None
    )
    b_prefix = imdb_batch.prefix_label(chat_id) if batch_step is not None else ""

    async def _send_status(txt: str):
        if isinstance(event, events.NewMessage.Event):
            return await event.reply(txt)
        return await state.control_bot.send_message(chat_id, txt)

    if manual_title:
        imdb_note = f" (`{clean_imdb}`)" if clean_imdb else ""
        status = await _send_status(
            f"🔎 {b_prefix}Buscando **{manual_title}**{imdb_note} en {len(state.SEARCH_CHANNELS)} canales..."
        )
        meta = await metadata_engine.resolve_manual_metadata(
            manual_title,
            imdb_id=clean_imdb,
            year=manual_year,
            is_series=bool(manual_is_series),
        )
    elif clean_imdb:
        status = await _send_status(f"🔎 {b_prefix}Consultando metadatos oficiales de `{clean_imdb}`...")
        meta = await metadata_engine.resolve_rich_metadata(clean_imdb, preview_title=preview_title)
        if not meta.get("titles"):
            if batch_step is not None:
                imdb_batch.record_item(
                    chat_id, "not_found", clean_imdb, clean_imdb, extra="sin metadatos en IMDb"
                )
                await status.edit(f"🔍 {b_prefix}No pude obtener el título de `{clean_imdb}` — anotada en faltantes.")
                return False
            mtok = uuid.uuid4().hex[:8]
            state.pending_manual_prompts[mtok] = {
                "imdb_id": clean_imdb,
                "year": None,
                "is_series": False,
                "force_movie_mode": force_movie_mode,
            }
            await status.edit(
                f"❌ No pude obtener el título para `{clean_imdb}`.",
                buttons=[[Button.inline("🔎 Buscar manualmente por nombre", data=f"ubox_manual:{mtok}".encode())]],
            )
            return True
    else:
        return False

    primary_title = meta["primary_title"]
    titles_display = " / ".join(meta["titles"][:2])
    year_txt = _format_year_range(meta)
    lang_note = f" | Idioma: `{lang_pref}`" if lang_pref != "ask" else ""
    is_series = bool(meta.get("is_series"))

    if is_series and not force_movie_mode:
        off_cnt = len(meta.get("official_seasons") or {})
        off_note = f" ({off_cnt} temps oficiales)" if off_cnt else ""
        await status.edit(
            f"📺 {b_prefix}Serie detectada: **{titles_display}{year_txt}**{off_note}{lang_note}\n"
            f"🔎 Escaneando y agrupando packs en {len(state.SEARCH_CHANNELS)} canales..."
        )
        try:
            packs, raw_candidates = await search_engine.search_series_packs(meta, lang_pref=lang_pref)
        except Exception as e:
            await status.edit(f"❌ Error al buscar serie: `{e}`")
            if batch_step is not None:
                imdb_batch.record_item(
                    chat_id, "not_found", clean_imdb, primary_title, meta.get("start_year"), extra="error al buscar"
                )
                return False
            return True

        if packs:
            token = uuid.uuid4().hex[:8]
            bundle = {
                "imdb_id": clean_imdb,
                "title": primary_title,
                "year": meta.get("start_year"),
                "chat_id": chat_id,
                "lang_pref": lang_pref,
                "meta": meta,
                "packs": packs,
                "raw_candidates": raw_candidates,
                "filter_cfg": {"exclude_tokens": [], "only_year": None, "clean_only": False},
                "hybrid_pack": None,
                "batch_step": batch_step,
            }
            state.pending_series_search[token] = bundle
            txt, btns = _render_series_packs_page(token, bundle, page=0)
            await status.edit(txt, buttons=btns)
            return True

    if clean_imdb:
        await status.edit(
            f"🔎 {b_prefix}Buscando **{titles_display}{year_txt}**{lang_note} en {len(state.SEARCH_CHANNELS)} canales..."
        )

    try:
        top5 = await search_engine.search_top5_movies(meta, lang_pref=lang_pref)
    except Exception as e:
        await status.edit(f"❌ Error al buscar: `{e}`")
        if batch_step is not None:
            imdb_batch.record_item(
                chat_id, "not_found", clean_imdb, primary_title, meta.get("start_year"), extra="error al buscar"
            )
            return False
        return True

    if not top5:
        if batch_step is not None and not manual_title:
            imdb_batch.record_item(
                chat_id, "not_found", clean_imdb, primary_title, meta.get("start_year"), extra="no encontrada en canales"
            )
            await status.edit(
                f"🔍 {b_prefix}Sin resultados en canales: **{primary_title}{year_txt}** (`{clean_imdb}`) — anotada."
            )
            return False

        mtok = uuid.uuid4().hex[:8]
        state.pending_manual_prompts[mtok] = {
            "imdb_id": clean_imdb,
            "title": primary_title,
            "year": meta.get("start_year"),
            "is_series": is_series,
            "force_movie_mode": force_movie_mode,
            "batch_step": batch_step,
        }
        btns = [
            [Button.inline("🔎 Buscar otro nombre", data=f"ubox_manual:{mtok}".encode())],
            [Button.inline("🌐 Buscar en Cuevana", data=f"ubox_cue:{mtok}".encode())],
        ]
        if batch_step is not None:
            btns.append([
                Button.inline("⏭️ Anotar faltante y seguir", data=f"imdbbatch:skipnf:{mtok}".encode()),
                Button.inline("🛑 Detener lote", data=b"imdbbatch:stop"),
            ])
        await status.edit(
            f"😕 {b_prefix}No encontré videos para **{titles_display}{year_txt}** en los {len(state.SEARCH_CHANNELS)} canales activos.\n"
            "*(Si te acabas de unir a un canal nuevo, usa `/escanear` o prueba con otro nombre)*",
            buttons=btns,
        )
        return True

    token = uuid.uuid4().hex[:8]
    state.pending_search_results[token] = {
        "imdb_id": clean_imdb,
        "title": primary_title,
        "year": meta.get("start_year"),
        "chat_id": chat_id,
        "items": top5,
        "batch_step": batch_step,
    }

    imdb_badge = f" (`{clean_imdb}`)" if clean_imdb else ""
    lines = [f"🎬 {b_prefix}**Top {len(top5)} para {primary_title}{year_txt}**{imdb_badge}{lang_note}\n"]
    num_buttons = []
    for idx, it in enumerate(top5, start=1):
        compat_tag = "⚡Directo 24/7" if it["is_direct"] else "⚙️Colab (MKV/AVI)"
        warn_2gb = " ⚠️>2GB" if (not it["is_direct"] and it["size_bytes"] > config.MAX_UPLOAD_BYTES) else ""
        warn_ver = f"\n   {it['warning_badge']}" if it.get("warning_badge") else ""
        lines.append(
            f"**{idx}.** `{it['label']}`\n"
            f"   ⭐ **{it['total']}/100** | {it['lang_badge']} | 🎞 `{it['qual_tag']}` | 📦 `{it['gb']:.2f} GB` | {compat_tag}{warn_2gb} | 📢 {it['channel_name']}"
            f"{warn_ver}"
        )
        num_buttons.append(Button.inline(str(idx), data=f"ubox_pick:{token}:{idx - 1}".encode()))

    cancel_lbl = "⏭️ Saltar (No convence)" if batch_step is not None else "❌ Cancelar"
    ctok_cue = uuid.uuid4().hex[:8]
    state.pending_manual_prompts[ctok_cue] = {
        "imdb_id": clean_imdb,
        "title": primary_title,
        "year": meta.get("start_year"),
        "is_series": is_series,
        "force_movie_mode": force_movie_mode,
    }
    action_rows = [
        num_buttons,
        [
            Button.inline("🔎 Buscar otro nombre", data=f"ubox_pick:{token}:manual".encode()),
            Button.inline("🌐 Cuevana", data=f"ubox_cue:{ctok_cue}".encode()),
        ],
        [Button.inline(cancel_lbl, data=f"ubox_pick:{token}:cancel".encode())],
    ]
    if batch_step is not None:
        action_rows.append([Button.inline("🛑 Detener lote y ver resumen", data=b"imdbbatch:stop")])

    lines.append("\n👇 **Elige el número para publicar:**")
    await status.edit("\n".join(lines), buttons=action_rows)
    return True


# =========================================================
# RÁFAGA MANUAL DE VIDEOS AL BOT DE CONTROL
# =========================================================
async def _flush_control_burst(chat_id: int):
    try:
        await asyncio.sleep(config.CONTROL_BURST_DEBOUNCE)
    except asyncio.CancelledError:
        return
    finally:
        state.control_burst_timers.pop(chat_id, None)

    items = state.control_incoming_burst.pop(chat_id, [])
    if not items:
        return

    if len(items) == 1:
        it = items[0]
        msg = it["msg"]
        fname = msg.file.name or f"video_{msg.id}.mkv"
        fsize = utils.fmt_mb(msg.file.size or 0)
        mode_txt = (
            "⚡ **Envío directo 24/7** (sin Colab)"
            if utils.is_direct_compatible(msg)
            else "⚙️ **Cola de conversión Colab** (MKV/AVI -> MP4)"
        )
        clean_imdb = utils.extract_clean_imdb(it["raw_text"])
        token = uuid.uuid4().hex[:8]
        state.pending_confirmations[token] = {"kind": "single_upload", "chat_id": chat_id, "entry": it}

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

        await state.control_bot.send_message(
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
        s, e = utils.parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
        if s is not None and e is not None:
            ep_txt = f" -> `{utils.format_ep_code(s, e)}`"
        elif e is not None:
            ep_txt = f" -> `Ep {e:02d}`"
        else:
            ep_txt = ""
        lines.append(f"{i}. `{fname[:36]}`{ep_txt}")
    if len(items) > 12:
        lines.append(f"... y {len(items) - 12} videos más.")

    state.control_pending_burst_items[chat_id] = items
    await state.control_bot.send_message(
        chat_id,
        f"📦 **Recibí un lote de {len(items)} videos:**\n"
        + "\n".join(lines)
        + "\n\n¿Cómo quieres procesarlos y publicarlos?",
        buttons=_control_batch_buttons(chat_id),
    )


# =========================================================
# REGISTRO DE HANDLERS DEL CONTROL BOT 24/7
# =========================================================
def register_control_handlers(bot_cli: TelegramClient):
    @bot_cli.on(events.NewMessage(pattern=r"^/(start|help)$"))
    async def c_help(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        await event.reply(_control_help_text(event.chat_id), buttons=_control_menu_buttons(event.chat_id))

    # =========================================================
    # COMANDOS IPTV
    # =========================================================
    @bot_cli.on(events.NewMessage(pattern=r"^/iptv$"))
    async def c_iptv(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        await _send_iptv_overview(bot_cli, event.chat_id, reply_to_event=event)

    @bot_cli.on(events.NewMessage(pattern=r"^/addpack(?:\s+([\s\S]+))?$"))
    async def c_addpack(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        parsed = _parse_addpack_arg(arg)
        if not parsed:
            await event.reply(
                "📦 **Uso de `/addpack`:**\n"
                "• `/addpack Nombre | https://.../lista.m3u`\n"
                "• `/addpack Nombre | Categoría | https://.../lista.m3u`\n"
                "• `/addpack Nombre https://.../lista.m3u`"
            )
            return

        payload = {"action": "add_pack", **parsed}
        code, res = await utils.post_iptv_async(payload, timeout=45)
        if code != 200 or not res.get("ok"):
            await event.reply(f"❌ Error guardando pack (`{code}`): `{res.get('error') or 'fallo desconocido'}`")
            return

        pack = res.get("pack") or {}
        verb = "agregado" if res.get("created") else "actualizado"
        await event.reply(
            f"✅ **Pack IPTV {verb}:** `#{pack.get('id')}` **{pack.get('name')}**\n"
            f"• Categoría por defecto: `{parsed['default_category']}`\n"
            f"• URL: `{pack.get('m3u_url')}`\n\n"
            "👉 Ejecuta `/checkiptv` para verificar solo los canales nuevos y actualizar `IPTVCache`.",
            buttons=[[Button.inline("🔍 Verificar ahora (Incremental)", data=b"iptv:check:inc")]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/addcanal(?:\s+([\s\S]+))?$"))
    async def c_addcanal(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        parsed = _parse_addcanal_arg(arg)
        if not parsed:
            await event.reply(
                "📡 **Uso de `/addcanal`:**\n"
                "• `/addcanal Nombre | https://.../stream.m3u8`\n"
                "• `/addcanal Nombre | Categoría | https://.../stream.m3u8`\n"
                "• `/addcanal Nombre | Categoría | https://.../stream.m3u8 | https://.../logo.png`\n"
                "• También puedes pegar varias líneas (`Nombre | URL` o bloques `#EXTINF`)."
            )
            return

        kind, body = parsed
        if kind == "bulk":
            code, res = await utils.post_iptv_async({"action": "add_bulk", **body}, timeout=60)
            if code != 200 or not res.get("ok"):
                await event.reply(f"❌ Error guardando canales (`{code}`): `{res.get('error') or 'fallo desconocido'}`")
                return
            await event.reply(
                f"✅ **Carga masiva completada:** `{res.get('created', 0)}` creados, `{res.get('updated', 0)}` actualizados.\n"
                "👉 Ejecuta `/checkiptv` para incorporarlos a `IPTVCache`.",
                buttons=[[Button.inline("🔍 Verificar ahora (Incremental)", data=b"iptv:check:inc")]],
            )
            return

        code, res = await utils.post_iptv_async({"action": "add_channel", **body}, timeout=45)
        if code != 200 or not res.get("ok"):
            await event.reply(f"❌ Error guardando canal (`{code}`): `{res.get('error') or 'fallo desconocido'}`")
            return

        ch = res.get("channel") or {}
        verb = "agregado" if res.get("created") else "actualizado"
        await event.reply(
            f"✅ **Canal IPTV {verb}:** `#{ch.get('id')}` **{ch.get('name')}** (`{ch.get('category')}`)\n"
            "👉 Ejecuta `/checkiptv` para verificarlo y actualizar `IPTVCache`.",
            buttons=[[Button.inline("🔍 Verificar ahora (Incremental)", data=b"iptv:check:inc")]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/delpack(?:\s+(.+))?$"))
    async def c_delpack(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        payload = _build_delete_iptv_payload("delete_pack", arg, "m3u_url")
        if not payload:
            await event.reply("Usa `/delpack <ID | Nombre | URL>` (consulta los IDs con `/iptv`).")
            return
        code, res = await utils.post_iptv_async(payload, timeout=45)
        if code != 200 or not res.get("ok"):
            await event.reply(f"❌ No se pudo eliminar pack (`{code}`): `{res.get('error') or 'no encontrado'}`")
            return
        await event.reply(
            f"🗑️ **Pack eliminado:** **{res.get('deleted')}**\n"
            "👉 Ejecuta `/checkiptv` para refrescar `IPTVCache` sin los canales de ese pack.",
            buttons=[[Button.inline("🔍 Actualizar caché", data=b"iptv:check:inc")]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/delcanal(?:\s+(.+))?$"))
    async def c_delcanal(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        payload = _build_delete_iptv_payload("delete_channel", arg, "stream_url")
        if not payload:
            await event.reply("Usa `/delcanal <ID | Nombre | URL>` (consulta los IDs con `/iptv`).")
            return
        code, res = await utils.post_iptv_async(payload, timeout=45)
        if code != 200 or not res.get("ok"):
            await event.reply(f"❌ No se pudo eliminar canal (`{code}`): `{res.get('error') or 'no encontrado'}`")
            return
        await event.reply(
            f"🗑️ **Canal eliminado:** **{res.get('deleted')}**\n"
            "👉 Ejecuta `/checkiptv` para refrescar `IPTVCache`.",
            buttons=[[Button.inline("🔍 Actualizar caché", data=b"iptv:check:inc")]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/checkiptv(?:\s+(\S+))?$"))
    async def c_checkiptv(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip().lower()

        if arg in ("stop", "cancel", "cancelar", "detener"):
            if not state.iptv_check_state.get("running"):
                await event.reply("ℹ️ No hay ninguna verificación IPTV en curso.")
                return
            state.iptv_check_state["cancel_requested"] = True
            await event.reply("🛑 Cancelación solicitada. Deteniendo workers actuales sin tocar `IPTVCache`...")
            return

        if arg in ("clear", "limpiar", "vaciar"):
            if state.iptv_check_lock.locked():
                await event.reply("⚠️ Hay una verificación en curso. Detenla primero con `/checkiptv stop`.")
                return
            sender_lbl = await _get_sender_label(event)
            code, res = await utils.post_iptv_async({"action": "clear_cache", "updated_by": sender_lbl}, timeout=45)
            if code == 200 and res.get("ok"):
                await event.reply("🧹 **`IPTVCache` vaciado.** La próxima ejecución de `/checkiptv` verificará todas las fuentes.")
            else:
                await event.reply(f"❌ Error vaciando caché (`{code}`): `{res.get('error') or 'fallo'}`")
            return

        if arg not in ("", "full"):
            await event.reply(
                "📺 **Uso de `/checkiptv`:**\n"
                "• `/checkiptv` — Incremental (solo nuevos/caídos; conserva los ya OK)\n"
                "• `/checkiptv full` — Reescanear todas las señales desde cero\n"
                "• `/checkiptv stop` — Detener verificación en curso\n"
                "• `/checkiptv clear` — Vaciar `IPTVCache`"
            )
            return

        sender_lbl = await _get_sender_label(event)
        await _launch_iptv_check(
            bot_cli,
            event.chat_id,
            full=(arg == "full"),
            updated_by=sender_lbl,
            reply_to_event=event,
        )

    # =========================================================
    # COMANDOS EXISTENTES DEL CENTRO DE CONTROL
    # =========================================================
    @bot_cli.on(events.NewMessage(pattern=r"^/canales$"))
    async def c_channels(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        txt, btns = _render_channels_manager(page=0, view="active")
        await event.reply(txt, buttons=btns)

    @bot_cli.on(events.NewMessage(pattern=r"^/eliminar(?:\s+(.+))?$"))
    async def c_eliminar(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        clean_imdb, season = _parse_delete_arg(arg)
        if not clean_imdb:
            state.control_chat_state[event.chat_id] = "awaiting_delete_imdb"
            await event.reply(
                "🗑️ **Eliminar de Uneflix**\n"
                "Envíame el enlace o código IMDb (`tt...`) de la película o serie.\n"
                "*(Para borrar solo una temporada, añade `T2` o `S02`, ej. `tt0903747 T2`)*"
            )
            return
        s_str = str(season) if season is not None else "all"
        scope_txt = f"la **Temporada {season}** de `{clean_imdb}`" if season is not None else f"`{clean_imdb}` completo"
        await event.reply(
            f"⚠️ **¿Eliminar {scope_txt} de Uneflix y del respaldo?**",
            buttons=[[
                Button.inline("🗑️ Sí, eliminar", data=f"ubox_del:{clean_imdb}:{s_str}:yes".encode()),
                Button.inline("❌ Cancelar", data=f"ubox_del:{clean_imdb}:{s_str}:no".encode()),
            ]],
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/escanear$"))
    async def c_rescan(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        m = await event.reply("🔄 Re-escaneando canales de tu cuenta...")
        try:
            agregados = await utils.sync_search_channels()
            if agregados:
                lista = "\n".join(f"• **{cname}** (`{cid}`)" for cid, cname in agregados[:15])
                await m.edit(
                    f"✅ **Se añadieron {len(agregados)} canales nuevos** (activos: `{len(state.SEARCH_CHANNELS)}`):\n{lista}",
                    buttons=[[Button.inline("📢 Gestionar canales", data=b"chmgr:act:0")]],
                )
            else:
                await m.edit(
                    f"ℹ️ No hay canales nuevos. Total activos: `{len(state.SEARCH_CHANNELS)}`.",
                    buttons=[[Button.inline("📢 Ver canales", data=b"chmgr:act:0")]],
                )
        except Exception as exc:
            await m.edit(f"❌ Error al re-escanear: `{exc}`")

    @bot_cli.on(events.NewMessage(pattern=r"^/cuevana(?:\s+(.+))?$"))
    async def c_cuevana(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply("Usa `/cuevana Nombre` o `/cuevana tt1234567 Nombre`.")
            return
        clean_imdb = utils.extract_clean_imdb(arg)
        query = config.IMDB_RE.sub("", arg).strip() if clean_imdb else arg
        if not query and clean_imdb:
            meta = await metadata_engine.resolve_imdb_metadata(clean_imdb)
            query = meta.get("primary_title") or ""
        if not query:
            await event.reply("⚠️ Indica el nombre de la película/serie a buscar en Cuevana.")
            return
        await _run_cuevana_search_flow(event, query=query, imdb_id=clean_imdb)

    @bot_cli.on(events.NewMessage(pattern=r"^/buscar(?:\s+([\s\S]+))?$"))
    async def c_buscar(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply("Usa `/buscar https://www.imdb.com/title/tt...` o `/buscar Nombre`.")
            return
        all_imdbs = utils.extract_all_imdbs(arg)
        if len(all_imdbs) > 1:
            if imdb_batch.is_active(event.chat_id):
                pos, tot, _, _ = imdb_batch.current_info(event.chat_id)
                await event.reply(
                    f"⚠️ Ya tienes un lote IMDb activo (`{pos}/{tot}`). "
                    "Termínalo, pulsa **🛑 Detener lote** o usa `/limpiar`."
                )
                return
            if not state.user_client or not state.user_client.is_connected():
                await event.reply("❌ Falta conectar `USER_SESSION_STRING` para escanear canales.")
                return
            imdb_batch.start_batch(event.chat_id, all_imdbs)
            await event.reply(
                f"🎬 **Lote IMDb iniciado ({len(all_imdbs)} títulos).**\n"
                "Los analizaré uno por uno; los que no existan en canales se anotan solos y paso al siguiente."
            )
            await _run_next_in_imdb_batch(bot_cli, event.chat_id)
            return
        if all_imdbs:
            await _run_imdb_search_flow(event, imdb_id=all_imdbs[0])
        else:
            await _run_imdb_search_flow(event, imdb_id=None, manual_title=arg)

    @bot_cli.on(events.NewMessage(pattern=r"^/(pendientes|cola)$"))
    async def c_pending(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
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
                fid = tg_utils.get_peer_id(rep.fwd_from.from_id)
                info += f"\n↪️ **ID del origen reenviado:** `{fid}`"
        await event.reply(info)

    @bot_cli.on(events.NewMessage(pattern=r"^/testcanal$"))
    async def c_test_dest(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        try:
            sender, ent, kind = await utils.get_dest_sender()
            m = await sender.send_message(ent, "✅ Conexión verificada desde U-Box 24/7. #w_auto_test")
            await asyncio.sleep(1.5)
            try:
                await sender.delete_messages(ent, [m.id])
            except Exception:
                pass
            await event.reply(f"✅ **Canal `{config.DEST_CHAT_ID}` conectado** (vía `{kind}`).")
        except Exception as exc:
            await event.reply(f"❌ {exc}")

    @bot_cli.on(events.NewMessage(pattern=r"^/status$"))
    async def c_status(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        pref = state.chat_lang_pref.get(event.chat_id, "ask")
        u_ok = "✅ Conectado" if (state.user_client and state.user_client.is_connected()) else "❌ Sin USER_SESSION_STRING"
        colab_lbl = "🟢 Conectado" if state.worker_is_online() else "⚪ Apagado"
        meta_lbl = "✅ TMDB + TVMaze" if config.TMDB_API_KEY else "✅ TVMaze + IMDb (sin TMDB_API_KEY)"
        pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
        active_stream = sum(1 for c, _ in state.stream_pool if c.is_connected())
        b_info = imdb_batch.current_info(event.chat_id)
        batch_line = f"\n• Lote IMDb activo: `{b_info[0]}/{b_info[1]}` (`{b_info[2]}`)" if b_info else ""
        if state.iptv_check_state.get("running"):
            iptv_line = f"\n• IPTV Check: 🔄 En curso (`{state.iptv_check_state.get('mode')}`)"
        elif state.iptv_check_state.get("last_summary"):
            iptv_line = f"\n• IPTV Check: `{state.iptv_check_state['last_summary']}`"
        else:
            iptv_line = "\n• IPTV Check: `sin ejecuciones en esta sesión`"
        await event.reply(
            "📡 **Estado del Centro de Control 24/7**\n"
            f"• Destino: `{config.DEST_CHAT_ID}`\n"
            f"• Metadatos: `{meta_lbl}` (caché: `{len(state.metadata_cache)}`)\n"
            f"• Buscador (`user_client`): `{u_ok}`\n"
            f"• Canales activos: `{len(state.SEARCH_CHANNELS)}` | Ignorados: `{len(state.IGNORED_CHANNELS)}`\n"
            f"• Colab Worker (MKV/AVI): **{colab_lbl}** | Pendientes: `{pending_conv}`\n"
            f"• Stream Pool: `{active_stream}/{len(state.stream_pool)}` bots | Idioma: `{pref}`"
            f"{iptv_line}"
            f"{batch_line}"
        )

    @bot_cli.on(events.NewMessage(pattern=r"^/idioma(?:\s+(\w+))?$"))
    async def c_lang(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        arg = (event.pattern_match.group(1) or "").lower()
        if arg in ("spa", "es", "lat", "espanol"):
            state.chat_lang_pref[event.chat_id] = "spa"
            await event.reply("✅ Idioma fijado en **Español/Latino (`spa`)**.")
        elif arg in ("eng", "en", "ingles"):
            state.chat_lang_pref[event.chat_id] = "eng"
            await event.reply("✅ Idioma fijado en **Inglés (`eng`)**.")
        elif arg in ("ask", "preguntar"):
            state.chat_lang_pref[event.chat_id] = "ask"
            await event.reply("✅ Modo **Libre / Preguntar** activado.")
        else:
            await event.reply("Usa `/idioma spa`, `/idioma eng` o `/idioma ask`.")

    @bot_cli.on(events.NewMessage(pattern=r"^/limpiar$"))
    async def c_clean(event):
        if event.out or not utils.is_control_allowed(event.chat_id):
            return
        state.control_incoming_burst.pop(event.chat_id, None)
        state.control_pending_burst_items.pop(event.chat_id, None)
        state.control_pending_single_upload.pop(event.chat_id, None)
        state.control_pending_series_plan.pop(event.chat_id, None)
        state.control_pending_manual_search.pop(event.chat_id, None)
        state.control_chat_state.pop(event.chat_id, None)
        _pending_filter_input.pop(event.chat_id, None)
        imdb_batch.clear(event.chat_id)
        state.pending_search_results.clear()
        state.pending_series_search.clear()
        state.pending_confirmations.clear()
        state.pending_copy_helpers.clear()
        canceled = 0
        async with state.worker_lock:
            for j in state.conversion_jobs.values():
                if j["status"] in ("queued", "processing"):
                    j["cancelled"] = True
                    if j["status"] == "queued":
                        j["status"] = "cancelled"
                    canceled += 1
        await event.reply(f"🧹 Estados limpiados, lote IMDb reiniciado y `{canceled}` trabajos de conversión cancelados.")

    @bot_cli.on(events.CallbackQuery)
    async def c_callbacks(event):
        if not utils.is_control_allowed(event.chat_id):
            await event.answer("Chat no autorizado.", alert=True)
            return

        parts = event.data.decode("utf-8", errors="ignore").split(":")
        head = parts[0]

        try:
            # --- Acciones IPTV ---
            if head == "iptv" and len(parts) >= 2:
                sub = parts[1]
                if sub == "check" and len(parts) == 3:
                    is_full = parts[2] == "full"
                    await event.answer("Iniciando verificación...")
                    sender_lbl = await _get_sender_label(event)
                    await _launch_iptv_check(
                        bot_cli,
                        event.chat_id,
                        full=is_full,
                        updated_by=sender_lbl,
                        reply_to_event=None,
                    )
                    return
                if sub == "stop":
                    if not state.iptv_check_state.get("running"):
                        await event.answer("No hay verificación activa.", alert=True)
                        return
                    state.iptv_check_state["cancel_requested"] = True
                    await event.answer("Cancelando verificación...")
                    return
                if sub == "clear" and len(parts) == 3:
                    ans = parts[2]
                    if ans == "ask":
                        await event.answer()
                        await bot_cli.send_message(
                            event.chat_id,
                            "⚠️ **¿Seguro que quieres vaciar `IPTVCache`?**\n"
                            "La próxima verificación escaneará todas las fuentes desde cero.",
                            buttons=[[
                                Button.inline("🗑️ Sí, vaciar", data=b"iptv:clear:yes"),
                                Button.inline("❌ Cancelar", data=b"iptv:clear:no"),
                            ]],
                        )
                        return
                    if ans == "no":
                        await event.edit("❌ Operación cancelada.")
                        await event.answer("Cancelado")
                        return
                    if ans == "yes":
                        if state.iptv_check_lock.locked():
                            await event.answer("Detén primero el check activo.", alert=True)
                            return
                        sender_lbl = await _get_sender_label(event)
                        code, res = await utils.post_iptv_async(
                            {"action": "clear_cache", "updated_by": sender_lbl}, timeout=45
                        )
                        if code == 200 and res.get("ok"):
                            await event.edit("🧹 **`IPTVCache` vaciado correctamente.**")
                            await event.answer("Caché vaciado")
                        else:
                            await event.edit(f"❌ Error vaciando caché (`{code}`): `{res.get('error') or 'fallo'}`")
                            await event.answer("Error", alert=True)
                        return

            # --- Control de Lote IMDb (detener / saltar faltante tras búsqueda manual) ---
            if head == "imdbbatch" and len(parts) >= 2:
                sub = parts[1]
                if sub == "stop":
                    state.control_chat_state.pop(event.chat_id, None)
                    state.control_pending_manual_search.pop(event.chat_id, None)
                    report = imdb_batch.stop(event.chat_id)
                    await event.edit("🛑 **Lote IMDb detenido.**")
                    await event.answer("Lote detenido")
                    if report:
                        await utils.send_chunked_list(bot_cli, event.chat_id, report[0], report[1])
                    return
                if sub == "skipnf" and len(parts) == 3:
                    mtok = parts[2]
                    ctx = state.pending_manual_prompts.pop(mtok, None)
                    b_step = ctx.get("batch_step") if ctx else None
                    if ctx and b_step is not None:
                        imdb_batch.record_item(
                            event.chat_id,
                            "not_found",
                            ctx.get("imdb_id"),
                            ctx.get("title") or ctx.get("imdb_id"),
                            ctx.get("year"),
                            extra="no encontrada en canales",
                        )
                    await event.edit("🔍 Anotada en no encontradas. Avanzando al siguiente título...")
                    await event.answer("Siguiente")
                    await _finish_batch_step(bot_cli, event.chat_id, expected_step=b_step)
                    return

            # --- Cancelar trabajo Colab ---
            if head == "wjob" and len(parts) == 3 and parts[1] == "cancel":
                jid = parts[2]
                async with state.worker_lock:
                    j = state.conversion_jobs.get(jid)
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

            # --- Gestor de canales ---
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
                    if cid in state.SEARCH_CHANNELS:
                        state.SEARCH_CHANNELS.remove(cid)
                    state.IGNORED_CHANNELS.add(cid)
                    state.save_channels_cfg()
                    txt, btns = _render_channels_manager(page=page, view="active")
                    await event.edit(txt, buttons=btns)
                    await event.answer(f"Quitado: {state.channel_names.get(cid, str(cid))[:25]}")
                    return
                if sub == "add" and len(parts) == 4:
                    cid, page = int(parts[2]), int(parts[3])
                    state.IGNORED_CHANNELS.discard(cid)
                    if cid not in state.SEARCH_CHANNELS and cid != config.DEST_CHAT_ID:
                        state.SEARCH_CHANNELS.append(cid)
                    state.save_channels_cfg()
                    txt, btns = _render_channels_manager(page=page, view="ignored")
                    await event.edit(txt, buttons=btns)
                    await event.answer(f"Restaurado: {state.channel_names.get(cid, str(cid))[:25]}")
                    return
                if sub == "rescan":
                    await event.answer("🔄 Re-escaneando...")
                    try:
                        agregados = await utils.sync_search_channels()
                        txt, btns = _render_channels_manager(page=0, view="active")
                        extra = f"\n\n✅ **+{len(agregados)} canales nuevos.**" if agregados else "\n\nℹ️ *Sin canales nuevos.*"
                        await event.edit(txt + extra, buttons=btns)
                    except Exception as exc:
                        await event.answer(f"Error: {exc}", alert=True)
                    return

            # --- Selector de packs de series (paginado 3/pág, máx 5 packs) ---
            if head == "spack" and len(parts) >= 3:
                token = parts[1]
                action = parts[2]
                bundle = state.pending_series_search.get(token)
                if not bundle:
                    await event.answer("Esta búsqueda ya expiró.", alert=True)
                    return

                if action == "cancel":
                    state.pending_series_search.pop(token, None)
                    b_step = bundle.get("batch_step")
                    if b_step is not None:
                        imdb_batch.record_item(
                            event.chat_id, "cancelled", bundle.get("imdb_id"), bundle.get("title"), bundle.get("year")
                        )
                        await event.edit(f"⏭️ Saltada: **{bundle['title']}** (anotada en canceladas).")
                        await event.answer("Saltada")
                        await _finish_batch_step(bot_cli, event.chat_id, expected_step=b_step)
                        return
                    await event.edit(f"❌ Búsqueda cancelada para **{bundle['title']}**.")
                    await event.answer("Cancelada")
                    return

                if action == "page" and len(parts) == 4:
                    txt, btns = _render_series_packs_page(token, bundle, page=int(parts[3]))
                    await event.edit(txt, buttons=btns)
                    await event.answer()
                    return

                if action == "pick" and len(parts) == 4:
                    idx = int(parts[3])
                    if not (0 <= idx < len(bundle["packs"])):
                        await event.answer("Pack no disponible.", alert=True)
                        return
                    pack = bundle["packs"][idx]
                    txt, btns = _render_pack_seasons_view(token, bundle, str(idx), pack)
                    await event.edit(txt, buttons=btns)
                    await event.answer(f"Pack {idx + 1}")
                    return

                if action == "hybrid":
                    hybrid = search_engine.build_hybrid_pack(
                        bundle["packs"], bundle["meta"], lang_pref=bundle["lang_pref"]
                    )
                    if not hybrid:
                        await event.answer("Se necesitan al menos 1 pack limpio para armar el híbrido.", alert=True)
                        return
                    bundle["hybrid_pack"] = hybrid
                    txt, btns = _render_pack_seasons_view(token, bundle, "h", hybrid)
                    await event.edit(txt, buttons=btns)
                    await event.answer(f"Híbrido: +{hybrid.get('filled_count', 0)} rellenos")
                    return

                if action == "filter":
                    txt, btns = _render_filter_menu(token, bundle)
                    await event.edit(txt, buttons=btns)
                    await event.answer()
                    return

                if action == "top5":
                    state.pending_series_search.pop(token, None)
                    await event.answer("Cambiando a Top 5...")
                    await _run_imdb_search_flow(
                        event,
                        imdb_id=bundle.get("imdb_id"),
                        force_movie_mode=True,
                        chat_id_override=event.chat_id,
                        batch_step=bundle.get("batch_step"),
                    )
                    return

                if action == "manual":
                    state.pending_series_search.pop(token, None)
                    state.control_pending_manual_search[event.chat_id] = {
                        "imdb_id": bundle.get("imdb_id"),
                        "title": bundle.get("title"),
                        "year": bundle.get("year"),
                        "is_series": True,
                        "force_movie_mode": False,
                        "batch_step": bundle.get("batch_step"),
                    }
                    state.control_chat_state[event.chat_id] = "awaiting_manual_query"
                    imdb_txt = f"\nMantendré el IMDb `{bundle['imdb_id']}` para publicarlo." if bundle.get("imdb_id") else ""
                    await event.edit(
                        "🔎 **Búsqueda manual en canales**\n"
                        f"Escribe el nombre exacto o palabras clave (ej. `{bundle.get('title', 'Nombre')} {bundle.get('year') or ''}`)."
                        f"{imdb_txt}"
                    )
                    await event.answer("Escribe el nombre")
                    return

            # --- Filtros en memoria (sin re-escanear Telegram) ---
            if head == "sflt" and len(parts) >= 3:
                token = parts[1]
                sub = parts[2]
                bundle = state.pending_series_search.get(token)
                if not bundle:
                    await event.answer("Esta búsqueda ya expiró.", alert=True)
                    return
                fcfg = bundle.setdefault("filter_cfg", {"exclude_tokens": [], "only_year": None, "clean_only": False})

                if sub == "custom":
                    _pending_filter_input[event.chat_id] = token
                    state.control_chat_state[event.chat_id] = "awaiting_filter_exclude"
                    await event.edit(
                        "✍️ **Excluir palabras en memoria**\n"
                        "Escribe las palabras que quieres ocultar separadas por coma o espacio (ej. `omniverse supremacia reboot`)."
                    )
                    await event.answer("Escribe palabras")
                    return

                if sub == "ex" and len(parts) == 4:
                    tok = parts[3]
                    lst = list(fcfg.get("exclude_tokens") or [])
                    if tok in lst:
                        lst.remove(tok)
                    else:
                        lst.append(tok)
                    fcfg["exclude_tokens"] = lst
                elif sub == "clean":
                    fcfg["clean_only"] = not bool(fcfg.get("clean_only"))
                elif sub == "year":
                    sy = bundle["meta"].get("start_year")
                    fcfg["only_year"] = None if fcfg.get("only_year") else sy
                elif sub == "reset":
                    fcfg["exclude_tokens"] = []
                    fcfg["only_year"] = None
                    fcfg["clean_only"] = False

                bundle["packs"] = search_engine.apply_series_filter(
                    bundle["raw_candidates"],
                    bundle["meta"],
                    lang_pref=bundle["lang_pref"],
                    filter_cfg=fcfg,
                    max_packs=config.MAX_SERIES_PACKS,
                )
                txt, btns = _render_filter_menu(token, bundle)
                await event.edit(txt, buttons=btns)
                await event.answer(f"Packs: {len(bundle['packs'])}")
                return

            # --- Vista interna de un Pack (temporadas + lista completa) ---
            if head == "sview" and len(parts) == 4:
                _, token, pack_key, choice = parts
                bundle = state.pending_series_search.get(token)
                if not bundle:
                    await event.answer("Esta búsqueda ya expiró.", alert=True)
                    return

                if pack_key == "h":
                    pack = bundle.get("hybrid_pack")
                else:
                    idx = int(pack_key)
                    pack = bundle["packs"][idx] if 0 <= idx < len(bundle["packs"]) else None

                if not pack:
                    await event.answer("Pack no encontrado.", alert=True)
                    return

                if choice == "list":
                    await event.answer("Enviando lista completa...")
                    ep_lines = search_engine.format_pack_episode_lines(pack, bundle["meta"])
                    hdr = (
                        f"📋 **Lista completa — {bundle['title']}** "
                        f"({pack['channel_name']} | `{pack['signature']}` | {pack['total_eps']} eps):"
                    )
                    await utils.send_chunked_list(bot_cli, event.chat_id, hdr, ep_lines)
                    return

                if choice == "all":
                    sel = sorted(pack["seasons"].keys())
                    lbl = f"{bundle['title']} — Todas ({len(sel)} temps)"
                elif choice.startswith("s") and choice[1:].isdigit():
                    s_num = int(choice[1:])
                    sel = [s_num]
                    lbl = f"{bundle['title']} — Temporada {s_num}"
                else:
                    await event.answer("Opción no válida.", alert=True)
                    return

                eps_sel = [ep for s in sel for ep in pack["seasons"].get(s, [])]
                if not eps_sel:
                    await event.answer("Sin capítulos en esa selección.", alert=True)
                    return

                direct_cnt = sum(1 for ep in eps_sel if ep["is_direct"])
                conv_cnt = len(eps_sel) - direct_cnt
                total_bytes = sum(ep["size_bytes"] for ep in eps_sel)
                note_colab = (
                    "⚡ **100% directo 24/7 (sin Colab)**"
                    if conv_cnt == 0
                    else f"⚙️ **{conv_cnt} caps requieren Colab** (se encola en orden)"
                )

                ctok = uuid.uuid4().hex[:8]
                state.pending_confirmations[ctok] = {
                    "kind": "picked_series",
                    "chat_id": event.chat_id,
                    "bundle": bundle,
                    "pack": pack,
                    "seasons": sel,
                    "label": lbl,
                }
                await event.answer("Elige el plan")
                await event.edit(
                    f"📺 **¿Confirmas publicar {lbl}?**\n"
                    f"• Pack: **{pack['channel_name']}** (`{pack['signature']}`) | ⭐ **{pack['score']}/100**\n"
                    f"• Capítulos: **{len(eps_sel)}** (`{eps_sel[0]['ep_code']}` – `{eps_sel[-1]['ep_code']}`)\n"
                    f"• Formato: **{direct_cnt}** ⚡directos | **{conv_cnt}** ⚙️MKV/AVI\n"
                    f"• Peso aprox.: `{utils.fmt_gb(total_bytes)}` | {note_colab}\n\n"
                    "👇 **Elige el plan para publicarla en U-Box:**",
                    buttons=_control_tier_buttons("conf", ctok),
                )
                return

            # --- Atajo copiar código serie ---
            if head == "sercopy" and len(parts) == 3:
                _, token, tier = parts
                base_str = state.pending_copy_helpers.get(token)
                if not base_str:
                    await event.answer("Este atajo ya expiró.", alert=True)
                    return
                await event.answer(f"Texto con {tier} enviado abajo")
                await bot_cli.send_message(event.chat_id, f"`{base_str} {tier}`")
                return

            # --- Confirmación final de publicación ---
            if head == "conf" and len(parts) == 3:
                _, token, ans = parts
                item = state.pending_confirmations.pop(token, None)
                if not item:
                    await event.answer("Esta confirmación ya expiró.", alert=True)
                    return

                b_bundle = item.get("bundle") or {}
                b_step = b_bundle.get("batch_step")

                if ans == "no":
                    if b_step is not None:
                        imdb_batch.record_item(
                            item["chat_id"],
                            "cancelled",
                            b_bundle.get("imdb_id"),
                            b_bundle.get("title"),
                            b_bundle.get("year"),
                        )
                        await event.edit(
                            f"⏭️ Cancelada: **{b_bundle.get('title', 'Sin título')}** (anotada en canceladas)."
                        )
                        await event.answer("Saltada")
                        await _finish_batch_step(bot_cli, item["chat_id"], expected_step=b_step)
                        return
                    await event.edit("❌ Operación cancelada.")
                    await event.answer("Cancelado")
                    return

                if ans == "setimdb" and item["kind"] == "single_upload":
                    state.control_pending_single_upload[item["chat_id"]] = item["entry"]
                    state.control_chat_state[item["chat_id"]] = "awaiting_single_imdb"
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
                    if b_step is not None:
                        imdb_batch.record_item(
                            item["chat_id"],
                            "selected",
                            b_bundle.get("imdb_id"),
                            b_bundle.get("title"),
                            b_bundle.get("year"),
                            extra=tier_choice or "solo canal",
                        )
                        await _finish_batch_step(bot_cli, item["chat_id"], expected_step=b_step)
                elif item["kind"] == "picked_series":
                    await event.edit(
                        f"✅ **Iniciando {item['label']}**"
                        + (f" (plan `{tier_choice}`)" if tier_choice else "")
                        + "..."
                    )
                    asyncio.create_task(
                        _process_picked_series_247(
                            item["chat_id"], item["bundle"], item["pack"], item["seasons"], tier=tier_choice
                        )
                    )
                    if b_step is not None:
                        imdb_batch.record_item(
                            item["chat_id"],
                            "selected",
                            b_bundle.get("imdb_id"),
                            item["label"],
                            b_bundle.get("year"),
                            extra=tier_choice or "solo canal",
                        )
                        await _finish_batch_step(bot_cli, item["chat_id"], expected_step=b_step)
                elif item["kind"] == "cuevana_import":
                    srv = item["server"]
                    label = f"{item['title']} [{srv['lang']} • {srv['server']}]"
                    await event.edit(
                        f"⚙️ **Encolando desde Cuevana para Colab:**\n"
                        f"• **{item['title']}**\n"
                        f"• Idioma/Servidor: `{srv['lang']} — {srv['server']}`"
                        + (f"\n• Plan: `{tier_choice}`" if tier_choice else "")
                    )
                    asyncio.create_task(
                        _enqueue_conversion_job(
                            chat_id=item["chat_id"],
                            label=label,
                            imdb_id=item.get("imdb_id"),
                            tier=tier_choice,
                            items=[{
                                "is_web_import": True,
                                "source_url": srv["url"],
                                "referer": item["page_url"],
                                "lang_label": srv["lang"],
                                "server_name": srv["server"],
                                "title": item["title"],
                                "filename": utils.clean_filename(item["title"], 0),
                                "is_direct": False,
                            }],
                        )
                    )
                return

            # --- Búsqueda en Cuevana ---
            if head == "ubox_cue" and len(parts) == 2:
                mtok = parts[1]
                ctx = state.pending_manual_prompts.pop(mtok, None)
                if not ctx or not ctx.get("title"):
                    await event.answer("Esta búsqueda ya expiró.", alert=True)
                    return
                await event.answer("Buscando en Cuevana...")
                msg_box = await event.get_message()
                await _run_cuevana_search_flow(event, query=ctx["title"], imdb_id=ctx.get("imdb_id"), edit_msg=msg_box)
                return

            if head == "cue_pick" and len(parts) == 3:
                _, ctok, choice = parts
                bundle = state.pending_cuevana_search.pop(ctok, None)
                if not bundle:
                    await event.answer("Esta búsqueda en Cuevana expiró.", alert=True)
                    return
                if choice == "cancel":
                    await event.edit("❌ Búsqueda en Cuevana cancelada.")
                    await event.answer("Cancelado")
                    return
                chosen = bundle["items"][int(choice)]
                if chosen["kind"] == "serie":
                    await event.edit(
                        f"📺 **{chosen['title']}** es una serie en Cuevana (`{chosen['url']}`).\n"
                        "*(Por ahora la importación directa desde Cuevana soporta películas; para series usa la búsqueda en canales).*"
                    )
                    await event.answer("Serie detectada")
                    return

                await event.answer("Cargando servidores...")
                await event.edit(f"⏳ Obteniendo idiomas y servidores de **{chosen['title']}**...")
                try:
                    title, servers = await asyncio.to_thread(_cuevana_servers_sync, chosen["url"])
                except Exception as exc:
                    await event.edit(f"❌ Error leyendo servidores: `{exc}`")
                    return
                if not servers:
                    await event.edit(f"😕 No encontré servidores reproducibles en **{chosen['title']}**.")
                    return

                stok = uuid.uuid4().hex[:8]
                state.pending_cuevana_servers[stok] = {
                    "chat_id": bundle["chat_id"],
                    "imdb_id": bundle.get("imdb_id"),
                    "title": title,
                    "page_url": chosen["url"],
                    "servers": servers[:12],
                }
                lang_icon = lambda l: "🇲🇽" if "lat" in l.lower() else ("🇪🇸" if "cast" in l.lower() or "esp" in l.lower() else "🇺🇸")
                btns = [
                    [Button.inline(f"{lang_icon(s['lang'])} {s['lang']} — {s['server']}", data=f"cue_srv:{stok}:{i}".encode())]
                    for i, s in enumerate(servers[:12])
                ]
                btns.append([Button.inline("❌ Cancelar", data=f"cue_srv:{stok}:cancel".encode())])
                await event.edit(
                    f"🎬 **{title}**\n"
                    + (f"🆔 IMDb: `{bundle['imdb_id']}`\n" if bundle.get("imdb_id") else "")
                    + "\n👇 **Elige el idioma y servidor a descargar (vía Colab):**",
                    buttons=btns,
                )
                return

            if head == "cue_srv" and len(parts) == 3:
                _, stok, choice = parts
                sbundle = state.pending_cuevana_servers.pop(stok, None)
                if not sbundle:
                    await event.answer("Esta lista de servidores expiró.", alert=True)
                    return
                if choice == "cancel":
                    await event.edit("❌ Importación cancelada.")
                    await event.answer("Cancelado")
                    return

                srv = sbundle["servers"][int(choice)]
                ctok = uuid.uuid4().hex[:8]
                state.pending_confirmations[ctok] = {
                    "kind": "cuevana_import",
                    "chat_id": sbundle["chat_id"],
                    "imdb_id": sbundle.get("imdb_id"),
                    "title": sbundle["title"],
                    "page_url": sbundle["page_url"],
                    "server": srv,
                }
                has_imdb = bool(utils.extract_clean_imdb(sbundle.get("imdb_id")))
                btns = (
                    _control_tier_buttons("conf", ctok)
                    if has_imdb
                    else [[Button.inline("✅ Sí, encolar en Colab", data=f"conf:{ctok}:ask".encode()), Button.inline("❌ Cancelar", data=f"conf:{ctok}:no".encode())]]
                )
                await event.answer(f"{srv['lang']} — {srv['server']}")
                await event.edit(
                    f"🌐 **¿Confirmas descargar desde Cuevana (Colab)?**\n"
                    f"• Título: **{sbundle['title']}**\n"
                    f"• Opción: `{srv['lang']} — {srv['server']}`"
                    + (f"\n• IMDb: `{sbundle['imdb_id']}`" if has_imdb else ""),
                    buttons=btns,
                )
                return

            # --- Búsqueda manual ---
            if head == "ubox_manual" and len(parts) == 2:
                mtok = parts[1]
                ctx = state.pending_manual_prompts.pop(mtok, None)
                if not ctx:
                    await event.answer("Esta búsqueda ya expiró.", alert=True)
                    return
                state.control_pending_manual_search[event.chat_id] = ctx
                state.control_chat_state[event.chat_id] = "awaiting_manual_query"
                imdb_txt = f"\nMantendré el IMDb `{ctx['imdb_id']}` para publicarlo." if ctx.get("imdb_id") else ""
                await event.edit(
                    "🔎 **Búsqueda manual en canales**\n"
                    "Escribe el nombre exacto o palabras clave (ej. `It 2017` o `Eso`)."
                    f"{imdb_txt}"
                )
                await event.answer("Escribe el nombre")
                return

            # --- Selección de película Top 5 ---
            if head == "ubox_pick" and len(parts) == 3:
                _, token, choice = parts
                bundle = state.pending_search_results.pop(token, None)
                if not bundle:
                    await event.answer("Esta lista ya expiró.", alert=True)
                    return
                if choice == "cancel":
                    b_step = bundle.get("batch_step")
                    if b_step is not None:
                        imdb_batch.record_item(
                            event.chat_id, "cancelled", bundle.get("imdb_id"), bundle.get("title"), bundle.get("year")
                        )
                        await event.edit(f"⏭️ Saltada: **{bundle['title']}** (anotada en canceladas).")
                        await event.answer("Saltada")
                        await _finish_batch_step(bot_cli, event.chat_id, expected_step=b_step)
                        return
                    await event.edit(f"❌ Búsqueda cancelada para **{bundle['title']}**.")
                    await event.answer("Cancelada")
                    return
                if choice == "manual":
                    state.control_pending_manual_search[event.chat_id] = {
                        "imdb_id": bundle.get("imdb_id"),
                        "title": bundle.get("title"),
                        "year": bundle.get("year"),
                        "is_series": False,
                        "force_movie_mode": False,
                        "batch_step": bundle.get("batch_step"),
                    }
                    state.control_chat_state[event.chat_id] = "awaiting_manual_query"
                    imdb_txt = f"\nMantendré el IMDb `{bundle['imdb_id']}` para publicarlo." if bundle.get("imdb_id") else ""
                    await event.edit(
                        "🔎 **Búsqueda manual en canales**\n"
                        "Escribe el nombre exacto o palabras clave (ej. `It 2017` o `Eso`)."
                        f"{imdb_txt}"
                    )
                    await event.answer("Escribe el nombre")
                    return

                idx = int(choice)
                chosen = bundle["items"][idx]
                mode_txt = (
                    "⚡ **Envío directo 24/7** (sin Colab)"
                    if chosen["is_direct"]
                    else "⚙️ **Cola de conversión Colab** (MKV/AVI -> MP4)"
                )
                ctok = uuid.uuid4().hex[:8]
                state.pending_confirmations[ctok] = {
                    "kind": "picked_movie",
                    "chat_id": event.chat_id,
                    "chosen": chosen,
                    "bundle": bundle,
                }
                has_imdb = bool(utils.extract_clean_imdb(bundle.get("imdb_id")))
                btns = (
                    _control_tier_buttons("conf", ctok)
                    if has_imdb
                    else [[
                        Button.inline("✅ Sí, subir", data=f"conf:{ctok}:ask".encode()),
                        Button.inline("❌ Cancelar", data=f"conf:{ctok}:no".encode()),
                    ]]
                )
                await event.answer(f"Opción #{idx + 1}")
                await event.edit(
                    f"🎬 **¿Confirmas publicar esta opción?**\n"
                    f"• Archivo: `{chosen['label']}`\n"
                    f"• Canal: **{chosen['channel_name']}** | ⭐ `{chosen['total']}/100` | {chosen['lang_badge']} | 📦 `{chosen['gb']:.2f} GB`\n"
                    f"• Acción: {mode_txt}",
                    buttons=btns,
                )
                return

            # --- Preferencia de idioma ---
            if head == "pref" and len(parts) == 2:
                state.chat_lang_pref[event.chat_id] = parts[1]
                await event.edit(_control_help_text(event.chat_id), buttons=_control_menu_buttons(event.chat_id))
                await event.answer(f"Idioma: {parts[1]}")
                return

            # --- Botones del menú principal ---
            if head == "act" and len(parts) == 2:
                sub = parts[1]
                if sub == "status":
                    pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
                    await event.answer(
                        f"Canales: {len(state.SEARCH_CHANNELS)} | Colab: {'ON' if state.worker_is_online() else 'OFF'} | Pendientes: {pending_conv}",
                        alert=True,
                    )
                elif sub == "iptv":
                    await event.answer("Consultando IPTV...")
                    await _send_iptv_overview(bot_cli, event.chat_id, reply_to_event=None)
                elif sub == "pending":
                    txt, btns = _render_pending_jobs_text()
                    await bot_cli.send_message(event.chat_id, txt, buttons=btns or None)
                    await event.answer()
                elif sub == "testdest":
                    try:
                        _, _, kind = await utils.get_dest_sender()
                        await event.answer(f"Canal {config.DEST_CHAT_ID} OK (vía {kind})", alert=True)
                    except Exception:
                        await event.answer("No resuelto aún. Envía /testcanal.", alert=True)
                elif sub == "rescan":
                    await event.answer("🔄 Re-escaneando...")
                    try:
                        agregados = await utils.sync_search_channels()
                        await bot_cli.send_message(
                            event.chat_id,
                            f"✅ Canales activos: `{len(state.SEARCH_CHANNELS)}` (`+{len(agregados)}` nuevos).",
                            buttons=[[Button.inline("📢 Gestionar canales", data=b"chmgr:act:0")]],
                        )
                    except Exception as exc:
                        await bot_cli.send_message(event.chat_id, f"❌ Error: `{exc}`")
                elif sub == "clean":
                    async with state.worker_lock:
                        for j in state.conversion_jobs.values():
                            if j["status"] in ("queued", "processing"):
                                j["cancelled"] = True
                                if j["status"] == "queued":
                                    j["status"] = "cancelled"
                    await event.answer("🧹 Cola de conversión limpiada", alert=True)
                elif sub == "delete":
                    state.control_chat_state[event.chat_id] = "awaiting_delete_imdb"
                    await bot_cli.send_message(
                        event.chat_id,
                        "🗑️ **Eliminar de Uneflix**\n"
                        "Envíame el enlace o código IMDb (`tt...`) — o `tt... T2` para borrar solo una temporada.",
                    )
                    await event.answer()
                return

            # --- Eliminación (película, serie completa o temporada) ---
            if head == "ubox_del" and len(parts) in (3, 4):
                if len(parts) == 3:
                    _, imdb_id, ans = parts
                    season_num = None
                else:
                    _, imdb_id, s_str, ans = parts
                    season_num = int(s_str) if s_str.isdigit() else None

                if ans != "yes":
                    await event.edit("❌ Eliminación cancelada.")
                    await event.answer("Cancelado")
                    return
                await event.answer("Eliminando...")
                scope_lbl = f"`{imdb_id}` (Temporada {season_num})" if season_num is not None else f"`{imdb_id}`"
                await event.edit(f"⏳ Eliminando {scope_lbl} de Uneflix...")

                del_payload = {"imdb_id": imdb_id}
                if season_num is not None:
                    del_payload["season"] = season_num

                status_code, result = await asyncio.to_thread(utils.post_delete_sync, del_payload)
                if result.get("ok"):
                    kind_lbl = (
                        f"Temporada {season_num} eliminada"
                        if season_num is not None
                        else ("Serie eliminada" if result.get("type") == "series" else "Película eliminada")
                    )
                    bk_line = ""
                    if config.BACKUP_CHAT_ID:
                        del_cnt, bk_err = await publishing.delete_from_backup(imdb_id, season=season_num)
                        if bk_err:
                            bk_line = f"\n💾 Respaldo: ⚠️ {del_cnt} borrado(s), error: `{bk_err}`"
                        else:
                            bk_line = f"\n💾 Respaldo: `{del_cnt}` mensaje(s) borrado(s) (vault intacto)"
                    await event.edit(
                        f"🗑️ **{kind_lbl} de Uneflix:** `{result.get('title')}` (`{imdb_id}`){bk_line}"
                    )
                else:
                    await event.edit(f"❌ **Error ({status_code}):** {result.get('error', 'No se pudo eliminar')}")
                return

            # --- Modos de ráfaga manual ---
            if head == "bmode" and len(parts) == 3:
                cid, mode = int(parts[1]), parts[2]
                items = state.control_pending_burst_items.get(cid, [])
                if mode == "clear":
                    state.control_pending_burst_items.pop(cid, None)
                    state.control_pending_series_plan.pop(cid, None)
                    state.control_chat_state.pop(cid, None)
                    await event.edit("🗑️ Ráfaga descartada.")
                    await event.answer("Descartada")
                    return
                if not items:
                    await event.answer("Ya no hay videos en esa ráfaga.", alert=True)
                    return

                if mode == "series":
                    state.control_chat_state[cid] = "awaiting_series_imdb"
                    await event.edit(
                        f"📺 **Lote de Serie ({len(items)} videos).**\n"
                        "Envíame ahora el **código o enlace IMDb de la serie** (ej. `tt0903747`, `tt0903747 S02E01` o `tt0903747 Temp 2`)."
                    )
                    await event.answer("Esperando IMDb")
                    return

                if mode == "album":
                    state.control_pending_burst_items.pop(cid, None)
                    state.control_chat_state.pop(cid, None)
                    prepared = []
                    for idx, it in enumerate(items, start=1):
                        fname = it["msg"].file.name or f"video_{it['msg'].id}.mkv"
                        s_det, e_det = utils.parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
                        prepared.append({
                            "msg": it["msg"],
                            "raw_text": it["raw_text"],
                            "clean_base": os.path.splitext(utils.clean_filename(fname, it["msg"].id))[0],
                            "ep_code": utils.format_ep_code(s_det, e_det),
                            "s_num": s_det or 1,
                            "e_num": e_det or idx,
                        })
                    await event.edit(f"📦 **Lote de {len(prepared)} videos en marcha...**")
                    await event.answer("Iniciando")
                    asyncio.create_task(_process_manual_batch_247(cid, prepared, "Videos", imdb_code=None))
                    return

                if mode == "singles":
                    state.control_pending_burst_items.pop(cid, None)
                    state.control_chat_state.pop(cid, None)
                    await event.edit(f"🎬 **Procesando {len(items)} videos 1 por 1...**")
                    await event.answer("Encolados")
                    for it in items:
                        asyncio.create_task(_process_manual_single_247(cid, it))
                    return

            # --- Lista completa en lote manual de serie ---
            if head == "sbatchlist" and len(parts) == 2:
                cid = int(parts[1])
                plan = state.control_pending_series_plan.get(cid)
                if not plan:
                    await event.answer("Ese plan ya expiró.", alert=True)
                    return
                await event.answer("Enviando lista completa...")
                lines = [
                    f"{idx}. `{fi['ep_code']}` ← `{fi['clean_base']}`"
                    for idx, fi in enumerate(plan["items"], start=1)
                ]
                hdr = f"📋 **Lista completa del lote manual (`{plan['imdb']}` — {len(plan['items'])} episodios):**"
                await utils.send_chunked_list(bot_cli, event.chat_id, hdr, lines)
                return

            # --- Confirmación de lote manual de serie ---
            if head == "sbatch" and len(parts) == 3:
                cid, act = int(parts[1]), parts[2]
                plan = state.control_pending_series_plan.pop(cid, None)
                state.control_pending_burst_items.pop(cid, None)
                state.control_chat_state.pop(cid, None)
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
                    _process_manual_batch_247(
                        cid, plan["items"], f"Serie {plan['imdb']}", imdb_code=plan["imdb"], tier=tier_choice
                    )
                )
                return

            # --- Editar IMDb de un envío directo reciente ---
            if head == "imdb" and len(parts) == 3:
                sub, card_id = parts[1], int(parts[2])
                rec = next((x for x in state.delivered_records if x["dest_card_id"] == card_id), None)
                if sub == "skip":
                    if rec and not rec["imdb"]:
                        rec["imdb"] = "SKIPPED"
                    await event.edit("👌 Listo.")
                    await event.answer("Listo")
                elif sub == "add":
                    if rec:
                        rec["imdb"] = None
                        state.delivered_records.remove(rec)
                        state.delivered_records.append(rec)
                    await event.edit("🔎 **Escribe aquí el código o enlace IMDb** (ej. `tt10872600` o `tt0903747 S01E01`).")
                    await event.answer("Esperando IMDb")
        except Exception as exc:
            print(f"[CONTROL CALLBACK ERROR] {exc}", flush=True)
            try:
                await event.answer(f"Error: {str(exc)[:160]}", alert=True)
            except Exception:
                pass

    @bot_cli.on(events.NewMessage)
    async def c_messages(event):
        if event.out or event.chat_id == config.DEST_CHAT_ID:
            return
        if not utils.is_control_allowed(event.chat_id):
            return

        msg = event.message
        text = (event.raw_text or "").strip()
        state_val = state.control_chat_state.get(event.chat_id)

        if (not msg or not msg.file) and not text.startswith("/") and text:
            clean_imdb = utils.extract_clean_imdb(text)

            if state_val == "awaiting_filter_exclude":
                token = _pending_filter_input.pop(event.chat_id, None)
                state.control_chat_state.pop(event.chat_id, None)
                bundle = state.pending_series_search.get(token) if token else None
                if not bundle:
                    await event.reply("⚠️ Esa búsqueda ya expiró.")
                    return
                words = [utils.norm_text(w) for w in re.split(r"[,\s]+", text) if utils.norm_text(w)]
                fcfg = bundle.setdefault("filter_cfg", {"exclude_tokens": [], "only_year": None, "clean_only": False})
                cur = list(fcfg.get("exclude_tokens") or [])
                for w in words:
                    if w not in cur:
                        cur.append(w)
                fcfg["exclude_tokens"] = cur
                bundle["packs"] = search_engine.apply_series_filter(
                    bundle["raw_candidates"],
                    bundle["meta"],
                    lang_pref=bundle["lang_pref"],
                    filter_cfg=fcfg,
                    max_packs=config.MAX_SERIES_PACKS,
                )
                txt, btns = _render_series_packs_page(token, bundle, page=0)
                await event.reply(txt, buttons=btns)
                return

            if state_val == "awaiting_delete_imdb":
                del_imdb, del_season = _parse_delete_arg(text)
                if not del_imdb:
                    await event.reply("⚠️ Envíame un enlace o código IMDb válido (ej. `tt5727208` o `tt0903747 T2`).")
                    return
                state.control_chat_state.pop(event.chat_id, None)
                s_str = str(del_season) if del_season is not None else "all"
                scope_txt = f"la **Temporada {del_season}** de `{del_imdb}`" if del_season is not None else f"`{del_imdb}` completo"
                await event.reply(
                    f"⚠️ **¿Eliminar {scope_txt} de Uneflix y del respaldo?**",
                    buttons=[[
                        Button.inline("🗑️ Sí, eliminar", data=f"ubox_del:{del_imdb}:{s_str}:yes".encode()),
                        Button.inline("❌ Cancelar", data=f"ubox_del:{del_imdb}:{s_str}:no".encode()),
                    ]],
                )
                return

            if state_val == "awaiting_manual_query":
                ctx = state.control_pending_manual_search.pop(event.chat_id, None) or {}
                state.control_chat_state.pop(event.chat_id, None)
                await _run_imdb_search_flow(
                    event,
                    imdb_id=ctx.get("imdb_id"),
                    manual_title=text,
                    force_movie_mode=bool(ctx.get("force_movie_mode")),
                    manual_year=ctx.get("year"),
                    manual_is_series=ctx.get("is_series"),
                    batch_step=ctx.get("batch_step"),
                )
                return

            if state_val == "awaiting_single_imdb":
                if not clean_imdb:
                    await event.reply("⚠️ Envíame un enlace o código IMDb válido (ej. `tt5727208`).")
                    return
                entry = state.control_pending_single_upload.pop(event.chat_id, None)
                state.control_chat_state.pop(event.chat_id, None)
                if not entry:
                    await event.reply("⚠️ Ya no hay un video esperando IMDb.")
                    return

                s_ep, e_ep = utils.parse_episode_info(text, "", allow_leading_num=False)
                entry = dict(entry)
                entry["imdb"] = clean_imdb
                if e_ep is not None:
                    s_final = s_ep or 1
                    entry["s_num"] = s_final
                    entry["e_num"] = e_ep
                    entry["forced_ep"] = utils.format_ep_code(s_final, e_ep)

                ctok = uuid.uuid4().hex[:8]
                state.pending_confirmations[ctok] = {"kind": "single_upload", "chat_id": event.chat_id, "entry": entry}
                ep_str = f" (`{entry['forced_ep']}`)" if entry.get("forced_ep") else ""
                fname = entry["msg"].file.name or "video"
                await event.reply(
                    f"🔗 **Video listo:** `{fname}`\n• IMDb: `{clean_imdb}`{ep_str}\n\n👇 **Elige el plan:**",
                    buttons=_control_tier_buttons("conf", ctok),
                )
                return

            if state_val == "awaiting_series_imdb":
                if not clean_imdb:
                    await event.reply("⚠️ Envíame un código o enlace de IMDb válido (ej. `tt0903747`).")
                    return
                raw_items = state.control_pending_burst_items.get(event.chat_id, [])
                if not raw_items:
                    state.control_chat_state.pop(event.chat_id, None)
                    await event.reply("⚠️ Ya no hay videos en el lote.")
                    return

                start_s, start_e = utils.parse_start_season_episode(text)
                parsed = []
                has_explicit_ep = False
                for it in raw_items:
                    fname = it["msg"].file.name or f"video_{it['msg'].id}.mkv"
                    s_det, e_det = utils.parse_episode_info(it["raw_text"], fname, allow_leading_num=True)
                    if e_det is not None:
                        has_explicit_ep = True
                    parsed.append({
                        "msg": it["msg"],
                        "raw_text": it["raw_text"],
                        "clean_base": os.path.splitext(utils.clean_filename(fname, it["msg"].id))[0],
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
                            "ep_code": utils.format_ep_code(s_use, e_use),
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
                            "ep_code": utils.format_ep_code(start_s, start_e + offset),
                            "s_num": start_s,
                            "e_num": start_e + offset,
                        })

                state.control_pending_series_plan[event.chat_id] = {"imdb": clean_imdb, "items": final_items}
                state.control_chat_state[event.chat_id] = "confirming_series"
                preview_lines = [f"• `{fi['ep_code']}` ← `{fi['clean_base'][:34]}`" for fi in final_items[:12]]
                if len(final_items) > 12:
                    preview_lines.append(f"... y {len(final_items) - 12} episodios más (pulsa **👁️ Ver lista completa**).")

                btns = [[
                    Button.inline(f"👁️ Ver lista completa ({len(final_items)} eps)", data=f"sbatchlist:{event.chat_id}".encode())
                ]] + _control_tier_buttons("sbatch", str(event.chat_id))

                await event.reply(
                    f"📺 **Plan de Serie (`{clean_imdb}` — {len(final_items)} episodios):**\n\n"
                    + "\n".join(preview_lines)
                    + "\n\n👇 **Elige el plan:**",
                    buttons=btns,
                )
                return

            all_imdbs = utils.extract_all_imdbs(text)
            if len(all_imdbs) > 1:
                if imdb_batch.is_active(event.chat_id):
                    pos, tot, _, _ = imdb_batch.current_info(event.chat_id)
                    await event.reply(
                        f"⚠️ Ya tienes un lote IMDb activo (`{pos}/{tot}`). "
                        "Termínalo, pulsa **🛑 Detener lote** o usa `/limpiar` antes de iniciar otro."
                    )
                    return
                if not state.user_client or not state.user_client.is_connected():
                    await event.reply("❌ Falta conectar `USER_SESSION_STRING` para escanear canales.")
                    return
                imdb_batch.start_batch(event.chat_id, all_imdbs)
                await event.reply(
                    f"🎬 **Lote IMDb iniciado ({len(all_imdbs)} títulos).**\n"
                    "Los analizaré uno por uno; los que no existan en canales se anotan solos y paso al siguiente."
                )
                await _run_next_in_imdb_batch(bot_cli, event.chat_id)
                return

            if clean_imdb:
                reply_id = event.reply_to_msg_id if event.is_reply else None
                rec = _find_imdb_record(event.chat_id, reply_id)
                if rec:
                    s_ep, e_ep = utils.parse_episode_info(text, "", allow_leading_num=False)
                    ep_tag = utils.format_ep_code(s_ep or (1 if e_ep else None), e_ep) or rec.get("ep")
                    rec["imdb"] = clean_imdb
                    rec["ep"] = ep_tag
                    new_caption = utils.build_video_caption(rec["title"], ep_tag, clean_imdb)
                    try:
                        editor = state.user_client if (rec.get("sender") == "user" and state.user_client) else bot_cli
                        dest_ent = await utils.resolve_chat_for(editor, rec["dest_chat_id"])
                        await editor.edit_message(dest_ent, rec["dest_card_id"], new_caption)
                        await event.reply(f"✅ Caption actualizado en `{rec['dest_chat_id']}` con **`{clean_imdb}`**.")
                    except Exception as exc:
                        await event.reply(f"⚠️ No pude editar el video: `{exc}`")
                    return

                await _run_imdb_search_flow(event, imdb_id=clean_imdb)
                return

        if text.startswith("/"):
            return

        if msg and msg.file and not utils.is_video_message(msg):
            await event.reply("⚠️ Ese archivo no es un video compatible (`.mp4`, `.mkv`, `.avi`, `.mov`, `.webm`).")
            return

        if utils.is_video_message(msg):
            bucket = state.control_incoming_burst.setdefault(event.chat_id, [])
            bucket.append({"msg": msg, "raw_text": text})
            old_timer = state.control_burst_timers.get(event.chat_id)
            if old_timer and not old_timer.done():
                old_timer.cancel()
            state.control_burst_timers[event.chat_id] = asyncio.create_task(_flush_control_burst(event.chat_id))

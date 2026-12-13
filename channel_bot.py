import asyncio
import re
import time

from telethon import Button, TelegramClient, events

import config
import publishing
import state
import utils


def _tier_buttons(prefix: str, target_id: int, include_list_btn: bool = False, total_items: int = 0):
    rows = []
    if include_list_btn:
        rows.append([
            Button.inline(f"👁️ Ver lista completa ({total_items} eps)", data=f"batchlist:{target_id}".encode())
        ])
    rows.extend([
        [
            Button.inline("🆓 Unefista (Free)", data=f"{prefix}:{target_id}:free".encode()),
            Button.inline("🎬 Cinéfilo (Medium)", data=f"{prefix}:{target_id}:medium".encode()),
        ],
        [
            Button.inline("👑 Zerpanito (Premium)", data=f"{prefix}:{target_id}:premium".encode()),
            Button.inline("❌ Cancelar", data=f"cancel:{prefix}:{target_id}".encode()),
        ],
    ])
    return rows


def _batch_mode_buttons():
    return [
        [Button.inline("📺 Es una Serie (Mismo IMDb)", data=b"mode:series")],
        [Button.inline("🎬 Son Películas distintas (1 por 1)", data=b"mode:movies")],
        [Button.inline("🗑️ Limpiar cola", data=b"mode:clear")],
    ]


def _format_queue_ep_tag(item: dict) -> str:
    if item["season"] is not None and item["episode"] is not None:
        return f" `[T{item['season']:02d}E{item['episode']:02d}]`"
    if item["episode"] is not None:
        return f" `[Ep {item['episode']:02d}]`"
    return ""


async def _announce_queue(chat_id: int):
    try:
        await asyncio.sleep(config.BATCH_DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return
    finally:
        state.batch_timers.pop(chat_id, None)

    utils.prune_claimed_ids()
    raw_queue = state.pending_queue.get(chat_id, [])
    queue = [it for it in raw_queue if (chat_id, it["msg_id"]) not in state.autopub_claimed_ids]
    state.pending_queue[chat_id] = queue
    if not queue:
        state.pending_queue.pop(chat_id, None)
        return

    entity = await utils.resolve_chat_for(state.client, chat_id)

    if len(queue) == 1:
        item = queue[0]
        warn = (
            "\n⚠️ *Aviso:* Archivo MKV/AVI (algunos navegadores o Chromecast pueden no reproducir el audio)."
            if item["warn_mkv"]
            else ""
        )
        ep_hint = ""
        if item["season"] is not None and item["episode"] is not None:
            ep_hint = f"\n🔎 Detectado en nombre: `T{item['season']:02d}E{item['episode']:02d}`"
        elif item["episode"] is not None:
            ep_hint = f"\n🔎 Detectado en nombre: `Ep {item['episode']:02d}` (sin temporada)"

        await state.client.send_message(
            entity,
            f"🎬 **Video detectado:** `{item['name']}` (ID `{item['msg_id']}`){ep_hint}{warn}\n\n"
            "Envía ahora el **enlace o código de IMDb** (ej. `tt21357150` o `tt0903747 S01E01`).\n"
            "*(Si vas a subir más videos de una serie, síguelos enviando ahora)*",
        )
        return

    preview_lines = []
    for i, item in enumerate(queue[:8], start=1):
        ep_tag = _format_queue_ep_tag(item)
        mkv_tag = " ⚠️MKV" if item["warn_mkv"] else ""
        preview_lines.append(f"{i}. `{item['name'][:38]}`{ep_tag}{mkv_tag}")
    if len(queue) > 8:
        preview_lines.append(f"... y {len(queue) - 8} videos más.")

    await state.client.send_message(
        entity,
        f"📦 **Recibí {len(queue)} videos seguidos:**\n"
        + "\n".join(preview_lines)
        + "\n\n**¿Qué acabas de subir?** Elige una opción:",
        buttons=_batch_mode_buttons(),
    )


async def _prompt_next_movie_in_queue(chat_id: int):
    queue = state.pending_queue.get(chat_id, [])
    entity = await utils.resolve_chat_for(state.client, chat_id)
    if not queue:
        state.chat_modes.pop(chat_id, None)
        await state.client.send_message(entity, "🎉 **¡Cola terminada!** Todos los videos fueron procesados.")
        return

    nxt = queue[0]
    await state.client.send_message(
        entity,
        f"🎬 **Siguiente película en cola ({len(queue)} restantes):**\n"
        f"• Archivo: `{nxt['name']}` (ID `{nxt['msg_id']}`)\n\n"
        "Envía su **enlace o código de IMDb** (o escribe `/limpiar` para cancelar el resto).",
    )


async def _execute_series_batch(event, chat_id: int, tier: str):
    batch = state.pending_series_batches.pop(chat_id, None)
    if not batch:
        return
    state.pending_queue.pop(chat_id, None)
    state.chat_modes.pop(chat_id, None)

    items = [{"msg_id": it["msg_id"], "s": it["season"], "e": it["episode"]} for it in batch["items"]]
    imdb_id = batch["imdb_id"]
    status_msg = await event.reply(f"⏳ Publicando **0/{len(items)}** episodios de `{imdb_id}` en U-Box...")
    summary = await publishing.publish_items_internal(
        chat_id,
        imdb_id,
        tier,
        items,
        progress_cb=lambda txt: status_msg.edit(txt),
    )
    await status_msg.edit(summary)


def register_channel_handlers(tg_client: TelegramClient):
    @tg_client.on(events.NewMessage(pattern=config.AUTOPUB_RE))
    async def _cmd_autopub(event):
        if event.out or not utils.is_allowed_chat(event.chat_id):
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
            state.autopub_claimed_ids[(event.chat_id, it["msg_id"])] = now
            claimed_set.add(it["msg_id"])

        if event.chat_id in state.pending_queue:
            state.pending_queue[event.chat_id] = [
                q for q in state.pending_queue[event.chat_id] if q["msg_id"] not in claimed_set
            ]
            if not state.pending_queue[event.chat_id]:
                state.pending_queue.pop(event.chat_id, None)
                t = state.batch_timers.pop(event.chat_id, None)
                if t and not t.done():
                    t.cancel()

        try:
            await event.delete()
        except Exception:
            pass

        entity = await utils.resolve_chat_for(tg_client, event.chat_id)
        status_msg = await tg_client.send_message(entity, f"⏳ Publicando `{imdb_id}` en U-Box (plan `{tier}`)...")
        summary = await publishing.publish_items_internal(
            event.chat_id,
            imdb_id,
            tier,
            parsed_items,
            progress_cb=lambda txt: status_msg.edit(txt),
        )
        await status_msg.edit(f"{summary}\n🔖 `{tag}`")

    @tg_client.on(events.NewMessage(pattern=r"^/help(@\w+)?$"))
    async def _cmd_help(event):
        if event.out or not utils.is_allowed_chat(event.chat_id):
            return
        await event.reply(
            "🎬 **U-Box Streamer — Guía rápida (Canal Destino)**\n\n"
            "**1. Una película o episodio (manual):**\n"
            "Sube el video con el enlace IMDb en el texto, o sube el video solo y luego envía el IMDb.\n"
            "• Película: `tt21357150` (o `tt21357150 free` para publicar directo)\n"
            "• Episodio: `tt0903747 S01E01`\n\n"
            "**2. Varios videos a la vez (manual):**\n"
            "Reenvía todos los videos seguidos. El bot los agrupa en 2.5 segundos y te pregunta si son Serie o Películas.\n"
            "• Si los archivos solo dicen `Cap 01`..`Cap 12`, envía `tt0903747 S02E01` o `tt0903747 Temp 2` y respetará la Temporada 2.\n"
            "• Antes de publicar el lote puedes pulsar **👁️ Ver lista completa** para revisar todos los capítulos.\n\n"
            "**Comandos:** `/cola` | `/limpiar` | `/id` | `/status`"
        )

    @tg_client.on(events.NewMessage(pattern=r"^/id(@\w+)?$"))
    async def _cmd_id(event):
        if event.out:
            return
        await event.reply(f"🆔 **ID de este chat:** `{event.chat_id}`")

    @tg_client.on(events.NewMessage(pattern=r"^/status(@\w+)?$"))
    async def _cmd_status(event):
        if event.out or not utils.is_allowed_chat(event.chat_id):
            return
        active_workers = sum(1 for c, _ in state.stream_pool if c.is_connected())
        bk_bot_status = (
            "✅ Bot independiente activo"
            if (state.backup_client and state.backup_client.is_connected())
            else "Mismo bot principal"
        )
        ctrl_status = "✅ Activo 24/7" if (state.control_bot and state.control_bot.is_connected()) else "No configurado"
        user_status = "✅ Conectado" if (state.user_client and state.user_client.is_connected()) else "No configurado"
        colab_status = "🟢 Conectado" if state.worker_is_online() else "⚪ Apagado"
        meta_src = "✅ TMDB + TVMaze" if config.TMDB_API_KEY else "✅ TVMaze + IMDb (sin TMDB_API_KEY)"
        pending_conv = sum(1 for j in state.conversion_jobs.values() if j["status"] in ("queued", "processing"))
        q_len = len(state.pending_queue.get(event.chat_id, []))
        await event.reply(
            "📡 **Estado de U-Box Bridge**\n"
            f"• Chat ID actual: `{event.chat_id}`\n"
            f"• UBOX_API_URL: `{config.UBOX_API_URL or '❌ NO CONFIGURADA'}`\n"
            f"• BACKUP_CHAT_ID: `{config.BACKUP_CHAT_ID or 'No configurado'}`\n"
            f"• Bot de respaldo: {bk_bot_status}\n"
            f"• Metadatos series/pelis: `{meta_src}`\n"
            f"• Bot IMDb 24/7: `{ctrl_status}` | Buscador: `{user_status}`\n"
            f"• Colab Worker (MKV/AVI): `{colab_status}` | Pendientes: `{pending_conv}`\n"
            f"• Pool de streaming: `{active_workers}/{len(state.stream_pool)}` bots activos\n"
            f"• Videos en cola manual: `{q_len}` (Modo: `{state.chat_modes.get(event.chat_id, 'normal')}`)"
        )

    @tg_client.on(events.NewMessage(pattern=r"^/cola(@\w+)?$"))
    async def _cmd_queue(event):
        if event.out or not utils.is_allowed_chat(event.chat_id):
            return
        queue = state.pending_queue.get(event.chat_id, [])
        if not queue:
            await event.reply("📭 La cola está vacía. No hay videos pendientes.")
            return
        lines = [f"{i}. `{it['name']}`{_format_queue_ep_tag(it)} (ID `{it['msg_id']}`)" for i, it in enumerate(queue, start=1)]
        await event.reply(
            f"📦 **Videos en cola ({len(queue)}):**\n" + "\n".join(lines[:15]),
            buttons=_batch_mode_buttons() if len(queue) > 1 else None,
        )

    @tg_client.on(events.NewMessage(pattern=r"^/limpiar(@\w+)?$"))
    async def _cmd_clear(event):
        if event.out or not utils.is_allowed_chat(event.chat_id):
            return
        state.pending_queue.pop(event.chat_id, None)
        state.chat_modes.pop(event.chat_id, None)
        state.pending_series_batches.pop(event.chat_id, None)
        task = state.batch_timers.pop(event.chat_id, None)
        if task:
            task.cancel()
        await event.reply("🧹 Cola limpiada y modos reiniciados.")

    @tg_client.on(events.NewMessage)
    @tg_client.on(events.MessageEdited)
    async def _handle_channel_updates(event):
        if event.out:
            return

        msg = event.message
        text = (event.raw_text or "").strip()

        if text.startswith(("/help", "/status", "/cola", "/limpiar", "/id", "/autopub")):
            return
        if not utils.is_allowed_chat(event.chat_id):
            return
        if config.W_INTERNAL_RE.search(text):
            return

        utils.prune_claimed_ids()

        # 1. Llegó un video al canal destino
        if msg and msg.file:
            if not utils.is_video_message(msg):
                return
            if (event.chat_id, msg.id) in state.autopub_claimed_ids:
                return

            filename = msg.file.name or f"video_{msg.id}.mp4"
            warn_mkv = filename.lower().endswith((".mkv", ".avi"))
            meta = utils.extract_metadata(text, filename, is_video_caption=True)

            if meta:
                # Subida individual: si solo detectó episodio sin temporada, usa T1 sin romper el flujo individual
                if meta.get("episode") is not None and meta.get("season") is None:
                    meta["season"] = 1

                if "tier" in meta:
                    _, res_text = await publishing.publish_payload(event.chat_id, msg.id, meta, meta["tier"])
                    await event.reply(res_text)
                    return

                state.pending_jobs[(event.chat_id, msg.id)] = meta
                ep_info = (
                    f" (T{meta['season']:02d}E{meta['episode']:02d})"
                    if (meta.get("season") is not None and meta.get("episode") is not None)
                    else ""
                )
                warn_line = "\n⚠️ *Aviso:* Formato MKV/AVI." if warn_mkv else ""
                await event.reply(
                    f"🎬 **Listo para publicar**\n"
                    f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
                    f"• Video: `{filename}` (ID `{msg.id}`){warn_line}\n\n"
                    "Elige el plan para publicarlo en U-Box:",
                    buttons=_tier_buttons("pub", msg.id),
                )
                return

            season, episode = utils.parse_episode_info(text, filename, allow_leading_num=True)

            queue = state.pending_queue.setdefault(event.chat_id, [])
            if not any(it["msg_id"] == msg.id for it in queue):
                queue.append({
                    "msg_id": msg.id,
                    "name": filename,
                    "season": season,
                    "episode": episode,
                    "warn_mkv": warn_mkv,
                })

            old_task = state.batch_timers.get(event.chat_id)
            if old_task and not old_task.done():
                old_task.cancel()
            state.batch_timers[event.chat_id] = asyncio.create_task(_announce_queue(event.chat_id))
            return

        # 2. Llegó un mensaje de texto con IMDb
        meta = utils.extract_metadata(text, is_video_caption=False)
        if not meta:
            return

        if state.chat_modes.get(event.chat_id) == "series_batch" and not event.is_reply:
            queue = state.pending_queue.get(event.chat_id, [])
            if not queue:
                state.chat_modes.pop(event.chat_id, None)
                await event.reply("⚠️ No hay videos en la cola para esta serie.")
                return

            start_season = meta.get("season") or 1
            start_ep = meta.get("episode") or 1
            ordered_queue = sorted(
                queue,
                key=lambda it: (
                    it["season"] if it["season"] is not None else start_season,
                    it["episode"] if it["episode"] is not None else 999999,
                    it["msg_id"],
                ),
            )

            assigned = []
            cur_season = start_season
            next_ep = start_ep

            for item in ordered_queue:
                s = item["season"] if item["season"] is not None else cur_season
                if item["episode"] is not None:
                    e = item["episode"]
                    cur_season = s
                    next_ep = e + 1
                else:
                    e = next_ep
                    next_ep += 1
                assigned.append({"msg_id": item["msg_id"], "name": item["name"], "season": s, "episode": e})

            assigned.sort(key=lambda it: (it["season"], it["episode"]))
            state.pending_series_batches[event.chat_id] = {"imdb_id": meta["imdb_id"], "items": assigned}

            if "tier" in meta:
                await _execute_series_batch(event, event.chat_id, meta["tier"])
                return

            preview = "\n".join(
                f"• `T{it['season']:02d}E{it['episode']:02d}` ← `{it['name'][:34]}`"
                for it in assigned[:10]
            )
            if len(assigned) > 10:
                preview += f"\n... y {len(assigned) - 10} episodios más (pulsa **👁️ Ver lista completa**)."

            await event.reply(
                f"📺 **Lote de Serie listo ({len(assigned)} episodios)**\n"
                f"• IMDb: `{meta['imdb_id']}`\n\n"
                f"{preview}\n\n"
                "Elige el plan para publicar todos en U-Box:",
                buttons=_tier_buttons("batch", event.chat_id, include_list_btn=True, total_items=len(assigned)),
            )
            return

        # 3. Vinculación 1 a 1 (por respuesta o sacando el primero de la cola)
        target_item = None
        if event.is_reply:
            replied = await event.get_reply_message()
            if utils.is_video_message(replied):
                fname = replied.file.name or f"video_{replied.id}.mp4"
                s, e = utils.parse_episode_info(replied.raw_text or "", fname, allow_leading_num=True)
                target_item = {"msg_id": replied.id, "name": fname, "season": s, "episode": e}

        if not target_item:
            queue = state.pending_queue.get(event.chat_id, [])
            if queue:
                target_item = queue.pop(0)

        if not target_item:
            await event.reply(
                f"⚠️ Detecté el IMDb `{meta['imdb_id']}`, pero no hay ningún video en espera.\n"
                "Sube primero el video o responde directamente al video con el enlace de IMDb."
            )
            return

        if meta.get("episode") is None and target_item.get("episode") is not None:
            meta["season"] = meta.get("season") or target_item.get("season") or 1
            meta["episode"] = target_item["episode"]
        elif meta.get("episode") is not None and meta.get("season") is None:
            meta["season"] = target_item.get("season") or 1

        if "tier" in meta:
            _, res_text = await publishing.publish_payload(event.chat_id, target_item["msg_id"], meta, meta["tier"])
            await event.reply(res_text)
            if state.chat_modes.get(event.chat_id) == "movie_one_by_one":
                await _prompt_next_movie_in_queue(event.chat_id)
            return

        state.pending_jobs[(event.chat_id, target_item["msg_id"])] = meta
        ep_info = (
            f" (T{meta['season']:02d}E{meta['episode']:02d})"
            if (meta.get("season") is not None and meta.get("episode") is not None)
            else ""
        )
        await event.reply(
            f"🔗 **Video vinculado**\n"
            f"• IMDb: `{meta['imdb_id']}`{ep_info}\n"
            f"• Archivo: `{target_item['name']}` (ID `{target_item['msg_id']}`)\n\n"
            "Elige el plan para publicarlo en U-Box:",
            buttons=_tier_buttons("pub", target_item["msg_id"]),
        )

    @tg_client.on(events.CallbackQuery)
    async def _handle_callbacks(event):
        if not utils.is_allowed_chat(event.chat_id):
            await event.answer("Canal no autorizado", alert=True)
            return

        parts = event.data.decode("utf-8", errors="ignore").split(":")
        action = parts[0]

        if action == "mode" and len(parts) == 2:
            mode = parts[1]
            if mode == "clear":
                state.pending_queue.pop(event.chat_id, None)
                state.chat_modes.pop(event.chat_id, None)
                state.pending_series_batches.pop(event.chat_id, None)
                await event.edit("🗑️ Cola limpiada.")
                await event.answer("Cola vacía")
                return
            if mode == "series":
                state.chat_modes[event.chat_id] = "series_batch"
                await event.edit(
                    "📺 **Modo Serie activado.**\n\n"
                    "Envía el **enlace o código IMDb de la serie**.\n"
                    "• Con `S01E01` en el nombre: solo `tt0903747`\n"
                    "• Sin temporada (ej. `Cap 01`): `tt0903747 S02E01` o `tt0903747 Temp 2`"
                )
                await event.answer("Modo Serie")
                return
            if mode == "movies":
                state.chat_modes[event.chat_id] = "movie_one_by_one"
                await event.edit("🎬 **Modo Películas distintas activado (1 por 1).**")
                await event.answer("Modo Películas")
                await _prompt_next_movie_in_queue(event.chat_id)
                return

        if action == "batchlist" and len(parts) == 2:
            target_cid = int(parts[1])
            batch = state.pending_series_batches.get(target_cid)
            if not batch:
                await event.answer("Este lote ya expiró o fue procesado.", alert=True)
                return
            await event.answer("Enviando lista completa...")
            entity = await utils.resolve_chat_for(tg_client, event.chat_id)
            lines = [
                f"{idx}. `T{it['season']:02d}E{it['episode']:02d}` ← `{it['name']}` (ID `{it['msg_id']}`)"
                for idx, it in enumerate(batch["items"], start=1)
            ]
            header = f"📋 **Lista completa del lote (`{batch['imdb_id']}` — {len(batch['items'])} episodios):**"
            await utils.send_chunked_list(tg_client, entity, header, lines)
            return

        if action == "cancel" and len(parts) == 3:
            prefix, target_id = parts[1], int(parts[2])
            if prefix == "pub":
                state.pending_jobs.pop((event.chat_id, target_id), None)
            elif prefix == "batch":
                state.pending_series_batches.pop(event.chat_id, None)
            await event.edit("❌ Publicación cancelada.")
            await event.answer("Cancelado")
            if prefix == "pub" and state.chat_modes.get(event.chat_id) == "movie_one_by_one":
                await _prompt_next_movie_in_queue(event.chat_id)
            return

        if action == "batch" and len(parts) == 3:
            tier = parts[2]
            if event.chat_id not in state.pending_series_batches:
                await event.answer("Este lote ya expiró o fue procesado.", alert=True)
                return
            await event.answer("Publicando lote...")
            await event.edit("⏳ Procesando lote de episodios...")
            await _execute_series_batch(event, event.chat_id, tier)
            return

        if action == "pub" and len(parts) == 3:
            msg_id = int(parts[1])
            tier = parts[2]
            meta = state.pending_jobs.pop((event.chat_id, msg_id), None)
            if not meta:
                await event.answer("Esta solicitud ya expiró o fue procesada.", alert=True)
                return
            await event.answer("Publicando en U-Box...")
            await event.edit(f"⏳ Importando `{meta['imdb_id']}` desde TMDB y respaldando...")
            _, res_text = await publishing.publish_payload(event.chat_id, msg_id, meta, tier)
            await event.edit(res_text)
            if state.chat_modes.get(event.chat_id) == "movie_one_by_one":
                await _prompt_next_movie_in_queue(event.chat_id)
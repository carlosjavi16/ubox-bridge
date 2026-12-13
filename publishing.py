import asyncio
import re
import time

import config
import state
import utils

# Caché en memoria por episodio (imdb_id, season, episode) -> [msg_ids] para respaldos/reemplazos rápidos
_backed_up_ep_msg_ids: dict[tuple[str, int, int], list[int]] = {}


# =========================================================
# RESPALDO EN CANAL SECUNDARIO (BACKUP_CHAT_ID)
# =========================================================
def _matches_backup_target(
    raw_text: str,
    clean_imdb: str,
    season: int | None = None,
    episode: int | None = None,
) -> bool:
    low = (raw_text or "").lower()
    if clean_imdb not in low:
        return False

    if season is None and episode is None:
        return True

    if season is not None and episode is not None:
        s_tag = f"{season:02d}"
        e_tag = f"{episode:02d}"
        return bool(
            re.search(rf"\b[ts]{s_tag}e{e_tag}\b", low)
            or f"t{s_tag}e{e_tag}" in low
            or f"s{s_tag}e{e_tag}" in low
        )

    if season is not None:
        s_tag = f"{season:02d}"
        return bool(
            re.search(rf"\btemporada\s+{season}\b", low)
            or f"t{s_tag}e" in low
            or f"s{s_tag}e" in low
        )

    return False


async def delete_from_backup(
    imdb_id: str,
    season: int | None = None,
    episode: int | None = None,
    exclude_ids: set[int] | None = None,
) -> tuple[int, str | None]:
    clean = (imdb_id or "").strip().lower()
    if not config.BACKUP_CHAT_ID or not clean:
        return 0, None

    excluded = set(exclude_ids or ())
    is_replace = bool(excluded)
    msg_ids: set[int] = set()

    if season is None and episode is None:
        if not is_replace:
            for key in [k for k in state.backed_up_season_posters if k[0] == clean]:
                state.backed_up_season_posters.discard(key)
            for ep_key in [k for k in _backed_up_ep_msg_ids if k[0] == clean]:
                _backed_up_ep_msg_ids.pop(ep_key, None)
            msg_ids.update(state.backed_up_msg_ids.pop(clean, []))
        else:
            for mid in state.backed_up_msg_ids.get(clean, []):
                if mid not in excluded:
                    msg_ids.add(mid)
    elif season is not None and episode is not None:
        for mid in _backed_up_ep_msg_ids.get((clean, season, episode), []):
            if mid not in excluded:
                msg_ids.add(mid)
    elif season is not None:
        if not is_replace:
            state.backed_up_season_posters.discard((clean, season))
        for ep_key in [k for k in _backed_up_ep_msg_ids if k[0] == clean and k[1] == season]:
            for mid in _backed_up_ep_msg_ids.get(ep_key, []):
                if mid not in excluded:
                    msg_ids.add(mid)
            if not is_replace:
                _backed_up_ep_msg_ids.pop(ep_key, None)

    backup_cid = int(config.BACKUP_CHAT_ID)
    u_ent = None

    if state.user_client and state.user_client.is_connected():
        try:
            u_ent = await utils.resolve_chat_for(state.user_client, backup_cid)
            async for m in state.user_client.iter_messages(u_ent, search=clean, limit=250):
                if m.id in excluded:
                    continue
                if _matches_backup_target(m.raw_text or "", clean, season=season, episode=episode):
                    msg_ids.add(m.id)
            if not msg_ids:
                async for m in state.user_client.iter_messages(u_ent, limit=300):
                    if m.id in excluded:
                        continue
                    if _matches_backup_target(m.raw_text or "", clean, season=season, episode=episode):
                        msg_ids.add(m.id)
        except Exception as exc:
            if not msg_ids:
                detail = getattr(exc, "detail", None) or str(exc)
                return 0, f"{detail} (verifica que USER_SESSION_STRING sea miembro del canal {backup_cid})"
    elif not msg_ids:
        return 0, "user_client desconectado (no puedo buscar en el canal de respaldo)"

    msg_ids.difference_update(excluded)
    if not msg_ids:
        return 0, None

    deleter = state.backup_client if state.backup_client else state.client
    ids_list = sorted(msg_ids)
    deleted = 0
    delete_err: str | None = None

    try:
        b_ent = await utils.resolve_chat_for(deleter, backup_cid)
        for i in range(0, len(ids_list), 100):
            chunk = ids_list[i : i + 100]
            res = await utils.safe_tg_call(lambda c=chunk: deleter.delete_messages(b_ent, c))
            pts = getattr(res, "pts_count", None)
            if pts == 0 and state.user_client and state.user_client.is_connected():
                if u_ent is None:
                    u_ent = await utils.resolve_chat_for(state.user_client, backup_cid)
                res_u = await utils.safe_tg_call(lambda c=chunk: state.user_client.delete_messages(u_ent, c))
                deleted += getattr(res_u, "pts_count", 0) or len(chunk)
            else:
                deleted += len(chunk)
    except Exception as exc:
        if state.user_client and state.user_client.is_connected():
            try:
                if u_ent is None:
                    u_ent = await utils.resolve_chat_for(state.user_client, backup_cid)
                for i in range(0, len(ids_list), 100):
                    chunk = ids_list[i : i + 100]
                    await utils.safe_tg_call(lambda c=chunk: state.user_client.delete_messages(u_ent, c))
                    deleted += len(chunk)
            except Exception as exc2:
                delete_err = str(exc2)
        else:
            delete_err = str(exc)

    # Limpia de los registros en memoria los IDs que ya fueron eliminados
    deleted_set = set(ids_list)
    if clean in state.backed_up_msg_ids:
        remaining = [mid for mid in state.backed_up_msg_ids[clean] if mid not in deleted_set]
        if remaining:
            state.backed_up_msg_ids[clean] = remaining
        else:
            state.backed_up_msg_ids.pop(clean, None)

    if season is not None and episode is not None:
        ep_key = (clean, season, episode)
        if ep_key in _backed_up_ep_msg_ids:
            rem_ep = [mid for mid in _backed_up_ep_msg_ids[ep_key] if mid not in deleted_set]
            if rem_ep:
                _backed_up_ep_msg_ids[ep_key] = rem_ep
            else:
                _backed_up_ep_msg_ids.pop(ep_key, None)

    return deleted, delete_err


async def send_to_backup(
    source_chat_id: int,
    source_msg_id: int,
    result: dict,
    tier: str,
    season: int | None = None,
    episode: int | None = None,
    replace_existing: bool = False,
) -> tuple[bool, str]:
    if not config.BACKUP_CHAT_ID:
        return False, "No configurado"

    tg_client = state.backup_client if state.backup_client else state.client
    try:
        backup_entity = await utils.resolve_chat_for(tg_client, int(config.BACKUP_CHAT_ID))
        source_entity = await utils.resolve_chat_for(tg_client, source_chat_id)
        src_msg = await utils.safe_tg_call(lambda: tg_client.get_messages(source_entity, ids=source_msg_id))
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

        new_msg_ids: set[int] = set()
        season_key = (imdb_id, season) if (imdb_id and season is not None) else None

        # Para películas siempre se envía la ficha nueva (y luego se borra la vieja si replace_existing=True).
        # Para episodios reemplazados evitamos duplicar el póster de temporada si ya existía en U-Box.
        if season_key is None:
            should_send_poster = True
        elif replace_existing:
            should_send_poster = False
            state.backed_up_season_posters.add(season_key)
        else:
            should_send_poster = season_key not in state.backed_up_season_posters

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
                    sent_p = await utils.safe_tg_call(
                        lambda: tg_client.send_file(backup_entity, poster_url, caption=caption)
                    )
                except Exception:
                    sent_p = await utils.safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))
            else:
                sent_p = await utils.safe_tg_call(lambda: tg_client.send_message(backup_entity, caption))

            if imdb_id and getattr(sent_p, "id", None):
                state.backed_up_msg_ids.setdefault(imdb_id, []).append(sent_p.id)
                new_msg_ids.add(sent_p.id)

            if season_key is not None:
                state.backed_up_season_posters.add(season_key)

        ep_part = f" — `T{season:02d}E{episode:02d}`" if (season is not None and episode is not None) else ""
        video_caption = f"▶️ **{title}**{ep_part} | `{imdb_id}`"
        sent_v = await utils.safe_tg_call(
            lambda: tg_client.send_file(backup_entity, src_msg.media, caption=video_caption)
        )
        if imdb_id and getattr(sent_v, "id", None):
            state.backed_up_msg_ids.setdefault(imdb_id, []).append(sent_v.id)
            new_msg_ids.add(sent_v.id)
            if season is not None and episode is not None:
                _backed_up_ep_msg_ids.setdefault((imdb_id, season, episode), []).append(sent_v.id)

        # Una vez confirmada la copia nueva, elimina la copia vieja si era un reemplazo
        status_note = "OK"
        if replace_existing and imdb_id:
            del_cnt, del_err = await delete_from_backup(
                imdb_id,
                season=season,
                episode=episode,
                exclude_ids=new_msg_ids,
            )
            if del_err:
                status_note = f"OK (aviso al borrar copia vieja: {del_err})"
            elif del_cnt > 0:
                status_note = f"OK — copia vieja borrada ({del_cnt} msg)"
            else:
                status_note = "OK (no se halló copia vieja para borrar)"

        print(f"[BACKUP OK] {title}{ep_part} copiado a {config.BACKUP_CHAT_ID} ({status_note})", flush=True)
        return True, status_note
    except Exception as exc:
        print(f"[BACKUP ERROR] {exc}", flush=True)
        return False, str(exc)


# =========================================================
# PUBLICACIÓN EN U-BOX (UNEFLIX)
# =========================================================
async def publish_payload_unlocked(chat_id: int, msg_id: int, meta: dict, tier: str) -> tuple[bool, str]:
    if not config.UBOX_API_URL:
        return False, "❌ Falta configurar la variable `UBOX_API_URL` en Northflank."

    payload = {
        "imdb_id": meta["imdb_id"],
        "telegram_chat_id": chat_id,
        "telegram_message_id": msg_id,
        "tier": tier,
    }
    if meta.get("season") is not None and meta.get("episode") is not None:
        payload["season"] = int(meta["season"])
        payload["episode"] = int(meta["episode"])

    status_code, result = await asyncio.to_thread(utils.post_ingest_sync, payload)
    print(f"[INGEST] msg={msg_id} imdb={payload['imdb_id']} tier={tier} -> HTTP {status_code}: {result}", flush=True)

    if not result.get("ok"):
        return False, f"❌ **Error en U-Box ({status_code})**\n{result.get('error', 'Error desconocido')}"

    is_created = bool(result.get("created"))
    state_label = "🆕 Nuevo en catálogo" if is_created else "🔄 Actualizado (ya existía en U-Box)"
    backup_line = ""
    if config.BACKUP_CHAT_ID:
        ok_bk, bk_msg = await send_to_backup(
            chat_id,
            msg_id,
            result,
            tier,
            season=payload.get("season"),
            episode=payload.get("episode"),
            replace_existing=not is_created,
        )
        backup_line = f"\n💾 Respaldo: {'✅ ' + bk_msg if ok_bk else f'⚠️ {bk_msg}'}"

    return True, (
        f"✅ **Publicado en U-Box** ({state_label})\n"
        f"🎬 {result.get('title')}\n"
        f"🏷️ Plan: `{tier}` | 🆔 Msg ID: `{msg_id}`"
        f"{backup_line}"
    )


async def publish_payload(chat_id: int, msg_id: int, meta: dict, tier: str) -> tuple[bool, str]:
    async with state.publish_lock:
        return await publish_payload_unlocked(chat_id, msg_id, meta, tier)


async def publish_items_internal(
    dest_chat_id: int,
    imdb_id: str,
    tier: str,
    items: list[dict],
    progress_cb=None,
) -> str:
    """Publica 1 película o un lote completo de serie directamente en U-Box."""
    now = time.monotonic()
    for it in items:
        state.autopub_claimed_ids[(dest_chat_id, int(it["msg_id"]))] = now

    if len(items) == 1:
        it = items[0]
        meta = {"imdb_id": imdb_id}
        if int(it.get("s") or 0) > 0 and int(it.get("e") or 0) > 0:
            meta["season"] = int(it["s"])
            meta["episode"] = int(it["e"])
        _, res_text = await publish_payload(dest_chat_id, int(it["msg_id"]), meta, tier)
        return res_text

    sorted_items = sorted(items, key=lambda x: (int(x.get("s") or 1), int(x.get("e") or 1)))
    total = len(sorted_items)
    ok_count = 0
    errors: list[str] = []

    async with state.publish_lock:
        for idx, it in enumerate(sorted_items, start=1):
            s_num = int(it.get("s") or 1)
            e_num = int(it.get("e") or idx)
            meta = {"imdb_id": imdb_id, "season": s_num, "episode": e_num}
            ok, msg_txt = await publish_payload_unlocked(dest_chat_id, int(it["msg_id"]), meta, tier)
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


async def cleanup_staged_messages(msg_ids: list[int]):
    if not msg_ids or not config.DEST_CHAT_ID:
        return
    try:
        ent = await utils.resolve_chat_for(state.client, config.DEST_CHAT_ID)
        await state.client.delete_messages(ent, msg_ids)
    except Exception:
        pass

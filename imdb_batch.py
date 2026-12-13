import state


def _batches() -> dict[int, dict]:
    batches = getattr(state, "control_imdb_batches", None)
    if batches is None:
        batches = {}
        state.control_imdb_batches = batches
    return batches


def start_batch(chat_id: int, imdb_ids: list[str]) -> dict:
    batch = {
        "queue": list(imdb_ids),
        "index": 0,
        "total": len(imdb_ids),
        "selected": [],
        "cancelled": [],
        "not_found": [],
    }
    _batches()[chat_id] = batch
    return batch


def is_active(chat_id: int) -> bool:
    batch = _batches().get(chat_id)
    return bool(batch and batch["index"] < batch["total"])


def current_info(chat_id: int) -> tuple[int, int, str, int] | None:
    """Devuelve (posicion_1based, total, imdb_id, step_index_0based) o None."""
    batch = _batches().get(chat_id)
    if not batch or batch["index"] >= batch["total"]:
        return None
    idx = batch["index"]
    return idx + 1, batch["total"], batch["queue"][idx], idx


def prefix_label(chat_id: int) -> str:
    info = current_info(chat_id)
    if not info:
        return ""
    pos, total, _, _ = info
    return f"**[{pos}/{total}]** "


def record_item(
    chat_id: int,
    bucket: str,
    imdb_id: str | None,
    title: str | None,
    year: int | None = None,
    extra: str = "",
):
    batch = _batches().get(chat_id)
    if not batch or bucket not in ("selected", "cancelled", "not_found"):
        return

    code = (imdb_id or "").lower()
    for b_name in ("selected", "cancelled", "not_found"):
        batch[b_name] = [it for it in batch[b_name] if not (code and it["imdb_id"] == code)]

    batch[bucket].append({
        "imdb_id": code,
        "title": (title or code or "Sin título").strip(),
        "year": year,
        "extra": extra,
    })


def _fmt_entry(it: dict) -> str:
    yr = f" ({it['year']})" if it.get("year") else ""
    code = f" (`{it['imdb_id']}`)" if it.get("imdb_id") else ""
    ext = f" — *{it['extra']}*" if it.get("extra") else ""
    return f"• **{it['title']}{yr}**{code}{ext}"


def build_report(batch: dict, stopped_early: bool = False) -> tuple[str, list[str]]:
    selected = batch.get("selected") or []
    cancelled = batch.get("cancelled") or []
    not_found = batch.get("not_found") or []
    remaining = batch["queue"][batch["index"] :] if stopped_early else []

    status_title = (
        "🛑 **Resumen de Lote IMDb (detenido)**"
        if stopped_early
        else "🏁 **Lote IMDb finalizado — Resumen**"
    )
    header = (
        f"{status_title}\n"
        f"• Analizadas: `{len(selected) + len(cancelled) + len(not_found)}/{batch['total']}` "
        f"| ✅ `{len(selected)}` | ❌ `{len(cancelled)}` | 🔍 `{len(not_found)}`"
    )

    lines: list[str] = []

    if selected:
        lines.append(f"\n✅ **Elegidas / Publicadas ({len(selected)}):**")
        lines.extend(_fmt_entry(it) for it in selected)

    if cancelled:
        lines.append(f"\n❌ **Canceladas por ti — opciones no convincentes ({len(cancelled)}):**")
        lines.extend(_fmt_entry(it) for it in cancelled)

    if not_found:
        lines.append(f"\n🔍 **No encontradas en los canales ({len(not_found)}):**")
        lines.extend(_fmt_entry(it) for it in not_found)

    if remaining:
        lines.append(f"\n⏭️ **Quedaron sin revisar ({len(remaining)}):**")
        shown = "`, `".join(remaining[:25])
        extra_cnt = f" (+{len(remaining) - 25} más)" if len(remaining) > 25 else ""
        lines.append(f"`{shown}`{extra_cnt}")

    if not lines:
        lines.append("*(No se procesó ningún título)*")

    return header, lines


def advance(chat_id: int, expected_step: int | None = None) -> tuple[bool, tuple[str, list[str]] | None]:
    """Avanza al siguiente IMDb. Devuelve (hay_mas, reporte_si_termino)."""
    batch = _batches().get(chat_id)
    if not batch:
        return False, None
    if expected_step is not None and batch["index"] != expected_step:
        return False, None

    batch["index"] += 1
    if batch["index"] < batch["total"]:
        return True, None

    finished = _batches().pop(chat_id, None)
    return False, build_report(finished, stopped_early=False) if finished else None


def stop(chat_id: int) -> tuple[str, list[str]] | None:
    batch = _batches().pop(chat_id, None)
    if not batch:
        return None
    return build_report(batch, stopped_early=True)


def clear(chat_id: int):
    _batches().pop(chat_id, None)

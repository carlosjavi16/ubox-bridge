import asyncio
import os
import re
from collections import Counter
from difflib import SequenceMatcher

import config
import state
import utils

_ZONE_CUT_RE = re.compile(
    r"(?:\b[ST]\d{1,2}\s*[-_.\s]*E\d{1,3}\b"
    r"|\b\d{1,2}x\d{1,3}\b"
    r"|\b(?:cap(?:itulo|ítulo)?|ep(?:isodio)?|temp(?:orada)?|season)\s*\.?\s*\d{1,3}\b"
    r"|\b(?:19\d{2}|20\d{2})\b"
    r"|\b(?:2160p|1080p|720p|480p|360p|4k|uhd|web-?dl|webrip|bluray|bdrip|hdrip|hdtv|dvdrip|x264|x265|hevc|latino|dual|multi|espa[nñ]ol|castellano|subtitulad[oa])\b)",
    re.IGNORECASE,
)

_EP_MARKER_RE = re.compile(
    r"(?:\b[ST]\d{1,2}\s*[-_.\s]*E\d{1,3}\b|\b\d{1,2}x\d{1,3}\b|\b(?:cap(?:itulo|ítulo)?|ep(?:isodio)?)\s*\.?\s*\d{1,3}\b)",
    re.IGNORECASE,
)


# =========================================================
# CONSULTAS DE BÚSQUEDA PRECISAS
# =========================================================
def make_search_queries(meta: dict) -> list[str]:
    titles = meta.get("titles") or []
    start_year = meta.get("start_year")
    queries: list[str] = []
    seen: set[str] = set()

    def _add(q: str):
        q = q.strip()
        if q and q not in seen:
            seen.add(q)
            queries.append(q)

    # 1. Prioriza título completo normalizado antes de recortar por ':'
    for t in titles:
        norm_full = utils.norm_text(t)
        words = norm_full.split()
        if not words:
            continue
        q_full = " ".join(words[:5]) if len(words) <= 5 else " ".join([w for w in words if len(w) > 2][:4] or words[:4])
        _add(q_full)
        # Títulos cortos (1-2 palabras como "Ben 10" o "Avatar") -> agrega año oficial
        if len(words) <= 2 and start_year:
            _add(f"{norm_full} {start_year}")

    # 2. Respaldo recortando antes de ':' si el título tiene subtítulo
    for t in titles:
        if ":" not in t:
            continue
        main_part = utils.norm_text(t.split(":")[0])
        words = main_part.split()
        if words:
            _add(" ".join(words[:4]))
            if len(words) <= 2 and start_year:
                _add(f"{main_part} {start_year}")

    return queries[:4]


# =========================================================
# MOTOR DE DESAMBIGUACIÓN ANTI-FRANQUICIAS Y PUNTAJE (0-100)
# =========================================================
def _split_zones(fname: str, caption: str) -> tuple[str, str]:
    stem = os.path.splitext(fname or "")[0]
    first_cap = (caption or "").splitlines()[0] if caption else ""
    base = stem if len(stem) >= 3 else first_cap
    combined = f"{stem} {first_cap}".strip()

    m_cut = _ZONE_CUT_RE.search(base)
    title_zone = base[: m_cut.start()].strip() if m_cut else base

    if not utils.norm_tokens(title_zone) and first_cap and base == stem:
        m_cut2 = _ZONE_CUT_RE.search(first_cap)
        title_zone = first_cap[: m_cut2.start()].strip() if m_cut2 else first_cap

    m_ep = _EP_MARKER_RE.search(combined)
    post_zone = combined[m_ep.end() :].strip() if m_ep else ""
    return title_zone, post_zone


def _official_vocab(meta: dict) -> tuple[set[str], list[set[str]]]:
    akas = meta.get("akas") or meta.get("titles") or []
    allowed: set[str] = set()
    subtitle_groups: list[set[str]] = []

    for title in akas:
        for tok in utils.norm_tokens(title):
            if tok not in config.TECH_STOP_TOKENS:
                allowed.add(tok)
        if ":" in title:
            sub_part = title.split(":", 1)[1]
            sub_toks = {
                tok for tok in utils.norm_tokens(sub_part)
                if len(tok) >= 3 and tok not in config.TECH_STOP_TOKENS
            }
            if sub_toks:
                subtitle_groups.append(sub_toks)

    return allowed, subtitle_groups


def _check_episode_title_match(meta: dict, season: int | None, episode: int | None, post_zone: str, haystack: str) -> bool:
    if season is None or episode is None:
        return False
    ep_names = (meta.get("episode_titles") or {}).get((season, episode)) or []
    if not ep_names:
        return False

    scope = utils.norm_text(post_zone) if post_zone else haystack
    if not scope:
        return False
    scope_tokens = set(utils.norm_tokens(scope))

    for ename in ep_names:
        ne = utils.norm_text(ename)
        if len(ne) < 4:
            continue
        if ne in scope or ne in haystack:
            return True
        etoks = [t for t in utils.norm_tokens(ne) if len(t) >= 3 and t not in config.TECH_STOP_TOKENS]
        if len(etoks) >= 2:
            hits = sum(1 for t in etoks if t in scope_tokens)
            if (hits / len(etoks)) >= 0.7:
                return True
    return False


def _build_release_signature(title_zone: str, conflict_year: int | None, meta: dict) -> str:
    toks = [t for t in utils.norm_tokens(title_zone) if t not in config.TECH_STOP_TOKENS]
    clean_toks = []
    for t in toks:
        if t.isdigit() and len(t) <= 3:
            continue
        if t not in clean_toks:
            clean_toks.append(t)
        if len(clean_toks) >= 4:
            break

    base = " ".join(clean_toks) if clean_toks else utils.norm_text(meta.get("primary_title") or "lote")
    if conflict_year:
        base = f"{base} [{conflict_year}]"
    return base[:42]


def analyze_candidate(
    meta: dict,
    msg,
    lang_pref: str = "ask",
    season: int | None = None,
    episode: int | None = None,
) -> dict:
    file_obj = getattr(msg, "file", None)
    fname = (getattr(file_obj, "name", "") or "").strip()
    caption = (msg.raw_text or "").strip()
    raw_label = fname or (caption.splitlines()[0] if caption else f"video_{msg.id}")

    full_txt = f"{fname} {caption}"
    haystack = utils.norm_text(full_txt)
    hay_tokens = set(utils.norm_tokens(full_txt))
    title_zone, post_zone = _split_zones(fname, caption)
    title_zone_norm = utils.norm_text(title_zone)
    title_zone_tokens = utils.norm_tokens(title_zone)

    lang_code, lang_badge = utils.detect_lang_info(full_txt)
    is_direct = utils.is_direct_compatible(msg)
    vh, dur_sec = utils.get_video_attributes(msg)
    size_bytes = int(getattr(file_obj, "size", 0) or 0)
    gb = size_bytes / (1024 ** 3)

    titles = meta.get("akas") or meta.get("titles") or []
    start_year = meta.get("start_year")
    end_year = meta.get("end_year") or start_year
    avg_runtime = meta.get("avg_runtime")
    official_seasons = meta.get("official_seasons") or {}
    is_series = bool(meta.get("is_series"))

    # 1. Similitud base de título (0..38)
    best_pts_name = 0.0
    compare_target = title_zone_norm or haystack
    for t in titles:
        target = utils.norm_text(t)
        if not target:
            continue
        sim = max(
            SequenceMatcher(None, target, compare_target).ratio(),
            SequenceMatcher(None, target, haystack[: max(len(target) + 25, 60)]).ratio(),
        )
        pts = sim * 26.0
        if target in compare_target or target in haystack:
            pts += 12.0
        else:
            t_words = [w for w in target.split() if len(w) >= 2 and w not in config.TECH_STOP_TOKENS]
            if t_words:
                hits = sum(1 for w in t_words if w in hay_tokens)
                pts += 10.0 * (hits / len(t_words))
        best_pts_name = max(best_pts_name, pts)

    # 2. Detección de tokens residuales y disparadores de franquicia
    allowed_vocab, subtitle_groups = _official_vocab(meta)
    residual_tokens: list[str] = []
    trigger_hits: list[str] = []
    for tok in title_zone_tokens:
        if len(tok) < 2 or tok.isdigit():
            continue
        if tok in config.TECH_STOP_TOKENS or tok in allowed_vocab:
            continue
        if tok not in residual_tokens:
            residual_tokens.append(tok)
        if tok in config.FRANCHISE_TRIGGER_TOKENS and tok not in trigger_hits:
            trigger_hits.append(tok)

    conflict_reasons: list[str] = []
    is_conflict = False
    penalty = 0.0

    if trigger_hits:
        is_conflict = True
        penalty += 28.0
        conflict_reasons.append(f"otra versión ({', '.join(trigger_hits[:2])})")
    elif len(residual_tokens) >= 2:
        is_conflict = True
        penalty += 14.0
        conflict_reasons.append(f"título extra ({' '.join(residual_tokens[:2])})")

    # 3. Caso inverso: buscamos secuela con subtítulo diferenciador y el archivo no lo trae
    if subtitle_groups:
        has_any_subtitle = any(any(st in hay_tokens for st in grp) for grp in subtitle_groups)
        if not has_any_subtitle:
            is_conflict = True
            penalty += 24.0
            conflict_reasons.append("falta subtítulo oficial")

    # 4. Validación de años explícitos [start_year - 1, end_year + 1]
    explicit_years = [int(y) for y in config.YEAR_RE.findall(full_txt)]
    conflict_year: int | None = None
    year_bonus = 0.0
    if start_year and explicit_years:
        min_y = start_year - 1
        max_y = (end_year or start_year) + 1
        in_range = [y for y in explicit_years if min_y <= y <= max_y]
        out_years = [y for y in explicit_years if not (min_y <= y <= max_y)]
        if in_range:
            year_bonus = 5.0
        elif out_years:
            is_conflict = True
            conflict_year = out_years[0]
            penalty += 22.0
            conflict_reasons.append(f"año {conflict_year}≠{start_year}")

    # 5. Estructura oficial y coincidencia con título de capítulo (+15 pts)
    out_of_range = False
    ep_title_match = False
    ep_title_bonus = 0.0
    if is_series and season is not None and episode is not None:
        if official_seasons:
            max_ep = official_seasons.get(season)
            if max_ep is None or episode < 1 or episode > max_ep:
                out_of_range = True
                penalty += 30.0
        if _check_episode_title_match(meta, season, episode, post_zone, haystack):
            ep_title_match = True
            ep_title_bonus = 15.0

    # 6. Validación de duración usando DocumentAttributeVideo.duration
    if dur_sec > 0 and avg_runtime:
        exp_sec = avg_runtime * 60
        if is_series:
            if dur_sec < max(180, int(exp_sec * 0.35)):
                penalty += 20.0
                conflict_reasons.append("clip corto")
            elif dur_sec > max(int(exp_sec * 2.3), 4200):
                is_conflict = True
                penalty += 18.0
                conflict_reasons.append("duración de película")
        else:
            if dur_sec < max(1200, int(exp_sec * 0.45)):
                is_conflict = True
                penalty += 25.0
                conflict_reasons.append("clip/tráiler")

    # 7. Penalización por grabaciones de cine (CAM/TS)
    if re.search(r"\b(camrip|hdcam|cam|\bts\b|telesync|hdts)\b", haystack):
        penalty += 18.0

    # 8. Preferencia de idioma
    lang_delta = 0.0
    if lang_pref == "spa":
        if lang_code in ("spa", "dual"):
            lang_delta = 8.0
        elif lang_code == "eng":
            lang_delta = -10.0
    elif lang_pref == "eng":
        if lang_code in ("eng", "dual"):
            lang_delta = 8.0
        elif lang_code == "spa":
            lang_delta = -10.0

    # 9. Calidad de video (8..32) + bono formato directo (+4)
    if re.search(r"\b(2160p|4k|remux)\b", haystack) or vh >= 2000:
        pts_qual, qual_tag = 32.0, "4K"
    elif re.search(r"\b(1080p|bluray|bdrip|web-?dl)\b", haystack) or vh >= 1000:
        pts_qual, qual_tag = 26.0, "1080p"
    elif re.search(r"\b(720p|webrip)\b", haystack) or vh >= 680:
        pts_qual, qual_tag = 18.0, "720p"
    elif re.search(r"\b480p\b", haystack) or (0 < vh < 680):
        pts_qual, qual_tag = 10.0, "480p"
    else:
        pts_qual, qual_tag = 10.0, "N/D"

    pts_format = 4.0 if is_direct else 0.0

    # 10. Tamaño (películas hasta 22 pts, series hasta 12 pts)
    if is_series:
        if gb >= 0.45:
            pts_size = 12.0
        elif gb >= 0.20:
            pts_size = 9.0
        elif size_bytes > 0:
            pts_size = 5.0
        else:
            pts_size = 0.0
    else:
        if gb >= 2.5:
            pts_size = 22.0
        elif gb >= 1.2:
            pts_size = 17.0
        elif gb >= 0.7:
            pts_size = 12.0
        elif size_bytes > 0:
            pts_size = 5.0
        else:
            pts_size = 0.0

    raw_score = best_pts_name + year_bonus + ep_title_bonus + lang_delta + pts_qual + pts_format + pts_size - penalty
    total = round(max(0.0, min(100.0, raw_score)), 1)

    return {
        "total": total,
        "qual_tag": qual_tag,
        "lang_code": lang_code,
        "lang_badge": lang_badge,
        "is_direct": is_direct,
        "size_bytes": size_bytes,
        "gb": round(gb, 2),
        "dur_sec": dur_sec,
        "label": raw_label[:75],
        "raw_filename": raw_label,
        "haystack": haystack,
        "msg": msg,
        "season": season,
        "episode": episode,
        "ep_code": utils.format_ep_code(season, episode),
        "is_conflict": is_conflict,
        "warning_badge": "⚠️ Posible otra versión" if is_conflict else "",
        "conflict_reasons": conflict_reasons,
        "conflict_year": conflict_year,
        "trigger_hits": trigger_hits,
        "residual_tokens": residual_tokens,
        "out_of_range": out_of_range,
        "ep_title_match": ep_title_match,
        "release_signature": _build_release_signature(title_zone, conflict_year, meta),
    }


# =========================================================
# CLUSTERING EN PACKS DE SERIES (PUNTAJE 0-100, MÁXIMO 5 LOTES)
# =========================================================
def _langs_are_opposite(a: str, b: str) -> bool:
    return (a == "spa" and b == "eng") or (a == "eng" and b == "spa")


def _score_and_summarize_pack(
    pack_id: str,
    channel_id: int,
    channel_name: str,
    signature: str,
    ep_map: dict[tuple[int, int], dict],
    out_of_range: list[dict],
    meta: dict,
    lang_pref: str,
    is_hybrid: bool = False,
) -> dict:
    seasons: dict[int, list[dict]] = {}
    for (s_num, _), cand in sorted(ep_map.items()):
        seasons.setdefault(s_num, []).append(cand)

    all_eps = [ep for s in sorted(seasons) for ep in seasons[s]]
    total_eps = len(all_eps)
    total_bytes = sum(ep["size_bytes"] for ep in all_eps)
    direct_cnt = sum(1 for ep in all_eps if ep["is_direct"])
    conv_cnt = total_eps - direct_cnt
    direct_ratio = (direct_cnt / total_eps) if total_eps else 0.0

    ep_title_matches = sum(1 for ep in all_eps if ep.get("ep_title_match"))
    ep_title_ratio = (ep_title_matches / total_eps) if total_eps else 0.0

    conflict_eps = [ep for ep in all_eps if ep.get("is_conflict")]
    conflict_ratio = (len(conflict_eps) / total_eps) if total_eps else 1.0
    has_conflict = (conflict_ratio >= 0.25) or (len(conflict_eps) >= 2 and conflict_ratio > 0.15)

    warnings: list[str] = []
    if has_conflict:
        reason_counts = Counter(r for ep in conflict_eps for r in ep.get("conflict_reasons", []))
        top_reasons = [r for r, _ in reason_counts.most_common(2)]
        warnings.append("⚠️ Posible otra versión" + (f" ({'; '.join(top_reasons)})" if top_reasons else ""))
    if out_of_range:
        warnings.append(f"🧹 {len(out_of_range)} cap(s) fuera del rango oficial separados")

    lang_counts = Counter(ep["lang_code"] for ep in all_eps)
    dom_lang_code = lang_counts.most_common(1)[0][0] if lang_counts else "und"
    lang_badge_map = {"dual": "🌐Dual", "spa": "🇪🇸Esp", "eng": "🇺🇸Ing", "und": "❓N/D"}
    dominant_lang_badge = lang_badge_map.get(dom_lang_code, "❓N/D")

    qual_counts = Counter(ep["qual_tag"] for ep in all_eps)
    dominant_qual = qual_counts.most_common(1)[0][0] if qual_counts else "N/D"

    # Cobertura oficial por temporada
    official_seasons = meta.get("official_seasons") or {}
    coverage_lines: list[str] = []
    complete_seasons = 0
    if official_seasons:
        total_official = sum(official_seasons.values()) or 1
        covered_official = 0
        for s_num in sorted(seasons):
            found_cnt = len(seasons[s_num])
            off_cnt = official_seasons.get(s_num)
            if off_cnt:
                covered_official += min(found_cnt, off_cnt)
                if found_cnt >= off_cnt:
                    complete_seasons += 1
                    coverage_lines.append(f"T{s_num}: {found_cnt}/{off_cnt} ✅")
                else:
                    coverage_lines.append(f"T{s_num}: {found_cnt}/{off_cnt} ⚠️")
            else:
                coverage_lines.append(f"T{s_num}: {found_cnt} caps")
        official_coverage_ratio = min(1.0, covered_official / total_official)
    else:
        for s_num in sorted(seasons):
            eps = seasons[s_num]
            max_e = max(e["episode"] for e in eps)
            if len(eps) == max_e:
                complete_seasons += 1
                coverage_lines.append(f"T{s_num}: {len(eps)}/{max_e} ✅")
            else:
                coverage_lines.append(f"T{s_num}: {len(eps)}/{max_e} ⚠️")
        official_coverage_ratio = min(1.0, total_eps / max(10, total_eps))

    # =====================================================
    # SISTEMA DE PUNTAJE DE PACK DE SERIE (0 - 100)
    # =====================================================
    # A. Limpieza / Desambiguación (0..30)
    pts_clean = 30.0 if not has_conflict else max(0.0, 12.0 * (1.0 - conflict_ratio))

    # B. Cobertura oficial y temporadas completas (0..30)
    pts_cov = (24.0 * official_coverage_ratio) + min(6.0, complete_seasons * 2.0)

    # C. Calidad media de episodios + coincidencia de títulos oficiales (0..25)
    avg_ep_score = (sum(ep["total"] for ep in all_eps) / total_eps) if total_eps else 0.0
    pts_ep_quality = (avg_ep_score / 100.0) * 18.0 + (ep_title_ratio * 7.0)

    # D. Idioma preferido + formato directo MP4 (0..15)
    lang_match_rank = 1
    if lang_pref == "spa":
        if dom_lang_code in ("spa", "dual"):
            pts_lang, lang_match_rank = 9.0, 2
        elif dom_lang_code == "und":
            pts_lang, lang_match_rank = 5.0, 1
        else:
            pts_lang, lang_match_rank = 1.0, 0
    elif lang_pref == "eng":
        if dom_lang_code in ("eng", "dual"):
            pts_lang, lang_match_rank = 9.0, 2
        elif dom_lang_code == "und":
            pts_lang, lang_match_rank = 5.0, 1
        else:
            pts_lang, lang_match_rank = 1.0, 0
    else:
        pts_lang = 9.0 if dom_lang_code == "dual" else (7.0 if dom_lang_code in ("spa", "eng") else 5.0)

    pts_direct = 6.0 * direct_ratio
    score = round(max(0.0, min(100.0, pts_clean + pts_cov + pts_ep_quality + pts_lang + pts_direct)), 1)

    sample_first = all_eps[0]["raw_filename"][:62] if all_eps else ""
    sample_last = all_eps[-1]["raw_filename"][:62] if len(all_eps) > 1 else ""

    return {
        "pack_id": pack_id,
        "channel_id": channel_id,
        "channel_name": channel_name,
        "signature": signature,
        "score": score,
        "has_conflict": has_conflict,
        "warnings": warnings,
        "seasons": seasons,
        "all_eps": all_eps,
        "out_of_range": out_of_range,
        "total_eps": total_eps,
        "direct_cnt": direct_cnt,
        "conv_cnt": conv_cnt,
        "direct_ratio": direct_ratio,
        "total_bytes": total_bytes,
        "dominant_lang_code": dom_lang_code,
        "dominant_lang_badge": dominant_lang_badge,
        "dominant_qual": dominant_qual,
        "lang_match_rank": lang_match_rank,
        "ep_title_matches": ep_title_matches,
        "official_coverage_ratio": official_coverage_ratio,
        "coverage_lines": coverage_lines,
        "sample_first": sample_first,
        "sample_last": sample_last,
        "is_hybrid": is_hybrid,
    }


def cluster_series_packs(
    raw_candidates: list[dict],
    meta: dict,
    lang_pref: str = "ask",
    max_packs: int = config.MAX_SERIES_PACKS,
) -> list[dict]:
    grouped: dict[tuple[int, str], list[dict]] = {}
    for cand in raw_candidates:
        key = (int(cand["channel_id"]), cand["release_signature"])
        grouped.setdefault(key, []).append(cand)

    packs: list[dict] = []
    seq = 0

    for (ch_id, sig), items in grouped.items():
        items_sorted = sorted(items, key=lambda x: x["msg"].id)
        ch_name = items_sorted[0]["channel_name"]

        # Sub-packs: solo divide si hay episodio repetido separado >600 msgs o idioma opuesto (spa vs eng)
        subpacks: list[dict] = []

        for cand in items_sorted:
            if cand["out_of_range"]:
                if not subpacks:
                    subpacks.append({"ep_map": {}, "out_of_range": [], "langs": set()})
                subpacks[-1]["out_of_range"].append(cand)
                continue

            ep_key = (cand["season"], cand["episode"])
            placed = False

            for sp in subpacks:
                existing = sp["ep_map"].get(ep_key)
                if existing is None:
                    # Verifica si el idioma explícito contradice al sub-pack completo cuando ya hay conflicto
                    has_opposite = any(_langs_are_opposite(cand["lang_code"], lg) for lg in sp["langs"])
                    if has_opposite:
                        continue
                    sp["ep_map"][ep_key] = cand
                    if cand["lang_code"] in ("spa", "eng"):
                        sp["langs"].add(cand["lang_code"])
                    placed = True
                    break

                # Ya existe ese (s, e) en este sub-pack
                gap = abs(cand["msg"].id - existing["msg"].id)
                opp_lang = _langs_are_opposite(cand["lang_code"], existing["lang_code"])
                if gap <= config.PACK_SPLIT_MSG_GAP and not opp_lang:
                    # Mismo lote (resubida o versión mejor): conserva el de mayor puntaje
                    if (cand["total"], cand["is_direct"], cand["size_bytes"]) > (
                        existing["total"],
                        existing["is_direct"],
                        existing["size_bytes"],
                    ):
                        sp["ep_map"][ep_key] = cand
                    placed = True
                    break

            if not placed:
                langs_init = {cand["lang_code"]} if cand["lang_code"] in ("spa", "eng") else set()
                subpacks.append({"ep_map": {ep_key: cand}, "out_of_range": [], "langs": langs_init})

        for idx_sp, sp in enumerate(subpacks, start=1):
            if not sp["ep_map"]:
                continue
            seq += 1
            sig_label = f"{sig} #{idx_sp}" if len(subpacks) > 1 else sig
            packs.append(
                _score_and_summarize_pack(
                    pack_id=f"p{seq}",
                    channel_id=ch_id,
                    channel_name=ch_name,
                    signature=sig_label,
                    ep_map=sp["ep_map"],
                    out_of_range=sp["out_of_range"],
                    meta=meta,
                    lang_pref=lang_pref,
                )
            )

    # Orden: limpios primero -> puntaje 0-100 -> coincidencia de títulos -> cobertura oficial -> idioma -> MP4
    packs.sort(
        key=lambda p: (
            not p["has_conflict"],
            p["score"],
            p["ep_title_matches"],
            p["official_coverage_ratio"],
            p["lang_match_rank"],
            p["direct_ratio"],
            p["total_eps"],
        ),
        reverse=True,
    )
    return packs[:max_packs]


# =========================================================
# FILTRO EN MEMORIA Y MODO HÍBRIDO (SIN RE-ESCANEAR TELEGRAM)
# =========================================================
def apply_series_filter(
    raw_candidates: list[dict],
    meta: dict,
    lang_pref: str = "ask",
    filter_cfg: dict | None = None,
    max_packs: int = config.MAX_SERIES_PACKS,
) -> list[dict]:
    cfg = filter_cfg or {}
    excludes = [utils.norm_text(t) for t in (cfg.get("exclude_tokens") or []) if utils.norm_text(t)]
    only_year = cfg.get("only_year")
    clean_only = bool(cfg.get("clean_only"))

    filtered: list[dict] = []
    for cand in raw_candidates:
        if clean_only and (cand["is_conflict"] or cand["out_of_range"]):
            continue
        if excludes and any(ex in cand["haystack"] for ex in excludes):
            continue
        if only_year:
            years_in_txt = [int(y) for y in config.YEAR_RE.findall(cand["raw_filename"] + " " + (cand["msg"].raw_text or ""))]
            if years_in_txt and only_year not in years_in_txt:
                continue
            if cand.get("conflict_year") and cand["conflict_year"] != only_year:
                continue
        filtered.append(cand)

    return cluster_series_packs(filtered, meta, lang_pref=lang_pref, max_packs=max_packs)


def extract_suggested_exclusions(raw_candidates: list[dict], meta: dict) -> list[str]:
    allowed_vocab, _ = _official_vocab(meta)
    counts: Counter = Counter()
    for cand in raw_candidates:
        for t in cand.get("trigger_hits") or []:
            if t not in allowed_vocab:
                counts[t] += 1
    return [tok for tok, _ in counts.most_common(4)]


def build_hybrid_pack(packs: list[dict], meta: dict, lang_pref: str = "ask", base_index: int = 0) -> dict | None:
    clean_packs = [p for p in packs if not p["has_conflict"]]
    if not clean_packs:
        return None

    base = packs[base_index] if (0 <= base_index < len(packs) and not packs[base_index]["has_conflict"]) else clean_packs[0]
    merged: dict[tuple[int, int], dict] = {}
    for ep in base["all_eps"]:
        merged[(ep["season"], ep["episode"])] = ep

    donors_used: set[str] = {base["channel_name"]}
    filled_count = 0

    for other in clean_packs:
        if other["pack_id"] == base["pack_id"]:
            continue
        for ep in other["all_eps"]:
            key = (ep["season"], ep["episode"])
            if key not in merged:
                merged[key] = ep
                donors_used.add(other["channel_name"])
                filled_count += 1

    if not merged:
        return None

    sig = f"Híbrido ({base['signature'][:20]} +{filled_count} rellenos)"
    pack = _score_and_summarize_pack(
        pack_id="hybrid",
        channel_id=base["channel_id"],
        channel_name=", ".join(list(donors_used)[:3]),
        signature=sig,
        ep_map=merged,
        out_of_range=[],
        meta=meta,
        lang_pref=lang_pref,
        is_hybrid=True,
    )
    pack["filled_count"] = filled_count
    return pack


def format_pack_episode_lines(pack: dict, meta: dict) -> list[str]:
    lines: list[str] = []
    official_seasons = meta.get("official_seasons") or {}
    for s_num, eps in sorted(pack["seasons"].items()):
        off = official_seasons.get(s_num)
        s_hdr = f"**Temporada {s_num}** ({len(eps)}/{off})" if off else f"**Temporada {s_num}** ({len(eps)} caps)"
        lines.append(f"\n📂 {s_hdr}")
        for ep in eps:
            fmt = "⚡MP4" if ep["is_direct"] else "⚙️MKV"
            ok_title = " 🎯" if ep.get("ep_title_match") else ""
            warn = " ⚠️" if ep.get("is_conflict") else ""
            lines.append(
                f"• `{ep['ep_code']}` | {fmt} | {ep['lang_badge']} | `{ep['gb']:.2f} GB` | ⭐`{ep['total']}`{ok_title}{warn}\n"
                f"  `{ep['raw_filename'][:68]}`"
            )
    if pack.get("out_of_range"):
        lines.append(f"\n🧹 **Separados fuera de rango oficial ({len(pack['out_of_range'])}):**")
        for ep in pack["out_of_range"][:20]:
            lines.append(f"• `{ep['ep_code']}` — `{ep['raw_filename'][:60]}`")
    return lines


# =========================================================
# ESCANEO EN CANALES DE TELEGRAM
# =========================================================
async def _iter_channel_safe(ch: int, query: str, limit: int) -> tuple[str, list]:
    async def _do():
        ent = await state.user_client.get_entity(ch)
        ch_name = getattr(ent, "title", str(ch))
        state.channel_names[ch] = ch_name
        msgs = []
        async for msg in state.user_client.iter_messages(ent, search=query, limit=limit):
            if utils.is_video_message(msg):
                msgs.append((ch, msg))
        return ch_name, msgs

    try:
        return await asyncio.wait_for(_do(), timeout=config.SEARCH_CHANNEL_TIMEOUT)
    except Exception as e:
        print(f"[Buscar] Timeout/Error canal {ch} '{query}': {e}", flush=True)
        return state.channel_names.get(ch, str(ch)), []


async def search_top5_movies(meta: dict, lang_pref: str = "ask") -> list[dict]:
    if not state.SEARCH_CHANNELS:
        raise RuntimeError("No hay canales configurados. Usa `/canales` o `/escanear`.")
    if not state.user_client or not state.user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank.")

    queries = make_search_queries(meta)
    candidates: list[dict] = []
    seen: set[tuple[int, int]] = set()

    for q in queries:
        results = await asyncio.gather(*(_iter_channel_safe(ch, q, 25) for ch in state.SEARCH_CHANNELS))
        for ch_name, msgs in results:
            for ch_id, msg in msgs:
                key = (ch_id, msg.id)
                if key in seen:
                    continue
                seen.add(key)
                scored = analyze_candidate(meta, msg, lang_pref=lang_pref)
                scored["channel_name"] = ch_name
                scored["channel_id"] = ch_id
                candidates.append(scored)

    candidates.sort(
        key=lambda x: (not x["is_conflict"], x["total"], x["is_direct"], x["size_bytes"]),
        reverse=True,
    )
    return candidates[: config.MAX_MOVIE_RESULTS]


async def search_series_packs(meta: dict, lang_pref: str = "ask") -> tuple[list[dict], list[dict]]:
    """
    Devuelve (top_packs, raw_candidates).
    - top_packs: hasta MAX_SERIES_PACKS (5 lotes) ordenados y puntuados 0-100.
    - raw_candidates: lista cruda en memoria para aplicar filtros y modo híbrido sin re-escanear.
    """
    if not state.SEARCH_CHANNELS:
        raise RuntimeError("No hay canales configurados. Usa `/canales` o `/escanear`.")
    if not state.user_client or not state.user_client.is_connected():
        raise RuntimeError("Falta configurar `USER_SESSION_STRING` en Northflank.")

    queries = make_search_queries(meta)
    raw_candidates: list[dict] = []
    seen: set[tuple[int, int]] = set()

    for q in queries:
        results = await asyncio.gather(*(_iter_channel_safe(ch, q, 120) for ch in state.SEARCH_CHANNELS))
        for ch_name, msgs in results:
            for ch_id, msg in msgs:
                key = (ch_id, msg.id)
                if key in seen:
                    continue
                seen.add(key)

                fname = getattr(msg.file, "name", "") or ""
                s, e = utils.parse_episode_info(msg.raw_text or "", fname, allow_leading_num=True)
                if e is None:
                    continue
                if s is None:
                    # Si la serie tiene 1 sola temporada oficial conocida, asume T1; si no, omite ambiguos sin temporada
                    official = meta.get("official_seasons") or {}
                    if len(official) == 1:
                        s = next(iter(official.keys()))
                    else:
                        continue

                scored = analyze_candidate(meta, msg, lang_pref=lang_pref, season=s, episode=e)
                scored["channel_name"] = ch_name
                scored["channel_id"] = ch_id
                raw_candidates.append(scored)

    packs = cluster_series_packs(raw_candidates, meta, lang_pref=lang_pref, max_packs=config.MAX_SERIES_PACKS)
    return packs, raw_candidates
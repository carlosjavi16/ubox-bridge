import asyncio
import html
import json
import re
import time
import urllib.parse
import urllib.request

import config
import state
import utils


# =========================================================
# LIMPIEZA DE TÍTULOS Y HTTP LIGERO (STDLIB)
# =========================================================
def clean_preview_title(raw: str | None) -> str | None:
    if not raw:
        return None
    t = html.unescape(raw).strip()
    t = re.sub(r"\s*-\s*IMDb.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*⭐.*$", "", t).strip()
    t = re.sub(r"\s*\((?:TV\s+Series\s+|Serie\s+de\s+TV\s+)?\d{4}.*$", "", t, flags=re.IGNORECASE).strip()
    return t if len(t) >= 2 else None


def extract_title_from_tg_preview(msg) -> str | None:
    media = getattr(msg, "media", None)
    wp = getattr(media, "webpage", None) if media else None
    if wp and getattr(wp, "title", None):
        return clean_preview_title(wp.title)
    return None


def _http_get_json_sync(url: str, headers: dict | None = None, timeout: int = 8):
    req_headers = {"User-Agent": "UBoxBot/2.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None


def _parse_year_str(raw) -> int | None:
    if raw is None:
        return None
    m = re.search(r"(19\d{2}|20\d{2})", str(raw))
    return int(m.group(1)) if m else None


def _dedupe_titles(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        t = (raw or "").strip()
        nt = utils.norm_text(t)
        if t and nt and nt not in seen:
            seen.add(nt)
            out.append(t)
    return out


# =========================================================
# FUENTES BASE: IMDB SUGGESTION + WIKIDATA / IMDB HTML (ES)
# =========================================================
def _fetch_wikidata_spanish_title_sync(clean_id: str) -> str | None:
    sparql = (
        f'SELECT ?label WHERE {{ ?item wdt:P345 "{clean_id}" . '
        f'?item rdfs:label ?label . FILTER(LANG(?label) = "es") }} LIMIT 1'
    )
    url = "https://query.wikidata.org/sparql?format=json&query=" + urllib.parse.quote(sparql)
    data = _http_get_json_sync(url, timeout=6)
    if not isinstance(data, dict):
        return None
    bindings = (data.get("results") or {}).get("bindings") or []
    if bindings:
        val = (bindings[0].get("label") or {}).get("value")
        return clean_preview_title(val)
    return None


def _fetch_imdb_html_spanish_sync(clean_id: str) -> str | None:
    url = f"https://www.imdb.com/title/{clean_id}/"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "es-419,es;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            page = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', page, re.IGNORECASE)
        if m:
            return clean_preview_title(m.group(1))
    except Exception:
        pass
    return None


def _fetch_imdb_suggestion_sync(clean_id: str) -> dict:
    url = f"https://v3.sg.media-imdb.com/suggestion/t/{clean_id}.json"
    data = _http_get_json_sync(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    out = {"title_en": None, "start_year": None, "end_year": None, "is_series": False}
    if not isinstance(data, dict):
        return out

    picked = None
    for item in data.get("d", []):
        if str(item.get("id", "")).lower() == clean_id:
            picked = item
            break
    if not picked and data.get("d"):
        picked = data["d"][0]
    if not picked:
        return out

    qid = (picked.get("qid") or "").lower()
    q = (picked.get("q") or "").lower()
    out["is_series"] = ("series" in qid) or ("series" in q) or (qid in ("tvseries", "tvminiseries"))
    out["title_en"] = picked.get("l")
    out["start_year"] = _parse_year_str(picked.get("y"))

    yr_str = str(picked.get("yr") or "")
    if yr_str:
        years = [int(y) for y in re.findall(r"(19\d{2}|20\d{2})", yr_str)]
        if years:
            out["start_year"] = out["start_year"] or years[0]
            if len(years) >= 2:
                out["end_year"] = years[1]
            elif yr_str.rstrip().endswith("-"):
                out["end_year"] = time.gmtime().tm_year
    return out


# =========================================================
# FUENTE PRINCIPAL: TMDB API v3 (SI TMDB_API_KEY ESTÁ ACTIVA)
# =========================================================
def _fetch_tmdb_sync(clean_id: str) -> dict | None:
    api_key = config.TMDB_API_KEY
    if not api_key:
        return None

    base = "https://api.themoviedb.org/3"
    find_url = f"{base}/find/{clean_id}?api_key={urllib.parse.quote(api_key)}&external_source=imdb_id&language=es-MX"
    found = _http_get_json_sync(find_url, timeout=8)
    if not isinstance(found, dict):
        return None

    tv_list = found.get("tv_results") or []
    mov_list = found.get("movie_results") or []

    if tv_list:
        tv_id = tv_list[0].get("id")
        if not tv_id:
            return None
        detail_url = (
            f"{base}/tv/{tv_id}?api_key={urllib.parse.quote(api_key)}"
            "&language=es-MX&append_to_response=alternative_titles"
        )
        det = _http_get_json_sync(detail_url, timeout=9)
        if not isinstance(det, dict):
            return None

        titles: list[str] = []
        akas: list[str] = []
        for k in ("name", "original_name"):
            if det.get(k):
                titles.append(det[k])
                akas.append(det[k])

        for alt in (det.get("alternative_titles") or {}).get("results") or []:
            if alt.get("title"):
                akas.append(alt["title"])

        start_year = _parse_year_str(det.get("first_air_date"))
        end_year = _parse_year_str(det.get("last_air_date"))
        if det.get("in_production"):
            end_year = max(end_year or 0, time.gmtime().tm_year)

        runtimes = [int(r) for r in (det.get("episode_run_time") or []) if isinstance(r, (int, float)) and r > 0]
        avg_runtime = int(round(sum(runtimes) / len(runtimes))) if runtimes else None

        official_seasons: dict[int, int] = {}
        season_nums: list[int] = []
        for s_obj in det.get("seasons") or []:
            s_num = int(s_obj.get("season_number") or 0)
            ep_cnt = int(s_obj.get("episode_count") or 0)
            if s_num > 0 and ep_cnt > 0:
                official_seasons[s_num] = ep_cnt
                season_nums.append(s_num)

        episode_titles: dict[tuple[int, int], list[str]] = {}
        # Carga temporadas en lotes de 20 con append_to_response en una sola petición por lote
        for lang_code in ("es-MX", "en-US"):
            if lang_code == "en-US" and len(season_nums) > 12:
                break
            for i in range(0, len(season_nums), 20):
                batch = season_nums[i : i + 20]
                append_str = ",".join(f"season/{sn}" for sn in batch)
                s_url = (
                    f"{base}/tv/{tv_id}?api_key={urllib.parse.quote(api_key)}"
                    f"&language={lang_code}&append_to_response={urllib.parse.quote(append_str)}"
                )
                s_data = _http_get_json_sync(s_url, timeout=10)
                if not isinstance(s_data, dict):
                    continue
                if lang_code == "en-US" and s_data.get("name"):
                    titles.append(s_data["name"])
                    akas.append(s_data["name"])
                for sn in batch:
                    sec = s_data.get(f"season/{sn}")
                    if not isinstance(sec, dict):
                        continue
                    eps = sec.get("episodes") or []
                    if eps:
                        max_ep = max(int(ep.get("episode_number") or 0) for ep in eps)
                        official_seasons[sn] = max(official_seasons.get(sn, 0), max_ep, len(eps))
                    for ep in eps:
                        en = int(ep.get("episode_number") or 0)
                        ename = (ep.get("name") or "").strip()
                        if en > 0 and ename and not re.match(r"^(episodio|episode)\s*\d+$", ename, re.IGNORECASE):
                            bucket = episode_titles.setdefault((sn, en), [])
                            if ename not in bucket:
                                bucket.append(ename)
                        if avg_runtime is None and ep.get("runtime"):
                            try:
                                rt = int(ep["runtime"])
                                if rt > 0:
                                    avg_runtime = rt
                            except Exception:
                                pass

        return {
            "is_series": True,
            "titles": _dedupe_titles(titles),
            "akas": _dedupe_titles(akas),
            "start_year": start_year,
            "end_year": end_year,
            "avg_runtime": avg_runtime,
            "official_seasons": official_seasons,
            "episode_titles": episode_titles,
            "source": "tmdb",
        }

    if mov_list:
        mov_id = mov_list[0].get("id")
        if not mov_id:
            return None
        detail_url = (
            f"{base}/movie/{mov_id}?api_key={urllib.parse.quote(api_key)}"
            "&language=es-MX&append_to_response=alternative_titles"
        )
        det = _http_get_json_sync(detail_url, timeout=8)
        if not isinstance(det, dict):
            return None

        titles = [det.get("title"), det.get("original_title")]
        akas = list(titles)
        for alt in (det.get("alternative_titles") or {}).get("titles") or []:
            if alt.get("title"):
                akas.append(alt["title"])

        start_year = _parse_year_str(det.get("release_date"))
        runtime = int(det["runtime"]) if isinstance(det.get("runtime"), (int, float)) and det["runtime"] > 0 else None
        return {
            "is_series": False,
            "titles": _dedupe_titles([t for t in titles if t]),
            "akas": _dedupe_titles([t for t in akas if t]),
            "start_year": start_year,
            "end_year": start_year,
            "avg_runtime": runtime,
            "official_seasons": {},
            "episode_titles": {},
            "source": "tmdb",
        }

    return None


# =========================================================
# RESPALDO AUTOMÁTICO SIN API KEY: TVMAZE
# =========================================================
def _fetch_tvmaze_sync(clean_id: str) -> dict | None:
    lookup_url = f"https://api.tvmaze.com/lookup/shows?imdb={urllib.parse.quote(clean_id)}"
    show = _http_get_json_sync(lookup_url, timeout=8)
    if not isinstance(show, dict) or not show.get("id"):
        return None

    show_id = show["id"]
    titles = [show.get("name")] if show.get("name") else []
    akas = list(titles)

    start_year = _parse_year_str(show.get("premiered"))
    end_year = _parse_year_str(show.get("ended"))
    if (show.get("status") or "").lower() == "running":
        end_year = max(end_year or 0, time.gmtime().tm_year)

    avg_runtime = show.get("averageRuntime") or show.get("runtime")
    avg_runtime = int(avg_runtime) if isinstance(avg_runtime, (int, float)) and avg_runtime > 0 else None

    official_seasons: dict[int, int] = {}
    episode_titles: dict[tuple[int, int], list[str]] = {}
    eps = _http_get_json_sync(f"https://api.tvmaze.com/shows/{show_id}/episodes", timeout=9)
    if isinstance(eps, list):
        for ep in eps:
            if not isinstance(ep, dict):
                continue
            sn = ep.get("season")
            en = ep.get("number")
            if not isinstance(sn, int) or not isinstance(en, int) or sn <= 0 or en <= 0:
                continue
            official_seasons[sn] = max(official_seasons.get(sn, 0), en)
            ename = (ep.get("name") or "").strip()
            if ename:
                bucket = episode_titles.setdefault((sn, en), [])
                if ename not in bucket:
                    bucket.append(ename)

    aka_list = _http_get_json_sync(f"https://api.tvmaze.com/shows/{show_id}/akas", timeout=7)
    if isinstance(aka_list, list):
        for a in aka_list:
            if isinstance(a, dict) and a.get("name"):
                akas.append(a["name"])

    return {
        "is_series": True,
        "titles": _dedupe_titles(titles),
        "akas": _dedupe_titles(akas),
        "start_year": start_year,
        "end_year": end_year,
        "avg_runtime": avg_runtime,
        "official_seasons": official_seasons,
        "episode_titles": episode_titles,
        "source": "tvmaze",
    }


# =========================================================
# MOTOR UNIFICADO CON CACHÉ TTL (3 HORAS / MÁX. 120 ENTRADAS)
# =========================================================
def _prune_metadata_cache():
    now = time.monotonic()
    expired = [k for k, (_, ts) in state.metadata_cache.items() if (now - ts) >= config.METADATA_CACHE_TTL]
    for k in expired:
        state.metadata_cache.pop(k, None)
    while len(state.metadata_cache) >= config.METADATA_CACHE_MAX:
        oldest_key = min(state.metadata_cache.items(), key=lambda kv: kv[1][1])[0]
        state.metadata_cache.pop(oldest_key, None)


def fetch_rich_metadata_sync(imdb_id: str, preview_title: str | None = None) -> dict:
    clean_id = utils.extract_clean_imdb(imdb_id)
    if not clean_id:
        return build_manual_metadata(preview_title or "", imdb_id=None)

    now = time.monotonic()
    cached = state.metadata_cache.get(clean_id)
    if cached and (now - cached[1]) < config.METADATA_CACHE_TTL:
        meta = dict(cached[0])
        if preview_title:
            meta["titles"] = _dedupe_titles([preview_title] + list(meta.get("titles") or []))
            meta["akas"] = _dedupe_titles([preview_title] + list(meta.get("akas") or []))
            meta["primary_title"] = meta["titles"][0] if meta["titles"] else meta.get("primary_title", "")
        return meta

    imdb_base = _fetch_imdb_suggestion_sync(clean_id)
    tmdb_data = _fetch_tmdb_sync(clean_id)

    tvmaze_data = None
    if not tmdb_data or (tmdb_data.get("is_series") and not tmdb_data.get("official_seasons")):
        if imdb_base["is_series"] or (tmdb_data and tmdb_data.get("is_series")) or not imdb_base["title_en"]:
            tvmaze_data = _fetch_tvmaze_sync(clean_id)

    is_series = bool(
        (tmdb_data and tmdb_data.get("is_series"))
        or (tvmaze_data is not None)
        or imdb_base["is_series"]
    )

    title_es = preview_title
    if not title_es and not (tmdb_data and tmdb_data.get("titles")):
        title_es = _fetch_wikidata_spanish_title_sync(clean_id) or _fetch_imdb_html_spanish_sync(clean_id)
    elif not title_es and tmdb_data:
        # Complementa con Wikidata si TMDB solo devolvió el título original en inglés
        wk = _fetch_wikidata_spanish_title_sync(clean_id)
        if wk:
            title_es = wk

    raw_titles: list[str] = []
    raw_akas: list[str] = []

    if title_es:
        raw_titles.append(title_es)
        raw_akas.append(title_es)
    if tmdb_data:
        raw_titles.extend(tmdb_data.get("titles") or [])
        raw_akas.extend(tmdb_data.get("akas") or [])
    if imdb_base.get("title_en"):
        raw_titles.append(imdb_base["title_en"])
        raw_akas.append(imdb_base["title_en"])
    if tvmaze_data:
        raw_titles.extend(tvmaze_data.get("titles") or [])
        raw_akas.extend(tvmaze_data.get("akas") or [])

    titles = _dedupe_titles(raw_titles)
    akas = _dedupe_titles(raw_akas)

    start_year = (
        (tmdb_data and tmdb_data.get("start_year"))
        or (tvmaze_data and tvmaze_data.get("start_year"))
        or imdb_base.get("start_year")
    )
    end_year = (
        (tmdb_data and tmdb_data.get("end_year"))
        or (tvmaze_data and tvmaze_data.get("end_year"))
        or imdb_base.get("end_year")
        or start_year
    )
    avg_runtime = (
        (tmdb_data and tmdb_data.get("avg_runtime"))
        or (tvmaze_data and tvmaze_data.get("avg_runtime"))
    )

    official_seasons: dict[int, int] = {}
    if tvmaze_data and tvmaze_data.get("official_seasons"):
        official_seasons.update(tvmaze_data["official_seasons"])
    if tmdb_data and tmdb_data.get("official_seasons"):
        for sn, cnt in tmdb_data["official_seasons"].items():
            official_seasons[sn] = max(official_seasons.get(sn, 0), cnt)

    episode_titles: dict[tuple[int, int], list[str]] = {}
    for src_dict in (tvmaze_data, tmdb_data):
        if not src_dict:
            continue
        for key, names in (src_dict.get("episode_titles") or {}).items():
            bucket = episode_titles.setdefault(key, [])
            for nm in names:
                if nm not in bucket:
                    bucket.append(nm)

    source = "imdb"
    if tmdb_data:
        source = "tmdb+tvmaze" if tvmaze_data else "tmdb"
    elif tvmaze_data:
        source = "tvmaze"

    meta = {
        "imdb_id": clean_id,
        "is_series": is_series,
        "primary_title": titles[0] if titles else "",
        "titles": titles,
        "akas": akas,
        "start_year": start_year,
        "end_year": end_year,
        "avg_runtime": avg_runtime,
        "official_seasons": dict(sorted(official_seasons.items())),
        "episode_titles": episode_titles,
        "source": source,
    }

    _prune_metadata_cache()
    state.metadata_cache[clean_id] = (meta, time.monotonic())
    return meta


def build_manual_metadata(
    manual_title: str,
    imdb_id: str | None = None,
    year: int | None = None,
    is_series: bool = False,
) -> dict:
    clean_id = utils.extract_clean_imdb(imdb_id)
    if clean_id:
        base = dict(fetch_rich_metadata_sync(clean_id))
        base["titles"] = _dedupe_titles([manual_title] + list(base.get("titles") or []))
        base["akas"] = _dedupe_titles([manual_title] + list(base.get("akas") or []))
        base["primary_title"] = manual_title or base.get("primary_title", "")
        if year and not base.get("start_year"):
            base["start_year"] = year
            base["end_year"] = base.get("end_year") or year
        if is_series:
            base["is_series"] = True
        return base

    titles = _dedupe_titles([manual_title])
    return {
        "imdb_id": None,
        "is_series": bool(is_series),
        "primary_title": titles[0] if titles else "",
        "titles": titles,
        "akas": list(titles),
        "start_year": year,
        "end_year": year,
        "avg_runtime": None,
        "official_seasons": {},
        "episode_titles": {},
        "source": "manual",
    }


async def resolve_rich_metadata(imdb_id: str, preview_title: str | None = None) -> dict:
    return await asyncio.to_thread(fetch_rich_metadata_sync, imdb_id, preview_title)


async def resolve_manual_metadata(
    manual_title: str,
    imdb_id: str | None = None,
    year: int | None = None,
    is_series: bool = False,
) -> dict:
    return await asyncio.to_thread(build_manual_metadata, manual_title, imdb_id, year, is_series)
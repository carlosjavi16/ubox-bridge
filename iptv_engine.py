import asyncio
from concurrent.futures import ThreadPoolExecutor
import gzip
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import config
import state
import utils

# =========================================================
# CONFIGURACIÓN DEL VERIFICADOR IPTV
# =========================================================
IPTV_CONCURRENCY = 24
PACK_FETCH_TIMEOUT = 20
PACK_MAX_BYTES = 15 * 1024 * 1024  # 15 MB por lista M3U
MANIFEST_TIMEOUT = 8
MANIFEST_MAX_BYTES = 256 * 1024    # 256 KB máx por manifest .m3u8
SEGMENT_TIMEOUT = 7
SEGMENT_PEEK_BYTES = 1024          # máx 1 KB al hacer fallback GET con Range
MAX_STREAMS_PER_CHANNEL = 8
PROGRESS_INTERVAL_S = 5.0

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_STRICT_SSL_CTX = ssl.create_default_context()
_UNVERIFIED_SSL_CTX = ssl._create_unverified_context()

_QUALITY_TAG_RE = re.compile(
    r"\b(4k|uhd|2160p?|1440p?|1080p?|fhd|full\s*hd|720p?|hd|576p?|540p?|480p?|sd|360p?|240p?)\b",
    re.IGNORECASE,
)
_BRACKET_RE = re.compile(r"[\[\(\{][^\]\)\}]*[\]\)\}]")
_STRIP_NOISE_RE = re.compile(
    r"\b(4k|uhd|2160p?|1440p?|1080p?|fhd|full\s*hd|720p?|hd|576p?|540p?|480p?|sd|360p?|240p?|"
    r"h\.?264|h\.?265|hevc|avc|60fps|50fps|30fps|backup|alt|geo[- ]?blocked|not\s*24/?7|hls|m3u8|live)\b",
    re.IGNORECASE,
)

_QUALITY_RANK = {
    "4K": 2160,
    "UHD": 2160,
    "2160P": 2160,
    "1440P": 1440,
    "1080P": 1080,
    "FHD": 1080,
    "720P": 720,
    "HD": 720,
    "576P": 576,
    "540P": 540,
    "480P": 480,
    "SD": 480,
    "360P": 360,
    "240P": 240,
}

_DIRECT_VIDEO_EXTS = (".ts", ".mp4", ".m4v", ".webm", ".flv", ".mkv")


# =========================================================
# NORMALIZACIÓN DE CANALES Y ETIQUETAS
# =========================================================
def _get_web_origin() -> str:
    raw = (getattr(config, "UBOX_API_URL", "") or "").strip()
    if raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return "https://uneflix.onrender.com"


def _strip_accents(text: str) -> str:
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def extract_quality_tag(name: str, url: str = "") -> str:
    for src in (name or "", url or ""):
        m = _QUALITY_TAG_RE.search(src)
        if not m:
            continue
        raw = re.sub(r"\s+", "", m.group(1).upper())
        if raw in ("FULLHD", "FHD"):
            return "FHD"
        if raw in ("2160", "2160P", "4K", "UHD"):
            return "4K"
        if raw in ("1440", "1440P"):
            return "1440p"
        if raw in ("1080", "1080P"):
            return "1080p"
        if raw in ("720", "720P"):
            return "720p"
        if raw == "HD":
            return "HD"
        if raw in ("576", "576P"):
            return "576p"
        if raw in ("540", "540P"):
            return "540p"
        if raw in ("480", "480P"):
            return "480p"
        if raw == "SD":
            return "SD"
        if raw in ("360", "360P"):
            return "360p"
        if raw in ("240", "240P"):
            return "240p"
    return ""


def quality_score(tag: str) -> int:
    return _QUALITY_RANK.get((tag or "").strip().upper(), 0)


def normalize_channel_uid(name: str) -> str:
    clean = _strip_accents(name or "").lower()
    clean = _BRACKET_RE.sub(" ", clean)
    clean = _STRIP_NOISE_RE.sub(" ", clean)
    clean = re.sub(r"[^a-z0-9]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if clean:
        return clean[:160]
    fallback = re.sub(r"[^a-z0-9]+", " ", _strip_accents(name or "").lower()).strip()
    return (fallback or "canal")[:160]


def clean_display_name(name: str) -> str:
    text = (name or "").strip()
    if not text:
        return "Canal sin nombre"
    # Quita avisos ruidosos tipo [Geo-blocked] o [Not 24/7] conservando el nombre legible
    cleaned = re.sub(
        r"\s*[\[\(]\s*(?:geo[- ]?blocked|not\s*24/?7|offline|backup)\s*[\]\)]",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    return (cleaned or text)[:150]


def clean_category(cat: str, default_cat: str = "General") -> str:
    raw = (cat or "").strip()
    if ";" in raw:
        raw = raw.split(";", 1)[0].strip()
    raw = raw or (default_cat or "General").strip() or "General"
    return raw[:100]


# =========================================================
# DESCARGA Y PARSEO DE LISTAS M3U
# =========================================================
def parse_m3u_content(raw_text: str, source_name: str, default_category: str = "General") -> list[dict]:
    items: list[dict] = []
    default_cat = clean_category(default_category, "General")
    pending_name = ""
    pending_category = default_cat
    pending_logo = ""

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#EXTM3U"):
            continue

        if line.startswith("#EXTINF"):
            logo_m = re.search(r'tvg-logo="([^"]*)"', line, re.IGNORECASE)
            cat_m = re.search(r'group-title="([^"]*)"', line, re.IGNORECASE)
            pending_logo = (logo_m.group(1).strip()[:500]) if logo_m else ""
            raw_cat = cat_m.group(1).strip() if cat_m else ""
            pending_category = clean_category(raw_cat, default_cat)
            pending_name = line.split(",")[-1].strip() if "," in line else ""
            continue

        # Ignora otras directivas (#EXTVLCOPT, #KODIPROP, #EXTGRP, etc.) sin borrar el #EXTINF pendiente
        if line.startswith("#"):
            if line.upper().startswith("#EXTGRP:"):
                grp = line.split(":", 1)[1].strip()
                if grp:
                    pending_category = clean_category(grp, default_cat)
            continue

        if line.startswith(("http://", "https://")):
            name = (pending_name or "Canal sin nombre")[:150]
            items.append({
                "name": name,
                "category": pending_category,
                "logo_url": pending_logo,
                "url": line[:1000],
                "source": (source_name or "Pack")[:150],
                "tag": extract_quality_tag(name, line),
            })
            pending_name = ""
            pending_category = default_cat
            pending_logo = ""

    return items


def fetch_pack_sync(pack: dict) -> tuple[bool, list[dict], str]:
    url = str(pack.get("m3u_url", "")).strip()
    name = str(pack.get("name", "Pack")).strip()[:150] or "Pack"
    default_cat = str(pack.get("default_category", "General")).strip() or "General"
    if not url.startswith(("http://", "https://")):
        return False, [], "URL inválida"

    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, identity",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=PACK_FETCH_TIMEOUT, context=_STRICT_SSL_CTX) as resp:
            raw = resp.read(PACK_MAX_BYTES)
            enc = (resp.headers.get("Content-Encoding") or "").lower()
            if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            text = raw.decode("utf-8", errors="replace")
            parsed = parse_m3u_content(text, source_name=name, default_category=default_cat)
            return True, parsed, ""
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLError):
            try:
                with urllib.request.urlopen(req, timeout=PACK_FETCH_TIMEOUT, context=_UNVERIFIED_SSL_CTX) as resp:
                    raw = resp.read(PACK_MAX_BYTES)
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
                    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                        try:
                            raw = gzip.decompress(raw)
                        except Exception:
                            pass
                    text = raw.decode("utf-8", errors="replace")
                    parsed = parse_m3u_content(text, source_name=name, default_category=default_cat)
                    return True, parsed, ""
            except Exception as inner_exc:
                return False, [], str(inner_exc)[:120]
        return False, [], str(exc)[:120]
    except Exception as exc:
        return False, [], str(exc)[:120]


# =========================================================
# VERIFICACIÓN HTTP DE STREAMS (MANIFEST -> VARIANTE -> SEGMENTO)
# =========================================================
def _cors_allows_origin(headers, origin: str) -> bool:
    acao = (headers.get("Access-Control-Allow-Origin") or "").strip()
    if not acao:
        return False
    if acao == "*":
        return True
    return acao.lower() == origin.lower()


def _is_html_payload(content_type: str, sample: bytes) -> bool:
    ct = (content_type or "").lower()
    if "text/html" in ct or "application/xhtml" in ct:
        return True
    head = sample.lstrip()[:64].lower()
    return head.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _http_probe(
    url: str,
    origin: str,
    method: str = "GET",
    timeout: int = MANIFEST_TIMEOUT,
    max_bytes: int = MANIFEST_MAX_BYTES,
    extra_headers: dict | None = None,
) -> dict:
    """
    Ejecuta una petición HTTP/HTTPS intentando primero SSL estricto.
    Si falla solo por certificado SSL, reintenta sin verificación marcando ssl_strict=False.
    """
    headers = {
        "User-Agent": BROWSER_UA,
        "Origin": origin,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    if extra_headers:
        headers.update(extra_headers)

    def _do_request(ctx, ssl_strict: bool) -> dict:
        req = urllib.request.Request(url, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = getattr(resp, "status", 200) or 200
            final_url = resp.geturl() or url
            ctype = (resp.headers.get("Content-Type") or "").lower()
            cors_ok = _cors_allows_origin(resp.headers, origin)
            body = b""
            if method != "HEAD" and max_bytes > 0:
                body = resp.read(max_bytes)
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc or body[:2] == b"\x1f\x8b":
                    try:
                        body = gzip.decompress(body)
                    except Exception:
                        pass
            is_https = final_url.lower().startswith("https://")
            return {
                "ok": 200 <= status < 300,
                "status": status,
                "final_url": final_url,
                "content_type": ctype,
                "cors_ok": cors_ok,
                "https_ok": is_https and ssl_strict,
                "body": body,
            }

    try:
        return _do_request(_STRICT_SSL_CTX, ssl_strict=True)
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "status": exc.code,
            "final_url": url,
            "content_type": "",
            "cors_ok": False,
            "https_ok": False,
            "body": b"",
        }
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLError):
            try:
                return _do_request(_UNVERIFIED_SSL_CTX, ssl_strict=False)
            except Exception:
                pass
        return {
            "ok": False,
            "status": 0,
            "final_url": url,
            "content_type": "",
            "cors_ok": False,
            "https_ok": False,
            "body": b"",
        }
    except ssl.SSLError:
        try:
            return _do_request(_UNVERIFIED_SSL_CTX, ssl_strict=False)
        except Exception:
            return {
                "ok": False,
                "status": 0,
                "final_url": url,
                "content_type": "",
                "cors_ok": False,
                "https_ok": False,
                "body": b"",
            }
    except Exception:
        return {
            "ok": False,
            "status": 0,
            "final_url": url,
            "content_type": "",
            "cors_ok": False,
            "https_ok": False,
            "body": b"",
        }


def _extract_hls_entries(playlist_text: str, base_url: str) -> tuple[bool, list[str]]:
    """
    Devuelve (is_master, uris_resueltas).
    Si contiene #EXT-X-STREAM-INF, es un master playlist y extrae las URLs de variantes.
    En caso contrario, extrae los segmentos de medios.
    """
    lines = [ln.strip() for ln in (playlist_text or "").splitlines() if ln.strip()]
    is_master = any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines)
    uris: list[str] = []

    if is_master:
        expect_uri = False
        for ln in lines:
            if ln.startswith("#EXT-X-STREAM-INF"):
                expect_uri = True
                continue
            if expect_uri and not ln.startswith("#"):
                uris.append(urllib.parse.urljoin(base_url, ln))
                expect_uri = False
        if not uris:
            for ln in lines:
                if not ln.startswith("#"):
                    uris.append(urllib.parse.urljoin(base_url, ln))
    else:
        for ln in lines:
            if not ln.startswith("#"):
                uris.append(urllib.parse.urljoin(base_url, ln))
        if not uris:
            for ln in lines:
                if ln.startswith("#EXT-X-MAP:"):
                    m = re.search(r'URI="([^"]+)"', ln)
                    if m:
                        uris.append(urllib.parse.urljoin(base_url, m.group(1)))
                        break

    return is_master, uris


def _probe_segment(seg_url: str, origin: str) -> tuple[bool, bool]:
    """
    Prueba el primer segmento de medios con HEAD y respaldo GET (Range: 0-1023).
    Devuelve (apk_ok, web_hop_ok).
    """
    head_res = _http_probe(
        seg_url,
        origin=origin,
        method="HEAD",
        timeout=SEGMENT_TIMEOUT,
        max_bytes=0,
    )
    if head_res["ok"] and not _is_html_payload(head_res["content_type"], b""):
        # Si es HTTPS pero HEAD omitió CORS, validamos con GET Range corto para no dar falso negativo en web
        if head_res["https_ok"] and not head_res["cors_ok"]:
            get_res = _http_probe(
                seg_url,
                origin=origin,
                method="GET",
                timeout=SEGMENT_TIMEOUT,
                max_bytes=SEGMENT_PEEK_BYTES,
                extra_headers={"Range": "bytes=0-1023"},
            )
            if get_res["ok"] and not _is_html_payload(get_res["content_type"], get_res["body"]):
                return True, bool(get_res["https_ok"] and get_res["cors_ok"])
        return True, bool(head_res["https_ok"] and head_res["cors_ok"])

    # Fallback: muchos servidores IPTV rechazan HEAD (405/403/400) pero aceptan GET parcial
    get_res = _http_probe(
        seg_url,
        origin=origin,
        method="GET",
        timeout=SEGMENT_TIMEOUT,
        max_bytes=SEGMENT_PEEK_BYTES,
        extra_headers={"Range": "bytes=0-1023"},
    )
    if get_res["ok"] and not _is_html_payload(get_res["content_type"], get_res["body"]):
        return True, bool(get_res["https_ok"] and get_res["cors_ok"])
    return False, False


def check_stream_sync(url: str, origin: str) -> tuple[bool, bool]:
    """
    Verifica un stream individual y devuelve (apk_ok, web_ok).
    Flujo HLS: manifest (#EXTM3U) -> variante (si master) -> cabeceras primer segmento.
    """
    if not url or not url.startswith(("http://", "https://")):
        return False, False

    first = _http_probe(
        url,
        origin=origin,
        method="GET",
        timeout=MANIFEST_TIMEOUT,
        max_bytes=MANIFEST_MAX_BYTES,
    )
    if not first["ok"]:
        return False, False

    body = first["body"]
    ctype = first["content_type"]
    if _is_html_payload(ctype, body):
        return False, False

    text_head = body[:4096].decode("utf-8", errors="ignore")
    is_hls = "#EXTM3U" in text_head

    if not is_hls:
        # Stream directo (MPEG-TS / MP4 / WebM) sin manifest HLS
        parsed_path = urllib.parse.urlparse(first["final_url"]).path.lower()
        looks_media = (
            ctype.startswith(("video/", "audio/"))
            or "mpegurl" in ctype
            or "octet-stream" in ctype
            or parsed_path.endswith(_DIRECT_VIDEO_EXTS)
        )
        if looks_media and len(body) > 0:
            web_direct = (
                first["https_ok"]
                and first["cors_ok"]
                and (ctype.startswith(("video/mp4", "video/webm")) or parsed_path.endswith((".mp4", ".webm")))
            )
            return True, bool(web_direct)
        return False, False

    # Es HLS (#EXTM3U)
    full_text = body.decode("utf-8", errors="replace")
    web_ok_chain = bool(first["https_ok"] and first["cors_ok"])
    is_master, entries = _extract_hls_entries(full_text, first["final_url"])

    if not entries:
        return False, False

    # Paso 2: si es master playlist, probamos hasta 2 variantes
    if is_master:
        variant_ok = False
        media_entries: list[str] = []
        variant_web_ok = False

        for var_url in entries[:2]:
            var_res = _http_probe(
                var_url,
                origin=origin,
                method="GET",
                timeout=MANIFEST_TIMEOUT,
                max_bytes=MANIFEST_MAX_BYTES,
            )
            if not var_res["ok"] or _is_html_payload(var_res["content_type"], var_res["body"]):
                continue
            var_text = var_res["body"].decode("utf-8", errors="replace")
            if "#EXTM3U" not in var_text[:2048]:
                continue
            _, seg_list = _extract_hls_entries(var_text, var_res["final_url"])
            if not seg_list:
                continue
            variant_ok = True
            media_entries = seg_list
            variant_web_ok = bool(var_res["https_ok"] and var_res["cors_ok"])
            break

        if not variant_ok or not media_entries:
            return False, False
        web_ok_chain = web_ok_chain and variant_web_ok
        seg_candidates = media_entries[:2]
    else:
        seg_candidates = entries[:2]

    # Paso 3: validar cabeceras del primer segmento (con 1 respaldo por si el 1ro acaba de rotar)
    for seg_url in seg_candidates:
        seg_apk_ok, seg_web_ok = _probe_segment(seg_url, origin=origin)
        if seg_apk_ok:
            final_web_ok = bool(web_ok_chain and seg_web_ok)
            return True, final_web_ok

    return False, False


# =========================================================
# CONSTRUCCIÓN Y AGRUPACIÓN DEL PAYLOAD FINAL PARA IPTVCache
# =========================================================
def _extract_cached_maps(cache_channels: list[dict]) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """
    Construye:
    - ok_by_url: mapa {url: {web_ok, apk_ok}} de señales ya confirmadas como funcionales.
    - by_source: mapa {source_name: [candidate_dict, ...]} para rescatar packs si fallan temporalmente.
    """
    ok_by_url: dict[str, dict] = {}
    by_source: dict[str, list[dict]] = {}

    for ch in cache_channels or []:
        if not isinstance(ch, dict):
            continue
        ch_name = str(ch.get("name", "Canal")).strip()[:150]
        ch_cat = str(ch.get("category", "General")).strip()[:100] or "General"
        ch_logo = str(ch.get("logo_url", "") or "").strip()[:500]
        for s in (ch.get("streams") or []):
            if not isinstance(s, dict):
                continue
            url = str(s.get("url", "")).strip()[:1000]
            if not url.startswith(("http://", "https://")):
                continue
            web_ok = bool(s.get("web_ok", False))
            apk_ok = bool(s.get("apk_ok", False)) or web_ok
            if not (web_ok or apk_ok):
                continue
            prev = ok_by_url.get(url)
            if prev:
                ok_by_url[url] = {
                    "web_ok": prev["web_ok"] or web_ok,
                    "apk_ok": prev["apk_ok"] or apk_ok,
                }
            else:
                ok_by_url[url] = {"web_ok": web_ok, "apk_ok": apk_ok}

            src = str(s.get("source", "Pack")).strip()[:150] or "Pack"
            by_source.setdefault(src, []).append({
                "name": ch_name,
                "category": ch_cat,
                "logo_url": ch_logo,
                "url": url,
                "source": src,
                "tag": str(s.get("tag", "")).strip()[:80],
            })

    return ok_by_url, by_source


def _merge_candidates(raw_candidates: list[dict]) -> list[dict]:
    """Deduplica por URL exacta, priorizando canales Individual y metadatos completos."""
    by_url: dict[str, dict] = {}
    for item in raw_candidates:
        url = str(item.get("url", "")).strip()[:1000]
        if not url.startswith(("http://", "https://")):
            continue
        existing = by_url.get(url)
        if not existing:
            by_url[url] = dict(item, url=url)
            continue

        # Si el nuevo es Individual y el anterior venía de un pack, preferimos los metadatos individuales
        if item.get("source") == "Individual" and existing.get("source") != "Individual":
            existing["source"] = "Individual"
            if item.get("name"):
                existing["name"] = item["name"]
            if item.get("category") and item["category"] != "General":
                existing["category"] = item["category"]
            if item.get("logo_url"):
                existing["logo_url"] = item["logo_url"]
        else:
            if not existing.get("logo_url") and item.get("logo_url"):
                existing["logo_url"] = item["logo_url"]
            if existing.get("category") in ("", "General") and item.get("category") not in ("", "General"):
                existing["category"] = item["category"]
        if not existing.get("tag") and item.get("tag"):
            existing["tag"] = item["tag"]

    return list(by_url.values())


def _group_and_rank_channels(candidates: list[dict], status_by_url: dict[str, tuple[bool, bool]]) -> list[dict]:
    groups: dict[str, dict] = {}

    for item in candidates:
        url = item["url"]
        apk_ok, web_ok = status_by_url.get(url, (False, False))
        if not (apk_ok or web_ok):
            continue

        display_name = clean_display_name(item.get("name", ""))
        uid = normalize_channel_uid(display_name)
        cat = clean_category(item.get("category", ""), "General")
        logo = str(item.get("logo_url", "") or "").strip()[:500]
        source = str(item.get("source", "Pack")).strip()[:150] or "Pack"
        tag = str(item.get("tag", "") or extract_quality_tag(item.get("name", ""), url)).strip()[:80]

        grp = groups.get(uid)
        if not grp:
            grp = {
                "uid": uid,
                "name": display_name,
                "category": cat,
                "logo_url": logo,
                "streams": [],
            }
            groups[uid] = grp
        else:
            # Preferimos nombre de canal Individual o sin etiquetas feas; completamos logo y categoría
            if source == "Individual":
                grp["name"] = display_name
                if cat != "General":
                    grp["category"] = cat
            if not grp["logo_url"] and logo:
                grp["logo_url"] = logo
            if grp["category"] == "General" and cat != "General":
                grp["category"] = cat

        grp["streams"].append({
            "url": url,
            "source": source,
            "tag": tag,
            "web_ok": bool(web_ok),
            "apk_ok": bool(apk_ok or web_ok),
        })

    result: list[dict] = []
    for grp in groups.values():
        grp["streams"].sort(
            key=lambda s: (
                1 if s["web_ok"] else 0,
                1 if s["url"].lower().startswith("https://") else 0,
                1 if s["source"] == "Individual" else 0,
                quality_score(s["tag"]),
            ),
            reverse=True,
        )
        grp["streams"] = grp["streams"][:MAX_STREAMS_PER_CHANNEL]
        if grp["streams"]:
            result.append(grp)

    result.sort(key=lambda ch: (ch["category"].lower(), ch["name"].lower()))
    return result


# =========================================================
# ORQUESTADOR PRINCIPAL (/checkiptv y /checkiptv full)
# =========================================================
async def run_iptv_check(
    full: bool = False,
    updated_by: str = "Telegram Bot",
    progress_cb=None,
) -> dict:
    """
    Ejecuta la verificación centralizada de IPTV y guarda el resultado en IPTVCache.
    - full=False (incremental): conserva streams ya confirmados en caché y solo escanea nuevos/caídos.
    - full=True (completo): reescanea todas las URLs desde cero.
    """
    if state.iptv_check_lock.locked():
        return {"ok": False, "busy": True, "error": "Ya hay una verificación IPTV en curso."}

    async with state.iptv_check_lock:
        t0 = time.monotonic()
        mode_label = "full" if full else "incremental"
        state.iptv_check_state.update({
            "running": True,
            "mode": mode_label,
            "started_at": t0,
            "cancel_requested": False,
        })

        async def _notify(msg: str):
            if progress_cb:
                try:
                    await progress_cb(msg)
                except Exception:
                    pass

        try:
            await _notify(f"📡 Consultando fuentes y caché actual en Django (`modo: {mode_label}`)...")
            code, data = await utils.post_iptv_async({"action": "get_cache"}, timeout=65)
            if code != 200 or not data.get("ok"):
                err = data.get("error") or f"HTTP {code}"
                return {"ok": False, "error": f"Error obteniendo fuentes IPTV: {err}"}

            packs = data.get("packs") or []
            indiv_channels = data.get("channels") or []
            cache_block = data.get("cache") or {}
            cached_channels = cache_block.get("channels") or []

            if not packs and not indiv_channels:
                return {"ok": False, "error": "No hay packs ni canales individuales activos en Django."}

            ok_by_url, cached_by_source = _extract_cached_maps(cached_channels)

            # 1) Descargar packs activos en paralelo
            raw_candidates: list[dict] = []
            pack_errors: list[str] = []
            packs_ok_count = 0

            for ch in indiv_channels:
                url = str(ch.get("stream_url", "")).strip()
                if not url.startswith(("http://", "https://")):
                    continue
                name = str(ch.get("name", "Canal")).strip()[:150]
                raw_candidates.append({
                    "name": name,
                    "category": clean_category(ch.get("category", "General"), "General"),
                    "logo_url": str(ch.get("logo_url", "") or "").strip()[:500],
                    "url": url,
                    "source": "Individual",
                    "tag": extract_quality_tag(name, url),
                })

            if packs:
                await _notify(f"📥 Descargando {len(packs)} pack(s) M3U activos...")
                pack_tasks = [asyncio.to_thread(fetch_pack_sync, p) for p in packs]
                pack_results = await asyncio.gather(*pack_tasks)
                for p, (p_ok, p_items, p_err) in zip(packs, pack_results):
                    pname = str(p.get("name", "Pack")).strip()
                    if p_ok:
                        packs_ok_count += 1
                        raw_candidates.extend(p_items)
                    else:
                        pack_errors.append(f"{pname}: {p_err}")
                        # En modo incremental, preservamos los streams ya verificados de ese pack caído
                        if not full and pname in cached_by_source:
                            raw_candidates.extend(cached_by_source[pname])

            candidates = _merge_candidates(raw_candidates)
            total_candidates = len(candidates)

            if total_candidates == 0:
                return {
                    "ok": False,
                    "error": "No se encontraron streams en las fuentes activas.",
                    "pack_errors": pack_errors,
                }

            # 2) Separar URLs ya verificadas (reutilizadas) vs URLs a escanear
            status_by_url: dict[str, tuple[bool, bool]] = {}
            urls_to_check: list[str] = []
            reused_count = 0

            for item in candidates:
                url = item["url"]
                if not full and url in ok_by_url:
                    prev = ok_by_url[url]
                    status_by_url[url] = (bool(prev["apk_ok"]), bool(prev["web_ok"]))
                    reused_count += 1
                else:
                    urls_to_check.append(url)

            # 3) Escanear únicamente urls_to_check con cola acotada de workers
            checked_count = 0
            new_apk_ok = 0
            new_web_ok = 0
            failed_count = 0
            cancelled = False
            origin = _get_web_origin()
            total_to_check = len(urls_to_check)

            if total_to_check > 0:
                await _notify(
                    f"🔍 **Verificando IPTV (`{mode_label}`)**\n"
                    f"• Streams totales en fuentes: **{total_candidates}**\n"
                    f"• Reutilizados de caché (sin reescanear): **{reused_count}**\n"
                    f"• Pendientes por escanear: **{total_to_check}**"
                )

                queue: asyncio.Queue[str | None] = asyncio.Queue()
                for u in urls_to_check:
                    queue.put_nowait(u)

                worker_count = min(IPTV_CONCURRENCY, total_to_check)
                for _ in range(worker_count):
                    queue.put_nowait(None)

                loop = asyncio.get_running_loop()
                last_report_ts = time.monotonic()

                with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="iptv-chk") as pool:
                    async def _worker():
                        nonlocal checked_count, new_apk_ok, new_web_ok, failed_count, cancelled, last_report_ts
                        while True:
                            u = await queue.get()
                            try:
                                if u is None:
                                    return
                                if state.iptv_check_state.get("cancel_requested"):
                                    cancelled = True
                                    continue

                                apk_ok, web_ok = await loop.run_in_executor(pool, check_stream_sync, u, origin)
                                status_by_url[u] = (apk_ok, web_ok)
                                checked_count += 1
                                if apk_ok or web_ok:
                                    new_apk_ok += 1
                                    if web_ok:
                                        new_web_ok += 1
                                else:
                                    failed_count += 1

                                now = time.monotonic()
                                if (now - last_report_ts) >= PROGRESS_INTERVAL_S or checked_count == total_to_check:
                                    last_report_ts = now
                                    pct = int((checked_count / total_to_check) * 100)
                                    await _notify(
                                        f"🔍 **Verificando IPTV (`{mode_label}`)** — {pct}%\n"
                                        f"• Escaneados: **{checked_count}/{total_to_check}**\n"
                                        f"• Reutilizados de caché: **{reused_count}**\n"
                                        f"• Nuevos activos: **{new_apk_ok}** (Web OK: **{new_web_ok}**)\n"
                                        f"• Caídos/descartados: **{failed_count}**"
                                    )
                            finally:
                                queue.task_done()

                    workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
                    await asyncio.gather(*workers)

            if cancelled:
                elapsed = round(time.monotonic() - t0, 1)
                return {
                    "ok": False,
                    "cancelled": True,
                    "elapsed_s": elapsed,
                    "checked": checked_count,
                    "total_to_check": total_to_check,
                    "error": f"Verificación cancelada tras {checked_count}/{total_to_check} streams ({elapsed}s). No se sobrescribió la caché.",
                }

            # 4) Agrupar, ordenar y guardar en Django (save_cache)
            await _notify("💾 Guardando lista verificada en `IPTVCache` (Neon)...")
            final_channels = _group_and_rank_channels(candidates, status_by_url)
            elapsed = round(time.monotonic() - t0, 1)

            total_streams_ok = sum(len(ch["streams"]) for ch in final_channels)
            stats_payload = {
                "mode": mode_label,
                "elapsed_s": elapsed,
                "packs_total": len(packs),
                "packs_ok": packs_ok_count,
                "candidates_total": total_candidates,
                "reused_cached": reused_count,
                "scanned": checked_count,
                "failed": failed_count,
                "streams_ok": total_streams_ok,
            }

            save_code, save_resp = await utils.post_iptv_async(
                {
                    "action": "save_cache",
                    "channels": final_channels,
                    "stats": stats_payload,
                    "updated_by": updated_by,
                },
                timeout=120,
            )
            if save_code != 200 or not save_resp.get("ok"):
                err = save_resp.get("error") or f"HTTP {save_code}"
                return {"ok": False, "error": f"Verificación completada pero falló save_cache: {err}"}

            saved_stats = save_resp.get("stats") or stats_payload
            version = save_resp.get("version") or ""
            summary = (
                f"modo={mode_label} | canales={saved_stats.get('total_channels', len(final_channels))} "
                f"| web={saved_stats.get('web_ok', 0)} | apk={saved_stats.get('apk_ok', 0)} "
                f"| escaneados={checked_count} | reutilizados={reused_count} | {elapsed}s"
            )
            state.iptv_check_state["last_summary"] = summary

            return {
                "ok": True,
                "mode": mode_label,
                "version": version,
                "elapsed_s": elapsed,
                "packs_total": len(packs),
                "packs_ok": packs_ok_count,
                "pack_errors": pack_errors,
                "candidates_total": total_candidates,
                "reused_cached": reused_count,
                "scanned": checked_count,
                "failed": failed_count,
                "streams_ok": total_streams_ok,
                "total_channels": saved_stats.get("total_channels", len(final_channels)),
                "web_ok": saved_stats.get("web_ok", 0),
                "apk_ok": saved_stats.get("apk_ok", 0),
            }
        finally:
            state.iptv_check_state["running"] = False
            state.iptv_check_state["finished_at"] = time.monotonic()
            state.iptv_check_state["cancel_requested"] = False
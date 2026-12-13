import os
import re

# =========================================================
# VARIABLES DE ENTORNO
# =========================================================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
STREAM_SECRET = os.environ["STREAM_SECRET"]
STREAM_SIGNING_SECRET = os.environ.get("STREAM_SIGNING_SECRET", "").strip() or STREAM_SECRET
REQUIRE_SIGNED_STREAM = os.environ.get("REQUIRE_SIGNED_STREAM", "").strip().lower() in ("1", "true", "yes")

ALLOWED_CHAT_ID = os.environ.get("ALLOWED_CHAT_ID", "").strip()
ALLOWED_CHAT_IDS = {c.strip() for c in ALLOWED_CHAT_ID.split(",") if c.strip()}
CORS_ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]

UBOX_API_URL = os.environ.get("UBOX_API_URL", "").strip().rstrip("/")
BACKUP_CHAT_ID = os.environ.get("BACKUP_CHAT_ID", "").strip()
if ALLOWED_CHAT_IDS and BACKUP_CHAT_ID:
    ALLOWED_CHAT_IDS.add(BACKUP_CHAT_ID)
BACKUP_BOT_TOKEN = os.environ.get("BACKUP_BOT_TOKEN", "").strip()

# Bot 24/7 de IMDb y búsqueda (opcional)
CONTROL_BOT_TOKEN = os.environ.get("CONTROL_BOT_TOKEN", "").strip()
USER_SESSION_STRING = os.environ.get("USER_SESSION_STRING", "").strip()
CONTROL_ALLOWED_CHAT_ID = os.environ.get("CONTROL_ALLOWED_CHAT_ID", "").strip()
_first_allowed_chat = ALLOWED_CHAT_ID.split(",")[0].strip() if ALLOWED_CHAT_ID else ""
DEST_CHAT_ID = int(os.environ.get("DEST_CHAT_ID") or _first_allowed_chat or 0)

# Metadatos enriquecidos (opcional: si falta, cae automáticamente en TVMaze + IMDb + Wikidata)
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()

DEFAULT_SEARCH_CHANNELS = [
    -1001618981774,  # Películas ⚔️
    -1003428488283,  # Mr Fox Peliseries 🥷🏾
    -1004322595056,  # Mr Fox RESPALDO!!! 🔥
    -1004407972722,  # ⚔️ Indestructibles: Series ⚔️
    -1001813539876,  # 💯🎬🇲🇽𝑴𝒊𝒔 𝑷𝒆𝒍𝒊𝒄𝒖𝒍𝒂𝒔
]
DEFAULT_IGNORED_CHANNELS = {
    -1003596386833,  # Los Indestructibles: Peticiones
}
CHANNELS_CFG_PATH = os.environ.get("CHANNELS_CFG_PATH", "/tmp/ubox_channels_cfg.json")

_raw_extra = os.environ.get("EXTRA_BOT_TOKENS", "")
EXTRA_BOT_TOKENS: list[str] = []
_seen_tokens = {BOT_TOKEN}
for _tok in re.split(r"[,\n]+", _raw_extra):
    _tok = _tok.strip()
    if _tok and _tok not in _seen_tokens:
        EXTRA_BOT_TOKENS.append(_tok)
        _seen_tokens.add(_tok)

# =========================================================
# LÍMITES, CACHÉS Y PARÁMETROS DEL MOTOR
# =========================================================
CHUNK_SIZE = 512 * 1024  # 512 KiB
CACHE_TTL = 900  # 15 min caché de mensajes para streaming
BATCH_DEBOUNCE_SECONDS = 2.5
CONTROL_BURST_DEBOUNCE = 3.5
SEARCH_CHANNEL_TIMEOUT = 10.0
MAX_UPLOAD_BYTES = 1990 * 1024 * 1024

WORKER_ONLINE_WINDOW = 25.0
JOB_STALE_SECONDS = 1200.0  # 20 min sin progreso -> se reencola

METADATA_CACHE_TTL = 3 * 3600  # 3 horas
METADATA_CACHE_MAX = 120

MAX_MOVIE_RESULTS = 5
MAX_SERIES_PACKS = 5  # Máximo de 5 lotes de series seleccionables
PACK_SPLIT_MSG_GAP = 600  # Divide sub-pack solo si hay repetidos separados por > 600 msgs
MAX_TG_LIST_CHARS = 3400  # Longitud máxima por mensaje al listar episodios

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv")
DIRECT_COMPAT_EXTS = (".mp4", ".webm", ".m4v")

# =========================================================
# EXPRESIONES REGULARES
# =========================================================
IMDB_RE = re.compile(r"(tt\d{6,10})", re.IGNORECASE)
EPISODE_RE = re.compile(
    r"(?:[ST](\d{1,2})\s*[-_.\s]*E(\d{1,3})|(\d{1,2})x(\d{1,3})|(?:cap(?:itulo|ítulo)?|ep(?:isodio)?)\s*\.?\s*(\d{1,3}))",
    re.IGNORECASE,
)
SEASON_EP_RE = re.compile(
    r"(?:\b[ST](\d{1,2})\s*[-_.\s]*E(\d{1,3})\b|\b(\d{1,2})x(\d{1,3})\b)",
    re.IGNORECASE,
)
EP_ONLY_RE = re.compile(
    r"(?:^|[\s._\-\[\(])(?:cap(?:itulo|ítulo)?|ep(?:isodio)?|part(?:e)?)\s*\.?\s*(\d{1,3})(?:$|[\s._\-\]\):])",
    re.IGNORECASE,
)
SEASON_ONLY_RE = re.compile(
    r"(?:^|[\s._\-\[\(])(?:temp(?:orada)?|season|temp\.?|t)\s*\.?\s*(\d{1,2})(?:$|[\s._\-\]\):])",
    re.IGNORECASE,
)
LEADING_NUM_RE = re.compile(r"^\s*0*(\d{1,3})(?:\s*[-._\)]\s*|\s+)")
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

DUAL_LANG_RE = re.compile(r"\b(dual|multi|lat[\s._-]*ing|esp[\s._-]*ing|spa[\s._-]*eng)\b", re.IGNORECASE)
SPA_LANG_RE = re.compile(r"\b(latino|lat|espa[nñ]ol|espanol|castellano|esp|spa|audio[\s._-]*lat)\b", re.IGNORECASE)
ENG_LANG_RE = re.compile(r"\b(ingles|ingl[eé]s|english|eng|subtitulad[oa]|sub[\s._-]*esp|vose|sub)\b", re.IGNORECASE)
TIER_RE = re.compile(r"\b(free|medium|premium)\b", re.IGNORECASE)
AUTOPUB_RE = re.compile(
    r"^/autopub\s+(#[a-z0-9]+)\s+(tt\d{6,10})\s+(free|medium|premium)\s+(.+)$",
    re.IGNORECASE,
)
W_INTERNAL_RE = re.compile(r"#w_(?:auto|stage|done)_[a-z0-9]+", re.IGNORECASE)

# =========================================================
# VOCABULARIO ANTI-FRANQUICIAS Y STOPWORDS TÉCNICAS
# =========================================================
FRANCHISE_TRIGGER_TOKENS = {
    "omniverse", "supremacia", "fuerza", "alienigena", "ultimate", "alien", "force",
    "shippuden", "boruto", "gt", "super", "kai", "daima", "heroes",
    "reboot", "remake", "ova", "ovas", "pelicula", "peliculas", "movie", "movies",
    "especial", "especiales", "special", "specials", "origins", "origen", "origenes",
    "chronicles", "cronicas", "evolution", "evolucion", "revolution", "revolucion",
    "legends", "leyendas", "generations", "generaciones", "next", "reloaded",
    "resurrection", "resurreccion", "returns", "regresa", "reborn", "beyond",
    "forever", "unleashed", "unlimited", "brotherhood", "crystal", "final",
    "live", "action", "mini", "miniserie", "corto", "cortos", "shorts", "spin",
    "korra", "leyenda", "legend", "ragnarok", "venganza", "vengeance", "classic", "clasico",
}

TECH_STOP_TOKENS = {
    "1080p", "720p", "480p", "360p", "2160p", "4k", "uhd", "fhd", "hd", "sd",
    "web", "dl", "webdl", "webrip", "bluray", "bdrip", "brrip", "hdrip", "hdtv", "dvdrip",
    "x264", "x265", "h264", "h265", "hevc", "avc", "xvid", "divx", "10bit", "8bit",
    "aac", "ac3", "eac3", "dts", "ddp", "mp3", "opus", "flac", "51", "20",
    "mp4", "mkv", "avi", "mov", "webm", "m4v", "ts", "flv",
    "lat", "latino", "esp", "espanol", "castellano", "spa", "eng", "english", "ingles",
    "dual", "multi", "audio", "sub", "subs", "subtitulado", "subtitulada", "vose",
    "completo", "completa", "complete", "pack", "lote", "serie", "series",
    "temporada", "season", "temp", "cap", "capitulo", "capitulos", "ep", "episodio", "episodios",
    "remux", "repack", "proper", "extended", "uncut", "unrated", "remaster", "remastered",
    "nf", "amzn", "dsnp", "hmax", "atvp", "hulu", "crunchyroll", "netflix", "disney", "max",
    "de", "del", "la", "las", "el", "los", "un", "una", "en", "y", "a", "o", "por", "para",
    "the", "of", "and", "in", "to", "for", "with", "on", "at", "by", "from",
}
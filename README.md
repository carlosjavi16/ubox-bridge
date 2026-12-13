# U-Box Stream Bridge + Centro de Control 24/7 (Uneflix)

Servicio modular en Python (FastAPI + Telethon) diseñado para contenedores de **512 MB de RAM** (Northflank) usando solo la librería estándar (`urllib.request`) para consultas externas.

Conecta Telegram con Uneflix (Django) para:
1. Streaming HTTP directo por rangos (`206 Partial Content`) con pool multi-bot.
2. Bot del canal destino para cargas manuales y `/autopub`.
3. Centro de Control 24/7 con búsqueda anti-franquicias en canales de Telegram, metadatos oficiales (TMDB/TVMaze), publicación instantánea de MP4/WEBM/M4V y cola de conversión remota para Colab (MKV/AVI/MOV).
4. Respaldo y borrado sincronizado en canal secundario (`BACKUP_CHAT_ID`).

---

## 1. Arquitectura Modular

Las dependencias fluyen siempre en un solo sentido (sin importaciones circulares):

```text
app.py  (ensamblador FastAPI + lifespan Telethon)
 ├── config.py           (env vars, constantes, regex, vocabularios anti-franquicias)
 ├── state.py            (clientes Telethon, locks, colas, cachés en memoria, canales)
 ├── utils.py            (parsers de episodios, formato, API Django, paginador ~3400 chars)
 ├── metadata_engine.py  (TMDB -> TVMaze -> IMDb Suggestion + Wikidata, caché TTL 3h)
 ├── search_engine.py    (motor anti-franquicias, puntajes 0-100, packs, híbrido, filtros)
 ├── publishing.py       (ingesta U-Box, respaldo automático y borrado selectivo en backup)
 ├── channel_bot.py      (handlers del canal destino + flujo manual + /autopub)
 ├── control_bot.py      (handlers del Bot 24/7 + selector packs + Colab + /eliminar)
 └── streaming.py        (router FastAPI: /health, /stream/{chat}/{msg}, /worker/*)
# CLAUDE.md

## Flujo de ramas (obligatorio)

Doc completo: `/home/ubuntu/stacks/FLUJO_RAMAS.md`.

- `dev` es la rama de integración. Cada cambio va en su propia rama desde `dev`
  (`feat/…`, `fix/…`, `docs/…`, `chore/…`, `refactor/…`), commit convencional,
  push de ESA rama y PR contra `dev` (squash merge).
- Prohibido pushear directo a `dev` o a `main`: GitHub lo rechaza (rama protegida)
  y el hook local `pre-push` lo bloquea. No trabajes en `main`.
- `main` es producción: solo entra por PR `dev` → `main` (release, merge commit);
  ese merge dispara el auto-deploy. Hotfix: rama desde `main`, PR a `main`, y
  back-merge a `dev`.
- Antes de mergear un PR: revisión registrada en el PR con veredicto y tests en
  verde. Herramientas: `scripts/nueva-rama.sh`, `scripts/cerrar-pr.sh` en
  `/home/ubuntu/stacks/scripts/`.

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Environment

- **Local (desarrollo)**: `.env` en la raíz del proyecto, cargado con `python-dotenv`; venv `.venv` (Python 3.14.4).
- **Production**: Docker Compose en `/home/ubuntu/stacks/multibot2/` (fuente de verdad: `compose.yaml`). Contenedores `multibot2-bot` y `multibot2-local-api`, red interna `multibot2_net`, sin puertos publicados; secretos montados en `/run/secrets`. `freevc-ondemand.service` sigue activo en el host. Detalle en `docs/CONTENEDORES.md`.
- **Python**: 3.14.4 (venv del host y contenedor), entry point: `run.py` → `bot.main:main()`
- **Config**: `bot/config.py` — `BotConfig` frozen dataclass; all env vars validated at startup. Singleton `config` at module level.

## Key Env Vars

| Variable | Purpose |
|----------|---------|
| `BOT_TOKEN` | Telegram bot token (required) |
| `TELEGRAM_LOCAL_MODE` | Self-hosted Bot API for >50MB files (default: false) |
| `TELEGRAM_API_BASE_URL` | Local Bot API URL (required if local mode) |
| `COOKIES_FILE` | Path to cookies.txt for yt-dlp/gallery-dl auth (desarrollo local) |
| `COOKIES_CONTENT_BASE64` | Base64-encoded cookies; en producción se exporta desde el secreto `cookies_content_base64` (decoded at startup) |
| `LOG_LEVEL` | Python logging level (default: INFO) |

## Running Tests

```bash
pytest tests/                          # All tests
pytest tests/unit/                     # Unit tests only
pytest tests/unit/test_audio_effects_pitch.py -v  # Single file
```

- Tests en la imagen del stack: `docker build -f /home/ubuntu/stacks/multibot2/Dockerfile --target test -t multibot2-bot:test /home/ubuntu/repos/multibot2` y `docker run --rm --network none -e BOT_TOKEN=123456:dummy multibot2-bot:test` (resultado documentado: 358 passed, 6 fallos preexistentes del repo; ver `docs/CONTENEDORES.md`).
- Framework: `pytest` + `pytest-asyncio` (no `conftest.py`, no `pytest.ini`, no `pyproject.toml`)
- Tests use `unittest.mock` (`MagicMock`, `AsyncMock`, `patch`) and `SimpleNamespace` for light mocks
- Use `pytest.mark.asyncio` for async test functions
- Dependencies are in `requirements.txt` (no `pyproject.toml`)

## Architecture

### Handler Layer

All Telegram handlers live in `bot/handlers.py` (~12,000 lines). Each handler is an `async` function accepting `(update: Update, context: ContextTypes.DEFAULT_TYPE)`. Handlers generate an 8-char `correlation_id` (UUID hex prefix) at the top for request tracing — logged as `[{correlation_id}]`.

Per-user state is stored in `context.user_data` dict. Callback flows use `InlineKeyboardMarkup` with string `callback_data` patterns.

### Handler Registration (`bot/main.py`)

`main.py` builds the `Application`, registers handlers, and starts polling. Rules for ordering:

- Commands first, then callback queries (most specific → least specific), then message handlers
- Cancel/back navigation callbacks go before action callbacks
- Each `CallbackQueryHandler` uses a `pattern="^regex$"` to match callback data

To add a handler: import the function from `bot.handlers`, add the handler registration in `main.py` at the right specificity position.

### Download System (`bot/downloaders/`)

Self-contained package. Flow:

```
URL → URLDetector → PlatformRouter → platform-specific BaseDownloader
    → DownloadLifecycle (isolated temp dir, state machine)
    → DownloadManager (asyncio semaphore concurrency) → DownloadResult
```

- **`DownloadFacade`**: unified API (`start`/`stop`/`download`), used by handlers
- **`download_url()`**: convenience one-off call
- **Platform routers**: `platforms/youtube.py`, `instagram.py`, `tiktok.py`, `twitter.py`, `facebook.py`
- **Fallback chain**: platform handlers → generic video → yt-dlp → HTML extractor
- **`RetryHandler`**: exponential backoff with jitter
- **`ProgressTracker`**: throttled progress callbacks

### Processing Modules

Each processor follows the same pattern:

```
class XxxProcessor:
    def __init__(self, input_path, output_path)
    def _validate_input(self): ...   # check file exists, ffmpeg available
    def process(self, **params): ... # returns self for chaining
```

- `bot/audio_effects.py` — `AudioEffects`: denoise, compress, normalize, stereo_3d, pitch_shift (method chaining with intermediate temp files)
- `bot/audio_enhancer.py` — `AudioEnhancer`: bass boost, treble boost, 3-band EQ
- `bot/image_processor.py` — `ImageProcessor`: Pillow-based operations (enhance, noise, etc.)
- `bot/candid_engine.py` — `apply_effect()`: photographic chain for the «Fotográfico» action (ImageMagick 7 + optional G'MIC film grain). Ported from `ai-candid/candid.py`; requires system `magick`, optional `gmic`. Per-user preset and delivery mode (PNG document vs Telegram photo) persist in `bot/user_settings.py`.
- `bot/video_processor.py`, `bot/video_merger.py`, `bot/format_processor.py`, `bot/audio_processor.py`
- `bot/screenshot_processor.py`, `bot/validators.py`

### Error Handling (`bot/error_handler.py`)

Custom exception hierarchy: `VideoProcessingError` → `DownloadError`, `FFmpegError`, `ProcessingTimeoutError`, etc. A global `error_handler` callback is registered on the Application. All user-facing messages are in Spanish.

### Temp File Management (`bot/temp_manager.py`)

`TempManager` provides scoped temp directories. `active_temp_managers` global set is cleaned up on `SIGINT`/`SIGTERM` (registered in `main.py`).

### Telegram Client Modes (`bot/telegram_client.py`)

Cloud mode (standard Bot API, 50MB limit) vs Local mode (self-hosted `telegram-bot-api`, 2000MB limit). Local mode requires `TELEGRAM_LOCAL_MODE=true` and `TELEGRAM_API_BASE_URL`.

## Cookies for Authenticated Downloads

Local dev: `COOKIES_FILE=cookies.txt` at project root.

Producción (contenedores): las cookies viven en `/home/ubuntu/stacks/multibot2/secrets/cookies_content_base64` (archivo 600) y se montan en `/run/secrets`; `entrypoint.sh` las exporta como `COOKIES_CONTENT_BASE64`. **No pidas, leas, imprimas ni copies su contenido.** `BotConfig._setup_cookies_from_base64()` decodes to `/tmp/cookies.txt` at startup. Priority: base64 > file path > no cookies.

## Docker (producción actual) / Railway (legado)

### Stack actual en Docker Compose

- Fuente de verdad: `/home/ubuntu/stacks/multibot2/compose.yaml`.
- Servicios: `local-api` (`multibot2-local-api`, imagen `aiogram/telegram-bot-api` fijada por digest, Bot API 10.5, sin puertos publicados) y `bot` (`multibot2-bot`, imagen `multibot2-bot:${IMAGE_TAG:-local}` construida desde este repo con el `Dockerfile` del stack).
- `entrypoint.sh` (bot) exporta `BOT_TOKEN`, `REPLICATE_API_TOKEN` y `COOKIES_CONTENT_BASE64` desde `/run/secrets`; `entrypoint-local-api.sh` exporta `TELEGRAM_API_ID` y `TELEGRAM_API_HASH` y ejecuta `telegram-bot-api` como uid 1000.
- Red interna `multibot2_net`; datos en `/home/ubuntu/data/multibot2:/data` rw y `/home/ubuntu/freevc-colab:/home/ubuntu/freevc-colab` rw.
- Healthcheck del bot: solo liveness (`pgrep -f /opt/venv/bin/python run.py`); no verifica la conexión con Telegram.
- `freevc-ondemand.service` sigue activo en el host (glue de Colab); no se containerizó.
- Operación, despliegue, autodeploy (merge del PR de release `dev` → `main`), rollback y reglas de seguridad: `docs/CONTENEDORES.md` y `/home/ubuntu/stacks/AGENTS.md`. Los cambios entran por PR a `dev` y llegan a `main` con el PR de release `dev` → `main` (ver «Flujo de ramas»); ese merge dispara autodeploy a producción, así que deja el repo limpio antes de empujar.

### Legado Railway (no activo en producción)

El repo conserva `railway.toml`, `Dockerfile`, `docker/railway-entrypoint.sh` y `docker-compose.yml` como legado histórico. La producción actual es el stack local de Docker Compose; no asumas que Railway esté activo ni borres esos archivos o recursos sin aprobación.

## Planning Docs

`.planning/` contains `PROJECT.md`, `REQUIREMENTS.md`, `ROADMAP.md`, `STATE.md`, and per-phase artifacts in `.planning/phases/`. Consult these for feature context and implementation history.

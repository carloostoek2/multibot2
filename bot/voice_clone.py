"""True voice-to-voice cloning with self-hosted FreeVC 24k or Replicate.

Pipeline:
1. Convert the Telegram source and the saved reference to WAV.
2. Run FreeVC 24 kHz conversion on the self-hosted HTTP backend (default) or
   Replicate as fallback.
3. Normalize to MP3.
4. Post-process (body EQ + brown room tone + loudness) to OGG Opus for a
   Telegram reply_voice (voice-note bubble).

Reference audio is stored on disk under data/voice_refs/{user_id}/
(or $VOICE_REFS_DIR/{user_id}/ when that env is set — use a Railway Volume).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.request import urlretrieve

logger = logging.getLogger(__name__)

# Replicate model (fallback) — must pin a version hash.
# Unpinned "owner/name" hits POST /v1/models/.../predictions and returns 404
# with replicate>=1.x for these community models.
FREEVC_MODEL = (
    "jagilley/free-vc:e4f2ff8a1d3779a2411e119dfad7d451d5f3314a8cd7003a88f88ce4c3b18d95"
)
# Exact OpenAPI enum value (not "FreeVC (24k)").
FREEVC_MODEL_TYPE = "FreeVC (24kHz)"

# Default relative path (local / CWD). Override with VOICE_REFS_DIR for persistent volumes.
_DEFAULT_VOICE_REFS_DIR = Path("data") / "voice_refs"
REF_FILENAME = "reference.mp3"
# Lossless copy used for cloning (MP3 stays for back-compat / has_reference).
REF_LOSSLESS_FILENAME = "reference.flac"

# Reference clean-up before cloning: trim only leading/trailing silence so the
# reference keeps its natural pauses and breaths. 10 s is the measured sweet
# spot for FreeVC; longer references add little and slow the conversion.
REF_PREP_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-45dB,"
    "areverse,silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
    "loudnorm=I=-20:TP=-2:LRA=11"
)
DEFAULT_REF_SECONDS = 10.0

# Default timeout for the Replicate FreeVC call (seconds). FreeVC can take ~4 min.
DEFAULT_CLONE_TIMEOUT = 300


# --- Self-hosted FreeVC (HTTP backend, e.g. Colab tunnel) --------------------
DEFAULT_FREEVC_URL_FILE = "/home/ubuntu/freevc-colab/url.txt"
DEFAULT_FREEVC_API_KEY_FILE = "/home/ubuntu/freevc-colab/api_key"
# A warm FreeVC conversion is sub-second; the timeout covers a cold model load.
FREEVC_HTTP_TIMEOUT = 300.0
FREEVC_HEALTH_TIMEOUT = 3.0
# On-demand daemon (freevc-ondemand.service): touch start_request, read state.
DEFAULT_FREEVC_START_REQUEST_FILE = "/home/ubuntu/freevc-colab/start_request"
DEFAULT_FREEVC_STATE_FILE = "/home/ubuntu/freevc-colab/state"
# FreeVC loads in ~12 s; Colab session start is the slow part (~1-2 min).
DEFAULT_FREEVC_START_WAIT = 180.0
DEFAULT_FREEVC_POLL_INTERVAL = 5.0
DEFAULT_FREEVC_DOWN_GRACE = 15.0
FREEVC_STATE_STARTING = "starting"
FREEVC_STATE_UP = "up"
FREEVC_STATE_DOWN = "down"
FREEVC_STATE_STOPPING = "stopping"
FREEVC_STATE_COOLDOWN = "cooldown"
FREEVC_STARTING_MESSAGE = "🔌 Arrancando el motor de voz…"
# How often the on-demand start wait refreshes its Telegram status message.
FREEVC_PROGRESS_INTERVAL = 15.0
# Human-readable hint for each daemon state (unknown states fall back to a
# generic "arrancando" line).
_FREEVC_STATE_HINTS = {
    FREEVC_STATE_STARTING: "arrancando la sesión y cargando el modelo en la GPU",
    FREEVC_STATE_DOWN: "solicitud de arranque enviada, esperando al motor",
    FREEVC_STATE_UP: "motor levantado, verificando que el modelo esté listo",
    FREEVC_STATE_STOPPING: "deteniendo la sesión anterior",
    FREEVC_STATE_COOLDOWN: "el motor está en enfriamiento",
    "": "esperando respuesta del motor",
}


@dataclass(frozen=True)
class FreevcStartProgress:
    """Snapshot of the on-demand FreeVC start wait, for user-facing progress."""

    state: str
    elapsed: float
    max_wait: float


def _progress_bar(elapsed: float, max_wait: float, width: int = 10) -> str:
    if max_wait <= 0:
        return "▱" * width
    filled = min(width, max(0, int(width * elapsed / max_wait)))
    return "▰" * filled + "▱" * (width - filled)


def format_freevc_start_progress(progress: FreevcStartProgress) -> str:
    """Render the on-demand FreeVC start wait as an updating status message."""
    hint = _FREEVC_STATE_HINTS.get(progress.state, "arrancando el motor")
    elapsed_s = int(progress.elapsed)
    max_s = int(progress.max_wait)
    bar = _progress_bar(progress.elapsed, progress.max_wait)
    return (
        f"{FREEVC_STARTING_MESSAGE}\n\n"
        f"{bar} {elapsed_s}s / {max_s}s\n"
        f"• Estado: {hint}\n"
        "Puede tardar 1–2 min. No canceles."
    )


BACKEND_FREEVC = "freevc"
BACKEND_REPLICATE = "replicate"
BACKEND_AUTO = "auto"
_VALID_BACKENDS = (BACKEND_FREEVC, BACKEND_REPLICATE, BACKEND_AUTO)


class VoiceCloneError(Exception):
    """Raised when voice cloning fails in a user-facing way."""


def get_voice_refs_root() -> Path:
    """Return the root directory for per-user voice reference clips.

    Honours VOICE_REFS_DIR when set (e.g. /data/voice_refs on a Railway Volume);
    otherwise uses data/voice_refs relative to the process CWD.
    """
    raw = (os.getenv("VOICE_REFS_DIR") or "").strip()
    return Path(raw) if raw else _DEFAULT_VOICE_REFS_DIR


# Back-compat alias (resolved at import; prefer get_voice_refs_root() for runtime).
VOICE_REFS_ROOT = get_voice_refs_root()


def get_user_ref_dir(user_id: int) -> Path:
    """Return the directory that holds this user's voice reference."""
    return get_voice_refs_root() / str(user_id)


def get_user_ref_path(user_id: int) -> Path:
    """Return the expected path of the saved reference MP3."""
    return get_user_ref_dir(user_id) / REF_FILENAME


def has_reference(user_id: int) -> bool:
    """Return True if a non-empty reference file exists for the user."""
    path = get_user_ref_path(user_id)
    return path.is_file() and path.stat().st_size > 0


def save_reference(user_id: int, source_path: str | Path) -> Path:
    """Save *source_path* as this user's reference audio (converted to MP3).

    Args:
        user_id: Telegram user id.
        source_path: Local path to voice/audio file (oga/ogg/mp3/wav/...).

    Returns:
        Path to the saved reference MP3.

    Raises:
        VoiceCloneError: If conversion or save fails.
    """
    source_path = Path(source_path)
    if not source_path.is_file():
        raise VoiceCloneError("No encontré el archivo de audio de referencia.")

    dest_dir = get_user_ref_dir(user_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / REF_FILENAME

    try:
        _convert_to_mp3(source_path, dest_path)
    except Exception as exc:
        logger.exception("Failed to save voice reference for user %s: %s", user_id, exc)
        raise VoiceCloneError("No pude guardar la voz de referencia.") from exc
    try:
        _convert_to_flac(source_path, dest_dir / REF_LOSSLESS_FILENAME)
    except Exception as exc:  # lossless copy is a bonus; the MP3 still works
        (dest_dir / REF_LOSSLESS_FILENAME).unlink(missing_ok=True)
        logger.warning("Lossless reference copy failed for user %s: %s", user_id, exc)

    if not dest_path.is_file() or dest_path.stat().st_size == 0:
        raise VoiceCloneError("No pude guardar la voz de referencia.")

    logger.info("Saved voice reference for user %s at %s", user_id, dest_path)
    return dest_path


def clear_reference(user_id: int) -> bool:
    """Delete the user's reference if present. Returns True if deleted."""
    path = get_user_ref_path(user_id)
    (path.parent / REF_LOSSLESS_FILENAME).unlink(missing_ok=True)
    if path.is_file():
        path.unlink()
        return True
    return False


def best_reference_source(reference_path: str | Path) -> Path:
    """Prefer the lossless sibling (reference.flac) of a saved reference MP3."""
    reference_path = Path(reference_path)
    flac = reference_path.with_name(REF_LOSSLESS_FILENAME)
    if reference_path.name == REF_FILENAME and flac.is_file() and flac.stat().st_size > 0:
        return flac
    return reference_path


def _convert_to_flac(src: Path, dest: Path) -> None:
    """Lossless mono 44.1 kHz copy of the reference (no MP3 artefacts in the timbre)."""
    cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "44100", "-c:a", "flac", str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if result.returncode != 0:
        logger.error("ffmpeg failed converting %s to flac: %s", src, result.stderr[-500:])
        raise VoiceCloneError("No pude guardar la voz de referencia.")


def _convert_to_mp3(src: Path, dest: Path) -> None:
    """Convert any audio input to MP3 via ffmpeg (overwrites dest)."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ar",
        "44100",
        "-ac",
        "1",
        "-b:a",
        "192k",
        str(dest),
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        logger.error("ffmpeg failed converting %s: %s", src, result.stderr[-500:])
        raise VoiceCloneError("No pude convertir el audio de referencia a MP3.")


def _convert_to_wav(
    src: Path,
    dest: Path,
    audio_filter: Optional[str] = None,
    max_seconds: Optional[float] = None,
) -> None:
    """Convert any audio input to 16-bit PCM WAV for the clone backends."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vn",
        *(["-af", audio_filter] if audio_filter else []),
        *(["-t", f"{max_seconds:.3f}"] if max_seconds else []),
        "-acodec",
        "pcm_s16le",
        "-ar",
        "24000",
        "-ac",
        "1",
        str(dest),
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        logger.error("ffmpeg failed converting %s to wav: %s", src, result.stderr[-500:])
        raise VoiceCloneError("No pude convertir el audio al formato requerido.")


def _require_replicate_token(token: Optional[str]) -> str:
    if not token or not token.strip():
        raise VoiceCloneError(
            "La clonación de voz no está configurada (falta REPLICATE_API_TOKEN). "
            "Avisa al admin del bot."
        )
    return token.strip()


def _open_audio_for_replicate(path: Path):
    """Open a file handle suitable for the Replicate Python client."""
    return open(path, "rb")


def _extract_output_url(output) -> str:
    """Normalize Replicate output to an https URL string."""
    if isinstance(output, str) and output.startswith("http"):
        return output
    url = getattr(output, "url", None) or str(output or "")
    if not url.startswith("http"):
        raise VoiceCloneError("La clonación no devolvió un audio válido.")
    return url


def run_freevc(
    source_audio_path: str | Path,
    reference_path: str | Path,
    *,
    api_token: Optional[str] = None,
    model_type: str = FREEVC_MODEL_TYPE,
    correlation_id: Optional[str] = None,
) -> str:
    """Run FreeVC voice conversion on Replicate (fallback backend).

    Args:
        source_audio_path: Content / rhythm to keep (WAV/MP3 preferred).
        reference_path: Target speaker timbre.
        api_token: Optional Replicate token (falls back to env).
        model_type: FreeVC OpenAPI enum value.
        correlation_id: Optional id for log lines.

    Returns:
        URI (https URL) of the converted audio on Replicate delivery CDN.
    """
    import replicate

    cid = correlation_id or "no-cid"
    token = _require_replicate_token(api_token or os.getenv("REPLICATE_API_TOKEN"))
    source_audio_path = Path(source_audio_path)
    reference_path = Path(reference_path)

    if not source_audio_path.is_file():
        raise VoiceCloneError("No encontré el audio de origen.")
    if not reference_path.is_file():
        raise VoiceCloneError("No tienes una voz de referencia guardada.")

    logger.info(
        "[%s] FreeVC Replicate run model=%s type=%s src=%s ref=%s",
        cid,
        FREEVC_MODEL,
        model_type,
        source_audio_path.name,
        reference_path.name,
    )

    previous = os.environ.get("REPLICATE_API_TOKEN")
    os.environ["REPLICATE_API_TOKEN"] = token
    try:
        with _open_audio_for_replicate(source_audio_path) as src_file, _open_audio_for_replicate(
            reference_path
        ) as ref_file:
            output = replicate.run(
                FREEVC_MODEL,
                input={
                    "source_audio": src_file,
                    "reference_audio": ref_file,
                    "model_type": model_type,
                },
            )
    except VoiceCloneError:
        raise
    except Exception as exc:
        logger.exception("[%s] FreeVC conversion failed: %s", cid, exc)
        raise VoiceCloneError("No pude clonar la voz. Intenta de nuevo más tarde.") from exc
    finally:
        if previous is None:
            os.environ.pop("REPLICATE_API_TOKEN", None)
        else:
            os.environ["REPLICATE_API_TOKEN"] = previous

    return _extract_output_url(output)


def _read_text_file(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def get_freevc_url() -> str:
    """Read the self-hosted FreeVC base URL fresh on every call (empty = off)."""
    url = _read_text_file(os.getenv("FREEVC_URL_FILE") or DEFAULT_FREEVC_URL_FILE)
    url = url.splitlines()[0].strip() if url else ""
    return url.rstrip("/")


def _get_freevc_api_key() -> str:
    return _read_text_file(os.getenv("FREEVC_API_KEY_FILE") or DEFAULT_FREEVC_API_KEY_FILE)


def _http_client(timeout: float):
    """Factory for the sync HTTP client (patched in tests)."""
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True)


def freevc_health(timeout: float = FREEVC_HEALTH_TIMEOUT) -> bool:
    """True if the FreeVC URL is configured and GET /health reports model loaded."""
    url = get_freevc_url()
    if not url:
        return False
    try:
        with _http_client(timeout) as client:
            resp = client.get(f"{url}/health", headers={"X-API-Key": _get_freevc_api_key()})
        if resp.status_code != 200:
            return False
        data = resp.json()
        return bool(data.get("ok")) and bool(data.get("model_loaded"))
    except Exception as exc:  # network, JSON, timeout
        logger.info("FreeVC health check failed: %s", type(exc).__name__)
        return False


def get_configured_backend() -> str:
    value = (os.getenv("VOICE_CLONE_BACKEND") or BACKEND_AUTO).strip().lower()
    if value not in _VALID_BACKENDS:
        logger.warning("Invalid VOICE_CLONE_BACKEND=%r; using auto", value)
        return BACKEND_AUTO
    return value


def resolve_backend() -> str:
    """Effective backend: 'freevc' or 'replicate'. Blocking (health check ≤3 s)."""
    configured = get_configured_backend()
    if configured == BACKEND_AUTO:
        return BACKEND_FREEVC if freevc_health() else BACKEND_REPLICATE
    return configured


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        logger.warning("Invalid %s; using %s", name, default)
        return default


def request_freevc_start() -> None:
    """Ask the on-demand daemon to start FreeVC (idempotent; daemon dedups)."""
    path = Path(os.getenv("FREEVC_START_REQUEST_FILE") or DEFAULT_FREEVC_START_REQUEST_FILE)
    try:
        path.touch()
    except OSError as exc:
        logger.warning("Could not touch FreeVC start_request: %s", type(exc).__name__)


def read_freevc_state() -> str:
    """One word from the daemon: down|starting|up|stopping|cooldown ('' if unknown)."""
    value = _read_text_file(os.getenv("FREEVC_STATE_FILE") or DEFAULT_FREEVC_STATE_FILE)
    return value.split()[0].lower() if value else ""


async def resolve_backend_ondemand(
    *,
    on_starting: Optional[Callable[[FreevcStartProgress], Awaitable[None]]] = None,
    has_replicate_token: Optional[bool] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Effective backend, starting FreeVC on demand. Never blocks the event loop.

    auto: ready → freevc; cooldown/stopping (or down past a short grace) →
          replicate when a token exists; otherwise wait up to FREEVC_START_WAIT
          for model_loaded, then replicate (the start keeps going in background).
    freevc: same start + wait, but never falls back; returns 'freevc' anyway so
          the pipeline surfaces a clear error if it still is not up.

    ``on_starting`` receives a :class:`FreevcStartProgress` immediately and then
    every ``FREEVC_PROGRESS_INTERVAL`` seconds (or on daemon state changes) so
    the caller can keep its status message updated while FreeVC boots.
    """
    configured = get_configured_backend()
    if configured == BACKEND_REPLICATE:
        return BACKEND_REPLICATE
    loop = asyncio.get_running_loop()

    async def healthy() -> bool:
        return await loop.run_in_executor(None, freevc_health)

    if await healthy():
        return BACKEND_FREEVC

    if has_replicate_token is None:
        has_replicate_token = bool((os.getenv("REPLICATE_API_TOKEN") or "").strip())
    can_fallback = configured == BACKEND_AUTO and has_replicate_token
    fallback = BACKEND_REPLICATE if can_fallback else BACKEND_FREEVC

    await loop.run_in_executor(None, request_freevc_start)
    max_wait = _float_env("FREEVC_START_WAIT", DEFAULT_FREEVC_START_WAIT)
    interval = max(0.1, _float_env("FREEVC_POLL_INTERVAL", DEFAULT_FREEVC_POLL_INTERVAL))
    down_grace = _float_env("FREEVC_DOWN_GRACE", DEFAULT_FREEVC_DOWN_GRACE)
    progress_interval = max(1.0, _float_env("FREEVC_PROGRESS_INTERVAL", FREEVC_PROGRESS_INTERVAL))
    start = clock()
    notified = False
    last_state: Optional[str] = None
    last_notice_at = float("-inf")

    async def notify(state: str, elapsed: float) -> None:
        nonlocal notified, last_state, last_notice_at
        notified = True
        last_state = state
        last_notice_at = elapsed
        if on_starting is None:
            return
        try:
            await on_starting(
                FreevcStartProgress(state=state, elapsed=elapsed, max_wait=max_wait)
            )
        except Exception as exc:  # UI update must never break the clone
            logger.warning("FreeVC starting notice failed: %s", exc)

    while True:
        state = await loop.run_in_executor(None, read_freevc_state)
        elapsed = clock() - start
        if can_fallback and (
            state in (FREEVC_STATE_COOLDOWN, FREEVC_STATE_STOPPING)
            or (state == FREEVC_STATE_DOWN and elapsed >= down_grace)
        ):
            logger.info("FreeVC state=%s; using Replicate", state)
            return BACKEND_REPLICATE
        if state == FREEVC_STATE_COOLDOWN and configured == BACKEND_FREEVC:
            logger.warning("FreeVC in cooldown and backend=freevc; will error out")
            return BACKEND_FREEVC
        if (
            not notified
            or state != last_state
            or elapsed - last_notice_at >= progress_interval
        ):
            await notify(state, elapsed)
        if elapsed >= max_wait:
            logger.info("FreeVC not ready after %.0fs (state=%s); fallback=%s", elapsed, state, fallback)
            return fallback
        await sleep(min(interval, max(0.0, max_wait - elapsed)) or interval)
        if await healthy():
            logger.info("FreeVC ready after %.0fs", clock() - start)
            return BACKEND_FREEVC


def run_freevc_http(
    source_wav: str | Path,
    reference_path: str | Path,
    *,
    output_path: Optional[str | Path] = None,
    timeout: float = FREEVC_HTTP_TIMEOUT,
    correlation_id: Optional[str] = None,
) -> str:
    """Convert via the self-hosted FreeVC HTTP server (POST {URL}/convert).

    Returns the local path (str) of the converted WAV; the caller treats it the
    same way as the downloaded Replicate result.
    """
    cid = correlation_id or "no-cid"
    source_wav = Path(source_wav)
    reference_path = Path(reference_path)
    url = get_freevc_url()
    if not url:
        raise VoiceCloneError("FreeVC no está disponible (sin URL configurada).")
    if not source_wav.is_file():
        raise VoiceCloneError("No encontré el audio de origen.")
    if not reference_path.is_file():
        raise VoiceCloneError("No tienes una voz de referencia guardada.")
    out = Path(output_path) if output_path else source_wav.with_name(f"{source_wav.stem}_freevc.wav")
    out.parent.mkdir(parents=True, exist_ok=True)

    logger.info("[%s] FreeVC HTTP convert %s", cid, url)
    try:
        with open(source_wav, "rb") as sf, open(reference_path, "rb") as rf, _http_client(timeout) as client:
            resp = client.post(
                f"{url}/convert",
                headers={"X-API-Key": _get_freevc_api_key()},
                files={
                    "source": (source_wav.name, sf, "audio/wav"),
                    "reference": (reference_path.name, rf, "audio/wav"),
                },
            )
    except Exception as exc:
        logger.warning("[%s] FreeVC request failed: %s", cid, type(exc).__name__)
        raise VoiceCloneError(f"FreeVC no respondió ({type(exc).__name__}).") from exc

    if resp.status_code == 401:
        raise VoiceCloneError("FreeVC rechazó la clave (401): revisa FREEVC_API_KEY_FILE.")
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error") or resp.text[:200]
        except Exception:
            detail = resp.text[:200]
        raise VoiceCloneError(f"FreeVC falló (HTTP {resp.status_code}): {detail}")
    if not resp.content:
        raise VoiceCloneError("FreeVC devolvió un audio vacío.")
    out.write_bytes(resp.content)
    return str(out)


def download_url_to_file(url: str, dest_path: str | Path) -> Path:
    """Download a remote audio URL to dest_path."""
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        urlretrieve(url, str(dest_path))
    except Exception as exc:
        logger.exception("Failed to download cloned audio from %s: %s", url, exc)
        raise VoiceCloneError("No pude descargar el audio clonado.") from exc
    if not dest_path.is_file() or dest_path.stat().st_size == 0:
        raise VoiceCloneError("No pude descargar el audio clonado.")
    return dest_path


def ensure_mp3(src: Path, dest: Path) -> Path:
    """Convert src to MP3 at dest if needed; return dest."""
    if src.suffix.lower() == ".mp3" and src.resolve() == dest.resolve():
        return dest
    _convert_to_mp3(src, dest)
    return dest


def clone_voice_pipeline(
    source_audio_path: str | Path,
    reference_path: str | Path,
    output_path: str | Path,
    *,
    api_token: Optional[str] = None,
    correlation_id: Optional[str] = None,
    backend: Optional[str] = None,
) -> Path:
    """Full voice-clone pipeline: prepare audio → FreeVC → MP3 on disk.

    Args:
        source_audio_path: Voice note / content whose rhythm/prosody to keep.
        reference_path: Saved reference speaker audio (timbre target).
        output_path: Destination MP3 path.
        api_token: Optional Replicate token (falls back to env).
        correlation_id: Optional id for log lines.
        backend: 'freevc' | 'replicate' | 'auto' | None (None → resolve from env).
            'auto' tries the self-hosted FreeVC first and falls back to Replicate.
            Explicit 'freevc' never falls back (errors surface to the user/admin).

    Returns:
        Path to the output MP3.
    """
    cid = correlation_id or "no-cid"
    configured = get_configured_backend()
    if backend is None:
        backend = resolve_backend()
    elif backend == BACKEND_AUTO:
        backend = BACKEND_FREEVC if freevc_health() else BACKEND_REPLICATE
    allow_fallback = configured == BACKEND_AUTO
    token = (api_token or os.getenv("REPLICATE_API_TOKEN") or "").strip()
    if backend == BACKEND_REPLICATE:
        token = _require_replicate_token(token)
    source_audio_path = Path(source_audio_path)
    reference_path = Path(reference_path)
    output_path = Path(output_path)

    # Work next to the output so TempManager cleanup still covers intermediates.
    work_dir = output_path.parent
    work_dir.mkdir(parents=True, exist_ok=True)
    src_wav = work_dir / f"{output_path.stem}_src.wav"
    ref_wav = work_dir / f"{output_path.stem}_ref.wav"

    previous = os.environ.get("REPLICATE_API_TOKEN")
    if token:
        os.environ["REPLICATE_API_TOKEN"] = token
    try:
        logger.info("[%s] Voice clone: converting source to WAV", cid)
        _convert_to_wav(source_audio_path, src_wav)

        logger.info("[%s] Voice clone: converting reference to WAV", cid)
        ref_seconds = _float_env("VOICE_REF_SECONDS", DEFAULT_REF_SECONDS)
        try:
            _convert_to_wav(
                best_reference_source(reference_path),
                ref_wav,
                REF_PREP_FILTER,
                max_seconds=ref_seconds,
            )
        except VoiceCloneError:
            logger.warning("[%s] Reference clean-up failed; using raw reference", cid)
            _convert_to_wav(reference_path, ref_wav, max_seconds=ref_seconds)

        raw_path: Optional[Path] = None
        if backend == BACKEND_FREEVC:
            logger.info("[%s] Voice clone: running self-hosted FreeVC", cid)
            try:
                raw_path = Path(
                    run_freevc_http(
                        src_wav,
                        ref_wav,
                        output_path=output_path.with_suffix(".raw.wav"),
                        correlation_id=cid,
                    )
                )
            except VoiceCloneError as exc:
                if not allow_fallback or not token:
                    raise
                logger.warning("[%s] FreeVC HTTP failed (%s); falling back to Replicate", cid, exc)
                raw_path = None

        if raw_path is None:
            logger.info("[%s] Voice clone: running FreeVC on Replicate (%s)", cid, FREEVC_MODEL_TYPE)
            audio_url = run_freevc(
                src_wav,
                ref_wav,
                api_token=_require_replicate_token(token),
                model_type=FREEVC_MODEL_TYPE,
                correlation_id=cid,
            )
            logger.info("[%s] Voice clone: downloading result", cid)

            raw_suffix = Path(audio_url.split("?", 1)[0]).suffix or ".wav"
            raw_path = output_path.with_suffix(".raw" + raw_suffix)
            download_url_to_file(audio_url, raw_path)

        if raw_path.suffix.lower() != ".mp3":
            ensure_mp3(raw_path, output_path)
            try:
                raw_path.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            shutil.move(str(raw_path), str(output_path))

        return Path(output_path)
    finally:
        for tmp in (src_wav, ref_wav):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if previous is None:
            os.environ.pop("REPLICATE_API_TOKEN", None)
        else:
            os.environ["REPLICATE_API_TOKEN"] = previous


# Post-clone chain for Telegram voice notes.
# FreeVC's vocoder has a "small speaker" character: weak low end and a boxy
# resonance around 400 Hz / 2.8 kHz. The EQ adds body and tames that boxiness;
# the brown-noise bed restores a little room so the result does not sound like
# an anechoic chamber. The final loudnorm brings the note to -16 LUFS.
CLONE_EQ_FILTER = (
    "highpass=f=70,"
    "lowshelf=f=130:t=q:w=0.7:g=3.5,"
    "equalizer=f=400:t=q:w=1:g=-1.5,"
    "equalizer=f=2800:t=q:w=1.2:g=-1.5,"
    "equalizer=f=5000:t=q:w=1:g=1.5,"
    "acompressor=threshold=-18dB:ratio=3:attack=5:release=80:makeup=1,"
    # `latency=1` compensates alimiter's 5 ms lookahead delay. Without it the
    # whole chain is delayed 5 ms and the edge trim below would cut clean
    # audio while leaving the vocoder click at the new boundary.
    "alimiter=limit=0.89:latency=1"
)
VOICE_NOTE_BITRATE = "48k"
VOICE_NOTE_APPLICATION = "audio"

# FreeVC's vocoder leaves a click/pop on the first and last samples of the
# cloned clip. Trim a few milliseconds off both edges after the EQ so the
# delivered voice note starts and ends clean. `asetpts` resets the timeline
# after the first cut; without it the second `atrim` (which works on
# timestamps) is a no-op. Requires the `alimiter=latency=1` delay
# compensation above, otherwise the 5 ms lookahead shifts the click into the
# trimmed region.
CLONE_EDGE_TRIM_MS = 5
CLONE_EDGE_TRIM_SECONDS = CLONE_EDGE_TRIM_MS / 1000


def _edge_trim_filter(seconds: float = CLONE_EDGE_TRIM_SECONDS) -> str:
    value = f"{seconds:.3f}"
    return (
        f"atrim=start={value},asetpts=PTS-STARTPTS,"
        f"areverse,atrim=start={value},areverse,asetpts=PTS-STARTPTS"
    )


CLONE_EDGE_TRIM_FILTER = _edge_trim_filter()
DEFAULT_ROOM_TONE_DB = -65.0
DEFAULT_ROOM_TONE_COLOR = "brown"
# Measured mean level of `anoisesrc=amplitude=1` after the band-limit filters.
_NOISE_MEAN_DB = {"brown": -15.2, "pink": -17.5, "white": -10.0}


def _room_tone_settings() -> Optional[tuple[str, str]]:
    """Return (color, volume factor) or None when the room tone is disabled."""
    enabled = (os.getenv("VOICE_ROOM_TONE_ENABLED") or "true").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return None
    db = _float_env("VOICE_ROOM_TONE_DB", DEFAULT_ROOM_TONE_DB)
    color = (os.getenv("VOICE_ROOM_TONE_COLOR") or DEFAULT_ROOM_TONE_COLOR).strip().lower()
    mean_db = _NOISE_MEAN_DB.get(color, _NOISE_MEAN_DB[DEFAULT_ROOM_TONE_COLOR])
    factor = 10 ** ((db - mean_db) / 20)
    return color, f"{factor:.6f}"


def apply_eq_and_convert_to_voice_note(src: Path, dest: Path) -> Path:
    """Apply the body EQ + room tone and convert to a Telegram voice note.

    The output is mono 48 kHz Opus in an OGG container
    (audio/ogg; codecs=opus) suitable for reply_voice / send_voice.

    Args:
        src: Cloned audio (typically MP3 from clone_voice_pipeline).
        dest: Destination .ogg path.

    Returns:
        Path to the OGG Opus file.

    Raises:
        VoiceCloneError: If ffmpeg is missing or conversion fails.
    """
    src = Path(src)
    dest = Path(dest)
    if not src.is_file():
        raise VoiceCloneError("No encontré el audio clonado para ecualizar.")

    if shutil.which("ffmpeg") is None:
        raise VoiceCloneError("ffmpeg no está disponible para post-procesar la voz.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tone = _room_tone_settings()
    if tone:
        color, factor = tone
        filter_complex = (
            f"[1:a]highpass=f=50,lowpass=f=4000,volume={factor}[n];"
            f"[0:a]{CLONE_EQ_FILTER},loudnorm=I=-16:TP=-1.5:LRA=11,{CLONE_EDGE_TRIM_FILTER}[vo];"
            f"[vo][n]amix=inputs=2:duration=first:normalize=0[out]"
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-f",
            "lavfi",
            "-i",
            f"anoisesrc=color={color}:amplitude=1",
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-vn",
            "-c:a",
            "libopus",
            "-b:a",
            VOICE_NOTE_BITRATE,
            "-ar",
            "48000",
            "-ac",
            "1",
            "-application",
            VOICE_NOTE_APPLICATION,
            "-vbr",
            "on",
            "-shortest",
            str(dest),
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-af",
            f"{CLONE_EQ_FILTER},loudnorm=I=-16:TP=-1.5:LRA=11,{CLONE_EDGE_TRIM_FILTER}",
            "-vn",
            "-c:a",
            "libopus",
            "-b:a",
            VOICE_NOTE_BITRATE,
            "-ar",
            "48000",
            "-ac",
            "1",
            "-application",
            VOICE_NOTE_APPLICATION,
            "-vbr",
            "on",
            str(dest),
        ]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        logger.error(
            "ffmpeg EQ/voice-note failed for %s: %s",
            src,
            (result.stderr or "")[-500:],
        )
        raise VoiceCloneError("No pude ecualizar/convertir la voz clonada.")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise VoiceCloneError("No pude ecualizar/convertir la voz clonada.")
    logger.info(
        "Clone EQ + room tone + voice-note ready: %s (room_tone=%s)",
        dest,
        tone[0] if tone else "off",
    )
    return dest


__all__ = [
    "VoiceCloneError",
    "FREEVC_MODEL",
    "FREEVC_MODEL_TYPE",
    "CLONE_EQ_FILTER",
    "CLONE_EDGE_TRIM_MS",
    "CLONE_EDGE_TRIM_FILTER",
    "BACKEND_FREEVC",
    "BACKEND_REPLICATE",
    "BACKEND_AUTO",
    "FREEVC_STARTING_MESSAGE",
    "FREEVC_PROGRESS_INTERVAL",
    "FreevcStartProgress",
    "format_freevc_start_progress",
    "VOICE_REFS_ROOT",
    "get_voice_refs_root",
    "get_user_ref_dir",
    "get_user_ref_path",
    "has_reference",
    "save_reference",
    "clear_reference",
    "run_freevc",
    "run_freevc_http",
    "freevc_health",
    "get_freevc_url",
    "get_configured_backend",
    "resolve_backend",
    "resolve_backend_ondemand",
    "clone_voice_pipeline",
    "apply_eq_and_convert_to_voice_note",
]

"""True voice-to-voice cloning: Seed-VC (self-hosted) or FreeVC (Replicate).

Pipeline:
1. Convert the Telegram source and the saved reference to WAV.
2. Run Seed-VC V2 timbre-only conversion (default) or FreeVC 24 kHz.
3. Normalize to MP3.
4. Post-process (EQ + OGG Opus) for a Telegram reply_voice (voice-note bubble).

Seed-VC's timbre-only mode (convert_style=false) keeps the source words and
prosody; the AR style/accent branch is opt-in because it can re-generate words.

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
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.request import urlretrieve

logger = logging.getLogger(__name__)

# Replicate model — must pin a version hash.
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

# Reference clean-up before cloning: drop pauses (Seed-VC only reads the first
# ~25 s, so silence wastes context) and normalise loudness.
REF_PREP_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-45dB:"
    "stop_periods=-1:stop_duration=0.4:stop_threshold=-45dB,"
    "loudnorm=I=-20:TP=-2:LRA=11"
)

# Default timeout for the FreeVC Replicate call (seconds). FreeVC can take ~4 min.
DEFAULT_CLONE_TIMEOUT = 300


# --- Seed-VC (self-hosted HTTP backend, e.g. Colab tunnel) -------------------
DEFAULT_SEEDVC_URL_FILE = "/home/ubuntu/seedvc-colab/url.txt"
DEFAULT_SEEDVC_API_KEY_FILE = "/home/ubuntu/seedvc-colab/api_key"
# Offline conversion at 50 steps takes ~21 s for 15 s of audio on a T4, but a
# 3–5 min note can exceed 5 min. The server caps source at 5 min, so allow the
# whole request to finish instead of a client-side abort.
SEEDVC_CONVERT_TIMEOUT = 600.0
SEEDVC_HEALTH_TIMEOUT = 3.0
# Upstream: 25 = default, 30-50 = best quality (offline use). 50 is the quality
# preset; lower it only if latency matters. 10 is the real-time preset.
DEFAULT_SEEDVC_DIFFUSION_STEPS = 50
# V2's AR prefix grows with the reference; a long reference leaves little room
# per source chunk and makes words drift. Measured on 15 s of natural Spanish:
# 10 s ref -> 10.9% WER, 15 s -> 26.1%, 25 s -> 26.1%; 6 s/8 s were worse.
DEFAULT_SEEDVC_REF_SECONDS = 10.0
# (form field, env override, default) — Seed-VC V2 inference_v2 settings.
SEEDVC_V2_PARAMS = (
    # Keep the source pronunciation. convert_style=true regenerates accent and
    # emotion with the AR model, which is what made words drift/robotic in
    # Spanish; false does timbre-only conversion (the upstream default).
    ("convert_style", "SEEDVC_CONVERT_STYLE", "false"),
    # Higher intelligibility guidance keeps the source content; similarity
    # trades a little naturalness for a closer match to the reference timbre.
    ("intelligibility_cfg_rate", "SEEDVC_INTELLIGIBILITY_CFG", "0.9"),
    ("similarity_cfg_rate", "SEEDVC_SIMILARITY_CFG", "0.8"),
    ("top_p", "SEEDVC_TOP_P", "0.9"),
    ("temperature", "SEEDVC_TEMPERATURE", "1.0"),
    ("repetition_penalty", "SEEDVC_REPETITION_PENALTY", "1.0"),
)
# On-demand daemon (seedvc-ondemand.service): touch start_request, read state.
DEFAULT_SEEDVC_START_REQUEST_FILE = "/home/ubuntu/seedvc-colab/start_request"
DEFAULT_SEEDVC_STATE_FILE = "/home/ubuntu/seedvc-colab/state"
# Normal cold start is ~2 min, but Colab retries T4 assignment under capacity
# pressure and can exceed 4 min; 150 s made the bot fall back too early.
DEFAULT_SEEDVC_START_WAIT = 240.0  # max wait for model_loaded after requesting start
DEFAULT_SEEDVC_POLL_INTERVAL = 5.0
# 'down' right after touching start_request is normal until the daemon's next
# loop flips it to 'starting'; give it this grace before falling back.
DEFAULT_SEEDVC_DOWN_GRACE = 15.0
SEEDVC_STATE_STARTING = "starting"
SEEDVC_STATE_UP = "up"
SEEDVC_STATE_DOWN = "down"
SEEDVC_STATE_STOPPING = "stopping"
SEEDVC_STATE_COOLDOWN = "cooldown"
SEEDVC_STARTING_MESSAGE = "🔌 Arrancando el motor de voz (~2 min)…"
BACKEND_SEEDVC = "seedvc"
BACKEND_REPLICATE = "replicate"
BACKEND_AUTO = "auto"
_VALID_BACKENDS = (BACKEND_SEEDVC, BACKEND_REPLICATE, BACKEND_AUTO)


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
    """Run FreeVC voice conversion on Replicate.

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
        "[%s] FreeVC run model=%s type=%s src=%s ref=%s",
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


def get_seedvc_url() -> str:
    """Read Seed-VC base URL fresh on every call (empty = backend off)."""
    url = _read_text_file(os.getenv("SEEDVC_URL_FILE") or DEFAULT_SEEDVC_URL_FILE)
    url = url.splitlines()[0].strip() if url else ""
    return url.rstrip("/")


def _get_seedvc_api_key() -> str:
    return _read_text_file(os.getenv("SEEDVC_API_KEY_FILE") or DEFAULT_SEEDVC_API_KEY_FILE)


def _http_client(timeout: float):
    """Factory for the sync HTTP client (patched in tests)."""
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True)


def seedvc_health(timeout: float = SEEDVC_HEALTH_TIMEOUT) -> bool:
    """True if Seed-VC URL is configured and GET /health reports the model loaded."""
    url = get_seedvc_url()
    if not url:
        return False
    try:
        with _http_client(timeout) as client:
            resp = client.get(f"{url}/health", headers={"X-API-Key": _get_seedvc_api_key()})
        if resp.status_code != 200:
            return False
        data = resp.json()
        return bool(data.get("ok")) and bool(data.get("model_loaded"))
    except Exception as exc:  # network, JSON, timeout
        logger.info("Seed-VC health check failed: %s", type(exc).__name__)
        return False


def get_configured_backend() -> str:
    value = (os.getenv("VOICE_CLONE_BACKEND") or BACKEND_AUTO).strip().lower()
    if value not in _VALID_BACKENDS:
        logger.warning("Invalid VOICE_CLONE_BACKEND=%r; using auto", value)
        return BACKEND_AUTO
    return value


def resolve_backend() -> str:
    """Effective backend: 'seedvc' or 'replicate'. Blocking (health check ≤3 s)."""
    configured = get_configured_backend()
    if configured == BACKEND_AUTO:
        return BACKEND_SEEDVC if seedvc_health() else BACKEND_REPLICATE
    return configured


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        logger.warning("Invalid %s; using %s", name, default)
        return default


def request_seedvc_start() -> None:
    """Ask the on-demand daemon to start Seed-VC (idempotent; daemon dedups)."""
    path = Path(os.getenv("SEEDVC_START_REQUEST_FILE") or DEFAULT_SEEDVC_START_REQUEST_FILE)
    try:
        path.touch()
    except OSError as exc:
        logger.warning("Could not touch Seed-VC start_request: %s", type(exc).__name__)


def read_seedvc_state() -> str:
    """One word from the daemon: down|starting|up|stopping|cooldown ('' if unknown)."""
    value = _read_text_file(os.getenv("SEEDVC_STATE_FILE") or DEFAULT_SEEDVC_STATE_FILE)
    return value.split()[0].lower() if value else ""


async def resolve_backend_ondemand(
    *,
    on_starting: Optional[Callable[[], Awaitable[None]]] = None,
    has_replicate_token: Optional[bool] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Effective backend, starting Seed-VC on demand. Never blocks the event loop.

    auto: ready → seedvc; cooldown/stopping (or down past a short grace) → replicate
          when a token exists; otherwise wait up to SEEDVC_START_WAIT for
          model_loaded, then replicate (the start keeps going in background).
    seedvc: same start + wait, but never falls back; returns 'seedvc' anyway so
          the pipeline surfaces a clear error if it still is not up.
    """
    configured = get_configured_backend()
    if configured == BACKEND_REPLICATE:
        return BACKEND_REPLICATE
    loop = asyncio.get_running_loop()

    async def healthy() -> bool:
        return await loop.run_in_executor(None, seedvc_health)

    if await healthy():
        return BACKEND_SEEDVC

    if has_replicate_token is None:
        has_replicate_token = bool((os.getenv("REPLICATE_API_TOKEN") or "").strip())
    can_fallback = configured == BACKEND_AUTO and has_replicate_token
    fallback = BACKEND_REPLICATE if configured == BACKEND_AUTO else BACKEND_SEEDVC

    await loop.run_in_executor(None, request_seedvc_start)
    max_wait = _float_env("SEEDVC_START_WAIT", DEFAULT_SEEDVC_START_WAIT)
    interval = max(0.1, _float_env("SEEDVC_POLL_INTERVAL", DEFAULT_SEEDVC_POLL_INTERVAL))
    down_grace = _float_env("SEEDVC_DOWN_GRACE", DEFAULT_SEEDVC_DOWN_GRACE)
    start = clock()
    notified = False
    while True:
        state = await loop.run_in_executor(None, read_seedvc_state)
        elapsed = clock() - start
        if can_fallback and (
            state in (SEEDVC_STATE_COOLDOWN, SEEDVC_STATE_STOPPING)
            or (state == SEEDVC_STATE_DOWN and elapsed >= down_grace)
        ):
            logger.info("Seed-VC state=%s; using Replicate", state)
            return BACKEND_REPLICATE
        if state == SEEDVC_STATE_COOLDOWN and configured == BACKEND_SEEDVC:
            logger.warning("Seed-VC in cooldown and backend=seedvc; will error out")
            return BACKEND_SEEDVC
        if not notified and on_starting is not None and state in (
            SEEDVC_STATE_STARTING, SEEDVC_STATE_DOWN, SEEDVC_STATE_UP, ""
        ):
            notified = True
            try:
                await on_starting()
            except Exception as exc:  # UI update must never break the clone
                logger.warning("Seed-VC starting notice failed: %s", exc)
        if elapsed >= max_wait:
            logger.info("Seed-VC not ready after %.0fs (state=%s); fallback=%s", elapsed, state, fallback)
            return fallback
        await sleep(min(interval, max(0.0, max_wait - elapsed)) or interval)
        if await healthy():
            logger.info("Seed-VC ready after %.0fs", clock() - start)
            return BACKEND_SEEDVC


def run_seedvc_http(
    source_wav: str | Path,
    reference_path: str | Path,
    *,
    output_path: Optional[str | Path] = None,
    diffusion_steps: Optional[int] = None,
    pitch_shift: int = 0,
    timeout: float = SEEDVC_CONVERT_TIMEOUT,
    correlation_id: Optional[str] = None,
) -> str:
    """Convert via Seed-VC HTTP server (POST {URL}/convert).

    Returns the local path (str) of the converted WAV; the caller treats it the
    same way as the downloaded Replicate result.
    """
    cid = correlation_id or "no-cid"
    source_wav = Path(source_wav)
    reference_path = Path(reference_path)
    url = get_seedvc_url()
    if not url:
        raise VoiceCloneError("Seed-VC no está disponible (sin URL configurada).")
    if not source_wav.is_file():
        raise VoiceCloneError("No encontré el audio de origen.")
    if not reference_path.is_file():
        raise VoiceCloneError("No tienes una voz de referencia guardada.")
    out = Path(output_path) if output_path else source_wav.with_name(f"{source_wav.stem}_seedvc.wav")
    out.parent.mkdir(parents=True, exist_ok=True)

    if diffusion_steps is None:
        diffusion_steps = int(_float_env("SEEDVC_DIFFUSION_STEPS", DEFAULT_SEEDVC_DIFFUSION_STEPS))
    form = {"diffusion_steps": str(int(diffusion_steps)), "pitch_shift": str(int(pitch_shift))}
    # V2-only knobs (a V1 server ignores unknown form fields).
    for key, env, default in SEEDVC_V2_PARAMS:
        form[key] = (os.getenv(env) or default).strip()
    logger.info("[%s] Seed-VC convert %s", cid, form)
    try:
        with open(source_wav, "rb") as sf, open(reference_path, "rb") as rf, _http_client(timeout) as client:
            resp = client.post(
                f"{url}/convert",
                headers={"X-API-Key": _get_seedvc_api_key()},
                files={
                    "source": (source_wav.name, sf, "audio/wav"),
                    "reference": (reference_path.name, rf, "audio/wav"),
                },
                data=form,
            )
    except Exception as exc:
        logger.warning("[%s] Seed-VC request failed: %s", cid, type(exc).__name__)
        raise VoiceCloneError(f"Seed-VC no respondió ({type(exc).__name__}).") from exc

    if resp.status_code == 401:
        raise VoiceCloneError("Seed-VC rechazó la clave (401): revisa SEEDVC_API_KEY_FILE.")
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error") or resp.text[:200]
        except Exception:
            detail = resp.text[:200]
        raise VoiceCloneError(f"Seed-VC falló (HTTP {resp.status_code}): {detail}")
    if not resp.content:
        raise VoiceCloneError("Seed-VC devolvió un audio vacío.")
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
    """Full voice-clone pipeline: prepare audio → Seed-VC/FreeVC → MP3 on disk.

    Args:
        source_audio_path: Voice note / content whose rhythm/prosody to keep.
        reference_path: Saved reference speaker audio (timbre target).
        output_path: Destination MP3 path.
        api_token: Optional Replicate token (falls back to env).
        correlation_id: Optional id for log lines.
        backend: 'seedvc' | 'replicate' | 'auto' | None (None → resolve from env).
            'auto' tries Seed-VC first and falls back to Replicate on failure.
            Explicit 'seedvc' never falls back (errors surface to the user/admin).

    Returns:
        Path to the output MP3.
    """
    cid = correlation_id or "no-cid"
    configured = get_configured_backend()
    if backend is None:
        backend = resolve_backend()
    allow_fallback = configured == BACKEND_AUTO
    if backend == BACKEND_AUTO:
        backend = BACKEND_SEEDVC if seedvc_health() else BACKEND_REPLICATE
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
        ref_seconds = _float_env("SEEDVC_REF_SECONDS", DEFAULT_SEEDVC_REF_SECONDS)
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
        if backend == BACKEND_SEEDVC:
            logger.info("[%s] Voice clone: running Seed-VC", cid)
            try:
                raw_path = Path(
                    run_seedvc_http(
                        src_wav,
                        ref_wav,
                        output_path=output_path.with_suffix(".raw.wav"),
                        correlation_id=cid,
                    )
                )
            except VoiceCloneError as exc:
                if not allow_fallback or not token:
                    raise
                logger.warning("[%s] Seed-VC failed (%s); falling back to Replicate", cid, exc)
                raw_path = None

        if raw_path is None:
            logger.info("[%s] Voice clone: running FreeVC (%s)", cid, FREEVC_MODEL_TYPE)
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


# Post-clone EQ for Telegram voice note: lowshelf @ 150 Hz +2 dB (body).
# The old highshelf −2 dB @ 4 kHz was removed: Seed-VC already rolls off
# above ~8–11 kHz, so cutting treble made the clone sound duller.
# The pre-gain + limiter avoid hard clipping: Seed-VC can peak at 0 dBFS and
# the +2 dB shelf would push it further into distortion before Opus encoding.
CLONE_EQ_FILTER = (
    "volume=0.95,"
    "lowshelf=f=150:t=q:w=0.707:g=2,"
    "alimiter=limit=0.891:level=false:attack=5:release=50"
)
# Opus settings for the delivered voice note (was 24k/voip, measurably lossy).
VOICE_NOTE_BITRATE = "48k"
VOICE_NOTE_APPLICATION = "audio"


def apply_eq_and_convert_to_voice_note(src: Path, dest: Path) -> Path:
    """Apply clone EQ then convert to Telegram voice-note OGG Opus.

    EQ filter (documented above): bass shelf +2 dB @ 150 Hz, treble shelf −2 dB
    @ 4 kHz, mid unchanged. Output is mono 48 kHz Opus in an OGG container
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
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-af",
        CLONE_EQ_FILTER,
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
    logger.info("Clone EQ + voice-note ready: %s (filter=%s)", dest, CLONE_EQ_FILTER)
    return dest



__all__ = [
    "VoiceCloneError",
    "FREEVC_MODEL",
    "FREEVC_MODEL_TYPE",
    "CLONE_EQ_FILTER",
    "VOICE_REFS_ROOT",
    "get_voice_refs_root",
    "get_user_ref_dir",
    "get_user_ref_path",
    "has_reference",
    "save_reference",
    "clear_reference",
    "run_freevc",
    "clone_voice_pipeline",
    "apply_eq_and_convert_to_voice_note",
]

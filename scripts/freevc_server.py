"""Self-hosted FreeVC 24k HTTP server (FastAPI + uvicorn).

Run on a CUDA machine (e.g. a Colab T4):

    FREEVC_API_KEY=... python scripts/freevc_server.py

Endpoints:
    GET  /health   -> {"ok": true, "model_loaded": true, "busy": false}
    POST /convert  -> multipart source + reference; returns a 24 kHz WAV

The FreeVC code and checkpoints come from the public Space OlaWod/FreeVC, so
the server does not depend on the original OneDrive download.
"""
from __future__ import annotations

import hmac
import io
import os
import sys
import tempfile
import threading
import time

import numpy as np
import soundfile as sf
import torch

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

REPO_DIR = os.environ.get("FREEVC_REPO_DIR", "/content/freevc")
API_KEY = os.environ.get("FREEVC_API_KEY", "")
PORT = int(os.environ.get("FREEVC_PORT", "8000"))
MAX_SOURCE_SECONDS = float(os.environ.get("FREEVC_MAX_SOURCE_SECONDS", "300"))

os.makedirs(REPO_DIR, exist_ok=True)

# --- download + import FreeVC -------------------------------------------------
from huggingface_hub import snapshot_download  # noqa: E402

snapshot_download(
    "OlaWod/FreeVC",
    repo_type="space",
    local_dir=REPO_DIR,
    allow_patterns=[
        "checkpoints/freevc-24.pth",
        "configs/freevc-24.json",
        "*.py",
        "speaker_encoder/**",
    ],
)
os.chdir(REPO_DIR)
sys.path.insert(0, REPO_DIR)

import librosa  # noqa: E402
import utils  # noqa: E402
from models import SynthesizerTrn  # noqa: E402
from speaker_encoder.voice_encoder import SpeakerEncoder  # noqa: E402
from transformers import WavLMModel  # noqa: E402

from fastapi import FastAPI, File, Form, Request, UploadFile  # noqa: E402
from fastapi.responses import JSONResponse, Response  # noqa: E402

app = FastAPI()
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
STATE = {"loaded": False, "error": None}
LOCK = threading.Lock()
EN_CURSO = {"n": 0}
ULTIMA = {"ts": None}
M = {}


def _load() -> None:
    try:
        t0 = time.time()
        hps = utils.get_hparams_from_file("configs/freevc-24.json")
        model = SynthesizerTrn(
            hps.data.filter_length // 2 + 1,
            hps.train.segment_size // hps.data.hop_length,
            **hps.model,
        ).to(DEVICE)
        model.eval()
        utils.load_checkpoint("checkpoints/freevc-24.pth", model, None)
        speaker = SpeakerEncoder("speaker_encoder/ckpt/pretrained_bak_5805000.pt")
        wavlm = WavLMModel.from_pretrained("microsoft/wavlm-large").to(DEVICE)
        M.update(hps=hps, model=model, speaker=speaker, wavlm=wavlm)
        # No silent warmup: effects.trim() would reduce an all-zero reference to
        # an empty array and the speaker encoder would fail. The first real
        # request pays the one-time CUDA warmup instead.
        STATE["loaded"] = True
        print(f"FreeVC 24k loaded in {time.time() - t0:.1f}s on {DEVICE}", flush=True)
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        STATE["error"] = f"{type(exc).__name__}: {exc}"


@app.on_event("startup")
def _startup() -> None:
    threading.Thread(target=_load, daemon=True).start()


def _actividad() -> None:
    ULTIMA["ts"] = time.time()


def _inactividad() -> dict:
    if EN_CURSO["n"] > 0:
        return {"last_request_ts": ULTIMA["ts"], "idle_seconds": 0.0, "busy": True}
    base = ULTIMA["ts"] if ULTIMA["ts"] is not None else time.time()
    return {"last_request_ts": ULTIMA["ts"], "idle_seconds": round(time.time() - base, 1), "busy": False}


def _normalizar(x: np.ndarray) -> np.ndarray:
    pico = float(np.max(np.abs(x))) if x.size else 0.0
    if pico > 0.98:
        x = x * (0.98 / pico)
    return np.clip(x, -1.0, 1.0)


@torch.no_grad()
def convert_arrays(source: np.ndarray, reference: np.ndarray) -> np.ndarray:
    model = M["model"]
    speaker = M["speaker"]
    wavlm = M["wavlm"]

    ref = reference[: 16000 * 10]
    ref, _ = librosa.effects.trim(ref, top_db=20)
    emb = speaker.embed_utterance(ref)
    g_tgt = torch.from_numpy(emb).unsqueeze(0).to(DEVICE)

    src = source[: int(MAX_SOURCE_SECONDS * 16000)]
    wav_src = torch.from_numpy(src).unsqueeze(0).to(DEVICE)
    c = wavlm(wav_src).last_hidden_state.transpose(1, 2).to(DEVICE)
    audio = model.infer(c, g=g_tgt)
    audio = audio[0][0].data.cpu().float().numpy()
    return _normalizar(audio)


def _read_audio(upload: UploadFile) -> tuple[np.ndarray, int]:
    data = upload.file.read()
    if not data:
        raise ValueError("archivo vacío")
    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
        tmp.write(data)
        tmp.flush()
        wav, sr = librosa.load(tmp.name, sr=16000, mono=True)
    return wav.astype(np.float32), sr


def _error(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


@app.get("/health")
def health() -> JSONResponse:
    payload = {"ok": STATE["loaded"], "model_loaded": STATE["loaded"], **_inactividad()}
    if STATE["error"]:
        payload["error"] = STATE["error"]
    return JSONResponse(payload, status_code=200 if STATE["loaded"] else 503)


@app.post("/convert")
def convert(
    request: Request,
    source: UploadFile = File(None),
    reference: UploadFile = File(None),
) -> Response:
    if not API_KEY or not hmac.compare_digest(
        request.headers.get("x-api-key", "").encode(), API_KEY.encode()
    ):
        return _error("clave inválida", 401)
    _actividad()
    if not STATE["loaded"]:
        return _error("el modelo todavía está cargando", 503)
    if source is None or reference is None:
        return _error("faltan los archivos source y reference", 400)

    EN_CURSO["n"] += 1
    try:
        t0 = time.time()
        src, _ = _read_audio(source)
        ref, _ = _read_audio(reference)
        if len(src) > MAX_SOURCE_SECONDS * 16000:
            return _error(f"source dura más de {MAX_SOURCE_SECONDS:.0f} segundos", 413)
        with LOCK:
            out = convert_arrays(src, ref)
        buf = io.BytesIO()
        sf.write(buf, out, 24000, format="WAV", subtype="PCM_16")
        _actividad()
        print(
            f"convert: {len(src) / 16000:.1f}s audio, {time.time() - t0:.2f}s",
            flush=True,
        )
        return Response(
            buf.getvalue(),
            media_type="audio/wav",
            headers={"X-Process-Time": f"{time.time() - t0:.3f}"},
        )
    except ValueError as exc:
        return _error(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return _error(f"{type(exc).__name__}: {exc}", 500)
    finally:
        EN_CURSO["n"] -= 1


if __name__ == "__main__":
    import uvicorn

    if not API_KEY:
        print("FREEVC_API_KEY is empty; /convert will reject every request", file=sys.stderr)
    uvicorn.run(app, host="127.0.0.1", port=PORT)

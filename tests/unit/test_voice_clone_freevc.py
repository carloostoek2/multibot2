"""Unit tests for the self-hosted FreeVC HTTP backend and backend selection."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from bot import voice_clone as vc


@pytest.fixture
def freevc_files(tmp_path, monkeypatch):
    url_file = tmp_path / "url.txt"
    key_file = tmp_path / "api_key"
    url_file.write_text("https://freevc.example.test/\n")
    key_file.write_text("test-key\n")
    monkeypatch.setenv("FREEVC_URL_FILE", str(url_file))
    monkeypatch.setenv("FREEVC_API_KEY_FILE", str(key_file))
    monkeypatch.delenv("VOICE_CLONE_BACKEND", raising=False)
    src = tmp_path / "src.wav"
    src.write_bytes(b"RIFFsrc")
    ref = tmp_path / "ref.wav"
    ref.write_bytes(b"RIFFref")
    return {"url_file": url_file, "src": src, "ref": ref, "tmp": tmp_path}


def _mock(monkeypatch, handler, calls=None):
    def factory(timeout):
        if calls is not None:
            calls.append(timeout)
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(vc, "_http_client", factory)


def test_run_freevc_http_success(freevc_files, monkeypatch):
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["key"] = req.headers.get("X-API-Key")
        seen["body"] = req.read()
        return httpx.Response(200, content=b"RIFFout", headers={"content-type": "audio/wav"})

    timeouts = []
    _mock(monkeypatch, handler, timeouts)
    out = vc.run_freevc_http(freevc_files["src"], freevc_files["ref"])
    assert isinstance(out, str) and Path(out).read_bytes() == b"RIFFout"
    assert seen["url"] == "https://freevc.example.test/convert"
    assert seen["key"] == "test-key"
    body = seen["body"]
    assert b'name="source"' in body and b'name="reference"' in body
    assert timeouts == [vc.FREEVC_HTTP_TIMEOUT]


def test_run_freevc_http_401(freevc_files, monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(401, json={"error": "unauthorized"}))
    with pytest.raises(vc.VoiceCloneError, match="401"):
        vc.run_freevc_http(freevc_files["src"], freevc_files["ref"])


def test_run_freevc_http_500_json_error(freevc_files, monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(500, json={"error": "CUDA OOM"}))
    with pytest.raises(vc.VoiceCloneError, match="CUDA OOM"):
        vc.run_freevc_http(freevc_files["src"], freevc_files["ref"])


def test_run_freevc_http_no_url(freevc_files, monkeypatch):
    freevc_files["url_file"].write_text("")
    with pytest.raises(vc.VoiceCloneError):
        vc.run_freevc_http(freevc_files["src"], freevc_files["ref"])


def test_url_read_fresh_each_call(freevc_files, monkeypatch):
    assert vc.get_freevc_url() == "https://freevc.example.test"
    freevc_files["url_file"].write_text("https://other.test")
    assert vc.get_freevc_url() == "https://other.test"
    freevc_files["url_file"].unlink()
    assert vc.get_freevc_url() == ""


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"ok": True, "model_loaded": True}, True),
        (200, {"ok": True, "model_loaded": False}, False),
        (503, {"error": "loading"}, False),
    ],
)
def test_health(freevc_files, monkeypatch, status, payload, expected):
    _mock(monkeypatch, lambda r: httpx.Response(status, json=payload))
    assert vc.freevc_health() is expected


def test_health_network_error(freevc_files, monkeypatch):
    def handler(r):
        raise httpx.ConnectTimeout("boom")

    _mock(monkeypatch, handler)
    assert vc.freevc_health() is False


def test_resolve_backend(freevc_files, monkeypatch):
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: True)
    assert vc.resolve_backend() == "freevc"
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: False)
    assert vc.resolve_backend() == "replicate"
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "freevc")
    assert vc.resolve_backend() == "freevc"
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "replicate")
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: True)
    assert vc.resolve_backend() == "replicate"
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "bogus")
    assert vc.resolve_backend() == "freevc"


@pytest.fixture
def pipeline_stubs(monkeypatch):
    calls = {"freevc_http": 0, "replicate": 0}
    monkeypatch.setattr(vc, "_convert_to_wav", lambda s, d, *a, **k: Path(d).write_bytes(b"RIFF"))
    monkeypatch.setattr(vc, "_convert_to_mp3", lambda s, d: Path(d).write_bytes(b"MP3"))

    def fake_dl(url, dest):
        Path(dest).write_bytes(b"RIFFrep")
        return Path(dest)

    monkeypatch.setattr(vc, "download_url_to_file", fake_dl)

    def fake_replicate(*a, **k):
        calls["replicate"] += 1
        return "https://replicate.delivery/x/out.wav"

    monkeypatch.setattr(vc, "run_freevc", fake_replicate)
    return calls


def _http_ok(calls):
    def f(src, ref, *, output_path, **k):
        calls["freevc_http"] += 1
        Path(output_path).write_bytes(b"RIFFfreevc")
        return str(output_path)

    return f


def _http_fail(calls):
    def f(*a, **k):
        calls["freevc_http"] += 1
        raise vc.VoiceCloneError("FreeVC falló (HTTP 500): x")

    return f


def test_pipeline_auto_uses_freevc_without_replicate_token(freevc_files, monkeypatch, pipeline_stubs):
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: True)
    monkeypatch.setattr(vc, "run_freevc_http", _http_ok(pipeline_stubs))
    out = vc.clone_voice_pipeline(
        freevc_files["src"], freevc_files["ref"], freevc_files["tmp"] / "o.mp3",
        api_token=None, backend="freevc",
    )
    assert out.read_bytes() == b"MP3"
    assert pipeline_stubs == {"freevc_http": 1, "replicate": 0}


def test_pipeline_auto_falls_back_on_freevc_failure(freevc_files, monkeypatch, pipeline_stubs):
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: True)
    monkeypatch.setattr(vc, "run_freevc_http", _http_fail(pipeline_stubs))
    vc.clone_voice_pipeline(
        freevc_files["src"], freevc_files["ref"], freevc_files["tmp"] / "o.mp3",
        api_token="r8_dummy", backend="freevc",
    )
    assert pipeline_stubs == {"freevc_http": 1, "replicate": 1}


def test_pipeline_explicit_freevc_no_fallback(freevc_files, monkeypatch, pipeline_stubs):
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "freevc")
    monkeypatch.setattr(vc, "run_freevc_http", _http_fail(pipeline_stubs))
    with pytest.raises(vc.VoiceCloneError):
        vc.clone_voice_pipeline(
            freevc_files["src"], freevc_files["ref"], freevc_files["tmp"] / "o.mp3",
            api_token="r8_dummy",
        )
    assert pipeline_stubs["replicate"] == 0


def test_pipeline_replicate_requires_token(freevc_files, monkeypatch, pipeline_stubs):
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "replicate")
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    with pytest.raises(vc.VoiceCloneError, match="REPLICATE_API_TOKEN"):
        vc.clone_voice_pipeline(
            freevc_files["src"], freevc_files["ref"], freevc_files["tmp"] / "o.mp3"
        )


def test_pipeline_auto_health_down_uses_replicate(freevc_files, monkeypatch, pipeline_stubs):
    monkeypatch.setattr(vc, "freevc_health", lambda timeout=3.0: False)
    vc.clone_voice_pipeline(
        freevc_files["src"], freevc_files["ref"], freevc_files["tmp"] / "o.mp3",
        api_token="r8_dummy",
    )
    assert pipeline_stubs == {"freevc_http": 0, "replicate": 1}


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    async def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("url.txt", "state"):
        (tmp_path / name).write_text("")
    monkeypatch.setenv("FREEVC_URL_FILE", str(tmp_path / "url.txt"))
    monkeypatch.setenv("FREEVC_STATE_FILE", str(tmp_path / "state"))
    monkeypatch.setenv("FREEVC_START_REQUEST_FILE", str(tmp_path / "start_request"))
    for value in (
        "VOICE_CLONE_BACKEND",
        "FREEVC_START_WAIT",
        "FREEVC_POLL_INTERVAL",
        "FREEVC_DOWN_GRACE",
    ):
        monkeypatch.delenv(value, raising=False)
    return tmp_path


def _run(ft, **kw):
    notes = []

    async def on_starting(progress):
        notes.append(progress)

    kw.setdefault("has_replicate_token", True)
    result = asyncio.run(
        vc.resolve_backend_ondemand(on_starting=on_starting, sleep=ft.sleep, clock=ft.clock, **kw)
    )
    return result, notes


def test_ready_direct(env, monkeypatch):
    monkeypatch.setattr(vc, "freevc_health", lambda: True)
    ft = FakeTime()
    assert _run(ft) == (vc.BACKEND_FREEVC, [])
    assert not (env / "start_request").exists() and ft.sleeps == []


def test_start_ok_after_polling(env, monkeypatch):
    (env / "state").write_text("starting\n")
    ft = FakeTime()
    monkeypatch.setattr(vc, "freevc_health", lambda: ft.now >= 60)
    result, notes = _run(ft)
    assert result == vc.BACKEND_FREEVC
    # One notice right away, then every FREEVC_PROGRESS_INTERVAL seconds.
    assert [n.elapsed for n in notes] == [0, 15, 30, 45]
    assert {n.state for n in notes} == {vc.FREEVC_STATE_STARTING}
    assert all(n.max_wait == vc.DEFAULT_FREEVC_START_WAIT for n in notes)
    assert (env / "start_request").exists()
    assert ft.now == 60 and set(ft.sleeps) == {5.0}


def test_progress_notifies_immediately_on_state_change(env, monkeypatch):
    (env / "state").write_text("down")
    ft = FakeTime()

    def health():
        # Flip the daemon to "starting" 5 s in, well before the 15 s interval.
        if ft.now >= 5:
            (env / "state").write_text("starting")
        return ft.now >= 60

    monkeypatch.setattr(vc, "freevc_health", health)
    result, notes = _run(ft)
    assert result == vc.BACKEND_FREEVC
    assert [n.state for n in notes[:2]] == [vc.FREEVC_STATE_DOWN, vc.FREEVC_STATE_STARTING]
    assert notes[1].elapsed == 5


def test_format_progress_message_shows_elapsed_and_state():
    text = vc.format_freevc_start_progress(
        vc.FreevcStartProgress(state=vc.FREEVC_STATE_STARTING, elapsed=45, max_wait=180)
    )
    assert text.startswith(vc.FREEVC_STARTING_MESSAGE)
    assert "45s / 180s" in text
    assert "cargando el modelo" in text
    assert "▰" in text and "▱" in text


def test_format_progress_bar_reaches_full_at_timeout():
    text = vc.format_freevc_start_progress(
        vc.FreevcStartProgress(state="", elapsed=180, max_wait=180)
    )
    assert "▱" not in text  # all segments filled
    assert "esperando respuesta" in text


def test_timeout_falls_back_to_replicate(env, monkeypatch):
    (env / "state").write_text("starting")
    monkeypatch.setattr(vc, "freevc_health", lambda: False)
    ft = FakeTime()
    result, notes = _run(ft)
    assert result == vc.BACKEND_REPLICATE and notes
    assert ft.now == vc.DEFAULT_FREEVC_START_WAIT


def test_cooldown_goes_to_replicate_immediately(env, monkeypatch):
    (env / "state").write_text("cooldown")
    monkeypatch.setattr(vc, "freevc_health", lambda: False)
    ft = FakeTime()
    assert _run(ft) == (vc.BACKEND_REPLICATE, [])
    assert ft.sleeps == []


def test_down_gets_grace_then_replicate(env, monkeypatch):
    (env / "state").write_text("down")
    monkeypatch.setattr(vc, "freevc_health", lambda: False)
    ft = FakeTime()
    result, _ = _run(ft)
    assert result == vc.BACKEND_REPLICATE and ft.now == 15


def test_explicit_freevc_waits_and_never_falls_back(env, monkeypatch):
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "freevc")
    monkeypatch.setenv("FREEVC_START_WAIT", "30")
    (env / "state").write_text("down")
    monkeypatch.setattr(vc, "freevc_health", lambda: False)
    ft = FakeTime()
    result, notes = _run(ft)
    assert result == vc.BACKEND_FREEVC and notes and ft.now == 30


def test_explicit_freevc_becomes_ready(env, monkeypatch):
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "freevc")
    (env / "state").write_text("starting")
    ft = FakeTime()
    monkeypatch.setattr(vc, "freevc_health", lambda: ft.now >= 10)
    assert _run(ft, has_replicate_token=False)[0] == vc.BACKEND_FREEVC


def test_replicate_configured_skips_everything(env, monkeypatch):
    monkeypatch.setenv("VOICE_CLONE_BACKEND", "replicate")
    monkeypatch.setattr(vc, "freevc_health", lambda: pytest.fail("no health"))
    assert _run(FakeTime())[0] == vc.BACKEND_REPLICATE
    assert not (env / "start_request").exists()

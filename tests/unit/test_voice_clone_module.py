"""Unit tests for bot.voice_clone helpers (no live Replicate calls)."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bot.voice_clone import (
    VoiceCloneError,
    FREEVC_MODEL,
    FREEVC_MODEL_TYPE,
    CLONE_EQ_FILTER,
    CLONE_EDGE_TRIM_FILTER,
    CLONE_EDGE_TRIM_MS,
    _convert_to_wav,
    has_reference,
    save_reference,
    get_user_ref_path,
    get_voice_refs_root,
    clone_voice_pipeline,
    run_freevc,
    apply_eq_and_convert_to_voice_note,
)


class TestReferenceManagement:
    def test_has_reference_false_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert has_reference(99) is False

    def test_save_reference_writes_mp3(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        src = tmp_path / "in.wav"
        src.write_bytes(b"fake")

        with patch("bot.voice_clone._convert_to_mp3") as convert:
            def _fake_convert(s, d):
                Path(d).parent.mkdir(parents=True, exist_ok=True)
                Path(d).write_bytes(b"mp3data")

            convert.side_effect = _fake_convert
            dest = save_reference(7, src)

        assert dest == get_user_ref_path(7)
        assert dest.is_file()
        assert has_reference(7) is True


class TestClonePipelineGating:
    def test_missing_token_raises_spanish_error(self, tmp_path):
        src = tmp_path / "src.oga"
        ref = tmp_path / "ref.mp3"
        out = tmp_path / "out.mp3"
        src.write_bytes(b"a")
        ref.write_bytes(b"b")

        # Force Replicate so a live/local FreeVC server cannot change the path.
        with patch.dict("os.environ", {"VOICE_CLONE_BACKEND": "replicate"}):
            import os
            os.environ.pop("REPLICATE_API_TOKEN", None)
            with pytest.raises(VoiceCloneError, match="REPLICATE_API_TOKEN"):
                clone_voice_pipeline(src, ref, out, api_token=None)


class TestConvertToWav:
    def test_limits_reference_duration(self, tmp_path):
        src = tmp_path / "in.mp3"
        src.write_bytes(b"x")
        dest = tmp_path / "out.wav"
        with patch("bot.voice_clone.subprocess.run") as run:
            run.return_value.returncode = 0
            _convert_to_wav(src, dest, "loudnorm", max_seconds=10)
        cmd = run.call_args.args[0]
        assert "-t" in cmd
        assert cmd[cmd.index("-t") + 1] == "10.000"


class TestFreeVCPipeline:
    def test_clone_pipeline_calls_freevc_only(self, tmp_path):
        src = tmp_path / "src.oga"
        ref = tmp_path / "ref.mp3"
        out = tmp_path / "out.mp3"
        src.write_bytes(b"a")
        ref.write_bytes(b"b")

        def fake_wav(s, d, *a, **k):
            Path(d).write_bytes(b"RIFF")

        with patch("bot.voice_clone._convert_to_wav", side_effect=fake_wav), patch(
            "bot.voice_clone.run_freevc", return_value="https://example.com/out.wav"
        ) as freevc, patch(
            "bot.voice_clone.download_url_to_file"
        ) as download, patch(
            "bot.voice_clone.ensure_mp3"
        ) as ensure:
            def _dl(url, dest):
                Path(dest).write_bytes(b"raw")
                return Path(dest)

            def _mp3(s, d):
                Path(d).write_bytes(b"mp3")
                return Path(d)

            download.side_effect = _dl
            ensure.side_effect = _mp3

            result = clone_voice_pipeline(
                src, ref, out, api_token="r8_test", correlation_id="cid1"
            )

        assert result == out
        freevc.assert_called_once()
        kwargs = freevc.call_args.kwargs
        assert kwargs["model_type"] == FREEVC_MODEL_TYPE
        assert kwargs["api_token"] == "r8_test"
        assert kwargs["correlation_id"] == "cid1"

    def test_run_freevc_passes_pinned_model_and_inputs(self, tmp_path):
        src = tmp_path / "src.wav"
        ref = tmp_path / "ref.wav"
        src.write_bytes(b"src")
        ref.write_bytes(b"ref")

        mock_replicate = MagicMock()
        mock_replicate.run.return_value = "https://example.com/converted.wav"

        with patch.dict("sys.modules", {"replicate": mock_replicate}), patch(
            "bot.voice_clone._open_audio_for_replicate",
            side_effect=lambda p: open(p, "rb"),
        ):
            url = run_freevc(src, ref, api_token="r8_test", correlation_id="x")

        assert url == "https://example.com/converted.wav"
        mock_replicate.run.assert_called_once()
        model_arg = mock_replicate.run.call_args.args[0]
        assert model_arg == FREEVC_MODEL
        assert ":" in model_arg
        inputs = mock_replicate.run.call_args.kwargs["input"]
        assert inputs["model_type"] == "FreeVC (24kHz)"
        assert "source_audio" in inputs
        assert "reference_audio" in inputs


class TestVoiceRefsDirEnv:
    def test_voice_refs_dir_env_overrides_default(self, tmp_path, monkeypatch):
        root = tmp_path / "persistent" / "voice_refs"
        monkeypatch.setenv("VOICE_REFS_DIR", str(root))
        from bot.voice_clone import get_voice_refs_root, get_user_ref_path

        assert get_voice_refs_root() == root
        assert get_user_ref_path(42) == root / "42" / "reference.mp3"


class TestCloneEqVoiceNote:
    def test_eq_filter_documents_body_chain(self):
        assert "highpass=f=70" in CLONE_EQ_FILTER
        assert "lowshelf=f=130" in CLONE_EQ_FILTER
        assert "g=3.5" in CLONE_EQ_FILTER
        # Tame the boxy FreeVC midrange and add gentle presence.
        assert "equalizer=f=400" in CLONE_EQ_FILTER
        assert "equalizer=f=2800" in CLONE_EQ_FILTER
        assert "equalizer=f=5000" in CLONE_EQ_FILTER
        assert "alimiter=limit=0.89" in CLONE_EQ_FILTER
        # Compensate the limiter lookahead so the edge trim lands on the click.
        assert "latency=1" in CLONE_EQ_FILTER

    def test_edge_trim_cuts_both_ends(self):
        assert CLONE_EDGE_TRIM_MS == 5
        # One cut at the start and one at the end (after reversing twice).
        assert CLONE_EDGE_TRIM_FILTER.count("atrim=start=0.005") == 2
        assert CLONE_EDGE_TRIM_FILTER.count("areverse") == 2
        # atrim works on timestamps: reset PTS so the second cut is effective.
        assert CLONE_EDGE_TRIM_FILTER.count("asetpts=PTS-STARTPTS") == 2

    def test_apply_eq_and_convert_invokes_ffmpeg(self, tmp_path):
        src = tmp_path / "clone.mp3"
        dest = tmp_path / "clone.ogg"
        src.write_bytes(b"mp3")

        with patch("bot.voice_clone.shutil.which", return_value="/usr/bin/ffmpeg"), patch(
            "bot.voice_clone.subprocess.run"
        ) as run:
            run.return_value = MagicMock(returncode=0, stderr="")

            def _touch(*args, **kwargs):
                dest.write_bytes(b"OggS")
                return MagicMock(returncode=0, stderr="")

            run.side_effect = _touch
            result = apply_eq_and_convert_to_voice_note(src, dest)

        assert result == dest
        assert dest.is_file()
        cmd = run.call_args.args[0]
        assert cmd[0] == "ffmpeg"
        assert any(CLONE_EQ_FILTER in part for part in cmd if isinstance(part, str))
        assert "loudnorm=I=-16:TP=-1.5:LRA=11" in " ".join(cmd)
        joined = " ".join(cmd)
        assert CLONE_EDGE_TRIM_FILTER in joined
        # The trim is the delivery step after the EQ/normalization chain.
        assert joined.index("loudnorm=I=-16") < joined.index("atrim=start=0.005")
        assert "libopus" in cmd
        assert str(dest) in cmd

    def test_apply_eq_includes_room_tone(self, tmp_path, monkeypatch):
        src = tmp_path / "clone.mp3"
        dest = tmp_path / "clone.ogg"
        src.write_bytes(b"mp3")
        monkeypatch.setenv("VOICE_ROOM_TONE_ENABLED", "true")
        monkeypatch.setenv("VOICE_ROOM_TONE_DB", "-65")
        monkeypatch.setenv("VOICE_ROOM_TONE_COLOR", "brown")

        with patch("bot.voice_clone.shutil.which", return_value="/usr/bin/ffmpeg"), patch(
            "bot.voice_clone.subprocess.run"
        ) as run:
            def _touch(*args, **kwargs):
                dest.write_bytes(b"OggS")
                return MagicMock(returncode=0, stderr="")

            run.side_effect = _touch
            apply_eq_and_convert_to_voice_note(src, dest)

        cmd = run.call_args.args[0]
        joined = " ".join(cmd)
        assert "anoisesrc=color=brown" in joined
        assert "amix=inputs=2" in joined
        assert "loudnorm=I=-16:TP=-1.5:LRA=11" in joined
        assert CLONE_EDGE_TRIM_FILTER in joined
        assert "-filter_complex" in cmd

    def test_apply_eq_without_room_tone(self, tmp_path, monkeypatch):
        src = tmp_path / "clone.mp3"
        dest = tmp_path / "clone.ogg"
        src.write_bytes(b"mp3")
        monkeypatch.setenv("VOICE_ROOM_TONE_ENABLED", "false")

        with patch("bot.voice_clone.shutil.which", return_value="/usr/bin/ffmpeg"), patch(
            "bot.voice_clone.subprocess.run"
        ) as run:
            def _touch(*args, **kwargs):
                dest.write_bytes(b"OggS")
                return MagicMock(returncode=0, stderr="")

            run.side_effect = _touch
            apply_eq_and_convert_to_voice_note(src, dest)

        cmd = run.call_args.args[0]
        assert "-af" in cmd
        assert "anoisesrc" not in " ".join(cmd)

    def test_apply_eq_raises_on_ffmpeg_failure(self, tmp_path):
        src = tmp_path / "clone.mp3"
        dest = tmp_path / "clone.ogg"
        src.write_bytes(b"mp3")

        with patch("bot.voice_clone.shutil.which", return_value="/usr/bin/ffmpeg"), patch(
            "bot.voice_clone.subprocess.run",
            return_value=MagicMock(returncode=1, stderr="boom"),
        ):
            with pytest.raises(VoiceCloneError, match="ecualizar"):
                apply_eq_and_convert_to_voice_note(src, dest)


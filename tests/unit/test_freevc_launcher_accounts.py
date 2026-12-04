"""Tests for the account helpers in scripts/arrancar_freevc.sh.

The launcher isolates the voice cloner's OAuth token in its own keyring
(XDG_DATA_HOME) and gives colab-cli its own HOME, so changing that account never
reads or deletes ComfyUI's legacy token. These tests exercise the shell entry
points with a fake `colab` binary and a fake keyring.
"""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "arrancar_freevc.sh"
STOP_SCRIPT = SCRIPT.with_name("parar_freevc.sh")

VALID_TOKEN = json.dumps(
    {
        "token": "access",
        "refresh_token": "refresh",
        "client_id": "client",
        "client_secret": "secret",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
)


def test_exec_sends_the_local_launcher_file():
    """``colab exec -f`` reads the file locally; a /content path never exists."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert '-f "$REPO_DIR/scripts/freevc_colab_start.py"' in text
    assert "-f /content/freevc_colab_start.py" not in text


def test_launcher_prefers_tailscale_with_cloudflare_fallback():
    """The free Colab plan rejects SSH (403): Tailscale first, CF as fallback."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert "SERVE_URL" in text
    assert "TUNNEL_URL" in text
    assert "ts_authkey" in text
    assert "ssh --proxy-mode" not in text
    assert "LOCAL_PORT" not in text


def test_colab_start_wires_tailscale_serve():
    text = (SCRIPT.parent / "freevc_colab_start.py").read_text(encoding="utf-8")
    assert "def start_tailscale" in text
    assert "tailscale" in text and "serve" in text
    assert "SERVE_URL=" in text
    assert "TUNNEL_URL=" in text


def test_gpu_defaults_to_free_t4_with_one_fallback():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'GPU_PRIMARY="${FREEVC_GPU:-T4}"' in text
    assert 'GPU_FALLBACK="${FREEVC_GPU_FALLBACK:-T4}"' in text
    assert 'crear_sesion "$GPU_PRIMARY"' in text
    assert 'crear_sesion "$GPU_FALLBACK"' in text


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture()
def entorno(tmp_path):
    base = tmp_path / "freevc-colab"
    log = tmp_path / "colab.log"
    legacy = tmp_path / "token.json"
    keyring_state = tmp_path / "keyring-state"

    fake_colab = tmp_path / "colab"
    _write_executable(
        fake_colab,
        f"""#!/usr/bin/env bash
printf 'HOME=%s\\n' "${{HOME:-}}" >> "{log}"
printf 'XDG_DATA_HOME=%s\\n' "${{XDG_DATA_HOME:-}}" >> "{log}"
printf 'ARGS=%s\\n' "$*" >> "{log}"
case "$*" in
  *whoami*) printf 'Email:         clonador@example.com\\nExpires in:    59m\\n' ;;
  *sessions*) printf '[freevc] https://example.invalid | Hardware: T4\\n' ;;
esac
if [[ "$*" == *"--auth oauth2 sessions"* ]]; then
  if [ "${{FAKE_REQUIRE_CLEAR:-0}}" = "1" ] && [ -e "{keyring_state}" ]; then
    echo "ERROR: el token anterior seguía en el llavero" >&2
    exit 9
  fi
  if [ -n "${{FAKE_SAVE_TOKEN:-}}" ]; then
    printf '%s' "$FAKE_SAVE_TOKEN" > "{keyring_state}"
  fi
fi
exit 0
""",
    )

    fake_python = tmp_path / "python"
    fake_python.write_text(
        f"""#!{sys.executable}
import os
import sys
import types


class FakeKeyring(types.ModuleType):
    def get_password(self, service, user):
        try:
            with open(os.environ["FAKE_KEYRING_STATE"], encoding="utf-8") as fh:
                return fh.read() or None
        except FileNotFoundError:
            return None

    def delete_password(self, service, user):
        if os.environ.get("FAKE_FAIL_DELETE") == "1":
            raise OSError("cannot delete")
        try:
            os.remove(os.environ["FAKE_KEYRING_STATE"])
        except FileNotFoundError:
            raise KeyError("no token")


sys.modules["keyring"] = FakeKeyring("keyring")
exec(compile(sys.stdin.read(), "<keyring-check>", "exec"), {{"__name__": "__main__"}})
""",
        encoding="utf-8",
    )
    fake_python.chmod(fake_python.stat().st_mode | stat.S_IXUSR)

    def set_token(value):
        if value is None:
            keyring_state.unlink(missing_ok=True)
        else:
            keyring_state.write_text(value, encoding="utf-8")

    def run_file(script, *args, save_token="", fail_delete=False, require_clear=False):
        env = os.environ.copy()
        env.update(
            {
                "FREEVC_BASE_DIR": str(base),
                "FREEVC_COLAB_BIN": str(fake_colab),
                "FREEVC_COLAB_PY": str(fake_python),
                "FAKE_KEYRING_STATE": str(keyring_state),
                "FAKE_SAVE_TOKEN": save_token,
                "FAKE_FAIL_DELETE": "1" if fail_delete else "0",
                "FAKE_REQUIRE_CLEAR": "1" if require_clear else "0",
            }
        )
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    def run(*args, **kwargs):
        return run_file(SCRIPT, *args, **kwargs)

    def run_stop(*args, **kwargs):
        return run_file(STOP_SCRIPT, *args, **kwargs)

    return run, run_stop, base, log, legacy, set_token


def _assert_no_real_home(invocaciones: str) -> None:
    assert f"HOME={os.environ['HOME']}\n" not in invocaciones


def test_help_documents_account_commands(entorno):
    run, _run_stop, _base, log, _legacy, _set_token = entorno

    result = run("--help")

    assert result.returncode == 0
    assert "login" in result.stdout
    assert "whoami" in result.stdout
    assert not log.exists()


def test_whoami_uses_isolated_keyring_and_home(entorno):
    run, _run_stop, base, log, _legacy, set_token = entorno
    set_token(VALID_TOKEN)

    result = run("whoami")

    assert result.returncode == 0
    invocaciones = log.read_text(encoding="utf-8")
    assert f"XDG_DATA_HOME={base}/.colab-keyring" in invocaciones
    assert f"HOME={base}/.colab-home" in invocaciones
    _assert_no_real_home(invocaciones)
    assert f"--config {base}/sessions.json whoami" in invocaciones
    assert "clonador@example.com" in result.stdout


def test_whoami_without_account_asks_for_login(entorno):
    run, _run_stop, _base, log, _legacy, _set_token = entorno

    result = run("whoami")

    assert result.returncode == 1
    assert "login" in result.stdout
    assert not log.exists()


def test_whoami_rejects_corrupt_token(entorno):
    run, _run_stop, _base, log, _legacy, set_token = entorno
    set_token('{"refresh_token": "only-this"}')

    result = run("whoami")

    assert result.returncode == 1
    assert "login" in result.stdout
    assert not log.exists()


def test_login_clears_isolated_token_and_preserves_comfy_legacy(entorno):
    run, _run_stop, base, log, legacy, set_token = entorno
    set_token(VALID_TOKEN)
    legacy.write_text('{"comfy": true}', encoding="utf-8")

    result = run("login", save_token=VALID_TOKEN, require_clear=True)

    assert result.returncode == 0
    invocaciones = log.read_text(encoding="utf-8")
    assert "stop -s freevc" in invocaciones
    assert "--auth oauth2 sessions" in invocaciones
    assert f"HOME={base}/.colab-home" in invocaciones
    _assert_no_real_home(invocaciones)
    # El token.json heredado de ComfyUI no se toca ni se mueve.
    assert legacy.read_text(encoding="utf-8") == '{"comfy": true}'
    assert not list(base.glob("legacy-token.*"))


def test_login_fails_loudly_if_token_cannot_be_cleared(entorno):
    run, _run_stop, _base, log, _legacy, set_token = entorno
    set_token(VALID_TOKEN)

    result = run("login", fail_delete=True)

    assert result.returncode == 1
    assert "No se pudo borrar" in result.stdout
    assert "--auth oauth2 sessions" not in log.read_text(encoding="utf-8")


def test_unknown_subcommand_does_not_launch(entorno):
    run, _run_stop, _base, log, _legacy, set_token = entorno
    set_token(VALID_TOKEN)

    result = run("stauts")

    assert result.returncode == 2
    assert "Opción desconocida" in result.stdout
    assert not log.exists()


def test_launch_without_account_refuses_before_touching_colab(entorno):
    run, _run_stop, _base, log, _legacy, _set_token = entorno

    result = run()

    assert result.returncode == 1
    assert "login" in result.stdout
    assert not log.exists()


def test_stop_uses_isolated_home(entorno):
    _run, run_stop, base, log, _legacy, _set_token = entorno

    result = run_stop()

    assert result.returncode == 0
    invocaciones = log.read_text(encoding="utf-8")
    assert f"XDG_DATA_HOME={base}/.colab-keyring" in invocaciones
    assert f"HOME={base}/.colab-home" in invocaciones
    assert "stop -s freevc" in invocaciones
    _assert_no_real_home(invocaciones)
    assert (base / "state").read_text(encoding="utf-8").strip() == "down"

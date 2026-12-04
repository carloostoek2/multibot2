"""Start the FreeVC HTTP server inside a Colab session and wait for /health.

Run with `colab exec -s freevc -f ... --env FREEVC_API_KEY=...`. The server is
started as a child process, so it keeps running after this script returns.
"""
import os
import re
import subprocess
import sys
import time
import urllib.request

KEY = os.environ.get("FREEVC_API_KEY", "")
LOG = "/content/freevc_server.log"
HEALTH = "http://127.0.0.1:8000/health"
TUNNEL_BIN = "/content/cloudflared"
TUNNEL_LOG = "/content/cloudflared.log"
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

print("== install ==", flush=True)
subprocess.run(
    "pip install -q fastapi uvicorn python-multipart huggingface_hub "
    "librosa soundfile scipy transformers webrtcvad",
    shell=True,
    check=True,
)

env = dict(
    os.environ,
    FREEVC_API_KEY=KEY,
    FREEVC_REPO_DIR="/content/freevc",
    FREEVC_PORT="8000",
    HF_HUB_DISABLE_TELEMETRY="1",
)
with open(LOG, "w") as log:
    proc = subprocess.Popen(
        [sys.executable, "/content/freevc_server.py"],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

for _ in range(120):
    if proc.poll() is not None:
        print(open(LOG, errors="replace").read()[-3000:], flush=True)
        sys.exit(1)
    try:
        request = urllib.request.Request(HEALTH, headers={"X-API-Key": KEY})
        with urllib.request.urlopen(request, timeout=3) as response:
            if response.status == 200:
                print("READY", flush=True)
                break
    except Exception:
        pass
    time.sleep(5)
else:
    print(open(LOG, errors="replace").read()[-3000:], flush=True)
    sys.exit(1)


def start_tunnel() -> str | None:
    """Expose the local server through a Cloudflare quick tunnel.

    Colab free rejects the colab-cli SSH endpoint (HTTP 403), so the tunnel is
    the only way to reach the server from the bot. The URL is random and
    ephemeral; /convert still requires the API key.
    """
    if not os.path.exists(TUNNEL_BIN):
        subprocess.run(
            [
                "curl",
                "-fsSL",
                "-o",
                TUNNEL_BIN,
                "https://github.com/cloudflare/cloudflared/releases/latest/download/"
                "cloudflared-linux-amd64",
            ],
            check=True,
        )
        os.chmod(TUNNEL_BIN, 0o755)
    subprocess.run(["pkill", "-f", "cloudflared tunnel --url"], check=False)
    with open(TUNNEL_LOG, "w") as log:
        subprocess.Popen(
            [TUNNEL_BIN, "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate"],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    for _ in range(90):
        time.sleep(2)
        try:
            text = open(TUNNEL_LOG, errors="replace").read()
        except FileNotFoundError:
            continue
        match = TUNNEL_URL_RE.search(text)
        if match:
            return match.group(0)
    return None


url = start_tunnel()
if not url:
    print(open(TUNNEL_LOG, errors="replace").read()[-3000:], flush=True)
    sys.exit(1)
print(f"TUNNEL_URL={url}", flush=True)
sys.exit(0)

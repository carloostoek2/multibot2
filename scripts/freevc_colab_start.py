"""Start the FreeVC HTTP server inside a Colab session and wait for /health.

Run with `colab exec -s freevc -f ... --env FREEVC_API_KEY=...`. The server is
started as a child process, so it keeps running after this script returns.
"""
import os
import subprocess
import sys
import time
import urllib.request

KEY = os.environ.get("FREEVC_API_KEY", "")
LOG = "/content/freevc_server.log"
HEALTH = "http://127.0.0.1:8000/health"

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
                sys.exit(0)
    except Exception:
        pass
    time.sleep(5)

print(open(LOG, errors="replace").read()[-3000:], flush=True)
sys.exit(1)

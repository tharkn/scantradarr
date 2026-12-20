# Built by GitHub Actions (.github/workflows/ci.yml). By hand:
# NAS image:   podman build --platform linux/amd64 -t scantradarr .
# Mac test:    podman build --platform linux/arm64 --build-arg ORT="onnxruntime==1.26.0" -t scantradarr:cpu .
FROM python:3.13-slim-trixie

ARG TARGETARCH
ARG CLAUDE_VERSION=2.1.352
# 1.26 is the last ONNX Runtime built for CUDA 12; 1.27+ needs driver 580 or newer.
ARG ORT="onnxruntime-gpu[cuda,cudnn]==1.26.0"

COPY requirements.txt /tmp/
RUN pip install --no-cache-dir "$ORT" -r /tmp/requirements.txt

WORKDIR /app
COPY get_models.py ./
RUN python get_models.py && mv models/rapidocr/* /usr/local/lib/python3.13/site-packages/rapidocr/models/

# Claude Code, checked against the published checksum.
RUN python - "$CLAUDE_VERSION" "$TARGETARCH" <<'PY'
import hashlib, json, os, sys, urllib.request
base = f"https://downloads.claude.ai/claude-code-releases/{sys.argv[1]}"
platform = {"amd64": "linux-x64", "arm64": "linux-arm64"}[sys.argv[2]]
wanted = json.load(urllib.request.urlopen(f"{base}/manifest.json"))["platforms"][platform]["checksum"]
data = urllib.request.urlopen(f"{base}/{platform}/claude").read()
assert hashlib.sha256(data).hexdigest() == wanted, "Claude Code checksum mismatch"
with open("/usr/local/bin/claude", "wb") as f:
    f.write(data)
os.chmod("/usr/local/bin/claude", 0o755)
PY

COPY fonts/ fonts/
COPY languages.py translate.py web.py ./
COPY static/ static/
# Fails the build if something is missing.
RUN SCANTRADARR_NO_LOGIN=1 SCANTRADARR_DATA=/tmp/check SCANTRADARR_LIBRARY=/tmp SCANTRADARR_OUT=/tmp python -c "import web" \
    && claude --version && rm -rf /tmp/check __pycache__

# /library: English files (read only). /out: translated files. /data: glossaries, cache, queue.
ENV SCANTRADARR_DATA=/data SCANTRADARR_LIBRARY=/library SCANTRADARR_OUT=/out HOME=/tmp DISABLE_AUTOUPDATER=1 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
# One process only: the queue lives in it. For the command line: python /app/translate.py
CMD ["uvicorn", "web:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

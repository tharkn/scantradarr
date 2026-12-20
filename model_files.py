"""The models: too big for git, downloaded the first time they are needed, each checked against its SHA-256.

They are public files on the project's bucket, under the names below. First published at:
  detector.onnx   https://huggingface.co/ogkalu/comic-text-and-bubble-detector (detector-v4-s_int8.onnx)
  lama.onnx       https://huggingface.co/ogkalu/lama-manga-onnx-dynamic (lama-manga-dynamic.onnx)
  textmask.onnx   https://github.com/zyddnys/manga-image-translator, release beta-0.3 (comictextdetector.pt.onnx)
  rapidocr/...    https://www.modelscope.cn/models/RapidAI/RapidOCR, v3.10.0"""

import hashlib
import os
import urllib.request
from pathlib import Path

ADDRESS = "https://scantradarr.s3.fr-par.scw.cloud"
READER = "rapidocr/en_PP-OCRv5_rec_mobile.onnx"
MODELS = {
    "detector.onnx": "5fe9e4f576e49d4e7e8b0e029d6d3cdc252abd4694113e1cae120e62c931ea79",
    "lama.onnx": "de31ffa5ba26916b8ea35319f6c12151ff9654d4261bccf0583a69bb095315f9",
    "textmask.onnx": "1a86ace74961413cbd650002e7bb4dcec4980ffa21b2f19b86933372071d718f",
    READER: "c3461add59bb4323ecba96a492ab75e06dda42467c9e3d0c18db5d1d21924be8",
}


class Unavailable(Exception):
    pass


def ask(address, name, method="GET"):
    request = urllib.request.Request(f"{address}/{name}", method=method, headers={"User-Agent": "scantradarr"})
    return urllib.request.urlopen(request, timeout=30)


def fetch(name, folder, tick=lambda done, total: None):
    """Path of a model under folder, downloaded if it is missing or is not the right file."""
    path, wanted = folder / name, MODELS[name]
    if path.exists():
        with open(path, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == wanted:
                return path
    address = os.environ.get("SCANTRADARR_MODELS_URL") or ADDRESS
    path.parent.mkdir(parents=True, exist_ok=True)
    part, digest, done = path.with_name(f"{path.name}.{os.getpid()}.part"), hashlib.sha256(), 0
    try:
        with ask(address, name) as reply, open(part, "wb") as f:
            total = int(reply.headers.get("Content-Length") or 0)
            while chunk := reply.read(4 << 20):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                tick(done >> 20, total >> 20)
        if digest.hexdigest() != wanted:
            raise Unavailable(f"{address}/{name} is not the file the app expects. Check the models address in Settings.")
        part.replace(path)
    except (OSError, ValueError) as error:
        raise Unavailable(f"Could not download {address}/{name} ({error}). Check the models address in Settings.") from error
    finally:
        part.unlink(missing_ok=True)
    return path

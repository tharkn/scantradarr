"""Download the model files that are too big for git, each checked against its SHA-256.
Run: python get_models.py   (files already there and correct are kept)"""

import hashlib
import urllib.request
from pathlib import Path

HF = "https://huggingface.co/ogkalu"
MODELS = {  # file under models/: (address, SHA-256)
    "detector.onnx": (
        f"{HF}/comic-text-and-bubble-detector/resolve/16e8a622f91fabc6b5b65c96d32d1183f8843546/detector-v4-s_int8.onnx",
        "5fe9e4f576e49d4e7e8b0e029d6d3cdc252abd4694113e1cae120e62c931ea79"),
    "lama.onnx": (
        f"{HF}/lama-manga-onnx-dynamic/resolve/ee4ed4a8447b6730fc41d34f90876b6c48af925a/lama-manga-dynamic.onnx",
        "de31ffa5ba26916b8ea35319f6c12151ff9654d4261bccf0583a69bb095315f9"),
    "textmask.onnx": (
        "https://github.com/zyddnys/manga-image-translator/releases/download/beta-0.3/comictextdetector.pt.onnx",
        "1a86ace74961413cbd650002e7bb4dcec4980ffa21b2f19b86933372071d718f"),
    "rapidocr/en_PP-OCRv5_rec_mobile.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5/rec/en_PP-OCRv5_rec_mobile.onnx",
        "c3461add59bb4323ecba96a492ab75e06dda42467c9e3d0c18db5d1d21924be8"),
}


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main():
    for name, (url, wanted) in MODELS.items():
        path = Path(__file__).resolve().parent / "models" / name
        if path.exists() and sha256(path) == wanted:
            print(f"{name}: already there")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        request = urllib.request.Request(url, headers={"User-Agent": "get-models/1.0"})
        with urllib.request.urlopen(request, timeout=60) as reply, open(part, "wb") as f:
            while chunk := reply.read(1 << 20):
                f.write(chunk)
        if sha256(part) != wanted:
            part.unlink()
            raise SystemExit(f"{name}: wrong checksum, file refused ({url})")
        part.replace(path)
        print(f"{name}: downloaded")


if __name__ == "__main__":
    main()

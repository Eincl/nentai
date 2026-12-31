"""Download the OCR models at image build time, pinned by revision and sha256."""

import hashlib
import sys
import urllib.request
from pathlib import Path

MIT = "https://github.com/zyddnys/manga-image-translator/releases/download/beta-0.3"
HF = "https://huggingface.co/kha-white/manga-ocr-base/resolve"
MAIN = "aa6573bd10b0d446cbf622e29c3e084914df9741"
SAFETENSORS = "82c77fb84369e0fce0d6e8f0ad96fa82646d0346"  # refs/pr/4: same weights as safetensors
FILES = [
    (
        f"{MIT}/comictextdetector.pt.onnx",
        "comictextdetector.pt.onnx",
        "1a86ace74961413cbd650002e7bb4dcec4980ffa21b2f19b86933372071d718f",
    ),
    (
        f"{HF}/{MAIN}/config.json",
        "manga-ocr-base/config.json",
        "8c0e395de8fa699daaac21aee33a4ba9bd1309cfbff03147813d2a025f39f349",
    ),
    (
        f"{HF}/{MAIN}/preprocessor_config.json",
        "manga-ocr-base/preprocessor_config.json",
        "af4eb4d79cf61b47010fc0bc9352ee967579c417423b4917188d809b7e048948",
    ),
    (
        f"{HF}/{MAIN}/vocab.txt",
        "manga-ocr-base/vocab.txt",
        "344fbb6b8bf18c57839e924e2c9365434697e0227fac00b88bb4899b78aa594d",
    ),
    (
        f"{HF}/{SAFETENSORS}/model.safetensors",
        "manga-ocr-base/model.safetensors",
        "218bc3b6f1bce855a8d6eb86150de1f0407115627e68729ab36a6e4f33480ad9",
    ),
]


def main() -> None:
    root = Path(sys.argv[1])
    for url, name, sha in FILES:
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=120) as r, dest.open("wb") as f:
            while chunk := r.read(1 << 20):
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != sha:
            raise SystemExit(f"{name}: sha256 mismatch")
        print(f"{name}: {dest.stat().st_size} bytes ok")


if __name__ == "__main__":
    main()

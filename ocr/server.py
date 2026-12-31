# Text detection uses comic-text-detector (https://github.com/dmMaze/comic-text-detector, GPL-3.0)
# and recognition uses the manga-ocr model (https://github.com/kha-white/manga-ocr, Apache-2.0).
# See ../NOTICE.
"""nentai-ocr: finds text blocks on a manga page and reads them.

Internal sidecar for nentai. POST /ocr with the page image bytes; the reply lists text blocks in
reading order (right-to-left rows, top to bottom) with their pixel boxes. One page is processed at a
time; /healthz answers while a page is in progress."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import cv2
import jaconv
import numpy as np
import onnxruntime as ort
import torch
from PIL import Image
from transformers import GenerationMixin, VisionEncoderDecoderModel, ViTImageProcessor

log = logging.getLogger("nentai-ocr")

MODELS = Path(os.environ.get("OCR_MODELS", "/models"))
THREADS = int(os.environ.get("OCR_THREADS", "2"))
MAX_BODY = 25 * 1024 * 1024
DETECT_SIZE = 1024
SCORE_MIN = 0.4
NMS_IOU = 0.35
MIN_SIDE = 8
SPECIAL_TOKENS = 5  # [PAD] [UNK] [CLS] [SEP] [MASK]


class OcrModel(VisionEncoderDecoderModel, GenerationMixin):
    pass


class Engine:
    def __init__(self, root: Path) -> None:
        torch.set_num_threads(THREADS)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = THREADS
        self.detector = ort.InferenceSession(
            str(root / "comictextdetector.pt.onnx"), opts, providers=["CPUExecutionProvider"]
        )
        self.detector_input = self.detector.get_inputs()[0].name
        reader = root / "manga-ocr-base"
        self.processor = ViTImageProcessor.from_pretrained(reader)
        self.model = OcrModel.from_pretrained(reader).eval()
        self.vocab = (reader / "vocab.txt").read_text(encoding="utf-8").splitlines()
        self.lock = threading.Lock()

    def detect(self, img: np.ndarray) -> list[tuple[int, int, int, int, float]]:
        h, w = img.shape[:2]
        r = DETECT_SIZE / max(h, w)
        nh, nw = round(h * r), round(w * r)
        canvas = np.full((DETECT_SIZE, DETECT_SIZE, 3), 114, np.uint8)
        canvas[:nh, :nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        x = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255.0  # RGB, NCHW
        blk = self.detector.run(None, {self.detector_input: x})[0][0]
        score = blk[:, 4] * blk[:, 5:].max(1)
        keep = score > SCORE_MIN
        blk, score = blk[keep], score[keep]
        if not len(blk):
            return []
        boxes = np.stack(
            [blk[:, 0] - blk[:, 2] / 2, blk[:, 1] - blk[:, 3] / 2, blk[:, 2], blk[:, 3]], 1
        )
        picked = np.array(cv2.dnn.NMSBoxes(boxes.tolist(), score.tolist(), SCORE_MIN, NMS_IOU))
        out = []
        for i in picked.reshape(-1):
            x0, y0, bw, bh = boxes[i] / r
            if bw < MIN_SIDE or bh < MIN_SIDE:
                continue
            out.append(
                (
                    int(max(0, x0)),
                    int(max(0, y0)),
                    int(min(w, x0 + bw)),
                    int(min(h, y0 + bh)),
                    float(score[i]),
                )
            )
        return out

    def read(self, crop: Image.Image) -> str:
        pixels = self.processor(crop.convert("L").convert("RGB"), return_tensors="pt").pixel_values
        with torch.inference_mode():
            ids = self.model.generate(pixels, max_length=300)[0].tolist()
        text = "".join(self.vocab[i] for i in ids if SPECIAL_TOKENS <= i < len(self.vocab))
        text = "".join(text.split()).replace("…", "...")
        text = re.sub("[・.]{2,}", lambda m: (m.end() - m.start()) * ".", text)
        return jaconv.h2z(text, ascii=True, digit=True)

    def run(self, data: bytes) -> dict[str, Any]:
        with Image.open(io.BytesIO(data)) as im:
            pil = im.convert("RGB")
        img = np.asarray(pil)
        with self.lock:
            t0 = time.monotonic()
            boxes = reading_order(self.detect(img))
            t1 = time.monotonic()
            items = []
            for x0, y0, x1, y1, s in boxes:
                text = self.read(pil.crop((x0, y0, x1, y1)))
                if text:
                    items.append({"box": [x0, y0, x1, y1], "score": round(s, 3), "text": text})
            t2 = time.monotonic()
        return {
            "w": pil.width,
            "h": pil.height,
            "items": items,
            "detect_ms": round((t1 - t0) * 1000),
            "read_ms": round((t2 - t1) * 1000),
        }


def reading_order(
    boxes: list[tuple[int, int, int, int, float]],
) -> list[tuple[int, int, int, int, float]]:
    """Japanese manga order: rows of blocks that overlap vertically, top to bottom; right to left
    inside a row."""
    rows: list[list[tuple[int, int, int, int, float]]] = []
    spans: list[list[int]] = []
    for b in sorted(boxes, key=lambda b: (b[1] + b[3]) / 2):
        for row, span in zip(rows, spans, strict=True):
            overlap = min(span[1], b[3]) - max(span[0], b[1])
            if overlap >= 0.5 * min(b[3] - b[1], span[1] - span[0]):
                row.append(b)
                span[0], span[1] = min(span[0], b[1]), max(span[1], b[3])
                break
        else:
            rows.append([b])
            spans.append([b[1], b[3]])
    order = sorted(range(len(rows)), key=lambda i: spans[i][0])
    return [b for i in order for b in sorted(rows[i], key=lambda b: -(b[0] + b[2]) / 2)]


ENGINE: Engine | None = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet access log
        pass

    def reply(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.reply(200 if ENGINE else 503, {"status": "ok" if ENGINE else "loading"})
        else:
            self.reply(404, {"detail": "not found"})

    def do_POST(self) -> None:
        if self.path != "/ocr":
            self.reply(404, {"detail": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= MAX_BODY:
            self.reply(413 if length else 400, {"detail": "image body required (max 25 MiB)"})
            return
        data = self.rfile.read(length)
        if ENGINE is None:
            self.reply(503, {"detail": "loading"})
            return
        try:
            result = ENGINE.run(data)
        except (OSError, Image.DecompressionBombError) as e:
            self.reply(400, {"detail": f"unreadable image: {type(e).__name__}"})
            return
        except Exception:
            log.exception("ocr failed")
            self.reply(500, {"detail": "ocr failed"})
            return
        log.info(
            "page %dx%d blocks=%d detect=%dms read=%dms",
            result["w"],
            result["h"],
            len(result["items"]),
            result["detect_ms"],
            result["read_ms"],
        )
        self.reply(200, result)


def main() -> None:
    global ENGINE
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    server = ThreadingHTTPServer(
        (os.environ.get("OCR_HOST", "0.0.0.0"), int(os.environ.get("OCR_PORT", "8790"))), Handler
    )
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    t = time.monotonic()
    ENGINE = Engine(MODELS)
    log.info("models loaded in %.1fs, %d threads", time.monotonic() - t, THREADS)
    threading.Event().wait()


if __name__ == "__main__":
    main()

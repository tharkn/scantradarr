#!/usr/bin/env python3
"""Translate the English text of a manga chapter (CBZ) into another language.

Everything runs locally (Mac, or the container with an NVIDIA card) except two `claude -p` calls per chapter (they use
the Claude plan that Claude Code is signed in with): one to read the stylised
lettering the text reader can't, one to translate.

  detect   text and bubbles      models/detector.onnx
  read     English text          Apple Vision or RapidOCR, then claude -p on crops
                                 of whatever it could not read
  translate                      claude -p  (text only)
  erase    flat fill in bubbles; over artwork, models/textmask.onnx finds the
           letters and models/lama.onnx repaints what was behind them
  letter   translated text fitted to the bubble's real shape

Usage: .venv/bin/python translate.py chapter.cbz [more.cbz ...] [-o folder] [--lang fr] [--model sonnet]
Detection and translation are cached in work/<chapter>/; edit
translation.<language>.json there and run again to fix a line without calling Claude.

glossary/<language>/<series>.json keeps names, skills and forms of address the same in every chapter.
Each chapter adds what it introduces and never changes an existing entry, so your
edits win. They apply to chapters translated afterwards (or again, with --redo).
"""

import argparse
import contextlib
import copy
import difflib
import functools
import gc
import glob
import hashlib
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
import pyphen
from PIL import Image, ImageDraw, ImageFont

import config
import db
import metrics
import model_files
from languages import ENGLISH, LANGUAGES, PLANNED

try:  # macOS reads text with Apple Vision, anything else with RapidOCR
    import Vision
    from Foundation import NSData
except ImportError:
    Vision = None

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SCANTRADARR_DATA", HERE))  # models/, the database and config.yaml live here
CONFIG = Path(os.environ.get("SCANTRADARR_CONFIG") or DATA / "config.yaml")
DB = db.Database(DATA, CONFIG)
FONT = HERE / "fonts" / "ComicNeue-Bold.ttf"
LOUD = HERE / "fonts" / "Bangers-Regular.ttf"  # shouts and skill names
BOOK = HERE / "fonts" / "RobotoCondensed-Regular.ttf"  # text the original sets in small letters: prose, game windows
SMALLEST, ALLOWED_SMALLEST = 13, 8  # px; the second only for lines the user wants smaller
LETTER_SIZE = 0.92  # largest lettering, as a multiple of the height of the original's lines
BOOK_SIZE = 0.85  # the same in small letters, whose lines reach above and below the capitals
AIR = 0.11          # white kept around the text, as a part of the bubble's shorter side
THIN_MARGIN = 11    # px across; what a line too long for that gets instead
BASE_SIDE = 1150    # px: the width of the pages the sizes in px are for; larger scans get them in proportion
PAGE_RATIO = 1.42   # a page is about this many times as tall as it is wide; a spread is measured as one page
LAMA_PIXELS = 1_000_000  # largest window LaMa erases at once: about 1 GB of memory
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".avif"}
NBSP = "\u00a0"
STACKED = 1  # a turn that is no turn: upright letters one under the other, read from top to bottom
ALIGNMENTS = ("", "center", "left", "justify")  # "": as in the original, see alignment()
PLAN_LIMIT = 75  # exit code: the Claude plan is used up for now, run again later


class Stop(Exception):
    """Something the user has to know about; the message is shown as is."""


class PlanLimit(Stop):
    pass


# ------------------------------------------------------------------- detect

def model_path(name):
    try:
        return str(model_files.fetch(name, DATA / "models", lambda done, total: progress("download", done, total)))
    except model_files.Unavailable as error:
        raise Stop(str(error)) from error


def session(name, card=None):
    """A model on the graphics card if there is one with room for it, else on the CPU."""
    options = ort.SessionOptions()
    options.log_severity_level = 3
    options.intra_op_num_threads = 4
    providers = ["CPUExecutionProvider"]
    if has_cuda() if card is None else card:
        providers.insert(0, ("CUDAExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"}))
    try:
        net = ort.InferenceSession(model_path(name), options, providers=providers)
    except Exception as error:
        if len(providers) == 1 or not out_of_memory(error):
            raise
        print(f"  {name}: no room left on the graphics card", flush=True)
        return session(name, card=False)
    card = net.get_providers()[0].startswith("CUDA")
    print(f"  {name}: {'graphics card' if card else 'CPU'}", flush=True)
    metrics.report("model_loads_total", device="graphics_card" if card else "cpu")
    return net


def out_of_memory(error):
    return any(sign in str(error) for sign in ("Failed to allocate memory", "out of memory", "ALLOC_FAILED"))


def infer(model, name, feed, outputs=None):
    """Run a model; if the graphics card has no memory left for this input, run it on the CPU instead."""
    try:
        return model(name).run(outputs, feed)
    except Exception as error:
        if not out_of_memory(error):
            raise
        print(f"  {name}: not enough graphics memory for this page, on the CPU instead", flush=True)
        return on_cpu(name).run(outputs, feed)


@functools.cache
def on_cpu(name):
    return session(name, card=False)


@functools.cache
def has_cuda():
    if os.environ.get("SCANTRADARR_CPU") or "CUDAExecutionProvider" not in ort.get_available_providers():
        return False
    ort.preload_dlls()  # the CUDA libraries come from pip packages
    return True


def iou_min(a, b):
    """Overlap area relative to the smaller box."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))


def detect(net, page, threshold=0.35):
    h, w = page.shape[:2]
    small = np.asarray(Image.fromarray(page).resize((640, 640)), dtype=np.float32) / 255
    labels, boxes, scores = net.run(None, {
        "images": small.transpose(2, 0, 1)[None],
        "orig_target_sizes": np.array([[w, h]], dtype=np.int64),
    })[:3]
    found = []  # (is a bubble, box), most certain first
    for label, box, score in sorted(zip(labels[0], boxes[0], scores[0]), key=lambda r: -r[2]):
        if score < threshold:
            continue
        x1, y1, x2, y2 = (int(v) for v in box)
        box = [max(0, x1), max(0, y1), min(w, x2), min(h, y2)]
        if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
            found.append((int(label) == 0, box))
    bubbles = []
    for box in (box for is_bubble, box in found if is_bubble):
        if not any(iou_min(box, other) >= 0.7 for other in bubbles):
            bubbles.append(box)
    texts = []
    for box in (box for is_bubble, box in found if not is_bubble):
        twin = next((other for other in texts if iou_min(box, other) >= 0.45), None)
        both = twin and [min(twin[0], box[0]), min(twin[1], box[1]), max(twin[2], box[2]), max(twin[3], box[3])]
        if twin is None or not stays_in_bubbles(both, (twin, box), bubbles):
            texts.append(box)  # a text of its own, such as a sound effect drawn across a bubble's text
        else:  # two boxes over the same lines: keep one covering both
            twin[:] = both
    return bubbles, texts


def share_in(a, b):
    """How much of box a is inside box b."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h) / ((a[2] - a[0]) * (a[3] - a[1]))


def bubble_of(box, bubbles):
    """The smallest bubble that holds most of a text box, or None."""
    return min((b for b in bubbles if share_in(box, b) >= 0.6), key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)


def stays_in_bubbles(union, parts, bubbles):
    """Whether a box covering parts stays, for the most part, in the bubble of each part that has one."""
    return all(share_in(union, bubble) >= 0.6 for bubble in (bubble_of(part, bubbles) for part in parts) if bubble)


# --------------------------------------------------------------------- read

SLACK = 12  # px around a text box that are still read


def own_crop(page, box, bubble, others, pad):
    """(crop, x, y): the page around a text box, with the other text boxes, and whatever is outside the box's own bubble,
    painted over in the background colour, so that a neighbour's letters, or a sound effect across the outline, are not
    read as its own. Inside the box, only another text of its own is painted over. The bubble is left alone when it has no flat background,
    or when painting it would take away some of the box's own letters."""
    h, w = page.shape[:2]
    x1, y1 = max(0, box[0] - pad), max(0, box[1] - pad)
    x2, y2 = min(w, box[2] + pad), min(h, box[3] + pad)
    crop = page[y1:y2, x1:x2]
    if bubble is None and not others:
        return crop, x1, y1
    colour, flat = background(page, box, [])
    paint = np.round(colour).astype(np.uint8)
    beside = [o for o in others if iou_min(box, o) < 0.25 and o[0] < x2 and o[2] > x1 and o[1] < y2 and o[3] > y1]  # not a part of this one
    crop = crop.copy()
    for ox1, oy1, ox2, oy2 in beside:
        crop[max(0, oy1 - y1):max(0, oy2 - y1), max(0, ox1 - x1):max(0, ox2 - x1)] = paint
    # a little room for letters the detector cut, but not for the tails of what is next to it
    near = np.zeros(crop.shape[:2], bool)
    near[max(0, box[1] - SLACK - y1):box[3] + SLACK - y1, max(0, box[0] - SLACK - x1):box[2] + SLACK - x1] = True
    crop[~near] = paint
    crop[box[1] - y1:box[3] - y1, box[0] - x1:box[2] - x1] = page[box[1]:box[3], box[0]:box[2]]
    for ox1, oy1, ox2, oy2 in (o for o in others if share_in(o, box) >= 0.6):  # a text of its own inside this box
        crop[max(0, oy1 - y1):max(0, oy2 - y1), max(0, ox1 - x1):max(0, ox2 - x1)] = paint
    if bubble is None or not flat:
        return crop, x1, y1
    rx1, ry1, rx2, ry2 = min(x1, bubble[0]), min(y1, bubble[1]), max(x2, bubble[2]), max(y2, bubble[3])
    region = page[ry1:ry2, rx1:rx2]
    near = (np.abs(region.astype(int) - colour).max(axis=2) < 40).astype(np.uint8)
    near = cv2.morphologyEx(near, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    _, labels = cv2.connectedComponents(near)
    inside = labels[box[1] - ry1:box[3] - ry1, box[0] - rx1:box[2] - rx1]
    inside = inside[inside > 0]
    if not inside.size:
        return crop, x1, y1
    own = (labels == np.bincount(inside).argmax()).astype(np.uint8)
    own = cv2.dilate(own, np.ones((11, 11), np.uint8))  # thin letters, even where they touch the outline
    _, rest = cv2.connectedComponents(1 - own)  # what is enclosed by the bubble, such as the middle of fat letters
    edge = np.unique(np.concatenate([rest[0], rest[-1], rest[:, 0], rest[:, -1]]))
    own = own | (~np.isin(rest, edge) & (own == 0))
    keep = own[y1 - ry1:y2 - ry1, x1 - rx1:x2 - rx1].astype(bool)
    ink = np.abs(crop.astype(int) - colour).max(axis=2) > 90
    mine = np.zeros_like(ink)
    mine[box[1] - y1:box[3] - y1, box[0] - x1:box[2] - x1] = True
    if (ink & mine & ~keep).sum() > 0.03 * max(1, (ink & mine).sum()):
        return crop, x1, y1
    crop = crop.copy()
    keep[box[1] - y1:box[3] - y1, box[0] - x1:box[2] - x1] = True
    crop[~keep] = paint
    return crop, x1, y1


def read_lines(page, box, bubble=None, others=()):
    """English lines in a box, top to bottom: [(text, confidence, line box on the page)]."""
    crop, x1, y1 = own_crop(page, box, bubble, others, 10)
    found = (read_vision if Vision else read_rapid)(crop)
    return [(text, sure, [int(x1 + a), int(y1 + b), int(x1 + c), int(y1 + d)]) for text, sure, (a, b, c, d) in found]


def joined(lines):
    """(text, mean confidence, line boxes) of some lines."""
    text = " ".join(l[0] for l in lines).strip()
    return text, float(np.mean([l[1] for l in lines])) if lines else 0.0, [l[2] for l in lines]


def ocr(page, box, bubble=None, others=()):
    """English lines in a box: (text, mean confidence, line boxes on the page)."""
    return joined(read_lines(page, box, bubble, others))


def paragraphs(lines, box, others, bubble):
    """The lines of one detected box, split into [(box, lines)] where another text lies between two of them, or, outside
    a bubble, where they are a line's height apart: on a page of prose the detector can take in most of the page,
    around the short paragraphs it found apart. A box without such a break comes back whole, unless, outside a bubble,
    it takes in other texts: then it shrinks to its own lines."""
    if not lines:
        return [(box, lines)]
    height = float(np.median([l[2][3] - l[2][1] for l in lines]))
    runs = [[lines[0]]]
    for line in lines[1:]:
        above = runs[-1][-1][2]
        middle, top = (above[1] + above[3]) / 2, (line[2][1] + line[2][3]) / 2
        between = any(middle < (o[1] + o[3]) / 2 < top and o[0] < box[2] and o[2] > box[0] for o in others)
        if between or (bubble is None and line[2][1] - above[3] > 0.9 * height):
            runs.append([line])
        else:
            runs[-1].append(line)
    around = bubble is None and any(contained(o, box) >= 0.6 for o in others)
    if len(runs) == 1 and not around:
        return [(box, lines)]
    pad = round(0.2 * height)
    return [([max(box[0], min(l[2][0] for l in run) - pad), max(box[1], min(l[2][1] for l in run) - pad),
              min(box[2], max(l[2][2] for l in run) + pad), min(box[3], max(l[2][3] for l in run) + pad)], run)
            for run in runs]


def contained(inner, outer):
    """How much of the box inner lies inside the box outer, from 0 to 1."""
    w = max(0, min(inner[2], outer[2]) - max(inner[0], outer[0]))
    h = max(0, min(inner[3], outer[3]) - max(inner[1], outer[1]))
    return w * h / max(1, (inner[2] - inner[0]) * (inner[3] - inner[1]))


def read_vision(crop):
    ch, cw = crop.shape[:2]
    crop = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    png = cv2.imencode(".png", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR))[1].tobytes()
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["en-US"])
    request.setUsesLanguageCorrection_(True)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
        NSData.dataWithBytes_length_(png, len(png)), None)
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"Vision failed: {error}")
    lines = []
    for result in request.results() or []:
        best = result.topCandidates_(1)[0]
        r = result.boundingBox()
        lines.append((best.string(), float(best.confidence()), [
            r.origin.x * cw, (1 - r.origin.y - r.size.height) * ch,
            (r.origin.x + r.size.width) * cw, (1 - r.origin.y) * ch]))
    return sorted(lines, key=lambda l: (l[2][1] + l[2][3]) / 2)


@functools.cache
def rapid():
    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
    return RapidOCR(params={
        "Rec.lang_type": LangRec.EN, "Rec.model_type": ModelType.MOBILE, "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_path": model_path(model_files.READER),
        "EngineConfig.onnxruntime.use_cuda": has_cuda(), "Global.log_level": "error",
        # crops come in many sizes: the default reserves ever larger blocks, until the card is full
        "EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy": "kSameAsRequested"})


def read_rapid(crop):
    """RapidOCR often boxes single words: put them back into lines, left to right."""
    scale = 2
    crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    result = rapid()(cv2.cvtColor(crop, cv2.COLOR_RGB2BGR), use_cls=False)
    if not result.txts:
        return []
    words = [(text.strip(), float(sure), [*(box.min(axis=0) / scale), *(box.max(axis=0) / scale)])
             for text, sure, box in zip(result.txts, result.scores, result.boxes) if text.strip()]
    rows = []
    for word in sorted(words, key=lambda l: (l[2][1] + l[2][3]) / 2):
        top, bottom = word[2][1], word[2][3]
        for row in rows:
            y1, y2 = np.mean([l[2][1] for l in row]), np.mean([l[2][3] for l in row])
            if min(bottom, y2) - max(top, y1) > 0.5 * min(bottom - top, y2 - y1):
                row.append(word)
                break
        else:
            rows.append([word])
    lines = []
    for row in sorted(rows, key=lambda r: np.mean([(l[2][1] + l[2][3]) / 2 for l in r])):
        row.sort(key=lambda l: l[2][0])
        line = [row[0]]
        for word in row[1:] + [None]:
            if word and word[2][0] - line[-1][2][2] < 1.5 * (word[2][3] - word[2][1]):
                line.append(word)
                continue
            boxes = np.array([l[2] for l in line])
            lines.append((" ".join(l[0] for l in line), float(np.mean([l[1] for l in line])),
                          [*boxes[:, :2].min(axis=0), *boxes[:, 2:].max(axis=0)]))
            line = [word]
    return lines


def reading_order(blocks):
    """Right to left within a row, rows top to bottom."""
    rows = []
    for block in sorted(blocks, key=lambda b: b["box"][1]):
        y1, y2 = block["box"][1], block["box"][3]
        for row in rows:
            if min(y2, row["y2"]) - max(y1, row["y1"]) > 0.5 * min(y2 - y1, row["y2"] - row["y1"]):
                row["blocks"].append(block)
                break
        else:
            rows.append({"y1": y1, "y2": y2, "blocks": [block]})
    return [b for row in rows for b in sorted(row["blocks"], key=lambda b: -b["box"][2])]


def unsure(block):
    """Vision is often confidently wrong about short shouts in display fonts."""
    return block["confidence"] < 0.9 or len(re.findall(r"[A-Za-z]", block["text"])) <= 12


def analyse(pages, keys, net, model, tick=lambda: None):
    """Text blocks of some pages. keys gives the prefix of each page's block ids."""
    out = {}
    for name, page in pages.items():
        bubbles, texts = detect(net, page)
        blocks = []
        for box in texts:
            owner = bubble_of(box, bubbles)
            others = [t for t in texts if t is not box]
            for part, found in paragraphs(read_lines(page, box, owner, others), box, others, owner):
                text, confidence, lines = joined(found)
                blocks.append({"box": part, "bubble": owner, "text": text,
                               "confidence": round(confidence, 2), "lines": lines})
        out[name] = reading_order(blocks)
        for i, block in enumerate(out[name], 1):
            block["id"] = f"{keys[name]}-{i}"
        tick()
    reread(pages, out, model)
    return {name: [b for b in blocks if len(re.findall(r"[A-Za-z]", b["text"])) >= 2]
            for name, blocks in out.items()}


def reread(pages, analysis, model, tile=360, columns=4, rows=4):
    """Let Claude read the crops Vision was unsure about (sheets of numbered tiles)."""
    todo = [(name, b) for name, blocks in analysis.items() for b in blocks if unsure(b)]
    if not todo:
        return
    label = ImageFont.truetype(str(FONT), 30)
    with tempfile.TemporaryDirectory() as folder:
        per_sheet, sheets = columns * rows, []
        for start in range(0, len(todo), per_sheet):
            sheet = Image.new("RGB", (columns * tile, rows * tile), (90, 120, 200))
            draw = ImageDraw.Draw(sheet)
            for k, (name, block) in enumerate(todo[start:start + per_sheet]):
                crop = Image.fromarray(own_crop(pages[name], block["box"], block["bubble"],
                                                [b["box"] for b in analysis[name] if b is not block], 8)[0])
                scale = min((tile - 16) / crop.width, (tile - 56) / crop.height, 3)
                crop = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))))
                x, y = k % columns * tile, k // columns * tile
                draw.text((x + 8, y + 4), str(start + k + 1), font=label, fill="white")
                sheet.paste(crop, (x + 8, y + 44))
            sheets.append(f"sheet{len(sheets) + 1}.png")
            sheet.save(Path(folder) / sheets[-1])
        print(f"  asking Claude to read {len(todo)} unclear crop(s)", flush=True)
        data = claude(READ_SYSTEM, f"Read these images, then transcribe tiles 1 to {len(todo)}: "
                      + ", ".join(sheets), READ_SCHEMA, model, folder, tools="Read")
    texts = {t["tile"]: t["text"].strip() for t in data["tiles"]}
    for number, (_, block) in enumerate(todo, 1):
        if number in texts:
            block["text"], block["read_by"] = texts[number], "claude"


# ---------------------------------------------------------------- translate

READ_SYSTEM = """You transcribe lettering from manga pages.
Each image is a sheet of numbered tiles; every tile is one crop. For each tile give the English
text exactly as printed, joined on one line. Give an empty string when the tile has no English
words: Japanese sound effects, only dots or punctuation, or artwork. Never translate Japanese.
Ignore stray letters or words cut off at a tile's edge: they belong to a neighbouring bubble."""

READ_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["tiles"],
    "properties": {"tiles": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["tile", "text"],
        "properties": {"tile": {"type": "integer"}, "text": {"type": "string"}},
    }}},
}

SYSTEM = """You are a professional manga translator working from English into {prompt}.
You receive the text blocks of one chapter in reading order, as read by OCR: one per line, its number, a tab, b if it is
inside a speech bubble or - if not, a tab, then the English. \\n in a block is a line break.
- Fix obvious OCR mistakes from context before translating.
- Write natural, spoken {name} that fits each character. Choose {informal}/{formal} from the relationships and stay consistent.
- A sentence can run over several blocks: translate it so it still flows across the same blocks.
- Be concise: {name} must fit in the same bubble, so stay close to the English length.
- Keep character names. Translate skill, item and rank names consistently.
- Keep the punctuation's tone. Use normal sentence case; the lettering adds capitals.
- In status windows and stat lists, put each [entry] on its own line with \\n. Use no line breaks anywhere else.
- Translate chapter titles and what characters shout or exclaim, in a bubble or not.
- Put in skip, not in blocks, the number of sound effects (onomatopoeia drawn as part of the art, such as RUSTLE, CLICK, VRRR, THUD or a long AAARGH outside any bubble: they stay as drawn), unreadable text, scanlation credits, translator notes, URLs, watermarks, the series title or logo, and anything that is not story text.
- The glossary is binding: use its {name} for every term it lists (adapting only plural, gender and articles), its {informal}/{formal}, and its notes.
Return every block number exactly once: in blocks or in skip.

"""

GLOSSARY_RULES = """Also return what this chapter adds to the glossary, leaving out anything already in it:
- terms: proper names, places, groups, skills, spells, items, monsters, ranks, titles and recurring game vocabulary that could come back in later chapters. en is the corrected English in normal case, without brackets or quotes; text is exactly the {name} you used. Include names that stay the same. Leave out ordinary words, sentences, one-off sound effects and OCR debris.
- address: who says {informal} or {formal} to whom, only when the text makes both the speaker and the listener certain."""

LEARN_SYSTEM = """You build the glossary of a manga series translated from English into {prompt}.
You receive one finished chapter in reading order, one line per block: the English, a tab, then the {name}. The English
is raw OCR.
"""


RETRY_SYSTEM = """You are a professional manga translator working from English into {prompt}.
The reader of one finished chapter wants one line translated again. You get the glossary, the lines around it, the line \
as read by OCR, its present translation and often the reader's note.
- Follow the note. Where it disagrees with the glossary, the note wins for this line.
- Otherwise the glossary is binding: use its {name} for every term it lists (adapting only plural, gender and articles), \
its {informal}/{formal}, and its notes. An English word that is only spelled like a term is not that term.
- Natural, spoken {name}, about as long as the English so it fits the same bubble. Normal sentence case.
- Don't simply repeat the present translation when the note asks for something else.
Return only the new {name} for that line."""


def instructions(template, lang):
    language = LANGUAGES[lang]
    informal, formal = language["forms"]
    return (template + GLOSSARY_RULES).format(
        name=language["name"], prompt=language["prompt"], informal=informal, formal=formal)


def schema(lang, blocks=True):
    def record(**fields):
        return {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}

    text = {"type": "string"}
    fields = {"terms": {"type": "array", "items": record(en=text, text=text)},
              "address": {"type": "array", "items": record(
                  speaker=text, listener=text, form={"type": "string", "enum": list(LANGUAGES[lang]["forms"])})}}
    if blocks:
        number = {"type": "integer"}
        fields["blocks"] = {"type": "array", "items": record(id=number, text=text)}
        fields["skip"] = {"type": "array", "items": number}
    return record(**fields)


def one_line(text):
    """A text as one line of a prompt: line breaks written \\n, tabs and runs of spaces as one space."""
    return " ".join(text.replace("\n", "\\n").split())


def pairs(lines):
    """English, a tab, then the translation: one line each. Fewer tokens than JSON."""
    return "\n".join(f"{one_line(line['en'])}\t{one_line(line['text'])}" for line in lines)


def claude_problem(message):
    if re.search(r"(usage|session|weekly|hour|your|rate) limit|limit (reached|will reset)|\blimit\b.*\bresets?\b", message, re.I):
        return PlanLimit(message)
    return Stop(f"Claude Code: {message}")


def why(reply, code):
    """For a failure that comes without a message: what else Claude Code says about it, on one line."""
    found = [f"{key} {reply[key]}" for key in ("subtype", "terminal_reason", "api_error_status", "stop_reason", "errors")
             if reply.get(key) and reply[key] != "success"]
    return " ".join(", ".join(found or [f"exit code {code}"]).split())


def claude(*request, **options):
    """Ask Claude, and count it."""
    result = "error"
    try:
        answer = ask_claude(*request, **options)
        result = "ok"
        return answer
    except PlanLimit:
        result = "plan_limit"
        raise
    finally:
        metrics.report("claude_requests_total", result=result)


def ask_claude(system, prompt, schema, model, folder, tools="", timeout=900):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE", "OIDC_", "SCANTRADARR_"))
           or k == "CLAUDE_CODE_OAUTH_TOKEN"}  # how the container signs in
    command = ["claude", "-p", "--model", model, "--system-prompt", system, "--tools", tools,
               "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
               "--output-format", "json", "--json-schema", json.dumps(schema)]
    run = subprocess.run(command, input=prompt, capture_output=True, text=True,
                         cwd=folder, env=env, timeout=timeout)
    try:
        reply = json.loads(run.stdout)
    except json.JSONDecodeError:
        raise claude_problem((run.stderr or run.stdout)[-800:].strip() or f"exit code {run.returncode}")
    usage = reply.get("usage") or {}
    for kind, field in (("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_input_tokens"),
                        ("cache_write", "cache_creation_input_tokens")):
        metrics.report("claude_tokens_total", usage.get(field) or 0, kind=kind)
    if run.returncode or reply.get("is_error"):
        raise claude_problem(str(reply.get("result") or run.stderr[-800:]).strip() or why(reply, run.returncode))
    return reply.get("structured_output") or json.loads(reply["result"])


def translate(blocks, before, glossary, chapter, model):
    """{id: {en, text, skip}} for some consecutive blocks; before is the lines just above them."""
    todo = [{"id": b["id"], "en": b["text"], "bubble": bool(b.get("bubble"))} for b in blocks]
    context = ""
    if before:
        context = ("\n\nAlready translated, just before these blocks (context only, don't return them), English then "
                   f"{LANGUAGES[glossary.lang]['name']}:\n" + pairs(before))
    numbered = "\n".join(f"{n}\t{'b' if b['bubble'] else '-'}\t{one_line(b['en'])}" for n, b in enumerate(todo, 1))
    with tempfile.TemporaryDirectory() as empty:
        data = claude(instructions(SYSTEM, glossary.lang), glossary.prompt([b["en"] for b in todo + before]) + context
                      + "\n\nBlocks:\n" + numbered, schema(glossary.lang), model, empty)
    # Claude sees short numbers instead of the ids: fewer tokens both ways.
    ids = dict(enumerate((b["id"] for b in todo), 1))
    skipped = {ids[n] for n in data["skip"] if n in ids}
    done = {ids[b["id"]]: {"text": b["text"].strip(), "skip": False} for b in data["blocks"] if b["id"] in ids}
    done |= {key: {"text": "", "skip": True} for key in skipped}
    missing = [b["id"] for b in todo if b["id"] not in done]
    if missing:
        print(f"  warning: no translation for {', '.join(missing)}; left in English")
        with DB.writing() as run:
            flag(run, chapter, glossary.lang, "missing", {key: "" for key in missing})
    glossary.add(data, chapter)
    return {b["id"]: {"en": b["en"], **done.get(b["id"], {"text": "", "skip": True})} for b in todo}


def flag(run, file, lang, kind, lines, fine=0):
    """Lines someone should look at, {block id: text}. What was accepted stays accepted while its text is the same."""
    run.many("INSERT INTO checks (file, language, block, kind, text, fine) VALUES (?, ?, ?, ?, ?, ?) "
             "ON CONFLICT (file, language, block, kind) DO UPDATE SET text = excluded.text, "
             "fine = CASE WHEN excluded.fine = 1 OR checks.text = excluded.text AND checks.fine = 1 THEN 1 ELSE 0 END",
             [(file, lang, key, kind, text, fine) for key, text in lines.items()])


def retranslate(lines, key, note, glossary, model):
    """A new translation of one line, following the user's note. Nothing is saved. lines: {id: {en, text, skip}}"""
    ids = list(lines)
    at = ids.index(key)
    around = [{"en": lines[k]["en"], "text": lines[k]["text"], **({"this_line": True} if k == key else {})}
              for k in ids[max(0, at - 6):at + 7] if k == key or not lines[k]["skip"]]
    texts = [lines[k]["en"] for k in ids[max(0, at - 6):at + 7]]
    prompt = (glossary.prompt(texts) + "\n\nLines around it, in reading order:\n" + json.dumps(around, ensure_ascii=False, indent=0)
              + "\n\nTranslate this line again:\n"
              + json.dumps({"en": lines[key]["en"], "present": lines[key]["text"], "note": note}, ensure_ascii=False, indent=0))
    answer = {"type": "object", "additionalProperties": False, "required": ["text"], "properties": {"text": {"type": "string"}}}
    language = LANGUAGES[glossary.lang]
    system = RETRY_SYSTEM.format(name=language["name"], prompt=language["prompt"], informal=language["forms"][0],
                                 formal=language["forms"][1])
    with tempfile.TemporaryDirectory() as empty:
        try:
            text = claude(system, prompt, answer, model, empty, timeout=120)["text"].strip()
        except subprocess.TimeoutExpired:
            raise Stop("Claude took more than 2 minutes. Try again.")
    if not text:
        raise Stop("Claude gave no translation. Change the note and try again.")
    return text


# ----------------------------------------------------------------- glossary

def plain(text):
    """For comparing: lower case, no accents, hyphens as spaces, single spaces."""
    text = unicodedata.normalize("NFKD", text.lower().replace("’", "'").replace("œ", "oe"))
    return re.sub(r"[\s-]+", " ", "".join(c for c in text if not unicodedata.combining(c))).strip()


SHARED = ""  # in the series column: the glossary every series of that language also follows


class Glossary:
    """One series in one language: terms {English: translation}, address {"A -> B": "tu"}, notes [free text],
    chapters [files it has learned from]. `data` is the series' own. `shared` is the glossary of all series, with the same
    fields, and merged() the two together: the series wins where it has the same term or pair. Glossary(SHARED, lang) is
    the shared one itself."""

    def __init__(self, series, lang):
        self.series, self.lang = series.strip(), lang
        with DB.reading() as run:
            self.load(run)

    def read(self, run, series):
        mine = " WHERE series = ? AND language = ?"
        key = (series, self.lang)
        head = run("SELECT notes, chapters FROM glossaries" + mine, key)
        notes, chapters = map(json.loads, head[0]) if head else ([], [])
        terms = sorted(run("SELECT en, text FROM terms" + mine, key), key=lambda t: plain(t[0]))
        return {"series": series, "notes": notes, "chapters": chapters, "terms": dict(terms),
                "address": dict(run("SELECT pair, form FROM address" + mine + " ORDER BY pair", key))}

    def load(self, run):
        self.data = self.read(run, self.series)
        self.shared = self.read(run, SHARED) if self.series != SHARED else {"notes": [], "terms": {}, "address": {}}

    def merged(self):
        """What a translation follows: the shared notes, terms and pairs, with the series' own over them."""
        def join(field):
            own = {plain(key) for key in self.data[field]}
            return {key: value for key, value in self.shared[field].items() if plain(key) not in own} | self.data[field]
        terms = join("terms")
        return {"series": self.series, "notes": self.shared["notes"] + self.data["notes"], "address": join("address"),
                "terms": dict(sorted(terms.items(), key=lambda t: plain(t[0])))}

    @contextlib.contextmanager
    def editing(self):
        """Reload, change, save, with other processes kept out."""
        key, mine = (self.series, self.lang), " WHERE series = ? AND language = ?"
        with DB.writing() as run:
            self.load(run)
            yield self.data
            for table, field, columns in (("terms", "terms", "en, text"), ("address", "address", "pair, form")):
                run(f"DELETE FROM {table}" + mine, key)
                run.many(f"INSERT INTO {table} (series, language, {columns}) VALUES (?, ?, ?, ?)",
                         [(*key, *pair) for pair in self.data[field].items()])
            run("INSERT INTO glossaries (series, language, notes, chapters) VALUES (?, ?, ?, ?) ON CONFLICT (series, language) "
                "DO UPDATE SET notes = excluded.notes, chapters = excluded.chapters",
                (*key, *(json.dumps(self.data[field], ensure_ascii=False) for field in ("notes", "chapters"))))
        self.data["terms"] = dict(sorted(self.data["terms"].items(), key=lambda t: plain(t[0])))

    def prompt(self, texts=None):
        """The glossary as Claude gets it. With texts, only the terms they mention: a long series has hundreds."""
        merged = self.merged()
        terms = merged["terms"] if texts is None else mentioned(merged["terms"], texts)
        out = [f"Glossary of the series {one_line(self.series)}:" if self.series else "Glossary:"]
        if merged["notes"]:
            out += ["Notes:", *(f"- {one_line(note)}" for note in merged["notes"])]
        if merged["address"]:
            out += ["Forms of address, speaker -> listener: form", *(f"{one_line(pair)}: {form}"
                                                                     for pair, form in merged["address"].items())]
        if terms:
            out += [f"Terms, English then {LANGUAGES[self.lang]['name']}:", pairs({"en": en, "text": text}
                                                                                    for en, text in terms.items())]
        return "\n".join(out)

    def add(self, found, chapter):
        with self.editing() as data:
            terms, address = data["terms"], data["address"]
            known, before = {plain(t) for t in terms} | {plain(t) for t in self.shared["terms"]}, (len(terms), len(address))
            for term in found["terms"]:
                en, text = term["en"].strip(), term["text"].strip()
                if en and text and plain(en) not in known:
                    terms[en] = text
                    known.add(plain(en))
            pairs = {plain(p) for p in address} | {plain(p) for p in self.shared["address"]}
            for a in found["address"]:
                pair = f'{a["speaker"].strip()} -> {a["listener"].strip()}'
                if plain(pair) not in pairs:
                    address[pair] = a["form"]
                    pairs.add(plain(pair))
            if chapter not in data["chapters"]:
                data["chapters"].append(chapter)
            print(f"  glossary: {len(terms) - before[0]} new term(s), {len(address) - before[1]} new form(s) of address, "
                  f"{len(terms)} terms for {self.series}")

    def learn(self, translation, chapter, model):
        """Take terms from a chapter translated (and maybe corrected by hand) earlier."""
        lines = [t for t in translation.values() if not t["skip"] and t["text"]]
        with tempfile.TemporaryDirectory() as empty:
            self.add(claude(instructions(LEARN_SYSTEM, self.lang), self.prompt([t["en"] for t in lines]) + "\n\nChapter:\n"
                            + pairs(lines), schema(self.lang, blocks=False), model, empty), chapter)

    def check(self, translation):
        """Lines whose English has a glossary term but whose translation doesn't: [(id, en, term, line)]."""
        return check_terms(self.merged()["terms"], translation)


def mentioned(terms, texts):
    """The terms whose English is in the texts. One of its uncommon words is enough: OCR may misspell the others,
    and sending a term too many costs less than missing one."""
    seen = set()
    for text in texts:
        for word in re.findall(r"\w+", plain(text)):
            seen |= {word, word.removesuffix("s"), word.removesuffix("es")}

    def found(en):
        words = re.findall(r"\w+", plain(en))
        uncommon = [w for w in words if w not in ENGLISH] or words
        return not words or any(w in seen or w.removesuffix("s") in seen for w in uncommon)
    return {en: text for en, text in terms.items() if found(en)}


def check_terms(terms, translation):
    # Longest first, so "King of Heroes" doesn't also count as "Heroes".
    terms = sorted(((plain(en), plain(text), en, text) for en, text in terms.items()), key=lambda t: -len(t[0]))
    odd = []
    for key, line in translation.items():
        if line["skip"]:
            continue
        english, translated = plain(line["en"]), plain(line["text"])
        for en_key, text_key, en, text in terms:
            if en_key not in english:  # much faster than the pattern, and almost always enough
                continue
            pattern = r"(?<!\w)" + re.escape(en_key) + r"(?:s|es)?(?!\w)"
            if not re.search(pattern, english):
                continue
            english = re.sub(pattern, " | ", english)
            # every word of the term, allowing for plural, gender and case endings
            stems = [w[:max(3, len(w) - 2)] for w in re.findall(r"\w+", text_key) if len(w) > 2 or w.isdigit()]
            if not all(stem in translated for stem in stems or [text_key]):
                odd.append((key, en, text, line["text"]))
    return odd


def series_name(info, cbz):
    """From ComicInfo.xml (its text, or None), else from the file name."""
    found = re.search(r"<Series>(.*?)</Series>", info or "", re.S)
    if found and found[1].strip():
        return html.unescape(found[1].strip())
    return re.sub(r"\s*-?\s*\b(?:ch|chapter|vol)\b\.?\s*[\d.]+.*$", "", cbz.stem, flags=re.I).strip() or cbz.stem


# -------------------------------------------------------------------- erase

def background(page, box, lines):
    """(colour, is_flat) of what lies behind the text."""
    x1, y1, x2, y2 = box
    area = page[y1:y2, x1:x2].reshape(-1, 3)
    gray = area.mean(axis=1)
    levels = np.bincount((gray // 16).astype(int), minlength=16)
    peak = int(levels.argmax())
    near = np.abs(gray - (peak * 16 + 8)) < 24
    colour = np.median(area[near], axis=0)
    # On a flat background nearly everything is background or solid ink.
    ink = 255 if colour.mean() < 128 else 0
    solid = near | (np.abs(gray - ink) < 70)
    return colour, bool(near.mean() > 0.5 and solid.mean() > 0.88)


def text_mask(page, block, colour):
    """Pixels of the lettering: whatever differs from the background near the lines."""
    boxes = np.array(block["lines"] + [block["box"]])
    x, y = np.maximum(boxes[:, :2].min(axis=0) - 24, 0)
    x2, y2 = boxes[:, 2:].max(axis=0) + 24
    near = {"lines": [[l[0] - x, l[1] - y, l[2] - x, l[3] - y] for l in block["lines"]],
            "box": [block["box"][0] - x, block["box"][1] - y, block["box"][2] - x, block["box"][3] - y],
            "bubble": block["bubble"], "flat": block["flat"]}
    mask = np.zeros(page.shape[:2], np.uint8)
    mask[y:y2, x:x2] = text_mask_near(page[y:y2, x:x2], near, colour)
    return mask


def text_mask_near(page, block, colour):
    h, w = page.shape[:2]
    zone = np.zeros((h, w), np.uint8)
    for x1, y1, x2, y2 in block["lines"] + [block["box"]]:
        zone[max(0, y1 - 4):y2 + 4, max(0, x1 - 4):x2 + 4] = 255
    differs = (np.abs(page.astype(int) - colour).max(axis=2) > 28).astype(np.uint8) * 255
    if block["bubble"] and block["flat"]:
        # A bubble's outline (or art) runs on past the text area; letters don't.
        x1, y1, x2, y2 = cv2.boundingRect(zone)[0:2] + tuple(np.add(cv2.boundingRect(zone)[:2], cv2.boundingRect(zone)[2:]))
        x1, y1, x2, y2 = max(0, x1 - 6), max(0, y1 - 6), min(w, x2 + 6), min(h, y2 + 6)
        ink = (np.abs(page[y1:y2, x1:x2].astype(int) - colour).max(axis=2) > 90).astype(np.uint8)
        _, labels = cv2.connectedComponents(ink)
        edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
        outline = np.isin(labels, edge[edge > 0]).astype(np.uint8)
        keep = np.zeros((h, w), np.uint8)
        keep[y1:y2, x1:x2] = cv2.dilate(outline, np.ones((5, 5), np.uint8))
        letters = cv2.dilate(cv2.bitwise_and(differs, zone) * (1 - keep), np.ones((5, 5), np.uint8))
        return letters * (1 - keep)
    return cv2.dilate(cv2.bitwise_and(differs, zone), np.ones((5, 5), np.uint8)) & zone


def text_probability(model, page):
    """Per-pixel chance of being lettering (comic-text-detector, 1024 px)."""
    h, w = page.shape[:2]
    ratio = 1024 / max(h, w)
    nh, nw = round(h * ratio), round(w * ratio)
    small = np.zeros((1024, 1024, 3), np.float32)
    small[:nh, :nw] = cv2.resize(page, (nw, nh), interpolation=cv2.INTER_AREA) / 255
    seg = infer(model, "textmask.onnx", {"images": small.transpose(2, 0, 1)[None]}, ["seg"])[0][0, 0]
    return cv2.resize(seg[:nh, :nw], (w, h))


def is_star(part):
    """Rating stars sit next to skill names; they are not letters."""
    h, w = part.shape
    if h < 24 or not 0.9 < w / h < 1.15:
        return False
    outline = max(cv2.findContours(part, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0], key=cv2.contourArea)
    corners = cv2.approxPolyDP(outline, 0.035 * cv2.arcLength(outline, True), True)
    return len(corners) == 10 and 0.4 < cv2.contourArea(outline) / cv2.contourArea(cv2.convexHull(outline)) < 0.6


def letters_on_art(page, block, probability, colour, flat):
    """Find the letters themselves: (mask with their outline, letters are light, box) or None if unsure."""
    h, w = page.shape[:2]
    boxes = np.array(block["lines"] + [block["box"]])
    x1, y1 = np.maximum(boxes[:, :2].min(axis=0) - 10, 0)
    x2, y2 = np.minimum(boxes[:, 2:].max(axis=0) + 10, (w, h))
    gray = page[y1:y2, x1:x2].mean(axis=2)
    seed = probability[y1:y2, x1:x2] > 0.3
    if seed.sum() < 40:
        return None

    stars = []  # [x, y, w, h], black or white
    for ink in (gray > 185, gray < 80):
        count, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8))
        for i in range(1, count):
            x, y, bw, bh = stats[i, :4]
            if 24 <= bh <= 120 and is_star((labels[y:y + bh, x:x + bw] == i).astype(np.uint8)):
                stars.append([x, y, bw, bh])
    stars = np.array(stars if len(stars) > 1 else []).reshape(-1, 4)
    end_x, end_y = x2 - x1, y2 - y1  # a title stops where its stars begin
    if len(stars):
        if np.ptp(stars[:, 0]) > np.ptp(stars[:, 1]):
            end_x = stars[:, 0].min()
        else:
            end_y = stars[:, 1].min()

    def pick(light):
        if flat:  # the background is known, so catch faint edges of small text too
            ink = gray > colour.mean() + 50 if light else gray < colour.mean() - 50
        else:
            ink = gray > 185 if light else gray < 80
        count, labels, stats, centres = cv2.connectedComponentsWithStats(ink.astype(np.uint8))
        share = np.bincount(labels[seed], minlength=count) / np.maximum(stats[:, 4], 1)
        edge = ((stats[:, 0] == 0) | (stats[:, 1] == 0) | (stats[:, 0] + stats[:, 2] >= x2 - x1)
                | (stats[:, 1] + stats[:, 3] >= y2 - y1))
        sizes = [i for i in range(1, count) if stats[i, 4] >= (2 if flat else 6)]
        usable = [i for i in sizes if centres[i][0] < end_x and centres[i][1] < end_y]
        chosen = {i for i in usable if share[i] > (0.6 if edge[i] else 0.3)}
        if flat:  # small print: letters often touch, so trust the lines the reader found
            read = np.zeros(ink.shape, bool)
            for lx1, ly1, lx2, ly2 in np.array(block["lines"], int).reshape(-1, 4):
                read[max(0, ly1 - y1 - 2):max(0, ly2 - y1 + 2), max(0, lx1 - x1 - 2):max(0, lx2 - x1 + 2)] = True
            inside = np.bincount(labels[read], minlength=count) / np.maximum(stats[:, 4], 1)
            chosen |= {i for i in usable if inside[i] > 0.8 and not edge[i]}
        if not chosen:
            return 0, None
        tall = float(np.median([stats[i, 3] for i in chosen if stats[i, 3] >= 8] or [12]))
        # Letters the model skipped: about the same size, beside or just below letters it found.
        smallest = 0 if flat else 0.5
        for _ in range(6):
            near = cv2.dilate(np.isin(labels, list(chosen)).astype(np.uint8),
                              np.ones((int(tall * (3 if flat else 0.5)) | 1, int(tall * 1.4) | 1), np.uint8))
            more = {i for i in usable if i not in chosen and not edge[i] and smallest < stats[i, 3] / tall < 1.6
                    and stats[i, 2] < 1.8 * tall and near[int(centres[i][1]), int(centres[i][0])]}
            if not more:
                break
            chosen |= more
        letters = np.isin(labels, list(chosen)).astype(np.uint8)
        inner = np.isin(labels, [i for i in chosen if not edge[i]])
        return int((inner & seed).sum()), (letters, tall)

    options = {light: pick(light) for light in ([bool(colour.mean() < 128)] if flat else [True, False])}
    light = max(options, key=lambda k: options[k][0])
    if not options[light][1]:
        return None
    letters, tall = options[light][1]
    reach = 2 * max(2 if flat else 3, round(tall * 0.14)) + 1
    grown = cv2.dilate(letters, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (reach, reach)))
    grown[end_y:], grown[:, end_x:] = 0, 0
    seed[end_y:], seed[:, end_x:] = False, False
    if not seed.any() or (grown[seed] > 0).mean() < (0.7 if flat else 0.4):
        return None
    mask = np.zeros((h, w), np.uint8)
    mask[y1:y2, x1:x2] = grown * 255
    heights = [l[3] - l[1] for l in block["lines"]]
    if not flat and not len(stars) and len(heights) >= 4 and np.median(heights) < 40:
        for lx1, ly1, lx2, ly2 in block["lines"]:  # small outlined print on a panel: clear whole lines
            mask[max(0, ly1 - 3):ly2 + 3, max(0, lx1 - 5):lx2 + 5] = 255
    box = block["box"]
    if len(stars):  # keep the new text off the stars
        bx, by, bw, bh = cv2.boundingRect(letters)
        box = [int(x1 + bx), int(y1 + by), int(x1 + min(bx + bw, end_x - 4)), int(y1 + min(by + bh, end_y - 4))]
    return mask, light, box


def inpaint(model, page, mask):
    """LaMa on a window around the mask. Its memory grows with the window: a larger one than LAMA_PIXELS is shrunk
    for LaMa, and only what fills the hole is enlarged back."""
    ys, xs = np.where(mask)
    h, w = page.shape[:2]
    x1, x2 = max(0, xs.min() - 96), min(w, xs.max() + 96)
    y1, y2 = max(0, ys.min() - 96), min(h, ys.max() + 96)
    crop, hole = page[y1:y2, x1:x2], mask[y1:y2, x1:x2]
    ch, cw = hole.shape
    shrink = min(1.0, (LAMA_PIXELS / (ch * cw)) ** 0.5)
    image, holes = crop, hole
    if shrink < 1:
        size = (max(8, round(cw * shrink)), max(8, round(ch * shrink)))
        image = cv2.resize(crop, size, interpolation=cv2.INTER_AREA)
        holes = cv2.resize(hole, size, interpolation=cv2.INTER_AREA)  # any part of a hole stays one
    sh, sw = holes.shape
    pad = ((0, -sh % 8), (0, -sw % 8))
    image = np.pad(image, (*pad, (0, 0)), mode="symmetric").astype(np.float32) / 255
    holes = (np.pad(holes, pad, mode="symmetric") > 0).astype(np.float32)
    names = [i.name for i in model("lama.onnx").get_inputs()]
    result = infer(model, "lama.onnx", {names[0]: image.transpose(2, 0, 1)[None], names[1]: holes[None, None]})[0][0]
    result = np.clip(result.transpose(1, 2, 0)[:sh, :sw] * 255, 0, 255).astype(np.uint8)
    if shrink < 1:
        result = cv2.resize(result, (cw, ch), interpolation=cv2.INTER_CUBIC)
    page[y1:y2, x1:x2] = np.where(hole[..., None] > 0, result, crop)


# ------------------------------------------------------------------- letter

def free_space(page, block, colour, others, margin=THIN_MARGIN):
    """Where text may go: the bubble's own background, away from its outline."""
    h, w = page.shape[:2]
    x1, y1, x2, y2 = block["box"]
    bx1, by1, bx2, by2 = block["bubble"] or (x1 - 6, y1 - 6, x2 + 6, y2 + 6)
    bx1, by1 = max(0, min(bx1, x1)), max(0, min(by1, y1))
    bx2, by2 = min(w, max(bx2, x2)), min(h, max(by2, y2))
    allowed = np.zeros((h, w), np.uint8)
    if block["bubble"] and block["flat"]:
        near = (np.abs(page[by1:by2, bx1:bx2].astype(int) - colour).max(axis=2) < 40).astype(np.uint8)
        near = cv2.morphologyEx(near, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        _, labels = cv2.connectedComponents(near)
        inside = labels[max(0, y1 - by1):y2 - by1, max(0, x1 - bx1):x2 - bx1]
        inside = inside[inside > 0]
        if inside.size:
            allowed[by1:by2, bx1:bx2] = labels == np.bincount(inside).argmax()
        allowed[:2], allowed[-2:], allowed[:, :2], allowed[:, -2:] = 0, 0, 0, 0
        allowed = cv2.erode(allowed, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (margin, margin)))
    else:
        allowed[by1:by2, bx1:bx2] = 1
    for other in others:  # joined bubbles share one background
        ox1, oy1, ox2, oy2 = other
        allowed[max(0, oy1 - 4):oy2 + 4, max(0, ox1 - 4):ox2 + 4] = 0
    allowed[y1:y2, x1:x2] = np.maximum(allowed[y1:y2, x1:x2], 1 if not block["bubble"] else 0)
    return allowed


def wrap(text, font, width):
    """\x00 follows a real hyphen we may break at, \x01 is a break that needs a hyphen."""
    if "\n" in text:
        return [line for part in text.split("\n") for line in wrap(part, font, width)]
    lines, line = [], ""
    for word in re.split(r" |(?<=[\x00\x01])", text):
        glue = "" if line.endswith(("\x00", "\x01")) else " "
        trial = (line + glue + word).strip(" ")
        if line and font.getlength(shown(trial)) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return [shown(l) for l in lines + [line]]


def shown(line):
    line = line.replace("\x00", "")
    return line.rstrip("\x01").replace("\x01", "") + ("-" if line.endswith("\x01") else "")


@functools.cache
def hyphenator(lang):
    return pyphen.Pyphen(lang=LANGUAGES[lang]["hyphens"])


def hyphenated(text, lang):
    """The text with one long word split, once, for each sensible place to do it."""
    words = sorted(re.finditer(r"(?<![\w-])[^\W\d_]{8,}(?![\w-])", text), key=lambda m: -len(m.group()))
    for match in words[:2]:
        for i in hyphenator(lang).positions(match.group().lower()):
            if 3 <= i <= len(match.group()) - 3:
                cut = match.start() + i
                yield text[:cut] + "\x01" + text[cut:]


def layout(text, block, allowed, largest, lang, smallest=SMALLEST, face=FONT, scale=1, align="center"):
    """Biggest lettering that fits; splits words only when that clearly helps."""
    place = PLACES[align]
    best = place(text, block, allowed, largest, smallest, face, scale)
    hyphens = re.sub(r"(?<=\w{3})-(?=\w)", "-\x00", text)
    for options in ([hyphens] if hyphens != text else [], hyphenated(hyphens, lang)):
        if best[-1] and best[0] >= (0.75 * largest if face == LOUD else min(30 * scale, 0.75 * largest)):
            break
        split = max((place(o, block, allowed, largest, smallest, face, scale) for o in options),
                    key=lambda r: (r[-1], r[0]), default=None)
        if split and split[-1] and (not best[-1] or split[0] >= best[0] * 1.25):
            best = split
    return best


def is_loud(text, lines, usual):
    """Shouts and lone skill names get the heavy font."""
    if text.count("[") > 1:
        return False  # a status window
    height = np.median([l[3] - l[1] for l in lines]) if lines else 0
    return ("!!" in text or bool(re.fullmatch(r"[^\w\[]*(\[[^\]?]+\]?|[^\[\]?]+\])[^\w?]*", text))
            or ("!" in text and height > 1.35 * usual))


def room(allowed):
    """fits(x1, y1, x2, y2): whether a rectangle is all allowed space."""
    total = cv2.integral(allowed)
    h, w = allowed.shape

    def fits(a, b, c, d):
        a, b, c, d = int(a), int(b), int(np.ceil(c)), int(np.ceil(d))
        if a < 0 or b < 0 or c > w or d > h:
            return False
        inside = total[d, c] - total[b, c] - total[d, a] + total[b, a]
        return inside >= 0.995 * (c - a) * (d - b)
    return fits


def centres(box, scale):
    """Where to centre the lettering: the original spot first, then nudged towards wherever there is room."""
    x1, y1, x2, y2 = box
    reach_x, reach_y = max(12 * scale, (x2 - x1) * 0.25), max(12 * scale, (y2 - y1) * 0.25)
    spots = sorted(((x1 + x2) / 2 + i * reach_x / 3, (y1 + y2) / 2 + j * reach_y / 3)
                   for i in range(-3, 4) for j in range(-3, 4))
    return sorted(spots, key=lambda c: abs(c[0] - (x1 + x2) / 2) + abs(c[1] - (y1 + y2) / 2))


def place(text, block, allowed, largest, smallest, face, scale=1):
    words = [shown(word) for word in re.split(r"[ \n]|(?<=[\x00\x01])", text)]
    x1, y1, x2, y2 = block["box"]
    fits, spots = room(allowed), centres(block["box"], scale)
    span = max(x2 - x1, (block["bubble"] or block["box"])[2] - (block["bubble"] or block["box"])[0])
    # as many tries on a large scan as on a small one, the smallest size always among them
    for size in [*range(largest, smallest, -max(1, round(scale))), smallest]:
        font = ImageFont.truetype(str(face), size)
        step = size * leading(face)
        longest = max(font.getlength(word) for word in words)
        tried = set()
        for width in np.linspace(longest, max(longest, span), 14):
            lines = wrap(text, font, width + 0.5)
            if tuple(lines) in tried:
                continue
            tried.add(tuple(lines))
            widths = [font.getlength(line) for line in lines]
            for cx, cy in spots:
                top = cy - step * len(lines) / 2
                if all(fits(cx - lw / 2, top + i * step, cx + lw / 2, top + (i + 1) * step)
                       for i, lw in enumerate(widths)):
                    return size, lines, cx, top, step, True
    # Nothing fits: smallest size over the original text area.
    font = ImageFont.truetype(str(face), smallest)
    lines = wrap(text, font, max(x2 - x1, max(font.getlength(word) for word in words)) + 0.5)
    step = smallest * leading(face)
    return smallest, lines, (x1 + x2) / 2, (y1 + y2) / 2 - step * len(lines) / 2, step, False


def justified(line, font, width):
    """Whether a line can be spread over the width: it has words to spread, and its gaps stay under four spaces.
    Otherwise it is set flush left, as typesetters do."""
    words = line.split(" ")
    if len(words) < 2:
        return False
    return (width - sum(font.getlength(w) for w in words)) / (len(words) - 1) <= 4 * font.getlength(" ")


def place_column(text, block, allowed, largest, smallest, face, scale=1, justify=False):
    """Like place(), but lines start at the left edge of the original text and wrap at its width, as prose is set.
    A line that ends a paragraph, not the last one, ends with \n: justified lettering doesn't stretch it."""
    x1, y1, x2, y2 = block["box"]
    width, fits = x2 - x1, room(allowed)
    reach = max(12 * scale, (y2 - y1) * 0.25)
    tops = sorted((y1 + j * reach / 3 for j in range(-3, 4)), key=lambda top: abs(top - y1))

    def column(font):
        lines, widths = [], []
        for part in text.split("\n"):
            mine = wrap(part, font, width + 0.5)
            widths += [width if justify and justified(line, font, width) else font.getlength(line) for line in mine[:-1]]
            widths.append(font.getlength(mine[-1]))
            lines += mine[:-1] + [mine[-1] + "\n"]
        lines[-1] = lines[-1][:-1]
        return lines, widths

    for size in [*range(largest, smallest, -max(1, round(scale))), smallest]:
        font = ImageFont.truetype(str(face), size)
        step = size * leading(face)
        lines, widths = column(font)
        if max(widths) > width + 1:
            continue  # a word longer than the column
        for top in tops:
            if all(fits(x1, top + i * step, x1 + lw, top + (i + 1) * step) for i, lw in enumerate(widths)):
                return size, lines, x1, top, step, True
    return smallest, column(ImageFont.truetype(str(face), smallest))[0], x1, y1, smallest * leading(face), False


PLACES = {"center": place, "left": place_column, "justify": functools.partial(place_column, justify=True)}


def alignment(block, blocks, width):
    """How the original sets a text: left when its lines start at a margin that at least three lines outside bubbles
    share on this page, justify when its lines before the last also end together (a single one at a margin three
    lines share) and hold words enough to be prose; center otherwise."""
    if block["bubble"] or not block["lines"]:
        return "center"
    free = [line for b in blocks if not b["bubble"] for line in b["lines"]]
    near = 0.01 * width

    def shared(x, side, lines=3):
        return sum(abs(line[side] - x) <= near for line in free) >= lines
    if not all(shared(line[0], 0) for line in block["lines"]):
        return "center"
    before_last = block["lines"][:-1]
    together = 2 if len(before_last) > 1 else 3
    prose = len(block["text"].split()) >= 4 * len(block["lines"])
    return "justify" if prose and before_last and all(shared(line[2], 2, together) for line in before_last) else "left"


def column(block, blocks, width, height):
    """The room of a text set flush left outside bubbles: as wide as the column it starts in (the furthest that lines
    starting at the same margin reach) and down to the next text, without reaching a text beside it. A translation
    often runs longer than the English."""
    if block["bubble"] or not block["lines"]:
        return block["box"]
    x1, y1, x2, y2 = block["box"]
    left, near = min(line[0] for line in block["lines"]), 0.01 * width
    line_height = float(np.median([line[3] - line[1] for line in block["lines"]]))
    others = [b["box"] for b in blocks if b is not block]
    margin = [line for b in blocks if not b["bubble"] for line in b["lines"] if abs(line[0] - left) <= near]
    x1 = min(x1, min(line[0] for line in margin))  # paragraphs of a column start together, as the original's
    right = max(line[2] for line in margin)
    right = min([right, width] + [o[0] - near for o in others if o[0] >= x2 and o[1] < y2 and o[3] > y1])
    first = min(line[3] for line in block["lines"])
    below = [o[1] - 0.25 * line_height for o in others if o[1] >= first and o[0] < right and o[2] > x1]
    bottom = min([max(y2, min([y2 + 2 * line_height, height] + below))] + below)  # one the detector let overlap: above it
    return [x1, y1, int(max(x2, right)), int(max(first, bottom))]


def layout_stacked(text, block, allowed, largest, lang, smallest=SMALLEST, face=FONT, scale=1):
    """Like layout(), but one letter per line, each upright; marks that follow each other, like ?!, share a line;
    a space leaves a line empty."""
    text = re.sub(f"[{NBSP}\u202f]", "", text).strip()
    letters = ["" if part.isspace() else part for part in re.findall(r"[^\w\s]+|\w|\s+", text)]
    x1, y1, x2, y2 = block["box"]
    fits, spots = room(allowed), centres(block["box"], scale)
    for size in [*range(largest, smallest, -max(1, round(scale))), smallest]:
        font, step = ImageFont.truetype(str(face), size), size * 0.95  # capitals stack closer than lines of text
        widths = [font.getlength(c) for c in letters]
        for cx, cy in spots:
            top = cy - step * len(letters) / 2
            if all(fits(cx - lw / 2, top + i * step, cx + lw / 2, top + (i + 1) * step) for i, lw in enumerate(widths)):
                return size, letters, cx, top, step, True
    step = smallest * 0.95
    return smallest, letters, (x1 + x2) / 2, (y1 + y2) / 2 - step * len(letters) / 2, step, False


def leading(face):
    """From one line to the next, as a multiple of the size: small letters need room for what hangs below them."""
    return 1.25 if face == BOOK else 1.08


def book(text):
    """Whether the original sets a text in small letters, as books and game windows do, not in capitals."""
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 4 and sum(c.islower() for c in letters) >= len(letters) / 2


def typography(text, lang, capitals=True):
    """Capitals unless the original has small letters, and spacing that never splits a line badly."""
    text = re.sub(r"[ \u202f\u00a0]+", " ", text).replace("...", "…").strip()
    text = text.upper() if capitals else re.sub(r"(?<=\w)'(?=\w)", "’", text)  # a book's apostrophe
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", NBSP, text)             # 1 000
    text = re.sub(r"(?<=\d) (?=%)", NBSP, text)
    text = re.sub(r"… ?(?=[!?])", "…", text)
    if lang == "fr":
        text = re.sub(r"(?<=\d)E\b", "e", text)                   # 5e étage
        text = re.sub(r"(?<=[^\s!?…«(\[]) ?([!?]+|[:;»])", NBSP + r"\1", text)
        text = text.replace("« ", "«" + NBSP).replace(" »", NBSP + "»")  # also after ?! and …
    return re.sub(r"(^|\n)… ", r"\1…", text)


def lettering(block, allowed, turn, text, lang, usual, small, scale=1, align="center"):
    """How to letter one line in the space it has: ({face, allowed, align, width}, layout). Sizes in px are multiplied
    by scale."""
    if turn == STACKED:
        block = {**block, "lines": [[0, 0, 0, min(x2 - x1, y2 - y1)] for x1, y1, x2, y2 in block["lines"]]}
    elif turn:  # lay the line out on a turned copy of the page, then turn the lettering back
        height, width = allowed.shape
        allowed = np.ascontiguousarray(np.rot90(allowed, -turn // 90))
        block = {**block, "box": turned(block["box"], turn, width, height),
                 "bubble": block["bubble"] and turned(block["bubble"], turn, width, height),
                 # the short side of a line is the height of its letters, whichever way the original reads
                 "lines": [[0, 0, 0, min(x2 - x1, y2 - y1)] for x1, y1, x2, y2 in block["lines"]]}
    heights = [l[3] - l[1] for l in block["lines"]] or [24]
    small_letters = turn != STACKED and block.get("book", book(block["text"]))
    largest = int(np.clip(np.median(heights) * (BOOK_SIZE if small_letters else LETTER_SIZE), 16 * scale, 54 * scale))
    smallest, allowed_smallest = round(SMALLEST * scale), round(ALLOWED_SMALLEST * scale)
    if turn == STACKED:
        align = "center"
    face = BOOK if small_letters else LOUD if align == "center" and is_loud(block["text"], block["lines"], usual) else FONT
    text = typography(text, lang, capitals=not small_letters)
    fit = layout_stacked if turn == STACKED else functools.partial(layout, align=align)
    fitted = fit(text, block, allowed, largest, lang, smallest, face, scale)
    if face == LOUD and fitted[0] < 24 * scale:  # too dense to read that small
        face = FONT
        fitted = fit(text, block, allowed, largest, lang, smallest, FONT, scale)
    if small:  # a fifth smaller than usual, or for a line too long, as small as it needs
        largest = max(allowed_smallest, int(fitted[0] * 0.8)) if fitted[-1] else smallest
        fitted = fit(text, block, allowed, largest, lang, allowed_smallest, face, scale)
    return {"face": face, "allowed": allowed, "align": align, "width": block["box"][2] - block["box"][0]}, fitted


def turned(box, turn, width, height):
    """Where a box of the page is once the page is turned the other way, so that text can be laid out flat."""
    x1, y1, x2, y2 = box
    return [height - y2, x1, height - y1, x2] if turn == 90 else [y1, width - x2, y2, width - x1]


def letter(page, blocks, translation, model, lang, options={}):
    """Erase and redraw one page. Returns (image, ids that did not fit)."""
    blocks = copy.deepcopy(blocks)
    todo = [b for b in blocks if not translation.get(b["id"], {"skip": True})["skip"]
            and translation[b["id"]]["text"]]
    if not todo:
        return None, []
    page = page.copy()
    original, art, probability = page.copy(), np.zeros(page.shape[:2], np.uint8), None
    whole = book(" ".join(b["text"] for b in blocks))
    for block in todo:  # a word or two follows its page: "Yes?" in a book
        letters = sum(c.isalpha() for c in block["text"])
        block["book"] = book(block["text"]) if letters >= 4 else whole
        colour, flat = background(original, block["box"], block["lines"])
        block["colour"], block["flat"] = colour, flat
        mask = None
        if not (block["bubble"] and flat):
            if probability is None:
                probability = text_probability(model, original)
            found = flat and letters_on_art(original, block, probability, colour, True)
            found = found or letters_on_art(original, block, probability, colour, False)
            if found:
                mask, light, block["box"] = found
                around = (cv2.dilate(mask, np.ones((9, 9), np.uint8)) > 0) & (mask == 0)
                plain_colour = np.median(original[around], axis=0)
                flat = bool((np.abs(original[around] - plain_colour).max(axis=1) < 30).mean() > 0.97)
                block["flat"] = flat
                block["colour"] = colour = plain_colour if flat else np.full(3, 0.0 if light else 255.0)
        if mask is None:
            mask = text_mask(original, block, colour)
        if flat:
            page[mask > 0] = colour.astype(np.uint8)
        else:
            art |= mask
    if art.any():
        count, _, stats, _ = cv2.connectedComponentsWithStats(cv2.dilate(art, np.ones((41, 41), np.uint8)))
        for x, y, w, h, _ in stats[1:count]:
            part = np.zeros_like(art)
            part[y:y + h, x:x + w] = art[y:y + h, x:x + w]
            if part.any():
                inpaint(model, page, part)
    image = Image.fromarray(page)
    draw, tight = ImageDraw.Draw(image), []
    usual = np.median([l[3] - l[1] for b in todo for l in b["lines"]] or [24])
    height, width = page.shape[:2]
    scale = max(1, min(width, height / PAGE_RATIO) / BASE_SIDE)
    thin = int(THIN_MARGIN * scale) | 1
    aligns = {b["id"]: options.get(b["id"], {}).get("align") or (
        alignment(b, blocks, width) if not options.get(b["id"], {}).get("turn") else "center") for b in todo}
    prose = [line[3] - line[1] for b in todo if aligns[b["id"]] != "center" and not b["bubble"] for line in b["lines"]] or [24]
    for block in todo:
        others = [b["box"] for b in blocks if b is not block]
        bx1, by1, bx2, by2 = block["bubble"] or block["box"]
        roomy = max(thin, int(2 * AIR * min(bx2 - bx1, by2 - by1)) | 1)
        mine = options.get(block["id"], {})
        turn = mine.get("turn", 0)  # 90: reads from bottom to top, -90: from top to bottom, or STACKED
        rotation = 0 if turn == STACKED else turn
        align = aligns[block["id"]]
        if align != "center" and not turn:
            block = {**block, "box": column(block, blocks, width, height)}
            if not block["bubble"]:  # one size for a page of prose: as tall as its usual line, not each one's
                block["lines"] = [[0, 0, 0, float(np.median(prose))]]
        # white around the text first; if the line does not fit like that, as close to the outline as before
        for margin in (roomy, thin):
            how, fitted = lettering(block, free_space(page, block, block["colour"], others, margin), turn,
                                     translation[block["id"]]["text"], lang, usual, mine.get("small"), scale, align)
            if fitted[-1] or margin == thin:
                break
        (size, lines, cx, top, step, ok), face, allowed = fitted, how["face"], how["allowed"]
        if not ok:
            tight.append(block["id"])
        font = ImageFont.truetype(str(face), size)
        dark = block["colour"].mean() < 128
        fill, edge = ("white", "black") if dark else ("black", "white")
        stroke = 0 if block["flat"] and ok else max(2, size // 9)
        layer = Image.new("RGBA", (allowed.shape[1], allowed.shape[0])) if rotation else None
        pen = ImageDraw.Draw(layer) if rotation else draw
        ink = {"font": font, "fill": fill, "stroke_width": stroke, "stroke_fill": edge}
        for i, line in enumerate(lines):
            y = top + (i + 0.5) * step
            if how["align"] == "center":
                pen.text((cx, y), line, anchor="mm", **ink)
            elif how["align"] == "left" or line.endswith("\n") or i == len(lines) - 1 or not justified(line, font, how["width"]):
                pen.text((cx, y), line.rstrip("\n"), anchor="lm", **ink)
            else:  # justified: the words spread over the whole width
                words = line.split(" ")
                gap = (how["width"] - sum(font.getlength(w) for w in words)) / (len(words) - 1)
                x = cx
                for word in words:
                    pen.text((x, y), word, anchor="lm", **ink)
                    x += font.getlength(word) + gap
        if rotation:
            layer = layer.rotate(rotation, expand=True)
            image.paste(layer, (0, 0), layer)
    return image, tight


# --------------------------------------------------------------------- main

class Chapter:
    """A CBZ (chapter or whole volume), read one page at a time."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.zip = zipfile.ZipFile(self.path)
        except zipfile.BadZipFile:
            raise Stop(f"{self.path.name} is not a valid CBZ file.")
        self.files = [i.filename for i in self.zip.infolist() if not i.is_dir()]
        self.names = sorted(n for n in self.files if Path(n).suffix.lower() in IMAGES)
        if not self.names:
            raise Stop(f"{self.path.name} has no JPG, PNG, WebP or AVIF pages.")
        stems = [Path(n).stem for n in self.names]
        unique = len(set(stems)) == len(stems)
        self.keys = {n: stem if unique else str(Path(n).with_suffix("")) for n, stem in zip(self.names, stems)}
        info = next((n for n in self.files if Path(n).name.lower() == "comicinfo.xml"), None)
        self.info = self.zip.read(info).decode("utf-8", "replace") if info else None
        self.series = series_name(self.info, self.path)

    def page(self, name):
        return np.array(Image.open(io.BytesIO(self.zip.read(name))).convert("RGB"))

    def print_of(self, name):
        return hashlib.sha1(self.zip.read(name)).hexdigest()

    @property
    def analysis(self):
        return load_pages(self.path.stem)

    def translation(self, lang):
        return load_lines(self.path.stem, lang)

    def save(self, lang, translation, analysis=None):
        with DB.writing() as run:
            file = self.path.stem
            if analysis is not None:
                run("DELETE FROM pages WHERE file = ?", (file,))
                run.many("INSERT INTO pages (file, page, position, blocks) VALUES (?, ?, ?, ?)",
                         [(file, name, i, json.dumps(analysis[name], ensure_ascii=False))
                          for i, name in enumerate(self.names) if name in analysis])
            run("DELETE FROM lines WHERE file = ? AND language = ?", (file, lang))
            run.many("INSERT INTO lines (file, language, block, position, en, text, skip) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     [(file, lang, key, i, line["en"], line["text"], int(line["skip"]))
                      for i, (key, line) in enumerate(translation.items())])

    def in_other_languages(self, lang):
        with DB.reading() as run:
            return bool(run("SELECT 1 FROM lines WHERE file = ? AND language <> ? LIMIT 1", (self.path.stem, lang)))


def load_pages(file):
    """{page: [text block]}"""
    with DB.reading() as run:
        return {page: json.loads(blocks) for page, blocks in
                run("SELECT page, blocks FROM pages WHERE file = ? ORDER BY position", (file,))}


def load_lettering(file, lang):
    """{block id: {small, turn, align}} for the lines the user has set."""
    with DB.reading() as run:
        return {key: {"small": bool(small), "turn": turn, "align": align} for key, small, turn, align in
                run("SELECT block, small, turn, align FROM lettering WHERE file = ? AND language = ?", (file, lang))}


def set_lettering(file, lang, lines):
    """{block id: {small, turn, align}, or None for the usual lettering}"""
    with DB.writing() as run:
        run.many("DELETE FROM lettering WHERE file = ? AND language = ? AND block = ?", [(file, lang, k) for k in lines])
        run.many("INSERT INTO lettering (file, language, block, small, turn, align) VALUES (?, ?, ?, ?, ?, ?)",
                 [(file, lang, k, int(v["small"]), v["turn"], v.get("align", "")) for k, v in lines.items()
                  if v and (v["small"] or v["turn"] or v.get("align"))])


def load_lines(file, lang):
    """{block id: {en, text, skip}}"""
    with DB.reading() as run:
        return {key: {"en": en, "text": text, "skip": bool(skip)} for key, en, text, skip in
                run("SELECT block, en, text, skip FROM lines WHERE file = ? AND language = ? ORDER BY position", (file, lang))}


def progress(stage, done, total):
    """One line the web app reads; people get the plain messages."""
    if os.environ.get("SCANTRADARR_PROGRESS"):
        print("@@" + json.dumps({"stage": stage, "done": done, "total": total}), flush=True)


def reuse(chapter, analysis, translation, lang):
    """Take pages already read, and maybe translated, in another file: a downloader may merge chapters into
    volumes. Returns how many pages needed nothing more."""
    found, cache = 0, {}
    with DB.reading() as run:
        index = {key: (file, page) for name in chapter.names if name not in analysis for key in [chapter.print_of(name)]
                 for file, page in run("SELECT file, page FROM prints WHERE print = ?", (key,))}
    for name in chapter.names:
        if name in analysis:
            continue
        stem, old_name = index.get(chapter.print_of(name), (None, None))
        if stem is None or stem == chapter.path.stem:
            continue
        if stem not in cache:
            cache[stem] = load_pages(stem), load_lines(stem, lang)
        blocks, lines = cache[stem][0].get(old_name), cache[stem][1]
        if blocks is None:
            continue
        ids = {b["id"]: f"{chapter.keys[name]}-{i}" for i, b in enumerate(blocks, 1)}
        analysis[name] = [{**b, "id": ids[b["id"]]} for b in blocks]
        if all(old in lines for old in ids):
            translation.update({new: lines[old] for old, new in ids.items()})
            found += 1
    return found


def remember(chapter):
    """Index the finished pages by content, for reuse()."""
    prints = {chapter.print_of(name): name for name in chapter.names}
    with DB.writing() as run:
        run.many("INSERT INTO prints (print, file, page) VALUES (?, ?, ?) "
                 "ON CONFLICT (print) DO UPDATE SET file = excluded.file, page = excluded.page",
                 [(key, chapter.path.stem, name) for key, name in prints.items()])


def parts(pages, size=200):
    """Split [(page, blocks)] into runs of about `size` blocks, never inside a page."""
    total = sum(len(b) for _, b in pages)
    target = total / max(1, round(total / size))
    out, count = [[]], 0
    for page in pages:
        if count >= target:
            out.append([])
            count = 0
        out[-1].append(page)
        count += len(page[1])
    return [part for part in out if sum(len(b) for _, b in part)]


def words(text):
    return re.findall(r"[a-z]+", unicodedata.normalize("NFD", text.lower()).encode("ascii", "ignore").decode())


def already_in(chapter, names, net, lang, analysis=()):
    """Look at pages spread over the file, without Claude, and count common words."""
    own = LANGUAGES[lang]["words"]
    picks = [names[int(len(names) * (i * 0.618034 % 1))] for i in range(1, 2 * len(names))]
    target = english = seen = 0
    for name in list(dict.fromkeys(picks))[:24]:
        if name in analysis:
            texts = [b["text"] for b in analysis[name]]
        else:
            page = chapter.page(name)
            texts = [ocr(page, box)[0] for box in detect(net("detector.onnx"), page)[1]]
        found = [w for text in texts for w in words(text)]
        target += sum(w in own for w in found)
        english += sum(w in ENGLISH for w in found)
        seen += 1
        if seen >= 8 and target + english >= 60:
            break
    print(f"  language check on {seen} page(s): {target} {LANGUAGES[lang]['name']} words, {english} English words", flush=True)
    return target + english >= 15 and target >= 0.85 * (target + english)


def link(source, output):
    """Second name for the same file: takes no extra space."""
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".part")
    partial.unlink(missing_ok=True)
    try:
        os.link(source, partial)
        partial.replace(output)
    except OSError as error:
        raise Stop(f"Already in the right language, but it could not be hardlinked ({error.strerror}). "
                   "The library and the translated folder must be on the same disk, under one mounted folder.")
    finally:
        partial.unlink(missing_ok=True)  # still there if output was this link already


def release(net):
    """Free the models loaded so far, and the graphics memory they keep, for the next step. They load again if asked."""
    rapid.cache_clear()
    getattr(net, "cache_clear", lambda: None)()
    gc.collect()


def translate_chapter(path, output, model, net, lang, redo=False, series=None):
    """Read, translate and letter one file. Every step is saved, so it can stop and go on later."""
    started = time.monotonic()
    chapter = Chapter(path)
    if output.resolve() == chapter.path.resolve():
        raise Stop("The output would overwrite the original.")
    glossary, name_of = Glossary(series or chapter.series, lang), LANGUAGES[lang]["name"]
    analysis, translation = chapter.analysis, chapter.translation(lang)
    if redo:
        translation = {}
        with DB.writing() as run:
            for table in ("checks", "lettering"):
                run(f"DELETE FROM {table} WHERE file = ? AND language = ?", (chapter.path.stem, lang))
        if not chapter.in_other_languages(lang):  # the reading is shared: their lines point into it
            analysis = {}
    total = len(chapter.names)

    def save():
        chapter.save(lang, translation, analysis)

    if not redo:
        found = reuse(chapter, analysis, translation, lang)
        if found:
            print(f"  {found} page(s) already translated in another file")
        todo = [n for n in chapter.names
                if n not in analysis or any(b["id"] not in translation for b in analysis[n])]
        if 2 * len(todo) > total and already_in(chapter, todo, net, lang, analysis):
            link(chapter.path, output)
            if os.environ.get("SCANTRADARR_PROGRESS"):
                print('@@{"linked": true}')
            print(f"Already in {name_of}: linked, not translated -> {output}", flush=True)
            return

    unread = [n for n in chapter.names if n not in analysis]
    print(f"1/3 Reading: {len(unread)} of {total} pages to do", flush=True)
    for start in range(0, len(unread), 30):
        names = unread[start:start + 30]
        done = iter(range(total - len(unread) + start + 1, total + 1))
        analysis |= analyse({n: chapter.page(n) for n in names}, chapter.keys, net("detector.onnx"), model,
                            lambda: progress("read", next(done), total))
        save()
    release(net)

    waiting = [(n, analysis[n]) for n in chapter.names if any(b["id"] not in translation for b in analysis[n])]
    print(f"2/3 Translating into {name_of} with Claude Code ({model}): {sum(len(b) for _, b in waiting)} blocks", flush=True)
    translate_pages(chapter, analysis, translation, waiting, glossary, model, save)
    if translation and not glossary.data["terms"]:
        print("  learning names and terms from this chapter")
        glossary.learn(translation, chapter.path.stem, model)
    remember(chapter)
    for key, en, text, line in glossary.check(translation):
        print(f"  check {key}: glossary says {en} = {text}, line says: {line!r}")

    print("3/3 Lettering", flush=True)
    changed, tight = write(chapter, output, chapter.zip, chapter.names, net, lang, lambda i: progress("letter", i, total))
    print(f"Done: {changed} of {total} pages translated in {time.monotonic() - started:.0f} s -> {output}", flush=True)
    if tight:
        print(f"Did not fit, check by eye: {', '.join(tight)}")


def translate_pages(chapter, analysis, translation, waiting, glossary, model, save):
    """Translate the blocks of [(page, blocks)] into translation, in runs, saving after each one. The lines just before
    a run, in reading order, go with it as context."""
    runs = parts(waiting)
    order = [b["id"] for n in chapter.names for b in analysis.get(n, [])]
    for i, run in enumerate(runs):
        progress("translate", i, len(runs))
        ids = order[:order.index(run[0][1][0]["id"])]
        before = [{"en": translation[k]["en"], "text": translation[k]["text"]}
                  for k in ids if k in translation and not translation[k]["skip"]][-12:]
        translation |= translate([b for _, blocks in run for b in blocks], before, glossary, chapter.path.stem, model)
        save()
        progress("translate", i + 1, len(runs))


def overlap(a, b):
    """Intersection over union of two boxes."""
    w, h = max(0, min(a[2], b[2]) - max(a[0], b[0])), max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h
    return w * h / union if union > 0 else 0.0


def alike(a, b):
    """Whether two readings of a text say much the same: OCR noise apart, no line taken in or left out."""
    a, b = (re.sub(r"[\W_]+", "", t.lower()) for t in (a, b))
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def renumber(chapter, fresh):
    """Put a new reading of some pages ({page: blocks}) in place of the old one. A new block where an old one was (boxes
    70% the same) that says much the same takes over its lines, lettering choices and checks, in every language, with the
    English read now; what the other old blocks had is dropped. Returns how many blocks kept their translation."""
    file = chapter.path.stem
    with DB.writing() as run:
        old = {page: json.loads(blocks) for page, blocks in run("SELECT page, blocks FROM pages WHERE file = ?", (file,))
               if page in fresh}
        moved = {}
        for name, blocks in fresh.items():
            taken = set()
            for score, before, now in sorted(((overlap(o["box"], n["box"]), o["id"], n["id"]) for o in old.get(name, [])
                                              for n in blocks if alike(o["text"], n["text"])), reverse=True):
                if score >= 0.7 and before not in moved and now not in taken:
                    moved[before] = now
                    taken.add(now)
        gone = {b["id"] for blocks in old.values() for b in blocks}
        english = {b["id"]: b["text"] for blocks in fresh.values() for b in blocks}
        for table, columns in (("lines", ("language", "block", "position", "en", "text", "skip")),
                               ("lettering", ("language", "block", "small", "turn", "align")),
                               ("checks", ("language", "block", "kind", "text", "fine"))):
            rows = [dict(zip(columns, row)) for row in run(f"SELECT {', '.join(columns)} FROM {table} WHERE file = ?", (file,))
                    if row[1] in gone]
            run.many(f"DELETE FROM {table} WHERE file = ? AND block = ?", sorted({(file, row["block"]) for row in rows}))
            kept = [{**row, "block": moved[row["block"]], **({"en": english[moved[row["block"]]]} if table == "lines" else {})}
                    for row in rows if row["block"] in moved]
            run.many(f"INSERT INTO {table} (file, {', '.join(columns)}) VALUES (?, {', '.join('?' * len(columns))})",
                     [(file, *(row[c] for c in columns)) for row in kept])
        run.many("INSERT INTO pages (file, page, position, blocks) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT (file, page) DO UPDATE SET blocks = excluded.blocks",
                 [(file, name, chapter.names.index(name), json.dumps(blocks, ensure_ascii=False)) for name, blocks in fresh.items()])
    return len(moved)


def read_again(path, output, names, model, net, lang, series=None):
    """Read some pages of a finished file again, translate what is new on them, and letter them again. A block found
    where one was keeps its translation (see renumber()): only the others cost a request."""
    chapter = Chapter(path)
    unknown = [n for n in names if n not in chapter.names]
    if unknown or not output.is_file():
        raise Stop(f"Unknown page: {', '.join(unknown)}" if unknown else "This file has not been translated yet.")
    print(f"1/3 Reading {len(names)} page(s) again", flush=True)
    fresh = analyse({n: chapter.page(n) for n in names}, chapter.keys, net("detector.onnx"), model)
    release(net)
    kept = renumber(chapter, fresh)
    analysis, translation = chapter.analysis, chapter.translation(lang)
    waiting = [(n, new) for n in chapter.names if (new := [b for b in analysis.get(n, []) if b["id"] not in translation])]
    count = sum(len(b) for _, b in waiting)
    print(f"2/3 {kept} block(s) keep their translation; translating {count} into {LANGUAGES[lang]['name']}", flush=True)
    order = {b["id"]: i for i, b in enumerate(b for n in chapter.names for b in analysis.get(n, []))}

    def save():  # in reading order, which "Translate again" takes as the lines around one
        chapter.save(lang, {k: translation[k] for k in sorted(translation, key=lambda k: order.get(k, len(order)))})
    if waiting:
        translate_pages(chapter, analysis, translation, waiting, Glossary(series or chapter.series, lang), model, save)
    save()
    print("3/3 Lettering", flush=True)
    redraw(path, output, names, net, lang)
    print(f"Done: {len(names)} page(s) read again -> {output}", flush=True)


def redraw(path, output, names, net, lang):
    """Letter pages of a finished file again: some after a correction, or all of them (names=None) with what
    is saved. Claude is not asked. A whole file has its lettering checks started over, not its glossary ones."""
    chapter, everything = Chapter(path), names is None
    names, total = chapter.names if everything else names, len(chapter.names)
    unknown = [n for n in names if n not in chapter.names]
    if unknown or not output.is_file():
        raise Stop(f"Unknown page: {', '.join(unknown)}" if unknown else "This file has not been translated yet.")
    with zipfile.ZipFile(output) as finished:
        if everything:
            print("Lettering", flush=True)
        tick = (lambda i: progress("letter", i, total)) if everything else (lambda i: None)
        _, tight = write(chapter, output, finished, names, net, lang, tick, reset=everything)
    if everything:
        print(f"Done: {total} pages drawn again -> {output}", flush=True)
        if tight:
            print(f"Did not fit, check by eye: {', '.join(tight)}")


def write(chapter, output, source, names, net, lang, tick, reset=False):
    """Write the output: `names` lettered from the original, everything else copied from source."""
    analysis, translation = chapter.analysis, chapter.translation(lang)
    changed, tight, done = 0, [], 0
    options = load_lettering(chapter.path.stem, lang)
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".part")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as z:
            for name in chapter.files:
                data = None
                if name in names:
                    image, too_long = letter(chapter.page(name), analysis.get(name, []), translation, net, lang, options)
                    tight += too_long
                    if image:
                        buffer = io.BytesIO()
                        kind = {".png": "PNG", ".webp": "WEBP", ".avif": "AVIF"}.get(Path(name).suffix.lower(), "JPEG")
                        image.save(buffer, kind, **({} if kind == "PNG" else {"quality": 93}))
                        data = buffer.getvalue()
                        changed += 1
                    else:
                        data = chapter.zip.read(name)
                    done += 1
                    tick(done)
                elif Path(name).name.lower() == "comicinfo.xml":
                    data = language_info(chapter.zip.read(name).decode("utf-8"), lang).encode("utf-8")
                z.writestr(name, source.read(name) if data is None else data)
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)
    with DB.writing() as run:
        if reset:  # glossary ones stay: they are about the words, which don't change
            run("DELETE FROM checks WHERE file = ? AND language = ? AND kind = 'fit'", (chapter.path.stem, lang))
            # only recorded when translating, and such a line is still in English: keep it, not as fine
            run("UPDATE checks SET fine = 0 WHERE file = ? AND language = ? AND kind = 'missing'", (chapter.path.stem, lang))
        drawn = {b["id"] for name in names for b in analysis.get(name, [])} - set(tight)
        run.many("DELETE FROM checks WHERE file = ? AND language = ? AND kind = 'fit' AND block = ?",
                 [(chapter.path.stem, lang, key) for key in sorted(drawn)])
        flag(run, chapter.path.stem, lang, "fit", {key: translation[key]["text"] for key in tight})
    return changed, tight


def language_info(xml, lang):
    if "<LanguageISO>" in xml:
        return re.sub(r"<LanguageISO>.*?</LanguageISO>", f"<LanguageISO>{lang}</LanguageISO>", xml)
    return xml.replace("</ComicInfo>", f"  <LanguageISO>{lang}</LanguageISO>\n</ComicInfo>")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("cbz", type=Path, nargs="+", help="chapters or volumes, translated in this order")
    parser.add_argument("-o", "--output", type=Path,
                        help="a folder, or a .cbz for a single chapter (default: next to the input)")
    parser.add_argument("--lang", choices=LANGUAGES, default=os.environ.get("SCANTRADARR_LANGUAGE", "fr"),
                        help="language to translate into (default: SCANTRADARR_LANGUAGE, else fr)")
    parser.add_argument("--model", default=os.environ.get("CLAUDE_MODEL", "sonnet"), help="Claude model (default: sonnet)")
    parser.add_argument("--redo", action="store_true",
                        help="ignore the saved reading and translation, and the check for files already in that language")
    parser.add_argument("--redraw", action="store_true",
                        help="only letter a finished file again, with the saved translation, and find again what does not fit")
    parser.add_argument("--series", help="whose glossary to use (default: the series named in the file)")
    parser.add_argument("--pages", nargs="+", metavar="PAGE", help="only letter these pages again (one chapter)")
    parser.add_argument("--read-again", action="store_true",
                        help="with --pages: read them again; blocks found where they were keep their translation")
    args = parser.parse_args()
    chapters = []
    for path in args.cbz:  # a file, or a quoted pattern such as "Hell Mode/*Ch. 007[2-6]*.cbz"
        found = [path] if path.is_file() else [
            Path(f) for f in sorted(glob.glob(str(path))) if f.lower().endswith(".cbz") 
            and not re.search(r"\[[A-Z]{2}(-[A-Z]{2})?\]\.cbz$", f)]
        if not found:
            raise Stop(f"Not found: {path}")
        chapters += found
    single = args.output and args.output.suffix.lower() == ".cbz"
    if len(chapters) > 1 and (single or args.pages):
        raise Stop("This works on a single chapter.")
    if args.read_again and not args.pages:
        raise Stop("Name the pages to read again with --pages.")
    net = functools.cache(session)  # load each model once for all chapters
    for cbz in chapters:
        print(f"== {cbz.name}", flush=True)
        output = args.output if single else (args.output or cbz.parent) / f"{cbz.stem} [{args.lang.upper()}].cbz"
        if args.read_again:
            read_again(cbz, output, args.pages, args.model, net, args.lang, args.series)
        elif args.pages or args.redraw:
            redraw(cbz, output, args.pages, net, args.lang)
        else:
            translate_chapter(cbz, output, args.model, net, args.lang, args.redo, args.series)
        release(net)  # the next file reads first: it needs the memory the lettering took


if __name__ == "__main__":
    try:
        main()
    except PlanLimit as limit:
        print(f"Claude plan limit: {limit}", file=sys.stderr)
        sys.exit(PLAN_LIMIT)
    except (Stop, db.Unavailable, config.ConfigError) as problem:
        sys.exit(str(problem))

"""Web app around translate.py: library, queue, page review, glossary.

Settings: config.yaml in the data folder (see config.py), also edited by the Settings screen.
Environment:
  SCANTRADARR_DATA      settings, models, and the SQLite database when there is no PostgreSQL (see db.py)
  SCANTRADARR_POSTGRES_PASSWORD   used instead of the password in config.yaml
  SCANTRADARR_CONFIG    another place for config.yaml
  SCANTRADARR_LIBRARY, SCANTRADARR_OUT, SCANTRADARR_LANGUAGE, SCANTRADARR_MODELS_URL
                        values for the settings that config.yaml doesn't have, so for the first start
  SCANTRADARR_METRICS_PORT   optional: metrics for Prometheus on this port, without login (see metrics.py)
  OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, PUBLIC_URL   single sign-on
  OIDC_GROUP      optional: only members of this group may sign in
  SCANTRADARR_NO_LOGIN=1   no sign-on at all, for trying it out on your own computer
"""

import hashlib
import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from httpx2 import HTTPError
from joserfc.errors import JoseError
from PIL import Image
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

import config
import db
import metrics
import translate as T

HERE = Path(__file__).resolve().parent
RELEASE = "0.12.1"  # shown in the sidebar; release.yml refuses a tag that says something else
CONFIG = T.CONFIG
try:
    saved, own = config.load(CONFIG)
    SERIES_LANGUAGE = {name: v["language"] for name, v in own.items() if "language" in v}  # those that don't follow LANGUAGE
    SERIES_AUTOMATIC = {name: v["automatic"] for name, v in own.items() if "automatic" in v}
    AUTOMATIC = config.automatic(CONFIG)
    PARALLEL = config.parallel(CONFIG)
    os.environ.pop("SCANTRADARR_DATABASE", None)
    T.DB.open()
    os.environ["SCANTRADARR_DATABASE"] = json.dumps(T.DB.server)  # for translate.py
except (config.ConfigError, db.Unavailable) as error:
    sys.exit(str(error))


def first(key, variable, default):
    return saved.get(key) or os.environ.get(variable) or default


LIBRARY = Path(first("library", "SCANTRADARR_LIBRARY", "/media/mangas")).resolve()
OUT = Path(first("translated", "SCANTRADARR_OUT", "/media/mangas_translated")).resolve()  # see language_folder()
LANGUAGE = first("language", "SCANTRADARR_LANGUAGE", "fr")
WANTED = list(dict.fromkeys([LANGUAGE, *saved.get("languages", [])]))  # checked in Settings; only supported ones are used
MODELS_URL = first("models_url", "SCANTRADARR_MODELS_URL", T.model_files.ADDRESS).rstrip("/")
os.environ["SCANTRADARR_MODELS_URL"] = MODELS_URL  # for translate.py
for code in (LANGUAGE, *SERIES_LANGUAGE.values()):
    if code not in T.LANGUAGES:
        sys.exit(f"Unknown language {code}. Supported: {', '.join(T.LANGUAGES)}")
for code in WANTED:
    if code not in T.LANGUAGES and code not in T.PLANNED:
        sys.exit(f"Unknown language {code} under languages. Known: {', '.join(T.LANGUAGES | T.PLANNED)}")
COMMAND = [sys.executable, str(HERE / "translate.py")]
SESSION_HOURS = 12
RETRY_MINUTES = 30  # after the Claude plan's limit was hit


SETTLED_SECONDS = 600  # a library file that changed more recently may still be being copied
DRAWERS = 1  # files that are drawn again at the same time, besides the translations
LOOK_SECONDS = 600     # how long to wait before looking again for files to translate automatically


def language_of(series):
    return SERIES_LANGUAGE.get(series, LANGUAGE)


def is_automatic(series):
    return SERIES_AUTOMATIC.get(series, AUTOMATIC["series"] == "all")


def night(now=None):
    """The day on which the current automatic period started, or None outside of it. It may pass midnight."""
    if not AUTOMATIC["enabled"]:
        return None
    now = now or datetime.now()
    start, end, time_now = AUTOMATIC["from"], AUTOMATIC["until"], now.strftime("%H:%M")
    if start < end:
        return now.date().isoformat() if start <= time_now < end else None
    if time_now >= start:
        return now.date().isoformat()
    return (now.date() - timedelta(days=1)).isoformat() if time_now < end else None


# ------------------------------------------------------------------ library

def original(rel):
    """The library file for a relative path sent by the browser."""
    path = (LIBRARY / rel).resolve()
    if not path.is_relative_to(LIBRARY) or path.suffix.lower() != ".cbz" or not path.is_file():
        raise HTTPException(404, "This file is not in the library any more.")
    return path


def language_folder(lang, out=None):
    """Everything translated into one language: /media/mangas_translated becomes /media/mangas_translated_fr."""
    out = out or OUT
    return out.with_name(f"{out.name}_{lang}")


def translated(rel, lang=None):
    """Where the translation of a library file goes: same name, in the folder of its series and language."""
    parts = Path(rel).parts
    if len(parts) != 2 or ".." in parts or parts[0] == "/" or Path(rel).suffix.lower() != ".cbz":
        raise HTTPException(404, "Unknown file.")
    return language_folder(lang or language_of(parts[0])) / parts[0] / parts[1]


def translated_folders():
    """[(series, language, folder)] for what is already there."""
    return [(folder.name, lang, folder) for lang in T.LANGUAGES for folder in language_folder(lang).glob("*")
            if folder.is_dir() and not folder.name.startswith(".")]


def describe(name):
    """Label and sort key from a file name: volumes first, then chapters."""
    stem = Path(name).stem
    found = re.search(r"\b(Vol|Ch)(?:apter|ume)?\.?\s*(\d+(?:\.\d+)?)(?!.*\b(?:Vol|Ch)\b)", stem, re.I)
    if not found:
        return stem, (2, 0, stem)
    volume, number = found[1].lower() == "vol", float(found[2])
    return f"{'Vol.' if volume else 'Ch.'} {number:g}", (0 if volume else 1, number, stem)


def library():
    series = {}
    places = [(path.parent.name, "original", path) for path in LIBRARY.glob("*/*.cbz")]
    places += [(name, "translated", path) for name, lang, folder in translated_folders() if lang == language_of(name)
               for path in folder.glob("*.cbz")]
    for name, side, path in places:
        rel = f"{name}/{path.name}"
        item = series.setdefault(name, {}).setdefault(rel, {"path": rel, "original": False, "translated": False})
        item[side] = True
        if side == "original":
            item["size"] = path.stat().st_size
        elif item["original"]:  # already in the right language in the library, so it was only linked
            item["linked"] = path.samefile(LIBRARY / rel)
    out = []
    for name in sorted(series, key=str.lower):
        files = sorted(series[name].values(), key=lambda f: describe(f["path"])[1])
        for f in files:
            f["label"], key = describe(f["path"])
            f["volume"] = key[0] == 0
        out.append({"name": name, "language": language_of(name), "own_language": name in SERIES_LANGUAGE,
                    "automatic": is_automatic(name), "own_automatic": SERIES_AUTOMATIC.get(name), "scheduled": AUTOMATIC["enabled"],
                    "files": [f for f in files if f["original"]],
                    "orphans": [f for f in files if not f["original"]]})
    return out


def next_automatic(skip, after):
    """The next file to translate without being asked. Series take turns: the one after `after` comes first."""
    series = [s for s in library() if is_automatic(s["name"])]
    turn = next((i for i, s in enumerate(series) if s["name"].lower() > after.lower()), 0)
    for s in series[turn:] + series[:turn]:
        for f in s["files"]:
            if not f["translated"] and f["path"] not in skip \
                    and time.time() - (LIBRARY / f["path"]).stat().st_mtime >= SETTLED_SECONDS:
                return f["path"]


def cover(series):
    """Small version of the first page of the first volume (or chapter), kept in the data folder."""
    folder = (LIBRARY / series).resolve()
    if folder.parent != LIBRARY or not folder.is_dir():
        raise HTTPException(404, "This series is not in the library.")
    files = sorted(folder.glob("*.cbz"), key=lambda p: describe(p.name)[1])
    if not files:
        raise HTTPException(404, "This series has no files.")
    key = hashlib.sha1(f"{files[0]}{files[0].stat().st_mtime_ns}".encode()).hexdigest()
    small = T.DATA / "covers" / f"{key}.jpg"
    if not small.is_file():
        chapter = T.Chapter(files[0])
        image = Image.open(io.BytesIO(chapter.zip.read(chapter.names[0]))).convert("RGB")
        image.thumbnail((480, 900))
        small.parent.mkdir(parents=True, exist_ok=True)
        partial = small.with_name(f"{key}.{uuid.uuid4().hex}.part")
        image.save(partial, "JPEG", quality=85)
        partial.replace(small)
    return small


# -------------------------------------------------------------------- queue

class Queue:
    """Each translation is a separate process: it frees the graphics memory when it ends, and can be cancelled. One at a
    time unless Settings says more (PARALLEL). Saved in the database at every change."""

    def __init__(self):
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.processes = {}  # item id -> its process, while it runs
        self.claimed = {}  # id -> is it a redraw, for the items a worker has taken
        self.looking = False  # a worker is choosing a file for the schedule
        self.closing = False
        self.look_after = 0  # when to look again for files to translate automatically
        self.load()

    def load(self):
        with T.DB.reading() as run:
            self.stored = {key: (position, data) for key, position, data in
                           run("SELECT id, position, data FROM queue ORDER BY position")}
            paused = run("SELECT value FROM state WHERE key = 'paused'")
            automatic = run("SELECT value FROM state WHERE key = 'automatic'")
        self.items = [json.loads(data) for _, data in self.stored.values()]
        self.paused = json.loads(paused[0][0]) if paused else None
        # the last automatic period: how many files it did, those you stopped, and the series whose turn it was
        self.tonight = json.loads(automatic[0][0]) if automatic else {"night": None, "done": 0, "stopped": [], "series": ""}
        for item in self.items:
            if item["state"] == "running":  # the app was restarted meanwhile
                item["state"] = "waiting"
        self.checks_from_logs()

    def checks_from_logs(self):
        """Once: before the checks table, what did not fit was only written in the logs."""
        with T.DB.writing() as run:
            if run("SELECT 1 FROM state WHERE key = 'checks'"):
                return
            run("INSERT INTO state (key, value) VALUES ('checks', '1')")
            for item in self.items:
                file, lang = Path(item["path"]).stem, item["language"]
                keys = [key for line in item["log"] if line.startswith("Did not fit, check by eye: ")
                        for key in line.split(": ", 1)[1].split(", ")]
                if keys and item["state"] == "done":
                    texts = dict(run("SELECT block, text FROM lines WHERE file = ? AND language = ?", (file, lang)))
                    T.flag(run, file, lang, "fit", {key: texts[key] for key in keys if key in texts})

    @property
    def process(self):
        return next(iter(self.processes.values()), None)

    def start(self):
        # always as many workers as the most Settings allows, and one more for drawing: those not needed just wait
        self.threads = [threading.Thread(target=self.run, daemon=True) for _ in range(config.PARALLEL_MAX + DRAWERS)]
        for thread in self.threads:
            thread.start()

    def alive(self):
        return all(thread.is_alive() for thread in self.threads)

    def stop(self):
        with self.wake:
            self.closing = True
            self.kill()
            self.wake.notify_all()
        end = time.monotonic() + 15
        for thread in self.threads:
            thread.join(timeout=max(0, end - time.monotonic()))

    def save(self):
        """Write the items that changed. If the database is away, the queue goes on in memory and the next save catches up."""
        now, last = {}, 0
        for item in self.items:
            known = self.stored.get(item["id"])
            last = known[0] if known and known[0] > last else last + 1  # positions only grow along the list
            now[item["id"]] = (last, json.dumps(item, ensure_ascii=False))
        try:
            with T.DB.writing() as run:
                run.many("DELETE FROM queue WHERE id = ?", [(key,) for key in self.stored.keys() - now.keys()])
                run.many("INSERT INTO queue (id, position, data) VALUES (?, ?, ?) "
                         "ON CONFLICT (id) DO UPDATE SET position = excluded.position, data = excluded.data",
                         [(key, *value) for key, value in now.items() if self.stored.get(key) != value])
                run.many("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                         [("paused", json.dumps(self.paused)), ("automatic", json.dumps(self.tonight))])
            self.stored = now
        except (db.Unavailable, config.ConfigError) as error:
            print(f"The queue could not be saved. {error}", file=sys.stderr, flush=True)

    def view(self):
        with self.lock:
            return {"items": [dict(i, label=describe(i["path"])[0], series=Path(i["path"]).parent.name)
                              for i in self.items], "paused": self.paused,
                    "automatic": {**AUTOMATIC, "now": night() is not None,
                                  "done": self.tonight["done"] if night() in (None, self.tonight["night"]) else 0}}

    def active(self, rel):
        with self.lock:
            return next((i for i in self.items if i["path"] == rel and i["state"] in ("waiting", "running")), None)

    def add(self, rels, redo=False, automatic=False, redraw=False, pages=None):
        """pages: only read these pages of a finished file again, and translate what is new on them."""
        with self.wake:
            for rel in rels:
                if known := self.active(rel):
                    known["automatic"] = known.get("automatic", False) and automatic  # asked for by hand: it stays
                    if pages and known.get("pages") and known["state"] == "waiting":
                        known["pages"] = sorted(set(known["pages"]) | set(pages))
                    continue
                self.items = [i for i in self.items if i["path"] != rel]
                self.items.append({"id": uuid.uuid4().hex, "path": rel, "state": "waiting", "redo": redo, "automatic": automatic, "redraw": redraw,
                                   "pages": pages or None,
                                   "language": language_of(Path(rel).parent.name),
                                   "stage": None, "done": 0, "total": 0, "message": "", "log": [], "linked": False,
                                   "started": None, "finished": None})
            self.save()
            self.wake.notify_all()

    def seen(self, key):
        with self.lock:
            item = next((i for i in self.items if i["id"] == key and i["state"] == "failed"), None)
            if not item:
                raise HTTPException(404, "This file is not in the history any more.")
            item["seen"] = True
            self.save()

    def remove(self, key):
        """Cancel a running or waiting file, or clear a finished one."""
        with self.wake:
            item = next((i for i in self.items if i["id"] == key), None)
            if not item:
                raise HTTPException(404, "This file is not in the queue any more.")
            self.items.remove(item)
            if item.get("automatic") and item["state"] in ("waiting", "running"):
                self.tonight["stopped"].append(item["path"])  # or it would come back at once
            if item["state"] == "running":
                self.kill(key)
            self.save()

    def pause(self, message, minutes=None):
        self.paused = {"message": message, "until": time.time() + minutes * 60 if minutes else None}

    def resume(self):
        with self.wake:
            self.paused = None
            self.save()
            self.wake.notify_all()

    def kill(self, key=None):
        """Stop one running file, or all of them."""
        for found, process in list(self.processes.items()):
            if key in (None, found) and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)  # claude runs in the same group
                except ProcessLookupError:
                    pass

    def next(self):
        """Wait for something to do: what you asked for first, then what the schedule allows."""
        while True:
            with self.wake:
                if self.closing:
                    return None
                wait = 30 if AUTOMATIC["enabled"] else None
                if self.paused and self.paused["until"]:
                    left = self.paused["until"] - time.time()
                    if left <= 0:
                        self.paused = None
                        self.save()
                    else:
                        wait = min(left, wait or left)
                self.drop_late()
                # drawing again has a worker of its own, and doesn't need Claude: it goes on while translations fill all theirs
                drawing = sum(self.claimed.values())
                room = len(self.claimed) - drawing < PARALLEL
                waiting = [i for i in self.items if i["state"] == "waiting" and i["id"] not in self.claimed
                           and (drawing < DRAWERS if i.get("redraw") else room and not self.paused)]
                if waiting:
                    item = min(waiting, key=lambda i: i.get("automatic", False))
                    self.claimed[item["id"]] = bool(item.get("redraw"))
                    return item
                if not room or self.paused or not self.automatic_left() or time.time() < self.look_after:
                    self.wake.wait(wait)
                    continue
                if self.looking:  # one worker at a time chooses, or they would add the same files twice
                    self.wake.wait(wait)
                    continue
                self.looking = True
                skip = {i["path"] for i in self.items if i["state"] in ("failed", "waiting", "running")} | set(self.tonight["stopped"])
                turn = self.tonight["series"]
            try:
                path = next_automatic(skip, turn)  # reads the disk: without the lock, so that the app still answers
            except OSError as error:  # a file that has just gone, or a disk that is away
                print(f"Automatic translation: {error}", file=sys.stderr, flush=True)
                path = None
            finally:
                self.looking = False
            with self.wake:
                self.wake.notify_all()
                if path and self.automatic_left() and not self.closing:
                    self.tonight["series"] = Path(path).parent.name
                    self.add([path], automatic=True)
                else:
                    self.look_after = time.time() + LOOK_SECONDS

    def look_again(self):
        with self.wake:
            self.look_after = 0
            self.wake.notify_all()

    def automatic_left(self):
        """How many more files the schedule may translate now."""
        now = night()
        if now and now != self.tonight["night"]:
            self.tonight = {"night": now, "done": 0, "stopped": [], "series": self.tonight["series"]}
        busy = sum(1 for i in self.items if i.get("automatic") and i["state"] in ("waiting", "running"))  # they will count
        return max(0, AUTOMATIC["files"] - self.tonight["done"] - busy) if now else 0

    def count_automatic(self, item):
        if item.get("automatic"):
            self.tonight["done"] += 1

    def drop_late(self):
        """After the period, what the schedule added and could not finish leaves the queue. What is done of it is kept."""
        if not night() and any(i["state"] == "waiting" and i.get("automatic") for i in self.items):
            self.items = [i for i in self.items if i["state"] != "waiting" or not i.get("automatic")]
            self.save()

    def run(self):
        while item := self.next():
            try:
                self.translate(item)
            except Exception as error:  # keep the queue alive whatever happens to one file
                with self.lock:
                    item.update(state="failed", message=str(error), finished=time.time())
                    metrics.count("files_total", language=item["language"], result="failed")
                    self.count_automatic(item)
                    self.save()
            finally:
                with self.wake:
                    self.claimed.pop(item["id"], None)
                    self.wake.notify_all()  # a worker may take the next file

    def translate(self, item):
        source, target = LIBRARY / item["path"], translated(item["path"], item["language"])
        if not source.is_file():
            raise RuntimeError("This file is not in the library any more.")
        folder = language_folder(item["language"])
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise RuntimeError(f"The translated folder {folder} can't be created ({error.strerror}). Check it in Settings.")
        redraw = item.get("redraw", False)
        command = COMMAND + [str(source), "-o", str(target), f"--series={source.parent.name}",
                             "--lang", item["language"]] + (["--redo"] if item["redo"] else []) + (["--redraw"] if redraw else []) \
            + (["--read-again", "--pages", *item["pages"]] if item.get("pages") else [])
        with self.lock:
            if item not in self.items or self.closing:
                return
            item.update(state="running", stage="read", done=0, total=0, message="", log=[], started=time.time())
            self.processes[item["id"]] = process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                env={**os.environ, "SCANTRADARR_PROGRESS": "1", "PYTHONUNBUFFERED": "1",
                     **({"SCANTRADARR_CPU": "1"} if redraw and self.processes else {})},  # the graphics memory is in use
                start_new_session=True)
            self.save()
        since = time.monotonic()
        for line in process.stdout:
            line = line.rstrip()
            with self.lock:
                if line.startswith("@@"):
                    news = json.loads(line[2:])
                    if "count" in news:
                        name, value, labels = news["count"]
                        metrics.count(name, value, **labels)
                        continue
                    if news.get("stage", item["stage"]) != item["stage"]:
                        since = self.spent(item, since)
                    item.update(news)
                elif line:
                    item["log"] = (item["log"] + [line])[-200:]
        code = process.wait()
        with self.lock:
            self.processes.pop(item["id"], None)
            self.spent(item, since)
            if self.closing:
                item["state"] = "waiting"
            elif item not in self.items:
                return  # cancelled
            else:
                last = item["log"][-1] if item["log"] else f"Stopped with code {code}."
                if code == 0:
                    item.update(state="done", redo=False, finished=time.time())
                    if not redraw and not item.get("pages"):
                        metrics.count("files_total", language=item["language"], result="linked" if item["linked"] else "translated")
                    if not item["linked"] and not redraw:  # neither costs anything
                        self.count_automatic(item)
                    if not item["linked"] and not redraw and item["stage"] == "letter":  # the only stage that always counts all pages
                        metrics.count("pages_total", item["total"], language=item["language"])
                elif code == T.PLAN_LIMIT:
                    item.update(state="waiting", redo=False)  # what is done is kept
                    self.pause(last, RETRY_MINUTES)
                else:
                    item.update(state="failed", message=last, finished=time.time())
                    metrics.count("files_total", language=item["language"], result="failed")
                    self.count_automatic(item)
                    if last.startswith("Claude Code:"):  # every other file would fail too
                        self.pause(last)
            self.save()

    def spent(self, item, since):
        now = time.monotonic()
        metrics.count("stage_seconds_total", now - since, stage=item["stage"])
        return now


# ------------------------------------------------------------------ metrics

METRICS_PORT = os.environ.get("SCANTRADARR_METRICS_PORT", "")
if METRICS_PORT and not (METRICS_PORT.isdecimal() and 0 < int(METRICS_PORT) < 65536):
    sys.exit("SCANTRADARR_METRICS_PORT must be a port number.")
LIBRARY_SECONDS = 300  # how long the count of the library is kept: it reads the disk
library_count = {"until": 0, "gauges": []}


def library_gauges():
    if time.monotonic() >= library_count["until"]:
        files = dict.fromkeys(T.LANGUAGES, 0)
        ready = dict(files)
        for series in library():
            files[series["language"]] += len(series["files"])
            ready[series["language"]] += sum(f["translated"] for f in series["files"])
        library_count.update(until=time.monotonic() + LIBRARY_SECONDS, gauges=[
            (name, {"language": lang}, n) for name, found in (("library_files", files), ("library_translated_files", ready))
            for lang, n in found.items()])
    return library_count["gauges"]


def gauges():
    with queue.lock:
        states = [i["state"] for i in queue.items]
        started = next((i["started"] for i in queue.items if i["state"] == "running"), None)
        paused = queue.paused and ("plan_limit" if queue.paused["until"] else "error")
    try:
        with T.DB.reading() as run:
            run("SELECT value FROM state WHERE key = 'version'")
        up = 1
    except (db.Unavailable, config.ConfigError):
        up = 0
    try:
        counted = library_gauges()
    except OSError as error:  # without these, rather than nothing at all
        print(f"Metrics: the library can't be read ({error}).", flush=True)
        counted = []
    return [("database_up", {}, up), *counted,
            *(("queue_files", {"state": state}, states.count(state)) for state in ("waiting", "running", "failed")),
            *(("queue_paused", {"reason": reason}, int(paused == reason)) for reason in ("plan_limit", "error")),
            ("running_seconds", {}, time.time() - started if started else 0)]


# ------------------------------------------------------------------- review

redrawing = threading.Lock()


def problems(lines, terms, checks):
    """{block id: [{kind, message, about}]} for the lines of one file. checks: {(block id, kind): (text, fine)}"""
    found = {}
    for (key, kind), (text, fine) in checks.items():
        line = lines.get(key)
        if fine or not line or line["text"] != text or line["skip"] != (kind == "missing"):
            continue  # accepted, or changed since
        if kind == "fit":
            found.setdefault(key, []).append({"kind": kind, "message": "Too long for its space", "about": text})
        elif kind == "missing":
            found.setdefault(key, []).append({"kind": kind, "message": "Claude gave no translation, so it is still in English", "about": text})
    odd = {}
    for key, en, text, _ in T.check_terms(terms, lines):
        odd.setdefault(key, []).append(f"{en} = {text}")
    for key, pairs in odd.items():
        about = f"{', '.join(pairs)}: {lines[key]['text']}"
        if checks.get((key, "glossary")) != (about, 1):
            found.setdefault(key, []).append({"kind": "glossary", "message": f"The glossary says {', '.join(pairs)}", "about": about})
    return found


def checks_of(run, file, lang):
    return {(key, kind): (text, fine) for key, kind, text, fine in
            run("SELECT block, kind, text, fine FROM checks WHERE file = ? AND language = ?", (file, lang))}


attention_lock = threading.Lock()
attention_known = {}  # {path: (what it was made from, its lines)}: most files don't change between two visits


def attention():
    """All that waits for a decision of the user."""
    with queue.lock:
        stopped = queue.paused["message"] if queue.paused and not queue.paused["until"] else None
        failed = [{"id": i["id"], "path": i["path"], "series": Path(i["path"]).parent.name, "label": describe(i["path"])[0],
                   "message": i["message"]} for i in queue.items if i["state"] == "failed" and not i.get("seen")]
        busy = {i["path"] for i in queue.items if i["state"] in ("waiting", "running")}
    ready = [(s, f) for s in library() for f in s["files"]
             if f["translated"] and not f.get("linked") and f["path"] not in busy]
    files, known = [], {}
    with attention_lock, T.DB.reading() as run:
        terms, checks = {}, {}
        for series, lang, en, text in run("SELECT series, language, en, text FROM terms"):
            terms.setdefault((series, lang), {})[en] = text
        for file, lang, *row in run("SELECT file, language, block, kind, text, fine FROM checks"):
            checks.setdefault((file, lang), {})[row[0], row[1]] = (row[2], row[3])
        for s, f in ready:
            path, lang, stem = f["path"], s["language"], Path(f["path"]).stem
            words, mine = terms.get((s["name"], lang), {}), checks.get((stem, lang), {})
            try:
                version = translated(path, lang).stat().st_mtime_ns
            except OSError:
                continue  # gone since
            made_from = (lang, version, hash(frozenset(words.items())), hash(frozenset(mine.items())))
            if attention_known.get(path, (None,))[0] != made_from:
                lines = {key: {"en": en, "text": text, "skip": bool(skip)} for key, en, text, skip in
                         run("SELECT block, en, text, skip FROM lines WHERE file = ? AND language = ?", (stem, lang))}
                found, out = problems(lines, words, mine), []
                for position, blocks in run("SELECT position, blocks FROM pages WHERE file = ? ORDER BY position", (stem,)) if found else ():
                    out += [{"id": b["id"], "page": position + 1, "en": lines[b["id"]]["en"], "text": lines[b["id"]]["text"],
                             "problems": found[b["id"]]} for b in json.loads(blocks) if b["id"] in found]
                attention_known[path] = (made_from, out)
            known[path] = attention_known[path]
            if known[path][1]:
                files.append({"path": path, "series": s["name"], "label": f["label"], "language": lang,
                              "version": version // 10**9, "lines": known[path][1]})
        attention_known.clear()
        attention_known.update(known)
    return {"stopped": stopped, "failed": failed, "files": files,
            "count": bool(stopped) + len(failed) + sum(len(f["lines"]) for f in files)}


def accept(rel, keys):
    """These lines are fine as they are. They come back only if they change."""
    original(rel)
    series, stem = Path(rel).parent.name, Path(rel).stem
    lang = language_of(series)
    lines, terms = T.load_lines(stem, lang), T.Glossary(series, lang).merged()["terms"]
    with T.DB.writing() as run:
        found = problems(lines, terms, checks_of(run, stem, lang))
        for key in keys:
            for problem in found.get(key, []):
                T.flag(run, stem, lang, problem["kind"], {key: problem["about"]}, fine=1)


def crop(rel, key):
    """The part of a translated page around one line."""
    for page, blocks in T.load_pages(original(rel).stem).items():
        box = next((b["box"] for b in blocks if b["id"] == key), None)
        if box:
            break
    else:
        raise HTTPException(404, "This line does not exist any more.")
    try:
        with zipfile.ZipFile(translated(rel)) as z:
            image = Image.open(io.BytesIO(z.read(page))).convert("RGB")
    except (KeyError, OSError, zipfile.BadZipFile):
        raise HTTPException(404, "This page could not be read.")
    x1, y1, x2, y2 = box
    margin = max(40, (x2 - x1) // 3, (y2 - y1) // 3)
    part = image.crop((max(0, x1 - margin), max(0, y1 - margin), min(image.width, x2 + margin), min(image.height, y2 + margin)))
    part.thumbnail((480, 480))
    out = io.BytesIO()
    part.save(out, "JPEG", quality=85)
    return out.getvalue()


def review(rel):
    chapter, series = T.Chapter(original(rel)), Path(rel).parent.name
    lang = language_of(series)
    analysis, translation = chapter.analysis, chapter.translation(lang)
    if not analysis or not translation:
        raise HTTPException(404, "This file has not been translated yet.")
    with T.DB.reading() as run:
        checks = checks_of(run, chapter.path.stem, lang)
    options = T.load_lettering(chapter.path.stem, lang)
    found = problems(translation, T.Glossary(series, lang).merged()["terms"], checks)
    odd = {key: ". ".join(p["message"] for p in mine) for key, mine in found.items()}
    off_glossary = {key for key, mine in found.items() if any(p["kind"] == "glossary" for p in mine)}
    return {"path": rel, "label": describe(rel)[0], "series": series, "language": lang,
            "version": int(translated(rel).stat().st_mtime) if translated(rel).is_file() else 0,
            "pages": [{"name": name, "lines": [
                {"id": b["id"], "box": b["box"], "en": b["text"], "warning": odd.get(b["id"]), "glossary": b["id"] in off_glossary,
                 "text": translation.get(b["id"], {}).get("text", ""),
                 "skip": translation.get(b["id"], {}).get("skip", True),
                 **options.get(b["id"], {"small": False, "turn": 0, "align": ""})} for b in analysis.get(name, [])]}
                for name in chapter.names]}


retranslating = threading.Lock()


def suggest(rel, key, note):
    """Ask Claude for another translation of one line. The user decides whether to save it."""
    original(rel)
    series, stem = Path(rel).parent.name, Path(rel).stem
    lang = language_of(series)
    lines = T.load_lines(stem, lang)
    if key not in lines:
        raise HTTPException(404, "This line does not exist any more. Reload the page.")
    if not retranslating.acquire(blocking=False):
        raise HTTPException(409, "Claude is already translating a line. Try again in a moment.")
    try:
        glossary = T.Glossary(series, lang)
        try:
            text = T.retranslate(lines, key, note.strip(), glossary, os.environ.get("CLAUDE_MODEL", "sonnet"))
        except T.PlanLimit as limit:
            raise HTTPException(429, f"Claude plan limit: {limit}")
    finally:
        retranslating.release()
    odd = T.check_terms(glossary.merged()["terms"], {key: {"en": lines[key]["en"], "text": text, "skip": False}})
    return {"text": text, "warning": f"The glossary says {', '.join(f'{en} = {fr}' for _, en, fr, _ in odd)}" if odd else None}


def correct(rel, page, lines):
    """Save corrected lines of one page and letter that page again."""
    chapter, lang = T.Chapter(original(rel)), language_of(Path(rel).parent.name)
    if queue.active(rel):
        raise HTTPException(409, "This file is in the queue. Correct it once it is done.")
    with redrawing:
        known = {b["id"]: b for b in chapter.analysis.get(page, [])}
        if not lines or any(key not in known for key in lines):
            raise HTTPException(404, "This line does not exist any more. Reload the page.")
        if any(line.get("turn", 0) not in (0, 90, -90, T.STACKED) for line in lines.values()):
            raise HTTPException(422, "Choose a text direction from the list.")
        if any(line.get("align", "") not in T.ALIGNMENTS for line in lines.values()):
            raise HTTPException(422, "Choose an alignment from the list.")
        translation = chapter.translation(lang)
        before = json.loads(json.dumps(translation))
        for key, line in lines.items():
            text = str(line.get("text", "")).strip()
            translation[key] = {"en": known[key]["text"], "text": text, "skip": bool(line.get("skip")) or not text}
        chapter.save(lang, translation)
        options = T.load_lettering(chapter.path.stem, lang)
        T.set_lettering(chapter.path.stem, lang, {key: {"small": bool(line.get("small")), "turn": int(line.get("turn", 0)),
                                                        "align": line.get("align", "")}
                                                  for key, line in lines.items()})
        env = {**os.environ}
        if queue.process:
            env["SCANTRADARR_CPU"] = "1"  # leave the graphics memory to the translation that is running
        try:
            run = subprocess.run(COMMAND + [str(chapter.path), "-o", str(translated(rel)), "--lang", lang, "--pages", page],
                                 capture_output=True, text=True, env=env, timeout=300)
            problem = None if run.returncode == 0 else (run.stderr.strip().splitlines() or ["no details"])[-1]
        except subprocess.TimeoutExpired:
            problem = "it took more than 5 minutes"
        if problem:
            chapter.save(lang, before)
            T.set_lettering(chapter.path.stem, lang, {key: options.get(key) for key in lines})
            raise HTTPException(500, f"The page could not be redrawn, so nothing was changed: {problem}")


# ----------------------------------------------------------------- settings

def link_problem():
    """Try a real hardlink: two mounts of one disk look the same but refuse it."""
    sample = next(LIBRARY.glob("*/*.cbz"), None)
    folder = language_folder(LANGUAGE)
    if not sample or not folder.is_dir():
        return None
    probe = folder / f".link-test-{uuid.uuid4().hex}"
    try:
        os.link(sample, probe)
        probe.unlink()
    except OSError as error:
        return ("Files that are already translated can't be hardlinked between these folders "
                f"({error.strerror}). Put both on the same disk, under one mounted folder.")


def settings():
    return {"library": str(LIBRARY), "out": str(OUT), "library_missing": not LIBRARY.is_dir(),
            "out_missing": not language_folder(LANGUAGE).is_dir(), "warning": link_problem(),
            "language": LANGUAGE, "languages": WANTED, "models": MODELS_URL, "config": str(CONFIG), "automatic": AUTOMATIC,
            "parallel": PARALLEL, "parallel_max": config.PARALLEL_MAX, "database": T.DB.where, "password_from_environment": bool(db.password_from_environment()),
            "postgres": T.DB.server and {**{k: v for k, v in T.DB.server.items() if k != "password"},
                                         "has_password": bool(T.DB.server["password"])}}


def current():
    return ({"library": str(LIBRARY), "translated": str(OUT), "language": LANGUAGE, "languages": list(WANTED),
             "models_url": MODELS_URL},
            {name: {key: own[name] for key, own in (("language", SERIES_LANGUAGE), ("automatic", SERIES_AUTOMATIC)) if name in own}
             for name in SERIES_LANGUAGE.keys() | SERIES_AUTOMATIC.keys()})


written = current()  # what config.yaml is known to say
config_lock = threading.Lock()


def save_settings():
    global written
    now = current()
    try:
        config.update(CONFIG, written[0], now[0], written[1], now[1])
    except (config.ConfigError, OSError) as error:
        raise HTTPException(500, f"The change could not be written to {CONFIG} ({error}). It is lost when the app restarts.")
    written = now


def check_config():
    try:
        config.check_writable(CONFIG)
    except config.ConfigError as error:
        raise HTTPException(409, str(error))


def known_language(code):
    if code not in T.LANGUAGES:
        raise HTTPException(422, f"Only {', '.join(l['name'] for l in T.LANGUAGES.values())} is supported for now.")
    return code


def check_models(address):
    address = address.strip().rstrip("/")
    if address == MODELS_URL:
        return address
    if not re.fullmatch(r"https?://[^\s?#]+", address):
        raise HTTPException(422, "Models address: start with https:// or http://.")
    try:
        T.model_files.ask(address, "detector.onnx", "HEAD").close()
    except (OSError, ValueError) as error:
        raise HTTPException(422, f"Models address: {address}/detector.onnx can't be downloaded ({error}).")
    return address


if not CONFIG.exists():
    config.create(CONFIG, *current())


def make_folder(folder):
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise HTTPException(422, f"Translated folder: {folder} can't be created ({error.strerror}).")
    if not os.access(folder, os.W_OK | os.X_OK):
        raise HTTPException(422, f"Translated folder: the app may not write in {folder}.")


def change_folders(library_path, out_path, language):
    global LIBRARY, OUT

    def check(text, name):
        if not text.strip().startswith("/"):
            raise HTTPException(422, f"{name}: give the full path, starting with /.")
        return Path(text.strip()).resolve()

    def overlap(a, b):
        return a.is_relative_to(b) or b.is_relative_to(a)

    new, out, data = check(library_path, "Library folder"), check(out_path, "Translated folder"), T.DATA.resolve()
    if not new.is_dir() or not os.access(new, os.R_OK | os.X_OK):
        raise HTTPException(422, f"Library folder: {new} does not exist or can't be read.")
    if not out.name:
        raise HTTPException(422, "Translated folder: add a name after the /, such as /mangas_translated.")
    targets = [language_folder(lang, out) for lang in T.LANGUAGES]
    if any(overlap(new, target) for target in targets):
        raise HTTPException(422, "The two folders must be separate, not one inside the other.")
    if any(overlap(data, folder) for folder in (new, *targets)):
        raise HTTPException(422, f"{data} is where the app keeps its own data. Choose another folder.")
    if (new, out) == (LIBRARY, OUT):
        return make_folder(language_folder(language))
    with queue.lock:
        if any(i["state"] in ("waiting", "running") for i in queue.items) or redrawing.locked():
            raise HTTPException(409, "Folders can only be changed while the queue is empty.")
        make_folder(language_folder(language, out))
        LIBRARY, OUT = new, out
        save_settings()


def folders(text):
    """Folders inside a folder; an unknown one falls back to the nearest that exists."""
    path = Path(text if text.startswith("/") else "/").resolve()
    while not path.is_dir():
        path = path.parent
    try:
        inside = sorted((p.name for p in path.iterdir() if not p.name.startswith(".") and p.is_dir()), key=str.lower)
    except PermissionError:
        raise HTTPException(403, f"The app may not look inside {path}.")
    return {"path": str(path), "parent": None if path == path.parent else str(path.parent), "folders": inside}


# ------------------------------------------------------------------ sign-on

NO_LOGIN = os.environ.get("SCANTRADARR_NO_LOGIN") == "1"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
GROUP = os.environ.get("OIDC_GROUP", "")
OPEN = {"/healthz", "/login", "/auth/callback", "/signed-out"}
oauth = OAuth()
if not NO_LOGIN:
    absent = [k for k in ("OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "PUBLIC_URL") if not os.environ.get(k)]
    if absent:
        sys.exit(f"Missing settings for the sign-on: {', '.join(absent)} (or SCANTRADARR_NO_LOGIN=1 to run without one)")
    oauth.register(
        "sso", client_id=os.environ["OIDC_CLIENT_ID"], client_secret=os.environ["OIDC_CLIENT_SECRET"],
        server_metadata_url=os.environ["OIDC_ISSUER"].rstrip("/") + "/.well-known/openid-configuration",
        client_kwargs={"scope": "openid profile groups", "code_challenge_method": "S256",
                       "token_endpoint_auth_method": "client_secret_basic"})


def session_key():
    path = T.DATA / "session_key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(48))
    return path.read_text()


def message_page(title, text, button, status=200):
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width"><link rel="stylesheet" href="/login.css">
<main><h1>{title}</h1><p>{text}</p><a href="/login">{button}</a></main></html>""", status)


# ---------------------------------------------------------------------- app

queue = Queue()


@asynccontextmanager
async def lifespan(_):
    try:
        language_folder(LANGUAGE).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # Settings shows it as missing
    server = None
    if METRICS_PORT:
        metrics.prepare(T.LANGUAGES)
        server = metrics.serve(int(METRICS_PORT), gauges)
    queue.start()
    yield
    queue.stop()
    if server:
        server.shutdown()
        server.server_close()


# Tells an open page that its script is out of date.
VERSION = hashlib.sha256(RELEASE.encode() + b"".join((HERE / "static" / name).read_bytes()
                                                     for name in ("index.html", "app.js", "app.css"))).hexdigest()[:12]
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != (urlsplit(PUBLIC_URL).netloc or request.headers.get("host")):
            return JSONResponse({"detail": "Request from another site refused."}, 403)
    user = {"name": ""} if NO_LOGIN else request.session.get("user")
    if user and not NO_LOGIN and user["until"] < time.time():
        request.session.clear()
        user = None
    if not user and path not in OPEN and path != "/login.css" and not path.startswith("/fonts/"):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Your session has ended. Sign in again."}, 401)
        return RedirectResponse("/login")
    request.state.user = user
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if path.startswith("/api/") or path in OPEN:
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Version"] = VERSION
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


app.add_middleware(SessionMiddleware, secret_key=session_key(), session_cookie="scantradarr_session",
                   max_age=SESSION_HOURS * 3600, same_site="lax", https_only=PUBLIC_URL.startswith("https://"))


@app.exception_handler(T.Stop)
async def stopped(_, problem):
    return JSONResponse({"detail": str(problem)}, 422)


@app.exception_handler(db.Unavailable)
def database_problem(request, error):
    return JSONResponse({"detail": str(error)}, 503)


@app.get("/healthz")
def healthz():
    if not queue.alive():
        raise HTTPException(503, "The queue has stopped.")
    return {"ok": True}


@app.get("/login")
async def login(request: Request):
    if NO_LOGIN:
        return RedirectResponse("/")
    try:
        return await oauth.sso.authorize_redirect(request, PUBLIC_URL + "/auth/callback")
    except (HTTPError, OAuthError) as error:
        print(f"sign-on unreachable: {error!r}", flush=True)
        return message_page("The sign-on service is not answering", "Try again in a minute.", "Try again", 503)


@app.get("/auth/callback")
async def callback(request: Request):
    if NO_LOGIN:
        return RedirectResponse("/")
    try:
        token = await oauth.sso.authorize_access_token(request)
        person = await oauth.sso.userinfo(token=token)  # some providers give the groups only here
    except (HTTPError, OAuthError, JoseError) as error:
        print(f"sign-in failed: {error!r}", flush=True)
        return message_page("You are not signed in", "The sign-in was cancelled or took too long.", "Try again", 401)
    if person.get("sub") != token.get("userinfo", {}).get("sub"):
        return message_page("You are not signed in", "The sign-on service gave conflicting answers.", "Try again", 401)
    if GROUP and GROUP not in (person.get("groups") or []):
        return message_page("You don't have access", f"This app is for members of the group {GROUP}.",
                            "Use another account", 403)
    request.session.clear()
    request.session["user"] = {"name": person.get("name") or person.get("preferred_username") or person["sub"],
                               "until": time.time() + SESSION_HOURS * 3600}
    return RedirectResponse("/")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/signed-out")
def signed_out():
    return message_page("You are signed out", "You may still be signed in to the other apps.", "Sign in")


@app.get("/api/me")
def me(request: Request):
    return {"name": request.state.user["name"], "login": not NO_LOGIN, "version": RELEASE}


@app.get("/api/settings")
def get_settings():
    return settings()


@app.put("/api/settings")
def put_settings(library: str = Body(), out: str = Body(), language: str = Body(),
                 models: str | None = Body(None), languages: list[str] | None = Body(None), parallel: int | None = Body(None)):
    global LANGUAGE, MODELS_URL, WANTED, PARALLEL
    with config_lock:
        check_config()
        known_language(language)
        if languages is None:
            languages = WANTED
        elif unknown := [c for c in languages if c not in T.LANGUAGES and c not in T.PLANNED]:
            raise HTTPException(422, f"Unknown language: {', '.join(unknown)}.")
        elif not any(c in T.LANGUAGES for c in languages):
            raise HTTPException(422, f"Keep at least one supported language checked: {', '.join(l['name'] for l in T.LANGUAGES.values())}.")
        elif language not in languages:
            raise HTTPException(422, "The default language must be one of the checked ones.")
        languages = list(dict.fromkeys([language, *languages]))
        address = MODELS_URL if models is None else check_models(models)
        if parallel is not None and not 1 <= parallel <= config.PARALLEL_MAX:
            raise HTTPException(422, f"Files at the same time: choose a number from 1 to {config.PARALLEL_MAX}.")
        change_folders(library, out, language)
        LANGUAGE, MODELS_URL, WANTED = language, address, languages
        os.environ["SCANTRADARR_MODELS_URL"] = address
        save_settings()
        if parallel is not None and parallel != PARALLEL:
            try:
                config.set_parallel(CONFIG, parallel)
            except (config.ConfigError, OSError) as error:
                raise HTTPException(500, f"The change could not be written to {CONFIG} ({error}). It is lost when the app restarts.")
            PARALLEL = parallel
            queue.look_again()
    return settings()


class Server(BaseModel):
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1)
    user: str = Field(min_length=1)
    password: str | None = None  # left out: keep the one in config.yaml


@app.put("/api/database")
def put_database(postgres: Server | None = Body(embed=True)):
    """Switch to a PostgreSQL server, or to SQLite with null. Nothing changes if it can't be used."""
    server = postgres and {k: v.strip() if isinstance(v, str) and k != "password" else v for k, v in postgres.model_dump().items()}
    with config_lock:
        check_config()
        if server:
            now, typed = T.DB.server, server["password"]
            if not all(server[k] for k in ("host", "database", "user")):
                raise HTTPException(422, "Fill in the host, the database and the user.")
            if typed and db.password_from_environment():
                raise HTTPException(409, "The password is set by SCANTRADARR_POSTGRES_PASSWORD, so it can't be changed here.")
            if not typed:
                server["password"] = now and now["password"]
                # a saved password is never sent to another server or user
                if server["password"] and not db.password_from_environment() and any(
                        now[k] != server[k] for k in ("host", "port", "user")):
                    raise HTTPException(422, "Type the password again: the server or the user is not the same.")
        with queue.wake:
            if any(i["state"] in ("waiting", "running") for i in queue.items) or redrawing.locked():
                raise HTTPException(409, "The database can only be changed while the queue is empty.")
            before = T.DB.server
            copied = T.DB.use(server)
            try:
                config.set_postgres(CONFIG, server and {k: v for k, v in server.items() if k != "password" or typed})
            except (config.ConfigError, OSError) as error:
                T.DB.server = before
                raise HTTPException(500, f"The database was not changed: {CONFIG} could not be written ({error}).")
            os.environ["SCANTRADARR_DATABASE"] = json.dumps(server)
            queue.load()
            queue.wake.notify_all()
    return {**settings(), "copied": copied}


@app.get("/api/languages")
def get_languages():
    return {"default": LANGUAGE, "languages": {code: {"name": l["name"], "forms": l["forms"]} for code, l in T.LANGUAGES.items()},
            "planned": T.PLANNED, "wanted": WANTED}


@app.put("/api/series")
def put_series(series: str = Body(), language: str | None = Body()):
    """The language of one series; null follows the setting again."""
    check_series(series)
    with config_lock:
        check_config()
        if language is None:
            SERIES_LANGUAGE.pop(series, None)
        else:
            SERIES_LANGUAGE[series] = known_language(language)
        save_settings()
    return {"language": language_of(series), "own_language": series in SERIES_LANGUAGE}


@app.put("/api/series/automatic")
def put_series_automatic(series: str = Body(), automatic: bool = Body()):
    """Whether the schedule translates this series."""
    check_series(series)
    with config_lock:
        check_config()
        if automatic == (AUTOMATIC["series"] == "all"):
            SERIES_AUTOMATIC.pop(series, None)
        else:
            SERIES_AUTOMATIC[series] = automatic
        save_settings()
    queue.look_again()
    return {"automatic": is_automatic(series)}


class Schedule(BaseModel):
    enabled: bool
    start: str = Field(alias="from", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    until: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    files: int = Field(ge=1, le=1000)
    series: Literal["chosen", "all"]


@app.put("/api/automatic")
def put_automatic(schedule: Schedule):
    global AUTOMATIC
    new = schedule.model_dump(by_alias=True)
    if new["from"] == new["until"]:
        raise HTTPException(422, "The start and the end must be different times.")
    with config_lock:
        check_config()
        try:
            config.set_automatic(CONFIG, new)
        except OSError as error:
            raise HTTPException(500, f"The schedule was not changed: {CONFIG} could not be written ({error}).")
        AUTOMATIC = new
    queue.look_again()
    return settings()


@app.get("/api/folders")
def get_folders(path: str = "/"):
    return folders(path)


@app.get("/api/library")
def get_library():
    return library()


@app.get("/api/cover")
def get_cover(series: str):
    try:
        return FileResponse(cover(series), headers={"Cache-Control": "private, max-age=3600"})
    except (OSError, zipfile.BadZipFile):
        raise HTTPException(404, "The cover could not be read.")


@app.delete("/api/translated")
def delete_orphan(path: str):
    """Only for files whose English version is gone (merged into a volume, for example)."""
    target = translated(path)
    if (LIBRARY / path).exists():
        raise HTTPException(409, "The English version still exists.")
    if not target.is_file():
        raise HTTPException(404, "This file is already gone.")
    target.unlink()
    return {"ok": True}


@app.get("/api/queue")
def get_queue():
    return queue.view()


@app.post("/api/queue")
def add_to_queue(paths: list[str] = Body(embed=True), redo: bool = Body(False, embed=True),
                 redraw: bool = Body(False, embed=True), pages: list[str] | None = Body(None, embed=True)):
    if pages:
        if len(paths) != 1:
            raise HTTPException(422, "Pages to read again belong to one file.")
        return read_pages_again(paths[0], pages)
    for path in paths:
        original(path)
        if redraw and not translated(path).is_file():
            raise HTTPException(404, "This file has not been translated yet.")
    queue.add(paths, redo and not redraw, redraw=redraw)
    return queue.view()


def read_pages_again(path, pages):
    """Queue pages of a finished file to be read again: what is found where it was keeps its translation."""
    names = T.Chapter(original(path)).names
    if not translated(path).is_file():
        raise HTTPException(404, "This file has not been translated yet.")
    if not pages or any(page not in names for page in pages):
        raise HTTPException(404, "This page does not exist. Reload the page.")
    known = queue.active(path)
    if known and not (known.get("pages") and known["state"] == "waiting"):
        raise HTTPException(409, "This file is in the queue. Read the page again once it is done.")
    queue.add([path], pages=pages)
    return queue.view()


@app.post("/api/review/read-again")
def read_page_again(path: str = Body(), page: str = Body()):
    return read_pages_again(path, [page])


@app.post("/api/queue/resume")
def resume():
    queue.resume()
    return queue.view()


@app.delete("/api/queue/{key}")
def remove_from_queue(key: str):
    queue.remove(key)
    return queue.view()


@app.get("/api/review")
def get_review(path: str):
    return review(path)


@app.put("/api/review")
def put_review(path: str = Body(), page: str = Body(), lines: dict[str, dict] = Body()):
    correct(path, page, lines)
    return review(path)


@app.get("/api/attention")
def get_attention():
    return attention()


@app.post("/api/attention/fine")
def lines_are_fine(path: str = Body(), lines: list[str] = Body()):
    accept(path, lines)
    return {"ok": True}


@app.post("/api/queue/{key}/seen")
def failure_is_seen(key: str):
    """It stays in the history, and the schedule still leaves it alone."""
    queue.seen(key)
    return {"ok": True}


@app.get("/api/crop")
def get_crop(path: str, line: str):
    return Response(crop(path, line), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/review/retranslate")
def retranslate_line(path: str = Body(), line: str = Body(), note: str = Body("", max_length=500)):
    return suggest(path, line, note)


@app.get("/api/page")
def get_page(path: str, name: str, side: str):
    file = original(path) if side == "original" else translated(path)
    kind = {".png": "image/png", ".webp": "image/webp", ".avif": "image/avif"}.get(Path(name).suffix.lower(), "image/jpeg")
    try:
        with zipfile.ZipFile(file) as z:
            if Path(name).suffix.lower() not in T.IMAGES:
                raise KeyError(name)
            data = z.read(name)
    except (KeyError, FileNotFoundError):
        raise HTTPException(404, "This page does not exist.")
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/download")
def download(path: str):
    if not translated(path).is_file():
        raise HTTPException(404, "This file has not been translated yet.")
    return FileResponse(translated(path), filename=f"{Path(path).stem} [{language_of(Path(path).parent.name).upper()}].cbz")


def check_series(series):
    if series in ("", ".", "..") or Path(series).name != series or not any(
            folder.is_dir() for folder in (LIBRARY / series, language_folder(language_of(series)) / series)):
        raise HTTPException(404, "This series is not in the library any more.")


def glossary(series):
    """One per series folder and language; it exists, empty, before the first translation."""
    check_series(series)
    return T.Glossary(series, language_of(series))


def shown(book):
    return {**book.data, "language": book.lang, "shared": {k: book.shared[k] for k in ("notes", "terms", "address")}}


@app.get("/api/glossary")
def get_glossary(series: str):
    return shown(glossary(series))


@app.get("/api/glossary/shared")
def get_shared_glossary(language: str | None = None):
    return shown(shared_glossary(language))


def shared_glossary(language):
    """The glossary of all series, in one language: the default one unless another is asked for."""
    if language is not None and language not in T.LANGUAGES:
        raise HTTPException(404, "This language is not supported.")
    return T.Glossary(T.SHARED, language or LANGUAGE)


@app.patch("/api/glossary/shared")
def patch_shared_glossary(language: str | None = None, terms: dict[str, str | None] = Body({}),
                          address: dict[str, str | None] = Body({}), notes: list[str] | None = Body(None)):
    return shown(change_glossary(shared_glossary(language), terms, address, notes))


@app.patch("/api/glossary")
def patch_glossary(series: str, terms: dict[str, str | None] = Body({}), address: dict[str, str | None] = Body({}),
                   notes: list[str] | None = Body(None)):
    return shown(change_glossary(glossary(series), terms, address, notes))


def change_glossary(book, terms, address, notes):
    """Only what changed (null deletes), so a running translation can add terms meanwhile."""
    forms = T.LANGUAGES[book.lang]["forms"]
    if any(v is not None and v not in forms for v in address.values()):
        raise HTTPException(422, f"Choose {' or '.join(forms)}.")
    with book.editing() as data:
        for field, changes in (("terms", terms), ("address", address)):
            for key, value in changes.items():
                key, value = key.strip(), value and value.strip()
                if value and key:
                    data[field][key] = value
                else:
                    data[field].pop(key, None)
        if notes is not None:
            data["notes"] = [n.strip() for n in notes if n.strip()]
    return book


@app.get("/")
@app.get("/check")
@app.get("/activity")
@app.get("/activity/history")
@app.get("/settings")
@app.get("/settings/{page}")
@app.get("/series/{name:path}")
@app.get("/review/{path:path}")
def page():
    return FileResponse(HERE / "static" / "index.html")


app.mount("/", StaticFiles(directory=HERE / "static", html=True))

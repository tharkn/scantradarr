"""Metrics for Prometheus, on a port of their own (SCANTRADARR_METRICS_PORT): no login there, so never publish that port.

Counters start again from zero with the app, which Prometheus expects. translate.py, a separate process, sends its own
through its progress lines: see report()."""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "scantradarr_"
STARTED = time.time()
HELP = {
    "process_start_time_seconds": ("gauge", "When the app started, as a Unix time."),
    "database_up": ("gauge", "1 if the database answers."),
    "library_files": ("gauge", "Files in the library, by the language they are to be translated into."),
    "library_translated_files": ("gauge", "Files of the library that have their translation."),
    "queue_files": ("gauge", "Files in the queue, by state."),
    "queue_paused": ("gauge", "1 while the queue is paused: by the limit of the Claude plan, or by an error."),
    "running_seconds": ("gauge", "How long the current file has been running, 0 when there is none."),
    "files_total": ("counter", "Files finished, by result. linked: already in the right language."),
    "pages_total": ("counter", "Pages of the files that were translated."),
    "stage_seconds_total": ("counter", "Time spent in each stage of the work."),
    "model_loads_total": ("counter", "Models loaded, by device. cpu on a machine with a graphics card means it is not used."),
    "claude_requests_total": ("counter", "Requests to Claude, by result."),
    "claude_tokens_total": ("counter", "Tokens used by Claude, by kind."),
}
STAGES = ("download", "read", "translate", "letter")
RESULTS = ("translated", "linked", "failed")

lock = threading.Lock()
counters = {}


def count(name, value=1, **labels):
    key = name, tuple(sorted(labels.items()))
    with lock:
        counters[key] = counters.get(key, 0) + value


def report(name, value=1, **labels):
    """From translate.py to the web app, which calls count()."""
    if os.environ.get("SCANTRADARR_PROGRESS"):
        print("@@" + json.dumps({"count": [name, value, labels]}) + "\n", end="", flush=True)
    else:  # the web app itself asked Claude
        count(name, value, **labels)


def prepare(languages):
    """Show the counters at zero before anything happens, or the first event would not be seen as an increase."""
    for language in languages:
        count("pages_total", 0, language=language)
        for result in RESULTS:
            count("files_total", 0, language=language, result=result)
    for stage in STAGES:
        count("stage_seconds_total", 0, stage=stage)
    for device in ("cpu", "graphics_card"):
        count("model_loads_total", 0, device=device)
    for result in ("ok", "plan_limit", "error"):
        count("claude_requests_total", 0, result=result)
    for kind in ("input", "output", "cache_read", "cache_write"):
        count("claude_tokens_total", 0, kind=kind)


def text(gauges):
    """gauges: [(name, labels, value)]"""
    with lock:
        samples = [*gauges, ("process_start_time_seconds", {}, STARTED),
                   *((name, dict(labels), value) for (name, labels), value in counters.items())]
    lines = []
    for name, (kind, help) in HELP.items():
        mine = [(labels, value) for other, labels, value in samples if other == name]
        if mine:
            lines += [f"# HELP {PREFIX}{name} {help}", f"# TYPE {PREFIX}{name} {kind}"]
        for labels, value in mine:
            inside = ",".join(f'{k}="{escape(v)}"' for k, v in labels.items())
            lines.append(f"{PREFIX}{name}{f'{{{inside}}}' if inside else ''} {round(value, 3)}")
    return "\n".join(lines) + "\n"


def escape(value):
    return str(value).replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")


def serve(port, collect):
    """Answer /metrics in the background, with the gauges that collect() returns."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/metrics":
                return self.send_error(404)
            try:
                body = text(collect()).encode()
            except Exception as error:
                print(f"Metrics: {error}", flush=True)
                return self.send_error(500)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server

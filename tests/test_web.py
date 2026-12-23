"""Web app tests: sign-on against a small OpenID provider, queue, review, glossary.
Run: .venv/bin/python -m pytest tests -q"""

import base64
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import numpy as np
import pytest
from authlib.jose import JsonWebKey, jwt
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db

FAKE = '''
import json, os, sys, time, zipfile
source, target = sys.argv[1], sys.argv[3]
print("@@" + json.dumps({"stage": "read", "done": 1, "total": 2}), flush=True)
print("@@" + json.dumps({"count": ["claude_tokens_total", 5, {"kind": "output"}]}), flush=True)
if "slow" in source: time.sleep(60)
if "limit" in source and not os.path.exists(source + ".ok"):
    open(source + ".ok", "w").close(); print("Claude plan limit: You've hit your limit"); sys.exit(75)
if "broken" in source: print("This page is damaged"); sys.exit(1)
if "login" in source: print("Claude Code: Invalid API key"); sys.exit(1)
if "--pages" in sys.argv and os.path.exists(os.path.join(os.environ["SCANTRADARR_DATA"], "nodraw")):
    print("no drawing", file=sys.stderr); sys.exit(1)
os.makedirs(os.path.dirname(target), exist_ok=True)
open(target, "wb").write(open(source, "rb").read())
print("@@" + json.dumps({"stage": "letter", "done": 2, "total": 2}), flush=True)
if "linked" in source: print('@@{"linked": true}')
print("Done")
'''


def cbz(path, pages=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for i in range(1, pages + 1):
            image = io.BytesIO()
            Image.new("RGB", (60, 90), (i * 20, 255, 255)).save(image, "JPEG")
            z.writestr(f"{i:03}.jpg", image.getvalue())


class Provider(BaseHTTPRequestHandler):
    key = JsonWebKey.generate_key("RSA", 2048, {"kid": "k1"}, is_private=True)
    groups, codes, bad_nonce, sub = ["admins"], {}, False, "u1"

    def log_message(self, *_):
        pass

    def reply(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        if self.path.startswith("/.well-known"):
            self.reply({"issuer": base, "authorization_endpoint": base + "/authorize", "token_endpoint": base + "/token",
                        "userinfo_endpoint": base + "/userinfo", "jwks_uri": base + "/jwks",
                        "id_token_signing_alg_values_supported": ["RS256"]})
        elif self.path == "/jwks":
            self.reply({"keys": [self.key.as_dict(is_private=False)]})
        elif self.path == "/userinfo":
            assert self.headers["Authorization"] == "Bearer at"
            self.reply({"sub": self.sub, "name": "Test Person", "groups": self.groups})

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        asked = self.codes.pop(form["code"][0], None)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
        login = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
        if not asked or challenge != asked["code_challenge"] or login != "manga:s3cret":
            return self.reply({"error": "invalid_grant"}, 400)
        now = int(time.time())
        claims = {"iss": f"http://127.0.0.1:{self.server.server_port}", "aud": "manga", "sub": "u1", "iat": now, "exp": now + 300,
                  "nonce": "wrong" if self.bad_nonce else asked["nonce"]}
        token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.key).decode()
        self.reply({"access_token": "at", "token_type": "Bearer", "expires_in": 300, "id_token": token})


@pytest.fixture(scope="module")
def provider():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


# The same tests run on PostgreSQL with TEST_POSTGRES="host port database user password". Its tables are deleted.
SERVER = dict(zip(("host", "port", "database", "user", "password"), os.environ.get("TEST_POSTGRES", "").split()))
PASSWORD = SERVER.get("password", "")


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Import web.py with fresh settings and folders."""
    for name in ("SCANTRADARR_POSTGRES_PASSWORD", "SCANTRADARR_DATABASE"):
        monkeypatch.setenv(name, "")  # restored after the test, whatever the app does with it
    if SERVER:
        monkeypatch.setattr(config, "postgres", lambda path: dict(SERVER))
        with db.connect_postgres(SERVER, True) as run:
            for table in db.TABLES:
                run(f"DROP TABLE IF EXISTS {table}")

    def go(**settings):
        for key in ("SCANTRADARR_NO_LOGIN", "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "PUBLIC_URL", "OIDC_GROUP", "SCANTRADARR_METRICS_PORT", "SCANTRADARR_PROGRESS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in {"SCANTRADARR_DATA": tmp_path / "data", "SCANTRADARR_LIBRARY": tmp_path / "lib", "SCANTRADARR_OUT": tmp_path / "out", **settings}.items():
            monkeypatch.setenv(key, str(value))
        for name in ("translate", "web", "metrics"):
            sys.modules.pop(name, None)
        web = importlib.import_module("web")
        (tmp_path / "fake.py").write_text(FAKE)
        web.COMMAND[:] = [sys.executable, str(tmp_path / "fake.py")]
        return web
    for name in ("A - Ch. 0001", "A - Ch. 0002.5", "A - Vol. 03"):
        cbz(tmp_path / "lib" / "A" / f"{name}.cbz")
    return go


@pytest.fixture
def client(load):
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        c.web = web
        yield c


def blocks_of(prompt):
    """The lines of the blocks a translation prompt asks for."""
    return prompt.split("Blocks:\n")[1].splitlines()


def numbers(prompt):
    return [int(line.split("\t")[0]) for line in blocks_of(prompt)]


def until(check, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if result := check():
            return result
        time.sleep(0.02)
    raise AssertionError("timed out")


def state(client, rel):
    return next((i["state"] for i in client.get("/api/queue").json()["items"] if i["path"] == rel), None)


def test_screens_have_their_own_address(client):
    page = client.get("/").text
    for url in ("/check", "/activity", "/activity/history", "/settings", "/settings/schedule", "/series/Hell%20Mode", "/series/A/glossary", "/review/A%2Fb.cbz/1"):
        assert client.get(url).text == page, url
    assert client.get("/nothing-here").status_code == 404


# ---------------------------------------------------------------- sign-on

@pytest.fixture
def sso(load, provider):
    Provider.groups, Provider.bad_nonce, Provider.sub = ["admins"], False, "u1"
    web = load(OIDC_ISSUER=provider, OIDC_CLIENT_ID="manga", OIDC_CLIENT_SECRET="s3cret", PUBLIC_URL="https://scantradarr.test", OIDC_GROUP="admins")
    with TestClient(web.app, base_url="https://scantradarr.test", follow_redirects=False) as c:
        yield c


def sign_in(c, **changes):
    asked = {k: v[0] for k, v in parse_qs(urlsplit(c.get("/login").headers["location"]).query).items()}
    assert asked["code_challenge_method"] == "S256" and asked["redirect_uri"] == "https://scantradarr.test/auth/callback"
    assert set(asked["scope"].split()) == {"openid", "profile", "groups"}
    Provider.codes["c1"] = asked
    return c.get("/auth/callback?" + urlencode({"code": "c1", "state": asked["state"], **changes}))


def test_everything_needs_a_session(sso):
    assert sso.get("/api/library").status_code == 401
    assert sso.post("/api/queue", json={"paths": []}).status_code == 401
    for path in ("/", "/app.js", "/index.html", "/api"):
        assert sso.get(path).headers.get("location") == "/login", path
    assert sso.get("/healthz").status_code == 200 and sso.get("/login.css").status_code == 200


def test_sign_in_and_out(sso):
    reply = sign_in(sso)
    assert reply.headers["location"] == "/"
    cookie = reply.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert sso.get("/api/me").json() == {"name": "Test Person", "login": True, "version": web_release()}
    sso.post("/logout")
    assert sso.get("/api/me").status_code == 401


def test_refused_sign_ins(sso):
    assert sign_in(sso, state="forged").status_code == 401
    Provider.bad_nonce = True
    with_bad_nonce = sign_in(sso)
    assert with_bad_nonce.status_code == 401
    Provider.bad_nonce, Provider.sub = False, "someone-else"
    assert sign_in(sso).status_code == 401
    Provider.sub, Provider.groups = "u1", None
    assert sign_in(sso).status_code == 403
    assert sso.get("/auth/callback?error=access_denied&state=x").status_code == 401
    assert sso.get("/api/me").status_code == 401


def test_session_expires(sso, monkeypatch):
    sign_in(sso)
    real = time.time()
    monkeypatch.setattr("web.time.time", lambda: real + 13 * 3600)
    assert sso.get("/api/me").status_code == 401


def test_other_sites_cannot_post(sso):
    sign_in(sso)
    assert sso.post("/api/queue/resume", headers={"Origin": "https://evil.test"}).status_code == 403
    assert sso.post("/api/queue/resume", headers={"Origin": "https://scantradarr.test"}).status_code == 200


def test_unreachable_sign_on_is_explained(load):
    web = load(OIDC_ISSUER=f"http://127.0.0.1:{free_port()}", OIDC_CLIENT_ID="manga", OIDC_CLIENT_SECRET="s3cret",
               PUBLIC_URL="https://scantradarr.test")
    with TestClient(web.app, base_url="https://scantradarr.test", follow_redirects=False) as c:
        reply = c.get("/login")
        assert reply.status_code == 503 and "sign-on service is not answering" in reply.text


def test_sign_in_library_uses_no_deprecated_one():
    check = ("import warnings; from authlib.deprecate import AuthlibDeprecationWarning as W; "
             "warnings.simplefilter('error', W); import authlib.integrations.starlette_client")
    subprocess.run([sys.executable, "-c", check], check=True)


def test_refuses_to_start_without_settings(load):
    with pytest.raises(SystemExit, match="OIDC_ISSUER"):
        load()


# ------------------------------------------------------- library and queue

def test_library(client, tmp_path):
    cbz(tmp_path / "out_fr" / "A" / "A - Ch. 0001.cbz")
    cbz(tmp_path / "out_fr" / "A" / "A - Ch. 0009.cbz")
    (series,) = client.get("/api/library").json()
    assert [(f["label"], f["translated"]) for f in series["files"]] == [("Vol. 3", False), ("Ch. 1", True), ("Ch. 2.5", False)]
    assert [f["label"] for f in series["orphans"]] == ["Ch. 9"]
    assert client.delete("/api/translated", params={"path": "A/A - Ch. 0001.cbz"}).status_code == 409
    assert client.delete("/api/translated", params={"path": "A/A - Ch. 0009.cbz"}).status_code == 200


def test_cover(client):
    for _ in range(2):
        assert client.get("/api/cover", params={"series": "A"}).headers["content-type"] == "image/jpeg"
    for name in ("..", "../data", "B", "", "A/../.."):
        assert client.get("/api/cover", params={"series": name}).status_code == 404


def test_paths_stay_inside(client, tmp_path):
    cbz(tmp_path / "secret.cbz")
    for path in ("../secret.cbz", str(tmp_path / "secret.cbz"), "A"):
        assert client.post("/api/queue", json={"paths": [path]}).status_code == 404
        assert client.get("/api/page", params={"path": path, "name": "001.jpg", "side": "translated"}).status_code == 404
        assert client.delete("/api/translated", params={"path": path}).status_code in (404, 409)
    for name in ("..", ".", "", "../data", "B", "A/../A"):
        assert client.get("/api/glossary", params={"series": name}).status_code == 404, name


def test_version_of_the_pages(client):
    assert client.get("/api/me").headers["x-version"] == client.web.VERSION == client.get("/healthz").headers["x-version"]


def test_queue_runs_in_order(client, tmp_path):
    rels = ["A/A - Ch. 0001.cbz", "A/A - Vol. 03.cbz"]
    client.post("/api/queue", json={"paths": rels})
    until(lambda: all(state(client, r) == "done" for r in rels))
    assert all((tmp_path / "out_fr" / r).is_file() for r in rels)


def test_failure_does_not_stop_the_queue(client, tmp_path):
    cbz(tmp_path / "lib/A/broken.cbz")
    client.post("/api/queue", json={"paths": ["A/broken.cbz", "A/A - Ch. 0001.cbz"]})
    until(lambda: state(client, "A/A - Ch. 0001.cbz") == "done")
    item = client.get("/api/queue").json()["items"][0]
    assert (item["state"], item["message"]) == ("failed", "This page is damaged")


def test_plan_limit_pauses_then_resumes(client, tmp_path):
    cbz(tmp_path / "lib/A/limit.cbz")
    client.post("/api/queue", json={"paths": ["A/limit.cbz"]})
    paused = until(lambda: client.get("/api/queue").json()["paused"])
    assert "limit" in paused["message"] and paused["until"] > time.time() + 60
    assert state(client, "A/limit.cbz") == "waiting"
    client.post("/api/queue/resume")
    until(lambda: state(client, "A/limit.cbz") == "done")


def test_sign_in_problem_pauses_until_fixed(client, tmp_path):
    cbz(tmp_path / "lib/A/login.cbz")
    client.post("/api/queue", json={"paths": ["A/login.cbz", "A/A - Ch. 0001.cbz"]})
    assert until(lambda: client.get("/api/queue").json()["paused"])["until"] is None
    assert state(client, "A/A - Ch. 0001.cbz") == "waiting"


def test_cancel_running(client, tmp_path):
    cbz(tmp_path / "lib/A/slow.cbz")
    client.post("/api/queue", json={"paths": ["A/slow.cbz", "A/A - Ch. 0001.cbz"]})
    item = until(lambda: next((i for i in client.get("/api/queue").json()["items"] if i["state"] == "running" and i["total"]), None))
    process = client.web.queue.process
    client.delete(f"/api/queue/{item['id']}")
    until(lambda: state(client, "A/A - Ch. 0001.cbz") == "done")
    assert process.poll() is not None and state(client, "A/slow.cbz") is None


def running(client):
    return [i["path"] for i in client.get("/api/queue").json()["items"] if i["state"] == "running"]


def test_one_file_at_a_time_unless_settings_says_more(client, tmp_path):
    for name in ("slow1", "slow2", "slow3"):
        cbz(tmp_path / f"lib/A/{name}.cbz")
    paths = [f"A/{n}.cbz" for n in ("slow1", "slow2", "slow3")]
    client.post("/api/queue", json={"paths": paths})
    until(lambda: running(client))
    time.sleep(0.3)
    assert running(client) == [paths[0]], "one by default"
    body = {"library": str(tmp_path / "lib"), "out": str(tmp_path / "out"), "language": "fr"}
    assert client.put("/api/settings", json={**body, "parallel": 5}).status_code == 422
    assert client.put("/api/settings", json={**body, "parallel": 2}).json()["parallel"] == 2
    until(lambda: len(running(client)) == 2)
    time.sleep(0.3)
    assert running(client) == paths[:2], "two at once, the third waits"
    assert "parallel: 2" in client.web.CONFIG.read_text()
    processes = list(client.web.queue.processes.values())
    item = next(i for i in client.get("/api/queue").json()["items"] if i["path"] == paths[0])
    client.delete(f"/api/queue/{item['id']}")  # cancels only that one
    until(lambda: running(client) == paths[1:])
    assert processes[0].poll() is not None and processes[1].poll() is None
    for i in client.get("/api/queue").json()["items"]:
        client.delete(f"/api/queue/{i['id']}")
    until(lambda: not client.web.queue.processes)


def test_parallel_setting_is_checked(tmp_path):
    path = tmp_path / "config.yaml"
    for text in ("parallel: 0", "parallel: 5", "parallel: two", "parallel: true"):
        path.write_text(text)
        with pytest.raises(config.ConfigError, match="parallel must be a number from 1 to 4"):
            config.read(path)
    path.write_text("# mine\nlanguage: fr\n")
    assert config.parallel(path) == 1
    config.set_parallel(path, 3)
    assert config.parallel(path) == 3 and "# mine" in path.read_text()


def test_restart_keeps_the_queue(load, tmp_path):
    cbz(tmp_path / "lib/A/slow.cbz")
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        c.post("/api/queue", json={"paths": ["A/slow.cbz", "A/A - Ch. 0001.cbz"]})
        until(lambda: state(c, "A/slow.cbz") == "running" and web.queue.process)
    saved = load(SCANTRADARR_NO_LOGIN="1").queue.items
    assert [(i["path"], i["state"]) for i in saved] == [("A/slow.cbz", "waiting"), ("A/A - Ch. 0001.cbz", "waiting")]


# -------------------------------------------------------------- schedule

ALWAYS = {"enabled": True, "from": "00:00", "until": "23:59", "files": 2, "series": "all"}


@pytest.fixture
def scheduled(load, tmp_path, monkeypatch):
    web = load(SCANTRADARR_NO_LOGIN="1")
    web.SETTLED_SECONDS = 0
    monkeypatch.setattr(web, "night", lambda now=None: web.today if web.AUTOMATIC["enabled"] else None)
    web.today = "2030-01-01"
    with TestClient(web.app) as c:
        c.web = web
        yield c


def ready(c):
    return sorted(f["path"] for s in c.get("/api/library").json() for f in s["files"] if f["translated"])


def settle(c):
    """Until the schedule has nothing more to do now."""
    until(lambda: c.web.queue.look_after or not c.web.queue.automatic_left() and not any(i["state"] in ("waiting", "running") for i in c.web.queue.items))


def test_period(load):
    web, at = load(SCANTRADARR_NO_LOGIN="1"), lambda text: datetime.fromisoformat(f"2030-01-05T{text}")
    assert web.night(at("02:00")) is None, "off by default"
    web.AUTOMATIC = {**ALWAYS, "from": "01:00", "until": "07:00"}
    assert [web.night(at(t)) for t in ("00:59", "01:00", "06:59", "07:00")] == [None, "2030-01-05", "2030-01-05", None]
    web.AUTOMATIC = {**ALWAYS, "from": "22:00", "until": "06:00"}
    assert [web.night(at(t)) for t in ("21:59", "22:00", "05:59", "06:00")] == [None, "2030-01-05", "2030-01-04", None]


def test_schedule_counts_files_that_run_together(scheduled, tmp_path):
    for name in ("B/slow1", "C/slow2", "D/slow3"):
        cbz(tmp_path / f"lib/{name}.cbz")
    c = scheduled
    c.web.PARALLEL = 3
    c.put("/api/automatic", json={**ALWAYS, "files": 2})
    until(lambda: len(c.get("/api/queue").json()["items"]) == 2)
    time.sleep(0.5)
    items = c.get("/api/queue").json()["items"]
    assert len(items) == 2 and len({i["path"] for i in items}) == 2, "never more than the schedule allows, never twice the same file"
    for i in items:
        c.delete(f"/api/queue/{i['id']}")


def test_schedule_stops_at_its_limit(scheduled, load, tmp_path):
    for name in ("B/B - Ch. 0001", "B/linked", "B/broken"):
        cbz(tmp_path / f"lib/{name}.cbz")
    c = scheduled
    assert c.put("/api/automatic", json=ALWAYS).json()["automatic"] == ALWAYS
    settle(c)
    assert ready(c) == ["A/A - Vol. 03.cbz", "B/B - Ch. 0001.cbz"], "the series take turns"
    assert c.get("/api/queue").json()["automatic"]["done"] == 2
    again = load(SCANTRADARR_NO_LOGIN="1")
    assert again.queue.tonight["done"] == 2 and again.AUTOMATIC == ALWAYS, "a restart doesn't give more"
    c.web.today = "2030-01-02"
    c.web.queue.look_again()
    until(lambda: c.web.queue.tonight["done"] == 2 and c.web.queue.tonight["night"] == "2030-01-02")
    c.web.today = "2030-01-03"
    c.web.queue.look_again()
    until(lambda: c.web.queue.tonight["night"] == "2030-01-03" and c.web.queue.look_after)
    assert ready(c) == ["A/A - Ch. 0001.cbz", "A/A - Ch. 0002.5.cbz", "A/A - Vol. 03.cbz", "B/B - Ch. 0001.cbz", "B/linked.cbz"]
    assert c.web.queue.tonight["done"] < 2 and state(c, "B/broken.cbz") == "failed", "links don't count, and a failure is not repeated"


def test_only_chosen_series(scheduled, tmp_path):
    cbz(tmp_path / "lib/B/B - Ch. 0001.cbz")
    c, text = scheduled, lambda: (tmp_path / "data/config.yaml").read_text()
    c.put("/api/automatic", json={**ALWAYS, "files": 9, "series": "chosen"})
    until(lambda: c.web.queue.look_after)
    assert ready(c) == []
    assert c.put("/api/series/automatic", json={"series": "B", "automatic": True}).json() == {"automatic": True}
    until(lambda: ready(c) == ["B/B - Ch. 0001.cbz"])
    assert "  B:\n    automatic: true\n" in text() and 'from: "00:00"' in text()
    c.put("/api/series", json={"series": "B", "language": "fr"})
    c.put("/api/series/automatic", json={"series": "B", "automatic": False})
    assert "  B:\n    language: fr\n" in text() and "automatic: true" not in text().split("\nseries:")[1]
    assert c.put("/api/series/automatic", json={"series": "..", "automatic": True}).status_code == 404
    for bad in ({"from": "25:00"}, {"until": "00:00"}, {"files": 0}, {"series": "some"}):
        assert c.put("/api/automatic", json={**ALWAYS, **bad}).status_code == 422, bad


def test_schedule_gives_way(scheduled, tmp_path):
    (tmp_path / "lib/A/A - Vol. 03.cbz").rename(tmp_path / "lib/A/slow - Vol. 03.cbz")
    c, slow = scheduled, "A/slow - Vol. 03.cbz"
    c.put("/api/automatic", json=ALWAYS)
    until(lambda: state(c, slow) == "running")
    item = next(i for i in c.get("/api/queue").json()["items"] if i["path"] == slow)
    c.delete(f"/api/queue/{item['id']}")
    until(lambda: len(ready(c)) == 2)
    assert state(c, slow) is None, "what you stop does not come back"
    c.web.today = None
    c.web.queue.add([slow], automatic=True)
    until(lambda: state(c, slow) is None)
    c.web.today = "2030-01-01"


def test_files_being_copied_wait(load, tmp_path):
    web = load(SCANTRADARR_NO_LOGIN="1")
    web.AUTOMATIC = ALWAYS
    assert web.next_automatic(set(), "") is None
    os.utime(tmp_path / "lib/A/A - Ch. 0001.cbz", (1, 1))
    assert web.next_automatic(set(), "") == "A/A - Ch. 0001.cbz" and web.next_automatic({"A/A - Ch. 0001.cbz"}, "") is None


# ------------------------------------------------------ review and glossary

@pytest.fixture
def done(client, tmp_path):
    rel, T = "A/A - Ch. 0001.cbz", client.web.T
    block = {"id": "001-1", "box": [1, 2, 30, 40], "bubble": None, "text": "Hello Hero", "confidence": 1, "lines": [[1, 2, 30, 40]]}
    T.Chapter(tmp_path / "lib" / rel).save("fr", {"001-1": {"en": "Hello Hero", "text": "Salut", "skip": False}}, {"001.jpg": [block], "002.jpg": []})
    with T.Glossary("A", "fr").editing() as data:
        data["terms"]["Hero"] = "Héros"
    cbz(tmp_path / "out_fr" / rel)
    return rel


def test_review_and_correct(client, done, tmp_path):
    line = client.get("/api/review", params={"path": done}).json()["pages"][0]["lines"][0]
    assert line["text"] == "Salut" and line["warning"] == "The glossary says Hero = Héros"
    fixed = client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Salut, héros", "skip": False}}})
    line = fixed.json()["pages"][0]["lines"][0]
    assert line["text"] == "Salut, héros" and line["warning"] is None
    assert client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"nope": {"text": "x"}}}).status_code == 404
    assert client.get("/api/page", params={"path": done, "name": "001.jpg", "side": "translated"}).headers["content-type"] == "image/jpeg"


def test_redraw_a_whole_file_from_the_queue(client, done, tmp_path):
    assert client.post("/api/queue", json={"paths": ["Alpha/Alpha Ch. 2.cbz"], "redraw": True}).status_code == 404
    queue = sys.modules["web"].queue
    queue.pause("Claude plan limit")  # drawing doesn't need Claude
    assert client.post("/api/queue", json={"paths": [done], "redraw": True}).status_code == 200
    for _ in range(100):
        item = client.get("/api/queue").json()["items"][-1]
        if item["state"] == "done":
            break
        time.sleep(0.05)
    assert item["state"] == "done" and item["redraw"] and not item["redo"]


def test_redraw_does_not_wait_for_translations(client, done, tmp_path):
    cbz(tmp_path / "lib/A/slow.cbz")
    cbz(tmp_path / "lib/A/slow2.cbz")
    client.post("/api/queue", json={"paths": ["A/slow.cbz", "A/slow2.cbz"]})
    until(lambda: running(client))
    assert client.post("/api/queue", json={"paths": [done], "redraw": True}).status_code == 200
    until(lambda: state(client, done) == "done")
    assert running(client) == ["A/slow.cbz"], "the only translation slot was busy, and the second translation still waits"
    for i in client.get("/api/queue").json()["items"]:
        client.delete(f"/api/queue/{i['id']}")
    until(lambda: not client.web.queue.processes)


def test_redraw_starts_the_lettering_checks_over(load, tmp_path, monkeypatch):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    source, output = tmp_path / "c" / "A Ch. 1.cbz", tmp_path / "A Ch. 1 [FR].cbz"
    cbz(source)
    shutil.copy(source, output)
    chapter = T.Chapter(source)
    blocks = {name: [{"id": f"{n}-1", "box": [1, 1, 9, 9], "bubble": None, "text": "Hi", "lines": []}]
              for n, name in enumerate(chapter.names)}
    chapter.save("fr", {b[0]["id"]: {"en": "Hi", "text": "Salut", "skip": False} for b in blocks.values()}, blocks)
    with T.DB.writing() as run:
        T.flag(run, "A Ch. 1", "fr", "glossary", {"0-1": "Hi = Yo"}, fine=1)
        T.flag(run, "A Ch. 1", "fr", "fit", {"0-1": "Salut"})
        T.flag(run, "A Ch. 1", "fr", "missing", {"1-1": ""}, fine=1)
        T.flag(run, "other", "fr", "fit", {"0-1": "x"}, fine=1)
    drawn = []
    def letter(page, blocks, *_):
        drawn.append(blocks[0]["id"])
        return Image.new("RGB", (60, 90)), ["1-1"] if blocks[0]["id"] == "1-1" else []
    monkeypatch.setattr(T, "letter", letter)
    T.redraw(source, output, None, None, "fr")
    with T.DB.reading() as run:
        checks = sorted(tuple(r) for r in run("SELECT file, block, kind, fine FROM checks"))
    assert drawn == ["0-1", "1-1"]
    assert checks == [("A Ch. 1", "0-1", "glossary", 1), ("A Ch. 1", "1-1", "fit", 0), ("A Ch. 1", "1-1", "missing", 0),
                      ("other", "0-1", "fit", 1)]


def test_failed_redraw_changes_nothing(client, done, tmp_path):
    chapter = client.web.T.Chapter(tmp_path / "lib" / done)
    before = chapter.translation("fr")
    (tmp_path / "data/nodraw").touch()
    reply = client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Autre", "skip": False}}})
    assert reply.status_code == 500 and "nothing was changed" in reply.json()["detail"]
    assert before and chapter.translation("fr") == before


def test_the_glossary_of_all_series_joins_the_series_one(client, done):
    T = client.web.T
    assert client.patch("/api/glossary/shared?language=xx", json={"terms": {"a": "b"}}).status_code == 404
    shared = client.patch("/api/glossary/shared", json={"terms": {"Hero": "Brave", "Mana": "Mana"}, "address": {"X -> Y": "vous"},
                                                       "notes": ["Keep it short."]}).json()
    assert shared["terms"] == {"Hero": "Brave", "Mana": "Mana"} and shared["shared"]["terms"] == {}, "its own, nothing above it"
    assert client.patch("/api/glossary/shared", json={"address": {"X -> Y": "du"}}).status_code == 422
    own = client.get("/api/glossary?series=A").json()
    assert own["terms"] == {"Hero": "Héros"} and own["shared"]["terms"] == {"Hero": "Brave", "Mana": "Mana"}, "kept apart"
    book = T.Glossary("A", "fr")
    assert book.merged()["terms"] == {"Hero": "Héros", "Mana": "Mana"}, "the series wins"
    assert book.merged()["address"] == {"X -> Y": "vous"} and book.merged()["notes"] == ["Keep it short."]
    assert "Mana" in book.prompt() and "Keep it short." in book.prompt() and "Brave" not in book.prompt()
    book.add({"terms": [{"en": "mana", "text": "mana"}, {"en": "Sword", "text": "Épée"}], "address": [{"speaker": "X", "listener": "Y", "form": "tu"}]}, "ch2")
    assert T.Glossary("A", "fr").data["terms"] == {"Hero": "Héros", "Sword": "Épée"}, "what all series have is not learned again"
    assert T.Glossary("A", "fr").data["address"] == {}
    assert T.Glossary("B", "fr").merged()["terms"] == {"Hero": "Brave", "Mana": "Mana"}, "other series follow it"
    client.patch("/api/glossary/shared", json={"terms": {"Sword": "Glaive"}})
    odd = book.check({"1": {"en": "A Mana potion", "text": "Une potion", "skip": False}})
    assert [(en, text) for _, en, text, _ in odd] == [("Mana", "Mana")], "its terms are checked too"
    assert client.get("/api/glossary/shared").json()["terms"] == {"Hero": "Brave", "Mana": "Mana", "Sword": "Glaive"}


def test_glossary_edits_merge_with_a_running_translation(client, done, tmp_path):
    T = client.web.T
    running = T.Glossary("A", "fr")  # loaded before the edit
    client.patch("/api/glossary?series=A", json={"terms": {"Hero": "Héroïne", "Sword": "Épée"}, "address": {"A -> B": "tu"}, "notes": ["n", " "]})
    running.add({"terms": [{"en": "Hero", "text": "Héros"}, {"en": "Shield", "text": "Bouclier"}], "address": []}, "ch2")
    data = client.get("/api/glossary?series=A").json()
    assert data["terms"] == {"Hero": "Héroïne", "Shield": "Bouclier", "Sword": "Épée"}
    assert data["address"] == {"A -> B": "tu"} and data["notes"] == ["n"]
    client.patch("/api/glossary?series=A", json={"terms": {"Sword": None}})
    assert "Sword" not in client.get("/api/glossary?series=A").json()["terms"]
    assert client.patch("/api/glossary?series=A", json={"address": {"A -> B": "du"}}).status_code == 422


# ---------------------------------------------------------------- to check

def flagged(c):
    return {line["id"]: [p["kind"] for p in line["problems"]] for f in c.get("/api/attention").json()["files"] for line in f["lines"]}


def mark(c, kind, lines):
    with c.web.T.DB.writing() as run:
        c.web.T.flag(run, "A - Ch. 0001", "fr", kind, lines)


def test_lines_to_check(client, done):
    assert flagged(client) == {"001-1": ["glossary"]}
    mark(client, "fit", {"001-1": "Salut", "gone-1": "x"})
    found = client.get("/api/attention").json()
    assert flagged(client) == {"001-1": ["fit", "glossary"]} and found["count"] == 1
    assert found["files"][0]["lines"][0]["page"] == 1 and found["files"][0]["label"] == "Ch. 1"
    assert client.get("/api/crop", params={"path": done, "line": "001-1"}).content[:2] == b"\xff\xd8"
    assert client.get("/api/crop", params={"path": done, "line": "x"}).status_code == 404
    assert client.get("/api/crop", params={"path": "../x.cbz", "line": "001-1"}).status_code == 404
    assert client.post("/api/attention/fine", json={"path": done, "lines": ["001-1"]}).status_code == 200
    assert client.get("/api/attention").json()["count"] == 0
    assert client.get("/api/review", params={"path": done}).json()["pages"][0]["lines"][0]["warning"] is None
    mark(client, "fit", {"001-1": "Salut"})
    assert flagged(client) == {}, "drawn again with the same text: still fine"
    client.patch("/api/glossary?series=A", json={"terms": {"Hero": "Championne"}})
    assert flagged(client) == {"001-1": ["glossary"]}, "another term is another question"


def test_a_correction_settles_it(client, done):
    mark(client, "fit", {"001-1": "Salut"})
    client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Héros", "skip": False}}})
    assert flagged(client) == {}
    mark(client, "fit", {"001-1": "Héros"})
    assert flagged(client) == {"001-1": ["fit"]}, "unless the new text is too long as well"


def test_smaller_lettering_is_a_choice_per_line(client, done):
    def line():
        return client.get("/api/review", params={"path": done}).json()["pages"][0]["lines"][0]
    def save(small, turn=0):
        return client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Salut", "skip": False, "small": small, "turn": turn}}})
    assert not line()["small"] and line()["turn"] == 0
    assert save(True).status_code == 200 and line()["small"]
    assert client.web.T.load_lettering("A - Ch. 0001", "fr") == {"001-1": {"small": True, "turn": 0, "align": ""}}
    save(False, -90)
    assert not line()["small"] and line()["turn"] == -90
    assert save(False, 45).status_code == 422 and line()["turn"] == -90
    assert save(False, client.web.T.STACKED).status_code == 200 and line()["turn"] == client.web.T.STACKED
    aligned = client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Salut", "align": "justify"}}})
    assert aligned.status_code == 200 and line()["align"] == "justify" and line()["turn"] == 0
    assert client.put("/api/review", json={"path": done, "page": "001.jpg", "lines": {"001-1": {"text": "Salut", "align": "right"}}}).status_code == 422
    save(False)
    assert client.web.T.load_lettering("A - Ch. 0001", "fr") == {}


def test_smaller_lettering(load, monkeypatch):
    import numpy as np
    T, asked, fits = load(SCANTRADARR_NO_LOGIN="1").T, [], [True]
    def layout(text, block, allowed, largest, lang, smallest=13, face=None, scale=1, align="center"):
        asked.append((largest, smallest))
        return (30 if len(asked) % 2 else largest), ["x"], 20, 10, 9, fits[0]
    monkeypatch.setattr(T, "layout", layout)
    monkeypatch.setattr(T, "free_space", lambda *_: np.ones((90, 60), np.uint8))
    page = np.full((90, 60, 3), 255, np.uint8)
    block = {"id": "1", "box": [5, 5, 50, 40], "bubble": [1, 1, 55, 45], "text": "Hi", "lines": [[5, 5, 50, 30]]}
    def letter(small):
        asked.clear()
        T.letter(page, [block], {"1": {"text": "Salut", "skip": False}}, None, "fr", {"1": {"small": small, "turn": 0}})
        return asked[1:]
    assert letter(False) == []
    assert letter(True) == [(24, 8)], "a line that fits gets a fifth smaller"
    fits[0] = False
    assert letter(True) == [(13, 8)], "a line too long gets as small as it needs"


def test_lettering_sizes_grow_with_the_scan(load, monkeypatch):
    import numpy as np
    T, asked, fits = load(SCANTRADARR_NO_LOGIN="1").T, [], [True]
    def layout(text, block, allowed, largest, lang, smallest=13, face=None, scale=1, align="center"):
        asked.append((largest, smallest))
        return largest, ["x"], 20, 10, 9, fits[0]
    monkeypatch.setattr(T, "layout", layout)
    margins = []
    monkeypatch.setattr(T, "free_space", lambda page, block, colour, others, margin: margins.append(margin) or np.ones((9, 9), np.uint8))
    def letter(width, height, tall=None):
        asked.clear(), margins.clear()
        page = np.full((tall or round(width * 1.42), width, 3), 255, np.uint8)
        block = {"id": "1", "box": [100, 100, 700, 400], "bubble": [90, 90, 710, 410], "text": "Hi",
                 "lines": [[100, 100, 700, 100 + height]]}
        T.letter(page, [block], {"1": {"text": "Salut", "skip": False}}, None, "fr")
        return asked[0]
    assert letter(1150, 90) == (54, 13), "a page of the usual size keeps the usual limit"
    assert letter(800, 10) == (16, 13), "nor does a smaller one get smaller limits"
    assert letter(3450, 90) == (82, 39), "a scan three times larger: as large as the original's lines, and a smallest size in proportion"
    assert letter(3450, 300) == (162, 39), "with a limit in proportion too"
    assert letter(2300, 90, tall=1634) == (54, 13), "a spread of two usual pages is one usual page tall"
    assert letter(800, 90, tall=12000) == (54, 13), "and a long strip is as wide as one"
    fits[0] = False
    letter(1150, 90)
    assert margins == [71, 11]
    letter(3450, 90)
    assert margins == [71, 33], "the white around the text is already a part of the bubble; the thin margin grows"


def test_white_is_kept_around_text_unless_it_does_not_fit(load, monkeypatch):
    import numpy as np
    T, margins, fits = load(SCANTRADARR_NO_LOGIN="1").T, [], [True]
    def free_space(page, block, colour, others, margin=11):
        margins.append(margin)
        return np.ones((500, 400), np.uint8)
    monkeypatch.setattr(T, "free_space", free_space)
    monkeypatch.setattr(T, "layout", lambda *_, **__: (20, ["x"], 200, 100, 22, fits[0]))
    page = np.full((500, 400, 3), 255, np.uint8)
    block = {"id": "1", "box": [120, 120, 280, 300], "bubble": [100, 100, 300, 400], "text": "Hi", "lines": [[120, 120, 280, 150]]}
    letter = lambda: T.letter(page, [block], {"1": {"text": "Salut", "skip": False}}, None, "fr")[1]
    assert letter() == [] and margins == [45], "11% of the 200 px of the bubble, on each side"
    margins.clear()
    fits[0] = False
    assert letter() == ["1"] and margins == [45, 11], "as close to the outline as needed before it counts as too long"


def test_a_line_can_be_turned(load):
    import numpy as np
    T = load(SCANTRADARR_NO_LOGIN="1").T
    page = np.full((500, 200, 3), 255, np.uint8)
    block = {"id": "1", "box": [80, 80, 120, 420], "bubble": [50, 40, 150, 460], "text": "HI", "lines": [[88, 80, 112, 420]]}
    words = {"1": {"text": "Une phrase assez longue", "skip": False}}
    for turn in (90, -90):  # the same as lettering flat on the page turned the other way, then turning it back
        flat = {**block, **{key: T.turned(block[key], turn, 200, 500) for key in ("box", "bubble")},
                "lines": [[0, 0, 0, 24]]}
        there, _ = T.letter(np.rot90(page, -turn // 90).copy(), [flat], words, None, "fr")
        image, tight = T.letter(page, [block], words, None, "fr", {"1": {"turn": turn}})
        assert not tight and np.array_equal(np.asarray(image), np.rot90(np.asarray(there), turn // 90))
        dark = np.asarray(image.convert("L")) < 128
        assert np.ptp(np.where(dark)[0]) > 2 * np.ptp(np.where(dark)[1]), "written vertically"


def test_letters_can_stand_one_under_the_other(load):
    import numpy as np
    T = load(SCANTRADARR_NO_LOGIN="1").T
    page = np.full((500, 200, 3), 255, np.uint8)
    block = {"id": "1", "box": [80, 80, 120, 420], "bubble": [50, 40, 150, 460], "text": "HI", "lines": [[88, 80, 112, 420]]}
    image, tight = T.letter(page, [block], {"1": {"text": "Li li", "skip": False}}, None, "fr", {"1": {"turn": T.STACKED}})
    dark = np.asarray(image.convert("L")) < 128
    rows = dark.any(axis=1)
    starts = np.flatnonzero(rows[1:] & ~rows[:-1]) + 1
    ends = np.flatnonzero(rows[:-1] & ~rows[1:]) + 1
    letters = [dark[a:b] for a, b in zip(starts, ends)]
    assert not tight and len(letters) == 4, "L, I, L, I from top to bottom"
    gaps = starts[1:] - ends[:-1]
    assert gaps[1] > gaps[0] + 10 and gaps[1] > gaps[2] + 10, "the space between the words leaves a line empty"
    for letter in letters:
        columns = np.flatnonzero(letter.any(axis=0))
        assert len(letter) > columns[-1] - columns[0], "upright: taller than wide"
    assert np.ptp(np.where(dark)[0]) > 3 * np.ptp(np.where(dark)[1])
    space = np.ones((500, 200), np.uint8)
    def stacked(text):
        return T.layout_stacked(T.typography(text, "fr"), block, space, 30, "fr")[1]
    assert stacked("Li li ??!?!") == ["L", "I", "", "L", "I", "??!?!"], "marks that follow each other share a line"
    assert stacked("Euh... !") == ["E", "U", "H", "…!"] and stacked("« Ah, oh »") == ["«", "A", "H", ",", "", "O", "H", "»"]


def test_alignment_follows_the_original(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    def block(*lines, bubble=None, words=6):
        return {"bubble": bubble, "lines": [list(line) for line in lines], "text": " ".join(["word"] * words * len(lines))}
    prose = block((100, 10, 900, 40), (102, 50, 898, 80), (101, 90, 500, 120))
    one_line = block((104, 200, 600, 230))
    centred = block((300, 300, 700, 330), (250, 340, 750, 370), (350, 380, 650, 410))
    blocks = [prose, one_line, centred, block((100, 500, 900, 530), (100, 540, 400, 570), bubble=[0, 480, 1000, 600])]
    assert [T.alignment(b, blocks, 1000) for b in blocks] == ["justify", "left", "center", "center"], \
        "a margin others share: left; full lines that end together too: justified; a bubble stays centred"
    ragged = block((100, 10, 700, 40), (102, 50, 880, 80), (101, 90, 500, 120))
    assert T.alignment(ragged, [ragged, one_line], 1000) == "left"
    label = block((100, 10, 900, 40), (102, 50, 898, 80), (101, 90, 500, 120), words=2)
    assert T.alignment(label, [label, one_line, prose], 1000) == "left", "a word or two a line is a label, not prose to justify"


def test_a_box_of_prose_is_read_as_its_paragraphs(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    def line(top, right=900):
        return (f"line at {top}", 0.9, [100, top, right, top + 30])
    box = [90, 0, 910, 500]
    prose = [line(10), line(50, 400), line(150), line(190), line(230, 300), line(330), line(450, 500)]
    short = [100, 380, 600, 420]  # a paragraph the detector found apart, between two lines of this box
    parts = T.paragraphs(prose, box, [short, [950, 0, 990, 500]], None)
    assert [[l[2][1] for l in lines] for _, lines in parts] == [[10, 50], [150, 190, 230], [330], [450]], \
        "at a gap of a line, and where another text lies between, not beside"
    assert parts[0][0] == [94, 4, 906, 86] and parts[-1][0] == [94, 444, 506, 486], "each its own box, inside the first"
    assert T.paragraphs(prose, box, [short], [0, 0, 1000, 600]) == [([94, 4, 906, 366], prose[:6]), ([94, 444, 506, 486], prose[6:])], \
        "in a bubble, only a text in between splits it"
    tight = [line(10), line(45), line(80, 300)]
    assert T.paragraphs(tight, box, [], None) == [(box, tight)] and T.paragraphs([], box, [], None) == [(box, [])]
    assert T.paragraphs(tight, box, [[300, 300, 500, 400]], None) == [([94, 4, 906, 116], tight)], \
        "a box around another text shrinks to its own lines"
    assert T.paragraphs(tight, box, [[300, 300, 500, 400]], [0, 0, 1000, 600]) == [(box, tight)], "not in a bubble"


def test_prose_has_room_up_to_its_margin_and_the_next_text(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    def block(box, *lines, bubble=None):
        return {"box": box, "bubble": bubble, "lines": [list(l) for l in lines]}
    short = block([100, 100, 400, 140], (102, 105, 398, 135))
    long = block([100, 200, 900, 280], (101, 205, 900, 235), (100, 245, 600, 275))
    side = block([700, 300, 990, 400], (700, 300, 990, 400))
    low = block([100, 320, 500, 360], (100, 325, 500, 355))
    blocks = [short, long, side, low]
    assert T.column(short, blocks, 1000, 1500) == [100, 100, 900, 192], "to the right margin, to just above the next text"
    assert T.column(low, blocks, 1000, 1500) == [100, 320, 690, 420], "never reaching a text beside it"
    bubbled = block([100, 100, 400, 140], (102, 105, 398, 135), bubble=[0, 0, 500, 200])
    assert T.column(bubbled, [bubbled, long], 1000, 1500) == [100, 100, 400, 140]
    first = block([100, 100, 900, 260], (100, 105, 900, 135), (100, 145, 900, 175), (100, 185, 600, 215))
    overlapping = block([100, 180, 900, 300], (100, 185, 900, 215), (100, 225, 500, 255))
    assert T.column(first, [first, overlapping], 1000, 1500) == [100, 100, 900, 172], \
        "a text the detector let start inside it: the column stops above it"


def test_prose_is_lettered_flush_left_or_justified(load, monkeypatch):
    import numpy as np
    T = load(SCANTRADARR_NO_LOGIN="1").T
    monkeypatch.setattr(T, "text_probability", lambda *_: None)
    monkeypatch.setattr(T, "letters_on_art", lambda *_: None)
    page = np.full((400, 600, 3), 255, np.uint8)
    block = {"id": "1", "box": [40, 40, 560, 360], "bubble": None, "text": "x", "lines": [[40, 40, 560, 70]]}
    words = {"1": {"text": "Une assez longue phrase qui tient sur plusieurs lignes de cette colonne, "
                           "avec des mots de longueurs différentes pour voir les bords.", "skip": False}}
    for align in ("left", "justify"):
        image, tight = T.letter(page, [block], words, None, "fr", {"1": {"align": align}})
        dark = np.asarray(image.convert("L")) < 128
        rows = dark.any(axis=1)
        starts = np.flatnonzero(rows[1:] & ~rows[:-1]) + 1
        ends = np.flatnonzero(rows[:-1] & ~rows[1:]) + 1
        bands = [dark[a:b].any(axis=0).nonzero()[0] for a, b in zip(starts, ends) if b - a > 8]  # not accents alone
        assert not tight and len(bands) >= 3
        assert all(abs(band[0] - 40) <= 4 for band in bands), f"{align}: every line starts at the left edge"
        rights = [band[-1] for band in bands[:-1]]
        if align == "justify":
            assert sum(right >= 550 for right in rights) * 2 >= len(rights) and bands[-1][-1] < 540, \
                "full lines reach the right edge, but for one that would gape: flush left"
        else:
            assert min(rights) < 540, "flush left: a ragged right edge"
    assert T.typography("C'était quoi, ça ?! »", "fr").endswith("?!\u00a0»")
    from PIL import ImageFont
    font = ImageFont.truetype(str(T.FONT), 40)
    assert T.justified("UNE ASSEZ LONGUE PHRASE", font, font.getlength("UNE ASSEZ LONGUE PHRASE") + 30)
    assert not T.justified("FAIRE UNE", font, 600) and not T.justified("PLUSIEURS", font, 600)


def test_text_the_original_sets_in_small_letters_keeps_them(load, monkeypatch):
    import numpy as np
    T = load(SCANTRADARR_NO_LOGIN="1").T
    assert T.book("Pencil Knight fled out of the battle arena.") and T.book("Attack +5000")
    assert not T.book("WHERE IS THE HERO?") and not T.book("Yes") and not T.book("O7/20 (SUN) LEVELS? wulle")
    assert T.typography("C'est l'arène", "fr", capitals=False) == "C’est l’arène" and T.typography("c'est", "fr") == "C'EST"
    monkeypatch.setattr(T, "text_probability", lambda *_: None)
    monkeypatch.setattr(T, "letters_on_art", lambda *_: None)
    faces, cases = [], []
    real = T.lettering

    def spy(block, allowed, turn, text, *rest, **options):
        how, fitted = real(block, allowed, turn, text, *rest, **options)
        faces.append(how["face"].name)
        cases.append("".join(fitted[1]))
        return how, fitted
    monkeypatch.setattr(T, "lettering", spy)
    page = np.full((400, 600, 3), 255, np.uint8)
    prose = {"id": "1", "box": [40, 40, 560, 200], "bubble": None, "text": "Pencil Knight fled out of the battle arena.",
             "lines": [[40, 40, 560, 70]]}
    short = {"id": "2", "box": [40, 250, 200, 290], "bubble": None, "text": "Yes?", "lines": [[40, 250, 120, 280]]}
    words = {"1": {"text": "Pencil Knight s'enfuit de l'arène.", "skip": False}, "2": {"text": "Oui ?", "skip": False}}
    T.letter(page, [prose, short], words, None, "fr")
    assert faces == ["RobotoCondensed-Regular.ttf"] * 2, "a book's face, also for a word that follows its page"
    assert "s’enfuit" in cases[0] and cases[1].startswith("Oui")
    faces.clear()
    T.letter(page, [{**prose, "text": "WHERE IS THE HERO?"}], {"1": {"text": "Où est le héros ?", "skip": False}}, None, "fr")
    assert faces == ["ComicNeue-Bold.ttf"]


def test_a_page_is_read_again_keeping_what_was_where_it_was(client, done, tmp_path, monkeypatch):
    T, stem = client.web.T, "A - Ch. 0001"
    chapter = T.Chapter(tmp_path / "lib" / done)
    old = [{"id": "001-1", "box": [10, 10, 50, 50], "bubble": None, "text": "Hello Hero", "confidence": 1, "lines": [[10, 10, 50, 20]]},
           {"id": "001-2", "box": [5, 60, 55, 85], "bubble": None, "text": "Two paragraphs", "confidence": 1, "lines": [[5, 60, 55, 70], [5, 75, 55, 85]]}]
    chapter.save("fr", {"001-1": {"en": "Hello Hero", "text": "Salut", "skip": False}, "001-2": {"en": "Two paragraphs", "text": "Deux", "skip": False}},
                 {"001.jpg": old, "002.jpg": []})
    chapter.save("de", {"001-1": {"en": "Hello Hero", "text": "Hallo", "skip": False}, "001-2": {"en": "Two paragraphs", "text": "Zwei", "skip": False}})
    T.set_lettering(stem, "fr", {"001-1": {"small": True, "turn": 0, "align": "left"}, "001-2": {"small": True, "turn": 0}})
    with T.DB.writing() as run:
        T.flag(run, stem, "fr", "glossary", {"001-1": "Salut", "001-2": "Deux"}, fine=1)
    fresh = [{"id": "001-1", "box": [10, 10, 50, 50], "bubble": None, "text": "Hello, Hero!", "confidence": 1, "lines": [[10, 10, 50, 20]]},
             {"id": "001-2", "box": [5, 60, 55, 70], "bubble": None, "text": "Two", "confidence": 1, "lines": [[5, 60, 55, 70]]},
             {"id": "001-3", "box": [5, 75, 55, 85], "bubble": None, "text": "paragraphs", "confidence": 1, "lines": [[5, 75, 55, 85]]}]
    asked = []

    def claude(system, prompt, *_, **__):
        asked.append(blocks_of(prompt))
        return {"blocks": [{"id": int(n), "text": "fr " + en} for n, _, en in (line.split("\t") for line in blocks_of(prompt))],
                "skip": [], "terms": [], "address": []}
    monkeypatch.setattr(T, "analyse", lambda pages, keys, net, model, tick=None: {name: [dict(b) for b in fresh] for name in pages})
    monkeypatch.setattr(T, "claude", claude)
    monkeypatch.setattr(T, "letter", lambda page, blocks, *_: (Image.fromarray(page), []))
    T.read_again(chapter.path, tmp_path / "out_fr" / done, ["001.jpg"], "m", lambda name: None, "fr")
    lines = T.load_lines(stem, "fr")
    assert list(lines) == ["001-1", "001-2", "001-3"], "in reading order"
    assert lines["001-1"] == {"en": "Hello, Hero!", "text": "Salut", "skip": False}, "found where it was: its translation, the English read now"
    assert lines["001-2"]["text"] == "fr Two" and lines["001-3"]["text"] == "fr paragraphs"
    assert asked == [["1\t-\tTwo", "2\t-\tparagraphs"]], "one request, only for what is new"
    assert T.load_lines(stem, "de") == {"001-1": {"en": "Hello, Hero!", "text": "Hallo", "skip": False}}, "every language follows"
    assert T.load_lettering(stem, "fr") == {"001-1": {"small": True, "turn": 0, "align": "left"}}
    with T.DB.reading() as run:
        assert run("SELECT block, kind, fine FROM checks WHERE file = ? AND kind = 'glossary'", (stem,)) == [("001-1", "glossary", 1)], \
            "what was accepted stays accepted"
    assert [b["text"] for b in T.Chapter(chapter.path).analysis["001.jpg"]] == ["Hello, Hero!", "Two", "paragraphs"]


def test_only_a_block_that_says_the_same_keeps_its_translation(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    assert T.alike("Hello Hero", "Hello, Hero!") and T.alike("WITHOUT THESE RISKS", "WITH0UT THESE RISKS.")
    assert not T.alike("92: BASASHI MUSASHI NIGHT EMPEROR COLOSSUS LYCAGON THE NIGHTSLAYER", "92: BASASHI MUSASHI"), \
        "it read lines that are now their own blocks: its translation holds them too"


def test_a_page_can_be_read_again_from_review(client, done):
    queue = client.web.queue
    queue.pause("Claude plan limit")
    ask = lambda page: client.post("/api/review/read-again", json={"path": done, "page": page})
    assert ask("001.jpg").status_code == 200 and ask("002.jpg").status_code == 200
    assert [(i["path"], i["pages"]) for i in queue.items] == [(done, ["001.jpg", "002.jpg"])], "one item, its pages together"
    assert ask("nope.jpg").status_code == 404
    assert client.post("/api/review/read-again", json={"path": "A/A - Vol. 03.cbz", "page": "001.jpg"}).status_code == 404, "not translated yet"
    queue.items.clear()
    queue.add([done])
    assert ask("001.jpg").status_code == 409, "the whole file is waiting already"


def test_a_line_can_be_asked_again(client, done, monkeypatch):
    T, asked = client.web.T, []
    def claude(system, prompt, *_, **__):
        asked.append((system, prompt))
        return {"text": " Salut, héros "}
    monkeypatch.setattr(T, "claude", claude)
    line = client.get("/api/review", params={"path": done}).json()["pages"][0]["lines"][0]
    assert line["glossary"]
    ask = lambda **more: client.post("/api/review/retranslate", json={"path": done, "line": "001-1", "note": "say héros", **more})
    assert ask().json() == {"text": "Salut, héros", "warning": None}
    system, prompt = asked[0]
    assert "French" in system and "say héros" in prompt and "Hero\tHéros" in prompt and '"present": "Salut"' in prompt
    assert T.load_lines("A - Ch. 0001", "fr")["001-1"]["text"] == "Salut", "nothing is saved"
    assert ask(line="nope").status_code == 404 and ask(note="x" * 501).status_code == 422
    assert ask(path="../x.cbz").status_code == 404
    def limited(*_, **__):
        raise T.PlanLimit("You've hit your limit")
    monkeypatch.setattr(T, "claude", limited)
    reply = ask()
    assert reply.status_code == 429 and "plan limit" in reply.json()["detail"]
    assert ask().status_code == 429, "the next request is not blocked"


def test_failures_to_check(client, tmp_path):
    cbz(tmp_path / "lib/A/broken.cbz")
    client.post("/api/queue", json={"paths": ["A/broken.cbz"]})
    until(lambda: state(client, "A/broken.cbz") == "failed")
    failed = client.get("/api/attention").json()["failed"]
    assert [(f["path"], f["message"]) for f in failed] == [("A/broken.cbz", "This page is damaged")]
    client.post(f"/api/queue/{failed[0]['id']}/seen")
    assert client.get("/api/attention").json()["count"] == 0 and state(client, "A/broken.cbz") == "failed"
    cbz(tmp_path / "lib/A/login.cbz")
    client.post("/api/queue", json={"paths": ["A/login.cbz"]})
    until(lambda: client.get("/api/attention").json()["stopped"])
    assert "Invalid API key" in client.get("/api/attention").json()["stopped"]


def test_old_logs_are_taken_over_once(client, done, load):
    item = {"id": "old", "path": done, "state": "done", "language": "fr", "linked": False, "message": "", "started": 1, "finished": 2,
            "log": ["Did not fit, check by eye: 001-1, 009-9"]}
    with client.web.T.DB.writing() as run:
        run("DELETE FROM state WHERE key = 'checks'")
        run("INSERT INTO queue (id, position, data) VALUES ('old', 1, ?)", (json.dumps(item),))
    client.web.queue.load()
    assert flagged(client) == {"001-1": ["fit", "glossary"]}
    client.post("/api/attention/fine", json={"path": done, "lines": ["001-1"]})
    client.web.queue.load()
    assert flagged(client) == {}


def test_translation_records_what_to_check(client, done, tmp_path, monkeypatch):
    T = client.web.T
    def rows():
        with T.DB.reading() as run:
            return run("SELECT block, kind, text, fine FROM checks ORDER BY block")
    chapter, tight = T.Chapter(tmp_path / "lib" / done), ["001-1"]
    monkeypatch.setattr(T, "letter", lambda page, blocks, *_: (None, tight if blocks else []))
    T.write(chapter, tmp_path / "out_fr" / done, chapter.zip, chapter.names, None, "fr", lambda i: None)
    assert rows() == [("001-1", "fit", "Salut", 0)]
    T.write(chapter, tmp_path / "out_fr" / done, chapter.zip, ["002.jpg"], None, "fr", lambda i: None)
    assert len(rows()) == 1, "another page says nothing about this one"
    tight = []
    T.write(chapter, tmp_path / "out_fr" / done, chapter.zip, ["001.jpg"], None, "fr", lambda i: None)
    assert rows() == []
    monkeypatch.setattr(T, "claude", lambda *_, **__: {"blocks": [], "skip": [], "terms": [], "address": []})
    lines = T.translate([{"id": "001-1", "text": "Hello Hero"}], [], T.Glossary("A", "fr"), chapter.path.stem, "m")
    chapter.save("fr", lines)
    assert flagged(client) == {"001-1": ["missing"]}


def test_claude_gets_only_the_terms_the_text_mentions(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    terms = {"Goblin": "Gobelin", "King of Heroes": "Roi des héros", "Mana Stone": "Pierre de mana", "Élan": "Élan",
             "The One": "L'Unique", "Ki": "Ki", "Hero": "Héros"}
    texts = ["The goblins RAN!", "The king of HER0ES", "élan\nvital", "This one?"]
    assert list(T.mentioned(terms, texts)) == ["Goblin", "King of Heroes", "Élan", "The One"], \
        "plurals, case and accents; one uncommon word is enough; common words count when there is nothing else"
    assert list(T.mentioned(terms, ["Two heroes", "ki"])) == ["King of Heroes", "Ki", "Hero"]
    assert T.mentioned(terms, []) == {}


def test_translation_prompt_is_compact(client, done, monkeypatch):
    T, asked = client.web.T, []
    with T.Glossary("A", "fr").editing() as data:
        data["terms"] |= {"Dungeon": "Donjon", "Sword": "Épée"}
        data["address"]["A -> B"] = "tu"
        data["notes"].append("Keep it short.")

    def claude(system, prompt, schema, *_, **__):
        asked.append((system, prompt, schema))
        return {"blocks": [{"id": 1, "text": " Le donjon "}, {"id": 3, "text": "Ignoré"}, {"id": 9, "text": "?"}],
                "skip": [3], "terms": [], "address": []}
    monkeypatch.setattr(T, "claude", claude)
    blocks = [{"id": "p/001-1", "text": "The DUNGEON\tgate"}, {"id": "p/001-2", "text": "Run!"}, {"id": "p/001-3", "text": "scans.example"}]
    lines = T.translate(blocks, [{"en": "Hello\nHero", "text": "Salut\nhéros"}], T.Glossary("A", "fr"), "A - Ch. 0001", "m")
    assert lines == {"p/001-1": {"en": "The DUNGEON\tgate", "text": "Le donjon", "skip": False},
                     "p/001-2": {"en": "Run!", "text": "", "skip": True},
                     "p/001-3": {"en": "scans.example", "text": "", "skip": True}}, "numbers map back to ids; skip wins; a block not returned is left out"
    system, prompt, schema = asked[0]
    assert prompt.endswith("Blocks:\n1\t-\tThe DUNGEON gate\n2\t-\tRun!\n3\t-\tscans.example")
    assert "Hello\\nHero\tSalut\\nhéros" in prompt, "line breaks stay visible, one line per block"
    assert "Dungeon\tDonjon" in prompt and "Hero\tHéros" in prompt and "Sword" not in prompt, "the terms of these lines only"
    assert "A -> B: tu" in prompt and "- Keep it short." in prompt and "Glossary of the series A:" in prompt
    assert schema["properties"]["skip"]["items"] == {"type": "integer"} and "number" in system


# ---------------------------------------------------------------- pipeline

def test_a_line_is_read_without_its_neighbours_letters(load):
    import numpy as np
    T = load(SCANTRADARR_NO_LOGIN="1").T
    page = np.full((120, 300, 3), 254, np.uint8)
    page[40:60, 30:90] = 0     # its own letters
    page[40:60, 104:130] = 0   # the first letter of the next bubble's text, inside the crop's margin
    page[5:12, 200:260] = 0    # something far away
    box, neighbour = [28, 38, 92, 62], [102, 36, 190, 64]
    plain = T.own_crop(page, box, None, [], 10)[0]
    assert plain.shape == (44, 84, 3) and (plain == 0).any(), "nothing to keep apart: the crop as it was"
    crop, x, y = T.own_crop(page, box, [10, 10, 296, 110], [neighbour], 10)
    assert (x, y) == (18, 28)
    assert (crop[40 - y:60 - y, 30 - x:90 - x] == 0).all(), "its own letters are untouched"
    assert (crop[40 - y:60 - y, 104 - x:130 - x] == 254).all(), "the neighbour's are painted over"
    page[40:60, 30:90] = 80  # letters on a flat background that the bubble is not told apart from
    assert (T.own_crop(page, box, [10, 10, 296, 110], [neighbour], 10)[0][40 - y:60 - y, 30 - x:90 - x] == 80).all()
    overlapping = [50, 38, 140, 64]  # part of the same line: left alone
    kept = T.own_crop(page, box, None, [overlapping], 10)[0]
    assert (kept[40 - y:60 - y, 104 - x:110 - x] == 0).all()


def detector(found, page=(1000, 1000)):
    """A detector that finds these (is a bubble, box, score)."""
    return type("Net", (), {"run": lambda self, outputs, feed: [
        np.array([[0 if bubble else 1 for bubble, _, _ in found]]), np.array([[box for _, box, _ in found]], np.float32),
        np.array([[score for _, _, score in found]], np.float32)]})()


def test_a_sound_effect_across_a_bubble_stays_apart_from_its_text():
    import translate as T
    page = np.full((1000, 1000, 3), 255, np.uint8)
    bubble, text, sound = [200, 100, 400, 300], [240, 150, 360, 250], [100, 50, 600, 900]
    _, texts = T.detect(detector([(True, bubble, 0.97), (False, text, 0.92), (False, sound, 0.58)]), page)
    assert texts == [text, sound], "not one box over the bubble's text, the sound effect and the art between"
    twice = [235, 160, 370, 245]  # the same lines found again
    _, texts = T.detect(detector([(True, bubble, 0.97), (False, text, 0.92), (False, twice, 0.6)]), page)
    assert texts == [[235, 150, 370, 250]], "two boxes over the same lines are still one"
    _, texts = T.detect(detector([(False, text, 0.92), (False, sound, 0.58)]), page)
    assert texts == [sound], "outside any bubble, as before"


def test_a_text_inside_another_is_not_read_twice():
    import translate as T
    page = np.full((200, 300, 3), 250, np.uint8)
    page[20:40, 20:200] = 0    # a sound effect
    page[100:120, 100:160] = 0  # a bubble's text across it
    sound, text = [10, 10, 290, 190], [95, 95, 165, 125]
    crop, x, y = T.own_crop(page, sound, None, [text], 5)
    assert (crop[100 - y:120 - y, 100 - x:160 - x] == 250).all() and (crop[20 - y:40 - y, 20 - x:200 - x] == 0).all()


def test_the_translator_knows_which_texts_are_in_a_bubble(load, monkeypatch):
    T, sent = load(SCANTRADARR_NO_LOGIN="1").T, []
    def claude(system, prompt, *_, **__):
        sent.append((system, blocks_of(prompt)))
        return {"blocks": [{"id": 1, "text": "Salut"}], "skip": [2], "terms": [], "address": []}
    monkeypatch.setattr(T, "claude", claude)
    glossary = type("G", (), {"lang": "fr", "prompt": lambda self, texts: "", "add": lambda self, *_: None})()
    blocks = [{"id": "p-1", "text": "HI", "bubble": [1, 1, 9, 9]}, {"id": "p-2", "text": "RUSTLE", "bubble": None}]
    lines = T.translate(blocks, [], glossary, "A - Ch. 0001", "m")
    assert sent[0][1] == ["1\tb\tHI", "2\t-\tRUSTLE"]
    assert "sound effects" in sent[0][0].split("Put in skip")[1].split("\n")[0], "they stay as drawn"
    assert lines["p-2"] == {"en": "RUSTLE", "text": "", "skip": True}


def test_parts_never_split_a_page(load):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    pages = [(f"p{i}", [0] * 9) for i in range(100)]
    runs = T.parts(pages)
    assert [p for r in runs for p in r] == pages and all(120 <= sum(len(b) for _, b in r) <= 260 for r in runs)
    assert T.parts([("a", [])]) == [] and len(T.parts(pages[:20])) == 1


def test_volume_reuses_chapter_pages_and_resumes(load, tmp_path, monkeypatch):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    read, calls = [], []

    def fake_read(pages, keys, net, model, tick):
        read.extend(pages)
        return {n: [{"id": f"{keys[n]}-1", "box": [1, 1, 9, 9], "bubble": None, "text": n, "confidence": 1, "lines": []}] for n in pages}

    def fake_claude(system, prompt, *_, **__):
        calls.append(prompt)
        if len(calls) == 2:
            raise T.PlanLimit("limit")
        blocks = [line.split("\t") for line in blocks_of(prompt)]
        return {"blocks": [{"id": int(n), "text": "fr " + en} for n, _, en in blocks], "skip": [], "terms": [{"en": "x", "text": "y"}], "address": []}

    monkeypatch.setattr(T, "analyse", fake_read)
    monkeypatch.setattr(T, "already_in", lambda *_: False)
    monkeypatch.setattr(T, "claude", fake_claude)
    monkeypatch.setattr(T, "letter", lambda page, *_: (Image.fromarray(page), []))
    net = lambda name: None
    lib = tmp_path / "lib/A"
    T.translate_chapter(lib / "A - Ch. 0001.cbz", tmp_path / "out/1.cbz", "m", net, "fr")
    with zipfile.ZipFile(lib / "A - Ch. 0001.cbz") as ch, zipfile.ZipFile(lib / "A - Vol. 01.cbz", "w") as vol:
        vol.writestr("0001-0001.jpg", ch.read("001.jpg"))
        vol.writestr("0001-0002.jpg", ch.read("002.jpg"))
        new = io.BytesIO()
        Image.new("RGB", (50, 50), "red").save(new, "JPEG")
        vol.writestr("0002-0001.jpg", new.getvalue())
    read.clear()
    with pytest.raises(T.PlanLimit):
        T.translate_chapter(lib / "A - Vol. 01.cbz", tmp_path / "out/v.cbz", "m", net, "fr")
    assert read == ["0002-0001.jpg"] and not (tmp_path / "out/v.cbz").exists()
    T.translate_chapter(lib / "A - Vol. 01.cbz", tmp_path / "out/v.cbz", "m", net, "fr")
    assert read == ["0002-0001.jpg"], "pages are read once"
    assert T.Chapter(lib / "A - Vol. 01.cbz").translation("fr")["0001-0002-1"]["text"] == "fr 002.jpg"
    assert "002.jpg\tfr 002.jpg" in calls[-1], "the lines just before are given as context"


@pytest.mark.parametrize("text,limit", [("You've hit your session limit · resets 3pm", True), ("Claude usage limit reached", True),
                                        ("Invalid API key · Please run /login", False), ("Prompt is too long", False)])
def test_limit_messages(load, text, limit):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    assert isinstance(T.claude_problem(text), T.PlanLimit) == limit


def test_avif_pages_are_kept(load, tmp_path, monkeypatch):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    path = tmp_path / "lib/A/A - Ch. 0005.cbz"
    with zipfile.ZipFile(path, "w") as z:
        for name, kind in (("1.webp", "WEBP"), ("2.avif", "AVIF")):
            image = io.BytesIO()
            Image.new("RGB", (60, 90), "white").save(image, kind)
            z.writestr(name, image.getvalue())
    chapter = T.Chapter(path)
    assert chapter.names == ["1.webp", "2.avif"]
    monkeypatch.setattr(T, "letter", lambda page, *_: (Image.fromarray(page), []))
    T.write(chapter, tmp_path / "o.cbz", chapter.zip, chapter.names, None, "fr", lambda i: None)
    with zipfile.ZipFile(tmp_path / "o.cbz") as z:
        assert [Image.open(io.BytesIO(z.read(n))).format for n in z.namelist()] == ["WEBP", "AVIF"]


@pytest.mark.parametrize("line,linked", [("Je ne sais pas ce que tu veux, mais c'est la vie", True), ("I do not know what you want but that is the way", False)])
def test_french_files_are_linked(load, tmp_path, monkeypatch, line, linked):
    web = load(SCANTRADARR_NO_LOGIN="1")
    T, rel = web.T, "A/A - Vol. 03.cbz"
    made = tmp_path / "out_fr/A/A - Vol. 03.cbz"
    monkeypatch.setattr(T, "detect", lambda net, page: ([], [[1, 1, 9, 9]]))
    monkeypatch.setattr(T, "ocr", lambda page, box: (line, 1.0, []))
    asked = []
    monkeypatch.setattr(T, "analyse", lambda pages, *_: asked.append(1) or {n: [] for n in pages})
    monkeypatch.setattr(T, "letter", lambda page, *_: (None, []))
    for _ in range(2):  # linking again is harmless
        T.translate_chapter(tmp_path / "lib" / rel, made, "m", lambda name: None, "fr")
    assert made.samefile(tmp_path / "lib" / rel) == linked == (not asked)
    assert not list((tmp_path / "out_fr").rglob("*.part"))
    item = next(f for f in web.library()[0]["files"] if f["path"] == rel)
    assert item["translated"] and item["linked"] == linked
    original = (tmp_path / "lib" / rel).read_bytes()
    T.translate_chapter(tmp_path / "lib" / rel, made, "m", lambda name: None, "fr", redo=True)
    assert asked and not made.samefile(tmp_path / "lib" / rel)
    assert (tmp_path / "lib" / rel).read_bytes() == original, "the library file is never written to"


# ---------------------------------------------------------------- settings

def test_change_folders(load, tmp_path):
    cbz(tmp_path / "other/B/B - Ch. 0001.cbz")
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        now = c.get("/api/settings").json()
        assert now["library"] == str(tmp_path / "lib") and not now["out_missing"] and now["warning"] is None
        reply = c.put("/api/settings", json={"library": str(tmp_path / "other"), "out": str(tmp_path / "new/tree/mangas"), "language": "fr"})
        assert reply.status_code == 200 and (tmp_path / "new/tree/mangas_fr").is_dir()
        assert not list((tmp_path / "new/tree/mangas_fr").iterdir()), "the link test leaves nothing behind"
        assert [s["name"] for s in c.get("/api/library").json()] == ["B"]
        c.post("/api/queue", json={"paths": ["B/B - Ch. 0001.cbz"]})
        until(lambda: state(c, "B/B - Ch. 0001.cbz") == "done")
        assert (tmp_path / "new/tree/mangas_fr/B/B - Ch. 0001.cbz").is_file()
    assert load(SCANTRADARR_NO_LOGIN="1").LIBRARY == tmp_path / "other", "kept after a restart"


def test_languages_can_be_checked_but_only_french_works(load, tmp_path):
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        known = c.get("/api/languages").json()
        assert list(known["languages"]) == ["fr"] and known["planned"]["es"] == "Spanish" and known["wanted"] == ["fr"]
        body = {k: c.get("/api/settings").json()[k] for k in ("library", "out", "language")}
        for languages, why in ((["es"], "supported"), (["fr", "xx"], "Unknown"), ([], "supported")):
            reply = c.put("/api/settings", json={**body, "languages": languages})
            assert reply.status_code == 422 and why in reply.json()["detail"], languages
        assert c.get("/api/settings").json()["languages"] == ["fr"]
        reply = c.put("/api/settings", json={**body, "languages": ["es", "fr", "de"]})
        assert reply.status_code == 200 and reply.json()["languages"] == ["fr", "es", "de"], "the default first"
        assert c.get("/api/languages").json()["wanted"] == ["fr", "es", "de"]
        assert list(c.get("/api/languages").json()["languages"]) == ["fr"], "nothing else can be translated into"
        assert c.put("/api/settings", json=body).json()["languages"] == ["fr", "es", "de"], "left out: kept"
    assert "- es" in (tmp_path / "data" / "config.yaml").read_text()
    assert load(SCANTRADARR_NO_LOGIN="1").WANTED == ["fr", "es", "de"], "kept after a restart"


def test_bad_folders_are_refused(client, tmp_path):
    lib, out = str(tmp_path / "lib"), str(tmp_path / "out")
    for library, french in ((str(tmp_path / "nope"), out), ("lib", out), ("", out), (lib, lib + "/FR"), (lib, str(tmp_path / "lib/../lib/x")),
                            (lib, str(tmp_path / "fake.py/x")), (lib, str(tmp_path / "data/x")), (lib, "/")):
        assert client.put("/api/settings", json={"library": library, "out": french, "language": "fr"}).status_code == 422, (library, french)
    assert client.get("/api/settings").json()["library"] == lib and not list((tmp_path / "lib").glob("*_fr"))


def test_folders_wait_for_the_queue(client, tmp_path):
    cbz(tmp_path / "lib/A/slow.cbz")
    client.post("/api/queue", json={"paths": ["A/slow.cbz"]})
    until(lambda: state(client, "A/slow.cbz") == "running")
    body = {"library": str(tmp_path / "lib"), "out": str(tmp_path / "out2"), "language": "fr"}
    assert client.put("/api/settings", json=body).status_code == 409 and not (tmp_path / "out2_fr").exists()


def test_link_warning(client, monkeypatch):
    def refuse(*_):
        raise OSError(18, "Cross-device link")
    monkeypatch.setattr(client.web.os, "link", refuse)
    assert "Cross-device" in client.get("/api/settings").json()["warning"]


def test_folder_list(client, tmp_path):
    found = client.get("/api/folders", params={"path": str(tmp_path / "lib")}).json()
    assert found == {"path": str(tmp_path / "lib"), "parent": str(tmp_path), "folders": ["A"]}
    assert client.get("/api/folders", params={"path": str(tmp_path / "lib/gone/x")}).json()["path"] == str(tmp_path / "lib")


def test_settings_need_a_session(sso):
    assert sso.get("/api/settings").status_code == 401 and sso.get("/api/folders").status_code == 401


def glossaries(T):
    with T.DB.reading() as run:
        return run("SELECT series, language FROM glossaries ORDER BY language")


def test_glossary_belongs_to_the_series_folder(client, load, tmp_path, monkeypatch):
    """Files naming their series differently share one glossary, which can be filled in beforehand."""
    assert client.get("/api/glossary?series=A").json()["terms"] == {}
    assert glossaries(client.web.T) == [], "looking at it creates nothing"
    client.patch("/api/glossary?series=A", json={"terms": {"Hero": "Héros"}})
    T, asked = client.web.T, []
    monkeypatch.setattr(T, "already_in", lambda *_: False)
    monkeypatch.setattr(T, "analyse", lambda pages, keys, *_: {n: [{"id": f"{keys[n]}-1", "text": "Hi Hero", "box": [1, 1, 9, 9], "bubble": None, "lines": []}] for n in pages})
    monkeypatch.setattr(T, "letter", lambda page, *_: (None, []))

    def fake_claude(system, prompt, *_, **__):
        asked.append(prompt)
        return {"blocks": [{"id": n, "text": "Salut"} for n in numbers(prompt)], "skip": [], "terms": [{"en": "Sword", "text": "Épée"}], "address": []}

    monkeypatch.setattr(T, "claude", fake_claude)
    T.translate_chapter(tmp_path / "lib/A/A - Vol. 03.cbz", tmp_path / "out/x.cbz", "m", lambda n: None, "fr", series="A")
    assert "Héros" in asked[0]
    assert client.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héros", "Sword": "Épée"}
    assert glossaries(T) == [("A", "fr")]


# ---------------------------------------------------------------- language

def test_language_default_and_per_series(load, tmp_path, monkeypatch):
    """Only French ships; a made-up second language shows the two settings work."""
    web = load(SCANTRADARR_NO_LOGIN="1")
    monkeypatch.setitem(web.T.LANGUAGES, "xx", {**web.T.LANGUAGES["fr"], "name": "Test", "forms": ("a", "b")})
    with TestClient(web.app) as c:
        of = lambda: (lambda s: (s["language"], s["own_language"]))(c.get("/api/library").json()[0])
        assert c.get("/api/languages").json()["default"] == "fr" and of() == ("fr", False)
        c.patch("/api/glossary?series=A", json={"terms": {"Hero": "Héros"}})
        assert c.put("/api/series", json={"series": "A", "language": "xx"}).json() == {"language": "xx", "own_language": True}
        assert of() == ("xx", True) and web.language_of("other") == "fr"
        assert c.get("/api/glossary?series=A").json()["terms"] == {}, "one glossary per series and language"
        c.patch("/api/glossary?series=A", json={"terms": {"Hero": "Xero"}, "address": {"A -> B": "b"}})
        assert c.patch("/api/glossary?series=A", json={"address": {"A -> B": "tu"}}).status_code == 422
        assert c.post("/api/queue", json={"paths": ["A/A - Vol. 03.cbz"]}).json()["items"][0]["language"] == "xx"
        until(lambda: state(c, "A/A - Vol. 03.cbz") == "done")
        c.put("/api/series", json={"series": "A", "language": None})
        assert of() == ("fr", False) and c.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héros"}
        body = {k: c.get("/api/settings").json()[k] for k in ("library", "out")}
        assert c.put("/api/settings", json={**body, "language": "xx"}).json()["language"] == "xx" and of() == ("xx", False)
        assert c.put("/api/settings", json={**body, "language": "fr"}).status_code == 200
        c.put("/api/series", json={"series": "A", "language": "fr"})
    assert glossaries(web.T) == [("A", "fr"), ("A", "xx")]
    assert load(SCANTRADARR_NO_LOGIN="1").SERIES_LANGUAGE == {"A": "fr"}, "kept after a restart"


def test_other_languages_are_refused(client, tmp_path):
    assert list(client.get("/api/languages").json()["languages"]) == ["fr"]
    reply = client.put("/api/series", json={"series": "A", "language": "es"})
    assert reply.status_code == 422 and reply.json()["detail"] == "Only French is supported for now."
    assert client.put("/api/settings", json={"library": str(tmp_path / "lib"), "out": str(tmp_path / "out2"), "language": "es"}).status_code == 422
    assert not (tmp_path / "out2_fr").exists() and client.put("/api/series", json={"series": "..", "language": "fr"}).status_code == 404


def test_second_language_shares_the_reading(load, tmp_path, monkeypatch):
    T = load(SCANTRADARR_NO_LOGIN="1").T
    monkeypatch.setitem(T.LANGUAGES, "xx", {**T.LANGUAGES["fr"], "name": "Test"})
    reads = []
    monkeypatch.setattr(T, "already_in", lambda *_: False)
    monkeypatch.setattr(T, "analyse", lambda pages, keys, *_: reads.append(1) or {n: [{"id": f"{keys[n]}-1", "text": "Hi", "box": [1, 1, 9, 9], "bubble": None, "lines": []}] for n in pages})
    monkeypatch.setattr(T, "letter", lambda page, *_: (None, []))
    monkeypatch.setattr(T, "claude", lambda system, prompt, *_, **__: {"blocks": [{"id": n, "text": system.split("into ")[1][:6]} for n in numbers(prompt)], "skip": [], "terms": [{"en": "Hi", "text": "Hi"}], "address": []})
    path, run = tmp_path / "lib/A/A - Vol. 03.cbz", lambda lang, **k: T.translate_chapter(tmp_path / "lib/A/A - Vol. 03.cbz", tmp_path / f"{lang}.cbz", "m", lambda n: None, lang, series="A", **k)
    run("fr"), run("xx"), run("xx", redo=True)
    assert len(reads) == 1, "the pages are read once for all languages"
    assert T.Chapter(path).translation("fr")["001-1"]["text"] == "French" and len(T.Chapter(path).translation("xx")) == 2


# ------------------------------------------------------ translated folders

def save_out(c, out):
    body = {k: c.get("/api/settings").json()[k] for k in ("library", "language")}
    return c.put("/api/settings", json={**body, "out": str(out)})


def files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_missing_folders_are_created(load, tmp_path):
    out = tmp_path / "not/there/mangas_translated"
    web = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_OUT=out)
    with TestClient(web.app) as c:
        assert (tmp_path / "not/there/mangas_translated_fr").is_dir() and not c.get("/api/settings").json()["out_missing"]
        shutil.rmtree(tmp_path / "not")
        c.post("/api/queue", json={"paths": ["A/A - Vol. 03.cbz"]})
        until(lambda: state(c, "A/A - Vol. 03.cbz") == "done")
        assert files(tmp_path / "not") == ["there/mangas_translated_fr/A/A - Vol. 03.cbz"] and not out.exists()
        shutil.rmtree(tmp_path / "not")
        assert save_out(c, out).status_code == 200 and (tmp_path / "not/there/mangas_translated_fr").is_dir()


def test_languages_have_their_own_folder(load, tmp_path, monkeypatch):
    web = load(SCANTRADARR_NO_LOGIN="1")
    monkeypatch.setitem(web.T.LANGUAGES, "xx", {**web.T.LANGUAGES["fr"], "name": "Test"})
    rel = "A/A - Vol. 03.cbz"
    with TestClient(web.app) as c:
        for lang in ("fr", "xx"):
            c.put("/api/series", json={"series": "A", "language": lang})
            assert not c.get("/api/library").json()[0]["files"][0]["translated"]
            c.post("/api/queue", json={"paths": [rel]})
            until(lambda: state(c, rel) == "done")
            assert c.get("/api/library").json()[0]["files"][0]["translated"]
        assert all(files(tmp_path / f"out_{lang}") == ["A/A - Vol. 03.cbz"] for lang in ("fr", "xx"))


# ----------------------------------------------------------------- metrics

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def scrape(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as reply:
        lines = reply.read().decode().splitlines()
    return {k.removeprefix("scantradarr_"): float(v) for k, v in (l.rsplit(" ", 1) for l in lines if not l.startswith("#"))}


def test_metrics(load, tmp_path, monkeypatch):
    port = free_port()
    for name in ("linked", "broken", "limit"):
        cbz(tmp_path / f"lib/A/{name}.cbz")
    web = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_METRICS_PORT=port)
    with TestClient(web.app) as c:
        before = scrape(port)
        assert before['files_total{language="fr",result="failed"}'] == 0 and before['library_files{language="fr"}'] == 6
        assert before["database_up"] == 1 and before['library_translated_files{language="fr"}'] == 0
        c.post("/api/queue", json={"paths": [f"A/{n}.cbz" for n in ("A - Vol. 03", "linked", "broken", "limit")]})
        until(lambda: c.get("/api/queue").json()["paused"])
        web.library_count["until"] = 0
        now = scrape(port)
        assert [now[f'files_total{{language="fr",result="{r}"}}'] for r in ("translated", "linked", "failed")] == [1, 1, 1]
        assert now['pages_total{language="fr"}'] == 2 and now['claude_tokens_total{kind="output"}'] == 20
        assert now['queue_paused{reason="plan_limit"}'] == 1 and now['queue_paused{reason="error"}'] == 0
        assert now['queue_files{state="waiting"}'] == 1 and now['queue_files{state="failed"}'] == 1 and now["running_seconds"] == 0
        assert now['stage_seconds_total{stage="read"}'] > 0 and now['library_translated_files{language="fr"}'] == 2
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics") as reply:
            assert b"Vol. 03" not in reply.read(), "no names"
        assert c.get("/metrics").status_code == 404, "never on the app's own port"
        monkeypatch.setattr(web.T.DB, "reading", lambda: (_ for _ in ()).throw(db.Unavailable("away")))
        assert scrape(port)["database_up"] == 0
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/")
    with pytest.raises(urllib.error.URLError):
        scrape(port)


def test_metrics_are_off_by_default(load, sso):
    assert sso.get("/metrics").headers["location"] == "/login"
    with pytest.raises(SystemExit, match="port number"):
        load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_METRICS_PORT="x")


def test_claude_is_counted(load, monkeypatch, capsys):
    T = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_PROGRESS="1").T
    reply = {"structured_output": {"a": 1}, "usage": {"input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": None}}
    monkeypatch.setattr(T.subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], 0, json.dumps(reply), ""))
    assert T.claude("s", "p", {}, "m", ".") == {"a": 1}
    reply.update(is_error=True, result="You've hit your limit")
    with pytest.raises(T.PlanLimit):
        T.claude("s", "p", {}, "m", ".")
    sent = [json.loads(line[2:])["count"] for line in capsys.readouterr().out.splitlines() if line.startswith("@@")]
    assert ["claude_tokens_total", 7, {"kind": "output"}] in sent
    assert [s[2]["result"] for s in sent if s[0] == "claude_requests_total"] == ["ok", "plan_limit"]


# ------------------------------------------------------------------ models

@pytest.fixture
def store(tmp_path):
    """A small web server in place of the bucket."""
    import functools
    from http.server import SimpleHTTPRequestHandler
    root = tmp_path / "bucket"
    root.mkdir()
    (root / "detector.onnx").write_bytes(b"model")

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *_): pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_models_are_downloaded_once_and_checked(load, store, tmp_path, monkeypatch):
    root, address = store
    T = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_MODELS_URL=address).T
    with pytest.raises(T.Stop, match="not the file the app expects"):
        T.model_path("detector.onnx")
    assert not list((tmp_path / "data/models").iterdir()), "nothing wrong or partial is kept"
    monkeypatch.setitem(T.model_files.MODELS, "detector.onnx", hashlib.sha256(b"model").hexdigest())
    path = Path(T.model_path("detector.onnx"))
    assert path == tmp_path / "data/models/detector.onnx" and path.read_bytes() == b"model"
    path.write_bytes(b"damaged")
    assert Path(T.model_path("detector.onnx")).read_bytes() == b"model", "a damaged file is downloaded again"
    (root / "detector.onnx").unlink()
    assert T.model_path("detector.onnx") == str(path), "no download when it is there"
    with pytest.raises(T.Stop, match="Could not download"):
        T.model_path("lama.onnx")


def test_models_address_in_settings(load, store, monkeypatch):
    _, address = store
    monkeypatch.setenv("SCANTRADARR_MODELS_URL", "")
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        body = {k: v for k, v in c.get("/api/settings").json().items() if k in ("library", "out", "language", "models")}
        assert body["models"] == web.T.model_files.ADDRESS
        for bad in ("", "ftp://x", "file:///etc", address + "/nothing"):
            assert c.put("/api/settings", json={**body, "models": bad}).status_code == 422, bad
        assert c.get("/api/settings").json()["models"] == body["models"]
        assert c.put("/api/settings", json={**body, "models": address + "/"}).json()["models"] == address
        assert os.environ["SCANTRADARR_MODELS_URL"] == address, "what translate.py receives"
    assert load(SCANTRADARR_NO_LOGIN="1").MODELS_URL == address, "kept after a restart"


# -------------------------------------------------------------- config.yaml

def test_config_is_created_from_the_environment(load, tmp_path):
    web = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_OUT="/a/first")
    text = (tmp_path / "data/config.yaml").read_text()
    assert f'library: "{tmp_path}/lib"' in text and 'translated: "/a/first"' in text and "# Where your manga are" in text
    assert "\nseries:" not in text
    web = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_OUT="/a/second")
    assert str(web.OUT) == "/a/first", "the file wins"
    assert (tmp_path / "data/config.yaml").read_text() == text


def test_config_fills_settings_and_follows_the_app(load, tmp_path):
    path = tmp_path / "data/config.yaml"
    path.parent.mkdir()
    path.write_text("# mine\nlanguage: fr   # why not\nseries:\n  # a number is a name too\n  86:\n    language: fr\n")
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        seen = c.get("/api/settings").json()
        assert seen["config"] == str(path) and web.language_of("86") == "fr" and web.SERIES_LANGUAGE == {"86": "fr"}
        path.write_text(path.read_text() + f"library: {tmp_path}/by-hand\n")  # edited while the app runs
        c.put("/api/series", json={"series": "A", "language": "fr"})
        assert save_out(c, tmp_path / "chosen").status_code == 200
        text = path.read_text()
        assert "# mine" in text and "language: fr   # why not" in text and "# a number is a name too" in text
        assert f'translated: "{tmp_path}/chosen"' in text and "  A:\n    language: fr\n" in text
        assert f"library: {tmp_path}/by-hand" in text, "an edit made by hand is kept"
        c.put("/api/series", json={"series": "A", "language": None})
        assert "  A:" not in path.read_text() and "86:" in path.read_text()
    web = load(SCANTRADARR_NO_LOGIN="1")
    assert str(web.LIBRARY) == f"{tmp_path}/by-hand" and web.OUT == tmp_path / "chosen" and web.SERIES_LANGUAGE == {"86": "fr"}


@pytest.mark.parametrize("text, words", [("translated: {a} {b}", "needs quotes"), ("langage: fr", "unknown setting langage"), ("language: xx", "Unknown language xx"),
                                         ("language: 3", "must be text"), ("- a", "one setting per line"), ("series: [A]", "under series"), ("series: {A: {language: xx}}", "Unknown language xx"), ("automatic: {files: 0}", "from 1 to 1000"), ("automatic: {from: 1}", "times between quotes")])
def test_wrong_config_stops_the_app_with_a_reason(load, tmp_path, text, words):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/config.yaml").write_text(text)
    with pytest.raises(SystemExit, match=words):
        load(SCANTRADARR_NO_LOGIN="1")
    assert (tmp_path / "data/config.yaml").read_text() == text


def test_broken_or_read_only_config_changes_nothing(client, done, tmp_path):
    path, before = tmp_path / "data/config.yaml", files(tmp_path / "out_fr")
    text = path.read_text()
    path.write_text("a: b: c")
    assert save_out(client, tmp_path / "elsewhere").status_code == 409
    path.write_text(text)
    path.chmod(0o444)
    reply = save_out(client, tmp_path / "elsewhere")
    assert reply.status_code == 409 and "read-only" in reply.json()["detail"]
    assert client.put("/api/series", json={"series": "A", "language": "fr"}).status_code == 409
    path.chmod(0o644)
    assert files(tmp_path / "out_fr") == before and not (tmp_path / "elsewhere_fr").exists() and path.read_text() == text and not client.web.SERIES_LANGUAGE


# ---------------------------------------------------------------- database

def test_sqlite_unless_postgres_is_configured(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.delenv("SCANTRADARR_DATABASE", raising=False)
    base = db.Database(tmp_path, path)
    assert base.configured() is None and base.where == f"SQLite, {tmp_path}/scantradarr.db"
    path.write_text("postgres:\n  host: pg\n  password: 'a b'\n")
    assert base.configured() == {"host": "pg", "port": 5432, "database": "scantradarr", "user": "scantradarr", "password": "a b"}
    monkeypatch.setenv("SCANTRADARR_DATABASE", "null")
    assert base.configured() is None, "translate.py uses what the web app uses"


def test_an_older_database_is_converted(tmp_path, monkeypatch):
    monkeypatch.delenv("SCANTRADARR_DATABASE", raising=False)
    with db.connect_sqlite(tmp_path / "scantradarr.db", True) as run:  # what version 1 created
        run("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        run("CREATE TABLE lettering (file TEXT, language TEXT, block TEXT, small INTEGER NOT NULL, turn INTEGER NOT NULL, "
            "PRIMARY KEY (file, language, block))")
        run("INSERT INTO state VALUES ('version', '1')")
        run("INSERT INTO lettering VALUES ('f', 'fr', 'b', 1, 90)")
    monkeypatch.setattr(db, "connect_postgres", lambda server, write: db.connect_sqlite(tmp_path / "server.db", write))
    server = db.Database(tmp_path, tmp_path / "config.yaml")
    assert server.use({"host": "pg"}), "a new PostgreSQL takes over a file of version 1"
    with server.reading() as run:
        assert run("SELECT small, turn, align FROM lettering") == [(1, 90, "")]
    base = db.Database(tmp_path, tmp_path / "config.yaml")
    with base.reading() as run:
        assert run("SELECT small, turn, align FROM lettering") == [(1, 90, "")]
        assert run("SELECT value FROM state WHERE key = 'version'") == [(str(db.VERSION),)]


@pytest.mark.parametrize("text, words", [("postgres:", "at least a host"), ("postgres: {port: 1}", "at least a host"), ("postgres: {host: a, name: b}", "unknown setting name under postgres"),
                                         ("postgres: {host: a, port: '1'}", "must be a number"), ("postgres: {host: a, user: 12}", "must be text"), ("postgres: {host: a, password: 12}", "must be text")])
def test_wrong_postgres_settings_are_explained(tmp_path, text, words):
    (tmp_path / "config.yaml").write_text(text)
    with pytest.raises(config.ConfigError, match=words):
        config.postgres(tmp_path / "config.yaml")


def test_unreachable_postgres_stops_the_app_with_a_reason(load, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "postgres", lambda path: {"host": "127.0.0.1", "port": 1, "database": "x", "user": "x", "password": "hidden"})
    with pytest.raises(SystemExit, match="Database: ") as stop:
        load(SCANTRADARR_NO_LOGIN="1")
    assert "hidden" not in str(stop.value) and not (tmp_path / "data/scantradarr.db").exists()


def test_settings_show_the_database_but_no_password(load, tmp_path):
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        text = c.get("/api/settings").text
        assert ("PostgreSQL" if SERVER else "SQLite") in text and (not SERVER or PASSWORD not in text)


def test_a_failed_change_leaves_nothing_behind(client, done):
    T = client.web.T
    with pytest.raises(RuntimeError):
        with T.Glossary("A", "fr").editing() as data:
            data["terms"]["Sword"] = "Épée"
            raise RuntimeError
    with pytest.raises(T.db.Unavailable):
        with T.DB.writing() as run:
            run("DELETE FROM terms")
            run("SELECT nothing FROM nowhere")
    assert T.Glossary("A", "fr").data["terms"] == {"Hero": "Héros"}


def test_writers_wait_for_each_other(client):
    T, count = client.web.T, 12

    def add(i):
        with T.Glossary("A", "fr").editing() as data:
            time.sleep(0.01)
            data["terms"][f"t{i}"] = "x"

    threads = [threading.Thread(target=add, args=(i,)) for i in range(count)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert len(T.Glossary("A", "fr").data["terms"]) == count


def test_queue_survives_a_database_outage(load, tmp_path, monkeypatch):
    web = load(SCANTRADARR_NO_LOGIN="1")
    with TestClient(web.app) as c:
        real = web.T.DB.transaction

        def away(write):
            raise db.Unavailable("Database: away")

        monkeypatch.setattr(web.T.DB, "transaction", away)
        assert c.get("/api/glossary?series=A").status_code == 503
        c.post("/api/queue", json={"paths": ["A/A - Ch. 0001.cbz"]})
        until(lambda: state(c, "A/A - Ch. 0001.cbz") == "done")
        monkeypatch.setattr(web.T.DB, "transaction", real)
        c.post("/api/queue", json={"paths": ["A/A - Vol. 03.cbz"]})
        until(lambda: state(c, "A/A - Vol. 03.cbz") == "done")
    assert [i["path"] for i in load_again(load).queue.items] == ["A/A - Ch. 0001.cbz", "A/A - Vol. 03.cbz"]


def load_again(load):
    return load(SCANTRADARR_NO_LOGIN="1")


@pytest.mark.skipif(not SERVER, reason="needs TEST_POSTGRES")
def test_new_postgres_takes_over_the_sqlite_file(load, tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(config, "postgres", lambda path: None)
        web = load(SCANTRADARR_NO_LOGIN="1")
        with web.T.Glossary("A", "fr").editing() as data:
            data["terms"]["Hero"], data["notes"] = "Héros", ["n"]
        web.T.Chapter(tmp_path / "lib/A/A - Ch. 0001.cbz").save("fr", {"b": {"en": "x", "text": "é", "skip": True}}, {"001.jpg": []})
        web.queue.add(["A/A - Vol. 03.cbz"])
    web = load(SCANTRADARR_NO_LOGIN="1")
    assert web.T.Glossary("A", "fr").data["terms"] == {"Hero": "Héros"} and [i["path"] for i in web.queue.items] == ["A/A - Vol. 03.cbz"]
    assert web.T.Chapter(tmp_path / "lib/A/A - Ch. 0001.cbz").translation("fr") == {"b": {"en": "x", "text": "é", "skip": True}}
    with web.T.Glossary("A", "fr").editing() as data:
        data["terms"].clear()
    assert not load(SCANTRADARR_NO_LOGIN="1").T.Glossary("A", "fr").data["terms"], "copied once only"


# ----------------------------------------------------- database in Settings

@pytest.fixture
def fake_server(monkeypatch, tmp_path):
    """PostgreSQL servers played by SQLite files, to test the switching everywhere."""
    asked = []

    def connect(server, write):
        asked.append(server["host"])
        if (db.password_from_environment() or server["password"]) != "right":
            raise db.Unavailable("Database: password authentication failed")
        return db.connect_sqlite(tmp_path / f"{server['host']}.db", write)

    monkeypatch.setattr(db, "connect_postgres", connect)
    return asked


@pytest.mark.skipif(bool(SERVER), reason="starts on SQLite")
def test_database_is_changed_from_settings(load, tmp_path, fake_server, monkeypatch):
    web, path = load(SCANTRADARR_NO_LOGIN="1"), tmp_path / "data/config.yaml"
    pg = {"host": "pg", "port": 5432, "database": "d", "user": "u", "password": "right"}
    with TestClient(web.app) as c:
        put = lambda server: c.put("/api/database", json={"postgres": server})
        c.patch("/api/glossary?series=A", json={"terms": {"Hero": "Héros"}})
        c.post("/api/queue", json={"paths": ["A/A - Ch. 0001.cbz"]})
        until(lambda: state(c, "A/A - Ch. 0001.cbz") == "done")
        text = path.read_text()
        assert c.get("/api/settings").json()["postgres"] is None
        wrong = put({**pg, "password": "wrong"})
        assert wrong.status_code == 503 and "authentication failed" in wrong.json()["detail"]
        for bad in ({**pg, "host": " "}, {**pg, "port": 0}, {**pg, "port": "x"}, {"host": "pg"}):
            assert put(bad).status_code == 422, bad
        assert path.read_text() == text and c.get("/api/settings").json()["database"].startswith("SQLite")

        reply = put(pg)
        assert reply.json()["copied"] and reply.json()["database"] == "PostgreSQL, database d on pg"
        assert reply.json()["postgres"] == {"host": "pg", "port": 5432, "database": "d", "user": "u", "has_password": True} and '"right"' not in reply.text
        assert path.stat().st_mode & 0o777 == 0o600
        assert config.postgres(path) == pg and "# Where your manga are" in path.read_text()
        assert json.loads(os.environ["SCANTRADARR_DATABASE"]) == pg, "what translate.py receives"
        assert c.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héros"} and state(c, "A/A - Ch. 0001.cbz") == "done"
        c.patch("/api/glossary?series=A", json={"terms": {"Hero": "Héroïne"}})

        del fake_server[:]
        for other in ({"host": "evil"}, {"port": 1}, {"user": "v"}):
            assert put({**pg, "password": None, **other}).status_code == 422
        assert not fake_server, "the saved password never goes to another server"
        assert put({**pg, "password": ""}).json()["copied"] is False and config.postgres(path)["password"] == "right", "empty keeps it"

        assert put(None).json()["database"].startswith("SQLite") and config.postgres(path) is None
        assert c.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héros"}, "nothing is copied back"
        assert put(pg).json()["copied"] is False, "what PostgreSQL has is kept"
        assert c.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héroïne"}
        path.write_text(path.read_text().replace('"pg"', '"elsewhere"'))
        assert c.get("/api/glossary?series=A").json()["terms"] == {"Hero": "Héroïne"}, "an edit by hand waits for a restart"


@pytest.mark.skipif(bool(SERVER), reason="starts on SQLite")
def test_password_from_the_environment_wins_and_locks_the_file(load, tmp_path, fake_server):
    path = tmp_path / "data/config.yaml"
    path.parent.mkdir()
    path.write_text("postgres:\n  host: pg\n  password: 0ldpass   # mine\n")
    web = load(SCANTRADARR_NO_LOGIN="1", SCANTRADARR_POSTGRES_PASSWORD="right")
    server = {"host": "pg2", "port": 5432, "database": "scantradarr", "user": "scantradarr"}
    with TestClient(web.app) as c:
        seen = c.get("/api/settings")
        assert seen.json()["password_from_environment"] and "right" not in seen.text and "0ldpass" not in seen.text
        refused = c.put("/api/database", json={"postgres": {**server, "password": "new"}})
        assert refused.status_code == 409 and "SCANTRADARR_POSTGRES_PASSWORD" in refused.json()["detail"]
        assert c.put("/api/database", json={"postgres": server}).status_code == 200
    text = path.read_text()
    assert 'host: "pg2"' in text and "password: 0ldpass   # mine" in text and "right" not in text, "only the password is left alone"


def test_database_stays_while_the_queue_works(client, tmp_path):
    cbz(tmp_path / "lib/A/slow.cbz")
    client.post("/api/queue", json={"paths": ["A/slow.cbz"]})
    assert client.put("/api/database", json={"postgres": None}).status_code == 409


def test_database_needs_a_session(sso):
    assert sso.put("/api/database", json={"postgres": None}).status_code in (401, 403)


def test_text_reader_takes_only_the_graphics_memory_it_needs(monkeypatch):
    import translate as T
    given = {}
    library = type(sys)("rapidocr")
    library.LangRec = library.ModelType = library.OCRVersion = type("Any", (), {"EN": 1, "MOBILE": 1, "PPOCRV5": 1})
    library.RapidOCR = lambda params: given.update(params)
    monkeypatch.setitem(sys.modules, "rapidocr", library)
    monkeypatch.setattr(T, "model_path", lambda name: name)
    monkeypatch.setattr(T, "has_cuda", lambda: True)
    T.rapid.cache_clear()
    try:
        T.rapid()
    finally:
        T.rapid.cache_clear()
    assert given["EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy"] == "kSameAsRequested"


class FakeNet:
    """A model that answers with zeros the size of its first input, or fails like a full graphics card."""
    def __init__(self, error=None):
        self.error, self.given = error, []

    def get_inputs(self):
        return [type("Input", (), {"name": n}) for n in ("image", "mask")]

    def run(self, outputs, feed):
        self.given.append(next(iter(feed.values())).shape)
        if self.error:
            raise Exception(self.error)
        return [np.zeros(next(iter(feed.values())).shape, np.float32)]


def test_reading_models_are_freed_before_lettering(monkeypatch):
    import functools
    import translate as T
    net = functools.cache(lambda name: object())
    detector = net("detector.onnx")
    T.rapid.cache_clear()
    monkeypatch.setattr(T, "model_path", lambda name: name)
    T.release(net)
    assert net("detector.onnx") is not detector and T.rapid.cache_info().currsize == 0


def test_models_are_freed_between_files(monkeypatch, tmp_path):
    import translate as T
    files = [tmp_path / f"A - Ch. 000{i}.cbz" for i in (1, 2)]
    for file in files:
        file.touch()
    done = []
    monkeypatch.setattr(T, "translate_chapter", lambda cbz, *_: done.append(cbz.name))
    monkeypatch.setattr(T, "release", lambda net: done.append("freed"))
    monkeypatch.setattr(sys, "argv", ["translate.py", *map(str, files)])
    T.main()
    assert done == ["A - Ch. 0001.cbz", "freed", "A - Ch. 0002.cbz", "freed"], "the next file reads with all the memory"


def test_lama_gets_a_large_window_shrunk(monkeypatch):
    import translate as T
    net = FakeNet()
    page = np.full((3000, 3000, 3), 200, np.uint8)
    mask = np.zeros((3000, 3000), np.uint8)
    mask[200:2600, 300:2800] = 255
    T.inpaint(lambda name: net, page, mask)
    _, _, h, w = net.given[0]
    assert h * w <= T.LAMA_PIXELS * 1.02, "about a million pixels, not the 6.6 million of the window"
    assert (page[200:2600, 300:2800] == 0).all() and (page[:100] == 200).all(), "the hole filled at full size, nothing else"
    page = np.full((600, 600, 3), 200, np.uint8)
    mask = np.zeros((600, 600), np.uint8)
    mask[200:300, 200:300] = 255
    T.inpaint(lambda name: net, page, mask)
    assert net.given[1] == (1, 3, 296, 296), "a usual window as it is, padded to a multiple of 8"


def test_full_graphics_memory_means_the_cpu(monkeypatch):
    import translate as T
    cpu = FakeNet()
    monkeypatch.setattr(T, "on_cpu", lambda name: cpu)
    full = FakeNet("Failed to allocate memory for requested buffer of size 1073741824")
    T.infer(lambda name: full, "lama.onnx", {"image": np.zeros((1, 3, 8, 8), np.float32)})
    assert full.given and cpu.given, "the page is done on the CPU instead"
    with pytest.raises(Exception, match="bad input"):
        T.infer(lambda name: FakeNet("bad input"), "lama.onnx", {"image": np.zeros((1, 3, 8, 8), np.float32)})


def test_a_model_without_room_on_the_graphics_card_loads_on_the_cpu(monkeypatch):
    import translate as T
    loaded = []
    def session(path, options, providers):
        loaded.append(providers)
        if len(providers) > 1:
            raise Exception("Exception during initialization: bfc_arena.cc:358 Failed to allocate memory for requested buffer")
        return type("Net", (), {"get_providers": lambda self: ["CPUExecutionProvider"]})()
    monkeypatch.setattr(T.ort, "InferenceSession", session)
    monkeypatch.setattr(T, "model_path", lambda name: name)
    monkeypatch.setattr(T, "has_cuda", lambda: True)
    T.session("textmask.onnx")
    assert loaded[-1] == ["CPUExecutionProvider"] and len(loaded) == 2



def web_release():
    return sys.modules["web"].RELEASE


def test_version_of_the_app(client):
    assert client.get("/api/me").json()["version"] == client.web.RELEASE
    assert re.fullmatch(r"\d+\.\d+\.\d+", client.web.RELEASE)


@pytest.mark.parametrize("reply, said", [
    ({"subtype": "success", "terminal_reason": "api_error", "api_error_status": 529, "result": ""},
     "Claude Code: terminal_reason api_error, api_error_status 529"),
    ({"subtype": "error_max_structured_output_retries", "errors": ["no valid\noutput"]},
     "Claude Code: subtype error_max_structured_output_retries, errors ['no valid\\noutput']"),
    ({}, "Claude Code: exit code 1"),
    ({"result": "Invalid API key", "terminal_reason": "api_error"}, "Claude Code: Invalid API key"),
])
def test_a_claude_failure_without_a_message_still_says_why(monkeypatch, reply, said):
    import translate as T
    answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, **reply}), "")
    monkeypatch.setattr(T.subprocess, "run", lambda *_, **__: answer)
    with pytest.raises(T.Stop) as problem:
        T.ask_claude("system", "prompt", {}, "sonnet", ".")
    assert str(problem.value) == said

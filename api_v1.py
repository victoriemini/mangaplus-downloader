"""Private API for the existing downloader. One process per persistent jobs volume."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unicodedata
from urllib.parse import urlsplit

from flask import Blueprint, Response, jsonify, request

api = Blueprint("v1", __name__, url_prefix="/v1")
jobs = Path("/state/jobs.sqlite")
token_file = Path("/run/secrets/downloader")
metadata_lock = threading.Lock()


@api.before_request
def authenticate():
    try:
        token = token_file.read_bytes().strip()
    except OSError:
        return jsonify(error="disabled"), 503
    if len(token) < 32:
        return jsonify(error="disabled"), 503
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), b"Bearer " + token):
        return jsonify(error="unauthorized"), 401


def metadata(fetch):
    if not metadata_lock.acquire(blocking=False):
        return jsonify(error="busy"), 429
    try:
        return fetch()
    except Exception as exc:
        api_error = type(exc).__name__
        print("Metadata failed:", api_error, flush=True)
        return jsonify(error="metadata_unavailable"), 502
    finally:
        metadata_lock.release()


@api.get("/catalog")
def catalog():
    language = request.args.get("language", "pt-BR")
    if language not in ("pt-BR", "en"):
        return jsonify(error="language"), 400

    def fetch():
        lang = {"pt-BR": "portuguese", "en": "english"}[language]
        output = subprocess.check_output(["mloader", "--all", "--language", lang, "--list-only"],
                                         timeout=150, text=True, stderr=subprocess.STDOUT)
        lines = [s.split() for s in output.splitlines()
                 if re.fullmatch(r"[0-9]{1,12}(?:\s+[0-9]{1,12})*", s.strip())]
        if len(lines) != 1 or not 1 <= len(lines[0]) <= 2000:
            raise ValueError()
        return jsonify(language=language, ids=sorted(set(lines[0])))
    return metadata(fetch)


def details(tid):
    from mloader.infrastructure.mangaplus.gateway import MangaPlusGateway
    gateway = MangaPlusGateway(quality="high", split=False)
    data = gateway.get_title_details(int(tid))
    if str(data.title.title_id) != tid:
        raise ValueError()
    return gateway, data


def cover(gateway, data):
    from mloader.manga_loader.title_assets import CoverExporter

    def download(url):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "jumpg-assets.tokyo-cdn.com":
            raise ValueError()
        with gateway.session.get(url, timeout=15, allow_redirects=False, stream=True) as response:
            if response.status_code != 200 or not response.headers["Content-Type"].startswith("image/"):
                raise ValueError()
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > 8388608:
                    raise ValueError()
            return bytes(content)

    with tempfile.TemporaryDirectory() as directory:
        CoverExporter.dump_title_cover(data, directory, cover_format="jpg", download_image=download)
        return Response(Path(directory, "cover.jpg").read_bytes(), mimetype="image/jpeg")


@api.get("/title/<tid>")
@api.get("/title/<tid>/<part>")
def title(tid, part=None):
    if not re.fullmatch("[1-9][0-9]{0,11}", tid) or part not in (None, "cover", "chapters"):
        return jsonify(error="invalid_title_request"), 400

    def fetch():
        gateway, data = details(tid)
        if part == "cover":
            return cover(gateway, data)
        if part == "chapters":
            return jsonify(id=tid, chapters=[dict(id=str(c.chapter_id), name=c.name,
                                                  subtitle=c.sub_title) for c in data.chapters])
        t = data.title
        return jsonify(id=tid, name=t.name, author=t.author,
                       language={4: "pt-BR", 0: "en"}.get(t.language))
    return metadata(fetch)


def valid(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 500:
        return False
    names, ids = set(), set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "name"}:
            return False
        name, tid = item["name"], item["id"]
        if not isinstance(tid, str) or not re.fullmatch("[1-9][0-9]{0,11}", tid):
            return False
        if (not isinstance(name, str) or not name.strip() or len(name.encode()) > 255
                or name.endswith((".", " ")) or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)):
            return False
        names.add(unicodedata.normalize("NFC", name).casefold())
        ids.add(tid)
    return len(names) == len(ids) == len(items)


def database():
    db = sqlite3.connect(jobs)
    db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, digest TEXT, state TEXT, result TEXT)")
    return db


def execute(job, items):
    state, result = "uncertain", None
    try:
        with tempfile.TemporaryDirectory() as directory:
            batch = Path(directory, "batch.json")
            batch.write_text(json.dumps(items))
            process = subprocess.run([sys.executable, "/app/main.py", "--manga-list", str(batch)],
                                     capture_output=True, text=True)
        line = process.stdout.splitlines()[-1]
        if not line.startswith("MANGAPLUS_RESULT="):
            raise ValueError()
        info = json.loads(line.split("=", 1)[1])
        if len(info["results"]) != len(items):
            raise ValueError()
        failed = process.returncode or any(info[k] for k in ("failed","partial","failed_chapters","no_file"))
        result = json.dumps(info)
        state = "failed" if failed else "done"
    except Exception as exc:
        print("Download needs review:", type(exc).__name__, flush=True)
    with database() as db:
        db.execute("UPDATE runs SET state=?, result=? WHERE id=?", (state, result, job))


@api.post("/run")
def start():
    if os.getenv("ENABLE_JOBS") != "1":
        return jsonify(error="read_only"), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"job", "items"}:
        return jsonify(error="invalid_body"), 400
    job, items = payload["job"], payload["items"]
    if not isinstance(job, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,80}", job) or not valid(items):
        return jsonify(error="invalid_job"), 400
    digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT digest,state FROM runs WHERE id=?", (job,)).fetchone()
        if row:
            if row[0] != digest:
                return jsonify(error="conflict"), 409
            return jsonify(job=job, state=row[1]), 200
        if db.execute("SELECT 1 FROM runs WHERE state IN ('running','uncertain')").fetchone():
            return jsonify(error="busy_or_uncertain"), 409
        db.execute("INSERT INTO runs VALUES(?,?,'running',NULL)", (job, digest))
    threading.Thread(target=execute, args=(job, items), daemon=True).start()
    return jsonify(job=job, state="running"), 202


@api.get("/status/<job>")
def status(job):
    with database() as db:
        row = db.execute("SELECT state,result FROM runs WHERE id=?", (job,)).fetchone()
    if not row:
        return jsonify(error="not_found"), 404
    return jsonify(job=job, state=row[0], result=json.loads(row[1]) if row[1] else None)

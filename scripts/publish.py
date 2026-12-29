#!/usr/bin/env python3
"""Publish a folder or a single file to beacon.host. Python 3.8+, standard library only.

    curl -fsSLO https://beacon.host/publish.py   # download once
    python3 publish.py ./dist                    # a folder
    python3 publish.py report.html               # one file (an .html file is served as index.html)
    python3 publish.py ./dist my-site            # pick the subdomain: my-site.beacon.host
    python3 publish.py ./dist --expires 2h       # delete the site 2 hours from now
    python3 publish.py ./dist --password secret  # ask visitors for a password

Without an API key the site is anonymous: it lasts 24 hours and the output
includes a claim URL the user can open to keep it. With an API key the site is
permanent. The key is read from BEACON_API_KEY, else from
~/.config/beacon/config.json ({"apiKey": "chk_..."}, the file `beacon login`
writes).

Left out of a folder: links, names starting with a dot (.git, .env, .aws,
.beacon, except .well-known), node_modules, virtualenvs, files that usually
hold secrets (.npmrc, SSH and other private keys, *.pem) and what the
.gitignore and .beaconignore at its top name. Patterns: * ? [..] **/ ! and a
last /. Each skipped path is listed on stderr and in the "skipped" output field.

Publishing the same path again from the same directory updates the same site.
The slug and claim token are kept per published path in ./.beacon/publish.json
(git-ignored through ./.beacon/.gitignore), so two different files published
from one folder get two different sites. --new publishes a new site instead,
and --no-save neither reads nor writes that file. An update that fails stops:
only a site that is really gone is published again as a new one, and one that
had a password never is.

The files go straight to Beacon's storage host. Where a network doesn't reach
it, they go to beacon.host instead.

--expires DURATION|RFC3339 (90m, 2h, 7d, 2026-10-08T00:00:00Z) sets when the
site is deleted. Without an API key it can only be sooner than 24 hours; with
one, any future time.

Set BEACON_CLIENT=<harness>/<version> (e.g. claude-code/2.0) to identify your
agent; it is sent as the X-Beacon-Client header.

Prints one JSON object on stdout (url, slug, claimUrl, ...) and a short
summary on stderr.
"""

import argparse
import hashlib
import http.client
import io
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "2.1.1"
PROGRAM = "publish.py"  # the PyPI package sets its own name and version
CLIENT = "publish.py/" + VERSION
DEFAULT_API_URL = "https://beacon.host"
DOCS_URL = "https://beacon.host/skill.md"
STATE_FILE = os.path.join(".beacon", "publish.json")
PART_SIZE = 8 * 1024 * 1024  # the server presigns multipart uploads in 8 MiB parts
HASH_CHUNK = 1024 * 1024
PATIENCE = 45  # seconds without progress before an upload counts as broken
RELAY_FILES = 1000  # what POST /v1/publish takes in one request
RELAY_BYTES = 20 * 1024 * 1024
RELAY_BYTES_WITH_KEY = 50 * 1024 * 1024

# Never published from a folder: version control, dependencies, local state, and
# files that usually hold secrets. The server refuses the secret names too.
# Names starting with a dot are skipped too, except .well-known.
SKIP_DIRS = {"node_modules", "__pycache__", "venv"}
SKIP_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
SECRET_FILES = {".env", ".npmrc", ".pypirc", ".netrc", ".pgpass", ".git-credentials",
                "credentials.json"}
SECRET_NAMES = re.compile(r"(id_[a-z0-9_-]+|service[-_]?account.*\.json)\Z")  # SSH keys, Google service accounts
SECRET_SUFFIXES = (".pem", ".p12", ".pfx")
IGNORE_FILES = (".gitignore", ".beaconignore")

# Deterministic types for common web files (mimetypes differs across systems).
# Text types carry a charset, matching what the beacon CLI sends.
WEB_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".webmanifest": "application/manifest+json",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".xml": "text/xml; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
}


class PublishError(Exception):
    pass


class BrokeOff(PublishError):
    """An upload the storage host didn't take, and not because of the file: no answer, or a busy one."""


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def content_type(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in WEB_TYPES:
        return WEB_TYPES[ext]
    guessed = mimetypes.guess_type(name)[0]
    if not guessed:
        return "application/octet-stream"
    if guessed.startswith("text/"):
        return guessed + "; charset=utf-8"
    return guessed


def is_secret(path):
    lower = os.path.basename(path).lower()
    if lower in SECRET_FILES or SECRET_NAMES.match(lower) or lower.startswith(".env.") or lower.endswith(SECRET_SUFFIXES):
        return True
    if not lower.endswith(".key"):
        return False
    with open(path, "rb") as f:  # Keynote presentations end in .key too
        return b"PRIVATE KEY" in f.read(HASH_CHUNK)


# ── .gitignore / .beaconignore (the common subset of the syntax) ──
# Supported: comments, "!" negation, trailing "/" (directories only), patterns
# with a "/" (anchored at the folder root) and without one (matched against the
# name at any depth), and * ? [] ** wildcards. Only the ignore files at the root
# of the published folder are read, as with the beacon CLI.

def glob_regex(glob):
    """* and ? stop at a slash, ** doesn't, and a/**/b also matches a/b."""
    out, i = "", 0
    while i < len(glob):
        c = glob[i]
        end = glob.find("]", i + 2) if c == "[" else -1
        if glob.startswith("**/", i) and (i == 0 or glob[i - 1] == "/"):
            out += "(?:.*/)?"
            i += 2
        elif glob.startswith("**", i):
            out += ".*"
            i += 1
        elif c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif end > 0:
            chars = glob[i + 1:end].replace("\\", "\\\\").replace("[", "\\[")
            out += "[" + ("^" + chars[1:] if chars.startswith("!") else chars) + "]"
            i = end
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out + r"\Z", re.S)


def load_ignore_rules(root):
    rules = []
    for name in IGNORE_FILES:
        try:
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.rstrip()
            if not line or line.startswith("#"):
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:]
            if line.startswith("\\"):
                line = line[1:]
            dir_only = line.endswith("/")
            line = line.rstrip("/")
            anchored = "/" in line
            line = line.lstrip("/")
            if line:
                rules.append((negate, dir_only, anchored, glob_regex(line)))
    return rules


def is_ignored(rules, rel, is_dir):
    base = rel.rsplit("/", 1)[-1]
    ignored = False
    for negate, dir_only, anchored, pattern in rules:
        if dir_only and not is_dir:
            continue
        hit = pattern.match(rel if anchored else base)
        if hit:
            ignored = not negate
    return ignored


def collect(source):
    """Return (entries, skipped). Each entry is (local_path, remote_path)."""
    source = os.path.abspath(source)
    if os.path.islink(source):
        raise PublishError("%s is a link, and links are not published. Name what it points to" % source)
    if os.path.isfile(source):
        name = os.path.basename(source)
        if is_secret(source):
            raise PublishError("refusing to publish %s: it looks like a secrets file" % source)
        remote = "index.html" if name.lower().endswith((".html", ".htm")) else name
        return [(source, remote)], []
    if not os.path.isdir(source):
        raise PublishError("no such file or directory: %s" % source)
    rules = load_ignore_rules(source)
    entries, skipped = [], []
    for current, dirs, names in os.walk(source):
        kept = []
        for name in sorted(dirs + names):
            full = os.path.join(current, name)
            rel = os.path.relpath(full, source).replace(os.sep, "/")
            is_dir = name in dirs
            if name in SKIP_FILES or name in IGNORE_FILES:
                continue
            if os.path.islink(full):
                skipped.append(rel + " (a link)")
            elif name.startswith(".") and name != ".well-known":
                skipped.append(rel + ("/" if is_dir else "") + " (hidden)")
            elif is_dir and (name in SKIP_DIRS or is_ignored(rules, rel, True)):
                skipped.append(rel + "/")
            elif is_dir:
                kept.append(name)
            elif not os.path.isfile(full):
                skipped.append(rel)
            elif is_secret(full):
                skipped.append(rel + " (looks like a secret)")
            elif is_ignored(rules, rel, False):
                skipped.append(rel)
            else:
                entries.append((full, rel))
        dirs[:] = kept
    return entries, skipped


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(entries):
    files, local = [], {}
    for path, remote in entries:
        ctype = content_type(remote)
        files.append({
            # The server percent-decodes manifest paths, so a literal "%" is sent as %25.
            # uploads.pending comes back decoded, i.e. equal to remote.
            "path": remote.replace("%", "%25"),
            "size": os.path.getsize(path),
            "contentType": ctype,
            "hash": "sha256:" + sha256_file(path),
        })
        local[remote] = (path, ctype, files[-1]["size"])
    return files, local


def config_api_key():
    cfg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "beacon", "config.json")
    try:
        with open(cfg) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    key = data.get("apiKey", "") if isinstance(data, dict) else ""
    return key if isinstance(key, str) else ""


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key or token somewhere else."""

    def redirect_request(self, *args):
        return None


class Connection(http.client.HTTPSConnection):
    def connect(self):
        """Give up on a silent host in PATIENCE: on its own, Python waits that long for each of its addresses."""
        timeout = self.timeout
        self.timeout = min(timeout, PATIENCE) / len(socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM))
        super().connect()
        self.sock.settimeout(timeout)


class Connections(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(Connection, req, context=self._context)


opener = urllib.request.build_opener(RefuseRedirects, Connections)


def timeout_for(length, seconds=PATIENCE):
    """How long an upload may stand still. The system takes up to 4 MB before they have left, so those get time too: 64 KB a second."""
    return seconds + min(length, 4 * 1024 * 1024) / 65536


class Form:
    """Files, (path, size) each, as a multipart body that is read from disk as it is sent. They go under numbers: the server
    knows them by their hashes."""

    def __init__(self, files):
        self.files = files
        self.boundary = secrets.token_hex(16)
        self.end = ("\r\n--%s--\r\n" % self.boundary).encode()
        self.size = sum(len(self.head(0)) + size for _, size in files) + len(self.end)

    def head(self, number):
        return ('\r\n--%s\r\nContent-Disposition: form-data; name="file"; filename="%04d"\r\n\r\n' % (self.boundary, number)).encode()

    def __iter__(self):
        for number, (path, _) in enumerate(self.files):
            with open(path, "rb") as f:
                yield self.head(number) + f.read(65536)
                yield from iter(lambda: f.read(65536), b"")
        yield self.end


class Client:
    def __init__(self, base, api_key):
        self.base = base.rstrip("/")
        self.api_key = api_key

    def headers(self, claim_token="", extra=None):
        h = {
            "Accept": "application/json",
            "User-Agent": "beacon-%s (Python %d.%d)" % (CLIENT, sys.version_info[0], sys.version_info[1]),
            "X-Beacon-Client": os.environ.get("BEACON_CLIENT") or os.environ.get("CHORUS_CLIENT") or CLIENT,
        }
        if self.api_key:
            h["Authorization"] = "Bearer " + self.api_key
        if claim_token:
            h["X-Claim-Token"] = claim_token
        h.update(extra or {})
        return h

    def call(self, method, path, body=None, claim_token="", extra=None, retries=0):
        url = path if path.startswith("http") else self.base + path
        headers, timeout, busy = self.headers(claim_token, extra), 60, (502, 503, 504)
        if isinstance(body, Form):
            headers["Content-Type"] = "multipart/form-data; boundary=" + body.boundary
            headers["Content-Length"] = str(body.size)
            timeout, busy = timeout_for(body.size, 180), busy + (429,)  # too many big uploads at once from this address
        elif body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=body, method=method, headers=headers)
            try:
                with opener.open(req, timeout=timeout) as res:
                    raw = res.read()
                    return res.status, parse_json(raw)
            except urllib.error.HTTPError as e:
                if e.code in busy and attempt < retries:
                    time.sleep(1 + attempt)
                    continue
                return e.code, parse_json(refusal(e))
            except (OSError, http.client.HTTPException) as e:  # URLError, a timeout, a dropped connection
                if attempt < retries:
                    time.sleep(1 + attempt)
                    continue
                raise PublishError("cannot reach %s: %s" % (self.base, getattr(e, "reason", e))) from None
        raise PublishError("unreachable")


def parse_json(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {"error": raw.decode("utf-8", "replace")[:500]}


def refusal(e):
    """The body of an HTTP error, or as much of it as came: a cut-off answer must not end the script before it has cleaned up."""
    try:
        return e.read()
    except (OSError, http.client.HTTPException) as cut:
        return getattr(cut, "partial", b"")


def error_text(status, res):
    msg = res.get("error", res) if isinstance(res, dict) else res
    text = "%s (HTTP %s)" % (msg, status)
    if status == 429:
        text += ". Anonymous publishing is rate limited per IP; set BEACON_API_KEY for a higher limit"
    if "claimUrl" in res:  # the site is offline, and the hint says how it comes back
        text += "\n" + res["hint"]
    return text


def put_bytes(url, body, ctype, length, tries=3):
    """PUT to a presigned URL. Returns the response ETag. A connection that breaks gets this many tries."""
    for attempt in range(3):
        body.seek(0)
        req = urllib.request.Request(url, data=body, method="PUT", headers={
            "Content-Type": ctype,
            "Content-Length": str(length),
        })
        try:
            with opener.open(req, timeout=timeout_for(length)) as res:
                res.read()
                return res.headers.get("ETag", "")
        except urllib.error.HTTPError as e:
            detail = refusal(e).decode("utf-8", "replace")[:300]
            busy = e.code >= 500 or e.code in (408, 429)
            if busy and attempt < 2:
                time.sleep(1 + attempt)
                continue
            raise (BrokeOff if busy else PublishError)("upload rejected (HTTP %s): %s" % (e.code, detail)) from None
        except (OSError, http.client.HTTPException) as e:
            if attempt < tries - 1:
                time.sleep(1 + attempt)
                continue
            raise BrokeOff("upload failed: %s" % getattr(e, "reason", e)) from None
    raise PublishError("upload failed")


def in_batches(files, most):
    """Split files into requests of most bytes, or return None if one of them is bigger."""
    batches, room = [], 0
    for path, _, size in files:
        if size > most:
            return None
        if not batches or size > room or len(batches[-1]) == RELAY_FILES:
            batches.append([])
            room = most
        batches[-1].append((path, size))
        room -= size
    return batches


def relay(client, slug, version_id, batches, claim_token):
    """Send files of a version to the API, which stores them."""
    log("the storage host can't be reached from here; sending the files to %s instead" % client.base)
    for number, batch in enumerate(batches, start=1):
        status, res = client.call("POST", "/v1/publish?slug=%s&version=%s&more=1" % (slug, version_id), Form(batch), claim_token,
                                  {"X-Beacon-Client": CLIENT.replace("/", "-relay/")}, retries=3)
        if status != 200:
            raise PublishError("upload failed: %s" % error_text(status, res))
        log("  sent %d/%d" % (number, len(batches)))


def upload(client, slug, version_id, pending, local, claim_token):
    """Upload pending files. Returns the paths the server gave no URL for."""
    paths = [up.get("path", "") for up in pending]
    for path in paths:
        if path not in local:
            raise PublishError("server asked for an unknown file: %r" % path)
    most = RELAY_BYTES_WITH_KEY if client.api_key else RELAY_BYTES
    # Before anything has landed, the first upload that breaks is enough to go around the storage host.
    missing_url, around = [], in_batches([local[path] for path in paths], most)
    for i, up in enumerate(pending):
        path = paths[i]
        local_path, ctype, size = local[path]
        if up.get("uploadMethod") == "multipart":
            part_urls = up.get("partUrls") or []
            if not part_urls:
                missing_url.append(path)
                continue
            part_size = PART_SIZE if math.ceil(size / PART_SIZE) == len(part_urls) else -(-size // len(part_urls))
            parts = []
            with open(local_path, "rb") as f:
                for number, part_url in enumerate(part_urls, start=1):
                    chunk = f.read(part_size)
                    etag = put_bytes(part_url, io.BytesIO(chunk), ctype, len(chunk))
                    parts.append({"partNumber": number, "etag": etag})
                    log("  %s: part %d/%d" % (path, number, len(part_urls)))
            status, res = client.call(
                "POST", "/v1/sites/%s/versions/%s/uploads/complete" % (slug, version_id),
                {"path": path, "uploadId": up.get("uploadId", ""), "parts": parts}, claim_token)
            if status != 200:
                raise PublishError("completing upload of %s failed: %s" % (path, error_text(status, res)))
            continue
        url = up.get("uploadUrl") or ""
        if not url:
            missing_url.append(path)
            continue
        try:
            with open(local_path, "rb") as f:
                put_bytes(url, f, ctype, size, tries=1 if around else 3)
            around = None
        except BrokeOff:
            around = in_batches([local[path] for path in paths[i:]], most)
            if not around:
                raise
            relay(client, slug, version_id, around, claim_token)
            break
    return missing_url


def state_key(source):
    """Key for the saved site: the published path, relative to the current folder when inside it."""
    absolute = os.path.abspath(source)
    try:
        rel = os.path.relpath(absolute, os.getcwd()).replace(os.sep, "/")
    except ValueError:  # different drive on Windows
        return absolute
    return absolute if rel == ".." or rel.startswith("../") else rel


def refuse_linked_state():
    """A link here could send the claim token, or what we write, somewhere else."""
    for name in (".beacon", STATE_FILE, os.path.join(".beacon", ".gitignore")):
        if os.path.islink(name):
            raise PublishError("%s is a link. Remove it first: %s keeps the site's private token there" % (name, PROGRAM))


def write_privately(path, text):
    tmp = "%s.%s" % (path, secrets.token_hex(8))
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def load_state():
    why = "it is not in the format this script writes"
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        sites = data.get("sites", {}) if isinstance(data, dict) else None
        if isinstance(sites, dict) and all(isinstance(site, dict) for site in sites.values()):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        why = e
    raise PublishError("can't read %s (%s), so nothing was published. It says which sites are yours: repair it, "
                       "or delete it to start over" % (os.path.abspath(STATE_FILE), why))


def save_state(state):
    try:
        os.makedirs(".beacon", exist_ok=True)
        refuse_linked_state()
        ignore = os.path.join(".beacon", ".gitignore")
        existing = ""
        if os.path.exists(ignore):
            with open(ignore) as f:
                existing = f.read()
        if "publish.json" not in existing.split():
            write_privately(ignore, existing + ("" if existing.endswith("\n") or not existing else "\n") + "publish.json\n")
        write_privately(STATE_FILE, json.dumps(state, indent=2) + "\n")
        return True
    except OSError as e:
        log("warning: could not save %s (%s); the next run will create a new site" % (STATE_FILE, e))
        return False


def parse_expires(raw):
    """Turn 90m / 2h / 7d / an RFC 3339 time into an RFC 3339 UTC string."""
    raw = raw.strip()
    units = {"m": 60, "h": 3600, "d": 86400}
    if raw[:-1].isdigit() and raw[-1:] in units:
        seconds = int(raw[:-1]) * units[raw[-1]]
        if seconds < 60:
            raise PublishError("--expires must be at least a minute away")
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds)), seconds
    if "T" in raw and (raw.endswith("Z") or "+" in raw[10:] or "-" in raw[10:]):
        return raw, None
    raise PublishError("--expires takes a duration (90m, 2h, 7d) or an RFC 3339 time, not %r" % raw)


def page_status(client, slug):
    """What a visitor without a password gets, or None if nothing answers."""
    scheme, host = client.base.split("://", 1)
    try:
        req = urllib.request.Request("%s://%s.%s/" % (scheme, slug, host), method="HEAD")
        with opener.open(req, timeout=30) as res:
            return res.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, http.client.HTTPException):
        return None


def is_locked(client, slug):
    return {200: False, 404: False, 401: True}.get(page_status(client, slug))


def saved_site_is_gone(client, slug, claim_token, again):
    """Whether the site saved for this path can't be updated because it's gone.

    Only then may it be published again as a new one. Anything else (offline
    but not gone, access ended, taken down, a server error) stops, so an
    update never becomes a second public site.
    """
    status, res = client.call("GET", "/v1/sites/%s" % slug, claim_token=claim_token, retries=2)
    if status == 200:
        return False
    if status == 404 and page_status(client, slug) == 404:
        return True
    raise PublishError("could not update %s: %s\nNothing was published. To publish a new site on purpose: %s"
                       % (slug, error_text(status, res), again))


def create_site(client, files, slug):
    body = {"files": files}
    if slug:
        body["slug"] = slug
    key = {"Idempotency-Key": str(uuid.uuid4()), "X-Idempotency-Secret": secrets.token_urlsafe(32)}
    return client.call("POST", "/v1/sites", body, extra=key, retries=2)


def publish(args):
    base = (args.api_url or os.environ.get("BEACON_API_URL") or os.environ.get("CHORUS_API_URL") or DEFAULT_API_URL).rstrip("/")
    api_key = ""
    if not args.anonymous:
        api_key = os.environ.get("BEACON_API_KEY") or os.environ.get("CHORUS_API_KEY") or config_api_key()
    wanted_slug = (args.slug_flag or args.slug or "").strip().lower()

    expires_at = None
    if args.expires:
        expires_at, seconds = parse_expires(args.expires)
        if not api_key and seconds is not None and seconds > 86400:
            raise PublishError("--expires %s is more than 24 hours: without an API key a site can only expire "
                               "sooner. Sign in (or set BEACON_API_KEY) to keep a site longer" % args.expires)

    entries, skipped = collect(args.path)
    if not entries:
        raise PublishError("nothing to publish in %s" % args.path)
    files, local = build_manifest(entries)
    total = sum(f["size"] for f in files)
    for path in skipped:
        log("skipped %s" % path)

    if args.dry_run:
        return {"dryRun": True, "apiUrl": base, "authenticated": bool(api_key), "slug": wanted_slug or None,
                "files": files, "skipped": skipped, "totalBytes": total}

    client = Client(base, api_key)
    key = state_key(args.path)
    if not args.no_save:
        refuse_linked_state()
    state = load_state() if not args.no_save else {}
    sites = state.get("sites") or {}
    saved = {} if args.new else sites.get(key) or {}
    slug = wanted_slug or saved.get("slug", "")
    updating = bool(slug) and saved.get("slug") == slug
    claim_token = saved.get("claimToken", "") if updating else ""
    notes = []
    again = "%s %s --new" % (PROGRAM if PROGRAM != "publish.py" else "python3 publish.py", shlex.quote(args.path))

    # A saved anonymous site plus an API key: claim it first so it stops expiring.
    if slug and api_key and claim_token:
        status, res = client.call("POST", "/v1/sites/%s/claim" % slug, {"claimToken": claim_token})
        if status == 200:
            notes.append("claimed %s with your API key; it no longer expires" % slug)

    if updating and saved_site_is_gone(client, slug, claim_token, again):
        if saved.get("passwordProtected") is not False and not args.password:
            if saved.get("passwordProtected"):
                raise PublishError("%s is gone, and it had a password. Nothing was published. To publish a new site with one: "
                                   "%s --password ..." % (slug, again))
            raise PublishError("%s is gone, and it may have had a password. Nothing was published. To publish a new site: "
                               "%s (add --password ... to lock it)" % (slug, again))
        notes.append("%s is gone (expired or deleted); publishing a new site" % slug)
        slug, claim_token, updating = wanted_slug, "", False

    res, status, created = None, 0, False
    if slug and (api_key or claim_token):
        status, res = client.call("POST", "/v1/sites/%s/versions" % slug, {"files": files}, claim_token, retries=1)
        if status != 200 and updating:
            raise PublishError("could not update %s: %s\nNothing was published. To publish a new site on purpose: %s"
                               % (slug, error_text(status, res), again))
        if status == 404:  # with a key and no saved site, a slug nobody has yet is a new site
            res = None
    if res is None:
        claim_token = ""  # a new site gets its own token
        status, res = create_site(client, files, slug)
        created = True
    if status != 200:
        raise PublishError("publish failed: %s\nDocs: %s" % (error_text(status, res), DOCS_URL))

    site, version = res.get("site") or {}, res.get("version") or {}
    slug = site.get("slug", slug)
    if res.get("claimToken"):
        claim_token = res["claimToken"]
    uploads = res.get("uploads") or {}
    pending = uploads.get("pending") or []
    already = uploads.get("skipped") or []

    try:
        missing_url = upload(client, slug, version.get("id", ""), pending, local, claim_token)
        if args.password:
            # Before the version goes live, so the site is never open.
            status, locked = client.call("PUT", "/v1/sites/%s/password" % slug,
                                         {"username": args.username, "password": args.password}, claim_token, retries=1)
            if status != 200:
                raise PublishError("setting the password failed: %s%s" % (
                    error_text(status, locked), "" if created else ". If it has not changed, leave out --password: it stays on"))
    except PublishError:
        if created:
            # Don't leave a site that never went live holding its slug.
            client.call("DELETE", "/v1/sites/%s" % slug, claim_token=claim_token)
        raise
    if missing_url:
        notes.append(
            "the server returned no upload URL for %d file(s), so their bytes were not sent. "
            "This is expected from a beacon server in --dev-mode (no object storage); "
            "beacon.host always returns URLs." % len(missing_url))

    finalize_url = version["finalizeExpiryUrl" if expires_at else "finalizeUrl"]
    unsure = "\nThe site may be live anyway: %s. Look before you publish again" % site.get("url", slug)
    try:
        status, fin = client.call("POST", finalize_url, {"expiresAt": expires_at} if expires_at else None, claim_token, retries=1)
        if status == 409:
            # "not pending" is what a retry hears after its first try went through.
            seen, now = client.call("GET", "/v1/sites/%s" % slug, claim_token=claim_token, retries=2)
            if seen == 200 and (now.get("site") or {}).get("currentVersionId") == version.get("id"):
                status, fin = 200, {"site": now["site"]}
    except PublishError as e:
        raise PublishError(str(e) + unsure) from None
    if status != 200:
        if created and status < 500 and status != 409:  # refused for good, so it never went live
            client.call("DELETE", "/v1/sites/%s" % slug, claim_token=claim_token)
        raise PublishError("finalize failed: %s%s\nDocs: %s" % (error_text(status, fin), unsure if status >= 500 or status == 409 else "", DOCS_URL))
    site = fin.get("site") or site
    live = fin.get("version") or {}
    kept_token = claim_token
    if site.get("ownerId"):
        claim_token = ""  # nothing left to claim

    anonymous = bool(site.get("expiresAt")) and not site.get("ownerId")
    out = {
        "url": site.get("url"),
        "slug": slug,
        "anonymous": anonymous,
        "expiresAt": site.get("expiresAt"),
        "versionId": live.get("id") or version.get("id"),
        "status": live.get("status"),
        "created": created,
        "files": len(files),
        "uploaded": len(pending) - len(missing_url),
        "alreadyStored": len(already),
        "totalBytes": total,
    }
    locked = True if args.password else False if created else is_locked(client, slug)
    if locked is None:
        locked = saved.get("passwordProtected")
    if locked is not None:
        out["passwordProtected"] = locked
    if args.password:
        out["username"] = args.username
    if len(entries) == 1 and site.get("url"):
        remote = entries[0][1]
        out["fileUrl"] = site["url"] + "/" + ("" if remote == "index.html" else urllib.parse.quote(remote))
    if claim_token:
        out["claimUrl"] = res.get("claimUrl") or "%s/claim/%s#%s" % (base, slug, claim_token)
        out["claimToken"] = claim_token
        tell = fin.get("tellTheUser")
        if tell:
            out["tellTheUser"] = tell
    if missing_url:
        out["notUploaded"] = missing_url
    if skipped:
        out["skipped"] = skipped
    if notes:
        out["notes"] = notes

    if not args.no_save:
        entry = {"slug": slug}
        if claim_token or (kept_token and site.get("agentAccessUntil")):
            entry["claimToken"] = claim_token or kept_token  # still updates the page after its owner kept it
        if locked is not None:
            entry["passwordProtected"] = locked
        sites[key] = entry
        state["sites"] = sites
        if save_state(state):
            out["stateFile"] = STATE_FILE.replace(os.sep, "/")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Publish a folder or file to beacon.host and print its URL. "
                    "Standard library only; no install needed.",
        epilog="Environment: BEACON_API_KEY (optional, makes sites permanent; "
               "falls back to ~/.config/beacon/config.json), BEACON_API_URL (default %s), "
               "BEACON_CLIENT (your agent, e.g. claude-code/2.0). Docs: %s" % (DEFAULT_API_URL, DOCS_URL),
    )
    parser.add_argument("path", help="folder or file to publish (use . for the current folder)")
    parser.add_argument("slug", nargs="?", default="", help="subdomain to use, e.g. my-site for my-site.beacon.host")
    parser.add_argument("--slug", dest="slug_flag", metavar="SLUG", default=None, help="same as the positional slug")
    parser.add_argument("--api-url", default="", help="API base URL (default: $BEACON_API_URL or %s)" % DEFAULT_API_URL)
    parser.add_argument("--expires", default=None, metavar="WHEN",
                        help="delete the site at this time: 90m, 2h, 7d or RFC 3339 (max 24h without an API key)")
    parser.add_argument("--password", default=None, help="ask visitors for this password")
    parser.add_argument("--username", default="guest", help="only for programs that open the page (default: guest)")
    parser.add_argument("--anonymous", action="store_true", help="ignore any API key and publish a 24-hour anonymous site")
    parser.add_argument("--new", action="store_true", help="publish a new site instead of updating the saved one")
    parser.add_argument("--no-save", action="store_true", help="don't read or write ./.beacon/publish.json")
    parser.add_argument("--dry-run", action="store_true", help="print the manifest that would be sent, without any network calls")
    parser.add_argument("--version", action="version", version=CLIENT.replace("/", " "))
    args = parser.parse_args(argv)

    if not args.path.strip():
        log("error: the file or folder to publish is empty, so nothing was published")
        return 1
    if args.new and (args.slug or args.slug_flag):
        log("error: --new publishes at a new address: leave out the slug")
        return 1
    for name in ("password", "username", "expires", "slug_flag"):
        value = getattr(args, name)
        if value is not None and not value.strip():
            log("error: --%s is empty, so nothing was published" % name.split("_")[0])
            return 1
    try:
        out = publish(args)
    except PublishError as e:
        log("error: %s" % e)
        return 1
    except KeyboardInterrupt:
        return 130

    print(json.dumps(out, indent=2), flush=True)
    if out.get("dryRun"):
        log("dry run: %d file(s), %d bytes, nothing sent" % (len(out["files"]), out["totalBytes"]))
        return 0
    for note in out.get("notes", []):
        log("note: " + note)
    log("Published %d file(s) to %s" % (out["files"], out["url"]))
    if out.get("username"):
        log("Visitors type the password you chose. Send it separately from the link.")
    if out.get("anonymous"):
        log("Anonymous site: it expires %s. To keep it, open the claimUrl and sign in." % out.get("expiresAt"))
    elif out.get("expiresAt"):
        log("expires %s" % out.get("expiresAt"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

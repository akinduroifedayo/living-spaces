"""On-demand runtime inspection of one saved Space revision (the spaces_inspect tool).

The Space runs once, in a throwaway headless Chromium on this machine, through the packaged sandbox shell and the
real mountSpace, the same code Desktop uses. Nothing it does reaches production state:

- Space data is read through a read-only SQLite connection held in one read transaction, so the revision, records,
  grants and runs it sees form one consistent snapshot and no write is possible (mode=ro, query_only).
- By default a passive adapter serves reads and refuses writes. Optional selector journeys use a private memory
  copy and the live bridge's record mutations. Refresh, bot requests, unknown operations and network stay refused.
- The browser is driven over the DevTools pipe (no port), with a temporary profile, a minimal environment, every
  network request failed at the DevTools layer, a dead proxy and an unresolvable host map as backstops.

The default report captures no pixels. Explicit visual requests add bounded inline PNGs and geometry.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import select
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from . import bridge, db, grants as grants_mod, limits, logs, projects, records, runs, sessions
from .errors import SpacesError

PACKAGE = Path(__file__).resolve().parent.parent
RUNNER = PACKAGE / "inspection" / "runner.js"
SHELL = PACKAGE / "guest" / "space-host.html"
BROWSER_ENV = "LIVING_SPACES_INSPECT_BROWSER"

WIDTH, HEIGHT = (320, 1024, 2560), (240, 768, 1600)       # (min, default, max) CSS pixels
TIMEOUT_S = (3, 15, 30)
TEXT_LIMIT = (0, 4000, 16000)
MAX_ENTRIES = 50
ENTRY_CHARS = 1000
MAX_NETWORK = 20
SETTLE_MS = 1500                                         # unchanged DOM and bridge for this long count as settled
QUIET_MS = 2000                                          # settle window when the guest cannot report lifecycle
CLEANUP_S = 5
MAX_CONCURRENT = 2
MAX_MESSAGE = 8 * 1024 * 1024                            # one DevTools message; larger ends the inspection as error
TEXT_SLACK = 256                                         # extra raw characters fetched so redaction can see a secret
MAX_BUFFERED = 16 * 1024 * 1024                          # all undispatched DevTools input; larger ends as error
MAX_REPLY_BATCH = 512 * 1024                             # bridge replies are sent to the page in batches this size
MAX_REPLY_TOTAL = 32 * 1024 * 1024                       # bridge reply bytes per inspection; then requests are refused
MAX_REPLY_ITEM = limits.BRIDGE_BYTES                     # one bridge reply; larger is refused with a limit error
MAX_QUERY_BYTES = 32 * 1024 * 1024                       # stored record bytes one query may decode
# Chromium does not know the shell's `webrtc 'block'` CSP directive and says so once per sandboxed document. It is
# emitted for the packaged shell on every Space, so it is reported apart from the Space's own errors.
HOST_NOTICES = ("Unrecognized Content-Security-Policy directive 'webrtc'.",)
HOST_NOTICE_SOURCE = "browser:security"        # Log.entryAdded source Chrome 157 uses for that notice
# The host page is served by DevTools itself (never the network) from an https origin, so the Space gets a secure
# context as it does in Desktop; crypto.randomUUID and other secure-context APIs then behave the same.
HOST_URL = "https://inspect.living-spaces.invalid/"
HOST_PAGE = "<!doctype html><html><head><meta charset=utf-8><title>Living Spaces inspection</title></head><body></body></html>"

_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
REPLY_LIMITED = {"ok": False, "error": {"code": "limit", "message": "Inspection reply limit reached; reply not sent"}}

_CANDIDATES = {
    "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Chromium.app/Contents/MacOS/Chromium",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
               "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
    "linux": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome-headless-shell",
              "microsoft-edge"],
}

LIMITATIONS = [
    "no_pixels_captured: this report has no screenshot; layout and visual quality were not observed",
    "records_current_at_inspection: data comes from the current records, not records as they were at this revision",
    "readiness_is_observational: loaded means the entry scripts settled; it does not prove the Space is correct",
    "visible_text_is_inner_text: text includes rendered content outside the viewport and excludes canvas pixels",
    f"settle_window: observation stops once the page and bridge are quiet for {SETTLE_MS} ms; later work is not seen",
    "webrtc_not_fully_blocked: as in ordinary viewing, WebRTC is constrained but not provably blocked",
]


def find_renderer():
    """Return (path, None) for a local Chromium-family browser, or (None, reason)."""
    explicit = os.environ.get(BROWSER_ENV)
    if explicit is not None:
        if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit, None
        return None, f"{BROWSER_ENV} does not name an executable browser"
    if os.name != "posix":
        return None, "Runtime inspection supports macOS and Linux only"
    for candidate in _CANDIDATES.get(sys.platform if sys.platform == "darwin" else "linux", []):
        path = candidate if os.path.isabs(candidate) else shutil.which(candidate)
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path, None
    return None, "No Chrome, Chromium, Edge or Brave browser was found on this machine"


def _bounded(value, name, bounds):
    low, default, high = bounds
    if value is None:
        return default
    limits.integer(value, name)
    if not low <= value <= high:
        raise SpacesError("invalid", f"{name} must be between {low} and {high}")
    return value


# Visual output stays inline. The shared PNG cap leaves room for base64 and diagnostics under 2 MiB.
VISUAL_BYTES = 1024 * 1024
VISUAL_OUTPUT_BYTES = 2 * 1024 * 1024
VISUAL_ROUTE_S = 10
MAX_STEPS = 20
KEYS = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46,
        "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40, " ": 32,
        "Home": 36, "End": 35}


def _interaction_options(value):
    if value is None:
        return None
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_STEPS:
        raise SpacesError("invalid", "interactions must contain 1 to 20 selector steps")
    steps = []
    for step in value:
        if not isinstance(step, dict) or step.get("action") not in ("click", "type", "key", "select"):
            raise SpacesError("invalid", "Step action must be click, type, key or select")
        field = {"type": "text", "key": "key", "select": "value"}.get(step["action"])
        if (step.keys() - {"action", "selector", "timeout_ms", field}
                or not isinstance(step.get("selector"), str) or not 1 <= len(step["selector"]) <= 256):
            raise SpacesError("invalid", "Steps need bounded CSS selectors and known arguments")
        if field and (not isinstance(step.get(field), str) or len(step[field]) > 4096):
            raise SpacesError("invalid", "Step values must be strings of at most 4096 characters")
        if field == "key" and step[field] not in KEYS:
            raise SpacesError("invalid", "Unsupported interaction key")
        timeout = step.get("timeout_ms", 5000)
        if not _is_int(timeout) or not 1 <= timeout <= 10000:
            raise SpacesError("invalid", "Step timeout_ms must be between 1 and 10000")
        steps.append({**step, "timeout_ms": timeout})
    return steps


def _visual_options(value, width, height):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {"screenshot", "max_bytes", "routes"}:
        raise SpacesError("invalid", "visual must be an object with screenshot, max_bytes or routes")
    if width is None or height is None:
        raise SpacesError("invalid", "visual requires explicit width and height")
    screenshot = value.get("screenshot", False)
    if not isinstance(screenshot, bool):
        raise SpacesError("invalid", "visual.screenshot must be a boolean")
    budget = value.get("max_bytes", VISUAL_BYTES)
    if not _is_int(budget) or not 1 <= budget <= VISUAL_BYTES:
        raise SpacesError("invalid", f"visual.max_bytes must be between 1 and {VISUAL_BYTES}")
    routes = value.get("routes", [{"hash": ""}])
    if not isinstance(routes, list) or not 1 <= len(routes) <= 4:
        raise SpacesError("invalid", "visual.routes must contain 1 to 4 hash routes")
    normalized = []
    for route in routes:
        if not isinstance(route, dict) or route.keys() - {"hash", "landmarks"}:
            raise SpacesError("invalid", "A visual route must have hash and optional landmarks")
        fragment = route.get("hash")
        if not isinstance(fragment, str) or (fragment != "" and not re.fullmatch(
                r"#[A-Za-z0-9/_?=&.%~-]{1,200}", fragment)):
            raise SpacesError("invalid", "A route must be empty or a bounded ASCII #fragment")
        landmarks = route.get("landmarks", {})
        if not isinstance(landmarks, dict) or len(landmarks) > 20 or (fragment and not landmarks):
            raise SpacesError("invalid", "A nonempty route needs landmarks; at most 20 are allowed")
        for name, selector in landmarks.items():
            if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                    or not isinstance(selector, str) or not 1 <= len(selector) <= 256):
                raise SpacesError("invalid", "Landmarks need bounded names and CSS selectors of 1 to 256 characters")
        normalized.append({"hash": fragment, "landmarks": dict(landmarks)})
    return {"screenshot": screenshot, "max_bytes": budget, "routes": normalized}


class _VisualFailed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


WITHHELD_DEEP = "[WITHHELD: JSON nested too deeply to redact safely; {} chars]"
WITHHELD_CUT_JSON = "[WITHHELD: JSON cut short cannot be redacted safely; {} chars]"


def _redact(text):
    """logs.redact, but never failing on guest-shaped input. JSON nested past the recursion limit is withheld:
    a textual fallback would reveal credential objects that structural redaction removes. Parser recursion is
    checked here first, because logs.redact catches that one itself and silently falls back to regex."""
    if text.lstrip()[:1] in ("{", "["):
        try:
            json.loads(text)
        except RecursionError:
            return WITHHELD_DEEP.format(len(text))
        except ValueError:
            pass
    try:
        return logs.redact(text)
    except RecursionError:                          # parsed, but too deep for the recursive redaction
        return WITHHELD_DEEP.format(len(text))


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_sample(value):
    """A sample from the isolated world is accepted only with the fields settledness and the report rely on, each
    of the right type; anything else is an unsuccessful observation, never a settled one."""
    return (isinstance(value, dict) and all(_is_int(value.get(key)) for key in ("chars", "nodes", "mutations"))
            and isinstance(value.get("failure"), bool) and isinstance(value.get("text"), str)
            and isinstance(value.get("title"), str))


def _withheld_reason(clean, chars):
    """The reason when `clean` is a marker this module generated for `chars` of input; None for guest text,
    including guest text that merely starts with "[WITHHELD"."""
    for template in (WITHHELD_DEEP, WITHHELD_CUT_JSON):
        if clean == template.format(chars):
            return template[len("[WITHHELD: "):template.index(";")]
    return None


# A credential assignment whose quoted value runs to the end of the text: the closing quote was cut off.
# The two value alternatives are disjoint (an escape starts with a backslash, an ordinary character never does),
# so matching is linear; a dangling backslash at the cut is allowed explicitly.
_CUT_CREDENTIAL = re.compile(r'''(?<![\w])(?P<prefix>(?P<q>["']?)(?:''' + logs._CREDENTIAL_KEY.pattern
                             + r''')(?P=q)\s*[:=]\s*)(?P<open>["'])(?:\\.|(?!(?P=open))[^\\])*\\?\Z''',
                             re.IGNORECASE | re.DOTALL)


# A quoted Bearer value that runs to the end of the text (logs.redact covers the closed form).
_CUT_BEARER = re.compile(r'''\b(?P<prefix>Bearer\s+)(?P<open>["'])(?:\\.|(?!(?P=open))[^\\])*\\?\Z''',
                         re.IGNORECASE | re.DOTALL)


def _drop_partial_token(text):
    """Drop the unfinished final token of cut text (a single reverse scan; the regex \\S+\\Z was quadratic)."""
    end = len(text)
    while end and not text[end - 1].isspace():
        end -= 1
    return text[:end]
# A credential key whose value is an object or array. Cut JSON no longer parses, so logs.redact's structural
# redaction cannot see it; the whole container (through its close, or through the cut) is redacted instead.
_CREDENTIAL_CONTAINER = re.compile(r'''(?<![\w])(?P<prefix>(?P<q>["']?)(?:''' + logs._CREDENTIAL_KEY.pattern
                                   + r''')(?P=q)\s*[:=]\s*)(?=[\[{])''', re.IGNORECASE)


def _container_end(text, start):
    """Index just past the bracket closing text[start], or len(text) when the cut came first. Linear."""
    depth, quote, index = 0, None, start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(text)


def _redact_containers(text):
    out, position = [], 0
    while True:
        match = _CREDENTIAL_CONTAINER.search(text, position)
        if not match:
            break
        end = _container_end(text, match.end())
        out.append(text[position:match.end()] + '"[REDACTED]"')
        position = end
    return "".join(out) + text[position:]


# An escaped credential key (JSON held inside a JSON string, e.g. {\\"password\\": ...). Once the outer JSON no
# longer parses, nothing can tell where that value ends, so everything after the key is redacted.
# Anchored on the quote after one backslash (fixed-width lookbehind), not on a backslash run, so it is linear.
_ESCAPED_CREDENTIAL = re.compile(r'''(?<=\\)["'](?:''' + logs._CREDENTIAL_KEY.pattern + r''')\\+["']\s*[:=]''',
                                 re.IGNORECASE)


def _parses_as_container(text):
    """True when logs.redact would redact text structurally (it is a whole JSON object or array). Too deep to
    parse counts as a container, so it reaches _redact and is withheld rather than pattern-redacted."""
    try:
        return isinstance(json.loads(text), (dict, list))
    except RecursionError:
        return True
    except ValueError:
        return False


def _could_be_json_container(text):
    """Whether the uncut text might have been a JSON object or array (logs.redact's structural case)."""
    return text.lstrip()[:1] in ("{", "[")


def _redact_cut(text, cut=True):
    """Redact text that may have been cut short. Complete JSON gets logs.redact's structural redaction untouched;
    cut text that may have been JSON, and JSON too deep to redact, is withheld. Otherwise credential objects/arrays are redacted (through their close, or through the cut), and everything
    after an escaped credential key is redacted. When cut, the final unfinished token is dropped (an unquoted or generic secret cut
    short no longer looks like one), and a quoted credential or Bearer value running to the end is treated as
    secret. Closed scalar values are left to logs.redact, as everywhere else."""
    # The invariant: never reveal what logs.redact would remove from the whole text.
    if not cut and _parses_as_container(text):
        return _redact(text)            # complete JSON: the shared structural redaction, before any textual rewrite
    if cut and _could_be_json_container(text):
        # The whole text may have been JSON that logs.redact would redact structurally (whatever its key encoding);
        # a cut cannot be redacted that way, so nothing of it is returned.
        return WITHHELD_CUT_JSON.format(len(text))
    if cut:
        text = _drop_partial_token(text)
    # Text that is not JSON (or was cut, so no longer parses): logs.redact only sees credential objects/arrays
    # structurally, so they are redacted textually here; inspection output may be stricter than the shared redactor.
    text = _redact_containers(text)
    escaped = _ESCAPED_CREDENTIAL.search(text)
    if escaped:
        text = text[:escaped.end()] + ' "[REDACTED]"'
    if cut:
        text = _CUT_CREDENTIAL.sub(lambda match: match["prefix"] + '"[REDACTED]"', text)
        text = _CUT_BEARER.sub(lambda match: match["prefix"] + "[REDACTED]", text)
    return _redact(text)


def _clip(text, size=ENTRY_CHARS):
    text = _redact(str(text))
    return text if len(text) <= size else text[:size] + f" [truncated; {len(text)} chars]"


# --- read-only snapshot -------------------------------------------------------------------------------------

def _open_snapshot():
    path = db.db_path()
    if not path.exists():
        raise SpacesError("not_found", "Space not found")
    conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=5.0, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM spaces").fetchone()      # start the read transaction now
    except BaseException:
        conn.close()
        raise
    return conn


class Snapshot:
    """One read transaction over the Space: every read during the inspection sees the same database state."""

    def __init__(self, conn, ref, rev):
        self.conn = conn
        self.sid = projects._resolve(conn, ref)
        space = db.space(conn, self.sid)
        limits.integer(rev, "rev", minimum=1)
        revision = projects._revision(conn, self.sid, rev)
        self.space = {"id": self.sid, "name": space["name"]}
        self.created_at = space["created_at"]
        self.rev = revision["rev"]
        self.head_rev = space["head_rev"]
        self.status = space["status"]
        self.data_version = space["data_version"]
        self.manifest = revision["manifest"]
        files, digest = [], hashlib.sha256()
        for path, sha in sorted(revision["files"].items()):
            raw = conn.execute("SELECT content FROM blobs WHERE sha=?", (sha,)).fetchone()[0]
            files.append({"path": path, "mime": mimetypes.guess_type(path)[0] or "application/octet-stream",
                          **projects._content(raw)})
            digest.update(f"{path}\0{sha}\n".encode())
        self.files = files
        self.files_digest = digest.hexdigest()
        rows = conn.execute("SELECT * FROM grants WHERE space=? ORDER BY capability", (self.sid,))
        self.grants = [grants_mod._grant(row) for row in rows]
        self.granted = {g["capability"] for g in self.grants if g["status"] == "granted"}
        self.seq = records._seq(conn, self.sid)

    def bundle(self, shell):
        return {"space": self.space, "rev": self.rev, "manifest": self.manifest, "files": self.files,
                "sandbox": {"format": 1, "shell_srcdoc": shell}}

    def provenance(self):
        return {"head_rev": self.head_rev, "is_head": self.rev == self.head_rev, "status": self.status,
                "data_version": self.data_version, "files_digest": self.files_digest, "records_seq": self.seq,
                "read_only": True}


class PassiveAdapter:
    """Answers the Space bridge from a Snapshot. Nothing here can write: the connection is read-only."""

    REFUSED = {
        "data.put": "Inspection is read-only: records are not changed",
        "data.delete": "Inspection is read-only: records are not changed",
        "data.batch": "Inspection is read-only: records are not changed",
        "draft.get": "Inspection does not read private drafts",
        "draft.put": "Inspection does not retain private drafts",
        "draft.delete": "Inspection does not delete private drafts",
        "editor.save": "Inspection is read-only: records and drafts are not changed",
        "outcome.get": "Inspection does not reconcile private editor saves",
        "refresh": "Inspection does not run Refresh or upkeep",
        "bot.request": "Inspection does not contact the bot",
        "net.fetch": "Inspection makes no network requests",
    }

    def __init__(self, snapshot, deadline=None):
        self.snap = snapshot
        self.deadline = deadline
        self.refused = {}
        self.denied = {}
        self.limited = {}
        self.served = {}
        self.lifecycle = None
        self.guest_logs = {"entries": 0, "dropped": 0, "unconfirmed": 0}

    def _order_and_page(self, rows, order, limit, offset):
        """records._select's ordering and paging (already filtered), with the field parsed once and the deadline
        checked while keys are built; the sort itself then runs on precomputed keys."""
        field = order.lstrip("-") if order else None
        keyed = []
        for record in rows:
            self._check_deadline()                       # per record: a clock read is far cheaper than a key
            value = records._field(record, field) if order else None      # as records._select: "-" sorts by ""
            if value is None:
                value = record["updated_at"]
            if isinstance(value, (int, float)):
                key = (0, value, record["id"])
            else:
                key = (1, value if isinstance(value, str) else limits.dumps(value), record["id"])
            keyed.append((key, record))
        self._check_deadline()
        keyed.sort(key=lambda pair: pair[0], reverse=bool(order and order.startswith("-")))
        self._check_deadline()
        return [record for _, record in keyed[offset:offset + limit]], len(keyed)

    def _check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise _Timeout()

    def _select_query(self, collection, *, where=None, order=None, limit=500, offset=0):
        rows, size = [], 0
        for row in self.snap.conn.execute("SELECT * FROM records WHERE space=? AND collection=? ORDER BY id",
                                          (self.snap.sid, collection)):
            size += sum(len((row[key] or "").encode("utf-8", "surrogatepass"))
                        for key in ("data", "source", "source_meta"))
            if size > MAX_QUERY_BYTES:
                self.limited["collection_too_large"] = self.limited.get("collection_too_large", 0) + 1
                raise SpacesError("limit", "Collection is too large to query during inspection")
            self._check_deadline()
            record = records._record(row)
            if records._matches(record, where):
                rows.append(record)
        self._check_deadline()
        return self._order_and_page(rows, order, limit, offset)

    def call(self, op, args):
        """The live bridge's reply envelope. Nothing here has an effect, so a failure is always rejected."""
        try:
            return {"ok": True, "result": self._call(op, args), "outcome": {"status": "success"}}
        except _Timeout:
            raise
        except SpacesError as exc:
            error = exc.to_dict()
        except Exception:
            error = {"code": "invalid", "message": "Operation could not be completed"}
        return {"ok": False, "error": error, "outcome": {"status": "rejected"}}

    def _call(self, op, args):
        if not isinstance(op, str) or op not in bridge._OPS:
            raise SpacesError("not_granted", "Operation is unavailable", capability=op if isinstance(op, str) else "unknown")
        capability, required, optional = bridge._OPS[op]
        if capability and capability not in self.snap.granted:
            self.denied[op] = self.denied.get(op, 0) + 1
            raise SpacesError("not_granted", "Capability or requested scope is not granted", capability=capability)
        limits.object_json(args)
        limits.check(len(limits.dumps({"v": 1, "id": 0, "op": op, "args": args}).encode("utf-8")),
                     limits.BRIDGE_BYTES, "bridge payload")
        args = {key: value for key, value in args.items() if key != "space"}
        if required - args.keys() or args.keys() - required - optional:
            raise SpacesError("invalid", "Missing or unknown operation arguments")
        if op in self.REFUSED:
            self.refused[op] = self.refused.get(op, 0) + 1
            raise SpacesError("blocked", self.REFUSED[op], inspection=True)
        self.served[op] = self.served.get(op, 0) + 1
        conn, sid = self.snap.conn, self.snap.sid
        if op == "meta":
            return {"space": {"id": sid, "name": self.snap.space["name"], "rev": self.snap.head_rev},
                    "grants": sorted(self.snap.granted), "limits": limits.LIMITS.copy()}
        if op == "log":
            if args.get("lifecycle") in ("loaded", "failed"):
                self.lifecycle = args["lifecycle"]
            entries = args.get("entries")
            self.guest_logs["entries"] += len(entries) if isinstance(entries, list) else 0
            for key in ("dropped", "unconfirmed"):
                if isinstance(args.get(key), int):
                    self.guest_logs[key] = max(self.guest_logs[key], args[key])
            return {"stored": len(entries) if isinstance(entries, list) else 0}
        if op == "runs.list":
            limit = args.get("limit", 50)
            if not isinstance(limit, int) or not 1 <= limit <= 500:
                raise SpacesError("invalid", "Run limit must be between 1 and 500")
            rows = conn.execute("SELECT * FROM runs WHERE space=? ORDER BY queued_at DESC, rowid DESC LIMIT ?",
                                (sid, limit)).fetchall()
            return [{**dict(row), "changed": json.loads(row["changed"]), "detail": json.loads(row["detail"])}
                    for row in rows]
        if op == "freshness":
            return runs.freshness(sid, include_upkeep=False, conn=conn)
        if op == "data.query":
            collection = args["collection"]
            options = {key: value for key, value in args.items() if key != "collection"}
            self._check_deadline()
            request = records._Query(collection, **options)
            return request.result(sid, self.snap.created_at, self.snap.seq,
                                  lambda **options: self._select_query(collection, **options))
        records._ids(args["collection"], args["id"])                       # data.get
        row = records._row(conn, sid, args["collection"], args["id"])
        if row is None:
            raise SpacesError("not_found", "Record not found")
        return records._record(row)


class RecordOverlay(PassiveAdapter):
    """A private memory copy. Only allowlisted bridge calls enter its store context."""

    ALLOWED = {"meta", "data.query", "data.get", "data.put", "data.delete", "data.batch", "outcome.get", "log", "runs.list",
               "freshness", "draft.get", "draft.put", "draft.delete", "editor.save"}
    WRITES = {"data.put", "data.delete", "data.batch", "editor.save"}

    def __init__(self, snapshot, deadline=None):
        super().__init__(snapshot, deadline)
        self.uri = "file:ls-overlay-" + uuid.uuid4().hex + "?mode=memory&cache=shared"
        self.conn = sqlite3.connect(self.uri, uri=True, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.closed = False
        self.failures = 0
        try:
            def progress(status, remaining, total):
                self._check_deadline()
                limits.check(total * snapshot.conn.execute("PRAGMA page_size").fetchone()[0],
                             128 * 1024 * 1024, "inspection snapshot bytes")
            snapshot.conn.backup(self.conn, pages=256, progress=progress)
            # Private reopen drafts belong to the person, not to the inspected app: the copy starts with none, so
            # editor and draft calls during a journey only ever see drafts the journey itself wrote.
            # A profile upgraded to Q10 but never opened writably may not have the table yet; nothing to exclude then.
            if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='editor_drafts'").fetchone():
                self.conn.execute("DELETE FROM editor_drafts")
            with db.disposable_database(self.uri):
                self.session = sessions.open_session(snapshot.sid)["session"]
        except BaseException:
            self.close()
            raise

    def call(self, op, args, request_id=None):
        self._check_deadline()
        if self.closed:
            return {"ok": False, "error": {"code": "session_invalid", "message": "Inspection ended"},
                    "outcome": {"status": "rejected"}}
        if not isinstance(op, str) or op not in self.ALLOWED:
            name = op if isinstance(op, str) else "unknown"
            self.refused[name] = self.refused.get(name, 0) + 1
            self.failures += 1
            return {"ok": False, "error": {"code": "blocked", "message": "Operation refused during inspection", "inspection": True},
                    "outcome": {"status": "rejected"}}
        with db.disposable_database(self.uri):
            # Snapshot query limits and per-record deadlines also apply to the memory copy.
            if op in {"data.query", "data.get", "meta", "runs.list", "freshness"} and request_id is None:
                original_conn, original_seq = self.snap.conn, self.snap.seq
                try:
                    self.snap.conn, self.snap.seq = self.conn, records._seq(self.conn, self.snap.sid)
                    result = super().call(op, args)
                finally:
                    self.snap.conn, self.snap.seq = original_conn, original_seq
            else:
                result = bridge.dispatch(self.snap.sid, self.session, op, args, request_id=request_id)
                if result["ok"]:
                    self.served[op] = self.served.get(op, 0) + 1
                    if op == "log":
                        if args.get("lifecycle") in ("loaded", "failed"):
                            self.lifecycle = args["lifecycle"]
                        self.guest_logs["entries"] += len(args.get("entries", []))
                        for key in ("dropped", "unconfirmed"):
                            self.guest_logs[key] = max(self.guest_logs[key], args.get(key, 0))
                elif result.get("error", {}).get("code") == "not_granted":
                    self.denied[op] = self.denied.get(op, 0) + 1
        if not result["ok"]:
            self.failures += 1
        self._check_deadline()
        return result

    def evidence(self, max_bytes=512 * 1024):
        evidence = {"changes": [], "truncated": False, "discarded": self.closed}
        size = len(json.dumps(evidence).encode())
        rows = self.conn.execute("SELECT collection,record_id AS id,max(seq) AS seq FROM changes "
                                 "WHERE space=? AND seq>? GROUP BY collection,record_id ORDER BY collection,record_id",
                                 (self.snap.sid, self.snap.seq))
        for change in rows:
            row = records._row(self.conn, self.snap.sid, change["collection"], change["id"])
            item = {"collection": change["collection"], "id": change["id"], "record": records._record(row) if row else None}
            # Apply the existing structural secret redaction before evidence leaves the adapter.
            try:
                item = json.loads(_redact(json.dumps(item)))
            except (ValueError, RecursionError):
                evidence["truncated"] = True
                break
            size += len(json.dumps(item).encode()) + 2
            if size > max_bytes:
                evidence["truncated"] = True
                break
            evidence["changes"].append(item)
        return evidence

    def close(self):
        self.conn.close()
        self.closed = True


# --- DevTools pipe ---------------------------------------------------------------------------------------------

class _Timeout(Exception):
    pass


class _Closed(Exception):
    pass


class _LaunchFailed(Exception):
    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt


class _Crashed(Exception):
    pass


class Browser:
    """A throwaway Chromium driven over --remote-debugging-pipe. One instance per inspection."""

    def __init__(self, path, width, height, deadline):
        self.deadline = deadline
        self.pid = None
        self.tmp = None
        self.buf = b""
        self.next_id = 0
        self.responses = {}
        self.awaited = set()      # ids a call() is waiting for; other acknowledgements are dropped on arrival
        self.listeners = []
        self.max_message = 0
        self.read_fd = self.write_fd = -1
        held = []                        # descriptors this constructor still owns
        try:
            self.tmp = tempfile.mkdtemp(prefix="ls-inspect-")
            to_child, write_fd = os.pipe()
            held += [to_child, write_fd]
            read_fd, from_child = os.pipe()
            held += [read_fd, from_child]
            stderr = os.open(os.path.join(self.tmp, "stderr.log"), os.O_WRONLY | os.O_CREAT, 0o600)
            held.append(stderr)
            devnull = os.open(os.devnull, os.O_RDWR)
            held.append(devnull)
            profile = os.path.join(self.tmp, "profile")
            argv = [path, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}",
                    "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                    "--disable-component-extensions-with-background-pages", "--disable-background-networking",
                    "--disable-component-update", "--disable-sync", "--disable-default-apps",
                    "--disable-domain-reliability", "--disable-client-side-phishing-detection", "--no-pings",
                    "--mute-audio", "--use-mock-keychain", "--password-store=basic", "--deny-permission-prompts",
                    "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9",
                    "--proxy-bypass-list=<-loopback>", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--disable-features=MediaRouter,OptimizationHints,Translate,AutofillServerCommunication",
                    f"--window-size={width},{height}", "--hide-scrollbars", "about:blank"]
            env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp, "TMPDIR": self.tmp}
            # Park every source above all sources and targets first, so no dup2 overwrites one still needed.
            sources = (devnull, stderr, to_child, from_child)
            base = max(*sources, 4) + 1
            actions = [(os.POSIX_SPAWN_DUP2, fd, base + index) for index, fd in enumerate(sources)]
            actions += [(os.POSIX_SPAWN_DUP2, base, 0), (os.POSIX_SPAWN_DUP2, base, 1),
                        (os.POSIX_SPAWN_DUP2, base + 1, 2), (os.POSIX_SPAWN_DUP2, base + 2, 3),
                        (os.POSIX_SPAWN_DUP2, base + 3, 4)]
            actions += [(os.POSIX_SPAWN_CLOSE, base + index) for index in range(len(sources))]
            self.pid = os.posix_spawn(path, argv, env, setsid=True, file_actions=actions)
            for fd in sources:
                held.remove(fd)
                os.close(fd)
            self._use_pipes(read_fd, write_fd)
        except BaseException as exc:
            # Includes cancellation: release every descriptor, stop a spawned browser, remove the profile.
            for fd in held:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.read_fd = self.write_fd = -1
            receipt = self.close()
            if isinstance(exc, OSError):
                raise _LaunchFailed(exc.strerror or type(exc).__name__, receipt) from exc
            raise

    def _use_pipes(self, read_fd, write_fd):
        self.read_fd, self.write_fd = read_fd, write_fd
        os.set_blocking(write_fd, False)     # writes must never outlive the deadline

    def _read(self):
        try:
            chunk = os.read(self.read_fd, 1 << 20)
        except BlockingIOError:
            return
        except OSError as exc:
            raise _Closed("Browser exited") from exc
        if not chunk:
            raise _Closed("Browser exited")
        self.buf += chunk
        if len(self.buf) - getattr(self, "consumed", 0) > MAX_BUFFERED:
            raise _Closed("Undispatched DevTools traffic exceeded the inspection buffer cap")
        if len(self.buf) - (self.buf.rfind(b"\0") + 1) > MAX_MESSAGE:
            raise _Closed("A DevTools message exceeded the inspection size cap")

    def _dispatch(self):
        """Hand complete buffered messages to their consumers, without copying the rest of the buffer per message
        and without outliving the deadline. Listeners may send, and a send buffers newly read input by appending
        to self.buf; appends leave earlier offsets valid, so the live buffer is indexed rather than a local copy."""
        self.consumed = 0
        try:
            while True:
                end = self.buf.find(b"\0", self.consumed)
                if end < 0:
                    break
                raw, self.consumed = self.buf[self.consumed:end], end + 1
                if len(raw) > MAX_MESSAGE:
                    raise _Closed("A DevTools message exceeded the inspection size cap")
                self.max_message = max(self.max_message, len(raw))
                message = json.loads(raw)
                if "id" in message:
                    if message["id"] in self.awaited:
                        self.responses[message["id"]] = message
                else:
                    for listener in self.listeners:
                        listener(message)
                if time.monotonic() >= self.deadline:
                    raise _Timeout()
        finally:
            self.buf, self.consumed = self.buf[self.consumed:], 0

    def send(self, method, params=None, session=None):
        """Write one message without blocking past the deadline. Incoming data is buffered, not dispatched, so
        listeners never run (and never send) in the middle of a partly written message."""
        self.next_id += 1
        message = {"id": self.next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        data = memoryview(json.dumps(message).encode() + b"\0")
        while data:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise _Timeout()
            try:
                readable, writable, _ = select.select([self.read_fd], [self.write_fd], [], remaining)
            except (OSError, ValueError) as exc:
                raise _Closed("Browser exited") from exc
            if readable:
                self._read()
            if writable:
                try:
                    data = data[os.write(self.write_fd, data):]
                except BlockingIOError:
                    pass
                except OSError as exc:
                    raise _Closed("Browser exited") from exc
        return self.next_id

    def pump(self, until):
        """Dispatch buffered messages, or wait for more until `until` (monotonic) or the deadline."""
        if b"\0" not in self.buf:
            wait = max(0.0, min(until, self.deadline) - time.monotonic())
            try:
                ready, _, _ = select.select([self.read_fd], [], [], wait)
            except (OSError, ValueError) as exc:
                raise _Closed("Browser exited") from exc
            if not ready:
                if time.monotonic() >= self.deadline:
                    raise _Timeout()
                return
            self._read()
        self._dispatch()

    def call(self, method, params=None, session=None, timeout=None):
        # send() only buffers input, so the response cannot be dispatched before its id is marked awaited.
        id_ = self.send(method, params, session)
        self.awaited.add(id_)
        until = time.monotonic() + timeout if timeout else self.deadline
        try:
            while id_ not in self.responses:
                if time.monotonic() >= until:
                    raise _Timeout()
                self.pump(until)
        finally:
            self.awaited.discard(id_)             # a call that gave up does not keep a late response either
        message = self.responses.pop(id_)
        if "error" in message:
            raise RuntimeError(message["error"].get("message", "DevTools error"))
        return message.get("result", {})

    def close(self):
        """Terminate the process group, reap it, delete the profile. Idempotent; returns a cleanup receipt.

        Cancellation arriving during cleanup is deferred: cleanup restarts in its fast form (SIGKILL, no grace
        period), finishes, and only then is the cancellation re-raised. Every step is idempotent, so a restart
        repeats nothing harmful."""
        deferred = None
        while True:
            try:
                receipt = self._close(fast=deferred is not None)
                break
            except (KeyboardInterrupt, SystemExit) as exc:
                deferred = deferred or exc
        if deferred is not None:
            raise deferred
        return receipt

    def _close(self, fast):
        receipt = {"process_exited": self.pid is None, "temp_removed": False}
        for fd in ("write_fd", "read_fd"):
            try:
                os.close(getattr(self, fd))
            except (OSError, AttributeError, TypeError):
                pass
            setattr(self, fd, -1)
        if self.pid:
            end = time.monotonic() + CLEANUP_S
            for sig in ((signal.SIGKILL,) if fast else (signal.SIGTERM, signal.SIGKILL)):
                try:
                    os.killpg(self.pid, sig)
                except (ProcessLookupError, PermissionError):     # already gone, or only a zombie leader left
                    pass
                stop = min(end, time.monotonic() + (1.5 if sig == signal.SIGTERM else CLEANUP_S))
                while time.monotonic() < stop:
                    try:
                        done, _ = os.waitpid(self.pid, os.WNOHANG)
                    except ChildProcessError:
                        done = self.pid
                    if done:
                        receipt["process_exited"] = True
                        break
                    time.sleep(0.05)
                if receipt["process_exited"]:
                    break
            try:
                os.killpg(self.pid, signal.SIGKILL)       # stragglers left in the group after the parent exits
            except (ProcessLookupError, PermissionError):
                pass
            if receipt["process_exited"]:
                self.pid = None
        if not self.tmp:
            receipt["temp_removed"] = True
            return receipt
        for _ in range(10):
            shutil.rmtree(self.tmp, ignore_errors=True)
            if not os.path.exists(self.tmp):
                receipt["temp_removed"] = True
                break
            time.sleep(0.1)
        return receipt


# --- the inspection ----------------------------------------------------------------------------------------------

class _Run:
    def __init__(self, browser, adapter, text_limit, withhold_console):
        self.b = browser
        self.adapter = adapter
        self.text_limit = text_limit
        self.withhold = withhold_console
        self.page = None
        self.page_target = None
        self.sessions = {}        # sessionId -> targetId
        self.frames = {}          # frameId -> parent frameId
        self.entries = []
        self.seen = {}
        self.host_served = False
        self.host_notices = {}
        self.exceptions = 0
        self.counts = {"error": 0, "warning": 0, "info": 0}
        self.dropped = 0
        self.network = []
        self.network_blocked = 0
        self.booted = False
        self.reloaded = False
        self.events = []
        self.crashed = False
        self.worlds = {}          # frameId -> isolated world context, reused so its mutation counter persists
        self.reply_bytes = 0
        self.reply_limited = 0
        self.limited = {}         # reason -> requests refused by inspection's own limits (not by policy)
        self.contexts = {}        # (sessionId, executionContextId) -> frameId
        self.stable_since = None  # when the current unchanged observation began (None: changing or unobserved)
        self.last_traffic = None
        self.visual = False
        self.prior_entries = []   # earlier visual routes' reported entries, kept so the final report stays cumulative
        browser.listeners.append(self.on_event)

    def carry_from(self, prev):
        """Continue a multi-route inspection: evidence observed on earlier routes is never lost when a route's page
        is replaced. Per-route entries stay per-route; totals, dropped counts, network and sandbox events add up."""
        self.counts = dict(prev.counts)
        self.dropped = prev.dropped
        self.exceptions = prev.exceptions
        self.network = list(prev.network)
        self.network_blocked = prev.network_blocked
        self.events = list(prev.events)
        self.host_notices = dict(prev.host_notices)
        self.limited = dict(prev.limited)
        self.reply_limited = prev.reply_limited
        self.prior_entries = prev.prior_entries + prev.entries

    def record(self, source, level, text, url=None):
        level = {"warn": "warning", "assert": "error", "log": "info", "debug": "info", "verbose": "info",
                 "trace": "info", "dir": "info", "table": "info"}.get(level, level)
        level = level if level in self.counts else "info"
        # Only the browser's own security log entry is set aside; the same words from guest console or exception
        # output are ordinary guest errors and are counted.
        if source == HOST_NOTICE_SOURCE and text in HOST_NOTICES:
            self.host_notices[text] = self.host_notices.get(text, 0) + 1
            return
        self.counts[level] += 1
        if level == "info":
            return
        if source == "exception":
            self.exceptions += 1
        text = "[withheld: Diagnostics is not granted for this Space]" if self.withhold else _clip(text)
        url = None if self.withhold or not url else "blob" if url.startswith("blob:") else _clip(url, 200)
        key = (source.split(":")[0] if source != "exception" else source, level, text)
        # One message can reach several DevTools domains and frames; report it once with a repeat count.
        if key in self.seen:
            self.seen[key]["repeats"] = self.seen[key].get("repeats", 1) + 1
            return
        if len(self.entries) >= MAX_ENTRIES:
            self.dropped += 1
            return
        entry = {"source": source, "level": level, "text": text, **({"url": url} if url else {})}
        self.seen[key] = entry
        self.entries.append(entry)

    def attach(self, session, target_id):
        self.sessions[session] = target_id
        for method, params in (("Runtime.enable", None), ("Page.enable", None), ("Log.enable", None),
                               ("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}),
                               ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True,
                                                         "flatten": True})):
            self.b.send(method, params, session)
        if self.visual:
            self.b.send("Emulation.setEmulatedMedia", {
                "features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
        self.b.send("Runtime.runIfWaitingForDebugger", None, session)

    def on_event(self, message):
        method, params, session = message.get("method"), message.get("params", {}), message.get("sessionId")
        if method == "Target.attachedToTarget":
            info = params["targetInfo"]
            if info.get("type") in ("iframe", "worker", "page") and session is not None:
                if info.get("type") == "iframe" and info.get("parentFrameId"):
                    self.frames[info["targetId"]] = info["parentFrameId"]
                self.attach(params["sessionId"], info["targetId"])
            elif session is not None:
                self.b.send("Runtime.runIfWaitingForDebugger", None, params["sessionId"])
        elif method in ("Inspector.targetCrashed", "Target.targetCrashed"):
            self.crashed = True
        elif method == "Page.frameAttached":
            self.frames.setdefault(params["frameId"], params.get("parentFrameId"))
        elif method == "Fetch.requestPaused":
            url = params.get("request", {}).get("url", "")
            if url == HOST_URL and session == self.page and params.get("frameId") == self.page_target \
                    and not self.host_served:
                self.host_served = True
                self.b.send("Fetch.fulfillRequest", {
                    "requestId": params["requestId"], "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=utf-8"},
                                        {"name": "Cache-Control", "value": "no-store"}],
                    "body": base64.b64encode(HOST_PAGE.encode()).decode()}, session)
            elif url == HOST_URL + "favicon.ico" and session == self.page:
                # The browser asks the host origin for an icon on its own; answer locally, it is not Space traffic.
                self.b.send("Fetch.fulfillRequest", {"requestId": params["requestId"], "responseCode": 204,
                                                     "responseHeaders": []}, session)
            elif url.startswith(("blob:", "data:")):
                self.b.send("Fetch.continueRequest", {"requestId": params["requestId"]}, session)
            else:
                self.network_blocked += 1
                if len(self.network) < MAX_NETWORK:
                    self.network.append(_clip(url, 200))
                self.b.send("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"},
                            session)
        elif method == "Runtime.executionContextCreated":
            context = params.get("context", {})
            frame = (context.get("auxData") or {}).get("frameId")
            if frame and isinstance(context.get("id"), int):
                self.contexts[(session, context["id"])] = frame
        elif method == "Runtime.consoleAPICalled" and (session != self.page or self.contexts.get(
                (session, params.get("executionContextId")), self.page_target) != self.page_target):
            # Out-of-process frames have their own session; an in-process guest frame shares the page session and
            # is told apart by its execution context. Only the host frame's own console is excluded.
            parts = [arg.get("value", arg.get("description", arg.get("type"))) for arg in params.get("args", [])]
            self.record("console", params.get("type", "log"), " ".join(str(part) for part in parts))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails", {})
            text = details.get("exception", {}).get("description") or details.get("text", "Uncaught exception")
            self.record("exception", "error", text, details.get("url"))
        elif method == "Log.entryAdded":
            entry = params.get("entry", {})
            self.record(f"browser:{entry.get('source', 'other')}", entry.get("level", "info"), entry.get("text", ""),
                        entry.get("url"))

    def depth(self, frame):
        depth, seen = 0, set()
        while frame in self.frames and self.frames[frame] and frame not in seen:
            seen.add(frame)
            frame = self.frames[frame]
            depth += 1
        return depth if frame == self.page_target else -1

    def guest_frame(self):
        """The Space document is two frames below the host page: host -> sandbox shell -> guest."""
        guests = [frame for frame in self.frames if self.depth(frame) == 2]
        return guests[-1] if guests else None

    def owner(self, frame):
        by_target = {target: session for session, target in self.sessions.items()}
        while frame is not None:
            if frame in by_target:
                return by_target[frame]
            frame = self.frames.get(frame)
        return None

    def sample(self):
        """Read the guest document from an isolated world, out of reach of the Space's own scripts."""
        frame = self.guest_frame()
        session = self.owner(frame) if frame else None
        if not session:
            return None
        keep = self.text_limit + TEXT_SLACK
        try:
            if frame not in self.worlds:
                self.worlds[frame] = self.b.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": "ls-inspect"},
                                                 session, timeout=2)["executionContextId"]
            result = self.b.call("Runtime.evaluate", {
                "contextId": self.worlds[frame], "returnByValue": True, "timeout": 1500,
                # The observer lives in the isolated world: the Space cannot see, stop or fake it.
                "expression": """(() => { const b = document.body; const t = b ? b.innerText : '';
                  // Keyed by a Symbol: DOM named properties (an element id or name) reach this world's global as
                  // string keys and could shadow a string-keyed slot; they can never produce a Symbol key.
                  const K = Symbol.for('ls-inspect-mutations');
                  if (!Object.prototype.hasOwnProperty.call(globalThis, K)) {
                    const s = { n: 0 };
                    new MutationObserver(r => { s.n += r.length }).observe(document, { subtree: true, childList: true,
                      characterData: true, attributes: true });
                    Object.defineProperty(globalThis, K, { value: s }) }
                  const m = globalThis[K];
                  return { text: t.slice(0, %d), chars: t.length, mutations: m.n,
                           title: String(document.title).slice(0, 1000), title_chars: String(document.title).length,
                           text_cut: t.length > %d, title_cut: String(document.title).length > 1000,""" % (keep, keep) + """ nodes: document.getElementsByTagName('*').length,
                           images: document.images.length, canvases: document.getElementsByTagName('canvas').length,
                           svgs: document.getElementsByTagName('svg').length,
                           failure: !!document.querySelector('section[role=alert] h1') &&
                                    document.querySelector('section[role=alert] h1').textContent === 'This Space could not load' } })()"""},
                session, timeout=2)
            value = result.get("result", {}).get("value")
            if not _valid_sample(value):
                self.worlds.pop(frame, None)
                return None
            return value
        except (_Timeout, RuntimeError):
            self.worlds.pop(frame, None)      # the context may be gone; a fresh world restarts the counter
            return None

    def geometry(self, route, width, height):
        frame = self.guest_frame()
        if not frame or frame not in self.worlds:
            raise _VisualFailed("canvas_unavailable")
        result = self.b.call("Runtime.evaluate", {
            "contextId": self.worlds[frame], "returnByValue": True, "timeout": 1500,
            "expression": """(() => {
              const wanted = JSON.parse(%s);
              if (location.hash !== wanted.hash) return {error: 'route_mismatch'};
              const landmarks = Object.create(null);
              for (const [name, selector] of Object.entries(wanted.landmarks)) {
                let el;
                try { el = document.querySelector(selector) } catch { return {error: 'selector_invalid'} }
                if (!el) return {error: 'route_missing'};
                const r = el.getBoundingClientRect();
                landmarks[name] = {x:r.x, y:r.y, width:r.width, height:r.height,
                  outside_viewport: r.left < 0 || r.top < 0 || r.right > innerWidth || r.bottom > innerHeight};
              }
              const d = document.documentElement, b = document.body;
              const sw = Math.max(d.scrollWidth, b?.scrollWidth || 0);
              const sh = Math.max(d.scrollHeight, b?.scrollHeight || 0);
              return {canvas:{width:innerWidth, height:innerHeight}, landmarks,
                overflow:{horizontal:sw > innerWidth, vertical:sh > innerHeight, scroll_width:sw, scroll_height:sh},
                motion:matchMedia('(prefers-reduced-motion: reduce)').matches ? 'reduce' : 'no-preference'};
            })()""" % json.dumps(json.dumps(route))}, self.owner(frame), timeout=2)
        value = result.get("result", {}).get("value")
        if not isinstance(value, dict):
            raise _VisualFailed("geometry_unavailable")
        if value.get("error"):
            raise _VisualFailed(value["error"])
        if value.get("canvas") != {"width": width, "height": height}:
            raise _VisualFailed("canvas_dimensions")
        outer = self.b.call("Runtime.evaluate", {"returnByValue": True,
            "expression": "({viewport:[innerWidth,innerHeight],window:[outerWidth,outerHeight],device_scale:devicePixelRatio})"},
            self.page).get("result", {}).get("value")
        if not isinstance(outer, dict) or outer.get("viewport") != [width, height]:
            raise _VisualFailed("canvas_dimensions")
        value["outer"] = outer
        return value

    def serve(self, drained):
        """Answer queued bridge requests within the deadline and the reply limits, sending replies in batches."""
        batch, size, answered = [], 0, False
        active = False                       # host-side denials are bridge activity too
        for request in drained.get("requests", []):
            if time.monotonic() >= self.b.deadline:
                raise _Timeout()
            item, reason = None, "reply_budget"
            if self.reply_bytes < MAX_REPLY_TOTAL:
                options = ({"request_id": request["request_id"]}
                           if isinstance(self.adapter, RecordOverlay) and "request_id" in request else {})
                item = f"[{int(request['id'])},{json.dumps(self.adapter.call(request.get('op'), request.get('args') or {}, **options))}]"
                if len(item) > MAX_REPLY_ITEM:
                    item, reason = None, "reply_too_large"
                elif self.reply_bytes + len(item) > MAX_REPLY_TOTAL:
                    item = None
            if item is None:
                # Refusals are small and bounded by the page's queue cap, so they do not count against the budget.
                self.reply_limited += 1
                self.limited[reason] = self.limited.get(reason, 0) + 1
                item = f"[{int(request['id'])},{json.dumps(REPLY_LIMITED)}]"
            else:
                self.reply_bytes += len(item)
            if batch and size + len(item) > MAX_REPLY_BATCH:
                self._reply(batch)
                batch, size, answered = [], 0, True
            batch.append(item)
            size += len(item)
        if isinstance(drained.get("refused"), int) and drained["refused"] > self.limited.get("queue_full", 0):
            self.limited["queue_full"] = drained["refused"]      # the page reports a running total
            active = True
        for event in drained.get("events", []):
            kind = event.get("kind")
            if kind == "booted":
                self.booted = True
            elif kind == "reloaded":
                self.reloaded = True
            elif kind == "denied":
                # The sandbox host refuses ungranted operations itself, before they reach the adapter. Every denial
                # counts as activity, including malformed ones (a non-string op is counted as "unknown").
                op = event.get("op")
                op = op if isinstance(op, str) and op in bridge._OPS else "unknown"
                self.adapter.denied[op] = self.adapter.denied.get(op, 0) + 1
                active = True
            if kind in ("error", "log-overflow", "reloaded"):
                self.events.append({"kind": kind, **({"message": _clip(event["message"], 300)} if event.get("message") else {})})
        if batch:
            self._reply(batch)
            answered = True
        return answered or active

    def _reply(self, items):
        # Parsed with JSON.parse, not evaluated as a literal: a literal turns a "__proto__" key into a prototype
        # setter and the field silently disappears, while JSON.parse keeps it as an own property (as in Desktop).
        body = json.dumps("[" + ",".join(items) + "]")
        self.b.call("Runtime.evaluate", {"expression": f"JSON.parse({body}).forEach(([i, r]) => __lsInspect.reply(i, r))",
                                         "returnByValue": True}, self.page, timeout=5)


def inspect(ref, rev, *, width=None, height=None, timeout_s=None, text_limit=None, visual=None, interactions=None):
    limits.text(ref, "space")
    interactions = _interaction_options(interactions)
    visual = _visual_options(visual, width, height)
    width = _bounded(width, "width", WIDTH)
    height = _bounded(height, "height", HEIGHT)
    timeout_s = _bounded(timeout_s, "timeout_s", TIMEOUT_S)
    text_limit = _bounded(text_limit, "text_limit", TEXT_LIMIT)
    if not _slots.acquire(blocking=False):
        raise SpacesError("blocked", f"At most {MAX_CONCURRENT} inspections run at once; try again shortly")
    try:
        return _inspect(ref, rev, width, height, timeout_s, text_limit, visual, interactions)
    finally:
        _slots.release()


def _inspect(ref, rev, width, height, timeout_s, text_limit, visual=None, interactions=None):
    started = time.time()
    clock = time.monotonic()
    conn = _open_snapshot()
    try:
        snap = Snapshot(conn, ref, rev)
        report = {
            "space": snap.sid, "rev": snap.rev,
            "inspection": {"id": "insp_" + uuid.uuid4().hex[:12], "mode": "disposable-headless-passive",
                           "started_at": started, "snapshot": snap.provenance()},
            "outcome": None, "readiness": {"shell_booted": False, "guest_lifecycle": None, "failure_panel": False,
                                           "settled": False, "lifecycle_source": "guest_reported"},
            "errors": [], "counts": {}, "blocked": {}, "denied": {}, "network": {"blocked": 0, "attempts": []},
            "text": None, "dom": None, "viewport": {"requested": [width, height]},
            "screenshot": None, "limitations": list(LIMITATIONS), "cleanup": None,
        }
        overlay = None
        if interactions is not None:
            report["inspection"]["mode"] = "disposable-headless-interaction"
            report["interactions"] = {
                "status": "incomplete", "evidence": "disposable interaction", "route": "",
                "motion": "reduce", "mutations_allowed": sorted(RecordOverlay.WRITES),
                "limits": {"steps": MAX_STEPS, "total_s": timeout_s, "output_bytes": VISUAL_OUTPUT_BYTES},
                "steps": [{"action": s["action"], "selector": _clip(s["selector"], 256),
                           "outcome": "refused", "reason": "not_run"} for s in interactions],
                "overlay": {"changes": [], "truncated": False, "discarded": True}}
            report["limitations"].append("disposable_records: overlay changes are discarded and do not prove native persistence")
        if visual is not None:
            report["visual"] = {"status": "incomplete", "evidence": "read-only", "motion": "reduce",
                                "mutations_allowed": [], "artifact_paths": [],
                                "retention": "inline-only; no retained artifacts",
                                "routes": [{"route": route["hash"], "status": "incomplete", "screenshot": None}
                                           for route in visual["routes"]],
                                "limits": {"artifact_bytes": visual["max_bytes"], "output_bytes": VISUAL_OUTPUT_BYTES,
                                           "route_s": VISUAL_ROUTE_S, "total_s": timeout_s}}
            if interactions is not None:
                report["visual"]["evidence"] = "disposable interaction"
                report["visual"]["mutations_allowed"] = sorted(RecordOverlay.WRITES)
        if not snap.files or snap.manifest.get("entry") not in {f["path"] for f in snap.files}:
            report["outcome"] = "failed"
            report["readiness"]["reason"] = "entry_missing"
            report["limitations"].append("not_rendered: this revision has no entry file, so nothing was run")
            return report
        path, reason = find_renderer()
        if not path:
            report["outcome"] = "unavailable"
            report["unavailable"] = {"code": "renderer_unavailable", "message": reason}
            report["limitations"].append("not_rendered: no runtime observation was made")
            return report
        shell = SHELL.read_text(encoding="utf-8")
        runner = RUNNER.read_text(encoding="utf-8")
        report["inspection"]["harness_sha256"] = hashlib.sha256((runner + "\0" + shell).encode()).hexdigest()
        if interactions is not None:
            try:
                overlay = RecordOverlay(snap, deadline=clock + timeout_s)
            except _Timeout:
                report["outcome"] = "timed_out"
                return report
            except (SpacesError, sqlite3.Error) as exc:
                report["outcome"] = "failed"
                report["error"] = {"code": exc.code if isinstance(exc, SpacesError) else "overlay_failed",
                                   "message": "The disposable snapshot could not be prepared"}
                return report
        adapter = overlay or PassiveAdapter(snap, deadline=clock + timeout_s)
        withhold = "logs" not in snap.granted
        if withhold:
            report["limitations"].append("diagnostics_not_granted: console text is withheld and the guest cannot report lifecycle")
        deadline = clock + timeout_s
        try:
            browser = Browser(path, width, height, deadline)
        except _LaunchFailed as exc:
            report["outcome"] = "error"
            report["error"] = {"code": "renderer_launch_failed", "message": _clip(f"The browser could not start: {exc}", 300)}
            report["limitations"].append("not_rendered: no runtime observation was made")
            report["cleanup"] = exc.receipt
            if not (exc.receipt["process_exited"] and exc.receipt["temp_removed"]):
                report["limitations"].append("cleanup_incomplete: the inspection browser or its files may remain")
            report["inspection"]["duration_ms"] = round((time.monotonic() - clock) * 1000)
            return report
        try:
            run = _Run(browser, adapter, text_limit, withhold)
            if interactions is not None:
                browser.deadline = adapter.deadline = min(deadline, time.monotonic() + VISUAL_ROUTE_S)
                _drive(run, snap, shell, runner, width, height, browser.deadline, report, {"hash": "", "landmarks": {}})
                if report["outcome"] not in ("loaded", "rendered_unconfirmed"):
                    raise _VisualFailed("journey_boot_failed")
                browser.deadline = adapter.deadline = deadline
                _journey(run, interactions, deadline, report)
            if visual is None:
                if interactions is None:
                    _drive(run, snap, shell, runner, width, height, deadline, report)
            else:
                used = 0
                for index, route in enumerate(visual["routes"]):
                    browser.deadline = min(deadline, time.monotonic() + VISUAL_ROUTE_S)
                    adapter.deadline = browser.deadline
                    if index and interactions is None:
                        browser.call("Target.closeTarget", {"targetId": run.page_target})
                        adapter.lifecycle = None
                        browser.listeners.remove(run.on_event)
                        previous, run = run, _Run(browser, adapter, text_limit, withhold)
                        run.carry_from(previous)
                    item = report["visual"]["routes"][index]
                    report["readiness"]["settled"] = False
                    report["text"] = None
                    if interactions is None:
                        _drive(run, snap, shell, runner, width, height, browser.deadline, report, route)
                    else:
                        _observe(run, browser.deadline, report, route)
                    item["outcome"] = report["outcome"]
                    item["errors"] = list(run.entries)
                    if run.limited or adapter.limited:
                        raise _VisualFailed("inspection_limit")
                    if report["outcome"] not in ("loaded", "loaded_with_errors", "rendered_unconfirmed"):
                        raise _VisualFailed("route_failed")
                    item["geometry"] = run.geometry(route, width, height)
                    if visual["screenshot"]:
                        png = browser.call("Page.captureScreenshot", {
                            "format": "png", "fromSurface": True, "captureBeyondViewport": False,
                            "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}}, run.page)["data"]
                        # Check encoded size before allocating decoded bytes. Then apply the exact shared cap.
                        if len(png) > 4 * ((visual["max_bytes"] - used + 2) // 3):
                            raise _VisualFailed("artifact_limit")
                        raw = base64.b64decode(png, validate=True)
                        used += len(raw)
                        if used > visual["max_bytes"]:
                            raise _VisualFailed("artifact_limit")
                        if (raw[:8] != b"\x89PNG\r\n\x1a\n" or len(raw) < 24
                                or (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")) != (width, height)):
                            raise _VisualFailed("capture_dimensions")
                        item["screenshot"] = {"mime": "image/png", "b64": png, "bytes": len(raw),
                                              "width": width, "height": height, "space": snap.sid, "rev": snap.rev,
                                              "inspection_id": report["inspection"]["id"]}
                    if run.reloaded or run.crashed or time.monotonic() >= browser.deadline:
                        if time.monotonic() >= browser.deadline:
                            raise _Timeout()
                        raise _VisualFailed("space_navigated" if run.reloaded else "renderer_crashed")
                    item["status"] = "complete"
                report["visual"]["status"] = "complete"
                if any(item["outcome"] == "loaded_with_errors" for item in report["visual"]["routes"]):
                    report["outcome"] = "loaded_with_errors"
        except _VisualFailed as exc:
            report["outcome"] = "failed"
            report["error"] = {"code": exc.code, "message": "Inspection did not complete" if interactions is not None
                               else "Visual inspection did not complete"}
        except _Timeout:
            report["outcome"] = "timed_out"
        except _Crashed as exc:
            report["outcome"] = "error"
            report["error"] = {"code": "renderer_crashed", "message": str(exc)}
        except (_Closed, RuntimeError, ValueError) as exc:
            report["outcome"] = "error"
            report["error"] = {"code": "renderer_exited" if isinstance(exc, _Closed) else "renderer_protocol",
                               "message": _clip(exc, 300)}
        except (KeyboardInterrupt, SystemExit):
            report["outcome"] = "canceled"
            raise
        finally:
            try:
                run_state = locals().get("run")
                if run_state is not None:
                    _finish(run_state, adapter, report)
            except Exception:
                # Never let report formatting skip cleanup, and never report success from a broken report.
                report["outcome"] = "error"
                report["error"] = {"code": "inspection_failed", "message": "The inspection report could not be assembled"}
                report["text"] = report["dom"] = None
            finally:
                report["cleanup"] = browser.close()
            if not (report["cleanup"]["process_exited"] and report["cleanup"]["temp_removed"]):
                report["limitations"].append("cleanup_incomplete: the inspection browser or its files may remain")
            report["inspection"]["duration_ms"] = round((time.monotonic() - clock) * 1000)
            try:
                end = _open_snapshot()
                try:
                    row = end.execute("SELECT head_rev FROM spaces WHERE id=?", (snap.sid,)).fetchone()
                    report["inspection"]["head_rev_at_end"] = row["head_rev"] if row else "deleted"
                finally:
                    end.close()
            except (sqlite3.Error, SpacesError):
                report["inspection"]["head_rev_at_end"] = None
        return report
    finally:
        try:
            if "overlay" in locals() and overlay is not None:
                try:
                    report["interactions"]["overlay"] = overlay.evidence()
                finally:
                    overlay.close()
                    report["interactions"]["overlay"]["discarded"] = True
        finally:
            conn.close()
        if "report" in locals():
            if interactions is not None:
                _finish_interactions(report)
            if visual is not None:
                _finish_visual(report, visual)
                if interactions is not None and report["visual"]["status"] != "complete":
                    report["interactions"]["status"] = "incomplete"


def _drive(run, snap, shell, runner, width, height, deadline, report, route=None):
    b = run.b
    version = b.call("Browser.getVersion")
    report["inspection"]["renderer"] = {"product": version.get("product"), "protocol": version.get("protocolVersion")}
    b.call("Browser.setDownloadBehavior", {"behavior": "deny"})
    target = b.call("Target.createTarget", {"url": "about:blank"})["targetId"]
    run.page_target = target
    session = b.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
    run.page = session
    run.visual = route is not None
    run.attach(session, target)
    b.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1,
                                                  "mobile": False}, session)
    if route is not None:
        b.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
    b.call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, session)
    b.call("Page.enable", None, session)
    navigation = b.call("Page.navigate", {"url": HOST_URL}, session)
    if navigation.get("errorText") or not run.host_served:
        raise _Closed("The inspection host page could not be prepared")
    while b.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True},
                 session)["result"].get("value") != "complete":
        b.pump(time.monotonic() + 0.05)
    b.call("Runtime.evaluate", {"expression": runner, "returnByValue": True}, session)
    mounted = b.call("Runtime.evaluate", {
        "expression": f"__lsInspect.mount(JSON.parse({json.dumps(json.dumps(snap.bundle(shell)))}), "
                      f"JSON.parse({json.dumps(json.dumps(snap.grants))}))",
        "returnByValue": True}, session)
    if mounted.get("exceptionDetails"):
        raise _Closed("The sandbox host could not mount this Space")
    _observe(run, deadline, report, route)


def _observe(run, deadline, report, route=None):
    b, session = run.b, run.page
    stable_since, last, last_traffic = None, None, time.monotonic()
    routed = route is None or not route["hash"]
    while True:
        drained = b.call("Runtime.evaluate", {"expression": "__lsInspect.next(200)", "awaitPromise": True,
                                              "returnByValue": True}, session, timeout=5)
        drained = drained.get("result", {}).get("value") or {}
        if drained.get("viewport"):
            report["viewport"]["actual"] = drained["viewport"]
        if run.serve(drained):
            last_traffic = time.monotonic()
        sample = run.sample() if run.booted else None
        now = time.monotonic()
        if run.crashed:
            raise _Crashed("The Space's renderer crashed")
        if sample is not None and not routed and (run.adapter.lifecycle == "loaded" or run.withhold):
            frame = run.guest_frame()
            b.call("Runtime.evaluate", {"expression": f"location.hash = {json.dumps(route['hash'])}",
                                        "contextId": run.worlds[frame], "returnByValue": True, "timeout": 1500},
                   run.owner(frame), timeout=2)
            routed = True
            last, stable_since, last_traffic = None, None, time.monotonic()
            continue
        if sample is not None:
            report["text"] = sample
            key = (sample["chars"], sample["nodes"], sample["failure"], sample["mutations"])
            if key != last:
                last, stable_since = key, now
        elif run.booted:
            last, stable_since = None, None          # only a current, successful observation can count as settled
        # Anything that disqualifies success is checked before success is considered.
        if run.reloaded:
            report["outcome"] = "failed"
            report["readiness"]["reason"] = "space_navigated"
            return
        lifecycle = run.adapter.lifecycle or ("failed" if sample and sample["failure"] else None)
        run.stable_since, run.last_traffic = stable_since, last_traffic
        if now >= deadline:
            raise _Timeout()
        quiet = stable_since is not None and now - stable_since >= SETTLE_MS / 1000 and now - last_traffic >= SETTLE_MS / 1000
        if lifecycle and quiet and (routed or lifecycle == "failed"):
            report["readiness"]["settled"] = True
            report["outcome"] = ("failed" if lifecycle == "failed" else
                                 "loaded_with_errors" if run.counts["error"] else "loaded")
            return
        if routed and not lifecycle and run.withhold and stable_since is not None and now - stable_since >= QUIET_MS / 1000 \
                and now - last_traffic >= QUIET_MS / 1000:
            report["readiness"]["settled"] = True
            report["outcome"] = "rendered_unconfirmed"
            return


def _journey(run, steps, deadline, report):
    b, adapter = run.b, run.adapter
    for step, item in zip(steps, report["interactions"]["steps"]):
        b.deadline = adapter.deadline = min(deadline, time.monotonic() + step["timeout_ms"] / 1000)
        before = (adapter.failures, sum(adapter.denied.values()), run.network_blocked, run.counts["error"])
        report["readiness"]["settled"] = False
        item.pop("reason", None)
        try:
            frame = run.guest_frame()
            if frame not in run.worlds:
                raise _VisualFailed("canvas_unavailable")
            session = run.owner(frame)
            action = """function(s, perform) {
              let el = this;
              if (!perform) {
                try { el = document.querySelector(s.selector) } catch { return 'selector_invalid' }
                if (!el) return 'target missing';
              }
              const r = el.getBoundingClientRect(), css = getComputedStyle(el);
              if (!el.isConnected || el.matches(':disabled') || el.closest('[inert]') || !r.width || !r.height ||
                  css.visibility !== 'visible' || css.display === 'none') return 'target_unavailable';
              if (s.action === 'type' && (!el.matches('input,textarea') || el.readOnly || el.type === 'password'))
                return 'target_not_editable';
              if (s.action === 'select' && (!el.matches('select') ||
                  !Array.from(el.options).some(o=>o.value===s.value && !o.disabled))) return 'option_missing';
              if (!perform) {
                el.scrollIntoView({block:'center', inline:'center', behavior:'instant'});
                return el;
              }
              if ((s.action === 'type' || s.action === 'key') && document.activeElement !== el)
                return 'target_unavailable';
              if (s.action === 'click') el.click();
              if (s.action === 'select') {
                el.value = s.value;
                el.dispatchEvent(new Event('input',{bubbles:true}));
                el.dispatchEvent(new Event('change',{bubbles:true}));
              }
              return 'performed';
            }"""
            result = b.call("Runtime.evaluate", {
                "contextId": run.worlds[frame], "timeout": step["timeout_ms"],
                "expression": f"({action})(JSON.parse({json.dumps(json.dumps(step))}), false)"}, session)
            remote = result.get("result", {})
            if remote.get("subtype") == "node" and remote.get("objectId"):
                target = remote["objectId"]
                try:
                    b.call("DOM.focus", {"objectId": target}, session)
                except RuntimeError as exc:
                    if step["action"] != "click" or str(exc) != "Element is not focusable":
                        item.update(outcome="refused", reason="target_unavailable")
                        raise _VisualFailed("interaction_failed") from exc
                result = b.call("Runtime.callFunctionOn", {
                    "objectId": target, "functionDeclaration": action,
                    "arguments": [{"value": step}, {"value": True}], "returnByValue": True}, session)
                b.send("Runtime.releaseObject", {"objectId": target}, session)
                remote = result.get("result", {})
            if time.monotonic() >= b.deadline:
                raise _Timeout()
            status = remote.get("value")
            if status in ("performed", "target missing"):
                item.update(outcome=status)
            elif status in ("selector_invalid", "target_unavailable", "target_not_editable", "option_missing"):
                item.update(outcome="refused", reason=status)
            else:
                raise _VisualFailed("interaction_failed")
            if item["outcome"] == "performed":
                if step["action"] == "type":
                    b.call("Input.insertText", {"text": step["text"]}, session)
                elif step["action"] == "key":
                    key = step["key"]
                    params = {"key": key, "windowsVirtualKeyCode": KEYS[key], "nativeVirtualKeyCode": KEYS[key]}
                    b.call("Input.dispatchKeyEvent", {"type": "keyDown", **params,
                           **({"text": "\r"} if key == "Enter" else {"text": " "} if key == " " else {})}, session)
                    b.call("Input.dispatchKeyEvent", {"type": "keyUp", **params}, session)
                _observe(run, b.deadline, report)
                after = (adapter.failures, sum(adapter.denied.values()), run.network_blocked, run.counts["error"])
                if after != before or report["outcome"] not in ("loaded", "rendered_unconfirmed") or run.limited or adapter.limited:
                    item.update(outcome="refused", reason="operation_failed")
            if item["outcome"] != "performed":
                raise _VisualFailed("interaction_failed")
        except _Timeout:
            item.update(outcome="timed out", reason="step_timeout")
            raise
        except (_Closed, _Crashed, RuntimeError, _VisualFailed):
            if item["outcome"] == "performed":
                item.update(outcome="refused", reason="interaction_failed")
            raise
        finally:
            b.deadline = adapter.deadline = deadline
    frame = run.guest_frame()
    route = b.call("Runtime.evaluate", {"contextId": run.worlds[frame], "returnByValue": True,
                  "expression": "({hash:location.hash.slice(0,201),length:location.hash.length})"},
                  run.owner(frame))["result"]["value"]
    if not isinstance(route, dict) or not isinstance(route.get("hash"), str) or route.get("length", 202) > 201:
        raise _VisualFailed("route_limit")
    fragment = route["hash"]
    report["interactions"]["route"] = fragment
    width, height = report["viewport"]["requested"]
    report["interactions"]["geometry"] = run.geometry({"hash": fragment, "landmarks": {}}, width, height)
    report["interactions"]["status"] = "complete"


def _finish_interactions(report):
    evidence = report["interactions"]
    good = report["outcome"] in ("loaded", "rendered_unconfirmed")
    if (not good or evidence["overlay"]["truncated"] or report.get("limited") or report.get("blocked")
            or report.get("denied") or (report.get("network") or {}).get("blocked")
            or (report.get("counts") or {}).get("error") or evidence["status"] != "complete"
            or (report.get("cleanup") and not all(report["cleanup"].values()))):
        evidence["status"] = "incomplete"
        if good:
            report["outcome"] = "failed"
        failed = False
        for step in evidence["steps"]:
            if step.get("reason") == "not_run":
                step["reason"] = "earlier_step_failed" if failed else "inspection_failed"
                if not failed and report["outcome"] == "timed_out":
                    step["outcome"] = "timed out"
            failed |= step["outcome"] != "performed"
    if len(json.dumps(report).encode()) > VISUAL_OUTPUT_BYTES:
        evidence["status"] = "incomplete"
        evidence["overlay"].update(changes=[], truncated=True)
        report["outcome"] = "failed"


def _finish(run, adapter, report):
    readiness = report["readiness"]
    readiness["shell_booted"] = run.booted
    readiness["guest_lifecycle"] = adapter.lifecycle
    sample = report.get("text")
    if isinstance(sample, dict) and "nodes" in sample:
        readiness["failure_panel"] = sample["failure"]
        text, chars = sample["text"], sample["chars"]
        report["dom"] = {key: sample[key] for key in ("nodes", "images", "canvases", "svgs")}
        # The browser may have cut the text, so a quoted credential can lose its closing quote; redact before
        # clipping, so a clipped secret is still caught.
        clean = _redact_cut(text, cut=bool(sample.get("text_cut")))    # the browser says whether it cut (UTF-16)
        report["text"] = {"content": clean[:run.text_limit], "chars": chars,
                          # The browser's own cut flag, or the Python-side clip; never UTF-16 vs code points.
                          "truncated": bool(sample.get("text_cut")) or len(clean) > run.text_limit,
                          "title": _clip(_redact_cut(sample["title"],
                                                     cut=bool(sample.get("title_cut"))), 200)}
        reason = _withheld_reason(clean, len(text))
        if reason:
            report["limitations"].append(f"text_withheld: the visible text could not be redacted safely ({reason}); "
                                         "raise text_limit to return it whole, or read the Space's records instead")
        if not text.strip() and not (sample["images"] or sample["canvases"] or sample["svgs"]):
            report["limitations"].append("blank_suspected: the Space rendered no text, images, canvas or SVG")
    else:
        report["text"] = None
    if report["outcome"] == "timed_out" and adapter.lifecycle and "reason" not in readiness:
        # The guest said it loaded, yet nothing settled in time: say which half kept moving.
        # Bridge traffic is observed directly, so it is named first when both kept moving.
        now = time.monotonic()
        busy = run.last_traffic is not None and now - run.last_traffic < SETTLE_MS / 1000
        readiness["reason"] = "bridge_still_active" if busy else "content_still_changing"
    if report["outcome"] in (None, "timed_out") and readiness["shell_booted"] and not adapter.lifecycle \
            and "reason" not in readiness:
        readiness["reason"] = "lifecycle_not_reported_before_deadline"
    if report["outcome"] == "timed_out" and not readiness["shell_booted"] and "reason" not in readiness:
        # The renderer started but never loaded the shell (a slow or stuck browser): say so instead of nothing.
        readiness["reason"] = "shell_not_booted_before_deadline"
    combined = getattr(run, "prior_entries", []) + run.entries
    report["errors"] = combined[:MAX_ENTRIES]
    dropped = run.dropped + max(0, len(combined) - MAX_ENTRIES)
    report["counts"] = {**run.counts, "dropped": dropped, "guest_reported": adapter.guest_logs}
    report["blocked"] = dict(adapter.refused)
    report["limited"] = {**getattr(run, "limited", {}), **getattr(adapter, "limited", {})}
    if report["limited"]:
        report["limitations"].append("requests_limited: some bridge requests were refused by inspection's own size "
                                     "or queue limits, so the Space may have behaved differently than in Desktop")
    report["denied"] = dict(adapter.denied)
    report["served"] = dict(adapter.served)
    report["network"] = {"blocked": run.network_blocked, "attempts": run.network}
    if run.events:
        report["sandbox_events"] = run.events[:MAX_ENTRIES]
    if run.host_notices:
        report["host_notices"] = [{"text": text, "count": count} for text, count in run.host_notices.items()]


def _finish_visual(report, options):
    visual = report["visual"]
    cleanup = report.get("cleanup")
    code = None
    if report["outcome"] == "timed_out":
        code = "route_timeout"
    elif report["outcome"] not in ("loaded", "loaded_with_errors", "rendered_unconfirmed"):
        code = ((report.get("error") or report.get("unavailable") or {}).get("code")
                or report["readiness"].get("reason", "route_failed"))
    elif visual["status"] != "complete":
        code = "route_failed"
    elif report.get("limited"):
        code = "inspection_limit"
    elif cleanup and not all(cleanup.values()):
        code = "cleanup_incomplete"
    elif len(json.dumps(report).encode("utf-8")) > VISUAL_OUTPUT_BYTES:
        code = "output_limit"
    if code:
        visual["status"] = "incomplete" if code == "route_timeout" else "failed"
        visual["error"] = {"code": code, "message": "Visual evidence is incomplete; no images returned"}
        first = True
        for route in visual["routes"]:
            route["screenshot"] = None
            if route["status"] != "complete":
                error = visual["error"] if first else {"code": "route_not_run", "message": "An earlier route failed"}
                route.update(status=visual["status"] if first else "incomplete", error=error)
                first = False
        if report["outcome"] in ("loaded", "loaded_with_errors", "rendered_unconfirmed"):
            report["outcome"] = "failed"
    elif options["screenshot"]:
        report["limitations"] = [item for item in report["limitations"] if not item.startswith("no_pixels_captured:")]
        report["limitations"].append("pixels_are_unredacted: screenshots contain this Space's rendered content; share only with authority")

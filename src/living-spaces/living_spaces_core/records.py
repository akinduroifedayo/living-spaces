"""Authoritative records with optimistic concurrency and an ordered change cursor."""
import hashlib
import json
import secrets

from . import db, limits
from .errors import CODES, SpacesError

CODES["cursor_expired"] = 409


def _record(row):
    return {key: json.loads(row[key]) if key in ("data", "source", "source_meta") and row[key] is not None
            else row[key] for key in row.keys() if key != "space"}


def _row(conn, sid, collection, rid):
    return conn.execute("SELECT * FROM records WHERE space=? AND collection=? AND id=?",
                        (sid, collection, rid)).fetchone()


def _ids(collection, rid):
    limits.identifier(collection, "collection")
    limits.identifier(rid, "record")


def _seq(conn, sid):
    return conn.execute("SELECT coalesce(max(seq),0) FROM changes WHERE space=?", (sid,)).fetchone()[0]


def _next_rev(conn, sid, collection, rid):
    return conn.execute("SELECT coalesce(max(rev),0)+1 FROM changes WHERE space=? AND collection=? AND record_id=?",
                        (sid, collection, rid)).fetchone()[0]


def _change(conn, sid, collection, rid, op, rev, actor, at):
    conn.execute("INSERT INTO changes(space,collection,record_id,op,rev,actor,at) VALUES(?,?,?,?,?,?,?)",
                 (sid, collection, rid, op, rev, actor, at))


def _capacity(conn, sid):
    count = conn.execute("SELECT count(*) FROM records WHERE space=?", (sid,)).fetchone()[0]
    limits.check(count + 1, limits.RECORDS, "records")


def _concurrency(row, base_rev):
    if base_rev is not None:
        limits.integer(base_rev, "base_rev")
    if (row is None and base_rev not in (None, 0)) or (row is not None and base_rev != row["rev"]):
        raise SpacesError("conflict", "Record changed; read current before retrying",
                          current=_record(row) if row else None)


def _put(conn, sid, collection, rid, data, *, actor, base_rev=None, merge=True):
    rid = rid if rid is not None else "r_" + secrets.token_hex(6)
    _ids(collection, rid)
    limits.object_json(data, limits.DATA_BYTES, "record data")
    limits.text(actor, "actor")
    if type(merge) is not bool:
        raise SpacesError("invalid", "merge must be a boolean")
    row = _row(conn, sid, collection, rid)
    _concurrency(row, base_rev)
    merged = {**json.loads(row["data"]), **data} if row and merge else data
    encoded = limits.object_json(merged, limits.DATA_BYTES, "record data")
    at, rev = db.now(), _next_rev(conn, sid, collection, rid)
    if row:
        conn.execute("UPDATE records SET data=?,rev=?,updated_at=?,updated_by=? WHERE space=? AND collection=? AND id=?",
                     (encoded, rev, at, actor, sid, collection, rid))
    else:
        _capacity(conn, sid)
        conn.execute("INSERT INTO records(space,collection,id,data,rev,created_at,updated_at,updated_by) VALUES(?,?,?,?,?,?,?,?)",
                     (sid, collection, rid, encoded, rev, at, at, actor))
    _change(conn, sid, collection, rid, "put", rev, actor, at)
    return _record(_row(conn, sid, collection, rid))


def put(sid, collection, rid, data, *, actor, base_rev=None, merge=True):
    with db.write() as conn:
        db.space(conn, sid, writable=True)
        return _put(conn, sid, collection, rid, data, actor=actor, base_rev=base_rev, merge=merge)


def _delete(conn, sid, collection, rid, *, actor, base_rev=None):
    _ids(collection, rid)
    limits.text(actor, "actor")
    row = _row(conn, sid, collection, rid)
    if row is None:
        raise SpacesError("not_found", "Record not found")
    _concurrency(row, base_rev)
    rev = _next_rev(conn, sid, collection, rid)
    conn.execute("DELETE FROM records WHERE space=? AND collection=? AND id=?", (sid, collection, rid))
    _change(conn, sid, collection, rid, "delete", rev, actor, db.now())
    return {"deleted": True}


def delete(sid, collection, rid, *, actor, base_rev=None):
    with db.write() as conn:
        db.space(conn, sid, writable=True)
        return _delete(conn, sid, collection, rid, actor=actor, base_rev=base_rev)


def get(sid, collection, rid):
    _ids(collection, rid)
    with db.read() as conn:
        db.space(conn, sid)
        row = _row(conn, sid, collection, rid)
        if row is None:
            raise SpacesError("not_found", "Record not found")
        return _record(row)


def _field(record, name):
    value = record["data"].get(name)
    return value if value is not None else (record["source"] or {}).get(name)


def _json_equal(left, right):
    pairs = [(left, right)]
    while pairs:
        a, b = pairs.pop()
        if a is b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            pairs.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                return False
            pairs.extend(zip(a, b))
        elif isinstance(a, bool) or isinstance(b, bool) or a != b:
            return False
    return True


def _matches(record, where):
    return not where or all(_json_equal(_field(record, key), value) for key, value in where.items())


def _query_args(collection, where, order, limit, offset):
    limits.identifier(collection, "collection")
    limits.integer(limit, "limit")
    limits.integer(offset, "offset")
    if where is not None:
        limits.object_json(where)
    if order is not None:
        limits.text(order, "order")


def _select(rows, *, where=None, order=None, limit=500, offset=0):
    """Filter, order and page one collection's records (sorted by id). Shared by live and snapshot reads."""
    rows = [row for row in rows if _matches(row, where)]
    def sort_key(record):
        value = _field(record, order.lstrip("-")) if order else None
        if value is None:
            value = record["updated_at"]
        if isinstance(value, (int, float)):
            return (0, value, record["id"])
        return (1, value if isinstance(value, str) else limits.dumps(value), record["id"])
    rows.sort(key=sort_key, reverse=bool(order and order.startswith("-")))
    return rows[offset:offset + limit], len(rows)


class _Query:
    """Validated query options and the shared live/passive page contract. Cursors are untrusted hints."""

    def __init__(self, collection, *, where=None, order=None, limit=500, offset=0, page=False, cursor=None):
        _query_args(collection, where, order, limit, offset)
        if type(page) is not bool:
            raise SpacesError("invalid", "page must be a boolean")
        if cursor is not None and not page:
            raise SpacesError("invalid", "cursor requires page=true")
        self.where, self.order, self.limit, self.offset = where, order, limit, offset
        self.page = page
        self.cursor = None
        self.fingerprint = None
        if not page:
            return
        if not 1 <= limit <= 500:
            raise SpacesError("invalid", "Page limit must be between 1 and 500")
        try:
            canonical = json.dumps({"collection": collection, "where": where or {}, "order": order,
                                    "limit": limit}, sort_keys=True, ensure_ascii=False,
                                   allow_nan=False, separators=(",", ":"))
            self.fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise SpacesError("invalid", "Expected canonical JSON query options") from exc
        if cursor is None:
            return
        if not isinstance(cursor, dict) or set(cursor) != {"v", "space", "created_at", "seq", "offset", "query"}:
            raise SpacesError("invalid", "Invalid cursor fields")
        limits.object_json(cursor)
        if type(cursor["v"]) is not int or type(cursor["created_at"]) not in (int, float):
            raise SpacesError("invalid", "Invalid cursor stamp")
        limits.identifier(cursor["space"], "space")
        limits.integer(cursor["seq"], "cursor seq")
        limits.integer(cursor["offset"], "cursor offset")
        if cursor["query"] != self.fingerprint:
            raise SpacesError("invalid", "Cursor query options do not match")
        if offset != 0:
            raise SpacesError("invalid", "offset must be zero or omitted with a cursor")
        self.cursor = cursor.copy()

    def result(self, sid, created_at, seq, select):
        """Use a stamp and selector from the same read transaction; expire before selecting any records."""
        offset = self.offset
        if self.cursor is not None:
            cursor = self.cursor
            if cursor["space"] != sid:
                raise SpacesError("invalid", "Cursor belongs to another Space")
            reason = ("version" if cursor["v"] != 1 else
                      "recreated" if cursor["created_at"] != created_at else
                      "changed" if cursor["seq"] != seq else None)
            if reason:
                raise SpacesError("cursor_expired", "Cursor expired; discard prior pages and restart",
                                  restart_required=True, reason=reason)
            offset = cursor["offset"]
        selected, total = select(where=self.where, order=self.order, limit=self.limit, offset=offset)
        result = {"records": selected, "total": total, "seq": seq}
        if self.page:
            next_offset = offset + len(selected)
            has_more = next_offset < total
            result.update(has_more=has_more,
                          next_cursor={"v": 1, "space": sid, "created_at": created_at, "seq": seq,
                                       "offset": next_offset, "query": self.fingerprint} if has_more else None)
        return result


def query(sid, collection, *, where=None, order=None, limit=500, offset=0, page=False, cursor=None):
    """Read one live page. With page=true, unchanged Space incarnation/sequence permits continuation.

    Any same-Space record change expires the next request; a commit after this snapshot affects the next read.
    No rows are retained across requests and there is no wall-clock expiry. A nonzero start enumerates a suffix.
    Ordering keeps data/source null fallback, then updated_at for absent values, with ID ties reversed for '-'.
    """
    request = _Query(collection, where=where, order=order, limit=limit, offset=offset, page=page, cursor=cursor)
    with db.read() as conn:
        space = db.space(conn, sid)
        seq = _seq(conn, sid)

        def select(**options):
            rows = [_record(row) for row in conn.execute(
                "SELECT * FROM records WHERE space=? AND collection=? ORDER BY id", (sid, collection))]
            return _select(rows, **options)

        return request.result(sid, space["created_at"], seq, select)


def _batch(conn, sid, ops, *, actor):
    if not isinstance(ops, list):
        raise SpacesError("invalid", "ops must be an array")
    limits.check(len(ops), limits.BATCH_OPS, "batch ops")
    results = []
    for index, op in enumerate(ops):
        try:
            limits.object_json(op)
            kind = op.get("op")
            allowed = {"op", "collection", "id", "base_rev", "space"}
            if kind == "put":
                allowed |= {"data", "merge"}
            if kind not in ("put", "delete") or set(op) - allowed:
                raise SpacesError("invalid", "Invalid batch operation")
            if "collection" not in op or (kind == "put" and "data" not in op) or (kind == "delete" and "id" not in op):
                raise SpacesError("invalid", "Missing batch operation fields")
            args = {key: value for key, value in op.items() if key not in ("op", "space")}
            args["rid"] = args.pop("id", None)
            results.append((_put if kind == "put" else _delete)(conn, sid, actor=actor, **args))
        except SpacesError as exc:
            raise SpacesError(exc.code, exc.message, **{**exc.extra, "op_index": index}) from exc
    return {"results": results, "seq": _seq(conn, sid)}


def batch(sid, ops, *, actor):
    with db.write() as conn:
        db.space(conn, sid, writable=True)
        return _batch(conn, sid, ops, actor=actor)


def _upsert_source(conn, sid, collection, rid, source, source_meta, *, actor):
    _ids(collection, rid)
    encoded = limits.object_json(source, limits.SOURCE_BYTES, "record source")
    meta = limits.object_json(source_meta, limits.SOURCE_BYTES, "source metadata")
    limits.text(actor, "actor")
    row = _row(conn, sid, collection, rid)
    if row and _json_equal(json.loads(row["source"] or "null"), source):
        previous_meta = json.loads(row["source_meta"] or "{}")
        stable_meta = {key: value for key, value in source_meta.items() if key != "fetched_at"}
        previous_stable = {key: value for key, value in previous_meta.items() if key != "fetched_at"}
        # Fetch timestamps alone do not turn an unchanged source into a record edit.
        if _json_equal(stable_meta, previous_stable):
            return "unchanged"
    at, rev = db.now(), _next_rev(conn, sid, collection, rid)
    if row:
        conn.execute("UPDATE records SET source=?,source_meta=?,rev=?,updated_at=?,updated_by=? WHERE space=? AND collection=? AND id=?",
                     (encoded, meta, rev, at, actor, sid, collection, rid))
    else:
        _capacity(conn, sid)
        conn.execute("INSERT INTO records(space,collection,id,source,source_meta,rev,created_at,updated_at,updated_by) VALUES(?,?,?,?,?,?,?,?,?)",
                     (sid, collection, rid, encoded, meta, rev, at, at, actor))
    _change(conn, sid, collection, rid, "source", rev, actor, at)
    return "updated" if row else "added"


def upsert_source(sid, collection, rid, source, source_meta, *, actor):
    with db.write() as conn:
        db.space(conn, sid, writable=True)
        return _upsert_source(conn, sid, collection, rid, source, source_meta, actor=actor)


def upsert_sources(sid, collection, entries, *, actor):
    from . import grants

    if not isinstance(entries, list):
        raise SpacesError("invalid", "entries must be an array")
    feed_source = bool(entries) and all(
        isinstance(entry, (tuple, list)) and len(entry) == 3
        and isinstance(entry[2], dict) and entry[2].get("handler") == "feed"
        for entry in entries
    )
    limits.check(len(entries), limits.FEED_ENTRIES if feed_source else limits.BATCH_OPS, "source entries")
    limits.identifier(collection, "collection")
    limits.text(actor, "actor")
    counts = {"added": 0, "updated": 0, "unchanged": 0}
    with db.write() as conn:
        db.space(conn, sid, writable=True)
        feed = False
        for entry in entries:
            if not isinstance(entry, (tuple, list)) or len(entry) != 3:
                raise SpacesError("invalid", "Source entries must contain id, source and metadata")
            rid, source, source_meta = entry
            result = _upsert_source(conn, sid, collection, rid, source, source_meta, actor=actor)
            counts[result] += 1
            feed = feed or source_meta.get("handler") == "feed"
        # The write lock keeps revocation from racing this check and the commit.
        if feed and not grants._check(conn, sid, "net"):
            raise SpacesError("not_granted", "Internet access is off", capability="net")
    return counts


def changes_since(sid, seq, limit=500):
    limits.integer(seq, "seq")
    limits.integer(limit, "limit", minimum=1)
    with db.read() as conn:
        db.space(conn, sid)
        rows = [dict(row) for row in conn.execute(
            "SELECT seq,collection,record_id AS id,op,rev,actor,at FROM changes WHERE space=? AND seq>? ORDER BY seq LIMIT ?",
            (sid, seq, limit))]
        return {"seq": rows[-1]["seq"] if rows else max(seq, _seq(conn, sid)), "changes": rows}


def _recovery_point(conn, sid, reason):
    space = db.space(conn, sid)
    limits.text(reason, "reason")
    snapshot = [_record(row) for row in conn.execute("SELECT * FROM records WHERE space=? ORDER BY collection,id", (sid,))]
    return conn.execute("INSERT INTO recovery_points(space,reason,data_version,head_rev,snapshot,created_at) VALUES(?,?,?,?,?,?)",
                        (sid, reason, space["data_version"], space["head_rev"], limits.dumps(snapshot), db.now())).lastrowid


def create_recovery_point(sid, reason):
    with db.write() as conn:
        return _recovery_point(conn, sid, reason)


def list_recovery_points(sid):
    with db.read() as conn:
        db.space(conn, sid)
        return [dict(row) for row in conn.execute(
            "SELECT id,space,reason,data_version,head_rev,created_at FROM recovery_points WHERE space=? ORDER BY id DESC", (sid,))]


def restore_recovery_point(sid, id, *, actor):
    limits.integer(id, "recovery point id", minimum=1)
    limits.text(actor, "actor")
    with db.write() as conn:
        space = db.space(conn, sid, writable=True)
        point = conn.execute("SELECT * FROM recovery_points WHERE space=? AND id=?", (sid, id)).fetchone()
        if point is None:
            raise SpacesError("not_found", "Recovery point not found")
        if point["data_version"] != space["data_version"]:
            raise SpacesError("incompatible", "Recovery point has a different data version",
                              from_version=space["data_version"], to_version=point["data_version"])
        fresh = _recovery_point(conn, sid, "Before recovery point restore")
        snapshot = json.loads(point["snapshot"])
        old = {(row["collection"], row["id"]): row for row in conn.execute("SELECT * FROM records WHERE space=?", (sid,))}
        target = {(item["collection"], item["id"]) for item in snapshot}
        for (collection, rid), row in old.items():
            if (collection, rid) not in target:
                _delete(conn, sid, collection, rid, actor=actor, base_rev=row["rev"])
        for item in snapshot:
            collection, rid = item["collection"], item["id"]
            rev, at = _next_rev(conn, sid, collection, rid), db.now()
            conn.execute("INSERT OR REPLACE INTO records(space,collection,id,data,source,source_meta,rev,created_at,updated_at,updated_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (sid, collection, rid, limits.dumps(item["data"]),
                          limits.dumps(item["source"]) if item["source"] is not None else None,
                          limits.dumps(item["source_meta"]) if item["source_meta"] is not None else None,
                          rev, item["created_at"], at, actor))
            _change(conn, sid, collection, rid, "put", rev, actor, at)
        return {"restored": id, "recovery_point": fresh, "records": len(snapshot), "seq": _seq(conn, sid)}

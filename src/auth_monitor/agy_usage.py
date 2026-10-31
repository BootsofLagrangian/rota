"""Read Antigravity CLI usage without dependencies or loading prompt blobs.

Antigravity keeps one SQLite database per conversation under ~/.gemini/antigravity-cli/conversations/. The step
metadata and generator metadata blobs are protobuf; the wire layout (ModelUsageStats at steps.metadata field 9:
2=input, 3=output, 5=cache read, 9=thinking; model name at gen_metadata field 1.19; step created_at at field 1) was
reverse-engineered with Codex (gpt-6-astra) on 2026-10-18 against this machine's databases and cross-checked with the
brain/<conversation>/transcript.jsonl copies. Only token counters, model ids and timestamps are read.

input_tokens is the recorded ModelUsageStats.input_tokens (uncached input in
validated Gemini records); cached_tokens is cache_read_tokens. output_tokens
already includes thinking_tokens. Missing protobuf scalar counters default to 0.
Model names come from the generator's observed field 19; unknown names are
reported as codeium-model-<enum>, never guessed. See NOTES.md for scope.

Use on idle databases or consistent SQLite snapshots. Normal mode=ro is tried
first. If SQLite cannot open a journal on a read-only directory, an immutable
mode=ro connection is allowed only when no WAL/rollback journal exists.
"""

from __future__ import annotations

import io
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path


class WireError(ValueError):
    pass


def _varint(stream, end):
    value = 0
    for shift in range(0, 70, 7):
        if stream.tell() >= end:
            raise WireError("Truncated varint")
        b = stream.read(1)[0]
        value |= (b & 127) << shift
        if b < 128:
            return value
    raise WireError("Oversized varint")


def _fields(stream, start, end):
    """Yield scalar values or (offset, size) spans; skip unknown payloads."""
    pos = start
    while pos < end:
        stream.seek(pos)
        tag = _varint(stream, end)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise WireError("Invalid field number")
        if wire == 0:
            value = _varint(stream, end)
        elif wire in (1, 2, 5):
            size = _varint(stream, end) if wire == 2 else (8 if wire == 1 else 4)
            offset = stream.tell()
            if size > end - offset:
                raise WireError("Truncated field")
            value = (offset, size)
            stream.seek(offset + size)
        else:
            raise WireError("Unsupported protobuf wire type")
        pos = stream.tell()
        yield number, wire, value


def _read(stream, span, limit=1048576):
    offset, size = span
    if size > limit:
        raise WireError("Unexpectedly large metadata field")
    stream.seek(offset)
    result = stream.read(size)
    if len(result) != size:
        raise WireError("Truncated metadata")
    return result


def _decode(data):
    stream = io.BytesIO(data)
    return {n: v if w == 0 else _read(stream, v) for n, w, v in _fields(stream, 0, len(data)) if w in (0, 2)}


def _timestamp(metadata):
    if 1 not in metadata:
        raise WireError("Usage step has no created_at timestamp")
    stamp = _decode(metadata[1])
    seconds, nanos = stamp.get(1, 0), stamp.get(2, 0)
    if not 0 <= nanos < 1000000000 or not 946684800 <= seconds < 4102444800:
        raise WireError("Timestamp outside supported range (2000–2100)")
    return seconds + nanos / 1e9


def _generators(connection):
    # blobopen() skips the potentially ~90 MB system/message prompt payloads.
    for (rowid,) in connection.execute("SELECT rowid FROM gen_metadata ORDER BY idx"):
        with connection.blobopen("gen_metadata", "data", rowid, readonly=True) as blob:
            indices, model, usage = [], "", None
            for n, w, value in _fields(blob, 0, len(blob)):
                if n == 2 and w == 0:
                    indices.append(value)
                elif n == 2 and w == 2:
                    packed = io.BytesIO(_read(blob, value))
                    end = len(packed.getbuffer())
                    while packed.tell() < end:
                        indices.append(_varint(packed, end))
                elif n == 1 and w == 2:
                    offset, size = value
                    for cn, cw, cv in _fields(blob, offset, offset + size):
                        if cn == 4 and cw == 2:
                            usage = _read(blob, cv)
                        elif cn == 19 and cw == 2:
                            candidate = _read(blob, cv, limit=1024).decode("utf-8")
                            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", candidate):
                                model = candidate
            yield indices, model, usage


def _connect(path):
    uri = path.as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as exc:
        connection.close()
        if "unable to open database file" not in str(exc) or any(
            Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")
        ):
            raise
        connection = sqlite3.connect(uri + "&immutable=1", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _record(metadata, usage, model):
    counters = _decode(usage)
    return {
        "ts": _timestamp(metadata),
        "model": model or f"codeium-model-{counters.get(1, metadata.get(11, 0))}",
        "input_tokens": counters.get(2, 0),
        "output_tokens": counters.get(3, 0),
        "cached_tokens": counters.get(5, 0),
        "thinking_tokens": counters.get(9, 0),
    }


def iter_usage(db_path) -> Iterator[dict]:
    """Yield usage records in step order, once per recorded generator request.

    No conversation content is read from steps.step_payload. Generator usage
    is associated with its declared step_indices, preferably the step holding
    the identical ModelUsageStats. Steps without generator metadata still
    yield records, with an explicit enum-based unknown model name.
    """
    connection = _connect(Path(db_path).expanduser().resolve())
    try:
        # Only small metadata, not message/tool output payloads, is materialized.
        steps = {
            idx: _decode(data)
            for idx, data in connection.execute("SELECT idx, metadata FROM steps ORDER BY idx")
            if data
        }
        covered, models, records = set(), {}, []
        for indices, model, usage in _generators(connection):
            for idx in indices:
                if model:
                    models[idx] = model
            if usage is None:
                continue
            candidates = [idx for idx in indices if idx in steps]
            matching = [idx for idx in candidates if steps[idx].get(9) == usage]
            if not candidates:
                counters = _decode(usage)
                if not indices and not any(counters.get(n, 0) for n in (2, 3, 4, 5, 9, 10)):
                    # Observed unstarted generators persist only a model enum.
                    continue
                raise WireError("Generator usage has no associated persisted step")
            if not matching and any(9 in steps[i] for i in candidates):
                raise WireError("Generator and step usage disagree; refusing double counting")
            if covered.intersection(matching):
                raise WireError("Multiple generators reference the same usage step")
            idx = (matching or candidates)[0]
            records.append((idx, _record(steps[idx], usage, model)))
            covered.update(matching)
        for idx, metadata in steps.items():
            if 9 in metadata and idx not in covered:
                records.append((idx, _record(metadata, metadata[9], models.get(idx, ""))))
        for _, record in sorted(records, key=lambda pair: pair[0]):
            yield record
    finally:
        connection.close()


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path")
    args = parser.parse_args()
    for record in iter_usage(args.db_path):
        print(json.dumps(record, sort_keys=True))

"""Durable local queue for completed QSOs while SQLite is unavailable."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from threading import Lock

from . import repository, session_scope
from ..util.atomicfile import atomic_write_with_backup

log = logging.getLogger(__name__)
_file_lock = Lock()


def to_jsonable(fields: dict) -> dict:
    return {key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in fields.items()}


def from_jsonable(record: dict) -> dict:
    fields = dict(record)
    for key in ("qso_start", "qso_end"):
        if isinstance(fields.get(key), str):
            fields[key] = datetime.fromisoformat(fields[key])
    return fields


def append(path: Path, fields: dict) -> None:
    line = json.dumps(to_jsonable(fields)).encode("utf-8")
    with _file_lock:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a+b") as fh:
            os.fchmod(fh.fileno(), 0o600)
            if fh.seek(0, os.SEEK_END):
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
            fh.write(line + b"\n")
            fh.flush()
            os.fsync(fh.fileno())


def _snapshot(path: Path) -> bytes:
    with _file_lock:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return b""


def _compact(path: Path, snapshot: bytes, remaining: list[bytes]) -> None:
    # Preserve anything appended after the snapshot, including when replay
    # was paused on a database write and the event loop accepted another QSO.
    with _file_lock:
        current = path.read_bytes()
        if not current.startswith(snapshot):
            log.warning("QSO-Notdatei wurde waehrend des Nachtrags von aussen geaendert")
            return
        pending = b"".join(remaining) + current[len(snapshot):]
        if not pending.strip():
            path.unlink()
        elif pending != current:
            atomic_write_with_backup(path, pending)


async def replay(path: Path) -> int:
    snapshot = await asyncio.to_thread(_snapshot, path)
    if not snapshot:
        return 0
    remaining: list[bytes] = []
    inserted = 0
    for line in snapshot.splitlines(keepends=True):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("QSO record must be an object")
            async with session_scope() as session:
                new_row = await repository.replay_spilled_qso(session, **from_jsonable(record))
            inserted += int(new_row)
        except Exception:
            # Even an incomplete record may contain enough data to recover manually.
            remaining.append(line)
    await asyncio.to_thread(_compact, path, snapshot, remaining)
    if inserted:
        log.info("QSO-Spill: %d QSO(s) nachgetragen", inserted)
    return inserted

"""Atomic file writes, canonical hashing, file locks, and dotted-ref resolution."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import socket
import time
from pathlib import Path
from typing import Any


def atomic_write(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{time.monotonic_ns()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    return target


def atomic_write_json(path: str | Path, obj: Any) -> Path:
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    return atomic_write(path, text)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def strip_volatile_fields(data: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(data)
    meta = cleaned.get("meta")
    if isinstance(meta, dict):
        meta.pop("generated_at", None)
        meta.pop("content_hash", None)
        prov = meta.get("provenance")
        if isinstance(prov, dict):
            for entry in prov.values():
                if isinstance(entry, dict):
                    entry.pop("fetched_at", None)
                    entry.pop("latency_ms", None)
                    sub = entry.get("sub_sources")
                    if isinstance(sub, dict):
                        for sub_entry in sub.values():
                            if isinstance(sub_entry, dict):
                                sub_entry.pop("fetched_at", None)
                                sub_entry.pop("latency_ms", None)
    # news_rank.generated_at is wall-clock; exclude it so two identical runs hash equal.
    news_rank = cleaned.get("news_rank")
    if isinstance(news_rank, dict):
        news_rank.pop("generated_at", None)
    return cleaned


def compute_data_hash(data: dict[str, Any]) -> str:
    digest = hashlib.sha256(canonical_json(strip_volatile_fields(data)).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == 259)  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class LockBusyError(RuntimeError):
    """Raised when an active lock is already held."""


class FileLock:
    """Atomic PID-aware file lock with stale-lock reclamation."""

    def __init__(self, lock_path: str | Path, stale_seconds: int = 1800) -> None:
        self.lock_path = Path(lock_path)
        self.stale_seconds = stale_seconds
        self.acquired = False
        self.reclaimed_stale = False

    def acquire(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._try_reclaim_stale():
                    continue
                raise LockBusyError(f"lock is held: {self.lock_path}")
            payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "started_at": time.time(),
                },
                ensure_ascii=False,
                allow_nan=False,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
            self.acquired = True
            return self
        raise LockBusyError(f"lock is held: {self.lock_path}")

    def _try_reclaim_stale(self) -> bool:
        try:
            raw = self.lock_path.read_text(encoding="utf-8")
            meta = json.loads(raw)
        except FileNotFoundError:
            return True
        except Exception:
            age = time.time() - self.lock_path.stat().st_mtime
            if age > self.stale_seconds:
                self.lock_path.unlink(missing_ok=True)
                self.reclaimed_stale = True
                return True
            return False

        started_at = float(meta.get("started_at", 0) or 0)
        pid = int(meta.get("pid", 0) or 0)
        host = str(meta.get("host", ""))
        age = time.time() - started_at if started_at else self.stale_seconds + 1
        same_host = host == socket.gethostname()
        if age > self.stale_seconds and (not same_host or not _pid_alive(pid)):
            self.lock_path.unlink(missing_ok=True)
            self.reclaimed_stale = True
            return True
        return False

    def release(self) -> None:
        if self.acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            finally:
                self.acquired = False

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


_TOKEN_RE = re.compile(r"([^[.\]]+)|\[([^\]]*)\]")


def resolve_ref(data: Any, ref: str) -> tuple[bool, Any]:
    """Resolve dotted/bracket ref paths like 'a.b[0].c' or 'us.indices[SOX].chg_pct'.

    Strict grammar: segments separated by single dots, brackets immediately after
    a segment, non-empty bracket selectors, ASCII integer indices. Malformed refs
    return ``(False, None)`` and never raise.
    """
    if not ref or not isinstance(ref, str):
        return False, None
    try:
        matches = list(_TOKEN_RE.finditer(ref))
        if not matches or matches[0].start() != 0:
            return False, None
        cur = data
        for i, match in enumerate(matches):
            start, end = match.span()
            if i == 0:
                if start != 0:
                    return False, None
            else:
                prev_end = matches[i - 1].end()
                if match.group(1) is not None:
                    if ref[prev_end:start] != ".":
                        return False, None
                elif start != prev_end:
                    return False, None
            key, bracket = match.group(1), match.group(2)
            if key is not None:
                if not isinstance(cur, dict) or key not in cur:
                    return False, None
                cur = cur[key]
            else:
                if not bracket or not isinstance(cur, list):
                    return False, None
                if bracket.isascii() and bracket.isdigit():
                    idx = int(bracket)
                    if idx >= len(cur):
                        return False, None
                    cur = cur[idx]
                elif "=" in bracket:
                    field, expected = bracket.split("=", 1)
                    if not field:
                        return False, None
                    found = None
                    for item in cur:
                        if isinstance(item, dict) and str(item.get(field)) == expected:
                            found = item
                            break
                    if found is None:
                        return False, None
                    cur = found
                else:
                    found = None
                    for item in cur:
                        if isinstance(item, dict) and str(item.get("code")) == bracket:
                            found = item
                            break
                    if found is None:
                        return False, None
                    cur = found
        if matches[-1].end() != len(ref):
            return False, None
        return True, cur
    except Exception:
        return False, None

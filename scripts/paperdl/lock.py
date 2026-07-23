from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Optional

from .util import utc_now


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class WorkspaceLock:
    def __init__(self, workspace: Path, operation: str, force_stale: bool = False) -> None:
        self.path = workspace / "run.lock"
        self.operation = operation
        self.force_stale = force_stale
        self.acquired = False

    def acquire(self) -> None:
        payload = {"pid": os.getpid(), "host": socket.gethostname(), "operation": self.operation, "created_at": utc_now()}
        try:
            descriptor = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                existing = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
            same_host = existing.get("host") == socket.gethostname()
            active = same_host and _pid_running(int(existing.get("pid") or 0))
            if active or not self.force_stale:
                raise RuntimeError("Workspace is locked by pid=%s operation=%s. Use --force-stale-lock only after verifying that process is gone." % (existing.get("pid", "?"), existing.get("operation", "?")))
            self.path.unlink(missing_ok=True)
            descriptor = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        self.acquired = True

    def release(self) -> None:
        if self.acquired:
            try:
                existing = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
            if int(existing.get("pid") or -1) == os.getpid():
                self.path.unlink(missing_ok=True)
            self.acquired = False

    def __enter__(self) -> "WorkspaceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()

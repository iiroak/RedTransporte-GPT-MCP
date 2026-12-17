# Generated from AdminWeb-GPT-MCP kit/python/admin_kit.py sha256:0f8d14f5bf2621c1. Do not edit.
"""Shared runtime for the internal admin API of iroak MCP services.

Source of truth: AdminWeb-GPT-MCP/kit/python/admin_kit.py. Each MCP repository
keeps an identical copy (``<package>/admin_kit.py``) written by
``kit/sync.py``; never edit a copy by hand.

It provides what every service needs and used to re-implement differently:

* ``SecretStore``: encrypted secrets and plain settings. Deleting a value removes
  the override so the service falls back to its environment/default value.
* ``install_logging`` / ``read_logs``: an in-memory ring buffer plus a rotating
  JSON-lines file under the data directory, so ``/logs`` has real content and
  survives a restart. Secrets are redacted before anything is stored.
* ``schedule_restart``: answer the request, then terminate the process cleanly.
  The container restart policy (``unless-stopped``) starts it again with the
  same image and environment, which applies configuration read at startup.
* ``pending_restart``: whether configuration changed after the process started.
* ``read_json_object``: request body parsing that never raises a non-JSON 500.
"""

from __future__ import annotations

import collections
import json
import logging
import logging.handlers
import os
import re
import signal
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

KIT_VERSION = "1.0.0"
BOOT_TIME = datetime.now(UTC).isoformat(timespec="seconds")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- store


class SecretStoreError(RuntimeError):
    pass


class SecretStore:
    """Encrypted secrets and plain settings stored next to the service.

    The API is the one every MCP already used, so this is a drop-in
    replacement for the per-repository ``secret_store.py`` copies.
    """

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.chmod(0o700)
        except OSError:
            pass
        self.db_path = self.directory / "state.db"
        self.key_path = self.directory / "key"
        self._fernet = Fernet(self._load_key())
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS secrets ("
                "name TEXT PRIMARY KEY, value BLOB NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                "name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.commit()
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=10)

    def _load_key(self) -> bytes:
        if self.key_path.exists():
            value = self.key_path.read_bytes().strip()
            try:
                Fernet(value)
            except (TypeError, ValueError) as exc:
                raise SecretStoreError("clave local inválida") from exc
            try:
                self.key_path.chmod(0o600)
            except OSError:
                pass
            return value
        value = Fernet.generate_key()
        self.key_path.write_bytes(value)
        self.key_path.chmod(0o600)
        return value

    def _touch(self, db: sqlite3.Connection) -> None:
        db.execute(
            "INSERT INTO meta(name,value) VALUES('last_change',?) "
            "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
            (_now(),),
        )

    # secrets -----------------------------------------------------------------

    def set_secret(self, name: str, value: str) -> None:
        if value == "":
            # An empty secret is never a useful override: it would shadow the
            # environment value. Treat it as "remove the override".
            self.delete_secret(name)
            return
        encrypted = self._fernet.encrypt(value.encode())
        with self._db() as db:
            db.execute(
                "INSERT INTO secrets(name,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (name, encrypted, _now()),
            )
            self._touch(db)
            db.commit()

    def get_secret(self, name: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT value FROM secrets WHERE name=?", (name,)).fetchone()
        if not row:
            return None
        try:
            value = self._fernet.decrypt(bytes(row[0])).decode()
        except (InvalidToken, UnicodeDecodeError) as exc:
            raise SecretStoreError("no se pudo descifrar un secreto local") from exc
        # Legacy rows written as "" by older code mean "no override".
        return value or None

    def secret_status(self, name: str) -> dict[str, object]:
        with self._db() as db:
            row = db.execute(
                "SELECT updated_at,value FROM secrets WHERE name=?", (name,)
            ).fetchone()
        if not row:
            return {"configured": False, "updated_at": None, "source": None}
        try:
            configured = bool(self._fernet.decrypt(bytes(row[1])))
        except InvalidToken as exc:
            raise SecretStoreError("no se pudo descifrar un secreto local") from exc
        return {
            "configured": configured,
            "updated_at": row[0] if configured else None,
            "source": "store" if configured else None,
        }

    def delete_secret(self, name: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM secrets WHERE name=?", (name,))
            self._touch(db)
            db.commit()

    # settings ----------------------------------------------------------------

    def set_setting(self, name: str, value: str) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO settings(name,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (name, value, _now()),
            )
            self._touch(db)
            db.commit()

    def get_setting(self, name: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return str(row[0]) if row else None

    def delete_setting(self, name: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM settings WHERE name=?", (name,))
            self._touch(db)
            db.commit()

    # change tracking ---------------------------------------------------------

    def last_change(self) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT value FROM meta WHERE name='last_change'").fetchone()
        return str(row[0]) if row else None


def secret_status(store: SecretStore | None, name: str, env_value: str) -> dict[str, object]:
    """Status of a secret as the service will use it after its next start."""

    if store is not None:
        status = store.secret_status(name)
        if status["configured"]:
            return status
    return {
        "configured": bool(env_value),
        "updated_at": None,
        "source": "env" if env_value else None,
    }


def pending_restart(store: SecretStore | None) -> bool:
    """True when stored configuration changed after this process started."""

    if store is None:
        return False
    try:
        changed = store.last_change()
    except sqlite3.Error:
        return False
    return bool(changed and changed > BOOT_TIME)


# ---------------------------------------------------------------------- requests


async def read_json_object(request: Any) -> dict[str, Any]:
    """Parse a request body as a JSON object; raise ValueError otherwise."""

    body = await request.body()
    if not body:
        return {}
    try:
        value = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("JSON inválido") from exc
    if not isinstance(value, dict):
        raise ValueError("el payload debe ser un objeto JSON")
    return value


# ----------------------------------------------------------------------- restart

_restart_lock = threading.Lock()
_restart_scheduled = False


def schedule_restart(delay: float = 1.0, reason: str = "admin") -> dict[str, Any]:
    """Stop this process shortly after the current response is sent.

    The container's restart policy starts it again. A hard exit follows if a
    graceful shutdown does not finish in time.
    """

    global _restart_scheduled
    with _restart_lock:
        if _restart_scheduled:
            return {"state": "restarting", "restart_scheduled": True, "requires_restart": False}
        _restart_scheduled = True
    logging.getLogger("admin_kit").warning("reinicio solicitado (%s)", reason)

    def hard_exit() -> None:
        os._exit(0)

    def terminate() -> None:
        if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("ADMIN_KIT_TEST_RESTART"):
            # Never kill a test runner that exercises the restart action.
            return
        killer = threading.Timer(20.0, hard_exit)
        killer.daemon = True
        killer.start()
        os.kill(os.getpid(), signal.SIGTERM)

    timer = threading.Timer(delay, terminate)
    timer.daemon = True
    timer.start()
    return {
        "state": "restarting",
        "restart_scheduled": True,
        "requires_restart": False,
        "message": "El servicio se reiniciará en unos segundos para aplicar la configuración.",
    }


# -------------------------------------------------------------------------- logs

_REDACTIONS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redactado]"),
    (
        re.compile(
            r"(?i)((?:token|secret|password|passwd|cookie|authorization|api[_-]?key|client_secret)"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}]{4,}"
        ),
        r"\1[redactado]",
    ),
    (re.compile(r"(?i)([?&](?:token|code|access_token|refresh_token|key|state)=)[^&\s\"']+"), r"\1[redactado]"),
]
_NOISE = re.compile(r'"(?:GET|HEAD) [^"]*(?:/health|/internal-admin/)[^"]*"')


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class _Handler(logging.Handler):
    def __init__(self, buffer: collections.deque, file_handler: logging.Handler | None):
        super().__init__(logging.INFO)
        self.buffer = buffer
        self.file_handler = file_handler

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "_admin_kit_seen", False):
            return
        record._admin_kit_seen = True
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + logging.Formatter().formatException(record.exc_info)
            if record.name.startswith("uvicorn.access") and _NOISE.search(message):
                return
            entry = {
                "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name,
                "msg": redact(message)[:4000],
            }
            self.buffer.append(entry)
            if self.file_handler is not None:
                line = logging.makeLogRecord({"msg": json.dumps(entry, ensure_ascii=False)})
                self.file_handler.emit(line)
        except Exception:  # never let logging break the service
            pass


_state: dict[str, Any] = {"handler": None, "file": None}


def install_logging(data_dir: Path | str | None, service: str, capacity: int = 2000) -> None:
    """Capture service logs. Safe to call more than once."""

    if _state["handler"] is None:
        file_handler = None
        log_file = None
        if data_dir:
            log_dir = Path(data_dir) / "logs"
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_dir / f"{service}.log"
                file_handler = logging.handlers.RotatingFileHandler(
                    log_file, maxBytes=512 * 1024, backupCount=3, encoding="utf-8"
                )
                file_handler.setFormatter(logging.Formatter("%(message)s"))
                os.chmod(log_file, 0o600)
            except OSError:
                file_handler = None
                log_file = None
        _state["handler"] = _Handler(collections.deque(maxlen=capacity), file_handler)
        _state["file"] = log_file
    ensure_logging()


def ensure_logging() -> None:
    """(Re)attach the capture handler.

    uvicorn reconfigures its own loggers after the service module is imported,
    so this is also called on every admin request; it is idempotent.
    """

    handler = _state["handler"]
    if handler is None:
        return
    root = logging.getLogger()
    if handler not in root.handlers:
        root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if handler not in logger.handlers:
            logger.addHandler(handler)


def read_logs(limit: int = 100) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    entries: list[dict[str, Any]] = []
    source = "memory"
    log_file: Path | None = _state["file"]
    if log_file is not None:
        files = [log_file.with_name(f"{log_file.name}.{i}") for i in (3, 2, 1)] + [log_file]
        lines: collections.deque = collections.deque(maxlen=limit)
        for path in files:
            try:
                with path.open(encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        lines.append(line)
            except OSError:
                continue
        for line in lines:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        source = "file"
    elif _state["handler"] is not None:
        entries = list(_state["handler"].buffer)[-limit:]
    if _state["handler"] is None:
        return {"lines": [], "entries": [], "source": "none", "message": "captura de logs no instalada"}
    return {
        "lines": [f"{e['ts']} {e['level']:<7} {e['logger']}: {e['msg']}" for e in entries],
        "entries": entries,
        "source": source,
        "boot_time": BOOT_TIME,
    }


def logs_limit(request: Any, default: int = 100) -> int:
    try:
        return int(request.query_params.get("limit", default))
    except (TypeError, ValueError):
        return default

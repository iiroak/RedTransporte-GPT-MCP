# Generated from AdminWeb-GPT-MCP kit/python/admin_kit.py sha256:2534fb2d1ea9610f. Do not edit.
"""Shared runtime for the internal admin API of iroak MCP services.

Source of truth: AdminWeb-GPT-MCP/kit/python/admin_kit.py. Each MCP repository
keeps an identical copy (``<package>/admin_kit.py``) written by
``kit/sync.py``; never edit a copy by hand.

It provides what every service needs and used to re-implement differently:

* ``SecretStore``: encrypted secrets and plain settings. Deleting a value removes
  the override so the service falls back to its environment/default value.
* ``open_store`` / ``MariaDBSecretStore``: the same API on a per-service MariaDB
  database (``ADMIN_KIT_DB_*``), envelope-encrypted with ``ADMIN_KIT_KEK``.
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


class StoreUnavailable(SecretStoreError):
    """The configuration database cannot be reached right now."""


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


# ------------------------------------------------------------- MariaDB store


DB_ENV = {
    "host": "ADMIN_KIT_DB_HOST",
    "port": "ADMIN_KIT_DB_PORT",
    "name": "ADMIN_KIT_DB_NAME",
    "user": "ADMIN_KIT_DB_USER",
    "password": "ADMIN_KIT_DB_PASSWORD",
    "ca": "ADMIN_KIT_DB_CA",
    "kek": "ADMIN_KIT_KEK",
}

_log = logging.getLogger("admin_kit.store")


def _env_value(env: dict[str, str], name: str) -> str:
    """``NAME`` or the content of the file named by ``NAME_FILE``."""

    path = env.get(f"{name}_FILE", "").strip()
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError as exc:
            raise SecretStoreError(f"no se pudo leer {name}_FILE") from exc
    return env.get(name, "")


def _b64decode_key(value: str) -> bytes:
    import base64

    raw = base64.urlsafe_b64decode(value.strip() + "=" * (-len(value.strip()) % 4))
    if len(raw) != 32:
        raise SecretStoreError("ADMIN_KIT_KEK debe ser una clave de 32 bytes en base64")
    return raw


def new_kek() -> str:
    """A fresh key-encryption key, base64url, for ADMIN_KIT_KEK."""

    import base64

    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


class MariaDBSecretStore:
    """Same API as ``SecretStore``, backed by a per-service MariaDB database.

    * Every value (secret or setting) is encrypted with AES-256-GCM under a
      data key (DEK). The DEK is stored in the database wrapped by the
      key-encryption key (KEK) from ``ADMIN_KIT_KEK``, which never reaches the
      database. ``ADMIN_KIT_KEK`` accepts ``new,old,...`` for rotation.
    * The associated data binds each ciphertext to ``service|kind|name``: a row
      copied to another field or service does not decrypt.
    * The local ``SecretStore`` is kept as an encrypted read mirror. When the
      database is unreachable, reads come from it and writes fail loudly.
    * On first use, values from the local store are imported once.
    """

    def __init__(self, directory: Path, service: str, env: dict[str, str] | None = None):
        env = dict(os.environ if env is None else env)
        self.service = service
        self.mirror = SecretStore(directory)
        try:
            import pymysql  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on image
            raise SecretStoreError("falta la dependencia pymysql") from exc
        keks = [k for k in _env_value(env, DB_ENV["kek"]).split(",") if k.strip()]
        if not keks:
            raise SecretStoreError("ADMIN_KIT_KEK no está configurada")
        self._keks = [_b64decode_key(k) for k in keks]
        self._conn_args = {
            "host": env[DB_ENV["host"]],
            "port": int(env.get(DB_ENV["port"], "3306")),
            "user": env[DB_ENV["user"]],
            "password": _env_value(env, DB_ENV["password"]),
            "database": env[DB_ENV["name"]],
            "connect_timeout": 5,
            "read_timeout": 10,
            "write_timeout": 10,
            "autocommit": False,
            "charset": "utf8mb4",
        }
        ca = _env_value(env, DB_ENV["ca"]).strip()
        if ca:
            if "BEGIN CERTIFICATE" in ca:
                ca_path = Path(directory) / "db-ca.pem"
                ca_path.write_text(ca if ca.endswith("\n") else ca + "\n")
                ca_path.chmod(0o600)
                ca = str(ca_path)
            # pymysql ignores ``ssl={...}`` when any ssl_* argument is given.
            self._conn_args["ssl_ca"] = ca
            self._conn_args["ssl_verify_cert"] = True
            # The CA pins the server; the lab reaches it by IP, not by the
            # certificate's hostname.
            self._conn_args["ssl_verify_identity"] = False
        else:
            raise SecretStoreError("ADMIN_KIT_DB_CA es obligatoria: la base exige TLS")
        self._dek: tuple[int, bytes] | None = None
        try:
            self._init_schema()
            # A wrong KEK must stop the service at start, not degrade silently.
            self._run(self._current_dek)
            self._import_mirror()
            self.refresh_mirror()
        except StoreUnavailable as exc:
            # Start from the last known configuration instead of crash-looping.
            _log.warning("MariaDB no disponible al arrancar; se usa el espejo local: %s", exc)

    # plumbing ----------------------------------------------------------------

    def _connect(self):
        import pymysql

        try:
            return pymysql.connect(**self._conn_args)
        except pymysql.MySQLError as exc:
            raise self._classify(exc, "base de configuración no disponible") from exc

    def _run(self, fn):
        import pymysql

        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")  # fail early on a dead connection
                result = fn(cur)
            conn.commit()
            return result
        except pymysql.MySQLError as exc:
            try:
                conn.rollback()
            except pymysql.MySQLError:
                pass
            raise self._classify(exc, "error en la base de configuración") from exc
        finally:
            conn.close()

    @staticmethod
    def _classify(exc: Exception, prefix: str) -> SecretStoreError:
        # 2002/2003/2006/2013: cannot connect or connection lost. Anything else
        # (access denied, bad TLS, unknown database) is a configuration error.
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        if code in {2002, 2003, 2006, 2013} and "SSL" not in str(exc):
            return StoreUnavailable(f"{prefix}: {exc}")
        return SecretStoreError(f"{prefix}: {exc}")

    def _init_schema(self) -> None:
        def work(cur):
            cur.execute(
                "CREATE TABLE IF NOT EXISTS kit_keys ("
                "id INT AUTO_INCREMENT PRIMARY KEY, wrapped VARBINARY(256) NOT NULL, "
                "created_at VARCHAR(32) NOT NULL) ENGINE=InnoDB"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS kit_entries ("
                "kind VARCHAR(16) NOT NULL, name VARCHAR(190) NOT NULL, "
                "value MEDIUMBLOB NOT NULL, key_id INT NOT NULL, "
                "updated_at VARCHAR(32) NOT NULL, PRIMARY KEY(kind, name)) ENGINE=InnoDB"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS kit_meta ("
                "name VARCHAR(64) PRIMARY KEY, value VARCHAR(255) NOT NULL) ENGINE=InnoDB"
            )

        self._run(work)

    def _aesgcm(self, key: bytes):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM(key)

    def _unwrap(self, wrapped: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag

        aad = f"{self.service}|dek".encode()
        for kek in self._keks:
            try:
                return self._aesgcm(kek).decrypt(wrapped[:12], wrapped[12:], aad)
            except InvalidTag:
                continue
        raise SecretStoreError("ninguna KEK descifra la clave de datos")

    def _wrap(self, dek: bytes) -> bytes:
        nonce = os.urandom(12)
        aad = f"{self.service}|dek".encode()
        return nonce + self._aesgcm(self._keks[0]).encrypt(nonce, dek, aad)

    def _current_dek(self, cur) -> tuple[int, bytes]:
        if self._dek is None:
            cur.execute("SELECT id, wrapped FROM kit_keys ORDER BY id DESC LIMIT 1")
            row = cur.fetchone()
            if row is None:
                dek = os.urandom(32)
                cur.execute(
                    "INSERT INTO kit_keys(wrapped, created_at) VALUES(%s, %s)", (self._wrap(dek), _now())
                )
                self._dek = (cur.lastrowid, dek)
            else:
                self._dek = (int(row[0]), self._unwrap(bytes(row[1])))
        return self._dek

    def _dek_by_id(self, cur, key_id: int) -> bytes:
        current = self._current_dek(cur)
        if current[0] == key_id:
            return current[1]
        cur.execute("SELECT wrapped FROM kit_keys WHERE id=%s", (key_id,))
        row = cur.fetchone()
        if row is None:
            raise SecretStoreError("clave de datos ausente")
        return self._unwrap(bytes(row[0]))

    def _aad(self, kind: str, name: str) -> bytes:
        return f"{self.service}|{kind}|{name}".encode()

    def _put(self, kind: str, name: str, value: str, touch: bool = True) -> None:
        def work(cur):
            key_id, dek = self._current_dek(cur)
            nonce = os.urandom(12)
            blob = nonce + self._aesgcm(dek).encrypt(nonce, value.encode(), self._aad(kind, name))
            cur.execute(
                "INSERT INTO kit_entries(kind,name,value,key_id,updated_at) VALUES(%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE value=VALUES(value), key_id=VALUES(key_id), updated_at=VALUES(updated_at)",
                (kind, name, blob, key_id, _now()),
            )
            if touch:
                self._touch(cur)

        self._run(work)

    def _touch(self, cur) -> None:
        cur.execute(
            "INSERT INTO kit_meta(name,value) VALUES('last_change',%s) "
            "ON DUPLICATE KEY UPDATE value=VALUES(value)",
            (_now(),),
        )

    def _decrypt_row(self, cur, kind: str, name: str, blob: bytes, key_id: int) -> str:
        from cryptography.exceptions import InvalidTag

        dek = self._dek_by_id(cur, key_id)
        try:
            return self._aesgcm(dek).decrypt(blob[:12], blob[12:], self._aad(kind, name)).decode()
        except InvalidTag as exc:
            raise SecretStoreError(f"valor alterado o de otro servicio: {kind}/{name}") from exc

    def _get(self, kind: str, name: str) -> tuple[str, str] | None:
        def work(cur):
            cur.execute(
                "SELECT value, key_id, updated_at FROM kit_entries WHERE kind=%s AND name=%s", (kind, name)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return self._decrypt_row(cur, kind, name, bytes(row[0]), int(row[1])), str(row[2])

        return self._run(work)

    def _delete(self, kind: str, name: str, touch: bool = True) -> None:
        def work(cur):
            cur.execute("DELETE FROM kit_entries WHERE kind=%s AND name=%s", (kind, name))
            if touch:
                self._touch(cur)

        self._run(work)

    def _all(self) -> list[tuple[str, str, str]]:
        def work(cur):
            cur.execute("SELECT kind, name, value, key_id FROM kit_entries")
            return [
                (str(k), str(n), self._decrypt_row(cur, str(k), str(n), bytes(v), int(i)))
                for k, n, v, i in cur.fetchall()
            ]

        return self._run(work)

    def _meta(self, name: str) -> str | None:
        def work(cur):
            cur.execute("SELECT value FROM kit_meta WHERE name=%s", (name,))
            row = cur.fetchone()
            return str(row[0]) if row else None

        return self._run(work)

    # migration / mirror -------------------------------------------------------

    def _import_mirror(self) -> None:
        if self._meta("imported_local"):
            return
        with self.mirror._db() as db:
            secrets = db.execute("SELECT name FROM secrets").fetchall()
            settings = db.execute("SELECT name, value FROM settings").fetchall()
        for (name,) in secrets:
            value = self.mirror.get_secret(name)
            if value:
                self._put("secret", name, value)
        for name, value in settings:
            self._put("setting", str(name), str(value))

        def mark(cur):
            cur.execute(
                "INSERT INTO kit_meta(name,value) VALUES('imported_local',%s) "
                "ON DUPLICATE KEY UPDATE value=value",
                (f"{_now()} secrets={len(secrets)} settings={len(settings)}",),
            )

        self._run(mark)
        _log.info("configuración local importada a MariaDB: %d secretos, %d ajustes", len(secrets), len(settings))

    def refresh_mirror(self) -> None:
        """Make the local encrypted mirror equal to the database."""

        try:
            rows = self._all()
        except SecretStoreError as exc:
            _log.warning("no se pudo refrescar el espejo local: %s", exc)
            return
        wanted = {(k, n): v for k, n, v in rows if k in ("secret", "setting")}
        with self.mirror._db() as db:
            db.execute("DELETE FROM secrets")
            db.execute("DELETE FROM settings")
            for (kind, name), value in wanted.items():
                if kind == "secret":
                    db.execute(
                        "INSERT INTO secrets(name,value,updated_at) VALUES(?,?,?)",
                        (name, self.mirror._fernet.encrypt(value.encode()), _now()),
                    )
                else:
                    db.execute(
                        "INSERT INTO settings(name,value,updated_at) VALUES(?,?,?)", (name, value, _now())
                    )
            db.commit()

    def rewrap_keys(self) -> int:
        """Re-encrypt every data key with the first KEK (after a rotation)."""

        def work(cur):
            cur.execute("SELECT id, wrapped FROM kit_keys")
            rows = cur.fetchall()
            for key_id, wrapped in rows:
                cur.execute(
                    "UPDATE kit_keys SET wrapped=%s WHERE id=%s", (self._wrap(self._unwrap(bytes(wrapped))), key_id)
                )
            return len(rows)

        return self._run(work)

    # generic access -------------------------------------------------------
    # For services that keep more than config here (e.g. session cookies).
    # ``touch=False`` does not mark a pending restart.

    def put(self, kind: str, name: str, value: str, *, touch: bool = True) -> None:
        self._put(kind, name, value, touch)

    def get(self, kind: str, name: str) -> str | None:
        row = self._get(kind, name)
        return row[0] if row else None

    def delete(self, kind: str, name: str, *, touch: bool = True) -> None:
        self._delete(kind, name, touch)

    def entries(self) -> list[tuple[str, str, str]]:
        """Every ``(kind, name, value)``, decrypted."""

        return self._all()

    def meta(self, name: str) -> str | None:
        return self._meta(name)

    def set_meta(self, name: str, value: str) -> None:
        def work(cur):
            cur.execute(
                "INSERT INTO kit_meta(name,value) VALUES(%s,%s) ON DUPLICATE KEY UPDATE value=VALUES(value)",
                (name, value),
            )

        self._run(work)

    def _fallback(self, what: str, exc: Exception) -> None:
        _log.warning("MariaDB no disponible; %s desde el espejo local: %s", what, exc)

    # SecretStore API ----------------------------------------------------------

    def set_secret(self, name: str, value: str) -> None:
        if value == "":
            self.delete_secret(name)
            return
        self._put("secret", name, value)
        self.mirror.set_secret(name, value)

    def get_secret(self, name: str) -> str | None:
        try:
            row = self._get("secret", name)
        except SecretStoreError as exc:
            self._fallback("lectura", exc)
            return self.mirror.get_secret(name)
        return (row[0] or None) if row else None

    def secret_status(self, name: str) -> dict[str, object]:
        try:
            row = self._get("secret", name)
        except SecretStoreError as exc:
            self._fallback("estado", exc)
            return self.mirror.secret_status(name)
        if not row or not row[0]:
            return {"configured": False, "updated_at": None, "source": None}
        return {"configured": True, "updated_at": row[1], "source": "store"}

    def delete_secret(self, name: str) -> None:
        self._delete("secret", name)
        self.mirror.delete_secret(name)

    def set_setting(self, name: str, value: str) -> None:
        self._put("setting", name, value)
        self.mirror.set_setting(name, value)

    def get_setting(self, name: str) -> str | None:
        try:
            row = self._get("setting", name)
        except SecretStoreError as exc:
            self._fallback("lectura", exc)
            return self.mirror.get_setting(name)
        return row[0] if row else None

    def delete_setting(self, name: str) -> None:
        self._delete("setting", name)
        self.mirror.delete_setting(name)

    def last_change(self) -> str | None:
        try:
            return self._meta("last_change")
        except SecretStoreError:
            return self.mirror.last_change()

    def backend(self) -> str:
        return "mariadb"


def open_store(directory: Path, service: str, env: dict[str, str] | None = None):
    """MariaDB store when ADMIN_KIT_DB_HOST is set, local SecretStore otherwise.

    A configured but unusable database (bad KEK, no TLS CA, unreachable at
    first start) raises: silently writing to the local file would split the
    configuration in two.
    """

    source = os.environ if env is None else env
    if source.get(DB_ENV["host"]):
        return MariaDBSecretStore(directory, service, env)
    return SecretStore(directory)


def secret_status(store: Any, name: str, env_value: str) -> dict[str, object]:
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


def pending_restart(store: Any) -> bool:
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

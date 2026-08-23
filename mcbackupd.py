#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
INDEX_NAME = ".mcbackup-index.json"


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def iso_now() -> str:
    return now_local().isoformat(timespec="seconds")


def generated_name() -> str:
    return now_local().strftime("%Y%m%d-%H%M%S")


def require_name(name: str) -> str:
    if not NAME_RE.fullmatch(name):
        raise ApiError(400, "bad backup name")
    return name


def resolve_path(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise ApiError(500, f"invalid json: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ApiError(500, f"invalid json object: {path}")
    return data


class Config:
    def __init__(self, data: dict[str, Any]):
        self.host = str(data.get("host", "127.0.0.1"))
        self.port = int(data.get("port", 8123))
        self.server_dir = (
            Path(str(data.get("server_dir", "/srv/minecraft"))).expanduser().resolve()
        )
        self.world_dir = resolve_path(self.server_dir, str(data.get("world_dir", "world")))
        self.backups_dir = resolve_path(
            self.server_dir, str(data.get("backups_dir", "backups"))
        )
        self.log_file = resolve_path(
            self.server_dir, str(data.get("log_file", "mcbackupd-server.log"))
        )
        self.stop_timeout = float(data.get("stop_timeout_seconds", 60))
        self.save_wait = float(data.get("save_wait_seconds", 5))
        self.server_command = data.get("server_command")

        tokens = data.get("tokens")
        if not isinstance(tokens, dict) or not tokens:
            raise ApiError(500, "config must define non-empty tokens")
        self.token_to_user: dict[str, str] = {}
        for user, token in tokens.items():
            user_s = str(user)
            token_s = str(token)
            if not user_s or not token_s:
                raise ApiError(500, "token users and values must be non-empty")
            if token_s in self.token_to_user:
                raise ApiError(500, "duplicate token in config")
            self.token_to_user[token_s] = user_s

    @classmethod
    def from_file(cls, path: Path) -> "Config":
        return cls(load_json(path))

    def command(self) -> list[str]:
        if self.server_command:
            if isinstance(self.server_command, list):
                return [str(part) for part in self.server_command]
            if isinstance(self.server_command, str):
                return shlex.split(self.server_command)
            raise ApiError(500, "server_command must be a string or list")

        preferred = self.server_dir / "server.jar"
        if preferred.exists():
            jar = preferred
        else:
            jars = sorted(self.server_dir.glob("*.jar"))
            if len(jars) != 1:
                raise ApiError(500, "set server_command or leave exactly one jar in server_dir")
            jar = jars[0]
        return ["java", "-jar", str(jar), "nogui"]


class McBackupService:
    def __init__(self, config: Config):
        self.config = config
        self.lock = threading.RLock()
        self.proc: subprocess.Popen[str] | None = None
        self.log_handle: Any | None = None

    def user_for_token(self, token: str | None) -> str | None:
        if token is None:
            return None
        return self.config.token_to_user.get(token)

    def server_status(self) -> str:
        with self.lock:
            return "running" if self._is_running_locked() else "stopped"

    def list_backups(self) -> dict[str, Any]:
        with self.lock:
            self.config.backups_dir.mkdir(parents=True, exist_ok=True)
            index = self._read_index_locked()
            rows: list[dict[str, Any]] = []

            for child in self.config.backups_dir.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                meta = index.get(child.name, {})
                stat = child.stat()
                created_at = meta.get("created_at")
                if not isinstance(created_at, str):
                    created_at = dt.datetime.fromtimestamp(
                        stat.st_mtime, tz=dt.datetime.now().astimezone().tzinfo
                    ).isoformat(timespec="seconds")
                rows.append(
                    {
                        "name": child.name,
                        "created_at": created_at,
                        "created_by": meta.get("created_by", "unknown"),
                        "status": meta.get("status", "ready"),
                    }
                )

            rows.sort(key=lambda row: (row["created_at"], row["name"]))
            return {"ok": True, "server": self.server_status(), "backups": rows}

    def create_backup(self, user: str, name: str | None) -> dict[str, Any]:
        with self.lock:
            backup_name = require_name(name or generated_name())
            self.config.backups_dir.mkdir(parents=True, exist_ok=True)
            world = self.config.world_dir
            dest = self.config.backups_dir / backup_name
            if not world.is_dir():
                raise ApiError(500, "world directory does not exist")
            if dest.exists():
                raise ApiError(409, "backup already exists")

            save_off = self._is_running_locked()
            try:
                if save_off:
                    self._send_command_locked("save-off")
                    self._send_command_locked("save-all flush")
                    time.sleep(self.config.save_wait)
                shutil.copytree(world, dest)
            except Exception:
                shutil.rmtree(dest, ignore_errors=True)
                raise
            finally:
                if save_off:
                    with contextlib.suppress(Exception):
                        self._send_command_locked("save-on")

            index = self._read_index_locked()
            index[backup_name] = {
                "name": backup_name,
                "created_at": iso_now(),
                "created_by": user,
                "status": "ready",
            }
            self._write_index_locked(index)
            return {"ok": True, "name": backup_name}

    def delete_backup(self, name: str) -> dict[str, Any]:
        with self.lock:
            backup_name = require_name(name)
            dest = self.config.backups_dir / backup_name
            if not dest.is_dir():
                raise ApiError(404, "backup not found")
            shutil.rmtree(dest)

            index = self._read_index_locked()
            index.pop(backup_name, None)
            self._write_index_locked(index)
            return {"ok": True, "name": backup_name}

    def restore_backup(self, name: str, restart: bool) -> dict[str, Any]:
        with self.lock:
            backup_name = require_name(name)
            source = self.config.backups_dir / backup_name
            if not source.is_dir():
                raise ApiError(404, "backup not found")

            self.stop()
            world = self.config.world_dir
            stamp = now_local().strftime("%Y%m%d-%H%M%S")
            old_world = world.parent / f".{world.name}.pre-restore-{stamp}"

            if old_world.exists():
                raise ApiError(409, "temporary restore path already exists")

            moved_old = False
            if world.exists():
                world.rename(old_world)
                moved_old = True
            try:
                shutil.copytree(source, world)
            except Exception:
                shutil.rmtree(world, ignore_errors=True)
                if moved_old and old_world.exists():
                    old_world.rename(world)
                raise
            else:
                if moved_old:
                    shutil.rmtree(old_world, ignore_errors=True)

            if restart:
                started = self.start()
                return {"ok": True, "name": backup_name, "server": started["server"]}
            return {"ok": True, "name": backup_name, "server": self.server_status()}

    def start(self) -> dict[str, Any]:
        with self.lock:
            if self._is_running_locked():
                return {"ok": True, "server": "running"}

            self.config.server_dir.mkdir(parents=True, exist_ok=True)
            self.config.log_file.parent.mkdir(parents=True, exist_ok=True)
            self._close_log_locked()
            self.log_handle = self.config.log_file.open(
                "a", encoding="utf-8", buffering=1
            )
            self.log_handle.write(f"\n[{iso_now()}] mcbackupd starting server\n")
            cmd = self.config.command()
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.config.server_dir),
                    stdin=subprocess.PIPE,
                    stdout=self.log_handle,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except Exception:
                self._close_log_locked()
                raise

            time.sleep(0.5)
            if self.proc.poll() is not None:
                code = self.proc.returncode
                self.proc = None
                self._close_log_locked()
                raise ApiError(500, f"server exited during start with code {code}")

            return {"ok": True, "server": "running"}

    def stop(self) -> dict[str, Any]:
        with self.lock:
            if not self._is_running_locked():
                self.proc = None
                self._close_log_locked()
                return {"ok": True, "server": "stopped"}

            assert self.proc is not None
            self._send_command_locked("stop")
            try:
                self.proc.wait(timeout=self.config.stop_timeout)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
            finally:
                self.proc = None
                self._close_log_locked()

            return {"ok": True, "server": "stopped"}

    def restart(self) -> dict[str, Any]:
        with self.lock:
            self.stop()
            return self.start()

    def shutdown(self) -> None:
        with contextlib.suppress(Exception):
            self.stop()

    def _is_running_locked(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _send_command_locked(self, command: str) -> None:
        if not self._is_running_locked() or self.proc is None or self.proc.stdin is None:
            raise ApiError(409, "server is not running")
        try:
            self.proc.stdin.write(command + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            raise ApiError(500, "server stdin is closed") from exc

    def _read_index_locked(self) -> dict[str, Any]:
        path = self.config.backups_dir / INDEX_NAME
        data = load_json(path)
        return data if isinstance(data, dict) else {}

    def _write_index_locked(self, index: dict[str, Any]) -> None:
        self.config.backups_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{INDEX_NAME}.", suffix=".tmp", dir=str(self.config.backups_dir)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(index, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp_name, self.config.backups_dir / INDEX_NAME)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)
            raise

    def _close_log_locked(self) -> None:
        if self.log_handle is not None:
            with contextlib.suppress(Exception):
                self.log_handle.close()
            self.log_handle = None


class Handler(BaseHTTPRequestHandler):
    service: McBackupService

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def do_DELETE(self) -> None:
        self._serve("DELETE")

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _serve(self, method: str) -> None:
        try:
            path, query = self._path_query()

            # Health checks must be usable by infrastructure that does not have
            # an API token. This only confirms that mcbackupd can serve HTTP;
            # it intentionally does not report Minecraft's process state.
            if method == "GET" and path == "/health":
                self._json(200, {"ok": True})
                return

            user = self._require_user(query)

            if method == "GET" and path in ("", "/", "/b"):
                self._json(200, self.service.list_backups())
                return

            if method == "POST" and path == "/b":
                name = first(query, "n") or first(query, "name")
                self._json(200, self.service.create_backup(user, name))
                return

            if method == "DELETE" and path.startswith("/b/"):
                name = path.removeprefix("/b/")
                self._json(200, self.service.delete_backup(name))
                return

            if method == "POST" and path.startswith("/r/"):
                name = path.removeprefix("/r/")
                restart = first(query, "restart") != "0"
                self._json(200, self.service.restore_backup(name, restart))
                return

            if method == "POST" and path.startswith("/s/"):
                action = path.removeprefix("/s/")
                if action == "start":
                    self._json(200, self.service.start())
                    return
                if action == "stop":
                    self._json(200, self.service.stop())
                    return
                if action == "restart":
                    self._json(200, self.service.restart())
                    return
                raise ApiError(404, "unknown server action")

            raise ApiError(404, "not found")
        except ApiError as exc:
            self._json(exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    def _path_query(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        return path, query

    def _require_user(self, query: dict[str, list[str]]) -> str:
        token = first(query, "t") or first(query, "token")
        auth = self.headers.get("Authorization", "")
        if token is None and auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ").strip()
        user = self.service.user_for_token(token)
        if user is None:
            raise ApiError(401, "unauthorized")
        return user

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    return values[0]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tiny Minecraft backup API service")
    parser.add_argument(
        "config",
        nargs="?",
        default="config.json",
        help="path to config.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        config = Config.from_file(Path(args.config))
        service = McBackupService(config)
    except ApiError as exc:
        print(f"config error: {exc.message}", file=sys.stderr)
        return 2

    Handler.service = service
    httpd = ThreadingHTTPServer((config.host, config.port), Handler)
    stopping = threading.Event()

    def request_shutdown(signum: int, _frame: Any) -> None:
        if stopping.is_set():
            return
        stopping.set()
        print(f"received signal {signum}, shutting down", file=sys.stderr)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    print(f"mcbackupd listening on {config.host}:{config.port}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        service.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

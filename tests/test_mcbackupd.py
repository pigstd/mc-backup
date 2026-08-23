from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcbackupd import ApiError, Config, Handler, McBackupService, require_name


class NameTests(unittest.TestCase):
    def test_accepts_compact_safe_names(self) -> None:
        self.assertEqual(require_name("before-nether_1.2"), "before-nether_1.2")

    def test_rejects_unsafe_names(self) -> None:
        for name in ["", "../x", "x/y", ".hidden", "a" * 65, "with space"]:
            with self.subTest(name=name):
                with self.assertRaises(ApiError):
                    require_name(name)


class ConfigTests(unittest.TestCase):
    def test_auto_detects_single_jar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "minecraft.jar").write_text("jar", encoding="utf-8")
            config = Config({"server_dir": str(root), "tokens": {"alice": "tok"}})
            self.assertEqual(config.command(), ["java", "-jar", str(root / "minecraft.jar"), "nogui"])


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.server = self.root / "server"
        self.world = self.server / "world"
        (self.world / "region").mkdir(parents=True)
        (self.world / "level.dat").write_text("old", encoding="utf-8")
        (self.world / "region" / "r.0.0.mca").write_text("chunk", encoding="utf-8")
        self.config = Config(
            {
                "server_dir": str(self.server),
                "world_dir": "world",
                "backups_dir": "backups",
                "tokens": {"alice": "tok"},
            }
        )
        self.service = McBackupService(self.config)

    def tearDown(self) -> None:
        self.service.shutdown()
        self.tmp.cleanup()

    def test_create_list_and_delete_backup(self) -> None:
        created = self.service.create_backup("alice", "snap1")
        self.assertEqual(created, {"ok": True, "name": "snap1"})
        self.assertEqual((self.server / "backups" / "snap1" / "level.dat").read_text(), "old")
        self.assertFalse((self.server / "backups" / "snap1" / ".mcbackup-index.json").exists())

        listed = self.service.list_backups()
        self.assertEqual(listed["server"], "stopped")
        self.assertEqual(len(listed["backups"]), 1)
        self.assertEqual(listed["backups"][0]["name"], "snap1")
        self.assertEqual(listed["backups"][0]["created_by"], "alice")
        self.assertEqual(listed["backups"][0]["status"], "ready")

        deleted = self.service.delete_backup("snap1")
        self.assertEqual(deleted, {"ok": True, "name": "snap1"})
        self.assertFalse((self.server / "backups" / "snap1").exists())

    def test_restore_replaces_world_without_restart(self) -> None:
        self.service.create_backup("alice", "snap1")
        (self.world / "level.dat").write_text("new", encoding="utf-8")
        (self.world / "extra.txt").write_text("remove-me", encoding="utf-8")

        restored = self.service.restore_backup("snap1", restart=False)
        self.assertEqual(restored, {"ok": True, "name": "snap1", "server": "stopped"})
        self.assertEqual((self.world / "level.dat").read_text(encoding="utf-8"), "old")
        self.assertFalse((self.world / "extra.txt").exists())
        self.assertEqual(list(self.server.glob(".world.pre-restore-*")), [])

    def test_http_requires_token_and_lists_with_token(self) -> None:
        Handler.service = self.service
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{httpd.server_port}/b"
        try:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(err.exception.code, 401)

            with urllib.request.urlopen(url + "?t=tok", timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["server"], "stopped")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_health_check_does_not_require_token(self) -> None:
        Handler.service = self.service
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{httpd.server_port}/health"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload, {"ok": True})
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

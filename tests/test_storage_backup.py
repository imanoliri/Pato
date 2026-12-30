"""Tests for private storage isolation, quotas, and verified backup/restore."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from pato.storage import PrivateStore, StorageError, default_repo_root


class TestStorageAndBackup(unittest.TestCase):
    def test_refuses_data_dir_inside_repo(self) -> None:
        inside = default_repo_root() / ".pato-data-test-tmp"
        with self.assertRaises(StorageError):
            PrivateStore(data_dir=inside)

    def test_path_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = PrivateStore(data_dir=Path(td) / "data")
            with self.assertRaises(StorageError):
                store.resolve_safe("..", "escape.json")
            with self.assertRaises(StorageError):
                store.validate_id("../bad")

    def test_quota_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = PrivateStore(data_dir=Path(td) / "data", max_media_bytes=16)
            with self.assertRaises(StorageError):
                store.write_bytes_atomic("media/big.bin", b"x" * 32)

    def test_backup_and_restore_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = PrivateStore(data_dir=base / "src")
            src.write_json_atomic("scripts/demo.json", {"title": "Synthetic Demo"})
            src.write_json_atomic("state/epoch.json", {"stop_epoch": 7})

            archive = base / "pato-backup.tar.gz"
            info = src.create_backup(archive)
            self.assertEqual(info["file_count"], 2)
            self.assertTrue(archive.is_file())

            dst = PrivateStore(data_dir=base / "dst")
            dst.write_json_atomic("scripts/stale.json", {"title": "Old"})
            res = dst.restore_backup(archive)
            self.assertEqual(res["restored_files"], 2)
            self.assertEqual(dst.read_json("scripts/demo.json"), {"title": "Synthetic Demo"})
            self.assertEqual(dst.read_json("state/epoch.json"), {"stop_epoch": 7})
            self.assertFalse(dst.exists("scripts/stale.json"))

    def test_restore_rejects_traversal_and_bad_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = PrivateStore(data_dir=base / "data")

            bad_traversal = base / "bad-traversal.tar.gz"
            with tarfile.open(bad_traversal, "w:gz") as tar:
                payload = b"evil"
                info = tarfile.TarInfo(name="../evil.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with self.assertRaises(StorageError):
                store.restore_backup(bad_traversal)

            bad_sha = base / "bad-sha.tar.gz"
            with tarfile.open(bad_sha, "w:gz") as tar:
                data = b'{"ok":true}'
                ti = tarfile.TarInfo(name="scripts/a.json")
                ti.size = len(data)
                tar.addfile(ti, io.BytesIO(data))
                manifest = json.dumps(
                    {
                        "schema_version": "pato.backup.v1",
                        "created_at": "2026-12-30T00:00:00Z",
                        "files": {"scripts/a.json": {"size": len(data), "sha256": "0" * 64}},
                    }
                ).encode("utf-8")
                mi = tarfile.TarInfo(name="manifest.json")
                mi.size = len(manifest)
                tar.addfile(mi, io.BytesIO(manifest))
            with self.assertRaises(StorageError):
                store.restore_backup(bad_sha)


if __name__ == "__main__":
    unittest.main()

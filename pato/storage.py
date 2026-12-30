"""Private persistent storage and verified backup/restore outside the Git checkout."""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import shutil
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_MAX_TEXT_BYTES = 256 * 1024  # 256 KiB
DEFAULT_MAX_MEDIA_BYTES = 2 * 1024 * 1024  # 2 MiB
SUBDIRS = ("state", "scripts", "stories", "activities", "media", "maps")


class StorageError(RuntimeError):
    """Raised when storage invariants or safety checks fail."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_data_dir() -> Path:
    env_dir = os.environ.get("PATO_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "pato").resolve()
    return (Path.home() / ".local" / "share" / "pato").resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PrivateStore:
    """Manages private runtime files under ``$PATO_DATA_DIR`` outside Git."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        repo_root: Path | None = None,
        allow_in_repo: bool = False,
        max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES,
        max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir else default_data_dir()
        self.repo_root = (repo_root or default_repo_root()).resolve()
        self.max_text_bytes = max_text_bytes
        self.max_media_bytes = max_media_bytes

        if not allow_in_repo and _is_within(self.data_dir, self.repo_root):
            raise StorageError(
                "PATO_DATA_DIR must be outside the Git checkout; set PATO_DATA_DIR to a private directory."
            )

        self._ensure_layout()

    def _ensure_layout(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        for name in SUBDIRS:
            sub = self.data_dir / name
            sub.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(sub, 0o700)
            except OSError:
                pass

    def resolve_safe(self, *parts: str) -> Path:
        if not parts:
            raise StorageError("Path parts must not be empty.")
        joined = self.data_dir.joinpath(*parts)
        resolved = joined.resolve()
        if not _is_within(resolved, self.data_dir):
            raise StorageError("Path traversal detected outside PATO_DATA_DIR.")
        return resolved

    def validate_id(self, value: str, label: str = "id") -> str:
        clean = (value or "").strip()
        if not clean or len(clean) > 96:
            raise StorageError(f"Invalid {label}.")
        for ch in clean:
            if not (ch.isalnum() or ch in ("-", "_", ".")):
                raise StorageError(f"Invalid character in {label}.")
        if clean.startswith(".") or ".." in clean:
            raise StorageError(f"Unsafe {label}.")
        return clean

    def write_bytes_atomic(
        self,
        rel_path: str,
        data: bytes,
        *,
        mode: int = 0o600,
        max_bytes: int | None = None,
    ) -> Path:
        limit = self.max_media_bytes if max_bytes is None else max_bytes
        if len(data) > limit:
            raise StorageError(f"Payload exceeds limit of {limit} bytes.")
        target = self.resolve_safe(*Path(rel_path).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    def write_json_atomic(self, rel_path: str, payload: Any, *, mode: int = 0o600) -> Path:
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return self.write_bytes_atomic(rel_path, encoded, mode=mode, max_bytes=self.max_text_bytes * 4)

    def read_json(self, rel_path: str, default: Any = None) -> Any:
        target = self.resolve_safe(*Path(rel_path).parts)
        if not target.exists():
            return default
        with target.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def exists(self, rel_path: str) -> bool:
        try:
            return self.resolve_safe(*Path(rel_path).parts).exists()
        except StorageError:
            return False

    def list_json_dir(self, subdir: str) -> list[str]:
        if subdir not in SUBDIRS:
            raise StorageError(f"Unknown storage subdirectory: {subdir}")
        base = self.resolve_safe(subdir)
        items = []
        for path in sorted(base.iterdir()):
            if path.is_file() and path.suffix == ".json" and not path.name.startswith("."):
                items.append(path.stem)
        return items

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        total_bytes = 0
        for name in SUBDIRS:
            sub = self.data_dir / name
            files = [p for p in sub.iterdir() if p.is_file() and not p.name.startswith(".")]
            counts[name] = len(files)
            total_bytes += sum(p.stat().st_size for p in files)
        tokens_path = self.data_dir / "tokens.json"
        if tokens_path.exists():
            total_bytes += tokens_path.stat().st_size
        return {
            "outside_repo": not _is_within(self.data_dir, self.repo_root),
            "configured": True,
            "data_dir_env": "PATO_DATA_DIR",
            "counts": counts,
            "total_bytes": total_bytes,
            "quotas": {
                "max_text_bytes": self.max_text_bytes,
                "max_media_bytes": self.max_media_bytes,
            },
        }

    def create_backup(self, archive_path: Path | str) -> dict[str, Any]:
        dest = Path(archive_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        files_meta: dict[str, dict[str, Any]] = {}

        with tempfile.NamedTemporaryFile(prefix=".pato-bak-", suffix=".tar.gz", dir=str(dest.parent), delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            with tarfile.open(tmp_path, mode="w:gz") as tar:
                for path in sorted(self.data_dir.rglob("*")):
                    if not path.is_file() or path.name.startswith(".tmp-"):
                        continue
                    rel = path.relative_to(self.data_dir).as_posix()
                    data = path.read_bytes()
                    digest = _sha256_bytes(data)
                    files_meta[rel] = {"size": len(data), "sha256": digest}

                    info = tarfile.TarInfo(name=rel)
                    info.size = len(data)
                    info.mode = 0o600
                    info.mtime = int(path.stat().st_mtime)
                    tar.addfile(info, io.BytesIO(data))

                manifest = {
                    "schema_version": "pato.backup.v1",
                    "created_at": utc_now_iso(),
                    "files": files_meta,
                }
                manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
                minfo = tarfile.TarInfo(name="manifest.json")
                minfo.size = len(manifest_bytes)
                minfo.mode = 0o600
                tar.addfile(minfo, io.BytesIO(manifest_bytes))

            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, dest)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

        return {
            "archive": str(dest),
            "file_count": len(files_meta),
            "created_at": manifest["created_at"],
        }

    def restore_backup(self, archive_path: Path | str) -> dict[str, Any]:
        src = Path(archive_path).expanduser().resolve()
        if not src.is_file():
            raise StorageError(f"Backup archive not found: {src}")

        with tarfile.open(src, mode="r:gz") as tar:
            members = tar.getmembers()
            extracted: dict[str, bytes] = {}
            for member in members:
                norm = posixpath.normpath(member.name)
                if (
                    member.issym()
                    or member.islnk()
                    or not member.isreg()
                    or norm.startswith("/")
                    or norm.startswith("..")
                    or "/../" in f"/{norm}/"
                ):
                    raise StorageError(f"Unsafe entry in backup archive: {member.name}")
                fh = tar.extractfile(member)
                if fh is None:
                    raise StorageError(f"Unreadable archive entry: {member.name}")
                extracted[norm] = fh.read()

        if "manifest.json" not in extracted:
            raise StorageError("Backup archive is missing manifest.json.")

        try:
            manifest = json.loads(extracted["manifest.json"].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StorageError("Backup manifest.json is invalid.") from exc

        if manifest.get("schema_version") != "pato.backup.v1":
            raise StorageError("Unsupported backup manifest schema.")

        files_meta = manifest.get("files")
        if not isinstance(files_meta, dict):
            raise StorageError("Backup manifest files index is invalid.")

        for rel, meta in files_meta.items():
            norm = posixpath.normpath(rel)
            if norm not in extracted:
                raise StorageError(f"Backup is missing declared file: {rel}")
            data = extracted[norm]
            expected_sha = meta.get("sha256")
            if _sha256_bytes(data) != expected_sha:
                raise StorageError(f"Checksum mismatch for backup file: {rel}")

        # Verify no extra undeclared files exist beyond manifest.json
        for name in extracted:
            if name != "manifest.json" and name not in files_meta:
                raise StorageError(f"Undeclared file in backup archive: {name}")

        # Stage and replace contents atomically per file after full verification
        for name in SUBDIRS:
            sub = self.data_dir / name
            if sub.exists():
                shutil.rmtree(sub)
            sub.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(sub, 0o700)
            except OSError:
                pass

        for rel in sorted(files_meta):
            data = extracted[rel]
            self.write_bytes_atomic(rel, data, mode=0o600, max_bytes=max(self.max_media_bytes, len(data)))

        return {
            "restored_files": len(files_meta),
            "created_at": manifest.get("created_at"),
        }

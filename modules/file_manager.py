from __future__ import annotations

import hashlib
import os
import re
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


def checksum(path, stop=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(256 * 1024), b""):
            if stop is not None and stop.is_set():
                raise CancelledError
            digest.update(block)
    return digest.hexdigest()


def scan_error(error):
    raise error


def files_under(root):
    for folder, dirs, files in os.walk(root, onerror=scan_error):
        dirs[:] = [d for d in dirs if not (Path(folder) / d).is_symlink()]
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink() and path.is_file():
                yield path.relative_to(root).as_posix(), path


def target(root, name):
    if (not isinstance(name, str) or "\\" in name or ":" in name or "\0" in name
            or PureWindowsPath(name).drive or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError(f"Invalid path: {name!r}")
    path = root / name
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"Linked path: {name}")
    return path


def snapshot(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        raise ValueError(f"Not a regular file: {path}")
    return info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class Change:
    name: str
    action: str
    size: int
    digest: str
    original: tuple | None

    def checked_path(self, root):
        path = target(root, self.name)
        if snapshot(path) != self.original:
            raise ValueError(f"Local file changed: {self.name}")
        return path


def compare(root, manifest, stop):
    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest")
    changes = []
    seen = set()
    for name, item in manifest.items():
        if stop.is_set():
            raise CancelledError
        path = target(root, name)
        if (name.casefold() in seen or not isinstance(item, dict)
                or type(item.get("size")) is not int or item["size"] < 0
                or not isinstance(item.get("hash"), str) or not re.fullmatch("[a-f0-9]{64}", item["hash"])):
            raise ValueError(f"Invalid manifest entry: {name}")
        seen.add(name.casefold())
        original = snapshot(path)
        if original and original[1] == item["size"] and checksum(path, stop) == item["hash"]:
            continue
        changes.append(Change(name, "update" if original else "add", item["size"], item["hash"], original))
    if root.exists():
        for name, path in files_under(root):
            if stop.is_set():
                raise CancelledError
            if name.casefold() not in seen:
                original = snapshot(path)
                if original:
                    changes.append(Change(name, "extra", original[1], "", original))
    return changes


class ServerFileManager:
    def __init__(self, mods_dir=None):
        base = os.environ.get("SMALLCLOUD_BASE_DIR", os.getcwd())
        default = os.path.join(base, "uploads")
        self.mods_dir = os.path.abspath(mods_dir or os.environ.get("SMALLCLOUD_UPLOADS_DIR", default))
        os.makedirs(self.mods_dir, exist_ok=True)

    def generate_manifest(self, stop=None):
        return {
            name: {"hash": checksum(path, stop), "size": path.stat().st_size}
            for name, path in files_under(Path(self.mods_dir))
        }

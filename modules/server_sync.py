import hashlib
import os
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit

import requests

from .file_manager import compare
from .p2p_pairing import PairingError
from .read_hwid import HWIDManager
from .whitelist import default_whitelist_path


class SyncError(Exception):
    """A localized status key for the client."""


class HTTPTransport:
    def __init__(self, base_url):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
            raise SyncError("invalid_url")
        self.base_url = base_url.rstrip("/")
        self.headers = {}

    def manifest(self, stop):
        hwid = HWIDManager().get_hwid()
        if not hwid:
            raise SyncError("auth_failed")
        response = requests.post(self.base_url + "/", json=hwid, timeout=5, allow_redirects=False)
        if response.status_code != 200:
            raise SyncError("auth_failed")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"]:
            raise SyncError("auth_failed")
        self.headers = {"X-HWID": hwid, "X-Secret-Token": data["token"], "User-Agent": "SmallCloudClient/1.0"}
        if stop.is_set():
            raise CancelledError
        response = requests.get(self.base_url + "/manifest", headers=self.headers, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            raise SyncError("manifest_failed")
        return response.json()

    @contextmanager
    def download(self, change):
        url = f"{self.base_url}/download/{quote(change.name)}"
        with requests.get(url, headers=self.headers, stream=True, timeout=10, allow_redirects=False) as response:
            if response.status_code != 200:
                raise OSError(f"HTTP {response.status_code}")
            yield response.iter_content(128 * 1024)


class ServerSync:
    def __init__(self, base_url, directory, transport=None):
        self.transport = HTTPTransport(base_url) if transport is None else transport
        self.fallback_url = base_url if transport is not None else None
        if not directory:
            raise SyncError("error_dir_empty")
        self.root = Path(directory).expanduser().resolve()
        private = (Path.home() / ".smallcloud").resolve()
        if (self.root in (Path(self.root.anchor), Path.home(), private)
                or self.root in default_whitelist_path().parents
                or private in self.root.parents or self.root in private.parents
                or (self.root.exists() and not self.root.is_dir())):
            raise SyncError("invalid_folder")

    def check(self, stop):
        if stop.is_set():
            raise CancelledError
        try:
            manifest = self.transport.manifest(stop)
        except PairingError as error:
            if str(error) != "peer_unreachable" or not self.fallback_url:
                raise
            if stop.is_set():
                raise CancelledError
            # Keep all downloads and retries on the source that supplied the preview.
            fallback = HTTPTransport(self.fallback_url)
            manifest = fallback.manifest(stop)
            self.transport = fallback
        return compare(self.root, manifest, stop)

    def download(self, change, stop, progress):
        if stop.is_set():
            raise CancelledError
        path = change.checked_path(self.root)
        digest = hashlib.sha256()
        size = 0
        temp = None
        try:
            with self.transport.download(change) as blocks:
                path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                    temp = Path(output.name)
                    for block in blocks:
                        if stop.is_set():
                            raise CancelledError
                        size += len(block)
                        if size > change.size:
                            raise OSError("Size mismatch")
                        output.write(block)
                        digest.update(block)
                        progress(len(block))
            if size != change.size or digest.hexdigest() != change.digest:
                raise OSError("Integrity check failed")
            if stop.is_set():
                raise CancelledError
            os.replace(temp, change.checked_path(self.root))
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def apply(self, changes, cleanup, workers, stop, progress, report):
        failures = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = {pool.submit(self.download, change, stop, progress): change
                    for change in changes if change.action != "extra"}
            for job in as_completed(jobs):
                change = jobs[job]
                try:
                    job.result()
                except (OSError, ValueError, RuntimeError) as error:
                    failures[change.name] = str(error)
                report(change.name, failures.get(change.name))
        if stop.is_set():
            raise CancelledError
        if failures or not cleanup:
            return failures
        for change in changes:
            if change.action != "extra":
                continue
            if stop.is_set():
                raise CancelledError
            try:
                change.checked_path(self.root).unlink()
            except (OSError, ValueError) as error:
                failures[change.name] = str(error)
            report(change.name, failures.get(change.name))
        return failures

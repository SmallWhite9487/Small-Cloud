import json
import os
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile


PENDING = "# HTTP-PENDING "
PAIRINGS = "# P2P "


def default_whitelist_path():
    base = Path(os.environ.get("SMALLCLOUD_BASE_DIR") or Path(__file__).resolve().parents[1])
    return base.resolve() / "whitelist.txt"


def migration_backup(path):
    backup = path.with_name(path.name + ".migrated")
    if backup.exists():
        raise FileExistsError(f"Migration backup already exists: {backup}")
    return backup


def atomic_write(path, data):
    handle = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class WhitelistManager:
    def __init__(self, whitelist_path=None, pending_path=None):
        self.whitelist_path = Path(whitelist_path or default_whitelist_path())
        self.allowed_hwids = set()
        self._lock = threading.RLock()
        self.load_whitelist()
        legacy = Path(pending_path or self.whitelist_path.with_name("whitelist_pending.txt"))
        if legacy.exists():
            backup = migration_backup(legacy)
            lines = self._lines()
            records = set(lines)
            for line in legacy.read_text(encoding="utf-8").splitlines():
                hwid, _, ip = line.partition("# IP:")
                hwid = hwid.strip()
                if self.valid_hwid(hwid) and not self.is_authorized(hwid):
                    record = PENDING + json.dumps([hwid, ip.strip() or "—"])
                    if record not in records:
                        lines.append(record)
                        records.add(record)
            self._write(lines)
            legacy.rename(backup)

    def load_whitelist(self):
        with self._lock:
            if not self.whitelist_path.exists():
                atomic_write(self.whitelist_path, b"# SmallCloud Whitelist - Paste authorized HWIDs here\n")
            self._load(self._lines())

    def _lines(self):
        return self.whitelist_path.read_text(encoding="utf-8").splitlines()

    def _load(self, lines):
        self.allowed_hwids = {line.strip() for line in lines if self.valid_hwid(line.strip())}

    def _write(self, lines):
        atomic_write(self.whitelist_path, ("\n".join(lines) + "\n").encode())

    def pairings(self):
        with self._lock:
            for line in self._lines():
                if line.startswith(PAIRINGS):
                    return json.loads(line[len(PAIRINGS):])
            return None

    def save_pairings(self, data):
        with self._lock:
            lines = [line for line in self._lines() if not line.startswith(PAIRINGS)]
            lines.append(PAIRINGS + json.dumps(data))
            self._write(lines)

    def is_authorized(self, hwid):
        return hwid in self.allowed_hwids

    @staticmethod
    def valid_hwid(hwid):
        return (isinstance(hwid, str) and 0 < len(hwid) <= 256 and hwid.isprintable()
                and hwid.strip() == hwid and "#" not in hwid)

    def pending_requests(self):
        with self._lock:
            pending = {}
            for line in self._lines():
                if not line.startswith(PENDING):
                    continue
                hwid, ip = json.loads(line[len(PENDING):])
                if not isinstance(ip, str):
                    raise ValueError("Invalid pending IP address")
                if self.valid_hwid(hwid) and hwid not in self.allowed_hwids:
                    pending.setdefault(hwid, set()).add(ip.strip() or "—")
            return {hwid: ", ".join(sorted(ips)) for hwid, ips in pending.items()}

    def pending_count(self):
        return len(self.pending_requests())

    def snapshot(self):
        with self._lock:
            return self.pending_requests(), self.allowed_hwids.copy()

    def approve(self, hwid):
        with self._lock:
            if hwid not in self.pending_requests():
                return False
            lines = [line for line in self._lines()
                     if not line.startswith(PENDING) or json.loads(line[len(PENDING):])[0] != hwid]
            if hwid not in {line.strip() for line in lines}:
                lines.append(hwid)
            self._write(lines)
            self._load(lines)
            return True

    def record_pending_hwid(self, hwid, ip):
        if not self.valid_hwid(hwid):
            raise ValueError("Invalid HWID")
        with self._lock:
            record_line = PENDING + json.dumps([hwid, ip or "—"])
            lines = self._lines()
            if self.is_authorized(hwid) or record_line in lines:
                return
            self._write([*lines, record_line])
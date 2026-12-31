"""Local identities, one-use invitations and explicit certificate approvals."""

import base64
import hashlib
import ipaddress
import json
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .whitelist import WhitelistManager, atomic_write, migration_backup


class PairingError(ValueError):
    """The exception message is a translation key."""


def _identity(path):
    if not path.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, secrets.token_hex(16))])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        atomic_write(path, cert.public_bytes(serialization.Encoding.PEM) + private)
    return x509.load_pem_x509_certificate(path.read_bytes()).public_bytes(serialization.Encoding.PEM).decode("ascii")


def fingerprint(pem):
    if not isinstance(pem, str) or len(pem) > 4096:
        raise PairingError("invite_invalid")
    cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
    if cert.public_bytes(serialization.Encoding.PEM).decode("ascii") != pem:
        raise PairingError("invite_invalid")
    return cert.fingerprint(hashes.SHA256()).hex()


def endpoint(mode, host, port):
    if mode not in ("lan", "ipv4", "ipv6") or not isinstance(host, str) or "%" in host:
        raise PairingError("invite_invalid")
    ip = ipaddress.ip_address(host)
    if (ip.is_multicast or ip.is_unspecified or (ip.version == 6) != (mode == "ipv6")
            or type(port) is not int or not 1 <= port <= 65535):
        raise PairingError("invite_invalid")
    return {"mode": mode, "host": str(ip), "port": port}


def routes(data):
    other = data.get("alternatives", [])
    if not isinstance(other, list) or len(other) > 2:
        raise PairingError("invite_invalid")
    result = []
    for item in [data, *other]:
        if not isinstance(item, dict):
            raise PairingError("invite_invalid")
        route = endpoint(item.get("mode"), item.get("host"), item.get("port"))
        if not any((r["host"], r["port"]) == (route["host"], route["port"]) for r in result):
            result.append(route)
    return result


def parse_invite(code):
    if not isinstance(code, str):
        raise PairingError("invite_invalid")
    code = code.strip()
    if not code.startswith("SC1-") or len(code) > 8192:
        raise PairingError("invite_invalid")
    try:
        data = json.loads(base64.b64decode(code[4:], altchars=b"-_", validate=True))
        if (not isinstance(data, dict) or data["version"] != 1 or type(data["expires_at"]) is not int
                or not all(isinstance(data[k], str) and len(data[k]) == n
                           for k, n in (("secret", 64), ("invite_id", 32)))):
            raise PairingError("invite_invalid")
        result, *alternatives = routes(data)
        if alternatives:
            result["alternatives"] = alternatives
        result.update(fingerprint=fingerprint(data["server_cert"]), server_cert=data["server_cert"],
                      invite_id=data["invite_id"], secret=data["secret"], expires_at=data["expires_at"])
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise PairingError("invite_invalid") from error
    if time.time() >= result["expires_at"]:
        raise PairingError("invite_expired")
    return result


class PairingStore:
    def __init__(self, directory=None, whitelist=None):
        self.directory = Path(directory or Path.home() / ".smallcloud" / "p2p").resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.identity = self.directory / "identity.pem"
        self.certificate = _identity(self.identity)
        self.fingerprint = fingerprint(self.certificate)
        self.whitelist = whitelist or WhitelistManager(self.directory / "whitelist.txt" if directory else None)
        legacy = self.directory / "peers.json"
        self._data = self._read_pairings()
        if legacy.exists():
            backup = migration_backup(legacy)
            previous = json.loads(legacy.read_text(encoding="utf-8"))
            merged = {key: {**previous[key], **self._data[key]} for key in ("devices", "servers")}
            self._validate(merged)
            self.whitelist.save_pairings(merged)
            legacy.rename(backup)
            self._data = merged
        self._lock = threading.RLock()
        self._pending = {}
        self._invite = None
        self.on_revoke = None

    @staticmethod
    def _validate(data):
        if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ("devices", "servers")):
            raise ValueError("Invalid P2P whitelist")
        for fp, device in data["devices"].items():
            if (device["status"] != "trusted" or device["fingerprint"] != fp
                    or fingerprint(device["certificate"]) != fp
                    or not isinstance(device["name"], str) or not isinstance(device["ip"], str)):
                raise PairingError("invite_invalid")
        for fp, server in data["servers"].items():
            if server["fingerprint"] != fp or fingerprint(server["server_cert"]) != fp:
                raise PairingError("invite_invalid")
            routes(server)

    def _read_pairings(self):
        data = self.whitelist.pairings()
        if data is None:
            return {"devices": {}, "servers": {}}
        self._validate(data)
        return data

    def reload(self):
        with self._lock:
            data = self._read_pairings()
            removed = self._data["devices"].keys() - data["devices"].keys()
            self._data = data
        disconnect = self.on_revoke
        if disconnect:
            for fp in removed:
                disconnect(fp)

    def _save(self, group, fp, record):
        with self._lock:
            entries = self._data[group].copy()
            entries.pop(fp, None)
            if record is not None:
                entries[fp] = record
            updated = {**self._data, group: entries}
            self.whitelist.save_pairings(updated)
            self._data = updated

    def servers(self):
        with self._lock:
            return [s.copy() for s in self._data["servers"].values()]

    def remember(self, target, name):
        saved = {k: target[k] for k in ("host", "port", "mode", "fingerprint", "server_cert")}
        if target.get("alternatives"):
            saved["alternatives"] = target["alternatives"]
        saved["name"] = name
        self._save("servers", saved["fingerprint"], saved)
        return saved

    def devices(self):
        with self._lock:
            return [d.copy() for d in (*self._pending.values(), *self._data["devices"].values())]

    def trusted(self, fp):
        with self._lock:
            return fp in self._data["devices"]

    def issue(self, mode, host, port, alternatives=()):
        data = endpoint(mode, host, port)
        if alternatives:
            data["alternatives"] = routes({**data, "alternatives": list(alternatives)})[1:]
        secret = secrets.token_hex(32)
        data.update(version=1, server_cert=self.certificate, invite_id=secrets.token_hex(16),
                    secret=secret, expires_at=int(time.time()) + 600)
        with self._lock:
            self._invite = (data["invite_id"], hashlib.sha256(secret.encode()).digest(), data["expires_at"])
        return "SC1-" + base64.urlsafe_b64encode(json.dumps(data).encode()).decode()

    def invite_remaining(self):
        with self._lock:
            return max(0, self._invite[2] - int(time.time())) if self._invite else 0

    def cancel_invite(self):
        with self._lock:
            self._invite = None

    def request(self, data, ip):
        with self._lock:
            if not self._invite or self._invite[0] != data.get("invite_id"):
                raise PairingError("invite_invalid")
            if not self.invite_remaining():
                raise PairingError("invite_expired")
            secret = data.get("secret")
            if not isinstance(secret, str) or not secrets.compare_digest(
                    self._invite[1], hashlib.sha256(secret.encode()).digest()):
                raise PairingError("invite_invalid")
            name = data.get("name")
            if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name) <= 128:
                raise PairingError("invite_invalid")
            fp = fingerprint(data.get("certificate"))
            if fp in self._pending:
                raise PairingError("pair_denied")
            self._invite = None
            if not self.trusted(fp):
                self._pending[fp] = dict(name=name, ip=ip, fingerprint=fp, status="pending",
                                         certificate=data["certificate"])
            return fp

    def pending(self, fp):
        with self._lock:
            return fp in self._pending

    def approve(self, fp):
        with self._lock:
            if fp not in self._pending:
                raise PairingError("pair_denied")
            self._save("devices", fp, {**self._pending[fp], "status": "trusted"})
            del self._pending[fp]

    def reject(self, fp):
        with self._lock:
            self._pending.pop(fp, None)

    def rename(self, fp, name):
        with self._lock:
            if not self.trusted(fp) or not name.strip() or not name.isprintable() or len(name) > 128:
                raise PairingError("pair_denied")
            self._save("devices", fp, {**self._data["devices"][fp], "name": name.strip()})

    def revoke(self, fp):
        self._save("devices", fp, None)
        if self.on_revoke:
            self.on_revoke(fp)

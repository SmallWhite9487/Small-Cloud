"""One bounded control request per TLS connection, followed by optional file bytes."""

import hashlib
import ipaddress
import select
import socket
import ssl
import threading
import time
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

import psutil

from .file_manager import ServerFileManager, target
from .p2p_core import Peer, _address, announce, receive_message, send_message
from .p2p_pairing import PairingError, endpoint, fingerprint, routes
from .server_tasks import ServerTasks


def local_addresses(mode):
    found = set()
    for interface in psutil.net_if_addrs().values():
        for item in interface:
            if item.family not in (socket.AF_INET, socket.AF_INET6) or "%" in item.address:
                continue
            ip = ipaddress.ip_address(item.address)
            if (ip.version == 6) != (mode == "ipv6") or ip.is_link_local or ip.is_unspecified:
                continue
            if mode != "lan" or ip.is_private:
                found.add(str(ip))
    return sorted(found, key=lambda addr: (ipaddress.ip_address(addr).is_loopback, addr))


def auto_addresses():
    ipv4 = local_addresses("ipv4")
    ipv6 = local_addresses("ipv6")
    reachable = [ip for ip in ipv4 + ipv6 if not ipaddress.ip_address(ip).is_loopback]
    if reachable:
        ipv4 = [ip for ip in ipv4 if ip in reachable]
        ipv6 = [ip for ip in ipv6 if ip in reachable]
    ipv4.sort(key=lambda ip: not ipaddress.ip_address(ip).is_private)
    ipv6.sort(key=lambda ip: not ipaddress.ip_address(ip).is_global)
    return ipv4, ipv6


def _shutdown(stream):
    try:
        stream.shutdown(socket.SHUT_RDWR)
    except OSError:
        # A worker can close its stream between the snapshot and shutdown.
        pass


class P2PServer:
    def __init__(self, store, uploads_dir, mode, host, port, advertised_host=None,
                 advertised_port=None, broadcast=False, ipv6_host=""):
        self.store = store
        self.root = Path(uploads_dir).resolve()
        if self.root == store.directory or self.root in store.directory.parents or store.directory in self.root.parents:
            raise ValueError("Identity directory must be outside the shared folder")
        self.files = ServerFileManager(self.root)
        self.host = host
        self.port = port
        self.mode = mode
        self.ipv6_host = ipv6_host
        self.advertised_host = advertised_host if mode == "auto" else advertised_host or host
        self.advertised_port = advertised_port or port
        self.broadcast = broadcast and mode in ("lan", "auto")
        self.tasks = ServerTasks()
        self.routes = []
        self.requests = deque(maxlen=100)
        self.status = "server_stopped"
        self.error = ""
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sessions = {}
        self._slots = threading.BoundedSemaphore(48)

    def create_invite(self):
        with self._lock:
            if self.status != "server_running" or self._stop.is_set():
                raise PairingError("peer_unreachable")
            return self.store.issue(**self.routes[0], alternatives=self.routes[1:])

    def _listen(self, stack):
        automatic = not self.host and not self.ipv6_host
        if automatic and self.mode == "auto":
            candidates = auto_addresses()
        elif automatic and self.mode == "lan":
            candidates = (local_addresses("lan"),)
        else:
            candidates = ([self.host], [self.ipv6_host]) if self.mode == "auto" else ([self.host],)
        listeners = []
        self.routes = []
        for index, hosts in enumerate(candidates):
            for host in hosts:
                if not host:
                    continue
                ip = ipaddress.ip_address(host)
                if (ip.version == 6) != (self.mode == "ipv6" or index == 1):
                    raise ValueError("Address family does not match mode")
                try:
                    listener = stack.enter_context(Peer.listen(host, self.port, timeout=0.2))
                    break
                except OSError as error:
                    if not automatic and self.mode != "auto":
                        raise
                    self.requests.append(f"{host}: {error}")
            else:
                continue
            listeners.append(listener)
            self.port = listener.getsockname()[1]
            if self.mode != "auto":
                self.routes.append(endpoint(self.mode, self.advertised_host or host, self.advertised_port or self.port))
            elif ip.version == 6:
                self.routes.append(endpoint("ipv6", host, self.port))
            elif ip.is_private:
                self.routes.append(endpoint("lan", host, self.port))
            else:
                self.routes.append(endpoint("ipv4", host, self.port))
        if not listeners:
            raise OSError("No available listening address")
        if self.mode == "auto":
            ipv4_bound = any(listener.family == socket.AF_INET for listener in listeners)
            self.broadcast = self.broadcast and ipv4_bound
            if ipv4_bound and self.advertised_host:
                self.routes.append(endpoint("ipv4", self.advertised_host, self.advertised_port or self.port))
            self.routes.sort(key=lambda item: ("lan", "ipv6", "ipv4").index(item["mode"]))
        return listeners

    def _disconnect(self, fp=None):
        with self._lock:
            streams = [s for s, identity in self._sessions.items() if fp is None or identity == fp]
        for stream in streams:
            _shutdown(stream)

    def stop(self):
        with self._lock:
            self._stop.set()
            self.store.cancel_invite()
        self._disconnect()

    def start(self):
        self.status = "server_starting"
        self.error = ""
        self.store.on_revoke = self._disconnect
        try:
            with ExitStack() as stack:
                listeners = self._listen(stack)
                self.status = "server_running"
                next_beacon = 0
                with ThreadPoolExecutor(max_workers=48) as pool:
                    while not self._stop.is_set():
                        if self.broadcast and time.monotonic() >= next_beacon:
                            try:
                                announce(self.port)
                            except OSError as error:
                                self.requests.append(f"LAN: {error}")
                            next_beacon = time.monotonic() + 2
                        for listener in select.select(listeners, [], [], 0.2)[0]:
                            try:
                                raw, address = listener.accept()
                            except socket.timeout:
                                continue
                            if self._slots.acquire(blocking=False):
                                pool.submit(self._handle, raw, address[0])
                            else:
                                raw.close()
        except (OSError, ValueError, OverflowError, RuntimeError) as error:
            self.error = str(error)
        finally:
            self.stop()
            self.store.on_revoke = None
            self.status = "server_stopped"

    def _handle(self, raw, ip):
        try:
            with raw:
                raw.settimeout(10)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = ssl.TLSVersion.TLSv1_3
                context.load_cert_chain(self.store.identity)
                # Unauthenticated connections can only submit a pairing request.
                context.verify_mode = ssl.CERT_OPTIONAL
                for device in self.store.devices():
                    if device["status"] == "trusted":
                        context.load_verify_locations(cadata=device["certificate"])
                with context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False) as stream:
                    with self._lock:
                        if self._stop.is_set():
                            return
                        self._sessions[stream] = None
                    try:
                        stream.do_handshake()
                        self._serve(stream, ip)
                    finally:
                        with self._lock:
                            self._sessions.pop(stream, None)
        except (OSError, ValueError, RecursionError, CancelledError) as error:
            self.requests.append(f"{time.strftime('%H:%M:%S')}  {ip}  {type(error).__name__}")
        finally:
            self._slots.release()

    def _serve(self, stream, ip):
        message = receive_message(stream)
        op = message.get("op")
        cert = stream.getpeercert(binary_form=True)
        if not cert and op == "pair":
            self.requests.append(f"{time.strftime('%H:%M:%S')}  {ip}  pair")
            task = self.tasks.start(ip, "pair")
            try:
                self._pair(stream, message, ip)
            finally:
                self.tasks.finish(task)
            return
        fp = hashlib.sha256(cert).hexdigest() if cert else None
        with self._lock:
            self._sessions[stream] = fp
        if not fp or not self.store.trusted(fp):
            send_message(stream, {"error": "pair_denied"})
            return
        if op not in ("connect", "manifest", "file"):
            raise ValueError("Unknown request")
        self.requests.append(f"{time.strftime('%H:%M:%S')}  {ip}  {op}")
        task = self.tasks.start(ip, op, message.get("path", "") if op == "file" else "")
        try:
            self._transfer(stream, op, message, task)
        finally:
            self.tasks.finish(task)

    def _transfer(self, stream, op, message, task):
        if op == "connect":
            send_message(stream, {"status": "ok"})
        elif op == "manifest":
            send_message(stream, {"manifest": self.files.generate_manifest(self._stop)})
        else:
            path = target(self.root, message.get("path"))
            if not path.is_file():
                raise ValueError("Invalid file")
            with path.open("rb") as source:
                size = path.stat().st_size
                self.tasks.begin_transfer(task, size)
                send_message(stream, {"size": size})
                for chunk in iter(lambda: source.read(131072), b""):
                    stream.sendall(chunk)
                    self.tasks.advance(task, len(chunk))

    def _pair(self, stream, message, ip):
        try:
            fp = self.store.request(message, ip)
        except PairingError as error:
            send_message(stream, {"error": str(error)})
            return
        deadline = time.monotonic() + 600
        try:
            while self.store.pending(fp):
                if self._stop.is_set() or time.monotonic() >= deadline:
                    send_message(stream, {"error": "invite_expired"})
                    return
                send_message(stream, {"status": "pending"})
                if receive_message(stream).get("op") != "wait":
                    return
            if self.store.trusted(fp):
                send_message(stream, {"status": "approved", "name": socket.gethostname()})
            else:
                send_message(stream, {"error": "pair_denied"})
        finally:
            self.store.reject(fp)


class P2PClient:
    def __init__(self, store, target_dict):
        self.store = store
        self.target = target_dict.copy()
        self.routes = routes(self.target)
        self.preferred = self.routes[0]
        if fingerprint(self.target["server_cert"]) != self.target["fingerprint"]:
            raise PairingError("cert_mismatch")

    @contextmanager
    def _stream(self, pairing=False, stop=None):
        config = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        config.minimum_version = ssl.TLSVersion.TLSv1_3
        config.check_hostname = False
        config.load_verify_locations(cadata=self.target["server_cert"])
        if not pairing:
            config.load_cert_chain(self.store.identity)
        preferred = self.preferred
        for route in [preferred, *(r for r in self.routes if r != preferred)]:
            if stop is not None and stop.is_set():
                raise PairingError("pair_cancelled")
            family, host = _address(route["host"])
            try:
                with socket.socket(family, socket.SOCK_STREAM) as raw:
                    raw.settimeout(3 if len(self.routes) > 1 else 10)
                    raw.connect((host, route["port"]))
                    secure = config.wrap_socket(raw)
            except ssl.SSLCertVerificationError as error:
                raise PairingError("cert_mismatch") from error
            except ssl.SSLError as error:
                raise PairingError("pair_denied") from error
            except OSError:
                continue
            with secure:
                actual = hashlib.sha256(secure.getpeercert(binary_form=True)).hexdigest()
                if actual != self.target["fingerprint"]:
                    raise PairingError("cert_mismatch")
                self.preferred = route
                secure.settimeout(60)
                yield secure
                return
        raise PairingError("peer_unreachable")

    @staticmethod
    def _response(stream, limit=16384):
        try:
            data = receive_message(stream, limit)
        except ssl.SSLError as error:
            raise PairingError("pair_denied") from error
        if "error" in data:
            key = data["error"]
            raise PairingError(key if key in ("invite_invalid", "invite_expired") else "pair_denied")
        return data

    def pair(self, stop_event, on_pending):
        if stop_event.is_set():
            raise PairingError("pair_cancelled")
        if self.target.get("expires_at", 0) <= time.time():
            raise PairingError("invite_expired")
        with self._stream(pairing=True, stop=stop_event) as stream:
            send_message(stream, {"op": "pair", "invite_id": self.target["invite_id"],
                                  "secret": self.target["secret"], "name": socket.gethostname(),
                                  "certificate": self.store.certificate})
            result = self._response(stream)
            if result.get("status") == "pending":
                on_pending()
            while result.get("status") == "pending":
                if stop_event.wait(0.5):
                    send_message(stream, {"op": "cancel"})
                    raise PairingError("pair_cancelled")
                send_message(stream, {"op": "wait"})
                result = self._response(stream)
            if result.get("status") != "approved":
                raise PairingError("pair_denied")
        name = result.get("name")
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name) <= 128:
            name = self.target["host"]
        self.target = self.store.remember(self.target, name)
        self.connect()
        return self.target.copy()

    def connect(self, stop=None):
        with self._stream(stop=stop) as stream:
            send_message(stream, {"op": "connect"})
            if self._response(stream).get("status") != "ok":
                raise PairingError("pair_denied")

    def manifest(self, stop):
        if stop.is_set():
            raise CancelledError
        with self._stream(stop=stop) as stream:
            send_message(stream, {"op": "manifest"})
            return self._response(stream, 32 * 1024 * 1024).get("manifest")

    @contextmanager
    def download(self, change):
        with self._stream() as stream:
            send_message(stream, {"op": "file", "path": change.name})
            if self._response(stream).get("size") != change.size:
                raise OSError("Size mismatch")
            yield self._blocks(stream, change.size)

    @staticmethod
    def _blocks(stream, remaining):
        while remaining:
            block = stream.recv(min(131072, remaining))
            if not block:
                raise ConnectionError("Incomplete download")
            remaining -= len(block)
            yield block

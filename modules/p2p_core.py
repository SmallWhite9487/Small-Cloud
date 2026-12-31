"""Opt-in direct TCP/TLS connections. No DNS, rendezvous service or relay."""

import ipaddress
import json
import socket
import ssl
import struct
import time
from pathlib import Path


DISCOVERY_PORT = 39001
_BEACON = struct.Struct("!12sH")
_MAGIC = b"SmallCloud/1"


def send_message(stream, data):
    payload = json.dumps(data, separators=(",", ":")).encode()
    if len(payload) > 32 * 1024 * 1024:
        raise ValueError("Message too large")
    stream.sendall(struct.pack("!I", len(payload)) + payload)


def receive_message(stream, limit=16384):
    def read_exact(length):
        data = bytearray()
        while len(data) < length:
            block = stream.recv(min(length - len(data), 131072))
            if not block:
                raise ConnectionError("Peer closed the stream")
            data.extend(block)
        return data

    size, = struct.unpack("!I", read_exact(4))
    if not 0 < size <= limit:
        raise ValueError("Invalid message length")
    message = json.loads(read_exact(size))
    if not isinstance(message, dict):
        raise ValueError("Expected an object")
    return message


def _address(host: str):
    address = ipaddress.ip_address(host)
    if address.is_multicast or "%" in host:
        raise ValueError("Use a numeric IPv4 or IPv6 address without a zone ID")
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    return family, str(address)


class Peer:
    """Trust exactly one pre-exchanged peer certificate in both directions."""

    def __init__(self, certificate: Path, private_key: Path, peer_certificate: Path):
        pem = Path(peer_certificate).read_text(encoding="ascii").strip()
        self._expected = ssl.PEM_cert_to_DER_cert(pem)
        self._client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # The pinned certificate identifies the device, not its current IP.
        self._client.check_hostname = False
        self._server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        for context in (self._client, self._server):
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_verify_locations(cadata=pem)
            context.load_cert_chain(certificate, private_key)

    def _secure(self, stream: socket.socket, incoming: bool) -> ssl.SSLSocket:
        context = self._server if incoming else self._client
        secure = context.wrap_socket(stream, server_side=incoming)
        if secure.getpeercert(binary_form=True) != self._expected:
            secure.close()
            raise ssl.SSLCertVerificationError("Unexpected peer certificate")
        return secure

    @staticmethod
    def listen(host: str, port: int, timeout: float = 10) -> socket.socket:
        """Bind explicitly. Use Peer.accept(listener) for authenticated streams."""
        family, address = _address(host)
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            listener.settimeout(timeout)
            listener.bind((address, port))
            listener.listen()
            return listener
        except (OSError, ValueError, TypeError, OverflowError):
            listener.close()
            raise

    def accept(self, listener: socket.socket) -> ssl.SSLSocket:
        stream, _ = listener.accept()
        with stream:
            stream.settimeout(listener.gettimeout())
            return self._secure(stream, incoming=True)

    def connect(self, host: str, port: int, timeout: float = 10) -> ssl.SSLSocket:
        family, address = _address(host)
        if ipaddress.ip_address(address).is_unspecified or not 1 <= port <= 65535:
            raise ValueError("A concrete peer IP and port are required")
        with socket.socket(family, socket.SOCK_STREAM) as stream:
            stream.settimeout(timeout)
            stream.connect((address, port))
            return self._secure(stream, incoming=False)


def announce(port: int) -> None:
    """Broadcast only the TCP listening port, once, on the local IPv4 LAN."""
    if not 1 <= port <= 65535:
        raise ValueError("Invalid listening port")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        udp.sendto(_BEACON.pack(_MAGIC, port), ("255.255.255.255", DISCOVERY_PORT))


def discover(timeout: float = 3) -> set[tuple[str, int]]:
    """Collect untrusted LAN hints. Discovery never grants access or connects."""
    peers = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("0.0.0.0", DISCOVERY_PORT))
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            udp.settimeout(remaining)
            try:
                data, source = udp.recvfrom(_BEACON.size + 1)
            except socket.timeout:
                break
            if len(data) == _BEACON.size:
                magic, port = _BEACON.unpack(data)
                if magic == _MAGIC and port:
                    peers.add((source[0], port))
    return peers

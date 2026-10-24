import json
import socket
import socketserver
import struct
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_COUNTS: Counter[str] = Counter()
_LOCK = threading.Lock()


def count(key: str) -> int:
    with _LOCK:
        _COUNTS[key] += 1
        return _COUNTS[key]


class HttpServer(ThreadingHTTPServer):
    def get_request(self) -> tuple[socket.socket, Any]:
        connection, address = super().get_request()
        count(f"tcp:{connection.getsockname()[0]}:{self.server_port}")
        return connection, address


class Http6Server(HttpServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class HttpHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        host = self.connection.getsockname()[0]
        count(f"http:{host}:{self.connection.getsockname()[1]}:{self.path}")
        if self.path == "/reset-dns":
            with _LOCK:
                for key in list(_COUNTS):
                    if key.startswith("dns:"):
                        del _COUNTS[key]
            body = b"ok"
        elif self.path == "/stats":
            with _LOCK:
                body = json.dumps(dict(_COUNTS)).encode()
        else:
            body = b"ok"
        targets = {
            "/redirect/private": "http://172.31.250.2/probe",
            "/redirect/dns": "http://private.test/probe",
            "/redirect/loopback": "http://127.0.0.1:8081/probe",
            "/redirect/v6": "http://[fd42:1025::2]/probe",
        }
        self.send_response(302 if self.path in targets else 200)
        if self.path in targets:
            self.send_header("Location", targets[self.path])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def dns_reply(packet: bytes) -> bytes:
    position = 12
    labels = []
    while position < len(packet) and packet[position]:
        length = packet[position]
        if length > 63 or position + length + 1 >= len(packet):
            raise ValueError("invalid dns question")
        labels.append(packet[position + 1 : position + 1 + length].decode("ascii"))
        position += length + 1
    position += 1
    question_type, question_class = struct.unpack("!HH", packet[position : position + 4])
    name = ".".join(labels)
    number = count(f"dns:{name}:{question_type}")
    public = name == "public.test" or (name == "flip.test" and number == 1)
    addresses = (
        ["11.254.254.2" if public else "172.31.250.2"]
        if question_type == 1
        else ["2001:4860:ffff:1025::2" if public else "fd42:1025::2"]
    )
    if name == "mixed.test" and question_type == 1:
        addresses = ["172.31.250.2", "11.254.254.2"]
    answers = bytearray()
    if question_type in {1, 28} and question_class == 1:
        family = socket.AF_INET if question_type == 1 else socket.AF_INET6
        for address in addresses:
            packed = socket.inet_pton(family, address)
            answers.extend(
                b"\xc0\x0c" + struct.pack("!HHIH", question_type, 1, 0, len(packed)) + packed
            )
    else:
        addresses = []
    return (
        packet[:2]
        + struct.pack("!HHHHH", 0x8180, 1, len(addresses), 0, 0)
        + packet[12 : position + 4]
        + answers
    )


class DnsUdp(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        packet, connection = self.request
        connection.sendto(dns_reply(packet), self.client_address)


class DnsTcp(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        size = struct.unpack("!H", self.rfile.read(2))[0]
        reply = dns_reply(self.rfile.read(min(size, 4096)))
        self.wfile.write(struct.pack("!H", len(reply)) + reply)


def run() -> None:
    servers: list[Any] = [
        socketserver.ThreadingUDPServer(("0.0.0.0", 53), DnsUdp),
        socketserver.ThreadingTCPServer(("0.0.0.0", 53), DnsTcp),
    ]
    try:
        for port in (80, 443, 5432, 6379, 5672):
            servers.extend(
                (HttpServer(("0.0.0.0", port), HttpHandler), Http6Server(("::", port), HttpHandler))
            )
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        print("egress fixture ready", flush=True)
        threading.Event().wait()
    finally:
        for server in servers:
            server.server_close()


if __name__ == "__main__":
    run()

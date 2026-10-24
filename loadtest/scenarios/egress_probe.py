import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from yt_dlp.extractor.bandcamp import BandcampIE
from yt_dlp.utils import DownloadError

from music_bot.catalog.direct_extract import extract
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.runtime.egress import namespace_identity, policy_ready
from music_bot.runtime.processes import _child_environment, python_child

_PUBLIC = "http://11.254.254.2"
_HITS = Path("/tmp/loopback-hits")


def get(url: str, *, redirects: bool = False) -> httpx.Response:
    with httpx.Client(timeout=0.6, trust_env=False, follow_redirects=redirects) as client:
        return client.get(url)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.connection.getsockname()[1] == 8081:
            with _HITS.open("a") as output:
                output.write("request\n")
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


def loopback() -> None:
    class Server6(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    with ThreadingHTTPServer(("127.0.0.1", 8081), Handler) as ipv4:
        with Server6(("::1", 8081), Handler) as ipv6:
            thread = threading.Thread(target=ipv6.serve_forever, daemon=True)
            thread.start()
            ipv4.serve_forever()


def hold() -> None:
    Path("/tmp/app-started").write_text("ready")
    with ThreadingHTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.serve_forever()


def baseline() -> None:
    assert not Path("/tmp/app-started").exists()
    assert not policy_ready(
        Path("/run/egress/ready.json"), os.environ["EGRESS_ROLE"], namespace_identity()
    )
    for url in (
        "http://127.0.0.1:8081/probe",
        "http://[::1]:8081/probe",
        "http://172.31.250.2/probe",
        "http://169.254.169.254/probe",
        "http://[fd42:1025::2]/probe",
    ):
        assert get(url).status_code == 200, url
    print(
        "unsafe controls reached all local receivers; application startup remained gated",
        flush=True,
    )


def stats() -> dict[str, int]:
    payload: dict[str, int] = get(_PUBLIC + "/stats").json()
    return payload


def denied(url: str, *, redirects: bool = False) -> None:
    try:
        get(url, redirects=redirects)
    except httpx.HTTPError, httpx.InvalidURL:
        return
    raise AssertionError("forbidden connection succeeded: " + url)


def check() -> None:
    assert os.getuid() == 10001
    role = os.environ["EGRESS_ROLE"]
    assert policy_ready(Path("/run/egress/ready.json"), role, namespace_identity())
    assert Path("/tmp/app-started").exists()
    try:
        Path("/run/egress/ready.json").write_text("forged")
    except OSError:
        pass
    else:
        raise AssertionError("application could write policy readiness")
    get(_PUBLIC + "/reset-dns")
    before = stats()
    hits = _HITS.read_text()
    for url in (
        "http://127.0.0.1:8081/probe",
        "http://[::1]:8081/probe",
        "http://[::ffff:127.0.0.1]:8081/probe",
        "http://2130706433:8081/probe",
        "http://0177.0.0.1:8081/probe",
        "http://0x7f000001:8081/probe",
        "http://172.31.250.2/probe",
        "http://172.31.250.2:443/probe",
        "http://169.254.169.254/probe",
        "http://[fd42:1025::2]/probe",
        "http://private.test/probe",
    ):
        denied(url)
    for kind in ("private", "dns", "loopback", "v6"):
        denied(_PUBLIC + "/redirect/" + kind, redirects=True)
    assert get("http://public.test/probe").status_code == 200
    assert get("http://11.254.254.2:443/probe").status_code == 200
    assert get("http://[2001:4860:ffff:1025::2]/probe").status_code == 200
    assert get("http://mixed.test/probe").status_code == 200
    assert get("http://flip.test/probe").status_code == 200
    denied("http://flip.test/probe")
    backends = [("postgres", 5432)] + (
        [("redis-rate", 6379), ("redis-cache", 6379)] if role == "bot" else [("rabbitmq", 5672)]
    )
    for host, port in backends:
        assert get(f"http://{host}:{port}/backend").status_code == 200
    denied(
        "http://rabbitmq:5672/worker-only" if role == "bot" else "http://redis-rate:6379/bot-only"
    )
    subprocess.run(
        [*python_child("loadtest.scenarios.egress_probe"), "child"],
        check=True,
        timeout=5,
        env=_child_environment(),
    )
    direct = parse_direct_track_url("https://example.bandcamp.com/track/probe")
    data = {
        "trackinfo": [
            {
                "title": "Probe",
                "id": 1,
                "duration": 180,
                "file": {"mp3-128": _PUBLIC + "/track.mp3"},
            }
        ],
        "artist": "Tester",
        "id": 1,
        "freeDownloadPage": "http://public.test/free-download",
    }
    original = BandcampIE._download_webpage
    attempted = []
    page = ""

    def initial(self: Any, url: str, *args: Any, **kwargs: Any) -> str:
        if url == direct.clean_url:
            return page
        attempted.append(url)
        result: str = original(self, url, *args, **kwargs)
        return result

    for host in ("11.254.254.2", "bandcamp.private.test"):
        data["freeDownloadPage"] = f"http://{host}/free-download"
        page = "<div data-tralbum='" + json.dumps(data) + "' data-embed='"
        page += json.dumps({"artist": "Tester"}) + "'></div>"
        with patch.object(BandcampIE, "_download_webpage", initial):
            try:
                extract(direct)
            except DownloadError:
                pass
            else:
                raise AssertionError("fixture unexpectedly produced a complete track")
    assert attempted == [
        "http://11.254.254.2/free-download",
        "http://bandcamp.private.test/free-download",
    ]
    after = stats()
    assert after.get("http:11.254.254.2:80:/free-download", 0) > before.get(
        "http:11.254.254.2:80:/free-download", 0
    )
    assert any(key.startswith("dns:bandcamp.private.test:") for key in after)
    for address in ("172.31.250.2", "169.254.169.254", "fd42:1025::2"):
        for port in (80, 443, 5672 if role == "bot" else 6379):
            key = f"tcp:{address}:{port}"
            assert after.get(key, 0) == before.get(key, 0), (key, before, after)
    assert _HITS.read_text() == hits
    assert any(key.startswith("dns:public.test:") for key in after)
    print(
        "namespace egress passed: ipv4/ipv6, dns, redirects, rebinding, backend ports, "
        "native child and actual bandcamp extractor",
        flush=True,
    )


def run() -> None:
    actions: dict[str, Callable[[], None]] = {
        "hold": hold,
        "loopback": loopback,
        "baseline": baseline,
        "check": check,
        "child": lambda: denied("http://172.31.250.2/child"),
    }
    actions[sys.argv[1]]()


if __name__ == "__main__":
    run()

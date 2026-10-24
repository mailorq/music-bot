import ipaddress
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from music_bot.runtime import egress, egress_policy


@pytest.mark.skipif(sys.platform != "linux", reason="linux namespace and file ownership")
@pytest.mark.parametrize("change", [None, "boot", "cookie", "role", "version", "boolean", "extra"])
def test_readiness_cannot_cross_namespace_role_or_version(
    tmp_path: Path, change: str | None
) -> None:
    identity = egress.namespace_identity()
    record = {"boot": identity[0], "cookie": identity[1], "role": "bot", "version": 1}
    if change in {"boot", "role"}:
        record[change] = "other"
    elif change in {"cookie", "version"}:
        record[change] = 9999999
    elif change == "boolean":
        record["version"] = True
    elif change == "extra":
        record["extra"] = "unexpected"
    ready = tmp_path / "ready.json"
    ready.write_text(json.dumps(record))
    ready.chmod(0o644)
    if os.getuid() == 0:
        assert egress.policy_ready(ready, "bot", identity) is (change is None)
    else:
        assert not egress.policy_ready(ready, "bot", identity)


@pytest.mark.skipif(sys.platform != "linux", reason="linux file safety")
@pytest.mark.parametrize("kind", ["symlink", "fifo", "writable", "oversized", "invalid"])
def test_readiness_rejects_unsafe_files(tmp_path: Path, kind: str) -> None:
    identity = egress.namespace_identity()
    ready = tmp_path / "ready.json"
    data = json.dumps({"boot": identity[0], "cookie": identity[1], "role": "bot", "version": 1})
    if kind == "fifo":
        os.mkfifo(ready)
    elif kind == "symlink":
        source = tmp_path / "source"
        source.write_text(data)
        ready.symlink_to(source)
    else:
        ready.write_text(data if kind == "writable" else "x" * (2049 if kind == "oversized" else 1))
        ready.chmod(0o666 if kind == "writable" else 0o644)
    assert not egress.policy_ready(ready, "bot", identity)


def test_startup_timeout_never_executes_application(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EGRESS_READY_FILE", "/run/egress/ready.json")
    monkeypatch.setenv("EGRESS_ROLE", "bot")
    monkeypatch.setattr(sys, "argv", ["egress", "music-bot"])
    monkeypatch.setattr(egress, "wait_for_policy", Mock(side_effect=TimeoutError("not ready")))
    execute = Mock()
    monkeypatch.setattr(egress.os, "execvp", execute)
    with pytest.raises(TimeoutError):
        egress.run()
    execute.assert_not_called()


def test_wait_has_finite_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(egress, "namespace_identity", lambda: ("boot", 123))
    monkeypatch.setattr(egress, "policy_ready", lambda *args: False)
    with pytest.raises(TimeoutError):
        egress.wait_for_policy(tmp_path / "absent", "worker", timeout=0)
    with pytest.raises(ValueError):
        egress.wait_for_policy(tmp_path / "absent", "invalid", timeout=0)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "localhost",
        "127.0.0.1",
        "169.254.1.1",
        "::1",
        "::",
        "224.1.1.1",
        "1.1.1.1:53",
        "1.1.1.1\naccept",
    ],
)
def test_dns_configuration_rejects_invalid_destinations(value: str) -> None:
    with pytest.raises(ValueError):
        egress_policy.dns_servers(value)


@pytest.mark.parametrize("value", ["0.0.0.0/0\naccept", "example.org", "192.168.1.1/24", "::/129"])
def test_extra_denials_accept_only_canonical_networks(value: str) -> None:
    with pytest.raises(ValueError):
        egress_policy.extra_denials(value)


def test_failed_installation_never_publishes_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ready = tmp_path / "ready.json"
    ready.write_text("old readiness")
    monkeypatch.setattr(egress_policy.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(egress_policy, "namespace_identity", lambda: ("boot", 123))
    monkeypatch.setattr(egress_policy, "backend_endpoints", lambda role: [])
    execute = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, '{"nftables": []}', ""),
            subprocess.CalledProcessError(1, "nft"),
        ]
    )
    monkeypatch.setattr(egress_policy.subprocess, "run", execute)
    with pytest.raises(subprocess.CalledProcessError):
        egress_policy.install("bot", ready, egress_policy.dns_servers("1.1.1.1"), [])
    assert not ready.exists()
    assert execute.call_count == 2


def test_replacement_keeps_denials_before_public_acceptance() -> None:
    rules = egress_policy.render_policy(
        [(ipaddress.ip_address("172.30.0.2"), 5432)],
        egress_policy.dns_servers("1.1.1.1,fd00::53"),
        egress_policy.extra_denials("11.12.0.0/16"),
        replace=True,
    )
    assert rules.startswith("delete table inet music_bot_egress\ntable inet music_bot_egress")
    assert "ct direction reply ct state established" in rules
    assert "ct state established counter accept" not in rules.splitlines()
    assert rules.index("11.12.0.0/16 counter drop") < rules.index("meta nfproto ipv4 tcp dport")
    assert rules.index("127.0.0.0/8") < rules.index("meta nfproto ipv4 tcp dport")
    assert "meta skuid 0 ip6 daddr fd00::53" in rules

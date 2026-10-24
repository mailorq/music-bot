import argparse
import ipaddress
import json
import os
import socket
import subprocess
from pathlib import Path

from music_bot.runtime.egress import POLICY_VERSION, ROLES, namespace_identity

_TABLE = "music_bot_egress"
_BACKENDS = {
    "bot": (("postgres", 5432), ("redis-rate", 6379), ("redis-cache", 6379)),
    "worker": (("postgres", 5432), ("rabbitmq", 5672)),
}
_PRIVATE = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)
_DENY_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "168.63.129.16/32",
)
_DENY_V6 = ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def backend_endpoints(role: str) -> list[tuple[Address, int]]:
    endpoints = set()
    for name, port in _BACKENDS[role]:
        for _, _, _, _, destination in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM):
            address = ipaddress.ip_address(destination[0])
            if not any(address in network for network in _PRIVATE):
                raise ValueError("backend did not resolve to a private address")
            endpoints.add((address, port))
    if not endpoints:
        raise ValueError("missing backend endpoints")
    return sorted(endpoints, key=lambda item: (item[0].version, int(item[0]), item[1]))


def dns_servers(value: str) -> list[Address]:
    if not value or len(value) > 512:
        raise ValueError("invalid egress dns configuration")
    addresses = [ipaddress.ip_address(item.strip()) for item in value.split(",")]
    if len(addresses) > 4 or any(
        address.is_unspecified
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        for address in addresses
    ):
        raise ValueError("invalid egress dns server")
    return addresses


def extra_denials(value: str) -> list[Network]:
    if len(value) > 2048:
        raise ValueError("too many egress denials")
    networks = [ipaddress.ip_network(item.strip()) for item in value.split(",") if item.strip()]
    if len(networks) > 32:
        raise ValueError("too many egress denials")
    return networks


def render_policy(
    endpoints: list[tuple[Address, int]],
    dns: list[Address],
    denials: list[Network],
    *,
    replace: bool,
) -> str:
    lines = [f"delete table inet {_TABLE}"] if replace else []
    lines.extend(
        [
            f"table inet {_TABLE} {{",
            "chain output { type filter hook output priority -150; policy drop;",
            "ct state invalid counter drop",
            "ct direction reply ct state established counter accept",
            "ip daddr 127.0.0.11 meta l4proto { tcp, udp } th dport 53 counter accept",
            "meta l4proto ipv6-icmp ip6 hoplimit 255 icmpv6 type { 135, 136 } counter accept",
        ]
    )
    for address in dns:
        family = "ip" if address.version == 4 else "ip6"
        # docker opens upstream dns sockets in this namespace as root
        lines.append(
            f"meta skuid 0 {family} daddr {address} meta l4proto {{ tcp, udp }} "
            "th dport 53 counter accept"
        )
    for address, port in endpoints:
        if not 1 <= port <= 65535:
            raise ValueError("invalid backend port")
        family = "ip" if address.version == 4 else "ip6"
        lines.append(f"{family} daddr {address} tcp dport {port} counter accept")
    for network in denials:
        family = "ip" if network.version == 4 else "ip6"
        lines.append(f"{family} daddr {network} counter drop")
    lines.extend(
        [
            f"ip daddr {{ {', '.join(_DENY_V4)} }} counter drop",
            f"ip6 daddr {{ {', '.join(_DENY_V6)} }} counter drop",
            "meta nfproto ipv4 tcp dport { 80, 443 } counter accept",
            "ip6 daddr 2000::/3 tcp dport { 80, 443 } counter accept",
            "counter drop",
            "}",
            "}",
        ]
    )
    return "\n".join(lines) + "\n"


def install(role: str, ready: Path, dns: list[Address], denials: list[Network]) -> None:
    if role not in ROLES or os.geteuid() != 0:
        raise ValueError("egress installation requires root and a valid role")
    ready.unlink(missing_ok=True)
    boot, cookie = namespace_identity()
    endpoints = backend_endpoints(role)
    existing = subprocess.run(
        ["nft", "-j", "list", "tables"],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    tables = json.loads(existing.stdout)["nftables"]
    replace = any(
        item.get("table", {}).get("name") == _TABLE and item["table"].get("family") == "inet"
        for item in tables
    )
    rules = render_policy(endpoints, dns, denials, replace=replace)
    subprocess.run(["nft", "-f", "-"], input=rules, text=True, check=True, timeout=10)
    record = {"version": POLICY_VERSION, "role": role, "boot": boot, "cookie": cookie}
    temporary = ready.with_suffix(".tmp")
    with temporary.open("w", encoding="ascii") as output:
        json.dump(record, output)
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(0o644)
    temporary.replace(ready)
    print(f"installed namespace egress policy for {role}", flush=True)


def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=sorted(ROLES))
    arguments = parser.parse_args()
    install(
        arguments.role,
        Path("/run/egress/ready.json"),
        dns_servers(os.environ["EGRESS_DNS_SERVERS"]),
        extra_denials(os.environ.get("EGRESS_DENY_CIDRS", "")),
    )


if __name__ == "__main__":
    run()

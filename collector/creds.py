"""Credential resolution: pick which profiles to try for a host, in order.

Rules are evaluated top-down; the first match yields an ordered candidate list.
Since a host's OS is usually unknown before we authenticate, rules key mainly
on subnet — with a fallback that tries every profile.
"""

from __future__ import annotations

import ipaddress
import socket

from config import Config, CredentialProfile


def _short_hostname(ip: str) -> str | None:
    """Reverse-resolve an IP to its short (NetBIOS-style) hostname, or None.

    Used to machine-qualify a local-account username (`HOSTNAME\\user`) so NTLM
    hits the target's local SAM instead of the domain. Tries DNS PTR first; when
    the collector host can't reach the zone that owns the record, falls back to
    a NetBIOS node status query (UDP/137) that asks the target itself — so a
    collector box with a non-AD resolver still qualifies correctly.
    """
    try:
        name = socket.gethostbyaddr(ip)[0].split(".")[0]
        if name:
            return name
    except Exception:  # noqa: BLE001 — any resolution failure → NetBIOS fallback
        pass
    return _netbios_name(ip)


def _netbios_name(ip: str, timeout: float = 1.0) -> str | None:
    """Ask the target over UDP/137 for its own NetBIOS name. None on any failure
    (unreachable, 137 blocked, malformed response).
    """
    query = (
        b"\x00\x01"                                   # transaction id
        b"\x00\x00"                                   # flags: standard query
        b"\x00\x01\x00\x00\x00\x00\x00\x00"           # QDCOUNT=1
        b"\x20CKAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\x00"   # encoded wildcard "*"
        b"\x00\x21\x00\x01"                           # type=NBSTAT, class=IN
    )
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(query, (ip, 137))
            data, _ = sock.recvfrom(4096)
    except Exception:  # noqa: BLE001 — any network failure → no name
        return None

    # Header (12) + echoed question (34-byte name + 4-byte type/class) = 50.
    # Then the answer RR: name (2-byte compression pointer or echoed 34 bytes),
    # type (2), class (2), TTL (4), RDLENGTH (2), then RDATA starting with
    # NUM_NAMES (1), followed by NUM_NAMES * 18-byte entries (15-byte padded
    # name + 1-byte service suffix + 2-byte flag word).
    pos = 12 + 34 + 4
    if pos >= len(data):
        return None
    pos += 2 if data[pos] == 0xC0 else 34
    pos += 2 + 2 + 4 + 2
    if pos >= len(data):
        return None
    num_names = data[pos]
    pos += 1
    workstation = None
    for _ in range(num_names):
        if pos + 18 > len(data):
            break
        name = data[pos : pos + 15].rstrip(b" \x00").decode("ascii", "ignore")
        suffix = data[pos + 15]
        flags = (data[pos + 16] << 8) | data[pos + 17]
        unique = not (flags & 0x8000)
        if unique and name:
            # 0x20 = File Server Service (what SMB/local-SAM scope keys on).
            if suffix == 0x20:
                return name
            # 0x00 = Workstation Service; usable fallback if no 0x20 present.
            if suffix == 0x00 and workstation is None:
                workstation = name
        pos += 18
    return workstation


def _qualify(ip: str, profiles: list[CredentialProfile]) -> list[CredentialProfile]:
    """Machine-qualify any `qualify` profile with the target's hostname. The DNS
    lookup runs at most once per host, and only when a qualify profile is present."""
    host: str | None = None
    resolved = False
    out: list[CredentialProfile] = []
    for p in profiles:
        bare = "\\" not in p.username and "@" not in p.username
        if p.qualify and bare:
            if not resolved:
                host = _short_hostname(ip)
                resolved = True
            if host:
                out.append(p.model_copy(update={"username": f"{host}\\{p.username}"}))
                continue
        out.append(p)
    return out


def _match(match: dict, ip: str) -> bool:
    if match.get("any"):
        return True
    subnet = match.get("subnet")
    if subnet:
        try:
            if ipaddress.ip_address(ip) not in ipaddress.ip_network(subnet):
                return False
        except ValueError:
            return False
    return True


def resolve_profiles(ip: str, config: Config) -> list[CredentialProfile]:
    by_id = config.profiles_by_id
    for rule in config.rules:
        if _match(rule.match, ip):
            ordered = [by_id[p] for p in rule.try_ if p in by_id]
            if ordered:
                return _qualify(ip, ordered)
    return _qualify(ip, list(config.profiles))  # fallback: try all

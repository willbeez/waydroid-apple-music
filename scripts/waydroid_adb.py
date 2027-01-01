#!/usr/bin/env python3
"""Shared, fail-closed Waydroid IPv4 and ADB target discovery."""

from __future__ import annotations

import argparse
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable


DEFAULT_LEASES_FILE = Path("/var/lib/misc/dnsmasq.waydroid0.leases")


def _valid_ipv4(text: str) -> str | None:
    candidate = text.strip()
    try:
        addr = ipaddress.IPv4Address(candidate)
    except ValueError:
        return None
    return str(addr)


def parse_waydroid_status(output: str | None) -> tuple[bool, str | None, bool]:
    """Return (session_running, unambiguous_ipv4, is_ambiguous) from `waydroid status`."""
    if not output:
        return False, None, False
    running = bool(re.search(r"(?m)^\s*Session:\s*RUNNING\b", output))
    if not running:
        return False, None, False
    raw_matches = re.findall(r"(?m)^\s*IP address:\s*(\S+)\s*$", output)
    valid_ips: list[str] = []
    for raw in raw_matches:
        parsed = _valid_ipv4(raw)
        if parsed is None:
            return True, None, True
        if parsed not in valid_ips:
            valid_ips.append(parsed)
    if len(valid_ips) > 1:
        return True, None, True
    return True, (valid_ips[0] if valid_ips else None), False


def parse_leases_ips(text: str | None) -> list[str]:
    """Return unique valid IPv4 addresses present in a dnsmasq leases file."""
    unique: list[str] = []
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        parsed = _valid_ipv4(fields[2])
        if parsed and parsed not in unique:
            unique.append(parsed)
    return unique


def resolve_waydroid_ip(
    *,
    waydroid_bin: str = "waydroid",
    leases_file: Path | str | None = None,
    status_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
    timeout: float = 3.0,
) -> str | None:
    """Resolve an unambiguous, running Waydroid container IPv4 address.

    Fails closed (returns None) if:
    - `waydroid status` fails or times out (never falls back to stale leases),
    - the Waydroid session is not RUNNING (even if a lease remains on disk),
    - `waydroid status` reports invalid or multiple IP addresses,
    - the dnsmasq leases file contains multiple distinct IPv4 leases (Waydroid
      1.6.3 `waydroid status` returns only the first matching lease), or
    - `waydroid status` and the leases file disagree on the IPv4 address.
    """
    if status_runner is None:
        def _default_status_runner(cmd: list[str], t: float) -> tuple[int, str]:
            try:
                res = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    timeout=t,
                    check=False,
                )
                return res.returncode, res.stdout
            except (OSError, subprocess.SubprocessError):
                return 1, ""
        status_runner = _default_status_runner

    rc, status_stdout = status_runner([waydroid_bin, "status"], timeout)
    if rc != 0:
        return None

    running, status_ip, status_ambiguous = parse_waydroid_status(status_stdout)
    if not running or status_ambiguous:
        return None

    leases_path = Path(
        leases_file
        if leases_file is not None
        else os.environ.get("WAM_LEASES_FILE") or DEFAULT_LEASES_FILE
    )
    lease_ips: list[str] | None = None
    try:
        if leases_path.is_file():
            lease_ips = parse_leases_ips(leases_path.read_text(encoding="utf-8"))
    except OSError:
        lease_ips = None

    if lease_ips is not None:
        if len(lease_ips) > 1:
            # Multiple active/retained DHCP leases -> ambiguous even if status printed one.
            return None
        if len(lease_ips) == 1:
            lease_ip = lease_ips[0]
            if status_ip is not None and status_ip != lease_ip:
                # Contradictory evidence between `waydroid status` and leases file.
                return None
            return status_ip or lease_ip

    return status_ip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_disc = sub.add_parser("discover", help="Print unambiguous running Waydroid IPv4.")
    p_disc.add_argument("--leases-file", type=Path, default=None)
    p_disc.add_argument("--waydroid-bin", default="waydroid")
    args = parser.parse_args(argv)

    ip = resolve_waydroid_ip(
        waydroid_bin=args.waydroid_bin,
        leases_file=args.leases_file,
    )
    if not ip:
        return 1
    print(ip)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

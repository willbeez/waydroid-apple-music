import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import waydroid_adb as ADB  # noqa: E402
import waydroid_resources as RES  # noqa: E402

BRIDGE_SPEC = importlib.util.spec_from_file_location(
    "waydroid_apple_mpris", ROOT / "src" / "waydroid_apple_mpris.py"
)
BRIDGE = importlib.util.module_from_spec(BRIDGE_SPEC)
assert BRIDGE_SPEC.loader is not None
BRIDGE_SPEC.loader.exec_module(BRIDGE)


class WaydroidAdbDiscoveryTests(unittest.TestCase):
    def test_rejects_multi_lease_even_when_status_reports_first_lease(self):
        with tempfile.TemporaryDirectory() as td:
            leases = Path(td) / "dnsmasq.leases"
            leases.write_text(
                "100 aa:bb 192.168.240.112 WayDroid 01\n"
                "200 cc:dd 192.168.240.113 WayDroid 01\n",
                encoding="utf-8",
            )
            # Waydroid 1.6.3 `waydroid status` picks the first matching lease
            status_out = "Session:\tRUNNING\nIP address:\t192.168.240.112\n"
            ip = ADB.resolve_waydroid_ip(
                leases_file=leases,
                status_runner=lambda _cmd, _t: (0, status_out),
            )
            self.assertIsNone(ip)

    def test_rejects_contradictory_status_and_lease_ips(self):
        with tempfile.TemporaryDirectory() as td:
            leases = Path(td) / "dnsmasq.leases"
            leases.write_text(
                "100 aa:bb 192.168.240.113 WayDroid 01\n", encoding="utf-8"
            )
            status_out = "Session:\tRUNNING\nIP address:\t192.168.240.112\n"
            ip = ADB.resolve_waydroid_ip(
                leases_file=leases,
                status_runner=lambda _cmd, _t: (0, status_out),
            )
            self.assertIsNone(ip)

    def test_rejects_status_failure_timeout_stopped_and_invalid_ipv4(self):
        with tempfile.TemporaryDirectory() as td:
            leases = Path(td) / "dnsmasq.leases"
            leases.write_text(
                "100 aa:bb 192.168.240.112 WayDroid 01\n", encoding="utf-8"
            )
            # Failed/timed-out status MUST NOT fall back to retained lease
            self.assertIsNone(
                ADB.resolve_waydroid_ip(
                    leases_file=leases,
                    status_runner=lambda _cmd, _t: (124, ""),
                )
            )
            # STOPPED session with retained lease MUST return None
            self.assertIsNone(
                ADB.resolve_waydroid_ip(
                    leases_file=leases,
                    status_runner=lambda _cmd, _t: (
                        0,
                        "Session:\tSTOPPED\nIP address:\t192.168.240.112\n",
                    ),
                )
            )
            # Invalid IPv4 rejected
            self.assertIsNone(
                ADB.resolve_waydroid_ip(
                    leases_file=Path(td) / "missing.leases",
                    status_runner=lambda _cmd, _t: (
                        0,
                        "Session:\tRUNNING\nIP address:\t999.168.240.112\n",
                    ),
                )
            )
            # Valid running + matching single lease succeeds
            self.assertEqual(
                ADB.resolve_waydroid_ip(
                    leases_file=leases,
                    status_runner=lambda _cmd, _t: (
                        0,
                        "Session:\tRUNNING\nIP address:\t192.168.240.112\n",
                    ),
                ),
                "192.168.240.112",
            )

    def test_resources_backend_pins_serial_and_aborts_on_ip_change_or_disconnect(self):
        with tempfile.TemporaryDirectory() as td:
            leases = Path(td) / "dnsmasq.leases"
            leases.write_text(
                "100 aa:bb 192.168.240.112 WayDroid 01\n", encoding="utf-8"
            )

            # 1. Explicit serial going offline MUST abort and never substitute another IP
            calls: list[list[str]] = []

            def runner_explicit(cmd: list[str], _t: float) -> RES.CommandResult:
                calls.append(cmd)
                if cmd[1:] == ["status"]:
                    return RES.CommandResult(
                        0, "Session:\tRUNNING\nIP address:\t192.168.240.112\n"
                    )
                return RES.CommandResult(1, "", "device offline")

            backend_exp = RES.WaydroidBackend(
                adb_bin="adb",
                adb_serial="192.168.240.99:5555",
                leases_file=leases,
                runner=runner_explicit,
            )
            with self.assertRaises(RuntimeError):
                backend_exp.ensure_adb()
            self.assertFalse(
                any("192.168.240.112:5555" in c for c in calls), calls
            )

            # 2. Dynamically discovered serial aborts if IP changes between read and write
            current_ip = ["192.168.240.112"]

            def runner_ip_change(cmd: list[str], _t: float) -> RES.CommandResult:
                if cmd[1:] == ["status"]:
                    return RES.CommandResult(
                        0, f"Session:\tRUNNING\nIP address:\t{current_ip[0]}\n"
                    )
                if "get-state" in cmd:
                    return RES.CommandResult(0, "device\n")
                return RES.CommandResult(0, "")

            backend_dyn = RES.WaydroidBackend(
                adb_bin="adb",
                leases_file=leases,
                runner=runner_ip_change,
            )
            self.assertEqual(backend_dyn.ensure_adb(), "192.168.240.112:5555")

            # IP changes mid-operation -> next ensure_adb() MUST abort!
            current_ip[0] = "192.168.240.113"
            leases.write_text(
                "200 cc:dd 192.168.240.113 WayDroid 01\n", encoding="utf-8"
            )
            with self.assertRaises(RuntimeError):
                backend_dyn.ensure_adb()

    def test_mpris_bridge_uses_shared_fail_closed_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            leases = Path(td) / "dnsmasq.leases"
            leases.write_text(
                "100 aa:bb 192.168.240.112 WayDroid 01\n", encoding="utf-8"
            )
            bridge = object.__new__(BRIDGE.WaydroidAppleMusic)
            bridge._run = lambda _args, timeout=5: None  # failed status
            with mock.patch.object(BRIDGE, "LEASES_FILE", str(leases)):
                self.assertIsNone(bridge._waydroid_ip())


if __name__ == "__main__":
    unittest.main()

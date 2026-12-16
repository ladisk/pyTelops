"""Tests for ``pytelops doctor`` (no camera: fake sysfs/proc trees and mocks)."""

import io
import json
import socket
import struct
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pyGigEVision import GVCPError
from pyGigEVision.standard import (
    REG_CCP,
    REG_SC_DEST_ADDR,
    REG_SC_HOST_PORT,
    REG_SC_PACKET_DELAY,
    REG_SC_PACKET_SIZE,
)

import pyTelops
from pyTelops import doctor
from pyTelops import registers as reg
from pyTelops.cli import main


def test_package_is_from_worktree():
    assert (Path(pyTelops.__file__).parent / "doctor.py").exists()


def make_nic(root, name, vid=None, pid=None, driver="r8152", carrier="1", port="1-2"):
    net = root / "class" / "net" / name
    net.mkdir(parents=True)
    (net / "carrier").write_text(carrier + "\n")
    (net / "mtu").write_text("1500\n")
    if vid:
        usb = root / "devices" / "usb1" / port
        iface = usb / f"{port}:1.0"
        iface.mkdir(parents=True)
        (usb / "idVendor").write_text(vid + "\n")
        (usb / "idProduct").write_text(pid + "\n")
        (net / "device").symlink_to(iface)
        drv = root / "bus" / "drivers" / driver
        drv.mkdir(parents=True, exist_ok=True)
        (iface / "driver").symlink_to(drv)
    return net


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(doctor.sys, "platform", "linux")


# Fake sysfs trees use USB interface names such as "1-2:1.0"; Windows forbids ":".
posix_paths = pytest.mark.skipif(sys.platform == "win32", reason="sysfs paths contain ':'")


class TestAdapters:
    def run(self, tmp_path, addrs=None):
        return doctor.check_adapters(str(tmp_path), host_ipv4=lambda: addrs or {})

    @posix_paths
    def test_asix_cdc_ncm_warns_with_port(self, tmp_path, linux):
        make_nic(tmp_path, "enp1", "0b95", "1790", "cdc_ncm", port="3-1")
        (res,) = self.run(tmp_path)
        assert res["status"] == "warn"
        assert "ASIX 0b95:1790 on cdc_ncm" in res["detail"]
        assert "/sys/bus/usb/devices/3-1/bConfigurationValue" in res["fix"]

    @posix_paths
    def test_asix_vendor_driver_ok(self, tmp_path, linux):
        make_nic(tmp_path, "enp1", "0b95", "1790", "ax88179_178a")
        (res,) = self.run(tmp_path)
        assert res["status"] == "ok"

    @posix_paths
    def test_tplink_warns(self, tmp_path, linux):
        make_nic(tmp_path, "enp1", "2357", "0601", "r8152")
        (res,) = self.run(tmp_path)
        assert res["status"] == "warn"
        assert "drops most stream packets" in res["fix"]

    def test_link_local_without_carrier_listed(self, tmp_path, linux):
        make_nic(tmp_path, "eth9", carrier="0")
        (res,) = self.run(tmp_path, {"eth9": ["169.254.1.2"]})
        assert res["status"] == "ok"
        assert "carrier down" in res["detail"]

    def test_no_interfaces_warns(self, tmp_path, linux):
        make_nic(tmp_path, "eth9", carrier="0")
        (res,) = self.run(tmp_path)
        assert res["status"] == "warn"

    def test_skip_off_linux(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "win32")
        (res,) = self.run(tmp_path)
        assert res["status"] == "skip"

    def test_adapters_link_up_helper(self):
        assert doctor._adapters_link_up([]) is None
        assert doctor._adapters_link_up([doctor._chk("adapters", "skip", "Linux only")]) is None
        assert (
            doctor._adapters_link_up(
                [doctor._chk("adapter enp1", "ok", "on r8152, carrier up, mtu 1500")]
            )
            is True
        )
        assert (
            doctor._adapters_link_up(
                [doctor._chk("adapter eth9", "ok", "on ?, carrier down, mtu 1500, link-local")]
            )
            is False
        )
        assert (
            doctor._adapters_link_up(
                [
                    doctor._chk(
                        "adapters", "warn", "no interface with a link-local address or carrier"
                    )
                ]
            )
            is False
        )


class TestRmem:
    def test_low_warns(self, tmp_path, linux):
        p = tmp_path / "rmem_max"
        p.write_text("212992\n")
        res = doctor.check_rmem(str(p))
        assert res["status"] == "warn"
        assert "sudo sysctl -w net.core.rmem_max=16777216" in res["fix"]

    def test_enough_ok(self, tmp_path, linux):
        p = tmp_path / "rmem_max"
        p.write_text("16777216\n")
        assert doctor.check_rmem(str(p))["status"] == "ok"


class TestRouteAndArp:
    def test_route_mismatch(self):
        ctx = {"ip": "169.254.1.1", "interface_ip": "169.254.1.2"}
        with patch.object(doctor, "_find_local_ip_for", return_value="10.8.0.2"):
            assert doctor.check_route(ctx)["status"] == "warn"

    def test_route_match(self):
        ctx = {"ip": "169.254.1.1", "interface_ip": "169.254.1.2"}
        with patch.object(doctor, "_find_local_ip_for", return_value="169.254.1.2"):
            assert doctor.check_route(ctx)["status"] == "ok"

    HDR = "IP address       HW type     Flags       HW address            Mask     Device\n"

    def test_arp_missing(self, tmp_path, linux):
        p = tmp_path / "arp"
        p.write_text(self.HDR)
        with patch.object(doctor, "_host_ipv4", return_value={"enp1": ["169.254.1.2"]}):
            res = doctor.check_arp({"ip": "169.254.1.1", "interface_ip": "169.254.1.2"}, str(p))
        assert res["status"] == "warn"
        assert "promisc on" in res["fix"] and "enp1" in res["fix"]

    def test_arp_incomplete(self, tmp_path, linux):
        p = tmp_path / "arp"
        p.write_text(self.HDR + "169.254.1.1 0x1 0x0 00:00:00:00:00:00 * enp1\n")
        assert doctor.check_arp({"ip": "169.254.1.1"}, str(p))["status"] == "warn"

    def test_arp_ok(self, tmp_path, linux):
        p = tmp_path / "arp"
        p.write_text(self.HDR + "169.254.1.1 0x1 0x2 aa:bb:cc:dd:ee:ff * enp1\n")
        assert doctor.check_arp({"ip": "169.254.1.1"}, str(p))["status"] == "ok"


CAM = {
    "ip": "169.254.1.1",
    "mac": "aa:bb",
    "model": "FAST M3k",
    "serial": "123",
    "device_version": "1.0",
    "interface_ip": "169.254.1.2",
    "reachable": True,
}


class TestDiscovery:
    def test_none_fails(self):
        with patch.object(doctor, "discover", return_value=[]):
            res = doctor.check_discovery({})
        assert res["status"] == "fail" and "power-cycle" in res["fix"]

    def test_unreachable_warns(self):
        with patch.object(doctor, "discover", return_value=[dict(CAM, reachable=False)]):
            res = doctor.check_discovery({})
        assert res["status"] == "warn" and "force_ip" in res["fix"]

    def test_ok_fills_ctx(self):
        ctx = {}
        with patch.object(doctor, "discover", return_value=[CAM]):
            assert doctor.check_discovery(ctx)["status"] == "ok"
        assert ctx["firmware"] == "1.0" and ctx["interface_ip"] == "169.254.1.2"

    def test_ip_not_found_keeps_ip_for_probe(self):
        ctx = {}
        with patch.object(doctor, "discover", return_value=[CAM]):
            res = doctor.check_discovery(ctx, ip="169.254.9.9")
        assert res["status"] == "fail" and ctx["ip"] == "169.254.9.9"
        assert "169.254.1.1" in res["fix"]
        assert "link-local IP" in res["fix"]
        assert "--wait" in res["fix"]

    @pytest.mark.parametrize("link_up", [True, None])
    def test_none_fix_leads_with_boot_wait_when_link_up_or_unknown(self, link_up):
        with patch.object(doctor, "discover", return_value=[]):
            res = doctor.check_discovery({}, link_up=link_up)
        assert res["status"] == "fail"
        fix = res["fix"]
        assert "wait 1-2 minutes" in fix
        assert "--wait" in fix
        assert "power-cycle" in fix
        assert fix.index("wait 1-2 minutes") < fix.index("power-cycle")

    def test_none_fix_leads_with_cable_and_power_when_link_down(self):
        with patch.object(doctor, "discover", return_value=[]):
            res = doctor.check_discovery({}, link_up=False)
        assert res["status"] == "fail"
        fix = res["fix"]
        assert "Ethernet cable" in fix and "camera power" in fix
        assert "wait 1-2 minutes" in fix
        assert fix.index("Ethernet cable") < fix.index("wait 1-2 minutes")

    def test_wait_retries_and_stops_early_when_camera_appears(self, capsys):
        clock = [0.0]
        sleeps = []
        timeouts = []
        replies = [[], [], [CAM]]

        def fake_discover(*, timeout=2.0):
            timeouts.append(timeout)
            clock[0] += 0.5
            return replies.pop(0)

        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        ctx = {}
        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(doctor.time, "sleep", side_effect=fake_sleep),
        ):
            res = doctor.check_discovery(ctx, wait=20.0)

        assert res["status"] == "ok"
        assert ctx["ip"] == CAM["ip"]
        assert ctx["_discovery_attempts"] == 3
        assert timeouts == [2.0, 2.0, 2.0]
        assert sleeps == [2.0, 2.0]
        assert capsys.readouterr().out == ""

    def test_wait_writes_progress_to_stream_and_not_stdout(self, capsys):
        clock = [0.0]
        replies = [[], [], [CAM]]

        def fake_discover(*, timeout=2.0):
            clock[0] += 1.0
            return replies.pop(0)

        def fake_sleep(dt):
            clock[0] += dt

        buf = io.StringIO()
        ctx = {}
        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(doctor.time, "sleep", side_effect=fake_sleep),
        ):
            res = doctor.check_discovery(ctx, wait=20.0, progress=buf)

        assert res["status"] == "ok"
        lines = buf.getvalue().splitlines()
        assert lines == [
            "waiting for the camera to boot (1s of 20s)...",
            "waiting for the camera to boot (4s of 20s)...",
        ]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_wait_respects_deadline_and_fails(self):
        clock = [0.0]
        timeouts = []
        sleeps = []

        def fake_discover(*, timeout=2.0):
            timeouts.append(timeout)
            clock[0] += timeout
            return []

        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(doctor.time, "sleep", side_effect=fake_sleep),
        ):
            res = doctor.check_discovery({}, wait=5.0, link_up=True)

        assert res["status"] == "fail"
        assert timeouts == [2.0, 2.0]
        assert sleeps == [1.0]
        assert clock[0] == pytest.approx(5.0)

    def test_wait_short_remaining_runs_final_probe_instead_of_sleeping(self):
        clock = [0.0]
        timeouts = []
        sleeps = []
        replies = [[], [CAM]]

        def fake_discover(*, timeout=2.0):
            timeouts.append(timeout)
            clock[0] += timeout
            return replies.pop(0)

        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        ctx = {}
        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(doctor.time, "sleep", side_effect=fake_sleep),
        ):
            res = doctor.check_discovery(ctx, wait=3.0, link_up=True)

        assert res["status"] == "ok"
        assert ctx["ip"] == CAM["ip"]
        assert timeouts == [2.0, 1.0]
        assert sleeps == []
        assert clock[0] == pytest.approx(3.0)

    def test_wait_never_passes_non_positive_timeout_on_clock_race(self):
        # Monotonic readings:
        # 0.0 (start) -> 0.0 (probe_start #1) -> 2.0 (probe_elapsed #1)
        # -> 2.5 (post-probe remaining=0.5 <= 2.0, skip sleep)
        # -> 3.1 (probe_start #2: clock raced past deadline=3.0 -> must break!)
        ticks = iter([0.0, 0.0, 2.0, 2.5, 3.1])
        timeouts = []

        def fake_discover(*, timeout=2.0):
            timeouts.append(timeout)
            return []

        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: next(ticks)),
            patch.object(doctor.time, "sleep") as mock_sleep,
        ):
            res = doctor.check_discovery({}, wait=3.0)

        assert res["status"] == "fail"
        assert timeouts == [2.0]
        assert all(t > 0.0 for t in timeouts)
        mock_sleep.assert_not_called()

    def test_wait_with_ip_waits_for_target_and_reports_other_ips_on_timeout(self):
        target_cam = dict(CAM, ip="169.254.9.9")
        clock = [0.0]
        replies = [[CAM], [CAM, target_cam]]

        def fake_discover(*, timeout=2.0):
            clock[0] += 0.5
            return replies.pop(0)

        ctx = {}
        with (
            patch.object(doctor, "discover", side_effect=fake_discover),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(
                doctor.time, "sleep", side_effect=lambda dt: clock.__setitem__(0, clock[0] + dt)
            ),
        ):
            res = doctor.check_discovery(ctx, ip="169.254.9.9", wait=10.0)
        assert res["status"] == "ok"
        assert ctx["ip"] == "169.254.9.9"

        # Now target never appears while another camera replies.
        clock[0] = 0.0
        with (
            patch.object(
                doctor,
                "discover",
                side_effect=lambda *, timeout=2.0: (
                    clock.__setitem__(0, clock[0] + timeout) or [CAM]
                ),
            ),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(
                doctor.time, "sleep", side_effect=lambda dt: clock.__setitem__(0, clock[0] + dt)
            ),
        ):
            res = doctor.check_discovery({}, ip="169.254.9.9", wait=3.0)
        assert res["status"] == "fail"
        assert "169.254.1.1" in res["fix"]

    @pytest.mark.parametrize("bad_wait", [-1, -0.1, float("nan"), float("inf"), float("-inf")])
    def test_rejects_invalid_wait(self, bad_wait):
        with pytest.raises(ValueError, match="non-negative finite"):
            doctor.check_discovery({}, wait=bad_wait)


def ip_int(ip):
    return struct.unpack(">I", socket.inet_aton(ip))[0]


def fake_client(values, timeout_on=None):
    """Mock GVCPClient whose read_reg answers from *values*."""
    client = MagicMock()

    def read(addr):
        if timeout_on == "all":
            raise GVCPError("Timeout waiting for ACK")
        return values.get(addr, 0)

    client.read_reg.side_effect = read
    return client


IDLE = {reg.REG_TDC_STATUS: 0, reg.REG_DEVICE_NOT_READY: 0}


class TestProbe:
    def probe(self, values, timeout_on=None, stream=False):
        client = fake_client(values, timeout_on)
        ctx = {"ip": "169.254.1.1", "interface_ip": "169.254.1.2"}
        with (
            patch.object(doctor, "GVCPClient", return_value=client) as cls,
            patch.object(doctor, "_host_ipv4", return_value={"enp1": ["169.254.1.2"]}),
            patch("pyTelops.doctor.socket.socket"),
        ):
            res = doctor.check_probe(ctx, stream)
        return res, ctx, client, cls

    def test_idle_ok_read_only_never_writes(self):
        v = {
            **IDLE,
            reg.REG_MEMORY_BUFFER_MODE: reg.MemoryBufferMode.ON,
            reg.REG_MEMORY_BUFFER_STATUS: reg.MemoryBufferStatus.HOLDING,
            reg.REG_MEMORY_BUFFER_DOWNLOAD_MODE: reg.MemoryBufferDownloadMode.OFF,
        }
        res, ctx, client, _ = self.probe(v)
        assert res["status"] == "ok"
        client.connect.assert_called_once_with(control=False)
        client.disconnect.assert_called_once()
        client.write_reg.assert_not_called()
        assert ctx["ready"] is True and ctx["acquiring"] is False
        assert ctx["regs"]["buffer_status"] == reg.MemoryBufferStatus.HOLDING
        assert ctx["regs"]["buffer_download"] == reg.MemoryBufferDownloadMode.OFF

    def test_acquiring_foreign_dest_warns(self):
        v = {
            reg.REG_TDC_STATUS: reg.TDC_ACQUISITION_STARTED,
            REG_SC_HOST_PORT: 5000,
            REG_SC_DEST_ADDR: ip_int("10.0.0.9"),
        }
        res, ctx, *_ = self.probe(v)
        assert res["status"] == "warn"
        assert "streaming to 10.0.0.9:5000" in res["detail"]
        assert "not an address of this host" in res["detail"]
        assert "acquisition_started" in ctx["tdc_flags"]

    def test_acquiring_own_dest(self):
        v = {
            reg.REG_TDC_STATUS: reg.TDC_ACQUISITION_STARTED,
            REG_SC_HOST_PORT: 5000,
            REG_SC_DEST_ADDR: ip_int("169.254.1.2"),
        }
        res, *_ = self.probe(v)
        assert res["status"] == "warn" and "not an address" not in res["detail"]

    def test_acquiring_with_stream_flag_not_warned(self):
        v = {reg.REG_TDC_STATUS: reg.TDC_ACQUISITION_STARTED, REG_SC_HOST_PORT: 5000}
        res, *_ = self.probe(v, stream=True)
        assert res["status"] == "ok"

    def test_not_ready_decoded(self):
        v = {reg.REG_TDC_STATUS: reg.TDC_WAITING_FOR_COOLER, reg.REG_DEVICE_NOT_READY: 1}
        res, *_ = self.probe(v)
        assert res["status"] == "warn" and "waiting_for_cooler" in res["detail"]

    def test_timeout_fails(self):
        res, *_ = self.probe({}, timeout_on="all")
        assert res["status"] == "fail" and "power-cycle" in res["fix"]

    def test_controlled_warns(self):
        v = {**IDLE, REG_CCP: 2}
        res, ctx, *_ = self.probe(v)
        assert res["status"] == "warn" and "another application" in res["detail"]
        assert ctx["controlled"] is True

    def test_no_ip_skips(self):
        assert doctor.check_probe({})["status"] == "skip"


class FakeCam:
    """Camera double with a scripted frame sequence."""

    def __init__(self, infos, connect_exc=None, buffer_status=reg.MemoryBufferStatus.IDLE):
        self.infos = list(infos)
        self.connect_exc = connect_exc
        self._gvcp = MagicMock()
        self._gvcp.read_reg.side_effect = lambda a: {
            REG_SC_PACKET_SIZE: 0x5DC,
            REG_SC_PACKET_DELAY: 7,
        }[a]
        self._gvsp = MagicMock()
        self._gvsp.get_frame_with_info.side_effect = lambda timeout: (
            (None, self.infos.pop(0)) if self.infos else None
        )
        self.frame_rate = 100.0
        self.disconnect = MagicMock()
        self.acquisition_start = MagicMock()
        self.acquisition_stop = MagicMock()
        self.buffer_status = MagicMock(return_value=buffer_status)

    def connect(self, timeout, cooling_timeout):
        if self.connect_exc:
            raise self.connect_exc

    def sensor_temperature(self, loc):
        return 80.5


def frames(ids, complete=True):
    return [
        {"block_id": i, "complete": complete, "missing_packets": 0 if complete else 3} for i in ids
    ]


def stream(cam, regs=None, n=5):
    ctx = {"ip": "169.254.1.1", "interface_ip": "169.254.1.2", "regs": regs or {}}
    with patch.object(doctor, "Camera", return_value=cam):
        return doctor.check_stream(ctx, n), ctx


class TestStream:
    def test_skip_trigger(self):
        res, _ = stream(FakeCam([]), {"trigger": 1})
        assert res["status"] == "skip" and "trigger" in res["detail"]

    @pytest.mark.parametrize(
        "probe_status",
        [
            reg.MemoryBufferStatus.DEACTIVATED,
            reg.MemoryBufferStatus.IDLE,
            reg.MemoryBufferStatus.HOLDING,
        ],
    )
    def test_buffer_on_idle_or_holding_runs_without_touching_buffer_mode(self, probe_status):
        cam = FakeCam(frames(range(1, 6)), buffer_status=probe_status)
        regs = {
            "trigger": 0,
            "buffer": int(reg.MemoryBufferMode.ON),
            "buffer_status": int(probe_status),
            "buffer_download": int(reg.MemoryBufferDownloadMode.OFF),
        }
        res, _ = stream(cam, regs)
        assert res["status"] == "ok" and "5/5" in res["detail"]
        cam.buffer_status.assert_called_once()
        written_addrs = [call.args[0] for call in cam._gvcp.write_reg.call_args_list]
        assert reg.REG_MEMORY_BUFFER_MODE not in written_addrs

    @pytest.mark.parametrize(
        "download_mode",
        [reg.MemoryBufferDownloadMode.SEQUENCE, reg.MemoryBufferDownloadMode.IMAGE],
    )
    def test_buffer_download_mode_warns(self, download_mode):
        cam = FakeCam([])
        res, _ = stream(cam, {"buffer": 1, "buffer_download": int(download_mode)})
        assert res["status"] == "warn"
        assert "download mode" in res["detail"]
        assert res["fix"]
        assert doctor.exit_code([res]) == 1
        assert doctor.report_dict([res], {})["problems"] == [res]
        cam.acquisition_start.assert_not_called()

    @pytest.mark.parametrize(
        "busy_status",
        [
            reg.MemoryBufferStatus.RECORDING,
            reg.MemoryBufferStatus.UPDATING,
            reg.MemoryBufferStatus.TRANSMITTING,
            reg.MemoryBufferStatus.DEFRAGGING,
        ],
    )
    def test_buffer_busy_in_probe_warns(self, busy_status):
        cam = FakeCam([])
        res, _ = stream(
            cam,
            {"buffer": 1, "buffer_status": int(busy_status), "buffer_download": 0},
        )
        assert res["status"] == "warn"
        assert busy_status.name in res["detail"]
        assert res["fix"]
        assert doctor.exit_code([res]) == 1
        cam.acquisition_start.assert_not_called()

    @pytest.mark.parametrize(
        "busy_status",
        [
            reg.MemoryBufferStatus.RECORDING,
            reg.MemoryBufferStatus.UPDATING,
            reg.MemoryBufferStatus.TRANSMITTING,
            reg.MemoryBufferStatus.DEFRAGGING,
        ],
    )
    def test_buffer_busy_after_refresh_warns_before_acquisition(self, busy_status):
        cam = FakeCam(frames(range(1, 6)), buffer_status=busy_status)
        regs = {
            "trigger": 0,
            "buffer": 1,
            "buffer_status": int(reg.MemoryBufferStatus.IDLE),
            "buffer_download": 0,
        }
        res, _ = stream(cam, regs)
        assert res["status"] == "warn"
        assert busy_status.name in res["detail"]
        assert res["fix"]
        assert doctor.exit_code([res]) == 1
        cam.buffer_status.assert_called_once()
        cam.acquisition_start.assert_not_called()
        cam.acquisition_stop.assert_not_called()
        cam.disconnect.assert_called_once()

    def test_buffer_acquiring_in_probe_warns_without_connecting(self):
        ctx = {
            "ip": "169.254.1.1",
            "interface_ip": "169.254.1.2",
            "regs": {
                "trigger": 0,
                "buffer": 1,
                "buffer_status": int(reg.MemoryBufferStatus.IDLE),
                "buffer_download": 0,
                "tdc": reg.TDC_ACQUISITION_STARTED,
            },
        }
        with patch.object(doctor, "Camera") as cls:
            res = doctor.check_stream(ctx, 5)
        assert res["status"] == "warn"
        assert "acquisition is running" in res["detail"]
        assert res["fix"]
        assert doctor.exit_code([res]) == 1
        cls.assert_not_called()

    @pytest.mark.parametrize(
        "exc",
        [GVCPError("transient"), ValueError("99 is not a valid MemoryBufferStatus")],
    )
    def test_buffer_refresh_error_does_not_crash(self, exc):
        cam = FakeCam(frames(range(1, 6)))
        cam.buffer_status.side_effect = exc
        regs = {
            "trigger": 0,
            "buffer": 1,
            "buffer_status": int(reg.MemoryBufferStatus.HOLDING),
            "buffer_download": 0,
        }
        res, _ = stream(cam, regs)
        assert res["status"] == "ok" and "5/5" in res["detail"]

    def test_skip_without_probe(self):
        assert doctor.check_stream({"ip": "1.2.3.4"})["status"] == "skip"

    def test_ok(self):
        cam = FakeCam(frames(range(1, 6)))
        res, ctx = stream(cam, {"trigger": 0, "buffer": 0})
        assert res["status"] == "ok" and "5/5" in res["detail"]
        assert "bad-pixel replacement" in res["detail"]
        assert ctx["temperature_c"] == 80.5

    def test_first_frame_waits_for_start_delay(self):
        cam = FakeCam(frames([1, 2, 3]))
        seen = []
        orig = cam._gvsp.get_frame_with_info.side_effect

        def rec(timeout):
            seen.append(timeout)
            return orig(timeout)

        cam._gvsp.get_frame_with_info.side_effect = rec
        stream(cam, n=3)
        # 100 fps -> per-frame timeout 2.0 s; the first frame also waits 2.1 s.
        assert seen[0] == pytest.approx(4.1)
        assert seen[1:] == [pytest.approx(2.0)] * 2

    def test_zero_frames_fails_and_restores(self):
        cam = FakeCam([])
        res, _ = stream(cam, {"trigger": 0, "buffer": 0})
        assert res["status"] == "fail" and "power-cycle" in res["fix"]
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_SIZE, 0x5DC)
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 7)
        cam.disconnect.assert_called_once()

    def test_incomplete_warns(self):
        cam = FakeCam(frames(range(1, 6), complete=False))
        res, _ = stream(cam, {})
        assert res["status"] == "warn" and "5 incomplete" in res["detail"]

    def test_dropped_warns(self):
        cam = FakeCam(frames([1, 2, 5, 6, 7]))
        res, _ = stream(cam, {})
        assert res["status"] == "warn" and "2 dropped" in res["detail"]

    def test_error_midway_restores_and_disconnects(self):
        cam = FakeCam(frames([1]))
        cam._gvsp.get_frame_with_info.side_effect = RuntimeError("boom")
        res, _ = stream(cam, {})
        assert res["status"] == "fail" and "boom" in res["detail"]
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 7)
        cam.disconnect.assert_called_once()

    def test_not_ready_warns(self):
        cam = FakeCam([], connect_exc=TimeoutError("cooling"))
        res, _ = stream(cam, {})
        assert res["status"] == "warn" and "not ready" in res["detail"]
        cam.disconnect.assert_called_once()

    def test_access_denied_warns(self):
        cam = FakeCam([], connect_exc=GVCPError("x", 0x8006))
        res, _ = stream(cam, {})
        assert res["status"] == "warn" and "holds control" in res["detail"]


class TestRunAndReport:
    def test_check_exception_becomes_fail(self):
        res = doctor._safe("x", lambda: 1 / 0)
        assert res["status"] == "fail" and "ZeroDivisionError" in res["detail"]

    def test_exit_codes(self):
        mk = lambda *s: [doctor._chk("a", x) for x in s]  # noqa: E731
        assert doctor.exit_code(mk("ok", "skip")) == 0
        assert doctor.exit_code(mk("ok", "warn")) == 1
        assert doctor.exit_code(mk("warn", "fail")) == 2

    def test_format_line(self):
        line = doctor.format_line(doctor._chk("adapter e", "warn", "d", "f"))
        assert line == "[WARN] adapter e: d -> fix: f"

    def test_run_doctor_no_camera(self, tmp_path):
        rm = tmp_path / "rmem"
        rm.write_text("16777216")
        with (
            patch.object(doctor, "discover", return_value=[]),
            patch.object(doctor, "_host_ipv4", return_value={}),
        ):
            checks, camera = doctor.run_doctor(sysfs_root=str(tmp_path), rmem_path=str(rm))
        names = {c["name"]: c["status"] for c in checks}
        assert names["discovery"] == "fail" and names["probe"] == "skip"
        assert camera["ip"] is None

    def test_run_doctor_wait_refreshes_stale_adapter_warning(self, tmp_path, linux):
        net = make_nic(tmp_path, "enp1", carrier="0")
        rm = tmp_path / "rmem"
        rm.write_text("16777216")
        arp = tmp_path / "arp"
        arp.write_text(TestRouteAndArp.HDR + "169.254.1.1 0x1 0x2 aa:bb:cc:dd:ee:ff * enp1\n")

        clock = [0.0]
        calls = [0]
        booted = [False]

        def fake_discover_boot(*, timeout=2.0):
            calls[0] += 1
            clock[0] += 0.5
            if calls[0] == 1:
                return []
            (net / "carrier").write_text("1\n")
            booted[0] = True
            return [CAM]

        def fake_host_ipv4():
            return {"enp1": ["169.254.1.2"]} if booted[0] else {}

        client = fake_client(IDLE)
        with (
            patch.object(doctor, "discover", side_effect=fake_discover_boot),
            patch.object(doctor, "_host_ipv4", side_effect=fake_host_ipv4),
            patch.object(doctor, "_find_local_ip_for", return_value="169.254.1.2"),
            patch.object(doctor, "GVCPClient", return_value=client),
            patch.object(doctor.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(
                doctor.time,
                "sleep",
                side_effect=lambda dt: clock.__setitem__(0, clock[0] + dt),
            ),
        ):
            checks, camera = doctor.run_doctor(
                sysfs_root=str(tmp_path), rmem_path=str(rm), arp_path=str(arp), wait=10.0
            )

        assert doctor.exit_code(checks) == 0
        assert camera["ip"] == "169.254.1.1"
        assert not any(c["name"] == "adapters" for c in checks)
        adapter_check = next(c for c in checks if c["name"] == "adapter enp1")
        assert adapter_check["status"] == "ok" and "carrier up" in adapter_check["detail"]

    def test_run_doctor_wait_refreshes_adapters_on_first_attempt_with_existing_ok_nic(
        self, tmp_path, linux
    ):
        make_nic(tmp_path, "eth0", carrier="1")
        cam_net = make_nic(tmp_path, "enp1", carrier="0")
        rm = tmp_path / "rmem"
        rm.write_text("16777216")
        arp = tmp_path / "arp"
        arp.write_text(TestRouteAndArp.HDR + "169.254.1.1 0x1 0x2 aa:bb:cc:dd:ee:ff * enp1\n")

        booted = [False]

        def fake_discover_first_attempt(*, timeout=2.0):
            # Camera NIC comes up during the very first discovery window.
            (cam_net / "carrier").write_text("1\n")
            booted[0] = True
            return [CAM]

        def fake_host_ipv4():
            addrs = {"eth0": ["192.168.1.10"]}
            if booted[0]:
                addrs["enp1"] = ["169.254.1.2"]
            return addrs

        client = fake_client(IDLE)
        with (
            patch.object(doctor, "discover", side_effect=fake_discover_first_attempt),
            patch.object(doctor, "_host_ipv4", side_effect=fake_host_ipv4),
            patch.object(doctor, "_find_local_ip_for", return_value="169.254.1.2"),
            patch.object(doctor, "GVCPClient", return_value=client),
        ):
            checks, camera = doctor.run_doctor(
                sysfs_root=str(tmp_path), rmem_path=str(rm), arp_path=str(arp), wait=10.0
            )

        assert doctor.exit_code(checks) == 0
        assert camera["ip"] == "169.254.1.1"
        cam_adapter = next(c for c in checks if c["name"] == "adapter enp1")
        assert cam_adapter["status"] == "ok" and "carrier up" in cam_adapter["detail"]

    @pytest.mark.parametrize("bad_wait", [-1, float("nan"), float("inf")])
    def test_run_doctor_rejects_invalid_wait(self, bad_wait):
        with pytest.raises(ValueError, match="non-negative finite"):
            doctor.run_doctor(wait=bad_wait)


class TestCLI:
    def patched(self, checks, camera=None):
        return patch("pyTelops.doctor.run_doctor", return_value=(checks, camera or {"ip": None}))

    def test_json_shape_and_only_stdout(self, capsys):
        checks = [
            doctor._chk("a", "ok"),
            doctor._chk("b", "warn", "d", "f"),
            doctor._chk("c", "skip"),
        ]
        with self.patched(checks, {"ip": "1.2.3.4"}):
            code = main(["doctor", "--json"])
        out = capsys.readouterr().out
        data = json.loads(out)
        assert code == 1
        assert data["summary"] == {"ok": 1, "warn": 1, "fail": 0, "skip": 1}
        assert [p["name"] for p in data["problems"]] == ["b"]
        assert data["camera"]["ip"] == "1.2.3.4"
        assert out.count("\n") == 1

    def test_human_output_and_exit_fail(self, capsys):
        with self.patched([doctor._chk("x", "fail", "bad", "do it")]):
            assert main(["doctor"]) == 2
        assert "[FAIL] x: bad -> fix: do it" in capsys.readouterr().out

    def test_args_forwarded(self):
        with self.patched([doctor._chk("x", "ok")]) as m:
            assert main(["doctor", "--ip", "1.2.3.4", "--stream", "--frames", "7"]) == 0
        m.assert_called_once_with(ip="1.2.3.4", stream=True, frames=7, wait=0.0, progress=None)

    def test_json_silent_with_prints_inside(self, capsys):
        def noisy(**kw):
            with doctor._quiet():
                print("progress noise")
            return [doctor._chk("x", "ok")], {}

        with patch("pyTelops.doctor.run_doctor", side_effect=noisy):
            main(["doctor", "--json"])
        json.loads(capsys.readouterr().out)

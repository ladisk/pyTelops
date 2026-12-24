import json
import socket
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import psutil

from pyTelops.connection import (
    ConnectionReport,
    ProbeInfo,
    TrialResult,
    _adapter_descriptions,
    _host_interfaces,
    _is_usb_adapter,
    _link_local_warning,
    _rank_trials,
    _read_nic_info,
    tune_connection,
)
from pyTelops.errors import DownloadStats


class TestLinkLocalWarning:
    """The link-local/VPN warning must not false-fire on a normal direct link."""

    def test_single_link_local_no_warning(self):
        # A single link-local NIC IS the normal direct camera connection.
        assert _link_local_warning([("Ethernet 7", "169.254.27.140")]) is None

    def test_no_link_local_no_warning(self):
        assert _link_local_warning([("Ethernet", "192.168.1.5")]) is None

    def test_multiple_link_local_warns(self):
        w = _link_local_warning([("Ethernet 7", "169.254.27.140"), ("Tailscale", "169.254.83.107")])
        assert w is not None
        assert "local_ip" in w

    def test_vpn_named_adapter_warns(self):
        # Tailscale up on a routed (non-link-local) address alongside the camera.
        w = _link_local_warning(
            [("Ethernet 7", "169.254.27.140"), ("Tailscale", "100.102.181.121")]
        )
        assert w is not None


class TestIsUsbAdapter:
    """USB detection must use the adapter description, not just the NIC name."""

    def test_asix_description_detected(self):
        assert _is_usb_adapter("Ethernet 7", "ASIX USB to Gigabit Ethernet") is True

    def test_plain_ethernet_not_usb(self):
        assert _is_usb_adapter("Ethernet", "Intel(R) Ethernet Connection I219-V") is False

    def test_usb_in_name_detected(self):
        assert _is_usb_adapter("USB Ethernet", "") is True

    def test_realtek_usb_dongle_detected(self):
        assert _is_usb_adapter("Ethernet 3", "Realtek USB GbE Family Controller") is True


def test_rank_prefers_zero_drops_over_speed():
    fast_lossy = TrialResult(
        packet_size=8000,
        bitrate_mbps=1000,
        socket_buffer=0,
        throughput_mbps=900.0,
        pct_incomplete=0.5,
    )
    slow_clean = TrialResult(
        packet_size=1500,
        bitrate_mbps=500,
        socket_buffer=0,
        throughput_mbps=400.0,
        pct_incomplete=0.0,
    )
    ranked = _rank_trials([fast_lossy, slow_clean])
    assert ranked[0] is slow_clean


def test_rank_breaks_ties_by_throughput():
    a = TrialResult(
        packet_size=1500,
        bitrate_mbps=500,
        socket_buffer=0,
        throughput_mbps=400.0,
        pct_incomplete=0.0,
    )
    b = TrialResult(
        packet_size=1500,
        bitrate_mbps=1000,
        socket_buffer=0,
        throughput_mbps=650.0,
        pct_incomplete=0.0,
    )
    ranked = _rank_trials([a, b])
    assert ranked[0] is b


def test_connection_report_recommended_is_top_rank():
    a = TrialResult(
        packet_size=1500,
        bitrate_mbps=300,
        socket_buffer=0,
        throughput_mbps=250.0,
        pct_incomplete=0.0,
    )
    b = TrialResult(
        packet_size=1500,
        bitrate_mbps=1000,
        socket_buffer=0,
        throughput_mbps=600.0,
        pct_incomplete=0.0,
    )
    report = ConnectionReport.from_trials([a, b], probe=None, warnings=[])
    assert report.recommended["bitrate_mbps"] == 1000
    assert report.recommended["packet_size"] == 1500


def _mock_cam():
    cam = MagicMock()
    cam._probe_max_packet_size.return_value = 1500
    return cam


def test_tune_connection_probe_only_skips_downloads():
    cam = _mock_cam()
    report = tune_connection(cam, probe_only=True)
    assert report.sweep == []
    cam.buffer_download.assert_not_called()
    assert report.probe is not None
    assert report.probe.max_packet_size == 1500


def test_tune_connection_sweeps_and_recommends():
    cam = _mock_cam()

    def run(**kwargs):
        bitrate = kwargs.get("bitrate_mbps", 1000)
        cam.last_download_stats = DownloadStats(
            n_frames=300,
            n_incomplete=0,
            throughput_mbps=bitrate * 0.6,
            elapsed_s=1.0,
            packet_size_used=kwargs.get("packet_size", 1500),
            bitrate_used=bitrate,
        )
        return np.ones((300, 4, 4), np.uint16)

    cam.buffer_download.side_effect = run
    report = tune_connection(
        cam,
        candidate_packet_sizes=[1500],
        candidate_bitrates=[300, 1000],
        socket_buffers=[0],
        test_frames=300,
    )
    assert report.recommended["bitrate_mbps"] == 1000
    assert len(report.sweep) == 2


def test_connection_report_apply_sets_kwargs_on_cam():
    cam = MagicMock()
    report = ConnectionReport(
        recommended={"packet_size": 4000, "bitrate_mbps": 700, "socket_buffer": 0}
    )
    returned = report.apply(cam)
    assert returned == {"packet_size": 4000, "bitrate_mbps": 700, "socket_buffer": 0}
    assert cam.recommended_download_kwargs == returned
    assert cam.recommended_download_kwargs is not report.recommended


def test_tune_connection_defaults_and_probe_exception():
    cam = MagicMock()
    cam._probe_max_packet_size.side_effect = RuntimeError("probe timeout")

    def run(**kwargs):
        cam.last_download_stats = DownloadStats(
            n_frames=10,
            n_incomplete=0,
            throughput_mbps=500.0,
            elapsed_s=0.1,
            packet_size_used=kwargs["packet_size"],
            bitrate_used=kwargs["bitrate_mbps"],
        )
        return np.zeros((10, 2, 2), np.uint16)

    cam.buffer_download.side_effect = run
    report = tune_connection(cam, test_frames=10)
    # Probe failed -> ceiling defaults to 1500, default bitrates=[1000, 700, 500, 300]
    assert report.probe.max_packet_size is None
    assert len(report.sweep) == 4
    assert {t.packet_size for t in report.sweep} == {1500}


def test_tune_connection_nonzero_socket_buffer_warns_and_handles_download_errors():
    cam = _mock_cam()
    calls = {"n": 0}

    def run(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("socket error")
        if calls["n"] == 2:
            cam.last_download_stats = None
            return None
        cam.last_download_stats = DownloadStats(
            n_frames=10,
            n_incomplete=0,
            throughput_mbps=450.0,
            elapsed_s=0.1,
            packet_size_used=1500,
            bitrate_used=300,
        )
        return np.zeros((10, 2, 2), np.uint16)

    cam.buffer_download.side_effect = run
    report = tune_connection(
        cam,
        candidate_packet_sizes=[1500],
        candidate_bitrates=[1000, 700, 300],
        socket_buffers=[1048576],
        test_frames=10,
    )
    assert any("socket_buffers" in w for w in report.warnings)
    assert any("trial ps=1500 br=1000 failed: socket error" in w for w in report.warnings)
    assert len(report.sweep) == 1
    assert report.recommended["bitrate_mbps"] == 300


def test_tune_connection_read_nic_info_invoked(monkeypatch):
    cam = _mock_cam()
    called = []
    monkeypatch.setattr(
        "pyTelops.connection._read_nic_info",
        lambda c, p, w: called.append((c, p, w)),
    )
    tune_connection(cam, probe_only=True, read_nic_info=True)
    assert len(called) == 1


def test_host_interfaces_exception_returns_empty(monkeypatch):
    def boom():
        raise RuntimeError("psutil failure")

    monkeypatch.setattr(psutil, "net_if_addrs", boom)
    assert _host_interfaces() == []


def test_adapter_descriptions_non_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert _adapter_descriptions() == {}


def test_adapter_descriptions_windows_single_dict_and_error(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    payload = json.dumps(
        {"Name": "Ethernet 7", "InterfaceDescription": "ASIX USB to Gigabit Ethernet"}
    )
    with patch("subprocess.run", return_value=SimpleNamespace(stdout=payload)):
        assert _adapter_descriptions() == {"Ethernet 7": "ASIX USB to Gigabit Ethernet"}

    with patch("subprocess.run", side_effect=OSError("no powershell")):
        assert _adapter_descriptions() == {}


class TestReadNicInfo:
    def test_missing_psutil_warns(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "psutil", None)
        probe = ProbeInfo()
        warnings = []
        _read_nic_info(MagicMock(), probe, warnings)
        assert any("psutil is not installed" in w for w in warnings)

    def test_matches_local_ip_and_warns_on_usb(self, monkeypatch):
        cam = MagicMock(_local_ip="169.254.27.140")
        probe = ProbeInfo()
        warnings = []
        monkeypatch.setattr(
            psutil,
            "net_if_addrs",
            lambda: {
                "Ethernet 7": [SimpleNamespace(family=socket.AF_INET, address="169.254.27.140")]
            },
        )
        monkeypatch.setattr(
            psutil,
            "net_if_stats",
            lambda: {"Ethernet 7": SimpleNamespace(isup=True, speed=1000)},
        )
        monkeypatch.setattr(
            "pyTelops.connection._adapter_descriptions",
            lambda: {"Ethernet 7": "ASIX USB to Gigabit Ethernet"},
        )
        _read_nic_info(cam, probe, warnings)
        assert probe.adapter_name == "Ethernet 7"
        assert probe.link_speed_mbps == 1000
        assert probe.is_usb_adapter is True
        assert any("issue #8" in w for w in warnings)

    def test_fallback_to_first_up_nic_and_no_matching_nic(self, monkeypatch):
        cam = MagicMock(_local_ip="")
        probe = ProbeInfo()
        warnings = []
        monkeypatch.setattr(psutil, "net_if_addrs", lambda: {})
        monkeypatch.setattr(
            psutil,
            "net_if_stats",
            lambda: {
                "DownNIC": SimpleNamespace(isup=False, speed=1000),
                "Ethernet": SimpleNamespace(isup=True, speed=1000),
            },
        )
        monkeypatch.setattr(
            "pyTelops.connection._adapter_descriptions",
            lambda: {"Ethernet": "Intel(R) I219-V"},
        )
        _read_nic_info(cam, probe, warnings)
        assert probe.adapter_name == "Ethernet"
        assert probe.is_usb_adapter is False
        assert warnings == []

        # No up NIC with speed -> returns without modifying probe
        probe2 = ProbeInfo()
        monkeypatch.setattr(
            psutil,
            "net_if_stats",
            lambda: {"DownNIC": SimpleNamespace(isup=False, speed=0)},
        )
        _read_nic_info(cam, probe2, warnings)
        assert probe2.adapter_name is None

    def test_internal_exception_swallowed(self, monkeypatch):
        probe = ProbeInfo()
        warnings = []
        monkeypatch.setattr(psutil, "net_if_stats", MagicMock(side_effect=RuntimeError("boom")))
        _read_nic_info(MagicMock(), probe, warnings)
        assert probe.adapter_name is None

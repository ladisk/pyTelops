"""Tests for CLI commands (no camera needed for most)."""

import contextlib
import sys
from unittest.mock import MagicMock, patch

import pytest

from pyTelops.cli import main


class TestCLIParser:
    """Test argument parsing and help."""

    def test_no_args_shows_help(self, capsys):
        result = main([])
        assert result == 0

    def test_version(self, capsys):
        with pytest.raises(SystemExit, match="0"):
            main(["--version"])

    def test_discover_command(self):
        with patch("pyTelops.camera.discover", return_value=[]):
            result = main(["discover"])
            assert result == 1  # no cameras found

    def test_discover_finds_camera(self, capsys):
        mock_cam = {
            "ip": "169.254.1.1",
            "manufacturer": "Telops",
            "model": "FAST M3k",
            "serial": "123",
            "device_version": "1.0",
        }
        with patch("pyTelops.camera.discover", return_value=[mock_cam]):
            result = main(["discover"])
            assert result == 0
            output = capsys.readouterr().out
            assert "Telops" in output
            assert "169.254.1.1" in output

    def test_setup_windows(self, capsys):
        with patch("platform.system", return_value="Windows"):
            result = main(["setup"])
            assert result == 0
            output = capsys.readouterr().out
            assert "firewall" in output.lower() or "Firewall" in output

    def test_setup_linux(self, capsys):
        with patch("platform.system", return_value="Linux"):
            result = main(["setup"])
            assert result == 0
            output = capsys.readouterr().out
            assert "rmem" in output or "UDP" in output

    def test_grab_no_camera(self):
        mock_cam = MagicMock()
        mock_cam.grab.return_value = None
        with patch("pyTelops.camera.Camera") as mock_cam_cls:
            mock_cam_cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            mock_cam_cls.return_value.__exit__ = MagicMock(return_value=False)
            result = main(["grab"])
            assert result == 1  # failed to grab


class TestLiveSignals:
    """cmd_live turns SIGTERM/SIGHUP into SystemExit and restores handlers."""

    def _run(self, live_side_effect=None):
        import signal

        seen = {}
        mock_cam = MagicMock()

        def live(**kw):
            seen["term"] = signal.getsignal(signal.SIGTERM)
            if hasattr(signal, "SIGHUP"):
                seen["hup"] = signal.getsignal(signal.SIGHUP)
            if live_side_effect:
                raise live_side_effect

        mock_cam.live_view.side_effect = live
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            with contextlib.suppress(KeyboardInterrupt):
                main(["live"])
        return seen

    def test_handlers_installed_then_restored(self):
        import signal

        before_term = signal.getsignal(signal.SIGTERM)
        before_hup = signal.getsignal(signal.SIGHUP) if hasattr(signal, "SIGHUP") else None
        seen = self._run()
        assert seen["term"] is not before_term
        with pytest.raises(SystemExit):
            seen["term"](signal.SIGTERM, None)
        if before_hup is not None:
            assert seen["hup"] is not before_hup
            with pytest.raises(SystemExit):
                seen["hup"](signal.SIGHUP, None)
        assert signal.getsignal(signal.SIGTERM) is before_term
        if before_hup is not None:
            assert signal.getsignal(signal.SIGHUP) is before_hup

    def test_handlers_restored_after_error(self):
        import signal

        before = signal.getsignal(signal.SIGTERM)
        self._run(live_side_effect=KeyboardInterrupt())
        assert signal.getsignal(signal.SIGTERM) is before

    def test_worker_thread_skips_signal_handlers(self):
        import threading

        errors: list[BaseException] = []
        mock_cam = MagicMock()

        def worker():
            try:
                with patch("pyTelops.camera.Camera") as cls:
                    cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
                    cls.return_value.__exit__ = MagicMock(return_value=False)
                    assert main(["live"]) == 0
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join()

        assert errors == []
        mock_cam.live_view.assert_called_once()

    def test_live_forwards_default_packet_delay_none(self):
        mock_cam = MagicMock()
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            assert main(["live"]) == 0
        mock_cam.live_view.assert_called_once_with(
            colormap="inferno",
            scale=2,
            reference=None,
            boxes=[],
            edge_percentile=90.0,
            packet_delay=None,
        )

    @pytest.mark.parametrize("delay", [0, 2000])
    def test_live_forwards_explicit_packet_delay(self, delay):
        mock_cam = MagicMock()
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            assert main(["live", "--packet-delay", str(delay)]) == 0
        mock_cam.live_view.assert_called_once_with(
            colormap="inferno",
            scale=2,
            reference=None,
            boxes=[],
            edge_percentile=90.0,
            packet_delay=delay,
        )

    def test_live_rejects_negative_packet_delay_before_connecting(self, capsys):
        with patch("pyTelops.camera.Camera") as cls:
            rc = main(["live", "--packet-delay", "-1"])
        assert rc == 2
        cls.assert_not_called()
        assert "--packet-delay" in capsys.readouterr().err

    def test_setup_linux_mentions_usb_adapters(self, capsys):
        with patch("platform.system", return_value="Linux"):
            assert main(["setup"]) == 0
        assert "USB Ethernet" in capsys.readouterr().out


class TestDoctorCLI:
    def test_doctor_exit_code_and_line(self, capsys):
        checks = [{"name": "rmem_max", "status": "warn", "detail": "low", "fix": "sudo sysctl"}]
        with patch("pyTelops.doctor.run_doctor", return_value=(checks, {})):
            assert main(["doctor"]) == 1
        assert "[WARN] rmem_max: low -> fix: sudo sysctl" in capsys.readouterr().out

    def test_doctor_wait_flag_defaults_to_60(self):
        checks = [{"name": "discovery", "status": "ok", "detail": "ok", "fix": ""}]
        with patch("pyTelops.doctor.run_doctor", return_value=(checks, {})) as run:
            assert main(["doctor", "--wait"]) == 0
        run.assert_called_once_with(
            ip=None, stream=False, frames=20, wait=60.0, progress=sys.stderr
        )

    def test_doctor_wait_explicit_seconds(self):
        checks = [{"name": "discovery", "status": "ok", "detail": "ok", "fix": ""}]
        with patch("pyTelops.doctor.run_doctor", return_value=(checks, {})) as run:
            assert main(["doctor", "--wait", "30"]) == 0
        run.assert_called_once_with(
            ip=None, stream=False, frames=20, wait=30.0, progress=sys.stderr
        )

    def test_doctor_wait_json_disables_progress(self, capsys):
        checks = [{"name": "discovery", "status": "ok", "detail": "ok", "fix": ""}]
        with patch("pyTelops.doctor.run_doctor", return_value=(checks, {})) as run:
            assert main(["doctor", "--wait", "--json"]) == 0
        run.assert_called_once_with(ip=None, stream=False, frames=20, wait=60.0, progress=None)
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out.count("\n") == 1

    @pytest.mark.parametrize("bad_wait", ["-1", "nan", "inf"])
    def test_doctor_wait_rejects_invalid(self, bad_wait):
        with pytest.raises(SystemExit) as exc:
            main(["doctor", "--wait", bad_wait])
        assert exc.value.code == 2


class TestMcpCommand:
    def test_parser_accepts_options(self):
        from pyTelops import cli

        with patch.object(cli, "cmd_mcp", return_value=0) as cmd:
            assert main(["mcp", "--data-dir", "/tmp/x", "--simulate"]) == 0
        args = cmd.call_args[0][0]
        assert args.data_dir == "/tmp/x" and args.simulate is True

    def test_missing_extra_gives_install_hint(self, capsys, monkeypatch):
        import sys

        for name in [
            m for m in sys.modules if m == "mcp" or m.startswith(("mcp.", "pyTelops.mcp"))
        ]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setitem(sys.modules, "mcp", None)  # makes "import mcp" raise ImportError
        assert main(["mcp"]) == 1
        captured = capsys.readouterr()
        assert "pip install" in captured.err and "pyTelops[mcp]" in captured.err
        assert captured.out == ""

    @pytest.mark.parametrize("missing", ["anyio", "pydantic"])
    def test_missing_dependency_of_extra_gives_install_hint(self, capsys, monkeypatch, missing):
        import sys

        for name in [m for m in sys.modules if m.startswith("pyTelops.mcp")]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setitem(sys.modules, missing, None)
        assert main(["mcp"]) == 1
        assert "pyTelops[mcp]" in capsys.readouterr().err


class TestLiveReferenceCLI:
    """CLI parsing, forwarding, and fail-fast validation for live reference overlay."""

    def test_forwards_reference_boxes_and_edge_percentile(self, tmp_path):
        import numpy as np

        ref_arr = np.arange(16 * 20, dtype=np.uint16).reshape(16, 20)
        ref_path = tmp_path / "ref.npy"
        np.save(ref_path, ref_arr)

        mock_cam = MagicMock()
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            rc = main(
                [
                    "live",
                    "--reference",
                    str(ref_path),
                    "--box",
                    "2,10,4,16",
                    "--box",
                    "10,15,0,8",
                    "--edge-percentile",
                    "95.0",
                ]
            )

        assert rc == 0
        mock_cam.live_view.assert_called_once()
        kwargs = mock_cam.live_view.call_args.kwargs
        assert kwargs["boxes"] == [(2, 10, 4, 16), (10, 15, 0, 8)]
        assert kwargs["edge_percentile"] == 95.0
        assert isinstance(kwargs["reference"], np.ndarray)
        assert kwargs["reference"].dtype == np.float32
        np.testing.assert_array_equal(kwargs["reference"], ref_arr.astype(np.float32))

    def test_invalid_box_fails_fast_before_camera(self):
        with (
            patch("pyTelops.camera.Camera") as cls,
            pytest.raises(ValueError, match="Invalid box"),
        ):
            main(["live", "--box", "20,10,0,5"])
        cls.assert_not_called()

    def test_missing_reference_fails_fast_before_camera(self, tmp_path):
        missing = tmp_path / "does_not_exist.npy"
        with (
            patch("pyTelops.camera.Camera") as cls,
            pytest.raises(FileNotFoundError),
        ):
            main(["live", "--reference", str(missing)])
        cls.assert_not_called()

    def test_invalid_edge_percentile_fails_fast_before_camera(self):
        with (
            patch("pyTelops.camera.Camera") as cls,
            pytest.raises(ValueError, match="edge_percentile"),
        ):
            main(["live", "--edge-percentile", "100"])
        cls.assert_not_called()


class TestIntegrationCLI:
    """Tests for `pytelops integration` and `--find-max`."""

    def test_read_current_integration_time_text_and_json(self, capsys):
        import json

        mock_cam = MagicMock()
        mock_cam.integration_time = 125.5
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            assert main(["integration", "--ip", "169.254.1.10"]) == 0
        cls.assert_called_once_with(ip="169.254.1.10")
        assert "125.5" in capsys.readouterr().out

        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            assert main(["integration", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data == {"integration_time_us": 125.5}

    def test_find_max_text_and_json_output(self, capsys):
        import json

        from pyTelops import IntegrationProbeStep, SpecialPixel

        steps = [
            IntegrationProbeStep(
                integration_time_us=100.0,
                max_count=42000,
                special_pixels={},
                bad_fraction=0.0,
                saturated=False,
                n_frames=5,
            ),
            IntegrationProbeStep(
                integration_time_us=200.0,
                max_count=65535,
                special_pixels={SpecialPixel.SATURATED: 12},
                bad_fraction=0.015,
                saturated=True,
                n_frames=5,
            ),
        ]
        mock_cam = MagicMock()
        mock_cam.max_unsaturated_integration_time.return_value = (145.0, steps)

        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            rc = main(
                [
                    "integration",
                    "--find-max",
                    "--start",
                    "100",
                    "--stop",
                    "500",
                    "--step",
                    "2.5",
                    "--max-bad-fraction",
                    "0.01",
                    "--frames",
                    "3",
                    "--margin",
                    "5.0",
                    "--settle",
                    "0.5",
                    "--no-apply",
                ]
            )
        assert rc == 0
        mock_cam.max_unsaturated_integration_time.assert_called_once_with(
            start_us=100.0,
            stop_us=500.0,
            step_us=2.5,
            max_bad_fraction=0.01,
            n_frames=3,
            margin_us=5.0,
            settle_s=0.5,
            apply=False,
        )
        out = capsys.readouterr().out
        assert "145" in out
        assert "not applied" in out
        assert "SATURATED=12" in out

        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            rc = main(["integration", "--find-max", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["integration_time_us"] == 145.0
        assert len(payload["steps"]) == 2
        assert payload["steps"][1]["special_pixels"] == {"SATURATED": 12}
        assert payload["steps"][1]["saturated"] is True

    @pytest.mark.parametrize(
        "bad_argv",
        [
            ["integration", "--find-max", "--step", "0"],
            ["integration", "--find-max", "--step", "-1"],
            ["integration", "--find-max", "--step", "nan"],
            ["integration", "--find-max", "--frames", "0"],
            ["integration", "--find-max", "--max-bad-fraction", "-0.1"],
            ["integration", "--find-max", "--max-bad-fraction", "1.5"],
            ["integration", "--find-max", "--margin", "-5"],
            ["integration", "--find-max", "--settle", "-0.1"],
            ["integration", "--find-max", "--start", "0"],
            ["integration", "--find-max", "--stop", "-10"],
            ["integration", "--find-max", "--start", "200", "--stop", "100"],
        ],
    )
    def test_find_max_bad_args_exit_2_before_connecting(self, bad_argv, capsys):
        with patch("pyTelops.camera.Camera") as cls:
            rc = main(bad_argv)
        assert rc == 2
        cls.assert_not_called()
        assert "Error:" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("Already saturated at start_us=200 us"),
            ValueError("requires a calibrated mode"),
        ],
    )
    def test_find_max_search_error_exits_1(self, exc, capsys):
        mock_cam = MagicMock()
        mock_cam.max_unsaturated_integration_time.side_effect = exc
        with patch("pyTelops.camera.Camera") as cls:
            cls.return_value.__enter__ = MagicMock(return_value=mock_cam)
            cls.return_value.__exit__ = MagicMock(return_value=False)
            rc = main(["integration", "--find-max"])
        assert rc == 1
        assert str(exc) in capsys.readouterr().err

"""Unit tests for LiveView lifecycle, signal handling, and teardown (headless)."""

from __future__ import annotations

import signal
import threading
import warnings
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import pyTelops.gui as gui
from pyTelops.gui import LiveView


def _make_viewer() -> tuple[LiveView, MagicMock, MagicMock, MagicMock]:
    """Construct a minimal LiveView without opening a Tk window."""
    viewer = LiveView.__new__(LiveView)
    cam = MagicMock()
    root = MagicMock()
    orig_exc_handler = MagicMock()
    root.report_callback_exception = orig_exc_handler

    viewer.cam = cam
    viewer.root = root
    viewer.running = True
    viewer._stop_requested = False
    viewer._last_frame_t = 0.0
    viewer._stall_warned = False
    return viewer, cam, root, orig_exc_handler


class TestLiveViewSignalsAndTeardown:
    """Signal handling, callback exceptions, and idempotent teardown in LiveView."""

    def test_run_installs_and_restores_signal_handlers_on_main_thread(self):
        viewer, _, root, _ = _make_viewer()
        before_int = signal.getsignal(signal.SIGINT)
        before_term = signal.getsignal(signal.SIGTERM)
        sighup = getattr(signal, "SIGHUP", None)
        before_hup = signal.getsignal(sighup) if sighup is not None else None
        seen: dict[int, object] = {}

        def fake_mainloop():
            seen[signal.SIGINT] = signal.getsignal(signal.SIGINT)
            seen[signal.SIGTERM] = signal.getsignal(signal.SIGTERM)
            if sighup is not None:
                seen[sighup] = signal.getsignal(sighup)

        root.mainloop.side_effect = fake_mainloop
        viewer.run()

        assert seen[signal.SIGINT] is not before_int
        assert seen[signal.SIGTERM] is not before_term
        assert signal.getsignal(signal.SIGINT) is before_int
        assert signal.getsignal(signal.SIGTERM) is before_term
        if sighup is not None:
            assert seen[sighup] is not before_hup
            assert signal.getsignal(sighup) is before_hup

    def test_run_restores_handlers_after_mainloop_error(self):
        viewer, cam, root, orig_exc_handler = _make_viewer()
        before_int = signal.getsignal(signal.SIGINT)
        before_term = signal.getsignal(signal.SIGTERM)
        root.mainloop.side_effect = RuntimeError("tk boom")

        with pytest.raises(RuntimeError, match="tk boom"):
            viewer.run()

        assert signal.getsignal(signal.SIGINT) is before_int
        assert signal.getsignal(signal.SIGTERM) is before_term
        assert root.report_callback_exception is orig_exc_handler
        assert viewer.running is False
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()

    def test_run_skips_signal_handlers_off_main_thread(self):
        viewer, _, _, _ = _make_viewer()
        errors: list[BaseException] = []

        def worker():
            try:
                viewer.run()
            except BaseException as exc:
                errors.append(exc)

        with patch("pyTelops.gui.signal.signal") as mock_signal:
            t = threading.Thread(target=worker)
            t.start()
            t.join()

        assert errors == []
        mock_signal.assert_not_called()

    def test_sigint_sets_stop_requested_and_update_closes_without_rescheduling(self):
        viewer, cam, root, _ = _make_viewer()

        def fake_mainloop():
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
            assert viewer._stop_requested is True
            viewer.update()

        root.mainloop.side_effect = fake_mainloop
        viewer.run()

        assert viewer.running is False
        cam.read_frame.assert_not_called()
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()
        root.after.assert_called_once_with(100, viewer._poll_stop)

    def test_poll_stop_closes_when_stop_requested_without_update(self):
        viewer, cam, root, _ = _make_viewer()

        def fake_mainloop():
            root.after.assert_called_once_with(100, viewer._poll_stop)
            root.after.reset_mock()

            viewer._poll_stop()
            assert viewer.running is True
            root.after.assert_called_once_with(100, viewer._poll_stop)
            root.after.reset_mock()

            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
            viewer._poll_stop()

        root.mainloop.side_effect = fake_mainloop
        viewer.run()

        assert viewer.running is False
        cam.read_frame.assert_not_called()
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()
        root.after.assert_not_called()

    def test_report_callback_exception_closes_on_keyboard_interrupt(self):
        viewer, cam, root, orig_exc_handler = _make_viewer()

        def fake_mainloop():
            root.report_callback_exception(KeyboardInterrupt, KeyboardInterrupt(), None)

        root.mainloop.side_effect = fake_mainloop
        viewer.run()

        assert viewer._stop_requested is True
        assert viewer.running is False
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()
        orig_exc_handler.assert_not_called()
        assert root.report_callback_exception is orig_exc_handler

    def test_report_callback_exception_delegates_other_exceptions(self):
        viewer, _, root, orig_exc_handler = _make_viewer()
        err = ValueError("bad value")

        def fake_mainloop():
            root.report_callback_exception(ValueError, err, None)
            assert viewer._stop_requested is False
            assert viewer.running is True

        root.mainloop.side_effect = fake_mainloop
        viewer.run()

        orig_exc_handler.assert_called_once_with(ValueError, err, None)
        assert root.report_callback_exception is orig_exc_handler

    def test_on_close_is_idempotent(self):
        viewer, cam, root, _ = _make_viewer()

        viewer.on_close()
        viewer.on_close()

        assert viewer.running is False
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()

    def test_on_close_completes_teardown_when_camera_stop_fails(self):
        viewer, cam, root, _ = _make_viewer()
        cam.acquisition_stop.side_effect = RuntimeError("gvcp timeout")
        cam.stop_stream.side_effect = RuntimeError("stream error")

        viewer.on_close()

        assert viewer.running is False
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()

    def test_run_calls_on_close_in_finally_if_still_running(self):
        viewer, cam, root, _ = _make_viewer()

        viewer.run()

        assert viewer.running is False
        cam.acquisition_stop.assert_called_once()
        cam.stop_stream.assert_called_once()
        root.destroy.assert_called_once()

    def test_init_does_not_start_acquisition_when_tk_fails(self, monkeypatch):
        cam = MagicMock()
        cam.resolution = (320, 256)
        mock_tk = MagicMock()
        mock_tk.Tk.side_effect = RuntimeError("no display")

        monkeypatch.setattr(gui, "HAS_GUI_DEPS", True)
        monkeypatch.setattr(gui, "build_lut", lambda _: np.zeros((65536, 3), dtype=np.uint8))
        monkeypatch.setattr(gui, "tk", mock_tk, raising=False)

        with pytest.raises(RuntimeError, match="no display"):
            LiveView(cam)

        cam.acquisition_start.assert_not_called()


def _patch_fake_gui(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    """Patch GUI module globals so LiveView can be instantiated and updated headless."""
    mock_tk = MagicMock()
    mock_ttk = MagicMock()
    mock_image = MagicMock()
    mock_image.NEAREST = 0
    mock_image_draw = MagicMock()
    mock_image_tk = MagicMock()

    monkeypatch.setattr(gui, "HAS_GUI_DEPS", True)
    monkeypatch.setattr(gui, "build_lut", lambda _: np.zeros((65536, 3), dtype=np.uint8))
    monkeypatch.setattr(gui, "tk", mock_tk, raising=False)
    monkeypatch.setattr(gui, "ttk", mock_ttk, raising=False)
    monkeypatch.setattr(gui, "Image", mock_image, raising=False)
    monkeypatch.setattr(gui, "ImageDraw", mock_image_draw, raising=False)
    monkeypatch.setattr(gui, "ImageTk", mock_image_tk, raising=False)
    return mock_tk, mock_image_tk


class _FakeStringVar:
    def __init__(self, value: str = "") -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value


def _make_render_viewer(monkeypatch: pytest.MonkeyPatch) -> tuple[LiveView, MagicMock, MagicMock]:
    """Construct a LiveView via __new__ wired for headless update() rendering."""
    _, mock_image_tk = _patch_fake_gui(monkeypatch)
    viewer = LiveView.__new__(LiveView)
    cam = MagicMock()
    cam.HEADER_ROWS = 2
    cam._HDR_CAL_MODE = 4
    cam._apply_calibration.side_effect = lambda f: f[2:, :].astype(np.float32)

    viewer.cam = cam
    viewer.root = MagicMock()
    viewer.canvas = MagicMock()
    viewer.cbar_canvas = MagicMock()
    viewer.status_var = _FakeStringVar("Starting...")
    viewer.cursor_var = _FakeStringVar("")
    viewer.sharp_var = _FakeStringVar("")
    viewer.sharp_bar = MagicMock()
    viewer.peaking_on = MagicMock(get=MagicMock(return_value=False))
    viewer.sharp_on = MagicMock(get=MagicMock(return_value=False))
    viewer.loupe_on = MagicMock(get=MagicMock(return_value=False))
    viewer.area_var = _FakeStringVar("frame")
    viewer.width = 8
    viewer.height = 4
    viewer.img_height = 4
    viewer.scale = 2
    viewer.disp_w = 16
    viewer.disp_h = 8
    viewer.lut = np.zeros((65536, 3), dtype=np.uint8)
    viewer._current_temp = None
    viewer._vmin = 0.0
    viewer._vmax = 1.0
    viewer._markers = []
    viewer._mouse_img_x = -1
    viewer._mouse_img_y = -1
    viewer.photo = None
    viewer.cbar_photo = None
    viewer.frame_count = 0
    viewer.fps_time = 0.0
    viewer.fps = 0.0
    viewer.running = True
    viewer._stop_requested = False
    viewer._last_frame_t = 100.0
    viewer._stall_warned = False
    viewer._incomplete_dropped = 0
    viewer._last_status_base = None
    viewer._adaptive_delay = False
    return viewer, cam, mock_image_tk


def _make_raw_frame(val: int) -> np.ndarray:
    """Create a 6x8 uint16 raw frame (2 header rows + 4 data rows) in RT mode."""
    raw = np.zeros((6, 8), dtype=np.uint16)
    raw[0, 2] = 2  # byte offset 4 (HDR_CAL_MODE) = 2 (RT / °C)
    raw[2:, :] = val
    return raw


def _make_real_fake_camera():
    """Return a real Camera instance backed by mocked GVCP/GVSP transports."""
    from pyTelops.camera import Camera

    cam = Camera(ip="169.254.1.10", local_ip="169.254.1.1")
    cam._gvcp = MagicMock()
    cam._gvcp.control_lost = False
    cam._gvsp = MagicMock()
    cam._gvsp.local_ip = "169.254.1.1"
    cam._gvsp.port = 50000
    cam._connected = True
    cam._gvcp.read_reg.return_value = 0
    return cam


class TestLiveViewIncompleteFrames:
    """Incomplete frames are dropped without drawing, counted, and never hide stalls."""

    def test_incomplete_only_tick_drops_frame_without_drawing_or_resetting_stall(self, monkeypatch):
        viewer, cam, mock_image_tk = _make_render_viewer(monkeypatch)
        incomplete = _make_raw_frame(0)
        cam.read_frame_with_info.side_effect = [
            (incomplete, {"block_id": 1, "complete": False}),
            None,
        ]
        monkeypatch.setattr(gui.time, "monotonic", lambda: 101.0)

        viewer.update()

        assert viewer._incomplete_dropped == 1
        assert viewer._last_frame_t == 100.0  # NOT reset by incomplete frame
        assert "1 incomplete dropped" in viewer.status_var.get()
        mock_image_tk.PhotoImage.assert_not_called()
        viewer.canvas.create_image.assert_not_called()
        cam._warn_if_stream_stalled.assert_not_called()
        viewer.root.after.assert_called_once_with(1, viewer.update)

    def test_incomplete_only_triggers_stall_warning_after_3s(self, monkeypatch):
        viewer, cam, _ = _make_render_viewer(monkeypatch)
        incomplete = _make_raw_frame(0)
        cam.read_frame_with_info.side_effect = [
            (incomplete, {"block_id": 2, "complete": False}),
            None,
        ]
        monkeypatch.setattr(gui.time, "monotonic", lambda: 103.5)

        viewer.update()

        assert viewer._incomplete_dropped == 1
        assert viewer._last_frame_t == 100.0
        assert viewer._stall_warned is True
        cam._warn_if_stream_stalled.assert_called_once_with(3.5)

    def test_drain_complete_then_incomplete_draws_complete_and_counts_incomplete(self, monkeypatch):
        viewer, cam, mock_image_tk = _make_render_viewer(monkeypatch)
        complete_1 = _make_raw_frame(42)
        incomplete_2 = _make_raw_frame(999)
        cam.read_frame_with_info.side_effect = [
            (complete_1, {"block_id": 1, "complete": True}),
            (incomplete_2, {"block_id": 2, "complete": False}),
            None,
        ]
        monkeypatch.setattr(gui.time, "monotonic", lambda: 105.0)

        viewer.update()

        assert viewer._incomplete_dropped == 1
        assert viewer._last_frame_t == 105.0
        assert (viewer._current_temp == 42.0).all()
        assert mock_image_tk.PhotoImage.call_count == 2  # image + colorbar
        viewer.canvas.create_image.assert_called_once()
        status = viewer.status_var.get()
        assert "8x4" in status
        assert "1 incomplete dropped" in status

    def test_incomplete_tick_after_complete_holds_image_and_updates_status_count(self, monkeypatch):
        viewer, cam, mock_image_tk = _make_render_viewer(monkeypatch)
        complete_1 = _make_raw_frame(25)
        incomplete_2 = _make_raw_frame(0)

        monkeypatch.setattr(gui.time, "monotonic", lambda: 105.0)
        cam.read_frame_with_info.side_effect = [
            (complete_1, {"block_id": 1, "complete": True}),
            None,
        ]
        viewer.update()
        assert "incomplete dropped" not in viewer.status_var.get()
        mock_image_tk.PhotoImage.reset_mock()
        viewer.canvas.create_image.reset_mock()

        monkeypatch.setattr(gui.time, "monotonic", lambda: 106.0)
        cam.read_frame_with_info.side_effect = [
            (incomplete_2, {"block_id": 2, "complete": False}),
            None,
        ]
        viewer.update()

        assert viewer._incomplete_dropped == 1
        assert viewer._last_frame_t == 105.0
        mock_image_tk.PhotoImage.assert_not_called()
        viewer.canvas.create_image.assert_not_called()
        status = viewer.status_var.get()
        assert "8x4" in status
        assert "1 incomplete dropped" in status

    def test_drain_multiple_complete_frames_draws_newest(self, monkeypatch):
        viewer, cam, _ = _make_render_viewer(monkeypatch)
        complete_1 = _make_raw_frame(10)
        complete_2 = _make_raw_frame(77)
        cam.read_frame_with_info.side_effect = [
            (complete_1, {"block_id": 1, "complete": True}),
            (complete_2, {"block_id": 2, "complete": True}),
            None,
        ]
        monkeypatch.setattr(gui.time, "monotonic", lambda: 105.0)

        viewer.update()

        assert viewer._incomplete_dropped == 0
        assert (viewer._current_temp == 77.0).all()


class TestLiveViewPacketDelay:
    """Default live packet_delay, adaptive step-up, validation, and teardown restore."""

    @pytest.mark.parametrize(
        "bad_delay,exc_cls", [(-1, ValueError), (True, TypeError), (1.5, TypeError)]
    )
    def test_invalid_packet_delay_rejected_before_tk_and_acquisition(
        self, monkeypatch, bad_delay, exc_cls
    ):
        mock_tk, _ = _patch_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (320, 256)

        with pytest.raises(exc_cls):
            LiveView(cam, packet_delay=bad_delay)

        mock_tk.Tk.assert_not_called()
        cam.acquisition_start.assert_not_called()

    def test_default_applies_1000_enables_adaptive_and_restores_on_close(self, monkeypatch):
        from pyGigEVision.standard import REG_SC_PACKET_DELAY

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam._gvcp.read_reg.return_value = 0
        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
            patch.object(cam, "acquisition_stop"),
            patch.object(cam, "stop_stream"),
        ):
            viewer = LiveView(cam)

            assert cam._packet_delay_override == 1000
            cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 1000)
            assert viewer._adaptive_delay is True
            assert viewer._delay_step_idx == 0

            cam._gvcp.write_reg.reset_mock()
            viewer.on_close()

            cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 0)
            assert cam._packet_delay_override is None

    def test_explicit_packet_delay_disables_adaptive_and_restores_prior_override(self, monkeypatch):
        from pyGigEVision.standard import REG_SC_PACKET_DELAY

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam.packet_delay = 1500
        cam._gvcp.read_reg.return_value = 1500
        cam._gvcp.write_reg.reset_mock()

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
            patch.object(cam, "acquisition_stop"),
            patch.object(cam, "stop_stream"),
        ):
            viewer = LiveView(cam, packet_delay=0)

            assert cam._packet_delay_override == 0
            cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 0)
            assert viewer._adaptive_delay is False

            cam._gvcp.write_reg.reset_mock()
            viewer.on_close()

            cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 1500)
            assert cam._packet_delay_override == 1500

    def test_prior_camera_override_is_respected_and_disables_adaptive(self, monkeypatch):
        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam.packet_delay = 2500
        cam._gvcp.write_reg.reset_mock()

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
            patch.object(cam, "acquisition_stop"),
            patch.object(cam, "stop_stream"),
        ):
            viewer = LiveView(cam)

            cam._gvcp.write_reg.assert_not_called()
            assert cam._packet_delay_override == 2500
            assert viewer._adaptive_delay is False

            viewer.on_close()
            cam._gvcp.write_reg.assert_not_called()
            assert cam._packet_delay_override == 2500

    def test_adaptive_step_up_advances_1000_to_2000_to_5000_with_cooldown(self, monkeypatch):
        from pyGigEVision.standard import REG_SC_PACKET_DELAY

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam._gvcp.read_reg.return_value = 0

        now = [10.0]
        monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
            patch.object(cam, "acquisition_stop"),
            patch.object(cam, "stop_stream"),
        ):
            viewer = LiveView(cam)
            cam._gvcp.write_reg.reset_mock()
            incomplete = _make_raw_frame(0)

            # 2 drops within window: not enough yet
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()

            # 3rd drop within 2.0s window -> steps 1000 -> 2000
            now[0] = 10.5
            cam.read_frame_with_info = MagicMock(
                side_effect=[(incomplete, {"complete": False}), None]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_called_once_with(REG_SC_PACKET_DELAY, 2000)
            assert cam._packet_delay_override == 2000

            # 3 drops during 2.0s cooldown -> must NOT step to 5000 yet
            cam._gvcp.write_reg.reset_mock()
            now[0] = 11.0
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()

            # After >= 2.0s since previous step-up -> steps 2000 -> 5000
            now[0] = 12.6
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_called_once_with(REG_SC_PACKET_DELAY, 5000)
            assert cam._packet_delay_override == 5000
            assert viewer._adaptive_delay is False

            # Further drops after reaching 5000 do not write again
            cam._gvcp.write_reg.reset_mock()
            now[0] = 20.0
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()

            viewer.on_close()
            cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 0)
            assert cam._packet_delay_override is None

    def test_cooldown_drops_do_not_accumulate_toward_next_step(self, monkeypatch):
        from pyGigEVision.standard import REG_SC_PACKET_DELAY

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam._gvcp.read_reg.return_value = 0

        now = [10.0]
        monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
            patch.object(cam, "acquisition_stop"),
            patch.object(cam, "stop_stream"),
        ):
            viewer = LiveView(cam)
            cam._gvcp.write_reg.reset_mock()
            incomplete = _make_raw_frame(0)

            # 3 drops trigger 1000 -> 2000, plus 2 residual drops in the same drain
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_called_once_with(REG_SC_PACKET_DELAY, 2000)
            assert viewer._incomplete_dropped == 5

            # More drops during cooldown are counted but must not accumulate
            cam._gvcp.write_reg.reset_mock()
            now[0] = 11.0
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()
            assert viewer._incomplete_dropped == 8

            # 1 drop after cooldown must NOT trigger 2000 -> 5000
            now[0] = 12.1
            cam.read_frame_with_info = MagicMock(
                side_effect=[(incomplete, {"complete": False}), None]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()
            assert cam._packet_delay_override == 2000

            # 2nd drop after cooldown still does not trigger
            now[0] = 12.2
            cam.read_frame_with_info = MagicMock(
                side_effect=[(incomplete, {"complete": False}), None]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_not_called()

            # 3rd drop after cooldown triggers 2000 -> 5000
            now[0] = 12.3
            cam.read_frame_with_info = MagicMock(
                side_effect=[(incomplete, {"complete": False}), None]
            )
            viewer.update()
            cam._gvcp.write_reg.assert_called_once_with(REG_SC_PACKET_DELAY, 5000)
            assert cam._packet_delay_override == 5000

    def test_adaptive_step_up_disables_on_gvcp_error(self, monkeypatch):
        from pyGigEVision import GVCPError

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam._gvcp.read_reg.return_value = 0

        now = [10.0]
        monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start"),
        ):
            viewer = LiveView(cam)
            assert viewer._adaptive_delay is True
            cam._gvcp.write_reg.reset_mock()
            cam._gvcp.write_reg.side_effect = GVCPError("locked")

            incomplete = _make_raw_frame(0)
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()

            assert cam._gvcp.write_reg.call_count == 1
            assert viewer._adaptive_delay is False

            # Subsequent drops must not attempt another GVCP write
            now[0] = 20.0
            cam.read_frame_with_info = MagicMock(
                side_effect=[
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    (incomplete, {"complete": False}),
                    None,
                ]
            )
            viewer.update()
            assert cam._gvcp.write_reg.call_count == 1

    def test_init_restores_packet_delay_when_acquisition_start_fails(self, monkeypatch):
        from pyGigEVision.standard import REG_SC_PACKET_DELAY

        _patch_fake_gui(monkeypatch)
        cam = _make_real_fake_camera()
        cam._gvcp.read_reg.return_value = 0

        with (
            patch.object(type(cam), "resolution", new=(320, 256)),
            patch.object(cam, "acquisition_start", side_effect=RuntimeError("acq fail")),
            pytest.raises(RuntimeError, match="acq fail"),
        ):
            LiveView(cam)

        writes = [c.args for c in cam._gvcp.write_reg.call_args_list]
        assert writes == [(REG_SC_PACKET_DELAY, 1000), (REG_SC_PACKET_DELAY, 0)]
        assert cam._packet_delay_override is None


class _FakeVar:
    """Minimal stand-in for tkinter BooleanVar / StringVar in headless tests."""

    def __init__(self, value=None):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


def _install_fake_gui(monkeypatch):
    """Patch tk, ttk, Image, ImageDraw, and ImageTk for headless LiveView tests."""
    root = MagicMock()
    bindings: dict[str, object] = {}

    def _bind(seq, func):
        bindings[seq] = func

    root.bind.side_effect = _bind

    checkbuttons: list[dict] = []

    def _checkbutton(parent, **kwargs):
        checkbuttons.append(kwargs)
        return MagicMock()

    mock_tk = MagicMock()
    mock_tk.Tk.return_value = root
    mock_tk.BooleanVar.side_effect = lambda value=False: _FakeVar(value)
    mock_tk.StringVar.side_effect = lambda value="": _FakeVar(value)
    mock_tk.Checkbutton.side_effect = _checkbutton

    mock_ttk = MagicMock()

    captured_arrays: list[np.ndarray] = []
    drawn_rects: list[tuple[list[int], dict]] = []
    drawn_texts: list[tuple[tuple, str]] = []

    class _FakeDraw:
        def rectangle(self, coords, **kwargs):
            drawn_rects.append((list(coords), kwargs))

        def ellipse(self, coords, **kwargs):
            pass

        def text(self, pos, label, **kwargs):
            drawn_texts.append((tuple(pos), label))

    class _FakePILImage:
        def __init__(self, arr=None):
            self.arr = arr
            self.width = arr.shape[1] if arr is not None else 60
            self.height = arr.shape[0] if arr is not None else 64

        def resize(self, size, resample=None):
            resized = _FakePILImage()
            resized.width, resized.height = size
            return resized

        def paste(self, im, box):
            pass

    mock_image = MagicMock()
    mock_image.NEAREST = 0

    def _fromarray(arr):
        captured_arrays.append(np.array(arr, copy=True))
        return _FakePILImage(arr)

    mock_image.fromarray.side_effect = _fromarray
    mock_image.new.side_effect = lambda mode, size, color=0: _FakePILImage()

    mock_draw_mod = MagicMock()
    mock_draw_mod.Draw.side_effect = lambda im: _FakeDraw()

    mock_imagetk = MagicMock()
    mock_imagetk.PhotoImage.side_effect = lambda im: MagicMock()

    monkeypatch.setattr(gui, "HAS_GUI_DEPS", True)
    monkeypatch.setattr(gui, "build_lut", lambda _: np.full((65536, 3), 100, dtype=np.uint8))
    monkeypatch.setattr(gui, "tk", mock_tk, raising=False)
    monkeypatch.setattr(gui, "ttk", mock_ttk, raising=False)
    monkeypatch.setattr(gui, "Image", mock_image, raising=False)
    monkeypatch.setattr(gui, "ImageDraw", mock_draw_mod, raising=False)
    monkeypatch.setattr(gui, "ImageTk", mock_imagetk, raising=False)

    return {
        "tk": mock_tk,
        "root": root,
        "bindings": bindings,
        "checkbuttons": checkbuttons,
        "captured_arrays": captured_arrays,
        "drawn_rects": drawn_rects,
        "drawn_texts": drawn_texts,
    }


def _step_frame(h: int = 32, w: int = 64) -> np.ndarray:
    """Synthetic 2-D frame with a sharp vertical step edge."""
    img = np.zeros((h, w), dtype=np.float32)
    img[:, w // 2 :] = 10.0
    return img


class TestLoadReference:
    """Pure-NumPy reference loading from arrays, .npy, and .npz."""

    def test_npy_2d_uint16(self, tmp_path):
        arr = np.arange(32 * 64, dtype=np.uint16).reshape(32, 64)
        path = tmp_path / "ref.npy"
        np.save(path, arr)

        ref = gui.load_reference(path)
        assert ref.dtype == np.float32
        assert ref.shape == (32, 64)
        assert ref.flags["C_CONTIGUOUS"]
        np.testing.assert_array_equal(ref, arr.astype(np.float32))

    def test_npy_3d_float32_averages_axis0(self, tmp_path):
        stack = np.stack(
            [np.full((16, 20), 10.0, dtype=np.float32), np.full((16, 20), 30.0, dtype=np.float32)]
        )
        path = tmp_path / "stack.npy"
        np.save(path, stack)

        ref = gui.load_reference(str(path))
        assert ref.dtype == np.float32
        assert ref.shape == (16, 20)
        assert ref.flags["C_CONTIGUOUS"]
        np.testing.assert_allclose(ref, 20.0)

    def test_3d_with_nans_uses_nanmean(self):
        stack = np.array(
            [
                [[10.0, np.nan], [2.0, 4.0]],
                [[20.0, 8.0], [6.0, 8.0]],
            ],
            dtype=np.float32,
        )
        ref = gui.load_reference(stack)
        assert ref.dtype == np.float32
        assert ref.shape == (2, 2)
        np.testing.assert_allclose(ref, [[15.0, 8.0], [4.0, 6.0]])

    def test_npz_prefers_frames_over_frame_and_others(self, tmp_path):
        path = tmp_path / "rec.npz"
        np.savez(
            path,
            other=np.zeros((8, 8), dtype=np.float32),
            frame=np.ones((8, 8), dtype=np.float32),
            frames=np.full((3, 8, 8), 5.0, dtype=np.float32),
        )
        ref = gui.load_reference(path)
        np.testing.assert_allclose(ref, 5.0)

    def test_npz_prefers_frame_when_frames_absent(self, tmp_path):
        path = tmp_path / "single.npz"
        np.savez(
            path,
            other=np.zeros((8, 8), dtype=np.float32),
            frame=np.full((8, 8), 7.0, dtype=np.float32),
        )
        ref = gui.load_reference(path)
        np.testing.assert_allclose(ref, 7.0)

    def test_npz_single_numeric_image_ignores_1d_metadata(self, tmp_path):
        path = tmp_path / "meta.npz"
        np.savez(
            path,
            timestamps=np.array([0.0, 0.01, 0.02], dtype=np.float64),
            headers=np.zeros(3, dtype=np.uint8),
            thermal=np.full((12, 16), 42.0, dtype=np.float32),
        )
        ref = gui.load_reference(path)
        assert ref.shape == (12, 16)
        np.testing.assert_allclose(ref, 42.0)

    def test_npz_ambiguous_arrays_raises_listing_keys(self, tmp_path):
        path = tmp_path / "ambig.npz"
        np.savez(
            path,
            img_a=np.zeros((8, 8), dtype=np.float32),
            img_b=np.ones((8, 8), dtype=np.float32),
            timestamps=np.arange(8),
        )
        with pytest.raises(ValueError, match="img_a") as excinfo:
            gui.load_reference(path)
        assert "img_b" in str(excinfo.value)

    def test_npz_no_image_arrays_raises_listing_keys(self, tmp_path):
        path = tmp_path / "only1d.npz"
        np.savez(path, timestamps=np.arange(10))
        with pytest.raises(ValueError, match="timestamps"):
            gui.load_reference(path)

    def test_non_contiguous_array_becomes_contiguous_float32(self):
        arr = np.arange(64, dtype=np.int32).reshape(8, 8)[::2, ::2]
        assert not arr.flags["C_CONTIGUOUS"]
        ref = gui.load_reference(arr)
        assert ref.dtype == np.float32
        assert ref.flags["C_CONTIGUOUS"]

    @pytest.mark.parametrize(
        "bad",
        [
            np.zeros((8, 8), dtype=np.complex64),
            np.zeros((8, 8), dtype=bool),
            np.array([["a", "b"], ["c", "d"]]),
            np.zeros((16,), dtype=np.float32),
            np.zeros((2, 2, 8, 8), dtype=np.float32),
            np.zeros((0, 8, 8), dtype=np.float32),
            np.zeros((0, 8), dtype=np.float32),
        ],
    )
    def test_rejects_invalid_arrays(self, bad):
        with pytest.raises(ValueError):
            gui.load_reference(bad)

    def test_rejects_non_path_non_array(self):
        with pytest.raises(TypeError):
            gui.load_reference(123)  # type: ignore[arg-type]


class TestReferenceEdgeMask:
    """Reference edge extraction and non-finite pixel sanitization."""

    def test_finds_step_edge(self):
        mask = gui.reference_edge_mask(_step_frame(32, 64), percentile=90.0)
        assert mask.dtype == bool
        assert mask.shape == (32, 64)
        assert mask.any()
        cols = np.unique(np.nonzero(mask)[1])
        assert set(cols) <= {30, 31, 32, 33}

    def test_sanitizes_nan_and_inf_pixels(self):
        img = _step_frame(32, 64)
        img[0, 0] = np.nan
        img[1, 5] = np.inf
        img[2, 10] = -np.inf

        mask = gui.reference_edge_mask(img, percentile=90.0)
        assert mask.dtype == bool
        assert mask.any()

    def test_all_nan_image_returns_empty_mask(self):
        img = np.full((16, 16), np.nan, dtype=np.float32)
        mask = gui.reference_edge_mask(img, percentile=90.0)
        assert mask.dtype == bool
        assert mask.shape == (16, 16)
        assert not mask.any()

    @pytest.mark.parametrize("pct", [0.0, -5.0, 100.0, 105.0, float("nan")])
    def test_rejects_invalid_percentile(self, pct):
        with pytest.raises(ValueError, match="edge_percentile"):
            gui.reference_edge_mask(_step_frame(), percentile=pct)

    def test_rejects_non_2d(self):
        with pytest.raises(ValueError, match="2-D"):
            gui.reference_edge_mask(np.zeros((2, 16, 16), dtype=np.float32))


class TestParseBox:
    """CLI/API box string parser."""

    def test_valid_specs(self):
        assert gui.parse_box("10,20,30,40") == (10, 20, 30, 40)
        assert gui.parse_box(" 0 , 128 , 5 , 64 ") == (0, 128, 5, 64)

    @pytest.mark.parametrize(
        "spec",
        [
            "",
            "1,2,3",
            "1,2,3,4,5",
            "a,2,3,4",
            "-1,10,0,10",
            "0,10,-1,10",
            "10,10,0,10",
            "20,10,0,10",
            "0,10,10,10",
            "0,10,20,10",
        ],
    )
    def test_invalid_specs(self, spec):
        with pytest.raises(ValueError, match="Invalid box"):
            gui.parse_box(spec)


class TestLiveViewReferenceOverlay:
    """Headless validation, blending, box drawing, and toggle behavior in LiveView."""

    def test_mismatched_reference_shape_fails_before_tk_and_acquisition(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)  # (width, height) -> expects (32, 64)

        with pytest.raises(ValueError, match=r"\(32, 64\)"):
            LiveView(cam, reference=np.zeros((16, 32), dtype=np.float32))

        env["tk"].Tk.assert_not_called()
        cam.acquisition_start.assert_not_called()

    @pytest.mark.parametrize(
        "bad_box",
        [
            (0, 33, 0, 10),  # r1 > height
            (0, 10, 0, 65),  # c1 > width
            (-1, 10, 0, 10),  # r0 < 0
            (10, 10, 0, 10),  # r0 == r1
            (0, 10, 20, 10),  # c0 > c1
            (0, 10, 0),  # wrong length
        ],
    )
    def test_out_of_bounds_box_fails_before_tk_and_acquisition(self, monkeypatch, bad_box):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)

        with pytest.raises(ValueError):
            LiveView(cam, boxes=[bad_box])

        env["tk"].Tk.assert_not_called()
        cam.acquisition_start.assert_not_called()

    def test_invalid_edge_percentile_fails_before_tk_and_acquisition(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)

        with pytest.raises(ValueError, match="edge_percentile"):
            LiveView(cam, edge_percentile=100.0)

        env["tk"].Tk.assert_not_called()
        cam.acquisition_start.assert_not_called()

    def test_boxes_without_reference_enables_toggle_and_draws_scaled_boxes(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)
        cam.HEADER_ROWS = 2
        cam._HDR_CAL_MODE = 0

        raw = np.zeros((34, 64), dtype=np.uint16)
        cam.read_frame_with_info.side_effect = [(raw, {"complete": True}), None]
        cam._apply_calibration.return_value = np.full((32, 64), 25.0, dtype=np.float32)

        viewer = LiveView(cam, scale=3, boxes=[(4, 14, 10, 30)])
        assert viewer._ref_mask is None
        assert viewer._has_ref_overlay is True
        assert viewer.ref_on.get() is True
        assert any(cb.get("text") == "Ref" for cb in env["checkbuttons"])
        assert "<Key-r>" in env["bindings"]
        assert "<Key-R>" in env["bindings"]

        viewer.update()
        # [c0*s, r0*s, c1*s - 1, r1*s - 1] with s=3 -> [30, 12, 89, 41]
        assert (
            [30, 12, 89, 41],
            {"outline": gui.REF_BOX_COLOR, "width": 2},
        ) in env["drawn_rects"]

    def test_overlay_blends_magenta_edges_and_toggles_with_r_key(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)
        cam.HEADER_ROWS = 2
        cam._HDR_CAL_MODE = 0

        raw = np.zeros((34, 64), dtype=np.uint16)
        cam.read_frame_with_info.side_effect = [
            (raw, {"complete": True}),
            None,
            (raw, {"complete": True}),
            None,
        ]
        cam._apply_calibration.return_value = np.full((32, 64), 25.0, dtype=np.float32)

        ref = _step_frame(32, 64)
        viewer = LiveView(cam, scale=2, reference=ref, boxes=[(2, 10, 4, 20)])
        assert viewer._ref_mask is not None
        assert viewer._ref_mask.any()

        # First frame: Ref overlay ON
        viewer.update()
        # First Image.fromarray call in update() is the frame (second is colorbar).
        frame_rgb = env["captured_arrays"][0]
        assert frame_rgb.shape == (32, 64, 3)

        # Unmasked pixels stay at LUT value (100, 100, 100); masked pixels blend toward (255, 0, 255).
        a = gui.REF_EDGE_ALPHA
        expected_edge = (
            (1 - a) * np.array([100, 100, 100], dtype=np.float32)
            + a * np.array(gui.REF_EDGE_COLOR, dtype=np.float32)
        ).astype(np.uint8)
        assert np.all(frame_rgb[viewer._ref_mask] == expected_edge)
        assert np.all(frame_rgb[~viewer._ref_mask] == 100)
        assert ([8, 4, 39, 19], {"outline": gui.REF_BOX_COLOR, "width": 2}) in env["drawn_rects"]

        # Press 'r' to toggle OFF
        env["captured_arrays"].clear()
        env["drawn_rects"].clear()
        env["bindings"]["<Key-r>"](None)
        assert viewer.ref_on.get() is False

        viewer.update()
        frame_rgb_off = env["captured_arrays"][0]
        assert np.all(frame_rgb_off == 100)
        assert not any(kw.get("outline") == gui.REF_BOX_COLOR for _, kw in env["drawn_rects"])

        # Press 'R' to toggle back ON
        env["bindings"]["<Key-R>"](None)
        assert viewer.ref_on.get() is True

    def test_no_overlay_omits_ref_controls_and_key_binding(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (64, 32)

        viewer = LiveView(cam)
        assert viewer._has_ref_overlay is False
        assert viewer.ref_on is None
        assert not any(cb.get("text") == "Ref" for cb in env["checkbuttons"])
        assert "<Key-r>" not in env["bindings"]
        assert "<Key-R>" not in env["bindings"]

    def test_camera_live_view_forwards_overlay_arguments(self):
        from pyTelops.camera import Camera

        cam = Camera.__new__(Camera)
        ref = _step_frame(16, 16)
        boxes = [(1, 8, 2, 12)]
        with patch("pyTelops.gui.LiveView") as mock_lv:
            cam.live_view(
                colormap="gray",
                scale=3,
                reference=ref,
                boxes=boxes,
                edge_percentile=92.5,
            )

        mock_lv.assert_called_once_with(
            cam,
            colormap="gray",
            scale=3,
            reference=ref,
            boxes=boxes,
            edge_percentile=92.5,
            packet_delay=None,
        )
        mock_lv.return_value.run.assert_called_once()


class TestLiveViewNaNHandling:
    """Headless LiveView.update() tests for frames containing NaN special pixels."""

    def test_partial_nan_frame_renders_cyan_with_finite_stats_and_no_warnings(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (32, 16)
        cam.HEADER_ROWS = 2
        cam._HDR_CAL_MODE = 4

        raw = np.zeros((18, 32), dtype=np.uint16)
        raw[0, 2] = 2  # RT mode (°C)
        cam.read_frame_with_info.side_effect = [
            (raw, {"complete": True}),
            None,
            (raw, {"complete": True}),
            None,
        ]

        temp = np.linspace(20.0, 40.0, 16 * 32, dtype=np.float32).reshape(16, 32)
        temp[:, 16:] += 5.0  # step edge for peaking/sharpness
        nan_mask = np.zeros((16, 32), dtype=bool)
        nan_mask[0, 0] = True
        nan_mask[4, 15] = True
        nan_mask[8, 16] = True
        temp[nan_mask] = np.nan
        cam._apply_calibration.return_value = temp

        viewer = LiveView(cam, scale=2)
        viewer.peaking_on.set(True)
        viewer.sharp_on.set(True)
        viewer._markers = [(0, 0), (1, 0)]  # one NaN pixel, one finite pixel
        viewer._mouse_img_x, viewer._mouse_img_y = 0, 0

        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            viewer.update()

        frame_rgb = env["captured_arrays"][0]
        assert frame_rgb.shape == (16, 32, 3)
        # NaN pixels are rendered with NAN_PIXEL_COLOR, not LUT color (100, 100, 100)
        assert np.all(frame_rgb[nan_mask] == gui.NAN_PIXEL_COLOR)
        # Finite non-peaking pixels keep LUT color (100, 100, 100)
        assert tuple(frame_rgb[0, 1]) == (100, 100, 100)

        assert np.isfinite(viewer._vmin) and np.isfinite(viewer._vmax)
        assert 20.0 <= viewer._vmin < viewer._vmax <= 45.0
        assert "mean=" in viewer.status_var.get()
        assert "NaN" not in viewer.status_var.get()
        assert "nan" not in viewer.status_var.get().lower()
        assert viewer.cursor_var.get() == "(0,0) NaN"
        assert viewer._sharp is not None and np.isfinite(viewer._sharp)

        labels = [text for _, text in env["drawn_texts"]]
        assert "NaN" in labels
        assert f"{temp[0, 1]:.1f}" in labels

        # Moving cursor to a finite pixel restores numeric readout
        viewer._mouse_img_x, viewer._mouse_img_y = 1, 0
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            viewer.update()
        assert viewer.cursor_var.get() == f"(1,0) {temp[0, 1]:.2f} °C"

    def test_all_nan_frame_renders_cyan_gracefully_without_warnings(self, monkeypatch):
        env = _install_fake_gui(monkeypatch)
        cam = MagicMock()
        cam.resolution = (32, 16)
        cam.HEADER_ROWS = 2
        cam._HDR_CAL_MODE = 4

        raw = np.zeros((18, 32), dtype=np.uint16)
        raw[0, 2] = 2  # RT mode (°C)
        cam.read_frame_with_info.side_effect = [(raw, {"complete": True}), None]
        cam._apply_calibration.return_value = np.full((16, 32), np.nan, dtype=np.float32)

        viewer = LiveView(cam, scale=2)
        viewer.peaking_on.set(True)
        viewer.sharp_on.set(True)
        viewer._markers = [(2, 3)]
        viewer._mouse_img_x, viewer._mouse_img_y = 2, 3

        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            viewer.update()

        frame_rgb = env["captured_arrays"][0]
        assert frame_rgb.shape == (16, 32, 3)
        assert np.all(frame_rgb == gui.NAN_PIXEL_COLOR)
        assert viewer._vmin == 0.0
        assert viewer._vmax == 0.0
        assert "mean=NaN" in viewer.status_var.get()
        assert viewer.cursor_var.get() == "(2,3) NaN"
        assert viewer._sharp == 0.0
        labels = [text for _, text in env["drawn_texts"]]
        assert "NaN" in labels

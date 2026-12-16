"""Unit tests for LiveView lifecycle, signal handling, and teardown (headless)."""

from __future__ import annotations

import signal
import threading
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

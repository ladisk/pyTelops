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

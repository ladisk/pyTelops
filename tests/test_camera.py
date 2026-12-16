"""Tests for Camera class.

Unit tests use mocking. Hardware tests require --hardware flag.
"""

import struct
import time
import warnings
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, PropertyMock, patch

import numpy as np
import pytest
from pyGigEVision import GVCPError, StreamStats
from pyGigEVision.standard import (
    REG_SC_DEST_ADDR,
    REG_SC_HOST_PORT,
    REG_SC_PACKET_DELAY,
    REG_SC_PACKET_SIZE,
)

from pyTelops import IntegrationProbeStep
from pyTelops import registers as reg
from pyTelops.camera import Camera, _parse_download_headers, discover
from pyTelops.header import (
    HDR_CAL_MODE,
    HDR_DATA_EXP,
    HDR_DATA_OFFSET,
    HDR_FRAME_ID,
    HDR_POSIX_TIME,
    HDR_SIGNATURE,
    HDR_SUBSECOND,
    HDR_XML_MAJOR,
    HDR_XML_MINOR,
    HEADER_BYTES,
    SIGNATURE,
    SpecialPixel,
)


def _make_fake_connected_camera():
    """Return a Camera wired with mock GVCP/GVSP, bypassing the network.

    The mock GVCP returns 0 for any read (so _check_ready treats the
    camera as ready) and silently accepts writes. The mock GVSP's
    socket returns a valid IP/port tuple so start_stream() can run
    end-to-end without real network I/O.
    """
    cam = Camera()
    cam._connected = True
    cam._streaming = False
    cam._acquiring = False
    cam._local_ip = "169.254.1.1"
    cam._gvcp = MagicMock()
    cam._gvcp.read_reg.return_value = 0
    cam._gvcp.control_lost = False
    cam._gvsp = MagicMock()
    cam._gvsp.get_frame.return_value = None
    cam._gvsp.port = 3957
    cam._gvsp.local_ip = "169.254.1.1"
    return cam


class TestWriteRegRetry:
    """A transient GVCPError on a register write should be retried.

    The calibration block-load returns GENERIC_ERROR until the camera finishes
    loading the collection; a short retry then succeeds (issue #14).
    """

    def test_retries_on_transient_error_then_succeeds(self):
        cam = _make_fake_connected_camera()
        calls = {"n": 0}

        def wr(addr, value):
            calls["n"] += 1
            if calls["n"] == 1:
                raise GVCPError("Command 0x0082 failed", 2)

        cam._gvcp.write_reg.side_effect = wr
        with patch("pyTelops.camera.time.sleep"):
            cam._write_reg_retry(reg.REG_CAL_BLOCK_LOAD, 1)
        assert calls["n"] == 2  # first failed, retry succeeded

    def test_reraises_after_exhausting_attempts(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.write_reg.side_effect = GVCPError("boom", 2)
        with patch("pyTelops.camera.time.sleep"), pytest.raises(GVCPError):
            cam._write_reg_retry(reg.REG_CAL_BLOCK_LOAD, 1, attempts=3)
        assert cam._gvcp.write_reg.call_count == 3


class TestCameraInit:
    """Test Camera construction (no network)."""

    def test_default_init(self):
        cam = Camera()
        assert cam._camera_ip is None
        assert not cam.is_connected
        assert not cam.is_streaming
        assert not cam.is_acquiring

    def test_init_with_ip(self):
        cam = Camera(ip="169.254.1.1")
        assert cam._camera_ip == "169.254.1.1"

    def test_repr_disconnected(self):
        cam = Camera(ip="169.254.1.1")
        assert "disconnected" in repr(cam)

    def test_not_connected_raises(self):
        cam = Camera()
        with pytest.raises(RuntimeError, match="not connected"):
            cam.grab()

    def test_properties_raise_when_disconnected(self):
        cam = Camera()
        with pytest.raises(RuntimeError):
            _ = cam.integration_time
        with pytest.raises(RuntimeError):
            _ = cam.frame_rate
        with pytest.raises(RuntimeError):
            _ = cam.info

    def test_acquisition_start_raises_when_disconnected(self):
        cam = Camera()
        with pytest.raises(RuntimeError, match="not connected"):
            cam.acquisition_start()

    def test_read_frame_raises_when_disconnected(self):
        cam = Camera()
        with pytest.raises(RuntimeError, match="acquisition not active"):
            cam.read_frame()


class TestAcquisitionAPI:
    """Unit tests for acquisition_start/stop/contextmanager/read_frame.

    Uses a fake connected camera with mocked GVCP/GVSP — no network.
    """

    def test_is_acquiring_starts_false(self):
        cam = _make_fake_connected_camera()
        assert cam.is_acquiring is False

    def test_acquisition_start_sets_flag_and_writes_register(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream") as mock_start:
            cam.acquisition_start()
            mock_start.assert_called_once()
        cam._gvcp.write_reg.assert_any_call(reg.REG_ACQUISITION_START, 1)
        assert cam.is_acquiring is True

    def test_acquisition_start_idempotent(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
            n_writes = cam._gvcp.write_reg.call_count
            cam.acquisition_start()
            cam.acquisition_start()
        # No additional writes after the first start
        assert cam._gvcp.write_reg.call_count == n_writes
        assert cam.is_acquiring is True

    def test_acquisition_start_skips_start_stream_if_already_streaming(self):
        cam = _make_fake_connected_camera()
        cam._streaming = True
        with patch.object(cam, "start_stream") as mock_start:
            cam.acquisition_start()
            mock_start.assert_not_called()
        cam._gvcp.write_reg.assert_any_call(reg.REG_ACQUISITION_START, 1)

    def test_acquisition_stop_clears_flag_and_writes_register(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        cam._gvcp.reset_mock()
        cam.acquisition_stop()
        cam._gvcp.write_reg.assert_any_call(reg.REG_ACQUISITION_STOP, 1)
        assert cam.is_acquiring is False

    def test_acquisition_stop_idempotent(self):
        cam = _make_fake_connected_camera()
        # Stop when not acquiring should be a no-op
        cam.acquisition_stop()
        cam.acquisition_stop()
        # No register writes for ACQUISITION_STOP because flag was False
        for call in cam._gvcp.write_reg.call_args_list:
            assert call.args[0] != reg.REG_ACQUISITION_STOP

    def test_acquisition_contextmanager_starts_and_stops(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream"), cam.acquisition() as c:
            assert c is cam
            assert cam.is_acquiring is True
        assert cam.is_acquiring is False

    def test_acquisition_contextmanager_stops_on_exception(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream"), pytest.raises(ValueError):  # noqa: SIM117
            with cam.acquisition():
                assert cam.is_acquiring is True
                raise ValueError("oops")
        assert cam.is_acquiring is False

    def test_read_frame_raises_without_active_acquisition(self):
        cam = _make_fake_connected_camera()
        with pytest.raises(RuntimeError, match="acquisition not active"):
            cam.read_frame()

    def test_read_frame_returns_none_on_empty_queue(self):
        cam = _make_fake_connected_camera()
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        cam._gvsp.get_frame.return_value = None
        result = cam.read_frame(timeout=0.1)
        assert result is None

    def test_read_frame_strips_headers_when_convert_false(self):
        cam = _make_fake_connected_camera()
        # Fake raw frame: 2 header rows + 4 data rows of 8 cols
        raw = np.zeros((6, 8), dtype=np.uint16)
        raw[2:, :] = 42
        cam._gvsp.get_frame.return_value = raw
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame(timeout=0.0, convert=False, strip_header=True)
        assert result.shape == (4, 8)
        assert (result == 42).all()

    def test_read_frame_latest_drains_queue(self):
        """latest=True must return the newest frame, discarding older ones."""
        cam = _make_fake_connected_camera()
        # Three frames in queue, then None — latest should be frame3
        frame1 = np.full((6, 8), 10, dtype=np.uint16)
        frame2 = np.full((6, 8), 20, dtype=np.uint16)
        frame3 = np.full((6, 8), 30, dtype=np.uint16)
        cam._gvsp.get_frame.side_effect = [frame1, frame2, frame3, None]
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame(latest=True, convert=False, strip_header=False)
        # All three frames pulled, newest returned
        assert cam._gvsp.get_frame.call_count == 4  # 3 frames + 1 None
        assert (result == 30).all()  # newest

    def test_read_frame_latest_blocks_when_queue_empty(self):
        """latest=True with empty queue should block briefly for a frame
        if timeout > 0."""
        cam = _make_fake_connected_camera()
        fresh = np.full((6, 8), 99, dtype=np.uint16)
        # First call (drain attempt): None. Second call (blocking): a frame.
        cam._gvsp.get_frame.side_effect = [None, fresh]
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame(latest=True, timeout=0.1, convert=False, strip_header=False)
        assert (result == 99).all()
        assert cam._gvsp.get_frame.call_count == 2

    def test_read_frame_latest_non_blocking_returns_none(self):
        """latest=True with empty queue and timeout=0 returns None."""
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame.return_value = None
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame(latest=True, timeout=0.0)
        assert result is None

    def test_read_frame_default_preserves_order(self):
        """Without latest=True, the existing behavior is unchanged: one
        call to get_frame, returns whatever it returns."""
        cam = _make_fake_connected_camera()
        frame1 = np.zeros((6, 8), dtype=np.uint16)
        cam._gvsp.get_frame.return_value = frame1
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        cam._gvsp.get_frame.reset_mock()
        cam.read_frame(timeout=0.1, convert=False, strip_header=False)
        # Single call — no drain loop
        assert cam._gvsp.get_frame.call_count == 1

    def test_read_frame_calls_apply_calibration_when_convert_true(self):
        cam = _make_fake_connected_camera()
        fake_raw = np.zeros((6, 8), dtype=np.uint16)
        fake_calibrated = np.full((4, 8), 25.0, dtype=np.float32)
        cam._gvsp.get_frame.return_value = fake_raw
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        with patch.object(cam, "_apply_calibration", return_value=fake_calibrated) as mock_cal:
            result = cam.read_frame(timeout=0.0, convert=True)
        mock_cal.assert_called_once()
        assert result.shape == (4, 8)
        assert (result == 25.0).all()

    def test_read_frame_with_info_raises_without_active_acquisition(self):
        cam = _make_fake_connected_camera()
        with pytest.raises(RuntimeError, match="acquisition not active"):
            cam.read_frame_with_info()

    def test_read_frame_with_info_returns_none_on_timeout(self):
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame_with_info.return_value = None
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        assert cam.read_frame_with_info(timeout=0.1) is None

    def test_read_frame_with_info_returns_frame_and_info_strip_header(self):
        cam = _make_fake_connected_camera()
        raw = np.zeros((6, 8), dtype=np.uint16)
        raw[2:, :] = 42
        info = {"block_id": 7, "complete": True, "missing_packets": 0}
        cam._gvsp.get_frame_with_info.return_value = (raw, info)
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame_with_info(timeout=0.0, convert=False, strip_header=True)
        assert result is not None
        frame, returned_info = result
        assert frame.shape == (4, 8)
        assert (frame == 42).all()
        assert returned_info is info

    def test_read_frame_with_info_keeps_header_when_requested(self):
        cam = _make_fake_connected_camera()
        raw = np.full((6, 8), 17, dtype=np.uint16)
        info = {"block_id": 8, "complete": False, "missing_packets": 3}
        cam._gvsp.get_frame_with_info.return_value = (raw, info)
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame_with_info(timeout=0.0, convert=False, strip_header=False)
        assert result is not None
        frame, returned_info = result
        assert frame.shape == (6, 8)
        assert returned_info == info

    def test_read_frame_with_info_applies_calibration_when_convert_true(self):
        cam = _make_fake_connected_camera()
        raw = np.zeros((6, 8), dtype=np.uint16)
        calibrated = np.full((4, 8), 31.5, dtype=np.float32)
        info = {"block_id": 9, "complete": True}
        cam._gvsp.get_frame_with_info.return_value = (raw, info)
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        with patch.object(cam, "_apply_calibration", return_value=calibrated) as mock_cal:
            result = cam.read_frame_with_info(timeout=0.0, convert=True)
        mock_cal.assert_called_once()
        assert result is not None
        frame, returned_info = result
        assert frame.shape == (4, 8)
        assert (frame == 31.5).all()
        assert returned_info is info

    def test_read_frame_with_info_latest_drains_queue(self):
        cam = _make_fake_connected_camera()
        f1 = (np.full((6, 8), 10, dtype=np.uint16), {"block_id": 1, "complete": True})
        f2 = (np.full((6, 8), 20, dtype=np.uint16), {"block_id": 2, "complete": False})
        cam._gvsp.get_frame_with_info.side_effect = [f1, f2, None]
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame_with_info(latest=True, convert=False, strip_header=False)
        assert cam._gvsp.get_frame_with_info.call_count == 3
        assert result is not None
        frame, info = result
        assert (frame == 20).all()
        assert info["block_id"] == 2
        assert info["complete"] is False

    def test_read_frame_with_info_latest_blocks_when_queue_empty(self):
        cam = _make_fake_connected_camera()
        fresh = (np.full((6, 8), 99, dtype=np.uint16), {"block_id": 5, "complete": True})
        cam._gvsp.get_frame_with_info.side_effect = [None, fresh]
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        result = cam.read_frame_with_info(
            latest=True, timeout=0.1, convert=False, strip_header=False
        )
        assert result is not None
        frame, info = result
        assert (frame == 99).all()
        assert info["block_id"] == 5
        assert cam._gvsp.get_frame_with_info.call_count == 2

    def test_live_view_forwards_packet_delay(self):
        cam = _make_fake_connected_camera()
        with patch("pyTelops.gui.LiveView") as mock_lv:
            cam.live_view(colormap="hot", scale=3, packet_delay=2000)
        mock_lv.assert_called_once_with(
            cam,
            colormap="hot",
            scale=3,
            reference=None,
            boxes=(),
            edge_percentile=90.0,
            packet_delay=2000,
        )
        mock_lv.return_value.run.assert_called_once_with()

    def test_grab_uses_acquisition_lifecycle(self):
        """grab() should set _acquiring during the call and clear it after."""
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame.return_value = None  # timeout
        with patch.object(cam, "start_stream"), patch.object(cam, "stop_stream"):
            cam.grab(timeout=0.0)
        assert cam.is_acquiring is False  # restored

    def test_grab_inside_acquisition_does_not_stop_acquisition(self):
        """grab() inside an acquisition() block must leave acquisition running."""
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame.return_value = None
        with patch.object(cam, "start_stream"), patch.object(cam, "stop_stream"), cam.acquisition():
            cam.grab(timeout=0.0)
            assert cam.is_acquiring is True
        assert cam.is_acquiring is False

    def test_grab_flushes_receiver_when_not_streaming(self):
        """When the stream is not already running, grab() must fully flush
        the receiver before starting a new session (issue #21)."""
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame.return_value = None
        with patch.object(cam, "start_stream"), patch.object(cam, "stop_stream"):
            cam.grab(timeout=0.0)
        cam._gvsp.flush.assert_called_once()

    def test_grab_drains_stale_frame_before_returning_fresh_one(self):
        """If the stream is already running, grab() must discard any frame
        already queued from before this call and return the next fresh one.

        Regression test for issue #21: right after a calibration_mode
        change, grab() returned a frame left over in the receiver queue
        from before the change instead of a frame reflecting the new mode.
        """
        cam = _make_fake_connected_camera()
        cam._streaming = True  # receiver thread already running
        stale = np.full((6, 8), 111, dtype=np.uint16)
        fresh = np.full((6, 8), 222, dtype=np.uint16)
        # Non-blocking drain loop pops "stale" then finds the queue empty;
        # the subsequent blocking call returns the fresh frame.
        cam._gvsp.get_frame.side_effect = [stale, None, fresh]

        result = cam.grab(timeout=0.0, convert=False, strip_header=False)

        assert (result == 222).all()
        assert cam._gvsp.get_frame.call_count == 3
        # The receiver thread is alive here, so the raw socket must not be
        # touched -- only flush() (which drains the socket) is unsafe then.
        cam._gvsp.flush.assert_not_called()

    def test_acquire_uses_acquisition_lifecycle(self):
        cam = _make_fake_connected_camera()
        cam._gvsp.get_frame.return_value = None
        with patch.object(cam, "start_stream"), patch.object(cam, "stop_stream"):
            cam.acquire(n_frames=3, timeout=0.0)
        assert cam.is_acquiring is False

    def test_stop_stream_also_stops_acquisition(self):
        cam = _make_fake_connected_camera()
        cam._streaming = True
        with patch.object(cam, "start_stream"):
            cam.acquisition_start()
        # Stop stream without explicitly stopping acquisition first
        cam.stop_stream()
        assert cam.is_acquiring is False
        assert cam.is_streaming is False

    def test_buffer_clear_reapplies_config(self):
        """buffer_clear must auto-re-apply the last buffer_configure params
        so clear → record → download works without a manual re-configure."""
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = 100.0  # fake frame_rate for duration path
        cam.buffer_configure(n_sequences=2, frames_per_seq=500, pre_moi=10, moi_source="software")
        # Verify kwargs were stored
        assert cam._buffer_config_kwargs == {
            "n_sequences": 2,
            "frames_per_seq": 500,
            "pre_moi": 10,
            "moi_source": "software",
        }
        # Count configure-related register writes after the first configure
        configure_writes = [
            call
            for call in cam._gvcp.write_reg.call_args_list
            if call.args[0]
            in (
                reg.REG_MEMORY_BUFFER_NUM_SEQUENCES,
                reg.REG_MEMORY_BUFFER_SEQ_SIZE,
                reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE,
                reg.REG_MEMORY_BUFFER_MOI_SOURCE,
            )
        ]
        n_before_clear = len(configure_writes)
        # Clear — should trigger a re-apply of the same config
        cam.buffer_clear()
        # CLEAR_ALL was written
        cam._gvcp.write_reg.assert_any_call(reg.REG_MEMORY_BUFFER_CLEAR_ALL, 1)
        # And the full configure register block was written again
        configure_writes_after = [
            call
            for call in cam._gvcp.write_reg.call_args_list
            if call.args[0]
            in (
                reg.REG_MEMORY_BUFFER_NUM_SEQUENCES,
                reg.REG_MEMORY_BUFFER_SEQ_SIZE,
                reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE,
                reg.REG_MEMORY_BUFFER_MOI_SOURCE,
            )
        ]
        assert len(configure_writes_after) == n_before_clear + 4, (
            "buffer_clear must re-apply all 4 configure registers"
        )

    def test_buffer_clear_without_prior_configure_is_plain(self):
        """If buffer_configure was never called, buffer_clear should only
        clear and not attempt a re-apply."""
        cam = _make_fake_connected_camera()
        assert cam._buffer_config_kwargs is None
        cam.buffer_clear()
        cam._gvcp.write_reg.assert_any_call(reg.REG_MEMORY_BUFFER_CLEAR_ALL, 1)
        # No num-sequences write — no re-apply happened
        num_seq_writes = [
            call
            for call in cam._gvcp.write_reg.call_args_list
            if call.args[0] == reg.REG_MEMORY_BUFFER_NUM_SEQUENCES
        ]
        assert len(num_seq_writes) == 0

    def test_roi_offset_rejects_misaligned_x(self):
        """Client-side validation: offset_x must be a multiple of WIDTH_STEP (64)."""
        cam = _make_fake_connected_camera()
        # Stub resolution so the subwindow fit check doesn't fire first
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (64, 4))),
            pytest.raises(ValueError, match="multiple of 64"),
        ):
            cam.roi_offset = (96, 0)

    def test_roi_offset_rejects_misaligned_y(self):
        """Client-side validation: offset_y must be a multiple of HEIGHT_STEP (4)."""
        cam = _make_fake_connected_camera()
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (64, 4))),
            pytest.raises(ValueError, match="multiple of 4"),
        ):
            cam.roi_offset = (0, 3)

    def test_roi_offset_rejects_negative(self):
        cam = _make_fake_connected_camera()
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (64, 4))),
            pytest.raises(ValueError, match="non-negative"),
        ):
            cam.roi_offset = (-64, 0)

    def test_roi_offset_rejects_out_of_bounds(self):
        """x + width must fit within sensor width."""
        cam = _make_fake_connected_camera()
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))),
            pytest.raises(ValueError, match="exceeds sensor width"),
        ):
            cam.roi_offset = (256, 0)  # 256 + 128 = 384 > 320

    def test_roi_offset_accepts_valid_values(self):
        cam = _make_fake_connected_camera()
        with patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))):
            cam.roi_offset = (64, 96)
            cam._gvcp.write_reg.assert_any_call(reg.REG_OFFSET_X, 64)
            cam._gvcp.write_reg.assert_any_call(reg.REG_OFFSET_Y, 96)

    @staticmethod
    def _offset_cam(x, y, center=0, locked=0):
        cam = _make_fake_connected_camera()
        values = {
            reg.REG_OFFSET_X: x,
            reg.REG_OFFSET_Y: y,
            reg.REG_CENTER_IMAGE: center,
            reg.REG_LOCKED_CENTER_IMAGE: locked,
        }
        cam._gvcp.read_reg.side_effect = lambda addr: values[addr]
        return cam

    def test_roi_offset_unchanged_does_not_write(self):
        cam = self._offset_cam(0, 0)
        with patch.object(type(cam), "resolution", new=property(lambda self: (320, 256))):
            cam.roi_offset = (0, 0)
        cam._gvcp.write_reg.assert_not_called()

    def test_roi_offset_only_x_changed_writes_only_x(self):
        cam = self._offset_cam(0, 0)
        with patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))):
            cam.roi_offset = (64, 0)
        cam._gvcp.write_reg.assert_called_once_with(reg.REG_OFFSET_X, 64)

    def test_roi_offset_both_changed_writes_both(self):
        cam = self._offset_cam(0, 0)
        with patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))):
            cam.roi_offset = (64, 96)
        assert cam._gvcp.write_reg.call_count == 2

    def test_roi_offset_write_fails_center_image_on(self):
        cam = self._offset_cam(0, 0, center=1)
        cam._gvcp.write_reg.side_effect = GVCPError("locked")
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))),
            pytest.raises(GVCPError, match="CenterImage") as exc,
        ):
            cam.roi_offset = (64, 0)
        assert isinstance(exc.value.__cause__, GVCPError)

    def test_roi_offset_write_fails_center_image_locked(self):
        cam = self._offset_cam(0, 0, center=1, locked=1)
        cam._gvcp.write_reg.side_effect = GVCPError("locked")
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))),
            pytest.raises(GVCPError, match="always centers") as exc,
        ):
            cam.roi_offset = (64, 0)
        assert "write_register" not in str(exc.value)

    def test_roi_offset_write_fails_center_image_off(self):
        cam = self._offset_cam(0, 0, center=0)
        cam._gvcp.write_reg.side_effect = GVCPError("boom")
        with (
            patch.object(type(cam), "resolution", new=property(lambda self: (128, 64))),
            pytest.raises(GVCPError, match="boom"),
        ):
            cam.roi_offset = (64, 0)

    def test_packet_delay_default_is_zero_override_none(self):
        cam = _make_fake_connected_camera()
        # Override flag starts None = "use default 0 in start_stream"
        assert cam._packet_delay_override is None

    def test_packet_delay_getter_reads_register(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = 1234
        assert cam.packet_delay == 1234
        cam._gvcp.read_reg.assert_called_with(REG_SC_PACKET_DELAY)

    def test_packet_delay_setter_writes_register_and_override(self):
        cam = _make_fake_connected_camera()
        cam.packet_delay = 1000
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 1000)
        assert cam._packet_delay_override == 1000

    def test_packet_delay_setter_rejects_negative(self):
        cam = _make_fake_connected_camera()
        with pytest.raises(ValueError, match="non-negative"):
            cam.packet_delay = -1

    def test_packet_delay_setter_coerces_int(self):
        cam = _make_fake_connected_camera()
        cam.packet_delay = 500.7  # float — should be coerced
        assert cam._packet_delay_override == 500

    def test_start_stream_forces_zero_when_no_override(self):
        """Backward compat: unchanged default behavior when user doesn't
        touch packet_delay. start_stream forces the register to 0."""
        cam = _make_fake_connected_camera()
        # Simulate a non-zero persistent camera setting
        cam._gvcp.read_reg.return_value = 5000
        cam.start_stream()
        # Should have written 0 because override is None (default behavior)
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 0)
        assert cam._packet_delay_override is None  # still untouched

    def test_start_stream_respects_override(self):
        """New behavior: if user set packet_delay, start_stream uses it
        instead of forcing to 0."""
        cam = _make_fake_connected_camera()
        cam.packet_delay = 1000  # user sets an override
        # Simulate register being reset to 0 externally (e.g., after
        # a previous stop_stream or a camera reset)
        cam._gvcp.read_reg.return_value = 0
        cam._gvcp.reset_mock()
        cam.start_stream()
        # Should re-apply the user's override, NOT force to 0
        write_calls = [
            call
            for call in cam._gvcp.write_reg.call_args_list
            if call.args[0] == REG_SC_PACKET_DELAY
        ]
        assert len(write_calls) == 1
        assert write_calls[0].args[1] == 1000

    def test_start_stream_skips_rewrite_if_override_matches(self):
        """Optimization: don't rewrite register if it's already at the
        target value (whether override or default 0)."""
        cam = _make_fake_connected_camera()
        cam.packet_delay = 1000  # triggers one write in the setter
        cam._gvcp.reset_mock()
        # Camera is already at 1000
        cam._gvcp.read_reg.return_value = 1000
        cam.start_stream()
        # start_stream should NOT have written REG_SC_PACKET_DELAY again
        delay_writes = [
            call
            for call in cam._gvcp.write_reg.call_args_list
            if call.args[0] == REG_SC_PACKET_DELAY
        ]
        assert len(delay_writes) == 0

    def test_packet_delay_survives_stream_restart(self):
        """The user override persists across stop_stream/start_stream."""
        cam = _make_fake_connected_camera()
        cam.packet_delay = 1500
        assert cam._packet_delay_override == 1500
        # Fake a stop and a new start
        cam._streaming = False
        cam._gvcp.read_reg.return_value = 0  # as if register was reset
        cam._gvcp.reset_mock()
        cam.start_stream()
        # Override should have been re-applied
        cam._gvcp.write_reg.assert_any_call(REG_SC_PACKET_DELAY, 1500)
        # Override flag is still set for future restarts
        assert cam._packet_delay_override == 1500

    def test_grab_cleans_up_stream_if_acquisition_start_raises(self):
        """Regression test: if write_reg(REG_ACQUISITION_START) raises,
        the previously-started stream socket must still be torn down."""
        from pyGigEVision import GVCPError

        cam = _make_fake_connected_camera()

        # Make start_stream succeed (sets _streaming=True), but the
        # subsequent acquisition register write raises.
        def fake_start_stream():
            cam._streaming = True

        cam._gvcp.write_reg.side_effect = GVCPError("simulated")
        stop_stream_called = []
        with (
            patch.object(cam, "start_stream", side_effect=fake_start_stream),
            patch.object(cam, "stop_stream", side_effect=lambda: stop_stream_called.append(True)),
            pytest.raises(GVCPError),
        ):
            cam.grab(timeout=0.0)
        assert stop_stream_called, (
            "grab() must call stop_stream() in cleanup if "
            "acquisition_start() raised after start_stream() succeeded"
        )


class TestDiscover:
    """Test discovery function."""

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_discover_returns_list(self, mock_disc):
        mock_disc.return_value = [
            {"ip": "169.254.67.34", "manufacturer": "Telops Inc.", "model": "FAST M3k"}
        ]
        cameras = discover()
        assert len(cameras) == 1
        assert cameras[0]["ip"] == "169.254.67.34"

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_discover_empty(self, mock_disc):
        mock_disc.return_value = []
        cameras = discover()
        assert cameras == []

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_discover_filters_non_telops_by_default(self, mock_disc):
        """discover() must only return Telops devices by default, even
        when other GigE Vision cameras are on the same network."""
        mock_disc.return_value = [
            {
                "ip": "192.168.221.198",
                "manufacturer": "MICRO-EPSILON Optronic GmbH",
                "model": "scanCONTROL 2500-50",
            },
            {"ip": "169.254.67.34", "manufacturer": "Telops Inc.", "model": "TS-IR"},
            {"ip": "169.254.10.1", "manufacturer": "FLIR Systems", "model": "A50"},
        ]
        cameras = discover()
        assert len(cameras) == 1
        assert cameras[0]["manufacturer"] == "Telops Inc."
        assert cameras[0]["ip"] == "169.254.67.34"

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_discover_all_vendors_returns_everything(self, mock_disc):
        """all_vendors=True returns every GigE Vision device found."""
        mock_disc.return_value = [
            {
                "ip": "192.168.221.198",
                "manufacturer": "MICRO-EPSILON Optronic GmbH",
                "model": "scanCONTROL 2500-50",
            },
            {"ip": "169.254.67.34", "manufacturer": "Telops Inc.", "model": "TS-IR"},
        ]
        cameras = discover(all_vendors=True)
        assert len(cameras) == 2

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_discover_filter_with_interface_ip(self, mock_disc):
        """Filter also applies when interface_ip is explicitly passed."""
        mock_disc.return_value = [
            {"ip": "192.168.1.5", "manufacturer": "Basler", "model": "acA2000"},
            {"ip": "192.168.1.6", "manufacturer": "Telops Inc.", "model": "FAST M3k"},
        ]
        cameras = discover(interface_ip="192.168.1.10")
        assert len(cameras) == 1
        assert cameras[0]["manufacturer"] == "Telops Inc."

    @patch("pyTelops.camera.GVCPClient.discover")
    def test_connect_reports_other_vendors_in_error(self, mock_disc):
        """connect() should mention detected non-Telops devices when it
        can't find a Telops camera — makes mixed-vendor setup mistakes
        obvious."""
        mock_disc.return_value = [
            {
                "ip": "192.168.221.198",
                "manufacturer": "MICRO-EPSILON Optronic GmbH",
                "model": "scanCONTROL 2500-50",
            },
        ]
        cam = Camera()
        with pytest.raises(RuntimeError, match="MICRO-EPSILON"):
            cam.connect()


class TestConnectLocalIP:
    """connect() binds the interface the camera replied on during discovery."""

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for")
    @patch("pyTelops.camera.discover")
    def test_connect_binds_discovered_reply_interface(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        mock_disc.return_value = [
            {
                "ip": "169.254.123.5",
                "manufacturer": "Telops Inc.",
                "model": "TS-IR",
                "reachable": True,
                "interface_ip": "169.254.27.140",
            }
        ]
        mock_gvcp_cls.return_value.read_reg.return_value = 0  # device ready
        cam = Camera()
        try:
            cam.connect()
            mock_gvcp_cls.assert_called_once_with("169.254.123.5", "169.254.27.140", ANY)
            mock_find.assert_not_called()
        finally:
            Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_falls_back_when_no_interface_ip(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        mock_disc.return_value = [
            {
                "ip": "169.254.123.5",
                "manufacturer": "Telops Inc.",
                "model": "TS-IR",
                "reachable": True,
            }
        ]
        mock_gvcp_cls.return_value.read_reg.return_value = 0
        cam = Camera()
        try:
            cam.connect()
            mock_find.assert_called_once_with("169.254.123.5")
            mock_gvcp_cls.assert_called_once_with("169.254.123.5", "169.254.9.9", ANY)
        finally:
            Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_explicit_ip_learns_interface_from_sweep(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        # An explicit camera IP skips camera selection but still runs a
        # discovery sweep to learn the reply interface; OS routing picks
        # among several link-local interfaces by metric, not reachability.
        mock_disc.return_value = [
            {
                "ip": "169.254.50.50",
                "manufacturer": "Telops Inc.",
                "model": "TS-IR",
                "reachable": True,
                "interface_ip": "169.254.27.140",
            }
        ]
        mock_gvcp_cls.return_value.read_reg.return_value = 0
        cam = Camera(ip="169.254.50.50")
        try:
            cam.connect()
            mock_gvcp_cls.assert_called_once_with("169.254.50.50", "169.254.27.140", ANY)
            mock_find.assert_not_called()
        finally:
            Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_explicit_ip_falls_back_when_sweep_misses(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        # A camera the sweep cannot see (routed subnet) falls back to OS
        # routing, which is correct for routed paths.
        mock_disc.return_value = []
        mock_gvcp_cls.return_value.read_reg.return_value = 0
        cam = Camera(ip="192.168.1.80")
        try:
            cam.connect()
            mock_find.assert_called_once_with("192.168.1.80")
            mock_gvcp_cls.assert_called_once_with("192.168.1.80", "169.254.9.9", ANY)
        finally:
            Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_explicit_ip_falls_back_when_sweep_fails(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        # A discovery error must not break explicit-IP connects.
        mock_disc.side_effect = OSError("no sockets")
        mock_gvcp_cls.return_value.read_reg.return_value = 0
        cam = Camera(ip="169.254.50.50")
        try:
            cam.connect()
            mock_find.assert_called_once_with("169.254.50.50")
        finally:
            Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_falls_back_when_interface_ip_is_empty(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        # The protocol layer reports an empty interface_ip when the OS chose
        # the discovery socket; connect() must treat it as unknown and fall back.
        mock_disc.return_value = [
            {
                "ip": "169.254.123.5",
                "manufacturer": "Telops Inc.",
                "model": "TS-IR",
                "reachable": True,
                "interface_ip": "",
            }
        ]
        mock_gvcp_cls.return_value.read_reg.return_value = 0
        cam = Camera()
        try:
            cam.connect()
            mock_find.assert_called_once_with("169.254.123.5")
            mock_gvcp_cls.assert_called_once_with("169.254.123.5", "169.254.9.9", ANY)
        finally:
            Camera._active_cameras.clear()


class TestDevicePowerControl:
    """Software power-state control (standby/on) and firmware reset."""

    def test_power_state_returns_enum(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.ON)
        assert cam.power_state == reg.DevicePowerState.ON

    def test_standby_commands_setpoint_when_on(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.ON)
        cam.standby()
        cam._gvcp.write_reg.assert_any_call(
            reg.REG_DEVICE_POWER_STATE_SETPOINT, int(reg.DevicePowerState.STANDBY)
        )

    def test_standby_idempotent_when_already_standby(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.STANDBY)
        cam.standby()
        assert not any(
            c.args and c.args[0] == reg.REG_DEVICE_POWER_STATE_SETPOINT
            for c in cam._gvcp.write_reg.call_args_list
        )

    def test_power_on_commands_setpoint_and_waits(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.STANDBY)
        cam.wait_until_ready = MagicMock()
        cam.power_on(timeout=300)
        cam._gvcp.write_reg.assert_any_call(
            reg.REG_DEVICE_POWER_STATE_SETPOINT, int(reg.DevicePowerState.ON)
        )
        cam.wait_until_ready.assert_called_once_with(cooling_timeout=300)

    def test_power_on_wait_false_skips_ready(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.STANDBY)
        cam.wait_until_ready = MagicMock()
        cam.power_on(wait=False)
        cam.wait_until_ready.assert_not_called()

    def test_power_on_idempotent_when_already_on(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = int(reg.DevicePowerState.ON)
        cam.wait_until_ready = MagicMock()
        cam.power_on(wait=False)
        assert not any(
            c.args and c.args[0] == reg.REG_DEVICE_POWER_STATE_SETPOINT
            for c in cam._gvcp.write_reg.call_args_list
        )

    def test_reset_commands_reset_then_disconnects(self):
        cam = _make_fake_connected_camera()
        cam._camera_ip = "169.254.1.5"
        gvcp = cam._gvcp
        cam.reset()
        gvcp.write_reg.assert_any_call(reg.REG_DEVICE_RESET, 1)
        assert cam.is_connected is False
        # cached IP cleared so the next connect() re-discovers the rebooted camera
        assert cam.camera_ip is None

    def test_reset_requires_connection(self):
        with pytest.raises(RuntimeError):
            Camera().reset()


class TestConnectTimeout:
    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover")
    def test_connect_forwards_timeouts_to_wait_until_ready(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        # issue #15: connect() must forward the readiness timeouts so a
        # from-cold camera is waited out.
        mock_disc.return_value = []
        mock_gvcp_cls.return_value.read_reg.return_value = 1  # DEVICE_NOT_READY
        mock_gvcp_cls.return_value._control_lost = False
        cam = Camera(ip="169.254.50.50")
        with patch.object(Camera, "wait_until_ready") as wur:
            try:
                cam.connect(timeout=30, cooling_timeout=900)
                wur.assert_called_once_with(timeout=30, cooling_timeout=900)
            finally:
                Camera._active_cameras.clear()


class _FakeClock:
    """Deterministic clock: each sleep() advances monotonic() by that much."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


class TestWaitUntilReady:
    """Short budget when the camera is stuck/unresponsive; long budget while it
    is actively cooling or initialising (issue #15 follow-up)."""

    def test_returns_when_ready(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = 0  # DEVICE_NOT_READY = 0
        cam.wait_until_ready(verbose=False)  # returns without raising

    def test_fails_fast_when_not_progressing(self):
        # not_ready but TDC shows no cooling/init activity -> stuck -> short budget
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda a: 1 if a == reg.REG_DEVICE_NOT_READY else 0
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(TimeoutError),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert 10 <= clk.t < 600  # bailed on the short budget, not the long one

    def test_patient_while_cooling(self):
        # not_ready + cooling well past the short budget, then ready -> no raise
        cam = _make_fake_connected_camera()
        state = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                state["n"] += 1
                return 0 if state["n"] > 20 else 1
            return reg.TDC_WAITING_FOR_COOLER  # actively cooling -> progressing

        cam._gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert clk.t > 10  # waited past the short budget because it was cooling

    def test_invalid_params_is_not_progressing(self):
        # "invalid parameters" is an error state that won't resolve by waiting
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda a: (
            1 if a == reg.REG_DEVICE_NOT_READY else reg.TDC_WAITING_FOR_VALID_PARAMS
        )
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(TimeoutError),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert clk.t < 600

    def test_survives_generic_error_and_busy_after_cal_loading_seen(self):
        # Issue #46: during calibration load, camera shows CAL_INIT | CAL_DATA
        # then returns GENERIC_ERROR / BUSY for > short timeout before ready.
        cam = _make_fake_connected_camera()
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                if polls["n"] == 1:
                    return 1
                if polls["n"] <= 5:
                    raise GVCPError("generic", 0x8FFF)
                if polls["n"] <= 8:
                    raise GVCPError("busy", 0x8007)
                return 0
            if addr == reg.REG_TDC_STATUS:
                if polls["n"] == 1:
                    return reg.TDC_WAITING_FOR_CAL_INIT | reg.TDC_WAITING_FOR_CAL_DATA
                if polls["n"] <= 8:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            return 0

        cam._gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert polls["n"] == 9
        assert clk.t > 10  # waited past short timeout because CAL flags set progressing_seen

    @pytest.mark.parametrize(
        "cal_flag",
        [
            reg.TDC_WAITING_FOR_CAL_INIT,
            reg.TDC_WAITING_FOR_CAL_DATA,
            reg.TDC_WAITING_FOR_IMAGE_CORRECTION,
        ],
    )
    def test_waits_when_not_ready_is_zero_but_cal_flag_set(self, cal_flag):
        # REG_DEVICE_NOT_READY == 0 while CAL_INIT or CAL_DATA is still set -> keep waiting.
        cam = _make_fake_connected_camera()
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                return 0
            if addr == reg.REG_TDC_STATUS:
                return cal_flag if polls["n"] < 4 else 0
            return 0

        cam._gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert polls["n"] == 4
        assert clk.t == pytest.approx(6.0)

    def test_waits_when_not_ready_is_zero_but_tdc_status_returns_generic_error(self):
        # REG_DEVICE_NOT_READY == 0 while REG_TDC_STATUS raises GENERIC_ERROR -> still busy.
        cam = _make_fake_connected_camera()
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                return 0
            if addr == reg.REG_TDC_STATUS:
                if polls["n"] < 3:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            return 0

        cam._gvcp.read_reg.side_effect = rd
        assert cam._needs_ready_wait() is True
        polls["n"] = 0
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert polls["n"] == 3
        assert clk.t == pytest.approx(4.0)

    def test_permanent_gvcp_error_raises_immediately(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = GVCPError("access denied", 0x8006)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(GVCPError) as exc,
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert exc.value.status == 0x8006
        assert clk.t == 0.0

    def test_udp_timeout_expires_on_short_budget(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = GVCPError("timeout", 0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(TimeoutError, match="not responding") as exc,
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=False)
        assert exc.value.__cause__ is None
        assert 10 <= clk.t < 600

    def test_busy_timeout_chains_error_and_preserves_still_cooling(self):
        cam = _make_fake_connected_camera()
        polls = {"n": 0}
        busy_err = GVCPError("generic", 0x8FFF)

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                if polls["n"] == 1:
                    return 1
                raise busy_err
            if addr == reg.REG_TDC_STATUS:
                if polls["n"] == 1:
                    return reg.TDC_WAITING_FOR_CAL_INIT
                raise busy_err
            return 0

        cam._gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(
                TimeoutError,
                match=r"camera busy \(loading calibration or correction\).*still cooling",
            ) as exc,
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=20, verbose=False)
        assert exc.value.__cause__ is busy_err

    def test_verbose_prints_camera_busy_when_no_tdc_reasons(self, capsys):
        cam = _make_fake_connected_camera()
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                if polls["n"] == 1:
                    raise GVCPError("busy", 0x8007)
                return 0
            if addr == reg.REG_TDC_STATUS:
                if polls["n"] == 1:
                    raise GVCPError("busy", 0x8007)
                return 0
            return 0

        cam._gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.wait_until_ready(timeout=10, cooling_timeout=600, verbose=True)
        out = capsys.readouterr().out
        assert "Waiting: Camera busy" in out
        assert "Camera ready." in out


class TestConnectAndCheckReadyCalibrationWait:
    """connect() and _check_ready() wait through busy/calibration-load states (issue #46)."""

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover", return_value=[])
    def test_connect_waits_through_generic_error_during_cal_load(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        gvcp = mock_gvcp_cls.return_value
        gvcp.control_lost = False
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                if polls["n"] == 1:
                    return 1  # triggers _needs_ready_wait -> wait_until_ready
                if polls["n"] == 2:
                    return 1  # first poll inside wait_until_ready sees CAL_INIT
                if polls["n"] <= 5:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            if addr == reg.REG_TDC_STATUS:
                if polls["n"] == 2:
                    return reg.TDC_WAITING_FOR_CAL_INIT | reg.TDC_WAITING_FOR_CAL_DATA
                if polls["n"] <= 5:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            return 0

        gvcp.read_reg.side_effect = rd
        clk = _FakeClock()
        cam = Camera(ip="169.254.50.50")
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            try:
                cam.connect(timeout=10, cooling_timeout=600)
                assert polls["n"] == 6
                assert clk.t == pytest.approx(8.0)
            finally:
                Camera._active_cameras.clear()

    @pytest.mark.parametrize(
        "mode",
        ["generic_error", "busy", "cal_init"],
    )
    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover", return_value=[])
    def test_connect_enters_wait_until_ready_on_initial_busy_or_cal_init(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls, mode
    ):
        gvcp = mock_gvcp_cls.return_value
        gvcp.control_lost = False

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                if mode == "generic_error":
                    raise GVCPError("generic", 0x8FFF)
                if mode == "busy":
                    raise GVCPError("busy", 0x8007)
                return 0
            if addr == reg.REG_TDC_STATUS and mode == "cal_init":
                return reg.TDC_WAITING_FOR_CAL_INIT
            return 0

        gvcp.read_reg.side_effect = rd
        cam = Camera(ip="169.254.50.50")
        with patch.object(Camera, "wait_until_ready") as wur:
            try:
                cam.connect(timeout=15, cooling_timeout=300)
                wur.assert_called_once_with(timeout=15, cooling_timeout=300)
            finally:
                Camera._active_cameras.clear()

    @patch("pyTelops.camera.GVSPReceiver")
    @patch("pyTelops.camera.GVCPClient")
    @patch("pyTelops.camera._find_local_ip_for", return_value="169.254.9.9")
    @patch("pyTelops.camera.discover", return_value=[])
    def test_connect_does_not_swallow_gvcp_error_from_wait_until_ready(
        self, mock_disc, mock_find, mock_gvcp_cls, mock_gvsp_cls
    ):
        gvcp = mock_gvcp_cls.return_value
        gvcp.control_lost = False
        gvcp.read_reg.side_effect = [1, GVCPError("access denied", 0x8006)]
        cam = Camera(ip="169.254.50.50")
        try:
            with pytest.raises(GVCPError) as exc:
                cam.connect(timeout=10, cooling_timeout=600)
            assert exc.value.status == 0x8006
        finally:
            Camera._active_cameras.clear()

    @pytest.mark.parametrize(
        "mode",
        ["generic_error", "busy", "cal_init", "cal_data", "image_correction"],
    )
    def test_check_ready_enters_wait_on_busy_or_cal_loading(self, mode):
        cam = _make_fake_connected_camera()

        def rd(addr):
            if addr == reg.REG_DEVICE_NOT_READY:
                if mode == "generic_error":
                    raise GVCPError("generic", 0x8FFF)
                if mode == "busy":
                    raise GVCPError("busy", 0x8007)
                return 0
            if addr == reg.REG_TDC_STATUS:
                if mode == "cal_init":
                    return reg.TDC_WAITING_FOR_CAL_INIT
                if mode == "cal_data":
                    return reg.TDC_WAITING_FOR_CAL_DATA
                if mode == "image_correction":
                    return reg.TDC_WAITING_FOR_IMAGE_CORRECTION
            return 0

        cam._gvcp.read_reg.side_effect = rd
        with patch.object(cam, "wait_until_ready") as wur:
            cam._check_ready()
            wur.assert_called_once_with()

    def test_check_ready_does_not_swallow_timeout_error(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = GVCPError("busy", 0x8007)
        with (
            patch.object(cam, "wait_until_ready", side_effect=TimeoutError("still busy")),
            pytest.raises(TimeoutError, match="still busy"),
        ):
            cam._check_ready()


class TestCalibrationReloadWaitAndRetry:
    """Setting changes and stream/acquisition starts wait through calibration reloads (issue #46)."""

    @pytest.mark.parametrize("mode", ["cal_flags", "generic_error"])
    def test_integration_time_waits_through_cal_reload(self, mode):
        cam = _make_fake_connected_camera()
        polls = {"n": 0}

        def rd(addr):
            if addr == reg.REG_EXPOSURE_AUTO:
                return reg.ExposureAuto.OFF
            if addr == reg.REG_DEVICE_NOT_READY:
                polls["n"] += 1
                if mode == "generic_error" and polls["n"] <= 3:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            if addr == reg.REG_TDC_STATUS:
                if mode == "cal_flags" and polls["n"] <= 3:
                    return reg.TDC_WAITING_FOR_CAL_INIT | reg.TDC_WAITING_FOR_CAL_DATA
                if mode == "generic_error" and polls["n"] <= 3:
                    raise GVCPError("generic", 0x8FFF)
                return 0
            return 0

        cam._gvcp.read_reg.side_effect = rd
        cam._gvcp.read_float.return_value = 100.0
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.integration_time = 200.0
        cam._gvcp.write_float.assert_called_once_with(reg.REG_EXPOSURE_TIME, 200.0)
        assert polls["n"] == 4
        assert clk.t == pytest.approx(4.0)

    def test_resolution_and_calibration_mode_check_ready_after_write(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = 100.0
        events = []

        def wr(addr, val):
            events.append(("write", addr, val))

        cam._gvcp.write_reg.side_effect = wr
        with patch.object(cam, "_check_ready", side_effect=lambda: events.append(("check_ready",))):
            cam.resolution = (128, 64)
            cam.calibration_mode = "NUC"

        assert events == [
            ("write", reg.REG_WIDTH, 128),
            ("write", reg.REG_HEIGHT, 66),
            ("check_ready",),
            ("write", reg.REG_CALIBRATION_MODE, int(reg.CalibrationMode.NUC)),
            ("check_ready",),
        ]

    def test_check_fps_clamped_retries_through_generic_error_and_warns(self):
        cam = _make_fake_connected_camera()
        calls = {"n": 0}

        def rf(addr):
            if addr == reg.REG_ACQUISITION_FRAME_RATE:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise GVCPError("generic", 0x8FFF)
                return 50.0
            if addr == reg.REG_FRAME_RATE_MAX:
                return 50.0
            return 0.0

        cam._gvcp.read_float.side_effect = rf
        with (
            patch.object(cam, "wait_until_ready") as wur,
            pytest.warns(UserWarning, match="Frame rate was reduced from 100 to 50 Hz"),
        ):
            cam._check_fps_clamped(100.0)
        wur.assert_called_once_with()
        assert calls["n"] == 2

    def test_check_fps_clamped_suppresses_persistent_busy_error(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.side_effect = GVCPError("generic", 0x8FFF)
        with patch.object(cam, "wait_until_ready") as wur:
            cam._check_fps_clamped(100.0)
        wur.assert_called_once_with()

    def test_check_fps_clamped_raises_non_busy_error_immediately(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.side_effect = GVCPError("access denied", 0x8006)
        with (
            patch.object(cam, "wait_until_ready") as wur,
            pytest.raises(GVCPError) as exc,
        ):
            cam._check_fps_clamped(100.0)
        assert exc.value.status == 0x8006
        wur.assert_not_called()

    def test_acquisition_start_retries_through_generic_error_when_status_zero(self):
        cam = _make_fake_connected_camera()
        cam._streaming = True
        attempts = {"n": 0}

        def wr(addr, val):
            if addr == reg.REG_ACQUISITION_START:
                attempts["n"] += 1
                if attempts["n"] <= 3:
                    raise GVCPError("generic", 0x8FFF)

        cam._gvcp.write_reg.side_effect = wr
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.acquisition_start()
        assert cam.is_acquiring is True
        assert attempts["n"] == 4
        assert clk.t == pytest.approx(1.5)

    def test_acquisition_start_raises_non_busy_error_immediately(self):
        cam = _make_fake_connected_camera()
        cam._streaming = True
        cam._gvcp.write_reg.side_effect = GVCPError("access denied", 0x8006)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(GVCPError) as exc,
        ):
            cam.acquisition_start()
        assert exc.value.status == 0x8006
        assert clk.t == 0.0

    def test_start_stream_retries_writes_through_generic_error_when_status_zero(self):
        cam = _make_fake_connected_camera()

        def rd(addr):
            if addr == REG_SC_PACKET_SIZE:
                return 576  # differs from 1500 so write is exercised
            return 0  # DEVICE_NOT_READY=0, TDC_STATUS=0, PACKET_DELAY=0

        failed_once = set()

        def wr(addr, val):
            if (
                addr in {REG_SC_PACKET_SIZE, REG_SC_DEST_ADDR, REG_SC_HOST_PORT}
                and addr not in failed_once
            ):
                failed_once.add(addr)
                raise GVCPError("generic", 0x8FFF)

        cam._gvcp.read_reg.side_effect = rd
        cam._gvcp.write_reg.side_effect = wr
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
        ):
            cam.start_stream()
        assert cam.is_streaming is True
        assert failed_once == {REG_SC_PACKET_SIZE, REG_SC_DEST_ADDR, REG_SC_HOST_PORT}
        assert clk.t == pytest.approx(1.5)

    def test_start_stream_persistent_generic_error_raises_packet_size_error(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda addr: 576 if addr == REG_SC_PACKET_SIZE else 0
        cam._gvcp.write_reg.side_effect = GVCPError("generic", 0x8FFF)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(GVCPError, match="rejected the stream packet size") as exc,
        ):
            cam.start_stream()
        assert exc.value.status == 0x8FFF
        assert isinstance(exc.value.__cause__, GVCPError)
        assert clk.t == pytest.approx(10.0)

    def test_start_stream_non_busy_error_on_dest_addr_raises_immediately(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda addr: 1500 if addr == REG_SC_PACKET_SIZE else 0

        def wr(addr, val):
            if addr == REG_SC_DEST_ADDR:
                raise GVCPError("access denied", 0x8006)

        cam._gvcp.write_reg.side_effect = wr
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", clk.sleep),
            pytest.raises(GVCPError) as exc,
        ):
            cam.start_stream()
        assert exc.value.status == 0x8006
        assert clk.t == 0.0


class TestDiagnosticsSentinel:
    """Unsupported temperature locations must map to None, not the raw ADC-floor
    sentinel the camera returns instead (issue #16)."""

    def test_temperature_sentinel_maps_to_none(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = -138.30128479003906
        d = cam.diagnostics()
        assert d["temperatures"]
        assert all(v is None for v in d["temperatures"].values())

    def test_zero_temperature_maps_to_none(self):
        # Unimplemented Mainboard location reads exactly 0.0 on the TS-IR (#20)
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = 0.0
        d = cam.diagnostics()
        assert all(v is None for v in d["temperatures"].values())

    def test_real_temperature_preserved(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = -196.3
        d = cam.diagnostics()
        assert all(v == -196.3 for v in d["temperatures"].values())


class TestTemperature:
    """``temperature`` must read the selector-based DeviceTemperature register.
    0xE970, the address it used before, is the external fan speed mode (issue #20)."""

    def test_temperature_reads_sensor_location(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = -196.3
        assert cam.temperature == -196.3
        cam._gvcp.write_reg.assert_called_with(
            reg.REG_DEVICE_TEMPERATURE_SELECTOR, int(reg.TemperatureLocation.SENSOR)
        )
        cam._gvcp.read_float.assert_called_with(reg.REG_DEVICE_TEMPERATURE_READOUT)

    def test_info_temperature_matches_property(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.side_effect = lambda a: (
            -196.3 if a == reg.REG_DEVICE_TEMPERATURE_READOUT else 1.0
        )
        assert cam.info["temperature_c"] == -196.3


def _make_buffer_camera(
    pre_moi: int = 100,
    frames_per_seq: int | None = None,
    fps: float = 2000.0,
    n_sequences: int = 1,
    moi_source: str = "software",
    config_kwargs: bool = True,
):
    """Fake camera configured for buffer recording.

    ``read_reg`` answers from a register map (the global 0 of
    :func:`_make_fake_connected_camera` would make buffer_record hang on the
    sequence counter), and ``read_float`` returns the frame rate.
    ``frames_per_seq`` defaults to a slot that can hold ``pre_moi``, which is
    what :meth:`buffer_configure` would enforce.
    """
    if frames_per_seq is None:
        frames_per_seq = max(400, pre_moi)
    cam = _make_fake_connected_camera()
    registers = {
        reg.REG_DEVICE_NOT_READY: 0,
        reg.REG_TDC_STATUS: 0,
        reg.REG_MEMORY_BUFFER_SEQ_SIZE: frames_per_seq,
        reg.REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE: frames_per_seq,
        reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE: pre_moi,
        reg.REG_MEMORY_BUFFER_MOI_SOURCE: int(reg.MemoryBufferMOISource.SOFTWARE),
        reg.REG_MEMORY_BUFFER_SEQ_COUNT: 10**6,
    }
    cam._gvcp.read_reg.side_effect = lambda addr: registers.get(addr, 0)
    cam._gvcp.read_float.return_value = fps
    cam._buffer_n_sequences = n_sequences
    if config_kwargs:
        cam._buffer_config_kwargs = dict(
            n_sequences=n_sequences,
            frames_per_seq=frames_per_seq,
            pre_moi=pre_moi,
            moi_source=moi_source,
        )
    return cam


def _written(cam):
    """Addresses written through the mock GVCP, in order."""
    return [call.args[0] for call in cam._gvcp.write_reg.call_args_list]


def _write_log(cam, clk):
    """Record (address, clock) for every register write of the fake camera."""
    log = []
    cam._gvcp.write_reg.side_effect = lambda addr, value: log.append((addr, clk.t))
    return log


def _patch_status(cam, statuses):
    """Make buffer_status() return the given statuses in turn, last repeating."""
    pending = [int(s) for s in statuses]
    base = cam._gvcp.read_reg.side_effect

    def read(addr):
        if addr == reg.REG_MEMORY_BUFFER_STATUS:
            return pending.pop(0) if len(pending) > 1 else pending[0]
        return base(addr)

    cam._gvcp.read_reg.side_effect = read


def _break_status(cam, times=None):
    """Make buffer_status() reads fail, the way a dropped GVCP reply does.

    ``times`` limits the failures to the first N reads; ``None`` fails all of
    them.  The camera map answers the reads that follow.
    """
    base = cam._gvcp.read_reg.side_effect
    left = [times]

    def read(addr):
        if addr == reg.REG_MEMORY_BUFFER_STATUS and left[0] != 0:
            if left[0] is not None:
                left[0] -= 1
            raise GVCPError("no reply")
        return base(addr)

    cam._gvcp.read_reg.side_effect = read


def _moi_times(log):
    """Clock readings of the software-MOI writes in a write log."""
    return [t for addr, t in log if addr == reg.REG_MEMORY_BUFFER_MOI_SOFTWARE]


class TestBufferRecordWaitFor:
    """buffer_record(wait_for=...) places the software MOI at the event.

    The ring buffer keeps nothing for BUFFER_RING_WARMUP_S after acquisition
    starts, so every variant waits for the ring first: the floor for the first
    sequence is ``2.05 + pre_moi / fps`` seconds after arming.
    """

    def test_first_moi_waits_out_the_ring_warmup(self):
        # 2.05 s warm-up + 100 frames at 2000 fps = 2.10 s floor.
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        log = _write_log(cam, clk)
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch.object(Camera, "_buffer_wait_sequence"),
            pytest.warns(UserWarning, match="wait_for"),
        ):
            cam.buffer_record(verbose=False)
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([2.1, 0.3])
        assert _moi_times(log) == [pytest.approx(2.1)]

    def test_zero_fires_at_the_floor_without_a_warning(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        log = _write_log(cam, clk)
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False, wait_for=0)
        assert _moi_times(log) == [pytest.approx(2.1)]

    def test_number_is_an_extra_delay_on_top_of_the_floor(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        log = _write_log(cam, clk)
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            cam.buffer_record(verbose=False, wait_for=0.5)
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([2.1, 0.5, 0.3])
        assert _moi_times(log) == [pytest.approx(2.6)]

    def test_number_sleeps_once_per_sequence(self):
        cam = _make_buffer_camera(pre_moi=0, n_sequences=3)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            cam.buffer_record(verbose=False, wait_for=2.0)
        assert [c.args[0] for c in slp.call_args_list].count(2.0) == 3

    def test_callable_runs_once_the_ring_is_ready(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0, n_sequences=2)
        clk = _FakeClock()
        log = _write_log(cam, clk)
        called_at = []
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False, wait_for=lambda: called_at.append(clk.t))
        # First call after the 2.10 s floor, second after the 0.05 s refill.
        assert called_at == [pytest.approx(2.1), pytest.approx(2.15)]
        # The MOI fires straight after the callable returns, with no top-up.
        assert _moi_times(log) == [pytest.approx(2.1), pytest.approx(2.15)]

    def test_callable_runs_once_per_sequence_before_the_moi(self):
        cam = _make_buffer_camera(n_sequences=2)
        calls = []
        with patch("pyTelops.camera.time.sleep"), patch.object(Camera, "_buffer_wait_sequence"):
            cam.buffer_record(verbose=False, wait_for=lambda: calls.append(len(_written(cam))))
        assert len(calls) == 2
        order = _written(cam)
        moi_writes = [
            i for i, addr in enumerate(order) if addr == reg.REG_MEMORY_BUFFER_MOI_SOFTWARE
        ]
        assert order.index(reg.REG_ACQUISITION_ARM) < calls[0] <= moi_writes[0]
        assert moi_writes[0] < calls[1] <= moi_writes[1]

    def test_slow_callable_gets_no_top_up(self):
        cam = _make_buffer_camera(pre_moi=2000, fps=2000.0)
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            # 2.05 s warm-up + 1.0 s of pre-MOI frames, then the callable
            # spends 3 s of its own.
            cam.buffer_record(verbose=False, wait_for=lambda: clk.sleep(3.0))
        # The floor, then the post-stop settle: the callable's own 3 s is not
        # topped up.
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([3.05, 0.3])
        assert clk.t == pytest.approx(6.35)

    def test_later_sequences_only_refill_the_pre_moi_window(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0, n_sequences=2)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch.object(Camera, "_buffer_wait_sequence"),
            pytest.warns(UserWarning, match="wait_for"),
        ):
            cam.buffer_record(verbose=False)
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([2.1, 0.05, 0.3])

    def test_no_pre_moi_still_waits_for_the_ring(self):
        cam = _make_buffer_camera(pre_moi=0)
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False)
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([2.05, 0.3])

    def test_stops_a_running_recording_before_arming(self):
        cam = _make_buffer_camera(pre_moi=0)
        statuses = [
            reg.MemoryBufferStatus.RECORDING,
            reg.MemoryBufferStatus.RECORDING,
            reg.MemoryBufferStatus.IDLE,
        ]
        _patch_status(cam, statuses)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            cam.buffer_record(verbose=False)
        order = _written(cam)
        stop = order.index(reg.REG_ACQUISITION_STOP)
        assert stop < order.index(reg.REG_ACQUISITION_ARM)

    def test_stops_before_arming_when_the_status_read_fails(self):
        # An unreadable status must not let the guard fail open: STOP is
        # written first either way.
        cam = _make_buffer_camera(pre_moi=0)
        _break_status(cam, times=1)
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False)
        order = _written(cam)
        assert order.index(reg.REG_ACQUISITION_STOP) < order.index(reg.REG_ACQUISITION_ARM)

    def test_stops_before_arming_on_an_idle_camera(self):
        # STOP is unconditional. It is harmless when nothing is recording.
        cam = _make_buffer_camera(pre_moi=0)
        _patch_status(cam, [reg.MemoryBufferStatus.IDLE])
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False)
        order = _written(cam)
        assert order.index(reg.REG_ACQUISITION_STOP) < order.index(reg.REG_ACQUISITION_ARM)

    def test_raises_when_the_status_stays_unreadable(self):
        cam = _make_buffer_camera(pre_moi=0)
        _break_status(cam)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
            pytest.raises(RuntimeError, match="buffer_clear"),
        ):
            cam.buffer_record(verbose=False)
        assert reg.REG_ACQUISITION_ARM not in _written(cam)

    def test_raises_when_the_recording_will_not_stop(self):
        cam = _make_buffer_camera(pre_moi=0)
        _patch_status(cam, [reg.MemoryBufferStatus.RECORDING])
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
            pytest.raises(RuntimeError, match="buffer_clear"),
        ):
            cam.buffer_record(verbose=False)
        assert reg.REG_ACQUISITION_ARM not in _written(cam)
        assert clk.t == pytest.approx(5.0, abs=0.3)

    def test_rejects_bad_wait_for(self):
        cam = _make_buffer_camera()
        with pytest.raises(TypeError):
            cam.buffer_record(verbose=False, wait_for="0.5")
        with pytest.raises(TypeError):
            cam.buffer_record(verbose=False, wait_for=True)
        with pytest.raises(ValueError, match=">= 0"):
            cam.buffer_record(verbose=False, wait_for=-1.0)

    def test_rejects_non_software_moi_source(self):
        cam = _make_buffer_camera(moi_source="external")
        with pytest.raises(ValueError, match="EXTERNAL_SIGNAL"):
            cam.buffer_record(verbose=False)

    def test_reads_moi_source_from_the_camera_when_unconfigured(self):
        cam = _make_buffer_camera(config_kwargs=False)
        cam._gvcp.read_reg.side_effect = lambda addr: (
            int(reg.MemoryBufferMOISource.EXTERNAL_SIGNAL)
            if addr == reg.REG_MEMORY_BUFFER_MOI_SOURCE
            else 0
        )
        with pytest.raises(ValueError, match="EXTERNAL_SIGNAL"):
            cam.buffer_record(verbose=False)

    def test_interrupt_in_wait_for_stops_acquisition(self):
        cam = _make_buffer_camera()

        def boom():
            raise KeyboardInterrupt

        with (
            patch("pyTelops.camera.time.sleep"),
            patch.object(Camera, "_buffer_wait_sequence"),
            pytest.raises(KeyboardInterrupt),
        ):
            cam.buffer_record(verbose=False, wait_for=boom)
        assert reg.REG_ACQUISITION_STOP in _written(cam)
        assert reg.REG_MEMORY_BUFFER_MOI_SOFTWARE not in _written(cam)


class TestBufferRingWarmup:
    """The ring buffer keeps nothing for the first BUFFER_RING_WARMUP_S."""

    def test_ready_after_adds_the_pre_moi_window(self):
        cam = _make_buffer_camera()
        assert cam._buffer_ready_after(100, 2000.0) == pytest.approx(2.1)
        assert cam._buffer_ready_after(0, 2000.0) == pytest.approx(2.05)
        # An unreadable frame rate leaves the warm-up alone.
        assert cam._buffer_ready_after(100, 0.0) == pytest.approx(2.05)

    def test_ready_in_is_zero_before_arming(self):
        cam = _make_buffer_camera()
        assert cam.buffer_ready_in() == 0.0

    def test_ready_in_counts_down_from_arming(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with patch("pyTelops.camera.time.monotonic", clk.monotonic):
            cam._buffer_armed_at = 0.0
            cam._buffer_ready_at = 2.1
            assert cam.buffer_ready_in() == pytest.approx(2.1)
            clk.t = 2.0
            assert cam.buffer_ready_in() == pytest.approx(0.1)
            clk.t = 2.1
            assert cam.buffer_ready_in() == 0.0
            clk.t = 10.0
            assert cam.buffer_ready_in() == 0.0

    def test_arm_blocks_until_the_ring_is_ready(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
        ):
            cam.buffer_arm()
        assert [c.args[0] for c in slp.call_args_list] == pytest.approx([2.1])
        assert clk.t == pytest.approx(2.1)
        assert cam.buffer_ready_in() == 0.0

    def test_arm_without_wait_ready_returns_at_once(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
        ):
            cam.buffer_arm(wait_ready=False)
            assert slp.call_args_list == []
            assert cam.buffer_ready_in() == pytest.approx(2.1)

    def test_arm_stops_a_running_recording_first(self):
        cam = _make_buffer_camera(pre_moi=0)
        _patch_status(cam, [reg.MemoryBufferStatus.RECORDING, reg.MemoryBufferStatus.IDLE])
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
        ):
            cam.buffer_arm()
        order = _written(cam)
        assert order.index(reg.REG_ACQUISITION_STOP) < order.index(reg.REG_ACQUISITION_ARM)

    def test_arm_raises_when_the_recording_will_not_stop(self):
        cam = _make_buffer_camera(pre_moi=0)
        _patch_status(cam, [reg.MemoryBufferStatus.RECORDING])
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            pytest.raises(RuntimeError, match="buffer_clear"),
        ):
            cam.buffer_arm()
        assert reg.REG_ACQUISITION_ARM not in _written(cam)

    def test_wait_ready_sleeps_the_remaining_time(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep) as slp,
        ):
            cam._buffer_armed_at = 0.0
            cam._buffer_ready_at = 2.1
            clk.t = 1.0
            cam.buffer_wait_ready()
            assert [c.args[0] for c in slp.call_args_list] == pytest.approx([1.1])
            cam.buffer_wait_ready()  # already ready, no second sleep
            assert len(slp.call_args_list) == 1

    def test_fire_moi_warns_inside_the_warmup(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
        ):
            cam.buffer_arm(wait_ready=False)
            with pytest.warns(UserWarning, match="about 0 frames"):
                cam.buffer_fire_moi()
            # 2.075 s in: 0.053 s of frames past the 2.022 s measured dead
            # time, so about 106 frames at 2000 fps.
            clk.t = 2.075
            with pytest.warns(UserWarning, match="about 106 frames"):
                cam.buffer_fire_moi()
        assert _written(cam).count(reg.REG_MEMORY_BUFFER_MOI_SOFTWARE) == 2

    def test_fire_moi_without_arming_raises(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        with pytest.raises(RuntimeError, match="buffer_arm"):
            cam.buffer_fire_moi()
        assert reg.REG_MEMORY_BUFFER_MOI_SOFTWARE not in _written(cam)

    def test_record_clears_the_arming_state(self):
        cam = _make_buffer_camera(pre_moi=0)
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
            patch.object(Camera, "_buffer_wait_sequence"),
        ):
            warnings.simplefilter("error")
            cam.buffer_record(verbose=False)
            assert cam.buffer_ready_in() == 0.0
            with pytest.raises(RuntimeError, match="buffer_arm"):
                cam.buffer_fire_moi()

    def test_fire_moi_and_ready_in_read_no_registers(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
        ):
            cam.buffer_arm()
            cam._gvcp.read_reg.reset_mock()
            cam._gvcp.read_float.reset_mock()
            cam.buffer_ready_in()
            cam.buffer_fire_moi()
        assert cam._gvcp.read_reg.call_args_list == []
        assert cam._gvcp.read_float.call_args_list == []

    def test_fire_moi_is_silent_once_the_ring_is_ready(self):
        cam = _make_buffer_camera(pre_moi=100, fps=2000.0)
        clk = _FakeClock()
        with (
            warnings.catch_warnings(),
            patch("pyTelops.camera.time.monotonic", clk.monotonic),
            patch("pyTelops.camera.time.sleep", side_effect=clk.sleep),
        ):
            warnings.simplefilter("error")
            cam.buffer_arm()
            cam.buffer_fire_moi()
        assert reg.REG_MEMORY_BUFFER_MOI_SOFTWARE in _written(cam)


class TestBufferConfigurePreMOI:
    """pre_moi is a frame count inside the sequence slot."""

    def test_rejects_pre_moi_larger_than_sequence(self):
        cam = _make_fake_connected_camera()
        with pytest.raises(ValueError, match="exceeds frames_per_seq"):
            cam.buffer_configure(frames_per_seq=100, pre_moi=101)

    def test_rejects_negative_pre_moi(self):
        cam = _make_fake_connected_camera()
        with pytest.raises(ValueError, match="pre_moi must be"):
            cam.buffer_configure(frames_per_seq=100, pre_moi=-1)

    def test_full_slot_pre_moi_is_allowed(self):
        cam = _make_fake_connected_camera()
        cam.buffer_configure(frames_per_seq=100, pre_moi=100)
        cam._gvcp.write_reg.assert_any_call(reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE, 100)

    def test_acquisition_started_moi_warns_about_the_empty_pre_trigger(self):
        cam = _make_fake_connected_camera()
        with pytest.warns(UserWarning, match="pre-trigger window will be empty"):
            cam.buffer_configure(frames_per_seq=400, pre_moi=100, moi_source="acquisition_started")
        cam._gvcp.write_reg.assert_any_call(reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE, 100)

    def test_acquisition_started_moi_is_silent_without_pre_moi(self):
        cam = _make_fake_connected_camera()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            cam.buffer_configure(frames_per_seq=400, moi_source="acquisition_started")


class TestBufferMOIPosition:
    """The camera reports where the MOI sits inside a recorded sequence."""

    def test_moi_frame_id_selects_the_sequence_first(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda addr: {
            reg.REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID: 5100,
        }.get(addr, 0)

        assert cam.buffer_moi_frame_id(sequence=2) == 5100
        cam._gvcp.write_reg.assert_called_once_with(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, 2)

    def test_moi_index_is_the_offset_from_the_first_frame(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = lambda addr: {
            reg.REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID: 5100,
            reg.REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID: 5000,
        }.get(addr, 0)

        assert cam.buffer_moi_index() == 100
        cam._gvcp.write_reg.assert_called_once_with(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, 0)
        read = [call.args[0] for call in cam._gvcp.read_reg.call_args_list]
        assert read == [
            reg.REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID,
            reg.REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID,
        ]


HEADER_WIDTH = 64  # 2 rows x 64 uint16 = the 256 header bytes


def _header_frame(frame_id, posix_time, subsecond_raw, signature=SIGNATURE, height=4):
    """Build one raw uint16 frame with a Telops header in its first two rows."""
    raw = bytearray(HEADER_BYTES)
    raw[HDR_SIGNATURE : HDR_SIGNATURE + 2] = signature
    raw[HDR_XML_MINOR] = 7
    raw[HDR_XML_MAJOR] = 12
    struct.pack_into("<I", raw, HDR_FRAME_ID, frame_id)
    struct.pack_into("<I", raw, HDR_POSIX_TIME, posix_time)
    struct.pack_into("<I", raw, HDR_SUBSECOND, subsecond_raw)

    frame = np.zeros((2 + height, HEADER_WIDTH), dtype="<u2")
    frame[:2, :] = np.frombuffer(bytes(raw), dtype=np.uint8).view("<u2").reshape(2, HEADER_WIDTH)
    frame[2:, :] = frame_id
    return frame


def _cam_for_header_download(n_frames, bad_positions=(), drop_positions=()):
    """Fake camera whose _download_range hands back frames with headers.

    ``bad_positions`` get a broken signature; ``drop_positions`` never arrive,
    which is what a tolerated dropped frame looks like to buffer_download.
    """
    cam = _make_fake_connected_camera()
    cam._gvsp.stats = SimpleNamespace(resend_requested=0, resend_recovered=0, resend_failed=0)

    def fake_range(frame_id, count, **kwargs):
        out = {}
        for off in range(count):
            pos = frame_id + off
            if pos in drop_positions:
                continue
            signature = b"XX" if pos in bad_positions else SIGNATURE
            frame = _header_frame(1000 + pos, 1_757_318_400, 10_000 * pos, signature)
            out[off] = (frame, {"missing_packets": 0, "timestamp": pos})
        return out

    cam._download_range = MagicMock(side_effect=fake_range)
    return cam


class TestBufferDownloadHeaders:
    """buffer_download(return_headers=True) returns one header per frame."""

    def test_headers_align_with_the_frames(self):
        cam = _cam_for_header_download(3)
        data, headers = cam.buffer_download(
            n_frames=3, convert=False, verbose=False, return_headers=True
        )
        assert data.shape == (3, 4, HEADER_WIDTH)  # header rows stripped
        assert [h.frame_id for h in headers] == [1000, 1001, 1002]
        assert [int(data[i, 0, 0]) for i in range(3)] == [1000, 1001, 1002]
        assert headers[1].timestamp == pytest.approx(1_757_318_400 + 0.001, abs=1e-6)

    def test_headers_survive_conversion_and_stripping(self):
        cam = _cam_for_header_download(2)
        data, headers = cam.buffer_download(
            n_frames=2, convert=True, verbose=False, return_headers=True
        )
        assert data.shape[0] == len(headers) == 2
        assert [h.frame_id for h in headers] == [1000, 1001]

    def test_dropped_frame_keeps_headers_aligned(self):
        cam = _cam_for_header_download(4, drop_positions=(2,))
        data, headers = cam.buffer_download(
            n_frames=4,
            retries=0,
            max_dropped_frames=1,
            convert=False,
            verbose=False,
            return_headers=True,
        )
        assert len(headers) == data.shape[0] == 3
        assert [h.frame_id for h in headers] == [1000, 1001, 1003]
        assert [int(data[i, 0, 0]) for i in range(3)] == [1000, 1001, 1003]

    def test_headers_follow_start_frame_and_n_frames(self):
        cam = _cam_for_header_download(3)
        data, headers = cam.buffer_download(
            start_frame=5, n_frames=3, convert=False, verbose=False, return_headers=True
        )
        assert data.shape[0] == len(headers) == 3
        assert [h.frame_id for h in headers] == [1005, 1006, 1007]

    def test_bad_header_gives_none_and_one_warning(self):
        cam = _cam_for_header_download(3, bad_positions=(1,))
        with pytest.warns(UserWarning, match="1 of 3 frame headers"):
            data, headers = cam.buffer_download(
                n_frames=3, convert=False, verbose=False, return_headers=True
            )
        assert headers[1] is None
        assert [h.frame_id for h in headers if h is not None] == [1000, 1002]
        assert data.shape[0] == 3

    def test_nothing_recorded_returns_none_and_empty_list(self):
        cam = _make_fake_connected_camera()  # recorded size register reads 0
        assert cam.buffer_download(verbose=False, return_headers=True) == (None, [])

    def test_nothing_received_returns_none_and_empty_list(self):
        cam = _make_fake_connected_camera()
        cam._gvsp.stats = SimpleNamespace(resend_requested=0, resend_recovered=0, resend_failed=0)
        cam._download_range = MagicMock(return_value={})
        out = cam.buffer_download(
            n_frames=2, retries=0, max_dropped_frames=2, verbose=False, return_headers=True
        )
        assert out == (None, [])

    def test_default_still_returns_only_the_array(self):
        cam = _cam_for_header_download(2)
        out = cam.buffer_download(n_frames=2, convert=False, verbose=False)
        assert isinstance(out, np.ndarray)


class TestParseDownloadHeaders:
    """The per-frame parsing helper used by buffer_download."""

    def test_all_good(self):
        raw = np.stack([_header_frame(10 + i, 1_757_318_400, 0) for i in range(4)])
        headers = _parse_download_headers(raw)
        assert [h.frame_id for h in headers] == [10, 11, 12, 13]

    def test_counts_bad_headers_in_one_warning(self):
        raw = np.stack(
            [
                _header_frame(1, 0, 0, signature=b"XX"),
                _header_frame(2, 0, 0),
                _header_frame(3, 0, 0, signature=b"\x00\x00"),
            ]
        )
        with pytest.warns(UserWarning, match="2 of 3 frame headers"):
            headers = _parse_download_headers(raw)
        assert [h is None for h in headers] == [True, False, True]


# ============================================================
# Hardware tests (skipped without --hardware flag)
# ============================================================

# Legacy hardware tests removed — all covered by test_hardware.py


class TestConnectForceControl:
    """connect(force_control=False) makes GVCPClient.connect fail fast on ACCESS_DENIED."""

    def _connect(self, **kwargs):
        from pyTelops import Camera

        cam = Camera(ip="192.0.2.77", local_ip="127.0.0.1")
        with (
            patch("pyTelops.camera.GVCPClient") as gvcp_cls,
            patch("pyTelops.camera.GVSPReceiver"),
        ):
            gvcp = gvcp_cls.return_value
            gvcp.read_reg.return_value = 0
            try:
                cam.connect(**kwargs)
            finally:
                Camera._active_cameras.pop("192.0.2.77", None)
        return gvcp

    def test_default_keeps_the_wait(self):
        gvcp = self._connect()
        gvcp.connect.assert_called_once_with()

    def test_force_control_false_fails_fast(self):
        gvcp = self._connect(force_control=False)
        gvcp.connect.assert_called_once_with(force=False)


class TestPacketSizeGuard:
    """write_register refuses a packet-size write during acquisition (issue #28)."""

    def test_refused_while_acquiring_flag_set(self):
        cam = _make_fake_connected_camera()
        cam._acquiring = True
        with pytest.raises(RuntimeError, match="Stop acquisition"):
            cam.write_register(REG_SC_PACKET_SIZE, 1500)
        cam._gvcp.write_reg.assert_not_called()

    def test_refused_when_tdc_reports_acquiring(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = reg.TDC_ACQUISITION_STARTED
        with pytest.raises(RuntimeError, match="Stop acquisition"):
            cam.write_register(REG_SC_PACKET_SIZE, 1500)
        cam._gvcp.write_reg.assert_not_called()

    def test_allowed_when_idle(self):
        cam = _make_fake_connected_camera()
        cam.write_register(REG_SC_PACKET_SIZE, 1500)
        cam._gvcp.write_reg.assert_called_once_with(REG_SC_PACKET_SIZE, 1500)

    def test_tdc_read_failure_falls_back_to_flag(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = GVCPError("boom", 2)
        cam.write_register(REG_SC_PACKET_SIZE, 1500)
        cam._gvcp.write_reg.assert_called_once()
        cam._acquiring = True
        with pytest.raises(RuntimeError):
            cam.write_register(REG_SC_PACKET_SIZE, 1500)

    def test_other_registers_not_guarded(self):
        cam = _make_fake_connected_camera()
        cam._acquiring = True
        cam.write_register(reg.REG_EXPOSURE_TIME, 5)
        cam._gvcp.write_reg.assert_called_once()


class TestStartStreamPacketSizeError:
    """start_stream turns a rejected packet-size write into a clear error."""

    def _cam(self, tdc):
        cam = _make_fake_connected_camera()

        def rd(addr):
            if addr == reg.REG_TDC_STATUS:
                if isinstance(tdc, Exception):
                    raise tdc
                return tdc
            return 576  # packet size differs from 1500

        cam._gvcp.read_reg.side_effect = rd
        cam._gvcp.write_reg.side_effect = GVCPError("rejected", 2)
        return cam

    def test_still_acquiring(self):
        cam = self._cam(reg.TDC_ACQUISITION_STARTED)
        with pytest.raises(GVCPError, match="still acquiring") as ei:
            cam.start_stream()
        assert isinstance(ei.value.__cause__, GVCPError)

    def test_not_acquiring_says_power_cycle(self):
        cam = self._cam(0)
        with pytest.raises(GVCPError, match="rejected the stream packet size") as ei:
            cam.start_stream()
        assert isinstance(ei.value.__cause__, GVCPError)

    def test_tdc_read_failure_still_raises_power_cycle(self):
        cam = self._cam(GVCPError("tdc", 2))
        with pytest.raises(GVCPError, match="Power-cycle"):
            cam.start_stream()

    def test_timeout_passes_through_unchanged(self):
        cam = self._cam(0)
        timeout = GVCPError("Timeout waiting for ACK")
        cam._gvcp.write_reg.side_effect = timeout
        with pytest.raises(GVCPError) as ei:
            cam.start_stream()
        assert ei.value is timeout


class TestAtexitDisconnect:
    def test_disconnects_all_and_survives_errors(self):
        from pyTelops import camera as camera_mod

        bad, good = MagicMock(), MagicMock()
        bad.disconnect.side_effect = RuntimeError("x")
        with patch.dict(Camera._active_cameras, {"a": bad, "b": good}, clear=True):
            camera_mod._disconnect_all_cameras()
        bad.disconnect.assert_called_once()
        good.disconnect.assert_called_once()


class TestStreamStallWarning:
    """_warn_if_stream_stalled fires only for a genuine stall (issue #28)."""

    def _cam(self, fps=30.0, trigger=0, membuf=0, tdc=reg.TDC_ACQUISITION_STARTED):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = fps
        values = {
            reg.REG_TRIGGER_MODE: trigger,
            reg.REG_MEMORY_BUFFER_MODE: membuf,
            reg.REG_TDC_STATUS: tdc,
        }
        cam._gvcp.read_reg.side_effect = lambda a: values.get(a, 0)
        return cam

    def test_fires_when_all_conditions_hold(self):
        cam = self._cam()
        with pytest.warns(RuntimeWarning, match="power-cycle"):
            cam._warn_if_stream_stalled(5.0)

    def test_grab_warns_on_timeout(self):
        cam = self._cam()
        cam._acquiring = True
        cam._streaming = True
        with pytest.warns(RuntimeWarning, match="no complete frame"):
            assert cam.grab(timeout=5.0) is None

    def test_acquire_warns_when_no_frames(self):
        cam = self._cam()
        cam._acquiring = True
        cam._streaming = True
        with pytest.warns(RuntimeWarning, match="no complete frame"):
            assert cam.acquire(3, timeout=5.0) is None

    @pytest.mark.parametrize(
        "kwargs, waited",
        [
            ({"trigger": 1}, 5.0),
            ({"membuf": 1}, 5.0),
            ({"tdc": 0}, 5.0),
            ({}, 1.0),
            ({"fps": 0.5}, 5.0),  # needs 3 / 0.5 = 6 s
        ],
    )
    def test_silent(self, kwargs, waited):
        cam = self._cam(**kwargs)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            cam._warn_if_stream_stalled(waited)

    def test_silent_when_buffer_armed(self):
        cam = self._cam()
        cam._buffer_armed_at = 1.0
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            cam._warn_if_stream_stalled(5.0)

    def test_no_packets_message(self):
        cam = self._cam()
        cam._gvsp.stats = StreamStats(last_packet_time=None)
        with pytest.warns(RuntimeWarning, match="no stream packet arrived"):
            cam._warn_if_stream_stalled(5.0)

    def test_old_packet_means_no_data(self):
        cam = self._cam()
        cam._gvsp.stats = StreamStats(last_packet_time=time.monotonic() - 60.0)
        with pytest.warns(RuntimeWarning, match="no stream packet arrived"):
            cam._warn_if_stream_stalled(5.0)

    def test_recent_packet_means_packet_loss(self):
        cam = self._cam()
        cam._gvsp.stats = StreamStats(
            frames_incomplete=4,
            frames_timed_out=2,
            resend_failed=37,
            last_packet_time=time.monotonic(),
        )
        with pytest.warns(RuntimeWarning, match="packet loss") as rec:
            cam._warn_if_stream_stalled(5.0)
        text = str(rec[0].message)
        assert "4 incomplete" in text and "2 timed-out" in text and "37 lost" in text
        assert "packet_delay" in text

    def test_stats_failure_falls_back_to_no_data(self):
        cam = self._cam()
        type(cam._gvsp).stats = PropertyMock(side_effect=OSError("x"))
        with pytest.warns(RuntimeWarning, match="no stream packet arrived"):
            cam._warn_if_stream_stalled(5.0)

    def test_silent_when_read_fails(self):
        cam = self._cam()
        cam._gvcp.read_reg.side_effect = GVCPError("boom", 2)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            cam._warn_if_stream_stalled(5.0)


class TestNuc:
    """Unit tests for Camera.nuc() busy-error polling (issue #45)."""

    def test_generic_error_then_not_ready_then_ready(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = [
            GVCPError("Read register failed", 0x8FFF),
            1,
            0,
        ]
        with patch("pyTelops.camera.time.sleep") as mock_sleep:
            cam.nuc(timeout=10.0)
        assert cam._gvcp.read_reg.call_count == 3
        assert mock_sleep.call_count == 2

    def test_busy_then_ready(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = [
            GVCPError("Read register failed", 0x8007),
            0,
        ]
        with patch("pyTelops.camera.time.sleep") as mock_sleep:
            cam.nuc(timeout=10.0)
        assert cam._gvcp.read_reg.call_count == 2
        assert mock_sleep.call_count == 1

    def test_persistent_generic_error_times_out_with_cause(self):
        cam = _make_fake_connected_camera()
        err = GVCPError("Read register failed", 0x8FFF)
        cam._gvcp.read_reg.side_effect = err
        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt

        with (
            patch("pyTelops.camera.time.monotonic", side_effect=lambda: now[0]),
            patch("pyTelops.camera.time.sleep", side_effect=fake_sleep),
            pytest.raises(TimeoutError, match="NUC did not complete") as exc_info,
        ):
            cam.nuc(timeout=2.5)
        assert exc_info.value.__cause__ is err
        assert now[0] == 2.5

    def test_early_busy_then_not_ready_times_out_without_stale_cause(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.side_effect = [
            GVCPError("Read register failed", 0x8007),
            1,
            1,
            1,
        ]
        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt

        with (
            patch("pyTelops.camera.time.monotonic", side_effect=lambda: now[0]),
            patch("pyTelops.camera.time.sleep", side_effect=fake_sleep),
            pytest.raises(TimeoutError, match="NUC did not complete") as exc_info,
        ):
            cam.nuc(timeout=2.0)
        assert exc_info.value.__cause__ is None

    @pytest.mark.parametrize("status", [0, 0x8006])
    def test_non_busy_gvcp_error_raises_immediately(self, status):
        cam = _make_fake_connected_camera()
        err = GVCPError("Read register failed", status)
        cam._gvcp.read_reg.side_effect = err
        with (
            patch("pyTelops.camera.time.sleep") as mock_sleep,
            pytest.raises(GVCPError) as exc_info,
        ):
            cam.nuc(timeout=10.0)
        assert exc_info.value is err
        assert cam._gvcp.read_reg.call_count == 1
        mock_sleep.assert_not_called()

    def test_zero_timeout_polls_at_least_once(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_reg.return_value = 0
        with patch("pyTelops.camera.time.sleep") as mock_sleep:
            cam.nuc(timeout=0.0)
        assert cam._gvcp.read_reg.call_count == 1
        mock_sleep.assert_not_called()


def _make_calibrated_frame(
    pixel_value: int,
    *,
    cal_mode: int = 2,
    width: int = 20,
    height: int = 4,
    data_exp: int = -8,
    data_offset: float = 273.15,
    header_fill: int = 0,
) -> np.ndarray:
    """Build a synthetic uint16 frame with 2 Telops header rows."""
    header = bytearray(2 * width * 2)
    if header_fill:
        hdr_arr = np.full((2, width), header_fill, dtype=np.uint16)
        header = bytearray(hdr_arr.tobytes())
    struct.pack_into("<f", header, HDR_DATA_OFFSET, data_offset)
    struct.pack_into("<b", header, HDR_DATA_EXP, data_exp)
    header[HDR_CAL_MODE] = cal_mode
    header_arr = np.frombuffer(bytes(header), dtype=np.uint16).reshape(2, width)
    data_arr = np.full((height, width), pixel_value, dtype=np.uint16)
    return np.vstack([header_arr, data_arr])


class TestSpecialPixelWarnings:
    """Special pixel saturation/range warnings across grab, acquire, and buffer_download."""

    @pytest.mark.parametrize(
        "tag",
        [
            SpecialPixel.SATURATED,
            SpecialPixel.OVER_CAL_RANGE,
            SpecialPixel.UNDER_CAL_RANGE,
            SpecialPixel.DIGITAL_SAT_HIGH,
            SpecialPixel.DIGITAL_SAT_LOW,
        ],
    )
    @pytest.mark.parametrize("convert", [False, True])
    def test_grab_warns_and_logs_in_rt_mode(self, tag, convert, caplog):
        cam = _make_fake_connected_camera()
        frame = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
        frame[2, 0] = int(tag)
        frame[2, 1] = int(tag)
        cam._gvsp.get_frame.return_value = frame

        with (
            caplog.at_level("WARNING", logger="pyTelops.camera"),
            pytest.warns(UserWarning, match=f"{tag.name}=2"),
        ):
            out = cam.grab(convert=convert)

        assert out is not None
        assert f"{tag.name}=2" in caplog.text
        assert "integration_time" in caplog.text
        if convert:
            assert out.dtype == np.float32
            assert np.isnan(out[0, 0])
            assert np.isnan(out[0, 1])
            assert out[0, 2] == pytest.approx(29.0, abs=0.1)
        else:
            assert out.dtype == np.uint16
            assert out[0, 0] == int(tag)
            assert out[0, 1] == int(tag)
            assert out[0, 2] == 7424

    @pytest.mark.parametrize(
        "cal_mode", [int(reg.CalibrationMode.RAW), int(reg.CalibrationMode.RAW0)]
    )
    def test_grab_does_not_warn_in_raw_mode(self, cal_mode):
        cam = _make_fake_connected_camera()
        frame = _make_calibrated_frame(
            int(SpecialPixel.SATURATED), cal_mode=cal_mode, data_exp=0, data_offset=0.0
        )
        cam._gvsp.get_frame.return_value = frame

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cam.grab(convert=False)
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []

    @pytest.mark.parametrize("tag", [SpecialPixel.BAD_PIXEL, SpecialPixel.BLANK_IMAGE_TRANSLATION])
    def test_grab_does_not_warn_for_lone_bad_pixel_or_blank_translation(self, tag):
        cam = _make_fake_connected_camera()
        frame = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
        frame[2, 0] = int(tag)
        cam._gvsp.get_frame.return_value = frame

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = cam.grab(convert=True)
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []
        assert out is not None
        assert out.dtype == np.float32
        assert np.isnan(out[0, 0])
        assert out[0, 1] == pytest.approx(29.0, abs=0.1)

    def test_clean_rt_frame_with_ffff_in_header_does_not_warn(self):
        cam = _make_fake_connected_camera()
        frame = _make_calibrated_frame(
            7424, cal_mode=int(reg.CalibrationMode.RT), header_fill=0xFFFF
        )
        cam._gvsp.get_frame.return_value = frame

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cam.grab(convert=False)
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []

    def test_acquire_emits_single_warning_for_batch(self):
        cam = _make_fake_connected_camera()
        frames = []
        for _ in range(4):
            f = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
            f[2, :3] = int(SpecialPixel.SATURATED)
            frames.append(f)
        cam._gvsp.get_frame.side_effect = frames

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = cam.acquire(4, convert=False)

        assert out.shape == (4, 4, 20)
        user_warnings = [w for w in caught if issubclass(w.category, UserWarning)]
        assert len(user_warnings) == 1
        assert "SATURATED=12" in str(user_warnings[0].message)
        assert "4 frame(s)" in str(user_warnings[0].message)

    @pytest.mark.parametrize("convert", [False, True])
    def test_buffer_download_emits_single_warning_for_batch(self, convert):
        cam = _make_fake_connected_camera()
        cam._gvsp.stats = SimpleNamespace(resend_requested=0, resend_recovered=0, resend_failed=0)

        def fake_range(frame_id, count, **kwargs):
            out = {}
            for off in range(count):
                f = _make_calibrated_frame(
                    7424, cal_mode=int(reg.CalibrationMode.RT), width=64, height=4
                )
                f[2, 0] = int(SpecialPixel.OVER_CAL_RANGE)
                out[off] = (f, {"missing_packets": 0, "timestamp": frame_id + off})
            return out

        cam._download_range = MagicMock(side_effect=fake_range)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            data = cam.buffer_download(n_frames=3, convert=convert, verbose=False)

        assert data.shape == (3, 4, 64)
        user_warnings = [w for w in caught if issubclass(w.category, UserWarning)]
        assert len(user_warnings) == 1
        assert "OVER_CAL_RANGE=3" in str(user_warnings[0].message)
        if convert:
            assert data.dtype == np.float32
            assert np.all(np.isnan(data[:, 0, 0]))
            assert np.all(np.isfinite(data[:, 0, 1:]))
        else:
            assert data.dtype == np.uint16
            assert np.all(data[:, 0, 0] == int(SpecialPixel.OVER_CAL_RANGE))

    def test_apply_calibration_2d_masks_special_pixels_to_nan(self):
        cam = _make_fake_connected_camera()
        frame = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
        frame[2, 0] = int(SpecialPixel.SATURATED)  # 65535
        frame[2, 1] = int(SpecialPixel.OVER_CAL_RANGE)  # 65533
        frame[2, 2] = int(SpecialPixel.UNDER_CAL_RANGE)  # 65532
        frame[2, 3] = int(SpecialPixel.BAD_PIXEL)  # 65534
        frame[2, 4] = 65520  # highest valid pixel (SPECIAL_PIXEL_MIN - 1)

        out = cam._apply_calibration(frame)
        assert out.dtype == np.float32
        assert np.all(np.isnan(out[0, :4]))
        expected_max_valid = np.float32(65520) * (2.0**-8) + 273.15 - 273.15
        expected_normal = np.float32(7424) * (2.0**-8) + 273.15 - 273.15
        assert out[0, 4] == pytest.approx(expected_max_valid, rel=0, abs=1e-5)
        assert np.all(np.isfinite(out[0, 4:]))
        np.testing.assert_allclose(out[1:, :], expected_normal, rtol=0, atol=1e-5)

    def test_apply_calibration_3d_masks_special_pixels_and_keeps_clean_frames_exact(self):
        cam = _make_fake_connected_camera()
        clean = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
        flagged = _make_calibrated_frame(7424, cal_mode=int(reg.CalibrationMode.RT))
        flagged[2, 0] = int(SpecialPixel.SATURATED)
        flagged[2, 1] = int(SpecialPixel.OVER_CAL_RANGE)
        flagged[3, 2] = int(SpecialPixel.UNDER_CAL_RANGE)
        flagged[3, 3] = int(SpecialPixel.BAD_PIXEL)
        stack = np.stack([clean, flagged, clean.copy()])

        out = cam._apply_calibration(stack)
        assert out.dtype == np.float32
        assert out.shape == (3, 4, 20)
        expected = np.float32(7424) * (2.0**-8) + 273.15 - 273.15
        # Clean frames are completely finite and exact
        assert np.all(np.isfinite(out[0]))
        assert np.all(np.isfinite(out[2]))
        np.testing.assert_allclose(out[0], expected, rtol=0, atol=1e-5)
        np.testing.assert_allclose(out[2], expected, rtol=0, atol=1e-5)
        # Flagged frame maps special pixels to NaN and leaves valid pixels exact
        assert np.isnan(out[1, 0, 0])
        assert np.isnan(out[1, 0, 1])
        assert np.isnan(out[1, 1, 2])
        assert np.isnan(out[1, 1, 3])
        assert out[1, 0, 2] == pytest.approx(expected, rel=0, abs=1e-5)

    def test_apply_calibration_leaves_nuc_and_raw_untouched(self):
        cam = _make_fake_connected_camera()
        nuc = _make_calibrated_frame(
            int(SpecialPixel.SATURATED),
            cal_mode=int(reg.CalibrationMode.NUC),
            data_exp=0,
            data_offset=0.0,
        )
        out_nuc = cam._apply_calibration(nuc)
        assert out_nuc.dtype == np.uint16
        assert np.all(out_nuc == int(SpecialPixel.SATURATED))

        raw_scaled = _make_calibrated_frame(
            int(SpecialPixel.SATURATED),
            cal_mode=int(reg.CalibrationMode.RAW),
            data_exp=-8,
            data_offset=0.0,
        )
        out_raw = cam._apply_calibration(raw_scaled)
        assert out_raw.dtype == np.float32
        assert np.all(np.isfinite(out_raw))

    def test_small_synthetic_frame_is_ignored_safely(self):
        cam = _make_fake_connected_camera()
        small = np.full((4, 4), 65535, dtype=np.uint16)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cam._warn_special_pixels(small)
        assert caught == []


class TestExposureCurveHelpers:
    """USB exposure-curve resolution, interpolation helpers, and setter warnings."""

    @staticmethod
    def _write_usb_dir(tmp_path):
        (tmp_path / "TEL08050_1625659350_EL08886_MF08574_FW0_IM0_SWD0.tsco").touch()
        et_dir = tmp_path / "estimated_ExposureTimes"
        et_dir.mkdir()
        (et_dir / "estimated_ExposureTime_ELSN08886_MF08574_FW1_IM0.txt").write_bytes(
            b'% Camera model TEL-8050 - lens "MW 25mm" model TEL-8886 - filter wheel position #1\n'
            b"% column #1: radiometric temperature [oC]\n"
            b"% column #2: estimated exposure time to achieve 10-% well filling [\xb5s]\n"
            b"% column #3: estimated exposure time to achieve 50-% well filling [\xb5s]\n"
            b"% column #4: estimated exposure time to achieve 90-% well filling [\xb5s]\n"
            b"0.0;60.0;300.0;540.0\n"
            b"20.0;40.0;200.0;360.0\n"
            b"100.0;2.0;10.0;18.0\n"
        )
        return tmp_path

    def _wire_active_collection(self, cam, *, col_posix=1625659350, blk_posix=1625659350):
        def read_reg(addr):
            if addr == reg.REG_CAL_COLLECTION_COUNT:
                return 1
            if addr == reg.REG_CAL_COLLECTION_POSIX:
                return 1625659350
            if addr == reg.REG_CAL_COLLECTION_TYPE:
                return int(reg.CalibrationCollectionType.TELOPS_FIXED)
            if addr == reg.REG_CAL_BLOCK_COUNT:
                return 1
            if addr == reg.REG_CAL_ACTIVE_TYPE:
                return int(reg.CalibrationCollectionType.TELOPS_FIXED)
            if addr == reg.REG_CAL_ACTIVE_POSIX:
                return col_posix
            if addr == reg.REG_CAL_ACTIVE_BLOCK_POSIX:
                return blk_posix
            return 0

        cam._gvcp.read_reg.side_effect = read_reg

    def test_pre_connect_load_resolves_on_connect(self, tmp_path):
        usb_dir = self._write_usb_dir(tmp_path)
        cam = Camera(ip="169.254.1.2", local_ip="169.254.1.1")
        cam.load_calibration_info(str(usb_dir))
        assert cam._calibration_info == {}

        mock_gvcp = MagicMock()
        mock_gvcp.control_lost = False

        def read_reg(addr):
            if addr == reg.REG_CAL_COLLECTION_COUNT:
                return 1
            if addr == reg.REG_CAL_COLLECTION_POSIX:
                return 1625659350
            if addr == reg.REG_CAL_ACTIVE_POSIX:
                return 1625659350
            if addr == reg.REG_CAL_ACTIVE_BLOCK_POSIX:
                return 1625659350
            return 0

        mock_gvcp.read_reg.side_effect = read_reg
        with (
            patch("pyTelops.camera.GVCPClient", return_value=mock_gvcp),
            patch("pyTelops.camera.GVSPReceiver", return_value=MagicMock()),
        ):
            cam.connect()
        try:
            assert 0 in cam._calibration_info
            assert cam._calibration_info[0]["exposure_range_us"] == (2.0, 540.0)
            assert cam.integration_time_range() == (2.0, 540.0)
            assert cam.recommended_integration_time(20.0) == pytest.approx(200.0)
        finally:
            cam.disconnect()

    def test_collections_and_active_expose_lightweight_exposure_range(self, tmp_path):
        usb_dir = self._write_usb_dir(tmp_path)
        cam = _make_fake_connected_camera()
        self._wire_active_collection(cam)
        cam.load_calibration_info(str(usb_dir))

        cols = cam.calibration_collections()
        assert len(cols) == 1
        assert cols[0]["exposure_range_us"] == (2.0, 540.0)
        assert "exposure_curve" not in cols[0]

        active = cam.calibration_active()
        assert active["exposure_range_us"] == (2.0, 540.0)
        assert "exposure_curve" not in active

    def test_integration_time_range_and_recommended_interpolation(self, tmp_path):
        usb_dir = self._write_usb_dir(tmp_path)
        cam = _make_fake_connected_camera()
        self._wire_active_collection(cam)
        cam.load_calibration_info(str(usb_dir))

        assert cam.integration_time_range() == (2.0, 540.0)
        assert cam.integration_time_range(20.0) == pytest.approx((40.0, 360.0))
        assert cam.integration_time_range(10.0) == pytest.approx((50.0, 450.0))

        assert cam.recommended_integration_time(10.0, well_fill=10) == pytest.approx(50.0)
        assert cam.recommended_integration_time(10.0, well_fill=50) == pytest.approx(250.0)
        assert cam.recommended_integration_time(10.0, well_fill=90) == pytest.approx(450.0)

        # Also works when matched via block_posix only
        self._wire_active_collection(cam, col_posix=999999999, blk_posix=1625659350)
        assert cam.recommended_integration_time(20.0, well_fill=50) == pytest.approx(200.0)
        assert cam.recommended_integration_time(20.0, well_fill=np.int64(50)) == pytest.approx(
            200.0
        )

    def test_col_posix_without_curve_falls_through_to_blk_posix_with_curve(self, tmp_path):
        usb_dir = self._write_usb_dir(tmp_path)
        cam = _make_fake_connected_camera()
        self._wire_active_collection(cam, col_posix=1111111111, blk_posix=1625659350)
        cam.load_calibration_info(str(usb_dir))
        # Collection 0 matches col_posix=1111111111 with no exposure_curve,
        # while blk_posix=1625659350 matches the loaded .tsco entry with curve.
        cam._calibration_info = {0: {"index": 0, "posix": 1111111111}}

        assert cam.integration_time_range(20.0) == pytest.approx((40.0, 360.0))
        assert cam.recommended_integration_time(20.0, well_fill=50) == pytest.approx(200.0)

    def test_validation_errors_and_missing_curve(self, tmp_path):
        cam = _make_fake_connected_camera()
        # No USB info loaded -> returns None
        assert cam.integration_time_range() is None
        assert cam.integration_time_range(25.0) is None
        assert cam.recommended_integration_time(25.0) is None

        # Invalid well_fill or non-finite temp_c still raises ValueError
        with pytest.raises(ValueError, match="well_fill"):
            cam.recommended_integration_time(25.0, well_fill=25)
        with pytest.raises(ValueError, match="well_fill"):
            cam.recommended_integration_time(25.0, well_fill=50.0)
        with pytest.raises(ValueError, match="well_fill"):
            cam.recommended_integration_time(25.0, well_fill=True)
        with pytest.raises(ValueError, match="finite"):
            cam.integration_time_range(float("nan"))
        with pytest.raises(ValueError, match="finite"):
            cam.recommended_integration_time(float("inf"))

        # Load curve and check out-of-range temp_c raises ValueError with valid bounds
        usb_dir = self._write_usb_dir(tmp_path)
        self._wire_active_collection(cam)
        cam.load_calibration_info(str(usb_dir))
        with pytest.raises(ValueError, match=r"\[0, 100\]"):
            cam.integration_time_range(-5.0)
        with pytest.raises(ValueError, match=r"\[0, 100\]"):
            cam.recommended_integration_time(150.0)

    def test_integration_time_setter_warns_outside_range(self, tmp_path):
        usb_dir = self._write_usb_dir(tmp_path)
        cam = _make_fake_connected_camera()
        self._wire_active_collection(cam)
        cam._gvcp.read_float.return_value = 100.0
        cam.load_calibration_info(str(usb_dir))

        # Inside [2.0, 540.0] -> silent
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cam.integration_time = 200.0
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []

        # Above hi -> warns
        with pytest.warns(UserWarning, match=r"\[2, 540\]"):
            cam.integration_time = 1000.0

        # Below lo -> warns
        with pytest.warns(UserWarning, match="recommended_integration_time"):
            cam.integration_time = 0.5

    def test_integration_time_setter_makes_no_extra_reads_without_cal_info(self):
        cam = _make_fake_connected_camera()
        cam._gvcp.read_float.return_value = 100.0
        cam.integration_time = 2000.0
        read_addrs = [call.args[0] for call in cam._gvcp.read_reg.call_args_list]
        assert reg.REG_CAL_ACTIVE_POSIX not in read_addrs
        assert reg.REG_CAL_ACTIVE_BLOCK_POSIX not in read_addrs


class TestMaxUnsaturatedIntegrationTime:
    """Tests for Camera.max_unsaturated_integration_time() (issue #64)."""

    @staticmethod
    def _make_probe_camera(
        *,
        cal_mode: reg.CalibrationMode = reg.CalibrationMode.RT,
        orig_us: float = 50.0,
        orig_fps: float = 100.0,
        orig_aec: reg.ExposureAuto = reg.ExposureAuto.OFF,
        frame_fn=None,
        clamp_max_us: float | None = None,
        reject_above_us: float | None = None,
        clamp_min_us: float | None = None,
        quantize_us: float | None = None,
        fps_limit_fn=None,
        clock: list[float] | None = None,
    ):
        """Wire a stateful fake camera for max_unsaturated_integration_time tests."""
        cam = _make_fake_connected_camera()
        state = {
            "cal_mode": int(cal_mode),
            "us": float(orig_us),
            "fps": float(orig_fps),
            "aec": int(orig_aec),
            "write_log": [],  # list of (timestamp, requested_us, actual_us)
            "frame_counter": 0,
            "events": [],  # chronological ("write" | "grab", timestamp, us)
        }

        def read_reg(addr):
            if addr == reg.REG_CALIBRATION_MODE:
                return state["cal_mode"]
            if addr == reg.REG_EXPOSURE_AUTO:
                return state["aec"]
            if addr == REG_SC_PACKET_SIZE:
                return 1500
            return 0

        def write_reg(addr, val):
            if addr == reg.REG_EXPOSURE_AUTO:
                state["aec"] = int(val)
            elif addr == reg.REG_CALIBRATION_MODE:
                state["cal_mode"] = int(val)
            elif addr == reg.REG_ACQUISITION_START:
                state["frame_counter"] = 0

        def read_float(addr):
            if addr == reg.REG_EXPOSURE_TIME:
                return state["us"]
            if addr == reg.REG_ACQUISITION_FRAME_RATE:
                return state["fps"]
            if addr == reg.REG_FRAME_RATE_MAX:
                if fps_limit_fn is not None:
                    return float(fps_limit_fn(state["us"]))
                return max(state["fps"], orig_fps)
            return 0.0

        def write_float(addr, val):
            if addr == reg.REG_EXPOSURE_TIME:
                req = float(val)
                t_now = clock[0] if clock is not None else 0.0
                if reject_above_us is not None and req > reject_above_us:
                    state["write_log"].append((t_now, req, None))
                    state["events"].append(("write", t_now, None))
                    raise GVCPError("exposure out of range", 0x8002)
                actual = req
                if clamp_max_us is not None:
                    actual = min(actual, clamp_max_us)
                if clamp_min_us is not None:
                    actual = max(actual, clamp_min_us)
                if quantize_us is not None:
                    actual = round(actual / quantize_us) * quantize_us
                state["us"] = actual
                if fps_limit_fn is not None:
                    max_fps = float(fps_limit_fn(actual))
                    if state["fps"] > max_fps:
                        state["fps"] = max_fps
                state["write_log"].append((t_now, req, actual))
                state["events"].append(("write", t_now, actual))
            elif addr == reg.REG_ACQUISITION_FRAME_RATE:
                target = float(val)
                if fps_limit_fn is not None:
                    target = min(target, float(fps_limit_fn(state["us"])))
                state["fps"] = target

        def get_frame(timeout=0.0):
            if timeout == 0.0 and not cam._acquiring:
                return None
            idx = state["frame_counter"]
            state["frame_counter"] += 1
            t_now = clock[0] if clock is not None else 0.0
            state["events"].append(("grab", t_now, state["us"]))
            if frame_fn is not None:
                return frame_fn(state["us"], idx)
            return _make_calibrated_frame(7000, cal_mode=state["cal_mode"])

        cam._gvcp.read_reg.side_effect = read_reg
        cam._gvcp.write_reg.side_effect = write_reg
        cam._gvcp.read_float.side_effect = read_float
        cam._gvcp.write_float.side_effect = write_float
        cam._gvsp.get_frame.side_effect = get_frame
        return cam, state

    @pytest.mark.parametrize("raw_mode", [reg.CalibrationMode.RAW, reg.CalibrationMode.RAW0])
    def test_rejects_raw_modes_without_writing(self, raw_mode):
        cam, state = self._make_probe_camera(cal_mode=raw_mode)
        with pytest.raises(ValueError, match="calibrated mode"):
            cam.max_unsaturated_integration_time(settle_s=0.0)
        assert state["write_log"] == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"step_us": 0.0},
            {"step_us": -5.0},
            {"step_us": float("nan")},
            {"step_us": True},
            {"n_frames": 0},
            {"n_frames": -1},
            {"n_frames": True},
            {"n_frames": 2.5},
            {"max_bad_fraction": -0.01},
            {"max_bad_fraction": 1.01},
            {"max_bad_fraction": False},
            {"margin_us": -1.0},
            {"margin_us": float("inf")},
            {"settle_s": -0.5},
            {"timeout": 0.0},
            {"timeout": -2.0},
            {"start_us": 0.0},
            {"start_us": -10.0},
            {"stop_us": 0.0},
            {"start_us": 200.0, "stop_us": 100.0},
        ],
    )
    def test_invalid_parameters_fail_fast(self, kwargs):
        cam, state = self._make_probe_camera()
        with pytest.raises(ValueError):
            cam.max_unsaturated_integration_time(**kwargs)
        assert state["write_log"] == []

    def test_upward_bracket_bisect_margin_and_worst_frame(self):
        # True saturation boundary is 137 us; only frame index 3 saturates above 137 us
        # to verify the worst of n_frames=5 decides saturation.
        def frame_fn(us, idx):
            f = _make_calibrated_frame(int(min(60000, 100 * us)))
            if us > 137.0 and idx == 3:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam, state = self._make_probe_camera(orig_us=50.0, frame_fn=frame_fn)
        final_us, steps = cam.max_unsaturated_integration_time(
            start_us=50.0,
            stop_us=500.0,
            step_us=5.0,
            n_frames=5,
            margin_us=10.0,
            settle_s=0.0,
            apply=True,
        )

        assert all(isinstance(s, IntegrationProbeStep) for s in steps)
        assert all(s.n_frames == 5 for s in steps)
        # Clean boundary is within step_us=5.0 of 137.0 (134.375), minus margin_us=10.0
        # (124.375), rounded down to a multiple of step_us=5.0 -> 120.0.
        assert final_us == pytest.approx(120.0)
        assert state["us"] == pytest.approx(final_us)
        # Confirm frozen dataclass contract
        with pytest.raises(AttributeError):
            steps[0].saturated = True  # type: ignore[misc]

    def test_downward_bracket_when_start_is_none_and_current_saturated(self):
        # Scene saturates above 35 us, camera starts at 200 us with start_us=None.
        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us > 35.0:
                f[2, 0] = int(SpecialPixel.OVER_CAL_RANGE)
            return f

        cam, state = self._make_probe_camera(orig_us=200.0, frame_fn=frame_fn)
        final_us, steps = cam.max_unsaturated_integration_time(
            step_us=2.0, n_frames=2, settle_s=0.0
        )

        assert steps[0].integration_time_us == pytest.approx(200.0)
        assert steps[0].saturated is True
        assert 33.0 <= final_us <= 35.0
        assert state["us"] == pytest.approx(final_us)

    def test_explicit_saturated_start_fails_and_restores_state(self):
        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us >= 100.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam, state = self._make_probe_camera(
            orig_us=40.0,
            orig_fps=120.0,
            orig_aec=reg.ExposureAuto.CONTINUOUS,
            frame_fn=frame_fn,
        )
        with pytest.raises(RuntimeError, match="Already saturated"):
            cam.max_unsaturated_integration_time(start_us=150.0, n_frames=2, settle_s=0.0)

        assert state["us"] == pytest.approx(40.0)
        assert state["fps"] == pytest.approx(120.0)
        assert state["aec"] == int(reg.ExposureAuto.CONTINUOUS)

    def test_under_cal_range_moves_upward_and_fails_if_still_under_range(self):
        # Under-range below 80 us, clean in [80, 150], saturated above 150 us.
        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us < 80.0:
                f[2, :4] = int(SpecialPixel.UNDER_CAL_RANGE)
            elif us > 150.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam, _ = self._make_probe_camera(orig_us=20.0, frame_fn=frame_fn)
        final_us, steps = cam.max_unsaturated_integration_time(
            start_us=20.0, stop_us=400.0, step_us=5.0, n_frames=2, settle_s=0.0
        )
        assert steps[0].saturated is False
        assert steps[0].bad_fraction > 0.0
        assert SpecialPixel.UNDER_CAL_RANGE in steps[0].special_pixels
        assert 145.0 <= final_us <= 150.0

        # If stop_us=60.0 (still under-range at clean_lo), fails and restores orig_us.
        cam2, state2 = self._make_probe_camera(orig_us=20.0, frame_fn=frame_fn)
        with pytest.raises(RuntimeError, match="bad_fraction"):
            cam2.max_unsaturated_integration_time(
                start_us=20.0, stop_us=60.0, step_us=5.0, n_frames=2, settle_s=0.0
            )
        assert state2["us"] == pytest.approx(20.0)

    def test_bad_pixel_ignored_for_pass_fail_but_recorded(self):
        def frame_fn(us, idx):
            f = _make_calibrated_frame(7000)
            # Permanent bad pixel and blank translation should not mark saturated
            f[2, 0] = int(SpecialPixel.BAD_PIXEL)
            f[2, 1] = int(SpecialPixel.BAD_EMISSIVITY)
            f[2, 2] = int(SpecialPixel.BLANK_IMAGE_TRANSLATION)
            if us > 120.0:
                f[2, 3] = int(SpecialPixel.DIGITAL_SAT_HIGH)
            return f

        cam, _ = self._make_probe_camera(orig_us=50.0, frame_fn=frame_fn)
        final_us, steps = cam.max_unsaturated_integration_time(
            start_us=50.0, stop_us=300.0, step_us=5.0, n_frames=2, settle_s=0.0
        )
        assert 115.0 <= final_us <= 120.0
        assert all(SpecialPixel.BAD_PIXEL in s.special_pixels for s in steps)
        clean_steps = [s for s in steps if not s.saturated]
        assert clean_steps
        assert all(s.bad_fraction == 0.0 for s in clean_steps)

    def test_hardware_clamping_readback_and_gvcp_error_upper_bound(self):
        # 1. Hardware silently clamps writes above 180 us; scene never saturates.
        cam1, state1 = self._make_probe_camera(orig_us=50.0, clamp_max_us=180.0)
        final1, _ = cam1.max_unsaturated_integration_time(
            start_us=50.0, stop_us=1000.0, step_us=5.0, n_frames=2, settle_s=0.0
        )
        assert final1 == pytest.approx(180.0)
        assert state1["us"] == pytest.approx(180.0)

        # 2. Hardware raises GVCPError above 200 us; scene never saturates.
        cam2, state2 = self._make_probe_camera(orig_us=80.0, reject_above_us=200.0)
        final2, _ = cam2.max_unsaturated_integration_time(
            start_us=80.0, stop_us=1000.0, step_us=5.0, n_frames=2, settle_s=0.0
        )
        assert 195.0 <= final2 <= 200.0
        assert state2["us"] == pytest.approx(final2)

        # 3. Quantization stall in bisection terminates cleanly.
        def sat_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us > 100.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam3, _ = self._make_probe_camera(orig_us=90.0, quantize_us=10.0, frame_fn=sat_fn)
        final3, steps3 = cam3.max_unsaturated_integration_time(
            start_us=90.0, stop_us=200.0, step_us=0.5, n_frames=1, settle_s=0.0
        )
        assert final3 == pytest.approx(100.0)
        assert len(steps3) < 15

    def test_settle_delay_enforced_between_every_write_and_before_grab(self, monkeypatch):
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr("pyTelops.camera.time.monotonic", fake_monotonic)
        monkeypatch.setattr("pyTelops.camera.time.sleep", fake_sleep)

        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us > 140.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam, state = self._make_probe_camera(
            orig_us=50.0,
            frame_fn=frame_fn,
            reject_above_us=250.0,
            clock=clock,
        )
        cam.max_unsaturated_integration_time(
            start_us=50.0,
            stop_us=500.0,
            step_us=10.0,
            n_frames=2,
            margin_us=5.0,
            settle_s=1.5,
            apply=True,
        )

        write_times = [entry[0] for entry in state["write_log"]]
        assert len(write_times) >= 4
        for t1, t2 in zip(write_times, write_times[1:], strict=False):
            assert t2 - t1 >= 1.5 - 1e-9

        # Every grab happened at least settle_s after the immediately preceding write.
        last_write_t = None
        n_grabs = 0
        for kind, ev_t, _ in state["events"]:
            if kind == "write":
                last_write_t = ev_t
            else:
                n_grabs += 1
                assert last_write_t is not None
                assert ev_t - last_write_t >= 1.5 - 1e-9
        assert n_grabs > 0

    def test_no_warnings_leaked_fps_restored_and_apply_false_restores_all(self, caplog):
        # Load a narrow USB exposure range so normal writes would emit UserWarning,
        # and clamp frame_rate whenever exposure exceeds 150 us.
        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if us > 180.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        def fps_limit_fn(us):
            return 50.0 if us > 150.0 else 200.0

        cam, state = self._make_probe_camera(
            orig_us=50.0,
            orig_fps=200.0,
            orig_aec=reg.ExposureAuto.CONTINUOUS,
            frame_fn=frame_fn,
            fps_limit_fn=fps_limit_fn,
        )
        cam._calibration_info = {
            0: {
                "index": 0,
                "posix": 12345,
                "exposure_range_us": (40.0, 100.0),
            }
        }
        orig_read_reg = cam._gvcp.read_reg.side_effect

        def read_reg_with_posix(addr):
            if addr == reg.REG_CAL_ACTIVE_POSIX:
                return 12345
            return orig_read_reg(addr)

        cam._gvcp.read_reg.side_effect = read_reg_with_posix

        with warnings.catch_warnings(record=True) as caught, caplog.at_level("WARNING"):
            warnings.simplefilter("always")
            final_us, _ = cam.max_unsaturated_integration_time(
                start_us=50.0,
                stop_us=400.0,
                step_us=10.0,
                margin_us=50.0,
                n_frames=2,
                settle_s=0.0,
                apply=True,
            )

        assert [w for w in caught if issubclass(w.category, UserWarning)] == []
        assert caplog.records == []
        # final_us is around 125-130 us (<= 150 us), so orig_fps=200.0 must be restored.
        assert 120.0 <= final_us <= 130.0
        assert state["us"] == pytest.approx(final_us)
        assert state["fps"] == pytest.approx(200.0)

        # Now run with apply=False: orig_us, orig_fps, and orig_aec are all restored.
        cam2, state2 = self._make_probe_camera(
            orig_us=50.0,
            orig_fps=200.0,
            orig_aec=reg.ExposureAuto.CONTINUOUS,
            frame_fn=frame_fn,
            fps_limit_fn=fps_limit_fn,
        )
        with warnings.catch_warnings(record=True) as caught2:
            warnings.simplefilter("always")
            final_us2, _ = cam2.max_unsaturated_integration_time(
                start_us=50.0,
                stop_us=400.0,
                step_us=10.0,
                n_frames=2,
                settle_s=0.0,
                apply=False,
            )

        assert [w for w in caught2 if issubclass(w.category, UserWarning)] == []
        assert 170.0 <= final_us2 <= 180.0
        assert state2["us"] == pytest.approx(50.0)
        assert state2["fps"] == pytest.approx(200.0)
        assert state2["aec"] == int(reg.ExposureAuto.CONTINUOUS)

    def test_keyboard_interrupt_restores_original_state(self):
        calls = 0

        def frame_fn(us, idx):
            nonlocal calls
            calls += 1
            if calls >= 3:
                raise KeyboardInterrupt("user cancelled")
            return _make_calibrated_frame(5000)

        cam, state = self._make_probe_camera(
            orig_us=60.0,
            orig_fps=150.0,
            orig_aec=reg.ExposureAuto.ONCE,
            frame_fn=frame_fn,
        )
        with pytest.raises(KeyboardInterrupt):
            cam.max_unsaturated_integration_time(
                start_us=100.0, stop_us=400.0, n_frames=2, settle_s=0.0
            )

        assert state["us"] == pytest.approx(60.0)
        assert state["fps"] == pytest.approx(150.0)
        assert state["aec"] == int(reg.ExposureAuto.ONCE)

    def test_float32_quantization_below_start_us_does_not_bump_or_rewrite(self):
        # float32(100.1) == 100.0999984741211 < 100.1 (lo_bound).
        expected_q = float(np.float32(100.1))
        assert expected_q < 100.1

        cam, state = self._make_probe_camera(orig_us=50.0)
        orig_write_float = cam._gvcp.write_float.side_effect

        def write_float_f32(addr, val):
            if addr == reg.REG_EXPOSURE_TIME:
                val = float(np.float32(val))
            return orig_write_float(addr, val)

        cam._gvcp.write_float.side_effect = write_float_f32

        final_us, steps = cam.max_unsaturated_integration_time(
            start_us=100.1,
            stop_us=100.1,
            step_us=5.0,
            margin_us=0.0,
            n_frames=2,
            settle_s=0.0,
            apply=True,
        )

        assert len(steps) == 1
        assert final_us == pytest.approx(expected_q, rel=0, abs=1e-9)
        assert final_us <= steps[0].integration_time_us
        # Single write for the probe; no spurious extra write to bump up to 100.1.
        assert len(state["write_log"]) == 1

    def test_bisection_quantized_readback_onto_bad_hi_never_promotes_clean_lo(self):
        # Probe at 100 -> clean; probe at 110 -> saturated (bad_hi = 110).
        # Next bisection probe (mid = 105) quantizes readback up onto 110 and
        # happens not to saturate (flicker/noise). Must NOT promote clean_lo to 110.
        seen_110 = 0

        def frame_fn(us, idx):
            nonlocal seen_110
            f = _make_calibrated_frame(5000)
            if us >= 110.0:
                if seen_110 == 0:
                    f[2, 0] = int(SpecialPixel.SATURATED)
                if idx == 0:
                    seen_110 += 1
            return f

        cam, state = self._make_probe_camera(orig_us=100.0, frame_fn=frame_fn)
        orig_write_float = cam._gvcp.write_float.side_effect

        def write_float_quantize_up(addr, val):
            if addr == reg.REG_EXPOSURE_TIME and 100.0 < float(val) < 110.0:
                val = 110.0
            return orig_write_float(addr, val)

        cam._gvcp.write_float.side_effect = write_float_quantize_up

        final_us, _ = cam.max_unsaturated_integration_time(
            start_us=100.0,
            stop_us=110.0,
            step_us=1.0,
            n_frames=1,
            settle_s=0.0,
            apply=True,
        )

        assert final_us == pytest.approx(100.0)
        assert state["us"] == pytest.approx(100.0)

    def test_worst_frame_ranking_does_not_hide_low_side_failure_behind_passing_high_frac(self):
        # Frame size is 4x20 = 80 pixels. max_bad_fraction = 0.05 (4 pixels).
        # Frame 0: 1 SATURATED pixel (high_frac = 1/80 = 0.0125 <= 0.05, passing).
        # Frame 1: 10 UNDER_CAL_RANGE pixels (high_frac = 0.0, combined_frac = 0.125 > 0.05).
        # Frame 1 must win as worst frame so the final acceptance check rejects it.
        def frame_fn(us, idx):
            f = _make_calibrated_frame(5000)
            if idx == 0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            elif idx == 1:
                f[2, :10] = int(SpecialPixel.UNDER_CAL_RANGE)
            return f

        cam, state = self._make_probe_camera(orig_us=50.0, frame_fn=frame_fn)
        with pytest.raises(RuntimeError, match="bad_fraction"):
            cam.max_unsaturated_integration_time(
                start_us=100.0,
                stop_us=100.0,
                max_bad_fraction=0.05,
                n_frames=2,
                settle_s=0.0,
            )
        assert state["us"] == pytest.approx(50.0)

    def test_final_time_rounds_down_to_step_grid_and_respects_floor(self):
        # 1. Non-multiple bisection float rounds down to the step_us grid.
        #    start_us=100, stop_us=250, boundary=194 -> bisects to clean_lo=193.75 -> 190.0.
        def sat_above_194(us, idx):
            f = _make_calibrated_frame(5000)
            if us > 194.0:
                f[2, 0] = int(SpecialPixel.SATURATED)
            return f

        cam1, state1 = self._make_probe_camera(orig_us=100.0, frame_fn=sat_above_194)
        final1, steps1 = cam1.max_unsaturated_integration_time(
            start_us=100.0, stop_us=250.0, step_us=5.0, n_frames=1, settle_s=0.0
        )
        assert any(s.integration_time_us == pytest.approx(193.75) for s in steps1)
        assert final1 == pytest.approx(190.0)
        assert state1["us"] == pytest.approx(190.0)

        # 2. Exact multiple of step_us stays unchanged (does not drop by a full step).
        cam2, state2 = self._make_probe_camera(orig_us=100.0)
        final2, _ = cam2.max_unsaturated_integration_time(
            start_us=190.0, stop_us=190.0, step_us=5.0, n_frames=1, settle_s=0.0
        )
        assert final2 == pytest.approx(190.0)
        assert state2["us"] == pytest.approx(190.0)
        assert len(state2["write_log"]) == 1

        # 3. Snapping respects min_floor (never drops below lo_bound).
        cam3, state3 = self._make_probe_camera(orig_us=100.0)
        final3, _ = cam3.max_unsaturated_integration_time(
            start_us=102.0, stop_us=102.0, step_us=5.0, n_frames=1, settle_s=0.0
        )
        assert final3 == pytest.approx(102.0)
        assert state3["us"] == pytest.approx(102.0)
        assert len(state3["write_log"]) == 1

"""
High-level Telops camera driver.

This module exposes the :class:`Camera` class, which provides a Pythonic
interface to Telops FAST-series thermal cameras over GigE Vision 1.2. Control
messages are exchanged over GVCP (UDP register read/write) via
:class:`pyGigEVision.GVCPClient`; image data arrives over GVSP via
:class:`pyGigEVision.GVSPReceiver`. Register address constants and enum
definitions live in :mod:`pyTelops.registers`.

Usable-pixels convention
------------------------
Telops cameras embed two metadata rows at the top of every frame. The driver
strips them transparently so that all user-facing values (resolution,
``grab()``, ``acquire()``, buffer downloads) are in *usable pixels*. The
constant :attr:`Camera.HEADER_ROWS` (= 2) records this offset; when writing
height to the camera register the driver adds it back automatically.

Calibration and physical units
-------------------------------
When :attr:`Camera.calibration_mode` is ``"RT"``, frames are delivered in
degrees Celsius. The per-frame header contains a DataExp and DataOffset that
encode the Kelvin conversion; the driver applies ``pixel * 2**DataExp +
DataOffset - 273.15`` automatically. In ``"NUC"`` or ``"RAW"`` mode the
driver returns the raw 16-bit integer values unchanged.

Lifecycle
---------
The standard pattern is a context manager::

    from pyTelops import Camera

    with Camera() as cam:
        cam.integration_time = 50.0
        frame = cam.grab()

For manual control::

    cam = Camera(ip="169.254.67.34")
    cam.connect()
    cam.integration_time = 100.0
    frames = cam.acquire(50)
    cam.disconnect()

:meth:`Camera.connect` handles auto-discovery when no IP is supplied,
re-connects over a stale session from a previous process, and waits for the
camera to finish cooling down. :meth:`Camera.disconnect` stops streaming,
releases GVCP control, and closes all sockets.

See also
--------
pyTelops.registers : register addresses and enum types
pyGigEVision : underlying GigE Vision protocol layer
"""

from __future__ import annotations

import atexit
import datetime
import ipaddress
import logging
import math
import os
import re
import socket
import struct
import time
import warnings
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import psutil

logger = logging.getLogger(__name__)

from pyGigEVision import GVCPClient, GVCPError, GVSPReceiver  # noqa: E402
from pyGigEVision.standard import (  # noqa: E402
    REG_HEARTBEAT_TIMEOUT,
    REG_SC_DEST_ADDR,
    REG_SC_HOST_PORT,
    REG_SC_PACKET_DELAY,
    REG_SC_PACKET_SIZE,
    SC_PACKET_SIZE_MASK,
    SC_SCPS_DO_NOT_FRAGMENT,
)

from . import registers as reg  # noqa: E402
from .errors import DownloadStats, FrameIntegrityError  # noqa: E402
from .header import (  # noqa: E402
    HDR_CAL_MODE,
    HDR_DATA_EXP,
    HDR_DATA_OFFSET,
    SPECIAL_PIXEL_MIN,
    FrameHeader,
    SpecialPixel,
    parse_header,
    special_pixel_counts,
)

# Header calibration modes in which raw pixel values > 65520 (0xFFF0) carry
# Telops special pixel tags (MAN-00052 rev15 section 9.2). RAW (0 / 255) is
# excluded because raw ADC counts are uncalibrated.
_CALIBRATED_HEADER_MODES = frozenset(
    {
        int(reg.CalibrationMode.NUC),
        int(reg.CalibrationMode.RT),
        int(reg.CalibrationMode.IBR),
        int(reg.CalibrationMode.IBI),
    }
)

# Special pixel tags indicating saturation or out-of-range exposure.
# Lone BAD_PIXEL or BLANK_IMAGE_TRANSLATION tags do not trigger warnings.
_EXPOSURE_WARN_TAGS = (
    SpecialPixel.SATURATED,
    SpecialPixel.OVER_CAL_RANGE,
    SpecialPixel.UNDER_CAL_RANGE,
    SpecialPixel.DIGITAL_SAT_HIGH,
    SpecialPixel.DIGITAL_SAT_LOW,
)

# High-side and low-side exposure tags used by max_unsaturated_integration_time().
# High-side tags increase monotonically with integration time and drive bracketing
# and bisection; low-side tags are included in bad_fraction for final acceptance.
_HIGH_SIDE_TAGS = (
    SpecialPixel.SATURATED,
    SpecialPixel.OVER_CAL_RANGE,
    SpecialPixel.DIGITAL_SAT_HIGH,
)
_LOW_SIDE_TAGS = (
    SpecialPixel.UNDER_CAL_RANGE,
    SpecialPixel.DIGITAL_SAT_LOW,
)

# The TS-IR returns this exact value (the raw ADC floor converted to Celsius)
# from REG_DEVICE_TEMPERATURE_READOUT for temperature locations the model does
# not have, instead of rejecting the read. diagnostics() maps it back to None to
# honour the documented "unsupported -> None" contract (issue #16).
_TEMPERATURE_UNSUPPORTED_SENTINEL = -138.30128479003906

# GVCP status codes the camera returns transiently while loading a calibration,
# running an internal correction, or executing a NUC (issues #45, #46).
_GVCP_BUSY = 0x8007
_GVCP_GENERIC_ERROR = 0x8FFF
_GVCP_BUSY_STATUSES = frozenset({_GVCP_BUSY, _GVCP_GENERIC_ERROR})
# TDC bits that indicate calibration loading or image correction is still in
# progress even if REG_DEVICE_NOT_READY temporarily reads 0.
_TDC_CAL_LOADING_MASK = (
    reg.TDC_WAITING_FOR_CAL_INIT
    | reg.TDC_WAITING_FOR_CAL_DATA
    | reg.TDC_WAITING_FOR_IMAGE_CORRECTION
)

# --- Enum string resolution ---
_ENUM_ALIASES = {
    reg.CalibrationMode: {
        "raw": reg.CalibrationMode.RAW,
        "raw0": reg.CalibrationMode.RAW0,
        "nuc": reg.CalibrationMode.NUC,
        "rt": reg.CalibrationMode.RT,
        "ibr": reg.CalibrationMode.IBR,
        "ibi": reg.CalibrationMode.IBI,
    },
    reg.ExposureAuto: {
        "off": reg.ExposureAuto.OFF,
        "once": reg.ExposureAuto.ONCE,
        "continuous": reg.ExposureAuto.CONTINUOUS,
    },
    reg.TriggerSource: {
        "software": reg.TriggerSource.SOFTWARE,
        "external": reg.TriggerSource.EXTERNAL_SIGNAL,
    },
    reg.TriggerActivation: {
        "rising": reg.TriggerActivation.RISING_EDGE,
        "falling": reg.TriggerActivation.FALLING_EDGE,
        "any": reg.TriggerActivation.ANY_EDGE,
    },
    reg.TriggerSelector: {
        "acquisition_start": reg.TriggerSelector.ACQUISITION_START,
        "flagging": reg.TriggerSelector.FLAGGING,
        "gating": reg.TriggerSelector.GATING,
    },
    reg.MemoryBufferMOISource: {
        "software": reg.MemoryBufferMOISource.SOFTWARE,
        "external": reg.MemoryBufferMOISource.EXTERNAL_SIGNAL,
        "acquisition_started": reg.MemoryBufferMOISource.ACQUISITION_STARTED,
        "none": reg.MemoryBufferMOISource.NONE,
    },
    reg.ImageCorrectionMode: {
        "black_body": reg.ImageCorrectionMode.BLACK_BODY,
        "blackbody": reg.ImageCorrectionMode.BLACK_BODY,
        "icu": reg.ImageCorrectionMode.ICU,
    },
    reg.TestImageSelector: {
        "off": reg.TestImageSelector.OFF,
        "static": reg.TestImageSelector.STATIC_SHADE,
        "dynamic": reg.TestImageSelector.DYNAMIC_SHADE,
        "constant": reg.TestImageSelector.CONSTANT_VALUE,
    },
    reg.FrameRateMode: {
        "fixed_locked": reg.FrameRateMode.FIXED_LOCKED,
        "locked": reg.FrameRateMode.FIXED_LOCKED,
        "fixed": reg.FrameRateMode.FIXED,
        "maximum": reg.FrameRateMode.MAXIMUM,
        "max": reg.FrameRateMode.MAXIMUM,
        "burst": reg.FrameRateMode.BURST,
    },
    reg.TemperatureLocation: {
        "sensor": reg.TemperatureLocation.SENSOR,
        "mainboard": reg.TemperatureLocation.MAINBOARD,
        "compressor": reg.TemperatureLocation.COMPRESSOR,
        "cold_finger": reg.TemperatureLocation.COLD_FINGER,
        "processing_fpga": reg.TemperatureLocation.PROCESSING_FPGA,
        "output_fpga": reg.TemperatureLocation.OUTPUT_FPGA,
        "storage_fpga": reg.TemperatureLocation.STORAGE_FPGA,
    },
}


def _resolve_enum(value, enum_cls):
    """Resolve a string or enum value to the enum type."""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, int):
        return enum_cls(value)
    if isinstance(value, str):
        aliases = _ENUM_ALIASES.get(enum_cls, {})
        key = value.lower().strip()
        if key in aliases:
            return aliases[key]
        # Try matching enum member name
        for member in enum_cls:
            if member.name.lower() == key:
                return member
        valid = list(aliases.keys()) + [m.name for m in enum_cls]
        raise ValueError(f"Unknown {enum_cls.__name__}: {value!r}. Valid: {valid}")
    raise TypeError(f"Expected {enum_cls.__name__}, str, or int, got {type(value).__name__}")


#: Manufacturer string Telops cameras advertise in their GVCP discovery
#: response. Used by :func:`discover` to filter out other GigE Vision
#: devices (FLIR, Basler, Allied Vision, Micro-Epsilon scanners, etc.)
#: that may share the network.
TELOPS_MANUFACTURER = "Telops Inc."


def _host_subnets() -> list[tuple[str, str]]:
    """Return ``(ip, netmask)`` for every up, non-loopback host IPv4 interface."""
    out: list[tuple[str, str]] = []
    stats = psutil.net_if_stats()
    for name, addrs in psutil.net_if_addrs().items():
        st = stats.get(name)
        if st is None or not st.isup:
            continue
        for a in addrs:
            if a.family == socket.AF_INET and a.address and not a.address.startswith("127."):
                out.append((a.address, a.netmask or "255.255.255.0"))
    return out


def _is_reachable(camera_ip: str, subnets: list[tuple[str, str]]) -> bool:
    """True if *camera_ip* falls in any host subnet."""
    try:
        cam = ipaddress.IPv4Address(camera_ip)
    except ValueError:
        return False
    for ip, mask in subnets:
        try:
            if cam in ipaddress.IPv4Network(f"{ip}/{mask}", strict=False):
                return True
        except ValueError:
            continue
    return False


def discover(interface_ip: str = "", timeout: float = 2.0, all_vendors: bool = False) -> list[dict]:
    """Discover Telops cameras on the network.

    Sends a GVCP broadcast and collects responses from all host
    interfaces via the protocol layer. By default only **Telops**
    cameras are returned -- responses from other GigE Vision devices
    (FLIR, Basler, Allied Vision, laser scanners, etc.) that happen to
    share the network are filtered out by manufacturer string. Pass
    ``all_vendors=True`` to get every discovered GigE Vision device
    regardless of vendor.

    Parameters
    ----------
    interface_ip : str
        Local IP to bind to (empty string = broadcast on all
        interfaces).
    timeout : float
        Seconds to wait for responses.
    all_vendors : bool
        If True, return every GigE Vision camera found, not just Telops
        ones. Useful for debugging network setup when you want to see
        what is out there. Defaults to False.

    Returns
    -------
    list of dict
        Each dict has keys:

        ``ip``
            IPv4 address of the camera.
        ``manufacturer``
            Manufacturer name string from the camera.
        ``model``
            Model name string from the camera.
        ``device_version``
            Firmware or device version string.
        ``serial``
            Serial number string.
        ``user_name``
            User-assigned name string (may be empty).
        ``mac``
            MAC address of the camera's network interface.
        ``reachable``
            True if the camera IP falls within a subnet of a host NIC,
            False if it is on an unreachable subnet.
        ``interface_ip``
            IP address of the local host interface that received the
            discovery reply from this camera. Empty string when not
            reported by the protocol layer.
    """
    if interface_ip:
        cameras = GVCPClient.discover(interface_ip, timeout)
    else:
        cameras = GVCPClient.discover("", timeout)

    if not all_vendors:
        cameras = [c for c in cameras if c.get("manufacturer") == TELOPS_MANUFACTURER]

    subnets = _host_subnets()
    for cam in cameras:
        cam["reachable"] = _is_reachable(cam["ip"], subnets)

    return cameras


def _find_local_ip_for(camera_ip: str) -> str:
    """Determine which local IP can reach a given camera IP."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((camera_ip, 3956))
        return s.getsockname()[0]
    finally:
        s.close()


def _missing_positions(n, complete):
    """Return the positions in ``range(n)`` not present in *complete*, ascending.

    Covers both never-arrived frames and arrived-but-incomplete ones (anything
    not yet confirmed complete is treated as still missing).
    """
    return [k for k in range(n) if k not in complete]


def _group_contiguous(positions):
    """Group integers into ``(first, last)`` contiguous runs (input sorted here).

    Used to turn a set of missing frame positions into the fewest contiguous
    ranges so each can be re-streamed in a single acquisition.
    """
    runs = []
    for p in sorted(positions):
        if runs and p == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], p)
        else:
            runs.append((p, p))
    return runs


# The camera skips buffer frames (a strided download) when the bitrate cap lets
# it send more than about 750 frames per second: 1000 Mbit/s is safe at full
# frame (320x256) but strides at 320x128 and 320x64 (issue #38). The automatic
# bitrate is therefore scaled to the frame size.
_FULL_FRAME_PIXELS = 320 * 256
_MAX_AUTO_BITRATE = 1000.0
_MIN_AUTO_BITRATE = 100.0


def _auto_bitrate_cap(width, height):
    """Largest automatic download bitrate (Mbit/s) for a *width* x *height* frame."""
    pixels = int(width) * int(height)
    if pixels <= 0:
        return _MAX_AUTO_BITRATE
    cap = _MAX_AUTO_BITRATE * min(1.0, pixels / _FULL_FRAME_PIXELS)
    return max(_MIN_AUTO_BITRATE, cap)


def _learn_bitrate(first_pass_frac, current_bitrate, *, threshold=0.95, factor=0.5, floor=100.0):
    """Next starting bitrate given the first-pass completeness of this download.

    A clean first pass (>= *threshold* complete) keeps the rate; a lossy one paces
    down geometrically toward *floor* so the next download starts gentler.
    """
    if first_pass_frac >= threshold:
        return float(current_bitrate)
    return max(float(floor), float(current_bitrate) * factor)


def _timestamp_order_report(positions, timestamps):
    """Check assembled buffer-download frames for ordering corruption.

    The camera leader timestamp is a monotonic hardware clock; consecutive
    buffer frames are one frame period apart. In a correct download the
    timestamp therefore increases with assembled position at a constant
    per-position rate. Two failure modes break that invariant even when every
    packet arrived (so a completeness-only check misses them):

    * frames the camera **skipped** (a strided read, observed on very large
      single-session downloads) show a per-position step that is a multiple of
      the base period;
    * **duplicated or reordered** frames show a non-increasing step.

    Legitimate tolerated drops leave a proportionally larger *position* gap, so
    normalising the timestamp step by the position delta keeps them from being
    flagged.

    Parameters
    ----------
    positions : sequence of int
        Assembled frame positions, ascending.
    timestamps : sequence of int
        Camera leader timestamp for each position (same order).

    Returns
    -------
    tuple of (int, int)
        ``(n_out_of_order, n_stride_gaps)``. Both zero when there is nothing to
        check or the camera did not populate timestamps (all zero) -- the check
        makes no claim rather than a false one.
    """
    if len(positions) < 3:
        return (0, 0)
    pos = np.asarray(positions, dtype=np.float64)
    ts = np.asarray(timestamps, dtype=np.float64)
    if np.any(ts <= 0):
        return (0, 0)
    step = np.diff(ts) / np.diff(pos)
    n_out_of_order = int(np.sum(step <= 0))
    positive = step[step > 0]
    if positive.size == 0:
        return (n_out_of_order, 0)
    base = float(np.percentile(positive, 25))  # robust estimate of the true period
    n_stride = int(np.sum(step > 1.5 * base)) if base > 0 else 0
    return (n_out_of_order, n_stride)


def _resolve_packet_size(requested, probe_max):
    """Decide the effective GVSP packet size given a path-MTU probe result.

    Returns ``(effective_size, warning)`` where *warning* is ``None`` or a
    human-readable string. Falls back to 1500 when a jumbo request exceeds the
    probed path capacity.
    """
    if requested <= 1500 or probe_max is None:
        return requested, None
    if requested <= probe_max:
        return requested, None
    warning = (
        f"Requested packet_size={requested} exceeds the path MTU "
        f"(probed max {probe_max}). Jumbo frames need MTU>={requested} "
        f"end-to-end (NIC, switches, OS); most USB-to-GigE adapters do not "
        f"support them. Falling back to packet_size=1500."
    )
    return 1500, warning


def _parse_download_headers(raw: np.ndarray) -> list[FrameHeader | None]:
    """Parse the Telops header of every frame of a raw download.

    Parameters
    ----------
    raw : numpy.ndarray
        3-D uint16 array of shape ``(N, H + 2, W)`` as it comes off the
        wire, with the header rows still attached.

    Returns
    -------
    list of FrameHeader or None
        One entry per frame, in the same order as *raw*. A frame whose
        header does not parse gives ``None``.

    Warns
    -----
    UserWarning
        Once, when at least one header could not be parsed, with the
        number of affected frames.
    """
    headers: list[FrameHeader | None] = []
    n_bad = 0
    for i in range(raw.shape[0]):
        try:
            headers.append(parse_header(raw[i]))
        except ValueError:
            headers.append(None)
            n_bad += 1
    if n_bad:
        warnings.warn(
            f"{n_bad} of {raw.shape[0]} frame headers could not be parsed; those entries are None.",
            UserWarning,
            stacklevel=3,
        )
    return headers


@dataclass(frozen=True)
class IntegrationProbeStep:
    """Result of one integration-time probe step.

    Produced by :meth:`Camera.max_unsaturated_integration_time` for each
    probed integration time. Metrics are taken from the worst frame among the
    ``n_frames`` raw frames captured at that setting.
    """

    #: Integration time actually reported by the camera after writing (us).
    integration_time_us: float
    #: Maximum raw uint16 pixel value in the worst frame (excluding the two
    #: Telops header rows).
    max_count: int
    #: Counts of Telops special pixel tags present in the worst frame.
    special_pixels: dict[SpecialPixel, int]
    #: Fraction of usable pixels in the worst frame carrying any high-side or
    #: low-side exposure/range special pixel tag.
    bad_fraction: float
    #: True when the worst frame's high-side saturation/over-range fraction
    #: exceeds ``max_bad_fraction``.
    saturated: bool
    #: Number of raw frames captured and evaluated at this probe step.
    n_frames: int


def _validate_probe_float(
    name: str,
    value: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strict_min: bool = False,
) -> float:
    """Validate a finite numeric argument (rejecting booleans) for probe helpers."""
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_value is not None:
        if strict_min and parsed <= min_value:
            raise ValueError(f"{name} must be > {min_value:g}, got {parsed:g}")
        if not strict_min and parsed < min_value:
            raise ValueError(f"{name} must be >= {min_value:g}, got {parsed:g}")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"{name} must be <= {max_value:g}, got {parsed:g}")
    return parsed


class Camera:
    """Telops FAST-series thermal camera over GigE Vision.

    Provides register-level control (GVCP) and frame streaming (GVSP) for
    Telops FAST infrared cameras. Supports live single-frame and burst
    acquisition, internal memory-buffer recording, hardware and software
    triggering, and a lightweight GUI viewer.

    All resolution values are in *usable pixels* (the driver hides the two
    Telops metadata rows). In ``"RT"`` calibration mode the driver
    automatically converts frames to degrees Celsius using per-frame header
    data. In ``"NUC"`` or ``"RAW"`` mode frames are raw 16-bit integers.

    Parameters
    ----------
    ip : str or None, optional
        Camera IPv4 address (e.g. ``"169.254.67.34"``). When ``None``
        (default) the driver broadcasts a GVCP discovery and uses the first
        Telops camera found on the network.
    local_ip : str or None, optional
        IPv4 address of the local network interface to use. When ``None``
        (default) the driver auto-detects the interface that can reach the
        camera.
    timeout : float, optional
        UDP socket timeout in seconds for GVCP operations. Default is
        ``2.0``.

    Examples
    --------
    Auto-discover and grab a single frame:

    >>> with Camera() as cam:
    ...     frame = cam.grab()

    Connect to a specific camera and acquire a burst:

    >>> cam = Camera(ip="169.254.67.34")
    >>> cam.connect()
    >>> cam.integration_time = 100.0
    >>> frames = cam.acquire(50)
    >>> cam.disconnect()

    Internal memory-buffer recording:

    >>> with Camera() as cam:
    ...     cam.buffer_configure(frames_per_seq=1000)
    ...     cam.buffer_record()
    ...     data = cam.buffer_download()

    The same recording with 200 pre-trigger frames, fired at your own event:

    >>> with Camera() as cam:
    ...     cam.buffer_configure(frames_per_seq=1000, pre_moi=200)
    ...     cam.buffer_arm()          # blocks until the ring buffer is ready
    ...     wait_for_my_event()
    ...     cam.buffer_fire_moi()
    ...     cam.buffer_wait()
    ...     data = cam.buffer_download()
    """

    # Number of metadata rows embedded in each frame by Telops cameras
    HEADER_ROWS = 2

    # Seconds the memory-buffer ring needs after the ACQUISITION_START write
    # before it keeps anything. Measured 2.022 s on a TS-IR, the same at 250
    # and 1000 fps with less than 1 ms spread over seven runs, so it is a
    # wall-clock dead time and not a frame count. A MOI fired inside it is
    # latched, and the sequence then starts at the first frame the ring could
    # keep, which truncates the pre-trigger part. The same 1.99 to 2.02 s was
    # measured at 320x256, 320x64 and 64x64, so it does not depend on the
    # resolution either. 2.05 s leaves about 30 ms of margin on the measured
    # value.
    BUFFER_RING_WARMUP_S = 2.05

    # The measured dead time without that margin. Used only to estimate how
    # many frames the ring already holds when a MOI is fired too early.
    _BUFFER_RING_DEAD_TIME_S = 2.022

    # Resolution constraints - usable pixels (excludes 2 header rows)
    WIDTH_MIN = 64
    WIDTH_MAX = 320
    WIDTH_STEP = 64
    HEIGHT_MIN = 4
    HEIGHT_MAX = 256
    HEIGHT_STEP = 4

    # Class-level registry of active Camera instances, keyed by camera IP.
    # Used to forcibly disconnect a stale instance when a new Camera
    # connects to the same camera (e.g., after a kernel restart or when
    # the user forgot to disconnect).
    _active_cameras: dict[str, Camera] = {}

    def __init__(
        self, ip: str | None = None, local_ip: str | None = None, timeout: float = 2.0
    ) -> None:
        """Initialise a Camera handle without connecting.

        Creating a :class:`Camera` object does not open any network
        connection. Call :meth:`connect` (or use the class as a context
        manager) to establish control.

        Parameters
        ----------
        ip : str or None, optional
            Camera IPv4 address. ``None`` triggers auto-discovery on
            :meth:`connect`.
        local_ip : str or None, optional
            Local interface IPv4 address. ``None`` triggers auto-detection
            on :meth:`connect`.
        timeout : float, optional
            UDP timeout in seconds for GVCP register operations. Default
            ``2.0``.
        """
        self._camera_ip = ip
        self._local_ip = local_ip or ""
        self._timeout = timeout

        self._gvcp: GVCPClient | None = None
        self._gvsp: GVSPReceiver | None = None
        self._streaming = False
        self._acquiring = False
        self._connected = False
        self._buffer_n_sequences = 1
        # Last-used buffer_configure() kwargs - used by buffer_clear() to
        # automatically re-apply the partition configuration after the
        # camera wipes it (REG_MEMORY_BUFFER_CLEAR_ALL clears both data
        # AND the partition, so the next buffer_record() would fail).
        self._buffer_config_kwargs: dict | None = None
        # time.monotonic() reading of the last ACQUISITION_START write that
        # armed the memory buffer. Used to hold the MOI back until the ring
        # buffer is past its warm-up dead time.
        self._buffer_armed_at: float | None = None
        # time.monotonic() reading at which the ring holds the configured
        # pre-trigger window. Computed once at arming, so the MOI path needs
        # no register reads.
        self._buffer_ready_at: float | None = None
        # Frame rate read at arming, kept for the too-early MOI warning.
        self._buffer_armed_fps: float = 0.0
        self._calibration_info: dict = {}
        self._calibration_file_info: dict[int, dict] = {}
        self._calibration_names: dict = {}
        self.last_download_stats = None
        self.recommended_download_kwargs = {}
        # Auto-tune: when True and no explicit packet_size/bitrate is passed,
        # buffer_download probes jumbo once per connection and learns the
        # bitrate from real downloads, caching both in recommended_download_kwargs.
        self.auto_tune = True
        self._jumbo_probed = False
        # User-set packet delay override. None = use default (force 0 on
        # start_stream for max throughput). Int = user's chosen value,
        # preserved across stream restarts.
        self._packet_delay_override: int | None = None

    def __repr__(self) -> str:
        status = "connected" if self._connected else "disconnected"
        ip = self._camera_ip or "unknown"
        return f"Camera({ip}, {status})"

    def __del__(self):
        with suppress(Exception):
            self.disconnect()

    # ==========================================================
    # Context Manager
    # ==========================================================

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.disconnect()

    # ==========================================================
    # Connection
    # ==========================================================

    def connect(
        self,
        timeout: float = 10.0,
        cooling_timeout: float = 600.0,
        force_control: bool = True,
    ) -> None:
        """Discover the camera (if needed) and establish GVCP control.

        If no IP was supplied at construction time, a GVCP broadcast is
        sent and the first Telops camera found is used. If another
        :class:`Camera` instance in the same process is still connected to
        the same camera IP it is disconnected first, which handles the
        common "forgot to disconnect" and "kernel restart" scenarios. A
        stale CCP grant held by a process that has already exited is
        reclaimed automatically when the camera's heartbeat timeout
        expires (typically within 15 s).

        After the GVCP handshake, if the camera reports
        ``REG_DEVICE_NOT_READY``, is busy loading a calibration, or has
        calibration-loading TDC flags set, the driver blocks in
        :meth:`wait_until_ready` until it is ready, then applies a set of
        sensible defaults (bad-pixel replacement on, fixed frame-rate mode,
        test image off). Idempotent when already connected.

        Parameters
        ----------
        timeout : float, optional
            Readiness budget while the camera is not making progress toward ready
            (unresponsive / stuck). Default ``10.0`` -- a genuinely absent camera
            fails fast rather than blocking. Forwarded to :meth:`wait_until_ready`.
        cooling_timeout : float, optional
            Readiness budget while the camera is actively cooling or initialising.
            Default ``600.0``, so connecting to a freshly powered, still-cooling
            camera waits it out instead of timing out. Forwarded to
            :meth:`wait_until_ready`.
        force_control : bool, optional
            Default ``True``: when the camera answers ``ACCESS_DENIED``, wait up
            to 15 s for a stale control lock to expire. Pass ``False`` to raise
            :class:`~pyGigEVision.GVCPError` at once, for callers that prefer
            a fast failure over the wait.

        Raises
        ------
        RuntimeError
            If no Telops camera is found on the network.
        GVCPError
            If the GVCP handshake fails or a register read/write fails with a
            non-busy error.
        TimeoutError
            If the camera does not become ready within the readiness timeout.

        Examples
        --------
        >>> cam = Camera()
        >>> cam.connect()
        >>> cam.is_connected
        True
        >>> cam.disconnect()
        """
        if self._connected:
            return

        # Fresh connection: re-probe jumbo and re-learn the bitrate (a new
        # adapter / host may differ). Session cache lives only per connection.
        self._reset_auto_tune_cache()

        discovered_interface_ip = ""

        # Auto-discover
        if self._camera_ip is None:
            cameras = discover(self._local_ip, self._timeout)
            if not cameras:
                # Nothing Telops found - check if there are other GigE
                # Vision devices so we can give a more specific error.
                all_cams = discover(self._local_ip, self._timeout, all_vendors=True)
                if all_cams:
                    others = ", ".join(
                        f"{c.get('manufacturer', '?')} {c.get('model', '?')}" for c in all_cams
                    )
                    raise RuntimeError(
                        f"No Telops camera found, but other GigE Vision "
                        f"devices are on the network: {others}. "
                        f"Check that the Telops camera is powered on "
                        f"and connected to the right Ethernet adapter."
                    )
                raise RuntimeError(
                    "No Telops camera found. Check:\n"
                    "  1. Camera is powered on\n"
                    "  2. Ethernet cable is connected\n"
                    "  3. No other software has GVCP control\n"
                    "  4. Firewall allows UDP for this python.exe"
                )
            chosen = cameras[0]
            if chosen.get("reachable") is False:
                raise RuntimeError(
                    f"Camera at {chosen['ip']} is not on any host NIC subnet. "
                    f"Add a static IP in that camera's subnet to your NIC, or use "
                    f"pyTelops.force_ip(...) to re-home the camera."
                )
            self._camera_ip = chosen["ip"]
            discovered_interface_ip = chosen.get("interface_ip") or ""
            logger.info(
                "Discovered: %s %s at %s",
                chosen.get("manufacturer", ""),
                chosen.get("model", ""),
                self._camera_ip,
            )

        # If there's an existing Camera in this process connected to the
        # same camera IP, disconnect it first (handles "forgot to disconnect"
        # and "kernel restart" scenarios within the same process).
        old = Camera._active_cameras.get(self._camera_ip)
        if old is not None and old is not self and old._connected:
            logger.info("Disconnecting previous Camera instance for %s", self._camera_ip)
            with suppress(Exception):
                old.disconnect()

        # Bind the local interface the camera replied on during discovery.
        # When the camera was given by explicit IP, run a discovery sweep
        # anyway to learn which interface reaches it: with several
        # link-local interfaces (VPN, Bluetooth, virtual adapters) OS
        # routing picks by metric, not by reachability. A camera the sweep
        # cannot see (e.g. on a routed subnet) falls back to OS routing,
        # which is correct for routed paths.
        if not self._local_ip:
            if not discovered_interface_ip:
                with suppress(Exception):
                    for found in discover(self._local_ip, self._timeout):
                        if found.get("ip") == self._camera_ip:
                            discovered_interface_ip = found.get("interface_ip") or ""
                            break
            self._local_ip = discovered_interface_ip or _find_local_ip_for(self._camera_ip)

        # GVCP connection
        self._gvcp = GVCPClient(self._camera_ip, self._local_ip, self._timeout)
        if force_control:
            self._gvcp.connect()
        else:
            self._gvcp.connect(force=False)

        # Reset heartbeat timeout
        with suppress(GVCPError):
            self._gvcp.write_reg(REG_HEARTBEAT_TIMEOUT, 3000)

        # Stop any stale acquisition left over from a previous session
        # (e.g., crash without proper disconnect)
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
        self._clear_buffer_arm_state()

        # Clear stream destination (stop any stale streaming)
        with suppress(GVCPError):
            self._gvcp.write_reg(REG_SC_HOST_PORT, 0)

        # Prepare GVSP receiver
        self._gvsp = GVSPReceiver(self._local_ip, gvcp_client=self._gvcp)

        self._connected = True
        Camera._active_cameras[self._camera_ip] = self

        # Auto-wait if camera is not ready (cooling down, initializing, etc.)
        if self._needs_ready_wait():
            self.wait_until_ready(timeout=timeout, cooling_timeout=cooling_timeout)

        # Apply sensible defaults (after camera is ready so writes succeed)
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_BAD_PIXEL_REPLACEMENT, 1)
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_FRAME_RATE_MODE, reg.FrameRateMode.FIXED)
        with suppress(GVCPError):
            self._gvcp.write_float(reg.REG_FRAME_RATE_MAX_FG, 1e9)
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_TEST_IMAGE_SELECTOR, reg.TestImageSelector.OFF)

        # Resolve USB calibration metadata loaded prior to connect()
        if self._calibration_file_info:
            with suppress(GVCPError):
                self._resolve_calibration_info()

    def _needs_ready_wait(self) -> bool:
        """Return True if the camera is not ready, busy, or loading calibration."""
        try:
            if self._gvcp.read_reg(reg.REG_DEVICE_NOT_READY):
                return True
        except GVCPError as e:
            return e.status in _GVCP_BUSY_STATUSES
        try:
            tdc = self._gvcp.read_reg(reg.REG_TDC_STATUS)
        except GVCPError as e:
            return e.status in _GVCP_BUSY_STATUSES
        return bool(tdc & _TDC_CAL_LOADING_MASK)

    def wait_until_ready(
        self, timeout: float = 10.0, cooling_timeout: float = 600.0, verbose: bool = True
    ) -> None:
        """Block until the camera is ready, with two separate time budgets.

        Polls ``REG_DEVICE_NOT_READY`` and ``REG_TDC_STATUS``. Transient
        ``BUSY`` and ``GENERIC_ERROR`` replies (seen while the camera loads a
        calibration or runs an internal correction) and UDP timeouts are
        treated as not-ready; other :class:`~pyGigEVision.GVCPError` codes
        raise immediately. Calibration-loading and image-correction TDC flags
        also keep waiting even if ``REG_DEVICE_NOT_READY`` already reads 0.

        While the camera reports it is actively cooling or initialising (its
        TDC status shows a "getting ready" reason), it is waited out for up to
        *cooling_timeout* -- a from-ambient cooldown legitimately takes several
        minutes. Otherwise -- the camera is not responding, is wedged, or
        reports a non-recoverable state such as invalid parameters -- only the
        short *timeout* is allowed, so a genuinely absent or stuck camera fails
        fast instead of blocking for minutes. Once the camera has shown any
        active-progress state the long budget applies for the rest of the wait.
        Called automatically by :meth:`connect`, :meth:`grab`, :meth:`acquire`,
        and :meth:`buffer_record`.

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait while the camera is NOT making progress toward ready
            (unresponsive, wedged, or an error state). Default ``10.0``.
        cooling_timeout : float, optional
            Seconds to wait while the camera IS actively cooling or initialising.
            Default ``600.0``.
        verbose : bool, optional
            Print a live status line while waiting. Default ``True``.

        Raises
        ------
        TimeoutError
            If the camera is still not ready after the applicable budget.
        GVCPError
            If reading ``REG_DEVICE_NOT_READY`` fails with a permanent GVCP
            status code (for example ``ACCESS_DENIED``).
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()

        _tdc_reasons = {
            reg.TDC_WAITING_FOR_COOLER: "Cooling down",
            reg.TDC_WAITING_FOR_SENSOR: "Sensor initializing",
            reg.TDC_WAITING_FOR_INIT: "Device initializing",
            reg.TDC_WAITING_FOR_ICU: "Calibration unit warming up",
            reg.TDC_WAITING_FOR_CAL_INIT: "Loading calibration",
            reg.TDC_WAITING_FOR_CAL_DATA: "Loading calibration data",
            reg.TDC_WAITING_FOR_IMAGE_CORRECTION: "Image correction",
            reg.TDC_WAITING_FOR_OUTPUT_FPGA: "Output FPGA initializing",
            reg.TDC_WAITING_FOR_POWER_ON: "Powering on",
            reg.TDC_WAITING_FOR_FLASH_SETTINGS: "Loading saved settings",
            reg.TDC_WAITING_FOR_VALID_PARAMS: "Invalid parameters",
        }
        # "Progressing" = the camera is actively getting ready and will resolve
        # on its own: every reason above except the invalid-parameters error.
        progressing_mask = 0
        for _flag in _tdc_reasons:
            if _flag != reg.TDC_WAITING_FOR_VALID_PARAMS:
                progressing_mask |= _flag

        start = time.monotonic()
        printed = False
        progressing_seen = False
        last_busy_err: GVCPError | None = None

        while True:
            try:
                not_ready = self._gvcp.read_reg(reg.REG_DEVICE_NOT_READY)
                last_busy_err = None
            except GVCPError as e:
                if e.status in _GVCP_BUSY_STATUSES:
                    not_ready = 1
                    last_busy_err = e
                elif e.status == 0:
                    not_ready = 1
                    last_busy_err = None
                else:
                    raise

            try:
                tdc = self._gvcp.read_reg(reg.REG_TDC_STATUS) & ~reg.TDC_ACQUISITION_STARTED
            except GVCPError as e:
                tdc = 0
                if e.status in _GVCP_BUSY_STATUSES:
                    not_ready = 1
                    last_busy_err = e

            if not not_ready and not (tdc & _TDC_CAL_LOADING_MASK):
                if verbose and printed:
                    print(
                        f"\rCamera ready. ({time.monotonic() - start:.0f}s)          ",
                        flush=True,
                    )
                return

            if tdc & progressing_mask:
                progressing_seen = True

            elapsed = time.monotonic() - start
            budget = cooling_timeout if progressing_seen else timeout
            if elapsed >= budget:
                reasons = [desc for flag, desc in _tdc_reasons.items() if tdc & flag]
                if reasons:
                    why = ", ".join(reasons)
                    cause = None
                elif last_busy_err is not None:
                    why = "camera busy (loading calibration or correction)"
                    cause = last_busy_err
                else:
                    why = "not responding"
                    cause = None
                hint = (
                    "still cooling -- raise cooling_timeout"
                    if progressing_seen
                    else "not making progress -- check power, cabling, and that no other "
                    "application holds control"
                )
                msg = f"Camera not ready after {elapsed:.0f}s ({why}); {hint}."
                if cause is not None:
                    raise TimeoutError(msg) from cause
                raise TimeoutError(msg)

            if verbose:
                reasons = [desc for flag, desc in _tdc_reasons.items() if tdc & flag]
                if reasons:
                    msg = ", ".join(reasons)
                elif last_busy_err is not None:
                    msg = "Camera busy"
                else:
                    msg = "Not ready"
                if tdc & reg.TDC_WAITING_FOR_COOLER:
                    with suppress(Exception):
                        msg += f" ({self.sensor_temperature('sensor'):.1f} C)"
                print(f"\rWaiting: {msg} [{elapsed:.0f}s]          ", end="", flush=True)
                printed = True

            time.sleep(min(2.0, budget - elapsed))

    @property
    def tdc_status(self) -> int:
        """Raw TDC status bitmask from ``REG_TDC_STATUS``.

        Each bit corresponds to a ``TDC_*`` constant in
        :mod:`pyTelops.registers`. Useful for diagnosing why the camera
        is not ready without waiting for the full :meth:`wait_until_ready`
        timeout.

        Returns
        -------
        int
            Bitmask of active TDC status flags.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return self._gvcp.read_reg(reg.REG_TDC_STATUS)

    def disconnect(self) -> None:
        """Stop streaming, release GVCP control, and close all sockets.

        Calls :meth:`stop_stream` if streaming is active, closes the GVSP
        receiver, and releases the GVCP CCP grant. Idempotent when already
        disconnected. Called automatically by :meth:`__exit__` and
        :meth:`__del__`.
        """
        if not self._connected:
            return

        if self._streaming:
            self.stop_stream()

        if self._gvsp:
            self._gvsp.close()
            self._gvsp = None

        if self._gvcp:
            self._gvcp.disconnect()
            self._gvcp = None

        self._connected = False
        self._clear_buffer_arm_state()

        # Remove from active registry
        if self._camera_ip and Camera._active_cameras.get(self._camera_ip) is self:
            del Camera._active_cameras[self._camera_ip]

    @property
    def is_connected(self) -> bool:
        """Whether the camera is connected.

        Returns
        -------
        bool
            ``True`` after a successful :meth:`connect`; ``False`` after
            :meth:`disconnect` or before the first connection.
        """
        return self._connected

    @property
    def is_streaming(self) -> bool:
        """Whether GVSP streaming is active.

        Returns
        -------
        bool
            ``True`` between :meth:`start_stream` and :meth:`stop_stream`.
        """
        return self._streaming

    @property
    def is_acquiring(self) -> bool:
        """Whether continuous frame acquisition is active.

        Returns
        -------
        bool
            ``True`` between :meth:`acquisition_start` and
            :meth:`acquisition_stop`, or while inside an
            :meth:`acquisition` context manager.
        """
        return self._acquiring

    @property
    def camera_ip(self) -> str | None:
        """Camera IPv4 address, or ``None`` if not yet discovered.

        Returns
        -------
        str or None
            The address used (or to be used) for the GVCP connection.
            Set during :meth:`connect` when auto-discovery is used.
        """
        return self._camera_ip

    # ==========================================================
    # Camera Configuration (properties)
    # ==========================================================

    def _check_connected(self):
        if not self._connected:
            raise RuntimeError("Camera not connected. Call connect() first.")
        if self._gvcp and self._gvcp.control_lost:
            raise RuntimeError(
                "Camera control was lost (another application took over). "
                "Call disconnect() then connect() to re-establish."
            )

    def _check_ready(self):
        """If camera is not ready, auto-wait with a status line."""
        self._check_connected()
        if self._needs_ready_wait():
            self.wait_until_ready()

    def _retry_while_busy(self, fn, *, timeout: float = 10.0, sleep_s: float = 0.5):
        """Call *fn*, retrying while the camera replies with a transient busy error."""
        deadline: float | None = None
        while True:
            try:
                return fn()
            except GVCPError as e:
                if e.status not in _GVCP_BUSY_STATUSES:
                    raise
                now = time.monotonic()
                if deadline is None:
                    deadline = now + timeout
                remaining = deadline - now
                if remaining <= 0:
                    raise
                before_wait = now
                self.wait_until_ready(timeout=remaining)
                after_wait = time.monotonic()
                if after_wait - before_wait < sleep_s:
                    rem_after = deadline - after_wait
                    if rem_after > 0:
                        time.sleep(min(sleep_s, rem_after))

    def _check_fps_clamped(self, fps_before: float):
        """Warn if a settings change caused the frame rate to be clamped."""

        def _read_after() -> tuple[float, float | None]:
            fps_after = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
            max_hz = (
                self._gvcp.read_float(reg.REG_FRAME_RATE_MAX)
                if fps_after < fps_before - 0.5
                else None
            )
            return fps_after, max_hz

        try:
            fps_after, max_hz = _read_after()
        except GVCPError as e:
            if e.status not in _GVCP_BUSY_STATUSES:
                raise
            self.wait_until_ready()
            try:
                fps_after, max_hz = _read_after()
            except GVCPError as e2:
                if e2.status in _GVCP_BUSY_STATUSES:
                    return
                raise

        if max_hz is not None:
            warnings.warn(
                f"Frame rate was reduced from {fps_before:.0f} to "
                f"{fps_after:.0f} Hz (max for current settings: "
                f"{max_hz:.0f} Hz).",
                UserWarning,
                stacklevel=3,
            )

    def _validate_resolution(self, w: int, h: int) -> tuple[int, int]:
        """Validate resolution in usable pixels.

        Width must be multiple of 64 (64-320).
        Height must be multiple of 4 (4-256), usable pixels only.

        Raises ValueError with clear message if invalid.
        """
        # Width
        if w < self.WIDTH_MIN or w > self.WIDTH_MAX:
            raise ValueError(f"Width {w} out of range [{self.WIDTH_MIN}-{self.WIDTH_MAX}]")
        if w % self.WIDTH_STEP != 0:
            valid = list(range(self.WIDTH_MIN, self.WIDTH_MAX + 1, self.WIDTH_STEP))
            raise ValueError(
                f"Width must be a multiple of {self.WIDTH_STEP}. Valid widths: {valid}"
            )

        # Height (usable pixels, multiples of 4)
        if h < self.HEIGHT_MIN or h > self.HEIGHT_MAX:
            raise ValueError(f"Height {h} out of range [{self.HEIGHT_MIN}-{self.HEIGHT_MAX}]")
        if h % self.HEIGHT_STEP != 0:
            nearest = round(h / self.HEIGHT_STEP) * self.HEIGHT_STEP
            nearest = max(self.HEIGHT_MIN, min(self.HEIGHT_MAX, nearest))
            raise ValueError(
                f"Height {h} is not valid. "
                f"Min {self.HEIGHT_MIN}, max {self.HEIGHT_MAX}, step {self.HEIGHT_STEP} "
                f"(valid: 4, 8, 12, ..., 252, 256). "
                f"Nearest valid: {nearest}"
            )

        return w, h

    @property
    def valid_widths(self) -> list[int]:
        """All valid frame widths in pixels.

        Widths are multiples of :attr:`WIDTH_STEP` (64) in the range
        ``[WIDTH_MIN, WIDTH_MAX]`` i.e. ``[64, 128, 192, 256, 320]``.

        Returns
        -------
        list of int
            Sorted list of valid width values.
        """
        return list(range(self.WIDTH_MIN, self.WIDTH_MAX + 1, self.WIDTH_STEP))

    @property
    def valid_heights(self) -> list[int]:
        """All valid frame heights in usable pixels.

        Heights are multiples of :attr:`HEIGHT_STEP` (4) in the range
        ``[HEIGHT_MIN, HEIGHT_MAX]`` i.e. ``[4, 8, ..., 252, 256]``. The
        two Telops header rows are not counted here; the driver adds them
        back before writing the hardware register.

        Returns
        -------
        list of int
            Sorted list of valid height values.
        """
        return list(range(self.HEIGHT_MIN, self.HEIGHT_MAX + 1, self.HEIGHT_STEP))

    @property
    def integration_time(self) -> float:
        """Integration (exposure) time in microseconds.

        The camera-native term is exposure time; ``integration_time`` is
        the thermal-imaging convention. The two are interchangeable and
        :attr:`exposure` is kept as a backward-compatible alias.

        Returns
        -------
        float
            Current integration time in microseconds.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> with Camera() as cam:
        ...     cam.integration_time = 50.0
        ...     cam.integration_time
        50.0
        """
        self._check_connected()
        return self._gvcp.read_float(reg.REG_EXPOSURE_TIME)

    @integration_time.setter
    def integration_time(self, us: float) -> None:
        """Set the integration time in microseconds.

        If automatic exposure control (:attr:`integration_time_auto`) is
        not ``"off"``, this setter first disables AEC so the manual value
        takes effect.

        Parameters
        ----------
        us : float
            Integration time in microseconds. Must be within the range the
            camera allows for the current frame rate and resolution.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        # Disable AEC if active (it locks ExposureTime register)
        aec = self._gvcp.read_reg(reg.REG_EXPOSURE_AUTO)
        if aec != reg.ExposureAuto.OFF:
            self._gvcp.write_reg(reg.REG_EXPOSURE_AUTO, reg.ExposureAuto.OFF)
        fps_before = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
        self._gvcp.write_float(reg.REG_EXPOSURE_TIME, us)
        self._check_ready()
        self._check_fps_clamped(fps_before)
        if self._calibration_info:
            exposure_range = None
            with suppress(Exception):
                entry = self._active_calibration_entry()
                if entry is not None:
                    exposure_range = entry.get("exposure_range_us")
                    if exposure_range is None and "exposure_curve" in entry:
                        curve = entry["exposure_curve"]
                        exposure_range = (
                            float(curve["t10_us"].min()),
                            float(curve["t90_us"].max()),
                        )
            if exposure_range is not None:
                lo, hi = exposure_range
                if us < lo or us > hi:
                    warnings.warn(
                        f"integration_time={us:g} us is outside the active calibration's "
                        f"estimated 10%-90% well-fill range [{lo:g}, {hi:g}] us. "
                        "Use recommended_integration_time(temp_c) to choose an exposure "
                        "time for the target scene temperature.",
                        UserWarning,
                        stacklevel=2,
                    )

    #: Alias for :attr:`integration_time` (backward-compatible).
    exposure = integration_time

    @property
    def integration_time_auto(self) -> reg.ExposureAuto:
        """Automatic exposure control (AEC) mode.

        When not ``"off"``, the camera adjusts integration time
        automatically. Setting :attr:`integration_time` while AEC is
        active will first disable AEC.

        Returns
        -------
        reg.ExposureAuto
            Current AEC mode enum value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return reg.ExposureAuto(self._gvcp.read_reg(reg.REG_EXPOSURE_AUTO))

    @integration_time_auto.setter
    def integration_time_auto(self, mode: reg.ExposureAuto | str | int) -> None:
        """Set the automatic exposure control mode.

        Parameters
        ----------
        mode : reg.ExposureAuto, str, or int
            Accepted strings: ``"off"``, ``"once"``, ``"continuous"``.
            Also accepts the enum directly or its integer value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *mode* is not a recognised string.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_EXPOSURE_AUTO, int(_resolve_enum(mode, reg.ExposureAuto)))

    #: Alias for :attr:`integration_time_auto` (backward-compatible).
    exposure_auto = integration_time_auto

    @property
    def frame_rate(self) -> float:
        """Acquisition frame rate in Hz.

        The camera clamps this to :attr:`frame_rate_max` whenever
        resolution or integration time changes. The setter emits a
        :class:`UserWarning` if the requested value exceeds the
        maximum for the current settings.

        Returns
        -------
        float
            Current frame rate in Hz.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> with Camera() as cam:
        ...     cam.frame_rate = 100.0
        ...     cam.frame_rate
        100.0
        """
        self._check_connected()
        return self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)

    @property
    def frame_rate_max(self) -> float:
        """Maximum achievable frame rate for the current settings (Hz).

        Depends on resolution and integration time. Use this to determine
        the upper bound before setting :attr:`frame_rate`.

        Returns
        -------
        float
            Maximum frame rate in Hz.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return self._gvcp.read_float(reg.REG_FRAME_RATE_MAX)

    @frame_rate.setter
    def frame_rate(self, hz: float) -> None:
        """Set the acquisition frame rate.

        Parameters
        ----------
        hz : float
            Desired frame rate in Hz. If *hz* exceeds :attr:`frame_rate_max`
            for the current resolution and integration time the camera clamps
            it and a :class:`UserWarning` is emitted.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        max_hz = self._gvcp.read_float(reg.REG_FRAME_RATE_MAX)
        self._gvcp.write_float(reg.REG_ACQUISITION_FRAME_RATE, hz)
        if hz > max_hz:
            actual = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
            import warnings

            warnings.warn(
                f"Requested {hz:.0f} Hz exceeds max {max_hz:.0f} Hz "
                f"(at current resolution/integration time). "
                f"Camera clamped to {actual:.0f} Hz.",
                UserWarning,
                stacklevel=2,
            )

    @property
    def calibration_mode(self) -> reg.CalibrationMode:
        """Active calibration pipeline mode.

        Determines what processing the camera applies to raw sensor data
        before transmitting frames over GVSP. In ``"RT"`` mode the driver
        automatically converts pixel values to degrees Celsius using the
        per-frame header coefficients.

        Returns
        -------
        reg.CalibrationMode
            Current calibration mode enum value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return reg.CalibrationMode(self._gvcp.read_reg(reg.REG_CALIBRATION_MODE))

    @calibration_mode.setter
    def calibration_mode(self, mode: reg.CalibrationMode | str | int) -> None:
        """Set the calibration mode.

        Parameters
        ----------
        mode : reg.CalibrationMode, str, or int
            Accepted strings: ``"RT"``, ``"NUC"``, ``"RAW"``, ``"RAW0"``,
            ``"IBR"``, ``"IBI"`` (case-insensitive). Also accepts the enum
            directly or its integer value. ``"RAW0"`` maps to
            ``CalibrationMode.RAW0`` (value 0); ``"RAW"`` maps to
            ``CalibrationMode.RAW`` (value 255). These are two distinct
            pipeline modes, not aliases of each other.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *mode* is not a recognised string.
        """
        self._check_connected()
        self._gvcp.write_reg(
            reg.REG_CALIBRATION_MODE, int(_resolve_enum(mode, reg.CalibrationMode))
        )
        self._check_ready()

    @property
    def resolution(self) -> tuple[int, int]:
        """Frame resolution as ``(width, height)`` in usable pixels.

        Width must be a multiple of 64 in the range ``[64, 320]``.
        Height must be a multiple of 4 in the range ``[4, 256]``. The two
        Telops header rows are excluded from the height value here; the
        driver adds them back automatically when writing the hardware
        register. Use :attr:`valid_widths` and :attr:`valid_heights` to
        enumerate all accepted values.

        Returns
        -------
        tuple of (int, int)
            ``(width, height)`` in usable pixels.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> with Camera() as cam:
        ...     cam.resolution = (320, 256)
        ...     cam.resolution
        (320, 256)
        """
        self._check_connected()
        w = self._gvcp.read_reg(reg.REG_WIDTH)
        h = self._gvcp.read_reg(reg.REG_HEIGHT)
        return w, h - self.HEADER_ROWS

    @resolution.setter
    def resolution(self, wh: tuple[int, int]) -> None:
        """Set the frame resolution.

        Parameters
        ----------
        wh : tuple of (int, int)
            ``(width, height)`` in usable pixels. Width must be a multiple
            of 64 in ``[64, 320]``; height must be a multiple of 4 in
            ``[4, 256]``. Changing resolution may reduce the maximum frame
            rate; a :class:`UserWarning` is emitted if the current rate is
            clamped.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *width* or *height* are outside the allowed range or not a
            valid multiple.
        """
        self._check_connected()
        w, h = self._validate_resolution(wh[0], wh[1])
        fps_before = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
        self._gvcp.write_reg(reg.REG_WIDTH, w)
        self._gvcp.write_reg(reg.REG_HEIGHT, h + self.HEADER_ROWS)
        self._check_ready()
        self._check_fps_clamped(fps_before)

    @property
    def temperature(self) -> float:
        """Main camera sensor temperature in degrees Celsius (read-only).

        Same as ``sensor_temperature("sensor")``. For other internal
        temperature sensors (compressor, FPGAs, etc.) use
        :meth:`sensor_temperature`.

        Returns
        -------
        float
            Sensor temperature in degrees Celsius.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        return self.sensor_temperature("sensor")

    @property
    def info(self) -> dict:
        """Current camera configuration as a dictionary.

        Reads a snapshot of the most commonly needed settings in one
        call. Useful for logging state before a recording session.

        Returns
        -------
        dict
            Keys: ``ip``, ``width``, ``height``, ``integration_time_us``,
            ``integration_time_auto``, ``frame_rate_hz``,
            ``frame_rate_max_hz``, ``calibration``, ``trigger_mode``,
            ``power_state``, ``temperature_c``, ``buffer_mode``,
            ``bad_pixel_replacement``, ``reverse_x``, ``reverse_y``,
            ``test_image``, ``frame_rate_mode``, ``roi_offset``.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> with Camera() as cam:
        ...     cfg = cam.info
        ...     print(cfg["calibration"])
        RT
        """
        self._check_connected()
        return {
            "ip": self._camera_ip,
            "width": self._gvcp.read_reg(reg.REG_WIDTH),
            "height": self._gvcp.read_reg(reg.REG_HEIGHT) - self.HEADER_ROWS,
            "integration_time_us": self._gvcp.read_float(reg.REG_EXPOSURE_TIME),
            "integration_time_auto": reg.ExposureAuto(
                self._gvcp.read_reg(reg.REG_EXPOSURE_AUTO)
            ).name,
            "frame_rate_hz": self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE),
            "frame_rate_max_hz": self._gvcp.read_float(reg.REG_FRAME_RATE_MAX),
            "calibration": reg.CalibrationMode(self._gvcp.read_reg(reg.REG_CALIBRATION_MODE)).name,
            "trigger_mode": reg.TriggerMode(self._gvcp.read_reg(reg.REG_TRIGGER_MODE)).name,
            "power_state": reg.DevicePowerState(
                self._gvcp.read_reg(reg.REG_DEVICE_POWER_STATE)
            ).name,
            "temperature_c": self.sensor_temperature("sensor"),
            "buffer_mode": reg.MemoryBufferMode(
                self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_MODE)
            ).name,
            "bad_pixel_replacement": bool(self._gvcp.read_reg(reg.REG_BAD_PIXEL_REPLACEMENT)),
            "reverse_x": bool(self._gvcp.read_reg(reg.REG_REVERSE_X)),
            "reverse_y": bool(self._gvcp.read_reg(reg.REG_REVERSE_Y)),
            "test_image": reg.TestImageSelector(
                self._gvcp.read_reg(reg.REG_TEST_IMAGE_SELECTOR)
            ).name,
            "frame_rate_mode": reg.FrameRateMode(self._gvcp.read_reg(reg.REG_FRAME_RATE_MODE)).name,
            "roi_offset": (
                self._gvcp.read_reg(reg.REG_OFFSET_X),
                self._gvcp.read_reg(reg.REG_OFFSET_Y),
            ),
        }

    @property
    def state(self) -> str:
        """High-level camera state as a string.

        Possible values: ``"disconnected"``, ``"connected"``,
        ``"streaming"``, ``"standby"``, ``"not_ready"``, ``"error"``.

        Returns
        -------
        str
            Current camera state.
        """
        if not self._connected or not self._gvcp:
            return "disconnected"
        if self._streaming:
            return "streaming"
        try:
            power = self._gvcp.read_reg(reg.REG_DEVICE_POWER_STATE)
            not_ready = self._gvcp.read_reg(reg.REG_DEVICE_NOT_READY)
            if power != reg.DevicePowerState.ON:
                return "standby"
            if not_ready:
                return "not_ready"
            return "connected"
        except GVCPError:
            return "error"

    @property
    def bad_pixel_replacement(self) -> bool:
        """Bad-pixel auto-replacement (enabled by default).

        When enabled the camera replaces pixels flagged as defective with
        the average of their neighbours before transmitting. Enabled
        automatically by :meth:`connect`. Disable only for diagnostics.

        Returns
        -------
        bool
            ``True`` if bad-pixel replacement is active.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return bool(self._gvcp.read_reg(reg.REG_BAD_PIXEL_REPLACEMENT))

    @bad_pixel_replacement.setter
    def bad_pixel_replacement(self, enabled: bool) -> None:
        """Enable or disable bad-pixel replacement.

        Parameters
        ----------
        enabled : bool
            ``True`` to enable, ``False`` to disable.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_BAD_PIXEL_REPLACEMENT, int(enabled))

    @property
    def reverse_x(self) -> bool:
        """Horizontal image flip (mirror left-right).

        Returns
        -------
        bool
            ``True`` if horizontal flipping is active.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return bool(self._gvcp.read_reg(reg.REG_REVERSE_X))

    @reverse_x.setter
    def reverse_x(self, enabled: bool) -> None:
        """Enable or disable horizontal image flip.

        Parameters
        ----------
        enabled : bool
            ``True`` to mirror the image left-right.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_REVERSE_X, int(enabled))

    @property
    def reverse_y(self) -> bool:
        """Vertical image flip (mirror top-bottom).

        Returns
        -------
        bool
            ``True`` if vertical flipping is active.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return bool(self._gvcp.read_reg(reg.REG_REVERSE_Y))

    @reverse_y.setter
    def reverse_y(self, enabled: bool) -> None:
        """Enable or disable vertical image flip.

        Parameters
        ----------
        enabled : bool
            ``True`` to mirror the image top-bottom.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_REVERSE_Y, int(enabled))

    @property
    def test_image(self) -> reg.TestImageSelector:
        """Internal test-pattern source.

        Use ``"off"`` (the default set by :meth:`connect`) for normal
        operation. Test patterns are useful for verifying streaming
        without a physical scene.

        Returns
        -------
        reg.TestImageSelector
            Current test image selector enum value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return reg.TestImageSelector(self._gvcp.read_reg(reg.REG_TEST_IMAGE_SELECTOR))

    @test_image.setter
    def test_image(self, mode: reg.TestImageSelector | str | int) -> None:
        """Select the internal test-pattern source.

        Parameters
        ----------
        mode : reg.TestImageSelector, str, or int
            Accepted strings: ``"off"``, ``"static"``, ``"dynamic"``,
            ``"constant"`` (case-insensitive). Also accepts the enum
            directly or its integer value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *mode* is not a recognised string.
        """
        self._check_connected()
        self._gvcp.write_reg(
            reg.REG_TEST_IMAGE_SELECTOR, int(_resolve_enum(mode, reg.TestImageSelector))
        )

    @property
    def roi_offset(self) -> tuple[int, int]:
        """Region-of-interest pixel offset as ``(x, y)``.

        Defines the top-left corner of the active area on the sensor.
        ``x`` must be a non-negative multiple of :attr:`WIDTH_STEP` (64);
        ``y`` must be a non-negative multiple of :attr:`HEIGHT_STEP` (4).
        The combination of offset and :attr:`resolution` must not exceed
        the full sensor size (320 x 256).

        Returns
        -------
        tuple of (int, int)
            ``(x, y)`` pixel offset from the top-left of the sensor.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return (self._gvcp.read_reg(reg.REG_OFFSET_X), self._gvcp.read_reg(reg.REG_OFFSET_Y))

    @roi_offset.setter
    def roi_offset(self, xy: tuple[int, int]) -> None:
        """Set the region-of-interest pixel offset.

        Parameters
        ----------
        xy : tuple of (int, int)
            ``(x, y)`` offset in pixels. Both values must be non-negative.
            ``x`` must be a multiple of 64; ``y`` must be a multiple of 4.
            The subwindow ``(x + width, y + height)`` must fit within the
            320 x 256 sensor. Offsets that already have the requested value
            are not written.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera rejects the write. The message says so when the
            offsets are locked because CenterImage is on. Some cameras lock
            CenterImage on (``LockedCenterImage``): the window is then always
            centered and the offsets cannot be set.
        ValueError
            If the offset is out of range, not properly aligned, or the
            subwindow exceeds the sensor dimensions.
        """
        self._check_connected()
        x, y = int(xy[0]), int(xy[1])

        # Validate alignment client-side so users get a clear error
        # instead of a cryptic GVCP GENERIC_ERROR from the camera.
        if x < 0 or x % self.WIDTH_STEP != 0:
            raise ValueError(
                f"roi_offset x={x} is invalid. Must be a non-negative "
                f"multiple of {self.WIDTH_STEP} (the width step). "
                f"Valid values: 0, {self.WIDTH_STEP}, "
                f"{2 * self.WIDTH_STEP}, ..."
            )
        if y < 0 or y % self.HEIGHT_STEP != 0:
            raise ValueError(
                f"roi_offset y={y} is invalid. Must be a non-negative "
                f"multiple of {self.HEIGHT_STEP} (the height step). "
                f"Valid values: 0, {self.HEIGHT_STEP}, "
                f"{2 * self.HEIGHT_STEP}, ..."
            )

        # Validate that subwindow fits within the sensor
        w, h = self.resolution
        if x + w > self.WIDTH_MAX:
            raise ValueError(
                f"roi_offset x={x} + width={w} = {x + w} exceeds "
                f"sensor width {self.WIDTH_MAX}. Reduce resolution or "
                f"offset."
            )
        if y + h > self.HEIGHT_MAX:
            raise ValueError(
                f"roi_offset y={y} + height={h} = {y + h} exceeds "
                f"sensor height {self.HEIGHT_MAX}. Reduce resolution or "
                f"offset."
            )

        # Write only the offsets that change: the camera may reject a
        # write of the current value (issue #29).
        current = {
            reg.REG_OFFSET_X: self._gvcp.read_reg(reg.REG_OFFSET_X),
            reg.REG_OFFSET_Y: self._gvcp.read_reg(reg.REG_OFFSET_Y),
        }
        for addr, value in ((reg.REG_OFFSET_X, x), (reg.REG_OFFSET_Y, y)):
            if current[addr] == value:
                continue
            try:
                self._gvcp.write_reg(addr, value)
            except GVCPError as e:
                centered = locked = False
                with suppress(Exception):
                    centered = bool(self._gvcp.read_reg(reg.REG_CENTER_IMAGE))
                    locked = bool(self._gvcp.read_reg(reg.REG_LOCKED_CENTER_IMAGE))
                if centered and locked:
                    raise GVCPError(
                        "roi_offset cannot be changed: CenterImage is on and the "
                        "camera locks it (LockedCenterImage = 1). The camera always "
                        "centers the window. Change the window size with resolution.",
                        e.status,
                    ) from e
                if centered:
                    raise GVCPError(
                        "roi_offset cannot be changed while CenterImage is "
                        "on: the camera locks the offsets. Turn it off with "
                        "cam.write_register(registers.REG_CENTER_IMAGE, 0)",
                        e.status,
                    ) from e
                raise

    @property
    def frame_rate_mode(self) -> reg.FrameRateMode:
        """Frame-rate control mode.

        Controls how the camera determines its output frame rate.

        * ``"fixed"`` -- use the value in :attr:`frame_rate` (default set
          by :meth:`connect`).
        * ``"fixed_locked"`` -- locked to an external timing source.
        * ``"maximum"`` -- always run at :attr:`frame_rate_max`.
        * ``"burst"`` -- burst mode (used with trigger frame count).

        Returns
        -------
        reg.FrameRateMode
            Current frame-rate mode enum value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return reg.FrameRateMode(self._gvcp.read_reg(reg.REG_FRAME_RATE_MODE))

    @frame_rate_mode.setter
    def frame_rate_mode(self, mode: reg.FrameRateMode | str | int) -> None:
        """Set the frame-rate control mode.

        Parameters
        ----------
        mode : reg.FrameRateMode, str, or int
            Accepted strings: ``"fixed"``, ``"fixed_locked"``
            (alias ``"locked"``), ``"maximum"`` (alias ``"max"``),
            ``"burst"`` (case-insensitive). Also accepts the enum directly
            or its integer value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *mode* is not a recognised string.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_FRAME_RATE_MODE, int(_resolve_enum(mode, reg.FrameRateMode)))

    @property
    def trigger_frame_count(self) -> int:
        """Number of frames captured per trigger event.

        Relevant when :attr:`frame_rate_mode` is ``"burst"`` or when
        using :meth:`trigger_software`. The camera emits this many
        frames after each trigger pulse.

        Returns
        -------
        int
            Current trigger frame count.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return self._gvcp.read_reg(reg.REG_TRIGGER_FRAME_COUNT)

    @trigger_frame_count.setter
    def trigger_frame_count(self, count: int) -> None:
        """Set the number of frames per trigger event.

        Parameters
        ----------
        count : int
            Number of frames to capture per trigger.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_TRIGGER_FRAME_COUNT, count)

    @property
    def packet_delay(self) -> int:
        """Inter-packet delay for GVSP streaming in camera timer ticks.

        Each tick is 8 ns on Telops cameras. The camera inserts this
        much delay between successive packets within one frame burst,
        which spreads the data over time and reduces host-side UDP
        receive overflow at the cost of slightly lower maximum frame
        rate.

        Typical values:

        * ``0`` -- no delay (default). Maximum throughput. Works on
          clean networks with a fast receiver. Risk of packet loss if
          the host has scheduling jitter (GC, display redraws).
        * ``1000`` -- ~8 us between packets. Spreads a 113-packet
          frame over ~2 ms. Usable up to ~400 fps. Safe default for
          live processing loops with non-trivial host work.
        * ``5000`` -- ~40 us between packets. Very conservative,
          max ~100 fps. Use only if ``1000`` is not enough.

        Writing this property sends the new value to the camera
        register immediately and caches it so it is re-applied on
        subsequent :meth:`start_stream` calls, surviving stream
        restarts and context-manager re-entry.

        This setting has no effect on internal memory-buffer recording, which
        runs at sensor speed inside the camera.

        .. warning::
           A non-zero ``packet_delay`` must **not** be used for buffer
           *downloads*: the camera responds by silently **decimating** the
           download (returning every other frame, a 2x -- or worse -- temporal
           aliasing) instead of just slowing it. :meth:`buffer_download`
           therefore forces the delay to 0 for the transfer and restores your
           value afterwards, so this setting is ignored during downloads. To
           relieve host-side packet drops during a download, use jumbo packets
           and/or a lower ``bitrate_mbps`` instead. This ``packet_delay`` is for
           live streaming only.

        Returns
        -------
        int
            Current inter-packet delay in camera timer ticks.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return self._gvcp.read_reg(REG_SC_PACKET_DELAY)

    @packet_delay.setter
    def packet_delay(self, ticks: int) -> None:
        """Set the inter-packet delay for GVSP streaming.

        Parameters
        ----------
        ticks : int
            Non-negative number of camera timer ticks (8 ns each) to
            insert between successive stream packets. Set to ``0`` for
            maximum throughput; increase if packets are dropped on busy
            hosts.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *ticks* is negative.
        """
        self._check_connected()
        ticks = int(ticks)
        if ticks < 0:
            raise ValueError(f"packet_delay must be non-negative, got {ticks}")
        self._gvcp.write_reg(REG_SC_PACKET_DELAY, ticks)
        self._packet_delay_override = ticks

    # ==========================================================
    # Streaming
    # ==========================================================

    def start_stream(self) -> None:
        """Configure the GVSP stream channel and start the receiver thread.

        Sets the packet size to the standard MTU (1500 bytes), writes the
        destination IP and port to the camera, and starts the GVSP receiver.
        Idempotent -- safe to call when streaming is already active.

        After this call, frames flow from the camera but are not queued in the
        acquisition buffer until :meth:`acquisition_start` is also called.
        For a single combined start, use :meth:`acquisition_start` directly
        (it calls :meth:`start_stream` automatically).

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        if self._streaming:
            return

        # Clamp packet size to standard MTU, preserving flag bits
        target_pkt_size = 1500
        pkt_reg = self._gvcp.read_reg(REG_SC_PACKET_SIZE)
        current_size = pkt_reg & SC_PACKET_SIZE_MASK
        if current_size != target_pkt_size:
            # Preserve upper flags and lower flag bits (DoNotFragment etc.)
            non_size_bits = pkt_reg & ~SC_PACKET_SIZE_MASK
            try:
                self._retry_while_busy(
                    lambda: self._gvcp.write_reg(
                        REG_SC_PACKET_SIZE, non_size_bits | target_pkt_size
                    )
                )
            except GVCPError as e:
                if not e.status:
                    raise  # timeout or local error, not a rejection
                tdc = None
                with suppress(Exception):
                    tdc = self._gvcp.read_reg(reg.REG_TDC_STATUS)
                if tdc is not None and tdc & reg.TDC_ACQUISITION_STARTED:
                    raise GVCPError(
                        "The camera rejected the stream packet size because it is "
                        "still acquiring, possibly left over from a session that ended "
                        "abruptly. Call acquisition_stop() or reconnect. If that fails, "
                        "power-cycle the camera",
                        e.status,
                    ) from e
                raise GVCPError(
                    "The camera rejected the stream packet size. The stream channel "
                    "can be unusable after an abrupt session end (issue #28). "
                    "Power-cycle the camera",
                    e.status,
                ) from e

        self._gvsp.packet_size = target_pkt_size

        # Inter-packet delay: respect user override if set, otherwise
        # force to 0 for maximum throughput (original default behavior).
        try:
            target_delay = (
                self._packet_delay_override if self._packet_delay_override is not None else 0
            )
            current_delay = self._gvcp.read_reg(REG_SC_PACKET_DELAY)
            if current_delay != target_delay:
                self._gvcp.write_reg(REG_SC_PACKET_DELAY, target_delay)
        except GVCPError:
            pass

        # Tell camera where to send stream data
        sock_ip = self._gvsp.local_ip
        if not sock_ip or sock_ip == "0.0.0.0":
            sock_ip = self._local_ip
        ip_int = struct.unpack(">I", socket.inet_aton(sock_ip))[0]

        self._retry_while_busy(lambda: self._gvcp.write_reg(REG_SC_DEST_ADDR, ip_int))
        self._retry_while_busy(lambda: self._gvcp.write_reg(REG_SC_HOST_PORT, self._gvsp.port))

        self._gvsp.start()
        self._streaming = True

    def stop_stream(self) -> None:
        """Stop the GVSP receiver and tear down the stream channel.

        If acquisition is currently running, :meth:`acquisition_stop` is
        called first. Then the camera's host-port register is cleared and the
        GVSP receiver thread is stopped. Idempotent -- safe to call when
        streaming is already inactive.

        To pause acquisition without releasing the socket (so the next
        :meth:`acquisition_start` is faster), use :meth:`acquisition_stop`
        alone instead of this method.
        """
        if not self._streaming:
            return

        # If acquisition is still running, stop it first
        if self._acquiring:
            self.acquisition_stop()

        with suppress(GVCPError):
            self._gvcp.write_reg(REG_SC_HOST_PORT, 0)

        self._gvsp.stop()
        self._streaming = False

    # ==========================================================
    # Frame Acquisition
    # ==========================================================

    # Header byte offsets for per-frame calibration data. The offsets live in
    # pyTelops.header, which parses the whole header; these aliases keep the
    # calibration path readable.
    _HDR_DATA_OFFSET = HDR_DATA_OFFSET  # float32: additive offset (273.15 for RT Kelvin)
    _HDR_DATA_EXP = HDR_DATA_EXP  # int8: exponent (typically -8 for RT)
    _HDR_CAL_MODE = HDR_CAL_MODE  # uint8: calibration mode (2=RT, 1=NUC, etc.)

    def _strip_headers(self, arr: np.ndarray) -> np.ndarray:
        """Strip Telops header rows from a frame or batch of frames."""
        if self.HEADER_ROWS == 0:
            return arr
        if arr.ndim == 2:
            return arr[self.HEADER_ROWS :, :]
        elif arr.ndim == 3:
            return arr[:, self.HEADER_ROWS :, :]
        return arr

    def _warn_special_pixels(self, raw: np.ndarray, *, stacklevel: int = 3) -> None:
        """Warn once when calibrated raw frame(s) contain saturation/range tags.

        Inspects the per-frame Telops header of *raw* (with headers still
        attached) and emits a single :class:`UserWarning` plus log warning if
        the frame is in a calibrated mode (NUC, RT, IBR, IBI) and contains any
        tag in :data:`_EXPOSURE_WARN_TAGS`.
        """
        if not isinstance(raw, np.ndarray) or raw.dtype != np.uint16:
            return
        if raw.ndim not in (2, 3) or raw.size == 0:
            return
        if self.HEADER_ROWS <= 0 or raw.shape[-2] <= self.HEADER_ROWS:
            return

        hdr_rows = raw[: self.HEADER_ROWS, :] if raw.ndim == 2 else raw[0, : self.HEADER_ROWS, :]
        if hdr_rows.size * raw.dtype.itemsize < self._HDR_CAL_MODE + 1:
            return
        cal_mode = hdr_rows.tobytes()[self._HDR_CAL_MODE]
        if cal_mode not in _CALIBRATED_HEADER_MODES:
            return

        counts = special_pixel_counts(raw, has_header=True, header_rows=self.HEADER_ROWS)
        flagged = {tag: counts[tag] for tag in _EXPOSURE_WARN_TAGS if tag in counts}
        if not flagged:
            return

        n_frames = 1 if raw.ndim == 2 else raw.shape[0]
        total_pixels = n_frames * (raw.shape[-2] - self.HEADER_ROWS) * raw.shape[-1]
        total_flagged = sum(flagged.values())
        pct = 100.0 * total_flagged / total_pixels if total_pixels > 0 else 0.0
        details = ", ".join(f"{tag.name}={n}" for tag, n in flagged.items())
        scope = f"{n_frames} frame(s)" if raw.ndim == 3 else "frame"
        msg = (
            f"Detected special calibration pixels in {scope} "
            f"({total_flagged}/{total_pixels} pixels, {pct:.2f}%): {details}. "
            "Check or lower integration_time, or switch to a calibration block "
            "that covers the scene temperature."
        )
        logger.warning(msg)
        warnings.warn(msg, UserWarning, stacklevel=stacklevel)

    def _apply_calibration(self, frame: np.ndarray) -> np.ndarray:
        """Apply per-frame calibration using the embedded Telops header data.

        Reads ``DataExp`` and ``DataOffset`` from the header rows (which must
        still be present in *frame*) and converts pixel values::

            physical = pixel * 2**DataExp + DataOffset
            # RT mode only: physical -= 273.15  (Kelvin to Celsius)

        In calibrated modes (``NUC``, ``RT``, ``IBR``, ``IBI``), raw uint16
        pixels at or above :data:`~pyTelops.header.SPECIAL_PIXEL_MIN` (65521,
        Telops saturation, out-of-range, and bad-pixel tags) are mapped to
        ``NaN`` in the converted float32 output instead of bogus scaled values.
        For NUC/RAW frames where ``DataExp`` and ``DataOffset`` are both zero,
        the function strips headers and returns the unmodified uint16 array.

        Parameters
        ----------
        frame : numpy.ndarray
            Raw frame (2-D) or batch (3-D) WITH the two Telops header rows
            still included (i.e. shape ``(H+2, W)`` or ``(N, H+2, W)``).

        Returns
        -------
        numpy.ndarray
            float32 array with header rows stripped (special pixel tags mapped
            to ``NaN``). Returns the unmodified uint16 sub-array (header
            stripped) when no calibration is needed.
        """
        if frame.ndim == 2:
            header_bytes = frame[: self.HEADER_ROWS, :].tobytes()
            data_exp = struct.unpack(
                "<b", header_bytes[self._HDR_DATA_EXP : self._HDR_DATA_EXP + 1]
            )[0]
            data_offset = struct.unpack(
                "<f", header_bytes[self._HDR_DATA_OFFSET : self._HDR_DATA_OFFSET + 4]
            )[0]
            cal_mode = header_bytes[self._HDR_CAL_MODE]

            if data_exp == 0 and data_offset == 0:
                return frame[self.HEADER_ROWS :, :]  # strip headers, no conversion

            pixels = frame[self.HEADER_ROWS :, :]
            data = pixels.astype(np.float32)
            data = data * (2.0**data_exp) + data_offset

            # RT mode: convert Kelvin to Celsius
            if cal_mode == 2:  # RT
                data -= 273.15

            if (
                cal_mode in _CALIBRATED_HEADER_MODES
                and pixels.size > 0
                and int(pixels.max()) >= SPECIAL_PIXEL_MIN
            ):
                data[pixels >= SPECIAL_PIXEL_MIN] = np.nan

            return data

        elif frame.ndim == 3:
            # Batch: apply per-frame
            results = []
            for i in range(frame.shape[0]):
                results.append(self._apply_calibration(frame[i]))
            return np.stack(results)

        return frame

    # ==========================================================
    # Continuous Acquisition
    # ==========================================================

    def acquisition_start(self) -> None:
        """Start continuous frame acquisition.

        Calls :meth:`start_stream` if the GVSP channel is not yet open, then
        writes the acquisition-start register. Frames begin flowing and can
        be retrieved with :meth:`read_frame`. Idempotent -- safe to call when
        already acquiring.

        Pair with :meth:`acquisition_stop` to halt. For automatic cleanup on
        exception, prefer the :meth:`acquisition` context manager::

            with cam.acquisition():
                while running:
                    frame = cam.read_frame(timeout=0.1)
                    if frame is not None:
                        process(frame)

        Raises
        ------
        RuntimeError
            If the camera is not connected or not ready.

        Notes
        -----
        Not thread-safe. Acquisition lifecycle calls
        (``acquisition_start`` / ``acquisition_stop``) must be serialized by
        the caller. :meth:`read_frame` is safe to call concurrently with
        itself from multiple threads.
        """
        self._check_ready()
        if self._acquiring:
            return
        if not self._streaming:
            self.start_stream()
        self._retry_while_busy(lambda: self._gvcp.write_reg(reg.REG_ACQUISITION_START, 1))
        self._acquiring = True

    def acquisition_stop(self) -> None:
        """Stop continuous frame acquisition.

        Writes the acquisition-stop register and clears the internal
        ``_acquiring`` flag. The GVSP stream channel is left intact so a
        subsequent :meth:`acquisition_start` can resume without re-binding
        sockets. For a full teardown (including the receiver thread), call
        :meth:`stop_stream`. Idempotent -- safe to call when not acquiring.

        Notes
        -----
        Not thread-safe. Acquisition lifecycle calls
        (``acquisition_start`` / ``acquisition_stop``) must be serialized by
        the caller. :meth:`read_frame` is safe to call concurrently from
        multiple threads.
        """
        if not self._acquiring:
            return
        try:
            self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
        except GVCPError as e:
            logger.warning("Failed to write REG_ACQUISITION_STOP: %s", e)
        self._clear_buffer_arm_state()
        self._acquiring = False

    @contextmanager
    def acquisition(self) -> Iterator[Camera]:
        """Context manager for continuous frame acquisition.

        Calls :meth:`acquisition_start` on entry and :meth:`acquisition_stop`
        on exit, even if an exception is raised inside the block. The GVSP
        stream channel is left open after exit so a subsequent
        :meth:`acquisition_start` (or ``with cam.acquisition()``) can resume
        without re-binding sockets.

        Yields
        ------
        Camera
            The camera instance itself, for fluent use inside the block.

        Raises
        ------
        RuntimeError
            If the camera is not connected or not ready (propagated from
            :meth:`acquisition_start`).

        Examples
        --------
        >>> with cam.acquisition() as c:
        ...     for _ in range(100):
        ...         frame = c.read_frame(timeout=0.1)
        ...         if frame is not None:
        ...             process(frame)
        """
        self.acquisition_start()
        try:
            yield self
        finally:
            self.acquisition_stop()

    def _process_raw_frame(self, raw: np.ndarray, strip_header: bool, convert: bool) -> np.ndarray:
        """Apply optional calibration conversion or header stripping to a raw frame."""
        if convert:
            return self._apply_calibration(raw)
        if strip_header:
            return self._strip_headers(raw)
        return raw

    def read_frame(
        self,
        timeout: float = 0.0,
        strip_header: bool = True,
        convert: bool = True,
        latest: bool = False,
    ) -> np.ndarray | None:
        """Pop one frame from the acquisition queue.

        Must be called after :meth:`acquisition_start` or inside an
        :meth:`acquisition` block. Non-blocking by default.

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait for a frame. ``0.0`` (default) returns
            immediately with whatever is queued, or ``None`` if empty.
            Use a small positive value (e.g. ``0.1``) to block briefly.
        strip_header : bool, optional
            Remove the two Telops metadata rows. Default ``True``. When
            ``convert=True`` the headers are consumed by the calibration
            step regardless of this flag.
        convert : bool, optional
            Convert pixel values to physical units using the per-frame
            header coefficients. In RT mode this yields float32 degrees
            Celsius; in other modes the conversion is still applied but
            the result is in the camera's native units. Set ``False`` to
            get raw uint16 counts. Default ``True``.
        latest : bool, optional
            When ``True``, drain the queue and return only the newest
            frame, discarding stale ones. Use for live displays where lag
            must not accumulate. When ``False`` (default), return frames
            in order -- the correct choice for measurement and logging.

        Returns
        -------
        numpy.ndarray or None
            2-D array of shape ``(H, W)``. dtype is float32 when
            ``convert=True`` (RT mode), uint16 otherwise. Returns
            ``None`` if no frame was available within *timeout*.

        Raises
        ------
        RuntimeError
            If acquisition is not currently running.

        Notes
        -----
        Thread-safe -- multiple threads may call :meth:`read_frame`
        concurrently. The underlying GVSP frame queue handles
        inter-thread coordination.

        Examples
        --------
        Non-blocking poll inside a loop:

        >>> cam.acquisition_start()
        >>> frame = cam.read_frame(timeout=2.0)
        >>> cam.acquisition_stop()

        Live-display loop with stale-frame draining:

        >>> with cam.acquisition():
        ...     while displaying:
        ...         frame = cam.read_frame(timeout=0.05, latest=True)
        ...         if frame is not None:
        ...             show(frame)
        """
        if not self._acquiring:
            raise RuntimeError(
                "Camera acquisition not active. Call cam.acquisition_start() "
                "or use 'with cam.acquisition():' before read_frame()."
            )

        if latest:
            # Drain the queue non-blocking, keeping only the newest frame
            frame = None
            while True:
                newer = self._gvsp.get_frame(timeout=0.0)
                if newer is None:
                    break
                frame = newer
            # If the queue was empty, block briefly for a fresh frame
            if frame is None and timeout > 0.0:
                frame = self._gvsp.get_frame(timeout=timeout)
        else:
            frame = self._gvsp.get_frame(timeout=timeout)

        if frame is None:
            return None
        return self._process_raw_frame(frame, strip_header, convert)

    def read_frame_with_info(
        self,
        timeout: float = 0.0,
        strip_header: bool = True,
        convert: bool = True,
        latest: bool = False,
    ) -> tuple[np.ndarray, dict] | None:
        """Pop one frame and its GVSP metadata dict from the acquisition queue.

        Behaves like :meth:`read_frame`, but also returns the per-frame
        delivery metadata reported by the GVSP receiver (such as ``complete``,
        ``block_id``, ``timestamp``, and ``missing_packets``).

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait for a frame. ``0.0`` (default) returns
            immediately with whatever is queued, or ``None`` if empty.
            Use a small positive value (e.g. ``0.1``) to block briefly.
        strip_header : bool, optional
            Remove the two Telops metadata rows. Default ``True``. When
            ``convert=True`` the headers are consumed by the calibration
            step regardless of this flag.
        convert : bool, optional
            Convert pixel values to physical units using the per-frame
            header coefficients. Set ``False`` to get raw uint16 counts.
            Default ``True``.
        latest : bool, optional
            When ``True``, drain the queue and return only the newest
            ``(frame, info)`` pair, discarding stale ones. When ``False``
            (default), return frames in order.

        Returns
        -------
        tuple of (numpy.ndarray, dict) or None
            ``(frame, info)`` where *frame* is a 2-D array of shape
            ``(H, W)`` (float32 when ``convert=True`` in RT mode, uint16
            otherwise) and *info* is the GVSP metadata dict. Returns
            ``None`` if no frame was available within *timeout*.

        Raises
        ------
        RuntimeError
            If acquisition is not currently running.
        """
        if not self._acquiring:
            raise RuntimeError(
                "Camera acquisition not active. Call cam.acquisition_start() "
                "or use 'with cam.acquisition():' before read_frame_with_info()."
            )

        if latest:
            result = None
            while True:
                newer = self._gvsp.get_frame_with_info(timeout=0.0)
                if newer is None:
                    break
                result = newer
            if result is None and timeout > 0.0:
                result = self._gvsp.get_frame_with_info(timeout=timeout)
        else:
            result = self._gvsp.get_frame_with_info(timeout=timeout)

        if result is None:
            return None
        frame, info = result
        return self._process_raw_frame(frame, strip_header, convert), info

    # ==========================================================
    # Single-shot / Batch Acquisition
    # ==========================================================

    def _warn_if_stream_stalled(self, waited_s: float) -> None:
        """Warn when the camera reports acquiring but no frame arrived.

        Emits a :class:`RuntimeWarning` and a log warning only if all of
        these hold: *waited_s* is at least ``max(2.0, 3 / frame_rate)``, no
        buffer recording is armed, the trigger mode is off, and the TDC
        status says acquisition has started. If any register read fails,
        the check is skipped silently.

        The stream statistics of the receiver select the message. If a
        stream packet arrived during the wait, the cause is packet loss.
        If no packet arrived, the camera sends no data.

        Parameters
        ----------
        waited_s : float
            Seconds spent waiting without a complete frame.
        """
        try:
            fps = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
            if waited_s < max(2.0, 3.0 / fps if fps > 0 else 0.0):
                return
            if self._buffer_armed_at is not None:
                return
            if self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_MODE) != reg.MemoryBufferMode.OFF:
                return
            if self._gvcp.read_reg(reg.REG_TRIGGER_MODE) != reg.TriggerMode.OFF:
                return
            if not self._gvcp.read_reg(reg.REG_TDC_STATUS) & reg.TDC_ACQUISITION_STARTED:
                return
        except Exception:
            return
        try:
            stats = self._gvsp.stats
            last = stats.last_packet_time
        except Exception:
            stats, last = None, None
        if isinstance(last, float) and time.monotonic() - last < waited_s:
            msg = (
                f"The camera reports acquiring and stream packets arrive, but no "
                f"complete frame arrived in {waited_s:.1f} s. Since the stream "
                f"started: {stats.frames_incomplete} incomplete frames, "
                f"{stats.frames_timed_out} timed-out frames, {stats.resend_failed} "
                f"lost packets. This is packet loss. Set cam.packet_delay (for "
                f"example 1000), check net.core.rmem_max and the Ethernet adapter "
                f"(see the troubleshooting docs)."
            )
        else:
            msg = (
                f"The camera reports acquiring but no complete frame arrived in "
                f"{waited_s:.1f} s, and no stream packet arrived. Check the Ethernet "
                f"adapter and driver (see the troubleshooting docs), then "
                f"power-cycle the camera."
            )
        logger.warning(msg)
        warnings.warn(msg, RuntimeWarning, stacklevel=3)

    def grab(
        self, timeout: float = 5.0, strip_header: bool = True, convert: bool = True
    ) -> np.ndarray | None:
        """Grab a single frame.

        Convenience wrapper for one-shot acquisition. If streaming or
        acquisition are not already active they are started and then
        restored to their prior state after the frame is captured. For
        repeated access in a loop, prefer :meth:`acquisition` +
        :meth:`read_frame` -- this method carries per-call setup overhead.

        Before waiting for a frame, any frame already sitting in the
        receiver's queue is discarded, so a leftover frame from before a
        setting change (for example :attr:`calibration_mode`) is not
        returned. Inside an :meth:`acquisition` block, frames still in
        transit can arrive after the drain. See the Notes section.

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait for a frame. Default ``5.0``.
        strip_header : bool, optional
            Remove the two Telops metadata rows. Default ``True``. Ignored
            when ``convert=True`` because the calibration step handles
            header removal.
        convert : bool, optional
            Apply per-frame calibration. In RT mode this yields float32
            degrees Celsius, with Telops special pixel tags (``>= 65521``,
            such as saturated, out-of-range, or bad pixels) mapped to ``NaN``.
            Set ``False`` for raw uint16 counts (preserving special pixel tag
            values). Default ``True``.

        Returns
        -------
        numpy.ndarray or None
            2-D array of shape ``(H, W)``. dtype is float32 when
            ``convert=True`` (RT mode), uint16 otherwise. Returns
            ``None`` on timeout.

        Raises
        ------
        RuntimeError
            If the camera is not connected or not ready.

        Notes
        -----
        ``stop_stream`` (called after every self-contained ``grab()``) joins
        the receiver thread but does not clear its output queue, so an
        assembled-but-unconsumed frame can survive across sessions. Without
        draining it, the next ``grab()`` -- possibly issued after a setting
        change such as :attr:`calibration_mode` -- would return that stale
        frame instead of a fresh one (issue #21).

        ``grab()`` drains that queue itself before capturing a new frame:

        - If the stream is not currently running, the receiver thread is
          guaranteed stopped, so a full :meth:`~pyGigEVision.GVSPReceiver.flush`
          is used: it drops queued frames, in-progress frame buffers, and any
          stray datagrams left in the OS socket buffer.
        - If the stream is already running (the receiver thread is active,
          e.g. inside an :meth:`acquisition` block), only the thread-safe
          output queue is drained by popping it non-blocking until empty.
          The raw socket is left alone in this case, because
          :meth:`~pyGigEVision.GVSPReceiver.flush` requires the receiver
          thread to be stopped to drain it safely.

        Settings setters (e.g. the :attr:`calibration_mode` setter) do not
        drain the queue themselves: they may run while the receiver thread
        is active and have no safe, cheap way to do a full flush, and
        ``grab()`` already handles the draining on the read side.

        Examples
        --------
        >>> with Camera() as cam:
        ...     frame = cam.grab()  # float32 Celsius, RT mode
        ...     raw = cam.grab(convert=False)  # uint16 raw counts
        """
        self._check_ready()
        was_streaming = self._streaming
        was_acquiring = self._acquiring

        try:
            if not self._streaming:
                # Receiver thread is not running yet -- safe to fully flush
                # any residual frames (and stray socket data) from a
                # previous session before starting a clean one.
                self._gvsp.flush()
            else:
                # Receiver thread is already running: only pop frames
                # already sitting on the thread-safe output queue. Do not
                # touch the raw socket while the thread reads from it.
                while self._gvsp.get_frame(timeout=0.0) is not None:
                    pass
            if not self._acquiring:
                self.acquisition_start()
            frame = self._gvsp.get_frame(timeout=timeout)
            if frame is None:
                self._warn_if_stream_stalled(timeout)
        finally:
            if not was_acquiring:
                self.acquisition_stop()
            if not was_streaming:
                self.stop_stream()

        if frame is not None:
            self._warn_special_pixels(frame, stacklevel=3)
            if convert:
                frame = self._apply_calibration(frame)
            elif strip_header:
                frame = self._strip_headers(frame)
        return frame

    def _acquire_raw(self, n_frames: int, timeout: float = 30.0) -> np.ndarray | None:
        """Acquire *n_frames* raw uint16 frames with Telops headers intact.

        Starts streaming and acquisition if not already active, drains any
        residual queued frames, captures up to *n_frames* raw frames within
        *timeout*, and restores prior stream/acquisition state. Does not emit
        special-pixel warnings or apply calibration conversion.
        """
        self._check_ready()
        was_streaming = self._streaming
        was_acquiring = self._acquiring

        frames = []
        try:
            if not self._streaming:
                self._gvsp.flush()
            else:
                while self._gvsp.get_frame(timeout=0.0) is not None:
                    pass
            if not self._acquiring:
                self.acquisition_start()
            deadline = time.monotonic() + timeout
            for _ in range(n_frames):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = self._gvsp.get_frame(timeout=remaining)
                if result is not None:
                    frames.append(result)
            if not frames:
                self._warn_if_stream_stalled(timeout)
        finally:
            if not was_acquiring:
                self.acquisition_stop()
            if not was_streaming:
                self.stop_stream()

        if not frames:
            return None
        return np.stack(frames)

    def acquire(
        self, n_frames: int, timeout: float = 30.0, strip_header: bool = True, convert: bool = True
    ) -> np.ndarray | None:
        """Acquire a burst of frames via live streaming.

        Starts streaming and acquisition if not already active, collects
        exactly *n_frames* frames (or as many as arrive before *timeout*
        expires), then restores the prior state.

        Parameters
        ----------
        n_frames : int
            Number of frames to capture.
        timeout : float, optional
            Total wall-clock timeout in seconds across all frames.
            Default ``30.0``.
        strip_header : bool, optional
            Remove the two Telops metadata rows. Default ``True``. Ignored
            when ``convert=True`` because the calibration step handles
            header removal.
        convert : bool, optional
            Apply per-frame calibration. In RT mode this yields float32
            degrees Celsius, with Telops special pixel tags (``>= 65521``,
            such as saturated, out-of-range, or bad pixels) mapped to ``NaN``.
            Set ``False`` for raw uint16 counts (preserving special pixel tag
            values). Default ``True``.

        Returns
        -------
        numpy.ndarray or None
            3-D array of shape ``(N, H, W)`` where *N* is the number of
            frames actually received (may be less than *n_frames* on
            timeout). dtype is float32 when ``convert=True`` (RT mode),
            uint16 otherwise. Returns ``None`` if no frames were captured.

        Raises
        ------
        RuntimeError
            If the camera is not connected or not ready.

        Notes
        -----
        Like :meth:`grab`, this drains any residual frame left over from a
        previous session before collecting *n_frames*, so the first frame
        of the batch is not a stale one from before this call. See the
        Notes section of :meth:`grab` for the full rationale (issue #21).
        """
        result = self._acquire_raw(n_frames, timeout=timeout)
        if result is None:
            return None
        self._warn_special_pixels(result, stacklevel=3)
        if convert:
            result = self._apply_calibration(result)
        elif strip_header:
            result = self._strip_headers(result)
        return result

    # ==========================================================
    # Trigger
    # ==========================================================

    def configure_trigger(
        self,
        source: reg.TriggerSource | str | int = "external",
        activation: reg.TriggerActivation | str | int = "rising",
        selector: reg.TriggerSelector | str | int = "acquisition_start",
        enabled: bool = True,
    ) -> None:
        """Configure the hardware or software trigger.

        Writes the trigger selector, source, activation, and mode registers
        in a single call. After this, the camera waits for a trigger before
        each frame (or acquisition start, depending on *selector*).

        Parameters
        ----------
        source : reg.TriggerSource, str, or int, optional
            Trigger source. Accepted strings (case-insensitive):
            ``"external"`` -- BNC connector (default),
            ``"software"`` -- :meth:`software_trigger`. Also accepts the
            :class:`reg.TriggerSource` enum directly or its integer value.
        activation : reg.TriggerActivation, str, or int, optional
            Edge or level that fires the trigger. Accepted strings:
            ``"rising"`` (default), ``"falling"``, ``"any"``. Also accepts
            :class:`reg.TriggerActivation` directly or its integer value.
            ``"level_high"`` and ``"level_low"`` are available as enum
            members but have no alias string -- pass the enum or integer.
        selector : reg.TriggerSelector, str, or int, optional
            Which camera event the trigger controls. Accepted strings:
            ``"acquisition_start"`` (default), ``"flagging"``,
            ``"gating"``. Also accepts :class:`reg.TriggerSelector`
            directly or its integer value.
        enabled : bool, optional
            ``True`` (default) to enable trigger mode; ``False`` to disable
            it (free-running).

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *source*, *activation*, or *selector* is an unrecognised
            string.
        """
        self._check_connected()
        self._gvcp.write_reg(
            reg.REG_TRIGGER_SELECTOR, int(_resolve_enum(selector, reg.TriggerSelector))
        )
        self._gvcp.write_reg(reg.REG_TRIGGER_SOURCE, int(_resolve_enum(source, reg.TriggerSource)))
        self._gvcp.write_reg(
            reg.REG_TRIGGER_ACTIVATION, int(_resolve_enum(activation, reg.TriggerActivation))
        )
        self._gvcp.write_reg(
            reg.REG_TRIGGER_MODE, int(reg.TriggerMode.ON if enabled else reg.TriggerMode.OFF)
        )

    def software_trigger(self) -> None:
        """Send a software trigger pulse to the camera.

        Writes ``1`` to ``REG_TRIGGER_SOFTWARE``. Has effect only when
        trigger mode is enabled and the source is set to ``"software"``
        (see :meth:`configure_trigger`).

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_TRIGGER_SOFTWARE, 1)

    # ==========================================================
    # Image Processing
    # ==========================================================

    def nuc(
        self,
        mode: str | reg.ImageCorrectionMode = "black_body",
        blackbody_temp: float | None = None,
        timeout: float = 60.0,
    ) -> None:
        """Perform Non-Uniformity Correction (NUC).

        Writes the correction mode and (optionally) the external blackbody
        temperature, then triggers the NUC sequence and polls
        ``REG_DEVICE_NOT_READY`` once per second until the camera reports
        ready.  Many registers are locked by the camera during this time,
        and temporary ``BUSY`` or ``GENERIC_ERROR`` GVCP replies while
        polling are treated as not ready yet.

        Parameters
        ----------
        mode : str or reg.ImageCorrectionMode, optional
            Correction algorithm.  Accepted strings (case-insensitive):
            ``"black_body"`` (default) or ``"icu"``.  Also accepts the
            :class:`reg.ImageCorrectionMode` enum directly.
        blackbody_temp : float or None, optional
            External blackbody reference temperature in degrees Celsius.
            Used only in ``"black_body"`` mode.  When ``None`` (default)
            the register is not written and the camera uses whatever value
            was previously programmed.
        timeout : float, optional
            Maximum seconds to wait for the NUC to finish.  Default 60.0.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If a GVCP command fails with a non-busy status or times out.
        TimeoutError
            If the NUC sequence does not complete within *timeout* seconds.
        """
        self._check_connected()
        m = _resolve_enum(mode, reg.ImageCorrectionMode)
        self._gvcp.write_reg(reg.REG_IMAGE_CORRECTION_MODE, int(m))
        if blackbody_temp is not None:
            self._gvcp.write_float(reg.REG_EXTERNAL_BLACKBODY_TEMP, blackbody_temp)
        self._gvcp.write_reg(reg.REG_IMAGE_CORRECTION, 1)

        deadline = time.monotonic() + timeout
        last_err: GVCPError | None = None
        while True:
            try:
                not_ready = self._gvcp.read_reg(reg.REG_DEVICE_NOT_READY)
            except GVCPError as e:
                if e.status not in _GVCP_BUSY_STATUSES:
                    raise
                last_err = e
            else:
                last_err = None
                if not not_ready:
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"NUC did not complete within {timeout:.0f}s"
                if last_err is not None:
                    raise TimeoutError(msg) from last_err
                raise TimeoutError(msg)
            time.sleep(min(1.0, remaining))

    # ==========================================================
    # Diagnostics
    # ==========================================================

    def sensor_temperature(self, location: str | reg.TemperatureLocation = "sensor") -> float:
        """Read the temperature at a specific camera location.

        Writes the selector register then reads the float result register.
        For a snapshot of all locations at once, use :meth:`diagnostics`.

        Parameters
        ----------
        location : str or reg.TemperatureLocation, optional
            Sensor location identifier.  Accepted strings (case-insensitive):
            ``"sensor"``, ``"mainboard"``, ``"internal_lens"``,
            ``"external_lens"``, ``"icu"``, ``"filter_wheel"``,
            ``"compressor"``, ``"cold_finger"``, ``"spare"``,
            ``"external_thermistor"``, ``"processing_fpga"``,
            ``"output_fpga"``, ``"storage_fpga"``.  Defaults to
            ``"sensor"``.  Also accepts the :class:`reg.TemperatureLocation`
            enum or its integer value.

        Returns
        -------
        float
            Temperature in degrees Celsius.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *location* is not a recognised string.
        """
        self._check_connected()
        loc = _resolve_enum(location, reg.TemperatureLocation)
        self._gvcp.write_reg(reg.REG_DEVICE_TEMPERATURE_SELECTOR, int(loc))
        return self._gvcp.read_float(reg.REG_DEVICE_TEMPERATURE_READOUT)

    def diagnostics(self) -> dict:
        """Read all diagnostic sensors in one call.

        Iterates over every entry in :class:`reg.TemperatureLocation`,
        :class:`reg.VoltageLocation`, and :class:`reg.CurrentLocation`,
        writing each selector register and reading the corresponding float
        register.  Sensors that the camera rejects with a
        :class:`GVCPError` (unsupported on this model) are stored as
        ``None``.  The call issues roughly 40 register reads and typically
        completes within a few hundred milliseconds.

        Returns
        -------
        dict
            A dict with the following keys:

            ``"temperatures"`` (dict[str, float or None])
                Keyed by lowercase :class:`reg.TemperatureLocation` member
                names (e.g. ``"sensor"``, ``"compressor"``,
                ``"cold_finger"``, ``"processing_fpga"``).  Values in
                degrees Celsius; ``None`` if the location is not supported
                by this camera model.
            ``"voltages"`` (dict[str, float or None])
                Keyed by lowercase :class:`reg.VoltageLocation` member
                names (e.g. ``"cooler"``, ``"supply_24v"``).  Values in
                volts; ``None`` if unsupported.
            ``"currents"`` (dict[str, float or None])
                Keyed by lowercase :class:`reg.CurrentLocation` member
                names (e.g. ``"cooler"``, ``"supply_24v"``).  Values in
                amps; ``None`` if unsupported.
            ``"device_running_s"`` (int)
                Total device uptime in seconds.
            ``"cooler_running_s"`` (int)
                Total cooler uptime in seconds.
            ``"power_on_cycles"`` (int)
                Number of times the device has been powered on.
            ``"cooler_power_on_cycles"`` (int)
                Number of times the cooler has been powered on.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> d = cam.diagnostics()
        >>> print(d["temperatures"]["sensor"])
        -196.3
        >>> print(d["voltages"]["cooler"])
        4.85
        >>> print(d["device_running_s"] / 3600, "hours")
        12.4 hours
        """
        self._check_connected()

        temps = {}
        for loc in reg.TemperatureLocation:
            try:
                self._gvcp.write_reg(reg.REG_DEVICE_TEMPERATURE_SELECTOR, int(loc))
                value = self._gvcp.read_float(reg.REG_DEVICE_TEMPERATURE_READOUT)
                # An unsupported location is reported as the ADC-floor sentinel
                # rather than a GVCPError; map it to the documented None (#16).
                # Mainboard, marked not implemented in the TS-IR GenICam XML,
                # reads exactly 0.0 instead (#20).
                if value == 0.0 or abs(value - _TEMPERATURE_UNSUPPORTED_SENTINEL) < 1e-4:
                    value = None
                temps[loc.name.lower()] = value
            except GVCPError:
                temps[loc.name.lower()] = None

        voltages = {}
        for src in reg.VoltageLocation:
            try:
                self._gvcp.write_reg(reg.REG_DEVICE_VOLTAGE_SELECTOR, int(src))
                voltages[src.name.lower()] = self._gvcp.read_float(reg.REG_DEVICE_VOLTAGE_READOUT)
            except GVCPError:
                voltages[src.name.lower()] = None

        currents = {}
        for src in reg.CurrentLocation:
            try:
                self._gvcp.write_reg(reg.REG_DEVICE_CURRENT_SELECTOR, int(src))
                currents[src.name.lower()] = self._gvcp.read_float(reg.REG_DEVICE_CURRENT_READOUT)
            except GVCPError:
                currents[src.name.lower()] = None

        return {
            "temperatures": temps,
            "voltages": voltages,
            "currents": currents,
            "device_running_s": self._gvcp.read_reg(reg.REG_DEVICE_RUNNING_TIME),
            "cooler_running_s": self._gvcp.read_reg(reg.REG_DEVICE_COOLER_RUNNING_TIME),
            "power_on_cycles": self._gvcp.read_reg(reg.REG_DEVICE_POWER_ON_CYCLES),
            "cooler_power_on_cycles": self._gvcp.read_reg(reg.REG_DEVICE_COOLER_POWER_ON_CYCLES),
        }

    # ==========================================================
    # Device Management
    # ==========================================================

    @property
    def power_state(self) -> reg.DevicePowerState:
        """Current device power state (read-only).

        Reads ``REG_DEVICE_POWER_STATE``: ``STANDBY`` (cooler off), ``ON``
        (cooler on, operational), or ``IN_TRANSITION``. Set it with
        :meth:`standby` / :meth:`power_on`.

        Returns
        -------
        DevicePowerState
            The current power state.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        return reg.DevicePowerState(self._gvcp.read_reg(reg.REG_DEVICE_POWER_STATE))

    def standby(self) -> None:
        """Put the camera into standby (spins the Stirling cooler down).

        Commands ``REG_DEVICE_POWER_STATE_SETPOINT`` to ``STANDBY``. The GVCP
        connection stays open (this is not a reset), so :meth:`power_on` brings
        it back. No-op if already in standby.

        Standby is the way to quiet the camera and cut power during genuine idle
        periods without unplugging it. Coolers have a finite cycle life (the
        camera counts them; see :meth:`diagnostics`
        ``cooler_power_on_cycles``), so use it for real idle time, not rapid
        cycling.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        if self.power_state == reg.DevicePowerState.STANDBY:
            return
        self._gvcp.write_reg(reg.REG_DEVICE_POWER_STATE_SETPOINT, int(reg.DevicePowerState.STANDBY))

    def power_on(self, wait: bool = True, timeout: float = 600.0) -> None:
        """Bring the camera out of standby (spins the cooler back up).

        Commands ``REG_DEVICE_POWER_STATE_SETPOINT`` to ``ON`` (a no-op if
        already on) and, when *wait* is ``True``, blocks in
        :meth:`wait_until_ready` until the detector has re-cooled. Coming out of
        standby the detector must cool for several minutes before it is usable,
        so *timeout* is the cooling budget; raise it if the default is not enough.

        Parameters
        ----------
        wait : bool, optional
            Block in :meth:`wait_until_ready` until the camera is ready.
            Default ``True``.
        timeout : float, optional
            Seconds to wait for the detector to re-cool, passed as
            :meth:`wait_until_ready`'s ``cooling_timeout``. Default ``600.0``.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        TimeoutError
            If *wait* is ``True`` and the camera is not ready within *timeout*.
        """
        self._check_connected()
        if self.power_state != reg.DevicePowerState.ON:
            self._gvcp.write_reg(reg.REG_DEVICE_POWER_STATE_SETPOINT, int(reg.DevicePowerState.ON))
        if wait:
            self.wait_until_ready(cooling_timeout=timeout)

    def reset(self) -> None:
        """Issue a device reset (firmware reboot) and disconnect.

        Writes the ``REG_DEVICE_RESET`` command register. The camera reboots and
        the GVCP control channel is torn down, so this marks the :class:`Camera`
        disconnected; call :meth:`connect` again once the camera has rebooted
        (and re-cooled) to resume. The reboot can bring the camera up on a new
        (link-local) IP, so the cached address is cleared and the next
        :meth:`connect` re-discovers the camera. For routine idling prefer
        :meth:`standby`/:meth:`power_on`, which keep the connection and are
        gentler on the cooler.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        # The reboot drops GVCP mid-write, so the command itself may error.
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_DEVICE_RESET, 1)
        self.disconnect()
        # The camera may reboot onto a different link-local IP; forget the cached
        # address so the next connect() re-discovers it instead of chasing the
        # old (now dead) one.
        self._camera_ip = None

    def save_config(self) -> None:
        """Save the current configuration to camera non-volatile memory.

        Writes ``1`` to ``REG_SAVE_CONFIGURATION``.  The camera persists
        all writable registers (integration time, resolution, frame rate,
        trigger settings, etc.) so they are restored on next power-on.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_SAVE_CONFIGURATION, 1)

    def sync_time(self) -> None:
        """Synchronise the camera clock to the host system time (UTC).

        Reads the current UTC time from the host and writes the integer
        POSIX timestamp to ``REG_POSIX_TIME``.  Whole seconds only, so the
        camera clock lands within about 1 s of host time.  The
        :attr:`posix_time` setter is no finer: it truncates to whole
        seconds too, and ``REG_SUB_SECOND_TIME`` is read-only, so the
        driver cannot align the camera sub-second counter to the host.
        Differences between frame timestamps are unaffected by this and
        stay exact.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        import datetime

        self._check_connected()
        now = datetime.datetime.now(datetime.timezone.utc)
        self._gvcp.write_reg(reg.REG_POSIX_TIME, int(now.timestamp()))

    @property
    def posix_time(self) -> datetime.datetime:
        """Camera wall-clock time as a timezone-aware UTC datetime.

        Reads ``REG_POSIX_TIME`` (whole seconds) and ``REG_SUB_SECOND_TIME``
        (100-nanosecond ticks) from the camera and combines them into a
        :class:`datetime.datetime` with microsecond resolution.

        Returns
        -------
        datetime.datetime
            Timezone-aware datetime in UTC with microsecond precision.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        seconds = self._gvcp.read_reg(reg.REG_POSIX_TIME)
        sub_100ns = self._gvcp.read_reg(reg.REG_SUB_SECOND_TIME)
        microseconds = sub_100ns // 10  # 100ns ticks -> microseconds
        return datetime.datetime.fromtimestamp(seconds, tz=datetime.timezone.utc).replace(
            microsecond=microseconds
        )

    @posix_time.setter
    def posix_time(self, dt: datetime.datetime | float | int) -> None:
        """Set the camera clock from a datetime object or POSIX timestamp.

        Parameters
        ----------
        dt : datetime.datetime or float or int
            When *dt* has a ``timestamp()`` method (i.e. is a
            :class:`datetime.datetime`), its integer POSIX timestamp is
            written to ``REG_POSIX_TIME``.  Otherwise the value itself is
            cast to ``int`` and written directly (interpreted as seconds
            since the Unix epoch).  Sub-second precision is truncated.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        if hasattr(dt, "timestamp"):
            self._gvcp.write_reg(reg.REG_POSIX_TIME, int(dt.timestamp()))
        else:
            self._gvcp.write_reg(reg.REG_POSIX_TIME, int(dt))

    @property
    def gev_timestamp_ns(self) -> int:
        """GigE Vision free-running timestamp in nanoseconds (read-only).

        Latches the camera's GigE Vision internal counter by writing
        ``2`` to ``REG_GEV_TIMESTAMP_CONTROL``, then reads the 64-bit
        tick value from the high and low word registers and the tick
        frequency.  The tick count is scaled to nanoseconds as
        ``ticks * 1_000_000_000 / freq``.  If the camera reports a
        frequency of zero the raw tick count is returned unchanged.

        This timestamp is independent of wall-clock time; use
        :attr:`posix_time` or :meth:`sync_time` for UTC-anchored time.

        Returns
        -------
        int
            Elapsed time since the camera was powered on, in nanoseconds.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        # Latch timestamp
        self._gvcp.write_reg(reg.REG_GEV_TIMESTAMP_CONTROL, 2)

        tick_hi = self._gvcp.read_reg(reg.REG_GEV_TIMESTAMP_VALUE_HIGH)
        tick_lo = self._gvcp.read_reg(reg.REG_GEV_TIMESTAMP_VALUE_LOW)
        ticks = (tick_hi << 32) | tick_lo

        freq_hi = self._gvcp.read_reg(reg.REG_GEV_TIMESTAMP_TICK_FREQ_HIGH)
        freq_lo = self._gvcp.read_reg(reg.REG_GEV_TIMESTAMP_TICK_FREQ_LOW)
        freq = (freq_hi << 32) | freq_lo

        if freq == 0:
            return ticks
        return int(ticks * 1_000_000_000 / freq)

    # ==========================================================
    # Calibration
    # ==========================================================

    @property
    def calibration_names(self) -> dict[int, str]:
        """Manual name mapping ``{collection_index: name}`` for calibration collections.

        Provides human-readable labels that appear in the output of
        :meth:`calibration_collections`, :meth:`calibration_load`, and
        :meth:`calibration_active` without requiring the USB calibration
        data directory.  A connection to the camera is not needed to set
        this mapping.

        Returns
        -------
        dict[int, str]
            Current ``{index: name}`` mapping (empty by default).

        See Also
        --------
        load_calibration_info : Load lens/temperature metadata from the
            calibration data directory on USB.
        """
        return self._calibration_names

    @calibration_names.setter
    def calibration_names(self, names: dict[int, str]) -> None:
        """Set the manual name mapping for calibration collections.

        Parameters
        ----------
        names : dict[int, str]
            Mapping of collection index (0-based) to a human-readable name
            string.  For example ``{0: "MW 50mm FW1", 3: "Microscope FW2"}``.
        """
        self._calibration_names = names

    def load_calibration_info(self, path: str) -> None:
        """Load calibration metadata from the USB calibration data directory.

        Parses ``.tsco`` filenames and exposure-time text files to build a
        mapping from camera collection indices to lens names, filter-wheel
        positions, and calibrated temperature ranges.  A camera connection
        is not required -- the method reads only local files.  When
        connected, indices are resolved immediately; when called before
        :meth:`connect`, the raw file data is stored and matched on
        connection.

        After this call, :meth:`calibration_collections` will include
        ``"lens"``, ``"fw_position"``, and ``"temp_range"`` fields where
        available, and :meth:`calibration_load` supports the
        ``lens=`` / ``temp=`` selection path.

        Directory layout expected
        -------------------------
        ``<path>/``
            One or more ``.tsco`` files whose names encode the sensor
            serial number, EL identifier, filter-wheel position (FW),
            and a POSIX timestamp.  Two filename formats are supported:

            * Old: ``TEL08050_<POSIX>_ELxxxxx_MFxxxxx_FWn_IMn_SWDn.tsco``
            * New: ``TEL08050_ELxxxxx_MFxxxxx_FWn_IMn_SWDn_<POSIX>.tsco``

        ``<path>/estimated_ExposureTimes/``
            Optional sub-directory of ``.txt`` files.  Each file contains
            a header line with the lens name (``lens "MW 50mm"``) and the
            filter-wheel position (``filter wheel position #N``), followed
            by semicolon-delimited temperature/exposure rows.  The first
            column of the first and last data rows gives ``temp_min`` and
            ``temp_max`` for the collection.

        Naming normalisation
        --------------------
        Exposure-time filenames may use ``ELSN`` as the element prefix
        (e.g. ``ELSN08887``) whereas ``.tsco`` files use ``EL08887``.
        This method strips the ``SN`` suffix (``ELSN`` -> ``EL``) before
        matching.  Filter-wheel positions in exposure-time files are
        1-indexed (``FW1`` -- ``FW4``) while ``.tsco`` files are
        0-indexed (``FW0`` -- ``FW3``); the method subtracts 1 from the
        exposure-time value before comparing.

        Parameters
        ----------
        path : str
            Absolute or relative path to the calibration data directory
            (e.g. ``"TEL-8050 Calibration Data/"``).

        Raises
        ------
        FileNotFoundError
            If *path* does not exist or is not a directory.

        Examples
        --------
        Load info before connecting (stored and matched on connection):

        >>> cam.load_calibration_info("/media/usb/TEL-8050 Calibration Data")
        >>> cam.connect("192.168.100.10")
        >>> cam.calibration_load(lens="50mm", temp=25)

        Load info after connecting (indices resolved immediately):

        >>> cam.connect("192.168.100.10")
        >>> cam.load_calibration_info("/media/usb/TEL-8050 Calibration Data")
        >>> cols = cam.calibration_collections()
        >>> for c in cols:
        ...     print(c["index"], c.get("lens"), c.get("temp_range"))
        """
        path = os.path.normpath(path)
        if not os.path.isdir(path):
            raise FileNotFoundError(f"Calibration directory not found: {path}")

        # --- Step 1: Parse .tsco filenames to build POSIX -> file info map ---
        # Two filename formats:
        #   Old: TEL08050_TIMESTAMP_ELXXXXX_MFXXXXX_FWn_IMn_SWDn.tsco
        #   New: TEL08050_ELXXXXX_MFXXXXX_FWn_IMn_SWDn_TIMESTAMP.tsco
        tsco_by_posix: dict[int, dict] = {}
        tsco_by_key: dict[str, dict] = {}

        for fname in os.listdir(path):
            if not fname.lower().endswith(".tsco"):
                continue

            parts = fname[:-5].split("_")  # strip .tsco, split on _
            if len(parts) < 6:
                continue

            # Detect format by checking if parts[1] is a pure digit timestamp
            if parts[1].isdigit() and len(parts[1]) >= 9:
                # Old format: TEL08050_TIMESTAMP_EL_MF_FW_IM_SWD
                posix_ts = int(parts[1])
                remaining = parts[2:]
            elif parts[-1].isdigit() and len(parts[-1]) >= 9:
                # New format: TEL08050_EL_MF_FW_IM_SWD_TIMESTAMP
                posix_ts = int(parts[-1])
                remaining = parts[1:-1]
            else:
                continue

            # Extract EL, MF, FW from remaining parts
            info = {"posix": posix_ts, "filename": fname}
            for p in remaining:
                if p.upper().startswith("EL"):
                    info["el"] = p
                elif p.upper().startswith("MF"):
                    info["mf"] = p
                elif p.upper().startswith("FW"):
                    info["fw"] = p
                    with suppress(ValueError):
                        info["fw_pos"] = int(p[2:])
                elif p.upper().startswith("IM"):
                    info["im"] = p
                elif p.upper().startswith("SWD"):
                    info["swd"] = p

            tsco_by_posix[posix_ts] = info

            # Build a lookup key from EL + FW for matching with exposure files
            el = info.get("el", "")
            fw = info.get("fw", "")
            key = f"{el}_{fw}".upper()
            tsco_by_key.setdefault(key, []).append(info)

        # --- Step 2: Parse estimated_ExposureTimes/*.txt for lens + temp + curves ---
        et_dir = os.path.join(path, "estimated_ExposureTimes")
        lens_info: dict[str, dict] = {}
        lens_info_by_el_fw: dict[tuple[str, str], dict] = {}

        if os.path.isdir(et_dir):
            for fname in sorted(os.listdir(et_dir)):
                if not fname.endswith(".txt"):
                    continue
                fpath = os.path.join(et_dir, fname)
                with open(fpath, encoding="utf-8", errors="replace") as f:
                    header = f.readline()

                    # Extract lens name: lens "MW 50mm"
                    m = re.search(r'lens "([^"]+)"', header)
                    lens_name = m.group(1) if m else None

                    # Extract FW position: filter wheel position #1
                    m = re.search(r"filter wheel position #(\d+)", header)
                    fw_pos = int(m.group(1)) if m else None

                    # Parse semicolon-delimited data rows:
                    # 4-column USB format: temp_c;t10_us;t50_us;t90_us
                    # 2-column mocks: temp_c;exposure_us (keeps temp_range only)
                    lines = [line for line in f if not line.startswith("%") and line.strip()]
                    temp_vals: list[float] = []
                    curve_rows: list[tuple[float, float, float, float]] = []
                    for line in lines:
                        cols = [c.strip() for c in line.split(";")]
                        try:
                            temp_c = float(cols[0])
                        except (ValueError, IndexError):
                            continue
                        temp_vals.append(temp_c)
                        if len(cols) >= 4:
                            with suppress(ValueError):
                                curve_rows.append(
                                    (temp_c, float(cols[1]), float(cols[2]), float(cols[3]))
                                )

                    temp_min = min(temp_vals) if temp_vals else None
                    temp_max = max(temp_vals) if temp_vals else None
                    exposure_curve: dict[str, np.ndarray] | None = None
                    if curve_rows:
                        arr = np.asarray(curve_rows, dtype=np.float64)
                        order = np.argsort(arr[:, 0], kind="mergesort")
                        arr = arr[order]
                        exposure_curve = {
                            "temp_c": arr[:, 0],
                            "t10_us": arr[:, 1],
                            "t50_us": arr[:, 2],
                            "t90_us": arr[:, 3],
                        }

                # Extract EL/MF/FW from exposure filename for matching
                # Exposure files use "ELSN08887" while .tsco uses "EL08887"
                eparts = fname[:-4].split("_")
                el_et = ""
                mf_et = ""
                fw_et = ""
                for p in eparts:
                    pu = p.upper()
                    if pu.startswith("ELSN"):
                        el_et = "EL" + p[4:]  # normalize ELSN -> EL
                    elif pu.startswith("EL"):
                        el_et = p
                    elif pu.startswith("MF"):
                        mf_et = p
                    elif pu.startswith("FW"):
                        # Exposure files are 1-indexed (FW1-FW4),
                        # .tsco files are 0-indexed (FW0-FW3)
                        try:
                            fw_num = int(p[2:]) - 1  # convert to 0-indexed
                            fw_et = f"FW{fw_num}"
                        except ValueError:
                            fw_et = p

                record: dict = {
                    "lens": lens_name,
                    "fw_pos": fw_pos,
                    "temp_min": temp_min,
                    "temp_max": temp_max,
                }
                if exposure_curve is not None:
                    record["exposure_curve"] = exposure_curve

                key = f"{el_et}_{mf_et}_{fw_et}".upper() if mf_et else f"{el_et}_{fw_et}".upper()
                lens_info[key] = record
                lens_info_by_el_fw[(el_et.upper(), fw_et.upper())] = record

        # --- Step 3: Merge lens info into tsco records ---
        # Prefer exact (EL, MF, FW) match, falling back to (EL, FW).
        for info in tsco_by_posix.values():
            el = info.get("el", "").upper()
            mf = info.get("mf", "").upper()
            fw = info.get("fw", "").upper()
            li = lens_info.get(f"{el}_{mf}_{fw}") if mf else None
            if li is None:
                li = lens_info_by_el_fw.get((el, fw))
            if li is None:
                continue
            info["lens"] = li["lens"]
            if li["temp_min"] is not None:
                info["temp_range"] = (li["temp_min"], li["temp_max"])
            if "exposure_curve" in li:
                curve = li["exposure_curve"]
                info["exposure_curve"] = curve
                info["exposure_range_us"] = (
                    float(curve["t10_us"].min()),
                    float(curve["t90_us"].max()),
                )

        # --- Step 4: Store file-based info and map to camera indices if connected ---
        self._calibration_file_info = tsco_by_posix
        self._calibration_lens_info = lens_info
        self._calibration_tsco_by_key = tsco_by_key

        if self._connected:
            self._resolve_calibration_info()

        logger.info(
            "Loaded calibration info: %d .tsco files, %d exposure time files from %s",
            len(tsco_by_posix),
            len(lens_info),
            path,
        )

    def _resolve_calibration_info(self) -> None:
        """Map loaded USB calibration files to camera collection indices."""
        if not self._connected:
            return
        if not self._calibration_file_info:
            self._calibration_info = {}
            return

        n_collections = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_COUNT)
        cal_info: dict[int, dict] = {}
        for i in range(n_collections):
            self._gvcp.write_reg(reg.REG_CAL_COLLECTION_SELECTOR, i)
            posix_ts = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_POSIX)
            entry: dict = {"index": i, "posix": posix_ts}

            tsco = self._calibration_file_info.get(posix_ts)
            if tsco:
                entry["lens"] = tsco.get("lens")
                entry["fw_pos"] = tsco.get("fw_pos")
                entry["temp_range"] = tsco.get("temp_range")
                entry["filename"] = tsco.get("filename")
                if "exposure_curve" in tsco:
                    entry["exposure_curve"] = tsco["exposure_curve"]
                if "exposure_range_us" in tsco:
                    entry["exposure_range_us"] = tsco["exposure_range_us"]

            cal_info[i] = entry

        self._calibration_info = cal_info

    def _active_calibration_entry(self) -> dict | None:
        """Return the loaded metadata dict for the active calibration, or None."""
        if not self._calibration_info and not self._calibration_file_info:
            return None
        col_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_POSIX)
        blk_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_BLOCK_POSIX)
        fallback: dict | None = None
        for posix in (col_posix, blk_posix):
            if not posix:
                continue
            candidates = [
                info for info in self._calibration_info.values() if info.get("posix") == posix
            ]
            if posix in self._calibration_file_info:
                candidates.append(self._calibration_file_info[posix])
            for entry in candidates:
                if "exposure_curve" in entry:
                    return entry
                if fallback is None:
                    fallback = entry
        return fallback

    def integration_time_range(self, temp_c: float | None = None) -> tuple[float, float] | None:
        """Return the estimated 10% to 90% well-fill exposure range for the active calibration.

        Uses the ``estimated_ExposureTimes`` curves loaded by
        :meth:`load_calibration_info`.

        Parameters
        ----------
        temp_c : float or None, optional
            Target scene temperature in degrees Celsius. When ``None``
            (default), returns the overall ``(min_t10, max_t90)`` span across
            the active calibration's temperature range. When provided,
            linearly interpolates ``(t10_us, t90_us)`` at *temp_c*.

        Returns
        -------
        tuple of (float, float) or None
            ``(min_us, max_us)`` in microseconds, or ``None`` if no exposure
            curve is loaded for the active calibration.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *temp_c* is non-finite or outside the active calibration's
            calibrated temperature range.
        """
        self._check_connected()
        temp_f: float | None = None
        if temp_c is not None:
            if isinstance(temp_c, bool):
                raise ValueError(f"temp_c must be a finite number, got {temp_c!r}")
            temp_f = float(temp_c)
            if not np.isfinite(temp_f):
                raise ValueError(f"temp_c must be finite, got {temp_c!r}")

        entry = self._active_calibration_entry()
        if entry is None or "exposure_curve" not in entry:
            return None
        curve = entry["exposure_curve"]
        if temp_f is None:
            return (float(curve["t10_us"].min()), float(curve["t90_us"].max()))

        temps = curve["temp_c"]
        t_min, t_max = float(temps[0]), float(temps[-1])
        if not (t_min <= temp_f <= t_max):
            raise ValueError(
                f"temp_c={temp_f:g} C is outside the active calibration's "
                f"temperature range [{t_min:g}, {t_max:g}] C."
            )
        t10 = float(np.interp(temp_f, temps, curve["t10_us"]))
        t90 = float(np.interp(temp_f, temps, curve["t90_us"]))
        return (t10, t90)

    def recommended_integration_time(self, temp_c: float, well_fill: int = 50) -> float | None:
        """Return the estimated exposure time in microseconds for a target temperature.

        Linearly interpolates the active calibration's USB exposure curve loaded
        by :meth:`load_calibration_info`.

        Parameters
        ----------
        temp_c : float
            Target scene temperature in degrees Celsius. Must lie within the
            active calibration's temperature range.
        well_fill : int, optional
            Target detector well fill percentage: ``10``, ``50`` (default), or
            ``90``.

        Returns
        -------
        float or None
            Estimated integration time in microseconds, or ``None`` if no
            exposure curve is loaded for the active calibration.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *well_fill* is not one of ``(10, 50, 90)``, or if *temp_c* is
            non-finite or outside the active calibration's temperature range.
        """
        self._check_connected()
        if (
            isinstance(well_fill, bool)
            or not isinstance(well_fill, (int, np.integer))
            or int(well_fill) not in (10, 50, 90)
        ):
            raise ValueError(f"well_fill must be 10, 50, or 90, got {well_fill!r}")
        if isinstance(temp_c, bool):
            raise ValueError(f"temp_c must be a finite number, got {temp_c!r}")
        temp_f = float(temp_c)
        if not np.isfinite(temp_f):
            raise ValueError(f"temp_c must be finite, got {temp_c!r}")

        entry = self._active_calibration_entry()
        if entry is None or "exposure_curve" not in entry:
            return None
        curve = entry["exposure_curve"]
        temps = curve["temp_c"]
        t_min, t_max = float(temps[0]), float(temps[-1])
        if not (t_min <= temp_f <= t_max):
            raise ValueError(
                f"temp_c={temp_f:g} C is outside the active calibration's "
                f"temperature range [{t_min:g}, {t_max:g}] C."
            )
        return float(np.interp(temp_f, temps, curve[f"t{int(well_fill)}_us"]))

    def max_unsaturated_integration_time(
        self,
        start_us: float | None = None,
        stop_us: float | None = None,
        step_us: float = 5.0,
        max_bad_fraction: float = 0.0,
        n_frames: int = 5,
        margin_us: float = 0.0,
        *,
        settle_s: float = 1.0,
        apply: bool = True,
        timeout: float = 30.0,
    ) -> tuple[float, list[IntegrationProbeStep]]:
        """Find the longest integration time without saturated pixels.

        Uses exponential bracketing followed by bisection over the live scene
        to locate the longest integration time whose high-side saturation
        fraction (``SATURATED``, ``OVER_CAL_RANGE``, ``DIGITAL_SAT_HIGH``) stays
        at or below *max_bad_fraction*. Requires a calibrated mode (``NUC``,
        ``RT``, ``IBR``, or ``IBI``) because RAW modes do not emit Telops
        special pixel tags.

        Parameters
        ----------
        start_us : float or None, optional
            Lower-bound and initial probe integration time in microseconds.
            When ``None`` (default), starts from the active calibration's
            minimum well-fill time (if USB calibration info is loaded) or the
            current :attr:`integration_time`, and brackets downward if already
            saturated. When given explicitly and already saturated, raises
            ``RuntimeError`` immediately.
        stop_us : float or None, optional
            Upper cap on integration time in microseconds. When ``None``
            (default), caps at the active calibration's maximum well-fill time
            if loaded, otherwise ``0.95 * 1e6 / frame_rate`` (or ``20000.0``
            us if frame rate is zero).
        step_us : float, optional
            Bisection stopping resolution in microseconds. The returned
            integration time is rounded down to a multiple of *step_us*
            (clamped to the lower bound). Default ``5.0``.
        max_bad_fraction : float, optional
            Maximum allowed fraction of usable pixels with saturation or
            out-of-range tags, in ``[0.0, 1.0]``. Default ``0.0``.
        n_frames : int, optional
            Number of raw frames captured per probe step; the worst frame
            determines the step result. Default ``5``.
        margin_us : float, optional
            Safety margin in microseconds subtracted from the found clean
            integration time before rounding down (clamped to the lower
            bound). For long runs where the scene or specimen warms up over
            time, setting a positive margin (for example ``10.0`` us) is
            recommended to avoid saturation later in the measurement.
            Default ``0.0``.
        settle_s : float, optional
            Minimum settling time in seconds enforced between every write to
            :attr:`integration_time` and after each write before grabbing
            frames. Default ``1.0``.
        apply : bool, optional
            If ``True`` (default), leave the camera at the chosen integration
            time (restoring :attr:`frame_rate` if any higher probe clamped it).
            If ``False``, restore the original integration time, frame rate,
            and AEC mode.
        timeout : float, optional
            Per-probe frame acquisition timeout in seconds. Default ``30.0``.

        Returns
        -------
        tuple of (float, list of IntegrationProbeStep)
            ``(integration_time_us, steps)`` with the chosen integration time
            and the ordered list of evaluated probe steps.

        Raises
        ------
        RuntimeError
            If the camera is not connected, no unsaturated integration time is
            found, the best unsaturated step still exceeds *max_bad_fraction*
            due to low-side out-of-range pixels, or frame acquisition times
            out. Original camera settings are restored on any failure.
        ValueError
            If the camera is in a RAW calibration mode or any parameter is
            invalid.
        """
        self._check_connected()

        start_f = (
            _validate_probe_float("start_us", start_us, min_value=0.0, strict_min=True)
            if start_us is not None
            else None
        )
        stop_f = (
            _validate_probe_float("stop_us", stop_us, min_value=0.0, strict_min=True)
            if stop_us is not None
            else None
        )
        if start_f is not None and stop_f is not None and start_f > stop_f:
            raise ValueError(f"start_us ({start_f:g}) must be <= stop_us ({stop_f:g})")
        step_f = _validate_probe_float("step_us", step_us, min_value=0.0, strict_min=True)
        max_bad_f = _validate_probe_float(
            "max_bad_fraction", max_bad_fraction, min_value=0.0, max_value=1.0
        )
        if (
            isinstance(n_frames, bool)
            or not isinstance(n_frames, (int, np.integer))
            or int(n_frames) < 1
        ):
            raise ValueError(f"n_frames must be an integer >= 1, got {n_frames!r}")
        n_frames_int = int(n_frames)
        margin_f = _validate_probe_float("margin_us", margin_us, min_value=0.0)
        settle_f = _validate_probe_float("settle_s", settle_s, min_value=0.0)
        timeout_f = _validate_probe_float("timeout", timeout, min_value=0.0, strict_min=True)

        cal_mode = self.calibration_mode
        if int(cal_mode) not in _CALIBRATED_HEADER_MODES:
            raise ValueError(
                f"max_unsaturated_integration_time() requires a calibrated mode "
                f"(NUC, RT, IBR, or IBI), got {cal_mode.name}. RAW modes do not "
                f"emit Telops special pixel tags (>= {SPECIAL_PIXEL_MIN})."
            )

        orig_us = self.integration_time
        orig_fps = self.frame_rate
        orig_aec = self.integration_time_auto
        cal_range = self.integration_time_range()

        if stop_f is not None:
            upper_cap = stop_f
        elif cal_range is not None:
            upper_cap = cal_range[1]
        elif orig_fps > 0.0:
            upper_cap = 0.95 * 1e6 / orig_fps
        else:
            upper_cap = 20000.0

        if start_f is not None:
            lo_bound = start_f
            t0 = start_f
            if stop_f is None and upper_cap < start_f:
                upper_cap = start_f
        else:
            lo_candidates = [1.0]
            if orig_us > 0.0:
                lo_candidates.append(orig_us)
            if cal_range is not None and cal_range[0] > 0.0:
                lo_candidates.append(cal_range[0])
            lo_bound = min(*lo_candidates, upper_cap)
            t0 = cal_range[0] if cal_range is not None else (orig_us if orig_us > 0.0 else lo_bound)
            t0 = max(lo_bound, min(t0, upper_cap))

        report: list[IntegrationProbeStep] = []
        last_write_t: float | None = None
        last_actual_us: float | None = None
        write_attempted = False

        def _write_us(target_us: float) -> None:
            nonlocal last_write_t, last_actual_us, write_attempted
            if last_write_t is not None and settle_f > 0.0:
                elapsed = time.monotonic() - last_write_t
                remaining = settle_f - elapsed
                if remaining > 0.0:
                    time.sleep(remaining)
            write_attempted = True
            last_actual_us = None
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    self.integration_time = target_us
            finally:
                last_write_t = time.monotonic()

        def _restore_original(*, swallow_errors: bool) -> None:
            def _run(label: str, fn: Callable[[], None]) -> None:
                if swallow_errors:
                    try:
                        fn()
                    except Exception as exc:
                        logger.warning("Failed to restore %s after probe error: %s", label, exc)
                else:
                    fn()

            if write_attempted and (last_actual_us is None or abs(last_actual_us - orig_us) > 1e-6):
                _run("integration_time", lambda: _write_us(orig_us))
            if orig_fps > 0.0:

                def _restore_fps() -> None:
                    if abs(self.frame_rate - orig_fps) > 1e-3:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore", UserWarning)
                            self.frame_rate = orig_fps

                _run("frame_rate", _restore_fps)
            if orig_aec != reg.ExposureAuto.OFF:
                _run(
                    "integration_time_auto",
                    lambda: setattr(self, "integration_time_auto", orig_aec),
                )

        def _probe(t_req: float) -> IntegrationProbeStep | None:
            nonlocal last_actual_us
            try:
                _write_us(t_req)
            except GVCPError:
                return None
            actual_us = self.integration_time
            last_actual_us = actual_us
            if settle_f > 0.0:
                time.sleep(settle_f)
            raw_frames = self._acquire_raw(n_frames_int, timeout=timeout_f)
            if raw_frames is None or len(raw_frames) == 0:
                raise RuntimeError(
                    f"No frames received within {timeout_f:g} s while probing "
                    f"integration_time={actual_us:g} us."
                )

            worst_key: tuple[bool, bool, float, float, int] | None = None
            worst_counts: dict[SpecialPixel, int] = {}
            worst_high_frac = 0.0
            worst_combined_frac = 0.0
            worst_max = 0
            for idx in range(raw_frames.shape[0]):
                frame = raw_frames[idx]
                pixels = frame[self.HEADER_ROWS :, :]
                n_pixels = pixels.size
                if n_pixels <= 0:
                    raise RuntimeError("Received empty frame during integration time probe.")
                counts = special_pixel_counts(frame, has_header=True, header_rows=self.HEADER_ROWS)
                high_frac = sum(counts.get(t, 0) for t in _HIGH_SIDE_TAGS) / n_pixels
                combined_frac = (
                    sum(counts.get(t, 0) for t in (*_HIGH_SIDE_TAGS, *_LOW_SIDE_TAGS)) / n_pixels
                )
                max_count = int(pixels.max())
                key = (
                    high_frac > max_bad_f,
                    combined_frac > max_bad_f,
                    high_frac,
                    combined_frac,
                    max_count,
                )
                if worst_key is None or key > worst_key:
                    worst_key = key
                    worst_counts = counts
                    worst_high_frac = high_frac
                    worst_combined_frac = combined_frac
                    worst_max = max_count

            step = IntegrationProbeStep(
                integration_time_us=actual_us,
                max_count=worst_max,
                special_pixels=worst_counts,
                bad_fraction=worst_combined_frac,
                saturated=worst_high_frac > max_bad_f,
                n_frames=int(raw_frames.shape[0]),
            )
            report.append(step)
            return step

        restoring = False
        try:
            step0 = _probe(t0)
            if step0 is None:
                raise RuntimeError(f"Camera rejected initial integration_time={t0:g} us.")

            clean_step: IntegrationProbeStep | None = None
            clean_lo: float
            bad_hi: float | None = None

            if step0.saturated:
                if start_f is not None:
                    raise RuntimeError(
                        f"Already saturated at start_us={start_f:g} us "
                        f"(actual {step0.integration_time_us:g} us, "
                        f"bad_fraction={step0.bad_fraction:.4g})."
                    )
                bad_hi = step0.integration_time_us
                t_prev = step0.integration_time_us
                while t_prev > lo_bound + 1e-6:
                    t_next = max(lo_bound, t_prev / 2.0)
                    if t_next >= t_prev - 1e-6:
                        break
                    step = _probe(t_next)
                    if step is None:
                        break
                    if not step.saturated:
                        clean_step = step
                        break
                    if step.integration_time_us >= t_prev - 1e-3:
                        break
                    bad_hi = step.integration_time_us
                    t_prev = step.integration_time_us

                if clean_step is None:
                    raise RuntimeError(
                        f"Scene remains saturated down to minimum probed "
                        f"integration time {bad_hi:g} us."
                    )
                clean_lo = clean_step.integration_time_us
            else:
                clean_step = step0
                clean_lo = step0.integration_time_us
                t_req = clean_lo
                if t0 < upper_cap - 1e-6:
                    while clean_lo < upper_cap - 1e-6:
                        if t_req < step_f:
                            t_next = min(upper_cap, t_req + step_f)
                        else:
                            t_next = min(upper_cap, t_req * 2.0)
                        if t_next <= clean_lo + 1e-6:
                            break
                        step = _probe(t_next)
                        if step is None:
                            bad_hi = t_next
                            break
                        if step.saturated:
                            bad_hi = step.integration_time_us
                            break
                        if step.integration_time_us <= clean_lo + 1e-3:
                            if step.integration_time_us > clean_lo:
                                clean_step = step
                                clean_lo = step.integration_time_us
                            break
                        clean_step = step
                        clean_lo = step.integration_time_us
                        t_req = clean_lo
                        if t_next >= upper_cap - 1e-6:
                            break

            if bad_hi is not None:
                while (bad_hi - clean_lo) > step_f:
                    mid = (clean_lo + bad_hi) / 2.0
                    if mid <= clean_lo or mid >= bad_hi:
                        break
                    step = _probe(mid)
                    if step is None:
                        bad_hi = mid
                        continue
                    actual = step.integration_time_us
                    if actual <= clean_lo + 1e-6 or actual >= bad_hi - 1e-6:
                        if not step.saturated and actual > clean_lo and actual < bad_hi - 1e-6:
                            clean_step = step
                            clean_lo = actual
                        break
                    if step.saturated:
                        bad_hi = actual
                    else:
                        clean_step = step
                        clean_lo = actual

            if clean_step.bad_fraction > max_bad_f:
                tag_summary = {k.name: v for k, v in clean_step.special_pixels.items()}
                raise RuntimeError(
                    f"Best unsaturated integration time ({clean_lo:g} us) still has "
                    f"bad_fraction={clean_step.bad_fraction:.4g} > "
                    f"max_bad_fraction={max_bad_f:g} (special_pixels={tag_summary})."
                )

            min_floor = min(lo_bound, clean_lo)
            raw_final = max(min_floor, clean_lo - margin_f)
            snapped = math.floor((raw_final / step_f) + 1e-9) * step_f
            final_us = min(raw_final, max(min_floor, snapped))
            if apply:
                if last_actual_us is None or abs(last_actual_us - final_us) > 1e-6:
                    _write_us(final_us)
                if orig_fps > 0.0 and self.frame_rate < orig_fps - 1e-3:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", UserWarning)
                        self.frame_rate = orig_fps
            else:
                restoring = True
                _restore_original(swallow_errors=False)

            return (final_us, report)
        except BaseException:
            if not restoring:
                _restore_original(swallow_errors=True)
            raise

    def calibration_collections(self) -> list[dict]:
        """List all calibration collections stored on the camera.

        Reads the collection count from ``REG_CAL_COLLECTION_COUNT``, then
        iterates over each index reading its POSIX timestamp, type, and
        block count.  Optional fields are included only when the
        corresponding data is available.

        Returns
        -------
        list of dict
            One dict per collection.  Always-present keys:

            ``"index"`` (int)
                0-based collection index.
            ``"timestamp"`` (datetime.datetime)
                Collection creation time (UTC, timezone-aware).
            ``"posix"`` (int)
                Raw POSIX timestamp of the collection.
            ``"type"`` (str or int)
                Calibration type name from
                :class:`reg.CalibrationCollectionType` (e.g.
                ``"TELOPS_FIXED"``), or the raw integer if unknown.
            ``"blocks"`` (int)
                Number of calibration blocks in this collection.

            Optional keys (present when :meth:`load_calibration_info` was
            called and matched this collection):

            ``"lens"`` (str)
                Human-readable lens name (e.g. ``"MW 50mm"``).
            ``"fw_position"`` (int)
                0-based filter-wheel position.
            ``"temp_range"`` (tuple[float, float])
                ``(temp_min, temp_max)`` in degrees Celsius.
            ``"exposure_range_us"`` (tuple[float, float])
                ``(min_t10_us, max_t90_us)`` estimated 10% to 90% well-fill
                exposure span in microseconds, when a 4-column exposure curve
                was loaded.

            Optional key (present when :attr:`calibration_names` includes
            this index):

            ``"name"`` (str)
                Manually assigned human-readable name.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        import datetime

        n = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_COUNT)
        collections = []

        for i in range(n):
            self._gvcp.write_reg(reg.REG_CAL_COLLECTION_SELECTOR, i)
            posix_ts = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_POSIX)
            cal_type = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_TYPE)
            block_count = self._gvcp.read_reg(reg.REG_CAL_BLOCK_COUNT)

            dt = datetime.datetime.fromtimestamp(posix_ts, tz=datetime.timezone.utc)

            entry = {
                "index": i,
                "timestamp": dt,
                "posix": posix_ts,
                "type": reg.CalibrationCollectionType(cal_type).name
                if cal_type in reg.CalibrationCollectionType.__members__.values()
                else cal_type,
                "blocks": block_count,
            }

            # Add info from load_calibration_info if available
            if i in self._calibration_info:
                ci = self._calibration_info[i]
                if ci.get("lens"):
                    entry["lens"] = ci["lens"]
                if ci.get("fw_pos") is not None:
                    entry["fw_position"] = ci["fw_pos"]
                if ci.get("temp_range"):
                    entry["temp_range"] = ci["temp_range"]
                if ci.get("exposure_range_us"):
                    entry["exposure_range_us"] = ci["exposure_range_us"]

            # Add manual name if set
            if i in self._calibration_names:
                entry["name"] = self._calibration_names[i]

            collections.append(entry)

        return collections

    def _write_reg_retry(self, addr, value, *, attempts=3, delay=1.0):
        """Write a register, retrying a transient :class:`GVCPError`.

        Some camera operations return ``GENERIC_ERROR`` until the camera is
        ready (e.g. loading a calibration block right after a collection load);
        a short retry then succeeds. Re-raises if every attempt fails.
        """
        for i in range(attempts):
            try:
                self._gvcp.write_reg(addr, value)
                return
            except GVCPError:
                if i == attempts - 1:
                    raise
                time.sleep(delay)

    def calibration_load(
        self, index: int | None = None, lens: str | None = None, temp: float | None = None
    ) -> dict:
        """Load a calibration collection and activate its first block.

        Exactly one of ``index`` or ``lens`` must be supplied.  When
        ``lens`` is given, :meth:`load_calibration_info` must have been
        called first so that lens/temperature metadata is available.

        The method writes ``REG_CAL_COLLECTION_SELECTOR`` to select the
        target collection, then compares its POSIX timestamp to the
        currently active POSIX timestamp.  If they match the collection
        is already loaded and no further register writes are performed.
        Otherwise it writes ``REG_CAL_COLLECTION_LOAD``, waits 2 s, then
        loads block 0 via ``REG_CAL_BLOCK_LOAD`` and waits another 2 s.
        A :class:`UserWarning` is emitted if the active POSIX register
        does not match the expected value after loading (the camera may
        still be processing).

        Parameters
        ----------
        index : int or None, optional
            0-based collection index.  Use when you know the exact index.
        lens : str or None, optional
            Lens name substring to search (case-insensitive, e.g.
            ``"50mm"``, ``"microscope"``).  When multiple collections
            match the lens name, the one whose ``temp_range`` contains
            *temp* is preferred; ties are broken by selecting the
            narrowest temperature range.
        temp : float or None, optional
            Target scene temperature in degrees Celsius.  Used together
            with *lens* to select the collection whose calibrated
            temperature range covers this value.  Ignored when *index*
            is specified.

        Returns
        -------
        dict
            Information about the loaded collection.  Always-present keys:

            ``"index"`` (int)
                Collection index that was loaded.
            ``"posix"`` (int)
                POSIX timestamp of the loaded collection.

            Optional keys (present when metadata was available from
            :meth:`load_calibration_info` or :attr:`calibration_names`):

            ``"lens"`` : str, ``"fw_position"`` : int,
            ``"temp_range"`` : tuple[float, float], ``"name"`` : str.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If neither *index* nor *lens* is provided, or if no collection
            matches the *lens* / *temp* criteria.

        Examples
        --------
        Load by explicit index:

        >>> cam.calibration_load(index=4)

        Load by lens and target temperature (requires prior
        :meth:`load_calibration_info` call):

        >>> cam.load_calibration_info("/media/usb/TEL-8050 Calibration Data")
        >>> cam.calibration_load(lens="50mm", temp=25)

        >>> cam.calibration_load(lens="microscope", temp=300)
        """
        self._check_connected()

        if index is not None:
            pass  # use directly
        elif lens is not None:
            if not self._calibration_info:
                raise ValueError(
                    "No calibration info loaded. Call load_calibration_info() "
                    "first, or use index= to specify by collection index."
                )

            # Search for matching lens + temp range
            candidates = []
            lens_lower = lens.lower()
            for idx, ci in self._calibration_info.items():
                ci_lens = ci.get("lens")
                if ci_lens is None:
                    continue
                if lens_lower not in ci_lens.lower():
                    continue

                if temp is not None and ci.get("temp_range"):
                    t_min, t_max = ci["temp_range"]
                    if t_min <= temp <= t_max:
                        candidates.append((idx, ci, t_max - t_min))
                elif temp is None:
                    candidates.append((idx, ci, float("inf")))

            if not candidates:
                # Build helpful error message
                available = []
                for idx, ci in self._calibration_info.items():
                    ci_lens = ci.get("lens", "unknown")
                    tr = ci.get("temp_range")
                    tr_str = f" ({tr[0]:.0f}-{tr[1]:.0f} C)" if tr else ""
                    available.append(f"  [{idx}] {ci_lens}{tr_str}")
                avail_str = "\n".join(available) if available else "  (none)"
                raise ValueError(
                    f"No calibration collection matches lens={lens!r}, "
                    f"temp={temp}.\nAvailable:\n{avail_str}"
                )

            # Prefer narrowest temperature range
            candidates.sort(key=lambda x: x[2])
            index = candidates[0][0]
        else:
            raise ValueError("Specify index= or lens= (with optional temp=)")

        # --- Load the collection (skip if already active) ---
        self._gvcp.write_reg(reg.REG_CAL_COLLECTION_SELECTOR, index)
        target_posix = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_POSIX)
        active_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_POSIX)

        if target_posix == active_posix:
            # Already loaded - skip
            pass
        else:
            self._gvcp.write_reg(reg.REG_CAL_COLLECTION_LOAD, 1)
            time.sleep(2.0)

            self._gvcp.write_reg(reg.REG_CAL_BLOCK_SELECTOR, 0)
            # The block load returns GENERIC_ERROR until the collection finishes
            # loading; retry briefly (issue #14) instead of failing the call.
            self._write_reg_retry(reg.REG_CAL_BLOCK_LOAD, 1)
            time.sleep(2.0)

        # Verify active POSIX matches what we selected
        self._gvcp.write_reg(reg.REG_CAL_COLLECTION_SELECTOR, index)
        expected_posix = self._gvcp.read_reg(reg.REG_CAL_COLLECTION_POSIX)
        active_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_POSIX)
        if active_posix != expected_posix:
            import warnings

            warnings.warn(
                f"Calibration load verification: active POSIX {active_posix} "
                f"!= expected {expected_posix}. The camera may still be "
                f"loading.",
                UserWarning,
                stacklevel=2,
            )

        # Build result info
        result = {"index": index, "posix": expected_posix}

        # Add details from calibration info
        ci = self._calibration_info.get(index, {})
        lens_name = ci.get("lens")
        fw_pos = ci.get("fw_pos")
        temp_range = ci.get("temp_range")

        if lens_name:
            result["lens"] = lens_name
        if fw_pos is not None:
            result["fw_position"] = fw_pos
        if temp_range:
            result["temp_range"] = temp_range
        exposure_range = ci.get("exposure_range_us")
        if exposure_range:
            result["exposure_range_us"] = exposure_range

        # Add manual name if set
        if index in self._calibration_names:
            result["name"] = self._calibration_names[index]

        # Print summary
        desc_parts = []
        if lens_name:
            desc_parts.append(lens_name)
        elif index in self._calibration_names:
            desc_parts.append(self._calibration_names[index])
        else:
            desc_parts.append(f"Collection {index}")
        if fw_pos is not None:
            desc_parts.append(f"FW{fw_pos}")
        if temp_range:
            desc_parts.append(f"({temp_range[0]:.0f}-{temp_range[1]:.0f} C)")

        logger.info("Loaded: %s", " ".join(desc_parts))

        return result

    def calibration_active(self) -> dict:
        """Return information about the currently active calibration.

        Reads the active calibration type, collection POSIX timestamp, and
        block POSIX timestamp from camera registers.  If calibration
        metadata was loaded via :meth:`load_calibration_info`, the result
        is enriched with lens, filter-wheel position, and temperature range.
        If :attr:`calibration_names` contains an entry for the active
        collection index, its name is included as well.

        Returns
        -------
        dict
            Always-present keys:

            ``"type"`` (str or int)
                Calibration type name from
                :class:`reg.CalibrationCollectionType` (e.g.
                ``"TELOPS_FIXED"``), or the raw integer if unknown.
            ``"collection_posix"`` (int)
                POSIX timestamp of the active collection (``0`` if none).
            ``"collection_timestamp"`` (datetime.datetime or None)
                UTC datetime for the active collection, or ``None`` when
                the POSIX value is zero.
            ``"block_posix"`` (int)
                POSIX timestamp of the active block (``0`` if none).
            ``"block_timestamp"`` (datetime.datetime or None)
                UTC datetime for the active block, or ``None`` when the
                POSIX value is zero.

            Optional keys (present when metadata is available):

            ``"index"`` (int)
                Matched collection index.
            ``"lens"`` (str)
                Lens name from :meth:`load_calibration_info`.
            ``"fw_position"`` (int)
                0-based filter-wheel position.
            ``"temp_range"`` (tuple[float, float])
                ``(temp_min, temp_max)`` in degrees Celsius.
            ``"exposure_range_us"`` (tuple[float, float])
                ``(min_t10_us, max_t90_us)`` estimated 10% to 90% well-fill
                exposure span in microseconds, when a 4-column exposure curve
                was loaded.
            ``"name"`` (str)
                Manually assigned name from :attr:`calibration_names`.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        import datetime

        cal_type = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_TYPE)
        col_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_POSIX)
        blk_posix = self._gvcp.read_reg(reg.REG_CAL_ACTIVE_BLOCK_POSIX)

        col_dt = (
            datetime.datetime.fromtimestamp(col_posix, tz=datetime.timezone.utc)
            if col_posix
            else None
        )
        blk_dt = (
            datetime.datetime.fromtimestamp(blk_posix, tz=datetime.timezone.utc)
            if blk_posix
            else None
        )

        result = {
            "type": reg.CalibrationCollectionType(cal_type).name
            if cal_type in reg.CalibrationCollectionType.__members__.values()
            else cal_type,
            "collection_posix": col_posix,
            "collection_timestamp": col_dt,
            "block_posix": blk_posix,
            "block_timestamp": blk_dt,
        }

        # Match active collection to calibration info
        if self._calibration_info:
            for active_posix in (result.get("collection_posix"), result.get("block_posix")):
                if not active_posix:
                    continue
                for idx, info in self._calibration_info.items():
                    if info.get("posix") == active_posix:
                        result["index"] = idx
                        result["lens"] = info.get("lens")
                        result["fw_position"] = info.get("fw_pos")
                        result["temp_range"] = info.get("temp_range")
                        if info.get("exposure_range_us"):
                            result["exposure_range_us"] = info["exposure_range_us"]
                        break
                if "index" in result:
                    break

        # Manual names
        if self._calibration_names:
            idx = result.get("index")
            if idx is not None and idx in self._calibration_names:
                result["name"] = self._calibration_names[idx]

        return result

    # ==========================================================
    # Memory Buffer (16GB onboard)
    # ==========================================================

    def buffer_configure(
        self,
        n_sequences: int = 1,
        duration: float | None = None,
        frames_per_seq: int | None = None,
        pre_moi: int = 0,
        moi_source: str | reg.MemoryBufferMOISource = "software",
    ) -> None:
        """Configure the internal memory buffer for recording.

        The camera has a 16 GB ring buffer that records at full sensor speed
        (up to 3100 fps at full frame), independent of the Ethernet link.
        The buffer is partitioned into fixed-size sequence slots; each slot
        holds exactly *frames_per_seq* frames. The MOI (Moment of Interest)
        trigger marks the transition from pre-trigger to post-trigger frames
        within each slot.

        Specify either *duration* (seconds; the current frame rate is used to
        calculate the frame count) or *frames_per_seq* (exact frame count).
        If neither is given, 100 frames per sequence is used.

        If the buffer is already active or in an incompatible state, the
        method automatically stops acquisition, clears the buffer, and
        re-enables buffer mode before writing the new parameters.

        Parameters
        ----------
        n_sequences : int, optional
            Number of sequence slots to allocate in the buffer.  Default 1.
        duration : float or None, optional
            Recording duration per sequence in seconds.  The frame count is
            derived from the current :attr:`frame_rate`.  Mutually exclusive
            with *frames_per_seq*.
        frames_per_seq : int or None, optional
            Exact number of frames per sequence slot.  Mutually exclusive
            with *duration*.  Defaults to 100 when neither argument is given.
        pre_moi : int, optional
            Number of frames to keep before the MOI trigger event, in
            FRAMES (not seconds).  These frames are the "pre-trigger"
            portion of each slot.  Convert a duration with
            ``pre_moi=int(pre_seconds * cam.frame_rate)``.  Recording
            continues for ``(frames_per_seq - pre_moi) / frame_rate``
            seconds after the MOI.  Default 0 (all frames are post-MOI).
            ``pre_moi == frames_per_seq`` is the other extreme: the whole
            slot is pre-trigger and the MOI lands on the last frame of it,
            at index ``frames_per_seq - 1``.
        moi_source : str or reg.MemoryBufferMOISource, optional
            Source of the MOI trigger.  Accepted strings (case-insensitive):
            ``"software"`` -- fire via :meth:`buffer_fire_moi` (default),
            ``"external"`` -- hardware signal on the BNC connector,
            ``"acquisition_started"`` -- MOI fires automatically when
            acquisition begins,
            ``"none"`` -- no MOI (record-until-full).  Also accepts the
            :class:`reg.MemoryBufferMOISource` enum or its integer value.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If both *duration* and *frames_per_seq* are specified, if
            *duration* results in zero frames at the current frame rate, or
            if *pre_moi* is negative or larger than the frames per sequence.

        Warns
        -----
        UserWarning
            If ``moi_source="acquisition_started"`` is combined with
            ``pre_moi > 0``.  That MOI fires with the acquisition start
            write, inside the ring dead time, when the ring holds no frames
            yet, so the pre-trigger window always comes out empty.

        Examples
        --------
        Record 200 frames split into two sequences with a software MOI:

        >>> cam.buffer_configure(n_sequences=2, frames_per_seq=100)

        Record 0.5 s at current frame rate with 50 pre-trigger frames:

        >>> cam.buffer_configure(duration=0.5, pre_moi=50)

        Keep 0.2 s of pre-trigger frames at the current frame rate:

        >>> pre = int(0.2 * cam.frame_rate)
        >>> cam.buffer_configure(frames_per_seq=2000, pre_moi=pre)

        Configure for external hardware trigger:

        >>> cam.buffer_configure(frames_per_seq=500, moi_source="external")
        """
        self._check_connected()
        moi = _resolve_enum(moi_source, reg.MemoryBufferMOISource)

        # Resolve frame count from duration or frames_per_seq
        if duration is not None and frames_per_seq is not None:
            raise ValueError("Specify either duration or frames_per_seq, not both.")
        if duration is not None:
            fps = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
            frames_per_seq = int(duration * fps)
            if frames_per_seq <= 0:
                raise ValueError(
                    f"duration={duration}s at {fps:.0f} fps = {frames_per_seq} "
                    f"frames. Set frame_rate first."
                )
        elif frames_per_seq is None:
            frames_per_seq = 100

        if pre_moi < 0:
            raise ValueError(f"pre_moi must be >= 0, got {pre_moi}.")
        if pre_moi > frames_per_seq:
            raise ValueError(
                f"pre_moi={pre_moi} exceeds frames_per_seq={frames_per_seq}. "
                f"The pre-trigger frames are part of the sequence, so pre_moi "
                f"cannot be larger than the sequence size."
            )

        if moi is reg.MemoryBufferMOISource.ACQUISITION_STARTED and pre_moi > 0:
            warnings.warn(
                f"moi_source='acquisition_started' fires the MOI with the "
                f"acquisition start write, inside the "
                f"{self.BUFFER_RING_WARMUP_S} s ring dead time, when the ring "
                f"still holds nothing. The pre-trigger window will be empty, "
                f"so pre_moi={pre_moi} has no effect. Use "
                f"moi_source='software' or 'external' and fire the MOI at the "
                f"event, or set pre_moi=0.",
                UserWarning,
                stacklevel=2,
            )

        # Track configured sequence count for buffer_record()
        self._buffer_n_sequences = n_sequences

        # Try to enable buffer mode; if it fails, clean up stale state
        try:
            self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MODE, reg.MemoryBufferMode.ON)
        except GVCPError:
            with suppress(GVCPError):
                self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
            self._clear_buffer_arm_state()
            time.sleep(0.3)
            with suppress(GVCPError):
                self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_CLEAR_ALL, 1)
            time.sleep(0.3)
            with suppress(GVCPError):
                self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MODE, reg.MemoryBufferMode.OFF)
            time.sleep(0.3)
            self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MODE, reg.MemoryBufferMode.ON)

        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_NUM_SEQUENCES, n_sequences)
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SIZE, frames_per_seq)
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE, pre_moi)
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MOI_SOURCE, int(moi))

        # Remember the exact parameters so buffer_clear() can re-apply
        # them automatically (the camera wipes partition state on clear).
        self._buffer_config_kwargs = dict(
            n_sequences=n_sequences,
            frames_per_seq=frames_per_seq,
            pre_moi=pre_moi,
            moi_source=moi_source,
        )

    def buffer_record(
        self,
        verbose: bool = True,
        *,
        wait_for: float | Callable[[], None] | None = None,
    ) -> int:
        """Record all configured sequences to the internal buffer.

        This is a convenience wrapper over :meth:`buffer_arm`,
        :meth:`buffer_fire_moi`, the per-sequence wait and stopping
        acquisition.  It requires ``moi_source="software"``; when the MOI
        comes from a hardware signal use the manual flow instead::

            cam.buffer_configure(n_sequences=3, moi_source="external")
            cam.buffer_arm()
            # ... external trigger fires 3 times ...
            cam.buffer_wait()       # waits for HOLDING/IDLE

        Arms the camera on the first sequence and fires a software MOI for
        each sequence in turn.  After firing the MOI, the method polls
        ``REG_MEMORY_BUFFER_SEQ_COUNT`` (0xE914) to detect per-sequence
        completion rather than waiting for the overall buffer status to
        leave RECORDING.  Acquisition is stopped after the final sequence.

        The per-sequence timeout is derived automatically from the configured
        frame count and current frame rate (at least 30 s overhead, minimum
        45 s total).

        The ring buffer keeps nothing for
        :attr:`BUFFER_RING_WARMUP_S` seconds after acquisition starts, so the
        MOI of the first sequence is never fired before the ring can hold the
        configured ``pre_moi`` frames.  That floor is ``BUFFER_RING_WARMUP_S +
        pre_moi / frame_rate`` seconds after arming, which makes the first
        sequence take about 2 s longer than the recording itself.  Later
        sequences only wait ``pre_moi / frame_rate``, because the ring is
        already running.  Measured on a TS-IR with three sequences at 1000
        and 2000 fps: every sequence came back with ``buffer_moi_index()``
        equal to the configured ``pre_moi``.

        With ``pre_moi > 0`` the MOI splits each slot into pre-trigger and
        post-trigger frames, so the MOI has to be fired at the moment of
        interest, not as soon as the camera is armed.  Pass ``wait_for`` to
        say when that moment is, or drive the flow yourself with
        :meth:`buffer_arm`, :meth:`buffer_fire_moi` and :meth:`buffer_wait`.

        Parameters
        ----------
        verbose : bool, optional
            Print per-sequence progress messages to stdout.  Default ``True``.
        wait_for : float or callable or None, keyword-only, optional
            How long, or until what, to wait before firing the software MOI.
            Every variant waits for the ring buffer first:

            ============  ==================================================
            ``wait_for``  When the MOI is fired
            ============  ==================================================
            ``None``      As soon as the ring is ready.  Warns when
                          ``pre_moi > 0``, because the split point is then
                          set by a timer and not by an event.
            ``0``         As soon as the ring is ready, without the warning.
            number        The given number of seconds after the ring is
                          ready.
            callable      When the callable returns.  It is called once the
                          ring is ready, so an event during the warm-up is
                          not missed, but the MOI is then fired at the end of
                          the warm-up rather than at the event.
            ============  ==================================================

            A callable takes no arguments and its return value is ignored
            (for example ``input`` or ``lambda: my_event.wait()``).  It runs
            once per sequence.

        Returns
        -------
        int
            Total number of frames recorded across all sequences, read
            from the camera registers after acquisition stops.

        Raises
        ------
        RuntimeError
            If the camera is not connected or not ready, or if the buffer is
            still RECORDING 5 s after the recording was stopped.
        TypeError
            If *wait_for* is neither a number nor a callable.
        ValueError
            If *wait_for* is negative, or if the configured ``moi_source``
            is not ``"software"``.
        TimeoutError
            If a sequence does not complete within the computed safety
            timeout.

        Warns
        -----
        UserWarning
            If ``pre_moi > 0`` and no *wait_for* is given.

        Examples
        --------
        Record a single sequence:

        >>> cam.buffer_configure(n_sequences=1, frames_per_seq=100)
        >>> n = cam.buffer_record()
        >>> print(n)  # 100

        Record three sequences back-to-back:

        >>> cam.buffer_configure(n_sequences=3, frames_per_seq=50)
        >>> n = cam.buffer_record()
        >>> print(n)  # 150

        Keep 100 frames before the event, and fire the MOI when the user
        presses Enter.  The prompt appears once the ring is ready:

        >>> cam.buffer_configure(frames_per_seq=400, pre_moi=100)
        >>> cam.buffer_record(wait_for=lambda: input("Press Enter at the event"))

        Same, but 0.5 s after the ring is ready:

        >>> cam.buffer_record(wait_for=0.5)
        """
        self._check_ready()
        n_seq = getattr(self, "_buffer_n_sequences", 1)

        if wait_for is not None and not callable(wait_for):
            if isinstance(wait_for, bool) or not isinstance(wait_for, (int, float)):
                raise TypeError(
                    f"wait_for must be a number of seconds or a zero-argument "
                    f"callable, got {type(wait_for).__name__}."
                )
            if wait_for < 0:
                raise ValueError(f"wait_for must be >= 0 seconds, got {wait_for}.")

        self._check_moi_source_is_software()
        pre_moi = self._configured_pre_moi()

        # Auto-calculate per-sequence timeout from frame count and frame rate
        fps = self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE)
        seq_size = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_SIZE)
        fill_time = 0.0
        if fps > 0:
            recording_time = seq_size / fps
            timeout = max(recording_time * 2 + 30, 45.0)
            fill_time = pre_moi / fps
        else:
            timeout = 60.0

        if wait_for is None and pre_moi > 0:
            warnings.warn(
                f"pre_moi={pre_moi} frames are kept before the MOI, but no "
                f"wait_for was given, so the MOI is placed by a timer and not "
                f"by an event. buffer_record() fires it as soon as the ring "
                f"buffer can hold the pre-trigger window. Pass wait_for= (a "
                f"delay in seconds or a callable that returns at the event), "
                f"or use buffer_arm() / buffer_fire_moi() / buffer_wait() to "
                f"drive the flow yourself. Pass wait_for=0 to silence this.",
                UserWarning,
                stacklevel=2,
            )

        total_recorded = 0

        try:
            for seq_idx in range(n_seq):
                if seq_idx == 0:
                    # First sequence: arm + start + ring warm-up + fire MOI
                    if verbose:
                        print(f"Arming (seq {seq_idx + 1}/{n_seq})...", end=" ", flush=True)

                    self._stop_if_recording()
                    self._gvcp.write_reg(reg.REG_ACQUISITION_ARM, 1)
                    self._gvcp.write_reg(reg.REG_ACQUISITION_START, 1)
                    # The ring keeps nothing for BUFFER_RING_WARMUP_S after
                    # this write, so the MOI floor is measured from here.
                    self._buffer_armed_at = time.monotonic()
                    self._buffer_armed_fps = fps
                    self._buffer_ready_at = self._buffer_armed_at + self._buffer_ready_after(
                        pre_moi, fps
                    )
                    floor_at = self._buffer_ready_at
                    warming_up = True
                else:
                    # Subsequent sequences: camera stays armed, just fire MOI
                    if verbose:
                        print(f"Firing (seq {seq_idx + 1}/{n_seq})...", end=" ", flush=True)
                    floor_at = time.monotonic() + fill_time
                    warming_up = False

                self._wait_before_moi(wait_for, floor_at, pre_moi, verbose, warming_up)

                if verbose:
                    print("Recording...", end=" ", flush=True)

                self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MOI_SOFTWARE, 1)

                # Wait for this sequence to complete
                try:
                    self._buffer_wait_sequence(seq_idx + 1, timeout=timeout)
                except TimeoutError:
                    # Acquisition is stopped by the handler below
                    if verbose:
                        print("TIMEOUT", flush=True)
                    raise

                if verbose:
                    print(f"Done ({seq_size} frames)", flush=True)
                total_recorded += seq_size
        except BaseException:
            # Never leave the camera armed, not even on Ctrl-C inside wait_for
            with suppress(GVCPError):
                self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
            self._clear_buffer_arm_state()
            raise

        # Stop acquisition after all sequences complete
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
        self._clear_buffer_arm_state()
        time.sleep(0.3)

        # Now read actual per-sequence counts (registers unlocked after stop)
        total_recorded = 0
        for i in range(n_seq):
            total_recorded += self.buffer_recorded_frames(i)

        return total_recorded

    def _configured_pre_moi(self) -> int:
        """Return the configured pre-MOI frame count.

        Uses the parameters remembered by :meth:`buffer_configure` and falls
        back to reading ``REG_MEMORY_BUFFER_PRE_MOI_SIZE`` from the camera.
        Returns 0 when neither is available.
        """
        pre_moi = (self._buffer_config_kwargs or {}).get("pre_moi")
        if pre_moi is None:
            pre_moi = 0
            with suppress(GVCPError):
                pre_moi = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_PRE_MOI_SIZE)
        return int(pre_moi)

    def _current_frame_rate(self) -> float:
        """Return the current frame rate in Hz, or 0.0 if it cannot be read."""
        fps = 0.0
        with suppress(GVCPError, TypeError, ValueError):
            fps = float(self._gvcp.read_float(reg.REG_ACQUISITION_FRAME_RATE))
        return fps

    def _buffer_ready_after(self, pre_moi: int, fps: float) -> float:
        """Return how long the ring buffer needs after acquisition starts.

        Parameters
        ----------
        pre_moi : int
            Configured number of pre-trigger frames.
        fps : float
            Current frame rate in Hz.  A non-positive value gives the
            warm-up alone.

        Returns
        -------
        float
            Seconds after the ``REG_ACQUISITION_START`` write before the ring
            holds ``pre_moi`` frames: :attr:`BUFFER_RING_WARMUP_S` plus
            ``pre_moi / fps``.
        """
        if fps > 0:
            return self.BUFFER_RING_WARMUP_S + pre_moi / fps
        return self.BUFFER_RING_WARMUP_S

    def _clear_buffer_arm_state(self) -> None:
        """Forget the ring-buffer deadline after acquisition is stopped.

        Every ``REG_ACQUISITION_STOP`` write ends the ring, so the cached
        arming time and ready time no longer describe the camera.
        """
        self._buffer_armed_at = None
        self._buffer_ready_at = None

    def _stop_if_recording(self, timeout: float = 5.0) -> None:
        """Stop a running recording before ``REG_ACQUISITION_ARM`` is written.

        Writing ARM while the memory buffer is RECORDING aborts the
        recording: the status drops to IDLE, the recorded frame count stays 0
        and ``REG_MEMORY_BUFFER_SEQ_COUNT`` sticks at 0 until the buffer is
        cleared.  This writes ``REG_ACQUISITION_STOP`` first and then waits
        for the buffer to leave RECORDING.

        The stop write is unconditional.  It is harmless on an idle camera,
        and it keeps the guard from failing open when the status register
        cannot be read: an unreadable status counts as still RECORDING.

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait for the buffer to leave RECORDING.  Default 5.0.

        Raises
        ------
        RuntimeError
            If the buffer still reads RECORDING, or cannot be read at all,
            after *timeout* seconds.
        """
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
        self._clear_buffer_arm_state()

        deadline = time.monotonic() + timeout
        while True:
            status = self._buffer_status_or_none()
            if status is not None and status is not reg.MemoryBufferStatus.RECORDING:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)

        raise RuntimeError(
            f"The memory buffer still reads RECORDING {timeout:.0f} s after "
            f"acquisition was stopped. Arming now would abort the recording "
            f"and stick the sequence counter at 0. Call buffer_clear() and "
            f"try again."
        )

    def _buffer_status_or_none(self) -> reg.MemoryBufferStatus | None:
        """Return the buffer status, or ``None`` if it cannot be read."""
        status = None
        with suppress(GVCPError, ValueError):
            status = self.buffer_status()
        return status

    def _check_moi_source_is_software(self) -> None:
        """Raise ValueError if the buffer MOI does not come from software.

        Uses the parameters remembered by :meth:`buffer_configure` and falls
        back to reading ``REG_MEMORY_BUFFER_MOI_SOURCE``.  Unreadable or
        unknown values are accepted.
        """
        configured = (self._buffer_config_kwargs or {}).get("moi_source")
        source = None
        if configured is not None:
            with suppress(ValueError, TypeError):
                source = _resolve_enum(configured, reg.MemoryBufferMOISource)
        else:
            with suppress(GVCPError, ValueError):
                source = reg.MemoryBufferMOISource(
                    self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_MOI_SOURCE)
                )
        if source is not None and source is not reg.MemoryBufferMOISource.SOFTWARE:
            raise ValueError(
                f"buffer_record() fires a software MOI, but moi_source is "
                f"{source.name}. Use buffer_arm() and buffer_wait() to record "
                f"with an external or acquisition-start MOI, or configure the "
                f"buffer with moi_source='software'."
            )

    def _wait_before_moi(
        self,
        wait_for: float | Callable[[], None] | None,
        floor_at: float,
        pre_moi: int,
        verbose: bool,
        warming_up: bool,
    ) -> None:
        """Wait for the moment of interest before the software MOI is fired.

        Sleeps until *floor_at* first, so the MOI is never fired before the
        ring buffer can hold the pre-trigger window, then applies *wait_for*.

        Parameters
        ----------
        wait_for : float or callable or None
            The ``wait_for`` argument of :meth:`buffer_record`.
        floor_at : float
            ``time.monotonic()`` reading before which the MOI must not fire.
        pre_moi : int
            Configured number of pre-trigger frames, for the progress message.
        verbose : bool
            Print what is being waited for.
        warming_up : bool
            ``True`` for the sequence that armed the camera, whose floor
            includes the ring warm-up.
        """
        remaining = floor_at - time.monotonic()
        if remaining > 0:
            if verbose:
                if warming_up:
                    print(f"Waiting for ring buffer ({remaining:.1f} s)...", end=" ", flush=True)
                else:
                    print(
                        f"Filling pre-MOI window ({pre_moi} frames, {remaining:.3f} s)...",
                        end=" ",
                        flush=True,
                    )
            time.sleep(remaining)

        if callable(wait_for):
            if verbose:
                print("Waiting for wait_for()...", end=" ", flush=True)
            wait_for()
            return

        if wait_for is not None and wait_for > 0:
            if verbose:
                print(f"Waiting {wait_for:.3f} s...", end=" ", flush=True)
            time.sleep(wait_for)

    def buffer_arm(self, wait_ready: bool = True) -> None:
        """Arm the camera and start acquisition for buffer recording.

        Writes ``REG_ACQUISITION_ARM`` then ``REG_ACQUISITION_START``.
        Once armed, the camera fills its ring buffer continuously; the MOI
        fixes which part of the ring is kept.

        The ring keeps nothing for the first
        :attr:`BUFFER_RING_WARMUP_S` seconds after the start write.  A MOI
        that arrives inside that window is latched, but the sequence then
        starts at the first frame the ring could keep, so the pre-trigger
        part comes out truncated or empty.  By default this call therefore
        blocks until the ring holds the configured ``pre_moi`` frames, which
        takes about 2 s plus ``pre_moi / frame_rate``.  After it returns, an
        immediate :meth:`buffer_fire_moi` gives the full pre-trigger window::

            cam.buffer_configure(frames_per_seq=400, pre_moi=100)
            cam.buffer_arm()        # blocks about 2.1 s at 2000 fps
            wait_for_my_event()     # the ring keeps filling while you wait
            cam.buffer_fire_moi()
            cam.buffer_wait()

        The same first step is used for an external MOI::

            cam.buffer_configure(n_sequences=1, moi_source="external")
            cam.buffer_arm()
            # ... external MOI signal fires ...
            cam.buffer_wait()

        If the buffer is still RECORDING, acquisition is stopped first and
        the call waits up to 5 s for it: writing ARM during a recording
        aborts it and sticks the sequence counter at 0 until
        :meth:`buffer_clear`.

        :meth:`buffer_record` packs the whole flow into one call and takes
        the waiting step as its ``wait_for`` argument.

        Parameters
        ----------
        wait_ready : bool, optional
            Block until the ring buffer holds the configured ``pre_moi``
            frames.  Default ``True``.  Pass ``False`` to return right after
            the start write, for callers that schedule the event themselves;
            use :meth:`buffer_ready_in` or :meth:`buffer_wait_ready` to find
            out when the ring is ready.

        Raises
        ------
        RuntimeError
            If the camera is not connected, or if the buffer is still
            RECORDING 5 s after acquisition was stopped.

        See Also
        --------
        buffer_ready_in : seconds left of the ring warm-up.
        buffer_wait_ready : sleep out the rest of the ring warm-up.
        """
        self._check_connected()
        self._stop_if_recording()
        pre_moi = self._configured_pre_moi()
        fps = self._current_frame_rate()
        self._gvcp.write_reg(reg.REG_ACQUISITION_ARM, 1)
        self._gvcp.write_reg(reg.REG_ACQUISITION_START, 1)
        # Both register reads happen above, so buffer_ready_in() and
        # buffer_fire_moi() need no GVCP traffic on the event path.
        self._buffer_armed_at = time.monotonic()
        self._buffer_armed_fps = fps
        self._buffer_ready_at = self._buffer_armed_at + self._buffer_ready_after(pre_moi, fps)
        if wait_ready:
            self.buffer_wait_ready()

    def buffer_ready_in(self) -> float:
        """Return the seconds left before the ring buffer is ready.

        The ring keeps nothing for :attr:`BUFFER_RING_WARMUP_S` seconds after
        :meth:`buffer_arm`, and needs a further ``pre_moi / frame_rate``
        seconds to hold the whole pre-trigger window.  This is what is left
        of that, measured from the last arming.  The deadline is computed
        once by :meth:`buffer_arm`, so this call reads no registers.

        Returns
        -------
        float
            Seconds until a software MOI would give the full pre-trigger
            window.  ``0.0`` when the ring is ready, and when the camera was
            never armed in this session.

        Raises
        ------
        RuntimeError
            If the camera is not connected.

        Examples
        --------
        >>> cam.buffer_arm(wait_ready=False)     # doctest: +SKIP
        >>> cam.buffer_ready_in()                # doctest: +SKIP
        2.098
        """
        self._check_connected()
        if self._buffer_ready_at is None:
            return 0.0
        return max(0.0, self._buffer_ready_at - time.monotonic())

    def buffer_wait_ready(self) -> None:
        """Block until the ring buffer holds the configured pre-trigger window.

        Sleeps for :meth:`buffer_ready_in` seconds.  Returns at once when the
        ring is ready or the camera was never armed.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        remaining = self.buffer_ready_in()
        if remaining > 0:
            time.sleep(remaining)

    def buffer_fire_moi(self) -> None:
        """Fire a software MOI (Moment of Interest) trigger.

        Writes ``1`` to ``REG_MEMORY_BUFFER_MOI_SOFTWARE``.  Requires
        :meth:`buffer_arm` first, and ``moi_source`` set to ``"software"`` in
        :meth:`buffer_configure`.  The camera rejects the write while it is
        not acquiring, so an unarmed call raises instead of writing.

        The MOI marks the moment of interest inside each sequence slot: the
        ``pre_moi`` frames before this call and the remaining frames after it
        are kept.  Call it at the event, not right after arming, otherwise
        the pre-trigger window holds fewer frames than configured::

            cam.buffer_arm()
            wait_for_my_event()
            cam.buffer_fire_moi()
            cam.buffer_wait()

        The camera is not read here: the ring deadline and the frame rate are
        cached by :meth:`buffer_arm`, so the call is a single register write.

        Raises
        ------
        RuntimeError
            If the camera is not connected, or if :meth:`buffer_arm` was not
            called first.  The camera rejects the write while it is not
            acquiring, so firing without arming would do nothing.

        Warns
        -----
        UserWarning
            If the ring buffer is not ready yet, that is
            :meth:`buffer_ready_in` is above 0.  The MOI is still fired, but
            the camera latches it and starts the sequence at the first frame
            the ring could keep, so the pre-trigger part is truncated.
        """
        self._check_connected()
        if self._buffer_ready_at is None or self._buffer_armed_at is None:
            raise RuntimeError(
                "The camera is not armed for buffer recording. Call "
                "buffer_arm() first: the camera rejects a software MOI while "
                "it is not acquiring."
            )
        now = time.monotonic()
        remaining = max(0.0, self._buffer_ready_at - now)
        if remaining > 0:
            elapsed = now - self._buffer_armed_at
            fps = self._buffer_armed_fps
            kept = max(0, round((elapsed - self._BUFFER_RING_DEAD_TIME_S) * fps)) if fps > 0 else 0
            warnings.warn(
                f"The MOI was fired {remaining:.3f} s before the ring buffer "
                f"is ready. The camera keeps nothing for the first "
                f"{self.BUFFER_RING_WARMUP_S} s after arming, so the "
                f"pre-trigger part will be truncated to about {kept} frames "
                f"instead of the configured pre_moi. Use buffer_arm() with "
                f"its default wait_ready=True, or wait buffer_ready_in() "
                f"seconds, before firing.",
                UserWarning,
                stacklevel=2,
            )
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_MOI_SOFTWARE, 1)

    def buffer_wait(
        self, timeout: float = 30.0, poll_interval: float = 0.5
    ) -> reg.MemoryBufferStatus:
        """Wait for buffer recording to complete.

        Polls :meth:`buffer_status` at *poll_interval* second intervals
        until the status is ``HOLDING`` or ``IDLE``, indicating that all
        configured sequences have finished recording.

        Parameters
        ----------
        timeout : float, optional
            Maximum number of seconds to wait.  Default 30.0.
        poll_interval : float, optional
            Seconds between consecutive status reads.  Default 0.5.

        Returns
        -------
        reg.MemoryBufferStatus
            The final buffer status (``HOLDING`` or ``IDLE``) when
            recording completes.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        TimeoutError
            If the buffer does not reach ``HOLDING`` or ``IDLE`` within
            *timeout* seconds.
        """
        self._check_connected()
        status = self.buffer_status()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.buffer_status()
            if status in (reg.MemoryBufferStatus.HOLDING, reg.MemoryBufferStatus.IDLE):
                return status
            time.sleep(poll_interval)
        raise TimeoutError(
            f"Buffer recording not complete after {timeout:.0f}s (last status: {status.name})"
        )

    def _buffer_wait_sequence(
        self, target_count: int, timeout: float = 30.0, poll_interval: float = 0.5
    ) -> None:
        """Wait for the sequence counter to reach *target_count*.

        Polls ``MemoryBufferSequenceCount`` (0xE914) which increments
        each time a sequence finishes recording.  This allows
        per-sequence completion detection without waiting for the
        overall buffer status to leave RECORDING (which only happens
        after the *last* configured sequence).

        Args:
            target_count: Expected value of the sequence counter
                (1 after first sequence completes, 2 after second, ...).
            timeout: Max seconds to wait.
            poll_interval: Seconds between polls.

        Raises:
            TimeoutError: If *target_count* is not reached in time.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            count = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_COUNT)
            if count >= target_count:
                return
            time.sleep(poll_interval)
        raise TimeoutError(
            f"Sequence count did not reach {target_count} within "
            f"{timeout:.0f}s (current: "
            f"{self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_COUNT)})"
        )

    def buffer_info(self) -> dict:
        """Return a summary of buffer state and recorded sequences.

        Reads the buffer status register, iterates over configured sequence
        slots to collect per-sequence frame counts, and reads the 64-bit
        total/free space registers (split across two 32-bit hi/lo registers).

        Returns
        -------
        dict
            A dict with the following keys:

            ``"status"`` (str)
                Name of the current :class:`reg.MemoryBufferStatus` value
                (e.g. ``"IDLE"``, ``"HOLDING"``, ``"RECORDING"``).
            ``"n_sequences"`` (int)
                Number of sequence slots configured via
                :meth:`buffer_configure`.
            ``"recorded"`` (list[int])
                Frame count for each sequence slot (0-based index).
                Entries may be 0 if a slot has not been used or if the
                camera returns a :class:`GVCPError` for that slot.
            ``"total_bytes"`` (int)
                Total capacity of the onboard buffer in bytes.
            ``"free_bytes"`` (int)
                Remaining free space in the buffer in bytes.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        status = self.buffer_status()
        n_seq = getattr(self, "_buffer_n_sequences", 1)

        recorded = []
        for i in range(n_seq):
            try:
                self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, i)
                count = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE)
                recorded.append(count)
            except GVCPError:
                recorded.append(0)

        total_hi = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_TOTAL_SPACE_HIGH)
        total_lo = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_TOTAL_SPACE_LOW)
        free_hi = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_FREE_SPACE_HIGH)
        free_lo = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_FREE_SPACE_LOW)

        return {
            "status": status.name,
            "n_sequences": n_seq,
            "recorded": recorded,
            "total_bytes": (total_hi << 32) | total_lo,
            "free_bytes": (free_hi << 32) | free_lo,
        }

    def buffer_status(self) -> reg.MemoryBufferStatus:
        """Read the current memory buffer status.

        Writes the ``REFRESH`` sentinel to ``REG_MEMORY_BUFFER_STATUS`` to
        force the camera to update the register, then reads and returns the
        result.  The refresh write is silently ignored on cameras that do not
        support it.

        Returns
        -------
        reg.MemoryBufferStatus
            Current buffer status.  Possible values:
            ``DEACTIVATED``, ``IDLE``, ``HOLDING``, ``RECORDING``,
            ``UPDATING``, ``TRANSMITTING``, ``DEFRAGGING``.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_STATUS, reg.MemoryBufferStatus.REFRESH)
        val = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_STATUS)
        return reg.MemoryBufferStatus(val)

    def buffer_recorded_frames(self, sequence: int = 0) -> int:
        """Return the number of frames recorded in a sequence slot.

        Writes the sequence selector register then reads
        ``REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE``.

        Parameters
        ----------
        sequence : int, optional
            0-based sequence slot index.  Default 0.

        Returns
        -------
        int
            Number of frames recorded in the selected sequence slot.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera rejects the register access, for example while
            the buffer is actively recording.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, sequence)
        return self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE)

    def buffer_moi_frame_id(self, sequence: int = 0) -> int:
        """Return the frame id the camera reports as the MOI of a sequence.

        Writes the sequence selector register then reads
        ``REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID``.

        Parameters
        ----------
        sequence : int, optional
            0-based sequence slot index.  Default 0.

        Returns
        -------
        int
            Raw register value: the buffer frame id of the frame that
            carries the moment of interest.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera rejects the register access, for example while
            the buffer is actively recording.

        Notes
        -----
        This is the id in the camera's buffer id space, the same space as
        the ``start_frame`` argument of :meth:`buffer_download`.  Use
        :meth:`buffer_moi_index` to get a position inside a download.

        See Also
        --------
        buffer_moi_index : the same value as an index into the download.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, sequence)
        return self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID)

    def buffer_moi_index(self, sequence: int = 0) -> int:
        """Return the position of the MOI frame inside a recorded sequence.

        The MOI frame id minus the first frame id of the slot, both read
        after selecting the sequence.  With a default download it is the
        index of the moment of interest in the returned array, and it comes
        out equal to the configured ``pre_moi`` as long as the MOI is fired
        after the ring warm-up (see :meth:`buffer_arm`).

        Parameters
        ----------
        sequence : int, optional
            0-based sequence slot index.  Default 0.

        Returns
        -------
        int
            0-based index of the MOI frame in the sequence.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera rejects the register access, for example while
            the buffer is actively recording.

        Notes
        -----
        The index is valid for a download of the whole slot.  A
        :meth:`buffer_download` with a non-default ``start_frame`` shifts
        the array, so subtract ``start_frame - first_frame_id`` yourself.

        Verified on a TS-IR: with the MOI fired after the ring warm-up the
        index equals the configured ``pre_moi``.  The mapping between the
        register id space and :attr:`pyTelops.FrameHeader.frame_id` is also
        verified: ``REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID`` equalled
        ``headers[0].frame_id`` in every campaign recording, so
        ``headers[buffer_moi_index()].frame_id`` equals
        ``buffer_moi_frame_id()``.

        This register is the authority for the split index.  In the header
        timestamps the event sits about 7 to 8 ms later than the host-side
        :meth:`buffer_fire_moi` call, which is the GVCP command latency, so
        do not derive the split from a host clock reading.

        Examples
        --------
        >>> data = cam.buffer_download(sequence=0)   # doctest: +SKIP
        >>> moi = cam.buffer_moi_index(0)            # doctest: +SKIP
        >>> data[moi]                                # the frame at the event
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, sequence)
        moi_frame_id = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_MOI_FRAME_ID)
        first_frame_id = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID)
        return moi_frame_id - first_frame_id

    def _reset_auto_tune_cache(self) -> None:
        """Clear the per-connection auto-tune cache (jumbo + learned bitrate)."""
        self.recommended_download_kwargs = {}
        self._jumbo_probed = False

    def buffer_download(
        self,
        sequence: int = 0,
        start_frame: int | None = None,
        n_frames: int = 0,
        timeout: float = 0,
        bitrate_mbps: float | None = None,
        packet_size: int | None = None,
        strip_header: bool = True,
        convert: bool = True,
        verbose: bool = True,
        max_dropped_frames: int = 0,
        retries: int = 6,
        resend: bool = False,
        verify_order: bool = True,
        order_tolerance: float = 0.05,
        chunk_size: int = 1000,
        return_headers: bool = False,
        max_duration: float | None = None,
    ) -> np.ndarray | None | tuple[np.ndarray | None, list[FrameHeader | None]]:
        """Download frames from the internal memory buffer over Ethernet.

        Sets the download mode to ``SEQUENCE``, configures frame range and
        packet size, starts an acquisition stream, and collects frames via
        :class:`pyGigEVision.GVSPReceiver`.  The bitrate cap register is
        temporarily raised to *bitrate_mbps* to saturate the link, then
        restored on exit.  Packet size and DoNotFragment flags are also
        restored after the transfer.

        When *convert* is ``True`` and calibration mode is ``"RT"``, each
        frame is converted to degrees Celsius using the per-frame header's
        ``DataExp`` and ``DataOffset`` fields (same path as :meth:`grab`).

        *bitrate_mbps* can be lowered (e.g. to ``300``) to reduce host
        network contention from other heavy network or CPU load during
        long transfers.

        Parameters
        ----------
        sequence : int, optional
            0-based sequence slot index to download.  Default 0.
        start_frame : int or None, optional
            First frame ID to request.  ``None`` (default) starts from the
            first recorded frame in the slot.
        n_frames : int, optional
            Number of frames to download.  ``0`` (default) downloads all
            recorded frames in the slot.
        timeout : float, optional
            Per-pass timeout in seconds. ``0`` (default) auto-sizes each
            streaming pass from its frame count (1.5x the expected transfer
            time, minimum 10 s).
        bitrate_mbps : float or None, optional
            Maximum download bitrate in Mbit/s written to the camera's
            ``REG_DOWNLOAD_BITRATE_MAX`` register. ``None`` (default)
            auto-resolves: a value learned from earlier downloads this
            connection (lowered after drops) when :attr:`auto_tune` is on,
            otherwise 1000.0. The automatic value is scaled to the frame
            size: 1000 at full frame, 500 at 320x128, 250 at 320x64. A higher
            rate makes the camera skip frames on small windows. Pass a number
            to override (e.g. 300 to ease network contention) and disable
            learning for this call.
        packet_size : int or None, optional
            GVSP UDP payload size in bytes. ``None`` (default) auto-resolves:
            with :attr:`auto_tune` on, the largest size the path delivers is
            probed once per connection (jumbo when supported, else 1500) and
            cached; otherwise 1500. Pass a value to override. Sizes above 1500
            need jumbo-frame support end-to-end (NIC/switches/OS MTU >=
            packet_size); when the path cannot carry the requested size the
            driver warns and falls back to 1500 rather than corrupting data.
        strip_header : bool, optional
            Strip the two Telops metadata rows from each frame.  Default
            ``True``.  Ignored when *convert* is ``True`` (stripping is
            implicit in the calibration path).
        convert : bool, optional
            Apply calibration (strip headers and convert to Celsius in RT
            mode, mapping Telops special pixel tags ``>= 65521`` such as
            saturated, out-of-range, or bad pixels to ``NaN``). Set ``False``
            for raw uint16 counts. Default ``True``.
        verbose : bool, optional
            Show a ``tqdm`` progress bar and log a transfer summary.
            Default ``True``.
        max_dropped_frames : int, optional
            Maximum number of incomplete frames tolerated before raising
            :class:`~pyTelops.FrameIntegrityError`.  Default 0 (raise on any
            dropped or never-arrived frame).  Pass a higher value or a large
            number to accept partial data.
        retries : int, optional
            Maximum number of paced recovery rounds. After the first pass, any
            still-missing frames (never-arrived or incomplete) are re-streamed
            at a lower bitrate, repeating until the download is complete or this
            many rounds are spent. Frames persist in the camera buffer, so
            recovery converges. Default 6. Set to 0 for a single pass only.
        resend : bool, optional
            Enable GVSP packet resends during the stream. Default ``False``.
            Resends help on a lossy link with spare bandwidth, but during a
            saturated bulk transfer they can trigger congestion collapse, so
            bulk download keeps them off by default.
        verify_order : bool, optional
            Verify that the assembled frames are in monotonic, evenly spaced
            order using the per-frame leader timestamps, and raise
            :class:`~pyTelops.FrameIntegrityError` on a mis-ordered, duplicated,
            or strided sequence. Default ``True``. This catches corruption that
            the packet-completeness check cannot (every packet can arrive while
            the camera still returns the wrong frames), which has been observed
            on very large single-session downloads. The check is skipped
            silently when the camera does not populate timestamps. Pass
            ``False`` to accept the frames as delivered; the anomaly counts are
            still recorded on :attr:`last_download_stats`
            (``n_out_of_order``/``n_stride_gaps``).
        order_tolerance : float, optional
            Fraction of frames allowed to be mis-ordered before *verify_order*
            raises. Default ``0.05``. Gross corruption such as the
            ``packet_delay``/low-bitrate decimation mis-orders ~half the frames
            and always raises; large chunked downloads carry a small (~1%)
            irreducible residual of cross-session mis-ordering (the camera does
            not halt a download session promptly, so a session's tail can leak
            into the next) that is recorded and logged but not raised. Pass
            ``0.0`` for strict behaviour (raise on any mis-ordering), or a larger
            value to tolerate more. Ignored when *verify_order* is ``False``.
        chunk_size : int, optional
            Maximum frames streamed per acquisition session. Default 1000. A
            single large session overruns the host receive path and the camera's
            paced readout -- an 8000-frame session can lose most of its frames
            and return them mis-ordered -- whereas sessions of at most a
            thousand frames come back complete, so the range is downloaded in
            ``chunk_size`` pieces. Lower it if large downloads still show drops
            on a constrained host; there is rarely a reason to raise it.
        return_headers : bool, optional
            Also return the per-frame Telops headers.  Default ``False``.
            The headers are parsed from the raw frames before calibration
            and header stripping, so entry ``i`` belongs to frame ``i`` of
            the returned array.  The timestamps in them come from the
            camera clock, so call :meth:`sync_time` before recording to put
            that clock on host time.  Parsing builds one Python object per
            frame (a few microseconds per frame), which is noticeable on a
            download of tens of thousands of frames; for those, download raw
            (``strip_header=False, convert=False``) and use
            :func:`pyTelops.header_timestamps`, which reads the same bytes
            with numpy views.
        max_duration : float or None, optional
            Total wall-clock time limit in seconds across the probe, all
            chunks, and recovery rounds. ``None`` (default) imposes no total
            limit. Must be positive when set. If the limit is reached while
            frames are still missing, the download stops cleanly and raises
            :class:`~pyTelops.FrameIntegrityError` (unless
            *max_dropped_frames* tolerates the missing count). The limit is
            checked between chunks and rounds rather than mid-packet, so the
            actual stop can exceed *max_duration* by a fraction of a second
            while the current receive finishes and registers are restored.

        Returns
        -------
        numpy.ndarray or None
            Array of shape ``(N, H, W)`` where ``N`` is the number of
            frames received, ``H`` and ``W`` are the usable pixel dimensions.
            ``dtype`` is ``float32`` when *convert* is ``True`` and RT mode
            is active; otherwise ``uint16``.  Returns ``None`` when no
            frames were recorded in the slot or no frames were received
            within the timeout.
        list of FrameHeader or None
            Returned as a second value only when *return_headers* is
            ``True``: one :class:`~pyTelops.FrameHeader` per frame of the
            array, or ``None`` for a frame whose header did not parse.  It
            is an empty list on the paths that return ``None``.

        Warns
        -----
        UserWarning
            When *return_headers* is ``True`` and one or more headers could
            not be parsed.  A single warning reports how many.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ValueError
            If *max_duration* is not positive.
        FrameIntegrityError
            If more than *max_dropped_frames* frames are incomplete, if
            *max_duration* expires with missing frames, or if frame ordering
            corruption exceeds *order_tolerance*.

        Examples
        --------
        Download all frames from sequence 0 (default):

        >>> frames = cam.buffer_download()
        >>> frames.shape
        (100, 254, 320)

        Download a specific sequence (auto-tune selects the packet size):

        >>> frames = cam.buffer_download(sequence=1)

        Throttle transfer rate to reduce network contention:

        >>> frames = cam.buffer_download(bitrate_mbps=300.0)

        Get the camera timestamp of each frame:

        >>> cam.sync_time()                                    # doctest: +SKIP
        >>> frames, headers = cam.buffer_download(return_headers=True)
        >>> headers[0].timestamp                               # doctest: +SKIP
        1757318400.1234567
        >>> headers[0].datetime                                # doctest: +SKIP
        datetime.datetime(2026, 9, 8, 8, 0, 0, 123456, tzinfo=datetime.timezone.utc)
        """
        self._check_connected()
        if max_duration is not None and max_duration <= 0:
            raise ValueError("max_duration must be positive")
        self.last_download_stats = None
        t_start = time.monotonic()
        deadline = t_start + max_duration if max_duration is not None else None

        # Select sequence and get info
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, sequence)

        if n_frames == 0:
            n_frames = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE)

        if n_frames == 0:
            if verbose:
                logger.warning("No frames recorded in buffer")
            return (None, []) if return_headers else None

        first_frame_id = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID)
        if start_frame is None:
            start_frame = first_frame_id

        # Resolve packet_size and bitrate: explicit arg > session cache > auto/default.
        explicit_bitrate = bitrate_mbps is not None
        if packet_size is None:
            cached_ps = self.recommended_download_kwargs.get("packet_size")
            if cached_ps is not None:
                packet_size = int(cached_ps)
            elif self.auto_tune:
                # Probe on the requested sequence: the probe writes the sequence
                # selector, and a probe on another slot left the download
                # reading the wrong sequence (issue #39).
                packet_size = self._probe_max_packet_size(
                    9000, sequence=sequence, deadline=deadline
                )
                if deadline is None or deadline - time.monotonic() > 0:
                    self._jumbo_probed = True
                    self.recommended_download_kwargs["packet_size"] = packet_size
                if verbose and packet_size > 1500:
                    logger.info("Auto-selected jumbo packet_size=%d", packet_size)
            else:
                packet_size = 1500
        elif packet_size > 1500:
            probe_max = self._probe_max_packet_size(
                packet_size, sequence=sequence, deadline=deadline
            )
            packet_size, pkt_warn = _resolve_packet_size(packet_size, probe_max)
            if pkt_warn:
                logger.warning(pkt_warn)
        # Reset resend counters so last_download_stats reflects only this call:
        # the GVSP receiver persists across downloads, and the packet-size probe
        # above streams frames of its own.
        self._gvsp.reset_resend_stats()
        if bitrate_mbps is None:
            cached_br = self.recommended_download_kwargs.get("bitrate_mbps")
            bitrate_mbps = float(cached_br) if cached_br is not None else _MAX_AUTO_BITRATE
            bitrate_mbps = min(bitrate_mbps, self._auto_bitrate_cap())

        # Set up progress bar
        pbar = None
        if verbose:
            from tqdm import tqdm

            pbar = tqdm(total=n_frames, unit="frame", desc="Downloading")

        # Adaptive, chunked recovery. Each frame's buffer ID is
        # start_frame + position; the GVSP block id restarts at 1 per stream
        # session, so within one re-streamed range position-in-range =
        # block_id - 1 (robust to drops). Round 0 streams the whole range; later
        # rounds re-stream only the still-missing positions (never-arrived AND
        # incomplete), until complete or `retries` rounds are spent. Frames
        # persist in the camera buffer, so this converges.
        #
        # Each contiguous range is streamed in <= chunk_size pieces. A single
        # large session overruns the host receive path and loses most of its
        # frames (thousands incomplete for an 8000-frame session on a USB-GigE
        # host), while <= 1000-frame sessions come back complete; splitting is
        # what makes large downloads reliable. The bitrate is never paced below
        # the base rate -- lowering it to fight packet loss is what makes the
        # camera stride (skip frames), so recovery keeps the base rate.
        by_pos: dict[int, tuple] = {}  # position -> (frame, info), complete only
        complete: set[int] = set()
        recovered_by_retry = 0
        first_pass_n_complete = 0
        n_rounds = 0
        timed_out = False
        first_pass_timed_out = False
        try:
            round_idx = 0
            while True:
                missing = _missing_positions(n_frames, complete)
                if not missing or round_idx > retries:
                    break
                if deadline is not None and deadline - time.monotonic() <= 0:
                    timed_out = True
                    if round_idx == 0:
                        first_pass_timed_out = True
                    break
                round_started = False
                for lo, hi in _group_contiguous(missing):
                    for c_lo in range(lo, hi + 1, chunk_size):
                        c_hi = min(c_lo + chunk_size - 1, hi)
                        count = c_hi - c_lo + 1
                        chunk_timeout = (
                            timeout if timeout > 0 else max(count / 200.0 * 1.5 + 5.0, 10.0)
                        )
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                timed_out = True
                                break
                            chunk_timeout = min(chunk_timeout, remaining)
                        if not round_started:
                            n_rounds += 1
                            round_started = True
                        got = self._download_range(
                            start_frame + c_lo,
                            count,
                            packet_size=packet_size,
                            bitrate_mbps=bitrate_mbps,
                            resend=resend,
                            timeout=chunk_timeout,
                        )
                        for offset, (frame, info) in got.items():
                            pos = c_lo + offset
                            if (
                                0 <= pos < n_frames
                                and pos not in complete
                                and int(info.get("missing_packets", 1)) == 0
                            ):
                                complete.add(pos)
                                by_pos[pos] = (frame, info)
                                if round_idx > 0:
                                    recovered_by_retry += 1
                        if pbar:
                            pbar.n = len(complete)
                            pbar.refresh()
                    if timed_out:
                        break
                remaining_missing = _missing_positions(n_frames, complete)
                if (
                    not timed_out
                    and remaining_missing
                    and deadline is not None
                    and deadline - time.monotonic() <= 0
                ):
                    timed_out = True
                if round_idx == 0:
                    first_pass_n_complete = len(complete)
                    if timed_out:
                        first_pass_timed_out = True
                if remaining_missing and round_started:
                    bad_chunks = sorted({p // chunk_size + 1 for p in remaining_missing})
                    chunk_word = "chunk" if len(bad_chunks) == 1 else "chunks"
                    chunk_list = ", ".join(str(c) for c in bad_chunks)
                    logger.warning(
                        "Download round %d/%d: %d of %d frames missing (%s %s)",
                        round_idx + 1,
                        retries + 1,
                        len(remaining_missing),
                        n_frames,
                        chunk_word,
                        chunk_list,
                    )
                if timed_out:
                    break
                round_idx += 1
        finally:
            if pbar:
                pbar.close()
        elapsed = time.monotonic() - t_start

        n_complete = len(complete)
        missing_after = _missing_positions(n_frames, complete)

        # Ordering integrity: packet-complete frames can still be MISpositioned
        # if the camera streamed a strided or duplicated sequence (observed on
        # very large single-session downloads, where the first pass returns
        # every other buffer frame). The leader timestamp is the ground truth
        # for frame identity; verify it rises monotonically with position.
        n_out_of_order = n_stride_gaps = 0
        if by_pos:
            _order_pos = sorted(by_pos)
            _order_ts = [by_pos[k][1].get("timestamp", 0) for k in _order_pos]
            n_out_of_order, n_stride_gaps = _timestamp_order_report(_order_pos, _order_ts)

        resend = self._gvsp.stats
        # Read the payload-size register at most once (skip when nothing landed).
        payload = None
        if n_complete and elapsed > 0:
            payload = self._gvcp.read_reg(reg.REG_PAYLOAD_SIZE)

        stats = DownloadStats(
            n_frames=n_complete,
            n_incomplete=len(missing_after),
            incomplete_frame_ids=[start_frame + k for k in missing_after],
            resend_requested=int(resend.resend_requested),
            resend_recovered=int(resend.resend_recovered),
            resend_failed=int(resend.resend_failed),
            recovered_by_retry=recovered_by_retry,
            first_pass_n_complete=first_pass_n_complete,
            n_rounds=n_rounds,
            elapsed_s=elapsed,
            packet_size_used=packet_size,
            bitrate_used=bitrate_mbps,
            n_out_of_order=n_out_of_order,
            n_stride_gaps=n_stride_gaps,
        )
        if payload is not None and elapsed > 0:
            stats.throughput_mbps = n_complete * payload / elapsed / 1e6
        self.last_download_stats = stats

        # Learn the starting bitrate from this download's first pass (auto only).
        # Skip learning when max_duration cut round 0 short so an incomplete
        # first pass caused by the wall-clock limit does not halve the bitrate.
        if self.auto_tune and not explicit_bitrate and n_frames > 0 and not first_pass_timed_out:
            frac = stats.first_pass_n_complete / n_frames
            learned = _learn_bitrate(frac, bitrate_mbps)
            if verbose and learned != bitrate_mbps:
                logger.info("Lowered learned bitrate to %.0f after first-pass drops", learned)
            self.recommended_download_kwargs["bitrate_mbps"] = learned

        if verbose and n_complete:
            fps = n_complete / elapsed if elapsed > 0 else 0
            logger.info(
                "Downloaded %d frames in %.1fs (%d fps, %.1f MB/s)",
                n_complete,
                elapsed,
                fps,
                stats.throughput_mbps,
            )

        if stats.n_incomplete > max_dropped_frames:
            if timed_out:
                raise FrameIntegrityError(
                    f"{stats.n_incomplete} of {n_frames} frames missing when "
                    f"max_duration={max_duration}s was reached after {n_rounds} "
                    f"round(s) (missing frame IDs: {stats.incomplete_frame_ids[:20]}). "
                    f"Raise max_duration, pass max_dropped_frames=N to tolerate gaps, "
                    f"lower bitrate_mbps, or run tune_connection().",
                    stats=stats,
                )
            if n_complete > 0:
                raise FrameIntegrityError(
                    f"{stats.n_incomplete} of {n_frames} frames could not be recovered "
                    f"after {retries} paced retry rounds (missing frame IDs: "
                    f"{stats.incomplete_frame_ids[:20]}). Pass max_dropped_frames=N to "
                    f"tolerate gaps, lower bitrate_mbps, or run tune_connection().",
                    stats=stats,
                )

        if n_complete == 0:
            return (None, []) if return_headers else None

        n_misordered = n_out_of_order + n_stride_gaps
        if verify_order and n_misordered:
            frac = n_misordered / n_complete if n_complete else 0.0
            if frac > order_tolerance:
                raise FrameIntegrityError(
                    f"Frame ordering corruption: {n_out_of_order} out-of-order "
                    f"timestamp step(s) and {n_stride_gaps} strided gap(s) among "
                    f"{n_complete} frames ({frac:.1%} > order_tolerance "
                    f"{order_tolerance:.1%}). Every packet arrived, but the camera "
                    f"returned a mis-ordered or strided sequence (e.g. the "
                    f"packet_delay/low-bitrate decimation). Lower bitrate_mbps or "
                    f"chunk_size, raise order_tolerance, or pass verify_order=False.",
                    stats=stats,
                )
            if verbose:
                logger.warning(
                    "%d minor frame-order anomalies (%.2f%%) within tolerance; see "
                    "last_download_stats.n_out_of_order/n_stride_gaps",
                    n_misordered,
                    100 * frac,
                )

        # Assemble in frame order. Under drops + recovery, arrival order is not
        # frame order, so order by position.
        result = np.stack([by_pos[k][0] for k in sorted(by_pos)])
        self._warn_special_pixels(result, stacklevel=3)
        # Parse before calibration and stripping: the headers live in the rows
        # both of those remove. Index i stays frame i of the returned array.
        headers = _parse_download_headers(result) if return_headers else None
        if convert:
            result = self._apply_calibration(result)
        elif strip_header:
            result = self._strip_headers(result)
        if verbose:
            self._download_diagnostics(result, n_frames, stats)
        if headers is not None:
            return result, headers
        return result

    def _download_range(self, frame_id, count, *, packet_size, bitrate_mbps, resend, timeout):
        """Stream ``count`` consecutive buffer frames from ``frame_id`` in one pass.

        Runs a single fresh stream session for the contiguous range and returns
        ``{offset: (frame, info)}`` for arrived frames, where ``offset`` is the
        0-based index within the range. The GVSP block id restarts at 1 each
        stream session and is assigned sequentially as the camera sends, so
        ``offset = block_id - 1`` holds even when frames inside the range are
        dropped. Frames persist in the camera buffer until :meth:`buffer_clear`,
        so the same range can be re-streamed to recover drops.

        Handles the full download choreography (download mode before the locked
        registers, bitrate cap, packet size / DoNotFragment for jumbo frames)
        and restores every touched register on exit.

        HARDWARE-GATED: the re-stream register sequence and the block-id->offset
        mapping are validated against the camera by the dropped-frame benchmark.
        Isolated here so :meth:`buffer_download`'s adaptive loop is unit-tested
        with this method mocked.
        """
        if count <= 0:
            return {}
        if timeout <= 0:
            timeout = max(count / 200.0 * 1.5 + 5.0, 10.0)

        # Ensure acquisition is stopped before configuring download.
        with suppress(GVCPError):
            self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
        self._clear_buffer_arm_state()
        time.sleep(0.2)

        # Mode MUST be set before the other registers (locked when mode == OFF).
        # Setup writes use _write_reg_retry because under heavy host load a
        # control write can transiently return GENERIC_ERROR; a retry succeeds.
        self._write_reg_retry(
            reg.REG_MEMORY_BUFFER_DOWNLOAD_MODE, reg.MemoryBufferDownloadMode.SEQUENCE
        )

        old_bitrate = None
        try:
            old_bitrate = self._gvcp.read_float(reg.REG_DOWNLOAD_BITRATE_MAX)
            if bitrate_mbps != old_bitrate:
                self._gvcp.write_float(reg.REG_DOWNLOAD_BITRATE_MAX, bitrate_mbps)
        except GVCPError:
            pass

        self._write_reg_retry(reg.REG_MEMORY_BUFFER_DOWNLOAD_FRAME_ID, frame_id)
        self._write_reg_retry(reg.REG_MEMORY_BUFFER_DOWNLOAD_FRAME_COUNT, count)

        # Each stream session restarts the GVSP block id at 1, and this method
        # maps offset = block_id - 1. Under heavy host load the receiver can fall
        # behind and leave a frame from the PREVIOUS session's range queued (or
        # unread in the socket buffer); read first here, it would be mapped to the
        # wrong position in this range (observed as out-of-order/strided frames on
        # large downloads under load). Flush stale residue before streaming. The
        # receiver thread is stopped at this point (the prior session's
        # stop_stream joined it) and the camera is not yet acquiring, so the drain
        # does not race the receiver and cannot discard this session's frames.
        self._gvsp.flush()

        self.start_stream()
        self._gvsp.resend_enabled = resend

        # A non-zero GVSP inter-packet delay (SCPD / packet_delay) makes the
        # camera silently DECIMATE the buffer download by 2 (or more): it throttles
        # transmit while the buffer-read engine runs near the recording rate, so
        # the camera skips frames to stay in sync (contiguous block-ids, timestamps
        # 2x apart). start_stream() applies the user's live streaming packet_delay,
        # which is wrong here. Force SCPD to 0 for the transfer and restore it.
        old_delay_reg = None
        try:
            old_delay_reg = self._gvcp.read_reg(REG_SC_PACKET_DELAY)
            if old_delay_reg != 0:
                self._gvcp.write_reg(REG_SC_PACKET_DELAY, 0)
        except GVCPError:
            old_delay_reg = None

        # Larger packets are IP-fragmented by the camera; clear DoNotFragment so
        # the path does not drop them, and restore the register afterwards.
        old_pkt_reg = None
        if packet_size != 1500:
            old_pkt_reg = self._gvcp.read_reg(REG_SC_PACKET_SIZE)
            new_pkt_reg = (old_pkt_reg & 0xFFFF0000) | (packet_size & SC_PACKET_SIZE_MASK)
            if packet_size > 1500:
                new_pkt_reg &= ~SC_SCPS_DO_NOT_FRAGMENT
            self._write_reg_retry(REG_SC_PACKET_SIZE, new_pkt_reg)
            self._gvsp.packet_size = packet_size

        self._write_reg_retry(reg.REG_ACQUISITION_START, 1)

        out = {}
        stall_timeout = min(10.0, timeout)
        deadline = time.monotonic() + timeout
        stall_deadline = time.monotonic() + stall_timeout
        try:
            for _ in range(count):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = self._gvsp.get_frame_with_info(timeout=min(remaining, 5.0))
                if result is not None:
                    frame, info = result
                    offset = int(info.get("block_id", 0)) - 1
                    if 0 <= offset < count:
                        out[offset] = (frame, info)
                    stall_deadline = time.monotonic() + stall_timeout
                elif time.monotonic() > stall_deadline:
                    break  # no frames for stall_timeout - stream is dead
        finally:
            with suppress(GVCPError):
                self._gvcp.write_reg(reg.REG_ACQUISITION_STOP, 1)
            self._clear_buffer_arm_state()
            time.sleep(0.2)
            if old_bitrate is not None:
                with suppress(GVCPError):
                    self._gvcp.write_float(reg.REG_DOWNLOAD_BITRATE_MAX, old_bitrate)
            with suppress(GVCPError):
                self._gvcp.write_reg(
                    reg.REG_MEMORY_BUFFER_DOWNLOAD_MODE, reg.MemoryBufferDownloadMode.OFF
                )
            if old_pkt_reg is not None:
                with suppress(GVCPError, ValueError):
                    self._gvcp.write_reg(REG_SC_PACKET_SIZE, old_pkt_reg)
                    self._gvsp.packet_size = old_pkt_reg & SC_PACKET_SIZE_MASK
            if old_delay_reg:
                with suppress(GVCPError):
                    self._gvcp.write_reg(REG_SC_PACKET_DELAY, old_delay_reg)
            self._gvsp.resend_enabled = True
            self.stop_stream()
        return out

    def _auto_bitrate_cap(self):
        """Automatic bitrate cap for the current window; see :func:`_auto_bitrate_cap`."""
        try:
            width = self._gvcp.read_reg(reg.REG_WIDTH)
            height = self._gvcp.read_reg(reg.REG_HEIGHT) - 2  # minus the header rows
        except GVCPError:
            return _MAX_AUTO_BITRATE
        return _auto_bitrate_cap(width, height)

    def _probe_max_packet_size(
        self, desired, candidates=None, sequence=0, deadline: float | None = None
    ):
        """Find the largest packet size the path actually delivers.

        Streams a few buffered frames at each candidate size (largest first) and
        returns the first that arrives complete. Verifying real frame delivery is
        robust where a FireTestPacket probe is not: a test packet has no leader or
        trailer, so it never assembles into a frame, which makes such a probe
        report 1500 even on a jumbo-capable path. Requires recorded frames in the
        selected sequence; returns 1500 when it cannot probe (e.g. empty buffer).

        HARDWARE-GATED: exercises the real download path at jumbo sizes. Isolated
        here so :meth:`buffer_download`'s jumbo decision is unit-tested with this
        method mocked.
        """
        if candidates is None:
            candidates = {1500, 4000, 8000, min(desired, 16260)}
        if deadline is not None and deadline - time.monotonic() <= 0:
            return 1500
        try:
            self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_SEQ_SELECTOR, sequence)
            recorded = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_RECORDED_SIZE)
            first_frame_id = self._gvcp.read_reg(reg.REG_MEMORY_BUFFER_SEQ_FIRST_FRAME_ID)
        except GVCPError:
            return 1500
        if recorded <= 0:
            return 1500

        n_probe = min(4, int(recorded))
        gvsp_logger = logging.getLogger("pyGigEVision.gvsp")
        prev_level = gvsp_logger.level
        raised_level = gvsp_logger.getEffectiveLevel() < logging.ERROR
        if raised_level:
            gvsp_logger.setLevel(logging.ERROR)
        try:
            for size in sorted(candidates, reverse=True):
                if size <= 1500:
                    break
                probe_timeout = 5.0
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    probe_timeout = min(5.0, remaining)
                got = self._download_range(
                    first_frame_id,
                    n_probe,
                    packet_size=int(size),
                    bitrate_mbps=1000,
                    resend=False,
                    timeout=probe_timeout,
                )
                if len(got) == n_probe and all(
                    int(info.get("missing_packets", 1)) == 0 for _off, (_frame, info) in got.items()
                ):
                    return int(size)
        finally:
            if raised_level:
                gvsp_logger.setLevel(prev_level)
        return 1500

    @staticmethod
    def _download_diagnostics(data, expected, stats):
        """Log a data-integrity summary using authoritative drop stats.

        Works for any dtype: corruption is reported from *stats*
        (per-frame missing packets), not pixel==0 heuristics, so a
        legitimately 0.0 degree C frame is never misflagged and a dropped
        packet is never missed.
        """
        n = data.shape[0]
        issues = []
        if n < expected:
            issues.append(f"{expected - n} frames never arrived")
        if stats.n_incomplete > 0:
            issues.append(
                f"{stats.n_incomplete} incomplete frames (IDs {stats.incomplete_frame_ids[:10]})"
            )
        if stats.resend_failed > 0:
            issues.append(f"{stats.resend_failed} packet resends failed")

        if issues:
            logger.warning("Data check: %s", ", ".join(issues))
        else:
            logger.info(
                "Data check: OK - %d frames, range [%s-%s], mean %.0f",
                n,
                data.min(),
                data.max(),
                data.mean(),
            )

    def buffer_clear(self) -> None:
        """Clear all recorded sequences from the memory buffer.

        Writes ``1`` to ``REG_MEMORY_BUFFER_CLEAR_ALL``.  The camera wipes
        both the recorded frame data and the partition configuration
        (sequence count, sequence size, pre-MOI count, MOI source) as a
        side effect of the clear.

        To keep the natural ``clear -> record -> download`` cycle working,
        this method automatically re-applies the last-used
        :meth:`buffer_configure` parameters (with a short settle delay)
        after clearing.  If :meth:`buffer_configure` has not been called in
        this session, only the clear register write is performed.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        """
        self._check_connected()
        self._gvcp.write_reg(reg.REG_MEMORY_BUFFER_CLEAR_ALL, 1)

        # Re-apply the last-used partition configuration so a subsequent
        # buffer_record() has a valid partition to record into.
        if self._buffer_config_kwargs is not None:
            # Small settle delay after the clear before re-configuring
            time.sleep(0.1)
            self.buffer_configure(**self._buffer_config_kwargs)

    # ==========================================================
    # GUI
    # ==========================================================

    def live_view(
        self,
        colormap: str = "inferno",
        scale: int = 2,
        reference: str | Path | np.ndarray | None = None,
        boxes: Sequence[tuple[int, int, int, int]] = (),
        edge_percentile: float = 90.0,
        packet_delay: int | None = None,
    ) -> None:
        """Open a live thermal image viewer window.

        Launches the :class:`pyTelops.gui.LiveView` Tk-based viewer, which
        grabs frames from the camera and displays them in real time using the
        specified colormap.  The call blocks until the viewer window is
        closed.

        Requires the ``gui`` optional dependency group::

            pip install pyTelops[gui]

        Parameters
        ----------
        colormap : str, optional
            Matplotlib colormap name applied to the thermal image.
            Default ``"inferno"``.
        scale : int, optional
            Integer upscale factor applied to each dimension of the displayed
            image.  ``2`` (default) doubles the width and height.
        reference : str, pathlib.Path, or numpy.ndarray, optional
            Reference frame or stack (``.npy``, ``.npz``, or 2-D/3-D array)
            whose edges are overlaid in magenta for remounting alignment.
        boxes : sequence of tuple of int, optional
            Reference ROI rectangles ``(r0, r1, c0, c1)`` in image pixels,
            drawn in magenta.
        edge_percentile : float, optional
            Gradient-magnitude percentile threshold in ``(0, 100)`` for
            extracting reference edges. Default ``90.0``.
        packet_delay : int or None, optional
            Inter-packet delay in camera timer ticks for live streaming.
            When ``None`` (default) and no :attr:`packet_delay` was set on
            the camera beforehand, the viewer starts at 1000 ticks and steps
            up automatically if incomplete frames arrive. Pass an integer
            (including ``0``) to fix the delay and disable adaptive step-up.
            The camera's prior setting is restored when the viewer closes.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        ImportError
            If the ``gui`` extra is not installed.
        ValueError
            If *reference*, *boxes*, or *edge_percentile* is invalid or does
            not match the camera resolution, or if *packet_delay* is negative.
        TypeError
            If *packet_delay* is not an integer or ``None``.
        """
        from .gui import LiveView

        viewer = LiveView(
            self,
            colormap=colormap,
            scale=scale,
            reference=reference,
            boxes=boxes,
            edge_percentile=edge_percentile,
            packet_delay=packet_delay,
        )
        viewer.run()

    # ==========================================================
    # Low-level Register Access
    # ==========================================================

    def read_register(self, addr: int) -> int:
        """Read a raw 32-bit integer register value.

        Low-level escape hatch that issues a GVCP ``ReadReg`` command
        directly for a given register address.  Prefer the typed properties
        (e.g. :attr:`frame_rate`, :attr:`integration_time`) for routine use.

        Parameters
        ----------
        addr : int
            32-bit register address (byte offset from the GVCP bootstrap
            base, as defined in :mod:`pyTelops.registers`).

        Returns
        -------
        int
            The 32-bit unsigned integer value read from the register.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera returns an error response for the address.
        """
        self._check_connected()
        return self._gvcp.read_reg(addr)

    def write_register(self, addr: int, value: int) -> None:
        """Write a raw 32-bit integer value to a register.

        Low-level escape hatch that issues a GVCP ``WriteReg`` command
        directly.  Prefer the typed properties for routine use.

        Parameters
        ----------
        addr : int
            32-bit register address (byte offset from the GVCP bootstrap
            base, as defined in :mod:`pyTelops.registers`).
        value : int
            32-bit unsigned integer value to write.

        Raises
        ------
        RuntimeError
            If the camera is not connected, or if *addr* is the stream
            packet size register while acquisition is running.
        GVCPError
            If the camera returns an error response for the address.

        Notes
        -----
        A packet-size write during acquisition can leave the stream channel
        unusable until the camera is power-cycled (issue #28), so it is
        refused. Stop acquisition first.
        """
        self._check_connected()
        if addr == REG_SC_PACKET_SIZE:
            acquiring = self._acquiring
            if not acquiring:
                with suppress(Exception):
                    acquiring = bool(
                        self._gvcp.read_reg(reg.REG_TDC_STATUS) & reg.TDC_ACQUISITION_STARTED
                    )
            if acquiring:
                raise RuntimeError(
                    "Stop acquisition first. A packet-size write during acquisition "
                    "can leave the stream channel unusable until a power cycle "
                    "(issue #28)."
                )
        self._gvcp.write_reg(addr, value)

    def read_float_register(self, addr: int) -> float:
        """Read a register and interpret its bits as an IEEE 754 float.

        Uses :meth:`pyGigEVision.GVCPClient.read_float` to reinterpret
        the raw 32-bit register value as a single-precision float via
        ``struct.unpack``.  Use for camera registers that store floating-
        point values (e.g. frame rate, temperature setpoints).

        Parameters
        ----------
        addr : int
            32-bit register address (byte offset from the GVCP bootstrap
            base, as defined in :mod:`pyTelops.registers`).

        Returns
        -------
        float
            The register value interpreted as an IEEE 754 single-precision
            float.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera returns an error response for the address.
        """
        self._check_connected()
        return self._gvcp.read_float(addr)

    def write_float_register(self, addr: int, value: float) -> None:
        """Write a float value to a register as IEEE 754 bits.

        Uses :meth:`pyGigEVision.GVCPClient.write_float` to pack *value*
        as a single-precision float via ``struct.pack`` before writing.

        Parameters
        ----------
        addr : int
            32-bit register address (byte offset from the GVCP bootstrap
            base, as defined in :mod:`pyTelops.registers`).
        value : float
            Value to write, encoded as an IEEE 754 single-precision float.

        Raises
        ------
        RuntimeError
            If the camera is not connected.
        GVCPError
            If the camera returns an error response for the address.
        """
        self._check_connected()
        self._gvcp.write_float(addr, value)


def _disconnect_all_cameras() -> None:
    """Disconnect every active camera at interpreter exit.

    Releases the control channel and stops acquisition if a script ends
    without calling :meth:`Camera.disconnect`.
    """
    for cam in list(Camera._active_cameras.values()):
        with suppress(Exception):
            cam.disconnect()


atexit.register(_disconnect_all_cameras)

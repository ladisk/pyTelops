Changelog
=========

Version 0.3.2
-------------

- **Added:** ``Camera.max_unsaturated_integration_time()``,
  ``IntegrationProbeStep``, and ``pytelops integration`` (with ``--find-max``)
  to find the longest integration time without saturated pixels using
  bracketing and bisection over live calibrated frames while enforcing
  settling delays and restoring camera state on failure or with
  ``apply=False`` (issue #64).
- **Added:** Telops special-pixel detection (``SpecialPixel``,
  ``SPECIAL_PIXEL_MIN``, ``special_pixel_counts()``) and one-per-call
  ``UserWarning`` / log warnings in ``grab()``, ``acquire()``, and
  ``buffer_download()`` when calibrated frames contain saturation or
  out-of-range tags (such as ``SATURATED=65535``, ``OVER_CAL_RANGE=65533``,
  ``UNDER_CAL_RANGE=65532``), including with ``convert=False``; converted
  float32 frames now map special pixels (``>= 65521``) to ``NaN`` instead of
  bogus scaled temperatures, with NaN-safe live view rendering and focus
  helpers (issues #47, #65).
- **Added:** USB exposure-curve parsing in ``load_calibration_info()`` (with
  ``(EL, MF, FW)`` matching and pre-connect resolution in ``connect()``),
  ``exposure_range_us`` metadata on ``calibration_collections()`` and
  ``calibration_active()``, ``Camera.integration_time_range()``,
  ``Camera.recommended_integration_time()``, and a ``UserWarning`` when
  setting ``cam.integration_time`` outside the active calibration's estimated
  10% to 90% well-fill range (issue #47).
- **Added:** reference overlay in the live viewer (``pytelops live --reference
  --box --edge-percentile``, ``cam.live_view(reference=..., boxes=...,
  edge_percentile=...)``) to align a remounted camera to a prior frame or stack
  with magenta reference edges, optional ROI boxes, and a ``Ref`` toggle / ``r``
  hotkey (issue #57).
- **Added:** ``pytelops doctor --wait [SECONDS]`` (default 60 s when the flag
  is given without a value) and ``run_doctor(..., wait=...)`` to poll discovery
  while a recently powered-on camera finishes booting, re-checking adapters if
  the link comes up during the wait (issue #58).
- **Changed:** ``pytelops doctor`` discovery-failure guidance now advises
  waiting 1 to 2 minutes for a recently powered-on camera to boot before
  suggesting a power cycle, leads with cable and power checks when no Ethernet
  carrier is up, and reports any other Telops cameras that answered when
  ``--ip`` does not match (issue #58).
- **Added:** focus assist in the live viewer (``pytelops live``,
  ``cam.live_view()``): a sharpness score for the full frame or a focus box,
  focus peaking, and a zoom loupe around the cursor.
- **Added:** ``max_duration`` parameter on ``Camera.buffer_download()`` to cap
  total wall-clock download time across probes, chunks, and retries, and
  ``DownloadStats.n_rounds`` to record how many download rounds ran (issue #51).
- **Changed:** ``Camera.buffer_download()`` now logs one per-round ``WARNING``
  summary when frames are missing (including chunk numbers), even with
  ``verbose=False``, and silences expected ``pyGigEVision.gvsp`` warnings
  during the jumbo-packet size probe (issue #51).
- **Fixed:** ``connect()``, ``wait_until_ready()``, readiness checks, setting
  changes that trigger a calibration reload (``integration_time``,
  ``resolution``, ``calibration_mode``), ``start_stream()``, and
  ``acquisition_start()`` now wait or retry through transient ``GENERIC_ERROR``
  and ``BUSY`` responses and calibration/correction TDC flags
  (``TDC_WAITING_FOR_CAL_INIT``, ``TDC_WAITING_FOR_CAL_DATA``,
  ``TDC_WAITING_FOR_IMAGE_CORRECTION``) instead of failing while the camera is
  reloading a calibration (issue #46).
- **Fixed:** ``Camera.nuc()`` now treats temporary ``BUSY`` (``0x8007``) and
  ``GENERIC_ERROR`` (``0x8FFF``) GVCP replies while polling
  ``REG_DEVICE_NOT_READY`` as not ready yet instead of aborting the NUC. Other
  GVCP errors still raise immediately (issue #45).
- **Fixed:** ``pytelops doctor --stream`` no longer skips the stream test when
  memory buffer mode is left on after a buffer recording. It now runs normally
  when the buffer is idle or holding without modifying
  ``REG_MEMORY_BUFFER_MODE``, and warns when the buffer is busy or in download
  mode (issue #55).
- **Fixed:** ``pytelops live`` and ``cam.live_view()`` now exit cleanly on
  Ctrl-C (SIGINT), SIGTERM, and SIGHUP instead of leaving the Tk window
  stuck open (issue #52).
- **Fixed:** ``pytelops live`` and ``cam.live_view()`` no longer blink or draw
  solid-colour frames when packets are dropped. Incomplete frames are now
  discarded while holding the last complete frame on screen and counting
  dropped frames in the status bar. Live view now defaults to
  ``packet_delay=1000`` ticks with automatic step-up (1000, 2000, 5000) when
  incomplete frames accumulate, restores the camera's prior setting on close,
  and accepts ``packet_delay`` / ``--packet-delay`` to override it (issue #61).
- **Added:** ``Camera.read_frame_with_info()`` to return ``(frame, info)``
  including GVSP delivery metadata such as ``complete`` (issue #61).

Version 0.3.1
-------------

- **Fixed:** the first ``buffer_download()`` of a connection read the wrong
  sequence when ``sequence`` was not 0 and the packet size was chosen
  automatically. The jumbo-packet probe selected sequence 0 and did not select
  the requested sequence again, so most frames could not be recovered
  (issue #39).
- **Fixed:** ``last_download_stats`` no longer counts the resends of the
  packet-size probe.
- **Fixed:** ``buffer_download()`` returned strided frames on small windows
  (for example about 12 % at 320x128) because the automatic bitrate was
  1000 Mbit/s for every window size. Above about 750 frames per second the
  camera skips buffer frames. The automatic bitrate is now scaled to the frame
  size: 1000 Mbit/s at full frame, 500 at 320x128, 250 at 320x64. An explicit
  ``bitrate_mbps`` is not changed (issue #38).
- **Changed:** the docs cover Linux connectivity: use a direct cable, the UFW
  rule, the camera IP that changes after a power cycle, and the VPN on Linux.
  The live streaming limit is now "up to around 700 fps at full frame,
  depending on the Ethernet adapter" instead of an untested 760 fps.

Version 0.3.0
-------------

- **Added:** ``pytelops doctor`` checks the host, network, and camera in one
  command and prints a fix for each problem. It is read-only by default.
  ``--stream`` tests frame delivery, ``--json`` prints one JSON object, and the
  exit code is 0 (ok), 1 (warning), or 2 (failure).
- **Added:** ``pytelops mcp`` starts a Model Context Protocol server, so an AI
  assistant such as Claude Code can connect to the camera, change settings,
  grab frames, and record and download buffer sequences. Install it with
  ``pip install "pyTelops[mcp]"``. ``--simulate`` runs it without a camera.
  See :doc:`mcp`.
- **Added:** ``Camera.connect(force_control=False)`` raises ``GVCPError`` at
  once on ``ACCESS_DENIED``. The default ``True`` still waits up to 15 s for a
  stale control lock to expire.
- **Added:** ``grab()``, ``acquire()`` and the live viewer now warn when the
  camera reports acquiring but sends no frames. The warning uses the stream
  statistics of pyGigEVision 0.3 to tell a camera that sends no data from
  packet loss, and points to the troubleshooting page. These changes help
  diagnose issue #28. They do not fix its root cause.
- **Changed:** pyTelops now needs pyGigEVision 0.3.0 or later and uses only its
  public API.
- **Changed:** ``Camera.write_register()`` now refuses to write the stream
  packet size register while acquisition is running. Such a write can leave
  the stream channel unusable until a power cycle (issue #28).
- **Fixed:** ``roi_offset`` failed with ``GVCPError`` (GENERIC_ERROR) on
  the offset write, for example ``cam.roi_offset = (0, 0)`` after
  connect to a camera already at full frame (issue #29). The setter now writes
  only the offsets that change. If a write still fails because CenterImage is
  on, the error says so. If the camera also locks CenterImage on
  (``LockedCenterImage``, new constant ``REG_LOCKED_CENTER_IMAGE``), the error
  says that the window is always centered and the offsets cannot be set. The
  LADISK FAST M3k has this lock.
- **Fixed:** ``start_stream()`` now raises a ``GVCPError`` with a clear
  message when the camera rejects the packet size. The message says whether
  the camera is still acquiring from an earlier session or needs a power
  cycle (issue #28).
- **Fixed:** a script that ends without ``disconnect()`` now releases the
  camera at exit. ``pytelops live`` also handles SIGTERM and SIGHUP, so a
  killed viewer stops acquisition before it exits.

Version 0.2.5
-------------

- **Fixed:** ``grab()`` and ``acquire()`` could return a frame left over from a
  previous session, still sitting in the GVSP receiver's queue. Right after a
  setting change, such as switching ``calibration_mode``, the first grab or two
  came back captured under the old setting (issue #21). Both methods now
  discard queued and buffered residue before waiting for a frame: a full
  receiver flush when the stream was not already running, or a non-blocking
  drain of the output queue when it was.
- **Fixed:** ``Camera.temperature`` and ``info["temperature_c"]`` always read
  0.0 (issue #20). They read address 0xE970, which the camera's GenICam XML
  defines as the external fan speed mode, not a temperature. Both now return
  the detector temperature, the same as ``sensor_temperature("sensor")``. The
  wrong ``registers.REG_DEVICE_TEMPERATURE`` constant is removed; use
  ``REG_DEVICE_TEMPERATURE_SELECTOR`` and ``REG_DEVICE_TEMPERATURE_READOUT``.
- **Fixed:** ``diagnostics()`` reported the mainboard temperature as 0.0 on the
  TS-IR, which has no mainboard sensor. A readout of exactly 0.0 now maps to
  ``None``, like other unsupported locations.

Version 0.2.4
-------------

- **Pre-trigger recordings now keep the frames they were asked for.** The
  camera's ring buffer keeps nothing for the first 2.02 s after acquisition
  starts (measured on a TS-IR, the same at 250 and 1000 fps). A MOI fired
  inside that window is latched, and the sequence then starts at the first
  frame the ring could keep, so the pre-trigger part came out truncated or
  empty. The driver now holds the MOI back until the ring can hold the
  configured ``pre_moi`` frames: ``Camera.BUFFER_RING_WARMUP_S`` (2.05 s)
  plus ``pre_moi / frame_rate`` after arming.
- ``buffer_arm()`` blocks until the ring buffer is ready, so about 2 s plus
  ``pre_moi / frame_rate``. Pass ``wait_ready=False`` for the old immediate
  return.
- ``buffer_record()`` and ``buffer_arm()`` now take about 1.5 s longer than in
  0.2.3 even with ``pre_moi=0``, because the ring dead time applies to the
  sequence start as well.
- New ``buffer_ready_in()`` (seconds left of the ring warm-up, 0 when ready)
  and ``buffer_wait_ready()`` (sleep that long), for callers that schedule the
  event themselves.
- ``buffer_fire_moi()`` warns when it is called before the ring is ready, and
  says how many pre-trigger frames the camera will actually keep. It reads no
  registers, so the event path is a single register write.
- ``buffer_fire_moi()`` raises ``RuntimeError`` when ``buffer_arm()`` was not
  called first. The camera rejects the write while it is not acquiring, so the
  old silent write did nothing.
- ``buffer_arm()`` and ``buffer_record()`` write ``ACQUISITION_STOP`` before
  ``ACQUISITION_ARM``, and raise ``RuntimeError`` if the buffer still reads
  RECORDING 5 s later. The stop write is unconditional, so an unreadable status
  register no longer lets the guard pass. Arming during a recording aborts it:
  the status drops to IDLE, the recorded count stays 0 and the sequence counter
  sticks at 0 until ``buffer_clear()``.
- ``buffer_configure()`` warns when ``moi_source="acquisition_started"`` is
  combined with ``pre_moi > 0``. That MOI fires inside the ring dead time, so
  the pre-trigger window is always empty.
- Verified on hardware (TS-IR, header 12.7): with the MOI fired after the ring
  warm-up, ``buffer_moi_index()`` equals the configured ``pre_moi``, for every
  sequence of a three-sequence recording at 1000 and 2000 fps. Frame ids are
  contiguous and ``buffering_flag`` is ``None``, as expected below header 12.9.
  In the header timestamps the event sits about 7 to 8 ms after the host-side
  ``buffer_fire_moi()`` call, which is the GVCP command latency, so the MOI
  register is the authority for the split index.
- ``buffer_record()`` takes a keyword-only ``wait_for``: a delay in seconds or
  a zero-argument callable that returns at the moment of interest. It runs once
  per sequence, after the ring buffer is ready and before the software MOI is
  fired, so a ``pre_moi`` window can be placed around a real event instead of
  around the arming call. Previously the MOI fired about 0.5 s after arming for
  the first sequence and immediately for the following ones.
- ``buffer_record()`` warns when ``pre_moi > 0`` and no ``wait_for`` is given,
  since the split point is then set by a timer and not by an event. It fires
  the MOI as soon as the ring is ready. Pass ``wait_for=0`` to fire there
  without the warning.
- ``buffer_record()`` raises ``ValueError`` when the configured ``moi_source``
  is not ``"software"``, pointing at ``buffer_arm()`` and ``buffer_wait()``,
  and it now stops acquisition on any exception, so Ctrl-C during a wait no
  longer leaves the camera armed.
- ``buffer_configure()`` rejects a negative ``pre_moi`` or one larger than the
  frames per sequence.
- New example ``examples/08_pretrigger_software_moi.py``: pre-trigger recording
  with a software MOI, through the manual flow and through
  ``buffer_record(wait_for=...)``.

- New module ``pyTelops.header`` parses the 256-byte Telops header every frame
  carries in its two metadata rows: ``FrameHeader``, ``parse_header()``,
  ``parse_headers()`` and the ``BufferingFlag`` enum. The camera writes the
  header at exposure time, so the timestamp in it has no host-side delay. The
  buffering flag exists only from header version 12.9 on and reads as ``None``
  below that.
- ``header_timestamps()`` and ``header_frame_ids()`` read the same fields off a
  raw frame stack with numpy views, for downloads too large to build one object
  per frame.
- ``buffer_download()`` takes ``return_headers=True`` and then returns
  ``(data, headers)``, one header per frame of the array. The headers are parsed
  before calibration and header stripping. A frame whose header does not parse
  gives ``None``, and a single warning reports how many. The paths that return
  no data return ``(None, [])``.
- New ``buffer_moi_frame_id()`` and ``buffer_moi_index()`` report where the
  moment of interest sits in a recorded sequence. ``buffer_moi_index()`` is the
  index of the MOI frame in a full download and equals the configured
  ``pre_moi``.

Version 0.2.3
-------------

- **Fixed silent frame decimation of buffer downloads when a non-zero**
  ``packet_delay`` **is set.** A live-streaming ``packet_delay`` (GVSP
  inter-packet delay / SCPD) was being applied to memory-buffer downloads too,
  where it makes the camera silently return **every other frame** (a 2x, or with
  heavy throttling higher, decimation): the throttled transmit desyncs from the
  camera's buffer-read clock, so it skips frames -- with contiguous block-ids and
  no error, so the data looked valid but was time-aliased (a signal at frequency
  ``f`` appeared at ``2f``). ``buffer_download`` now forces SCPD to 0 for the
  transfer and restores the user's value afterwards, so downloads are correct
  regardless of the live ``packet_delay``. For host-side packet loss during
  download use jumbo packets and/or a lower ``bitrate_mbps`` (both proven), NOT
  ``packet_delay``. Confirmed on hardware (FAST-M3k, firmware 3.1.13.2): with
  ``packet_delay=1000`` the same recording strided before the fix and downloads
  cleanly after.
- **Large buffer downloads are now streamed in chunks (default 1000 frames per
  session).** A single large acquisition session overruns the host receive path
  and the camera's paced readout: an 8000-frame session lost most of its frames
  (thousands incomplete at idle on a USB-GigE host) and returned them
  mis-ordered, whereas sessions of at most a thousand frames come back complete.
  ``buffer_download`` now splits the range into ``chunk_size`` pieces, so large
  downloads are **100% complete** at idle and under CPU load (validated on
  hardware). The recovery loop also no longer paces the bitrate *down* between
  rounds -- a low download bitrate is what makes the camera stride (skip frames),
  so lowering it to fight packet loss was counter-productive; it stays at the
  base rate. Use jumbo packets and/or a lower base ``bitrate_mbps`` for loss.
- ``buffer_download`` now verifies frame **ordering** using the per-frame camera
  leader timestamps and raises ``FrameIntegrityError`` when more than
  ``order_tolerance`` (default 5%) of the frames are mis-ordered, duplicated, or
  strided (new ``verify_order`` parameter, default ``True``). This backstop
  catches gross corruption such as the decimation above (which mis-orders ~half
  the frames) even though every packet arrives complete. A small (~1%)
  irreducible residual of cross-session mis-ordering remains on large downloads
  -- the camera does not halt a download session promptly, so a session's tail
  can leak into the next -- and is recorded and logged but tolerated rather than
  failing every download. The anomaly counts are on ``cam.last_download_stats``
  (``n_out_of_order``, ``n_stride_gaps``); the check is skipped when the camera
  does not populate timestamps. Pass ``order_tolerance=0`` for strict behaviour
  or ``verify_order=False`` to accept frames as delivered.
- **Fixed stale frames leaking between recovery rounds of a buffer download on a
  heavily loaded host.** Each paced recovery round re-streams the still-missing
  frames in a fresh GVSP session, and the session's block id (which restarts at 1)
  is used to place each frame at ``offset = block_id - 1``. Under host CPU
  saturation the GVSP receiver could fall behind and leave a frame from the
  previous session queued -- or unread in the OS socket buffer -- so the next
  session read it first and mapped it to the **wrong position** (packet-complete
  but out-of-order / strided frames, which ``verify_order`` above then reported).
  The receiver now exposes ``flush()`` and ``buffer_download`` drains the frame
  queue, partial frame buffers, and the socket receive buffer at each session
  boundary, so recovery is correct under load. Requires
  ``pyGigEVision>=0.2.2`` (``GVSPReceiver.flush``).
- Added software **power-state control**. ``Camera.standby()`` spins the
  Stirling cooler down while keeping the GVCP connection open;
  ``Camera.power_on(wait=True)`` brings it back and waits for the detector to
  re-cool; and the read-only ``Camera.power_state`` property reports the current
  ``DevicePowerState``. Standby is the way to quiet the camera and cut power
  during genuine idle periods without unplugging it -- coolers have a finite
  cycle life (the camera counts them, see ``diagnostics()``
  ``cooler_power_on_cycles``), so use it for real idle time, not rapid cycling.
- Added ``Camera.reset()`` to issue a firmware reset via ``REG_DEVICE_RESET``
  (0xD340). The camera reboots and the control channel is dropped, so the call
  marks the camera disconnected; reconnect after it reboots. The reboot can bring
  the camera up on a new link-local IP, so ``reset()`` clears the cached address
  and the next ``connect()`` re-discovers it. Prefer ``standby()``/``power_on()``
  for routine idling.
- ``connect()`` / ``wait_until_ready()`` no longer time out while the camera is
  cooling. The old fixed 120 s wait failed on a freshly powered camera (an
  from-ambient cooldown takes minutes) yet made you wait a full two minutes on a
  genuinely absent one. There are now two budgets: a short ``timeout``
  (default 10 s) that applies while the camera is unresponsive or stuck -- so a
  missing camera fails fast -- and a long ``cooling_timeout`` (default 600 s)
  that applies while the camera reports it is actively cooling or initialising
  (from its TDC status). Both are keyword arguments on ``connect()`` and
  ``wait_until_ready()`` (issue #15).
- ``diagnostics()`` now returns ``None`` for temperature locations the camera
  model does not support, as its docstring already promised. On the TS-IR the
  unsupported thermistor locations reported the raw ADC-floor sentinel
  (``-138.3`` C) instead of rejecting the read, leaking through as a bogus
  temperature; it is now detected and mapped to ``None`` (issue #16).

Version 0.2.2
-------------

- First release published to PyPI.
- The pyGigEVision dependency now installs from PyPI (``pyGigEVision>=0.2.1``)
  instead of a git URL; automated CI runs on push and pull request again.
- ``Camera(ip=...).connect()`` now runs a discovery sweep to bind the host
  interface that actually reaches the camera, instead of trusting OS routing.
  On hosts with several link-local interfaces (VPN, Bluetooth, virtual
  adapters) the route by metric could pick a dead interface and the connect
  timed out. Cameras the sweep cannot see fall back to OS routing as before.
- ``discover()`` now finds cameras on every host network interface (USB-to-GigE
  adapters, secondary NICs), via the reworked multi-interface discovery in
  pyGigEVision. Each result carries a ``reachable`` flag and an ``interface_ip``
  recording the host NIC the camera replied on.
- ``Camera()`` now connects through the interface the camera replied on during
  discovery, so a host with multiple link-local NICs no longer needs manual
  interface selection. It also raises an actionable error when the selected
  camera is on no host NIC subnet, instead of failing later with a confusing
  OS error.
- Added ``pyTelops.force_ip(camera, ip, mask, gateway=None)`` to re-home a
  wrong-subnet camera by MAC (GVCP FORCEIP).
- Removed the host-side link-local probe that the multi-interface discovery
  makes redundant. Thanks to Lorenzo Capponi (LolloCappo) for the
  connected-socket interface-detection approach (PR #13) that informed this work.
- Requires the updated pyGigEVision (multi-interface discovery, ``force_ip``).
- ``buffer_download`` now detects dropped and corrupted frames and raises
  ``FrameIntegrityError`` by default when any frame is incomplete. This is a
  behavior change: pass ``max_dropped_frames=N`` to tolerate up to ``N``
  incomplete frames, as older code relied on the method always returning an
  array.
- ``buffer_download`` attaches a ``DownloadStats`` integrity report to
  ``cam.last_download_stats`` (per-frame missing packets, resend counts,
  throughput) so callers can inspect data quality without pixel inspection.
- ``buffer_download`` enables GVSP packet resends during the stream and
  re-downloads incomplete frames from the camera buffer, controlled by the new
  ``resend`` and ``retries`` parameters. It no longer suppresses the
  ``pyGigEVision.gvsp`` packet-loss warnings.
- Corrected the misleading ``packet_size=9000`` guidance. Oversized requests on
  a non-jumbo path are now detected with a FireTestPacket path probe, and the
  download warns and falls back to ``packet_size=1500`` instead of silently
  emitting mostly-zero frames.
- ``buffer_download`` now auto-tunes by default: it probes once per connection
  whether the path carries jumbo frames and learns a download bitrate from
  each transfer's completeness. Pass ``packet_size`` or ``bitrate_mbps`` to
  override, or set ``cam.auto_tune = False`` to disable.
- Added ``tune_connection()`` to probe the link and sweep download settings,
  recommending a stable and fast configuration for the current adapter and
  cable. Includes an opt-in read-only NIC diagnostics pass.
- New public names: ``FrameIntegrityError``, ``DownloadStats``,
  ``ConnectionReport``, ``tune_connection``.

Version 0.2.1
-------------

- Adopt sdypy package template conventions: hatchling build, sphinx-book-theme
  docs on ReadTheDocs, manual changelog, version-sync release script.
- Add full Sphinx documentation: getting started, Camera API reference,
  calibration, streaming and buffer, troubleshooting.
- Add five runnable examples in ``examples/``: connect and grab, continuous
  live view, buffer recording, calibration loading, external trigger.
- Add ``CONTRIBUTING.rst`` and this changelog. Fold the standalone
  troubleshooting guide into the documentation.
- Switch lint from flake8 to ruff (strict superset, includes formatter).
- Polish: NumPy-style docstrings and complete type hints across the Camera
  class and the registers, CLI, and GUI modules.
- No public API changes; the LDAQ Telops plugin and existing user code
  continue to work unchanged.

Version 0.2.0
-------------

- Split the GigE Vision protocol layer into the standalone `pyGigEVision
  <https://github.com/ladisk/pyGigEVision>`_ package. pyTelops becomes the
  Telops vendor layer on top of it.
- ``Camera`` re-exports ``GVCPClient`` and ``GVCPError`` from pyGigEVision for
  back-compatibility.
- 127 unit tests plus 57 hardware tests.

Version 0.1.0
-------------

- Initial Telops camera driver: discovery, control, live streaming, onboard
  buffer recording and download, calibration loading, NUC, diagnostics.

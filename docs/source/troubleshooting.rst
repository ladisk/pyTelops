Troubleshooting
===============

Symptoms, causes, and fixes for the most common issues you may
encounter while using pyTelops.

Run ``pytelops doctor`` first
-----------------------------

Run this command first in every camera session. It prints one line per
check and tells you the fix for each problem.

.. code-block:: bash

   pytelops doctor
   pytelops doctor --wait
   pytelops doctor --json
   pytelops doctor --ip 169.254.1.10 --stream --frames 50

The command is read-only by default. It does not take control of the camera.
It checks:

- USB and Ethernet adapters: driver, USB ID, carrier, MTU, known bad adapters.
- ``net.core.rmem_max`` (Linux).
- Camera discovery, and whether the OS routes the camera IP through the
  adapter that found it.
- Camera state, read without control: TDC status, readiness, stream
  channel, and whether another application holds control.
- The ARP entry for the camera (Linux).

Add ``--wait`` (or ``--wait SECONDS``, default 60) right after switching the
camera on. A freshly powered-on camera needs 1 to 2 minutes to boot before it
answers discovery; ``--wait`` polls discovery until the camera appears instead
of failing while it is still booting. Do not power-cycle a camera that was just
switched on, because power-cycling restarts the boot and cooldown sequence.

Add ``--stream`` to connect and receive ``--frames`` frames (default 20). This
changes camera state. The command connects, applies the pyTelops defaults,
runs free-run acquisition, restores the packet size and delay registers, and
disconnects. It counts incomplete frames and gaps in the block IDs. It is
skipped when trigger mode is on. When memory buffer mode is on and the buffer
is idle or holding, the stream test runs without changing the buffer mode;
when the buffer is busy (recording, updating, transmitting, or defragging) or
in download mode, it warns instead of streaming.

Add ``--json`` for scripts and agents. The command prints one JSON object
with ``summary`` (counts per status), ``problems`` (every warning and
failure), and ``camera`` (IP, MAC, model, serial, firmware, TDC flags).

Exit codes:

- ``0``: all checks are ``ok`` or ``skip``.
- ``1``: at least one warning.
- ``2``: at least one failure.

Camera not found on ``discover()`` / ``connect()``
--------------------------------------------------

**Symptom:** ``discover()`` returns an empty list, or ``cam.connect()``
raises ``RuntimeError: No Telops camera found``.

**Cause:** firewall, wrong network adapter, or the camera is
unreachable.

**Fixes:**

- ``discover()`` now searches every host network interface by default,
  so cameras on USB-to-GigE adapters and secondary NICs are found
  without selecting an interface by hand. Each result dict carries
  ``reachable`` (whether the camera is on a subnet served by one of your
  host NICs) and ``interface_ip`` (the host interface the camera replied
  on). If discovery still returns nothing, work through the fixes below.
- Connect the camera with a direct cable. A building network or wall socket
  usually puts the camera on a different subnet, and the discovery broadcast
  does not get there.
- Do not reuse an old camera IP. The link-local IP changes after every power
  cycle. Run ``pytelops discover`` again.
- If the camera was switched on recently, wait 1 to 2 minutes for it to finish
  booting and run ``pytelops doctor`` again (or ``pytelops doctor --wait``).
  Power-cycling during boot restarts the boot and cooldown sequence.
- If discovery found the camera before and now finds nothing with the link
  up, the camera can be hung. Power-cycle the camera.
- Confirm the camera has a link-local address (``169.254.x.x``) and
  your host has a matching link-local IP on the same Ethernet adapter.
  ``ipconfig`` on Windows, ``ip a`` on Linux.
- Run ``pytelops setup`` as administrator once per environment; it
  prints the Windows firewall rule you need to allow inbound UDP for
  ``python.exe``. Python environment changes (new venv, Anaconda vs
  system Python) require a new rule per binary.
- On Linux, raise the kernel UDP receive buffer:
  ``sudo sysctl -w net.core.rmem_max=16777216``. If UFW is on, allow the
  camera traffic: ``sudo ufw allow in proto udp from 169.254.0.0/16``.
- On Linux with a USB Ethernet adapter, see `Linux USB Ethernet adapters`_.
- Rule out corporate endpoint security per-binary WFP filters. These
  can silently drop UDP for a specific ``python.exe`` even with Windows
  Firewall disabled. Test by running the same code with a different
  Python binary.

VPN virtual adapter shadows the camera adapter
----------------------------------------------

If discovery finds no camera (or only unrelated GigE Vision devices) while
a VPN is running, its virtual link-local adapter is shadowing the Ethernet
adapter that the camera is on. Stop the VPN service and disable its virtual
network adapter from the Windows network settings, then retry discovery.
On Linux, stop the VPN client and check with ``ip -br addr`` that only the
camera adapter has a ``169.254.x.x`` address. Re-enable the VPN once you are
done.

Camera found but not reachable (wrong subnet)
---------------------------------------------

**Symptom:** ``discover()`` lists the camera, but its result dict has
``reachable == False``, and ``Camera().connect()`` raises an actionable
error explaining that the camera is on no host NIC subnet.

**Cause:** the camera came up with an IP address that does not match any
subnet served by your host network interfaces (for example, a static
address from a previous network, or a leftover configuration). There is
no local interface from which the host can talk to it.

**Fix:** re-home the camera onto a reachable subnet with
:func:`~pyTelops.force_ip`, which assigns a new address by MAC, then
re-discover:

.. code-block:: python

   from pyTelops import discover, force_ip

   camera = next(c for c in discover() if not c["reachable"])
   force_ip(camera, "169.254.10.50", "255.255.0.0")
   # The camera reboots its IP stack; wait a moment, then re-discover.

After ``force_ip`` returns, allow about a second for the camera to apply
the new address before calling ``discover()`` again. Choose an address on
one of your host NIC subnets so the re-discovered result is reachable.

Linux USB Ethernet adapters
---------------------------

Some USB Ethernet adapters cause discovery or stream problems on Linux.

**ASIX AX88179 (0b95:1790).** After a replug, the adapter often comes up on
the generic ``cdc_ncm`` driver. Use the vendor driver ``ax88179_178a``. To
switch by hand, select USB configuration 1:

.. code-block:: bash

   echo 1 | sudo tee /sys/bus/usb/devices/<port>/bConfigurationValue

Find ``<port>`` with ``lsusb -t`` or in ``/sys/bus/usb/devices``.

With the vendor driver, ARP to the camera only resolved in promiscuous mode.
Enable it:

.. code-block:: bash

   sudo ip link set <iface> promisc on

To do both steps at each plug-in, install this udev rule:

.. code-block:: bash

   sudo tee /etc/udev/rules.d/90-pytelops-usb-ethernet.rules >/dev/null <<'RULES'
   # ASIX AX88179: vendor driver (configuration 1), not cdc_ncm
   ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0b95", ATTR{idProduct}=="1790", ATTR{bConfigurationValue}!="1", ATTR{bConfigurationValue}="1"
   # ASIX AX88179: promiscuous mode, needed for ARP to the camera
   ACTION=="add", SUBSYSTEM=="net", DRIVERS=="ax88179_178a", RUN+="/usr/bin/ip link set dev $name promisc on"
   RULES
   sudo udevadm control --reload

Then replug the adapter. Check with ``lsusb -t`` (``Driver=ax88179_178a``)
and ``ip link show <iface>`` (``PROMISC``).

**TP-Link USB 3.0 adapter (2357:0601, RTL8153, driver r8152).** This adapter
dropped most stream packets and reset in a loop. The resets stopped when USB
link power management (LPM) was off. Add this kernel parameter:

.. code-block:: text

   usbcore.quirks=0bda:0411:k,2357:0601:k

Do not use this adapter for streaming.

``ACCESS_DENIED`` on reconnect
------------------------------

**Symptom:** After a crashed kernel or ``Ctrl-C``, ``cam.connect()``
prints ``ACCESS_DENIED: waiting for stale CCP lock to expire...`` and
hangs for several seconds.

**Cause:** the previous session held GVCP control (CCP) and didn't
release it cleanly. The camera keeps the old session alive until its
heartbeat timeout expires.

**Fix:** this is normal. Wait up to ~15 seconds -- pyTelops polls the
camera and auto-recovers once the heartbeat timeout elapses. If it
takes longer, power-cycle the camera.

Camera acquires but sends no data
---------------------------------

**Symptom:** The TDC status shows that acquisition has started. GVCP
commands work. ``grab()`` returns ``None`` or the live viewer stays empty.
pyTelops warns that the camera reports acquiring but no complete frame
arrived, and that no stream packet arrived.

If the warning says that stream packets arrive, the cause is packet loss, not
a dead stream channel. See the next section.

**Cause:** Not confirmed. It was seen after sessions that ended abruptly,
and with a faulty Ethernet adapter or driver. The stream channel of the camera
then possibly stays in a bad state.

**Fix:**

1. Stop the program.
2. Power-cycle the camera.
3. Run ``discover()`` again.

The link-local IP address of the camera can change after a power cycle. Use
discovery. Do not reuse the old address.

Live streaming: ``packets unrecoverable`` warnings
--------------------------------------------------

**Symptom:** Live streaming at higher frame rates logs
``Frame N: X/113 packets unrecoverable`` warnings, and frames drop out
or show diagonal artifacts.

**Cause:** at the camera's default packet delay of 0, all ~113 packets
of a frame are sent back-to-back at GigE line rate, a ~1.4 ms burst.
Any host-side hiccup (garbage collection, matplotlib redraw, Qt event
loop jitter) can overflow the kernel UDP receive queue during the
burst.

**Fix:** spread the packets in time via ``cam.packet_delay``:

.. code-block:: python

   cam.packet_delay = 1000   # ~8 us between packets (2 ms per frame)
                             # safe up to ~400 fps

Start with ``1000``; bump to ``2000`` or ``5000`` if you still see
losses under heavy host load. This tunes live streaming and has no effect
on buffer recording (the camera fills its onboard buffer at full speed
regardless). The same ``packet_delay`` does pace buffer downloads, though;
see the buffer-download section below.

Live display lag that grows over time
-------------------------------------

**Symptom:** A live processing loop starts in sync with the scene but
the displayed image drifts further behind real time every second.
Waving your hand and freezing shows a constant delay on the first few
seconds, then an increasingly larger delay after a minute.

**Cause:** the consumer (matplotlib redraws, Qt event loop, scipy
processing, etc.) can't keep up with the camera frame rate. Frames
accumulate in pyTelops's internal GVSP queue and the loop processes
them in order, each one staler than the last.

**Fix:** use ``latest=True`` in the display loop to drain the queue
and always show the most recent frame:

.. code-block:: python

   with cam.acquisition():
       while running:
           frame = cam.read_frame(timeout=0.1, latest=True)
           if frame is not None:
               process_and_display(frame)

This drops intermediate frames during slow periods but keeps
end-to-end latency bounded to one frame period plus one render. Use
``latest=False`` (the default) for measurement or logging where you
need every frame in order.

Buffer download fails or is unreliable
--------------------------------------

**Symptom:** ``cam.buffer_download()`` raises ``FrameIntegrityError``, or
returns data that completed with missing frames.

**Cause:** the download saturates GigE at ~45 MB/s and has effectively
no headroom. Any competing network or CPU load, most commonly a video
call or other heavy real-time network and CPU load, can starve the
receiver enough to drop frames. The camera has no backpressure: it
pushes at the configured bitrate regardless of whether the host is
keeping up.

**What ``buffer_download`` does about it:** the download verifies frame
integrity and self-recovers. It re-streams any frame that arrived
incomplete or never arrived, at a paced lower bitrate, until the
transfer is complete. By default (``max_dropped_frames=0``) it raises
``FrameIntegrityError`` if any frame is still incomplete after recovery;
pass ``max_dropped_frames=N`` to tolerate up to ``N`` incomplete frames
and get the array back. Every call attaches ``cam.last_download_stats``
(a ``DownloadStats`` with ``n_incomplete``, ``throughput_mbps``,
``packet_size_used``, ``bitrate_used``, and more), so you can check
download quality without inspecting pixels. It also auto-tunes by default:
on the first download of a connection it probes once whether the path
carries jumbo frames and learns a download bitrate from each transfer, so
retrying often lets it settle on a working configuration on its own.

**Fixes:**

- Enable jumbo frames: set the camera NIC's MTU to 9000 (and make sure any
  switch in the path supports them). ``buffer_download`` probes for jumbo
  automatically and uses it when the path allows. Far fewer packets per
  frame is the single biggest reliability win when the host or adapter is
  CPU-bound under load.
- Reduce competing load: close a video call or other heavy real-time
  network and CPU load entirely (not just minimize it) before the
  download.
- Find a stable configuration with :func:`~pyTelops.tune_connection`,
  which probes the link and sweeps download settings, then store it with
  ``report.apply(cam)`` for subsequent downloads.
- Raise ``cam.packet_delay`` to pace the download. Inserting gaps
  between packets gives a host or adapter that cannot keep up at full
  rate time to drain its receive queue, at some cost to peak throughput.
- Lower the download bitrate to leave headroom:

  .. code-block:: python

     data = cam.buffer_download(sequence=0, bitrate_mbps=500)

  At 500 Mbps the download takes longer but is much more robust to
  competing load.

- Ensure the camera adapter is on a dedicated Ethernet port, not
  shared with the internet (Wi-Fi for internet, Ethernet for camera).

Firewall rule reset after power cycle
--------------------------------------

**Symptom:** The camera worked before, but after a power cycle or
reboot, ``discover()`` returns nothing or streaming produces only
``packets unrecoverable`` errors.

**Cause:** on some Windows configurations the per-program firewall rule
for ``python.exe`` is reset or removed when the system restarts or
when a Windows Update runs.

**Fix:** re-run ``pytelops setup`` as administrator to restore the rule.
You can verify the rule exists with:

.. code-block:: powershell

   netsh advfirewall firewall show rule name="pyTelops-GVSP"

If the output is empty, the rule was removed. Re-add it manually:

.. code-block:: powershell

   netsh advfirewall firewall add rule name="pyTelops-GVSP" dir=in `
       action=allow protocol=UDP `
       program="C:\path\to\python.exe"

Replace the path with the full path to the Python binary in your active
environment.

Resolution cycling crash
------------------------

**Symptom:** After changing ``cam.resolution`` several times in quick
succession (for example, in a loop or during exploratory use in a
notebook), the camera stops responding and has to be power-cycled.

**Cause:** the camera firmware does not tolerate rapid resolution changes.
Each resolution change triggers a sensor reset sequence; issuing a new
change before the previous reset completes can leave the firmware in an
inconsistent state.

**Fix:** allow at least 1 second between resolution changes. If the
camera is unresponsive, power-cycle it -- the firmware state is reset on
boot and the camera will be ready again after its cooldown sequence
completes (typically 2--3 minutes from a cold start).

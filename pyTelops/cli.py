"""
Command-line interface for pyTelops.

Entry point registered as the ``pytelops`` console script. Each sub-command
maps to a handler function in this module and returns an integer exit code.

Usage::

    pytelops discover     Find cameras on the network
    pytelops info         Show camera configuration
    pytelops grab         Grab a single frame and save to file
    pytelops integration  Read or find the longest unsaturated integration time
    pytelops live         Open live viewer (requires gui extra)
    pytelops setup        Configure OS (firewall rules, MTU)
    pytelops doctor       Check host, network and camera state
    pytelops mcp          Run the MCP server on stdio (requires mcp extra)
"""

from __future__ import annotations

import argparse
import math
import sys


def _non_negative_finite_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {value!r}") from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise argparse.ArgumentTypeError("must be a non-negative finite number")
    return parsed


def cmd_discover(args: argparse.Namespace) -> int:
    """Find cameras on the network and print a summary table."""
    from .camera import discover

    cameras = discover(timeout=args.timeout)
    if not cameras:
        print("No cameras found.")
        return 1

    for i, cam in enumerate(cameras):
        print(f"\n[{i}] {cam.get('manufacturer', '?')} {cam.get('model', '?')}")
        print(f"    IP:      {cam['ip']}")
        print(f"    Serial:  {cam.get('serial', '?')}")
        print(f"    Version: {cam.get('device_version', '?')}")

    print(f"\nFound {len(cameras)} camera(s)")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    """Connect to a camera and print its current configuration."""
    from .camera import Camera

    with Camera(ip=args.ip) as cam:
        info = cam.info
        for key, val in info.items():
            print(f"  {key:20s}: {val}")
    return 0


def cmd_grab(args: argparse.Namespace) -> int:
    """Grab a single frame from the camera and save it to a file."""
    import numpy as np

    from .camera import Camera

    with Camera(ip=args.ip) as cam:
        if args.integration_time:
            cam.integration_time = args.integration_time
        frame = cam.grab(timeout=args.timeout)

    if frame is None:
        print("Failed to grab frame")
        return 1

    output = args.output or "frame.npy"
    if output.endswith(".npy"):
        np.save(output, frame)
    elif output.endswith(".csv"):
        fmt = "%d" if frame.dtype == np.uint16 else "%.4f"
        np.savetxt(output, frame, delimiter=",", fmt=fmt)
    else:
        np.save(output + ".npy", frame)
        output += ".npy"

    print(f"Saved {frame.shape} {frame.dtype} to {output}")
    return 0


def cmd_integration(args: argparse.Namespace) -> int:
    """Read the current integration time or find the longest unsaturated one."""
    import json

    if args.find_max:
        checks: list[tuple[str, bool]] = [
            ("--step must be a finite number > 0", math.isfinite(args.step) and args.step > 0.0),
            ("--frames must be an integer >= 1", args.frames >= 1),
            (
                "--max-bad-fraction must be a finite number in [0, 1]",
                math.isfinite(args.max_bad_fraction) and 0.0 <= args.max_bad_fraction <= 1.0,
            ),
            (
                "--margin must be a finite number >= 0",
                math.isfinite(args.margin) and args.margin >= 0.0,
            ),
            (
                "--settle must be a finite number >= 0",
                math.isfinite(args.settle) and args.settle >= 0.0,
            ),
        ]
        if args.start is not None:
            checks.append(
                (
                    "--start must be a finite number > 0",
                    math.isfinite(args.start) and args.start > 0.0,
                )
            )
        if args.stop is not None:
            checks.append(
                (
                    "--stop must be a finite number > 0",
                    math.isfinite(args.stop) and args.stop > 0.0,
                )
            )
        if (
            args.start is not None
            and args.stop is not None
            and math.isfinite(args.start)
            and math.isfinite(args.stop)
        ):
            checks.append(("--start must be <= --stop", args.start <= args.stop))

        for message, ok in checks:
            if not ok:
                print(f"Error: {message}", file=sys.stderr)
                return 2

    from .camera import Camera

    if not args.find_max:
        with Camera(ip=args.ip) as cam:
            us = cam.integration_time
        if args.json:
            print(json.dumps({"integration_time_us": us}, separators=(",", ":")))
        else:
            print(f"Integration time: {us:g} us")
        return 0

    try:
        with Camera(ip=args.ip) as cam:
            best_us, steps = cam.max_unsaturated_integration_time(
                start_us=args.start,
                stop_us=args.stop,
                step_us=args.step,
                max_bad_fraction=args.max_bad_fraction,
                n_frames=args.frames,
                margin_us=args.margin,
                settle_s=args.settle,
                apply=not args.no_apply,
            )
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {
            "integration_time_us": best_us,
            "steps": [
                {
                    "integration_time_us": s.integration_time_us,
                    "max_count": s.max_count,
                    "special_pixels": {tag.name: cnt for tag, cnt in s.special_pixels.items()},
                    "bad_fraction": s.bad_fraction,
                    "saturated": s.saturated,
                    "n_frames": s.n_frames,
                }
                for s in steps
            ],
        }
        print(json.dumps(payload, separators=(",", ":")))
    else:
        status = "applied" if not args.no_apply else "not applied"
        print(f"Max unsaturated integration time: {best_us:g} us ({status})")
        if steps:
            print(
                f"{'Step':>4s}  {'Time (us)':>10s}  {'Max':>6s}  {'Bad %':>7s}  {'Status':<9s}  Tags"
            )
            for idx, s in enumerate(steps, 1):
                state = "saturated" if s.saturated else "ok"
                tags = (
                    ", ".join(f"{tag.name}={cnt}" for tag, cnt in s.special_pixels.items()) or "-"
                )
                print(
                    f"{idx:4d}  {s.integration_time_us:10.2f}  {s.max_count:6d}  "
                    f"{100.0 * s.bad_fraction:6.2f}%  {state:<9s}  {tags}"
                )
    return 0


def cmd_live(args: argparse.Namespace) -> int:
    """Open the live thermal viewer window (requires the gui extra)."""
    import signal
    import threading

    packet_delay = getattr(args, "packet_delay", None)
    if packet_delay is not None and packet_delay < 0:
        print(
            f"Error: --packet-delay must be non-negative, got {packet_delay}",
            file=sys.stderr,
        )
        return 2

    from .camera import Camera
    from .gui import _validate_edge_percentile, load_reference, parse_box

    edge_percentile = _validate_edge_percentile(getattr(args, "edge_percentile", 90.0))
    raw_boxes = getattr(args, "box", None) or []
    boxes = [parse_box(spec) for spec in raw_boxes]
    ref_arg = getattr(args, "reference", None)
    reference = load_reference(ref_arg) if ref_arg is not None else None

    def _exit_on_signal(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        signums = [signal.SIGTERM]
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signums.append(sighup)
        previous = {n: signal.signal(n, _exit_on_signal) for n in signums}
    try:
        with Camera(ip=args.ip) as cam:
            cam.live_view(
                colormap=args.colormap,
                scale=args.scale,
                reference=reference,
                boxes=boxes,
                edge_percentile=edge_percentile,
                packet_delay=packet_delay,
            )
    finally:
        for n, handler in previous.items():
            signal.signal(n, handler)
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Print OS-specific setup instructions for GigE Vision camera use."""
    import platform

    system = platform.system()

    if system == "Windows":
        print("Windows GigE Vision setup")
        print("=" * 40)
        print()
        print("The following may need admin privileges.")
        print()

        python_exe = sys.executable
        print(f"Python: {python_exe}")
        print()

        # Check firewall rule
        print("1. Firewall rule for GVSP (inbound UDP):")
        print(
            f"   netsh advfirewall firewall add rule "
            f'name="pyTelops-GVSP" dir=in action=allow '
            f'protocol=UDP program="{python_exe}"'
        )
        print()

        # Check network profile
        print("2. Set camera network adapter to Private profile:")
        print("   (Replace 'Ethernet 5' with your adapter name)")
        print("   Set-NetConnectionProfile -InterfaceAlias 'Ethernet 5' -NetworkCategory Private")
        print()

        # Jumbo frames
        print("3. (Optional) Enable jumbo frames for higher throughput:")
        print("   Set MTU to 9000 in adapter properties > Advanced")
        print()

    elif system == "Linux":
        print("Linux GigE Vision setup")
        print("=" * 40)
        print()

        print("1. Increase UDP receive buffer:")
        print("   sudo sysctl -w net.core.rmem_max=16777216")
        print("   sudo sysctl -w net.core.rmem_default=16777216")
        print()

        print("2. (Optional) Enable jumbo frames:")
        print("   sudo ip link set eth0 mtu 9000")
        print()

        print("3. Firewall (if active):")
        print("   sudo ufw allow in proto udp to any port 3956")
        print("   sudo ufw allow in proto udp from 169.254.0.0/16")
        print()

        print("4. USB Ethernet adapters:")
        print("   Some adapters drop stream packets or use the wrong driver.")
        print("   See 'Linux USB Ethernet adapters' in the troubleshooting docs.")
        print()
    else:
        print(f"No setup instructions for {system}")
        return 1

    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Run host and camera diagnostics; exit 0 (ok), 1 (warn) or 2 (fail)."""
    import json

    from . import doctor

    progress = sys.stderr if args.wait > 0 and not args.json else None
    checks, camera = doctor.run_doctor(
        ip=args.ip,
        stream=args.stream,
        frames=args.frames,
        wait=args.wait,
        progress=progress,
    )
    if args.json:
        print(json.dumps(doctor.report_dict(checks, camera), separators=(",", ":")))
    else:
        for c in checks:
            print(doctor.format_line(c))
    return doctor.exit_code(checks)


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run the MCP server on stdio. Nothing but protocol messages may reach stdout."""
    try:
        from .mcp import server
    except ImportError as exc:
        # The mcp extra brings mcp, anyio and pydantic; any of them can be missing.
        if (exc.name or "").split(".")[0] not in {"mcp", "anyio", "pydantic", "pydantic_core"}:
            raise
        print('The MCP server needs the mcp extra: pip install "pyTelops[mcp]"', file=sys.stderr)
        return 1

    server.serve(data_dir=args.data_dir, simulate=args.simulate)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch to the appropriate sub-command handler."""
    parser = argparse.ArgumentParser(
        prog="pytelops", description="pyTelops - Telops thermal camera driver"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_get_version()}")

    sub = parser.add_subparsers(dest="command")

    # discover
    p_disc = sub.add_parser("discover", help="Find cameras on the network")
    p_disc.add_argument("--timeout", type=float, default=2.0)

    # info
    p_info = sub.add_parser("info", help="Show camera configuration")
    p_info.add_argument("--ip", default=None, help="Camera IP (auto-discover)")

    # grab
    p_grab = sub.add_parser("grab", help="Grab a single frame")
    p_grab.add_argument("-o", "--output", default="frame.npy", help="Output file (.npy or .csv)")
    p_grab.add_argument("--ip", default=None)
    p_grab.add_argument(
        "--integration-time", type=float, default=None, help="Integration time in microseconds"
    )
    p_grab.add_argument("--timeout", type=float, default=5.0)

    # integration
    p_int = sub.add_parser(
        "integration", help="Read or find the longest unsaturated integration time"
    )
    p_int.add_argument("--ip", default=None, help="Camera IP (auto-discover)")
    p_int.add_argument(
        "--find-max",
        action="store_true",
        help="Search for the longest integration time without saturated pixels",
    )
    p_int.add_argument(
        "--start",
        type=float,
        default=None,
        metavar="US",
        help="Starting integration time in microseconds",
    )
    p_int.add_argument(
        "--stop",
        type=float,
        default=None,
        metavar="US",
        help="Maximum integration time in microseconds",
    )
    p_int.add_argument(
        "--step",
        type=float,
        default=5.0,
        metavar="US",
        help="Bisection resolution in microseconds (default: 5.0)",
    )
    p_int.add_argument(
        "--max-bad-fraction",
        type=float,
        default=0.0,
        help="Maximum allowed fraction of saturated/out-of-range pixels (default: 0.0)",
    )
    p_int.add_argument(
        "--frames",
        type=int,
        default=5,
        help="Raw frames evaluated per probe step (default: 5)",
    )
    p_int.add_argument(
        "--margin",
        type=float,
        default=0.0,
        metavar="US",
        help=(
            "Safety margin subtracted from the found time in microseconds "
            "(default: 0.0; recommend e.g. 10.0 for long runs where the scene warms up)"
        ),
    )
    p_int.add_argument(
        "--settle",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="Settling delay between integration-time writes in seconds (default: 1.0)",
    )
    p_int.add_argument(
        "--no-apply",
        action="store_true",
        help="Restore original camera settings instead of applying the found time",
    )
    p_int.add_argument("--json", action="store_true", help="Print output as JSON")

    # live
    p_live = sub.add_parser("live", help="Open live viewer")
    p_live.add_argument("--ip", default=None)
    p_live.add_argument("--colormap", default="inferno", help="Colormap name")
    p_live.add_argument("--scale", type=int, default=2, help="Display scale factor")
    p_live.add_argument(
        "--reference",
        default=None,
        metavar="FILE",
        help="Reference frame (.npy or .npz) to overlay as edges",
    )
    p_live.add_argument(
        "--box",
        action="append",
        default=[],
        metavar="R0,R1,C0,C1",
        help="Reference ROI box as r0,r1,c0,c1 in pixels (repeatable)",
    )
    p_live.add_argument(
        "--edge-percentile",
        type=float,
        default=90.0,
        help="Gradient percentile threshold for reference edges (default: 90)",
    )
    p_live.add_argument(
        "--packet-delay",
        type=int,
        default=None,
        help="Inter-packet delay in camera timer ticks (default: auto 1000..5000)",
    )

    # setup
    sub.add_parser("setup", help="Configure OS for GigE Vision")

    # doctor
    p_doc = sub.add_parser("doctor", help="Check host, network and camera state")
    p_doc.add_argument("--ip", default=None, help="Camera IP (default: first discovered)")
    p_doc.add_argument("--json", action="store_true", help="Print one JSON object")
    p_doc.add_argument(
        "--stream", action="store_true", help="Connect and test frame delivery (changes state)"
    )
    p_doc.add_argument("--frames", type=int, default=20, help="Frames for --stream (default 20)")
    p_doc.add_argument(
        "--wait",
        nargs="?",
        type=_non_negative_finite_float,
        const=60.0,
        default=0.0,
        metavar="SECONDS",
        help="Retry discovery for up to SECONDS while the camera boots (default 60 when flag is given without a value)",
    )

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run the MCP server on stdio (requires the mcp extra)")
    p_mcp.add_argument(
        "--data-dir", default="./pytelops-data", help="Where grabs and downloads are saved"
    )
    p_mcp.add_argument(
        "--simulate", action="store_true", help="Use a simulated camera (no hardware needed)"
    )

    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    commands = {
        "discover": cmd_discover,
        "info": cmd_info,
        "grab": cmd_grab,
        "integration": cmd_integration,
        "live": cmd_live,
        "setup": cmd_setup,
        "doctor": cmd_doctor,
        "mcp": cmd_mcp,
    }

    return commands[args.command](args)


def _get_version() -> str:
    try:
        from . import __version__

        return __version__
    except ImportError:
        return "unknown"


if __name__ == "__main__":
    sys.exit(main())

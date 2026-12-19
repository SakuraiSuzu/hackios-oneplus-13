#!/usr/bin/env python3
"""Build or upload an iOS RAM-boot payload for OnePlus 13 (dodge / SM8750).

build-payload is offline. run requires the USB loader from boot-dodge-ramboot.img.
The system image is uploaded separately; the payload contains XNU and the helper disk.

Usage:
  1. Check loader status and EFI memmap log:
       python tools/ramboot.py status

  2. Build XNUP payload only (no USB touch):
       python tools/ramboot.py build-payload \\
           --kernel local/artifacts/kernel/dodge-xnu-12377.bin \\
           --helper-apfs local/images/root26.apfs \\
           --profile adaptive-display --ram-gib 14 --display-buffering double \\
           --out local/images/payload-dodge.bin

  3. Full RAM-boot once phone is already in xnuloader:
       python tools/ramboot.py run \\
           --system-apfs local/images/system26.apfs \\
           --helper-apfs local/images/root26.apfs \\
           --kernel local/artifacts/kernel/dodge-xnu-12377.bin \\
           --profile adaptive-display --ram-gib 14 --display-buffering double
"""
from __future__ import annotations

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

if __package__:
    from .cli_compat import renamed_option
    from .dodge_usb import MAX_DOWNLOAD, USB_CHUNK, RamLoader, open_loader
else:
    from cli_compat import renamed_option
    from dodge_usb import MAX_DOWNLOAD, USB_CHUNK, RamLoader, open_loader


DEFAULT_WINDOW = "340000000"  # 13 GiB on the 24 GiB PJZ110
LEGACY_MAX_WINDOW = 14 << 30
EXTENDED_WINDOW = 16 << 30      # opt-in: matching PJZ110 loader and XNU only
DISPLAY_WINDOWS = (LEGACY_MAX_WINDOW, EXTENDED_WINDOW)
# Sun v2, speed bin 232: 1100 MHz is the highest stock .402 level.
# The kernel caps other bins at the shared levels and retains thermal limits.
GPU_LEVELS = {607: 7, 832: 10, 1100: 14}
WINDOW_ALIGNMENT = 32 << 20
RESIDENT_OFFSET = 128 << 20
KERNEL_RESERVE = 768 << 20
ADAPTIVE_MARKER = b"cpufreq: dodge idle tick ready"
KMEM_MARKER = b"dodge: zone VA 12 GiB for resident md0"
EXTENDED_MARKER = b"dodge: resident 16 GiB, zone VA 10 GiB"
FRAME_SOURCE_MARKER = b"dodge: display source held through copy"
# Native modes never request a smaller framebuffer. Only the two explicit
# comparison modes below use the panel scaler.
SCALED_SIZES = {"large": (1200, 2640), "larger": (1080, 2376)}
DEFAULT_DISPLAY = "native-4x"
DISPLAY_MODES = (DEFAULT_DISPLAY, "native", *SCALED_SIZES)
NATIVE_UI_ARG = "dodge_ui_scale=4"
# The loader and shipped kernels consume the original numeric fb_flip values.
DISPLAY_BUFFERING = {"single": 0, "probe": 1, "double": 2}
DOUBLE_BUFFER_MARKER = b"dodge: native double buffer active"
DIRECT_MARKERS = (b"dodge: direct splash check", b"dodge: direct stopped", b"AA569 frame retirement",
                  b"dodge: direct %u confirmed", b"dodge: native pipeline")
RADIO_MARKERS = (b"dodge: Ganges 2.0 verified on SE14", b"dodge: Peach v2 RC0 SID 1401",
                 b"dodge: Peach v2 17cb:110e", b"OnePlus 13 Peach v2")
RADIO_ARGS = ("dodge_radio=1 pcie=10 pcie_power=1 pcie_aop_pdc=1 pcie_sleep_clock=board pcie_fw=2 "
              "wifi_station=1 wifi_quiet=1 pcie_bt_en=1 bt=4 bt_baud=3000000")
BATTERY_ARGS = "batt_dsp=4 batt_dsp_wait=20"
BATTERY_MARKER = b"dodge: .402 ADSP PMIC reader started"
PERF_TRIALS = {"foreground": 1, "seven": 2, "poster-room": 3, "ab-probe": 4,
               "ab-load": 5, "ceiling": 6, "placement": 7, "cpu-observe": 8, "draw-slots": 9,
               "ab-floor": 10, "target-bands": 11, "return-window": 12, "idle-big": 13, "native-fit": 14,
               "switcher-cache": 15, "page-lead": 16, "clock-pattern": 17, "poster-five": 18,
               "late-fp16": 19, "compositor-air": 20}
HAPTIC_MODES = {"identify": 1, "pulse": 2, "ios": 3}
CAMERA_BURST = {"supplies": 1, "sensor": 2, "link": 3, "packets": 4, "fabric": 5, "map": 6, "frame": 7,
                "video": 8, "preview": 9}
HAPTIC_MARKERS = (b"dodge: haptic PMIH010X v1 ", b"dodge: haptic PCM ready ",
                  b"dodge: haptic burst v1 ", b"dodge: haptic exit v1 ")
PERF_MARKERS = (b"dodge: performance trial ", b"dodge: placement v1 ", b"dodge: foreground v1 ",
                b"dodge: poster admission ", b"dodge: GMU AB v1 ", b"dodge: activity v1 ", b"dodge: bus v1 ",
                b"dodge: GBIF v1 ")
ADAPTIVE_REFRESH_MARKERS = (b"dodge: AA569 120 Hz confirmed", b"dodge: LTPO demand transfers verified",
                            b"dodge: refresh handoff sync", b"dodge: frame source changed",
                            b"dodge: starting AA569 display after platform services")
# Stage 14 needs the SM8750 mode that completes the GMU buffer request.
# Metal also needs the framebuffer to publish the native accelerator plugin.
BASE_CMDLINE = (
    "rootdev=md0 launchd_unsecure_cache=1 buttons=1 "
    "adreno8=23 adreno8_keep=1 adreno8_return=0 adreno8_speed={speed} synaptics=1 "
    "bootcpu=5 cpus=4 adreno8_secure_preflight=4 metal=1"
)
# Keep the original unprofiled memory/clock settings with the native 4x UI.
DEFAULT_CMDLINE = BASE_CMDLINE.format(speed=1) + " vm_compression_limit=131072 " + NATIVE_UI_ARG

XNUP_MAGIC = 0x50554E58
PAYLOAD_CONTAINER_MAX = 0x03700000  # 57,671,680 bytes
DEFAULT_BLOCK_MIB = 256


def window_bytes(value: str, system_bytes: int = 0) -> int:
    """Check the same geometry as xnuloader's ramdisk_begin before transfer."""
    if not re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,16}", value):
        raise ValueError("window must be hexadecimal")
    size = int(value, 16)
    if size == EXTENDED_WINDOW:
        if system_bytes and not (10 << 30) <= system_bytes <= (11 << 30):
            raise ValueError("16 GiB requires a 10–11 GiB resident system disk")
    elif size > LEGACY_MAX_WINDOW or size % WINDOW_ALIGNMENT:
        raise ValueError("window must be 32 MiB aligned, at most 14 GiB or exactly 16 GiB")
    available = size - RESIDENT_OFFSET - KERNEL_RESERVE
    if available <= 0 or system_bytes > available:
        raise ValueError("window must fit the system disk plus 128 MiB offset and 768 MiB kernel reserve")
    return size


def desktop_cmdline(window: int, adaptive: bool, *, rebalance: bool = False,
                    recover: bool = False, display: str = DEFAULT_DISPLAY,
                    display_buffering: str | None = None, gpu_mhz: int = 607,
                    protect_frame_source: bool = False, adaptive_refresh: bool = False, scanout: str | None = None,
                    hold_surfaces: bool = False, direct_display: bool = False,
                    radio_mac: str | None = None, camera_id: bool = False,
                    battery_dsp: bool = False, boot_utc: int | None = None, speakers: bool = False,
                    gesture_test: bool = False, gesture_timing: bool = False, motion_profile: bool = False,
                    camera_mode_check: bool = False,
                    camera_receiver_check: bool = False, perf_trial: str | None = None,
                    haptic: str | None = None, camera_burst: str | None = None,
                    brightness_dcs: bool = False, keep_aperture: bool = False) -> str:
    # Saved R9/R10 host scripts call this function directly using the old keywords.
    if scanout is not None:
        if display_buffering is not None and display_buffering != scanout:
            raise ValueError("conflicting display buffering modes")
        display_buffering = scanout
    protect_frame_source = protect_frame_source or hold_surfaces
    if direct_display and not adaptive_refresh:
        raise ValueError("--direct-display requires --adaptive-refresh")
    if speakers and not battery_dsp:
        raise ValueError("--speakers requires the shared --battery-dsp transport")
    if haptic is not None and (haptic not in HAPTIC_MODES or not battery_dsp or perf_trial):
        raise ValueError("haptic trial requires battery telemetry and an isolated board profile")
    if gesture_test and not direct_display:
        raise ValueError("--gesture-test requires the native direct display test profile")
    if (gesture_timing or motion_profile) and not gesture_test:
        raise ValueError("gesture timing and motion profiling require --gesture-test")
    if perf_trial is not None and (perf_trial not in PERF_TRIALS or not battery_dsp or
                                   not (gesture_timing or motion_profile) or gpu_mhz != 1100):
        raise ValueError("performance trial requires --battery-dsp, gesture timing and --gpu-max-mhz 1100")
    if camera_burst is not None and (camera_burst not in CAMERA_BURST or not battery_dsp or perf_trial or
                                     haptic not in (None, "identify")):
        raise ValueError("camera burst requires battery telemetry without a drive or performance trial")
    camera_receiver_check = camera_receiver_check or bool(camera_burst)
    camera_mode_check = camera_mode_check or camera_receiver_check
    if (radio_mac is not None or camera_id or camera_mode_check or battery_dsp or boot_utc is not None) and (
            window != EXTENDED_WINDOW or not display_buffering):
        raise ValueError("board peripherals require the 16 GiB native display profile")
    if adaptive_refresh:
        if display_buffering != "double" or window != EXTENDED_WINDOW:
            raise ValueError("--adaptive-refresh requires --ram-gib 16 and --display-buffering double")
        protect_frame_source = True
    # No register tracing on submissions or 20-second observation loop at boot.
    if gpu_mhz not in GPU_LEVELS or (display_buffering is None and (gpu_mhz != 607 or window == EXTENDED_WINDOW)):
        raise ValueError("16 GiB or a higher GPU ceiling requires adaptive-display")
    if protect_frame_source and display_buffering != "double":
        raise ValueError("--protect-frame-source requires --display-buffering double")
    cmdline = BASE_CMDLINE.format(speed=GPU_LEVELS[gpu_mhz] if adaptive else 1)
    if perf_trial == "seven":
        cmdline = cmdline.replace(" cpus=4 ", " cpus=7 ")
    cmdline += " adreno8_pause=0 adreno8_watch=0"
    # On dodge only the SMMU table walker advertises dma-coherent. Use the
    # driver's explicit synchronization path for the recovery experiment.
    if display_buffering is not None:
        if not (adaptive and rebalance and recover and window in DISPLAY_WINDOWS and display == "native-4x"):
            raise ValueError("adaptive-display requires native-4x and a 14 or 16 GiB window")
        cmdline += f" gpu_coherent=1 gpu_recover=1 fb_dcs={4 if brightness_dcs else 0} fb_flip={DISPLAY_BUFFERING[display_buffering]}"
        if protect_frame_source:
            cmdline += " dodge_surface_hold=1"
        if adaptive_refresh:
            cmdline += " dodge_adaptive_refresh=1 dl_max=1"
        if direct_display:
            # The AA569 reaper must run as soon as the last line retires.
            # R25 measured two 25 s windows at 113 FPS at this priority.
            cmdline += " dodge_direct=1 fb_threads=2 outbox_mb=16 fb_pri=92"
        if gesture_test:
            cmdline += " dodge_gestures=1"
            if gesture_timing or motion_profile:
                cmdline += " dodge_timing=1"
            if motion_profile:
                cmdline += " xfm_log=1"
        if camera_id or camera_mode_check:
            cmdline += " dodge_camera_id=1"
        if camera_mode_check:
            cmdline += " dodge_camera_mode=7"
        if camera_receiver_check:
            cmdline += " dodge_camera_rx=1"
        if camera_burst:
            cmdline += f" dodge_burst={CAMERA_BURST[camera_burst]}"
            if camera_burst == "preview":
                cmdline += " cam=5"
        if radio_mac is not None:
            if not re.fullmatch(r"(?i)[0-9a-f][26ae](?::[0-9a-f]{2}){5}", radio_mac):
                raise ValueError("Wi-Fi requires a locally administered unicast address")
            cmdline += f" {RADIO_ARGS} wifi_mac={radio_mac.lower()}"
        if battery_dsp:
            cmdline += " " + BATTERY_ARGS
        if speakers:
            cmdline += " dodge_sound=1"
        if keep_aperture:
            cmdline += " dodge_keep_aperture=1"
        if haptic:
            cmdline += f" dodge_haptic={HAPTIC_MODES[haptic]}"
        if boot_utc is not None:
            if not 1700000000 <= boot_utc < 4102444800:
                raise ValueError("--boot-utc requires Unix seconds in the supported RTC range")
            cmdline += f" dodge_utc={boot_utc}"
    else:
        cmdline += " gpu_coherent=0 gpu_recover=1" if recover else " gpu_coherent=1"
    cmdline += " vm_compressor_codec=1"
    if window in DISPLAY_WINDOWS:
        # R22 hit the input-page cap with 400 MiB in the 1 GiB pool.
        # Permit 4:1 on the full board profile without growing its VA.
        multiplier = 4 if radio_mac is not None or battery_dsp else 2
        cmdline += f" vm_compression_limit=65536 kern.compressor_pool_multiplier={multiplier}"
    else:
        cmdline += " vm_compression_limit=131072"
    if adaptive:
        # The frequency ceiling does not override the thermal and idle policy.
        cpu_mhz = 3100 if perf_trial in ("foreground", "ceiling") else 2500
        cmdline += f" cpufreq=1 cpufreq_mhz={cpu_mhz}"
    if perf_trial:
        cmdline += f" dodge_perf={PERF_TRIALS[perf_trial]}"
        if motion_profile:
            cmdline += " gpu_tl=1 gpu_log=1"
    if rebalance:
        cmdline += " dodge_kmem=1"
    if display == "native-4x":
        cmdline += " " + NATIVE_UI_ARG
    elif display != "native":
        width, height = SCALED_SIZES[display]
        cmdline += f" fbwidth={width} fbheight={height} fbpitch=460"
    return cmdline


# Retained for host scripts that control stock fastboot and older trial logs.
# The RAM upload itself never spawns a process.
def run_fastboot(
    fastboot_exe: str,
    args: list[str],
    serial: str | None = "xnuloader",
    timeout: int = 30,
    echo: bool = True,
) -> str:
    cmd = [fastboot_exe]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if echo and proc.stdout:
        print(proc.stdout, end="", flush=True)
    if proc.returncode != 0 or "FAILED" in proc.stdout:
        raise RuntimeError(f"fastboot failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout.strip()}")
    return proc.stdout


def getvar(fastboot_exe: str, name: str, serial: str = "xnuloader") -> str:
    out = run_fastboot(fastboot_exe, ["getvar", name], serial=serial, timeout=15, echo=False)
    m = re.search(r"(?:^|\n)(?:\(bootloader\)[ \t]*)?" + re.escape(name) + r":[ \t]*([^\r\n]*)", out)
    if not m:
        raise RuntimeError(f"xnuloader did not report {name}:\n{out}")
    return m.group(1).strip()


def require_idle(loader: RamLoader, window: int, native_4x: bool = True) -> None:
    state = loader.getvar("result")
    if state != "idle":
        raise RuntimeError(f"Expected idle xnuloader before upload, got {state!r}")
    if not re.fullmatch(r"dodge-(?:zw|ram)-[0-9]+", loader.getvar("version-bootloader")):
        raise RuntimeError("Expected a OnePlus 13 USB RAM loader")
    if loader.getvar("ramdisk-protocol") != "1":
        raise RuntimeError("loader lacks RAM upload protocol 1")
    if native_4x and loader.getvar("dodge-ui-scale") != "4":
        raise RuntimeError("loader does not support native-4x on this panel")
    if window == EXTENDED_WINDOW and loader.getvar("dodge-ram16") != "1":
        raise RuntimeError("loader does not support the 16 GiB resident layout")
    if loader.getvar("boot-menu") != "off" or loader.getvar("watchdog") != "armed":
        raise RuntimeError("Unexpected boot menu or watchdog state")


def check_ramdisk_state(
    fastboot_exe: str | RamLoader, expected_state: str, received: int, total: int, window: int, serial: str = "xnuloader"
) -> None:
    raw = (getvar(fastboot_exe, "ramdisk-state", serial=serial) if isinstance(fastboot_exe, str)
           else fastboot_exe.getvar("ramdisk-state"))
    fields = raw.split()
    if (
        len(fields) != 4
        or fields[0] != expected_state
        or not all(re.fullmatch(r"[0-9A-Fa-f]{1,16}", value) for value in fields[1:])
        or [int(v, 16) for v in fields[1:]] != [received, total, window]
    ):
        raise RuntimeError(
            f"unexpected ramdisk-state: got {raw!r}, "
            f"expected '{expected_state} {received:x} {total:x} {window:x}'"
        )


def encode_xnup_payload(
    kernel_path: Path,
    root_apfs_path: Path,
    cmdline: str,
    identity: str = "v57",
    memsize_hex: str = DEFAULT_WINDOW,
    checkpoint: str = "",
    usb: bool = True,
) -> bytearray:
    """Assemble an XNUP payload compatible with xnuloader/mkpayload.py."""
    if "\0" in cmdline:
        raise ValueError("cmdline must not contain NUL bytes")
    args = cmdline.split()
    scales = [arg for arg in args if arg.startswith("dodge_ui_scale=")]
    if scales:
        if scales != [NATIVE_UI_ARG] or identity != "v57":
            raise ValueError("native-4x requires v57 and exactly one dodge_ui_scale=4")
        if any(arg.startswith(("fbwidth=", "fbheight=", "fbscale=", "fbpitch=")) for arg in args):
            raise ValueError("native-4x cannot be combined with framebuffer overrides")

    body = bytearray(8)  # reserve the header; WinUSB will send this buffer directly

    def add(name: str, data: bytes) -> None:
        if not (1 <= len(name) <= 15) or not name.isascii():
            raise ValueError(f"invalid entry name: {name!r}")
        body.extend(struct.pack("<16sII", name.encode("ascii"), len(data), 0))
        body.extend(data)
        pad = (-len(data)) % 16
        if pad:
            body.extend(b"\x00" * pad)

    kernel = kernel_path.read_bytes()
    window = window_bytes(memsize_hex) if memsize_hex else 0
    if window == EXTENDED_WINDOW:
        required = {"dodge_kmem=1", NATIVE_UI_ARG, "gpu_recover=1", "gpu_coherent=1"}
        dcs = [s for s in args if s.startswith("fb_dcs=")]
        if (not required.issubset(args) or dcs not in (["fb_dcs=0"], ["fb_dcs=4"]) or
                not any(s.startswith("fb_flip=") for s in args) or
                len({s.split("=", 1)[0] for s in args}) != len(args) or len(cmdline.encode()) >= 896):
            raise ValueError("16 GiB requires the native-4x adaptive-display settings")
        if EXTENDED_MARKER not in kernel:
            raise ValueError("kernel lacks the 16 GiB resident layout")
    if any(arg.startswith("cpufreq=") and arg != "cpufreq=0" for arg in args):
        if ADAPTIVE_MARKER not in kernel:
            raise ValueError("cpufreq requires a dodge kernel built with the SM8750 governor patch")
    if "dodge_kmem=1" in args:
        if window not in (13 << 30, *DISPLAY_WINDOWS):
            raise ValueError("dodge_kmem requires a 13 or 14 GiB window or the 16 GiB experiment")
        if KMEM_MARKER not in kernel or b"dodge: no memory for signature blob" not in kernel:
            raise ValueError("dodge_kmem requires a dodge kernel with the resident memory patch")
    if "gpu_recover=1" in args and b"GPU recovery completed; submissions resumed" not in kernel:
        raise ValueError("kernel lacks the Adreno recovery path")
    flips = [arg for arg in args if arg.startswith("fb_flip=")]
    refresh = [arg for arg in args if arg.startswith("dodge_adaptive_refresh=")]
    direct = [arg for arg in args if arg.startswith("dodge_direct=")]
    trials = [a for a in args if a.partition("=")[0] == "dodge_perf"]
    cpu_count = "cpus=4"
    if trials:
        trial = next((key for key, val in PERF_TRIALS.items() if trials == [f"dodge_perf={val}"]), None)
        if trial == "seven":
            cpu_count = "cpus=7"
        ceiling = "cpufreq_mhz=3100" if trial in ("foreground", "ceiling") else "cpufreq_mhz=2500"
        required = {"dodge_gestures=1", "dodge_timing=1", "dodge_direct=1", "cpufreq=1",
                    "adreno8_speed=14", "batt_dsp=4", "gpu_recover=1", cpu_count, ceiling}
        incompatible = ("adreno8_preempt", "adreno8_inflight", "adreno8_direct_ring", "adreno8_floor",
                        "adreno8_touch_ms", "adreno8_gmuclk", "adreno8_ifpc", "ax_rm", "ax_rt")
        if (not trial or window != EXTENDED_WINDOW or not required.issubset(args) or
                (trial == "seven" and b"dodge: seven-core PMIC reader v1" not in kernel) or
                (trial == "ab-floor" and b"dodge: partial v1 " not in kernel) or
                (trial == "target-bands" and b"dodge: target capacity v1 " not in kernel) or
                (trial == "return-window" and (b"dodge: return window v1 " not in kernel or
                                               b"dodge: wire v1 " not in kernel)) or
                (trial == "idle-big" and b"dodge: frequency inversion v1 " not in kernel) or
                (trial == "native-fit" and b"dodge: native fit v1 " not in kernel) or
                (trial == "page-lead" and not all(s in kernel for s in
                                                  (b"dodge: page lead v1 ", b"dodge: paging v1 ", b"dodge: wire v1 "))) or
                any(a.partition("=")[0] in incompatible for a in args) or
                not all(m in kernel for m in PERF_MARKERS)):
            raise ValueError("performance trial needs its matching kernel and isolated timed native RAM profile")
    if any(a.startswith("dodge_sound=") for a in args) and (
            "dodge_sound=1" not in args or "batt_dsp=4" not in args or
            b"OnePlus LPASS read-only PCM" not in kernel or b"OnePlus 13 stereo ready" not in kernel):
        raise ValueError("OnePlus stereo requires the PJZ110 speaker kernel and PMIC transport")
    if any(a.startswith(("batt_dsp=", "batt_dsp_wait=")) for a in args):
        if (window != EXTENDED_WINDOW or BATTERY_MARKER not in kernel or
                not {*BATTERY_ARGS.split(), "rootdev=md0", "bootcpu=5", cpu_count, "adreno8=23",
                     "adreno8_keep=1", "adreno8_return=0", "metal=1"}.issubset(args) or
                any(a.startswith(("ufs=", "adsp=", "battery=", "root_apfs=")) for a in args)):
            raise ValueError("battery DSP requires the .402 PMIC kernel and the 16 GiB RAM profile")
    for arg in args:
        if arg.startswith("dodge_utc=") and (
                window != EXTENDED_WINDOW or b"dodge: RAM boot UTC" not in kernel or
                not re.fullmatch(r"dodge_utc=[1-9][0-9]{9}", arg) or
                not 1700000000 <= int(arg.split("=")[1]) < 4102444800):
            raise ValueError("invalid RTC value or kernel without RAM boot UTC support")
    if any(a.startswith(("pcie=", "dodge_radio=", "bt=")) for a in args):
        mac = [a for a in args if a.startswith("wifi_mac=")]
        if (window != EXTENDED_WINDOW or not set(RADIO_ARGS.split()).issubset(args) or
                not all(s in kernel for s in RADIO_MARKERS) or len(mac) != 1 or
                not re.fullmatch(r"wifi_mac=[0-9a-f][26ae](?::[0-9a-f]{2}){5}", mac[0]) or
                any(a.startswith(("lowdma=", "lowdma_mb=", "pcie_bdf=", "wifi_join=", "net_wireless=")) for a in args)):
            raise ValueError("radio requires the PJZ110 Peach v2 kernel, Ganges and loader-provided DMA")
    if any(a.startswith("dodge_camera_id=") for a in args) and (
            "dodge_camera_id=1" not in args or window != EXTENDED_WINDOW or b"dodge: main camera GPIO115/116" not in kernel):
        raise ValueError("camera identification requires the PJZ110 main camera probe")
    if direct and (direct != ["dodge_direct=1"] or not refresh or "dl_max=1" not in args or
                   any(a.startswith(("fb_diff=", "rec_", "touch_lat=")) for a in args) or
                   not all(marker in kernel for marker in DIRECT_MARKERS)):
        raise ValueError("direct display requires AA569 retirement support, adaptive refresh and no recording")
    if refresh:
        if (refresh != ["dodge_adaptive_refresh=1"] or window != EXTENDED_WINDOW or
                "dodge_surface_hold=1" not in args or flips != ["fb_flip=2"] or
                any(s.startswith(("fb_hz=", "fb_ca_hz=", "fb_queue=", "fb_filter=")) for s in args)):
            raise ValueError("adaptive refresh requires 16 GiB and protected double buffering without timing overrides")
        if not all(marker in kernel for marker in ADAPTIVE_REFRESH_MARKERS):
            raise ValueError("kernel lacks the AA569 adaptive refresh path with platform services started first")
    if "dodge_surface_hold=1" in args:
        if flips != ["fb_flip=2"] or "fb_filter=2" in args or FRAME_SOURCE_MARKER not in kernel:
            raise ValueError("--protect-frame-source needs a compatible kernel and native double buffering without deferred filtering")
    if flips:
        if len(flips) != 1 or flips[0] not in {f"fb_flip={n}" for n in DISPLAY_BUFFERING.values()}:
            raise ValueError("expected a single fb_flip=0, 1 or 2")
        if flips != ["fb_flip=0"]:
            if (scales != [NATIVE_UI_ARG] or [a for a in args if a.startswith("fb_dcs=")] not in (["fb_dcs=0"], ["fb_dcs=4"])
                    or any(a.startswith(("fb_dim=", "fb_dpu_scale=", "fb_idle_probe="))
                           and not a.endswith("=0") for a in args)):
                raise ValueError("display buffering needs native-4x, fb_dcs=0 (or 4) and no other display overrides")
            if DOUBLE_BUFFER_MARKER not in kernel:
                raise ValueError("kernel lacks OnePlus 13 display buffering support")
    helper = root_apfs_path.read_bytes()
    haptics = [a for a in args if a.partition("=")[0] == "dodge_haptic"]
    if haptics and (len(haptics) != 1 or haptics[0] not in {f"dodge_haptic={v}" for v in HAPTIC_MODES.values()} or trials or
                    window != EXTENDED_WINDOW or "batt_dsp=4" not in args or
                    any(a.partition("=")[0] in ("hv_haptic", "haptic", "haptic_amp", "haptic_vmax_mv") for a in args) or
                    not all(marker in kernel for marker in HAPTIC_MARKERS)):
        raise ValueError("haptic trial needs its PJZ110 kernel, battery telemetry and isolated profile")
    if trials == ["dodge_perf=9"] and b"dodge-draw-slots-v1" not in helper:
        raise ValueError("draw-slots requires the matching Metal helper")
    if trials == ["dodge_perf=15"] and b"dodge-switcher-cache-v1" not in helper:
        raise ValueError("switcher-cache requires the matching SpringBoard display helper")
    if trials == ["dodge_perf=17"] and b"dodge-clock-pattern-v1" not in helper:
        raise ValueError("clock-pattern requires the matching Cover Sheet display helper")
    if trials == ["dodge_perf=18"] and b"dodge-poster-five-v1" not in helper:
        raise ValueError("poster-five requires the matching AIR library")
    if trials == ["dodge_perf=19"] and b"dodge-late-fp16-v1" not in helper:
        raise ValueError("late-fp16 requires matching AIR and Metal libraries")
    if trials == ["dodge_perf=20"] and b"dodge-front-index-v1" not in helper:
        raise ValueError("compositor-air requires the same-build Metal index and matched training records")
    burst = [a for a in args if a.partition("=")[0] == "dodge_burst"]
    if burst and (len(burst) != 1 or burst[0] not in {f"dodge_burst={v}" for v in CAMERA_BURST.values()} or
                  trials or haptics not in ([], ["dodge_haptic=1"]) or "batt_dsp=4" not in args or
                  "dodge_camera_rx=1" not in args or b"dodge: sensor burst v1 " not in kernel):
        raise ValueError("camera burst requires the .402 receiver, telemetry and compatible kernel")
    burst_mode = int(burst[0].partition("=")[2]) if burst else 0
    if burst_mode >= 3 and (
            b"dodge: PHY5 link v1 " not in kernel or b"dodge: CSI packets v1 " not in kernel or
            b"dodgemain-402-phy5.bin" not in helper):
        raise ValueError("PHY5 needs the link kernel and --camera-phy-module")
    if burst_mode >= 5 and (
            b"dodge: CSI cold v3 " not in kernel or b"dodge: CSI fabric v1 " not in kernel or
            b"dodge: CSI RT state v3 " not in kernel):
        raise ValueError("camera fabric requires the PJZ110 RT clock and reset-mask checks")
    if burst_mode >= 6 and (not usb or haptics or not direct or b"dodge: IFE slots v2 " not in kernel or
                            not all(m in kernel for m in (b"dodge: IFE translation v1 ", b"dodge: IFE detach v1 ",
                                                          b"dodge: IFE vacant v2 "))):
        raise ValueError("IFE mapping requires isolated USB RAM boot, direct display and translated camera memory")
    if burst_mode >= 7 and not all(m in kernel for m in (
            b"dodge: IFE single v1 ", b"dodge: RAW10 pixels v1 ", b"dodge: IFE done v1 ",
            b"dodge: CPAS static v1 ", b"dodge: CPAS stop v1 ", b"dodge: RT1 QoS v1 ",
            b"dodge: WM stall v1 ", b"dodge: WM drain v1 ", b"dodge: CSID restore v1 ",
            b"dodge: CSI shutdown v2 ")):
        raise ValueError("single RAW10 frame requires CPAS, the one-address writer and pixel validation")
    if burst_mode >= 8 and not all(m in kernel for m in (
            b"dodge: video check v1 ", b"dodge: IFE video v1 ", b"dodge: IFE video end v1 ",
            b"dodge: PHY5 inputs v1 ", b"dodge: sensor reset v1 ")):
        raise ValueError("camera video requires the two-slot mode-7 kernel")
    if burst_mode == 9 and ("cam=5" not in args or b"dodge: camera preview ready v1 " not in kernel or
                            b"dodge: preview limits v2 " not in kernel or b"dodge-camera-media-v3" not in helper or
                            any(a.partition("=")[0] in ("cam_pattern", "cam_hw", "cam_probe", "cam_bcm",
                                                        "cam_keep_stream", "cam_pdaf", "cam_rt_mhz", "cam_wm_prefetch")
                                for a in args)):
        raise ValueError("camera preview requires the PJZ110 kernel and --camera-bridge with the mode-7 media library")
    if any(a.startswith("dodge_camera_rx=") for a in args) and (
            "dodge_camera_rx=1" not in args or "dodge_camera_mode=7" not in args or
            b"dodge: camera receiver verified " not in kernel):
        raise ValueError("camera receiver check requires the PJZ110 receiver kernel and mode 7")
    if any(a.startswith("dodge_camera_mode=") for a in args):
        if ("dodge_camera_mode=7" not in args or "dodge_camera_id=1" not in args or
                "rootdev=md0" not in args or any(a.startswith(("ufs=", "root_apfs=")) for a in args) or
                [a for a in args if a.partition("=")[0] == "cam"] != (["cam=5"] if burst_mode == 9 else []) or
                b"dodge: camera standby verified " not in kernel or b"dodgemain-402-mode7.bin" not in helper):
            raise ValueError("camera mode check requires the RAM-only .402 main sensor kernel and --main-camera-module")
    if "dodge_sound=1" in args and b"aw882xx_acf.bin" not in helper:
        raise ValueError("speaker profile missing from helper; rebuild with --speaker-profile")
    if "dodge_radio=1" in args and b"dodge: Peach config " in kernel and b"qdss_trace_config_v2.cfg" not in helper:
        raise ValueError("Peach v2 needs qdss_trace_config_v2.cfg in the .402 radio helper")
    if b"org.hakios.dodge.a830-pair.plist" in helper:
        required = {"rootdev=md0", NATIVE_UI_ARG, "metal=1", "batt_dsp=4", "gpu_recover=1",
                    "dodge_gestures=1", "dodge_direct=1", "dodge_adaptive_refresh=1", "dodge_surface_hold=1"}
        if (window != EXTENDED_WINDOW or not required.issubset(args) or not usb or
                b"org.hakios.dodge.gestures.plist" in helper or b"dodge-offscreen" not in helper or
                any(a.startswith(("dodge_perf=", "dodge_timing=", "gpu_tl=", "gpu_log=", "xfm_log=",
                                  "ufs=", "root_apfs=")) for a in args)):
            raise ValueError("A830 comparison requires the isolated native RAM helper with battery telemetry")
    elif any(arg.startswith("dodge_gestures=") for arg in args) and (
            "dodge_gestures=1" not in args or not direct or "rootdev=md0" not in args or
            any(arg.startswith(("ufs=", "root_apfs=")) for arg in args) or
            b"org.hakios.dodge.gestures.plist" not in helper):
        raise ValueError("gesture test needs the RAM-only helper built with --gesture-test")
    if "dodge_timing=1" in args and (not direct or b"dodge: shown " not in kernel or b"dodge_timing" not in kernel):
        raise ValueError("gesture timing requires a direct display kernel with confirmed transfer timestamps")
    add("kernel", kernel)
    add("ramdisk", helper)
    if cmdline:
        add("cmdline", cmdline.encode("utf-8") + b"\x00")
    if memsize_hex:
        add("memsize", f"{window:x}".encode("ascii") + b"\x00")
    if identity:
        add("identity", identity.encode("ascii") + b"\x00")
    if usb:
        add("usb", b"1\x00")
    if checkpoint:
        add("checkpoint", checkpoint.encode("ascii") + b"\x00")
    body.extend(b"\x00" * 24)

    if len(body) > PAYLOAD_CONTAINER_MAX:
        raise RuntimeError(
            f"XNUP payload size {len(body)} exceeds loader limit {PAYLOAD_CONTAINER_MAX} bytes"
        )
    struct.pack_into("<II", body, 0, XNUP_MAGIC, len(body) - 8)
    return body


def build_xnup_payload(
    kernel_path: Path,
    root_apfs_path: Path,
    out_path: Path,
    cmdline: str,
    identity: str = "v57",
    memsize_hex: str = DEFAULT_WINDOW,
    checkpoint: str = "",
    usb: bool = True,
) -> tuple[Path, int, str]:
    """Explicit offline export. The run path only uses the encoder."""
    payload = encode_xnup_payload(kernel_path, root_apfs_path, cmdline, identity, memsize_hex, checkpoint, usb)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    print(f"[payload] {out_path}: {len(payload)} bytes ({len(payload)/(1024*1024):.2f} MiB), sha256={digest}")
    return out_path, len(payload), digest


def _read_exact(src: BinaryIO, view: memoryview) -> None:
    pos = 0
    while pos < len(view):
        n = src.readinto(view[pos:])
        if not n:
            raise EOFError("Unexpected EOF on system image")
        pos += n


def _stream(src: BinaryIO, buffer: memoryview, length: int) -> Iterator[memoryview]:
    while length:
        view = buffer[:length]
        _read_exact(src, view)
        yield view
        length -= len(view)


def _validate_manifest(inputs: dict, total: int, window: int, block: int) -> None:
    hashes = inputs.get("block_sha256")
    if (inputs.get("system_bytes") != total or inputs.get("window_bytes") != window or
            inputs.get("block_bytes") != block or block > DEFAULT_BLOCK_MIB << 20 or
            not isinstance(hashes, list) or len(hashes) != (total + block - 1) // block or
            not all(isinstance(s, str) and re.fullmatch("[a-f0-9]{64}", s)
                    for s in [inputs.get("system_sha256"), *hashes])):
        raise ValueError("RAM upload manifest does not match the image, window or block size")


def _verified_blocks(src: BinaryIO, inputs: dict) -> Iterator[memoryview]:
    """Read and verify N+1 while WinUSB consumes N. Never reuse an in-flight buffer."""
    block, total = inputs["block_bytes"], inputs["system_bytes"]
    hashes = inputs["block_sha256"]
    buffers = [memoryview(bytearray(min(block, total))) for _ in range(min(2, len(hashes)))]
    full = hashlib.sha256()

    def read(index: int) -> memoryview:
        view = buffers[index % 2][:total - index * block]
        _read_exact(src, view)
        if hashlib.sha256(view).hexdigest() != hashes[index]:
            raise ValueError(f"Wrong SHA-256 for system block {index + 1}")
        full.update(view)
        if index + 1 == len(hashes) and full.hexdigest() != inputs["system_sha256"]:
            raise ValueError("Wrong SHA-256 for system image")
        return view

    with ThreadPoolExecutor(max_workers=1) as reader:
        pending = reader.submit(read, 0)
        for i in range(len(hashes)):
            ready = pending.result()
            if i + 1 < len(hashes):
                pending = reader.submit(read, i + 1)
            yield ready


def upload_system_apfs(
    loader: RamLoader,
    system_apfs: Path,
    window_hex: str,
    block_mib: int = DEFAULT_BLOCK_MIB,
    *,
    allocated: bool = False,
    inputs: dict | None = None,
    progress: Callable[[int, int, float], None] | None = None,
) -> None:
    """Send a read-only image. `allocated` attaches to a checked, empty RAM window."""
    block = block_mib << 20
    if not 0 < block <= MAX_DOWNLOAD:
        raise ValueError("Invalid RAM protocol block size")
    with system_apfs.open("rb", buffering=0) as src:
        before = os.fstat(src.fileno())
        total = before.st_size
        window = window_bytes(window_hex, total)
        if not total:
            raise ValueError("Empty system image")
        if inputs is not None:
            _validate_manifest(inputs, total, window, block)
        require_idle(loader, window, native_4x=False)
        if not allocated:
            check_ramdisk_state(loader, "idle", 0, 0, 0)
            loader.command(f"oem ramdisk begin {total:x} {window:x}")
        check_ramdisk_state(loader, "receiving", 0, total, window)
        if loader.getvar("max-download-size") != "0xffffffff":
            raise RuntimeError("Loader did not enter RAM transfer mode")

        count = (total + block - 1) // block
        start = time.monotonic()
        verified = _verified_blocks(src, inputs) if inputs is not None else None
        buffer = memoryview(bytearray(min(total, USB_CHUNK))) if verified is None else None
        received = 0
        try:
            for i in range(1, count + 1):
                length = min(block, total - received)
                if verified is not None:
                    loader.download(next(verified))
                else:
                    loader.download_stream(length, _stream(src, buffer, length))
                received += length
                state = "ready" if received == total else "receiving"
                check_ramdisk_state(loader, state, received, total, window)
                elapsed = max(0.001, time.monotonic() - start)
                speed = received / (1 << 20) / elapsed
                if progress:
                    progress(i, received, speed)
                else:
                    print(f"[WinUSB] {i}/{count}: {received}/{total} bytes, {speed:.1f} MiB/s", flush=True)
        finally:
            if verified is not None:
                verified.close()
        after = os.fstat(src.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            loader.command("oem ramdisk none")
            raise RuntimeError("System image changed during upload; cancelled resident image")


def stage_payload(loader: RamLoader, payload: bytearray, total: int, window: int) -> None:
    if not 0 < len(payload) <= PAYLOAD_CONTAINER_MAX:
        raise ValueError("Invalid XNUP length")
    if loader.getvar("result") != "idle" or loader.getvar("max-download-size") != f"0x{PAYLOAD_CONTAINER_MAX:08x}":
        raise RuntimeError("Loader not ready for XNUP")
    check_ramdisk_state(loader, "ready", total, total, window)
    loader.download(payload)
    check_ramdisk_state(loader, "ready", total, total, window)
    if loader.getvar("result") != "idle":
        raise RuntimeError("Loader state changed while staging XNUP")


def fetch_loader_log(loader: RamLoader, out_file: Path | None) -> str:
    # A returned kernel already staged the final log. A live log would replace it.
    state = loader.getvar("result")
    if state == "idle" or state.startswith("running "):
        loader.command("oem log")
    elif not state.startswith(("returned ", "returned-held ", "panic ", "exception ", "not-started ",
                               "early-exception ", "early-exception-held ")):
        raise RuntimeError(f"Unknown loader state: {state!r}")
    data = loader.read_staged(2 << 20)
    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(data)
    return data.decode("utf-8", errors="replace")


def request_offscreen_pair(loader: RamLoader) -> None:
    """One fixed command on a running, separately prepared comparison boot."""
    if (loader.getvar("product") != "xnuloader" or
            not re.fullmatch(r"dodge-(?:zw|ram)-[0-9]+", loader.getvar("version-bootloader")) or
            not loader.getvar("result").startswith("running ")):
        raise RuntimeError("expected a running OnePlus 13 RAM boot")
    log = fetch_loader_log(loader, None)
    markers = re.findall(r"(?m)\bsay \d+ dodge-offscreen: a830-pair v1 ([^\r\n]+)", log)
    if (markers != ["ready"] or "dodge-test: ready" in log or
            any(s in log for s in ("GPU recovery completed", "dodge: GPU terminal", "dodge: direct stopped",
                                   "dodge: frame source changed", "crashed: dodge-offscreen", "panic(cpu")) or
            not all(s in log for s in ("dodge: AA569 120 Hz confirmed", "dodge: LTPO demand transfers verified"))):
        raise RuntimeError("need a fresh, ready A830 comparison helper and native display")
    samples = re.findall(r"(?m)^op13-battery: live sample \d+ SOC=(\d+)/10000 .*?"
                         r"temperature=(\d+)/100C external=(\d+)", log)
    if not samples:
        raise RuntimeError("missing battery telemetry")
    soc, temp, power = map(int, samples[-1])
    if not (4200 <= soc <= 10000 and 0 < temp < 4000 and power == 1):
        raise RuntimeError("battery reserve, USB power or temperature")
    if (not re.search(r"(?m)^s3910: t=.* reports=0 .* active=0 ", log) or
            re.search(r"(?m)^s3910: t=.* (?:reports|active)=[1-9]|"
                      r"^buttons: so far (?!0 presses of power, 0 of volume up, 0 of volume down)", log)):
        raise RuntimeError("missing idle input evidence or physical activity")
    if not loader.getvar("result").startswith("running "):
        raise RuntimeError("comparison boot has ended")
    if loader.command("oem sh dodge-test a830-pair") != "1":
        raise RuntimeError("unexpected comparison sequence, do not resend")


def collect_pipelines(loader: RamLoader, folder: Path) -> None:
    """After an orderly return the staged log must be saved before replacing it."""
    if __package__:
        from . import ir3_cache
        from .build_images import pipeline_seeds
    else:
        import ir3_cache
        from build_images import pipeline_seeds
    if loader.getvar("product") != "xnuloader" or not loader.getvar("result").startswith("returned "):
        raise RuntimeError("pipeline export requires a returned RAM boot")
    log = folder / "final.log"
    for name in ("backboardd.harvest", "dodge-ui.harvest", "dodge.ir3"):
        if (folder / name).exists():
            raise FileExistsError(folder / name)
    data = loader.read_staged(2 << 20)
    if not data.rstrip().endswith(b"== END OF LOG =="):
        raise ValueError("the staged data is not the complete return log")
    folder.mkdir(parents=True, exist_ok=True)
    with log.open("xb") as f:
        f.write(data)
    if log.read_bytes() != data:
        raise OSError("return log readback failed")
    print(f"[WinUSB] Saved return log: {log}", flush=True)
    loader.command("oem recording")
    data = loader.read_staged(16 << 20)
    if data.startswith(b"DODGIR31"):
        counts = f"IR3: {ir3_cache.archive(data).count}"
        target = folder / "dodge.ir3"
    else:
        seeds = pipeline_seeds(data)
        counts = ", ".join(f"{name}: {n}" for name, (_, n) in seeds.items())
        target = folder / ("dodge-ui.harvest" if len(seeds) > 1 else "backboardd.harvest")
    with target.open("xb") as f:
        f.write(data)
    if target.read_bytes() != data:
        raise OSError("pipeline readback failed")
    print(f"[WinUSB] Saved pipelines ({counts}): {target}, sha256={hashlib.sha256(data).hexdigest()}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fastboot", help=argparse.SUPPRESS)
    ap.add_argument("--serial", default="xnuloader", help="Fastboot serial (default: xnuloader)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Query xnuloader variables and print loader log")
    p_status.add_argument("--save-log", type=Path, default=None, help="Save loader log to file")
    sub.add_parser("request-offscreen-pair", help="Request one A830 comparison on an already running dedicated helper")
    p_collect = sub.add_parser("collect-pipelines", help="Save the staged final log, then the Metal prewarm data")
    p_collect.add_argument("--out-dir", type=Path, required=True, help="New directory under local/ for this return")

    p_pay = sub.add_parser("build-payload", help="Assemble XNUP payload locally without touching USB")
    p_pay.add_argument("--kernel", type=Path, required=True)
    p_pay.add_argument("--out", type=Path, required=True)
    p_pay.add_argument("--identity", default="v57", choices=["v57", "d22"])
    p_pay.add_argument("--checkpoint", default="")

    p_run = sub.add_parser("run", help="Stream system26.apfs and XNUP to RAM via WinUSB")
    p_run.add_argument("--system-apfs", type=Path, required=True)
    p_run.add_argument("--kernel", type=Path, required=True)
    p_run.add_argument("--identity", default="v57", choices=["v57", "d22"])
    renamed_option(p_run, "--block-mib", "--block-mb", type=int, default=DEFAULT_BLOCK_MIB,
                   help="System upload block size in MiB (default: 256)")
    p_run.add_argument("--checkpoint", default="")
    p_run.add_argument("--skip-system-upload", action="store_true", help="Reuse system26.apfs already in RAM")
    p_run.add_argument("--no-run", action="store_true", help="Stage everything without sending oem run")
    p_run.add_argument("--manifest", type=Path, help="Check transfer_inputs from a components JSON before sending each block")
    p_run.add_argument("--payload-out", type=Path, help=argparse.SUPPRESS)

    for parser in (p_pay, p_run):
        renamed_option(parser, "--helper-apfs", "--root-apfs", type=Path, required=True,
                       help="Helper image (root26.apfs) packaged with XNU")
        memory = parser.add_mutually_exclusive_group()
        memory.add_argument("--ram-gib", type=int, choices=(13, 14, 16),
                            help="RAM in GiB (default: 13; adaptive-display: 14 or 16)")
        memory.add_argument("--window", default=DEFAULT_WINDOW, help=argparse.SUPPRESS)
        opts = parser.add_mutually_exclusive_group()
        opts.add_argument("--cmdline", default=DEFAULT_CMDLINE, help="Complete custom XNU boot arguments")
        opts.add_argument("--profile", choices=("desktop", "adaptive", "adaptive-kmem", "adaptive-recover", "adaptive-display"),
                          help="adaptive-display uses native 4x, direct GPU imports, recovery and double buffering")
        renamed_option(parser, "--display-buffering", "--scanout", choices=DISPLAY_BUFFERING,
                       help="adaptive-display: single, probe (inspect only), or double (default)")
        renamed_option(parser, "--gpu-max-mhz", "--gpu-mhz", type=int, choices=GPU_LEVELS,
                       help="Dynamic GPU ceiling for adaptive-display (default: 607 MHz; 1100 for Sun v2 bin 232)")
        renamed_option(parser, "--protect-frame-source", "--hold-surfaces", action="store_true",
                       help="Prevent reuse of a frame while it is being copied (double buffering only)")
        parser.add_argument("--adaptive-refresh", action="store_true",
                             help="Try verified AA569 120 Hz and LTPO self-refresh (16 GiB, double; protects frame sources)")
        parser.add_argument("--direct-display", action="store_true",
                            help="Try three zero-copy windows after AA569 qualification, with protected copy fallback")
        parser.add_argument("--radio-mac", help="Enable the .402 Peach v2/Ganges helper with a local unicast Wi-Fi MAC")
        parser.add_argument("--camera-id", action="store_true", help="Read the main camera ID and release the sensor")
        parser.add_argument("--camera-mode-check", action="store_true",
                            help="Identify the main sensor, program .402 mode 7 in standby and check timing")
        parser.add_argument("--camera-receiver-check", action="store_true",
                            help="Also check idle CSID/IFE-lite0 versions with the main sensor in standby")
        parser.add_argument("--camera-burst", choices=CAMERA_BURST,
                            help="Probe the main sensor, map memory, capture one frame or eight (video), or test native preview")
        parser.add_argument("--battery-dsp", action="store_true",
                            help="Read battery state with the .402 ADSP on md0; cold reboot after return")
        parser.add_argument("--boot-utc", type=int, help="Expected UTC at XNU startup in Unix seconds")
        parser.add_argument("--speakers", action="store_true", help="Use the shared .402 DSP and AW88230 pair")
        parser.add_argument("--brightness-dcs", action="store_true",
                            help="Send the brightness slider to the panel as DCS 0x51 (fb_dcs=4) instead of ignoring it")
        parser.add_argument("--keep-aperture", action="store_true",
                            help="Keep iOS's SystemAperture instead of suppressing it for the single hole")
        parser.add_argument("--mic", action="store_true",
                            help="Start the LPASS DMIC capture path (mic=1) for Voice Memos")
        parser.add_argument("--mic-sweep", action="store_true",
                            help="Try every codec-DMA/DMIC binding until one yields live samples (mic_sweep=1)")
        parser.add_argument("--haptic", choices=HAPTIC_MODES,
                            help="PMIH010X: read only, one two-period pulse, or bounded iOS actuator events")
        parser.add_argument("--gesture-test", action="store_true", help="Enable the finite test job in a RAM-only helper")
        parser.add_argument("--gesture-timing", action="store_true",
                            help="Time confirmed transfers during a direct-display gesture test")
        parser.add_argument("--motion-profile", action="store_true",
                             help="Also sample home-screen motion and slow main-loop turns (includes --gesture-timing)")
        parser.add_argument("--perf-trial", choices=PERF_TRIALS,
                             help="One isolated CPU, GPU, memory or UI trial (timed native RAM profile only)")
        parser.add_argument("--display", choices=DISPLAY_MODES,
                            help="native-4x (default) or native (3x) at 1440x3168; large/larger upscale lower resolutions")

    args = ap.parse_args()
    if args.fastboot and args.cmd != "build-payload":
        ap.error("USB I/O now uses WinUSB directly; omit --fastboot")
    if args.cmd in ("build-payload", "run"):
        if args.ram_gib is not None:
            args.window = f"{args.ram_gib << 30:x}"
        window = window_bytes(args.window)
        if args.display and not args.profile:
            ap.error("--display requires --profile; use fbwidth/fbheight/fbpitch with a custom --cmdline")
        if ((args.display_buffering or args.gpu_max_mhz or args.protect_frame_source or args.adaptive_refresh or args.direct_display or
             args.radio_mac is not None or args.camera_id or args.camera_mode_check or args.camera_receiver_check or
             args.battery_dsp or args.speakers or args.perf_trial or args.haptic or args.camera_burst or
             args.gesture_test or args.gesture_timing or args.motion_profile or args.boot_utc is not None or
             window == EXTENDED_WINDOW)
                and args.profile != "adaptive-display"):
            ap.error("display buffering, GPU ceiling, frame protection, adaptive refresh and 16 GiB require --profile adaptive-display")
        if args.adaptive_refresh and (window != EXTENDED_WINDOW or args.display_buffering not in (None, "double")):
            ap.error("--adaptive-refresh requires --ram-gib 16 and --display-buffering double")
        if args.protect_frame_source and args.display_buffering not in (None, "double"):
            ap.error("--protect-frame-source requires --display-buffering double")
        if args.profile:
            native = args.profile == "adaptive-display"
            recover = native or args.profile == "adaptive-recover"
            args.cmdline = desktop_cmdline(
                window, args.profile != "desktop", rebalance=recover or args.profile == "adaptive-kmem",
                recover=recover, display=args.display or DEFAULT_DISPLAY,
                display_buffering=(args.display_buffering or "double") if native else None,
                gpu_mhz=args.gpu_max_mhz or 607, protect_frame_source=args.protect_frame_source,
                adaptive_refresh=args.adaptive_refresh, direct_display=args.direct_display,
                radio_mac=args.radio_mac, camera_id=args.camera_id, camera_mode_check=args.camera_mode_check,
                camera_receiver_check=args.camera_receiver_check,
                haptic=args.haptic, camera_burst=args.camera_burst,
                battery_dsp=args.battery_dsp, boot_utc=args.boot_utc, speakers=args.speakers, gesture_test=args.gesture_test,
                gesture_timing=args.gesture_timing, motion_profile=args.motion_profile, perf_trial=args.perf_trial,
                brightness_dcs=args.brightness_dcs, keep_aperture=args.keep_aperture,
            )
        if getattr(args, "mic", False):
            args.cmdline += " mic=1"
        if getattr(args, "mic_sweep", False):
            args.cmdline += " mic=1 mic_sweep=1 mic_combo=0"

    if args.cmd == "build-payload":
        build_xnup_payload(
            kernel_path=args.kernel,
            root_apfs_path=args.helper_apfs,
            out_path=args.out,
            cmdline=args.cmdline,
            identity=args.identity,
            memsize_hex=args.window,
            checkpoint=args.checkpoint,
            usb=True,
        )
        return 0

    if args.cmd == "request-offscreen-pair":
        with open_loader(args.serial) as loader:
            request_offscreen_pair(loader)
        print("[WinUSB] A830 pair requested once; verify the completed log with tools/pm4_pair.py.")
        return 0

    if args.cmd == "collect-pipelines":
        with open_loader(args.serial) as loader:
            collect_pipelines(loader, args.out_dir)
        return 0

    if args.cmd == "status":
        with open_loader(args.serial) as loader:
            for v in ("product", "result", "ramdisk-protocol", "ramdisk-state", "screen"):
                print(f"{v}: {loader.getvar(v)}")
            log = fetch_loader_log(loader, args.save_log)
        print("--- xnuloader log ---")
        print(log)
        return 0

    if args.cmd == "run":
        total = args.system_apfs.stat().st_size
        window_bytes(args.window, total)
        if not total or not 0 < args.block_mib <= MAX_DOWNLOAD // (1 << 20):
            ap.error("empty system disk or invalid transfer block size")
        if args.payload_out:
            ap.error("run is read-only on the host; use build-payload --out for an offline export")
        if args.checkpoint and not re.fullmatch(r"[0-9]{1,10}", args.checkpoint):
            ap.error("--checkpoint must be a decimal checkpoint number")
        payload = encode_xnup_payload(args.kernel, args.helper_apfs, args.cmdline, args.identity,
                                      args.window, args.checkpoint)
        digest = hashlib.sha256(payload).hexdigest()
        inputs = None
        if args.manifest:
            inputs = json.loads(args.manifest.read_bytes())["transfer_inputs"]
            _validate_manifest(inputs, total, window, args.block_mib << 20)
            if inputs["payload_sha256"] != digest or inputs["cmdline"] != args.cmdline:
                raise ValueError("Payload or boot arguments differ from the transfer manifest")
        print(f"[WinUSB] XNUP in RAM: {len(payload)} bytes, sha256={digest}", flush=True)
        with open_loader(args.serial) as loader:
            require_idle(loader, window, NATIVE_UI_ARG in args.cmdline.split())
            if not args.skip_system_upload:
                upload_system_apfs(loader, args.system_apfs, args.window, args.block_mib, inputs=inputs)
            stage_payload(loader, payload, total, window)
            if args.no_run:
                print("[WinUSB] System and payload staged; --no-run selected.")
            else:
                print("[WinUSB] Starting XNU...", flush=True)
                loader.command("oem run" + (f" {args.checkpoint}" if args.checkpoint else ""))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

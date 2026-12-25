#!/usr/bin/env python3
"""Canon imageFORMULA P-208II scanner daemon, inbox manager & batch helper.

Uses SANE (canon_dr) via ctypes (libsane.dylib) + Homebrew scanimage +
macOS built-in sips/afplay/osascript. Zero third-party Python dependencies.

All raw and processed scan images live outside the Git repository by default
under ~/Library/Caches/reid-exam-scans/ (overridable via REID_SCAN_CACHE_ROOT).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.util
import datetime as dt
import fcntl
import json
import os
import plistlib
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

# ---------------------------------------------------------------------------
# Constants & SANE C ABI (verified against /opt/homebrew/include/sane/sane.h)
# ---------------------------------------------------------------------------

CANON_VENDOR_ID = 0x1083
P208II_MASS_STORAGE_PID = 0x1660
P208II_SCANNER_PID = 0x165F

LAUNCH_AGENT_LABEL = "com.reid.exam-scan-daemon"
LAUNCH_AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
PREFERRED_PYTHON = "/opt/homebrew/bin/python3"

DEFAULT_LIBSANE_PATHS = (
    "/opt/homebrew/lib/libsane.dylib",
    "/usr/local/lib/libsane.dylib",
)
DEFAULT_SCANIMAGE_PATHS = (
    "/opt/homebrew/bin/scanimage",
    "/usr/local/bin/scanimage",
)
DEFAULT_SANE_ETC_CANDIDATES = (
    "/opt/homebrew/etc/sane.d/canon_dr.conf",
    "/usr/local/etc/sane.d/canon_dr.conf",
)
CHIME_PATH = "/System/Library/Sounds/Glass.aiff"

A4_WIDTH_MM = 210
A4_HEIGHT_MM = 297

# Conservative blank-page detection threshold: light pencil strokes stay kept.
BLANK_LUMINANCE_CUTOFF = 230
BLANK_DARK_RATIO_THRESHOLD = 0.0025
BLANK_MARGIN_FRACTION = 0.08

SANE_STATUS_GOOD = 0
SANE_STATUS_NO_DOCS = 7

SANE_TYPE_BOOL = 0
SANE_TYPE_INT = 1

SANE_CAP_INACTIVE = 1 << 5
SANE_ACTION_GET_VALUE = 0


def get_paths() -> dict[str, Path]:
    env_root = os.environ.get("REID_SCAN_CACHE_ROOT", "").strip()
    cache_root = Path(env_root).expanduser().resolve() if env_root else (
        Path.home() / "Library" / "Caches" / "reid-exam-scans"
    )
    return {
        "cache_root": cache_root,
        "inbox_dir": cache_root / "inbox",
        "archive_dir": cache_root / "archive",
        "daemon_pid": cache_root / "daemon.pid",
        "daemon_state": cache_root / "daemon_state.json",
        "daemon_log": cache_root / "daemon.log",
    }


class SANE_Device(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("vendor", ctypes.c_char_p),
        ("model", ctypes.c_char_p),
        ("type", ctypes.c_char_p),
    ]


class SANE_Range(ctypes.Structure):
    _fields_ = [
        ("min", ctypes.c_int),
        ("max", ctypes.c_int),
        ("quant", ctypes.c_int),
    ]


class SANE_Constraint(ctypes.Union):
    _fields_ = [
        ("string_list", ctypes.POINTER(ctypes.c_char_p)),
        ("word_list", ctypes.POINTER(ctypes.c_int)),
        ("range", ctypes.POINTER(SANE_Range)),
    ]


class SANE_Option_Descriptor(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("title", ctypes.c_char_p),
        ("desc", ctypes.c_char_p),
        ("type", ctypes.c_int),
        ("unit", ctypes.c_int),
        ("size", ctypes.c_int),
        ("cap", ctypes.c_int),
        ("constraint_type", ctypes.c_int),
        ("constraint", SANE_Constraint),
    ]


# ---------------------------------------------------------------------------
# Environment / SANE fast config helpers
# ---------------------------------------------------------------------------


def find_libsane() -> str:
    for p in DEFAULT_LIBSANE_PATHS:
        if os.path.isfile(p):
            return p
    found = ctypes.util.find_library("sane")
    if found:
        return found
    raise FileNotFoundError("未找到 libsane.dylib，请先运行: brew install sane-backends")


def find_scanimage() -> str:
    for p in DEFAULT_SCANIMAGE_PATHS:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    found = shutil.which("scanimage")
    if found:
        return found
    raise FileNotFoundError("未找到 scanimage，请先运行: brew install sane-backends")


class CanonSaneConfig:
    """SANE_CONFIG_DIR enabling only canon_dr for fast discovery."""

    def __init__(self, persistent_dir: Path | None = None) -> None:
        self._persistent_dir = persistent_dir
        self._dir: str | None = None

    @staticmethod
    def ensure_files(cfg_dir: str | Path, *, force: bool = False) -> None:
        cfg_path = Path(cfg_dir)
        cfg_path.mkdir(parents=True, exist_ok=True)
        dll_conf = cfg_path / "dll.conf"
        if force or not dll_conf.is_file():
            dll_conf.write_text("canon_dr\n", encoding="utf-8")
        canon_conf = cfg_path / "canon_dr.conf"
        if force or not canon_conf.is_file():
            for cand in DEFAULT_SANE_ETC_CANDIDATES:
                src = Path(cand)
                if src.is_file():
                    canon_conf.write_bytes(src.read_bytes())
                    break

    def __enter__(self) -> str:
        if self._persistent_dir is not None:
            self._dir = str(self._persistent_dir)
        else:
            self._dir = tempfile.mkdtemp(prefix="reid_sane_cfg_")
        self.ensure_files(self._dir, force=True)
        return self._dir

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._dir and self._persistent_dir is None:
            shutil.rmtree(self._dir, ignore_errors=True)
        self._dir = None


class SaneSession:
    """Thin ctypes wrapper around libsane.dylib with explicit USB lock release."""

    def __init__(self, config_dir: str) -> None:
        self._config_dir = config_dir
        self._prev_config_dir = os.environ.get("SANE_CONFIG_DIR")
        os.environ["SANE_CONFIG_DIR"] = config_dir

        self.lib = ctypes.CDLL(find_libsane())
        self.lib.sane_init.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_void_p]
        self.lib.sane_init.restype = ctypes.c_int
        self.lib.sane_exit.argtypes = []
        self.lib.sane_exit.restype = None
        self.lib.sane_get_devices.argtypes = [
            ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(SANE_Device))),
            ctypes.c_int,
        ]
        self.lib.sane_get_devices.restype = ctypes.c_int
        self.lib.sane_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        self.lib.sane_open.restype = ctypes.c_int
        self.lib.sane_close.argtypes = [ctypes.c_void_p]
        self.lib.sane_close.restype = None
        self.lib.sane_get_option_descriptor.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.sane_get_option_descriptor.restype = ctypes.POINTER(SANE_Option_Descriptor)
        self.lib.sane_control_option.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        self.lib.sane_control_option.restype = ctypes.c_int
        self.lib.sane_strstatus.argtypes = [ctypes.c_int]
        self.lib.sane_strstatus.restype = ctypes.c_char_p

        self._initialized = False
        self.handle = ctypes.c_void_p()
        self.device_uri: str | None = None
        self._opt_map: dict[str, tuple[int, int, int]] = {}  # name -> (idx, type, cap)

    def _status_str(self, rc: int) -> str:
        raw = self.lib.sane_strstatus(rc)
        return raw.decode("utf-8", errors="replace") if raw else f"status={rc}"

    def init(self) -> None:
        if self._initialized:
            return
        CanonSaneConfig.ensure_files(self._config_dir)
        os.environ["SANE_CONFIG_DIR"] = self._config_dir
        ver = ctypes.c_int()
        rc = self.lib.sane_init(ctypes.byref(ver), None)
        if rc != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_init failed: {self._status_str(rc)}")
        self._initialized = True

    def list_canon_devices(self) -> list[dict[str, str]]:
        self.init()
        devs_ptr = ctypes.POINTER(ctypes.POINTER(SANE_Device))()
        rc = self.lib.sane_get_devices(ctypes.byref(devs_ptr), 1)
        if rc != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_get_devices failed: {self._status_str(rc)}")
        result: list[dict[str, str]] = []
        idx = 0
        while devs_ptr and devs_ptr[idx]:
            d = devs_ptr[idx].contents
            name = d.name.decode("utf-8", errors="replace") if d.name else ""
            if name.startswith("canon_dr:"):
                result.append(
                    {
                        "uri": name,
                        "vendor": d.vendor.decode("utf-8", errors="replace") if d.vendor else "",
                        "model": d.model.decode("utf-8", errors="replace") if d.model else "",
                        "type": d.type.decode("utf-8", errors="replace") if d.type else "",
                    }
                )
            idx += 1
        return result

    def open_first_canon(self) -> dict[str, str]:
        devices = self.list_canon_devices()
        if not devices:
            raise RuntimeError("SANE 未发现 canon_dr 设备")
        dev = devices[0]
        h = ctypes.c_void_p()
        rc = self.lib.sane_open(dev["uri"].encode("utf-8"), ctypes.byref(h))
        if rc != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_open({dev['uri']}) failed: {self._status_str(rc)}")
        self.handle = h
        self.device_uri = dev["uri"]
        self._load_options()
        return dev

    def _load_options(self) -> None:
        self._opt_map.clear()
        count = ctypes.c_int()
        rc = self.lib.sane_control_option(
            self.handle, 0, SANE_ACTION_GET_VALUE, ctypes.byref(count), None
        )
        if rc != SANE_STATUS_GOOD:
            return
        for idx in range(1, count.value):
            desc_ptr = self.lib.sane_get_option_descriptor(self.handle, idx)
            if not desc_ptr:
                continue
            desc = desc_ptr.contents
            if not desc.name:
                continue
            name = desc.name.decode("utf-8", errors="replace")
            self._opt_map[name] = (idx, desc.type, desc.cap)

    def has_active_option(self, name: str) -> bool:
        entry = self._opt_map.get(name)
        if entry is None:
            return False
        return (entry[2] & SANE_CAP_INACTIVE) == 0

    def read_sensor(self, name: str) -> bool | int | None:
        entry = self._opt_map.get(name)
        if entry is None:
            return None
        idx, opt_type, cap = entry
        if cap & SANE_CAP_INACTIVE:
            return None
        val = ctypes.c_int()
        rc = self.lib.sane_control_option(
            self.handle, idx, SANE_ACTION_GET_VALUE, ctypes.byref(val), None
        )
        if rc != SANE_STATUS_GOOD:
            raise RuntimeError(f"read_sensor({name}) failed: {self._status_str(rc)}")
        if opt_type == SANE_TYPE_BOOL:
            return bool(val.value)
        if opt_type == SANE_TYPE_INT:
            return int(val.value)
        return int(val.value)

    def close(self) -> None:
        if self.handle:
            self.lib.sane_close(self.handle)
            self.handle = ctypes.c_void_p()
            self.device_uri = None
        if self._initialized:
            self.lib.sane_exit()
            self._initialized = False
        if self._prev_config_dir is None:
            os.environ.pop("SANE_CONFIG_DIR", None)
        else:
            os.environ["SANE_CONFIG_DIR"] = self._prev_config_dir


# ---------------------------------------------------------------------------
# Fast USB detection helpers (macOS)
# ---------------------------------------------------------------------------


def _usb_mode_for_pid(pid_val: int) -> str:
    if pid_val == P208II_MASS_STORAGE_PID:
        return "mass_storage"
    if pid_val == P208II_SCANNER_PID:
        return "scanner"
    return "unknown"


def probe_canon_usb_fast() -> list[dict[str, str]]:
    """Cheap (~10ms) ioreg scan for Canon (0x1083) IOUSBHostDevice nodes."""
    try:
        out = subprocess.check_output(
            ["ioreg", "-r", "-c", "IOUSBHostDevice", "-w0"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return []

    devices: list[dict[str, str]] = []
    seen: set[tuple[int, int, str]] = set()
    # Split whenever a new IOUSBHostDevice object header starts.
    blocks = re.split(r"(?=\+-o [^\n]*<class IOUSBHostDevice,)", out)
    for block in blocks:
        if "<class IOUSBHostDevice," not in block:
            continue
        vid_m = re.search(r'"idVendor"\s*=\s*(\d+)', block)
        pid_m = re.search(r'"idProduct"\s*=\s*(\d+)', block)
        if not vid_m or int(vid_m.group(1)) != CANON_VENDOR_ID:
            continue
        pid_val = int(pid_m.group(1)) if pid_m else 0
        name_m = re.search(r'"(?:kUSBProductString|USB Product Name)"\s*=\s*"([^"]+)"', block)
        sn_m = re.search(r'"(?:kUSBSerialNumberString|USB Serial Number)"\s*=\s*"([^"]+)"', block)
        serial = sn_m.group(1).strip() if sn_m else ""
        key = (CANON_VENDOR_ID, pid_val, serial)
        if key in seen:
            continue
        seen.add(key)
        devices.append(
            {
                "name": name_m.group(1).strip() if name_m else "CANON USB Device",
                "vendor_id": hex(CANON_VENDOR_ID),
                "product_id": hex(pid_val),
                "serial": serial,
                "mode": _usb_mode_for_pid(pid_val),
            }
        )
    return devices


def probe_canon_usb() -> list[dict[str, str]]:
    """Inspect macOS USB host tree for Canon (0x1083) devices (ioreg first)."""
    fast = probe_canon_usb_fast()
    if fast:
        return fast
    devices: list[dict[str, str]] = []
    try:
        out = subprocess.check_output(
            ["system_profiler", "SPUSBHostDataType"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return devices

    blocks = re.split(r"\n(?=\s{12,}\S.*:\s*$)", out, flags=re.MULTILINE)
    for block in blocks:
        if "0x1083" not in block.lower():
            continue
        vid_m = re.search(r"USB Vendor ID:\s*(0x[0-9a-fA-F]+)", block)
        pid_m = re.search(r"USB Product ID:\s*(0x[0-9a-fA-F]+)", block)
        sn_m = re.search(r"Serial Number:\s*(.+)", block)
        name_m = re.match(r"\s*([^:\n]+):", block)
        if not vid_m or int(vid_m.group(1), 16) != CANON_VENDOR_ID:
            continue
        pid_val = int(pid_m.group(1), 16) if pid_m else 0
        devices.append(
            {
                "name": name_m.group(1).strip() if name_m else "CANON USB Device",
                "vendor_id": vid_m.group(1).lower(),
                "product_id": pid_m.group(1).lower() if pid_m else "",
                "serial": sn_m.group(1).strip() if sn_m else "",
                "mode": _usb_mode_for_pid(pid_val),
            }
        )
    return devices


# ---------------------------------------------------------------------------
# Locking, manifest, cleanup, chime, notification & blank-page detection
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


@contextlib.contextmanager
def inbox_lock(inbox_dir: Path) -> Iterator[None]:
    """Exclusive advisory lock protecting inbox writes vs claim/discard."""
    inbox_dir.mkdir(parents=True, exist_ok=True)
    lock_path = inbox_dir / ".lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def ensure_inbox_dirs(inbox_dir: Path) -> None:
    for sub in ("raw", "pages", "skipped_blank"):
        (inbox_dir / sub).mkdir(parents=True, exist_ok=True)


def load_manifest(
    session_dir: Path,
    defaults: dict[str, Any] | None = None,
    manifest_filename: str = "manifest.json",
) -> dict[str, Any]:
    mf = session_dir / manifest_filename
    existing = read_json_safe(mf)
    if existing is not None:
        return existing
    base: dict[str, Any] = {
        "session_dir": str(session_dir),
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "status": "initialized",
        "mode": "duplex",
        "skip_blank": True,
        "dpi": 300,
        "color": "Color",
        "batches": [],
        "pages": [],
        "skipped_blank": [],
        "last_error": None,
    }
    if defaults:
        base.update(defaults)
    return base


def _cleanup_expired_subdirs(root_dir: Path, days: float, exclude: Path | None = None) -> list[str]:
    removed: list[str] = []
    if days <= 0 or not root_dir.is_dir():
        return removed
    exclude_resolved = exclude.resolve() if exclude else None
    cutoff = time.time() - days * 86400.0
    reserved_names = {"inbox", "archive"}
    for entry in sorted(root_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in reserved_names:
            continue
        if exclude_resolved and entry.resolve() == exclude_resolved:
            continue
        newest = entry.stat().st_mtime
        for root, _, files in os.walk(entry):
            rp = Path(root)
            for fname in files:
                try:
                    mt = (rp / fname).stat().st_mtime
                    if mt > newest:
                        newest = mt
                except FileNotFoundError:
                    pass
        if newest < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(str(entry))
    return removed


def cleanup_old_sessions(cache_root: Path, days: float, exclude: Path | None = None) -> list[str]:
    """Clean expired legacy session dirs directly under reid-exam-scans (never inbox/)."""
    if not cache_root.is_dir():
        return []
    resolved = cache_root.resolve()
    if resolved.name != "reid-exam-scans":
        return []
    return _cleanup_expired_subdirs(resolved, days, exclude=exclude)


def cleanup_old_archives(archive_dir: Path, cache_root: Path, days: float, exclude: Path | None = None) -> list[str]:
    """Clean expired claimed archive dirs under <cache_root>/archive/ (never inbox/)."""
    if not archive_dir.is_dir():
        return []
    resolved_archive = archive_dir.resolve()
    if resolved_archive.name != "archive" or resolved_archive.parent != cache_root.resolve():
        return []
    return _cleanup_expired_subdirs(resolved_archive, days, exclude=exclude)


def play_chime() -> None:
    if not os.path.isfile(CHIME_PATH):
        return
    try:
        subprocess.Popen(
            ["afplay", CHIME_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _applescript_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def notify_macos(title: str, message: str) -> None:
    """Best-effort non-blocking macOS notification via osascript."""
    if not os.path.isfile("/usr/bin/osascript"):
        return
    script = f'display notification "{_applescript_escape(message)}" with title "{_applescript_escape(title)}"'
    try:
        subprocess.Popen(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def analyze_blank_page(
    image_path: Path,
    lum_cutoff: int = BLANK_LUMINANCE_CUTOFF,
    dark_ratio_threshold: float = BLANK_DARK_RATIO_THRESHOLD,
    margin_fraction: float = BLANK_MARGIN_FRACTION,
) -> dict[str, Any]:
    """Conservative blank-page check using macOS sips -> BMP and pure Python."""
    with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as tf:
        bmp_path = Path(tf.name)
    try:
        subprocess.run(
            ["sips", "-z", "90", "64", "-s", "format", "bmp", str(image_path), "--out", str(bmp_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
        data = bmp_path.read_bytes()
        if len(data) < 54 or data[0:2] != b"BM":
            return {"is_blank": False, "dark_ratio": 1.0, "std_dev": 0.0, "error": "invalid bmp"}
        bf_off_bits = struct.unpack_from("<I", data, 10)[0]
        width, raw_height = struct.unpack_from("<ii", data, 18)
        bpp = struct.unpack_from("<H", data, 28)[0]
        compression = struct.unpack_from("<I", data, 30)[0]
        height = abs(raw_height)
        if width <= 0 or height <= 0 or bpp not in (24, 32) or compression not in (0, 3):
            return {
                "is_blank": False,
                "dark_ratio": 1.0,
                "std_dev": 0.0,
                "error": f"unsupported bmp w={width} h={height} bpp={bpp} comp={compression}",
            }
        bytes_per_px = bpp // 8
        row_stride = ((width * bytes_per_px) + 3) & ~3

        mx = max(1, int(width * margin_fraction))
        my = max(1, int(height * margin_fraction))
        x0, x1 = mx, max(mx + 1, width - mx)
        y0, y1 = my, max(my + 1, height - my)

        dark = 0
        total = 0
        sum_l = 0.0
        sum_l2 = 0.0

        for y in range(y0, y1):
            row_start = bf_off_bits + y * row_stride
            for x in range(x0, x1):
                p = row_start + x * bytes_per_px
                if p + 2 >= len(data):
                    continue
                b = data[p]
                g = data[p + 1]
                r = data[p + 2]
                lum = 0.299 * r + 0.587 * g + 0.114 * b
                total += 1
                sum_l += lum
                sum_l2 += lum * lum
                if lum < lum_cutoff:
                    dark += 1

        if total == 0:
            return {"is_blank": False, "dark_ratio": 1.0, "std_dev": 0.0, "error": "no pixels"}
        mean = sum_l / total
        var = max(0.0, (sum_l2 / total) - mean * mean)
        std_dev = var**0.5
        dark_ratio = dark / total
        is_blank = dark_ratio < dark_ratio_threshold
        return {
            "is_blank": is_blank,
            "dark_ratio": round(dark_ratio, 6),
            "std_dev": round(std_dev, 2),
        }
    except Exception as exc:
        # Never drop a page if blank analysis fails.
        return {"is_blank": False, "dark_ratio": 1.0, "std_dev": 0.0, "error": str(exc)}
    finally:
        bmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Process & daemon state helpers
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_running_daemon_pid(paths: dict[str, Path]) -> int | None:
    pid_file = paths["daemon_pid"]
    if not pid_file.is_file():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except ValueError:
        return None
    if pid <= 0 or not _pid_alive(pid):
        return None
    # Verify PID belongs to this script to avoid recycled PID false positives.
    try:
        cmdline = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        if "scan_watch.py" not in cmdline or "daemon" not in cmdline:
            return None
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    return pid


def get_inbox_summary(paths: dict[str, Path]) -> dict[str, Any]:
    inbox_dir = paths["inbox_dir"]
    pending_path = inbox_dir / "pending.json"
    manifest = read_json_safe(pending_path)
    pages = manifest.get("pages", []) if manifest else []
    skipped = manifest.get("skipped_blank", []) if manifest else []
    batches = manifest.get("batches", []) if manifest else []
    daemon_pid = get_running_daemon_pid(paths)
    daemon_state = read_json_safe(paths["daemon_state"]) or {}
    return {
        "daemon_running": daemon_pid is not None,
        "daemon_pid": daemon_pid,
        "daemon_state": daemon_state.get("state", "stopped" if daemon_pid is None else "unknown"),
        "pending": bool(pages),
        "page_count": len(pages),
        "skipped_blank_count": len(skipped),
        "batch_count": len(batches),
        "updated_at": manifest.get("updated_at") if manifest else None,
        "pages": pages,
        "skipped_blank": skipped,
        "batches": batches,
        "inbox_dir": str(inbox_dir),
    }


def _launchctl_state() -> dict[str, Any]:
    uid = os.getuid()
    target = f"gui/{uid}/{LAUNCH_AGENT_LABEL}"
    try:
        proc = subprocess.run(
            ["launchctl", "print", target],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        return {"loaded": False, "error": str(exc)}
    if proc.returncode != 0:
        return {"loaded": False, "target": target}
    state_m = re.search(r"^\s*state\s*=\s*(.+)$", proc.stdout, flags=re.MULTILINE)
    pid_m = re.search(r"^\s*pid\s*=\s*(\d+)$", proc.stdout, flags=re.MULTILINE)
    return {
        "loaded": True,
        "target": target,
        "launchd_state": state_m.group(1).strip() if state_m else "unknown",
        "launchd_pid": int(pid_m.group(1)) if pid_m else None,
    }


# ---------------------------------------------------------------------------
# Scanning a single batch via scanimage
# ---------------------------------------------------------------------------


def run_scan_batch(
    session_dir: Path,
    config_dir: str,
    device_uri: str,
    mode: str,
    skip_blank: bool,
    dpi: int,
    color: str,
    manifest_filename: str = "manifest.json",
    preserve_status: str | None = None,
    skip_empty_manifest_creation: bool = False,
) -> dict[str, Any]:
    """Execute one ADF scan batch using scanimage and update manifest/pending JSON."""
    raw_dir = session_dir / "raw"
    pages_dir = session_dir / "pages"
    skipped_dir = session_dir / "skipped_blank"
    raw_dir.mkdir(parents=True, exist_ok=True)
    pages_dir.mkdir(parents=True, exist_ok=True)
    skipped_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = session_dir / manifest_filename
    manifest_existed = manifest_path.is_file()
    manifest = load_manifest(
        session_dir,
        defaults={
            "mode": mode,
            "skip_blank": skip_blank,
            "dpi": dpi,
            "color": color,
        },
        manifest_filename=manifest_filename,
    )
    batch_num = len(manifest["batches"]) + 1
    if manifest_existed or not skip_empty_manifest_creation:
        manifest["status"] = "scanning"
        manifest["updated_at"] = now_iso()
        write_json_atomic(manifest_path, manifest)

    source = "ADF Duplex" if mode == "duplex" else "ADF Front"
    batch_pattern = str(raw_dir / f"batch_{batch_num:02d}_page_%03d.jpg")
    scanimage_bin = find_scanimage()
    cmd = [
        scanimage_bin,
        f"-d{device_uri}",
        f"--source={source}",
        f"--mode={color}",
        f"--resolution={dpi}",
        f"--page-width={A4_WIDTH_MM}",
        f"--page-height={A4_HEIGHT_MM}",
        "-l",
        "0",
        "-t",
        "0",
        "-x",
        str(A4_WIDTH_MM),
        "-y",
        str(A4_HEIGHT_MM),
        "--format=jpeg",
        f"--batch={batch_pattern}",
    ]

    env = os.environ.copy()
    env["SANE_CONFIG_DIR"] = config_dir

    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    scanned_files = sorted(raw_dir.glob(f"batch_{batch_num:02d}_page_*.jpg"))
    scanned_files = [p for p in scanned_files if p.is_file() and p.stat().st_size > 0]

    kept_in_batch: list[str] = []
    skipped_in_batch: list[str] = []
    error_msg: str | None = None

    if proc.returncode not in (0, SANE_STATUS_NO_DOCS):
        stderr_txt = (proc.stderr or "").strip()
        error_msg = f"scanimage exited {proc.returncode}: {stderr_txt}"
    elif proc.returncode == SANE_STATUS_NO_DOCS and not scanned_files:
        error_msg = "ADF 进纸器为空，未扫描到纸张"

    next_page_idx = len(manifest["pages"]) + 1
    for raw_file in scanned_files:
        if skip_blank:
            info = analyze_blank_page(raw_file)
            if info["is_blank"]:
                dst_skip = skipped_dir / raw_file.name
                shutil.move(str(raw_file), str(dst_skip))
                skipped_in_batch.append(str(dst_skip))
                manifest["skipped_blank"].append(str(dst_skip))
                continue
        dst_page = pages_dir / f"page_{next_page_idx:03d}.jpg"
        shutil.move(str(raw_file), str(dst_page))
        next_page_idx += 1
        kept_in_batch.append(str(dst_page))
        manifest["pages"].append(str(dst_page))

    batch_record = {
        "batch": batch_num,
        "timestamp": now_iso(),
        "source": source,
        "dpi": dpi,
        "color": color,
        "scanned_count": len(scanned_files),
        "kept_count": len(kept_in_batch),
        "skipped_blank_count": len(skipped_in_batch),
        "kept_pages": kept_in_batch,
        "skipped_blank_pages": skipped_in_batch,
        "exit_code": proc.returncode,
        "error": error_msg,
        "total_kept_after": len(manifest["pages"]),
    }

    if scanned_files or (error_msg and not skip_empty_manifest_creation):
        manifest["batches"].append(batch_record)
    if scanned_files or manifest_existed or not skip_empty_manifest_creation:
        manifest["last_error"] = error_msg
        manifest["updated_at"] = now_iso()
        if preserve_status is not None:
            manifest["status"] = preserve_status
        write_json_atomic(manifest_path, manifest)

    if scanned_files:
        play_chime()
        print(
            f"[Batch {batch_num}] Scanned {len(scanned_files)} pages "
            f"(kept {len(kept_in_batch)}, skipped blank {len(skipped_in_batch)}). "
            f"Total kept: {len(manifest['pages'])}",
            flush=True,
        )
    elif error_msg:
        print(f"[Batch {batch_num}] {error_msg}", flush=True)

    return batch_record


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    paths = get_paths()
    daemon_pid = get_running_daemon_pid(paths)
    inbox_info = get_inbox_summary(paths)

    if daemon_pid is not None:
        state_data = read_json_safe(paths["daemon_state"]) or {}
        d_state = state_data.get("state", "unknown")
        ready = d_state in ("watching", "scanning")
        msg_map = {
            "watching": f"常驻扫描守护进程运行中（PID {daemon_pid}，{state_data.get('device_uri', 'canon_dr')}），随时放纸按 Start 即可扫描。",
            "scanning": f"常驻扫描守护进程正在扫描中（PID {daemon_pid}）。",
            "mass_storage": "检测到 Canon P-208II 当前处于大容量存储模式（0x1083:0x1660）。请将机身背面 Auto Start 开关拨到 OFF，并重插 USB 线。",
            "waiting_device": "常驻扫描守护进程运行中，当前未检测到就绪的 Canon P-208II（请确认 USB 已连接且展开进纸托盘）。",
        }
        report: dict[str, Any] = {
            "ready": ready,
            "daemon_running": True,
            "daemon_pid": daemon_pid,
            "daemon_state": state_data,
            "usb_devices": state_data.get("usb_devices", []),
            "sane_device": {"uri": state_data.get("device_uri")} if state_data.get("device_uri") else None,
            "inbox_pending_pages": inbox_info["page_count"],
            "inbox_skipped_blank_pages": inbox_info["skipped_blank_count"],
            "inbox_dir": str(paths["inbox_dir"]),
            "message": msg_map.get(d_state, state_data.get("last_error") or f"守护进程状态：{d_state}"),
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ready else 2

    usb_devices = probe_canon_usb()
    report = {
        "ready": False,
        "daemon_running": False,
        "usb_devices": usb_devices,
        "sane_device": None,
        "sensors": {},
        "inbox_pending_pages": inbox_info["page_count"],
        "inbox_skipped_blank_pages": inbox_info["skipped_blank_count"],
        "message": "",
    }

    if any(d["mode"] == "mass_storage" for d in usb_devices) and not any(
        d["mode"] == "scanner" for d in usb_devices
    ):
        report["message"] = (
            "检测到 Canon P-208II 当前处于大容量存储模式（0x1083:0x1660）。"
            "请将机身背面的 Auto Start 开关拨到 OFF，并重新插拔 USB 线（或合上再展开进纸托盘）。"
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2

    if not usb_devices:
        report["message"] = (
            "未检测到 Canon P-208II USB 设备。请确认 USB 线已插好，并展开进纸托盘（展开后电源自动开启）。"
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2

    try:
        with CanonSaneConfig(persistent_dir=cache_root / "sane_cfg") as cfg_dir:
            sess = SaneSession(cfg_dir)
            try:
                dev = sess.open_first_canon()
                report["sane_device"] = dev
                sensor_names = ["start", "stop", "adf-loaded"]
                if args.verbose:
                    sensor_names.extend(
                        [
                            "button-3",
                            "newfile",
                            "countonly",
                            "bypassmode",
                            "counter",
                            "roller-counter",
                            "total-counter",
                        ]
                    )
                for sname in sensor_names:
                    val = sess.read_sensor(sname)
                    if val is not None:
                        report["sensors"][sname] = val
                report["start_button_active"] = sess.has_active_option("start")
                report["adf_loaded_active"] = sess.has_active_option("adf-loaded")
                report["ready"] = bool(report["start_button_active"])
                if report["ready"]:
                    report["message"] = f"Canon P-208II 已就绪（{dev['uri']}），物理 Start 按钮传感器正常。"
                else:
                    report["message"] = f"已连接 {dev['uri']}，但未检测到可用的 start 按钮传感器。"
            finally:
                sess.close()
    except Exception as exc:
        report["message"] = f"SANE 打开扫描仪失败：{exc}"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ready"] else 2


def cmd_daemon(args: argparse.Namespace) -> int:
    """Always-on LaunchAgent daemon monitoring P-208II Start button -> inbox/."""
    paths = get_paths()
    cache_root = paths["cache_root"]
    inbox_dir = paths["inbox_dir"]
    archive_dir = paths["archive_dir"]
    pid_file = paths["daemon_pid"]
    state_file = paths["daemon_state"]

    cache_root.mkdir(parents=True, exist_ok=True)
    ensure_inbox_dirs(inbox_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)

    my_pid = os.getpid()
    pid_file.write_text(f"{my_pid}\n", encoding="utf-8")
    trigger_file = inbox_dir / ".trigger_once"

    state_obj: dict[str, Any] = {
        "pid": my_pid,
        "state": "starting",
        "device_uri": None,
        "usb_devices": [],
        "mode": args.mode,
        "skip_blank": args.skip_blank,
        "dpi": args.dpi,
        "color": args.color,
        "last_error": None,
        "last_attempt_at": None,
        "last_scan_at": None,
        "started_at": now_iso(),
        "updated_at": now_iso(),
    }
    last_logged_state: str | None = None

    def set_state(new_state: str, *, log_msg: str | None = None, **extra: Any) -> None:
        nonlocal last_logged_state
        state_obj["state"] = new_state
        state_obj["updated_at"] = now_iso()
        state_obj.update(extra)
        write_json_atomic(state_file, state_obj)
        if log_msg and new_state != last_logged_state:
            print(log_msg, flush=True)
            last_logged_state = new_state

    cleanup_old_archives(archive_dir, cache_root, args.cleanup_days)
    cleanup_old_sessions(cache_root, args.cleanup_days)
    last_cleanup = time.time()

    stop_requested = False

    def _handle_sig(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def sleep_interruptible(seconds: float) -> None:
        end = time.time() + seconds
        while not stop_requested and time.time() < end:
            time.sleep(min(0.25, max(0.0, end - time.time())))

    print(
        f"[DAEMON START] pid={my_pid} inbox={inbox_dir} mode={args.mode} "
        f"skip_blank={args.skip_blank} dpi={args.dpi} color={args.color}",
        flush=True,
    )

    with CanonSaneConfig(persistent_dir=cache_root / "sane_cfg") as cfg_dir:
        sess: SaneSession | None = None
        prev_pressed = False
        try:
            while not stop_requested:
                # Periodic archive cleanup (never deletes inbox/)
                if time.time() - last_cleanup >= 21600.0:
                    cleanup_old_archives(archive_dir, cache_root, args.cleanup_days)
                    cleanup_old_sessions(cache_root, args.cleanup_days)
                    last_cleanup = time.time()

                # Ensure device handle is open when scanner mode USB is present
                if sess is None:
                    usb_devs = probe_canon_usb_fast()
                    has_scanner = any(d["mode"] == "scanner" for d in usb_devs)
                    has_mass_storage = any(d["mode"] == "mass_storage" for d in usb_devs)

                    if has_mass_storage and not has_scanner:
                        set_state(
                            "mass_storage",
                            log_msg="[DAEMON MASS_STORAGE] 检测到 P-208II 处于大容量存储模式（0x1083:0x1660），请将背面 Auto Start 开关拨到 OFF 并重插 USB。",
                            device_uri=None,
                            usb_devices=usb_devs,
                            last_error="Auto Start 开关处于 ON（0x1083:0x1660）",
                        )
                        sleep_interruptible(2.0)
                        continue

                    if not has_scanner:
                        set_state(
                            "waiting_device",
                            log_msg="[DAEMON WAITING] 等待 Canon P-208II 连接或展开进纸托盘...",
                            device_uri=None,
                            usb_devices=usb_devs,
                            last_error=None,
                        )
                        sleep_interruptible(2.0)
                        continue

                    candidate: SaneSession | None = None
                    try:
                        candidate = SaneSession(cfg_dir)
                        dev = candidate.open_first_canon()
                        if not candidate.has_active_option("start"):
                            candidate.close()
                            raise RuntimeError("设备未暴露可用的 start 按钮传感器")
                        sess = candidate
                        prev_pressed = bool(sess.read_sensor("start"))
                        set_state(
                            "watching",
                            log_msg=f"[DAEMON WATCHING] {dev['uri']} (mode={args.mode}, skip_blank={args.skip_blank}, dpi={args.dpi})",
                            device_uri=dev["uri"],
                            usb_devices=usb_devs,
                            last_error=None,
                        )
                    except Exception as exc:
                        if candidate is not None and candidate is not sess:
                            candidate.close()
                        if sess is not None:
                            sess.close()
                            sess = None
                        set_state(
                            "waiting_device",
                            log_msg=f"[DAEMON OPEN_RETRY] {exc}",
                            device_uri=None,
                            usb_devices=usb_devs,
                            last_error=str(exc),
                        )
                        sleep_interruptible(2.0)
                        continue

                # Check manual trigger sentinel (.trigger_once) or hardware button edge
                manual_trigger = trigger_file.exists()
                if manual_trigger:
                    trigger_file.unlink(missing_ok=True)
                    pressed = False
                else:
                    try:
                        pressed = bool(sess.read_sensor("start"))
                    except Exception as exc:
                        print(f"[DAEMON SENSOR_ERROR] {exc} — reconnecting...", flush=True)
                        sess.close()
                        sess = None
                        last_logged_state = None
                        sleep_interruptible(1.0)
                        continue

                if manual_trigger or (pressed and not prev_pressed):
                    device_uri = sess.device_uri or ""
                    trigger_src = "manual" if manual_trigger else "button"
                    # CRITICAL: always release libsane USB handle BEFORE launching scanimage!
                    sess.close()
                    sess = None
                    time.sleep(0.15)

                    set_state("scanning", last_error=None, last_attempt_at=now_iso())
                    print(f"[DAEMON SCAN] trigger={trigger_src} uri={device_uri}", flush=True)
                    try:
                        with inbox_lock(inbox_dir):
                            record = run_scan_batch(
                                session_dir=inbox_dir,
                                config_dir=cfg_dir,
                                device_uri=device_uri,
                                mode=args.mode,
                                skip_blank=args.skip_blank,
                                dpi=args.dpi,
                                color=args.color,
                                manifest_filename="pending.json",
                                preserve_status="pending",
                                skip_empty_manifest_creation=True,
                            )
                        if record["scanned_count"] > 0:
                            state_obj["last_scan_at"] = record["timestamp"]
                            state_obj["last_error"] = record["error"]
                            notify_macos(
                                "Canon P-208II 扫描完成",
                                f"本次保留 {record['kept_count']} 页（跳过 {record['skipped_blank_count']} 张空白页），"
                                f"待批改共 {record['total_kept_after']} 页。全部扫完后在对话中回复“批改”即可。",
                            )
                        elif record["error"] and "ADF" in record["error"]:
                            state_obj["last_error"] = record["error"]
                            notify_macos("Canon P-208II 进纸器为空", "未检测到纸张，请放好试卷后重试。")
                        elif record["error"]:
                            state_obj["last_error"] = record["error"]
                            notify_macos("Canon P-208II 扫描异常", record["error"])
                    except Exception as exc:
                        state_obj["last_error"] = str(exc)
                        print(f"[DAEMON SCAN_ERROR] {exc}", flush=True)
                        notify_macos("Canon P-208II 扫描失败", str(exc))

                    last_logged_state = None
                    sleep_interruptible(0.5)
                    prev_pressed = False
                    continue

                prev_pressed = pressed
                time.sleep(args.poll_interval)
        finally:
            if sess is not None:
                sess.close()
                sess = None
            state_obj["state"] = "stopped"
            state_obj["stopped_at"] = now_iso()
            state_obj["updated_at"] = now_iso()
            write_json_atomic(state_file, state_obj)
            if pid_file.is_file():
                try:
                    if int(pid_file.read_text(encoding="utf-8").strip()) == my_pid:
                        pid_file.unlink(missing_ok=True)
                except ValueError:
                    pass
            print("[DAEMON STOPPED]", flush=True)

    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Manual single-conversation watcher (fallback when daemon is disabled)."""
    paths = get_paths()
    cache_root = paths["cache_root"]
    session_dir = Path(args.session_dir).expanduser().resolve() if args.session_dir else (
        cache_root / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    ensure_inbox_dirs(session_dir)

    stop_sentinel = session_dir / ".stop"
    pid_file = session_dir / "watcher.pid"
    if stop_sentinel.exists():
        stop_sentinel.unlink(missing_ok=True)

    cleanup_old_sessions(cache_root, args.cleanup_days, exclude=session_dir)

    manifest = load_manifest(
        session_dir,
        defaults={
            "mode": args.mode,
            "skip_blank": args.skip_blank,
            "dpi": args.dpi,
            "color": args.color,
        },
    )
    manifest["status"] = "watching"
    manifest["mode"] = args.mode
    manifest["skip_blank"] = args.skip_blank
    manifest["dpi"] = args.dpi
    manifest["color"] = args.color
    manifest["pid"] = os.getpid()
    manifest["updated_at"] = now_iso()
    write_json_atomic(session_dir / "manifest.json", manifest)
    pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")

    print(f"SESSION_DIR={session_dir}", flush=True)

    stop_requested = False

    def _handle_sig(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def should_stop() -> bool:
        return stop_requested or stop_sentinel.exists()

    with CanonSaneConfig(persistent_dir=cache_root / "sane_cfg") as cfg_dir:
        sess: SaneSession | None = None
        prev_pressed = False
        try:
            while not should_stop():
                if sess is None:
                    candidate: SaneSession | None = None
                    try:
                        candidate = SaneSession(cfg_dir)
                        dev = candidate.open_first_canon()
                        if not candidate.has_active_option("start"):
                            candidate.close()
                            raise RuntimeError("设备未暴露可用的 start 按钮传感器")
                        sess = candidate
                        prev_pressed = bool(sess.read_sensor("start"))
                        manifest = load_manifest(session_dir)
                        manifest["status"] = "watching"
                        manifest["device_uri"] = dev["uri"]
                        manifest["last_error"] = None
                        manifest["updated_at"] = now_iso()
                        write_json_atomic(session_dir / "manifest.json", manifest)
                        print(
                            f"[WATCHING] {dev['uri']} (mode={args.mode}, skip_blank={args.skip_blank}, dpi={args.dpi})",
                            flush=True,
                        )
                    except Exception as exc:
                        if candidate is not None and candidate is not sess:
                            candidate.close()
                        if sess is not None:
                            sess.close()
                            sess = None
                        manifest = load_manifest(session_dir)
                        manifest["status"] = "waiting_device"
                        manifest["last_error"] = str(exc)
                        manifest["updated_at"] = now_iso()
                        write_json_atomic(session_dir / "manifest.json", manifest)
                        print(f"[WAITING_DEVICE] {exc}", flush=True)
                        for _ in range(8):
                            if should_stop():
                                break
                            time.sleep(0.25)
                        continue

                try:
                    pressed = bool(sess.read_sensor("start"))
                except Exception as exc:
                    print(f"[SENSOR_ERROR] {exc} — reconnecting...", flush=True)
                    sess.close()
                    sess = None
                    time.sleep(1.0)
                    continue

                if pressed and not prev_pressed:
                    device_uri = sess.device_uri or ""
                    sess.close()
                    sess = None
                    time.sleep(0.15)
                    try:
                        run_scan_batch(
                            session_dir=session_dir,
                            config_dir=cfg_dir,
                            device_uri=device_uri,
                            mode=args.mode,
                            skip_blank=args.skip_blank,
                            dpi=args.dpi,
                            color=args.color,
                        )
                    except Exception as exc:
                        manifest = load_manifest(session_dir)
                        manifest["last_error"] = str(exc)
                        manifest["updated_at"] = now_iso()
                        write_json_atomic(session_dir / "manifest.json", manifest)
                        print(f"[SCAN_ERROR] {exc}", flush=True)
                    time.sleep(0.5)
                    prev_pressed = False
                    continue

                prev_pressed = pressed
                time.sleep(args.poll_interval)
        finally:
            if sess is not None:
                sess.close()
                sess = None
            manifest = load_manifest(session_dir)
            manifest["status"] = "stopped"
            manifest["stopped_at"] = now_iso()
            manifest["updated_at"] = now_iso()
            write_json_atomic(session_dir / "manifest.json", manifest)
            pid_file.unlink(missing_ok=True)
            stop_sentinel.unlink(missing_ok=True)
            print(f"[STOPPED] Total kept pages: {len(manifest.get('pages', []))}", flush=True)

    return 0


def cmd_scan_once(args: argparse.Namespace) -> int:
    paths = get_paths()
    daemon_pid = get_running_daemon_pid(paths)

    # Delegate cleanly to the running daemon when no explicit --session-dir is passed.
    if args.session_dir is None and daemon_pid is not None:
        inbox_dir = paths["inbox_dir"]
        ensure_inbox_dirs(inbox_dir)
        before_pending = read_json_safe(inbox_dir / "pending.json") or {}
        before_batches = len(before_pending.get("batches", []))
        before_updated = before_pending.get("updated_at")
        before_state = read_json_safe(paths["daemon_state"]) or {}
        before_attempt = before_state.get("last_attempt_at")

        trigger_file = inbox_dir / ".trigger_once"
        trigger_file.write_text(now_iso() + "\n", encoding="utf-8")

        deadline = time.time() + 60.0
        while time.time() < deadline:
            cur_pending = read_json_safe(inbox_dir / "pending.json") or {}
            cur_batches = len(cur_pending.get("batches", []))
            cur_updated = cur_pending.get("updated_at")
            cur_state = read_json_safe(paths["daemon_state"]) or {}
            if cur_batches > before_batches or (cur_updated and cur_updated != before_updated):
                if cur_state.get("state") != "scanning":
                    print(json.dumps(get_inbox_summary(paths), ensure_ascii=False, indent=2))
                    return 0
            if (
                cur_state.get("last_attempt_at")
                and cur_state.get("last_attempt_at") != before_attempt
                and cur_state.get("state") not in ("scanning", "starting")
            ):
                print(
                    json.dumps(
                        {
                            "delegated_to_daemon": True,
                            "error": cur_state.get("last_error"),
                            "inbox": get_inbox_summary(paths),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 1 if cur_state.get("last_error") else 0
            time.sleep(0.3)

        print(json.dumps({"error": "等待常驻守护进程执行扫描超时（60s）"}, ensure_ascii=False, indent=2))
        return 1

    session_dir = Path(args.session_dir).expanduser().resolve() if args.session_dir else (
        paths["cache_root"] / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    ensure_inbox_dirs(session_dir)
    with CanonSaneConfig(persistent_dir=cache_root / "sane_cfg") as cfg_dir:
        sess = SaneSession(cfg_dir)
        try:
            dev = sess.open_first_canon()
            device_uri = dev["uri"]
        finally:
            sess.close()
        record = run_scan_batch(
            session_dir=session_dir,
            config_dir=cfg_dir,
            device_uri=device_uri,
            mode=args.mode,
            skip_blank=args.skip_blank,
            dpi=args.dpi,
            color=args.color,
        )
    print(f"SESSION_DIR={session_dir}", flush=True)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0 if record["scanned_count"] > 0 or not record["error"] else 1


def cmd_stop(args: argparse.Namespace) -> int:
    session_dir = Path(args.session_dir).expanduser().resolve()
    if not session_dir.is_dir():
        print(json.dumps({"error": f"会话目录不存在: {session_dir}"}, ensure_ascii=False))
        return 1

    stop_sentinel = session_dir / ".stop"
    pid_file = session_dir / "watcher.pid"
    stop_sentinel.write_text(now_iso() + "\n", encoding="utf-8")

    pid: int | None = None
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = None

    if pid is not None and _pid_alive(pid):
        deadline = time.time() + 20.0
        while time.time() < deadline and _pid_alive(pid):
            time.sleep(0.2)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            sig_deadline = time.time() + 5.0
            while time.time() < sig_deadline and _pid_alive(pid):
                time.sleep(0.2)

    pid_file.unlink(missing_ok=True)
    stop_sentinel.unlink(missing_ok=True)

    manifest = load_manifest(session_dir)
    if manifest.get("status") != "stopped":
        manifest["status"] = "stopped"
        manifest["stopped_at"] = now_iso()
        manifest["updated_at"] = now_iso()
        write_json_atomic(session_dir / "manifest.json", manifest)

    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    session_dir = Path(args.session_dir).expanduser().resolve()
    mf = session_dir / "manifest.json"
    if not mf.is_file():
        print(json.dumps({"error": f"未找到 manifest.json: {mf}"}, ensure_ascii=False))
        return 1
    print(mf.read_text(encoding="utf-8"), end="")
    return 0


def _clear_dir_files(directory: Path) -> None:
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        if entry.is_file() or entry.is_symlink():
            entry.unlink(missing_ok=True)


def cmd_inbox(args: argparse.Namespace) -> int:
    paths = get_paths()
    cache_root = paths["cache_root"]
    inbox_dir = paths["inbox_dir"]
    archive_dir = paths["archive_dir"]
    pending_path = inbox_dir / "pending.json"

    if args.action == "status":
        print(json.dumps(get_inbox_summary(paths), ensure_ascii=False, indent=2))
        return 0

    if args.action == "claim":
        ensure_inbox_dirs(inbox_dir)
        archive_dir.mkdir(parents=True, exist_ok=True)
        with inbox_lock(inbox_dir):
            manifest = read_json_safe(pending_path)
            pages = manifest.get("pages", []) if manifest else []
            if not manifest or not pages:
                print(
                    json.dumps(
                        {"claimed": False, "pages": [], "message": "收件箱暂无待批改试卷"},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

            base_name = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = archive_dir / base_name
            suffix = 2
            while dest.exists():
                dest = archive_dir / f"{base_name}_{suffix}"
                suffix += 1
            (dest / "pages").mkdir(parents=True, exist_ok=True)
            (dest / "skipped_blank").mkdir(parents=True, exist_ok=True)

            path_map: dict[str, str] = {}

            for p_str in list(manifest.get("pages", [])):
                src = Path(p_str)
                if src.is_file():
                    dst = dest / "pages" / src.name
                    shutil.move(str(src), str(dst))
                    path_map[p_str] = str(dst)

            # Pick up any stray files in inbox/pages/
            for stray in sorted((inbox_dir / "pages").iterdir()):
                if stray.is_file():
                    dst = dest / "pages" / stray.name
                    shutil.move(str(stray), str(dst))
                    path_map[str(stray)] = str(dst)

            for s_str in list(manifest.get("skipped_blank", [])):
                src = Path(s_str)
                if src.is_file():
                    dst = dest / "skipped_blank" / src.name
                    shutil.move(str(src), str(dst))
                    path_map[s_str] = str(dst)

            for stray in sorted((inbox_dir / "skipped_blank").iterdir()):
                if stray.is_file():
                    dst = dest / "skipped_blank" / stray.name
                    shutil.move(str(stray), str(dst))
                    path_map[str(stray)] = str(dst)

            _clear_dir_files(inbox_dir / "raw")

            def _rewrite(items: list[str], fallback_sub: str) -> list[str]:
                out: list[str] = []
                for item in items:
                    out.append(path_map.get(item, str(dest / fallback_sub / Path(item).name)))
                return out

            manifest["pages"] = _rewrite(manifest.get("pages", []), "pages")
            manifest["skipped_blank"] = _rewrite(manifest.get("skipped_blank", []), "skipped_blank")
            for b in manifest.get("batches", []):
                if isinstance(b, dict):
                    b["kept_pages"] = _rewrite(b.get("kept_pages", []), "pages")
                    b["skipped_blank_pages"] = _rewrite(b.get("skipped_blank_pages", []), "skipped_blank")

            manifest["session_dir"] = str(dest)
            manifest["status"] = "claimed"
            manifest["claimed_at"] = now_iso()
            manifest["updated_at"] = now_iso()
            write_json_atomic(dest / "manifest.json", manifest)
            pending_path.unlink(missing_ok=True)

        cleanup_old_archives(archive_dir, cache_root, args.cleanup_days, exclude=dest)
        print(
            json.dumps(
                {"claimed": True, "archive_dir": str(dest), "manifest": manifest},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.action == "discard":
        ensure_inbox_dirs(inbox_dir)
        with inbox_lock(inbox_dir):
            manifest = read_json_safe(pending_path)
            removed_pages = len(manifest.get("pages", [])) if manifest else 0
            if removed_pages == 0:
                removed_pages = sum(1 for p in (inbox_dir / "pages").iterdir() if p.is_file())
            _clear_dir_files(inbox_dir / "raw")
            _clear_dir_files(inbox_dir / "pages")
            _clear_dir_files(inbox_dir / "skipped_blank")
            pending_path.unlink(missing_ok=True)
        print(
            json.dumps({"discarded": True, "removed_pages": removed_pages}, ensure_ascii=False, indent=2)
        )
        return 0

    return 1


def _build_daemon_status_report() -> dict[str, Any]:
    paths = get_paths()
    daemon_pid = get_running_daemon_pid(paths)
    state_data = read_json_safe(paths["daemon_state"]) or {}
    inbox_info = get_inbox_summary(paths)
    return {
        "label": LAUNCH_AGENT_LABEL,
        "plist_exists": LAUNCH_AGENT_PLIST.is_file(),
        "plist_path": str(LAUNCH_AGENT_PLIST),
        "launchctl": _launchctl_state(),
        "daemon_running": daemon_pid is not None,
        "daemon_pid": daemon_pid,
        "daemon_state": state_data,
        "log_path": str(paths["daemon_log"]),
        "inbox_pending_pages": inbox_info["page_count"],
        "inbox_skipped_blank_pages": inbox_info["skipped_blank_count"],
    }


def cmd_daemon_install(args: argparse.Namespace) -> int:
    paths = get_paths()
    paths["cache_root"].mkdir(parents=True, exist_ok=True)
    ensure_inbox_dirs(paths["inbox_dir"])
    paths["archive_dir"].mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)

    python_bin = PREFERRED_PYTHON if os.path.isfile(PREFERRED_PYTHON) else sys.executable
    script_path = str(Path(__file__).resolve())
    skip_flag = "--skip-blank" if args.skip_blank else "--no-skip-blank"

    plist_data = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [
            python_bin,
            "-B",
            script_path,
            "daemon",
            "--mode",
            args.mode,
            skip_flag,
            "--dpi",
            str(args.dpi),
            "--color",
            args.color,
        ],
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(paths["daemon_log"]),
        "StandardErrorPath": str(paths["daemon_log"]),
    }

    LAUNCH_AGENT_PLIST.write_bytes(plistlib.dumps(plist_data))

    uid = os.getuid()
    domain = f"gui/{uid}"
    target = f"{domain}/{LAUNCH_AGENT_LABEL}"
    subprocess.run(["launchctl", "bootout", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    res = subprocess.run(
        ["launchctl", "bootstrap", domain, str(LAUNCH_AGENT_PLIST)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(
            json.dumps(
                {
                    "installed": False,
                    "error": f"launchctl bootstrap 失败 ({res.returncode}): {(res.stderr or res.stdout).strip()}",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    deadline = time.time() + 4.0
    while time.time() < deadline:
        st = read_json_safe(paths["daemon_state"])
        if st and st.get("state") in ("watching", "waiting_device", "mass_storage", "scanning"):
            if get_running_daemon_pid(paths) is not None:
                break
        time.sleep(0.25)

    report = _build_daemon_status_report()
    report["installed"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_daemon_uninstall(_args: argparse.Namespace) -> int:
    uid = os.getuid()
    target = f"gui/{uid}/{LAUNCH_AGENT_LABEL}"
    subprocess.run(["launchctl", "bootout", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    existed = LAUNCH_AGENT_PLIST.is_file()
    LAUNCH_AGENT_PLIST.unlink(missing_ok=True)
    print(
        json.dumps(
            {"uninstalled": True, "label": LAUNCH_AGENT_LABEL, "plist_removed": existed},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_daemon_status(_args: argparse.Namespace) -> int:
    report = _build_daemon_status_report()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["daemon_running"] else 2


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canon imageFORMULA P-208II 常驻守护进程、收件箱管理与双面批量扫描工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="检查扫描仪/守护进程状态及收件箱待批改页数")
    p_status.add_argument("--verbose", action="store_true", help="非守护模式下显示所有计数器与扩展按钮")
    p_status.set_defaults(func=cmd_status)

    def add_scan_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--mode",
            choices=("duplex", "simplex"),
            default="duplex",
            help="扫描面数：duplex=一次进纸双面（默认），simplex=仅正面",
        )
        p.add_argument(
            "--skip-blank",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="自动跳过空白背页并移至 skipped_blank/ 备份（默认开启）",
        )
        p.add_argument("--dpi", type=int, default=300, choices=(100, 150, 200, 240, 300, 400, 600))
        p.add_argument("--color", choices=("Color", "Gray"), default="Color")

    p_daemon = sub.add_parser("daemon", help="常驻监听物理 Start 按钮并累加存入 inbox/（供 LaunchAgent 调用）")
    add_scan_args(p_daemon)
    p_daemon.add_argument("--poll-interval", type=float, default=0.25, help="轮询间隔（秒，默认 0.25）")
    p_daemon.add_argument("--cleanup-days", type=float, default=3.0, help="自动清理超过 N 天的已归档扫描缓存（默认 3）")
    p_daemon.set_defaults(func=cmd_daemon)

    p_di = sub.add_parser("daemon-install", help="安装并启动 macOS LaunchAgent 常驻扫描守护进程")
    add_scan_args(p_di)
    p_di.set_defaults(func=cmd_daemon_install)

    p_du = sub.add_parser("daemon-uninstall", help="卸载并停止 macOS LaunchAgent 常驻扫描守护进程")
    p_du.set_defaults(func=cmd_daemon_uninstall)

    p_ds = sub.add_parser("daemon-status", help="查看常驻扫描守护进程与收件箱状态")
    p_ds.set_defaults(func=cmd_daemon_status)

    p_inbox = sub.add_parser("inbox", help="管理常驻扫描收件箱（status / claim / discard）")
    p_inbox.add_argument("action", choices=("status", "claim", "discard"))
    p_inbox.add_argument("--cleanup-days", type=float, default=3.0, help="claim 后清理超过 N 天的旧归档（默认 3）")
    p_inbox.set_defaults(func=cmd_inbox)

    p_watch = sub.add_parser("watch", help="（备用）单会话前台/后台监听物理 Start 按钮")
    p_watch.add_argument("--session-dir", default=None, help="扫描会话目录")
    add_scan_args(p_watch)
    p_watch.add_argument("--poll-interval", type=float, default=0.25, help="轮询间隔（秒，默认 0.25）")
    p_watch.add_argument("--cleanup-days", type=float, default=3.0, help="启动时自动清理超过 N 天的旧扫描缓存（默认 3）")
    p_watch.set_defaults(func=cmd_watch)

    p_once = sub.add_parser("scan-once", help="立即执行一次批量扫描（守护进程运行时自动委托，不抢 USB）")
    p_once.add_argument("--session-dir", default=None, help="显式指定目录时绕过收件箱直接扫描")
    add_scan_args(p_once)
    p_once.set_defaults(func=cmd_scan_once)

    p_stop = sub.add_parser("stop", help="（备用）停止单会话 watch 进程并输出最终 manifest.json")
    p_stop.add_argument("--session-dir", required=True, help="扫描会话目录")
    p_stop.set_defaults(func=cmd_stop)

    p_list = sub.add_parser("list", help="查看指定扫描会话的 manifest.json 摘要")
    p_list.add_argument("--session-dir", required=True, help="扫描会话目录")
    p_list.set_defaults(func=cmd_list)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

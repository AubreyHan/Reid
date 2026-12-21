#!/usr/bin/env python3
"""Canon imageFORMULA P-208II scanner watcher & batch helper (SANE / canon_dr).

Zero third-party Python dependencies: uses stdlib + ctypes (libsane.dylib) +
Homebrew scanimage + macOS built-in sips/afplay.

All raw and processed scan images live outside the Git repository by default
under ~/Library/Caches/reid-exam-scans/<session>/.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import datetime as dt
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants & SANE C ABI (verified against /opt/homebrew/include/sane/sane.h)
# ---------------------------------------------------------------------------

CANON_VENDOR_ID = 0x1083
P208II_MASS_STORAGE_PID = 0x1660
P208II_SCANNER_PID = 0x165F

DEFAULT_CACHE_ROOT = Path.home() / "Library" / "Caches" / "reid-exam-scans"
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
SANE_TYPE_FIXED = 2
SANE_TYPE_STRING = 3
SANE_TYPE_BUTTON = 4
SANE_TYPE_GROUP = 5

SANE_CAP_INACTIVE = 1 << 5
SANE_ACTION_GET_VALUE = 0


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
    """Temporary SANE_CONFIG_DIR enabling only canon_dr for ~0.16s discovery."""

    def __init__(self) -> None:
        self._dir: str | None = None

    def __enter__(self) -> str:
        self._dir = tempfile.mkdtemp(prefix="reid_sane_cfg_")
        cfg_dir = Path(self._dir)
        (cfg_dir / "dll.conf").write_text("canon_dr\n", encoding="utf-8")
        for cand in DEFAULT_SANE_ETC_CANDIDATES:
            src = Path(cand)
            if src.is_file():
                shutil.copy2(src, cfg_dir / "canon_dr.conf")
                break
        return self._dir

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._dir:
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
# USB detection helpers (macOS)
# ---------------------------------------------------------------------------


def probe_canon_usb() -> list[dict[str, str]]:
    """Inspect macOS USB host tree for Canon (0x1083) devices."""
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
        mode = "unknown"
        if pid_val == P208II_MASS_STORAGE_PID:
            mode = "mass_storage"
        elif pid_val == P208II_SCANNER_PID:
            mode = "scanner"
        devices.append(
            {
                "name": name_m.group(1).strip() if name_m else "CANON USB Device",
                "vendor_id": vid_m.group(1).lower(),
                "product_id": pid_m.group(1).lower() if pid_m else "",
                "serial": sn_m.group(1).strip() if sn_m else "",
                "mode": mode,
            }
        )
    return devices


# ---------------------------------------------------------------------------
# Manifest, session cleanup, chime, and blank-page detection
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_manifest(session_dir: Path, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    mf = session_dir / "manifest.json"
    if mf.is_file():
        try:
            return json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            pass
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


def cleanup_old_sessions(cache_root: Path, days: float, exclude: Path | None = None) -> list[str]:
    removed: list[str] = []
    if days <= 0 or not cache_root.is_dir():
        return removed
    resolved_root = cache_root.resolve()
    if resolved_root.name != "reid-exam-scans":
        return removed
    exclude_resolved = exclude.resolve() if exclude else None
    cutoff = time.time() - days * 86400.0
    for entry in sorted(resolved_root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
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
) -> dict[str, Any]:
    """Execute one ADF scan batch using scanimage and update manifest.json."""
    raw_dir = session_dir / "raw"
    pages_dir = session_dir / "pages"
    skipped_dir = session_dir / "skipped_blank"
    raw_dir.mkdir(parents=True, exist_ok=True)
    pages_dir.mkdir(parents=True, exist_ok=True)
    skipped_dir.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(
        session_dir,
        defaults={
            "mode": mode,
            "skip_blank": skip_blank,
            "dpi": dpi,
            "color": color,
        },
    )
    batch_num = len(manifest["batches"]) + 1
    manifest["status"] = "scanning"
    manifest["updated_at"] = now_iso()
    write_json_atomic(session_dir / "manifest.json", manifest)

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
    }
    if scanned_files or error_msg:
        manifest["batches"].append(batch_record)
    manifest["last_error"] = error_msg
    manifest["updated_at"] = now_iso()
    write_json_atomic(session_dir / "manifest.json", manifest)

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
    usb_devices = probe_canon_usb()
    report: dict[str, Any] = {
        "ready": False,
        "usb_devices": usb_devices,
        "sane_device": None,
        "sensors": {},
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
        with CanonSaneConfig() as cfg_dir:
            sess = SaneSession(cfg_dir)
            try:
                dev = sess.open_first_canon()
                report["sane_device"] = dev
                sensor_names = ["start", "stop", "adf-loaded"]
                if args.verbose:
                    sensor_names.extend(
                        ["button-3", "newfile", "countonly", "bypassmode", "counter", "roller-counter", "total-counter"]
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


def cmd_watch(args: argparse.Namespace) -> int:
    session_dir = Path(args.session_dir).expanduser().resolve() if args.session_dir else (
        DEFAULT_CACHE_ROOT / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "raw").mkdir(exist_ok=True)
    (session_dir / "pages").mkdir(exist_ok=True)
    (session_dir / "skipped_blank").mkdir(exist_ok=True)

    stop_sentinel = session_dir / ".stop"
    pid_file = session_dir / "watcher.pid"
    if stop_sentinel.exists():
        stop_sentinel.unlink(missing_ok=True)

    cleanup_old_sessions(DEFAULT_CACHE_ROOT, args.cleanup_days, exclude=session_dir)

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

    # Immediately flush session path so caller can track it.
    print(f"SESSION_DIR={session_dir}", flush=True)

    stop_requested = False

    def _handle_sig(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def should_stop() -> bool:
        return stop_requested or stop_sentinel.exists()

    with CanonSaneConfig() as cfg_dir:
        sess: SaneSession | None = None
        prev_pressed = False
        try:
            while not should_stop():
                # Ensure handle is open
                if sess is None:
                    try:
                        candidate = SaneSession(cfg_dir)
                        dev = candidate.open_first_canon()
                        if not candidate.has_active_option("start"):
                            candidate.close()
                            raise RuntimeError("设备未暴露可用的 start 按钮传感器")
                        sess = candidate
                        # Baseline read so an already-held button won't spuriously trigger
                        prev_pressed = bool(sess.read_sensor("start"))
                        manifest = load_manifest(session_dir)
                        manifest["status"] = "watching"
                        manifest["device_uri"] = dev["uri"]
                        manifest["last_error"] = None
                        manifest["updated_at"] = now_iso()
                        write_json_atomic(session_dir / "manifest.json", manifest)
                        print(f"[WATCHING] {dev['uri']} (mode={args.mode}, skip_blank={args.skip_blank}, dpi={args.dpi})", flush=True)
                    except Exception as exc:
                        if sess is not None:
                            sess.close()
                            sess = None
                        manifest = load_manifest(session_dir)
                        manifest["status"] = "waiting_device"
                        manifest["last_error"] = str(exc)
                        manifest["updated_at"] = now_iso()
                        write_json_atomic(session_dir / "manifest.json", manifest)
                        print(f"[WAITING_DEVICE] {exc}", flush=True)
                        # Wait briefly before retry, checking stop signal
                        for _ in range(8):
                            if should_stop():
                                break
                            time.sleep(0.25)
                        continue

                # Poll hardware Start button sensor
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
                    # CRITICAL: always release libsane USB handle BEFORE launching scanimage!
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
                    # Brief settle period before re-opening for next batch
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
    session_dir = Path(args.session_dir).expanduser().resolve() if args.session_dir else (
        DEFAULT_CACHE_ROOT / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    with CanonSaneConfig() as cfg_dir:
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


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canon imageFORMULA P-208II 物理按钮监听与双面批量扫描工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="检查扫描仪 USB 模式、SANE 连接及按钮传感器状态")
    p_status.add_argument("--verbose", action="store_true", help="同时显示所有计数器与扩展按钮状态")
    p_status.set_defaults(func=cmd_status)

    def add_scan_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--session-dir",
            default=None,
            help="扫描会话目录（默认：~/Library/Caches/reid-exam-scans/<YYYYMMDD_HHMMSS>）",
        )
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

    p_watch = sub.add_parser("watch", help="后台监听物理 Start 按钮，按下即自动批量扫描")
    add_scan_args(p_watch)
    p_watch.add_argument("--poll-interval", type=float, default=0.25, help="轮询间隔（秒，默认 0.25）")
    p_watch.add_argument("--cleanup-days", type=float, default=3.0, help="启动时自动清理超过 N 天的旧扫描缓存（默认 3）")
    p_watch.set_defaults(func=cmd_watch)

    p_once = sub.add_parser("scan-once", help="立即执行一次手动批量扫描（不等待按钮）")
    add_scan_args(p_once)
    p_once.set_defaults(func=cmd_scan_once)

    p_stop = sub.add_parser("stop", help="停止后台监听进程并输出最终 manifest.json")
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

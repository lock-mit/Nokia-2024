# -*- coding: utf-8 -*-
"""Spreadtrum / Unisoc BSL serial transport and FDL bootloading (UMS9117).

Implements HDLC-framed BSL protocol commands, CRC-16 (BootROM) and FDL
checksum verification, USB COM port discovery, FDL1/FDL2 profile discovery
with SHA-256 deduplication, and XML-driven partition map extraction.
"""

from __future__ import annotations

import binascii
import hashlib
import os
import struct
import threading
import time
from typing import Any, Callable

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover - optional runtime dependency
    serial = None  # type: ignore[assignment]

from . import pac_core

# ---------------------------------------------------------------------------
# BSL protocol command and reply codes
# ---------------------------------------------------------------------------
BSL_CMD_CONNECT = 0x00
BSL_CMD_START_DATA = 0x01
BSL_CMD_MIDST_DATA = 0x02
BSL_CMD_END_DATA = 0x03
BSL_CMD_EXEC_DATA = 0x04
BSL_CMD_NORMAL_RESET = 0x05
BSL_CMD_READ_FLASH = 0x06
BSL_CMD_ERASE_FLASH = 0x0A
BSL_CMD_KEEP_CHARGE = 0x13

BSL_REP_ACK = 0x80
BSL_REP_VER = 0x81
BSL_REP_READ_FLASH = 0x93
BSL_REP_INCOMPATIBLE = 0x96

CHKSUM_CRC16 = 1
CHKSUM_FDL = 2

# ---------------------------------------------------------------------------
# FDL load addresses / step sizes and NV partition constants
# ---------------------------------------------------------------------------
FDL1_ADDR = 0x6200
FDL1_STEP = 528
FDL2_ADDR = 0x80100000
FDL2_STEP = 2112

NV_ADDR = 0x90000001
PHASECHECK_ADDR = 0x90000002
RUNNV_ADDR = 0x90000003
USERNV_ADDR = 0x9000001A
NV_ERASE_SIZE = 0x4000
PHASECHECK_SIZE = 0x20000
DEFAULT_NV_SIZE = 723880

# 20 readable partitions on UMS9117: (canonical_name, base_addr, max_read_size)
DEFAULT_READ_PARTITIONS: list[tuple[str, int, int]] = [
    ("nv", 0x90000001, DEFAULT_NV_SIZE),
    ("runnv", 0x90000003, DEFAULT_NV_SIZE),
    ("phasecheck", 0x90000002, PHASECHECK_SIZE),
    ("deltanv", 0x90000019, 0x10000),
    ("imstoggle", 0x9000001D, 0x1000),
    ("apn", 0x9000001B, 2 << 20),
    ("mmi_res", 0x90000004, 32 << 20),
    ("LTEDSPCODE", 0x90000005, 12 << 20),
    ("GSMDSPCODE", 0x90000006, 8 << 20),
    ("CM4CODE", 0x90000013, 4 << 20),
    ("CM4CODE_AB", 0x90000018, 4 << 20),
    ("WIFICODE", 0x90000014, 4 << 20),
    ("RomDisk", 0x9000000E, 16 << 20),
    ("OmadmFota", 0x90000008, 8 << 20),
    ("Preload_Hidden", 0x90000007, 8 << 20),
    ("boot0", 0x80000001, 4 << 20),
    ("boot1", 0x80000002, 4 << 20),
    ("EXEC_KERNEL_IMAGE", 0x80000003, 24 << 20),
    ("EXEC_USER_IMAGE", 0x80000004, 32 << 20),
    ("PreloadUdisk", 0x80000008, 24 << 20),
]

# 13 core partitions used for standard firmware extraction
DEFAULT_FLASH_PARTITIONS: frozenset[str] = frozenset({
    "nv",
    "mmi_res",
    "boot0",
    "boot1",
    "EXEC_KERNEL_IMAGE",
    "EXEC_USER_IMAGE",
    "LTEDSPCODE",
    "GSMDSPCODE",
    "CM4CODE",
    "CM4CODE_AB",
    "deltanv",
    "apn",
    "imstoggle",
})

_DEFAULT_BY_ADDR: dict[int, tuple[str, int]] = {
    addr: (name, size) for name, addr, size in DEFAULT_READ_PARTITIONS
}


class BslCancelled(RuntimeError):
    """Raised when an active BSL operation is cancelled via cancel_event."""


# ---------------------------------------------------------------------------
# XML partition map helper
# ---------------------------------------------------------------------------
def _parse_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text, 0)
        except ValueError:
            return default
    return default


def _extract_xml_entries(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("scheme_files", "files", "partitions", "entries", "scheme"):
            val = parsed.get(key)
            if isinstance(val, list):
                return val
    return []


def partitions_from_xml(xml_bytes: bytes) -> list[tuple[str, int, int, str]]:
    """Build a partition extraction map from UMS9117 XML metadata.

    Returns a list of ``(name, base_addr, max_read_size, ptype)`` tuples
    by delegating XML parsing to ``pac_core.parse_ums9117_xml``.
    """
    parsed = pac_core.parse_ums9117_xml(xml_bytes)
    entries = _extract_xml_entries(parsed)
    out: list[tuple[str, int, int, str]] = []
    seen_addrs: set[int] = set()

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        fid = str(entry.get("id") or entry.get("fid") or entry.get("ID") or "").strip()
        ptype = str(entry.get("type") or entry.get("Type") or "").strip()
        ptype_upper = ptype.upper()

        if ptype_upper in ("FDL", "NAND_FDL", "ERASEFLASH"):
            continue
        if fid.upper() in ("FDL", "FDL2"):
            continue

        blocks = entry.get("blocks")
        raw_base = entry.get("base") if entry.get("base") is not None else entry.get("Base")
        raw_size = entry.get("size") if entry.get("size") is not None else entry.get("Size")
        if isinstance(blocks, (list, tuple)) and blocks:
            b0 = blocks[0]
            if isinstance(b0, dict):
                raw_base = b0.get("base") if b0.get("base") is not None else b0.get("Base")
                raw_size = b0.get("size") if b0.get("size") is not None else b0.get("Size")
            elif isinstance(b0, (list, tuple)) and len(b0) >= 1:
                raw_base = b0[0]
                raw_size = b0[1] if len(b0) >= 2 else 0

        base = _parse_int(raw_base)
        if base is None or base < 0x80000000 or base in seen_addrs:
            continue

        xml_size = _parse_int(raw_size, default=0) or 0
        if base in _DEFAULT_BY_ADDR:
            name, default_cap = _DEFAULT_BY_ADDR[base]
            read_cap = max(xml_size, default_cap)
        else:
            name = fid or f"part_0x{base:08X}"
            read_cap = xml_size if xml_size >= 0x10000 else (8 << 20)

        seen_addrs.add(base)
        out.append((name, base, read_cap, ptype or "CODE"))

    return out


# ---------------------------------------------------------------------------
# Port and FDL profile discovery
# ---------------------------------------------------------------------------
def find_sprd_ports() -> list[dict[str, Any]]:
    """Enumerate USB serial ports matching Spreadtrum/Unisoc BootROM or Diag."""
    if serial is None:
        return []
    try:
        comports = serial.tools.list_ports.comports()
    except Exception:
        return []

    matches: list[dict[str, Any]] = []
    for port in comports:
        hwid = getattr(port, "hwid", "") or ""
        desc = getattr(port, "description", "") or ""
        vid = getattr(port, "vid", None)
        desc_upper = desc.upper()
        if (
            vid == 0x1782
            or "1782" in hwid.upper()
            or "SPRD" in desc_upper
            or "DIAG" in desc_upper
        ):
            matches.append({
                "device": port.device,
                "description": desc,
                "hwid": hwid,
                "vid": vid,
                "pid": getattr(port, "pid", None),
            })
    return matches


def find_sprd_port() -> str | None:
    """Return the first detected Spreadtrum/Unisoc COM port device name, if any."""
    ports = find_sprd_ports()
    return ports[0]["device"] if ports else None


def _iter_dirs_depth(root: str, max_depth: int = 2) -> list[str]:
    dirs: list[str] = []
    if not root or not os.path.isdir(root):
        return dirs
    queue: list[tuple[str, int]] = [(os.path.abspath(root), 0)]
    visited: set[str] = set()
    while queue:
        cur, depth = queue.pop(0)
        norm = os.path.normcase(cur)
        if norm in visited:
            continue
        visited.add(norm)
        dirs.append(cur)
        if depth >= max_depth:
            continue
        try:
            with os.scandir(cur) as it:
                children = sorted(
                    (e.path for e in it if e.is_dir(follow_symlinks=False)),
                    key=lambda p: os.path.basename(p).lower(),
                )
        except OSError:
            continue
        for child in children:
            queue.append((child, depth + 1))
    return dirs


def _find_case_insensitive(directory: str, target_name: str) -> str | None:
    target_low = target_name.lower()
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.lower() == target_low and entry.is_file():
                    return entry.path
    except OSError:
        return None
    return None


def discover_fdl_profiles(
    search_dirs: list[str] | None = None,
    loaded_pac: Any = None,
) -> list[dict[str, Any]]:
    """Discover FDL1/FDL2 boot profiles from an open PAC and/or disk folders.

    Checks ``loaded_pac.extract_boot_profile()`` first when provided, then scans
    ``search_dirs`` up to depth 2 for ``fdl1.bin`` + sibling ``fdl2.bin`` (and
    optional ``UMS9117.xml``). Profiles are deduplicated by ``(fdl1_sha, fdl2_sha)``.
    """
    profiles: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    if loaded_pac is not None and hasattr(loaded_pac, "extract_boot_profile"):
        try:
            pac_prof = loaded_pac.extract_boot_profile()
        except Exception:
            pac_prof = None
        if isinstance(pac_prof, dict):
            f1_bytes = pac_prof.get("fdl1_bytes") or pac_prof.get("fdl1")
            f2_bytes = pac_prof.get("fdl2_bytes") or pac_prof.get("fdl2")
            xml_bytes = (
                pac_prof.get("xml_bytes")
                if pac_prof.get("xml_bytes") is not None
                else pac_prof.get("xml")
            )
            if f1_bytes and f2_bytes:
                f1_sha = pac_prof.get("fdl1_sha") or hashlib.sha256(f1_bytes).hexdigest()
                f2_sha = pac_prof.get("fdl2_sha") or hashlib.sha256(f2_bytes).hexdigest()
                key = (f1_sha, f2_sha)
                if key not in seen:
                    seen.add(key)
                    label = (
                        pac_prof.get("name")
                        or pac_prof.get("product")
                        or getattr(loaded_pac, "product", None)
                        or "PAC Boot Profile"
                    )
                    profiles.append({
                        "name": str(label),
                        "source": "pac",
                        "dir": None,
                        "fdl1_path": None,
                        "fdl2_path": None,
                        "xml_path": None,
                        "fdl1_bytes": bytes(f1_bytes),
                        "fdl2_bytes": bytes(f2_bytes),
                        "xml_bytes": xml_bytes,
                        "fdl1_sha": f1_sha,
                        "fdl2_sha": f2_sha,
                    })

    roots = [os.getcwd()] if search_dirs is None else list(search_dirs)
    for root in roots:
        for d in _iter_dirs_depth(root, max_depth=2):
            f1_path = _find_case_insensitive(d, "fdl1.bin")
            f2_path = _find_case_insensitive(d, "fdl2.bin")
            if not f1_path or not f2_path:
                continue
            try:
                with open(f1_path, "rb") as fh1:
                    f1_bytes = fh1.read()
                with open(f2_path, "rb") as fh2:
                    f2_bytes = fh2.read()
            except OSError:
                continue
            if not f1_bytes or not f2_bytes:
                continue

            f1_sha = hashlib.sha256(f1_bytes).hexdigest()
            f2_sha = hashlib.sha256(f2_bytes).hexdigest()
            key = (f1_sha, f2_sha)
            if key in seen:
                continue
            seen.add(key)

            xml_path = _find_case_insensitive(d, "UMS9117.xml")
            xml_bytes: bytes | None = None
            if xml_path:
                try:
                    with open(xml_path, "rb") as xh:
                        xml_bytes = xh.read()
                except OSError:
                    xml_path = None
                    xml_bytes = None

            rel = os.path.relpath(d, os.path.abspath(root))
            label = os.path.basename(d) if rel == "." else rel
            profiles.append({
                "name": label or ".",
                "source": "dir",
                "dir": d,
                "fdl1_path": f1_path,
                "fdl2_path": f2_path,
                "xml_path": xml_path,
                "fdl1_bytes": f1_bytes,
                "fdl2_bytes": f2_bytes,
                "xml_bytes": xml_bytes,
                "fdl1_sha": f1_sha,
                "fdl2_sha": f2_sha,
            })

    return profiles


# ---------------------------------------------------------------------------
# BSL framing and checksum primitives
# ---------------------------------------------------------------------------
def _fdl_checksum_core(payload: bytes) -> int:
    total = 0
    i = 0
    n = len(payload)
    while i + 1 < n:
        total += payload[i] | (payload[i + 1] << 8)
        i += 2
    if i < n:
        total += payload[i]
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return (~total) & 0xFFFF


def _swap16(val: int) -> int:
    return ((val & 0xFF) << 8) | ((val >> 8) & 0xFF)


def _fdl_checksum_wire(payload: bytes, tx: bool) -> bytes:
    val = _fdl_checksum_core(payload)
    if (tx and len(payload) % 2 == 0) or not tx:
        val = _swap16(val)
    return struct.pack(">H", val)


def _read_fdl_source(source: bytes | bytearray | memoryview | str | os.PathLike[str]) -> bytes:
    if isinstance(source, (bytes, bytearray, memoryview)):
        data = bytes(source)
    else:
        with open(source, "rb") as fh:
            data = fh.read()
    if not data:
        raise ValueError("FDL binary image is empty")
    return data


# ---------------------------------------------------------------------------
# BSL serial session
# ---------------------------------------------------------------------------
class BslSession:
    """Manages an HDLC-framed BSL serial session with a Unisoc device."""

    def __init__(
        self,
        port_name: str,
        log_cb: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
        baudrate: int = 115200,
    ) -> None:
        self.port_name = port_name
        self.log_cb = log_cb
        self.cancel_event = cancel_event
        self.baudrate = baudrate
        self.serial: Any = None
        self.rx = bytearray()
        self.checksum_mode = CHKSUM_CRC16

    def __enter__(self) -> "BslSession":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.close()
        return False

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise BslCancelled("BSL operation cancelled")

    def _sleep(self, seconds: float) -> None:
        self._check_cancel()
        if self.cancel_event is not None:
            if self.cancel_event.wait(seconds):
                raise BslCancelled("BSL operation cancelled")
        else:
            time.sleep(seconds)

    def _log(self, msg: str) -> None:
        if self.log_cb:
            self.log_cb(msg)

    def open_port(self, attempts: int = 50, retry_delay: float = 0.05) -> bool:
        """Open (or reopen) the serial port with a short 0.05s read timeout."""
        if serial is None:
            raise RuntimeError("pyserial is required for BSL serial communication")
        self.close()
        self.rx.clear()
        serial_exc = getattr(serial, "SerialException", OSError)
        for _ in range(attempts):
            self._check_cancel()
            try:
                self.serial = serial.Serial(self.port_name, self.baudrate, timeout=0.05)
                return True
            except (serial_exc, OSError):
                self._sleep(retry_delay)
        return False

    def close(self) -> None:
        """Close the serial port cleanly if open."""
        ser = self.serial
        self.serial = None
        if ser is not None:
            try:
                if getattr(ser, "is_open", True):
                    ser.close()
            except Exception:
                pass

    def encode_frame(self, cmd: int, data: bytes = b"") -> bytes:
        pkt = struct.pack(">HH", cmd, len(data)) + data
        if self.checksum_mode == CHKSUM_CRC16:
            pkt += struct.pack(">H", binascii.crc_hqx(pkt, 0))
        else:
            pkt += _fdl_checksum_wire(pkt, tx=True)

        out = bytearray([0x7E])
        for b in pkt:
            if b == 0x7E:
                out.extend((0x7D, 0x5E))
            elif b == 0x7D:
                out.extend((0x7D, 0x5D))
            else:
                out.append(b)
        out.append(0x7E)
        return bytes(out)

    def decode_payload(self, frame: bytes) -> tuple[int | None, bytes | None]:
        pkt = bytearray()
        i = 0
        n = len(frame)
        while i < n:
            b = frame[i]
            if b == 0x7D:
                if i + 1 >= n or frame[i + 1] not in (0x5D, 0x5E):
                    return None, None
                pkt.append(frame[i + 1] ^ 0x20)
                i += 2
            else:
                pkt.append(b)
                i += 1

        if len(pkt) < 6:
            return None, None
        cmd, length = struct.unpack(">HH", pkt[:4])
        if len(pkt) != length + 6:
            return None, None

        body = bytes(pkt[:-2])
        expected = (
            struct.pack(">H", binascii.crc_hqx(body, 0))
            if self.checksum_mode == CHKSUM_CRC16
            else _fdl_checksum_wire(body, tx=False)
        )
        if bytes(pkt[-2:]) != expected:
            return None, None
        return cmd, bytes(pkt[4:-2])

    def send_command(self, cmd: int, data: bytes = b"") -> None:
        self._check_cancel()
        if not self.serial or not getattr(self.serial, "is_open", True):
            raise RuntimeError("Serial port is closed")
        self.serial.write(self.encode_frame(cmd, data))
        self.serial.flush()

    def read_response(self, timeout: float = 3.0) -> tuple[int | None, bytes | None]:
        if not self.serial:
            return None, None
        serial_exc = getattr(serial, "SerialException", OSError) if serial is not None else OSError
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancel()
            try:
                waiting = getattr(self.serial, "in_waiting", 0) or 0
                got = self.serial.read(max(waiting, 1))
                if got:
                    self.rx.extend(got)
            except (serial_exc, OSError):
                return None, None

            while True:
                start = self.rx.find(0x7E)
                if start < 0:
                    self.rx.clear()
                    break
                if start:
                    del self.rx[:start]
                end = self.rx.find(0x7E, 1)
                if end < 0:
                    break
                raw = bytes(self.rx[1:end])
                del self.rx[: end + 1]
                if not raw:
                    continue
                cmd, data = self.decode_payload(raw)
                if cmd is not None:
                    return cmd, data

            if not got:
                time.sleep(0.002)
        return None, None

    def connect_stage(self) -> bool:
        self._check_cancel()
        if not self.serial:
            return False
        self.rx.clear()
        try:
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
        except Exception:
            return False

        for _ in range(15):
            self._check_cancel()
            try:
                self.serial.write(b"\x7E" * 4)
                self.serial.flush()
            except Exception:
                return False
            cmd, _ = self.read_response(0.3)
            if cmd in (BSL_REP_VER, BSL_REP_ACK):
                break

        for _ in range(10):
            self._check_cancel()
            self.send_command(BSL_CMD_CONNECT)
            cmd, _ = self.read_response(0.5)
            if cmd == BSL_REP_ACK:
                return True
            self._sleep(0.05)
        return False

    def load_fdl(
        self,
        source: bytes | bytearray | memoryview | str | os.PathLike[str],
        addr: int,
        step: int,
        allow_incompatible: bool = False,
        progress_cb: Callable[[int, int], None] | None = None,
        label: str = "",
    ) -> bool:
        """Upload and execute an FDL image from raw bytes or a file path."""
        self._check_cancel()
        img = _read_fdl_source(source)
        total = len(img)

        self.send_command(BSL_CMD_START_DATA, struct.pack(">II", addr, total))
        if self.read_response(3.0)[0] != BSL_REP_ACK:
            return False

        for offset in range(0, total, step):
            self._check_cancel()
            chunk = img[offset : offset + step]
            self.send_command(BSL_CMD_MIDST_DATA, chunk)
            if self.read_response(3.0)[0] != BSL_REP_ACK:
                return False
            if progress_cb:
                progress_cb(min(offset + len(chunk), total), total)

        self.send_command(BSL_CMD_END_DATA)
        if self.read_response(3.0)[0] != BSL_REP_ACK:
            return False

        self.send_command(BSL_CMD_EXEC_DATA)
        cmd, _ = self.read_response(5.0)
        ok = cmd == BSL_REP_ACK or (allow_incompatible and cmd == BSL_REP_INCOMPATIBLE)
        if ok and label:
            self._log(f"    -> {label} loaded ({total:,} bytes).")
        return ok

    def read_flash(
        self,
        addr: int,
        total_size: int,
        step: int = 4096,
        progress_cb: Callable[[int, int], None] | None = None,
        retries: int = 2,
        allow_short: bool = False,
    ) -> bytes:
        """Read ``total_size`` bytes from ``addr``, retrying failed chunks.

        Raises ``RuntimeError`` if a chunk fails all retry attempts or returns
        truncated data (unless ``allow_short=True`` reaches a clean device EOF).
        """
        self._check_cancel()
        if total_size < 0:
            raise ValueError(f"Invalid read size: {total_size}")
        if total_size == 0:
            return b""

        out = bytearray()
        while len(out) < total_size:
            self._check_cancel()
            offset = len(out)
            want = min(step, total_size - offset)
            chunk_ok: bytes | None = None
            eof_chunk: bytes | None = None
            eof_reached = False
            last_err = "no response"

            for attempt in range(retries + 1):
                self._check_cancel()
                self.send_command(BSL_CMD_READ_FLASH, struct.pack(">III", addr, want, offset))
                cmd, resp = self.read_response(6.0)
                if cmd == BSL_REP_READ_FLASH and resp:
                    if len(resp) >= want:
                        chunk_ok = resp[:want]
                        break
                    last_err = f"short chunk ({len(resp)}/{want} bytes)"
                    if allow_short and attempt == retries:
                        eof_chunk = resp
                        eof_reached = True
                        break
                elif cmd is None:
                    last_err = "timeout"
                elif cmd == BSL_REP_READ_FLASH:
                    last_err = "empty payload"
                    if allow_short:
                        eof_reached = True
                        break
                else:
                    last_err = f"unexpected reply 0x{cmd:02X}"
                    if allow_short:
                        eof_reached = True
                        break

                if attempt < retries:
                    self._sleep(0.02)

            if chunk_ok is not None:
                out.extend(chunk_ok)
                if progress_cb:
                    progress_cb(len(out), total_size)
                continue

            if eof_reached and allow_short:
                if eof_chunk:
                    out.extend(eof_chunk)
                    if progress_cb:
                        progress_cb(len(out), total_size)
                break

            raise RuntimeError(
                f"Flash read failed at 0x{addr:08X} offset {offset}/{total_size}: {last_err}"
            )

        return bytes(out)

    def write_flash(
        self,
        addr: int,
        data: bytes,
        step: int = 2112,
        progress_cb: Callable[[int, int], None] | None = None,
        label: str = "",
    ) -> None:
        """Write ``data`` to flash partition ``addr``."""
        self._check_cancel()
        total = len(data)
        if total == 0:
            raise ValueError("Cannot write empty flash payload")

        self.send_command(BSL_CMD_START_DATA, struct.pack(">II", addr, total))
        if self.read_response(5.0)[0] != BSL_REP_ACK:
            raise RuntimeError(f"START_DATA failed at 0x{addr:08X}")

        for offset in range(0, total, step):
            self._check_cancel()
            chunk = data[offset : offset + step]
            self.send_command(BSL_CMD_MIDST_DATA, chunk)
            if self.read_response(5.0)[0] != BSL_REP_ACK:
                raise RuntimeError(f"MIDST_DATA failed at {offset}/{total} (0x{addr:08X})")
            if progress_cb:
                progress_cb(min(offset + len(chunk), total), total)

        self.send_command(BSL_CMD_END_DATA)
        if self.read_response(5.0)[0] != BSL_REP_ACK:
            raise RuntimeError(f"END_DATA failed at 0x{addr:08X}")
        if label:
            self._log(f"    -> {label} written ({total:,} bytes).")

    def erase_flash(self, addr: int, size: int, label: str = "") -> None:
        """Erase ``size`` bytes at flash partition ``addr``."""
        self._check_cancel()
        self.send_command(BSL_CMD_ERASE_FLASH, struct.pack(">II", addr, size))
        if self.read_response(10.0)[0] != BSL_REP_ACK:
            raise RuntimeError(f"Erase rejected at 0x{addr:08X} (size 0x{size:X})")
        if label:
            self._log(f"    -> {label} erased.")

    def normal_reset(self) -> None:
        """Send BSL_CMD_NORMAL_RESET and allow the frame to flush cleanly."""
        self.send_command(BSL_CMD_NORMAL_RESET)
        time.sleep(0.15)


# ---------------------------------------------------------------------------
# High-level session establishment
# ---------------------------------------------------------------------------
def _validate_fdl_arg(fdl: bytes | bytearray | memoryview | str | os.PathLike[str], name: str) -> None:
    if isinstance(fdl, (bytes, bytearray, memoryview)):
        if not fdl:
            raise ValueError(f"{name} bytes payload is empty")
        return
    if not fdl or not os.path.isfile(fdl):
        raise FileNotFoundError(f"Missing {name} file: {fdl}")


def open_bsl_session(
    fdl1: bytes | str,
    fdl2: bytes | str,
    log_cb: Callable[[str], None] = print,
    cancel_event: threading.Event | None = None,
    wait_seconds: float = 120.0,
) -> BslSession:
    """Wait for a Unisoc device in BootROM mode, upload FDL1+FDL2, and return session.

    Guarantees ``session.close()`` if any stage raises or is cancelled so the
    serial COM port is never leaked.
    """
    if serial is None:
        raise RuntimeError("pyserial is required (pip install pyserial)")
    _validate_fdl_arg(fdl1, "FDL1")
    _validate_fdl_arg(fdl2, "FDL2")

    log_cb("Waiting for device in BootROM mode...")
    port: str | None = None
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise BslCancelled("BSL session cancelled while waiting for device")
        port = find_sprd_port()
        if port:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_for = min(0.5, remaining)
        if cancel_event is not None:
            if cancel_event.wait(sleep_for):
                raise BslCancelled("BSL session cancelled while waiting for device")
        else:
            time.sleep(sleep_for)

    if not port:
        raise RuntimeError("No Unisoc BootROM/Diag port detected within timeout")

    log_cb(f"[+] Device detected on {port}")
    session = BslSession(port, log_cb=log_cb, cancel_event=cancel_event)
    try:
        if not session.open_port():
            raise RuntimeError(f"Failed to open serial port {port}")

        log_cb("[1/3] Connecting to BootROM...")
        session.checksum_mode = CHKSUM_CRC16
        if not session.connect_stage():
            raise RuntimeError("BootROM handshake failed")

        log_cb("[2/3] Loading FDL1...")
        if not session.load_fdl(fdl1, FDL1_ADDR, FDL1_STEP, label="FDL1"):
            raise RuntimeError("FDL1 upload/execution failed")

        session._sleep(0.5)
        if not session.open_port():
            raise RuntimeError(f"Failed to reopen {port} after FDL1")

        session.checksum_mode = CHKSUM_FDL
        if not session.connect_stage():
            raise RuntimeError("FDL1 synchronization handshake failed")

        session.send_command(BSL_CMD_KEEP_CHARGE)
        session.read_response(1.0)

        log_cb("[3/3] Loading FDL2...")
        if not session.load_fdl(
            fdl2,
            FDL2_ADDR,
            FDL2_STEP,
            allow_incompatible=True,
            label="FDL2",
        ):
            raise RuntimeError("FDL2 upload/execution failed")

        session._sleep(0.3)
        return session
    except BaseException:
        session.close()
        raise

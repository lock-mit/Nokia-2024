"""Unisoc FixNV TLV engine, menu matrix editor, IMEI codec, and PhaseCheck parser."""

from __future__ import annotations

import hashlib
import re
import struct
from typing import Any, Iterable

NV_TLV_START = 4
RUN_NV_MAGIC = b"VNTS"

NV_IMEI1_ITEM = 0x0005
NV_IMEI2_ITEM = 0x0179
NV_BROWSER_ITEM = 0x0286
NV_REGION_ITEM = 0x0297
NV_MENU_ITEM = 0x02A8
NV_FW_ITEM = 0x02AB
NV_MODEL_ITEM = 0x02AE
NV_BANDS3G_ITEM = 0x0A13

# Factory RF calibration items aligned with UMS9117.xml <NVBackup>.
NV_CAL_ITEMS = [
    0x0002,
    0x0004,
    0x012D,
    0x09C4,
    0x09C7,
    *range(0x09C8, 0x09D8),
    0x0A01,
    0x0A02,
    0x0A04,
    0x0A05,
    0x0A08,
    0x0A09,
    0x0A0A,
    0x0A2C,
    0x0AA3,
]

# Radio band configuration, region/SKU, and model identity items.
NV_REGION_ITEMS = [
    0x012C,
    0x012E,
    0x0131,
    0x0194,
    0x0195,
    0x0297,
    0x02AE,
    0x09F2,
    0x09F4,
    0x0A13,
    0x0A18,
    0x0A21,
    0x0A22,
    0x0A25,
    0x0A30,
    0x0A42,
    0x0A44,
    0x0A45,
]

# Items protected during NV transplants when `protect_identity=True`.
NV_PROTECTED_ITEMS: dict[int, str] = {
    NV_IMEI1_ITEM: "IMEI 1",
    NV_IMEI2_ITEM: "IMEI 2",
    0x0191: "Bluetooth configuration",
    0x01F0: "SIMLock customize data",
    0x01F1: "SIMLock user data",
    0x01F2: "SIMLock NV control key",
    0x01F4: "SIMLock key",
    0x025B: "Reserved device configuration",
    NV_BROWSER_ITEM: "Browser selector",
    0x0299: "Emergency numbers",
    0x029A: "Emergency numbers",
    0x02A6: "Emergency numbers",
    NV_MENU_ITEM: "Main menu layout",
    NV_FW_ITEM: "Installed firmware version",
    0x07E4: "SIMLock configuration",
    0x0870: "Firmware-specific layout",
    0x0871: "Firmware-specific layout",
    0x0872: "Firmware-specific layout",
    0x0873: "Firmware-specific layout",
    0x091C: "SIMLock signature",
    0x091E: "SIMLock public key",
}

_VERIFIED_APP_IDS = frozenset({
    0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A,
    0x0C, 0x0D, 0x0E, 0x12, 0x14, 0x16, 0x17, 0x1D, 0x1F,
    0x20, 0x21, 0x22, 0x23, 0x24,
})

APP_CATALOG: list[dict[str, Any]] = [
    {"id": 0x01, "key": "calls", "verified": True},
    {"id": 0x02, "key": "contacts", "verified": True},
    {"id": 0x03, "key": "gallery", "verified": True},
    {"id": 0x04, "key": "browser", "verified": True},
    {"id": 0x05, "key": "messages", "verified": True},
    {"id": 0x06, "key": "camera", "verified": True},
    {"id": 0x07, "key": "facebook", "verified": True},
    {"id": 0x08, "key": "fm_radio", "verified": True},
    {"id": 0x09, "key": "clock", "verified": True},
    {"id": 0x0A, "key": "music", "verified": True},
    {"id": 0x0B, "key": "football_cup", "verified": False},
    {"id": 0x0C, "key": "settings", "verified": True},
    {"id": 0x0D, "key": "files", "verified": True},
    {"id": 0x0E, "key": "tools", "verified": True},
    {"id": 0x12, "key": "video_player", "verified": True},
    {"id": 0x14, "key": "cloud", "verified": True},
    {"id": 0x16, "key": "sim_atk_1", "verified": True},
    {"id": 0x17, "key": "sim_atk_2", "verified": True},
    {"id": 0x18, "key": "car_racing", "verified": False},
    {"id": 0x19, "key": "doodle_jump", "verified": False},
    {"id": 0x1A, "key": "crossy_road", "verified": False},
    {"id": 0x1B, "key": "ninja_up", "verified": False},
    {"id": 0x1C, "key": "air_strike", "verified": False},
    {"id": 0x1D, "key": "snake", "verified": True},
    {"id": 0x1E, "key": "arrow_master", "verified": False},
    {"id": 0x1F, "key": "blackjack", "verified": True},
    {"id": 0x20, "key": "calendar", "verified": True},
    {"id": 0x21, "key": "calculator", "verified": True},
    {"id": 0x22, "key": "voice_recorder", "verified": True},
    {"id": 0x23, "key": "flashlight", "verified": True},
    {"id": 0x24, "key": "counters", "verified": True},
]

APP_BY_ID: dict[int, dict[str, Any]] = {item["id"]: item for item in APP_CATALOG}

KOSHER_REMOVE = {
    0x04, 0x07, 0x08, 0x09, 0x14, 0x12, 0x1D,
    0x18, 0x1F, 0x19, 0x1E, 0x0B, 0x1A, 0x1B, 0x1C, 0x16, 0x17,
}
KOSHER_ADD = [0x20, 0x21, 0x22, 0x23, 0x24]

_VALID_IMEI_RBIS = ("35", "86", "01", "99", "33", "44", "45", "49", "51", "52", "53", "54")


def is_run_nv(blob: bytes | bytearray | memoryview) -> bool:
    """Return True if `blob` starts with the RunNV journal signature (b'VNTS')."""
    return len(blob) >= 4 and bytes(blob[:4]) == RUN_NV_MAGIC


def imei_luhn_ok(imei: str) -> bool:
    """Validate that `imei` is a 15-digit ASCII string passing Luhn check."""
    if not isinstance(imei, str) or len(imei) != 15 or not imei.isascii() or not imei.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(imei)):
        digit = int(ch)
        if idx % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def imei_encode(imei: str) -> bytes:
    """Encode a 15-digit IMEI string into the 8-byte Unisoc BCD NV layout."""
    if not isinstance(imei, str) or len(imei) != 15 or not imei.isascii() or not imei.isdigit():
        raise ValueError(f"Expected 15-digit ASCII IMEI, got {imei!r}")
    digits = [int(ch) for ch in imei]
    out = bytearray(8)
    out[0] = (digits[0] << 4) | 0x0A
    for i in range(7):
        out[i + 1] = digits[1 + 2 * i] | (digits[2 + 2 * i] << 4)
    return bytes(out)


def imei_decode(raw: bytes | bytearray | memoryview) -> str | None:
    """Decode an 8-byte Unisoc BCD IMEI record (marker nibble 0x0A or 0x08)."""
    if len(raw) < 8:
        return None
    marker = raw[0] & 0x0F
    if marker not in (0x08, 0x0A):
        return None
    first = raw[0] >> 4
    if first > 9:
        return None
    chars = [str(first)]
    for byte in raw[1:8]:
        lo = byte & 0x0F
        hi = byte >> 4
        if lo > 9 or hi > 9:
            return None
        chars.append(str(lo))
        chars.append(str(hi))
    return "".join(chars)


class NvItems:
    """Dynamic TLV parser and editor for Unisoc FixNV containers."""

    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        raw = bytearray(data)
        if is_run_nv(raw):
            raise ValueError("RunNV journal (VNTS) is not a FixNV item container")
        if len(raw) < NV_TLV_START:
            raise ValueError(f"NV blob too small ({len(raw)} bytes)")

        self.blob = raw
        self.magic = struct.unpack_from("<I", raw, 0)[0]
        self.items: dict[int, tuple[int, int]] = {}
        self.order: list[int] = []

        cursor = NV_TLV_START
        total = len(raw)
        while cursor + 4 <= total:
            item_id, length = struct.unpack_from("<HH", raw, cursor)
            if (item_id == 0xFFFF and length == 0xFFFF) or (item_id == 0 and length == 0):
                break
            payload_off = cursor + 4
            if payload_off + length > total:
                break
            self.items[item_id] = (length, payload_off)
            self.order.append(item_id)
            cursor = payload_off + ((length + 3) & ~3)
        self.end = cursor

    def get(self, item_id: int) -> bytes | None:
        """Return raw payload bytes for `item_id`, or None if absent."""
        entry = self.items.get(item_id)
        if entry is None:
            return None
        length, offset = entry
        return bytes(self.blob[offset:offset + length])

    def set(self, item_id: int, payload: bytes | bytearray | memoryview) -> None:
        """Overwrite an existing NV item payload, enforcing exact byte length."""
        if item_id not in self.items:
            raise KeyError(f"NV item 0x{item_id:04X} not present in FixNV")
        length, offset = self.items[item_id]
        data = bytes(payload)
        if len(data) != length:
            raise ValueError(
                f"NV item 0x{item_id:04X} expects {length} bytes, got {len(data)}"
            )
        self.blob[offset:offset + length] = data

    def read_menu(self) -> dict[str, Any]:
        """Parse menu item 0x02A8, supporting both 2-table (2024) and 1-table (2020) layouts."""
        pay = self.get(NV_MENU_ITEM)
        if pay is None or len(pay) < 8:
            raise ValueError("Menu item 0x02A8 is missing or truncated")

        item_len = len(pay)
        if item_len >= 408:
            count1, count2 = struct.unpack_from("<II", pay, 0)
            max_slots = (item_len - 8) // 8
            slots1 = [struct.unpack_from("<I", pay, 8 + 4 * i)[0] for i in range(max_slots)]
            slots2 = [
                struct.unpack_from("<I", pay, 8 + 4 * max_slots + 4 * i)[0]
                for i in range(max_slots)
            ]
            layout = "2-table"
        else:
            count1 = struct.unpack_from("<I", pay, 0)[0]
            count2 = 0
            max_slots = (item_len - 4) // 4
            slots1 = [struct.unpack_from("<I", pay, 4 + 4 * i)[0] for i in range(max_slots)]
            slots2 = []
            layout = "1-table"

        return {
            "layout": layout,
            "count1": count1,
            "count2": count2,
            "slots1": slots1,
            "slots2": slots2,
            "max_slots": max_slots,
            "item_len": item_len,
            "ids": [x for x in slots1 if x],
        }

    def write_menu(self, ids: list[int]) -> list[int]:
        """Write `ids` into menu item 0x02A8 padded with 0x00 and update table counts."""
        info = self.read_menu()
        max_slots = info["max_slots"]
        clean_ids: list[int] = []
        for raw_id in ids:
            val = int(raw_id)
            if val < 0 or val > 0xFFFFFFFF:
                raise ValueError(f"Menu app ID out of uint32 range: {val}")
            if val != 0:
                clean_ids.append(val)
        if len(clean_ids) > max_slots:
            raise ValueError(f"Menu supports at most {max_slots} entries, got {len(clean_ids)}")

        pay = bytearray(self.get(NV_MENU_ITEM) or b"")
        if info["layout"] == "2-table":
            struct.pack_into("<II", pay, 0, len(clean_ids), len(clean_ids))
            for table_idx in (0, 1):
                base = 8 + table_idx * 4 * max_slots
                for i in range(max_slots):
                    val = clean_ids[i] if i < len(clean_ids) else 0
                    struct.pack_into("<I", pay, base + 4 * i, val)
        else:
            struct.pack_into("<I", pay, 0, len(clean_ids))
            for i in range(max_slots):
                val = clean_ids[i] if i < len(clean_ids) else 0
                struct.pack_into("<I", pay, 4 + 4 * i, val)

        self.set(NV_MENU_ITEM, bytes(pay))
        return clean_ids

    def _ascii_item(self, item_id: int) -> str | None:
        raw = self.get(item_id)
        if raw is None:
            return None
        text = raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        return text or None

    def identity(self) -> dict[str, Any]:
        """Return decoded device identity, region/SKU, bands, IMEIs, and browser flag."""
        region_raw = self.get(NV_REGION_ITEM)
        region_code: str | None = None
        sku: str | None = None
        if region_raw:
            reg = region_raw[:4].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
            region_code = reg or None
            if len(region_raw) > 4:
                sku_str = region_raw[4:].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
                sku = sku_str or None

        bands_3g: list[int] = []
        bands_raw = self.get(NV_BANDS3G_ITEM)
        if bands_raw and len(bands_raw) >= 4:
            count = struct.unpack_from("<H", bands_raw, 2)[0]
            limit = min(count, (len(bands_raw) - 4) // 2)
            bands_3g = [bands_raw[4 + i * 2] for i in range(limit)]

        imei1_raw = self.get(NV_IMEI1_ITEM)
        imei2_raw = self.get(NV_IMEI2_ITEM)
        browser_raw = self.get(NV_BROWSER_ITEM)
        browser_val: int | str | None
        if browser_raw is None:
            browser_val = None
        elif len(browser_raw) <= 4:
            browser_val = int.from_bytes(browser_raw, "little")
        else:
            browser_val = browser_raw.hex()

        result: dict[str, Any] = {
            "model": self._ascii_item(NV_MODEL_ITEM),
            "region": region_code,
            "firmware": self._ascii_item(NV_FW_ITEM),
            "bands_3g": bands_3g,
            "imei1": imei_decode(imei1_raw) if imei1_raw else None,
            "imei2": imei_decode(imei2_raw) if imei2_raw else None,
            "browser_item": browser_val,
        }
        if sku is not None:
            result["sku"] = sku
        return result

    def cal_fingerprint(self) -> tuple[str, int]:
        """Compute SHA-256 fingerprint across factory RF calibration items present."""
        digest = hashlib.sha256()
        present = 0
        for item_id in NV_CAL_ITEMS:
            val = self.get(item_id)
            if val is not None:
                digest.update(struct.pack("<HI", item_id, len(val)))
                digest.update(val)
                present += 1
        return digest.hexdigest(), present

    def transplant(
        self,
        src_nv: NvItems | bytes | bytearray | memoryview,
        item_ids: Iterable[int] | None = None,
        protect_identity: bool = True,
    ) -> dict[str, Any]:
        """Copy matching-length NV items from `src_nv` into `self` in place."""
        src = src_nv if isinstance(src_nv, NvItems) else NvItems(src_nv)
        target_ids = list(self.order) if item_ids is None else list(item_ids)
        protected = (set(NV_PROTECTED_ITEMS) | set(NV_CAL_ITEMS)) if protect_identity else set()

        changed_items: list[int] = []
        changed_bytes = 0

        for item_id in target_ids:
            if item_id in protected:
                continue
            cur = self.get(item_id)
            new = src.get(item_id)
            if cur is None or new is None or len(cur) != len(new):
                continue
            if cur != new:
                self.set(item_id, new)
                changed_items.append(item_id)
                changed_bytes += len(new)

        return {
            "changed_items": changed_items,
            "changed_bytes": changed_bytes,
        }

    def patch_imeis(self, imei1: str | None, imei2: str | None) -> dict[str, Any]:
        """Validate (Luhn) and write IMEI1 (0x0005) and/or IMEI2 (0x0179) in place."""
        if imei1 is None and imei2 is None:
            raise ValueError("At least one IMEI must be provided")

        patched: list[int] = []
        if imei1 is not None:
            if not imei_luhn_ok(imei1):
                raise ValueError("Invalid IMEI1: must be 15 digits passing Luhn check")
            self.set(NV_IMEI1_ITEM, imei_encode(imei1))
            patched.append(NV_IMEI1_ITEM)
        if imei2 is not None:
            if not imei_luhn_ok(imei2):
                raise ValueError("Invalid IMEI2: must be 15 digits passing Luhn check")
            self.set(NV_IMEI2_ITEM, imei_encode(imei2))
            patched.append(NV_IMEI2_ITEM)

        return {
            "imei1": imei1,
            "imei2": imei2,
            "patched_items": patched,
        }

    def to_bytes(self) -> bytes:
        """Return the serialized NV image bytes."""
        return bytes(self.blob)


def _plausible_imei(imei: str) -> bool:
    if not imei.startswith(_VALID_IMEI_RBIS):
        return False
    if len(set(imei)) <= 4:
        return False
    if imei[:6] == imei[6:12]:
        return False
    return True


def _extract_phasecheck_imeis(blob: bytes) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    for i in range(max(0, len(blob) - 8)):
        if (blob[i] & 0x0F) not in (0x08, 0x0A):
            continue
        candidate = imei_decode(blob[i:i + 8])
        if candidate and imei_luhn_ok(candidate) and _plausible_imei(candidate):
            if candidate not in seen:
                seen.add(candidate)
                found.append(candidate)

    for match in re.finditer(rb"\d{15}", blob):
        candidate = match.group().decode("ascii")
        if imei_luhn_ok(candidate) and _plausible_imei(candidate):
            if candidate not in seen:
                seen.add(candidate)
                found.append(candidate)

    return found


def _decode_cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def parse_phasecheck(blob: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Parse a Unisoc SP09 or SP15 PhaseCheck (0x90000002) partition dump."""
    data = bytes(blob)
    if len(data) < 0x40:
        return {
            "valid": False,
            "magic": "",
            "sn1": "",
            "sn2": "",
            "station_num": 0,
            "stations": [],
            "summary": "PhaseCheck blob too small",
            "last_fail": "",
            "imeis": [],
        }

    magic_bytes = data[:4]
    magic_le = struct.unpack_from("<I", data, 0)[0]
    if magic_le == 0x53503039 or magic_bytes == b"SP09":
        fmt = "SP09"
        sn_len, max_stations, st_name_len = 24, 15, 10
        mask_fmt = "<H"
    elif magic_le == 0x53503135 or magic_bytes == b"SP15":
        fmt = "SP15"
        sn_len, max_stations, st_name_len = 64, 20, 16
        mask_fmt = "<I"
    else:
        return {
            "valid": False,
            "magic": f"0x{magic_le:08X}",
            "sn1": "",
            "sn2": "",
            "station_num": 0,
            "stations": [],
            "summary": f"Unknown PhaseCheck magic 0x{magic_le:08X}",
            "last_fail": "",
            "imeis": _extract_phasecheck_imeis(data),
        }

    sn1_off = 4
    sn2_off = sn1_off + sn_len
    st_num_off = sn2_off + sn_len
    st_names_off = st_num_off + 4
    reserved_off = st_names_off + max_stations * st_name_len
    sign_flag_off = reserved_off + 13
    last_fail_off = sign_flag_off + 1
    test_sign_off = last_fail_off + 32
    item_mask_off = test_sign_off + struct.calcsize(mask_fmt)
    struct_end = item_mask_off + struct.calcsize(mask_fmt)

    if len(data) < struct_end:
        return {
            "valid": False,
            "magic": fmt,
            "sn1": _decode_cstr(data[sn1_off:sn2_off]),
            "sn2": _decode_cstr(data[sn2_off:st_num_off]),
            "station_num": 0,
            "stations": [],
            "summary": f"Truncated {fmt} header",
            "last_fail": "",
            "imeis": _extract_phasecheck_imeis(data),
        }

    sn1 = _decode_cstr(data[sn1_off:sn2_off])
    sn2 = _decode_cstr(data[sn2_off:st_num_off])
    station_num = min(struct.unpack_from("<I", data, st_num_off)[0], max_stations)
    last_fail = _decode_cstr(data[last_fail_off:test_sign_off])
    test_sign = struct.unpack_from(mask_fmt, data, test_sign_off)[0]
    item_mask = struct.unpack_from(mask_fmt, data, item_mask_off)[0]

    stations: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    for idx in range(station_num):
        off = st_names_off + idx * st_name_len
        name = _decode_cstr(data[off:off + st_name_len])
        tested = ((test_sign >> idx) & 1) == 0
        passed = tested and (((item_mask >> idx) & 1) == 0)
        if tested:
            if passed:
                status = "PASS"
                passed_count += 1
            else:
                status = "FAIL"
                failed_count += 1
        else:
            status = "NOT_TESTED"
        stations.append({
            "index": idx,
            "name": name,
            "tested": tested,
            "passed": passed,
            "status": status,
        })

    tested_count = passed_count + failed_count
    overall = "FAIL" if failed_count else ("PASS" if tested_count else "EMPTY")
    summary = f"{overall} ({tested_count}/{station_num} tested, {failed_count} failed)"

    return {
        "valid": True,
        "magic": fmt,
        "sn1": sn1,
        "sn2": sn2,
        "station_num": station_num,
        "stations": stations,
        "summary": summary,
        "last_fail": last_fail,
        "imeis": _extract_phasecheck_imeis(data),
    }


__all__ = [
    "NV_TLV_START",
    "RUN_NV_MAGIC",
    "NV_IMEI1_ITEM",
    "NV_IMEI2_ITEM",
    "NV_BROWSER_ITEM",
    "NV_REGION_ITEM",
    "NV_MENU_ITEM",
    "NV_FW_ITEM",
    "NV_MODEL_ITEM",
    "NV_BANDS3G_ITEM",
    "NV_CAL_ITEMS",
    "NV_REGION_ITEMS",
    "NV_PROTECTED_ITEMS",
    "APP_CATALOG",
    "APP_BY_ID",
    "KOSHER_REMOVE",
    "KOSHER_ADD",
    "is_run_nv",
    "imei_luhn_ok",
    "imei_encode",
    "imei_decode",
    "NvItems",
    "parse_phasecheck",
]

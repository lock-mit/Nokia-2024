"""Unisoc/Spreadtrum .PAC firmware container parser, verifier, and safe rebuilder."""

from __future__ import annotations

import array
import hashlib
import json
import os
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

PAC_MAGIC = 0xFFFAFFFA
PAC_HDR_SIZE = 2124
PAC_ENT_SIZE = 2580

OFF_TOTALSIZE = 0x30
OFF_PRODUCT = 0x34
OFF_FILECOUNT = 0x434
OFF_FILEOFF = 0x438
OFF_MAGIC = 0x844
CRC1_OFF = 0x848
CRC2_OFF = 0x84A

E_FILEID = 4
E_FILENM = 516
E_FVER = 1028
E_SIZE = 1540
E_FILEFLAG = 1544
E_CHECKFLAG = 1548
E_DATAOFF = 1552

DHTB_HEADER_SIZE = 0x200
DHTB_SIG_DESC_SIZE = 0x60

_MUTABLE_FIDS = frozenset({"nv", "nvitem", "mmires", "mmi_res"})


class PacError(Exception):
    """Raised when a .PAC container is malformed or fails validation."""


class PacSafetyError(Exception):
    """Raised when an operation violates firmware safety invariants."""


def _build_crc16_arc_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
        table.append(crc)
    return tuple(table)


_CRC16_ARC_TABLE = _build_crc16_arc_table()
_CRC16_ARC_TABLE16 = tuple(
    _CRC16_ARC_TABLE[(_CRC16_ARC_TABLE[w & 0xFF] ^ (w >> 8)) & 0xFF]
    ^ (_CRC16_ARC_TABLE[w & 0xFF] >> 8)
    for w in range(65536)
)


def crc16_arc(data: bytes | bytearray | memoryview) -> int:
    """Compute CRC-16/ARC (reflected polynomial 0xA001, initial value 0x0000)."""
    mv = memoryview(data)
    n = len(mv)
    if n == 0:
        return 0
    crc = 0
    if sys.byteorder == "little" and n >= 2:
        words = array.array("H")
        words.frombytes(mv[: n & ~1])
        table16 = _CRC16_ARC_TABLE16
        for w in words:
            crc = table16[crc ^ w]
        if n & 1:
            crc = (crc >> 8) ^ _CRC16_ARC_TABLE[(crc ^ mv[-1]) & 0xFF]
        return crc & 0xFFFF

    table = _CRC16_ARC_TABLE
    for byte in mv:
        crc = (crc >> 8) ^ table[(crc ^ byte) & 0xFF]
    return crc & 0xFFFF


def _decode_wstr(raw: bytes | bytearray) -> str:
    text = bytes(raw).decode("utf-16-le", errors="ignore")
    nul = text.find("\x00")
    return text[:nul] if nul >= 0 else text


def _read_bytes_or_path(data_or_path: bytes | bytearray | memoryview | str | os.PathLike[str]) -> bytes:
    if isinstance(data_or_path, (str, os.PathLike)):
        with open(data_or_path, "rb") as handle:
            return handle.read()
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        return bytes(data_or_path)
    raise TypeError(f"Expected bytes or file path, got {type(data_or_path).__name__}")


def is_mutable_entry(e: dict[str, Any]) -> bool:
    """Return True strictly for NV and MMIRes partitions (Golden Rule)."""
    fid = (e.get("fid") or "").strip().lower()
    return fid in _MUTABLE_FIDS


def dhtb_verify(data_or_path: bytes | bytearray | memoryview | str | os.PathLike[str]) -> dict[str, Any]:
    """Validate a Unisoc DHTB-signed binary image and inspect its signed bounds."""
    data = _read_bytes_or_path(data_or_path)
    actual_size = len(data)
    if actual_size < 4 or data[:4] != b"DHTB":
        return {
            "has_dhtb": False,
            "valid": False,
            "declared_size": 0,
            "actual_size": actual_size,
            "detail": "Image does not start with DHTB magic",
        }
    if actual_size < 0x34:
        return {
            "has_dhtb": True,
            "valid": False,
            "declared_size": 0,
            "actual_size": actual_size,
            "detail": f"Truncated DHTB header ({actual_size} bytes)",
        }

    payload_size = struct.unpack_from("<I", data, 0x30)[0]
    desc_off = DHTB_HEADER_SIZE + payload_size
    if desc_off + DHTB_SIG_DESC_SIZE > actual_size:
        return {
            "has_dhtb": True,
            "valid": False,
            "declared_size": desc_off + DHTB_SIG_DESC_SIZE,
            "actual_size": actual_size,
            "detail": (
                f"Truncated DHTB signature descriptor: expected at {desc_off}, "
                f"image size is {actual_size}"
            ),
        }

    signed_size, data_off, sig_size, sig_off = struct.unpack_from("<QQQQ", data, desc_off + 0x10)
    if signed_size != payload_size or data_off != DHTB_HEADER_SIZE or sig_off != desc_off + DHTB_SIG_DESC_SIZE:
        return {
            "has_dhtb": True,
            "valid": False,
            "declared_size": 0,
            "actual_size": actual_size,
            "detail": "DHTB signature descriptor fields do not match header payload size",
        }
    if sig_size == 0 or sig_size > 0x10000:
        return {
            "has_dhtb": True,
            "valid": False,
            "declared_size": 0,
            "actual_size": actual_size,
            "detail": f"Implausible DHTB signature size: {sig_size}",
        }

    declared_size = sig_off + sig_size
    if declared_size > actual_size:
        return {
            "has_dhtb": True,
            "valid": False,
            "declared_size": declared_size,
            "actual_size": actual_size,
            "detail": f"Truncated DHTB image: requires {declared_size} bytes, got {actual_size}",
        }

    trailing = actual_size - declared_size
    detail = "Valid DHTB signed image (exact size)" if trailing == 0 else (
        f"Valid DHTB signed image with {trailing} trailing bytes"
    )
    return {
        "has_dhtb": True,
        "valid": True,
        "declared_size": declared_size,
        "actual_size": actual_size,
        "detail": detail,
    }


def _parse_int(text: str | None, default: int = 0) -> int:
    if not text or not text.strip():
        return default
    return int(text.strip(), 0)


def parse_ums9117_xml(xml_bytes: bytes | bytearray | str) -> dict[str, Any]:
    """Parse an embedded Unisoc BMAConfig XML descriptor (e.g. UMS9117.xml)."""
    if isinstance(xml_bytes, bytearray):
        raw: bytes | str = bytes(xml_bytes)
    else:
        raw = xml_bytes
    if isinstance(raw, bytes):
        raw = raw.rstrip(b"\x00")
    root = ET.fromstring(raw)

    product_el = root.find("./ProductList/Product")
    product = product_el.attrib.get("name", "") if product_el is not None else ""
    if not product and product_el is not None:
        product = (product_el.findtext("SchemeName") or "").strip()

    nv_backup_items: list[dict[str, Any]] = []
    for item_el in root.findall("./ProductList/Product/NVBackup/NVItem"):
        id_text = item_el.findtext("ID")
        if id_text is None:
            continue
        nv_backup_items.append({
            "id": _parse_int(id_text),
            "name": (item_el.attrib.get("name") or "").strip(),
        })

    scheme_files: list[dict[str, Any]] = []
    for file_el in root.findall("./SchemeList/Scheme/File"):
        block_el = file_el.find("Block")
        base = _parse_int(block_el.findtext("Base") if block_el is not None else None, 0)
        size = _parse_int(block_el.findtext("Size") if block_el is not None else None, 0)
        fname = (
            file_el.findtext("File")
            or file_el.findtext("FileName")
            or ""
        ).strip()
        scheme_files.append({
            "fid": (file_el.findtext("ID") or "").strip(),
            "type": (file_el.findtext("Type") or "").strip(),
            "base": base,
            "size": size,
            "fname": fname,
            "flag": _parse_int(file_el.findtext("Flag"), 0),
        })

    return {
        "product": product,
        "nv_backup_items": nv_backup_items,
        "scheme_files": scheme_files,
    }


def _sanitize_filename(raw_name: str, fallback: str) -> str:
    cleaned = raw_name.replace("\\", "/").strip()
    base = os.path.basename(cleaned).strip().strip(".")
    if not base or base in {".", ".."}:
        return fallback
    return base


class Pac:
    """Reader and safe modifier for Unisoc/Spreadtrum .PAC firmware containers."""

    def __init__(self, path_or_bytes: str | os.PathLike[str] | bytes | bytearray | memoryview,
                 strict_crc: bool = False) -> None:
        if isinstance(path_or_bytes, (str, os.PathLike)):
            self.path: str | None = os.fspath(path_or_bytes)
            with open(self.path, "rb") as handle:
                self.data = bytearray(handle.read())
        elif isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
            self.path = None
            self.data = bytearray(path_or_bytes)
        else:
            raise TypeError(f"Expected path or bytes, got {type(path_or_bytes).__name__}")

        d = self.data
        if len(d) < PAC_HDR_SIZE:
            raise PacError(f"File too small for a .PAC container ({len(d)} < {PAC_HDR_SIZE})")

        self.magic = struct.unpack_from("<I", d, OFF_MAGIC)[0]
        if self.magic != PAC_MAGIC:
            raise PacError(f"Invalid PAC magic at 0x{OFF_MAGIC:X}: 0x{self.magic:08X}")

        self.gen_version = _decode_wstr(d[0:OFF_TOTALSIZE])
        self.total_size = struct.unpack_from("<I", d, OFF_TOTALSIZE)[0]
        if self.total_size != len(d):
            raise PacError(
                f"PAC declared size ({self.total_size}) does not match actual size ({len(d)})"
            )

        self.product = _decode_wstr(d[OFF_PRODUCT:OFF_PRODUCT + 512])
        self.count = struct.unpack_from("<I", d, OFF_FILECOUNT)[0]
        self.table_off = struct.unpack_from("<I", d, OFF_FILEOFF)[0]
        if not (0 < self.count < 200):
            raise PacError(f"Implausible PAC entry count: {self.count}")
        table_end = self.table_off + self.count * PAC_ENT_SIZE
        if self.table_off < PAC_HDR_SIZE or table_end > len(d):
            raise PacError("PAC partition table extends beyond container bounds")

        self.entries: list[dict[str, Any]] = []
        for idx in range(self.count):
            base = self.table_off + idx * PAC_ENT_SIZE
            fid = _decode_wstr(d[base + E_FILEID:base + E_FILENM])
            fname = _decode_wstr(d[base + E_FILENM:base + E_FVER])
            fver = _decode_wstr(d[base + E_FVER:base + E_SIZE])
            size, fileflag, checkflag, off = struct.unpack_from("<IIII", d, base + E_SIZE)
            if size != 0 and (off < table_end or off + size > len(d)):
                raise PacError(
                    f"Entry {idx} ({fid or fname}) payload out of bounds: off={off}, size={size}, len={len(d)}"
                )
            self.entries.append({
                "idx": idx,
                "fid": fid,
                "fname": fname,
                "fver": fver,
                "size": size,
                "fileflag": fileflag,
                "checkflag": checkflag,
                "off": off,
            })

        self._crc_cache: tuple[bool, bool] | None = None
        self.crc1_ok, self.crc2_ok = self.crc_ok(use_cache=False)
        if strict_crc and not (self.crc1_ok and self.crc2_ok):
            raise PacError(
                f"PAC CRC check failed (header_ok={self.crc1_ok}, body_ok={self.crc2_ok})"
            )

    @property
    def crc1(self) -> int:
        return struct.unpack_from("<H", self.data, CRC1_OFF)[0]

    @property
    def crc2(self) -> int:
        return struct.unpack_from("<H", self.data, CRC2_OFF)[0]

    def crc_ok(self, use_cache: bool = True) -> tuple[bool, bool]:
        """Verify header CRC1 and body CRC2 against CRC-16/ARC."""
        if use_cache and self._crc_cache is not None:
            return self._crc_cache
        c1 = crc16_arc(memoryview(self.data)[0:CRC1_OFF]) == self.crc1
        c2 = crc16_arc(memoryview(self.data)[PAC_HDR_SIZE:]) == self.crc2
        self._crc_cache = (c1, c2)
        return self._crc_cache

    def has_erase_du(self) -> bool:
        """Return True if the partition table contains an EraseDU command entry."""
        return any(e["fid"].strip().lower().replace(" ", "") == "erasedu" for e in self.entries)

    def entry(self, key: str) -> dict[str, Any] | None:
        """Look up a single entry by exact fid, exact fname, substring fid, then substring fname."""
        if not key:
            return None
        low = key.lower()
        for e in self.entries:
            if e["fid"].lower() == low:
                return e
        for e in self.entries:
            if e["fname"].lower() == low:
                return e
        for e in self.entries:
            if low in e["fid"].lower():
                return e
        for e in self.entries:
            if low in e["fname"].lower():
                return e
        return None

    def entries_matching(self, key: str) -> list[dict[str, Any]]:
        """Return all entries whose fid or fname matches key (exact or substring, case-insensitive)."""
        if not key:
            return []
        low = key.lower()
        return [
            e for e in self.entries
            if low in e["fid"].lower() or low in e["fname"].lower()
        ]

    def entry_by_index(self, idx: int) -> dict[str, Any]:
        """Return the partition entry at index `idx`."""
        if not isinstance(idx, int) or idx < 0 or idx >= len(self.entries):
            raise IndexError(f"PAC entry index out of range: {idx}")
        return self.entries[idx]

    def payload(self, e: dict[str, Any]) -> bytes:
        """Return raw payload bytes for partition entry `e`."""
        if not e["size"]:
            return b""
        return bytes(self.data[e["off"]:e["off"] + e["size"]])

    def sha256_map(self) -> dict[int, tuple[str, str, str]]:
        """Return {idx: (fid, fname, sha256_hex)} across all entries."""
        result: dict[int, tuple[str, str, str]] = {}
        for e in self.entries:
            digest = hashlib.sha256(self.payload(e)).hexdigest()
            result[e["idx"]] = (e["fid"], e["fname"], digest)
        return result

    def extract_boot_profile(self) -> dict[str, Any]:
        """Extract FDL1, FDL2, and embedded XML scheme directly in memory."""
        fdl1_entry = next((e for e in self.entries if e["fid"].strip().upper() == "FDL"), None)
        fdl2_entry = next((e for e in self.entries if e["fid"].strip().upper() == "FDL2"), None)
        xml_entry = next(
            (e for e in self.entries if e["fname"].strip().lower().endswith(".xml") and e["size"] > 0),
            None,
        )

        fdl1 = self.payload(fdl1_entry) if fdl1_entry and fdl1_entry["size"] else None
        fdl2 = self.payload(fdl2_entry) if fdl2_entry and fdl2_entry["size"] else None
        xml_bytes = self.payload(xml_entry) if xml_entry else None

        return {
            "fdl1": fdl1,
            "fdl2": fdl2,
            "xml": xml_bytes,
            "fdl1_sha": hashlib.sha256(fdl1).hexdigest() if fdl1 is not None else None,
            "fdl2_sha": hashlib.sha256(fdl2).hexdigest() if fdl2 is not None else None,
            "xml_name": xml_entry["fname"] if xml_entry is not None else None,
        }

    def write_into(self, e: dict[str, Any], new_bytes: bytes | bytearray | memoryview) -> None:
        """Patch a mutable partition entry in-place when size matches and refresh CRCs."""
        if not is_mutable_entry(e):
            raise PacSafetyError(
                f"Golden Rule violation: refusing to modify protected partition {e.get('fid')!r}"
            )
        blob = bytes(new_bytes)
        if len(blob) != e["size"]:
            raise PacError(
                f"Size mismatch for {e['fid']}: expected {e['size']} bytes, got {len(blob)}"
            )
        if e["fid"].strip().lower() in {"nv", "nvitem"} and blob[:4] == b"VNTS":
            raise PacSafetyError("Refusing to write RunNV journal (VNTS) into PAC NV slot")
        self.data[e["off"]:e["off"] + e["size"]] = blob
        self.refresh_crc()

    def refresh_crc(self) -> tuple[int, int]:
        """Recalculate CRC1 and CRC2 in the PAC header."""
        c1 = crc16_arc(memoryview(self.data)[0:CRC1_OFF])
        c2 = crc16_arc(memoryview(self.data)[PAC_HDR_SIZE:])
        struct.pack_into("<H", self.data, CRC1_OFF, c1)
        struct.pack_into("<H", self.data, CRC2_OFF, c2)
        self.crc1_ok = True
        self.crc2_ok = True
        self._crc_cache = (True, True)
        return c1, c2

    def save(self, out_path: str | os.PathLike[str]) -> None:
        """Refresh CRCs and write the container to `out_path`."""
        self.refresh_crc()
        target = os.fspath(out_path)
        with open(target, "wb") as handle:
            handle.write(self.data)
        self.path = target

    def unpack(self, out_dir: str | os.PathLike[str]) -> list[dict[str, Any]]:
        """Extract all non-empty partitions to `out_dir` with sanitized unique names and manifest.json."""
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)

        used_lower: set[str] = set()
        extracted: list[dict[str, Any]] = []
        control_entries: list[dict[str, Any]] = []

        for e in self.entries:
            if not e["size"]:
                control_entries.append({
                    "idx": e["idx"],
                    "fid": e["fid"],
                    "fname": e["fname"],
                    "fileflag": e["fileflag"],
                    "checkflag": e["checkflag"],
                })
                continue

            fallback = f"{_sanitize_filename(e['fid'], 'part')}_{e['idx']}.bin"
            base_name = _sanitize_filename(e["fname"] or fallback, fallback)
            stem, ext = os.path.splitext(base_name)
            candidate = base_name
            suffix = 2
            while candidate.lower() in used_lower or candidate.lower() == "manifest.json":
                candidate = f"{stem}_{suffix}{ext}"
                suffix += 1
            used_lower.add(candidate.lower())

            data = self.payload(e)
            with open(dest / candidate, "wb") as handle:
                handle.write(data)

            extracted.append({
                "idx": e["idx"],
                "fid": e["fid"],
                "fname": e["fname"],
                "saved_name": candidate,
                "size": e["size"],
                "fileflag": e["fileflag"],
                "checkflag": e["checkflag"],
                "sha256": hashlib.sha256(data).hexdigest(),
            })

        manifest = {
            "product": self.product,
            "gen_version": self.gen_version,
            "total_size": self.total_size,
            "entry_count": self.count,
            "files": extracted,
            "control_entries": control_entries,
        }
        with open(dest / "manifest.json", "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)

        return extracted


def _rebuild_pac_internal(
    src: Pac,
    replacements_by_idx: dict[int, bytes],
    out_path: str | os.PathLike[str] | None,
    verify_golden_rule: bool,
    allow_non_mutable: bool = False,
) -> Pac:
    for idx, blob in replacements_by_idx.items():
        e = src.entry_by_index(idx)
        if not allow_non_mutable and not is_mutable_entry(e):
            raise PacSafetyError(
                f"Golden Rule violation: entry idx={idx} (fid={e['fid']!r}) is not mutable"
            )
        if e["fid"].strip().lower() in {"nv", "nvitem"} and bytes(blob[:4]) == b"VNTS":
            raise PacSafetyError("Refusing to pack RunNV journal (VNTS) into PAC NV slot")

    table_end = src.table_off + src.count * PAC_ENT_SIZE
    head = bytearray(src.data[:src.table_off])
    table = bytearray(src.data[src.table_off:table_end])

    payloads: list[bytes] = []
    cursor = table_end
    for i, e in enumerate(src.entries):
        if i in replacements_by_idx:
            blob = bytes(replacements_by_idx[i])
        else:
            blob = src.payload(e) if e["size"] else b""

        ent_off = i * PAC_ENT_SIZE
        if not blob:
            struct.pack_into("<I", table, ent_off + E_SIZE, 0)
            struct.pack_into("<I", table, ent_off + E_DATAOFF, 0)
        else:
            struct.pack_into("<I", table, ent_off + E_SIZE, len(blob))
            struct.pack_into("<I", table, ent_off + E_DATAOFF, cursor)
            payloads.append(blob)
            cursor += len(blob)

    struct.pack_into("<I", head, OFF_TOTALSIZE, cursor)
    rebuilt_raw = bytearray(head) + table + b"".join(payloads)
    struct.pack_into("<H", rebuilt_raw, CRC1_OFF, crc16_arc(memoryview(rebuilt_raw)[0:CRC1_OFF]))
    struct.pack_into("<H", rebuilt_raw, CRC2_OFF, crc16_arc(memoryview(rebuilt_raw)[PAC_HDR_SIZE:]))

    rebuilt = Pac(rebuilt_raw, strict_crc=True)

    if verify_golden_rule:
        src_hashes = src.sha256_map()
        new_hashes = rebuilt.sha256_map()
        for e in src.entries:
            if is_mutable_entry(e):
                continue
            idx = e["idx"]
            if src_hashes.get(idx) != new_hashes.get(idx):
                raise PacSafetyError(
                    f"Golden Rule violated at idx={idx} (fid={e['fid']!r}): non-mutable partition changed"
                )

    if not (rebuilt.crc1_ok and rebuilt.crc2_ok):
        raise PacError("Rebuilt PAC failed CRC verification")

    if out_path is not None:
        target = os.fspath(out_path)
        with open(target, "wb") as handle:
            handle.write(rebuilt.data)
        rebuilt.path = target

    return rebuilt


def rebuild_pac(
    src_pac: Pac | str | os.PathLike[str] | bytes | bytearray,
    replacements_by_idx: dict[int, bytes],
    out_path: str | os.PathLike[str] | None = None,
    verify_golden_rule: bool = True,
) -> Pac:
    """Rebuild a .PAC container replacing selected mutable partition indices (supports size changes)."""
    src = src_pac if isinstance(src_pac, Pac) else Pac(src_pac)
    return _rebuild_pac_internal(
        src,
        replacements_by_idx=replacements_by_idx,
        out_path=out_path,
        verify_golden_rule=verify_golden_rule,
        allow_non_mutable=False,
    )


def _match_override(e: dict[str, Any], overrides_low: dict[str, bytes]) -> bytes | None:
    fid_low = e["fid"].strip().lower()
    fname_low = os.path.basename(e["fname"].replace("\\", "/")).strip().lower()

    candidates = [fid_low, fname_low]
    if fid_low in {"nv", "nvitem"}:
        candidates.extend(("nv", "nvitem"))
    elif fid_low in {"mmires", "mmi_res"}:
        candidates.extend(("mmires", "mmi_res"))

    for key in candidates:
        if key and key in overrides_low:
            return overrides_low[key]
    return None


def build_pac_from_extracted(
    template_pac_path: str | os.PathLike[str],
    part_dir: str | os.PathLike[str],
    out_path: str | os.PathLike[str],
    overrides: dict[str, bytes] | None = None,
    allow_signed_replace: bool = False,
) -> dict[str, Any]:
    """Build a valid .PAC from a template container, an extracted directory, and optional overrides."""
    template = Pac(template_pac_path)
    pdir = Path(part_dir)
    if not pdir.is_dir():
        raise PacError(f"Partition directory does not exist: {part_dir}")

    overrides_low = {k.strip().lower(): bytes(v) for k, v in (overrides or {}).items()}
    if not allow_signed_replace:
        allowed_override_keys = set(_MUTABLE_FIDS)
        for e in template.entries:
            if is_mutable_entry(e) and e["fname"]:
                allowed_override_keys.add(
                    os.path.basename(e["fname"].replace("\\", "/")).strip().lower()
                )
        for key in overrides_low:
            if key not in allowed_override_keys:
                raise PacSafetyError(
                    f"Golden Rule violation: override {key!r} is not allowed unless allow_signed_replace=True"
                )
    if overrides_low:
        matched_keys: set[str] = set()
        for e in template.entries:
            if not e["size"]:
                continue
            fid_low = e["fid"].strip().lower()
            fname_low = os.path.basename(e["fname"].replace("\\", "/")).strip().lower()
            candidates = [fid_low, fname_low]
            if fid_low in {"nv", "nvitem"}:
                candidates.extend(("nv", "nvitem"))
            elif fid_low in {"mmires", "mmi_res"}:
                candidates.extend(("mmires", "mmi_res"))
            for key in candidates:
                if key and key in overrides_low:
                    matched_keys.add(key)
        unmatched = sorted(set(overrides_low) - matched_keys)
        if unmatched:
            raise PacError(f"Override key(s) did not match any non-empty PAC entry: {unmatched}")

    manifest_by_idx: dict[int, str] = {}
    manifest_path = pdir / "manifest.json"
    if manifest_path.is_file():
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        for item in manifest.get("files", []):
            if isinstance(item, dict) and "idx" in item and "saved_name" in item:
                manifest_by_idx[int(item["idx"])] = str(item["saved_name"])

    replacements_by_idx: dict[int, bytes] = {}
    replaced_report: list[dict[str, Any]] = []
    unchanged_count = 0

    for e in template.entries:
        if not e["size"]:
            continue

        idx = e["idx"]
        orig_bytes = template.payload(e)
        candidate: bytes | None = _match_override(e, overrides_low)

        if candidate is None:
            file_candidate: Path | None = None
            if idx in manifest_by_idx:
                mapped = pdir / os.path.basename(manifest_by_idx[idx])
                if mapped.is_file():
                    file_candidate = mapped
            if file_candidate is None and e["fname"]:
                direct = pdir / os.path.basename(e["fname"].replace("\\", "/"))
                if direct.is_file():
                    file_candidate = direct
            if file_candidate is not None:
                with open(file_candidate, "rb") as handle:
                    candidate = handle.read()

        if candidate is None or candidate == orig_bytes:
            unchanged_count += 1
            continue

        if is_mutable_entry(e):
            if e["fid"].strip().lower() in {"nv", "nvitem"} and candidate[:4] == b"VNTS":
                raise PacSafetyError("Refusing to pack RunNV journal (VNTS) into PAC NV slot")
        else:
            if not allow_signed_replace:
                raise PacSafetyError(
                    f"Golden Rule violation: non-mutable entry {e['fid']!r} ({e['fname']!r}) differs from template"
                )
            if candidate[:4] == b"DHTB" or orig_bytes[:4] == b"DHTB":
                info = dhtb_verify(candidate)
                if not info["valid"]:
                    raise PacSafetyError(
                        f"DHTB validation failed for replacement {e['fid']!r}: {info['detail']}"
                    )
                if info["declared_size"] != info["actual_size"]:
                    raise PacSafetyError(
                        f"DHTB size mismatch for {e['fid']!r}: declared {info['declared_size']}, "
                        f"actual {info['actual_size']}"
                    )

        replacements_by_idx[idx] = candidate
        replaced_report.append({
            "idx": idx,
            "fid": e["fid"],
            "fname": e["fname"],
            "old_size": len(orig_bytes),
            "new_size": len(candidate),
        })

    rebuilt = _rebuild_pac_internal(
        template,
        replacements_by_idx=replacements_by_idx,
        out_path=out_path,
        verify_golden_rule=not allow_signed_replace,
        allow_non_mutable=allow_signed_replace,
    )

    return {
        "out_path": os.fspath(out_path),
        "total_size": rebuilt.total_size,
        "entry_count": rebuilt.count,
        "crc_ok": rebuilt.crc_ok(),
        "crc1": rebuilt.crc1,
        "crc2": rebuilt.crc2,
        "replaced": replaced_report,
        "unchanged_count": unchanged_count,
        "golden_rule_enforced": not allow_signed_replace,
    }


__all__ = [
    "PAC_MAGIC",
    "PAC_HDR_SIZE",
    "PAC_ENT_SIZE",
    "OFF_TOTALSIZE",
    "OFF_PRODUCT",
    "OFF_FILECOUNT",
    "OFF_FILEOFF",
    "OFF_MAGIC",
    "CRC1_OFF",
    "CRC2_OFF",
    "E_FILEID",
    "E_FILENM",
    "E_SIZE",
    "E_FILEFLAG",
    "E_CHECKFLAG",
    "E_DATAOFF",
    "PacError",
    "PacSafetyError",
    "crc16_arc",
    "dhtb_verify",
    "parse_ums9117_xml",
    "is_mutable_entry",
    "Pac",
    "rebuild_pac",
    "build_pac_from_extracted",
]

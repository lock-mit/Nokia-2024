"""Structural MMIRes patching, language table editor, XT9 dictionary transplant,
Spreadtrum RGB565 RLE (0x1003) boot logo codec, and unified PAC build pipeline.
"""

from __future__ import annotations

import inspect
import os
import re
import struct
from typing import Any, Callable, Iterable

from .nv_engine import APP_BY_ID, NV_BROWSER_ITEM, NvItems
from .pac_core import PAC_MAGIC, Pac, PacError, PacSafetyError, rebuild_pac

# ==============================================================================
#  Structural Anchors & App Resource Blocks
# ==============================================================================
# Each image descriptor in mmi_res is 12 bytes:
#     [u32 relative_offset][u16 width][u16 height][u32 data_bank]
# Setting the MSB of relative_offset to 0x41 turns the pointer into 0x41xxxxxx
# (unmapped address space), triggering a Data Abort -> clean PMIC power-off
# when the blocked asset is loaded.

KNOWN_BANKS: frozenset[int] = frozenset({
    0x0308, 0x030A, 0x030C, 0x030E, 0x0310, 0x0312,
    0x0314, 0x0316, 0x0318, 0x031A, 0x031C,
})


def desc(off: int, w: int, h: int, bank: int) -> bytes:
    """Pack a 12-byte MMIRes image descriptor."""
    return struct.pack("<IHHI", off, w, h, bank)


class Anchor:
    """Relocatable byte-pattern anchor inside an mmi_res binary.

    `pattern` is the byte sequence to match; `wild` is the set of byte indices
    treated as wildcards so patched ROMs remain locatable.
    """

    def __init__(
        self,
        key: str,
        pattern: bytes,
        wild: Iterable[int] = (),
        desc_txt: str = "",
        pick: int | None = None,
        expect_n: int = 1,
    ) -> None:
        self.key = key
        self.pattern = bytes(pattern)
        self.wild = set(wild)
        self.desc = desc_txt
        self.pick = pick
        self.expect_n = expect_n
        self._compiled_regex: re.Pattern[bytes] | None = None

    def _regex(self) -> re.Pattern[bytes]:
        if self._compiled_regex is None:
            parts = [
                b"." if idx in self.wild else re.escape(bytes([byte]))
                for idx, byte in enumerate(self.pattern)
            ]
            self._compiled_regex = re.compile(b"".join(parts), re.DOTALL)
        return self._compiled_regex

    def find_all(self, blob: bytes | bytearray) -> list[int]:
        raw = bytes(blob) if isinstance(blob, bytearray) else blob
        return [m.start() for m in self._regex().finditer(raw)]

    def find_unique(self, blob: bytes | bytearray) -> int:
        hits = self.find_all(blob)
        if len(hits) != self.expect_n:
            raise LookupError(
                f"Anchor {self.key!r}: expected {self.expect_n} match(es), found {len(hits)}"
            )
        idx = 0 if self.pick is None else self.pick
        if not (0 <= idx < len(hits)):
            raise LookupError(f"Anchor {self.key!r}: pick index {idx} out of range")
        return hits[idx]

    def status(self, blob: bytes | bytearray) -> str:
        hits = self.find_all(blob)
        if len(hits) == self.expect_n:
            idx = 0 if self.pick is None else self.pick
            suffix = "" if self.expect_n == 1 else f"  (match {idx + 1} of {self.expect_n})"
            return f"OK   @0x{hits[idx]:08X}{suffix}"
        return f"FAIL ({len(hits)} matches, expected {self.expect_n})"


A_SC_BROWSER = Anchor(
    "SC_BROWSER",
    desc(0x214, 1, 36, 0x031A) + desc(0x68, 24, 24, 0x0316),
    wild=(15,),
    desc_txt="Shortcut table: 24x24 browser icon descriptor",
)

A_SC_RADIO = Anchor(
    "SC_RADIO",
    desc(0x104, 24, 24, 0x0316) + desc(0x36E, 24, 24, 0x0316) + desc(0x327, 24, 24, 0x0316),
    wild=(3, 15, 27),
    desc_txt="Shortcut table: three 24x24 FM radio icon descriptors",
)

A_MENU_RES = Anchor(
    "MENU_RES",
    desc(0x96, 240, 321, 0x030C) + desc(0x709E, 80, 20, 0x030C),
    wild=(3, 15),
    desc_txt="Main resource table: 240x321 FM radio background + 80x20 browser asset",
)

A_RADIO_IMG_A = Anchor(
    "RADIO_IMG_A",
    bytes.fromhex("708f0000") + b"ABMR" + bytes.fromhex("00f00080006b0005"),
    desc_txt="FM radio UI 240x128 ABMR image asset",
)

A_RADIO_IMG_B = Anchor(
    "RADIO_IMG_B",
    bytes.fromhex("552a0001") + b"ABMR" + bytes.fromhex("00f001400002"),
    desc_txt="FM radio background 240x320 ABMR image asset",
)

A_SNAKE_PAL = Anchor(
    "SNAKE_PAL",
    bytes.fromhex("ff8c00000000")
    + bytes.fromhex("120104")
    + bytes.fromhex(
        "000000090206030300000008030505020000000602030004"
        "060200000005020400040701000000030206"
    ),
    wild=(6, 7, 8),
    pick=0,
    expect_n=4,
    desc_txt="24x24 shared ABMR asset palette (41 B before anchor) and RLE token",
)

A_SNAKE_PTR = Anchor(
    "SNAKE_PTR",
    bytes.fromhex("0f008049008483035cc10600a91400d8")
    + b"\x61"
    + bytes.fromhex("a6860200de110027f0041e00a01100"),
    wild=(16,),
    desc_txt="Control byte inside compressed 24x24 ABMR asset payload",
)

A_GRAD_RAMP = Anchor(
    "GRAD_RAMP",
    bytes.fromhex("4b4a494847464544434241403f3e3d3a393837363534333231302f2e2d2c2a29"),
    wild=tuple(range(16, 26)),
    desc_txt="Cosmetic gradient ramp table (10-byte span)",
)

ALL_ANCHORS: list[Anchor] = [
    A_SC_BROWSER,
    A_SC_RADIO,
    A_MENU_RES,
    A_RADIO_IMG_A,
    A_RADIO_IMG_B,
    A_SNAKE_PAL,
    A_SNAKE_PTR,
    A_GRAD_RAMP,
]


class Write:
    """Single write operation relative to a structural Anchor."""

    def __init__(
        self,
        anchor: Anchor,
        rel: int,
        kind: str,
        value: int,
        length: int = 1,
        expect: bytes | None = None,
    ) -> None:
        if kind not in ("byte", "fill"):
            raise ValueError(f"Unsupported write kind: {kind!r}")
        if not (0 <= int(value) <= 0xFF):
            raise ValueError(f"Byte value out of range 0..255: {value!r}")
        size = 1 if kind == "byte" else int(length)
        if size <= 0:
            raise ValueError(f"Write length must be positive, got {size}")
        if expect is not None:
            expect_bytes = bytes(expect)
            if len(expect_bytes) != size:
                raise ValueError(
                    f"Expected byte length {len(expect_bytes)} does not match write size {size}"
                )
        else:
            expect_bytes = None

        self.anchor = anchor
        self.rel = int(rel)
        self.kind = kind
        self.value = int(value)
        self.length = size
        self.expect = expect_bytes

    @property
    def target_bytes(self) -> bytes:
        return bytes([self.value]) * self.length

    def bounds_ok(self, pos: int, total_len: int) -> bool:
        return 0 <= pos and (pos + self.length) <= total_len


BLOCK_ALIASES: dict[str, str] = {"snake": "icon24"}

BLOCKS: dict[str, dict[str, Any]] = {
    "browser": {
        "label": "Web Browser / Internet (triggers power-off when opened)",
        "writes": [
            Write(A_SC_BROWSER, 15, "byte", 0x41, expect=b"\x00"),
            Write(A_MENU_RES, 15, "byte", 0x41, expect=b"\x00"),
        ],
        "nv": {NV_BROWSER_ITEM: b"\x03"},
        "menu_remove": [0x04],
    },
    "radio": {
        "label": "FM Radio (triggers power-off when opened)",
        "writes": [
            Write(A_SC_RADIO, 3, "byte", 0x41, expect=b"\x00"),
            Write(A_SC_RADIO, 15, "byte", 0x41, expect=b"\x00"),
            Write(A_SC_RADIO, 27, "byte", 0x41, expect=b"\x00"),
            Write(A_MENU_RES, 3, "byte", 0x41, expect=b"\x00"),
            Write(A_RADIO_IMG_A, 20, "fill", 0xFF, length=112),
            Write(A_RADIO_IMG_B, 20, "fill", 0xFF, length=112),
        ],
        "nv": {},
        "menu_remove": [0x08],
    },
    "icon24": {
        "label": "Shared 24x24 ABMR icon asset (FM Radio / Snake depending on ROM)",
        "writes": [
            Write(A_SNAKE_PAL, -41, "fill", 0x00, length=41),
            Write(A_SNAKE_PAL, 6, "fill", 0xFF, length=3),
            Write(A_SNAKE_PTR, 16, "byte", 0x41, expect=b"\x61"),
        ],
        "nv": {},
        "menu_remove": [],
    },
    "cloud": {
        "label": "Cloud App (removed from NVRAM menu matrix only)",
        "writes": [],
        "nv": {},
        "menu_remove": [0x14],
    },
    "gradient": {
        "label": "Cosmetic gradient ramp patch (flattens 10-byte ramp to 0x30)",
        "writes": [
            Write(A_GRAD_RAMP, 16, "fill", 0x30, length=10),
        ],
        "nv": {},
        "menu_remove": [],
    },
}


def scan_corrupted(mmi_bytes: bytes | bytearray) -> list[dict[str, Any]]:
    """Scan MMIRes for image descriptors with unmapped 0x41xxxxxx pointers."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    out: list[dict[str, Any]] = []
    n = len(blob)
    if n < 12:
        return out
    pos = 3
    while True:
        idx = blob.find(b"\x41", pos)
        if idx < 0 or idx + 9 > n:
            break
        i = idx - 3
        off, w, h, bank = struct.unpack_from("<IHHI", blob, i)
        if (
            (off & 0xFF000000) == 0x41000000
            and 0 < w <= 320
            and 0 < h <= 400
            and bank in KNOWN_BANKS
        ):
            out.append({
                "offset": i,
                "rel": off & 0xFFFFFF,
                "raw_ptr": off,
                "width": w,
                "height": h,
                "bank": bank,
            })
        pos = idx + 1
    return out


def _evaluate_write(mmi_bytes: bytes, write: Write, anchor_hits: list[int]) -> dict[str, Any]:
    """Evaluate a single Write against resolved anchor hits."""
    anc = write.anchor
    if len(anchor_hits) != anc.expect_n:
        return {
            "anchor": anc.key,
            "offset": None,
            "rel": write.rel,
            "kind": write.kind,
            "length": write.length,
            "status": "unsupported",
            "current": None,
        }
    pick_idx = 0 if anc.pick is None else anc.pick
    if not (0 <= pick_idx < len(anchor_hits)):
        return {
            "anchor": anc.key,
            "offset": None,
            "rel": write.rel,
            "kind": write.kind,
            "length": write.length,
            "status": "unsupported",
            "current": None,
        }

    pos = anchor_hits[pick_idx] + write.rel
    if not write.bounds_ok(pos, len(mmi_bytes)):
        return {
            "anchor": anc.key,
            "offset": pos,
            "rel": write.rel,
            "kind": write.kind,
            "length": write.length,
            "status": "unsupported",
            "current": None,
        }

    cur = mmi_bytes[pos:pos + write.length]
    if cur == write.target_bytes:
        status = "already_applied"
    elif write.expect is None or cur == write.expect:
        status = "ready"
    else:
        status = "unsupported"

    return {
        "anchor": anc.key,
        "offset": pos,
        "rel": write.rel,
        "kind": write.kind,
        "length": write.length,
        "status": status,
        "current": cur.hex() if write.length <= 16 else cur[:16].hex() + "...",
    }


def inspect_anchors(mmi_bytes: bytes | bytearray | None) -> dict[str, Any]:
    """Inspect all structural anchors and block states in an MMIRes binary."""
    if not mmi_bytes:
        blob = b""
    else:
        blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    valid_sres = len(blob) >= 4 and blob[:4] == b"sres"

    anchor_hits_map: dict[str, list[int]] = {}
    anchors_report: dict[str, dict[str, Any]] = {}
    ok_count = 0

    for anc in ALL_ANCHORS:
        hits = anc.find_all(blob)
        anchor_hits_map[anc.key] = hits
        found = len(hits) == anc.expect_n
        pick_idx = 0 if anc.pick is None else anc.pick
        selected = hits[pick_idx] if (found and 0 <= pick_idx < len(hits)) else None
        if found:
            ok_count += 1
        anchors_report[anc.key] = {
            "key": anc.key,
            "found": found,
            "hits": hits,
            "expect_n": anc.expect_n,
            "offset": selected,
            "desc": anc.desc,
        }

    blocks_report: dict[str, dict[str, Any]] = {}
    for bkey, spec in BLOCKS.items():
        write_evals = [
            _evaluate_write(blob, w, anchor_hits_map.get(w.anchor.key, []))
            for w in spec["writes"]
        ]
        ready_cnt = sum(1 for item in write_evals if item["status"] == "ready")
        applied_cnt = sum(1 for item in write_evals if item["status"] == "already_applied")
        unsup_cnt = sum(1 for item in write_evals if item["status"] == "unsupported")

        if not write_evals:
            block_status = "ready"
        elif unsup_cnt > 0:
            block_status = "unsupported"
        elif applied_cnt == len(write_evals):
            block_status = "already_applied"
        elif applied_cnt > 0:
            block_status = "partial"
        else:
            block_status = "ready"

        blocks_report[bkey] = {
            "key": bkey,
            "label": spec["label"],
            "status": block_status,
            "writes": write_evals,
            "ready_count": ready_cnt,
            "applied_count": applied_cnt,
            "unsupported_count": unsup_cnt,
        }

    return {
        "valid_sres": valid_sres,
        "anchors": anchors_report,
        "ok_count": ok_count,
        "total_count": len(ALL_ANCHORS),
        "blocks": blocks_report,
        "corrupted_count": len(scan_corrupted(blob)),
    }


def _resolve_block_names(blocks: Iterable[str]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in blocks:
        key = BLOCK_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower())
        if key not in BLOCKS:
            raise ValueError(f"Unknown block name: {raw!r}")
        if key not in seen:
            seen.add(key)
            resolved.append(key)
    return resolved


def apply_blocks(mmi_bytes: bytearray, blocks: list[str]) -> dict[str, Any]:
    """Apply selected structural resource blocks in place to an MMIRes bytearray.

    Resolves aliases (e.g. 'snake' -> 'icon24'), validates offsets and expected
    pre-write bytes before mutating, and aggregates menu removals / NV overrides.
    """
    if not isinstance(mmi_bytes, bytearray):
        raise TypeError(f"mmi_bytes must be a mutable bytearray, got {type(mmi_bytes).__name__}")

    resolved_keys = _resolve_block_names(blocks)
    applied: list[str] = []
    already_applied: list[str] = []
    warnings: list[str] = []
    remove_menu_ids: list[int] = []
    seen_menu_remove: set[int] = set()
    nv_overrides: dict[int, bytes] = {}

    for bkey in resolved_keys:
        spec = BLOCKS[bkey]
        for app_id in spec["menu_remove"]:
            if app_id not in seen_menu_remove:
                seen_menu_remove.add(app_id)
                remove_menu_ids.append(app_id)
        nv_overrides.update(spec["nv"])

        writes: list[Write] = spec["writes"]
        if not writes:
            applied.append(bkey)
            continue

        # Pre-resolve and validate every write in the block before mutating bytes.
        snapshot = bytes(mmi_bytes)
        plan: list[tuple[Write, int, bool]] = []
        for w in writes:
            base = w.anchor.find_unique(snapshot)
            pos = base + w.rel
            if not w.bounds_ok(pos, len(snapshot)):
                raise ValueError(
                    f"Block {bkey!r}: write at {w.anchor.key}{w.rel:+d} -> 0x{pos:08X} "
                    f"(len={w.length}) out of bounds (mmi_len={len(snapshot)})"
                )
            cur = snapshot[pos:pos + w.length]
            target = w.target_bytes
            if cur == target:
                plan.append((w, pos, False))
            elif w.expect is not None and cur != w.expect:
                raise ValueError(
                    f"Block {bkey!r}: {w.anchor.key}{w.rel:+d} @0x{pos:08X} expected "
                    f"{w.expect.hex()}, found {cur.hex()}; aborting to prevent corruption"
                )
            else:
                plan.append((w, pos, True))

        changed_count = sum(1 for _, _, needs_write in plan if needs_write)
        if changed_count == 0:
            already_applied.append(bkey)
            continue

        if changed_count < len(plan):
            warnings.append(
                f"Block {bkey!r} was partially applied ({len(plan) - changed_count}/{len(plan)} "
                f"writes already present); applied remaining {changed_count} write(s)."
            )

        for w, pos, needs_write in plan:
            if needs_write:
                mmi_bytes[pos:pos + w.length] = w.target_bytes
        applied.append(bkey)

    return {
        "applied": applied,
        "already_applied": already_applied,
        "warnings": warnings,
        "remove_menu_ids": remove_menu_ids,
        "nv_overrides": nv_overrides,
    }


# ==============================================================================
#  Languages Section ('lang') & Slot Renaming
# ==============================================================================
LANG_REC = 24  # [u32 lang_id][20-byte ASCII name]
LANG_HDR = 4
SRES_SECTION_TABLE = 0x11C
SRES_SECTION_ENTRY = 12


def lang_section(mmi_bytes: bytes | bytearray | None) -> tuple[int | None, int | None]:
    """Locate the 'lang' section inside an sres MMIRes container -> (offset, size)."""
    if not mmi_bytes or len(mmi_bytes) < SRES_SECTION_TABLE + SRES_SECTION_ENTRY or mmi_bytes[:4] != b"sres":
        return None, None
    i = SRES_SECTION_TABLE
    n = len(mmi_bytes)
    while i + SRES_SECTION_ENTRY <= n:
        tag = bytes(mmi_bytes[i:i + 4])
        if not all(32 <= b < 127 for b in tag):
            break
        off, sz = struct.unpack_from("<II", mmi_bytes, i + 4)
        if tag == b"lang" and LANG_HDR <= sz < 0x10000 and off + sz <= n:
            return off, sz
        i += SRES_SECTION_ENTRY
    return None, None


def lang_entries(mmi_bytes: bytes | bytearray) -> list[dict[str, Any]]:
    """Return all physical language slots (0..N-1), preserving empty slots."""
    off, sz = lang_section(mmi_bytes)
    if off is None or sz is None:
        return []
    count = (sz - LANG_HDR) // LANG_REC
    out: list[dict[str, Any]] = []
    for slot in range(count):
        base = off + LANG_HDR + slot * LANG_REC
        lang_id = struct.unpack_from("<I", mmi_bytes, base)[0]
        raw_name = bytes(mmi_bytes[base + 4:base + LANG_REC])
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        out.append({
            "slot": slot,
            "id": lang_id,
            "name": name,
            "off": base,
        })
    return out


def lang_rename(mmi_bytes: bytes | bytearray, slot: int, new_name: str) -> bytes:
    """Rename a physical language slot in the 'lang' table (strict ASCII, <= 19 chars)."""
    ents = lang_entries(mmi_bytes)
    if not isinstance(slot, int) or isinstance(slot, bool) or not (0 <= slot < len(ents)):
        raise ValueError(f"Invalid language slot {slot}; ROM has {len(ents)} slot(s)")
    if not isinstance(new_name, str):
        raise TypeError(f"Language name must be str, got {type(new_name).__name__}")
    try:
        encoded = new_name.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("Language name must contain ASCII characters only") from exc
    if b"\x00" in encoded:
        raise ValueError("Language name cannot contain NUL bytes")
    max_len = LANG_REC - 5
    if len(encoded) > max_len:
        raise ValueError(f"Language name cannot exceed {max_len} ASCII bytes (got {len(encoded)})")

    out = bytearray(mmi_bytes)
    base = ents[slot]["off"]
    out[base + 4:base + LANG_REC] = encoded.ljust(LANG_REC - 4, b"\x00")
    return bytes(out)


# ==============================================================================
#  XT9 / Tegic Predictive Dictionaries
# ==============================================================================
T9_MARK = b"Copyright \xa9 2022 Tegic Comm"
_T9_MARK_RE = re.compile(rb"Copyright \xa9 \d{4} Tegic Comm")
T9_LANG_ID_OFF = 0x36
T9_KEYMAP_OFF = 0x80
T9_KEYMAP_SCAN_OFF = 0x200
T9_LAST_SCAN_MIN = 1000
T9_LAST_SCAN_MAX = 400000

_T9_LANG_ID_HINTS: dict[int, str] = {
    0x01: "ar",
    0x06: "da",
    0x07: "de",
    0x09: "en",
    0x0A: "es",
    0x0C: "fr",
    0x0D: "he",
    0x10: "it",
    0x15: "pl",
    0x16: "pt",
    0x18: "ru",
    0x1D: "sv",
    0x1F: "tr",
    0x20: "uk",
    0x25: "fa",
    0x28: "hi",
    0x4B: "bn",
}

_LATIN_DIACRITICS = frozenset("áàâäãåæçéèêëíìîïñóòôöõøœúùûüýÿğışłńśźżćęß")


def _extract_t9_keymap(blob: bytes, start: int) -> str:
    """Extract UTF-16LE keymap preview safely from a Tegic T9 dictionary block."""
    n = len(blob)

    def _read_u16_str(rel_start: int, max_bytes: int) -> str:
        chars: list[str] = []
        off = start + rel_start
        end_lim = min(n - 1, off + max_bytes)
        while off < end_lim:
            code = struct.unpack_from("<H", blob, off)[0]
            if code == 0:
                break
            ch = chr(code)
            if code >= 0x20 and not (0x80 <= code <= 0x9F):
                chars.append(ch)
            off += 2
        return "".join(chars)

    km = _read_u16_str(T9_KEYMAP_OFF, 0x300)
    if not km:
        km = _read_u16_str(T9_KEYMAP_SCAN_OFF, 0x180)
    return km


def _find_last_t9_padding(blob: bytes, start: int) -> tuple[int | None, int | None]:
    """Scan forward for the padding run terminating the last T9 dictionary slot."""
    n = len(blob)
    scan_start = start + T9_LAST_SCAN_MIN
    if scan_start >= n:
        return None, None
    limit = min(n, start + T9_LAST_SCAN_MAX)

    pos = scan_start
    while pos < limit:
        if blob[pos] in (0xCD, 0x00):
            run_end = pos
            cd_count = 0
            while run_end < limit and blob[run_end] in (0xCD, 0x00):
                if blob[run_end] == 0xCD:
                    cd_count += 1
                run_end += 1
            if (run_end - pos) >= 12 and cd_count >= 8:
                while run_end < n and blob[run_end] in (0xCD, 0x00):
                    run_end += 1
                return pos, run_end
            pos = run_end
        else:
            pos += 1
    return None, None


def t9_guess_lang(keymap: str, lang_id: int | None = None) -> str:
    """Identify canonical language code from a T9 keymap string and optional lang_id hint."""
    k = (keymap or "").lower()

    # Non-Latin scripts (use genuine script letters to avoid spurious header bytes)
    if any(ch in k for ch in "אבגדהוזחטיכלמנסעפצקרשתךםןףץ"):
        return "he"
    if any("\u0985" <= ch <= "\u09B9" for ch in k):
        return "bn"
    if sum(1 for ch in k if ch in "अआइईउकखगघचछजझतथदधनपफबभमयरलवशषसह") >= 2:
        return "hi"
    if any(ch in k for ch in "پچژگ"):
        return "fa"
    if any(ch in k for ch in "ابتثجحخدذرزسشصضطظعغفقكلمنهوي"):
        if lang_id == 0x25:
            return "fa"
        return "ar"

    cyr_basic = sum(1 for ch in k if ch in "абвгдежзиклмнопрстуфхцчшщыэюяё")
    if cyr_basic >= 2 and any(ch in k for ch in "іїєґ"):
        return "uk"
    if cyr_basic >= 2:
        return "ru"

    # Latin scripts by distinctive diacritics
    if any(ch in k for ch in "ğşı"):
        return "tr"
    if any(ch in k for ch in "łńśźżćę"):
        return "pl"
    if "¿" in k or "¡" in k or ("ñ" in k and "ã" not in k and "õ" not in k):
        return "es"
    if "ã" in k or "õ" in k:
        return "pt"
    if "ø" in k or "æ" in k:
        return "da"
    if "å" in k:
        return "sv"
    if ("ä" in k or "ö" in k or "ß" in k) and not any(ch in k for ch in "çèéàêâîïôùû"):
        return "de"
    if "œ" in k or (
        any(ch in k for ch in "çêûîô")
        and "ò" not in k
        and "ì" not in k
        and "ä" not in k
    ):
        return "fr"
    if "ì" in k or "ò" in k or ("à" in k and "è" in k and "ç" not in k and "ä" not in k):
        return "it"

    if ("abc" in k or "acb" in k) and not any(ch in k for ch in _LATIN_DIACRITICS):
        return "en"

    if lang_id is not None and lang_id in _T9_LANG_ID_HINTS:
        return _T9_LANG_ID_HINTS[lang_id]
    return "unknown"


def t9_blocks(mmi_bytes: bytes | bytearray | None) -> list[dict[str, Any]]:
    """Scan an MMIRes binary for Tegic XT9 dictionaries and compute exact slot bounds."""
    if not mmi_bytes:
        return []
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    if len(blob) < 4 or blob[:4] != b"sres":
        return []

    positions = [m.start() for m in _T9_MARK_RE.finditer(blob)]
    blocks: list[dict[str, Any]] = []
    n_marks = len(positions)

    for idx, start in enumerate(positions):
        if start + T9_LANG_ID_OFF >= len(blob):
            continue
        lang_id = blob[start + T9_LANG_ID_OFF]
        keymap = _extract_t9_keymap(blob, start)

        if idx + 1 < n_marks:
            slot_end: int | None = positions[idx + 1]
            p = slot_end
            # Keep the 3-byte 0xCD margin outside data_end when walking back over padding.
            guard = start + T9_LANG_ID_OFF + 1
            while p > guard and blob[p - 1] in (0xCD, 0x00):
                p -= 1
            data_end: int | None = p
        else:
            data_end, slot_end = _find_last_t9_padding(blob, start)

        data_len = (data_end - start) if data_end is not None else None
        slot_len = (slot_end - start) if slot_end is not None else None

        blocks.append({
            "index": idx,
            "id": lang_id,
            "start": start,
            "data_end": data_end,
            "slot_end": slot_end,
            "data_len": data_len,
            "slot_len": slot_len,
            "keymap": keymap,
            "lang_code": t9_guess_lang(keymap, lang_id),
        })

    return blocks


def t9_transplant(
    dst_mmi: bytes | bytearray,
    src_mmi: bytes | bytearray,
    dst_index: int,
    src_index: int,
    keep_dst_id: bool = True,
) -> tuple[bytes, dict[str, Any]]:
    """Transplant XT9 dictionary `src_index` from `src_mmi` into `dst_index` of `dst_mmi`.

    Preserves the exact destination slot size so no MMIRes section offsets shift,
    and pads remaining bytes cleanly with aligned 0xCDCDCD00 sentinel words.
    """
    dst_blob = bytes(dst_mmi) if isinstance(dst_mmi, bytearray) else dst_mmi
    src_blob = bytes(src_mmi) if isinstance(src_mmi, bytearray) else src_mmi

    if len(dst_blob) < 4 or dst_blob[:4] != b"sres":
        raise ValueError("Destination MMIRes is invalid (missing 'sres' header)")
    if len(src_blob) < 4 or src_blob[:4] != b"sres":
        raise ValueError("Source MMIRes is invalid (missing 'sres' header)")

    dst_bs = t9_blocks(dst_blob)
    src_bs = t9_blocks(src_blob)

    if not isinstance(dst_index, int) or isinstance(dst_index, bool) or not (0 <= dst_index < len(dst_bs)):
        raise IndexError(f"Destination T9 index {dst_index} out of range (0..{len(dst_bs) - 1})")
    if not isinstance(src_index, int) or isinstance(src_index, bool) or not (0 <= src_index < len(src_bs)):
        raise IndexError(f"Source T9 index {src_index} out of range (0..{len(src_bs) - 1})")

    d = dst_bs[dst_index]
    s = src_bs[src_index]

    if s["data_len"] is None or s["data_end"] is None:
        raise ValueError(
            f"Cannot determine exact payload end for source T9 dictionary #{src_index}; refusing transplant"
        )
    if d["slot_len"] is None or d["slot_end"] is None:
        raise ValueError(
            f"Cannot determine safe slot bounds for destination T9 dictionary #{dst_index}; refusing overflow"
        )

    src_data_len = int(s["data_len"])
    dst_slot_len = int(d["slot_len"])
    if src_data_len > dst_slot_len:
        raise ValueError(
            f"Source T9 dictionary #{src_index} ({src_data_len} bytes) exceeds destination "
            f"slot #{dst_index} capacity ({dst_slot_len} bytes)"
        )

    chunk = bytearray(src_blob[s["start"]:s["data_end"]])
    written_id = d["id"] if keep_dst_id else s["id"]
    if keep_dst_id:
        chunk[T9_LANG_ID_OFF] = d["id"]

    # Pad remaining slot bytes with repeating b"\xCD\xCD\xCD\x00" preserving 4-byte alignment
    # (in memory, aligned 32-bit sentinel word 0xCDCDCD00 is 0x00 at offset%4==0 and 0xCD otherwise).
    pad_len = dst_slot_len - src_data_len
    d_start = int(d["start"])
    padding = bytearray(pad_len)
    for offset in range(pad_len):
        abs_pos = d_start + src_data_len + offset
        padding[offset] = 0x00 if (abs_pos % 4) == 0 else 0xCD

    out = bytearray(dst_blob)
    out[d_start:d["slot_end"]] = bytes(chunk) + bytes(padding)
    if len(out) != len(dst_blob):
        raise AssertionError("T9 transplant unexpectedly altered MMIRes size")

    report = {
        "dst_index": dst_index,
        "src_index": src_index,
        "dst_id": d["id"],
        "src_id": s["id"],
        "written_id": written_id,
        "dst_lang": d["lang_code"],
        "src_lang": s["lang_code"],
        "src_data_len": src_data_len,
        "dst_slot_len": dst_slot_len,
        "pad_len": pad_len,
        "mmi_len": len(out),
    }
    return bytes(out), report


# ==============================================================================
#  Spreadtrum RGB565 RLE (0x1003) Boot Logo Codec
# ==============================================================================
LOGO_BMP_FILE_HDR = 14
LOGO_BMP_DIB_HDR = 40
LOGO_BMP_MASKS = 12
LOGO_PIXEL_OFFSET = LOGO_BMP_FILE_HDR + LOGO_BMP_DIB_HDR + LOGO_BMP_MASKS  # 66
LOGO_COMP_RLE_FLAG = 0x1000
LOGO_RUN_MIN = 3
LOGO_MAX_LIT = 255
LOGO_MAX_RUN = 255


class LogoError(Exception):
    """Raised when an MMIRes boot logo section is malformed or unsupported."""


def rgb_to_565(r: int, g: int, b: int) -> int:
    """Convert 8-bit (r, g, b) to 16-bit RGB565."""
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def rgb565_to_rgb(val: int) -> tuple[int, int, int]:
    """Convert 16-bit RGB565 to 8-bit (r, g, b)."""
    return (
        ((val >> 11) & 0x1F) * 255 // 31,
        ((val >> 5) & 0x3F) * 255 // 63,
        (val & 0x1F) * 255 // 31,
    )


def logo_header(section: bytes | bytearray) -> dict[str, Any]:
    """Parse and validate the BMP + Spreadtrum RLE header of a 'logo' section."""
    if len(section) < LOGO_PIXEL_OFFSET or section[:2] != b"BM":
        raise LogoError("Logo section does not begin with a valid BMP ('BM') header")
    file_size, _r1, _r2, pixel_offset = struct.unpack_from("<IHHI", section, 2)
    dib_size = struct.unpack_from("<I", section, 14)[0]
    width, height = struct.unpack_from("<ii", section, 18)
    planes, bpp = struct.unpack_from("<HH", section, 26)
    compression, image_size = struct.unpack_from("<II", section, 30)
    if dib_size != LOGO_BMP_DIB_HDR or planes != 1 or bpp != 16:
        raise LogoError(
            f"Unsupported BMP format: dib={dib_size}, planes={planes}, bpp={bpp} (expected 40/1/16)"
        )
    if width <= 0 or abs(height) <= 0:
        raise LogoError(f"Invalid logo dimensions: {width}x{height}")
    if pixel_offset < LOGO_PIXEL_OFFSET or pixel_offset + image_size > len(section):
        raise LogoError(
            f"Logo pixel range out of bounds (offset={pixel_offset}, size={image_size}, len={len(section)})"
        )
    return {
        "file_size": file_size,
        "pixel_offset": pixel_offset,
        "width": width,
        "height": abs(height),
        "bottom_up": height > 0,
        "compression": compression,
        "compressed": bool(compression & LOGO_COMP_RLE_FLAG),
        "image_size": image_size,
    }


def _sres_tail_sections(mmi_bytes: bytes | bytearray) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Parse and validate tail sections: 1+ consecutive 'logo', then 'lang', then 'cscs'."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    total_len = len(blob)
    if total_len < SRES_SECTION_TABLE + 3 * SRES_SECTION_ENTRY or blob[:4] != b"sres":
        raise LogoError("Invalid MMIRes binary: missing 'sres' magic or section table")

    raw_recs: list[dict[str, Any]] = []
    idx = 0
    while True:
        eo = SRES_SECTION_TABLE + idx * SRES_SECTION_ENTRY
        if eo + SRES_SECTION_ENTRY > total_len:
            raise LogoError("Truncated sres section table while scanning tail entries")
        tag = blob[eo:eo + 4]
        off, size = struct.unpack_from("<II", blob, eo + 4)
        if tag == b"logo":
            if not (0 < off < total_len) or off + size + 12 > total_len:
                raise LogoError(
                    f"Logo section {idx} out of bounds (off={off}, size={size}, file_len={total_len})"
                )
            raw_recs.append({"slot": idx, "tag": tag, "entry_off": eo, "off": off, "size": size})
            idx += 1
            continue
        break

    if not raw_recs:
        first_tag = blob[SRES_SECTION_TABLE:SRES_SECTION_TABLE + 4]
        raise LogoError(f"Expected at least one 'logo' section at 0x11C, found {first_tag!r}")

    for expected_tag in (b"lang", b"cscs"):
        eo = SRES_SECTION_TABLE + idx * SRES_SECTION_ENTRY
        if eo + SRES_SECTION_ENTRY > total_len:
            raise LogoError(f"Missing expected {expected_tag!r} section entry")
        tag = blob[eo:eo + 4]
        off, size = struct.unpack_from("<II", blob, eo + 4)
        if tag != expected_tag:
            raise LogoError(f"Section table entry {idx} is {tag!r}, expected {expected_tag!r}")
        if not (0 < off < total_len) or off + size > total_len:
            raise LogoError(
                f"Section {tag!r} out of bounds (off={off}, size={size}, file_len={total_len})"
            )
        raw_recs.append({"tag": tag, "entry_off": eo, "off": off, "size": size})
        idx += 1

    for prev_rec, next_rec in zip(raw_recs, raw_recs[1:]):
        if prev_rec["off"] + prev_rec["size"] > next_rec["off"]:
            raise LogoError("Tail sections overlap in MMIRes")

    if raw_recs[-1]["off"] + raw_recs[-1]["size"] != total_len:
        raise LogoError("Final 'cscs' section does not end cleanly at EOF")

    logo_recs: list[dict[str, Any]] = []
    for pos_i, rec in enumerate(raw_recs):
        next_off = raw_recs[pos_i + 1]["off"] if pos_i + 1 < len(raw_recs) else total_len
        rec["trailer_off"] = rec["off"] + rec["size"]
        rec["trailer"] = blob[rec["trailer_off"]:next_off]
        if rec["tag"] == b"logo":
            if len(rec["trailer"]) != 12:
                raise LogoError(
                    f"Logo slot {rec['slot']} trailer must be 12 bytes, got {len(rec['trailer'])}"
                )
            declared_sz = struct.unpack_from("<I", rec["trailer"], 8)[0]
            if declared_sz != rec["size"]:
                raise LogoError(
                    f"Logo slot {rec['slot']} trailer size ({declared_sz}) != section table size ({rec['size']})"
                )
            hdr = logo_header(blob[rec["off"]:rec["off"] + rec["size"]])
            rec["width"] = hdr["width"]
            rec["height"] = hdr["height"]
            rec["compressed"] = hdr["compressed"]
            rec["bottom_up"] = hdr["bottom_up"]
            logo_recs.append(rec)

    lang_rec = raw_recs[-2]
    cscs_rec = raw_recs[-1]
    return logo_recs, lang_rec, cscs_rec


def logo_tail(mmi_bytes: bytes | bytearray) -> list[dict[str, Any]]:
    """Inspect and validate all consecutive boot 'logo' slots in MMIRes (1 or more)."""
    logo_recs, _lang_rec, _cscs_rec = _sres_tail_sections(mmi_bytes)
    return logo_recs


def logo_decode(section: bytes | bytearray) -> tuple[dict[str, Any], list[list[int]]]:
    """Decode a 'logo' section -> (header_dict, top-down rows of RGB565 ints)."""
    hdr = logo_header(section)
    w, h = hdr["width"], hdr["height"]
    data = section[hdr["pixel_offset"]:hdr["pixel_offset"] + hdr["image_size"]]

    if not hdr["compressed"]:
        stride = ((w * 2 + 3) // 4) * 4
        if len(data) < stride * h:
            raise LogoError("Uncompressed BMP logo section is truncated")
        rows = [list(struct.unpack_from(f"<{w}H", data, y * stride)) for y in range(h)]
    else:
        rows: list[list[int]] = []
        row: list[int] = []
        i = 0
        n = len(data)
        while i + 1 < n and len(rows) < h:
            n_lit, n_run = data[i], data[i + 1]
            i += 2
            if n_lit == 0 and n_run == 0:
                if len(row) != w:
                    raise LogoError(f"Decoded row {len(rows)} has {len(row)} pixels, expected {w}")
                rows.append(row)
                row = []
                continue
            if i + n_lit * 2 + 2 > n:
                raise LogoError(f"Truncated RLE token at payload offset {i}")
            for _ in range(n_lit):
                row.append(struct.unpack_from("<H", data, i)[0])
                i += 2
            color = struct.unpack_from("<H", data, i)[0]
            i += 2
            if n_run:
                row.extend([color] * n_run)
            if len(row) > w:
                raise LogoError(f"Row {len(rows)} overflowed width {w}")
        if len(rows) != h:
            raise LogoError(f"Decoded {len(rows)} rows, expected {h}")

    top_down = rows[::-1] if hdr["bottom_up"] else rows
    return hdr, top_down


def _logo_emit(out: bytearray, lits: list[int], run_len: int, run_color: int) -> None:
    out.append(len(lits))
    out.append(run_len)
    for px in lits:
        out.extend(struct.pack("<H", px))
    out.extend(struct.pack("<H", run_color))


def logo_encode_rle(rows: list[list[int]]) -> bytes:
    """Encode RGB565 pixel rows using Spreadtrum RLE (0x1003)."""
    out = bytearray()
    for row in rows:
        lits: list[int] = []
        i = 0
        n = len(row)
        while i < n:
            j = i
            while j + 1 < n and row[j + 1] == row[i]:
                j += 1
            run = j - i + 1
            if run < LOGO_RUN_MIN:
                lits.extend(row[i:i + run])
                i += run
                while len(lits) > LOGO_MAX_LIT:
                    head = lits[:LOGO_MAX_LIT - 1]
                    lits = lits[LOGO_MAX_LIT - 1:]
                    _logo_emit(out, head, 1, lits.pop(0))
                continue
            while run > 0:
                chunk = run if run <= LOGO_MAX_RUN else LOGO_MAX_RUN
                _logo_emit(out, lits, chunk, row[i])
                lits = []
                run -= chunk
            i = j + 1
        if lits:
            last = lits.pop()
            while len(lits) > LOGO_MAX_LIT:
                head = lits[:LOGO_MAX_LIT]
                lits = lits[LOGO_MAX_LIT:]
                _logo_emit(out, head, 1, lits.pop(0))
            _logo_emit(out, lits, 1, last)
        out.extend(b"\x00\x00")
    return bytes(out)


def logo_build_section(rows_top_down: list[list[int]], template: bytes | bytearray) -> bytes:
    """Build a new Spreadtrum RLE 0x1003 'logo' section using `template` BMP header."""
    hdr = logo_header(template)
    if len(rows_top_down) != hdr["height"] or any(len(r) != hdr["width"] for r in rows_top_down):
        raise LogoError(
            f"Image dimensions must match template ({hdr['width']}x{hdr['height']})"
        )
    rows = rows_top_down[::-1] if hdr["bottom_up"] else list(rows_top_down)
    payload = logo_encode_rle(rows)
    section = bytearray(template[:hdr["pixel_offset"]])
    section += payload
    struct.pack_into("<I", section, 2, len(section))
    struct.pack_into("<I", section, 30, hdr["compression"] | LOGO_COMP_RLE_FLAG)
    struct.pack_into("<I", section, 34, len(payload))
    return bytes(section)


def logo_selftest(mmi_bytes: bytes | bytearray) -> list[dict[str, Any]]:
    """Verify byte-exact round-trip decode/encode across all logo slots in MMIRes."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    recs = logo_tail(blob)
    results: list[dict[str, Any]] = []
    for rec in recs:
        sec = blob[rec["off"]:rec["off"] + rec["size"]]
        hdr, rows = logo_decode(sec)
        again = logo_build_section(rows, sec)
        results.append({
            "slot": rec["slot"],
            "off": rec["off"],
            "size": rec["size"],
            "width": hdr["width"],
            "height": hdr["height"],
            "compressed": hdr["compressed"],
            "round_trip": again == sec,
        })
    return results


def logo_replace(mmi_bytes: bytes | bytearray, new_sections: dict[int, bytes]) -> bytes:
    """Replace 1 or more logo sections and rebuild the sres tail + section table."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    if not new_sections:
        return blob

    logo_recs, lang_rec, cscs_rec = _sres_tail_sections(blob)
    for slot_key, sec_bytes in new_sections.items():
        if not isinstance(slot_key, int) or isinstance(slot_key, bool) or not (0 <= slot_key < len(logo_recs)):
            raise LogoError(f"Invalid logo slot {slot_key!r}; valid range is 0..{len(logo_recs) - 1}")
        logo_header(sec_bytes)

    tail_recs = [*logo_recs, lang_rec, cscs_rec]
    out = bytearray(blob[:tail_recs[0]["off"]])
    new_offsets: list[tuple[int, int]] = []

    for rec in tail_recs:
        if rec["tag"] == b"logo" and rec["slot"] in new_sections:
            data = bytes(new_sections[rec["slot"]])
        else:
            data = blob[rec["off"]:rec["off"] + rec["size"]]
        new_offsets.append((len(out), len(data)))
        out.extend(data)
        trailer = bytearray(rec["trailer"])
        if rec["tag"] == b"logo" and len(trailer) == 12:
            struct.pack_into("<I", trailer, 8, len(data))
        out.extend(trailer)

    for rec, (new_off, new_size) in zip(tail_recs, new_offsets):
        struct.pack_into("<II", out, rec["entry_off"] + 4, new_off, new_size)

    result = bytes(out)
    rechecked = logo_tail(result)
    for rec in rechecked:
        logo_decode(result[rec["off"]:rec["off"] + rec["size"]])
    return result


def logo_rows_from_image(
    path: str | os.PathLike[str],
    width: int = 240,
    height: int = 320,
    bg: tuple[int, int, int] = (0, 0, 0),
    fit: str = "contain",
) -> list[list[int]]:
    """Load any image, apply EXIF orientation, resize/fit to width x height, return RGB565 rows."""
    if fit not in ("contain", "cover", "stretch"):
        raise ValueError(f"Unsupported fit mode {fit!r}; expected 'contain', 'cover', or 'stretch'")
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid target dimensions {width}x{height}")

    from PIL import Image, ImageOps

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    bg_rgba = (int(bg[0]) & 0xFF, int(bg[1]) & 0xFF, int(bg[2]) & 0xFF, 255)

    with Image.open(os.fspath(path)) as raw_im:
        transposed = ImageOps.exif_transpose(raw_im)
        img = transposed.convert("RGBA")
        canvas = Image.new("RGBA", (width, height), bg_rgba)
        if fit == "stretch":
            resized = img.resize((width, height), resampling)
            canvas.alpha_composite(resized)
        elif fit == "cover":
            scale = max(width / img.width, height / img.height)
            scaled = img.resize(
                (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                resampling,
            )
            left = (scaled.width - width) // 2
            top = (scaled.height - height) // 2
            cropped = scaled.crop((left, top, left + width, top + height))
            canvas.alpha_composite(cropped)
        else:
            img.thumbnail((width, height), resampling)
            canvas.alpha_composite(img, ((width - img.width) // 2, (height - img.height) // 2))
        rgb = canvas.convert("RGB")
        raw_bytes = rgb.tobytes()

    rows: list[list[int]] = []
    row_stride = width * 3
    for y in range(height):
        base = y * row_stride
        rows.append([
            rgb_to_565(raw_bytes[base + x * 3], raw_bytes[base + x * 3 + 1], raw_bytes[base + x * 3 + 2])
            for x in range(width)
        ])
    return rows


def logo_rows_solid(
    color: tuple[int, int, int] = (0, 0, 0),
    width: int = 240,
    height: int = 320,
) -> list[list[int]]:
    """Build solid-color RGB565 pixel rows."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid solid logo dimensions {width}x{height}")
    val = rgb_to_565(int(color[0]) & 0xFF, int(color[1]) & 0xFF, int(color[2]) & 0xFF)
    return [[val] * width for _ in range(height)]


def logo_save_png(rows: list[list[int]], path: str | os.PathLike[str]) -> str:
    """Save RGB565 rows as a 24-bit RGB PNG file."""
    from PIL import Image

    h = len(rows)
    w = len(rows[0]) if h else 0
    buf = bytearray(w * h * 3)
    idx = 0
    for row in rows:
        if len(row) != w:
            raise LogoError("Inconsistent row width when exporting PNG")
        for val in row:
            r, g, b = rgb565_to_rgb(val)
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            idx += 3
    img = Image.frombytes("RGB", (w, h), bytes(buf))
    target = os.fspath(path)
    img.save(target)
    return target


def _parse_logo_slot_spec(raw: Any) -> tuple[str, Any]:
    if isinstance(raw, dict):
        mode = str(raw.get("mode", "keep")).strip().lower()
        if mode in ("keep", "original"):
            return "keep", None
        if mode in ("black",):
            return "solid", (0, 0, 0)
        if mode in ("solid", "solido"):
            color = raw.get("color", raw.get("bg", (0, 0, 0)))
            return "solid", tuple(color) if color is not None else (0, 0, 0)
        if mode in ("image", "imagen"):
            path = raw.get("path")
            if not path:
                raise LogoError("Image logo specification is missing 'path'")
            fit = str(raw.get("fit", "contain"))
            bg = tuple(raw.get("bg", (0, 0, 0)))
            return "image", (os.fspath(path), fit, bg)
        raise LogoError(f"Unknown logo mode: {mode!r}")

    if isinstance(raw, (tuple, list)) and len(raw) >= 1:
        mode = str(raw[0]).strip().lower()
        arg = raw[1] if len(raw) > 1 else None
        if mode in ("keep", "original"):
            return "keep", None
        if mode == "black":
            return "solid", (0, 0, 0)
        if mode in ("solid", "solido"):
            return "solid", tuple(arg) if arg is not None else (0, 0, 0)
        if mode in ("image", "imagen"):
            if isinstance(arg, (str, os.PathLike)):
                return "image", (os.fspath(arg), "contain", (0, 0, 0))
            if isinstance(arg, (tuple, list)) and len(arg) >= 1:
                path = os.fspath(arg[0])
                fit = str(arg[1]) if len(arg) >= 2 else "contain"
                bg = tuple(arg[2]) if len(arg) >= 3 else (0, 0, 0)
                return "image", (path, fit, bg)
            raise LogoError(f"Invalid image logo spec argument: {arg!r}")
        raise LogoError(f"Unknown logo mode: {mode!r}")

    raise LogoError(f"Invalid logo slot spec: {raw!r}")


def logo_apply_to_mmi(
    mmi_bytes: bytes | bytearray,
    spec: dict[int, Any],
) -> tuple[bytes, list[dict[str, Any]]]:
    """Apply boot logo customizations per slot and return `(new_mmi, changes)`."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    recs = logo_tail(blob)
    if not spec:
        return blob, []

    selftests = {item["slot"]: item for item in logo_selftest(blob)}
    new_sections: dict[int, bytes] = {}
    changes: list[dict[str, Any]] = []

    for slot, raw_entry in spec.items():
        if not isinstance(slot, int) or isinstance(slot, bool) or not (0 <= slot < len(recs)):
            raise LogoError(f"Invalid logo slot {slot!r}; ROM has {len(recs)} slot(s)")
        mode, arg = _parse_logo_slot_spec(raw_entry)
        if mode == "keep":
            continue
        if not selftests[slot]["round_trip"]:
            raise LogoError(
                f"RLE codec self-test failed for logo slot {slot}; firmware variant unsupported"
            )

        rec = recs[slot]
        tpl = blob[rec["off"]:rec["off"] + rec["size"]]
        hdr = logo_header(tpl)

        if mode == "image":
            path, fit, bg = arg
            rows = logo_rows_from_image(path, hdr["width"], hdr["height"], bg=bg, fit=fit)
            detail = os.path.basename(path)
        elif mode == "solid":
            rows = logo_rows_solid(arg, hdr["width"], hdr["height"])
            detail = f"solid{tuple(arg)}"
        else:
            raise LogoError(f"Unsupported normalized logo mode: {mode!r}")

        new_sec = logo_build_section(rows, tpl)
        new_sections[slot] = new_sec
        changes.append({
            "slot": slot,
            "mode": mode,
            "detail": detail,
            "width": hdr["width"],
            "height": hdr["height"],
            "old_size": rec["size"],
            "new_size": len(new_sec),
        })

    if not new_sections:
        return blob, []
    return logo_replace(blob, new_sections), changes


def hide_hmd_logo_bytes(mmi_bytes: bytes | bytearray) -> tuple[bytes, dict[str, int]]:
    """Safely blank boot splash slot(s) using the verified RLE 0x1003 logo codec."""
    blob = bytes(mmi_bytes) if isinstance(mmi_bytes, bytearray) else mmi_bytes
    recs = logo_tail(blob)
    spec = {rec["slot"]: ("black", None) for rec in recs}
    updated, changes = logo_apply_to_mmi(blob, spec)
    return updated, {"slots_blanked": len(changes)}


# ==============================================================================
#  Unified In-Memory PAC Customization Pipeline
# ==============================================================================
def _emit_progress(progress_cb: Callable[..., Any] | None, ratio: float, message: str) -> None:
    if progress_cb is None:
        return
    clamped = max(0.0, min(1.0, float(ratio)))
    try:
        params = inspect.signature(progress_cb).parameters
        pos_count = sum(
            1
            for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    except (ValueError, TypeError):
        pos_count = 1
        has_varargs = False

    if has_varargs or pos_count >= 2:
        progress_cb(clamped, message)
    else:
        progress_cb(clamped)


def _load_mmi_source(source: bytes | bytearray | str | os.PathLike[str] | Pac) -> bytes:
    """Resolve an MMIRes payload from raw bytes, .bin file, .PAC file, or Pac object."""
    if isinstance(source, Pac):
        entry = source.entry("MMIRes")
        if entry is None:
            raise PacError("Source PAC does not contain an MMIRes partition")
        return source.payload(entry)

    if isinstance(source, (str, os.PathLike)):
        with open(source, "rb") as handle:
            raw = handle.read()
    elif isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
    else:
        raise TypeError(f"Unsupported MMIRes/PAC source type: {type(source).__name__}")

    if raw[:4] == b"sres":
        return raw
    if len(raw) >= 0x84C and struct.unpack_from("<I", raw, 0x844)[0] == PAC_MAGIC:
        pac_obj = Pac(raw)
        entry = pac_obj.entry("MMIRes")
        if entry is None:
            raise PacError("Source PAC does not contain an MMIRes partition")
        return pac_obj.payload(entry)

    raise ValueError("Source file is neither an 'sres' MMIRes binary nor a valid .PAC container")


def _parse_lang_renames(lang_renames: Any) -> list[tuple[int, str]]:
    if not lang_renames:
        return []
    if isinstance(lang_renames, dict):
        return [(int(k), str(v)) for k, v in lang_renames.items()]
    parsed: list[tuple[int, str]] = []
    for item in lang_renames:
        if isinstance(item, str) and ":" in item:
            slot_str, name = item.split(":", 1)
            parsed.append((int(slot_str.strip()), name))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            parsed.append((int(item[0]), str(item[1])))
        else:
            raise ValueError(f"Invalid lang_rename entry: {item!r}")
    return parsed


def _parse_t9_swaps(t9_swaps: Iterable[Any]) -> list[tuple[Any, int, int, bool]]:
    parsed: list[tuple[Any, int, int, bool]] = []
    for item in t9_swaps or ():
        if isinstance(item, dict):
            src = item["src"]
            dst_idx = int(item["dst_index"])
            src_idx = int(item["src_index"])
            keep_id = bool(item.get("keep_dst_id", True))
            parsed.append((src, dst_idx, src_idx, keep_id))
        elif isinstance(item, (tuple, list)) and len(item) in (3, 4):
            src = item[0]
            dst_idx = int(item[1])
            src_idx = int(item[2])
            keep_id = bool(item[3]) if len(item) == 4 else True
            parsed.append((src, dst_idx, src_idx, keep_id))
        else:
            raise ValueError(f"Invalid t9_swap entry: {item!r}")
    return parsed


def build_customized_pac(
    src_pac: Pac | str | os.PathLike[str] | bytes | bytearray,
    *,
    menu_ids: Iterable[int] | None = None,
    blocks: Iterable[str] = (),
    custom_mmi: bytes | bytearray | str | os.PathLike[str] | None = None,
    lang_renames: Any = (),
    t9_swaps: Iterable[Any] = (),
    logo_spec: dict[int, Any] | None = None,
    allow_unverified: bool = False,
    out_path: str | os.PathLike[str] | None = None,
    progress_cb: Callable[..., Any] | None = None,
    hide_hmd_logo: bool = False,
) -> tuple[Pac, dict[str, Any]]:
    """Apply NV and MMIRes customizations in memory and enforce Golden Rule verification.

    Returns `(built_pac, report_dict)`. Writes to `out_path` only if specified.
    """
    _emit_progress(progress_cb, 0.05, "Loading source PAC")
    src = src_pac if isinstance(src_pac, Pac) else Pac(src_pac, strict_crc=True)
    if not all(src.crc_ok()):
        raise PacError("Source PAC failed CRC verification")
    if src.has_erase_du():
        raise PacSafetyError("Refusing to customize a PAC containing EraseDU")

    e_nv = src.entry("NV")
    e_mmi = src.entry("MMIRes")
    if e_nv is None or not e_nv["size"] or e_mmi is None or not e_mmi["size"]:
        raise PacError("Source PAC must contain non-empty NV and MMIRes partitions")

    warnings: list[str] = []
    orig_nv_bytes = src.payload(e_nv)
    orig_mmi_bytes = src.payload(e_mmi)

    # 1) MMIRes customizations (in memory)
    _emit_progress(progress_cb, 0.20, "Preparing MMIRes")
    if custom_mmi is not None:
        mmi_bytes = _load_mmi_source(custom_mmi)
        if mmi_bytes[:4] != b"sres":
            raise ValueError("Custom MMIRes does not start with 'sres' header")
    else:
        mmi_bytes = orig_mmi_bytes

    t9_swap_log: list[dict[str, Any]] = []
    for t9_src, dst_idx, src_idx, keep_id in _parse_t9_swaps(t9_swaps):
        _emit_progress(progress_cb, 0.30, f"Transplanting T9 #{src_idx} -> #{dst_idx}")
        src_mmi_bytes = _load_mmi_source(t9_src)
        mmi_bytes, t9_rep = t9_transplant(
            mmi_bytes, src_mmi_bytes, dst_idx, src_idx, keep_dst_id=keep_id
        )
        t9_swap_log.append(t9_rep)

    lang_rename_log: list[dict[str, Any]] = []
    for slot_idx, new_name in _parse_lang_renames(lang_renames):
        mmi_bytes = lang_rename(mmi_bytes, slot_idx, new_name)
        lang_rename_log.append({"slot": slot_idx, "name": new_name})

    logo_changes: list[dict[str, Any]] = []
    if logo_spec:
        _emit_progress(progress_cb, 0.45, "Encoding boot logo")
        mmi_bytes, logo_changes = logo_apply_to_mmi(mmi_bytes, logo_spec)

    if hide_hmd_logo:
        if logo_changes:
            warnings.append("Skipped secondary splash pattern patch because custom boot logo was applied.")
        else:
            mmi_bytes, hmd_rep = hide_hmd_logo_bytes(mmi_bytes)
            if sum(hmd_rep.values()) == 0:
                warnings.append("Secondary splash binary pattern not found in this MMIRes; skipped.")

    _emit_progress(progress_cb, 0.60, "Applying structural blocks")
    mmi_buf = bytearray(mmi_bytes)
    block_res = apply_blocks(mmi_buf, list(blocks))
    warnings.extend(block_res["warnings"])
    mmi_bytes = bytes(mmi_buf)

    # 2) NV customizations (in memory)
    _emit_progress(progress_cb, 0.75, "Updating NVRAM menu and items")
    nv = NvItems(orig_nv_bytes)
    menu_info = nv.read_menu()
    cur_menu = list(menu_info["ids"])

    if menu_ids is not None:
        new_menu: list[int] = []
        seen_ids: set[int] = set()
        for raw_id in menu_ids:
            val = int(raw_id)
            if val != 0 and val not in seen_ids:
                seen_ids.add(val)
                new_menu.append(val)
    else:
        remove_set = set(block_res["remove_menu_ids"])
        new_menu = [x for x in cur_menu if x not in remove_set]

    cur_set = set(cur_menu)
    unverified_added = [
        x for x in new_menu
        if x not in cur_set and (x not in APP_BY_ID or not APP_BY_ID[x].get("verified", False))
    ]
    if unverified_added and not allow_unverified:
        hex_list = ", ".join(f"0x{x:02X}" for x in unverified_added)
        raise ValueError(
            f"Refusing to add unverified app ID(s) absent from base menu: {hex_list}. "
            "Pass allow_unverified=True to override."
        )
    if unverified_added:
        hex_list = ", ".join(f"0x{x:02X}" for x in unverified_added)
        warnings.append(f"Added unverified menu app ID(s): {hex_list}")

    nv.write_menu(new_menu)

    nv_changes: list[dict[str, Any]] = []
    for item_id, new_val in block_res["nv_overrides"].items():
        old_val = nv.get(item_id)
        if old_val is None:
            warnings.append(f"NV item 0x{item_id:04X} not present in ROM; skipped.")
            continue
        if len(old_val) != len(new_val):
            warnings.append(
                f"NV item 0x{item_id:04X} length mismatch ({len(old_val)} != {len(new_val)}); skipped."
            )
            continue
        nv.set(item_id, new_val)
        nv_changes.append({"id": item_id, "old": old_val.hex(), "new": new_val.hex()})

    new_nv_bytes = nv.to_bytes()

    # 3) Rebuild container & verify Golden Rule SHA-256 across all protected partitions
    _emit_progress(progress_cb, 0.90, "Rebuilding PAC and verifying SHA-256 Golden Rule")
    replacements_by_idx: dict[int, bytes] = {
        e_nv["idx"]: new_nv_bytes,
        e_mmi["idx"]: mmi_bytes,
    }
    built_pac = rebuild_pac(
        src,
        replacements_by_idx=replacements_by_idx,
        out_path=out_path,
        verify_golden_rule=True,
    )

    protected_count = sum(
        1
        for entry in src.entries
        if entry["idx"] not in (e_nv["idx"], e_mmi["idx"])
    )

    report = {
        "product": built_pac.product,
        "total_size": built_pac.total_size,
        "crc_ok": built_pac.crc_ok(),
        "golden_rule_ok": True,
        "protected_partitions_verified": protected_count,
        "menu_before": cur_menu,
        "menu_after": new_menu,
        "menu_removed": [x for x in cur_menu if x not in new_menu],
        "menu_added": [x for x in new_menu if x not in cur_menu],
        "blocks": block_res,
        "nv_changes": nv_changes,
        "custom_mmi_used": custom_mmi is not None,
        "lang_renames": lang_rename_log,
        "t9_swaps": t9_swap_log,
        "logo_changes": logo_changes,
        "mmi_old_size": len(orig_mmi_bytes),
        "mmi_new_size": len(mmi_bytes),
        "corrupted_before": len(scan_corrupted(orig_mmi_bytes)),
        "corrupted_after": len(scan_corrupted(mmi_bytes)),
        "warnings": warnings,
        "out_path": os.fspath(out_path) if out_path is not None else None,
    }
    _emit_progress(progress_cb, 1.0, "Build complete")
    return built_pac, report


__all__ = [
    "KNOWN_BANKS",
    "desc",
    "Anchor",
    "Write",
    "A_SC_BROWSER",
    "A_SC_RADIO",
    "A_MENU_RES",
    "A_RADIO_IMG_A",
    "A_RADIO_IMG_B",
    "A_SNAKE_PAL",
    "A_SNAKE_PTR",
    "A_GRAD_RAMP",
    "ALL_ANCHORS",
    "BLOCK_ALIASES",
    "BLOCKS",
    "inspect_anchors",
    "scan_corrupted",
    "apply_blocks",
    "LANG_REC",
    "LANG_HDR",
    "SRES_SECTION_TABLE",
    "SRES_SECTION_ENTRY",
    "lang_section",
    "lang_entries",
    "lang_rename",
    "T9_MARK",
    "T9_LANG_ID_OFF",
    "T9_KEYMAP_OFF",
    "t9_blocks",
    "t9_guess_lang",
    "t9_transplant",
    "LOGO_BMP_FILE_HDR",
    "LOGO_BMP_DIB_HDR",
    "LOGO_BMP_MASKS",
    "LOGO_PIXEL_OFFSET",
    "LOGO_COMP_RLE_FLAG",
    "LOGO_RUN_MIN",
    "LOGO_MAX_LIT",
    "LOGO_MAX_RUN",
    "LogoError",
    "rgb_to_565",
    "rgb565_to_rgb",
    "logo_tail",
    "logo_header",
    "logo_decode",
    "logo_encode_rle",
    "logo_build_section",
    "logo_selftest",
    "logo_replace",
    "logo_rows_from_image",
    "logo_rows_solid",
    "logo_save_png",
    "logo_apply_to_mmi",
    "hide_hmd_logo_bytes",
    "build_customized_pac",
]

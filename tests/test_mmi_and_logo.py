"""Unit and optional integration tests for mmi_engine (anchors, lang, T9, logo, build pipeline)."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any

from nokia_toolkit.mmi_engine import (
    A_GRAD_RAMP,
    A_MENU_RES,
    A_RADIO_IMG_A,
    A_RADIO_IMG_B,
    A_SC_BROWSER,
    A_SC_RADIO,
    A_SNAKE_PAL,
    A_SNAKE_PTR,
    BLOCKS,
    LANG_HDR,
    LANG_REC,
    LOGO_PIXEL_OFFSET,
    SRES_SECTION_ENTRY,
    SRES_SECTION_TABLE,
    T9_LANG_ID_OFF,
    T9_MARK,
    Anchor,
    LogoError,
    Write,
    apply_blocks,
    build_customized_pac,
    hide_hmd_logo_bytes,
    inspect_anchors,
    lang_entries,
    lang_rename,
    logo_apply_to_mmi,
    logo_build_section,
    logo_decode,
    logo_header,
    logo_replace,
    logo_rows_from_image,
    logo_rows_solid,
    logo_save_png,
    logo_selftest,
    logo_tail,
    rgb565_to_rgb,
    rgb_to_565,
    scan_corrupted,
    t9_blocks,
    t9_guess_lang,
    t9_transplant,
)
from nokia_toolkit.nv_engine import NV_BROWSER_ITEM, NV_IMEI1_ITEM, NV_MENU_ITEM, NvItems, imei_encode
from nokia_toolkit.pac_core import Pac, PacSafetyError
from tests.test_pac_and_nv import (
    build_synthetic_fixnv,
    build_synthetic_pac,
    make_dhtb_image,
    make_luhn_imei,
    pack_menu_payload,
)


def make_bmp16_template(width: int = 20, height: int = 40, bottom_up: bool = True) -> bytes:
    """Create a minimal 66-byte 16-bit RGB565 BMP template for logo_build_section."""
    buf = bytearray(LOGO_PIXEL_OFFSET)
    buf[0:2] = b"BM"
    signed_h = height if bottom_up else -height
    struct.pack_into("<IHHI", buf, 2, LOGO_PIXEL_OFFSET, 0, 0, LOGO_PIXEL_OFFSET)
    struct.pack_into("<IiiHHII", buf, 14, 40, width, signed_h, 1, 16, 0x0003, 0)
    struct.pack_into("<3I", buf, 54, 0xF800, 0x07E0, 0x001F)
    return bytes(buf)


def make_uncompressed_bmp16(rows_top_down: list[list[int]], bottom_up: bool = True) -> bytes:
    """Build an uncompressed 16-bit RGB565 BMP logo section."""
    h = len(rows_top_down)
    w = len(rows_top_down[0])
    stride = ((w * 2 + 3) // 4) * 4
    rows = rows_top_down[::-1] if bottom_up else rows_top_down
    pix = bytearray(stride * h)
    for y, row in enumerate(rows):
        for x, val in enumerate(row):
            struct.pack_into("<H", pix, y * stride + x * 2, val)
    hdr = bytearray(make_bmp16_template(w, h, bottom_up=bottom_up))
    struct.pack_into("<I", hdr, 2, LOGO_PIXEL_OFFSET + len(pix))
    struct.pack_into("<I", hdr, 30, 0x0003)
    struct.pack_into("<I", hdr, 34, len(pix))
    return bytes(hdr) + bytes(pix)


def build_synthetic_t9_block(
    lang_id: int,
    keymap: str,
    payload_len: int = 1200,
) -> bytes:
    """Build a synthetic Tegic XT9 block with payload ending in 0x5A (never 0xCD/0x00)."""
    assert payload_len >= 0x100
    buf = bytearray(b"\x22" * payload_len)
    buf[:len(T9_MARK)] = T9_MARK
    buf[T9_LANG_ID_OFF] = lang_id & 0xFF
    km_bytes = (keymap + "\x00").encode("utf-16-le")
    buf[0x80:0x80 + len(km_bytes)] = km_bytes
    buf[-1] = 0x5A
    return bytes(buf)


def _pad_4byte_sentinel(start_abs: int, length: int) -> bytes:
    out = bytearray(length)
    for i in range(length):
        out[i] = 0x00 if ((start_abs + i) % 4) == 0 else 0xCD
    return bytes(out)


def build_synthetic_sres(
    *,
    include_anchors: bool = True,
    logos_rows: list[list[list[int]]] | None = None,
    bottom_up_logos: bool = True,
    lang_slots: list[tuple[int, str]] | None = None,
    t9_specs: list[tuple[int, str, int, int]] | None = None,
) -> bytes:
    """Build a valid synthetic 'sres' MMIRes binary with anchors, T9 blocks, logo(s), lang, and cscs."""
    if logos_rows is None:
        c_a = rgb_to_565(255, 0, 0)
        c_b = rgb_to_565(0, 255, 0)
        logos_rows = [
            [[c_a if y < 20 else c_b for _ in range(20)] for y in range(40)],
        ]
    if lang_slots is None:
        lang_slots = [(1, "English"), (0, ""), (2, "Hebrew"), (3, "Spanish")]
    if t9_specs is None:
        # (lang_id, keymap, data_len, pad_len)
        t9_specs = [
            (0x09, "abc def", 480, 128),
            (0x0A, "áéíóúñ", 520, 144),
            (0x0D, "אבגדהו", 1160, 200),
        ]

    n_logos = len(logos_rows)
    table_entries = n_logos + 2  # N logos + lang + cscs
    body_start = max(0x200, SRES_SECTION_TABLE + table_entries * SRES_SECTION_ENTRY + 16)

    out = bytearray(b"sres" + b"\x22" * (body_start - 4))

    if include_anchors:
        out.extend(A_SC_BROWSER.pattern + b"\x22" * 16)
        out.extend(A_SC_RADIO.pattern + b"\x22" * 16)
        out.extend(A_MENU_RES.pattern + b"\x22" * 16)
        # RADIO_IMG_A and RADIO_IMG_B require 132 bytes span from anchor start (+20..+132)
        out.extend(A_RADIO_IMG_A.pattern + b"\x22" * 140)
        out.extend(A_RADIO_IMG_B.pattern + b"\x22" * 140)
        # A_SNAKE_PAL expect_n=4, hit 0 preceded by 41 non-zero bytes
        out.extend(b"\x11" * 41)
        for _ in range(4):
            out.extend(A_SNAKE_PAL.pattern + b"\x22" * 16)
        out.extend(A_SNAKE_PTR.pattern + b"\x22" * 16)
        out.extend(A_GRAD_RAMP.pattern + b"\x22" * 16)

    for lang_id, keymap, data_len, pad_len in t9_specs:
        out.extend(build_synthetic_t9_block(lang_id, keymap, payload_len=data_len))
        out.extend(_pad_4byte_sentinel(len(out), pad_len))

    logo_meta: list[tuple[int, int]] = []
    for rows in logos_rows:
        h = len(rows)
        w = len(rows[0])
        sec = logo_build_section(rows, make_bmp16_template(w, h, bottom_up=bottom_up_logos))
        off = len(out)
        out.extend(sec)
        # 12-byte logo trailer ending with <I size
        out.extend(b"\x00" * 8 + struct.pack("<I", len(sec)))
        logo_meta.append((off, len(sec)))

    lang_off = len(out)
    lang_buf = bytearray(LANG_HDR + len(lang_slots) * LANG_REC)
    struct.pack_into("<I", lang_buf, 0, len(lang_slots))
    for i, (lid, lname) in enumerate(lang_slots):
        base = LANG_HDR + i * LANG_REC
        struct.pack_into("<I", lang_buf, base, lid)
        lang_buf[base + 4:base + LANG_REC] = lname.encode("ascii").ljust(LANG_REC - 4, b"\x00")
    out.extend(lang_buf)

    cscs_off = len(out)
    cscs_sec = b"CSCS_TAIL_SECTION" * 2
    out.extend(cscs_sec)

    # Populate sres section table at 0x11C
    eo = SRES_SECTION_TABLE
    for off, sz in logo_meta:
        out[eo:eo + 4] = b"logo"
        struct.pack_into("<II", out, eo + 4, off, sz)
        eo += SRES_SECTION_ENTRY
    out[eo:eo + 4] = b"lang"
    struct.pack_into("<II", out, eo + 4, lang_off, len(lang_buf))
    eo += SRES_SECTION_ENTRY
    out[eo:eo + 4] = b"cscs"
    struct.pack_into("<II", out, eo + 4, cscs_off, len(cscs_sec))

    return bytes(out)


class TestAnchorsAndBlocks(unittest.TestCase):
    """Tests for Anchor, Write, inspect_anchors, scan_corrupted, and apply_blocks."""

    def test_anchor_and_write_bounds_and_validation(self) -> None:
        anc = Anchor("TEST", b"\x10\x20\x30\x40", wild=(2,), expect_n=2, pick=1)
        blob = b"\x00\x10\x20\xAA\x40\x10\x20\xBB\x40"
        self.assertEqual(anc.find_all(blob), [1, 5])
        self.assertEqual(anc.find_unique(blob), 5)
        self.assertIn("OK", anc.status(blob))

        anc_fail = Anchor("MISS", b"\xDE\xAD\xBE\xEF")
        self.assertIn("FAIL", anc_fail.status(blob))
        with self.assertRaises(LookupError):
            anc_fail.find_unique(blob)

        w_byte = Write(anc, 2, "byte", 0x41, expect=b"\x00")
        self.assertEqual(w_byte.target_bytes, b"\x41")
        self.assertTrue(w_byte.bounds_ok(0, 10))
        self.assertFalse(w_byte.bounds_ok(-1, 10))
        self.assertFalse(w_byte.bounds_ok(10, 10))

        w_fill = Write(anc, -4, "fill", 0xFF, length=4)
        self.assertEqual(w_fill.target_bytes, b"\xFF\xFF\xFF\xFF")
        self.assertTrue(w_fill.bounds_ok(4, 8))
        self.assertFalse(w_fill.bounds_ok(5, 8))

        with self.assertRaises(ValueError):
            Write(anc, 0, "word", 1)
        with self.assertRaises(ValueError):
            Write(anc, 0, "byte", 256)
        with self.assertRaises(ValueError):
            Write(anc, 0, "fill", 0, length=0)
        with self.assertRaises(ValueError):
            Write(anc, 0, "fill", 0, length=4, expect=b"\x00\x00")

    def test_inspect_anchors_states_and_apply_blocks(self) -> None:
        mmi = build_synthetic_sres(include_anchors=True)
        rep = inspect_anchors(mmi)
        self.assertTrue(rep["valid_sres"])
        self.assertEqual(rep["ok_count"], rep["total_count"])
        self.assertEqual(rep["corrupted_count"], 0)
        for bkey in BLOCKS:
            self.assertEqual(rep["blocks"][bkey]["status"], "ready")

        # Partial state: modify only one write of 'radio'
        buf_partial = bytearray(mmi)
        sc_radio_pos = A_SC_RADIO.find_unique(buf_partial)
        buf_partial[sc_radio_pos + 3] = 0x41
        rep_partial = inspect_anchors(buf_partial)
        self.assertEqual(rep_partial["blocks"]["radio"]["status"], "partial")

        # Unsupported state: unexpected byte where expect=b"\x00" is required, plus negative out-of-bounds
        buf_bad = bytearray(mmi)
        sc_browser_pos = A_SC_BROWSER.find_unique(buf_bad)
        buf_bad[sc_browser_pos + 15] = 0x77
        rep_bad = inspect_anchors(buf_bad)
        self.assertEqual(rep_bad["blocks"]["browser"]["status"], "unsupported")

        with self.assertRaises(ValueError):
            apply_blocks(buf_bad, ["browser"])
        # Aborted write must leave buffer untouched
        self.assertEqual(buf_bad[sc_browser_pos + 15], 0x77)

        # Missing anchor -> unsupported
        no_anchor_mmi = build_synthetic_sres(include_anchors=False)
        rep_none = inspect_anchors(no_anchor_mmi)
        self.assertEqual(rep_none["ok_count"], 0)
        self.assertEqual(rep_none["blocks"]["browser"]["status"], "unsupported")
        self.assertEqual(rep_none["blocks"]["cloud"]["status"], "ready")

        # Negative relative write out-of-bounds (A_SNAKE_PAL hit 0 placed at offset 10 < 41)
        oob_mmi = bytearray(b"sres" + b"\x22" * 6 + A_SNAKE_PAL.pattern + b"\x22" * 10)
        for _ in range(3):
            oob_mmi.extend(A_SNAKE_PAL.pattern + b"\x22" * 10)
        oob_mmi.extend(A_SNAKE_PTR.pattern + b"\x22" * 10)
        self.assertEqual(inspect_anchors(oob_mmi)["blocks"]["icon24"]["status"], "unsupported")
        with self.assertRaises(ValueError):
            apply_blocks(oob_mmi, ["icon24"])

        # Full apply_blocks with alias 'snake' -> 'icon24', 'cloud', 'gradient', 'browser', 'radio'
        with self.assertRaises(TypeError):
            apply_blocks(mmi, ["cloud"])  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            apply_blocks(bytearray(mmi), ["nonexistent"])

        work = bytearray(mmi)
        res = apply_blocks(work, ["browser", "radio", "snake", "cloud", "gradient"])
        self.assertEqual(res["applied"], ["browser", "radio", "icon24", "cloud", "gradient"])
        self.assertEqual(res["already_applied"], [])
        self.assertEqual(res["remove_menu_ids"], [0x04, 0x08, 0x14])
        self.assertEqual(res["nv_overrides"], {NV_BROWSER_ITEM: b"\x03"})

        # Verify icon24 & gradient exact byte mutations
        pal_pos = A_SNAKE_PAL.find_unique(work)
        self.assertEqual(work[pal_pos - 41:pal_pos], b"\x00" * 41)
        self.assertEqual(work[pal_pos + 6:pal_pos + 9], b"\xFF\xFF\xFF")
        ptr_pos = A_SNAKE_PTR.find_unique(work)
        self.assertEqual(work[ptr_pos + 16], 0x41)
        grad_pos = A_GRAD_RAMP.find_unique(work)
        self.assertEqual(work[grad_pos + 16:grad_pos + 26], b"\x30" * 10)

        # Corrupted 0x41xxxxxx pointers now detected by scan_corrupted
        corrupted = scan_corrupted(work)
        self.assertGreaterEqual(len(corrupted), 6)

        rep_after = inspect_anchors(work)
        for bkey in ("browser", "radio", "icon24", "gradient"):
            self.assertEqual(rep_after["blocks"][bkey]["status"], "already_applied")

        # Idempotency check
        snap = bytes(work)
        res2 = apply_blocks(work, ["browser", "radio", "icon24", "gradient"])
        self.assertEqual(res2["applied"], [])
        self.assertEqual(set(res2["already_applied"]), {"browser", "radio", "icon24", "gradient"})
        self.assertEqual(bytes(work), snap)

        # Partial finish emits warning
        res_part = apply_blocks(buf_partial, ["radio"])
        self.assertEqual(res_part["applied"], ["radio"])
        self.assertEqual(len(res_part["warnings"]), 1)


class TestLangAndT9(unittest.TestCase):
    """Tests for 'lang' slot preservation/renaming and XT9 block discovery/transplant."""

    def test_lang_entries_and_rename_validation(self) -> None:
        mmi = build_synthetic_sres(
            lang_slots=[(1, "English"), (0, ""), (2, "Hebrew"), (3, "Espanol")]
        )
        ents = lang_entries(mmi)
        self.assertEqual(len(ents), 4)
        self.assertEqual([e["slot"] for e in ents], [0, 1, 2, 3])
        self.assertEqual(ents[1]["name"], "")
        self.assertEqual(ents[1]["id"], 0)
        self.assertEqual(ents[2]["name"], "Hebrew")

        max_name = "A" * 19
        renamed = lang_rename(mmi, 2, max_name)
        self.assertEqual(len(renamed), len(mmi))
        self.assertEqual(lang_entries(renamed)[2]["name"], max_name)
        self.assertEqual(lang_entries(renamed)[1]["name"], "")

        with self.assertRaises(ValueError):
            lang_rename(mmi, -1, "Valid")
        with self.assertRaises(ValueError):
            lang_rename(mmi, True, "Valid")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            lang_rename(mmi, 4, "Valid")
        with self.assertRaises(ValueError):
            lang_rename(mmi, 0, "עברית")
        with self.assertRaises(ValueError):
            lang_rename(mmi, 0, "Español")
        with self.assertRaises(ValueError):
            lang_rename(mmi, 0, "Bad\x00Name")
        with self.assertRaises(ValueError):
            lang_rename(mmi, 0, "A" * 20)

    def test_t9_guess_lang_coverage(self) -> None:
        cases = [
            ("אבגדהו", None, "he"),
            ("\u0985\u0986\u0987", None, "bn"),
            ("अआइईउक", None, "hi"),
            ("ابپچژگ", None, "fa"),
            ("ابتثجحخ", 0x25, "fa"),
            ("ابتثجحخ", 0x01, "ar"),
            ("абвгдеїє", None, "uk"),
            ("абвгдежз", None, "ru"),
            ("abcğşı", None, "tr"),
            ("abcłńśźż", None, "pl"),
            ("abcñ¿", None, "es"),
            ("abcãõ", None, "pt"),
            ("abcøæ", None, "da"),
            ("abcå", None, "sv"),
            ("abcäöß", None, "de"),
            ("abcçêœ", None, "fr"),
            ("abcàèìò", None, "it"),
            ("abc def", None, "en"),
            ("12345", 0x0D, "he"),
            ("12345", None, "unknown"),
        ]
        for km, lid, expected in cases:
            with self.subTest(expected=expected, lid=lid):
                self.assertEqual(t9_guess_lang(km, lid), expected)

    def test_t9_blocks_last_padding_and_transplant(self) -> None:
        dst_mmi = build_synthetic_sres(
            t9_specs=[
                (0x09, "abc def", 480, 128),     # slot_len = 608
                (0x0A, "áéíóúñ", 520, 144),      # slot_len = 664
                (0x0D, "אבגדהו", 1160, 200),     # LAST block: data_len=1160, slot_len=1360
            ]
        )
        src_mmi = build_synthetic_sres(
            t9_specs=[
                (0x0C, "abcçêœ", 460, 100),      # slot 0
                (0x18, "абвгде", 1080, 220),     # LAST block: data_len=1080, slot_len=1300
            ]
        )

        dst_bs = t9_blocks(dst_mmi)
        self.assertEqual(len(dst_bs), 3)
        self.assertEqual([b["lang_code"] for b in dst_bs], ["en", "es", "he"])
        self.assertEqual(dst_bs[0]["data_len"], 480)
        self.assertEqual(dst_bs[0]["slot_len"], 608)
        self.assertEqual(dst_bs[2]["data_len"], 1160)
        self.assertEqual(dst_bs[2]["slot_len"], 1360)

        src_bs = t9_blocks(src_mmi)
        self.assertEqual(len(src_bs), 2)
        self.assertEqual([b["lang_code"] for b in src_bs], ["fr", "ru"])
        self.assertEqual(src_bs[1]["data_len"], 1080)

        # Copy FROM LAST block of src_mmi INTO LAST block of dst_mmi cleanly without trailing junk
        out_mmi, rep = t9_transplant(dst_mmi, src_mmi, dst_index=2, src_index=1, keep_dst_id=True)
        self.assertEqual(len(out_mmi), len(dst_mmi))
        self.assertEqual(rep["src_data_len"], 1080)
        self.assertEqual(rep["dst_slot_len"], 1360)
        self.assertEqual(rep["pad_len"], 280)
        self.assertEqual(rep["written_id"], 0x0D)

        # Verify no logo/trailing junk copied & padding uses 4-byte aligned 0xCDCDCD00 pattern
        out_bs = t9_blocks(out_mmi)
        self.assertEqual(out_bs[2]["lang_code"], "ru")
        self.assertEqual(out_bs[2]["id"], 0x0D)
        self.assertEqual(out_bs[2]["data_len"], 1080)
        self.assertEqual(out_bs[2]["slot_len"], 1360)
        self.assertEqual(logo_tail(out_mmi)[0]["off"], logo_tail(dst_mmi)[0]["off"])
        pad_slice = out_mmi[out_bs[2]["data_end"]:out_bs[2]["slot_end"]]
        for rel_i, byte_val in enumerate(pad_slice):
            abs_p = out_bs[2]["data_end"] + rel_i
            self.assertEqual(byte_val, 0x00 if abs_p % 4 == 0 else 0xCD)

        # keep_dst_id=False preserves source lang_id
        out_keep_false, rep2 = t9_transplant(dst_mmi, src_mmi, dst_index=0, src_index=0, keep_dst_id=False)
        self.assertEqual(rep2["written_id"], 0x0C)
        self.assertEqual(t9_blocks(out_keep_false)[0]["id"], 0x0C)

        # Overflow refusal (1080 > 608)
        with self.assertRaises(ValueError):
            t9_transplant(dst_mmi, src_mmi, dst_index=0, src_index=1)

        # Negative / bool index refusal
        with self.assertRaises(IndexError):
            t9_transplant(dst_mmi, src_mmi, dst_index=-1, src_index=0)
        with self.assertRaises(IndexError):
            t9_transplant(dst_mmi, src_mmi, dst_index=0, src_index=-1)
        with self.assertRaises(IndexError):
            t9_transplant(dst_mmi, src_mmi, dst_index=False, src_index=0)  # type: ignore[arg-type]

        # Older Tegic copyright years (e.g. 2015) are detected identically
        legacy_mmi = dst_mmi.replace(b" 2022 Tegic Comm", b" 2015 Tegic Comm")
        legacy_bs = t9_blocks(legacy_mmi)
        self.assertEqual(len(legacy_bs), 3)
        self.assertEqual([b["lang_code"] for b in legacy_bs], ["en", "es", "he"])


class TestLogoAndBuildPipeline(unittest.TestCase):
    """Tests for Spreadtrum RGB565 RLE 0x1003 boot logo codec, EXIF transpose, and build_customized_pac."""

    def test_rle_roundtrip_1slot_and_2slot_and_uncompressed(self) -> None:
        # Construct pattern with >255 runs and alternating literals across rows
        c1 = rgb_to_565(255, 0, 0)
        c2 = rgb_to_565(0, 255, 0)
        c3 = rgb_to_565(0, 0, 255)
        wide_row = [c1] * 270 + [c2, c3] * 10 + [c1] * 10  # width 300 (>255 run + literals)
        rows_wide = [wide_row, [c2 if x % 2 == 0 else c3 for x in range(300)]]

        mmi_1 = build_synthetic_sres(logos_rows=[rows_wide], bottom_up_logos=True)
        tail_1 = logo_tail(mmi_1)
        self.assertEqual(len(tail_1), 1)
        self.assertEqual((tail_1[0]["width"], tail_1[0]["height"]), (300, 2))
        st_1 = logo_selftest(mmi_1)
        self.assertTrue(all(item["round_trip"] for item in st_1))

        # 2-slot logo layout (bottom-up + top-down)
        rows_a = [[c1] * 24 for _ in range(32)]
        rows_b = [[c2 if (x + y) % 3 == 0 else c3 for x in range(24)] for y in range(32)]
        mmi_2 = build_synthetic_sres(logos_rows=[rows_a, rows_b], bottom_up_logos=False)
        tail_2 = logo_tail(mmi_2)
        self.assertEqual(len(tail_2), 2)
        self.assertFalse(tail_2[0]["bottom_up"])
        st_2 = logo_selftest(mmi_2)
        self.assertEqual(len(st_2), 2)
        self.assertTrue(all(item["round_trip"] for item in st_2))

        # Uncompressed 16-bit BMP decoding
        uncomp_sec = make_uncompressed_bmp16(rows_b, bottom_up=True)
        hdr, decoded = logo_decode(uncomp_sec)
        self.assertFalse(hdr["compressed"])
        self.assertEqual(decoded, rows_b)

        # Invalid slot / truncated BMP checks
        with self.assertRaises(LogoError):
            logo_header(b"BM" + b"\x00" * 10)
        with self.assertRaises(LogoError):
            logo_replace(mmi_1, {1: uncomp_sec})

    def test_logo_apply_solid_black_and_pillow_exif_orientation6(self) -> None:
        from PIL import Image

        mmi = build_synthetic_sres(
            logos_rows=[
                logo_rows_solid((255, 255, 255), width=20, height=40),
                logo_rows_solid((0, 255, 0), width=20, height=40),
            ]
        )

        # Blank all slots via hide_hmd_logo_bytes
        blanked, blank_rep = hide_hmd_logo_bytes(mmi)
        self.assertEqual(blank_rep["slots_blanked"], 2)
        for rec in logo_tail(blanked):
            _, dec_rows = logo_decode(blanked[rec["off"]:rec["off"] + rec["size"]])
            self.assertTrue(all(px == 0 for row in dec_rows for px in row))

        # Create raw 40x20 image with left half pure RED and right half pure BLUE,
        # tagged with EXIF Orientation=6 (Rotate 90 CW -> portrait 20x40, top RED / bottom BLUE).
        raw_img = Image.new("RGB", (40, 20), (0, 0, 255))
        for x in range(20):
            for y in range(20):
                raw_img.putpixel((x, y), (255, 0, 0))
        exif = Image.Exif()
        exif[0x0112] = 6

        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "exif_rot6.png"
            png_out = Path(tmpdir) / "decoded.png"
            raw_img.save(img_path, format="PNG", exif=exif.tobytes())

            rows_orient = logo_rows_from_image(img_path, width=20, height=40, fit="stretch")
            self.assertEqual(len(rows_orient), 40)
            self.assertEqual(len(rows_orient[0]), 20)
            top_r, top_g, top_b = rgb565_to_rgb(rows_orient[2][10])
            bot_r, bot_g, bot_b = rgb565_to_rgb(rows_orient[37][10])
            self.assertGreater(top_r, 230)
            self.assertLess(top_b, 20)
            self.assertGreater(bot_b, 230)
            self.assertLess(bot_r, 20)

            updated, changes = logo_apply_to_mmi(
                mmi,
                {
                    0: ("black", None),
                    1: {"mode": "image", "path": img_path, "fit": "stretch"},
                },
            )
            self.assertEqual(len(changes), 2)
            self.assertEqual(changes[0]["mode"], "solid")
            self.assertEqual(changes[1]["mode"], "image")

            rec1 = logo_tail(updated)[1]
            _, dec1 = logo_decode(updated[rec1["off"]:rec1["off"] + rec1["size"]])
            self.assertEqual(rgb565_to_rgb(dec1[2][10]), (255, 0, 0))
            self.assertEqual(rgb565_to_rgb(dec1[37][10]), (0, 0, 255))

            saved_png = logo_save_png(dec1, png_out)
            self.assertTrue(Path(saved_png).is_file())

    def test_build_customized_pac_full_pipeline_in_memory_and_golden_rule(self) -> None:
        from PIL import Image

        dst_mmi = build_synthetic_sres()
        src_t9_mmi = build_synthetic_sres(
            t9_specs=[
                (0x18, "абвгде", 460, 100),
                (0x0C, "abcçêœ", 1040, 200),
            ]
        )

        imei1 = make_luhn_imei("35234567890123")
        nv_bytes = build_synthetic_fixnv(
            [
                (NV_IMEI1_ITEM, imei_encode(imei1)),
                (NV_BROWSER_ITEM, b"\x01"),
                (NV_MENU_ITEM, pack_menu_payload([0x01, 0x02, 0x04, 0x08, 0x14, 0x0C], two_table=True)),
            ],
            total_size=1024,
        )
        boot0 = make_dhtb_image(b"BOOT0_SIGNED" * 6, sig_size=64)
        kernel = make_dhtb_image(b"KERNEL_SIGNED" * 12, sig_size=64)

        pac_bytes = build_synthetic_pac([
            {"fid": "FDL", "fname": "fdl1.bin", "data": b"FDL1" * 16},
            {"fid": "FDL2", "fname": "fdl2.bin", "data": b"FDL2" * 16},
            {"fid": "boot0", "fname": "boot0.bin", "data": boot0},
            {"fid": "EXEC_KERNEL_IMAGE", "fname": "kernel.bin", "data": kernel},
            {"fid": "NV", "fname": "nvitem.bin", "data": nv_bytes},
            {"fid": "MMIRes", "fname": "mmi_res.bin", "data": dst_mmi},
        ])
        src_pac = Pac(pac_bytes, strict_crc=True)

        progress_events: list[tuple[float, str]] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            logo_img = Path(tmpdir) / "logo.png"
            Image.new("RGB", (20, 40), (10, 200, 50)).save(logo_img)

            built_pac, report = build_customized_pac(
                src_pac,
                blocks=["browser", "radio", "snake", "cloud", "gradient"],
                lang_renames={2: "Ivrit"},
                t9_swaps=[(src_t9_mmi, 2, 1, True)],
                logo_spec={0: {"mode": "image", "path": logo_img, "fit": "contain"}},
                progress_cb=lambda r, m: progress_events.append((r, m)),
            )

        self.assertTrue(report["golden_rule_ok"])
        self.assertEqual(built_pac.crc_ok(), (True, True))
        self.assertEqual(report["crc_ok"], (True, True))
        self.assertEqual(report["protected_partitions_verified"], 4)
        self.assertEqual(report["menu_after"], [0x01, 0x02, 0x0C])
        self.assertEqual(report["menu_removed"], [0x04, 0x08, 0x14])
        self.assertEqual(report["corrupted_before"], 0)
        self.assertGreater(report["corrupted_after"], 0)
        self.assertEqual(len(report["t9_swaps"]), 1)
        self.assertEqual(len(report["lang_renames"]), 1)
        self.assertEqual(len(report["logo_changes"]), 1)
        self.assertEqual(progress_events[-1][0], 1.0)

        # Verify Golden Rule across all non-mutable partitions
        orig_map = src_pac.sha256_map()
        new_map = built_pac.sha256_map()
        for e in src_pac.entries:
            if e["fid"] not in ("NV", "MMIRes"):
                self.assertEqual(orig_map[e["idx"]], new_map[e["idx"]])

        # Verify updated NV and MMIRes inside built PAC
        built_nv = NvItems(built_pac.payload(built_pac.entry("NV")))
        self.assertEqual(built_nv.get(NV_BROWSER_ITEM), b"\x03")
        self.assertEqual(built_nv.read_menu()["ids"], [0x01, 0x02, 0x0C])
        built_mmi = built_pac.payload(built_pac.entry("MMIRes"))
        self.assertEqual(lang_entries(built_mmi)[2]["name"], "Ivrit")
        self.assertEqual(t9_blocks(built_mmi)[2]["lang_code"], "fr")

        # Unverified app ID check
        with self.assertRaises(ValueError):
            build_customized_pac(src_pac, menu_ids=[0x01, 0x18])
        built_unv, rep_unv = build_customized_pac(src_pac, menu_ids=[0x01, 0x18], allow_unverified=True)
        self.assertEqual(NvItems(built_unv.payload(built_unv.entry("NV"))).read_menu()["ids"], [0x01, 0x18])
        self.assertTrue(any("unverified" in w.lower() for w in rep_unv["warnings"]))

        # EraseDU PAC refusal
        erasedu_pac = build_synthetic_pac([
            {"fid": "NV", "fname": "nv.bin", "data": nv_bytes},
            {"fid": "MMIRes", "fname": "mmi_res.bin", "data": dst_mmi},
            {"fid": "EraseDU", "fname": "", "data": b""},
        ])
        with self.assertRaises(PacSafetyError):
            build_customized_pac(erasedu_pac)

        # Custom MMIRes + 1-arg progress_cb + hide_hmd_logo warning when logo_spec also set
        prog_1arg: list[float] = []
        built_custom, rep_custom = build_customized_pac(
            src_pac,
            custom_mmi=dst_mmi,
            logo_spec={0: ("black", None)},
            hide_hmd_logo=True,
            progress_cb=lambda ratio: prog_1arg.append(ratio),
        )
        self.assertTrue(rep_custom["custom_mmi_used"])
        self.assertTrue(any("skipped" in w.lower() for w in rep_custom["warnings"]))
        self.assertEqual(prog_1arg[-1], 1.0)
        self.assertEqual(built_custom.crc_ok(), (True, True))


_ROMS_DIR = os.environ.get("NOKIA_TEST_ROMS_DIR", "").strip()


@unittest.skipUnless(_ROMS_DIR and os.path.isdir(_ROMS_DIR), "NOKIA_TEST_ROMS_DIR not set or unavailable")
class TestRealRomsMmiAndLogoIntegration(unittest.TestCase):
    """Optional integration tests executed only when NOKIA_TEST_ROMS_DIR is set."""

    def test_real_pacs_mmi_anchors_lang_t9_logo_and_build_to_temp(self) -> None:
        pac_files = sorted(Path(_ROMS_DIR).rglob("*.pac"))
        if not pac_files:
            self.skipTest("No .pac files found in NOKIA_TEST_ROMS_DIR")

        tested = 0
        for pac_path in pac_files:
            with self.subTest(pac=pac_path.name):
                pac = Pac(pac_path, strict_crc=True)
                e_mmi = pac.entry("MMIRes")
                if e_mmi is None or not e_mmi["size"]:
                    continue
                tested += 1
                mmi_bytes = pac.payload(e_mmi)

                rep = inspect_anchors(mmi_bytes)
                self.assertTrue(rep["valid_sres"])
                self.assertGreater(len(lang_entries(mmi_bytes)), 0)
                self.assertGreater(len(t9_blocks(mmi_bytes)), 0)
                st = logo_selftest(mmi_bytes)
                self.assertGreater(len(st), 0)
                self.assertTrue(all(item["round_trip"] for item in st))

                if not pac.has_erase_du() and pac.entry("NV"):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        out_pac = Path(tmpdir) / "custom.pac"
                        built, build_rep = build_customized_pac(
                            pac,
                            blocks=["cloud"],
                            logo_spec={0: ("black", None)},
                            out_path=out_pac,
                        )
                        self.assertTrue(build_rep["golden_rule_ok"])
                        self.assertEqual(built.crc_ok(), (True, True))
                        self.assertTrue(out_pac.is_file())
        if tested == 0:
            self.skipTest("No full firmware .pac with MMIRes found in NOKIA_TEST_ROMS_DIR")


if __name__ == "__main__":
    unittest.main()

"""Unit and optional integration tests for pac_core and nv_engine."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any

from nokia_toolkit.nv_engine import (
    NV_BANDS3G_ITEM,
    NV_BROWSER_ITEM,
    NV_CAL_ITEMS,
    NV_FW_ITEM,
    NV_IMEI1_ITEM,
    NV_IMEI2_ITEM,
    NV_MENU_ITEM,
    NV_MODEL_ITEM,
    NV_PROTECTED_ITEMS,
    NV_REGION_ITEM,
    NvItems,
    imei_decode,
    imei_encode,
    imei_luhn_ok,
    is_run_nv,
    parse_phasecheck,
)
from nokia_toolkit.pac_core import (
    CRC1_OFF,
    CRC2_OFF,
    DHTB_HEADER_SIZE,
    DHTB_SIG_DESC_SIZE,
    E_CHECKFLAG,
    E_DATAOFF,
    E_FILEFLAG,
    E_FILEID,
    E_FILENM,
    E_FVER,
    E_SIZE,
    OFF_FILECOUNT,
    OFF_FILEOFF,
    OFF_MAGIC,
    OFF_PRODUCT,
    OFF_TOTALSIZE,
    PAC_ENT_SIZE,
    PAC_HDR_SIZE,
    PAC_MAGIC,
    Pac,
    PacError,
    PacSafetyError,
    build_pac_from_extracted,
    crc16_arc,
    dhtb_verify,
    parse_ums9117_xml,
    rebuild_pac,
)


def make_luhn_imei(prefix14: str) -> str:
    """Compute a valid 15-digit Luhn IMEI from a 14-digit synthetic prefix."""
    assert len(prefix14) == 14 and prefix14.isdigit()
    total = 0
    for idx, ch in enumerate(reversed(prefix14)):
        digit = int(ch)
        if idx % 2 == 0:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    check = (10 - (total % 10)) % 10
    return f"{prefix14}{check}"


def make_dhtb_image(
    payload: bytes = b"BOOTLOADER_PAYLOAD" * 8,
    sig_size: int = 0x100,
    trailing: bytes = b"",
) -> bytes:
    """Build a synthetic Unisoc DHTB-signed image."""
    hdr = bytearray(DHTB_HEADER_SIZE)
    hdr[0:4] = b"DHTB"
    struct.pack_into("<I", hdr, 0x30, len(payload))

    desc_off = DHTB_HEADER_SIZE + len(payload)
    sig_off = desc_off + DHTB_SIG_DESC_SIZE
    sig_desc = bytearray(DHTB_SIG_DESC_SIZE)
    struct.pack_into("<QQQQ", sig_desc, 0x10, len(payload), DHTB_HEADER_SIZE, sig_size, sig_off)

    sig = bytes([0xA5]) * sig_size
    return bytes(hdr) + payload + bytes(sig_desc) + sig + trailing


def _encode_wstr(text: str, width: int) -> bytes:
    raw = text.encode("utf-16-le")[: max(0, width - 2)]
    return raw.ljust(width, b"\x00")


def build_synthetic_pac(
    specs: list[dict[str, Any]],
    *,
    product: str = "UMS9117_TEST_PRODUCT",
    gen_version: str = "BP_R1.0.0",
) -> bytes:
    """Build a valid .PAC container in memory with accurate header/table/CRC1/CRC2."""
    count = len(specs)
    table_off = PAC_HDR_SIZE
    table_end = table_off + count * PAC_ENT_SIZE

    header = bytearray(PAC_HDR_SIZE)
    header[0:OFF_TOTALSIZE] = _encode_wstr(gen_version, OFF_TOTALSIZE)
    header[OFF_PRODUCT:OFF_PRODUCT + 512] = _encode_wstr(product, 512)
    struct.pack_into("<I", header, OFF_FILECOUNT, count)
    struct.pack_into("<I", header, OFF_FILEOFF, table_off)
    struct.pack_into("<I", header, OFF_MAGIC, PAC_MAGIC)

    table = bytearray(count * PAC_ENT_SIZE)
    payloads: list[bytes] = []
    cursor = table_end

    for idx, spec in enumerate(specs):
        data = bytes(spec.get("data", b""))
        ent_off = idx * PAC_ENT_SIZE
        struct.pack_into("<I", table, ent_off, PAC_ENT_SIZE)
        table[ent_off + E_FILEID:ent_off + E_FILENM] = _encode_wstr(spec.get("fid", ""), 512)
        table[ent_off + E_FILENM:ent_off + E_FVER] = _encode_wstr(spec.get("fname", ""), 512)
        table[ent_off + E_FVER:ent_off + E_SIZE] = _encode_wstr(spec.get("fver", "1.0"), 512)
        struct.pack_into(
            "<IIII",
            table,
            ent_off + E_SIZE,
            len(data),
            int(spec.get("fileflag", 1 if data else 0)),
            int(spec.get("checkflag", 1 if data else 0)),
            cursor if data else 0,
        )
        if data:
            payloads.append(data)
            cursor += len(data)

    struct.pack_into("<I", header, OFF_TOTALSIZE, cursor)
    raw = bytearray(header) + table + b"".join(payloads)
    struct.pack_into("<H", raw, CRC1_OFF, crc16_arc(memoryview(raw)[0:CRC1_OFF]))
    struct.pack_into("<H", raw, CRC2_OFF, crc16_arc(memoryview(raw)[PAC_HDR_SIZE:]))
    return bytes(raw)


def pack_menu_payload(ids: list[int], two_table: bool = True, max_slots: int = 50) -> bytes:
    """Pack a synthetic 0x02A8 menu item payload (408B 2-table or 204B 1-table)."""
    clean = [x for x in ids if x]
    if two_table:
        buf = bytearray(8 + max_slots * 8)
        struct.pack_into("<II", buf, 0, len(clean), len(clean))
        for table_idx in (0, 1):
            base = 8 + table_idx * max_slots * 4
            for i, val in enumerate(clean):
                struct.pack_into("<I", buf, base + 4 * i, val)
        return bytes(buf)
    buf = bytearray(4 + max_slots * 4)
    struct.pack_into("<I", buf, 0, len(clean))
    for i, val in enumerate(clean):
        struct.pack_into("<I", buf, 4 + 4 * i, val)
    return bytes(buf)


def build_synthetic_fixnv(
    items: list[tuple[int, bytes]],
    *,
    magic: int = 0x12345678,
    total_size: int | None = None,
    terminator: tuple[int, int] = (0xFFFF, 0xFFFF),
) -> bytes:
    """Build a synthetic Unisoc FixNV TLV container."""
    out = bytearray(struct.pack("<I", magic))
    for item_id, payload in items:
        out.extend(struct.pack("<HH", item_id, len(payload)))
        out.extend(payload)
        pad = (-len(payload)) & 3
        if pad:
            out.extend(b"\x00" * pad)
    out.extend(struct.pack("<HH", terminator[0], terminator[1]))
    if total_size is not None:
        if len(out) > total_size:
            raise ValueError(f"TLV data ({len(out)}) exceeds requested total_size ({total_size})")
        out.extend(b"\xFF" * (total_size - len(out)))
    return bytes(out)


def build_synthetic_phasecheck_sp09(
    *,
    sn1: str = "SN1TEST0001",
    sn2: str = "SN2TEST0002",
    stations: list[tuple[str, str]] | None = None,
    last_fail: str = "",
    embedded_imeis: list[str] | None = None,
) -> bytes:
    """Build a synthetic SP09 PhaseCheck partition blob."""
    if stations is None:
        stations = [("CAL", "PASS"), ("FT", "PASS"), ("FINAL", "NOT_TESTED")]
    buf = bytearray(512)
    buf[0:4] = b"SP09"
    buf[4:28] = sn1.encode("ascii")[:24].ljust(24, b"\x00")
    buf[28:52] = sn2.encode("ascii")[:24].ljust(24, b"\x00")
    struct.pack_into("<I", buf, 52, len(stations))

    test_sign = 0xFFFF
    item_mask = 0xFFFF
    for idx, (name, status) in enumerate(stations):
        off = 56 + idx * 10
        buf[off:off + 10] = name.encode("ascii")[:10].ljust(10, b"\x00")
        st = status.upper()
        if st == "PASS":
            test_sign &= ~(1 << idx)
            item_mask &= ~(1 << idx)
        elif st == "FAIL":
            test_sign &= ~(1 << idx)
            item_mask |= 1 << idx
        else:
            test_sign |= 1 << idx

    buf[220:252] = last_fail.encode("ascii")[:32].ljust(32, b"\x00")
    struct.pack_into("<HH", buf, 252, test_sign, item_mask)

    cursor = 264
    for idx, imei in enumerate(embedded_imeis or []):
        if idx % 2 == 0:
            buf[cursor:cursor + 8] = imei_encode(imei)
            cursor += 8
        else:
            raw = imei.encode("ascii")
            buf[cursor:cursor + len(raw)] = raw
            cursor += len(raw) + 1

    return bytes(buf)


class TestPacCore(unittest.TestCase):
    """Tests for CRC-16/ARC, Pac parsing, lookup, unpack, rebuild, XML, and DHTB."""

    def setUp(self) -> None:
        self.fdl1_bytes = b"FDL1_SYNTHETIC_CODE" * 4
        self.fdl2_bytes = b"FDL2_SYNTHETIC_CODE" * 8
        self.xml_bytes = (
            b"<BMAConfig><ProductList><Product name='UMS9117_TEST'>"
            b"<NVBackup><NVItem name='IMEI'><ID>0x5</ID></NVItem></NVBackup>"
            b"</Product></ProductList><SchemeList><Scheme>"
            b"<File><ID>FDL</ID><Type>FDL</Type><Block><Base>0x6200</Base><Size>0x1000</Size></Block><File>fdl1.bin</File></File>"
            b"<File><ID>NV</ID><Type>NV</Type><Block><Base>0x90000001</Base><Size>0x400</Size></Block><File>nvitem.bin</File></File>"
            b"</Scheme></SchemeList></BMAConfig>\x00\x00"
        )
        self.nv_bytes = build_synthetic_fixnv(
            [
                (NV_IMEI1_ITEM, imei_encode(make_luhn_imei("35234567890123"))),
                (NV_MENU_ITEM, pack_menu_payload([0x01, 0x02, 0x05], two_table=True)),
            ],
            total_size=1024,
        )
        self.mmi_bytes = b"sres" + b"\x01\x02\x03\x04" * 64
        self.boot0_bytes = make_dhtb_image(b"SPL_BOOT0" * 10, sig_size=64)
        self.apn1_bytes = b"APN_SET_PRIMARY" * 3
        self.apn2_bytes = b"APN_SET_SECONDARY" * 3

        self.pac_specs = [
            {"fid": "FDL", "fname": "fdl1.bin", "data": self.fdl1_bytes},
            {"fid": "FDL2", "fname": "fdl2.bin", "data": self.fdl2_bytes},
            {"fid": "NV", "fname": "nvitem.bin", "data": self.nv_bytes},
            {"fid": "boot0", "fname": "spl-boot0.bin", "data": self.boot0_bytes},
            {"fid": "APN", "fname": "apn.bin", "data": self.apn1_bytes},
            {"fid": "APN", "fname": "apn.bin", "data": self.apn2_bytes},
            {"fid": "MMIRes", "fname": "mmi_res.bin", "data": self.mmi_bytes},
            {"fid": "", "fname": "UMS9117.xml", "data": self.xml_bytes},
            {"fid": "EraseDU", "fname": "", "data": b""},
        ]
        self.pac_bytes = build_synthetic_pac(self.pac_specs)

    def test_crc16_arc_vectors_and_types(self) -> None:
        self.assertEqual(crc16_arc(b""), 0x0000)
        self.assertEqual(crc16_arc(b"123456789"), 0xBB3D)
        self.assertEqual(crc16_arc(bytearray(b"123456789")), 0xBB3D)
        self.assertEqual(crc16_arc(memoryview(b"123456789")), 0xBB3D)

    def test_pac_validation_magic_size_count_and_strict_crc(self) -> None:
        pac = Pac(self.pac_bytes, strict_crc=True)
        self.assertEqual(pac.magic, PAC_MAGIC)
        self.assertEqual(pac.count, len(self.pac_specs))
        self.assertEqual(pac.crc_ok(), (True, True))
        self.assertTrue(pac.has_erase_du())

        with self.assertRaises(TypeError):
            Pac(12345)  # type: ignore[arg-type]

        with self.assertRaises(PacError):
            Pac(b"short")

        # Corrupt magic at 0x844
        bad_magic = bytearray(self.pac_bytes)
        struct.pack_into("<I", bad_magic, OFF_MAGIC, 0xDEADBEEF)
        with self.assertRaises(PacError):
            Pac(bad_magic)

        # Corrupt total size
        bad_size = bytearray(self.pac_bytes)
        struct.pack_into("<I", bad_size, OFF_TOTALSIZE, len(bad_size) - 4)
        with self.assertRaises(PacError):
            Pac(bad_size)

        # Corrupt count (0 and >= 200)
        for bad_cnt in (0, 200):
            bad_cnt_buf = bytearray(self.pac_bytes)
            struct.pack_into("<I", bad_cnt_buf, OFF_FILECOUNT, bad_cnt)
            with self.assertRaises(PacError):
                Pac(bad_cnt_buf)

        # Corrupt table_off < PAC_HDR_SIZE
        bad_toff = bytearray(self.pac_bytes)
        struct.pack_into("<I", bad_toff, OFF_FILEOFF, 100)
        with self.assertRaises(PacError):
            Pac(bad_toff)

        # Corrupt payload offset out of bounds
        bad_off_buf = bytearray(self.pac_bytes)
        struct.pack_into("<I", bad_off_buf, PAC_HDR_SIZE + E_DATAOFF, len(bad_off_buf) - 2)
        with self.assertRaises(PacError):
            Pac(bad_off_buf)

        # Corrupt header byte -> CRC1 fails
        bad_crc1 = bytearray(self.pac_bytes)
        bad_crc1[0x10] ^= 0xFF
        p1 = Pac(bad_crc1, strict_crc=False)
        self.assertEqual(p1.crc_ok(), (False, True))
        with self.assertRaises(PacError):
            Pac(bad_crc1, strict_crc=True)

        # Corrupt body byte -> CRC2 fails
        bad_crc2 = bytearray(self.pac_bytes)
        bad_crc2[-1] ^= 0xFF
        p2 = Pac(bad_crc2, strict_crc=False)
        self.assertEqual(p2.crc_ok(), (True, False))
        with self.assertRaises(PacError):
            Pac(bad_crc2, strict_crc=True)

        # Check has_erase_du() False when EraseDU absent and True with space variant
        no_erase_pac = Pac(build_synthetic_pac(self.pac_specs[:-1]), strict_crc=True)
        self.assertFalse(no_erase_pac.has_erase_du())
        space_erase_pac = Pac(
            build_synthetic_pac(self.pac_specs[:-1] + [{"fid": "Erase DU", "fname": "", "data": b""}]),
            strict_crc=True,
        )
        self.assertTrue(space_erase_pac.has_erase_du())

    def test_duplicate_fid_and_empty_fid_xml_lookup_and_boot_profile(self) -> None:
        pac = Pac(self.pac_bytes, strict_crc=True)

        self.assertIsNone(pac.entry(""))
        self.assertEqual(pac.entries_matching(""), [])

        apn_first = pac.entry("APN")
        self.assertIsNotNone(apn_first)
        self.assertEqual(apn_first["idx"], 4)

        apn_all = pac.entries_matching("APN")
        self.assertEqual([e["idx"] for e in apn_all], [4, 5])
        self.assertEqual(pac.payload(apn_all[0]), self.apn1_bytes)
        self.assertEqual(pac.payload(apn_all[1]), self.apn2_bytes)

        xml_exact = pac.entry("UMS9117.xml")
        xml_sub = pac.entry("ums9117")
        self.assertIsNotNone(xml_exact)
        self.assertEqual(xml_exact["idx"], 7)
        self.assertEqual(xml_exact["fid"], "")
        self.assertEqual(xml_sub["idx"], 7)

        prof = pac.extract_boot_profile()
        self.assertEqual(prof["fdl1"], self.fdl1_bytes)
        self.assertEqual(prof["fdl2"], self.fdl2_bytes)
        self.assertEqual(prof["xml"], self.xml_bytes)
        self.assertEqual(prof["xml_name"], "UMS9117.xml")
        self.assertEqual(prof["fdl1_sha"], hashlib.sha256(self.fdl1_bytes).hexdigest())
        self.assertEqual(prof["fdl2_sha"], hashlib.sha256(self.fdl2_bytes).hexdigest())

        minimal_prof = Pac(build_synthetic_pac([{"fid": "NV", "fname": "nv.bin", "data": self.nv_bytes}])).extract_boot_profile()
        self.assertIsNone(minimal_prof["fdl1"])
        self.assertIsNone(minimal_prof["fdl2"])
        self.assertIsNone(minimal_prof["xml"])

        with self.assertRaises(IndexError):
            pac.entry_by_index(999)

    def test_unpack_duplicate_disambiguation_and_sha256_map(self) -> None:
        pac = Pac(self.pac_bytes, strict_crc=True)
        smap = pac.sha256_map()
        self.assertEqual(len(smap), len(self.pac_specs))
        self.assertEqual(smap[4][0], "APN")
        self.assertEqual(smap[5][0], "APN")
        self.assertNotEqual(smap[4][2], smap[5][2])
        self.assertEqual(smap[8][2], hashlib.sha256(b"").hexdigest())

        # Also verify manifest.json filename collision is disambiguated cleanly
        collision_pac = Pac(build_synthetic_pac([
            {"fid": "APN", "fname": "manifest.json", "data": b"COLLISION_DATA"},
        ]))
        with tempfile.TemporaryDirectory() as tmpdir2:
            col_ext = collision_pac.unpack(tmpdir2)
            self.assertNotEqual(col_ext[0]["saved_name"].lower(), "manifest.json")
            self.assertEqual(Path(tmpdir2, col_ext[0]["saved_name"]).read_bytes(), b"COLLISION_DATA")
            self.assertIn("files", json.loads(Path(tmpdir2, "manifest.json").read_text(encoding="utf-8")))

        with tempfile.TemporaryDirectory() as tmpdir:
            extracted = pac.unpack(tmpdir)
            saved_names = [item["saved_name"] for item in extracted]
            self.assertEqual(len(saved_names), len(set(saved_names)))
            self.assertIn("apn.bin", saved_names)
            self.assertIn("apn_2.bin", saved_names)
            self.assertEqual(Path(tmpdir, "apn.bin").read_bytes(), self.apn1_bytes)
            self.assertEqual(Path(tmpdir, "apn_2.bin").read_bytes(), self.apn2_bytes)

            manifest = json.loads(Path(tmpdir, "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["entry_count"], len(self.pac_specs))
            self.assertEqual(len(manifest["control_entries"]), 1)
            self.assertEqual(manifest["control_entries"][0]["fid"], "EraseDU")

    def test_rebuild_pac_and_write_into_golden_rule(self) -> None:
        pac = Pac(self.pac_bytes, strict_crc=True)

        # Golden Rule refusal on non-mutable entry
        boot_idx = pac.entry("boot0")["idx"]
        with self.assertRaises(PacSafetyError):
            rebuild_pac(pac, {boot_idx: b"TAMPERED"})
        with self.assertRaises(PacSafetyError):
            pac.write_into(pac.entry("boot0"), b"X" * len(self.boot0_bytes))

        # RunNV (VNTS) refusal in NV slot
        nv_idx = pac.entry("NV")["idx"]
        with self.assertRaises(PacSafetyError):
            rebuild_pac(pac, {nv_idx: b"VNTS" + b"\x00" * 100})
        with self.assertRaises(PacSafetyError):
            pac.write_into(pac.entry("NV"), b"VNTS" + b"\x00" * (len(self.nv_bytes) - 4))

        # write_into size mismatch refusal
        with self.assertRaises(PacError):
            pac.write_into(pac.entry("NV"), b"\x00" * 10)

        # Valid rebuild_pac resizing mutable partitions
        new_nv = self.nv_bytes + b"\xEE" * 64
        new_mmi = self.mmi_bytes + b"\xAA" * 128
        mmi_idx = pac.entry("MMIRes")["idx"]

        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "rebuilt.pac"
            rebuilt = rebuild_pac(pac, {nv_idx: new_nv, mmi_idx: new_mmi}, out_path=out_file)
            self.assertTrue(out_file.is_file())
            reloaded = Pac(out_file, strict_crc=True)
            self.assertEqual(reloaded.crc_ok(), (True, True))
            self.assertEqual(reloaded.payload(reloaded.entry("NV")), new_nv)
            self.assertEqual(reloaded.payload(reloaded.entry("MMIRes")), new_mmi)

            orig_map = pac.sha256_map()
            new_map = reloaded.sha256_map()
            for e in pac.entries:
                if e["idx"] not in (nv_idx, mmi_idx):
                    self.assertEqual(orig_map[e["idx"]], new_map[e["idx"]])

    def test_parse_ums9117_xml(self) -> None:
        parsed = parse_ums9117_xml(self.xml_bytes)
        self.assertEqual(parsed["product"], "UMS9117_TEST")
        self.assertEqual(parsed["nv_backup_items"], [{"id": 5, "name": "IMEI"}])
        self.assertEqual(len(parsed["scheme_files"]), 2)
        self.assertEqual(parsed["scheme_files"][1]["fid"], "NV")
        self.assertEqual(parsed["scheme_files"][1]["base"], 0x90000001)
        self.assertEqual(parsed["scheme_files"][1]["size"], 0x400)

        # Fallback SchemeName when Product name attr is missing
        alt_xml = "<BMAConfig><ProductList><Product><SchemeName>ALT_PROD</SchemeName></Product></ProductList></BMAConfig>"
        self.assertEqual(parse_ums9117_xml(alt_xml)["product"], "ALT_PROD")

    def test_build_pac_from_extracted_and_dhtb_verify(self) -> None:
        # DHTB tests
        self.assertFalse(dhtb_verify(b"NOT_DHTB")["valid"])
        self.assertFalse(dhtb_verify(b"DHTB" + b"\x00" * 16)["valid"])

        exact = make_dhtb_image(b"SIGNED_DATA" * 4, sig_size=64)
        info_exact = dhtb_verify(exact)
        self.assertTrue(info_exact["has_dhtb"])
        self.assertTrue(info_exact["valid"])
        self.assertEqual(info_exact["declared_size"], len(exact))
        self.assertEqual(info_exact["actual_size"], len(exact))

        with_trail = make_dhtb_image(b"SIGNED_DATA" * 4, sig_size=64, trailing=b"\xFF" * 12)
        info_trail = dhtb_verify(with_trail)
        self.assertTrue(info_trail["valid"])
        self.assertLess(info_trail["declared_size"], info_trail["actual_size"])

        truncated = exact[:-4]
        self.assertFalse(dhtb_verify(truncated)["valid"])

        # Mismatched descriptor / implausible sig_size=0
        bad_desc = bytearray(exact)
        struct.pack_into("<Q", bad_desc, DHTB_HEADER_SIZE + len(b"SIGNED_DATA" * 4) + 0x10 + 16, 0)
        self.assertFalse(dhtb_verify(bytes(bad_desc))["valid"])
        bad_payload_sz = bytearray(exact)
        struct.pack_into("<I", bad_payload_sz, 0x30, 4)
        self.assertFalse(dhtb_verify(bytes(bad_payload_sz))["valid"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tpl_path = Path(tmpdir) / "template.pac"
            part_dir = Path(tmpdir) / "extracted"
            out_path = Path(tmpdir) / "built.pac"
            tpl_path.write_bytes(self.pac_bytes)
            Pac(tpl_path).unpack(part_dir)

            # Mutate mutable NV on disk + MMIRes via override
            new_nv = self.nv_bytes + b"\x00" * 32
            (part_dir / "nvitem.bin").write_bytes(new_nv)
            new_mmi = self.mmi_bytes + b"\x55" * 16

            report = build_pac_from_extracted(
                tpl_path,
                part_dir,
                out_path,
                overrides={"mmires": new_mmi},
            )
            self.assertEqual(report["crc_ok"], (True, True))
            self.assertTrue(report["golden_rule_enforced"])
            self.assertEqual(len(report["replaced"]), 2)
            rebuilt = Pac(out_path, strict_crc=True)
            self.assertEqual(rebuilt.payload(rebuilt.entry("NV")), new_nv)
            self.assertEqual(rebuilt.payload(rebuilt.entry("MMIRes")), new_mmi)

            # Unmatched override key rejected
            with self.assertRaises(PacError):
                build_pac_from_extracted(
                    tpl_path, part_dir, out_path,
                    overrides={"nonexistent_fid": b"123"},
                    allow_signed_replace=True,
                )
            with self.assertRaises(PacSafetyError):
                build_pac_from_extracted(
                    tpl_path, part_dir, out_path,
                    overrides={"boot0": exact},
                )

            # Invalid DHTB override rejected even with allow_signed_replace=True
            with self.assertRaises(PacSafetyError):
                build_pac_from_extracted(
                    tpl_path, part_dir, out_path,
                    overrides={"boot0": with_trail},
                    allow_signed_replace=True,
                )

            # Valid exact-size DHTB override succeeds when allow_signed_replace=True
            rep_signed = build_pac_from_extracted(
                tpl_path, part_dir, out_path,
                overrides={"boot0": exact},
                allow_signed_replace=True,
            )
            self.assertFalse(rep_signed["golden_rule_enforced"])
            self.assertEqual(Pac(out_path, strict_crc=True).payload(Pac(out_path).entry("boot0")), exact)

            # Non-mutable modified on disk raises PacSafetyError
            (part_dir / "fdl1.bin").write_bytes(b"TAMPERED_FDL1")
            with self.assertRaises(PacSafetyError):
                build_pac_from_extracted(tpl_path, part_dir, out_path)


class TestNvEngine(unittest.TestCase):
    """Tests for FixNV TLV engine, 1-table/2-table menus, IMEI codec, cal_fingerprint, transplant, and PhaseCheck."""

    def setUp(self) -> None:
        self.imei1 = make_luhn_imei("35234567890123")
        self.imei2 = make_luhn_imei("86234567890123")
        self.imei_alt1 = make_luhn_imei("35987654321098")
        self.imei_alt2 = make_luhn_imei("86987654321098")

        self.base_items: list[tuple[int, bytes]] = [
            (NV_CAL_ITEMS[0], b"\x10\x20\x30\x40"),
            (NV_CAL_ITEMS[1], b"\xAA\xBB\xCC\xDD\xEE\xFF"),
            (NV_IMEI1_ITEM, imei_encode(self.imei1)),
            (NV_IMEI2_ITEM, imei_encode(self.imei2)),
            (0x01F0, b"SIMLOCK_DEST_123"),  # protected item
            (NV_BROWSER_ITEM, b"\x01"),
            (NV_REGION_ITEM, b"LA\x00\x00SKU2\x00\x00\x00\x00"),
            (NV_MENU_ITEM, pack_menu_payload([0x01, 0x02, 0x04, 0x05, 0x0C], two_table=True)),
            (NV_FW_ITEM, b"20.00.11.00\x00"),
            (NV_MODEL_ITEM, b"TA-9000\x00"),
            (0x0500, b"USER_PREFS_A\x00\x00\x00\x00"),
            (NV_BANDS3G_ITEM, struct.pack("<HH", 1, 2) + struct.pack("<HH", 1, 8)),
        ]
        self.nv_blob = build_synthetic_fixnv(self.base_items)

    def test_rejects_vnts_runnv_and_short_blobs(self) -> None:
        vnts_blob = b"VNTS" + b"\x00" * 128
        self.assertTrue(is_run_nv(vnts_blob))
        self.assertFalse(is_run_nv(self.nv_blob))
        with self.assertRaises(ValueError):
            NvItems(vnts_blob)
        with self.assertRaises(ValueError):
            NvItems(b"\x01\x02\x03")

    def test_dynamic_tlv_get_set_and_identity(self) -> None:
        nv = NvItems(self.nv_blob)
        self.assertEqual(nv.get(NV_CAL_ITEMS[1]), b"\xAA\xBB\xCC\xDD\xEE\xFF")
        self.assertIsNone(nv.get(0x7777))

        with self.assertRaises(KeyError):
            nv.set(0x7777, b"\x01")
        with self.assertRaises(ValueError):
            nv.set(NV_BROWSER_ITEM, b"\x01\x02")

        ident = nv.identity()
        self.assertEqual(ident["model"], "TA-9000")
        self.assertEqual(ident["region"], "LA")
        self.assertEqual(ident["sku"], "SKU2")
        self.assertEqual(ident["firmware"], "20.00.11.00")
        self.assertEqual(ident["bands_3g"], [1, 8])
        self.assertEqual(ident["imei1"], self.imei1)
        self.assertEqual(ident["imei2"], self.imei2)
        self.assertEqual(ident["browser_item"], 1)

    def test_menu_2table_and_1table_read_write(self) -> None:
        # 2-table (408B)
        nv2 = NvItems(self.nv_blob)
        info2 = nv2.read_menu()
        self.assertEqual(info2["layout"], "2-table")
        self.assertEqual(info2["item_len"], 408)
        self.assertEqual(info2["max_slots"], 50)
        self.assertEqual(info2["count1"], 5)
        self.assertEqual(info2["count2"], 5)
        self.assertEqual(info2["ids"], [0x01, 0x02, 0x04, 0x05, 0x0C])

        written2 = nv2.write_menu([0x01, 0x05, 0x00, 0x0C, 0x20])
        self.assertEqual(written2, [0x01, 0x05, 0x0C, 0x20])
        after2 = nv2.read_menu()
        self.assertEqual(after2["count1"], 4)
        self.assertEqual(after2["count2"], 4)
        self.assertEqual(after2["slots1"][:6], [0x01, 0x05, 0x0C, 0x20, 0, 0])
        self.assertEqual(after2["slots2"][:6], [0x01, 0x05, 0x0C, 0x20, 0, 0])

        # 1-table (204B)
        blob_1tbl = build_synthetic_fixnv([
            (NV_MENU_ITEM, pack_menu_payload([0x01, 0x02, 0x08], two_table=False)),
        ])
        nv1 = NvItems(blob_1tbl)
        info1 = nv1.read_menu()
        self.assertEqual(info1["layout"], "1-table")
        self.assertEqual(info1["item_len"], 204)
        self.assertEqual(info1["max_slots"], 50)
        self.assertEqual(info1["count1"], 3)
        self.assertEqual(info1["count2"], 0)
        self.assertEqual(info1["slots2"], [])

        nv1.write_menu([0x01, 0x0C])
        after1 = nv1.read_menu()
        self.assertEqual(after1["count1"], 2)
        self.assertEqual(after1["count2"], 0)
        self.assertEqual(after1["slots1"][:4], [0x01, 0x0C, 0, 0])

        with self.assertRaises(ValueError):
            nv1.write_menu(list(range(1, 55)))
        with self.assertRaises(ValueError):
            nv1.write_menu([-1])

    def test_imei_codec_and_patch_imeis(self) -> None:
        self.assertTrue(imei_luhn_ok(self.imei1))
        bad_last = str((int(self.imei1[-1]) + 1) % 10)
        self.assertFalse(imei_luhn_ok(self.imei1[:-1] + bad_last))
        self.assertFalse(imei_luhn_ok("12345"))
        self.assertFalse(imei_luhn_ok("35234567890123A"))

        enc = imei_encode(self.imei1)
        self.assertEqual(len(enc), 8)
        self.assertEqual(enc[0] & 0x0F, 0x0A)
        self.assertEqual(imei_decode(enc), self.imei1)

        # Marker nibble 0x08 variant also decoded cleanly
        enc_08 = bytes([(enc[0] & 0xF0) | 0x08]) + enc[1:]
        self.assertEqual(imei_decode(enc_08), self.imei1)

        self.assertIsNone(imei_decode(b"\x00" * 7))
        self.assertIsNone(imei_decode(b"\x15" + b"\x00" * 7))
        self.assertIsNone(imei_decode(b"\x1A\xFF" + b"\x00" * 6))

        with self.assertRaises(ValueError):
            imei_encode("bad")

        nv = NvItems(self.nv_blob)
        res = nv.patch_imeis(self.imei_alt1, self.imei_alt2)
        self.assertEqual(res["patched_items"], [NV_IMEI1_ITEM, NV_IMEI2_ITEM])
        ident = nv.identity()
        self.assertEqual(ident["imei1"], self.imei_alt1)
        self.assertEqual(ident["imei2"], self.imei_alt2)

        res_single = nv.patch_imeis(self.imei1, None)
        self.assertEqual(res_single["patched_items"], [NV_IMEI1_ITEM])
        self.assertEqual(nv.identity()["imei1"], self.imei1)
        self.assertEqual(nv.identity()["imei2"], self.imei_alt2)

        with self.assertRaises(ValueError):
            nv.patch_imeis(None, None)
        with self.assertRaises(ValueError):
            nv.patch_imeis(self.imei1[:-1] + bad_last, None)

    def test_cal_fingerprint_and_transplant(self) -> None:
        nv_dst = NvItems(self.nv_blob)
        fp1, cnt1 = nv_dst.cal_fingerprint()
        self.assertEqual(cnt1, 2)
        self.assertEqual(len(fp1), 64)

        # Changing non-cal item does not change cal_fingerprint
        nv_dst.set(0x0500, b"USER_PREFS_X\x00\x00\x00\x00")
        self.assertEqual(nv_dst.cal_fingerprint(), (fp1, cnt1))

        src_items = [
            (NV_CAL_ITEMS[0], b"\x99\x88\x77\x66"),
            (NV_CAL_ITEMS[1], b"\x11\x22\x33\x44\x55\x66"),
            (NV_IMEI1_ITEM, imei_encode(self.imei_alt1)),
            (NV_IMEI2_ITEM, imei_encode(self.imei_alt2)),
            (0x01F0, b"SIMLOCK_SRC_9999"),
            (NV_BROWSER_ITEM, b"\x03"),
            (NV_REGION_ITEM, b"EU\x00\x00SKU9\x00\x00\x00\x00"),
            (0x0500, b"USER_PREFS_B\x00\x00\x00\x00"),
            (NV_BANDS3G_ITEM, struct.pack("<HH", 1, 2) + struct.pack("<HH", 2, 5)),
        ]
        src_blob = build_synthetic_fixnv(src_items)

        # Protected transplant preserves IMEI, SIMLock, browser, and RF cal items
        rep = nv_dst.transplant(src_blob, protect_identity=True)
        self.assertIn(NV_REGION_ITEM, rep["changed_items"])
        self.assertIn(0x0500, rep["changed_items"])
        self.assertNotIn(NV_IMEI1_ITEM, rep["changed_items"])
        self.assertNotIn(0x01F0, rep["changed_items"])
        self.assertNotIn(NV_CAL_ITEMS[0], rep["changed_items"])
        self.assertEqual(nv_dst.identity()["imei1"], self.imei1)
        self.assertEqual(nv_dst.get(0x01F0), b"SIMLOCK_DEST_123")
        self.assertEqual(nv_dst.cal_fingerprint(), (fp1, cnt1))

        # Cal transplant with protect_identity=False copies NV_CAL_ITEMS only
        rep_cal = nv_dst.transplant(src_blob, item_ids=NV_CAL_ITEMS, protect_identity=False)
        self.assertEqual(rep_cal["changed_items"], [NV_CAL_ITEMS[0], NV_CAL_ITEMS[1]])
        fp2, cnt2 = nv_dst.cal_fingerprint()
        self.assertEqual(cnt2, 2)
        self.assertNotEqual(fp2, fp1)

    def test_parse_phasecheck(self) -> None:
        pc_blob = build_synthetic_phasecheck_sp09(
            sn1="SN1_998877",
            sn2="SN2_112233",
            stations=[("CAL", "PASS"), ("FT", "FAIL"), ("FINAL", "NOT_TESTED")],
            last_fail="FT_RF_CHECK",
            embedded_imeis=[self.imei1, self.imei2],
        )
        parsed = parse_phasecheck(pc_blob)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["magic"], "SP09")
        self.assertEqual(parsed["sn1"], "SN1_998877")
        self.assertEqual(parsed["sn2"], "SN2_112233")
        self.assertEqual(parsed["station_num"], 3)
        self.assertEqual(parsed["last_fail"], "FT_RF_CHECK")
        self.assertEqual([s["status"] for s in parsed["stations"]], ["PASS", "FAIL", "NOT_TESTED"])
        self.assertIn("FAIL", parsed["summary"])
        self.assertIn(self.imei1, parsed["imeis"])
        self.assertIn(self.imei2, parsed["imeis"])

        self.assertFalse(parse_phasecheck(b"short")["valid"])
        self.assertFalse(parse_phasecheck(b"XXXX" + b"\x00" * 128)["valid"])

        # SP15 PhaseCheck layout
        sp15 = bytearray(600)
        sp15[0:4] = b"SP15"
        sp15[4:68] = b"SP15_SN1\x00".ljust(64, b"\x00")
        sp15[68:132] = b"SP15_SN2\x00".ljust(64, b"\x00")
        struct.pack_into("<I", sp15, 132, 2)
        sp15[136:152] = b"CAL\x00".ljust(16, b"\x00")
        sp15[152:168] = b"FT\x00".ljust(16, b"\x00")
        struct.pack_into("<II", sp15, 502, 0xFFFFFFFC, 0xFFFFFFFE)
        parsed_15 = parse_phasecheck(bytes(sp15))
        self.assertTrue(parsed_15["valid"])
        self.assertEqual(parsed_15["magic"], "SP15")
        self.assertEqual(parsed_15["sn1"], "SP15_SN1")
        self.assertEqual([s["status"] for s in parsed_15["stations"]], ["PASS", "FAIL"])


_ROMS_DIR = os.environ.get("NOKIA_TEST_ROMS_DIR", "").strip()


@unittest.skipUnless(_ROMS_DIR and os.path.isdir(_ROMS_DIR), "NOKIA_TEST_ROMS_DIR not set or unavailable")
class TestRealRomsPacAndNvIntegration(unittest.TestCase):
    """Optional integration tests executed only when NOKIA_TEST_ROMS_DIR is set."""

    def test_real_pacs_parse_and_rebuild_to_temp(self) -> None:
        pac_files = sorted(Path(_ROMS_DIR).rglob("*.pac"))
        if not pac_files:
            self.skipTest("No .pac files found in NOKIA_TEST_ROMS_DIR")

        tested = 0
        for pac_path in pac_files:
            with self.subTest(pac=pac_path.name):
                pac = Pac(pac_path, strict_crc=True)
                self.assertEqual(pac.crc_ok(), (True, True))
                nv_entry = pac.entry("NV")
                if nv_entry is None or not nv_entry["size"]:
                    continue
                tested += 1
                prof = pac.extract_boot_profile()
                self.assertIsNotNone(prof["fdl1"])
                self.assertIsNotNone(prof["fdl2"])

                nv = NvItems(pac.payload(nv_entry))
                menu = nv.read_menu()
                self.assertIn(menu["layout"], ("1-table", "2-table"))
                self.assertGreater(len(menu["ids"]), 0)

                if not pac.has_erase_du():
                    with tempfile.TemporaryDirectory() as tmpdir:
                        out_pac = Path(tmpdir) / "test_rebuilt.pac"
                        rebuilt = rebuild_pac(pac, {nv_entry["idx"]: nv.to_bytes()}, out_path=out_pac)
                        self.assertEqual(rebuilt.crc_ok(), (True, True))
        if tested == 0:
            self.skipTest("No full firmware .pac with NV found in NOKIA_TEST_ROMS_DIR")


if __name__ == "__main__":
    unittest.main()

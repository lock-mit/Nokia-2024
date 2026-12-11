"""Unit tests for bsl_transport and phone_ops using mocked serial and BSL sessions."""

from __future__ import annotations

import binascii
import json
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from nokia_toolkit import bsl_transport, phone_ops
from nokia_toolkit.bsl_transport import (
    BSL_CMD_CONNECT,
    BSL_CMD_END_DATA,
    BSL_CMD_ERASE_FLASH,
    BSL_CMD_EXEC_DATA,
    BSL_CMD_KEEP_CHARGE,
    BSL_CMD_MIDST_DATA,
    BSL_CMD_NORMAL_RESET,
    BSL_CMD_READ_FLASH,
    BSL_CMD_START_DATA,
    BSL_REP_ACK,
    BSL_REP_READ_FLASH,
    BSL_REP_VER,
    CHKSUM_CRC16,
    CHKSUM_FDL,
    NV_ADDR,
    NV_ERASE_SIZE,
    PHASECHECK_ADDR,
    RUNNV_ADDR,
    USERNV_ADDR,
    BslCancelled,
    BslSession,
    _fdl_checksum_wire,
    discover_fdl_profiles,
    find_sprd_ports,
    open_bsl_session,
    partitions_from_xml,
)
from nokia_toolkit.nv_engine import (
    NV_CAL_ITEMS,
    NV_IMEI1_ITEM,
    NV_IMEI2_ITEM,
    NV_REGION_ITEM,
    NvItems,
    imei_encode,
)
from nokia_toolkit.pac_core import Pac
from tests.test_pac_and_nv import (
    build_synthetic_fixnv,
    build_synthetic_pac,
    build_synthetic_phasecheck_sp09,
    make_dhtb_image,
    make_luhn_imei,
)


def _encode_hdlc_reply(cmd: int, data: bytes = b"", fdl_mode: bool = True) -> bytes:
    """Encode a device->host BSL reply frame with HDLC escaping."""
    body = struct.pack(">HH", cmd, len(data)) + data
    chk = _fdl_checksum_wire(body, tx=False) if fdl_mode else struct.pack(">H", binascii.crc_hqx(body, 0))
    pkt = body + chk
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


def _decode_hdlc_tx(frame: bytes) -> tuple[int, bytes]:
    """Extract (cmd, payload) from a single host->device HDLC frame."""
    inner = frame.strip(b"\x7E")
    pkt = bytearray()
    i = 0
    while i < len(inner):
        if inner[i] == 0x7D:
            pkt.append(inner[i + 1] ^ 0x20)
            i += 2
        else:
            pkt.append(inner[i])
            i += 1
    cmd, length = struct.unpack(">HH", pkt[:4])
    return cmd, bytes(pkt[4:4 + length])


class FakeSerialPort:
    """In-memory fake pyserial.Serial implementing scripted BSL command responses."""

    def __init__(self, handler: Any, *args: Any, **kwargs: Any) -> None:
        self.handler = handler
        self.is_open = True
        self.closed_count = 0
        self.rx_buf = bytearray()
        self.tx_log: list[bytes] = []

    @property
    def in_waiting(self) -> int:
        return len(self.rx_buf)

    def reset_input_buffer(self) -> None:
        self.rx_buf.clear()

    def reset_output_buffer(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_log.append(raw)
        resp = self.handler(raw)
        if resp:
            self.rx_buf.extend(resp)
        return len(raw)

    def read(self, size: int = 1) -> bytes:
        if not self.rx_buf:
            return b""
        take = min(size, len(self.rx_buf))
        chunk = bytes(self.rx_buf[:take])
        del self.rx_buf[:take]
        return chunk

    def close(self) -> None:
        if self.is_open:
            self.is_open = False
            self.closed_count += 1


class FakeBslSession:
    """High-level fake BslSession for testing phone_ops without real hardware."""

    def __init__(
        self,
        flash_map: dict[int, bytes],
        *,
        fail_addrs: dict[int, Exception] | None = None,
        cancel_after_reads: dict[int, threading.Event] | None = None,
    ) -> None:
        self.flash_map = dict(flash_map)
        self.fail_addrs = dict(fail_addrs or {})
        self.cancel_after_reads = dict(cancel_after_reads or {})
        self.read_calls: list[tuple[int, int]] = []
        self.write_calls: list[tuple[int, bytes]] = []
        self.erase_calls: list[tuple[int, int]] = []
        self.reset_called = False
        self.closed = False

    def __enter__(self) -> "FakeBslSession":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self.closed = True

    def read_flash(
        self,
        addr: int,
        total_size: int,
        step: int = 4096,
        progress_cb: Any = None,
        retries: int = 2,
        allow_short: bool = False,
    ) -> bytes:
        self.read_calls.append((addr, total_size))
        if addr in self.fail_addrs:
            raise self.fail_addrs[addr]
        data = self.flash_map.get(addr, b"")
        out = data[:total_size]
        if not allow_short and len(out) != total_size:
            raise RuntimeError(f"Short read at 0x{addr:08X}: {len(out)} != {total_size}")
        if progress_cb and out:
            progress_cb(len(out), total_size)
        if addr in self.cancel_after_reads:
            self.cancel_after_reads[addr].set()
        return out

    def write_flash(
        self,
        addr: int,
        data: bytes,
        step: int = 2112,
        progress_cb: Any = None,
        label: str = "",
    ) -> None:
        self.write_calls.append((addr, bytes(data)))
        self.flash_map[addr] = bytes(data)
        if progress_cb:
            progress_cb(len(data), len(data))

    def erase_flash(self, addr: int, size: int, label: str = "") -> None:
        self.erase_calls.append((addr, size))

    def normal_reset(self) -> None:
        self.reset_called = True


class TestBslTransport(unittest.TestCase):
    """Tests for FDL profile discovery, BslSession HDLC framing, retries, cancellation, and XML map."""

    def test_discover_fdl_profiles_pac_and_dedup(self) -> None:
        fdl1_a = b"FDL1_IMAGE_A" * 8
        fdl2_a = b"FDL2_IMAGE_A" * 8
        fdl1_b = b"FDL1_IMAGE_B" * 8
        fdl2_b = b"FDL2_IMAGE_B" * 8
        xml_a = (
            b"<BMAConfig><ProductList><Product name='TEST_PROD'/></ProductList>"
            b"<SchemeList><Scheme>"
            b"<File><ID>FDL</ID><Type>FDL</Type><Block><Base>0x6200</Base></Block></File>"
            b"<File><ID>NV</ID><Type>NV</Type><Block><Base>0x90000001</Base><Size>0xB0000</Size></Block></File>"
            b"<File><ID>Custom</ID><Type>CODE</Type><Block><Base>0x80009999</Base><Size>0x20000</Size></Block></File>"
            b"</Scheme></SchemeList></BMAConfig>"
        )
        pac_bytes = build_synthetic_pac([
            {"fid": "FDL", "fname": "fdl1.bin", "data": fdl1_a},
            {"fid": "FDL2", "fname": "fdl2.bin", "data": fdl2_a},
            {"fid": "", "fname": "UMS9117.xml", "data": xml_a},
        ])
        pac = Pac(pac_bytes, strict_crc=True)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Duplicate of PAC profile at depth 1 (case-insensitive names)
            dup_dir = root / "dup_profile"
            dup_dir.mkdir()
            (dup_dir / "FDL1.BIN").write_bytes(fdl1_a)
            (dup_dir / "fdl2.bin").write_bytes(fdl2_a)

            # Distinct profile at depth 2 with XML
            alt_dir = root / "sub" / "alt_profile"
            alt_dir.mkdir(parents=True)
            (alt_dir / "fdl1.bin").write_bytes(fdl1_b)
            (alt_dir / "fdl2.bin").write_bytes(fdl2_b)
            (alt_dir / "ums9117.xml").write_bytes(xml_a)

            # Depth 3 profile must be ignored (max_depth=2)
            deep_dir = root / "a" / "b" / "c"
            deep_dir.mkdir(parents=True)
            (deep_dir / "fdl1.bin").write_bytes(b"DEEP1" * 4)
            (deep_dir / "fdl2.bin").write_bytes(b"DEEP2" * 4)

            profiles = discover_fdl_profiles(search_dirs=[str(root)], loaded_pac=pac)
            self.assertEqual(len(profiles), 2)
            self.assertEqual(profiles[0]["source"], "pac")
            self.assertEqual(profiles[0]["fdl1_bytes"], fdl1_a)
            self.assertEqual(profiles[1]["source"], "dir")
            self.assertEqual(profiles[1]["fdl1_bytes"], fdl1_b)
            self.assertEqual(profiles[1]["xml_bytes"], xml_a)

        xml_parts = partitions_from_xml(xml_a)
        names = [p[0] for p in xml_parts]
        self.assertNotIn("FDL", names)
        self.assertIn("nv", names)
        self.assertIn("Custom", names)

    def test_bsl_session_context_manager_closes_on_exception(self) -> None:
        fake_ser = FakeSerialPort(lambda _: b"")
        with self.assertRaises(RuntimeError):
            with BslSession("COM99", log_cb=lambda _: None) as sess:
                sess.serial = fake_ser
                raise RuntimeError("boom")
        self.assertIsNone(sess.serial)
        self.assertFalse(fake_ser.is_open)
        self.assertEqual(fake_ser.closed_count, 1)

    def test_bsl_framing_and_cancel_event(self) -> None:
        cancel = threading.Event()
        sess = BslSession("COM5", cancel_event=cancel, log_cb=lambda _: None)

        # Verify HDLC escaping of 0x7E and 0x7D bytes inside payload
        payload_with_specials = b"\x7E\x7D\x00\x7E"
        for mode in (CHKSUM_CRC16, CHKSUM_FDL):
            sess.checksum_mode = mode
            frame = sess.encode_frame(BSL_CMD_MIDST_DATA, payload_with_specials)
            self.assertTrue(frame.startswith(b"\x7E") and frame.endswith(b"\x7E"))
            self.assertNotIn(b"\x7E", frame[1:-1])
            # For CRC16 mode tx==rx checksum; for FDL mode check wire reply framing via _encode_hdlc_reply
            if mode == CHKSUM_CRC16:
                cmd, dec = sess.decode_payload(frame[1:-1])
                self.assertEqual((cmd, dec), (BSL_CMD_MIDST_DATA, payload_with_specials))
            else:
                rx_frame = _encode_hdlc_reply(BSL_REP_READ_FLASH, payload_with_specials, fdl_mode=True)
                cmd, dec = sess.decode_payload(rx_frame[1:-1])
                self.assertEqual((cmd, dec), (BSL_REP_READ_FLASH, payload_with_specials))

        # Cancellation raises BslCancelled across session operations
        cancel.set()
        sess.serial = FakeSerialPort(lambda _: b"")
        with self.assertRaises(BslCancelled):
            sess.send_command(BSL_CMD_CONNECT)
        with self.assertRaises(BslCancelled):
            sess.read_response(0.1)
        with self.assertRaises(BslCancelled):
            sess.connect_stage()
        with self.assertRaises(BslCancelled):
            sess.load_fdl(b"FDL", 0x6200, 64)
        with self.assertRaises(BslCancelled):
            sess.read_flash(NV_ADDR, 64)
        with self.assertRaises(BslCancelled):
            sess.write_flash(NV_ADDR, b"DATA")
        with self.assertRaises(BslCancelled):
            sess.erase_flash(RUNNV_ADDR, NV_ERASE_SIZE)
        with self.assertRaises(BslCancelled):
            open_bsl_session(b"FDL1", b"FDL2", cancel_event=cancel, log_cb=lambda _: None)

    def test_read_flash_retries_and_truncation_errors(self) -> None:
        # Payload containing 0x7E and 0x7D to test HDLC roundtrip during read_flash
        full_data = bytes((i * 17) & 0xFF for i in range(64))
        read_attempts: dict[int, int] = {}

        def handler(raw_tx: bytes) -> bytes:
            cmd, payload = _decode_hdlc_tx(raw_tx)
            if cmd == BSL_CMD_READ_FLASH:
                _addr, want, offset = struct.unpack(">III", payload)
                cnt = read_attempts.get(offset, 0)
                read_attempts[offset] = cnt + 1
                if offset == 0 and cnt == 0:
                    # First attempt returns short/truncated chunk -> must trigger retry
                    return _encode_hdlc_reply(BSL_REP_READ_FLASH, full_data[0:8], fdl_mode=True)
                return _encode_hdlc_reply(BSL_REP_READ_FLASH, full_data[offset:offset + want], fdl_mode=True)
            return _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=True)

        sess = BslSession("COM5", log_cb=lambda _: None)
        sess.checksum_mode = CHKSUM_FDL
        sess.serial = FakeSerialPort(handler)
        got = sess.read_flash(NV_ADDR, len(full_data), step=32, retries=2)
        self.assertEqual(got, full_data)
        self.assertEqual(read_attempts[0], 2)

        # Truncation when allow_short=False raises RuntimeError after exhausting retries
        sess_trunc = BslSession("COM5", log_cb=lambda _: None)
        sess_trunc.checksum_mode = CHKSUM_FDL
        sess_trunc.serial = FakeSerialPort(
            lambda _: _encode_hdlc_reply(BSL_REP_READ_FLASH, b"SHORT", fdl_mode=True)
        )
        with mock.patch.object(sess_trunc, "_sleep", return_value=None):
            with self.assertRaises(RuntimeError):
                sess_trunc.read_flash(NV_ADDR, 64, step=64, retries=1, allow_short=False)

        # allow_short=True returns short chunk cleanly
        sess_short_ok = BslSession("COM5", log_cb=lambda _: None)
        sess_short_ok.checksum_mode = CHKSUM_FDL
        sess_short_ok.serial = FakeSerialPort(
            lambda _: _encode_hdlc_reply(BSL_REP_READ_FLASH, b"SHORT_EOF", fdl_mode=True)
        )
        with mock.patch.object(sess_short_ok, "_sleep", return_value=None):
            short_res = sess_short_ok.read_flash(PHASECHECK_ADDR, 64, step=64, retries=1, allow_short=True)
        self.assertEqual(short_res, b"SHORT_EOF")

    def test_open_bsl_session_full_handshake_and_cleanup_on_failure(self) -> None:
        created_ports: list[FakeSerialPort] = []

        def fake_serial_factory(*args: Any, **kwargs: Any) -> FakeSerialPort:
            stage_fdl = {"mode": False}

            def handler(raw_tx: bytes) -> bytes:
                if raw_tx == b"\x7E\x7E\x7E\x7E":
                    return _encode_hdlc_reply(BSL_REP_VER, b"SPRD3", fdl_mode=stage_fdl["mode"])
                cmd, _ = _decode_hdlc_tx(raw_tx)
                if cmd == BSL_CMD_EXEC_DATA and not stage_fdl["mode"]:
                    resp = _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=False)
                    stage_fdl["mode"] = True
                    return resp
                return _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=stage_fdl["mode"])

            # Preserve stage_fdl across reopen when port index >= 1
            is_reopen = len(created_ports) >= 1
            port = FakeSerialPort(handler)
            if is_reopen:
                def fdl_handler(raw_tx: bytes) -> bytes:
                    if raw_tx == b"\x7E\x7E\x7E\x7E":
                        return _encode_hdlc_reply(BSL_REP_VER, b"FDL1", fdl_mode=True)
                    return _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=True)
                port.handler = fdl_handler
            created_ports.append(port)
            return port

        fake_port_info = SimpleNamespace(device="COM12", description="SPRD U2S Diag", hwid="USB\\VID_1782&PID_4D00", vid=0x1782, pid=0x4D00)
        fake_serial_mod = SimpleNamespace(
            Serial=fake_serial_factory,
            SerialException=OSError,
            tools=SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: [fake_port_info])),
        )

        with mock.patch.object(bsl_transport, "serial", fake_serial_mod):
            with mock.patch("time.sleep", return_value=None):
                ports = find_sprd_ports()
                self.assertEqual(len(ports), 1)
                self.assertEqual(ports[0]["device"], "COM12")

                sess = open_bsl_session(b"FDL1_BIN" * 10, b"FDL2_BIN" * 10, log_cb=lambda _: None)
                self.assertEqual(sess.checksum_mode, CHKSUM_FDL)
                self.assertIsNotNone(sess.serial)
                sess.close()
                self.assertTrue(all(not p.is_open for p in created_ports))

        # Failure mid-handshake closes serial port cleanly
        fail_ports: list[FakeSerialPort] = []

        def fail_serial_factory(*args: Any, **kwargs: Any) -> FakeSerialPort:
            p = FakeSerialPort(lambda _: _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=False))
            # Make START_DATA fail for FDL1
            def fail_handler(raw_tx: bytes) -> bytes:
                if raw_tx == b"\x7E\x7E\x7E\x7E":
                    return _encode_hdlc_reply(BSL_REP_VER, b"SPRD3", fdl_mode=False)
                cmd, _ = _decode_hdlc_tx(raw_tx)
                if cmd == BSL_CMD_START_DATA:
                    return b""
                return _encode_hdlc_reply(BSL_REP_ACK, b"", fdl_mode=False)
            p.handler = fail_handler
            fail_ports.append(p)
            return p

        fail_serial_mod = SimpleNamespace(
            Serial=fail_serial_factory,
            SerialException=OSError,
            tools=SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: [fake_port_info])),
        )
        with mock.patch.object(bsl_transport, "serial", fail_serial_mod):
            with mock.patch("time.sleep", return_value=None):
                with mock.patch.object(BslSession, "read_response", return_value=(None, None)):
                    with self.assertRaises(RuntimeError):
                        open_bsl_session(b"FDL1_BIN", b"FDL2_BIN", log_cb=lambda _: None)
        self.assertTrue(all(not p.is_open for p in fail_ports))


class TestPhoneOps(unittest.TestCase):
    """Tests for op_backup, op_diagnose, op_restore_nv, op_reset_nv_cache, op_recover_imei, and op_extract_rom."""

    def setUp(self) -> None:
        self.imei1 = make_luhn_imei("35234567890123")
        self.imei2 = make_luhn_imei("86234567890123")
        self.imei_b1 = make_luhn_imei("35987654321098")
        self.imei_b2 = make_luhn_imei("86987654321098")

        self.nv_size = 1024
        self.nv_a = build_synthetic_fixnv(
            [
                (NV_CAL_ITEMS[0], b"\x11\x22\x33\x44"),
                (NV_IMEI1_ITEM, imei_encode(self.imei1)),
                (NV_IMEI2_ITEM, imei_encode(self.imei2)),
                (NV_REGION_ITEM, b"LA\x00\x00SKU1\x00\x00\x00\x00"),
                (0x0500, b"PREF_A\x00\x00"),
            ],
            total_size=self.nv_size,
        )
        self.nv_b = build_synthetic_fixnv(
            [
                (NV_CAL_ITEMS[0], b"\xAA\xBB\xCC\xDD"),
                (NV_IMEI1_ITEM, imei_encode(self.imei_b1)),
                (NV_IMEI2_ITEM, imei_encode(self.imei_b2)),
                (NV_REGION_ITEM, b"EU\x00\x00SKU9\x00\x00\x00\x00"),
                (0x0500, b"PREF_B\x00\x00"),
            ],
            total_size=self.nv_size,
        )
        self.phasecheck = build_synthetic_phasecheck_sp09(
            sn1="SN_UNIT_1",
            stations=[("CAL", "PASS"), ("FT", "PASS")],
            embedded_imeis=[self.imei1],
        )
        self.boot0_valid = make_dhtb_image(b"BOOT0_DATA" * 8, sig_size=64)
        self.boot1_corrupt = make_dhtb_image(b"BOOT1_DATA" * 8, sig_size=64)[:-10]

    def test_op_backup_with_incomplete_runnv_warning(self) -> None:
        incomplete_runnv = b"VNTS" + b"\x01\x02\x03\x04" * 30  # < nv_size
        session = FakeBslSession({
            NV_ADDR: self.nv_a,
            RUNNV_ADDR: incomplete_runnv,
            PHASECHECK_ADDR: self.phasecheck,
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=session):
                rep = phone_ops.op_backup(
                    b"FDL1", b"FDL2", tmpdir, nv_size=self.nv_size, log_cb=lambda _: None
                )
            self.assertTrue(Path(rep["nv_path"]).is_file())
            self.assertTrue(Path(rep["runnv_path"]).is_file())
            self.assertTrue(Path(rep["phasecheck_path"]).is_file())
            self.assertTrue(rep["phasecheck"]["valid"])
            self.assertTrue(any("incomplete" in w.lower() for w in rep["warnings"]))
            self.assertTrue(session.reset_called)
            self.assertTrue(session.closed)

    def test_op_diagnose_cal_fingerprint_comparison(self) -> None:
        # Create a second NV with SAME cal_fingerprint but different IMEI
        nv_same_cal_diff_imei = bytearray(self.nv_a)
        nv_obj = NvItems(nv_same_cal_diff_imei)
        nv_obj.patch_imeis(self.imei_b1, self.imei_b2)

        session = FakeBslSession({
            NV_ADDR: self.nv_a,
            PHASECHECK_ADDR: self.phasecheck,
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            ref_dir = Path(tmpdir) / "refs"
            out_dir = Path(tmpdir) / "diag"
            ref_dir.mkdir()
            (ref_dir / "same_cal_same_imei.bin").write_bytes(self.nv_a)
            (ref_dir / "same_cal_diff_imei.bin").write_bytes(nv_obj.to_bytes())
            (ref_dir / "diff_cal.bin").write_bytes(self.nv_b)
            (ref_dir / "runnv.bin").write_bytes(b"VNTS" + b"\x00" * (self.nv_size - 4))

            with mock.patch.object(phone_ops, "open_bsl_session", return_value=session):
                rep = phone_ops.op_diagnose(
                    b"FDL1", b"FDL2", str(out_dir),
                    reference_dirs=[str(ref_dir)],
                    nv_size=self.nv_size,
                    log_cb=lambda _: None,
                )
            self.assertTrue(Path(rep["snapshot_path"]).is_file())
            self.assertTrue(rep["phasecheck"]["valid"])
            by_name = {m["filename"]: m for m in rep["cal_matches"]}
            self.assertIn("same_cal_same_imei.bin", by_name)
            self.assertTrue(by_name["same_cal_same_imei.bin"]["same_imei"])
            self.assertIn("same_cal_diff_imei.bin", by_name)
            self.assertFalse(by_name["same_cal_diff_imei.bin"]["same_imei"])
            self.assertNotIn("diff_cal.bin", by_name)
            self.assertNotIn("runnv.bin", by_name)

    def test_op_restore_nv_modes_vnts_rejection_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vnts_path = Path(tmpdir) / "runnv.bin"
            vnts_path.write_bytes(b"VNTS" + b"\x00" * (self.nv_size - 4))
            ref_path = Path(tmpdir) / "ref_nv.bin"
            ref_path.write_bytes(self.nv_b)

            # Rejects VNTS RunNV
            with self.assertRaises(ValueError):
                phone_ops.op_restore_nv(
                    b"FDL1", b"FDL2", str(vnts_path), "cal", tmpdir, nv_size=self.nv_size, log_cb=lambda _: None
                )

            # Dry-run creates safety backup but never writes/erases flash
            sess_dry = FakeBslSession({NV_ADDR: self.nv_a})
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_dry):
                rep_dry = phone_ops.op_restore_nv(
                    b"FDL1", b"FDL2", str(ref_path), "region", tmpdir,
                    dry_run=True, nv_size=self.nv_size, log_cb=lambda _: None,
                )
            self.assertFalse(rep_dry["written"])
            self.assertTrue(rep_dry["dry_run"])
            self.assertGreater(rep_dry["changed_bytes"], 0)
            self.assertEqual(sess_dry.write_calls, [])
            self.assertEqual(sess_dry.erase_calls, [])
            self.assertTrue(Path(rep_dry["safety_backup"]).is_file())

            # Cal restore with erase_run=True, erase_user=True
            sess_cal = FakeBslSession({NV_ADDR: self.nv_a})
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_cal):
                rep_cal = phone_ops.op_restore_nv(
                    b"FDL1", b"FDL2", str(ref_path), "cal", tmpdir,
                    erase_run=True, erase_user=True, dry_run=False,
                    nv_size=self.nv_size, log_cb=lambda _: None,
                )
            self.assertTrue(rep_cal["written"])
            self.assertTrue(rep_cal["erased_run"])
            self.assertTrue(rep_cal["erased_user"])
            self.assertEqual(len(sess_cal.write_calls), 1)
            self.assertEqual(sess_cal.write_calls[0][0], NV_ADDR)
            self.assertEqual(sess_cal.erase_calls, [(RUNNV_ADDR, NV_ERASE_SIZE), (USERNV_ADDR, NV_ERASE_SIZE)])
            written_nv = NvItems(sess_cal.write_calls[0][1])
            self.assertEqual(written_nv.identity()["imei1"], self.imei1)
            self.assertEqual(written_nv.get(NV_CAL_ITEMS[0]), b"\xAA\xBB\xCC\xDD")

    def test_op_reset_nv_cache_and_op_recover_imei(self) -> None:
        with self.assertRaises(ValueError):
            phone_ops.op_reset_nv_cache(b"FDL1", b"FDL2", erase_run=False, erase_user=False)

        sess_reset = FakeBslSession({})
        with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_reset):
            rep_rst = phone_ops.op_reset_nv_cache(
                b"FDL1", b"FDL2", erase_run=True, erase_user=True, log_cb=lambda _: None
            )
        self.assertTrue(rep_rst["erased_run"])
        self.assertTrue(rep_rst["erased_user"])
        self.assertEqual(sess_reset.write_calls, [])
        self.assertEqual(sess_reset.erase_calls, [(RUNNV_ADDR, NV_ERASE_SIZE), (USERNV_ADDR, NV_ERASE_SIZE)])

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_imei = self.imei_b1[:-1] + str((int(self.imei_b1[-1]) + 1) % 10)
            with self.assertRaises(ValueError):
                phone_ops.op_recover_imei(b"FDL1", b"FDL2", bad_imei, self.imei_b2, tmpdir)
            with self.assertRaises(ValueError):
                phone_ops.op_recover_imei(b"FDL1", b"FDL2", self.imei_b1, self.imei_b1, tmpdir)

            sess_imei = FakeBslSession({NV_ADDR: self.nv_a})
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_imei):
                rep_imei = phone_ops.op_recover_imei(
                    b"FDL1", b"FDL2", self.imei_b1, self.imei_b2, tmpdir,
                    erase_run=True, erase_user=False, dry_run=False,
                    nv_size=self.nv_size, log_cb=lambda _: None,
                )
            self.assertTrue(rep_imei["written"])
            self.assertEqual(rep_imei["old_imei1"], self.imei1)
            self.assertEqual(rep_imei["imei1"], self.imei_b1)
            self.assertEqual(rep_imei["imei2"], self.imei_b2)
            self.assertEqual(sess_imei.erase_calls, [(RUNNV_ADDR, NV_ERASE_SIZE)])
            flashed_nv = NvItems(sess_imei.write_calls[0][1])
            self.assertEqual(flashed_nv.identity()["imei1"], self.imei_b1)
            self.assertEqual(flashed_nv.identity()["imei2"], self.imei_b2)

    def test_op_extract_rom_cross_phone_guard_and_finally_dhtb(self) -> None:
        xml_map = (
            b"<BMAConfig><SchemeList><Scheme>"
            b"<File><ID>nv</ID><Type>NV</Type><Block><Base>0x90000001</Base><Size>0x400</Size></Block></File>"
            b"<File><ID>boot0</ID><Type>CODE</Type><Block><Base>0x80000001</Base><Size>0x400000</Size></Block></File>"
            b"<File><ID>boot1</ID><Type>CODE</Type><Block><Base>0x80000002</Base><Size>0x400000</Size></Block></File>"
            b"<File><ID>EXEC_KERNEL_IMAGE</ID><Type>CODE</Type><Block><Base>0x80000003</Base><Size>0x1000</Size></Block></File>"
            b"</Scheme></SchemeList></BMAConfig>"
        )

        # 1) Cross-phone IMEI check MUST run EVEN when resume_dir/nv.bin already exists!
        with tempfile.TemporaryDirectory() as tmpdir:
            out_root = Path(tmpdir) / "out"
            resume_dir = Path(tmpdir) / "resume_phone_a"
            resume_dir.mkdir(parents=True)
            (resume_dir / "nv.bin").write_bytes(self.nv_a)
            (resume_dir / "boot0.bin").write_bytes(self.boot0_valid)
            (resume_dir / "manifest.json").write_text(
                json.dumps({
                    "imei": self.imei1,
                    "cal_fingerprint": NvItems(self.nv_a).cal_fingerprint()[0],
                    "partitions": [{"name": "boot0", "status": "read"}],
                }),
                encoding="utf-8",
            )

            # Live connected device is Phone B (IMEI_B1 != IMEI_A1)
            sess_phone_b = FakeBslSession({
                NV_ADDR: self.nv_b,
                0x80000001: self.boot0_valid,
                0x80000002: self.boot1_corrupt,
                0x80000003: b"KERNEL_BYTES" * 8,
            })
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_phone_b):
                rep_mismatch = phone_ops.op_extract_rom(
                    b"FDL1", b"FDL2", str(out_root),
                    resume_dir=str(resume_dir),
                    xml_bytes=xml_map,
                    nv_size=self.nv_size,
                    log_cb=lambda _: None,
                )
            # Live NV MUST be the very first read
            self.assertEqual(sess_phone_b.read_calls[0], (NV_ADDR, self.nv_size))
            self.assertTrue(rep_mismatch["device_mismatch"])
            self.assertFalse(rep_mismatch["resumed"])
            self.assertNotEqual(Path(rep_mismatch["out_dir"]).resolve(), resume_dir.resolve())
            self.assertEqual(rep_mismatch["imei"], self.imei_b1)
            # Original resume_dir/nv.bin must remain Phone A's NV
            self.assertEqual((resume_dir / "nv.bin").read_bytes(), self.nv_a)
            # DHTB verify results present
            self.assertTrue(rep_mismatch["dhtb"]["boot0"]["valid"])
            self.assertFalse(rep_mismatch["dhtb"]["boot1"]["valid"])

        # 2) Same-device resume skips already-present boot0.bin
        with tempfile.TemporaryDirectory() as tmpdir:
            out_root = Path(tmpdir) / "out"
            resume_dir = Path(tmpdir) / "resume_same"
            resume_dir.mkdir(parents=True)
            (resume_dir / "nv.bin").write_bytes(self.nv_a)
            (resume_dir / "boot0.bin").write_bytes(self.boot0_valid)
            (resume_dir / "manifest.json").write_text(
                json.dumps({
                    "imei": self.imei1,
                    "cal_fingerprint": NvItems(self.nv_a).cal_fingerprint()[0],
                    "partitions": [{"name": "boot0", "status": "read"}],
                }),
                encoding="utf-8",
            )
            sess_same = FakeBslSession({
                NV_ADDR: self.nv_a,
                0x80000001: self.boot0_valid,
                0x80000002: self.boot0_valid,
                0x80000003: b"KERNEL_BYTES" * 8,
            })
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_same):
                rep_same = phone_ops.op_extract_rom(
                    b"FDL1", b"FDL2", str(out_root),
                    resume_dir=str(resume_dir),
                    xml_bytes=xml_map,
                    nv_size=self.nv_size,
                    log_cb=lambda _: None,
                )
            self.assertTrue(rep_same["resumed"])
            self.assertFalse(rep_same["device_mismatch"])
            self.assertEqual(Path(rep_same["out_dir"]).resolve(), resume_dir.resolve())
            read_addrs = [addr for addr, _ in sess_same.read_calls]
            self.assertEqual(read_addrs[0], NV_ADDR)
            self.assertNotIn(0x80000001, read_addrs)
            self.assertIn(0x80000002, read_addrs)

        # 3) Cancellation mid-extraction STILL runs finally: DHTB verify on downloaded files!
        with tempfile.TemporaryDirectory() as tmpdir:
            out_root = Path(tmpdir) / "out"
            cancel = threading.Event()
            sess_cancel = FakeBslSession(
                {
                    NV_ADDR: self.nv_a,
                    0x80000001: self.boot0_valid,
                    0x80000002: self.boot1_corrupt,
                    0x80000003: b"KERNEL_BYTES" * 8,
                },
                cancel_after_reads={0x80000002: cancel},
            )
            with mock.patch.object(phone_ops, "open_bsl_session", return_value=sess_cancel):
                with self.assertRaises(BslCancelled):
                    phone_ops.op_extract_rom(
                        b"FDL1", b"FDL2", str(out_root),
                        xml_bytes=xml_map,
                        nv_size=self.nv_size,
                        cancel_event=cancel,
                        log_cb=lambda _: None,
                    )
            extract_dirs = list(out_root.glob("EXTRACT_*"))
            self.assertEqual(len(extract_dirs), 1)
            manifest = json.loads((extract_dirs[0] / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("dhtb", manifest)
            self.assertTrue(manifest["dhtb"]["boot0"]["valid"])
            self.assertFalse(manifest["dhtb"]["boot1"]["valid"])


if __name__ == "__main__":
    unittest.main()

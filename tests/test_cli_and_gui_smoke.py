"""Smoke and integration tests for main.py dispatch, cli.py subcommands, and headless Tkinter GUI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

import main as app_main
from nokia_toolkit import bsl_transport, cli, gui
from nokia_toolkit.i18n import STRINGS
from nokia_toolkit.mmi_engine import lang_entries, logo_decode, logo_selftest, logo_tail, rgb_to_565, t9_blocks
from nokia_toolkit.nv_engine import NV_BROWSER_ITEM, NV_IMEI1_ITEM, NV_MENU_ITEM, NvItems, imei_encode
from nokia_toolkit.pac_core import Pac
from tests.test_mmi_and_logo import build_synthetic_sres
from tests.test_pac_and_nv import (
    build_synthetic_fixnv,
    build_synthetic_pac,
    make_dhtb_image,
    make_luhn_imei,
    pack_menu_payload,
)


def _make_smoke_fixtures(base_dir: Path) -> dict[str, Path]:
    """Build synthetic stock PAC, T9 source PAC, EraseDU PAC, and PNG logo inside base_dir."""
    from PIL import Image

    c_red = rgb_to_565(255, 0, 0)
    c_blue = rgb_to_565(0, 0, 255)
    logo_slot0 = [[c_red if y < 20 else c_blue for _ in range(20)] for y in range(40)]
    logo_slot1 = [[c_blue if x < 10 else c_red for x in range(20)] for _ in range(40)]

    dst_mmi = build_synthetic_sres(
        include_anchors=True,
        logos_rows=[logo_slot0, logo_slot1],
        lang_slots=[(1, "English"), (0, ""), (2, "Hebrew"), (3, "Spanish")],
        t9_specs=[
            (0x09, "abc def", 480, 128),
            (0x0A, "áéíóúñ", 520, 144),
            (0x0D, "אבגדהו", 1160, 200),
        ],
    )
    src_t9_mmi = build_synthetic_sres(
        include_anchors=False,
        t9_specs=[
            (0x18, "абвгде", 460, 100),
            (0x0C, "abcçêœ", 1040, 200),
        ],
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
    fdl1 = b"FDL1_SMOKE_BIN" * 8
    fdl2 = b"FDL2_SMOKE_BIN" * 8
    boot0 = make_dhtb_image(b"BOOT0_SMOKE" * 8, sig_size=64)
    kernel = make_dhtb_image(b"KERNEL_SMOKE" * 12, sig_size=64)
    xml_bytes = (
        b"<BMAConfig><ProductList><Product name='UMS9117_SMOKE'/></ProductList>"
        b"<SchemeList><Scheme>"
        b"<File><ID>FDL</ID><Type>FDL</Type><Block><Base>0x6200</Base><Size>0x1000</Size></Block></File>"
        b"<File><ID>NV</ID><Type>NV</Type><Block><Base>0x90000001</Base><Size>0x400</Size></Block></File>"
        b"</Scheme></SchemeList></BMAConfig>\x00\x00"
    )

    stock_specs = [
        {"fid": "FDL", "fname": "fdl1.bin", "data": fdl1},
        {"fid": "FDL2", "fname": "fdl2.bin", "data": fdl2},
        {"fid": "boot0", "fname": "boot0.bin", "data": boot0},
        {"fid": "EXEC_KERNEL_IMAGE", "fname": "kernel.bin", "data": kernel},
        {"fid": "NV", "fname": "nvitem.bin", "data": nv_bytes},
        {"fid": "MMIRes", "fname": "mmi_res.bin", "data": dst_mmi},
        {"fid": "", "fname": "UMS9117.xml", "data": xml_bytes},
    ]

    stock_pac = base_dir / "stock_smoke.pac"
    stock_pac.write_bytes(build_synthetic_pac(stock_specs, product="UMS9117_SMOKE"))

    t9_src_pac = base_dir / "t9_src_smoke.pac"
    t9_src_pac.write_bytes(
        build_synthetic_pac([{"fid": "MMIRes", "fname": "mmi_res.bin", "data": src_t9_mmi}])
    )

    erasedu_pac = base_dir / "erasedu_smoke.pac"
    erasedu_pac.write_bytes(
        build_synthetic_pac(stock_specs + [{"fid": "EraseDU", "fname": "", "data": b""}])
    )

    raw_mmi = base_dir / "raw_mmi.bin"
    raw_mmi.write_bytes(dst_mmi)

    logo_png = base_dir / "custom_logo.png"
    Image.new("RGB", (20, 40), (12, 180, 90)).save(logo_png)

    return {
        "stock_pac": stock_pac,
        "t9_src_pac": t9_src_pac,
        "erasedu_pac": erasedu_pac,
        "raw_mmi": raw_mmi,
        "logo_png": logo_png,
    }


def _run_main_captured(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = app_main.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _run_cli_captured(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestMainDispatch(unittest.TestCase):
    """Tests for main.py routing between GUI launch and CLI subcommands."""

    def test_gui_dispatch_with_and_without_lang_and_pac(self) -> None:
        with mock.patch("nokia_toolkit.gui.launch_gui", return_value=0) as m_gui:
            rc = app_main.main([])
            self.assertEqual(rc, 0)
            m_gui.assert_called_once_with(initial_pac=None)

        with mock.patch("nokia_toolkit.gui.launch_gui", return_value=0) as m_gui:
            rc = app_main.main(["--lang", "he"])
            self.assertEqual(rc, 0)
            m_gui.assert_called_once_with(initial_pac=None, lang="he")

        with mock.patch("nokia_toolkit.gui.launch_gui", return_value=0) as m_gui:
            rc = app_main.main(["--lang=es", "sample_fw.pac"])
            self.assertEqual(rc, 0)
            m_gui.assert_called_once_with(initial_pac="sample_fw.pac", lang="es")

    def test_help_and_subcommand_routing_across_languages(self) -> None:
        for lang in ("he", "en", "es"):
            with self.subTest(lang=lang):
                rc, stdout, stderr = _run_main_captured(["--lang", lang, "--help"])
                self.assertEqual(rc, 0, msg=stderr)
                norm_out = " ".join(stdout.split())
                self.assertIn(" ".join(STRINGS[lang]["cli_desc"].split()), norm_out)
                self.assertIn("build", stdout)
                self.assertIn("phone-ports", stdout)

        rc_ver, out_ver, _ = _run_main_captured(["--version"])
        self.assertEqual(rc_ver, 0)
        self.assertIn("nokia-customizer", out_ver)

        # Invalid or incomplete --lang falls through to CLI parser error
        rc_missing, _, _ = _run_main_captured(["--lang"])
        self.assertNotEqual(rc_missing, 0)
        rc_bad, _, _ = _run_main_captured(["--lang", "fr", "info"])
        self.assertNotEqual(rc_bad, 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            fx = _make_smoke_fixtures(Path(tmpdir))
            rc_info, out_info, err_info = _run_main_captured(
                ["--lang", "en", "info", "--pac", str(fx["stock_pac"])]
            )
            self.assertEqual(rc_info, 0, msg=err_info)
            self.assertIn("UMS9117_SMOKE", out_info)
            self.assertIn("MMIRes Summary", out_info)


class TestCliSubcommands(unittest.TestCase):
    """Tests covering all offline/device-discovery CLI subcommands on synthetic PACs."""

    def test_all_cli_subcommands_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            fx = _make_smoke_fixtures(base)
            stock_pac = fx["stock_pac"]
            t9_src_pac = fx["t9_src_pac"]
            erasedu_pac = fx["erasedu_pac"]
            raw_mmi = fx["raw_mmi"]
            logo_png = fx["logo_png"]

            # 1. info
            rc, out, err = _run_cli_captured(["info", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("UMS9117_SMOKE", out)
            self.assertIn("FDL1=YES, FDL2=YES", out)
            self.assertIn("NV Summary", out)
            self.assertIn("MMIRes Summary", out)

            rc_ed, out_ed, _ = _run_cli_captured(["info", "--pac", str(erasedu_pac)])
            self.assertEqual(rc_ed, 0)
            self.assertIn("EraseDU", out_ed)

            # 2. menu-show
            rc, out, err = _run_cli_captured(["menu-show", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("2-table", out)
            self.assertIn("0x01", out)
            self.assertIn("0x0C", out)

            # 3. sites
            rc, out, err = _run_cli_captured(["sites", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Valid sres header : True", out)
            self.assertIn("Block Readiness", out)

            # 4. build (blocks + kosher-preset + lang-rename + t9-swap + logo + progress)
            custom_pac = base / "custom_out.pac"
            rc, out, err = _run_cli_captured([
                "build",
                "--pac", str(stock_pac),
                "--out", str(custom_pac),
                "--block", "browser", "radio", "snake", "cloud", "gradient",
                "--kosher-preset",
                "--lang-rename", "2:Ivrit",
                "--t9-swap", f"{t9_src_pac}:2:1",
                "--logo", "0:black", f"1:image={logo_png}",
                "--logo-fit", "contain",
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Golden Rule : PASS", out)
            self.assertTrue(custom_pac.is_file())

            reloaded = Pac(custom_pac, strict_crc=True)
            self.assertEqual(reloaded.crc_ok(), (True, True))
            built_nv = NvItems(reloaded.payload(reloaded.entry("NV")))
            self.assertEqual(built_nv.get(NV_BROWSER_ITEM), b"\x03")
            built_mmi = reloaded.payload(reloaded.entry("MMIRes"))
            self.assertEqual(lang_entries(built_mmi)[2]["name"], "Ivrit")
            self.assertEqual(t9_blocks(built_mmi)[2]["lang_code"], "fr")
            self.assertTrue(all(item["round_trip"] for item in logo_selftest(built_mmi)))

            # Safety guards on build
            rc_same, _, _ = _run_cli_captured(["build", "--pac", str(stock_pac), "--out", str(stock_pac)])
            self.assertEqual(rc_same, 1)
            rc_blk, _, _ = _run_cli_captured(["build", "--pac", str(erasedu_pac), "--out", str(base / "nope.pac")])
            self.assertEqual(rc_blk, 1)

            # 5. verify (and diff)
            rc, out, err = _run_cli_captured(["verify", "--pac", str(stock_pac), "--pac2", str(custom_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Golden Rule SHA-256 + CRC Verification: PASS", out)

            rc_diff, out_diff, err_diff = _run_cli_captured(["diff", "--pac", str(stock_pac), "--pac2", str(custom_pac)])
            self.assertEqual(rc_diff, 0, msg=err_diff)
            self.assertIn("NV TLV Diff", out_diff)
            self.assertIn("MMIRes Diff", out_diff)

            # Verify fails if a non-mutable partition differs
            tampered_pac = base / "tampered.pac"
            tampered_pac.write_bytes(
                build_synthetic_pac([
                    {"fid": "FDL", "fname": "fdl1.bin", "data": b"CHANGED_FDL1" * 8},
                    {"fid": "FDL2", "fname": "fdl2.bin", "data": b"FDL2_SMOKE_BIN" * 8},
                    {"fid": "NV", "fname": "nvitem.bin", "data": reloaded.payload(reloaded.entry("NV"))},
                    {"fid": "MMIRes", "fname": "mmi_res.bin", "data": built_mmi},
                ])
            )
            rc_bad_v, out_bad_v, _ = _run_cli_captured(["verify", "--pac", str(stock_pac), "--pac2", str(tampered_pac)])
            self.assertEqual(rc_bad_v, 1)
            self.assertIn("FAIL", out_bad_v)

            # 6. unpack
            unpack_dir = base / "unpacked"
            rc, out, err = _run_cli_captured(["unpack", "--pac", str(stock_pac), "--out-dir", str(unpack_dir)])
            self.assertEqual(rc, 0, msg=err)
            self.assertTrue((unpack_dir / "manifest.json").is_file())
            self.assertTrue((unpack_dir / "nvitem.bin").is_file())
            manifest = json.loads((unpack_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["entry_count"], 7)

            # 7. pack-extracted (mutate mutable nvitem.bin safely)
            nv_file = unpack_dir / "nvitem.bin"
            nv_obj = NvItems(nv_file.read_bytes())
            nv_obj.write_menu([0x01, 0x02, 0x0C])
            nv_file.write_bytes(nv_obj.to_bytes())

            repacked_pac = base / "repacked.pac"
            rc, out, err = _run_cli_captured([
                "pack-extracted",
                "--template", str(stock_pac),
                "--part-dir", str(unpack_dir),
                "--out", str(repacked_pac),
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Golden Rule  : ENFORCED", out)
            self.assertEqual(Pac(repacked_pac, strict_crc=True).crc_ok(), (True, True))

            # Modifying protected partition fails pack-extracted by default
            (unpack_dir / "fdl1.bin").write_bytes(b"TAMPERED")
            rc_fail_pk, _, _ = _run_cli_captured([
                "pack-extracted",
                "--template", str(stock_pac),
                "--part-dir", str(unpack_dir),
                "--out", str(base / "repacked_fail.pac"),
            ])
            self.assertEqual(rc_fail_pk, 1)

            # 8. lang-list (--pac and --mmi)
            rc, out, err = _run_cli_captured(["lang-list", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Hebrew", out)
            rc, out, err = _run_cli_captured(["lang-list", "--mmi", str(raw_mmi)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Spanish", out)

            # 9. lang-rename (--pac and --mmi)
            ren_pac = base / "renamed.pac"
            rc, out, err = _run_cli_captured([
                "lang-rename", "--pac", str(stock_pac), "--out", str(ren_pac), "--rename", "2:Ivrit"
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Saved renamed PAC", out)
            self.assertEqual(lang_entries(Pac(ren_pac, strict_crc=True).payload(Pac(ren_pac).entry("MMIRes")))[2]["name"], "Ivrit")

            ren_mmi = base / "renamed_mmi.bin"
            rc, out, err = _run_cli_captured([
                "lang-rename", "--mmi", str(raw_mmi), "--out", str(ren_mmi), "--rename", "3:Espanol"
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(lang_entries(ren_mmi.read_bytes())[3]["name"], "Espanol")

            # 10. t9-list (--pac and --mmi)
            rc, out, err = _run_cli_captured(["t9-list", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("0x09", out)
            self.assertIn("0x0D", out)
            rc, _, err = _run_cli_captured(["t9-list", "--mmi", str(raw_mmi)])
            self.assertEqual(rc, 0, msg=err)

            # 11. t9-swap
            t9_out_pac = base / "t9_swapped.pac"
            rc, out, err = _run_cli_captured([
                "t9-swap",
                "--pac", str(stock_pac),
                "--src-mmi", str(t9_src_pac),
                "--dst-idx", "2",
                "--src-idx", "1",
                "--out", str(t9_out_pac),
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("XT9 Transplant Complete", out)
            t9_pac_obj = Pac(t9_out_pac, strict_crc=True)
            swapped_blks = t9_blocks(t9_pac_obj.payload(t9_pac_obj.entry("MMIRes")))
            self.assertEqual(swapped_blks[2]["lang_code"], "fr")
            self.assertEqual(swapped_blks[2]["id"], 0x0D)

            # 12. logo-list (--pac and --mmi)
            rc, out, err = _run_cli_captured(["logo-list", "--pac", str(stock_pac)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("20x40", out)
            self.assertIn("PASS", out)
            rc, _, err = _run_cli_captured(["logo-list", "--mmi", str(raw_mmi)])
            self.assertEqual(rc, 0, msg=err)

            # 13. logo-export
            logo_dir = base / "logos_exported"
            rc, out, err = _run_cli_captured([
                "logo-export", "--pac", str(stock_pac), "--out-dir", str(logo_dir)
            ])
            self.assertEqual(rc, 0, msg=err)
            self.assertTrue((logo_dir / "logo_slot_0_20x40.png").is_file())
            self.assertTrue((logo_dir / "logo_slot_1_20x40.png").is_file())

            # 14. logo-set (black all + image slot 0)
            logo_black_pac = base / "logo_black.pac"
            rc, out, err = _run_cli_captured([
                "logo-set", "--pac", str(stock_pac), "--out", str(logo_black_pac), "--slot", "all", "--mode", "black"
            ])
            self.assertEqual(rc, 0, msg=err)
            blk_mmi = Pac(logo_black_pac, strict_crc=True).payload(Pac(logo_black_pac).entry("MMIRes"))
            for rec in logo_tail(blk_mmi):
                _, rows = logo_decode(blk_mmi[rec["off"]:rec["off"] + rec["size"]])
                self.assertTrue(all(px == 0 for row in rows for px in row))

            logo_img_pac = base / "logo_img.pac"
            rc, out, err = _run_cli_captured([
                "logo-set",
                "--pac", str(stock_pac),
                "--out", str(logo_img_pac),
                "--slot", "0",
                "--mode", "image",
                "--image", str(logo_png),
                "--fit", "cover",
            ])
            self.assertEqual(rc, 0, msg=err)
            img_mmi = Pac(logo_img_pac, strict_crc=True).payload(Pac(logo_img_pac).entry("MMIRes"))
            self.assertTrue(all(item["round_trip"] for item in logo_selftest(img_mmi)))

            # 15. phone-ports (with mocked port list, empty list, and missing pyserial)
            fake_ports = [{
                "device": "COM7",
                "description": "SPRD U2S Diag",
                "vid": 0x1782,
                "pid": 0x4D00,
                "hwid": "USB\\VID_1782&PID_4D00",
            }]
            with mock.patch.object(cli, "find_sprd_ports", return_value=fake_ports):
                rc, out, err = _run_cli_captured(["phone-ports"])
                self.assertEqual(rc, 0, msg=err)
                self.assertIn("COM7", out)
                self.assertIn("0x1782:0x4D00", out)

            with mock.patch.object(cli, "find_sprd_ports", return_value=[]):
                with mock.patch.object(bsl_transport, "serial", object()):
                    rc, _, _ = _run_cli_captured(["phone-ports"])
                    self.assertEqual(rc, 0)
                with mock.patch.object(bsl_transport, "serial", None):
                    rc, _, err = _run_cli_captured(["phone-ports"])
                    self.assertEqual(rc, 1)
                    self.assertTrue(err.strip())

            # GUI subcommand forwarding from CLI
            with mock.patch("nokia_toolkit.gui.launch_gui", return_value=0) as m_gui:
                rc, _, _ = _run_cli_captured(["--lang", "en", "gui", "--pac", str(stock_pac)])
                self.assertEqual(rc, 0)
                m_gui.assert_called_once_with(initial_pac=str(stock_pac), lang="en")

    def test_configure_stdio_handles_none_streams_safely(self) -> None:
        orig_out, orig_err = cli.sys.stdout, cli.sys.stderr
        try:
            with mock.patch.object(cli.sys, "stdout", None), mock.patch.object(cli.sys, "stderr", None):
                with mock.patch("ctypes.windll", create=True) as m_windll:
                    m_windll.kernel32.AttachConsole.return_value = 0
                    rc = cli.main(["--lang", "en", "--help"])
                    self.assertEqual(rc, 0)
                    self.assertIsNotNone(cli.sys.stdout)
                    self.assertIsNotNone(cli.sys.stderr)
                    if cli.sys.stdout is not None and cli.sys.stdout is not orig_out:
                        cli.sys.stdout.close()
                    if cli.sys.stderr is not None and cli.sys.stderr is not orig_err:
                        cli.sys.stderr.close()
        finally:
            cli.sys.stdout = orig_out
            cli.sys.stderr = orig_err


class TestGuiSmokeHeadless(unittest.TestCase):
    """Headless Tkinter GUI smoke tests for CustomizerApp lifecycle, PAC load, EraseDU, and i18n."""

    def test_customizer_app_load_erasedu_language_switch_and_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fx = _make_smoke_fixtures(Path(tmpdir))
            root = tk.Tk()
            root.withdraw()
            app: gui.CustomizerApp | None = None
            try:
                with mock.patch.object(bsl_transport, "find_sprd_ports", return_value=[]):
                    app = gui.CustomizerApp(root, lang="he")
                    root.update_idletasks()

                    self.assertEqual(app.tr.lang, "he")
                    self.assertTrue(app._rtl())
                    self.assertEqual(root.title(), app.tr.t("app_title"))
                    self.assertIsNotNone(app.notebook)
                    self.assertEqual(app.notebook.index("end"), 6)

                    # Load valid synthetic PAC
                    loaded = app.load_pac_file(str(fx["stock_pac"]))
                    root.update_idletasks()
                    self.assertTrue(loaded)
                    self.assertIsNotNone(app.pac)
                    self.assertEqual(app.pac.count, 7)
                    self.assertEqual(len(app.part_tree.get_children()), 7)
                    self.assertEqual(len(app.orig_menu_ids), 6)
                    self.assertEqual(len(app.logo_recs), 2)
                    self.assertEqual(len(app.lang_list), 4)
                    self.assertEqual(len(app.t9_dst_list), 3)
                    self.assertEqual(
                        app.anchors_info["ok_count"],
                        app.anchors_info["total_count"],
                    )

                    # Attempt loading EraseDU PAC -> blocked cleanly with messagebox.showerror
                    with mock.patch.object(gui.messagebox, "showerror") as m_err:
                        blocked = app.load_pac_file(str(fx["erasedu_pac"]))
                    self.assertFalse(blocked)
                    m_err.assert_called_once()
                    # Previously loaded valid PAC remains intact
                    self.assertIsNotNone(app.pac)
                    self.assertEqual(app.pac.product, "UMS9117_SMOKE")

                    # Mutate UI state and verify live language switching he -> en -> es preserves it
                    app.block_vars["cloud"].set(True)
                    app._switch_language("en")
                    root.update_idletasks()
                    self.assertEqual(app.tr.lang, "en")
                    self.assertFalse(app._rtl())
                    self.assertEqual(root.title(), app.tr.t("app_title"))
                    self.assertTrue(app.block_vars["cloud"].get())
                    self.assertEqual(len(app.part_tree.get_children()), 7)

                    app._switch_language("es")
                    root.update_idletasks()
                    self.assertEqual(app.tr.lang, "es")
                    self.assertFalse(app._rtl())
                    self.assertEqual(root.title(), app.tr.t("app_title"))
                    self.assertTrue(app.block_vars["cloud"].get())
                    self.assertEqual(len(app.part_tree.get_children()), 7)

                    # Clean close destroys Tk root and cancels worker event
                    app._on_close()
                    self.assertFalse(app._alive)
                    self.assertTrue(app.cancel_event.is_set())
                    with self.assertRaises(tk.TclError):
                        root.winfo_exists()
                    app = None
            finally:
                if app is not None and app._alive:
                    app._on_close()
                else:
                    try:
                        if root.winfo_exists():
                            root.destroy()
                    except tk.TclError:
                        pass


if __name__ == "__main__":
    unittest.main()

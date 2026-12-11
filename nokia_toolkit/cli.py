# -*- coding: utf-8 -*-
"""Command-line interface for the Nokia 4G ROM Customizer & Unisoc Tool.

Provides 23 subcommands covering .PAC inspection, diffing, Golden Rule SHA-256
verification, unified customization builds, unpack/repack, language table and
XT9 dictionary management, Spreadtrum RGB565 RLE boot logo editing, USB/BSL
phone diagnostics/backup/restore/extraction/IMEI recovery, and GUI launch.
"""

from __future__ import annotations

import argparse
import inspect
import os
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from . import APP_TITLE, VERSION, bsl_transport
from .bsl_transport import BslCancelled, find_sprd_ports
from .i18n import Translator
from .mmi_engine import (
    BLOCK_ALIASES,
    BLOCKS,
    LogoError,
    build_customized_pac,
    inspect_anchors,
    lang_entries,
    lang_rename,
    logo_apply_to_mmi,
    logo_decode,
    logo_save_png,
    logo_selftest,
    logo_tail,
    scan_corrupted,
    t9_blocks,
    t9_transplant,
)
from .nv_engine import APP_BY_ID, KOSHER_ADD, KOSHER_REMOVE, NvItems, imei_luhn_ok
from .pac_core import (
    Pac,
    PacError,
    PacSafetyError,
    build_pac_from_extracted,
    dhtb_verify,
    is_mutable_entry,
    rebuild_pac,
)
from .phone_ops import (
    op_backup,
    op_diagnose,
    op_extract_rom,
    op_recover_imei,
    op_reset_nv_cache,
    op_restore_nv,
)

SUPPORTED_CLI_LANGS: tuple[str, ...] = ("he", "en", "es")
_LOGO_FITS: tuple[str, ...] = ("contain", "cover", "stretch")


# ---------------------------------------------------------------------------
# Stdio, early language resolution, and generic helpers
# ---------------------------------------------------------------------------
def _configure_stdio() -> None:
    """Configure UTF-8 console encoding and attach a parent console if headless."""
    if sys.platform.startswith("win") and (sys.stdout is None or sys.stderr is None):
        attached = False
        try:
            import ctypes

            attached = bool(ctypes.windll.kernel32.AttachConsole(0xFFFFFFFF))
        except Exception:
            attached = False
        target = "CONOUT$" if attached else os.devnull
        if sys.stdout is None:
            try:
                sys.stdout = open(target, "w", encoding="utf-8", errors="replace", buffering=1)
            except OSError:
                sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
        if sys.stderr is None:
            try:
                sys.stderr = open(target, "w", encoding="utf-8", errors="replace", buffering=1)
            except OSError:
                sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")

    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        enc = (getattr(stream, "encoding", "") or "").lower()
        if enc in ("utf-8", "utf8"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _extract_early_lang(argv: list[str]) -> str | None:
    """Scan argv for a valid ``--lang`` value before building localized help text."""
    candidate: str | None = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok == "--lang":
            if i + 1 < len(argv):
                candidate = argv[i + 1]
                i += 2
                continue
            return None
        if tok.startswith("--lang="):
            candidate = tok.split("=", 1)[1]
        i += 1

    if candidate is None:
        return None
    try:
        return Translator(candidate).lang
    except ValueError:
        return None


def _is_same_path(path_a: str, path_b: str) -> bool:
    """Return True when two filesystem paths point to the same location."""
    try:
        ra = os.path.normcase(str(Path(path_a).resolve()))
        rb = os.path.normcase(str(Path(path_b).resolve()))
    except OSError:
        ra = os.path.normcase(os.path.abspath(path_a))
        rb = os.path.normcase(os.path.abspath(path_b))
    return ra == rb


def _make_progress_printer(prefix: str = "") -> Callable[..., None]:
    """Build a progress callback suitable for both interactive TTYs and logs."""
    last_pct = {"val": -1}

    def _cb(ratio: float, message: str = "") -> None:
        pct = max(0, min(100, int(round(float(ratio) * 100))))
        if pct == last_pct["val"] and not message:
            return
        is_tty = bool(sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())
        if not is_tty and pct < 100 and last_pct["val"] >= 0 and (pct - last_pct["val"]) < 25 and not message:
            return
        last_pct["val"] = pct
        head = f"{prefix} " if prefix else ""
        detail = f" - {message}" if message else ""
        if is_tty:
            end_ch = "\n" if pct >= 100 else "\r"
            print(f"{head}[{pct:3d}%]{detail:<48}", end=end_ch, flush=True)
        else:
            print(f"{head}[{pct:3d}%]{detail}", flush=True)

    return _cb


def _load_pac_mmi(pac: Pac) -> tuple[dict[str, Any], bytes]:
    e_mmi = pac.entry("MMIRes")
    if e_mmi is None or not e_mmi["size"]:
        raise PacError("PAC container does not contain a non-empty MMIRes partition")
    return e_mmi, pac.payload(e_mmi)


def _load_pac_nv(pac: Pac) -> tuple[dict[str, Any], bytes]:
    e_nv = pac.entry("NV")
    if e_nv is None or not e_nv["size"]:
        raise PacError("PAC container does not contain a non-empty NV partition")
    return e_nv, pac.payload(e_nv)


def _load_mmi_from_args(
    pac_path: str | None,
    mmi_path: str | None,
    *,
    strict_crc: bool = False,
) -> tuple[bytes, Pac | None, dict[str, Any] | None]:
    """Load MMIRes payload either from ``--pac`` or directly from ``--mmi``."""
    if pac_path:
        pac = Pac(pac_path, strict_crc=strict_crc)
        e_mmi, mmi_bytes = _load_pac_mmi(pac)
        return mmi_bytes, pac, e_mmi
    if mmi_path:
        with open(mmi_path, "rb") as fh:
            data = fh.read()
        if len(data) < 4 or data[:4] != b"sres":
            raise ValueError(f"Invalid MMIRes binary (missing 'sres' header): {mmi_path}")
        return data, None, None
    raise ValueError("Either --pac or --mmi must be provided")


def _load_mmi_file_or_pac(path: str) -> bytes:
    """Load an MMIRes binary from either a raw sres file or a .PAC container."""
    with open(path, "rb") as fh:
        raw = fh.read()
    if len(raw) >= 4 and raw[:4] == b"sres":
        return raw
    pac = Pac(raw, strict_crc=False)
    _, mmi_bytes = _load_pac_mmi(pac)
    return mmi_bytes


def _resolve_fdl_args(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> tuple[bytes | str, bytes | str, bytes | None]:
    """Resolve ``(fdl1, fdl2, xml_bytes)`` from ``--pac`` or ``--fdl1/--fdl2``."""
    has_pac = bool(getattr(args, "pac", None))
    has_f1 = bool(getattr(args, "fdl1", None))
    has_f2 = bool(getattr(args, "fdl2", None))

    if has_pac and (has_f1 or has_f2):
        parser.error("Cannot combine --pac with --fdl1/--fdl2")

    if has_pac:
        pac = Pac(args.pac, strict_crc=False)
        profile = pac.extract_boot_profile()
        fdl1 = profile.get("fdl1")
        fdl2 = profile.get("fdl2")
        if not fdl1 or not fdl2:
            raise PacError("Selected .PAC does not contain valid FDL and FDL2 boot payloads")
        return fdl1, fdl2, profile.get("xml")

    if has_f1 and has_f2:
        if not os.path.isfile(args.fdl1):
            raise FileNotFoundError(f"FDL1 file not found: {args.fdl1}")
        if not os.path.isfile(args.fdl2):
            raise FileNotFoundError(f"FDL2 file not found: {args.fdl2}")
        return args.fdl1, args.fdl2, None

    if has_f1 or has_f2:
        parser.error("Both --fdl1 and --fdl2 are required when --pac is not used")

    parser.error("Must specify either --pac ROM.pac or both --fdl1 F1 --fdl2 F2")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Argument parsers for menu IDs, blocks, lang renames, T9 swaps, and logos
# ---------------------------------------------------------------------------
def _flatten_csv_tokens(raw_values: list[str]) -> list[str]:
    tokens: list[str] = []
    for item in raw_values:
        for part in str(item).split(","):
            tok = part.strip()
            if tok:
                tokens.append(tok)
    return tokens


def _parse_app_id_token(token: str) -> int:
    clean = token.strip()
    if clean.lower().startswith("0x"):
        val = int(clean, 16)
    else:
        val = int(clean, 16)
    if not (0 < val <= 0xFFFFFFFF):
        raise ValueError(f"App ID out of valid range: {token!r}")
    return val


def _parse_app_id_list(raw_values: list[str]) -> list[int]:
    ids: list[int] = []
    for tok in _flatten_csv_tokens(raw_values):
        ids.append(_parse_app_id_token(tok))
    return ids


def _dedup_preserve_order(values: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for val in values:
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _resolve_block_tokens(raw_values: list[str]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for tok in _flatten_csv_tokens(raw_values):
        low = tok.lower()
        key = BLOCK_ALIASES.get(low, low)
        if key not in BLOCKS:
            valid = ", ".join(sorted(list(BLOCKS.keys()) + list(BLOCK_ALIASES.keys())))
            raise ValueError(f"Unknown block {tok!r}. Supported: {valid}")
        if key not in seen:
            seen.add(key)
            resolved.append(key)
    return resolved


def _parse_lang_rename_specs(specs: list[str]) -> list[tuple[int, str]]:
    parsed: list[tuple[int, str]] = []
    for item in specs:
        if ":" not in item:
            raise ValueError(f"Invalid language rename spec {item!r}; expected SLOT:NAME")
        slot_s, name = item.split(":", 1)
        try:
            slot = int(slot_s.strip(), 10)
        except ValueError as exc:
            raise ValueError(f"Invalid language slot in {item!r}") from exc
        parsed.append((slot, name))
    return parsed


def _parse_t9_swap_specs(specs: list[str]) -> list[tuple[str, int, int, bool]]:
    parsed: list[tuple[str, int, int, bool]] = []
    for item in specs:
        parts = item.rsplit(":", 2)
        if len(parts) != 3:
            raise ValueError(f"Invalid T9 swap spec {item!r}; expected SRC:DST_IDX:SRC_IDX")
        src_path, dst_s, src_s = parts
        if not src_path:
            raise ValueError(f"Missing source path in T9 swap spec {item!r}")
        if not os.path.isfile(src_path):
            raise FileNotFoundError(f"T9 source file not found: {src_path}")
        try:
            dst_idx = int(dst_s.strip(), 10)
            src_idx = int(src_s.strip(), 10)
        except ValueError as exc:
            raise ValueError(f"Invalid T9 slot index in {item!r}") from exc
        parsed.append((src_path, dst_idx, src_idx, True))
    return parsed


def _parse_logo_specs(
    specs: list[str],
    fit: str,
    mmi_bytes_loader: Callable[[], bytes],
) -> dict[int, Any]:
    if not specs:
        return {}

    slot_specs: dict[int, Any] = {}
    cached_slots: list[int] | None = None

    for raw in specs:
        if ":" not in raw:
            raise ValueError(f"Invalid --logo spec {raw!r}; expected SLOT:black|image=PATH")
        slot_part, mode_part = raw.split(":", 1)
        slot_norm = slot_part.strip().lower()
        mode_str = mode_part.strip()
        mode_low = mode_str.lower()

        if mode_low == "black":
            entry: dict[str, Any] = {"mode": "black"}
        elif mode_low == "keep":
            entry = {"mode": "keep"}
        elif mode_low.startswith("image="):
            img_path = mode_str[6:].strip()
            if not img_path:
                raise ValueError(f"Missing image path in --logo spec {raw!r}")
            if not os.path.isfile(img_path):
                raise FileNotFoundError(f"Logo image file not found: {img_path}")
            entry = {"mode": "image", "path": img_path, "fit": fit}
        else:
            raise ValueError(f"Invalid --logo mode in {raw!r}; expected 'black' or 'image=PATH'")

        if slot_norm == "all":
            if cached_slots is None:
                cached_slots = [rec["slot"] for rec in logo_tail(mmi_bytes_loader())]
            for s in cached_slots:
                slot_specs[s] = dict(entry)
        else:
            try:
                slot_idx = int(slot_norm, 10)
            except ValueError as exc:
                raise ValueError(f"Invalid logo slot {slot_part!r}; expected integer or 'all'") from exc
            slot_specs[slot_idx] = entry

    return slot_specs


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------
def _app_label(tr: Translator, app_id: int) -> str:
    key = f"app_{app_id:02X}"
    translated = tr.t(key)
    if translated != key:
        return translated
    info = APP_BY_ID.get(app_id)
    if info:
        return info["key"]
    return "unknown"


def _cmd_info(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac = Pac(args.pac, strict_crc=False)
    c1_ok, c2_ok = pac.crc_ok()
    crc_status = tr.t("status_crc_ok") if (c1_ok and c2_ok) else tr.t("status_crc_bad")

    print(f"File       : {args.pac}")
    print(f"Product    : {pac.product or '-'}")
    print(f"Version    : {pac.gen_version or '-'}")
    print(f"Total Size : {pac.total_size:,} bytes")
    print(f"Partitions : {pac.count}")
    print(f"CRC-16/ARC : {crc_status} (CRC1=0x{pac.crc1:04X} [{'OK' if c1_ok else 'BAD'}], "
          f"CRC2=0x{pac.crc2:04X} [{'OK' if c2_ok else 'BAD'}])")

    if pac.has_erase_du():
        print(f"WARNING    : {tr.t('erase_du_blocked')}")

    profile = pac.extract_boot_profile()
    fdl1_ok = "YES" if profile.get("fdl1") else "NO"
    fdl2_ok = "YES" if profile.get("fdl2") else "NO"
    xml_ok = profile.get("xml_name") or ("YES" if profile.get("xml") else "NO")
    print(f"Boot FDL   : FDL1={fdl1_ok}, FDL2={fdl2_ok}, XML={xml_ok}")

    print("\nPartitions:")
    print(f"  {'#':>3}  {'FileID':<20}  {'FileName':<26}  {'Size':>10}  {'Mut':<3}  {'DHTB':<8}  {'SHA-256':<16}")
    print(f"  {'-'*3}  {'-'*20}  {'-'*26}  {'-'*10}  {'-'*3}  {'-'*8}  {'-'*16}")
    hashes = pac.sha256_map()
    for e in pac.entries:
        idx = e["idx"]
        payload = pac.payload(e)
        mut = "YES" if is_mutable_entry(e) else "NO"
        if payload[:4] == b"DHTB":
            dinfo = dhtb_verify(payload)
            dhtb_txt = "VALID" if dinfo["valid"] else "INVALID"
        else:
            dhtb_txt = "-"
        sha_short = hashes[idx][2][:16] if e["size"] else "-"
        fname = (e["fname"] or "-")[:26]
        fid = (e["fid"] or "-")[:20]
        print(f"  {idx:>3}  {fid:<20}  {fname:<26}  {e['size']:>10,}  {mut:<3}  {dhtb_txt:<8}  {sha_short:<16}")

    e_nv = pac.entry("NV")
    if e_nv and e_nv["size"]:
        try:
            nv = NvItems(pac.payload(e_nv))
            ident = nv.identity()
            fp, fp_cnt = nv.cal_fingerprint()
            menu = nv.read_menu()
            print("\nNV Summary:")
            print(f"  Model      : {ident.get('model') or '-'}")
            print(f"  Firmware   : {ident.get('firmware') or '-'}")
            print(f"  Region/SKU : {ident.get('region') or '-'} / {ident.get('sku') or '-'}")
            print(f"  3G Bands   : {ident.get('bands_3g') or '-'}")
            print(f"  Cal FP     : {fp[:24]} ({fp_cnt} items)")
            print(f"  Menu       : {len(menu['ids'])} / {menu['max_slots']} ({menu['layout']})")
        except Exception as exc:
            print(f"\nNV Summary   : unavailable ({exc})")

    e_mmi = pac.entry("MMIRes")
    if e_mmi and e_mmi["size"]:
        try:
            mmi_bytes = pac.payload(e_mmi)
            anc = inspect_anchors(mmi_bytes)
            langs = lang_entries(mmi_bytes)
            t9s = t9_blocks(mmi_bytes)
            logos = logo_tail(mmi_bytes)
            print("\nMMIRes Summary:")
            print(f"  Size       : {len(mmi_bytes):,} bytes (valid_sres={anc['valid_sres']})")
            print(f"  {tr.t('status_anchors', ok=anc['ok_count'], total=anc['total_count'])}")
            print(f"  {tr.t('status_langs', count=len(langs))}")
            print(f"  {tr.t('status_t9', count=len(t9s))}")
            print(f"  Boot Logos : {len(logos)} slot(s)")
        except Exception as exc:
            print(f"\nMMIRes Summary: unavailable ({exc})")

    return 0


def _cmd_menu_show(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac = Pac(args.pac, strict_crc=False)
    _, nv_bytes = _load_pac_nv(pac)
    nv = NvItems(nv_bytes)
    menu = nv.read_menu()
    ids: list[int] = menu["ids"]

    print(f"Layout : {menu['layout']}  (item_len={menu['item_len']} B, "
          f"count1={menu['count1']}, count2={menu['count2']})")
    print(tr.t("menu_count_fmt", count=len(ids), max=menu["max_slots"]))
    print("")
    print(f"  {'Slot':>4}  {'ID':<6}  {'Key':<16}  {'Status':<12}  {'Label'}")
    print(f"  {'-'*4}  {'-'*6}  {'-'*16}  {'-'*12}  {'-'*24}")
    for slot_i, app_id in enumerate(ids, 1):
        meta = APP_BY_ID.get(app_id)
        key_name = meta["key"] if meta else "-"
        verified = bool(meta and meta.get("verified"))
        badge = tr.t("badge_verified") if verified else tr.t("badge_unknown")
        label = _app_label(tr, app_id)
        print(f"  {slot_i:>4}  0x{app_id:02X}    {key_name:<16}  {badge:<12}  {label}")
    return 0


def _cmd_sites(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac = Pac(args.pac, strict_crc=False)
    _, mmi_bytes = _load_pac_mmi(pac)
    report = inspect_anchors(mmi_bytes)

    print(f"Valid sres header : {report['valid_sres']}")
    print(tr.t("status_anchors", ok=report["ok_count"], total=report["total_count"]))
    print(f"Corrupted ptrs    : {report['corrupted_count']} (0x41xxxxxx)")

    print("\nStructural Anchors:")
    print(f"  {'Anchor':<14}  {'Status':<8}  {'Hits':<7}  {'Offset':<12}  {'Description'}")
    print(f"  {'-'*14}  {'-'*8}  {'-'*7}  {'-'*12}  {'-'*32}")
    for key, info in report["anchors"].items():
        st = "OK" if info["found"] else "MISSING"
        hits_txt = f"{len(info['hits'])}/{info['expect_n']}"
        off_txt = f"0x{info['offset']:08X}" if info["offset"] is not None else "-"
        print(f"  {key:<14}  {st:<8}  {hits_txt:<7}  {off_txt:<12}  {info['desc']}")

    print("\nBlock Readiness:")
    print(f"  {'Block':<10}  {'Status':<16}  {'Ready':>5}  {'Applied':>7}  {'Unsup':>5}  {'Label'}")
    print(f"  {'-'*10}  {'-'*16}  {'-'*5}  {'-'*7}  {'-'*5}  {'-'*32}")
    for bkey, binfo in report["blocks"].items():
        print(
            f"  {bkey:<10}  {binfo['status']:<16}  {binfo['ready_count']:>5}  "
            f"{binfo['applied_count']:>7}  {binfo['unsupported_count']:>5}  {binfo['label']}"
        )

    if report["corrupted_count"] > 0:
        corrupted = scan_corrupted(mmi_bytes)
        print("\n0x41xxxxxx Image Descriptors:")
        for item in corrupted[:20]:
            print(
                f"  @0x{item['offset']:08X}  raw=0x{item['raw_ptr']:08X}  "
                f"{item['width']}x{item['height']}  bank=0x{item['bank']:04X}"
            )
        if len(corrupted) > 20:
            print(f"  ... ({len(corrupted) - 20} more)")

    return 0


def _cmd_diff(args: argparse.Namespace, _tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac_a = Pac(args.pac, strict_crc=False)
    pac_b = Pac(args.pac2, strict_crc=False)

    print(f"PAC A : {args.pac} ({pac_a.product}, {pac_a.total_size:,} B, {pac_a.count} parts, crc_ok={pac_a.crc_ok()})")
    print(f"PAC B : {args.pac2} ({pac_b.product}, {pac_b.total_size:,} B, {pac_b.count} parts, crc_ok={pac_b.crc_ok()})")

    ha = pac_a.sha256_map()
    hb = pac_b.sha256_map()
    max_n = max(len(pac_a.entries), len(pac_b.entries))

    print("\nPartition Diff:")
    print(f"  {'#':>3}  {'FileID':<20}  {'Size A':>10}  {'Size B':>10}  {'Status'}")
    print(f"  {'-'*3}  {'-'*20}  {'-'*10}  {'-'*10}  {'-'*18}")
    for idx in range(max_n):
        ea = pac_a.entries[idx] if idx < len(pac_a.entries) else None
        eb = pac_b.entries[idx] if idx < len(pac_b.entries) else None
        if ea is None and eb is not None:
            print(f"  {idx:>3}  {eb['fid']:<20}  {'-':>10}  {eb['size']:>10,}  ADDED")
        elif eb is None and ea is not None:
            print(f"  {idx:>3}  {ea['fid']:<20}  {ea['size']:>10,}  {'-':>10}  REMOVED")
        elif ea is not None and eb is not None:
            sa = ha[idx][2]
            sb = hb[idx][2]
            if ea["fid"] != eb["fid"]:
                st = f"FID_DIFF ({ea['fid']} -> {eb['fid']})"
            elif sa == sb and ea["size"] == eb["size"]:
                st = "IDENTICAL"
            else:
                st = "MODIFIED"
            print(f"  {idx:>3}  {ea['fid']:<20}  {ea['size']:>10,}  {eb['size']:>10,}  {st}")

    e_nva = pac_a.entry("NV")
    e_nvb = pac_b.entry("NV")
    if e_nva and e_nvb and pac_a.payload(e_nva) != pac_b.payload(e_nvb):
        try:
            nva = NvItems(pac_a.payload(e_nva))
            nvb = NvItems(pac_b.payload(e_nvb))
            all_ids = sorted(set(nva.items) | set(nvb.items))
            changed = [iid for iid in all_ids if nva.get(iid) != nvb.get(iid)]
            print(f"\nNV TLV Diff ({len(changed)} item(s) changed):")
            for iid in changed:
                va = nva.get(iid)
                vb = nvb.get(iid)
                la = len(va) if va is not None else 0
                lb = len(vb) if vb is not None else 0
                print(f"  0x{iid:04X}: {la} B -> {lb} B")
            ma = nva.read_menu()["ids"]
            mb = nvb.read_menu()["ids"]
            if ma != mb:
                removed = [f"0x{x:02X}" for x in ma if x not in mb]
                added = [f"0x{x:02X}" for x in mb if x not in ma]
                print(f"  Menu removed: {', '.join(removed) or '-'}")
                print(f"  Menu added  : {', '.join(added) or '-'}")
        except Exception as exc:
            print(f"\nNV Diff: unable to parse TLV ({exc})")

    e_mmia = pac_a.entry("MMIRes")
    e_mmib = pac_b.entry("MMIRes")
    if e_mmia and e_mmib and pac_a.payload(e_mmia) != pac_b.payload(e_mmib):
        try:
            ma_bytes = pac_a.payload(e_mmia)
            mb_bytes = pac_b.payload(e_mmib)
            aa = inspect_anchors(ma_bytes)
            ab = inspect_anchors(mb_bytes)
            print(f"\nMMIRes Diff ({len(ma_bytes):,} B -> {len(mb_bytes):,} B):")
            for bkey in BLOCKS:
                sa_b = aa["blocks"][bkey]["status"]
                sb_b = ab["blocks"][bkey]["status"]
                if sa_b != sb_b:
                    print(f"  Block {bkey:<10}: {sa_b} -> {sb_b}")
            la = logo_tail(ma_bytes)
            lb = logo_tail(mb_bytes)
            for ra, rb in zip(la, lb):
                if ra["size"] != rb["size"]:
                    print(f"  Logo slot {ra['slot']}: {ra['size']:,} B -> {rb['size']:,} B")
        except Exception as exc:
            print(f"\nMMIRes Diff: unable to inspect ({exc})")

    return 0


def _cmd_verify(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    orig = Pac(args.pac, strict_crc=False)
    mod = Pac(args.pac2, strict_crc=False)

    orig_c1, orig_c2 = orig.crc_ok()
    mod_c1, mod_c2 = mod.crc_ok()
    orig_hashes = orig.sha256_map()
    mod_hashes = mod.sha256_map()

    violations: list[str] = []
    mutable_changes: list[str] = []
    runnv_detected = False

    if orig.count != mod.count:
        violations.append(f"Partition count mismatch: orig={orig.count}, mod={mod.count}")

    common_count = min(orig.count, mod.count)
    for idx in range(common_count):
        e_orig = orig.entry_by_index(idx)
        e_mod = mod.entry_by_index(idx)
        o_fid, o_fname, o_sha = orig_hashes[idx]
        m_fid, m_fname, m_sha = mod_hashes[idx]

        if o_fid != m_fid or o_fname != m_fname:
            violations.append(
                f"idx={idx}: metadata changed ({o_fid!r}/{o_fname!r} -> {m_fid!r}/{m_fname!r})"
            )
            continue

        if is_mutable_entry(e_orig):
            if o_fid.strip().lower() in {"nv", "nvitem"} and mod.payload(e_mod)[:4] == b"VNTS":
                runnv_detected = True
                violations.append(f"idx={idx} ({o_fid}): RunNV journal (VNTS) found in PAC NV slot")
            if o_sha != m_sha or e_orig["size"] != e_mod["size"]:
                mutable_changes.append(
                    f"idx={idx} {o_fid} ({e_orig['size']:,} -> {e_mod['size']:,} B, sha={m_sha[:16]})"
                )
        else:
            if o_sha != m_sha or e_orig["size"] != e_mod["size"]:
                violations.append(
                    f"idx={idx} ({o_fid}): protected partition modified "
                    f"({o_sha[:16]} -> {m_sha[:16]})"
                )

    if mod.has_erase_du():
        violations.append("Modified PAC contains an EraseDU command entry")

    crc_valid = mod_c1 and mod_c2
    passed = crc_valid and not violations and not runnv_detected

    print(f"Original : {args.pac} (CRC={'OK' if (orig_c1 and orig_c2) else 'BAD'})")
    print(f"Modified : {args.pac2} (CRC1={'OK' if mod_c1 else 'BAD'}, CRC2={'OK' if mod_c2 else 'BAD'})")
    print(f"Protected partitions checked : {sum(1 for e in orig.entries if not is_mutable_entry(e))}")

    if mutable_changes:
        print("Mutable partitions modified  :")
        for line in mutable_changes:
            print(f"  - {line}")
    else:
        print("Mutable partitions modified  : none (byte-identical to original)")

    e_nv_o = orig.entry("NV")
    e_nv_m = mod.entry("NV")
    if e_nv_o and e_nv_m and not runnv_detected:
        try:
            menu_o = NvItems(orig.payload(e_nv_o)).read_menu()["ids"]
            menu_m = NvItems(mod.payload(e_nv_m)).read_menu()["ids"]
            removed = [f"0x{x:02X}" for x in menu_o if x not in menu_m]
            added = [f"0x{x:02X}" for x in menu_m if x not in menu_o]
            print(f"Menu diff                    : removed=[{', '.join(removed)}], added=[{', '.join(added)}]")
        except Exception:
            pass

    e_mmi_m = mod.entry("MMIRes")
    if e_mmi_m and e_mmi_m["size"]:
        try:
            anc = inspect_anchors(mod.payload(e_mmi_m))
            applied = [k for k, v in anc["blocks"].items() if v["status"] == "already_applied"]
            partial = [k for k, v in anc["blocks"].items() if v["status"] == "partial"]
            print(f"Active MMIRes blocks         : applied={applied or 'none'}, partial={partial or 'none'}")
        except Exception:
            pass

    if violations:
        print("\nViolations:")
        for v in violations:
            print(f"  [!] {v}")

    verdict = "PASS" if passed else "FAIL"
    print(f"\nGolden Rule SHA-256 + CRC Verification: {verdict}")
    if passed:
        print(tr.t("erase_usernv_reminder"))
    return 0 if passed else 1


def _compute_build_menu_ids(
    src: Pac,
    args: argparse.Namespace,
    resolved_blocks: list[str],
) -> list[int] | None:
    has_explicit_menu = bool(args.menu)
    has_menu_mods = bool(args.kosher_preset or args.menu_add or args.menu_remove)
    if not has_explicit_menu and not has_menu_mods:
        return None

    _, nv_bytes = _load_pac_nv(src)
    cur_menu = list(NvItems(nv_bytes).read_menu()["ids"])

    if has_explicit_menu:
        menu = _dedup_preserve_order(_parse_app_id_list(args.menu))
    else:
        menu = list(cur_menu)
        add_set = set(_parse_app_id_list(args.menu_add)) if args.menu_add else set()
        block_remove = {
            app_id
            for bkey in resolved_blocks
            for app_id in BLOCKS[bkey]["menu_remove"]
            if app_id not in add_set
        }
        menu = [x for x in menu if x not in block_remove]

    if args.kosher_preset:
        menu = [x for x in menu if x not in KOSHER_REMOVE]
        for app_id in KOSHER_ADD:
            if app_id not in menu:
                menu.append(app_id)

    if args.menu_remove:
        rm_set = set(_parse_app_id_list(args.menu_remove))
        menu = [x for x in menu if x not in rm_set]

    if args.menu_add:
        for app_id in _parse_app_id_list(args.menu_add):
            if app_id not in menu:
                menu.append(app_id)

    return _dedup_preserve_order(menu)


def _cmd_build(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    if _is_same_path(args.pac, args.out) and not args.force:
        print(tr.t("overwrite_src_err"), file=sys.stderr)
        return 1

    src = Pac(args.pac, strict_crc=True)
    resolved_blocks = _resolve_block_tokens(args.block)
    menu_ids = _compute_build_menu_ids(src, args, resolved_blocks)
    lang_renames = _parse_lang_rename_specs(args.lang_rename)
    t9_swaps = _parse_t9_swap_specs(args.t9_swap)

    def _mmi_for_logo_all() -> bytes:
        if args.mmi:
            return _load_mmi_file_or_pac(args.mmi)
        _, raw_mmi = _load_pac_mmi(src)
        return raw_mmi

    logo_spec = _parse_logo_specs(args.logo, args.logo_fit, _mmi_for_logo_all)

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    _built_pac, report = build_customized_pac(
        src,
        menu_ids=menu_ids,
        blocks=resolved_blocks,
        custom_mmi=args.mmi,
        lang_renames=lang_renames,
        t9_swaps=t9_swaps,
        logo_spec=logo_spec or None,
        allow_unverified=args.allow_unverified,
        out_path=args.out,
        progress_cb=_make_progress_printer("Build"),
        hide_hmd_logo=args.hide_hmd_logo,
    )

    print("\nBuild Report:")
    print(f"  Output      : {report['out_path']}")
    print(f"  Product     : {report['product']}")
    print(f"  Total Size  : {report['total_size']:,} bytes")
    print(f"  CRC-16/ARC  : {report['crc_ok']}")
    print(f"  Golden Rule : {'PASS' if report['golden_rule_ok'] else 'FAIL'} "
          f"({report['protected_partitions_verified']} protected partition(s) verified)")
    print(f"  Menu        : {len(report['menu_before'])} -> {len(report['menu_after'])} items "
          f"(removed={[f'0x{x:02X}' for x in report['menu_removed']]}, "
          f"added={[f'0x{x:02X}' for x in report['menu_added']]})")
    print(f"  Blocks      : applied={report['blocks']['applied']}, "
          f"already_applied={report['blocks']['already_applied']}")
    print(f"  MMIRes Size : {report['mmi_old_size']:,} -> {report['mmi_new_size']:,} bytes")
    if report["lang_renames"]:
        print(f"  Lang Rename : {report['lang_renames']}")
    if report["t9_swaps"]:
        print(f"  T9 Swaps    : {len(report['t9_swaps'])}")
    if report["logo_changes"]:
        print(f"  Logo Changes: {report['logo_changes']}")
    for warn in report["warnings"]:
        print(f"  [!] Warning : {warn}")
    print(f"\n{tr.t('erase_usernv_reminder')}")
    return 0


def _cmd_unpack(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac = Pac(args.pac, strict_crc=False)
    c1_ok, c2_ok = pac.crc_ok()
    if not (c1_ok and c2_ok):
        print(f"[!] Warning: source PAC {tr.t('status_crc_bad')}", file=sys.stderr)
    if pac.has_erase_du():
        print(f"[!] Warning: {tr.t('erase_du_blocked')}", file=sys.stderr)

    extracted = pac.unpack(args.out_dir)
    print(f"Unpacked {len(extracted)} partition(s) to: {os.path.abspath(args.out_dir)}")
    print(f"Manifest: {os.path.join(os.path.abspath(args.out_dir), 'manifest.json')}")
    print("")
    for item in extracted:
        print(f"  [{item['idx']:>2}] {item['fid']:<20} -> {item['saved_name']:<28} "
              f"({item['size']:>10,} B)  {item['sha256'][:16]}")
    return 0


def _cmd_pack_extracted(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    res = build_pac_from_extracted(
        args.template,
        args.part_dir,
        args.out,
        allow_signed_replace=args.allow_signed_replace,
    )
    print(f"Packed PAC   : {res['out_path']}")
    print(f"Total Size   : {res['total_size']:,} bytes ({res['entry_count']} entries)")
    print(f"CRC-16/ARC   : ok={res['crc_ok']} (CRC1=0x{res['crc1']:04X}, CRC2=0x{res['crc2']:04X})")
    print(f"Golden Rule  : {'ENFORCED' if res['golden_rule_enforced'] else 'BYPASSED (--allow-signed-replace)'}")
    print(f"Unchanged    : {res['unchanged_count']} partition(s)")
    if res["replaced"]:
        print("Replaced     :")
        for item in res["replaced"]:
            print(f"  [{item['idx']:>2}] {item['fid']} ({item['fname']}): "
                  f"{item['old_size']:,} -> {item['new_size']:,} B")
    else:
        print("Replaced     : none (output identical to template)")
    print(f"\n{tr.t('erase_usernv_reminder')}")
    return 0


def _cmd_lang_list(args: argparse.Namespace, _tr: Translator, _parser: argparse.ArgumentParser) -> int:
    mmi_bytes, _, _ = _load_mmi_from_args(args.pac, args.mmi, strict_crc=False)
    entries = lang_entries(mmi_bytes)
    if not entries:
        print("No 'lang' section entries found.")
        return 0

    print(f"Compiled Languages ({len(entries)} slot(s)):")
    print(f"  {'Slot':>4}  {'ID':<10}  {'Offset':<10}  {'Name'}")
    print(f"  {'-'*4}  {'-'*10}  {'-'*10}  {'-'*20}")
    for ent in entries:
        name_disp = ent["name"] if ent["name"] else "<empty>"
        print(f"  {ent['slot']:>4}  0x{ent['id']:08X}  0x{ent['off']:08X}  {name_disp}")
    return 0


def _cmd_lang_rename(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    renames = _parse_lang_rename_specs(args.rename)
    mmi_bytes, pac, e_mmi = _load_mmi_from_args(args.pac, args.mmi, strict_crc=True)

    if pac is not None and pac.has_erase_du():
        raise PacSafetyError(tr.t("erase_du_blocked"))

    updated = mmi_bytes
    for slot, new_name in renames:
        updated = lang_rename(updated, slot, new_name)

    if pac is not None and e_mmi is not None:
        rebuilt = rebuild_pac(
            pac,
            {e_mmi["idx"]: updated},
            out_path=args.out,
            verify_golden_rule=True,
        )
        print(f"Saved renamed PAC : {args.out} ({rebuilt.total_size:,} B, crc_ok={rebuilt.crc_ok()})")
        print(tr.t("erase_usernv_reminder"))
    else:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "wb") as fh:
            fh.write(updated)
        print(f"Saved renamed MMIRes: {args.out} ({len(updated):,} B)")

    print("\nUpdated Language Slots:")
    for ent in lang_entries(updated):
        print(f"  [{ent['slot']}] id=0x{ent['id']:08X}  name={ent['name'] or '<empty>'}")
    return 0


def _cmd_t9_list(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    mmi_bytes, _, _ = _load_mmi_from_args(args.pac, args.mmi, strict_crc=False)
    blocks = t9_blocks(mmi_bytes)
    if not blocks:
        print("No Tegic XT9 dictionaries found.")
        return 0

    print(f"Detected XT9 Dictionaries ({len(blocks)}):")
    print(f"  {'Idx':>3}  {'ID':<4}  {'Code':<7}  {'Label':<18}  {'Start':<10}  {'DataLen':>9}  {'SlotLen':>9}  {'Keymap'}")
    print(f"  {'-'*3}  {'-'*4}  {'-'*7}  {'-'*18}  {'-'*10}  {'-'*9}  {'-'*9}  {'-'*24}")
    for blk in blocks:
        code = blk["lang_code"]
        label = tr.t(f"t9_{code}")
        dlen = f"{blk['data_len']:,}" if blk["data_len"] is not None else "?"
        slen = f"{blk['slot_len']:,}" if blk["slot_len"] is not None else "?"
        km = (blk["keymap"] or "").replace("\r", " ").replace("\n", " ")[:28]
        print(
            f"  {blk['index']:>3}  0x{blk['id']:02X}  {code:<7}  {label:<18}  "
            f"0x{blk['start']:08X}  {dlen:>9}  {slen:>9}  {km}"
        )
    return 0


def _cmd_t9_swap(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    pac = Pac(args.pac, strict_crc=True)
    if pac.has_erase_du():
        raise PacSafetyError(tr.t("erase_du_blocked"))
    e_mmi, dst_mmi = _load_pac_mmi(pac)
    src_mmi = _load_mmi_file_or_pac(args.src_mmi)

    new_mmi, report = t9_transplant(
        dst_mmi,
        src_mmi,
        args.dst_idx,
        args.src_idx,
        keep_dst_id=not args.no_keep_id,
    )
    rebuilt = rebuild_pac(
        pac,
        {e_mmi["idx"]: new_mmi},
        out_path=args.out,
        verify_golden_rule=True,
    )

    print("XT9 Transplant Complete:")
    print(f"  Source Slot  : #{report['src_index']} (lang={report['src_lang']}, id=0x{report['src_id']:02X})")
    print(f"  Target Slot  : #{report['dst_index']} (lang={report['dst_lang']}, written_id=0x{report['written_id']:02X})")
    print(f"  Payload Size : {report['src_data_len']:,} / {report['dst_slot_len']:,} B "
          f"(padding={report['pad_len']:,} B)")
    print(f"  Output PAC   : {args.out} ({rebuilt.total_size:,} B, crc_ok={rebuilt.crc_ok()})")
    print(f"\n{tr.t('erase_usernv_reminder')}")
    return 0


def _cmd_logo_list(args: argparse.Namespace, _tr: Translator, _parser: argparse.ArgumentParser) -> int:
    mmi_bytes, _, _ = _load_mmi_from_args(args.pac, args.mmi, strict_crc=False)
    recs = logo_tail(mmi_bytes)
    tests = {item["slot"]: item for item in logo_selftest(mmi_bytes)}

    print(f"Boot Logo Slots ({len(recs)}):")
    print(f"  {'Slot':>4}  {'Dims':<9}  {'Offset':<10}  {'Size':>9}  {'RLE':<5}  {'Order':<9}  {'SelfTest'}")
    print(f"  {'-'*4}  {'-'*9}  {'-'*10}  {'-'*9}  {'-'*5}  {'-'*9}  {'-'*8}")
    for rec in recs:
        dims = f"{rec['width']}x{rec['height']}"
        rle = "YES" if rec["compressed"] else "NO"
        order = "bottom-up" if rec["bottom_up"] else "top-down"
        ok = tests.get(rec["slot"], {}).get("round_trip", False)
        print(
            f"  {rec['slot']:>4}  {dims:<9}  0x{rec['off']:08X}  {rec['size']:>9,}  "
            f"{rle:<5}  {order:<9}  {'PASS' if ok else 'FAIL'}"
        )
    return 0


def _cmd_logo_export(args: argparse.Namespace, _tr: Translator, _parser: argparse.ArgumentParser) -> int:
    mmi_bytes, _, _ = _load_mmi_from_args(args.pac, args.mmi, strict_crc=False)
    recs = logo_tail(mmi_bytes)
    os.makedirs(args.out_dir, exist_ok=True)

    for rec in recs:
        sec = mmi_bytes[rec["off"]:rec["off"] + rec["size"]]
        hdr, rows = logo_decode(sec)
        out_png = os.path.join(
            args.out_dir,
            f"logo_slot_{rec['slot']}_{hdr['width']}x{hdr['height']}.png",
        )
        saved = logo_save_png(rows, out_png)
        print(f"Exported slot {rec['slot']} ({hdr['width']}x{hdr['height']}): {saved}")
    return 0


def _cmd_logo_set(args: argparse.Namespace, tr: Translator, parser: argparse.ArgumentParser) -> int:
    if args.mode == "image" and not args.image:
        parser.error("--image is required when --mode image")
    if args.mode == "black" and args.image:
        parser.error("--image cannot be used when --mode black")
    if args.image and not os.path.isfile(args.image):
        raise FileNotFoundError(f"Logo image file not found: {args.image}")

    pac = Pac(args.pac, strict_crc=True)
    if pac.has_erase_du():
        raise PacSafetyError(tr.t("erase_du_blocked"))
    e_mmi, mmi_bytes = _load_pac_mmi(pac)
    recs = logo_tail(mmi_bytes)

    if args.slot == "all":
        target_slots = [rec["slot"] for rec in recs]
    else:
        target_slots = [int(args.slot, 10)]

    slot_cfg: dict[str, Any] = (
        {"mode": "black"}
        if args.mode == "black"
        else {"mode": "image", "path": args.image, "fit": args.fit}
    )
    spec = {slot: dict(slot_cfg) for slot in target_slots}

    new_mmi, changes = logo_apply_to_mmi(mmi_bytes, spec)
    rebuilt = rebuild_pac(
        pac,
        {e_mmi["idx"]: new_mmi},
        out_path=args.out,
        verify_golden_rule=True,
    )

    print("Boot Logo Updated:")
    for ch in changes:
        print(
            f"  Slot {ch['slot']} ({ch['width']}x{ch['height']}): {ch['mode']} ({ch['detail']})  "
            f"{ch['old_size']:,} -> {ch['new_size']:,} B"
        )
    print(f"  Output PAC : {args.out} ({rebuilt.total_size:,} B, crc_ok={rebuilt.crc_ok()})")
    print(f"\n{tr.t('erase_usernv_reminder')}")
    return 0


def _cmd_phone_ports(_args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    ports = find_sprd_ports()
    if not ports:
        if bsl_transport.serial is None:
            print(tr.t("cli_missing_serial"), file=sys.stderr)
            return 1
        print(tr.t("usb_waiting"))
        return 0

    print(f"Detected SPRD/Unisoc Ports ({len(ports)}):")
    for p in ports:
        vid = f"0x{p['vid']:04X}" if p.get("vid") is not None else "-"
        pid = f"0x{p['pid']:04X}" if p.get("pid") is not None else "-"
        print(f"  {p['device']:<8}  {p.get('description') or '-':<36}  {vid}:{pid}  {p.get('hwid') or ''}")
    return 0


def _cmd_phone_backup(args: argparse.Namespace, _tr: Translator, parser: argparse.ArgumentParser) -> int:
    fdl1, fdl2, _ = _resolve_fdl_args(parser, args)
    res = op_backup(
        fdl1,
        fdl2,
        args.out_dir,
        nv_size=args.nv_size,
        log_cb=print,
        prog_cb=_make_progress_printer("Backup"),
    )
    print("\nBackup Summary:")
    print(f"  NV Path         : {res['nv_path']}")
    print(f"  RunNV Path      : {res['runnv_path'] or '-'}")
    print(f"  PhaseCheck Path : {res['phasecheck_path'] or '-'}")
    print(f"  NV SHA-256      : {res['nv_sha256']}")
    print(f"  NV Size / TLVs  : {res['nv_size']:,} B ({res['tlv_count']} items)")
    print(f"  Cal Fingerprint : {res['cal_fingerprint']} ({res['cal_blocks']} blocks)")
    for warn in res.get("warnings", []):
        print(f"  [!] Warning     : {warn}")
    return 0


def _cmd_phone_diagnose(args: argparse.Namespace, _tr: Translator, parser: argparse.ArgumentParser) -> int:
    fdl1, fdl2, _ = _resolve_fdl_args(parser, args)
    res = op_diagnose(
        fdl1,
        fdl2,
        args.out_dir,
        reference_dirs=args.ref_dir,
        nv_size=args.nv_size,
        log_cb=print,
        prog_cb=_make_progress_printer("Diagnose"),
    )
    pc = res.get("phasecheck") or {}
    print("\nDiagnosis Summary:")
    print(f"  Snapshot        : {res['snapshot_path']}")
    print(f"  NV SHA-256      : {res['nv_sha256']}")
    print(f"  Identity        : {res['identity']}")
    print(f"  Cal Fingerprint : {res['cal_fingerprint']} ({res['cal_blocks']} blocks)")
    print(f"  Cal Matches     : {len(res['cal_matches'])}")
    for match in res["cal_matches"]:
        tag = "same IMEI" if match.get("same_imei") else f"other IMEI: {match.get('imei1') or '?'}"
        print(f"    - {match.get('filename')} ({tag})")
    if pc:
        print(f"  PhaseCheck      : {pc.get('magic') or '-'} | {pc.get('summary') or '-'}")
        if pc.get("sn1") or pc.get("sn2"):
            print(f"  PhaseCheck SN   : sn1={pc.get('sn1') or '-'}, sn2={pc.get('sn2') or '-'}")
    for warn in res.get("warnings", []):
        print(f"  [!] Warning     : {warn}")
    return 0


def _cmd_phone_extract(args: argparse.Namespace, _tr: Translator, parser: argparse.ArgumentParser) -> int:
    fdl1, fdl2, xml_bytes = _resolve_fdl_args(parser, args)
    res = op_extract_rom(
        fdl1,
        fdl2,
        args.out_dir,
        full_dump=args.full,
        resume_dir=args.resume,
        xml_bytes=xml_bytes,
        nv_size=args.nv_size,
        log_cb=print,
        prog_cb=_make_progress_printer("Extract"),
    )
    print("\nExtraction Summary:")
    print(f"  Output Dir      : {res['out_dir']}")
    print(f"  Manifest        : {res['manifest_path']}")
    print(f"  Resumed         : {res['resumed']} (device_mismatch={res['device_mismatch']})")
    print(f"  Partitions      : {len(res['partitions'])}")
    if res.get("dhtb"):
        ok_cnt = sum(1 for v in res["dhtb"].values() if v.get("valid"))
        print(f"  DHTB Verified   : {ok_cnt}/{len(res['dhtb'])}")
    return 0


def _cmd_phone_restore(args: argparse.Namespace, _tr: Translator, parser: argparse.ArgumentParser) -> int:
    if not os.path.isfile(args.ref_nv):
        raise FileNotFoundError(f"Reference NV file not found: {args.ref_nv}")
    fdl1, fdl2, _ = _resolve_fdl_args(parser, args)
    dry_run = not args.confirm
    if dry_run:
        print("[DRY-RUN] Previewing NV restore without writing to flash (pass --confirm to apply).")

    res = op_restore_nv(
        fdl1,
        fdl2,
        args.ref_nv,
        args.mode,
        args.out_dir,
        erase_run=not args.no_erase_run,
        erase_user=args.erase_user,
        dry_run=dry_run,
        nv_size=args.nv_size,
        log_cb=print,
        prog_cb=_make_progress_printer("Restore"),
    )
    print("\nRestore Summary:")
    print(f"  Mode            : {res['mode']} (dry_run={res['dry_run']}, written={res['written']})")
    print(f"  Changed         : {len(res['changed_items'])} item(s), {res['changed_bytes']:,} byte(s)")
    print(f"  Erased Run/User : run={res['erased_run']}, user={res['erased_user']}")
    print(f"  Safety Backup   : {res['safety_backup']}")
    return 0


def _cmd_phone_reset_nv(args: argparse.Namespace, _tr: Translator, parser: argparse.ArgumentParser) -> int:
    erase_run = not args.no_erase_run
    erase_user = not args.no_erase_user
    if not erase_run and not erase_user:
        parser.error("Cannot disable both RunNV and UserNV erase")

    if not args.confirm:
        targets = " + ".join(
            name for flag, name in ((erase_run, "RunNV"), (erase_user, "UserNV")) if flag
        )
        print(
            f"Refusing to erase {targets} without --confirm. Re-run with --confirm to execute.",
            file=sys.stderr,
        )
        return 1

    fdl1, fdl2, _ = _resolve_fdl_args(parser, args)
    res = op_reset_nv_cache(
        fdl1,
        fdl2,
        erase_run=erase_run,
        erase_user=erase_user,
        log_cb=print,
        prog_cb=_make_progress_printer("ResetNV"),
    )
    print("\nReset NV Cache Summary:")
    print(f"  Erased RunNV  : {res['erased_run']}")
    print(f"  Erased UserNV : {res['erased_user']}")
    print(f"  Erase Size    : 0x{res['erase_size']:X}")
    return 0


def _cmd_phone_recover_imei(args: argparse.Namespace, tr: Translator, parser: argparse.ArgumentParser) -> int:
    print(tr.t("imei_disclaimer"))
    imei1 = args.imei1.strip()
    imei2 = args.imei2.strip()
    if not imei_luhn_ok(imei1):
        raise ValueError(f"IMEI1 failed 15-digit Luhn validation: {imei1!r}")
    if not imei_luhn_ok(imei2):
        raise ValueError(f"IMEI2 failed 15-digit Luhn validation: {imei2!r}")
    if imei1 == imei2:
        raise ValueError("IMEI1 and IMEI2 must be distinct")

    fdl1, fdl2, _ = _resolve_fdl_args(parser, args)
    dry_run = not args.confirm
    if dry_run:
        print("[DRY-RUN] Previewing IMEI recovery without writing to flash (pass --confirm to apply).")

    res = op_recover_imei(
        fdl1,
        fdl2,
        imei1,
        imei2,
        args.out_dir,
        erase_run=True,
        erase_user=args.erase_user,
        dry_run=dry_run,
        nv_size=args.nv_size,
        log_cb=print,
        prog_cb=_make_progress_printer("IMEI"),
    )
    print("\nIMEI Recovery Summary:")
    print(f"  Dry-Run / Written : dry_run={res['dry_run']}, written={res['written']}")
    print(f"  IMEI1             : {res['old_imei1']} -> {res['imei1']}")
    print(f"  IMEI2             : {res['old_imei2']} -> {res['imei2']}")
    print(f"  Changed Bytes     : {res['changed_bytes']:,}")
    print(f"  Erased Run/User   : run={res['erased_run']}, user={res['erased_user']}")
    print(f"  Safety Backup     : {res['safety_backup']}")
    return 0


def _cmd_gui(args: argparse.Namespace, tr: Translator, _parser: argparse.ArgumentParser) -> int:
    from .gui import launch_gui

    kwargs: dict[str, Any] = {"initial_pac": args.pac}
    try:
        params = inspect.signature(launch_gui).parameters
        if "lang" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["lang"] = tr.lang
    except (ValueError, TypeError):
        pass

    res = launch_gui(**kwargs)
    return int(res) if isinstance(res, int) else 0


# ---------------------------------------------------------------------------
# Parser construction
# ---------------------------------------------------------------------------
def _add_pac_or_mmi_group(parser: argparse.ArgumentParser) -> None:
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--pac", metavar="ROM.pac", help="Source .PAC firmware file")
    grp.add_argument("--mmi", metavar="PATH", help="Raw MMIRes (sres) binary file")


def _add_fdl_options(parser: argparse.ArgumentParser) -> None:
    grp = parser.add_argument_group("FDL Boot Source (provide --pac OR --fdl1 + --fdl2)")
    grp.add_argument("--pac", metavar="ROM.pac", help="Extract FDL1/FDL2/XML from a .PAC file")
    grp.add_argument("--fdl1", metavar="F1", help="Path to fdl1.bin")
    grp.add_argument("--fdl2", metavar="F2", help="Path to fdl2.bin")


def _build_parser(tr: Translator) -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    lang_parent = argparse.ArgumentParser(add_help=False)
    lang_parent.add_argument(
        "--lang",
        choices=SUPPORTED_CLI_LANGS,
        default=argparse.SUPPRESS,
        help="Interface language (he|en|es)",
    )

    root = argparse.ArgumentParser(
        prog="nokia-customizer",
        description=f"{APP_TITLE} — {tr.t('cli_desc')}",
        parents=[lang_parent],
    )
    root.add_argument("-V", "--version", action="version", version=f"%(prog)s {VERSION}")

    sub = root.add_subparsers(dest="command", metavar="COMMAND")
    sub_map: dict[str, argparse.ArgumentParser] = {}

    def add_cmd(
        name: str,
        help_text: str,
        handler: Callable[[argparse.Namespace, Translator, argparse.ArgumentParser], int],
    ) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text, description=help_text, parents=[lang_parent])
        sp.set_defaults(_handler=handler, _cmd_name=name)
        sub_map[name] = sp
        return sp

    # 1. info
    p = add_cmd("info", "Inspect .PAC metadata, partitions, CRCs, DHTB headers, and NV/MMIRes summary", _cmd_info)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input .PAC file")

    # 2. menu-show
    p = add_cmd("menu-show", "Show NV item 0x02A8 main menu applications", _cmd_menu_show)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input .PAC file")

    # 3. sites
    p = add_cmd("sites", "Inspect MMIRes structural anchors and block readiness", _cmd_sites)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input .PAC file")

    # 4. diff
    p = add_cmd("diff", "Compare two .PAC files across partitions, NV TLVs, and MMIRes", _cmd_diff)
    p.add_argument("--pac", required=True, metavar="A.pac", help="First .PAC file")
    p.add_argument("--pac2", required=True, metavar="B.pac", help="Second .PAC file")

    # 5. verify
    p = add_cmd("verify", "Verify Golden Rule SHA-256 integrity and CRC1/CRC2 between original and modified .PAC", _cmd_verify)
    p.add_argument("--pac", required=True, metavar="ORIG.pac", help="Original stock .PAC file")
    p.add_argument("--pac2", required=True, metavar="MOD.pac", help="Modified .PAC file")

    # 6. build
    p = add_cmd("build", "Build a customized .PAC enforcing Golden Rule SHA-256 verification", _cmd_build)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input stock .PAC file")
    p.add_argument("--out", required=True, metavar="OUT.pac", help="Output customized .PAC path")
    p.add_argument(
        "--block",
        action="extend",
        nargs="+",
        default=[],
        metavar="BLOCK",
        help="Structural block(s) to apply (browser, radio, icon24/snake, cloud, gradient)",
    )
    p.add_argument(
        "--menu",
        action="extend",
        nargs="+",
        default=[],
        metavar="HEX_ID",
        help="Explicit ordered menu app IDs in hex (e.g. 0x01 0x02 0x0C or 01,02,0C)",
    )
    p.add_argument(
        "--menu-add",
        action="extend",
        nargs="+",
        default=[],
        metavar="HEX_ID",
        help="App ID(s) in hex to append to the menu",
    )
    p.add_argument(
        "--menu-remove",
        action="extend",
        nargs="+",
        default=[],
        metavar="HEX_ID",
        help="App ID(s) in hex to remove from the menu",
    )
    p.add_argument("--kosher-preset", action="store_true", help="Apply standard kosher menu additions and removals")
    p.add_argument("--mmi", metavar="PATH", help="Optional externally edited MMIRes (sres) binary")
    p.add_argument(
        "--lang-rename",
        action="extend",
        nargs="+",
        default=[],
        metavar="SLOT:NAME",
        help="Rename compiled language display slot (ASCII, <= 19 chars)",
    )
    p.add_argument(
        "--t9-swap",
        action="extend",
        nargs="+",
        default=[],
        metavar="SRC:DST_IDX:SRC_IDX",
        help="Transplant XT9 dictionary from SRC (.pac or .bin) slot SRC_IDX into DST_IDX",
    )
    p.add_argument(
        "--logo",
        action="extend",
        nargs="+",
        default=[],
        metavar="SLOT:black|image=PATH",
        help="Customize boot logo slot (e.g. 0:black, 1:image=splash.png, all:black)",
    )
    p.add_argument("--logo-fit", choices=_LOGO_FITS, default="contain", help="Fit mode for --logo image=PATH")
    p.add_argument("--hide-hmd-logo", action="store_true", help="Blank boot splash slot(s) via RLE codec")
    p.add_argument("--allow-unverified", action="store_true", help="Allow adding unverified app IDs to menu")
    p.add_argument("--force", action="store_true", help="Allow overwriting --pac when --out points to the same file")

    # 7. unpack
    p = add_cmd("unpack", "Unpack all .PAC partitions and write manifest.json", _cmd_unpack)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input .PAC file")
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Destination directory")

    # 8. pack-extracted
    p = add_cmd("pack-extracted", "Repack a .PAC from extracted partitions and a template .PAC", _cmd_pack_extracted)
    p.add_argument("--template", required=True, metavar="BASE.pac", help="Template .PAC file")
    p.add_argument("--part-dir", required=True, metavar="DIR", help="Directory containing extracted partitions")
    p.add_argument("--out", required=True, metavar="OUT.pac", help="Output .PAC file")
    p.add_argument(
        "--allow-signed-replace",
        action="store_true",
        help="Permit replacing non-mutable partitions (still validates DHTB headers)",
    )

    # 9. lang-list
    p = add_cmd("lang-list", "List compiled UI language slots in MMIRes", _cmd_lang_list)
    _add_pac_or_mmi_group(p)

    # 10. lang-rename
    p = add_cmd("lang-rename", "Rename compiled UI language display slot(s)", _cmd_lang_rename)
    _add_pac_or_mmi_group(p)
    p.add_argument("--out", required=True, metavar="OUT", help="Output .PAC or MMIRes file")
    p.add_argument(
        "--rename",
        action="extend",
        nargs="+",
        required=True,
        metavar="SLOT:NAME",
        help="Language slot rename specification (ASCII, <= 19 chars)",
    )

    # 11. t9-list
    p = add_cmd("t9-list", "List detected XT9 predictive dictionaries in MMIRes", _cmd_t9_list)
    _add_pac_or_mmi_group(p)

    # 12. t9-swap
    p = add_cmd("t9-swap", "Transplant an XT9 dictionary into a destination .PAC", _cmd_t9_swap)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Destination .PAC file")
    p.add_argument("--src-mmi", required=True, metavar="SRC", help="Source MMIRes (.bin) or .PAC file")
    p.add_argument("--dst-idx", required=True, type=int, metavar="N", help="Destination T9 slot index")
    p.add_argument("--src-idx", required=True, type=int, metavar="M", help="Source T9 slot index")
    p.add_argument("--out", required=True, metavar="OUT.pac", help="Output .PAC file")
    p.add_argument("--no-keep-id", action="store_true", help="Copy source T9 language ID instead of preserving target ID")

    # 13. logo-list
    p = add_cmd("logo-list", "Inspect boot logo slots and run RLE codec self-test", _cmd_logo_list)
    _add_pac_or_mmi_group(p)

    # 14. logo-export
    p = add_cmd("logo-export", "Export boot logo slots to PNG files", _cmd_logo_export)
    _add_pac_or_mmi_group(p)
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Destination PNG directory")

    # 15. logo-set
    p = add_cmd("logo-set", "Replace boot logo slot(s) in a .PAC using the RGB565 RLE 0x1003 codec", _cmd_logo_set)
    p.add_argument("--pac", required=True, metavar="ROM.pac", help="Input .PAC file")
    p.add_argument("--out", required=True, metavar="OUT.pac", help="Output .PAC file")
    p.add_argument("--slot", required=True, choices=("0", "1", "all"), help="Target logo slot")
    p.add_argument("--mode", required=True, choices=("image", "black"), help="Replacement mode")
    p.add_argument("--image", metavar="PATH", help="Input image path (required for --mode image)")
    p.add_argument("--fit", choices=_LOGO_FITS, default="contain", help="Image fit mode")

    # 16. phone-ports
    add_cmd("phone-ports", "List detected Spreadtrum/Unisoc USB COM ports", _cmd_phone_ports)

    # 17. phone-backup
    p = add_cmd("phone-backup", "Back up live FixNV, RunNV, and PhaseCheck over USB/BSL", _cmd_phone_backup)
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Output backup directory")
    _add_fdl_options(p)
    p.add_argument("--nv-size", type=int, default=None, metavar="N", help="Expected NV size in bytes")

    # 18. phone-diagnose
    p = add_cmd("phone-diagnose", "Inspect live device identity, PhaseCheck, and RF calibration fingerprint", _cmd_phone_diagnose)
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Directory to store diagnostic snapshot")
    _add_fdl_options(p)
    p.add_argument(
        "--ref-dir",
        action="extend",
        nargs="+",
        default=[],
        metavar="DIR",
        help="Reference backup folder(s) to compare RF calibration fingerprints against",
    )
    p.add_argument("--nv-size", type=int, default=None, metavar="N", help="Expected NV size in bytes")

    # 19. phone-extract
    p = add_cmd("phone-extract", "Extract device flash partitions with resume and DHTB verification", _cmd_phone_extract)
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Parent output directory")
    _add_fdl_options(p)
    p.add_argument("--full", action="store_true", help="Extract all readable flash partitions instead of core set")
    p.add_argument("--resume", metavar="DIR", help="Existing extraction folder to resume safely")
    p.add_argument("--nv-size", type=int, default=None, metavar="N", help="Expected NV size in bytes")

    # 20. phone-restore
    p = add_cmd("phone-restore", "Restore NV items (cal, region, or full) from a FixNV backup (dry-run by default)", _cmd_phone_restore)
    p.add_argument("--ref-nv", required=True, metavar="REF.bin", help="Reference FixNV backup file")
    p.add_argument("--mode", required=True, choices=("cal", "region", "full"), help="Restore scope")
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Directory for pre-write safety backup")
    _add_fdl_options(p)
    p.add_argument("--erase-user", action="store_true", help="Also erase UserNV after writing FixNV")
    p.add_argument("--no-erase-run", action="store_true", help="Do not erase RunNV after writing FixNV")
    p.add_argument("--confirm", action="store_true", help="Write changes to flash (without this flag, dry-run only)")
    p.add_argument("--nv-size", type=int, default=None, metavar="N", help="Expected NV size in bytes")

    # 21. phone-reset-nv
    p = add_cmd("phone-reset-nv", "Erase RunNV and/or UserNV runtime cache without modifying FixNV", _cmd_phone_reset_nv)
    _add_fdl_options(p)
    p.add_argument("--no-erase-run", action="store_true", help="Skip erasing RunNV")
    p.add_argument("--no-erase-user", action="store_true", help="Skip erasing UserNV")
    p.add_argument("--confirm", action="store_true", help="Required confirmation to erase selected NV cache")

    # 22. phone-recover-imei
    p = add_cmd("phone-recover-imei", "Restore original factory IMEIs in FixNV after NVRAM loss (dry-run by default)", _cmd_phone_recover_imei)
    p.add_argument("--imei1", required=True, metavar="X", help="15-digit original IMEI 1")
    p.add_argument("--imei2", required=True, metavar="Y", help="15-digit original IMEI 2")
    p.add_argument("--out-dir", required=True, metavar="DIR", help="Directory for pre-write safety backup")
    _add_fdl_options(p)
    p.add_argument("--erase-user", action="store_true", help="Also erase UserNV after writing FixNV")
    p.add_argument("--confirm", action="store_true", help="Write changes to flash (without this flag, dry-run only)")
    p.add_argument("--nv-size", type=int, default=None, metavar="N", help="Expected NV size in bytes")

    # 23. gui
    p = add_cmd("gui", "Launch the desktop graphical user interface", _cmd_gui)
    p.add_argument("--pac", default=None, metavar="ROM.pac", help="Optional .PAC file to open at startup")

    return root, sub_map


def _handle_runtime_error(exc: Exception, tr: Translator) -> int:
    if isinstance(exc, BslCancelled):
        print("Operation cancelled.", file=sys.stderr)
        return 130
    if isinstance(exc, ImportError):
        name = (getattr(exc, "name", "") or "").lower()
        msg = str(exc).lower()
        if "pil" in name or "pillow" in msg or "pil" in msg:
            print(tr.t("cli_missing_pil"), file=sys.stderr)
            return 1
        if "serial" in name or "pyserial" in msg:
            print(tr.t("cli_missing_serial"), file=sys.stderr)
            return 1
    if isinstance(exc, RuntimeError) and "pyserial" in str(exc).lower():
        print(tr.t("cli_missing_serial"), file=sys.stderr)
        return 1
    print(f"Error: {exc}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning a process exit code."""
    _configure_stdio()
    arg_list = list(sys.argv[1:] if argv is None else argv)

    early_lang = _extract_early_lang(arg_list)
    tr = Translator(early_lang)
    root, sub_map = _build_parser(tr)

    try:
        args = root.parse_args(arg_list)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 1

    active_lang = getattr(args, "lang", None)
    if active_lang and active_lang != tr.lang:
        tr = Translator(active_lang)

    handler = getattr(args, "_handler", None)
    if handler is None:
        root.print_help()
        return 0

    cmd_parser = sub_map.get(getattr(args, "_cmd_name", ""), root)
    try:
        return int(handler(args, tr, cmd_parser))
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except (PacError, PacSafetyError, LogoError, BslCancelled, ValueError, LookupError, OSError, RuntimeError, ImportError) as exc:
        return _handle_runtime_error(exc, tr)
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and hasattr(stream, "flush"):
                try:
                    stream.flush()
                except Exception:
                    pass


__all__ = ["main"]


if __name__ == "__main__":
    raise SystemExit(main())

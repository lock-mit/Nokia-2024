# -*- coding: utf-8 -*-
"""High-level device operations over BSL for Unisoc UMS9117 feature phones.

Provides backup, diagnostics, NV transplant/restore, RunNV/UserNV cache reset,
IMEI recovery, and resumable ROM extraction with cross-device protection and
DHTB signature verification.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import threading
import time
from typing import Any, Callable

from . import bsl_transport, nv_engine, pac_core
from .bsl_transport import (
    DEFAULT_FLASH_PARTITIONS,
    DEFAULT_NV_SIZE,
    DEFAULT_READ_PARTITIONS,
    NV_ADDR,
    NV_ERASE_SIZE,
    PHASECHECK_ADDR,
    PHASECHECK_SIZE,
    RUNNV_ADDR,
    USERNV_ADDR,
    BslCancelled,
    open_bsl_session,
    partitions_from_xml,
)

NV_IMEI1_ITEM = getattr(nv_engine, "NV_IMEI1_ITEM", 0x0005)
NV_IMEI2_ITEM = getattr(nv_engine, "NV_IMEI2_ITEM", 0x0179)

SIGNED_PARTITIONS: tuple[str, ...] = (
    "boot0",
    "boot1",
    "EXEC_KERNEL_IMAGE",
    "EXEC_USER_IMAGE",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _emit_prog(prog_cb: Callable[[float], None] | None, ratio: float) -> None:
    if prog_cb is not None:
        prog_cb(max(0.0, min(1.0, float(ratio))))


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (ValueError, TypeError):
        return False
    if kwarg in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _safe_tag(value: str | None, fallback: str = "NO_IMEI") -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]", "", str(value or ""))
    return cleaned or fallback


def _resolve_nv_size(nv_size: int | None) -> int:
    return int(nv_size) if nv_size and int(nv_size) > 0 else DEFAULT_NV_SIZE


def _ident_get(ident: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in ident and ident[key] not in (None, ""):
            return ident[key]
    lower_map = {str(k).lower(): v for k, v in ident.items()}
    for key in keys:
        val = lower_map.get(key.lower())
        if val not in (None, ""):
            return val
    return None


def _get_cal_fingerprint(nv_obj: Any) -> tuple[str, int]:
    if hasattr(nv_obj, "cal_fingerprint"):
        res = nv_obj.cal_fingerprint()
    elif hasattr(nv_obj, "huella_calibracion"):
        res = nv_obj.huella_calibracion()
    else:
        return "", 0
    if isinstance(res, tuple):
        fp = str(res[0] or "")
        cnt = int(res[1] or 0) if len(res) > 1 else 0
        return fp, cnt
    return str(res or ""), 0


def _validate_fixnv(
    blob: bytes,
    expected_size: int | None = None,
    label: str = "NV",
    as_value_error: bool = False,
) -> Any:
    err_cls = ValueError if as_value_error else RuntimeError
    if not blob or len(blob) < 4:
        raise err_cls(f"{label} payload is empty or too short")
    if blob[:4] == b"VNTS":
        raise ValueError(
            f"{label} begins with 'VNTS' (RunNV journal), not a valid FixNV image"
        )
    if expected_size is not None and len(blob) != expected_size:
        raise err_cls(
            f"{label} size mismatch: {len(blob):,} bytes (expected {expected_size:,})"
        )
    nv_obj = nv_engine.NvItems(blob)
    if hasattr(nv_obj, "is_runnv") and nv_obj.is_runnv():
        raise ValueError(f"{label} has a RunNV header, not a valid FixNV image")
    items = getattr(nv_obj, "items", None)
    if not items:
        raise err_cls(f"{label} contains 0 valid TLV items")
    return nv_obj


def _read_nv_required(
    session: Any,
    nv_size: int,
    prog_cb: Callable[[float], None] | None = None,
) -> tuple[bytes, Any]:
    cb = (lambda done, total: _emit_prog(prog_cb, done / total if total else 1.0)) if prog_cb else None
    nv_bytes = session.read_flash(NV_ADDR, nv_size, progress_cb=cb)
    nv_obj = _validate_fixnv(nv_bytes, expected_size=nv_size, label="Live NV", as_value_error=False)
    return nv_bytes, nv_obj


def _read_phasecheck_best_effort(
    session: Any,
    log_cb: Callable[[str], None],
    warnings: list[str],
) -> bytes | None:
    try:
        if _supports_kwarg(session.read_flash, "allow_short"):
            data = session.read_flash(PHASECHECK_ADDR, PHASECHECK_SIZE, allow_short=True)
        else:
            data = session.read_flash(PHASECHECK_ADDR, PHASECHECK_SIZE)
        if data:
            return data
        msg = "PhaseCheck read returned 0 bytes"
        warnings.append(msg)
        log_cb(f"[!] Warning: {msg}")
        return None
    except BslCancelled:
        raise
    except Exception as exc:
        # Retry common smaller PhaseCheck sizes if full 128 KB probe failed
        for fallback_size in (0x10000, 0x8000, 0x4000, 0x1000):
            try:
                data = session.read_flash(PHASECHECK_ADDR, fallback_size)
                if data:
                    return data
            except BslCancelled:
                raise
            except Exception:
                continue
        msg = f"PhaseCheck read unavailable ({exc})"
        warnings.append(msg)
        log_cb(f"[!] Warning: {msg}")
        return None


def _safe_parse_phasecheck(data: bytes | None) -> dict[str, Any] | None:
    if not data or not hasattr(nv_engine, "parse_phasecheck"):
        return None
    try:
        return nv_engine.parse_phasecheck(data)
    except Exception:
        return None


def _log_nv_summary(nv_obj: Any, log_cb: Callable[[str], None]) -> tuple[dict[str, Any], str, int, dict[str, Any] | None]:
    ident = nv_obj.identity()
    for label, keys in (
        ("model", ("model", "modelo")),
        ("region", ("region",)),
        ("SKU", ("sku", "SKU")),
        ("firmware", ("firmware",)),
        ("bands_3g", ("bands_3g", "bandas3G")),
        ("IMEI1", ("imei1", "IMEI1")),
        ("IMEI2", ("imei2", "IMEI2")),
    ):
        val = _ident_get(ident, *keys)
        if val is not None:
            log_cb(f"    {label:12s}: {val}")
    cal_fp, cal_blocks = _get_cal_fingerprint(nv_obj)
    log_cb(f"    {'cal_fp':12s}: {cal_fp[:32]} ({cal_blocks} blocks)")
    menu = None
    if hasattr(nv_obj, "read_menu"):
        try:
            menu = nv_obj.read_menu()
        except Exception:
            menu = None
    if menu and isinstance(menu, dict) and menu.get("ids") is not None:
        log_cb("    " + f"{'menu':12s}: " + " ".join(f"{x:02X}" for x in menu["ids"]))
    return ident, cal_fp, cal_blocks, menu


def _save_backup_file(
    out_dir: str,
    imei: str | None,
    suffix: str,
    payload: bytes,
    ts: str,
) -> str:
    os.makedirs(out_dir, exist_ok=True)
    tag = _safe_tag(imei)
    path = os.path.join(out_dir, f"BACKUP_{tag}_{ts}_{suffix}.bin")
    with open(path, "wb") as fh:
        fh.write(payload)
    return path


def _diff_nv_items(before_blob: bytes, after_blob: bytes) -> list[int]:
    old_obj = nv_engine.NvItems(before_blob)
    new_obj = nv_engine.NvItems(after_blob)
    changed: list[int] = []
    all_ids = sorted(set(old_obj.items.keys()) | set(new_obj.items.keys()))
    for iid in all_ids:
        if old_obj.get(iid) != new_obj.get(iid):
            changed.append(iid)
    return changed


def _run_nv_transplant(
    live_nv: bytes,
    ref_nv: bytes,
    mode: str,
    log_cb: Callable[[str], None],
) -> tuple[bytes, list[Any]]:
    mode_norm = (mode or "").strip().lower()
    if mode_norm not in ("cal", "region", "full"):
        raise ValueError(f"Invalid NV restore mode: {mode!r} (expected 'cal', 'region', or 'full')")

    if mode_norm == "full":
        new_blob = bytes(ref_nv)
        if len(new_blob) != len(live_nv):
            raise RuntimeError(
                f"NV restore changed size ({len(new_blob):,} vs {len(live_nv):,})"
            )
        return new_blob, _diff_nv_items(live_nv, new_blob)

    dst_obj = nv_engine.NvItems(live_nv)
    ref_obj = nv_engine.NvItems(ref_nv)
    cal_ids = getattr(nv_engine, "NV_CAL_ITEMS", None)
    reg_ids = getattr(nv_engine, "NV_REGION_ITEMS", None)

    sig = inspect.signature(nv_engine.NvItems.transplant)
    params = sig.parameters
    if "item_ids" in params or "protect_identity" in params:
        if mode_norm == "cal":
            res = dst_obj.transplant(ref_obj, item_ids=cal_ids, protect_identity=False)
        else:
            res = dst_obj.transplant(ref_obj, item_ids=reg_ids, protect_identity=True)
        new_blob = bytes(dst_obj.blob)
        changed_items = list(res.get("changed_items", [])) if isinstance(res, dict) else []
    else:
        call_kwargs: dict[str, Any] = {}
        if "log_cb" in params:
            call_kwargs["log_cb"] = log_cb
        if "mode" in params:
            call_kwargs["mode"] = mode_norm
            res = dst_obj.transplant(ref_nv, **call_kwargs)
        else:
            res = dst_obj.transplant(ref_nv, mode_norm, **call_kwargs)
        new_blob = bytes(res[0]) if isinstance(res, tuple) else bytes(dst_obj.blob)
        changed_items = list(res[1]) if isinstance(res, tuple) and len(res) > 1 else []

    if len(new_blob) != len(live_nv):
        raise RuntimeError(
            f"NV transplant changed size ({len(new_blob):,} vs {len(live_nv):,})"
        )
    if not changed_items:
        changed_items = _diff_nv_items(live_nv, new_blob)
    return new_blob, changed_items


def _verify_dhtb_file(path: str) -> dict[str, Any]:
    with open(path, "rb") as fh:
        blob = fh.read()
    file_size = len(blob)
    try:
        res = pac_core.dhtb_verify(blob)
    except TypeError:
        res = pac_core.dhtb_verify(path)

    if isinstance(res, dict):
        valid = bool(res.get("valid", res.get("ok", False)))
        total = res.get("total_size") or res.get("total") or res.get("declared_size")
        err = None if valid else (res.get("error") or res.get("err") or res.get("detail"))
        return {
            "valid": valid,
            "total_size": int(total) if total is not None else None,
            "file_size": file_size,
            "error": err,
        }
    if isinstance(res, tuple):
        first = res[0]
        err = res[1] if len(res) > 1 else None
        if isinstance(first, bool):
            return {
                "valid": first and err is None,
                "total_size": file_size if first else None,
                "file_size": file_size,
                "error": err,
            }
        return {
            "valid": bool(first) and err is None,
            "total_size": int(first) if first is not None else None,
            "file_size": file_size,
            "error": err,
        }
    return {
        "valid": bool(res),
        "total_size": int(res) if isinstance(res, int) and not isinstance(res, bool) else None,
        "file_size": file_size,
        "error": None if res else "DHTB verification failed",
    }


def _validate_imei_pair(imei1: str, imei2: str) -> tuple[str, str]:
    luhn_fn = getattr(nv_engine, "imei_luhn_ok", None) or getattr(nv_engine, "imei_luhn")
    c1 = (imei1 or "").strip()
    c2 = (imei2 or "").strip()
    for label, val in (("IMEI1", c1), ("IMEI2", c2)):
        if not re.fullmatch(r"\d{15}", val):
            raise ValueError(f"{label} ({val!r}) must be exactly 15 digits")
        if not luhn_fn(val):
            raise ValueError(f"{label} ({val}) failed Luhn check digit validation")
    if c1 == c2:
        raise ValueError("IMEI1 and IMEI2 must be distinct")
    return c1, c2


# ---------------------------------------------------------------------------
# Public device operations
# ---------------------------------------------------------------------------
def op_backup(
    fdl1: bytes | str,
    fdl2: bytes | str,
    out_dir: str,
    nv_size: int | None = None,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Read and back up NV (0x90000001), RunNV (0x90000003), and PhaseCheck (0x90000002)."""
    target_nv_size = _resolve_nv_size(nv_size)
    os.makedirs(out_dir, exist_ok=True)
    warnings: list[str] = []

    run_nv: bytes | None = None
    phasecheck: bytes | None = None

    with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
        log_cb("Reading NV (0x90000001)...")
        nv_bytes, nv_obj = _read_nv_required(session, target_nv_size, prog_cb=prog_cb)

        log_cb("Reading RunNV (0x90000003, best-effort)...")
        try:
            if _supports_kwarg(session.read_flash, "allow_short"):
                run_nv = session.read_flash(RUNNV_ADDR, target_nv_size, allow_short=True)
            else:
                run_nv = session.read_flash(RUNNV_ADDR, target_nv_size)
            if not run_nv:
                msg = "RunNV read returned 0 bytes"
                warnings.append(msg)
                log_cb(f"[!] Warning: {msg}")
                run_nv = None
            elif len(run_nv) != target_nv_size:
                msg = f"RunNV read incomplete ({len(run_nv):,}/{target_nv_size:,} bytes)"
                warnings.append(msg)
                log_cb(f"[!] Warning: {msg}")
        except BslCancelled:
            raise
        except Exception as exc:
            msg = f"RunNV read failed ({exc})"
            warnings.append(msg)
            log_cb(f"[!] Warning: {msg}")
            run_nv = None

        log_cb("Reading PhaseCheck (0x90000002, best-effort)...")
        phasecheck = _read_phasecheck_best_effort(session, log_cb, warnings)

        session.normal_reset()

    log_cb("")
    ident, cal_fp, cal_blocks, menu = _log_nv_summary(nv_obj, log_cb)
    imei1 = _ident_get(ident, "imei1", "IMEI1")
    ts = time.strftime("%Y%m%d_%H%M%S")

    nv_path = _save_backup_file(out_dir, imei1, "NV", nv_bytes, ts)
    nv_sha = hashlib.sha256(nv_bytes).hexdigest()
    log_cb(f"\n[+] NV backup saved: {os.path.basename(nv_path)}")
    log_cb(f"    SHA-256: {nv_sha}")

    runnv_path: str | None = None
    if run_nv:
        runnv_path = _save_backup_file(out_dir, imei1, "RunNV", run_nv, ts)
        log_cb(f"[+] RunNV backup saved: {os.path.basename(runnv_path)}")

    pc_path: str | None = None
    if phasecheck:
        pc_path = _save_backup_file(out_dir, imei1, "PhaseCheck", phasecheck, ts)
        log_cb(f"[+] PhaseCheck backup saved: {os.path.basename(pc_path)}")

    return {
        "nv_path": nv_path,
        "runnv_path": runnv_path,
        "phasecheck_path": pc_path,
        "nv_sha256": nv_sha,
        "nv_size": len(nv_bytes),
        "tlv_count": len(nv_obj.items),
        "identity": ident,
        "cal_fingerprint": cal_fp,
        "cal_blocks": cal_blocks,
        "menu": menu,
        "phasecheck": _safe_parse_phasecheck(phasecheck),
        "warnings": warnings,
    }


def _collect_reference_nv_files(dirs: tuple[str, ...] | list[str], exclude_path: str) -> list[str]:
    excl_norm = os.path.normcase(os.path.abspath(exclude_path))
    found: list[str] = []
    seen_files: set[str] = set()
    for root in dirs:
        if not root or not os.path.isdir(root):
            continue
        abs_root = os.path.abspath(root)
        for cur_dir, _, filenames in os.walk(abs_root):
            rel = os.path.relpath(cur_dir, abs_root)
            depth = 0 if rel == "." else len(rel.split(os.sep))
            if depth > 2:
                continue
            for fname in sorted(filenames):
                if not fname.lower().endswith(".bin"):
                    continue
                fpath = os.path.join(cur_dir, fname)
                norm = os.path.normcase(os.path.abspath(fpath))
                if norm == excl_norm or norm in seen_files:
                    continue
                seen_files.add(norm)
                found.append(fpath)
    return found


def op_diagnose(
    fdl1: bytes | str,
    fdl2: bytes | str,
    out_dir: str,
    reference_dirs: tuple[str, ...] | list[str] = (),
    nv_size: int | None = None,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Read live NV and PhaseCheck, inspect identity/calibration, and compare backups."""
    target_nv_size = _resolve_nv_size(nv_size)
    os.makedirs(out_dir, exist_ok=True)
    warnings: list[str] = []

    with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
        log_cb("Reading live NV (0x90000001)...")
        nv_bytes, nv_obj = _read_nv_required(session, target_nv_size, prog_cb=prog_cb)
        log_cb("Reading PhaseCheck (0x90000002, best-effort)...")
        pc_bytes = _read_phasecheck_best_effort(session, log_cb, warnings)
        session.normal_reset()

    log_cb("")
    ident, cal_fp, cal_blocks, menu = _log_nv_summary(nv_obj, log_cb)
    live_imei1 = _ident_get(ident, "imei1", "IMEI1")
    pc_parsed = _safe_parse_phasecheck(pc_bytes)

    ts = time.strftime("%Y%m%d_%H%M%S")
    diag_path = os.path.join(out_dir, f"DIAG_{ts}_NV.bin")
    with open(diag_path, "wb") as fh:
        fh.write(nv_bytes)
    log_cb(f"\n[+] Diagnostic snapshot saved: {os.path.basename(diag_path)}")

    scan_dirs = list(reference_dirs) + [out_dir]
    cal_matches: list[dict[str, Any]] = []
    if cal_fp and cal_blocks > 0:
        for ref_path in _collect_reference_nv_files(scan_dirs, diag_path):
            try:
                if os.path.getsize(ref_path) != target_nv_size:
                    continue
                with open(ref_path, "rb") as rf:
                    ref_blob = rf.read()
                if ref_blob[:4] == b"VNTS":
                    continue
                ref_obj = nv_engine.NvItems(ref_blob)
                if not getattr(ref_obj, "items", None):
                    continue
                ref_fp, ref_blocks = _get_cal_fingerprint(ref_obj)
                if ref_blocks > 0 and ref_fp == cal_fp:
                    ref_ident = ref_obj.identity()
                    ref_imei1 = _ident_get(ref_ident, "imei1", "IMEI1")
                    cal_matches.append({
                        "path": ref_path,
                        "filename": os.path.basename(ref_path),
                        "imei1": ref_imei1,
                        "same_imei": bool(live_imei1 and ref_imei1 and live_imei1 == ref_imei1),
                    })
            except Exception:
                continue

    if cal_matches:
        log_cb("\n  Calibration fingerprint matches:")
        for m in cal_matches:
            tag = "same IMEI" if m["same_imei"] else f"different IMEI: {m['imei1'] or '?'}"
            log_cb(f"    - {m['filename']} ({tag})")
    else:
        log_cb("\n  No matching calibration fingerprint found in reference directories.")

    return {
        "snapshot_path": diag_path,
        "nv_sha256": hashlib.sha256(nv_bytes).hexdigest(),
        "nv_size": len(nv_bytes),
        "tlv_count": len(nv_obj.items),
        "identity": ident,
        "menu": menu,
        "cal_fingerprint": cal_fp,
        "cal_blocks": cal_blocks,
        "cal_matches": cal_matches,
        "phasecheck": pc_parsed,
        "warnings": warnings,
    }


def op_restore_nv(
    fdl1: bytes | str,
    fdl2: bytes | str,
    ref_nv_path: str,
    mode: str,
    out_dir: str,
    erase_run: bool = True,
    erase_user: bool = False,
    dry_run: bool = False,
    nv_size: int | None = None,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Restore/transplant NV items ('cal', 'region', or 'full') from a FixNV backup."""
    mode_norm = (mode or "").strip().lower()
    if mode_norm not in ("cal", "region", "full"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'cal', 'region', or 'full'")

    target_nv_size = _resolve_nv_size(nv_size)
    with open(ref_nv_path, "rb") as fh:
        ref_bytes = fh.read()
    _validate_fixnv(
        ref_bytes,
        expected_size=target_nv_size,
        label=os.path.basename(ref_nv_path),
        as_value_error=True,
    )

    os.makedirs(out_dir, exist_ok=True)
    with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
        log_cb("Reading live NV before restore...")
        live_nv, live_obj = _read_nv_required(session, target_nv_size)
        live_ident = live_obj.identity()
        live_imei1 = _ident_get(live_ident, "imei1", "IMEI1")

        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_path = _save_backup_file(out_dir, live_imei1, "PRE_RESTORE_NV", live_nv, ts)
        log_cb(f"[+] Safety backup saved: {os.path.basename(backup_path)}")

        new_nv, changed_items = _run_nv_transplant(live_nv, ref_bytes, mode_norm, log_cb)
        changed_bytes = sum(1 for a, b in zip(live_nv, new_nv) if a != b)
        log_cb(f"    Mode: {mode_norm} | Changed items: {len(changed_items)} | Changed bytes: {changed_bytes:,}")

        if dry_run or changed_bytes == 0:
            reason = "dry-run requested" if dry_run else "0 bytes differ"
            log_cb(f"Skipping flash write ({reason}).")
            session.normal_reset()
            return {
                "written": False,
                "dry_run": bool(dry_run),
                "mode": mode_norm,
                "changed_items": changed_items,
                "changed_bytes": changed_bytes,
                "erased_run": False,
                "erased_user": False,
                "safety_backup": backup_path,
                "identity_after": _identity_safe(new_nv),
            }

        log_cb("Writing updated NV (0x90000001)...")
        write_cb = (lambda done, total: _emit_prog(prog_cb, done / total if total else 1.0)) if prog_cb else None
        session.write_flash(NV_ADDR, new_nv, progress_cb=write_cb, label="NV")

        if erase_run:
            log_cb("Erasing RunNV (0x90000003)...")
            session.erase_flash(RUNNV_ADDR, NV_ERASE_SIZE, label="RunNV")
        if erase_user:
            log_cb("Erasing UserNV (0x9000001A)...")
            session.erase_flash(USERNV_ADDR, NV_ERASE_SIZE, label="UserNV")

        session.normal_reset()
        return {
            "written": True,
            "dry_run": False,
            "mode": mode_norm,
            "changed_items": changed_items,
            "changed_bytes": changed_bytes,
            "erased_run": bool(erase_run),
            "erased_user": bool(erase_user),
            "safety_backup": backup_path,
            "identity_after": _identity_safe(new_nv),
        }


def _identity_safe(blob: bytes) -> dict[str, Any]:
    try:
        return nv_engine.NvItems(blob).identity()
    except Exception:
        return {}


def op_reset_nv_cache(
    fdl1: bytes | str,
    fdl2: bytes | str,
    erase_run: bool = True,
    erase_user: bool = True,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Erase RunNV (0x90000003) and/or UserNV (0x9000001A) without touching FixNV."""
    if not erase_run and not erase_user:
        raise ValueError("At least one of erase_run or erase_user must be True")

    total_steps = (1 if erase_run else 0) + (1 if erase_user else 0)
    done_steps = 0

    with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
        if erase_run:
            log_cb("Erasing RunNV (0x90000003)...")
            session.erase_flash(RUNNV_ADDR, NV_ERASE_SIZE, label="RunNV")
            done_steps += 1
            _emit_prog(prog_cb, done_steps / total_steps)
        if erase_user:
            log_cb("Erasing UserNV (0x9000001A)...")
            session.erase_flash(USERNV_ADDR, NV_ERASE_SIZE, label="UserNV")
            done_steps += 1
            _emit_prog(prog_cb, done_steps / total_steps)
        session.normal_reset()

    return {
        "erased_run": bool(erase_run),
        "erased_user": bool(erase_user),
        "erase_size": NV_ERASE_SIZE,
    }


def op_recover_imei(
    fdl1: bytes | str,
    fdl2: bytes | str,
    imei1: str,
    imei2: str,
    out_dir: str,
    erase_run: bool = True,
    erase_user: bool = False,
    dry_run: bool = False,
    nv_size: int | None = None,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Validate IMEIs, patch NV items 0x0005 & 0x0179 after safety backup, and flash."""
    clean_imei1, clean_imei2 = _validate_imei_pair(imei1, imei2)
    target_nv_size = _resolve_nv_size(nv_size)
    os.makedirs(out_dir, exist_ok=True)

    with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
        log_cb("Reading live NV before IMEI recovery...")
        live_nv, nv_obj = _read_nv_required(session, target_nv_size)
        live_ident = nv_obj.identity()
        cur_imei1 = _ident_get(live_ident, "imei1", "IMEI1")

        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_path = _save_backup_file(out_dir, cur_imei1, "PRE_IMEI_NV", live_nv, ts)
        log_cb(f"[+] Safety backup saved: {os.path.basename(backup_path)}")

        for iid in (NV_IMEI1_ITEM, NV_IMEI2_ITEM):
            if iid not in nv_obj.items or nv_obj.items[iid][0] != 8:
                raise RuntimeError(
                    f"NV item 0x{iid:04X} missing or unexpected length (expected 8 bytes)"
                )

        old_imei1 = nv_engine.imei_decode(nv_obj.get(NV_IMEI1_ITEM) or b"")
        old_imei2 = nv_engine.imei_decode(nv_obj.get(NV_IMEI2_ITEM) or b"")

        nv_obj.set(NV_IMEI1_ITEM, nv_engine.imei_encode(clean_imei1))
        nv_obj.set(NV_IMEI2_ITEM, nv_engine.imei_encode(clean_imei2))
        log_cb(f"    item 0x{NV_IMEI1_ITEM:04X} (IMEI1): {old_imei1} -> {clean_imei1}")
        log_cb(f"    item 0x{NV_IMEI2_ITEM:04X} (IMEI2): {old_imei2} -> {clean_imei2}")

        out_nv = bytes(nv_obj.blob)
        changed_bytes = sum(1 for a, b in zip(live_nv, out_nv) if a != b)
        log_cb(f"    Changed bytes: {changed_bytes:,} / {len(live_nv):,}")

        if dry_run:
            log_cb("Dry-run enabled; skipping flash write.")
            session.normal_reset()
            return {
                "written": False,
                "dry_run": True,
                "luhn_valid": True,
                "old_imei1": old_imei1,
                "old_imei2": old_imei2,
                "imei1": clean_imei1,
                "imei2": clean_imei2,
                "changed_bytes": changed_bytes,
                "erased_run": False,
                "erased_user": False,
                "safety_backup": backup_path,
            }

        log_cb("Writing NV with updated IMEIs (0x90000001)...")
        write_cb = (lambda done, total: _emit_prog(prog_cb, done / total if total else 1.0)) if prog_cb else None
        session.write_flash(NV_ADDR, out_nv, progress_cb=write_cb, label="NV")

        if erase_run:
            log_cb("Erasing RunNV (0x90000003)...")
            session.erase_flash(RUNNV_ADDR, NV_ERASE_SIZE, label="RunNV")
        if erase_user:
            log_cb("Erasing UserNV (0x9000001A)...")
            session.erase_flash(USERNV_ADDR, NV_ERASE_SIZE, label="UserNV")

        session.normal_reset()
        return {
            "written": True,
            "dry_run": False,
            "luhn_valid": True,
            "old_imei1": old_imei1,
            "old_imei2": old_imei2,
            "imei1": clean_imei1,
            "imei2": clean_imei2,
            "changed_bytes": changed_bytes,
            "erased_run": bool(erase_run),
            "erased_user": bool(erase_user),
            "safety_backup": backup_path,
        }


# ---------------------------------------------------------------------------
# Resumable ROM partition extraction with cross-device guard & DHTB check
# ---------------------------------------------------------------------------
def _load_manifest(path: str) -> dict[str, Any] | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("partitions", [])
            return data
    except Exception:
        return None
    return None


def _save_manifest(path: str, manifest: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)


def _prev_identity_from_resume(resume_dir: str, prev_manifest: dict[str, Any] | None) -> tuple[str | None, str | None]:
    prev_imei = prev_manifest.get("imei") if prev_manifest else None
    prev_cal = prev_manifest.get("cal_fingerprint") if prev_manifest else None
    if not prev_imei or not prev_cal:
        prev_nv_file = os.path.join(resume_dir, "nv.bin")
        if os.path.isfile(prev_nv_file):
            try:
                with open(prev_nv_file, "rb") as fh:
                    blob = fh.read()
                if blob[:4] != b"VNTS":
                    prev_obj = nv_engine.NvItems(blob)
                    if getattr(prev_obj, "items", None):
                        ident = prev_obj.identity()
                        prev_imei = prev_imei or _ident_get(ident, "imei1", "IMEI1")
                        fp, blocks = _get_cal_fingerprint(prev_obj)
                        if blocks > 0:
                            prev_cal = prev_cal or fp
            except Exception:
                pass
    return prev_imei, prev_cal


def op_extract_rom(
    fdl1: bytes | str,
    fdl2: bytes | str,
    out_dir: str,
    full_dump: bool = False,
    resume_dir: str | None = None,
    xml_bytes: bytes | None = None,
    nv_size: int | None = None,
    log_cb: Callable[[str], None] = print,
    prog_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Extract ROM partitions with live-NV cross-device verification and DHTB check.

    Even when ``resume_dir`` already contains ``nv.bin``, always reads live NV
    from the connected device first and verifies IMEI/calibration against
    ``resume_dir/manifest.json``. If a different device is connected, creates a
    fresh extraction directory instead of mixing partitions across devices.
    """
    target_nv_size = _resolve_nv_size(nv_size)
    os.makedirs(out_dir, exist_ok=True)

    if xml_bytes:
        xml_map = partitions_from_xml(xml_bytes)
        part_list: list[tuple[str, int, int]] = [
            (name, addr, size)
            for name, addr, size, _ in xml_map
            if full_dump or name in DEFAULT_FLASH_PARTITIONS
        ]
    else:
        part_list = [
            (name, addr, size)
            for name, addr, size in DEFAULT_READ_PARTITIONS
            if full_dump or name in DEFAULT_FLASH_PARTITIONS
        ]

    # Honor explicit nv_size hint for nv/runnv partitions
    normalized_parts: list[tuple[str, int, int]] = []
    for name, addr, size in part_list:
        if addr in (NV_ADDR, RUNNV_ADDR):
            normalized_parts.append((name, addr, target_nv_size))
        else:
            normalized_parts.append((name, addr, size))
    part_list = normalized_parts

    dest_dir: str | None = None
    manifest_path: str | None = None
    manifest: dict[str, Any] = {
        "timestamp": time.strftime("%Y%m%d_%H%M%S"),
        "full_dump": bool(full_dump),
        "partitions": [],
    }
    resumed = False
    device_mismatch = False
    live_imei: str | None = None
    live_cal: str = ""
    dhtb_results: dict[str, dict[str, Any]] = {}

    try:
        with open_bsl_session(fdl1, fdl2, log_cb=log_cb, cancel_event=cancel_event) as session:
            # ALWAYS read live NV first so resuming can never mix devices
            log_cb("Reading live NV for device identity verification...")
            live_nv, live_obj = _read_nv_required(session, target_nv_size)
            live_ident = live_obj.identity()
            live_imei = _ident_get(live_ident, "imei1", "IMEI1")
            live_model = _ident_get(live_ident, "model", "modelo")
            live_cal, live_cal_blocks = _get_cal_fingerprint(live_obj)
            log_cb(f"    Connected device IMEI: {live_imei or 'unknown'}")

            prev_manifest: dict[str, Any] | None = None
            if resume_dir:
                prev_manifest = _load_manifest(os.path.join(resume_dir, "manifest.json"))
                prev_imei, prev_cal = _prev_identity_from_resume(resume_dir, prev_manifest)
                imei_diff = bool(prev_imei is not None and live_imei != prev_imei)
                cal_diff = bool(prev_cal is not None and live_cal_blocks > 0 and live_cal != prev_cal)
                if imei_diff or cal_diff:
                    device_mismatch = True
                    log_cb(
                        f"[!] Device mismatch detected (resume IMEI={prev_imei or '?'} vs live IMEI={live_imei or '?'}); "
                        "creating a fresh extraction directory."
                    )
                    dest_dir = os.path.join(
                        out_dir,
                        f"EXTRACT_{_safe_tag(live_imei, 'DEVICE')}_{time.strftime('%Y%m%d_%H%M%S')}",
                    )
                else:
                    resumed = True
                    dest_dir = resume_dir
                    if prev_manifest is not None:
                        manifest = prev_manifest
            else:
                dest_dir = os.path.join(
                    out_dir,
                    f"EXTRACT_{_safe_tag(live_imei, 'DEVICE')}_{time.strftime('%Y%m%d_%H%M%S')}",
                )

            os.makedirs(dest_dir, exist_ok=True)
            manifest_path = os.path.join(dest_dir, "manifest.json")
            manifest["imei"] = live_imei
            manifest["model"] = live_model
            manifest["cal_fingerprint"] = live_cal
            manifest.setdefault("partitions", [])

            prev_states = {
                p.get("name"): p.get("status")
                for p in manifest.get("partitions", [])
                if isinstance(p, dict)
            }

            # Save freshly read NV whenever nv is part of the target map
            if any(addr == NV_ADDR or name == "nv" for name, addr, _ in part_list):
                nv_out = os.path.join(dest_dir, "nv.bin")
                with open(nv_out, "wb") as fh:
                    fh.write(live_nv)
                nv_sha = hashlib.sha256(live_nv).hexdigest()
                manifest["partitions"] = [
                    p for p in manifest["partitions"] if p.get("name") != "nv"
                ]
                manifest["partitions"].append({
                    "name": "nv",
                    "address": f"0x{NV_ADDR:08X}",
                    "max_size": target_nv_size,
                    "read_size": len(live_nv),
                    "status": "read",
                    "sha256": nv_sha,
                })
                _save_manifest(manifest_path, manifest)

            pending: list[tuple[str, int, int]] = []
            for name, addr, max_size in part_list:
                if addr == NV_ADDR or name == "nv":
                    continue
                part_file = os.path.join(dest_dir, f"{name}.bin")
                if resumed:
                    if os.path.isfile(part_file) and os.path.getsize(part_file) > 0:
                        log_cb(f"    {name}: already present, skipping")
                        continue
                    if prev_states.get(name) == "no_data":
                        log_cb(f"    {name}: previously empty on device, skipping")
                        continue
                pending.append((name, addr, max_size))

            consecutive_errors = 0
            total_pending = len(pending)
            allow_short_read = _supports_kwarg(session.read_flash, "allow_short")

            for idx, (name, addr, max_size) in enumerate(pending, 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise BslCancelled("Extraction cancelled")

                log_cb(f"[{idx}/{total_pending}] {name} (0x{addr:08X}, up to {max_size:,} bytes)")

                def _part_prog(done: int, total: int, cur_idx: int = idx) -> None:
                    frac = (done / total) if total else 1.0
                    _emit_prog(prog_cb, (cur_idx - 1 + frac) / max(total_pending, 1))

                data = b""
                read_failed_err: str | None = None
                try:
                    if allow_short_read:
                        data = session.read_flash(
                            addr, max_size, progress_cb=_part_prog, allow_short=True
                        )
                    else:
                        data = session.read_flash(addr, max_size, progress_cb=_part_prog)
                except BslCancelled:
                    raise
                except Exception as exc:
                    read_failed_err = str(exc)

                manifest["partitions"] = [
                    p for p in manifest["partitions"] if p.get("name") != name
                ]
                if data:
                    out_file = os.path.join(dest_dir, f"{name}.bin")
                    with open(out_file, "wb") as fh:
                        fh.write(data)
                    sha = hashlib.sha256(data).hexdigest()
                    log_cb(f"    {len(data):,} bytes  {sha[:16]}")
                    manifest["partitions"].append({
                        "name": name,
                        "address": f"0x{addr:08X}",
                        "max_size": max_size,
                        "read_size": len(data),
                        "status": "read",
                        "sha256": sha,
                    })
                    consecutive_errors = 0
                elif read_failed_err is not None:
                    log_cb(f"    [!] read error: {read_failed_err}")
                    manifest["partitions"].append({
                        "name": name,
                        "address": f"0x{addr:08X}",
                        "max_size": max_size,
                        "status": "error",
                        "error": read_failed_err,
                    })
                    consecutive_errors += 1
                else:
                    log_cb("    no data")
                    manifest["partitions"].append({
                        "name": name,
                        "address": f"0x{addr:08X}",
                        "max_size": max_size,
                        "status": "no_data",
                    })
                    consecutive_errors = 0

                _save_manifest(manifest_path, manifest)

                if consecutive_errors >= 4:
                    log_cb("[!] Four consecutive read errors; stopping extraction cleanly.")
                    break

            if not pending:
                _emit_prog(prog_cb, 1.0)
            session.normal_reset()
    finally:
        if dest_dir and os.path.isdir(dest_dir):
            log_cb("\nVerifying DHTB signatures on extracted signed partitions...")
            for signed_name in SIGNED_PARTITIONS:
                signed_path = os.path.join(dest_dir, f"{signed_name}.bin")
                if not os.path.isfile(signed_path):
                    continue
                try:
                    info = _verify_dhtb_file(signed_path)
                except Exception as exc:
                    info = {
                        "valid": False,
                        "total_size": None,
                        "file_size": os.path.getsize(signed_path),
                        "error": str(exc),
                    }
                dhtb_results[signed_name] = info
                status_lbl = "OK" if info["valid"] else "FAIL"
                detail = (
                    f"{info['total_size']:,} bytes"
                    if info["valid"] and info["total_size"] is not None
                    else (info.get("error") or "invalid")
                )
                log_cb(f"    {status_lbl:4s} {signed_name:20s} ({detail})")

            manifest["dhtb"] = dhtb_results
            manifest_path = manifest_path or os.path.join(dest_dir, "manifest.json")
            try:
                _save_manifest(manifest_path, manifest)
            except OSError:
                pass

    return {
        "out_dir": dest_dir,
        "manifest_path": manifest_path,
        "resumed": resumed,
        "device_mismatch": device_mismatch,
        "imei": live_imei,
        "cal_fingerprint": live_cal,
        "partitions": manifest.get("partitions", []),
        "dhtb": dhtb_results,
    }

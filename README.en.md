> 🇮🇱 **תיעוד בעברית (Hebrew):** [README.md](README.md) | **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md)

# Nokia 4G ROM Customizer

An open-source Python toolkit for customizing, inspecting, and maintaining `.PAC` firmware packages on **Nokia 4G** feature phones powered by **Unisoc T117 / UMS9117** (`MOCOR RTOS`), including models such as **Nokia 3210 4G**, **215 4G**, **220 4G**, **225 4G**, and **235 4G**.

Designed as a modular, safety-first toolkit for private users, featuring a trilingual desktop GUI (**Hebrew**, **English**, **Spanish**) and a full CLI for automation and open-source improvements.

---

## Golden Rule Safety Architecture (SHA-256 Enforcement)

On Unisoc T117 / UMS9117 Nokia 4G phones, all executable and modem partitions (`boot0`, `boot1`, `EXEC_KERNEL_IMAGE`, `EXEC_USER_IMAGE`, `DSP`, `CM4`, `fdl1`, `fdl2`) are cryptographically signed with RSA (`DHTB` headers). **Modifying even a single byte in any signed partition causes a bootloop.**

To guarantee safe customization, the toolkit enforces strict guards:

1. **Write-Scope Isolation (`NV` & `MMIRes` only):** Build operations write exclusively inside the `NV` (`nvitem`) and `MMIRes` (`mmi_res`) partitions.
2. **Post-Build SHA-256 Verification:** Before saving any `.PAC`, the engine compares the `SHA-256` digest of every other partition against the source `.PAC` and aborts immediately if a single byte changed.
3. **`EraseDU` & `RunNV` Guards:**
   - Base `.PAC` templates containing an `EraseDU` command partition are blocked to prevent accidental calibration erasure and reboot loops.
   - Phone `RunNV` dumps are rejected as `.PAC` build inputs (`ResearchDownload` requires `FixNV`).
4. **CRC-16/ARC Integrity Re-check:** Both `CRC1` (header) and `CRC2` (payloads) are recalculated and re-verified from disk after writing.
5. **Flashing Reminder:** When flashing customized `.PAC` builds with Unisoc ResearchDownload / UpgradeDownload, **uncheck `EraseUserNV`** unless intentionally resetting modem network state.

---

## Key Features (6-Tab GUI + CLI)

### 1. Overview & `.PAC` Tools
- Parses `.PAC` headers and partition tables, checks `CRC-16/ARC`, and identifies `DHTB`-signed partitions.
- **Unpack** partitions to a folder, **Verify** a customized `.PAC` against its stock original (`SHA-256` + active block/menu summary), **Repack** from clean extracted partitions, and run **DHTB** boundary checks.

### 2. Main Menu Editor (`NV 0x02A8`)
- Edits the mirrored `3x3` grid and `1x1` list tables in `NV` without altering sensitive internal table capacity counters.
- Live search/filter, select/deselect all, reordering, clear **Verified** vs. **Candidate / Unverified** badges, and a one-click **Kosher Preset**.

### 3. App Blocks & Safety (`Structural Anchors`)
- Instead of fragile hardcoded addresses that break across models and firmware revisions, the engine locates each patch target via **unique byte-pattern anchors** and checks expected original bytes before patching.
- Controlled power-off blocking: sets high byte `0x41` on target image descriptors (`0x41xxxxxx`), causing a clean `Data Abort` -> instant PMIC power-off (`<50 ms`) with zero hardware damage when launched (including via hardware shortcuts).
- Supported blocks: **Browser / Internet** (including `NV 0x0286`), **FM Radio**, **Shared 24x24 Icon Resource**, **Cloud App** menu removal, and optional cosmetic gradient ramp leveling.

### 4. Boot Logo Editor (`RGB565 RLE 0x1003`)
- Native Spreadtrum `RGB565 RLE` (`0x1003`) BMP decoder/encoder for both `logo` slots in `MMIRes`, updating the `sres` section table and 12-byte trailers cleanly.
- Runs an automatic **byte-exact codec self-test** on the loaded ROM before allowing modifications.
- Export original logos to `PNG`, replace either or both slots with custom images (`contain`, `cover`, `stretch`) or solid black screens, plus optional binary HMD splash hiding on supported 2024 builds.

### 5. Languages & `XT9` Dictionaries
- Lists compiled UI languages in the `lang` section of `MMIRes` and renames language slot display labels (ASCII, up to 19 chars).
- Loads externally edited `mmi_res.bin` (`sres` magic validated).
- Scans embedded `XT9` predictive dictionaries and transplants compatible dictionaries into equal-or-larger target slots (zero-padded, preserving target language ID by default so firmware bindings remain intact).

### 6. `USB / BSL` Phone Tools (`BootROM -> FDL1 -> FDL2`)
- Auto-extracts `fdl1.bin` / `fdl2.bin` from the loaded `.PAC` or accepts custom FDL files.
- **Backup Live NV (`FixNV` + `RunNV`):** Saves `SHA-256`-verified backups before making any changes.
- **Diagnose & RF Fingerprint:** Displays model, firmware version, SKU, 3G bands, IMEIs, and a 13-item RF calibration fingerprint to detect cross-flashed NV images.
- **Extract Partitions:** Read-only flash extraction with `manifest.json` resume support, IMEI mismatch protection, and `DHTB` checks.
- **Restore NV:** Targeted restoration of RF calibration (13 blocks), region/band settings, or full NV (same unit only), with automatic pre-write backup and dry-run mode.
- **Reset `RunNV / UserNV`** and **Original Factory IMEI Recovery** (Luhn validation + automatic safety backup — **strictly for restoring the device's original factory IMEIs printed on its label after NVRAM loss**).

---

## Localization & RTL Support

The GUI includes built-in localization with automatic system language detection and live switching:
- **Hebrew (`he`)** — Primary, with full Right-to-Left layout and Unicode bidi isolation (`\u2066...\u2069`) for technical tokens.
- **English (`en`)** — Secondary.
- **Spanish (`es`)** — Optional.

---

## Installation & Usage

### Requirements
- **Python 3.10+** (with `tkinter` enabled)
- Dependencies listed in `requirements.txt`:
  - `pyserial>=3.5` (for `USB / BSL` communication)
  - `pillow>=9.0.0` (for boot logo previews and image conversion)

### Run from Source
```bash
pip install -r requirements.txt
python main.py
```

On Windows, you can double-click `run.bat` (launches `Nokia_4G_Customizer.exe` if present, otherwise `python main.py`).

### Build Standalone Windows `.EXE`
```bat
pip install pyinstaller -r requirements.txt
build_exe.bat
```
Uses `nokia_customizer.spec` to produce a single-file windowed executable (`Nokia_4G_Customizer.exe`).

---

## Command-Line Interface (`CLI`)

Run `python main.py --help` to see all available commands and flags:
```bash
python main.py gui
python main.py info --pac stock.pac
python main.py menu-show --pac stock.pac
python main.py sites --pac stock.pac
python main.py build --pac stock.pac --out custom.pac --block browser --block radio --block icon24
python main.py verify --pac stock.pac --pac2 custom.pac
python main.py logo-list --pac stock.pac
python main.py logo-export --pac stock.pac --out-dir logos_out
python main.py logo-set --pac stock.pac --out custom_logo.pac --slot all --mode image --image splash.png --fit contain
```

---

## Disclaimer & License

Use at your own risk. Always create a full `NV` backup from your device before modifying or flashing firmware.

Released under the **MIT License** — see [LICENSE](LICENSE).

# מדריך לתורמים / Contributing Guide

[עברית (Hebrew)](#מדריך-לתורמים--עברית) | [English](#contributing-guide--english)

---

<div dir="rtl" align="right">

<a id="מדריך-לתורמים--עברית"></a>

## מדריך לתורמים — עברית

תודה על הרצון לתרום לפרויקט **Nokia 4G ROM Customizer**! מאגר זה מיועד למשתמשים פרטיים ולמפתחים של מכשירי Nokia 4G מבוססי Unisoc T117 / UMS9117.

### 1. ארכיטקטורה מודולרית של הקוד

הקוד מחולק לרכיבים קטנים ובעלי אחריות ממוקדת תחת `nokia_toolkit/`:

- `main.py` — נקודת הכניסה הראשית המנתבת בין הממשק הגרפי (`gui.py`) לשורת הפקודה (`cli.py`).
- **מנוע `.PAC` (`nokia_toolkit/pac_core.py`)**: קריאה וכתיבה של מכולת Spreadtrum/Unisoc, חישוב `CRC-16/ARC` (`CRC1`/`CRC2`), פירוק/אריזה, חילוץ `FDL/XML` ואכיפת עקרון הזהב (`SHA-256`).
- **`NVRAM` ותפריט (`nokia_toolkit/nv_engine.py`)**: פענוח מבנה `TLV` של `FixNV` / `RunNV`, מטריצות התפריט (`0x02A8`, טבלה אחת או שתיים), פקודות קיצור (`0x0286`), זיהוי מכשיר/כיול, `PhaseCheck` וקטלוג היישומים.
- **עוגנים, שפות, `T9` ולוגו (`nokia_toolkit/mmi_engine.py`, `nokia_toolkit/icons_data.py`)**: עוגנים מבניים (`Anchor`), אייקוני יישומים מוטמעים, קודק לוגו אתחול `RGB565 RLE (0x1003)` עם בדיקת `Self-Test`, עריכת מקטע `lang` (שמות ב-`ASCII`) והשתלת מילוני `XT9`.
- **תקשורת `USB / BSL` ופעולות טלפון (`nokia_toolkit/bsl_transport.py`, `nokia_toolkit/phone_ops.py`)**: תקשורת מול `BootROM -> FDL1 -> FDL2` לצורך גיבוי, אבחון `RF`, חילוץ מחיצות, שחזור ממוקד, איפוס `RunNV/UserNV` ושחזור `IMEI` מקורי.
- **שפות ממשק (`nokia_toolkit/i18n.py`)**: מערכת תרגום מלאה ל-3 שפות (`he`, `en`, `es`) כולל `detect_system_language()`, `is_rtl()` ו-`bidi_isolate()`.
- **ממשק משתמש ו-CLI (`nokia_toolkit/gui.py`, `nokia_toolkit/cli.py`)**: ממשק `Tkinter` בן 6 לשוניות וכלי שורת פקודה.
- **בדיקות (`tests/`)**: בדיקות יחידה ובטיחות ללא צורך בחומרה מחוברת.

### 2. כללי ברזל לבטיחות (`Golden Rule`)

כל שינוי קוד (Pull Request) חייב לכבד את כללי הבטיחות הבאים ללא פשרות:

1. **לעולם לא משנים מחיצות חתומות:** כל פעולת בניית `.PAC` רשאית לשנות **אך ורק** את `NV` ו-`MMIRes`. כל שאר המחיצות נבדקות בהשוואת `SHA-256` לפני השמירה, וחריגה חייבת לזרוק שגיאה ולעצור את הכתיבה.
2. **אין כתובות קשיחות ב-`MMIRes`:** יש להשתמש תמיד בעוגנים מבניים (`Anchor`) עם בדיקת ייחודיות ואימות ערך הבתים לפני החלפה.
3. **הגנת `EraseDU` ו-`RunNV`:** יש לחסום קלט המכיל `EraseDU` ולמנוע בניית `.PAC` מקובץ `RunNV`.
4. **גיבוי מקדים וברירת מחדל בטוחה ב-USB:** כל פעולת כתיבה למכשיר מחוברת ב-`BSL` חייבת לשמור גיבוי `NV` חי מאומת באורך מלא לפני כתיבת בית בודד, ולתמוך בהרצת ניסיון (`Dry-Run`).
5. **זהות קודק לוגו:** לפני כתיבת לוגו חדש יש לוודא ש-`Self-Test` על הלוגואים המקוריים עובר בצורה זהה בית-אחר-בית.

### 3. תרגום (`i18n.py`) ועקביות מפתחות

- כל מחרוזת ממשק חייבת להופיע בכל שלוש השפות: `"he"`, `"en"`, `"es"` עם **התאמת מפתחות של 100%**.
- במחרוזות בעברית, יש לעטוף מזהים לועזיים/טכניים (כגון `NV`, `MMIRes`, `SHA-256`, שמות קבצים ומצייני מקום `{path}`) באמצעות `bidi_isolate()`.
- תגובות בקוד (`comments` ו-`docstrings`) יישארו באנגלית טכנית ברורה ונייטרלית כדי שתורמים מכל העולם יוכלו לקרוא אותן בקלות.

### 4. הרצת בדיקות לפני שליחת PR

```bash
python -m py_compile main.py nokia_toolkit/*.py
python -m unittest discover -s tests -v
```
או באמצעות `pytest`:
```bash
pytest -v
```

### 5. הנחיות שליחת Pull Request

- **אפס מידע אישי או קובצי קושחה:** לעולם אל תעלו למאגר קובצי `.pac`, `.bin`, `.img`, `.exe`, גיבויי `NV`, מספרי `IMEI` אמיתיים או קובצי יומן.
- שמרו על פונקציות קטנות וממוקדות והוסיפו בדיקות יחידה לכל תיקון או יכולת חדשה.
- ציינו בבירור אילו בדיקות הורצו (סימולציה לא מקוונת או בדיקה מול חומרה אמיתית).

</div>

---

<a id="contributing-guide--english"></a>

## Contributing Guide — English

Thank you for contributing to **Nokia 4G ROM Customizer**! This repository provides an open-source modular toolkit for Nokia 4G feature phones running on Unisoc T117 / UMS9117 (`MOCOR RTOS`).

### 1. Modular Codebase Architecture

The codebase is organized cleanly under `nokia_toolkit/`:

- `main.py` — Unified entry point dispatching between the desktop GUI (`gui.py`) and CLI subcommands (`cli.py`).
- **`.PAC` Container Engine (`nokia_toolkit/pac_core.py`)**: Parses/writes Spreadtrum/Unisoc `.PAC` containers, validates `CRC-16/ARC` (`CRC1`/`CRC2`), extracts `FDL/XML`, unpacks/repacks partitions, and enforces the Golden Rule `SHA-256` check.
- **`NVRAM` & Menu Catalog (`nokia_toolkit/nv_engine.py`)**: TLV parser for `FixNV`/`RunNV`, 1-table and 2-table `0x02A8` menu matrices, shortcut selector `0x0286`, device/RF calibration fingerprinting, `PhaseCheck` parser, and verified/candidate app ID catalog.
- **`MMIRes`, Logo Codec, Languages & `XT9` (`nokia_toolkit/mmi_engine.py`, `nokia_toolkit/icons_data.py`)**: Pattern-matching `Anchor` blocks, embedded app icons, Spreadtrum `RGB565 RLE (0x1003)` boot logo codec with byte-exact self-test, `lang` section renamer (ASCII-validated), and size-preserving `XT9` transplant.
- **`USB / BSL` Protocol & Phone Ops (`nokia_toolkit/bsl_transport.py`, `nokia_toolkit/phone_ops.py`)**: `BootROM -> FDL1 -> FDL2` transport for live NV backup, RF calibration diagnostics, resumable flash extraction (`manifest.json`), targeted NV restoration, `RunNV/UserNV` reset, factory IMEI recovery, and `DHTB` checks.
- **Localization (`nokia_toolkit/i18n.py`)**: Trilingual translation tables (`"he"`, `"en"`, `"es"`) with system language detection, `is_rtl()`, and `bidi_isolate()`.
- **GUI & CLI (`nokia_toolkit/gui.py`, `nokia_toolkit/cli.py`)**: 6-tab Tkinter desktop application and `argparse` CLI.
- **Tests (`tests/`)**: Offline unit and safety-invariant tests.

### 2. Non-Negotiable Safety Invariants (Golden Rule)

Every contribution must preserve these invariants:

1. **Signed Partitions Are Immutable:** Any `.PAC` build or modification may touch **only** `NV` and `MMIRes`. Before writing output, `SHA-256` hashes of all other partitions must be verified against the input `.PAC`; any mismatch must raise an error and abort.
2. **No Hardcoded `MMIRes` Offsets:** Resource patches must use structural `Anchor` patterns that verify unique matches and expected original byte values.
3. **`EraseDU` & `RunNV` Rejection:** Reject `.PAC` inputs containing `EraseDU`, and never pack a `RunNV` dump into a flashable `.PAC`.
4. **Live USB Write Guards:** Any `BSL` flash write operation must first capture a complete, length-verified safety backup of live `NV` and support dry-run previewing.
5. **Logo Codec Verification:** Boot logo replacement must require a passing byte-exact round-trip self-test on the target ROM before writing.

### 3. Localization (`nokia_toolkit/i18n.py`) & Code Style

- Maintain **100% key parity** across `STRINGS["he"]`, `STRINGS["en"]`, and `STRINGS["es"]`.
- Wrap LTR tokens, identifiers, and format placeholders inside Hebrew RTL strings with `bidi_isolate()`.
- Keep Python docstrings and code comments in clear, concise, neutral technical English.

### 4. Running Checks & Tests

```bash
python -m py_compile main.py nokia_toolkit/*.py
python -m unittest discover -s tests -v
```
Or using `pytest`:
```bash
pytest -v
```

### 5. Pull Request Guidelines

- **Never commit binary firmware, dumps, or personal data:** `.pac`, `.bin`, `.img`, `.exe`, NV backups, real IMEIs, or logs must never enter git history.
- Keep PRs focused and include unit tests covering new behavior or bug fixes.
- Clearly state which automated tests passed and whether changes were tested offline or on real hardware.

# -*- coding: utf-8 -*-
"""
Trilingual localization system (Hebrew primary, English secondary, Spanish optional)
for the Nokia 4G ROM Customizer (Unisoc T117 / UMS9117).

Includes:
- Automatic Windows UI language / POSIX locale detection (`detect_system_language`)
- RTL helper (`is_rtl`) and Unicode bidi isolation (`bidi_isolate`) for embedding
  LTR technical tokens cleanly inside Hebrew RTL text
- `Translator` class with safe placeholder formatting and 100% key parity across
  `"he"`, `"en"`, and `"es"`.
"""

from __future__ import annotations

import ctypes
import locale
import os
import string
from typing import Any

SUPPORTED_LANGS: tuple[str, ...] = ("he", "en", "es")

LANG_DISPLAY: dict[str, str] = {
    "he": "עברית",
    "en": "English",
    "es": "Español",
}

_LRI = "\u2066"
_PDI = "\u2069"


def is_rtl(lang: str) -> bool:
    """Return True when the given language code uses Right-to-Left layout."""
    return (lang or "").strip().lower().split("_")[0].split("-")[0] == "he"


def bidi_isolate(text: str) -> str:
    """Wrap an LTR token or path in Unicode LRI/PDI isolates for clean RTL rendering."""
    if not text:
        return text
    if text.startswith(_LRI) and text.endswith(_PDI):
        return text
    return f"{_LRI}{text}{_PDI}"


def _L(text: str) -> str:
    """Short internal alias for `bidi_isolate` when composing Hebrew strings."""
    return bidi_isolate(text)


def _match_lang_tag(tag: str | None) -> str | None:
    """Map a locale/language tag string to a supported language code or None."""
    if not tag:
        return None
    primary = tag.strip().lower().split(".")[0].split("@")[0].replace("-", "_").split("_")[0]
    if primary in ("he", "iw", "heb"):
        return "he"
    if primary in ("es", "spa"):
        return "es"
    if primary in ("en", "eng"):
        return "en"
    return None


def detect_system_language() -> str:
    """Detect system UI language: Windows UI language -> locale / LANG -> fallback 'en'."""
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            lang_id = int(windll.kernel32.GetUserDefaultUILanguage())
            primary_id = lang_id & 0x3FF
            if primary_id == 0x0D:
                return "he"
            if primary_id == 0x0A:
                return "es"
    except Exception:
        pass

    try:
        loc_lang, _ = locale.getlocale()
        matched = _match_lang_tag(loc_lang)
        if matched in ("he", "es"):
            return matched
    except Exception:
        pass

    for env_var in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        val = os.environ.get(env_var)
        if not val:
            continue
        for part in val.split(":"):
            matched = _match_lang_tag(part)
            if matched in ("he", "es"):
                return matched

    return "en"


class _SafeFormatter(string.Formatter):
    """Formatter that leaves unresolved placeholders intact instead of raising KeyError."""

    def get_value(self, key: int | str, args: Any, kwargs: Any) -> Any:
        if isinstance(key, str) and key in kwargs:
            return kwargs[key]
        if isinstance(key, int) and 0 <= key < len(args):
            return args[key]
        return "{" + str(key) + "}"


_SAFE_FMT = _SafeFormatter()


# ==============================================================================
#  Translation tables (100% key parity enforced across "he", "en", "es")
# ==============================================================================

STRINGS: dict[str, dict[str, str]] = {
    # ------------------------------------------------------------------ HEBREW
    "he": {
        # Common / Toolbar
        "app_title": f"עורך קושחות נוקיה {_L('4G')} ({_L('Unisoc T117')})",
        "lang_label": "שפת ממשק:",
        "load_pac": f"טעינת קובץ {_L('.PAC')}...",
        "no_pac_loaded": f"לא נטען קובץ {_L('.PAC')}. יש לטעון קושחת מקור כדי להתחיל.",
        "pac_loaded_banner": f"{_L('{name}')}  |  {_L('{count}')} מחיצות  |  {_L('{size}')} בתים  |  {_L('{crc}')}",
        "status_crc_ok": f"{_L('CRC')} תקין",
        "status_crc_bad": f"שגיאת {_L('CRC')}",
        "status_anchors": f"עוגנים: {_L('{ok}/{total}')}",
        "status_logos": f"לוגו אתחול: {_L('{status}')}",
        "status_langs": f"שפות: {_L('{count}')}",
        "status_t9": f"מילוני {_L('T9')}: {_L('{count}')}",
        "status_fdl_ready": f"{_L('FDL')} מוכן ({_L('{source}')})",
        "status_fdl_missing": f"{_L('FDL')} חסר",
        "usb_waiting": f"ממתין לחיבור {_L('USB')} במצב {_L('BROM')}...",
        "usb_connected": f"מחובר בפורט {_L('{port}')}",
        "build_rom_btn": f"בניית קובץ {_L('.PAC')} חדש",
        "cancel_btn": "ביטול",
        "working": "מעבד...",
        "ready": "מוכן.",
        "copy_log": "העתקת יומן",
        "clear_log": "ניקוי יומן",
        "erase_usernv_reminder": (
            f"תזכורת חשובה לצריבה: בתוכנת {_L('ResearchDownload / UpgradeDownload')} "
            f"יש להסיר את הסימון מ-{_L('EraseUserNV')} כדי לא לאבד הגדרות רשת וזיכרון מודם."
        ),
        "golden_rule_banner": (
            f"עקרון הזהב ({_L('SHA-256')}): רק {_L('NV')} ו-{_L('MMIRes')} ניתנים לעריכה. "
            f"כל המחיצות החתומות נבדקות מול המקור לפני שמירה."
        ),
        "btn_browse": "עיון...",
        "btn_refresh": "רענון",
        "error_title": "שגיאה",
        "warning_title": "אזהרה",
        "info_title": "מידע",
        "confirm_title": "אישור פעולה",
        "log_title": "יומן פעולות",

        # Tab names
        "tab_overview": f"1. סקירה וכלי {_L('PAC')}",
        "tab_menu": "2. תפריט ראשי",
        "tab_blocks": "3. חסימות ובטיחות",
        "tab_logo": "4. לוגו אתחול",
        "tab_lang_t9": f"5. שפות ו-{_L('T9')}",
        "tab_phone": f"6. כלי טלפון ({_L('USB / BSL')})",

        # Tab 1: Overview & PAC Tools
        "overview_intro": (
            f"לשונית זו מציגה את מבנה קובץ ה-{_L('.PAC')}, בודקת תקינות {_L('CRC-16/ARC')}, "
            f"ומאפשרת פירוק, אימות ובדיקת חתימות {_L('DHTB')}."
        ),
        "golden_rule_title": f"עקרון הזהב לבטיחות — אימות {_L('SHA-256')}",
        "golden_rule_desc": (
            f"במכשירי נוקיה {_L('4G')} מבוססי {_L('Unisoc T117 / UMS9117')}, המחיצות המבצעיות "
            f"({_L('boot0')}, {_L('boot1')}, {_L('EXEC_KERNEL_IMAGE')}, {_L('EXEC_USER_IMAGE')}, "
            f"{_L('DSP')}, {_L('CM4')}, {_L('fdl1/2')}) חתומות בחתימה קריפטוגרפית ({_L('DHTB / RSA')}). "
            f"שינוי של בית אחד בהן גורם לקריסת אתחול.\n"
            f"הכלי משנה אך ורק את {_L('NV')} ואת {_L('MMIRes')}, מחשב מחדש {_L('CRC1 / CRC2')}, "
            f"ומשווה את חתימת ה-{_L('SHA-256')} של כל יתר המחיצות לפני כתיבה לדיסק."
        ),
        "partitions_title": f"מחיצות בקובץ ה-{_L('.PAC')}",
        "col_idx": "#",
        "col_fid": "מזהה מחיצה",
        "col_fname": "שם קובץ",
        "col_size": "גודל (בתים)",
        "col_signed": f"חתימת {_L('DHTB')}",
        "col_status": "סטטוס",
        "btn_unpack_pac": f"פירוק {_L('PAC')} לתיקייה",
        "btn_verify_pac": f"אימות {_L('PAC')} מול מקור",
        "btn_pack_extracted": f"אריזת {_L('PAC')} מחילוץ",
        "btn_check_dhtb": f"בדיקת חתימות {_L('DHTB')}",
        "erase_du_blocked": (
            f"נחסם מטעמי בטיחות: קובץ ה-{_L('.PAC')} מכיל את פקודת {_L('EraseDU')}. "
            f"תבנית זו עלולה למחוק כיול ולגרום לאתחולים מחזוריים במכשיר. יש לבחור בקובץ {_L('.PAC')} תקני."
        ),
        "help_overview": (
            f"טיפ למתחילים: התחילו בטעינת קובץ {_L('.PAC')} מקורי של הדגם שלכם. "
            f"אל תשתמשו במחיצת {_L('RunNV')} מתוך גיבוי טלפון כבסיס לצריבת {_L('.PAC')} — רק {_L('FixNV')} מקורי."
        ),

        # Tab 2: Main Menu
        "menu_intro": (
            f"בחירת היישומים שיופיעו בתפריט הראשי של המכשיר (מטריצת {_L('NV 0x02A8')} — "
            f"טבלת רשת {_L('3x3')} וטבלת רשימה {_L('1x1')})."
        ),
        "menu_explain": (
            f"הקושחה קוראת את מזהי היישומים מטבלאות התפריט ב-{_L('NV')} ועוצרת בערך האפס הראשון. "
            f"סימון והסרה משנים רק את תצוגת התפריט — כדי לחסום יישום גם מקיצורי מקשים יש להפעיל חסימה בלשונית 3."
        ),
        "menu_search": "חיפוש יישום לפי שם או מזהה:",
        "btn_select_all": "סימון הכל",
        "btn_deselect_all": "ביטול סימון",
        "btn_kosher_preset": "תבנית כשרה מומלצת",
        "btn_move_up": "הזז למעלה",
        "btn_move_down": "הזז למטה",
        "menu_count_fmt": f"נבחרו: {_L('{count}')} מתוך {_L('{max}')} מקומות בתפריט",
        "menu_limit_warn": (
            f"חריגה ממספר המקומות המותר בתפריט ({_L('{max}')}). יש להסיר פריטים לפני הבנייה."
        ),
        "badge_verified": "מאומת",
        "badge_candidate": "מועמד",
        "badge_unknown": "לא מאומת",
        "show_unverified_chk": f"הצג גם מזהי {_L('ID')} שאינם מאומתים בקושחה זו",

        # Catalog Apps (31 items: 0x01..0x24)
        "app_01": "טלפון / יומן שיחות",
        "app_02": "אנשי קשר",
        "app_03": "גלריה / תמונות",
        "app_04": "דפדפן אינטרנט (מועמד)",
        "app_05": f"הודעות {_L('SMS')}",
        "app_06": "מצלמה",
        "app_07": "פייסבוק / רשת חברתית (מועמד)",
        "app_08": f"רדיו {_L('FM')} / סנייק (מועמד)",
        "app_09": f"שעון מעורר / רדיו {_L('FM')} (מועמד)",
        "app_0A": "מוזיקה",
        "app_0B": "דפדפן / משחק (מועמד)",
        "app_0C": "הגדרות",
        "app_0D": "מנהל קבצים",
        "app_0E": "כלים",
        "app_12": "נגן וידאו",
        "app_14": f"יישומי ענן ({_L('Cloud')})",
        "app_16": f"משחק / {_L('SIM STK 1')} (מועמד)",
        "app_17": f"משחק / {_L('SIM STK 2')} (מועמד)",
        "app_18": "משחק: מרוץ מכוניות (מועמד)",
        "app_19": f"משחק: {_L('Doodle Jump')} (מועמד)",
        "app_1A": f"משחק: {_L('Crossy Road')} (מועמד)",
        "app_1B": f"משחק: {_L('Ninja Up')} (מועמד)",
        "app_1C": f"משחק: {_L('Air Strike')} (מועמד)",
        "app_1D": "משחק: סנייק (מועמד)",
        "app_1E": f"ערכת כלים ל-{_L('SIM')} / משחק (מועמד)",
        "app_1F": "משחק: בלאק ג'ק",
        "app_20": "לוח שנה",
        "app_21": "מחשבון",
        "app_22": "רשמקול",
        "app_23": "פנס",
        "app_24": "מונים / טיימר",

        # Tab 3: App Blocks & Safety
        "blocks_intro": (
            f"חסימת גישה ליישומים באמצעות עוגנים מבניים ({_L('Structural Anchors')}) ב-{_L('mmi_res')} "
            f"והגדרות ב-{_L('NV')} — ללא הסתמכות על כתובות קשיחות."
        ),
        "blocks_explain": (
            f"מנגנון החסימה משנה את המצביע של משאב היישום ל-{_L('0x41xxxxxx')} (כתובת זיכרון לא ממופה). "
            f"כאשר מנסים לפתוח את היישום (אפילו דרך קיצור מקש), המעבד מפעיל {_L('Data Abort')} והמכשיר נכבה "
            f"מיידית תוך פחות מ-50 אלפיות השנייה ללא כל נזק, ונדלק מחדש כרגיל."
        ),
        "blk_browser_title": "חסימת דפדפן ואינטרנט",
        "blk_browser_desc": (
            f"חוסם את הדפדפן דרך {_L('NV 0x0286')} (מקש קיצור) ומצביעי משאבים ב-{_L('mmi_res')} "
            f"(כיבוי מיידי בפתיחה), ומסיר מהתפריט."
        ),
        "blk_radio_title": f"חסימת רדיו {_L('FM')}",
        "blk_radio_desc": (
            f"חוסם את קיצורי הרדיו ואת תמונות הרקע והממשק ב-{_L('mmi_res')} (כיבוי מיידי בפתיחה) "
            f"ומסיר את האייקון מהתפריט."
        ),
        "blk_icon24_title": f"חסימת אייקון {_L('24x24')} משותף",
        "blk_icon24_desc": (
            f"מנטרל תמונת {_L('ABMR')} בגודל {_L('24x24')} ב-{_L('mmi_res')} (איפוס פלטה ושינוי בת בקרה ל-{_L('0x41')}). "
            f"עוגן זה משויך בחלק מהקושחות לרדיו ובחלקן למשחק סנייק; מומלץ להפעילו לחסימה מלאה."
        ),
        "blk_cloud_title": f"הסרת יישומי ענן ({_L('Cloud')})",
        "blk_cloud_desc": (
            f"מסיר את יישום הענן ({_L('0x14')}) ממטריצת התפריט ב-{_L('NV')}. "
            f"אין תיקון משאבים נפרד ב-{_L('mmi_res')} עבור יישום זה."
        ),
        "blk_gradient_title": "תיקון שיפוע צבעים (קוסמטי)",
        "blk_gradient_desc": (
            f"משווה 10 ערכים בטבלת שיפוע צבעים ב-{_L('mmi_res')} לערך {_L('0x30')} בהתאם לתבניות קושחה בדוקות."
        ),
        "blk_status_ready": "מוכן להחלה",
        "blk_status_applied": "מיושם בקובץ",
        "blk_status_partial": "מיושם חלקית",
        "blk_status_unsupported": "העוגן לא נמצא בקושחה זו",
        "allow_unverified_chk": f"אפשר הוספת מזהי {_L('ID')} שאינם קיימים בתפריט המקור",
        "allow_unverified_desc": (
            "הוספת מזהים לא מאומתים אינה מסוכנת ואינה פוגעת באתחול, אך עלולה ליצור "
            "משבצות ריקות או חסרות אייקון אם היישום אינו קיים בקושחה."
        ),

        # Tab 4: Boot Logo
        "logo_intro": (
            f"צפייה והחלפה של שני חריצי לוגו האתחול בתוך {_L('mmi_res')} ללא צורך בכלים חיצוניים."
        ),
        "logo_explain": (
            f"מנוע התמונות מפענח ומקודד ישירות את פורמט הדחיסה הקנייני {_L('RGB565 RLE (0x1003)')} "
            f"ומעדכן את טבלת המקטעים ב-{_L('sres')}. לפני כל כתיבה מבוצעת בדיקת אימות עצמי ({_L('Self-Test')}) "
            f"שמוודאת שהקודק משחזר את הלוגו המקורי בית-אחר-בית."
        ),
        "logo_slot_fmt": f"חריץ {_L('{slot}')} ({_L('{w}x{h}')})",
        "logo_orig_lbl": "תצוגה מקורית:",
        "logo_new_lbl": "תצוגה חדשה:",
        "logo_mode_keep": "שמור מקור ללא שינוי",
        "logo_mode_image": "החלף בתמונה",
        "logo_mode_black": "מסך שחור מלא",
        "logo_fit_lbl": "התאמת תמונה למסך:",
        "logo_fit_contain": "הכל כלול (ממורכז ללא עיוות)",
        "logo_fit_cover": "כיסוי מלא (חיתוך שוליים)",
        "logo_fit_stretch": "מתיחה מלאה",
        "logo_same_all": "החל בחירה זהה על שני החריצים",
        "logo_export_png": f"ייצוא לוגו מקורי ל-{_L('PNG')}",
        "logo_selftest_ok": f"בדיקת קודק {_L('RLE')}: תקין (שחזור זהה בית-אחר-בית)",
        "logo_selftest_fail": f"בדיקת קודק {_L('RLE')}: לא תואם לקושחה זו — ההחלפה מושבתת לבטיחות",
        "logo_slots_ok": f"{_L('{count}')} חריצים תקינים",
        "logo_slots_fail": f"{_L('{count}')} חריצים — נכשל באימות קודק",
        "logo_no_pil": (
            f"ספריית {_L('Pillow')} אינה מותקנת. התצוגה המקדימה והמרת תמונות מושבתות. "
            f"להתקנה: {_L('pip install pillow')}"
        ),
        "hide_hmd_logo_chk": f"אפס את כל חריצי לוגו האתחול למסך שחור ({_L('RLE')})",
        "hide_hmd_logo_desc": (
            f"מנקה בבטחה את כל חריצי לוגו האתחול למסך שחור באמצעות מקודד {_L('RLE 0x1003')} "
            f"(מדלג אוטומטית אם כבר הוגדרה התאמה בחריצים למעלה)."
        ),

        # Tab 5: Languages & T9
        "lang_t9_intro": (
            f"ניהול רשימת שפות הממשק ב-{_L('mmi_res')}, טעינת קובץ משאבים מתורגם והשתלת מילוני חיזוי {_L('XT9')}."
        ),
        "lang_table_title": f"שפות מובנות במקטע {_L('lang')}",
        "lang_rename_title": "שינוי שם שפה בתצוגת החריץ",
        "lang_rename_hint": f"מותר עד {_L('{max_len}')} תווי {_L('ASCII')} בלבד (ללא אותיות בעברית/תווים מיוחדים).",
        "lang_ascii_warn": (
            f"שמות השפה במקטע {_L('lang')} חייבים להכיל תווי {_L('ASCII')} בלבד באורך עד 19 תווים. "
            f"שימו לב: שמות תפריט בחירת השפה שבגרעין החתום אינם ניתנים לשינוי."
        ),
        "custom_mmi_lbl": f"החלפת {_L('mmi_res')} מקובץ ערוך חיצונית:",
        "custom_mmi_hint": (
            f"אופציונלי: בחרו קובץ {_L('mmi_res.bin')} תקני (מתחיל ב-{_L('sres')}) שנוצר בעורך משאבים חיצוני."
        ),
        "t9_table_title": f"מילוני חיזוי {_L('T9 / XT9')} שזוהו",
        "t9_src_lbl": f"קובץ מקור ({_L('mmi_res')} או {_L('.pac')}) לשאיבת {_L('T9')}:",
        "t9_dst_slot_lbl": "חריץ יעד (יידרס):",
        "t9_src_slot_lbl": "חריץ מקור (להעתקה):",
        "t9_keep_id_chk": "שמור על מזהה השפה של חריץ היעד (מומלץ לשמירת קישור בקושחה)",
        "t9_preview_fit_ok": (
            f"מתאים בגודל: מקור {_L('{src_size} B')} <= יעד {_L('{dst_size} B')} (ריפוד {_L('{pad} B')})"
        ),
        "t9_preview_fit_fail": (
            f"גדול מדי לחריץ היעד: מקור {_L('{src_size} B')} > יעד {_L('{dst_size} B')}"
        ),
        "t9_en": "אנגלית / לטינית",
        "t9_he": "עברית",
        "t9_es": "ספרדית",
        "t9_ar": "ערבית",
        "t9_fr": "צרפתית",
        "t9_de": "גרמנית",
        "t9_it": "איטלקית",
        "t9_pt": "פורטוגזית",
        "t9_ru": "רוסית",
        "t9_bn": "בנגלית",
        "t9_pl": "פולנית",
        "t9_sv": "שוודית",
        "t9_da": "דנית",
        "t9_tr": "טורקית",
        "t9_fa": "פרסית",
        "t9_hi": "הינדי",
        "t9_uk": "אוקראינית",
        "t9_unknown": "לא מזוהה",

        # Tab 6: USB/BSL Phone Tools
        "phone_intro": (
            f"כלים לתקשורת ישירה מול המכשיר דרך פרוטוקול {_L('BSL (BootROM -> FDL1 -> FDL2)')} "
            f"בחיבור {_L('USB')}."
        ),
        "brom_guide_title": f"הוראות כניסה למצב {_L('BROM')}",
        "brom_guide_steps": (
            f"1. כבו את המכשיר והוציאו את הסוללה ל-5 שניות.\n"
            f"2. החזיקו לחוץ את מקש הבחירה השמאלי ({_L('Left Soft Key')}) או מקש הכוכבית ({_L('*')}).\n"
            f"3. בזמן הלחיצה חברו כבל {_L('USB')} (ועקבו אחר זיהוי פורט {_L('SPRD / Diag')})."
        ),
        "fdl_source_lbl": f"מקור קובצי אתחול ({_L('FDL1 / FDL2')}):",
        "fdl_auto_pac": f"חילוץ אוטומטי מקובץ ה-{_L('.PAC')} הטעון",
        "fdl_custom_files": f"בחירה ידנית של קובצי {_L('fdl1.bin')} ו-{_L('fdl2.bin')}",
        "fdl1_lbl": f"קובץ {_L('FDL1')}:",
        "fdl2_lbl": f"קובץ {_L('FDL2')}:",
        "nv_size_lbl": f"גודל {_L('NV')} (בתים):",
        "out_folder_lbl": "תיקיית פלט / גיבויים:",
        "btn_backup": f"1. גיבוי {_L('NV')} מלא",
        "desc_backup": (
            f"קריאת {_L('FixNV')} ו-{_L('RunNV')} מהמכשיר ושמירתם עם חתימת {_L('SHA-256')}. "
            f"חובה לבצע לפני כל שינוי או צריבה!"
        ),
        "btn_diagnose": f"2. אבחון וכיול {_L('RF')}",
        "desc_diagnose": (
            f"מציג דגם, גרסת קושחה, {_L('SKU')}, תדרים, {_L('IMEI')} וטביעת אצבע ייחודית של כיול {_L('RF')} "
            f"(לזיהוי זליגת {_L('NV')} ממכשיר אחר)."
        ),
        "btn_extract": "3. חילוץ קושחה מהמכשיר",
        "desc_extract": (
            f"קריאה בלבד של מחיצות המכשיר (ניתן להמשיך חילוץ שנקטע באמצעות {_L('manifest.json')} "
            f"ובדיקת זיהוי {_L('IMEI')})."
        ),
        "extract_full_chk": "חילוץ מלא (כל מחיצות הזיכרון הזמינות)",
        "btn_restore": f"4. שחזור {_L('NV')} מגיבוי",
        "desc_restore": (
            f"משחזר נתוני כיול {_L('RF')}, הגדרות אזור/תדרים או {_L('NV')} מלא מתוך קובץ גיבוי תקין "
            f"(יוצר גיבוי בטיחות אוטומטי לפני כתיבה)."
        ),
        "restore_mode_cal": f"כיול {_L('RF')} בלבד (13 בלוקים)",
        "restore_mode_region": f"אזור, {_L('SKU')} ותדרים בלבד (שומר {_L('IMEI')} וכיול)",
        "restore_mode_full": f"{_L('NV')} מלא (אך ורק מגיבוי של אותו מכשיר בדיוק!)",
        "dry_run_chk": f"הרצת ניסיון ללא כתיבה ({_L('Dry-Run')})",
        "erase_run_chk": f"מחק גם {_L('RunNV')} לאחר הכתיבה (מומלץ)",
        "erase_user_chk": f"מחק גם {_L('UserNV')} (אזהרה: מאפס זיכרון רשת ונתוני משתמש)",
        "btn_reset_nv": f"5. איפוס {_L('RunNV / UserNV')}",
        "desc_reset_nv": (
            f"מוחק את זיכרון הריצה ({_L('RunNV')}) ואזור הרשת ({_L('UserNV')}) במודם כדי לאלץ "
            f"בנייה מחדש מתוך ה-{_L('FixNV')} התקין."
        ),
        "btn_imei": f"6. שחזור {_L('IMEI')} מקורי",
        "desc_imei": (
            f"שחזור מספרי ה-{_L('IMEI')} המקוריים לאחר אובדן ב-{_L('NVRAM')} (עם בדיקת ספרת ביקורת {_L('Luhn')} "
            f"וגיבוי בטיחות מקדים)."
        ),
        "imei1_lbl": f"{_L('IMEI 1')} (15 ספרות):",
        "imei2_lbl": f"{_L('IMEI 2')} (15 ספרות):",
        "imei_disclaimer": (
            f"הצהרה חשובה: כלי זה מיועד אך ורק לשחזור מספרי ה-{_L('IMEI')} המקוריים של היצרן "
            f"המופיעים על מדבקת המכשיר והאריזה לאחר פגיעה ב-{_L('NVRAM')}. שיבוט או שינוי לא מורשה של {_L('IMEI')} אסורים בהחלט."
        ),

        # Build & Confirm dialogs / CLI
        "build_summary_title": "אישור בניית קובץ קושחה",
        "build_summary_body": (
            f"קובץ מקור: {_L('{src}')}\n"
            f"קובץ יעד: {_L('{dst}')}\n"
            f"פריטי תפריט: {_L('{menu_count}')}\n"
            f"חסימות פעילות: {_L('{blocks}')}\n"
            f"שינויי לוגו: {_L('{logos}')}\n"
            f"שינויי שפה / {_L('T9')}: {_L('{lang_t9}')}\n\n"
            f"{_L('{golden_rule}')}"
        ),
        "overwrite_src_err": (
            f"לא ניתן לשמור ישירות על קובץ ה-{_L('.PAC')} המקורי. יש לבחור שם קובץ יעד חדש."
        ),
        "build_success_msg": (
            f"קובץ הקושחה נבנה ואומת בהצלחה:\n{_L('{path}')}\n\n"
            f"זכרו: בעת הצריבה יש להסיר את הסימון מ-{_L('EraseUserNV')}!"
        ),
        "cli_desc": f"ערכת כלים פתוחה להתאמת קושחות נוקיה {_L('4G')} ({_L('Unisoc T117 / UMS9117')})",
        "cli_missing_serial": (
            f"ספריית {_L('pyserial')} אינה מותקנת (נדרשת לתקשורת {_L('USB/BSL')}). "
            f"התקינו באמצעות: {_L('pip install pyserial')}"
        ),
        "cli_missing_pil": (
            f"ספריית {_L('Pillow')} אינה מותקנת (נדרשת לעיבוד תמונות לוגו). "
            f"התקינו באמצעות: {_L('pip install pillow')}"
        ),

        # GUI Helper Keys
        "btn_clear": "ניקוי",
        "none_label": "ללא",
        "yes_label": "כן",
        "no_label": "לא",
        "part_status_editable": f"ניתן לעריכה ({_L('NV / MMIRes')})",
        "part_status_protected_rsa": f"מוגן ({_L('SHA-256 + RSA')})",
        "part_status_protected": f"מוגן ({_L('SHA-256')})",
        "part_status_control": "בקרה / ריק",
        "dhtb_ok_short": "חתום (תקין)",
        "dhtb_fail_short": "חתימה שגויה",
        "dhtb_none_short": "-",
        "choose_out_dir": "בחירת תיקיית פלט",
        "choose_extracted_dir": "בחירת תיקיית מחיצות מחולצות",
        "choose_pac_compare": f"בחירת קובץ {_L('.PAC')} להשוואה",
        "choose_template_pac": f"בחירת קובץ {_L('.PAC')} כתבנית בסיס",
        "choose_dhtb_file": f"בחירת קובץ בינארי לבדיקת {_L('DHTB')}",
        "use_loaded_template_q": f"להשתמש בקובץ ה-{_L('.PAC')} הטעון כתבנית בסיס?\n{_L('{path}')}",
        "unpack_done_msg": f"חולצו {_L('{count}')} מחיצות אל:\n{_L('{path}')}",
        "pack_done_msg": f"קובץ ה-{_L('.PAC')} נארז בהצלחה:\n{_L('{path}')}\nהוחלפו: {_L('{replaced}')}  |  ללא שינוי: {_L('{unchanged}')}",
        "verify_match_msg": f"האימות הצליח: כל {_L('{count}')} המחיצות המוגנות זהות לפי {_L('SHA-256')}.",
        "verify_diff_msg": f"זוהו הבדלים ב-{_L('{count}')} מחיצות:\n{_L('{details}')}",
        "menu_layout_fmt": f"מבנה: {_L('{layout}')}  |  קיבולת: {_L('{max_slots}')}  |  במקור: {_L('{stock_count}')}",
        "app_unknown_fmt": f"יישום לא מוכר ({_L('0x{id_hex}')})",
        "unverified_blocked_msg": (
            f"סומנו מזהים לא מאומתים ({_L('{ids}')}). יש לאפשר הוספת מזהים לא מאומתים בלשונית 3 לפני הבנייה."
        ),
        "logo_unsupported_state": f"לא ניתן לנתח את טבלת הלוגו בקובץ {_L('MMIRes')} זה.",
        "logo_export_done": f"יוצאו {_L('{count}')} תמונות {_L('PNG')} אל:\n{_L('{path}')}",
        "col_slot": "חריץ",
        "col_id": "מזהה",
        "col_lang_name": "שם שפה",
        "col_t9_lang": "שפה",
        "col_t9_data_sz": "גודל נתונים",
        "col_t9_cap_sz": "קיבולת חריץ",
        "col_t9_keymap": "פריסת מקשים",
        "lang_rename_example": f"פורמט: {_L('3:English, 5:Spanish')}",
        "lang_rename_ok": f"תקין ({_L('{count}')} שינויי שם)",
        "lang_rename_err": f"לא תקין: {_L('{detail}')}",
        "invalid_mmi_file": f"קובץ {_L('MMIRes')} אינו תקני: חסרה כותרת {_L('sres')}.",
        "nv_size_auto": f"אוטומטי (מה-{_L('PAC')} / {_L('723880')})",
        "resume_dir_lbl": f"תיקייה להמשך חילוץ (אופציונלי):",
        "restore_file_lbl": f"קובץ גיבוי {_L('FixNV (.bin)')}:",
        "restore_mode_lbl": "מצב שחזור:",
        "luhn_valid": f"{_L('Luhn')} תקין",
        "luhn_invalid": f"שגוי (15 ספרות + {_L('Luhn')})",
        "confirm_restore_msg": (
            f"לאשר שחזור {_L('NV')} למכשיר?\n"
            f"מצב: {_L('{mode}')}\n"
            f"הרצת ניסיון: {_L('{dry_run}')}\n"
            f"מחיקת {_L('RunNV')}: {_L('{erase_run}')}\n"
            f"מחיקת {_L('UserNV')}: {_L('{erase_user}')}"
        ),
        "confirm_reset_nv_msg": (
            f"למחוק את מחיצות הריצה שנבחרו במכשיר המחובר?\n"
            f"מחיקת {_L('RunNV')}: {_L('{erase_run}')}\n"
            f"מחיקת {_L('UserNV')}: {_L('{erase_user}')}"
        ),
        "confirm_imei_msg": (
            f"לכתוב את מספרי ה-{_L('IMEI')} המקוריים ל-{_L('NVRAM')}?\n"
            f"{_L('IMEI 1')}: {_L('{imei1}')}\n"
            f"{_L('IMEI 2')}: {_L('{imei2}')}\n"
            f"הרצת ניסיון: {_L('{dry_run}')}"
        ),
        "op_done_msg": f"הפעולה הסתיימה בהצלחה: {_L('{op}')}",
        "op_cancelled_msg": f"הפעולה בוטלה: {_L('{op}')}",
    },

    # ----------------------------------------------------------------- ENGLISH
    "en": {
        # Common / Toolbar
        "app_title": "Nokia 4G ROM Customizer (Unisoc T117)",
        "lang_label": "Language:",
        "load_pac": "Load .PAC...",
        "no_pac_loaded": "No .PAC loaded. Load a stock firmware .PAC file to begin.",
        "pac_loaded_banner": "{name}  |  {count} partitions  |  {size} bytes  |  {crc}",
        "status_crc_ok": "CRC OK",
        "status_crc_bad": "CRC Bad",
        "status_anchors": "Anchors: {ok}/{total}",
        "status_logos": "Boot Logos: {status}",
        "status_langs": "Languages: {count}",
        "status_t9": "T9 Dicts: {count}",
        "status_fdl_ready": "FDL Ready ({source})",
        "status_fdl_missing": "FDL Missing",
        "usb_waiting": "Waiting for USB device in BROM mode...",
        "usb_connected": "Connected on {port}",
        "build_rom_btn": "Build Custom .PAC",
        "cancel_btn": "Cancel",
        "working": "Working...",
        "ready": "Ready.",
        "copy_log": "Copy Log",
        "clear_log": "Clear Log",
        "erase_usernv_reminder": (
            "Flashing reminder: uncheck 'EraseUserNV' in Unisoc ResearchDownload / UpgradeDownload "
            "to preserve modem network state and user calibration."
        ),
        "golden_rule_banner": (
            "Golden Rule (SHA-256): Only NV and MMIRes are ever modified. "
            "All signed partitions are verified against the source before saving."
        ),
        "btn_browse": "Browse...",
        "btn_refresh": "Refresh",
        "error_title": "Error",
        "warning_title": "Warning",
        "info_title": "Information",
        "confirm_title": "Confirm Action",
        "log_title": "Activity Log",

        # Tab names
        "tab_overview": "1. Overview & PAC",
        "tab_menu": "2. Main Menu",
        "tab_blocks": "3. Blocks & Safety",
        "tab_logo": "4. Boot Logo",
        "tab_lang_t9": "5. Languages & T9",
        "tab_phone": "6. USB / BSL Phone Tools",

        # Tab 1: Overview & PAC Tools
        "overview_intro": (
            "Inspects .PAC structure, validates CRC-16/ARC checksums, and provides safe "
            "unpack, verification, repack, and DHTB signature checks."
        ),
        "golden_rule_title": "Golden Rule Safety — SHA-256 Partition Integrity",
        "golden_rule_desc": (
            "On Nokia 4G Unisoc T117 / UMS9117 devices, executable partitions "
            "(boot0, boot1, EXEC_KERNEL_IMAGE, EXEC_USER_IMAGE, DSPs, CM4, fdl1/2) are RSA-signed "
            "(DHTB headers). Modifying even a single byte causes a bootloop.\n"
            "This toolkit writes ONLY inside NV and MMIRes, recalculates CRC1/CRC2, and checks "
            "the SHA-256 digest of every other partition before writing output."
        ),
        "partitions_title": ".PAC Partitions",
        "col_idx": "#",
        "col_fid": "File ID",
        "col_fname": "File Name",
        "col_size": "Size (bytes)",
        "col_signed": "DHTB Signed",
        "col_status": "Status",
        "btn_unpack_pac": "Unpack .PAC to Folder",
        "btn_verify_pac": "Verify .PAC vs Original",
        "btn_pack_extracted": "Pack .PAC from Extraction",
        "btn_check_dhtb": "Check DHTB Signatures",
        "erase_du_blocked": (
            "Blocked for safety: this .PAC contains an EraseDU command partition, which can wipe "
            "calibration and cause reboot loops. Use a clean base .PAC template."
        ),
        "help_overview": (
            "Beginner tip: start from a clean stock .PAC matching your device variant. "
            "Never pack a phone RunNV dump into a .PAC — only FixNV is valid for flashing."
        ),

        # Tab 2: Main Menu
        "menu_intro": (
            "Select which applications appear in the main menu (NV item 0x02A8 — mirrored "
            "3x3 grid and 1x1 list tables)."
        ),
        "menu_explain": (
            "The firmware reads app IDs from the mirrored NV menu tables and stops at the first zero entry. "
            "Unchecking hides an app from the main menu; to block shortcut keys too, enable the safety blocks in Tab 3."
        ),
        "menu_search": "Filter apps by name or hex ID:",
        "btn_select_all": "Select All",
        "btn_deselect_all": "Deselect All",
        "btn_kosher_preset": "Apply Kosher Preset",
        "btn_move_up": "Move Up",
        "btn_move_down": "Move Down",
        "menu_count_fmt": "Selected: {count} / {max} menu slots",
        "menu_limit_warn": "Menu exceeds maximum allowed slots ({max}). Remove items before building.",
        "badge_verified": "Verified",
        "badge_candidate": "Candidate",
        "badge_unknown": "Unverified",
        "show_unverified_chk": "Show unverified app IDs not present in stock menu",

        # Catalog Apps (31 items: 0x01..0x24)
        "app_01": "Phone / Call Log",
        "app_02": "Contacts",
        "app_03": "Gallery",
        "app_04": "Web Browser (Candidate)",
        "app_05": "Messages (SMS)",
        "app_06": "Camera",
        "app_07": "Facebook / Social (Candidate)",
        "app_08": "FM Radio / Snake (Candidate)",
        "app_09": "Alarm Clock / FM Radio (Candidate)",
        "app_0A": "Music",
        "app_0B": "Browser / Game (Candidate)",
        "app_0C": "Settings",
        "app_0D": "Files",
        "app_0E": "Tools",
        "app_12": "Video Player",
        "app_14": "Cloud Apps",
        "app_16": "Game / SIM STK 1 (Candidate)",
        "app_17": "Game / SIM STK 2 (Candidate)",
        "app_18": "Game: Racing (Candidate)",
        "app_19": "Game: Doodle Jump (Candidate)",
        "app_1A": "Game: Crossy Road (Candidate)",
        "app_1B": "Game: Ninja Up (Candidate)",
        "app_1C": "Game: Air Strike (Candidate)",
        "app_1D": "Game: Snake (Candidate)",
        "app_1E": "SIM Toolkit / Game (Candidate)",
        "app_1F": "Game: BlackJack",
        "app_20": "Calendar",
        "app_21": "Calculator",
        "app_22": "Voice Recorder",
        "app_23": "Flashlight",
        "app_24": "Counters",

        # Tab 3: App Blocks & Safety
        "blocks_intro": (
            "Structural anchor-based resource blocks in MMIRes and NV settings — works across firmware "
            "variants without fragile hardcoded offsets."
        ),
        "blocks_explain": (
            "Each resource block redirects the target descriptor pointer to 0x41xxxxxx (unmapped address). "
            "Launching the app triggers a clean Data Abort -> PMIC instant power-off (<50 ms) with no hardware harm; "
            "the phone powers back on normally."
        ),
        "blk_browser_title": "Block Web Browser / Internet",
        "blk_browser_desc": (
            "Disables browser via NV item 0x0286 (LSK selector) and MMIRes resource pointers "
            "(powers off if opened), and removes it from the menu."
        ),
        "blk_radio_title": "Block FM Radio",
        "blk_radio_desc": (
            "Patches FM Radio shortcut descriptors and ABMR UI/background images in MMIRes "
            "(powers off if opened), and removes it from the menu."
        ),
        "blk_icon24_title": "Block Shared 24x24 Icon Resource",
        "blk_icon24_desc": (
            "Clears palette and sets control byte 0x41 on a shared 24x24 ABMR asset (attributed to FM Radio "
            "or Snake depending on firmware variant). Recommended for complete blocking."
        ),
        "blk_cloud_title": "Remove Cloud App",
        "blk_cloud_desc": (
            "Removes Cloud (0x14) from the NV menu table. No separate MMIRes resource patch is used."
        ),
        "blk_gradient_title": "Cosmetic Gradient Ramp Patch",
        "blk_gradient_desc": (
            "Flattens 10 bytes in an MMIRes gradient ramp to 0x30 matching verified firmware builds."
        ),
        "blk_status_ready": "Ready",
        "blk_status_applied": "Already Applied",
        "blk_status_partial": "Partially Applied",
        "blk_status_unsupported": "Anchor Not Found in This ROM",
        "allow_unverified_chk": "Allow adding unverified app IDs not in base ROM",
        "allow_unverified_desc": (
            "Adding unverified IDs does not brick the device, but may show blank entries or missing icons "
            "if the firmware does not implement that ID."
        ),

        # Tab 4: Boot Logo
        "logo_intro": (
            "Inspect, export, and replace the two boot logo slots stored inside MMIRes without external tools."
        ),
        "logo_explain": (
            "Decodes and encodes Spreadtrum RGB565 RLE (0x1003) BMP payloads and updates the sres section table "
            "and 12-byte trailers cleanly. A byte-exact codec self-test runs before allowing modifications."
        ),
        "logo_slot_fmt": "Slot {slot} ({w}x{h})",
        "logo_orig_lbl": "Original:",
        "logo_new_lbl": "Preview (New):",
        "logo_mode_keep": "Keep Original",
        "logo_mode_image": "Custom Image",
        "logo_mode_black": "Solid Black Screen",
        "logo_fit_lbl": "Image Fit Mode:",
        "logo_fit_contain": "Contain (centered, keep aspect)",
        "logo_fit_cover": "Cover (fill screen, crop edges)",
        "logo_fit_stretch": "Stretch (fill exact bounds)",
        "logo_same_all": "Use same setting for both slots",
        "logo_export_png": "Export Original Logos to PNG",
        "logo_selftest_ok": "RLE Codec Self-Test: PASS (byte-exact round-trip)",
        "logo_selftest_fail": "RLE Codec Self-Test: FAIL — firmware variant unsupported for logo replacement",
        "logo_slots_ok": "{count} slot(s) OK",
        "logo_slots_fail": "{count} slot(s) — codec check failed",
        "logo_no_pil": "Pillow is not installed. Image preview/conversion is disabled (pip install pillow).",
        "hide_hmd_logo_chk": "Blank all boot splash slots to black screen (safe RLE)",
        "hide_hmd_logo_desc": (
            "Safely blanks every boot splash slot to solid black using the verified RLE 0x1003 codec "
            "(automatically skipped if slot customizations are configured above)."
        ),

        # Tab 5: Languages & T9
        "lang_t9_intro": (
            "Inspect compiled UI languages in MMIRes, load an externally edited MMIRes, or transplant XT9 dictionaries."
        ),
        "lang_table_title": "Compiled Languages ('lang' section)",
        "lang_rename_title": "Rename Language Display Slot",
        "lang_rename_hint": "Maximum {max_len} ASCII characters.",
        "lang_ascii_warn": (
            "Language slot labels in MMIRes must use ASCII characters only (max 19 chars). "
            "Note: menu names stored in the signed kernel cannot be modified."
        ),
        "custom_mmi_lbl": "Custom edited MMIRes file (.bin):",
        "custom_mmi_hint": (
            "Optional: supply an externally edited mmi_res.bin (must start with 'sres' header)."
        ),
        "t9_table_title": "Detected XT9 Predictive Dictionaries",
        "t9_src_lbl": "Source MMIRes or .PAC for T9 transplant:",
        "t9_dst_slot_lbl": "Target slot (overwrite):",
        "t9_src_slot_lbl": "Source slot (copy from):",
        "t9_keep_id_chk": "Preserve target language ID byte (recommended so firmware keeps binding)",
        "t9_preview_fit_ok": "Fits cleanly: source {src_size} B <= target {dst_size} B ({pad} B padding)",
        "t9_preview_fit_fail": "Too large for target slot: source {src_size} B > target {dst_size} B",
        "t9_en": "English / Latin",
        "t9_he": "Hebrew",
        "t9_es": "Spanish",
        "t9_ar": "Arabic",
        "t9_fr": "French",
        "t9_de": "German",
        "t9_it": "Italian",
        "t9_pt": "Portuguese",
        "t9_ru": "Russian",
        "t9_bn": "Bengali",
        "t9_pl": "Polish",
        "t9_sv": "Swedish",
        "t9_da": "Danish",
        "t9_tr": "Turkish",
        "t9_fa": "Persian",
        "t9_hi": "Hindi",
        "t9_uk": "Ukrainian",
        "t9_unknown": "Unknown",

        # Tab 6: USB/BSL Phone Tools
        "phone_intro": (
            "Direct USB communication with the device via Unisoc BSL protocol (BootROM -> FDL1 -> FDL2)."
        ),
        "brom_guide_title": "How to Enter BROM Download Mode",
        "brom_guide_steps": (
            "1. Power off the phone and remove the battery for 5 seconds.\n"
            "2. Hold Left Soft Key (or '*') continuously.\n"
            "3. While holding, connect the USB cable and wait for the SPRD/Diag COM port."
        ),
        "fdl_source_lbl": "FDL1 / FDL2 Source:",
        "fdl_auto_pac": "Auto-extract from loaded .PAC",
        "fdl_custom_files": "Use custom fdl1.bin / fdl2.bin files",
        "fdl1_lbl": "FDL1 file:",
        "fdl2_lbl": "FDL2 file:",
        "nv_size_lbl": "NV size (bytes):",
        "out_folder_lbl": "Output / Backup folder:",
        "btn_backup": "1. Backup Live NV",
        "desc_backup": (
            "Reads FixNV and RunNV from the phone and saves them with SHA-256 verification. "
            "Always run this BEFORE any flashing or modification!"
        ),
        "btn_diagnose": "2. Diagnose & RF Fingerprint",
        "desc_diagnose": (
            "Displays model, firmware version, SKU, bands, IMEI, and unique RF calibration "
            "fingerprint (detects cross-flashed NV from another unit)."
        ),
        "btn_extract": "3. Extract Partitions",
        "desc_extract": (
            "Read-only dump of device flash partitions with manifest.json resume support "
            "and IMEI mismatch safety protection."
        ),
        "extract_full_chk": "Full dump (all readable chip partitions)",
        "btn_restore": "4. Restore NV from Backup",
        "desc_restore": (
            "Restores RF calibration, region/band items, or full NV from a valid backup "
            "(always captures an automatic safety backup of live NV before writing)."
        ),
        "restore_mode_cal": "RF Calibration only (13 factory calibration items)",
        "restore_mode_region": "Region, SKU & Bands only (preserves IMEI & calibration)",
        "restore_mode_full": "Full NV (ONLY from a backup of THIS exact unit!)",
        "dry_run_chk": "Dry-run only (show diff, write nothing)",
        "erase_run_chk": "Erase RunNV after write (recommended)",
        "erase_user_chk": "Erase UserNV (Warning: resets modem network cache & user state)",
        "btn_reset_nv": "5. Reset RunNV / UserNV",
        "desc_reset_nv": (
            "Erases RunNV and UserNV on the device so the modem rebuilds runtime state cleanly from FixNV."
        ),
        "btn_imei": "6. Recover Original IMEI",
        "desc_imei": (
            "Restores the device's original factory IMEIs after NVRAM corruption "
            "(validates Luhn check digit and saves a safety backup first)."
        ),
        "imei1_lbl": "IMEI 1 (15 digits):",
        "imei2_lbl": "IMEI 2 (15 digits):",
        "imei_disclaimer": (
            "Important notice: Use strictly to restore the original factory IMEI numbers printed on your "
            "device label/packaging after NVRAM loss. Cloning or unauthorized IMEI modification is strictly prohibited."
        ),

        # Build & Confirm dialogs / CLI
        "build_summary_title": "Confirm Firmware Build",
        "build_summary_body": (
            "Source: {src}\n"
            "Output: {dst}\n"
            "Menu items: {menu_count}\n"
            "Active blocks: {blocks}\n"
            "Boot logo changes: {logos}\n"
            "Language / T9 changes: {lang_t9}\n\n"
            "{golden_rule}"
        ),
        "overwrite_src_err": "Cannot overwrite the loaded source .PAC directly. Choose a new output filename.",
        "build_success_msg": (
            "Custom ROM built and verified successfully:\n{path}\n\n"
            "Reminder: uncheck 'EraseUserNV' when flashing!"
        ),
        "cli_desc": "Open-source Nokia 4G (Unisoc T117 / UMS9117) ROM customizer & maintenance toolkit",
        "cli_missing_serial": "pyserial is not installed (required for USB/BSL tools). Install with: pip install pyserial",
        "cli_missing_pil": "Pillow is not installed (required for boot logo image conversion). Install with: pip install pillow",

        # GUI Helper Keys
        "btn_clear": "Clear",
        "none_label": "None",
        "yes_label": "Yes",
        "no_label": "No",
        "part_status_editable": "Editable (NV / MMIRes)",
        "part_status_protected_rsa": "Protected (SHA-256 + RSA)",
        "part_status_protected": "Protected (SHA-256)",
        "part_status_control": "Control / Empty",
        "dhtb_ok_short": "Signed (OK)",
        "dhtb_fail_short": "Signed (FAIL)",
        "dhtb_none_short": "-",
        "choose_out_dir": "Select output folder",
        "choose_extracted_dir": "Select extracted partition folder",
        "choose_pac_compare": "Select .PAC file to compare",
        "choose_template_pac": "Select base template .PAC file",
        "choose_dhtb_file": "Select binary file to verify DHTB signature",
        "use_loaded_template_q": "Use the currently loaded .PAC as template?\n{path}",
        "unpack_done_msg": "Extracted {count} partition(s) to:\n{path}",
        "pack_done_msg": "Packed .PAC successfully:\n{path}\nReplaced: {replaced}  |  Unchanged: {unchanged}",
        "verify_match_msg": "Verification passed: all {count} protected partitions match by SHA-256.",
        "verify_diff_msg": "Differences detected across {count} partition(s):\n{details}",
        "menu_layout_fmt": "Layout: {layout}  |  Max slots: {max_slots}  |  Stock items: {stock_count}",
        "app_unknown_fmt": "Unknown App (0x{id_hex})",
        "unverified_blocked_msg": (
            "Unverified app ID(s) selected ({ids}). Enable 'Allow adding unverified app IDs' in Tab 3 before building."
        ),
        "logo_unsupported_state": "Boot logo section table could not be parsed in this MMIRes.",
        "logo_export_done": "Exported {count} boot logo PNG(s) to:\n{path}",
        "col_slot": "Slot",
        "col_id": "ID",
        "col_lang_name": "Language Name",
        "col_t9_lang": "Language",
        "col_t9_data_sz": "Data Size",
        "col_t9_cap_sz": "Slot Capacity",
        "col_t9_keymap": "Keymap",
        "lang_rename_example": "Format: 3:English, 5:Spanish",
        "lang_rename_ok": "Valid ({count} rename(s))",
        "lang_rename_err": "Invalid: {detail}",
        "invalid_mmi_file": "Invalid MMIRes file: missing 'sres' header.",
        "nv_size_auto": "Auto (from PAC / 723880)",
        "resume_dir_lbl": "Resume folder (optional):",
        "restore_file_lbl": "Backup FixNV file (.bin):",
        "restore_mode_lbl": "Restore mode:",
        "luhn_valid": "Luhn OK",
        "luhn_invalid": "Invalid (15 digits + Luhn)",
        "confirm_restore_msg": (
            "Proceed with NV restore to the device?\n"
            "Mode: {mode}\n"
            "Dry-run: {dry_run}\n"
            "Erase RunNV: {erase_run}\n"
            "Erase UserNV: {erase_user}"
        ),
        "confirm_reset_nv_msg": (
            "Erase selected runtime NV partitions on the connected phone?\n"
            "Erase RunNV: {erase_run}\n"
            "Erase UserNV: {erase_user}"
        ),
        "confirm_imei_msg": (
            "Write original factory IMEIs into live NVRAM?\n"
            "IMEI 1: {imei1}\n"
            "IMEI 2: {imei2}\n"
            "Dry-run: {dry_run}"
        ),
        "op_done_msg": "Operation completed: {op}",
        "op_cancelled_msg": "Operation cancelled: {op}",
    },

    # ----------------------------------------------------------------- SPANISH
    "es": {
        # Common / Toolbar
        "app_title": "Personalizador de ROM Nokia 4G (Unisoc T117)",
        "lang_label": "Idioma:",
        "load_pac": "Cargar .PAC...",
        "no_pac_loaded": "No hay ningún .PAC cargado. Carga un firmware .PAC base para empezar.",
        "pac_loaded_banner": "{name}  |  {count} particiones  |  {size} bytes  |  {crc}",
        "status_crc_ok": "CRC OK",
        "status_crc_bad": "CRC Erróneo",
        "status_anchors": "Anclas: {ok}/{total}",
        "status_logos": "Logos de arranque: {status}",
        "status_langs": "Idiomas: {count}",
        "status_t9": "Diccionarios T9: {count}",
        "status_fdl_ready": "FDL Listo ({source})",
        "status_fdl_missing": "Falta FDL",
        "usb_waiting": "Esperando teléfono por USB en modo BROM...",
        "usb_connected": "Conectado en {port}",
        "build_rom_btn": "Generar .PAC Personalizado",
        "cancel_btn": "Cancelar",
        "working": "Procesando...",
        "ready": "Listo.",
        "copy_log": "Copiar Registro",
        "clear_log": "Limpiar Registro",
        "erase_usernv_reminder": (
            "Recordatorio al flashear: desmarca 'EraseUserNV' en ResearchDownload / UpgradeDownload "
            "para conservar la memoria de red y calibración del equipo."
        ),
        "golden_rule_banner": (
            "Regla de Oro (SHA-256): Solo se modifican NV y MMIRes. "
            "Todas las particiones firmadas se verifican contra el origen antes de guardar."
        ),
        "btn_browse": "Examinar...",
        "btn_refresh": "Actualizar",
        "error_title": "Error",
        "warning_title": "Advertencia",
        "info_title": "Información",
        "confirm_title": "Confirmar Acción",
        "log_title": "Registro de Actividad",

        # Tab names
        "tab_overview": "1. Resumen y PAC",
        "tab_menu": "2. Menú Principal",
        "tab_blocks": "3. Bloqueos y Seguridad",
        "tab_logo": "4. Logo de Arranque",
        "tab_lang_t9": "5. Idiomas y T9",
        "tab_phone": "6. Herramientas USB / BSL",

        # Tab 1: Overview & PAC Tools
        "overview_intro": (
            "Inspecciona la estructura del archivo .PAC, valida los CRC-16/ARC y ofrece herramientas "
            "para desempaquetar, verificar, reempaquetar y comprobar firmas DHTB."
        ),
        "golden_rule_title": "Regla de Oro de Seguridad — Integridad SHA-256",
        "golden_rule_desc": (
            "En los Nokia 4G con chipset Unisoc T117 / UMS9117, las particiones ejecutables "
            "(boot0, boot1, EXEC_KERNEL_IMAGE, EXEC_USER_IMAGE, DSPs, CM4, fdl1/2) llevan firma RSA (cabecera DHTB). "
            "Modificar un solo byte provoca un fallo de arranque.\n"
            "Esta herramienta escribe ÚNICAMENTE dentro de NV y MMIRes, recalcula CRC1/CRC2 y verifica "
            "el SHA-256 de todas las demás particiones antes de guardar."
        ),
        "partitions_title": "Particiones del .PAC",
        "col_idx": "#",
        "col_fid": "ID Partición",
        "col_fname": "Archivo",
        "col_size": "Tamaño (bytes)",
        "col_signed": "Firma DHTB",
        "col_status": "Estado",
        "btn_unpack_pac": "Desempaquetar .PAC a Carpeta",
        "btn_verify_pac": "Verificar .PAC vs Original",
        "btn_pack_extracted": "Empaquetar .PAC desde Extracción",
        "btn_check_dhtb": "Comprobar Firmas DHTB",
        "erase_du_blocked": (
            "Bloqueado por seguridad: este archivo .PAC contiene la partición EraseDU, la cual puede "
            "borrar la calibración y causar reinicios continuos. Utiliza una plantilla .PAC limpia."
        ),
        "help_overview": (
            "Consejo inicial: parte siempre de un .PAC oficial correspondiente a tu variante de dispositivo. "
            "Nunca empaquetes un volcado RunNV en un .PAC; solo FixNV es válido para flasheo."
        ),

        # Tab 2: Main Menu
        "menu_intro": (
            "Elige qué aplicaciones se muestran en el menú principal (ítem NV 0x02A8 — "
            "tablas espejo 3x3 y 1x1)."
        ),
        "menu_explain": (
            "El firmware lee los IDs de las tablas espejo en NV hasta el primer valor cero. "
            "Desmarcar una app la oculta del menú; para bloquear accesos directos, activa los bloqueos en la Pestaña 3."
        ),
        "menu_search": "Buscar aplicación por nombre o ID hex:",
        "btn_select_all": "Marcar Todas",
        "btn_deselect_all": "Desmarcar Todas",
        "btn_kosher_preset": "Aplicar Preset Kosher",
        "btn_move_up": "Subir",
        "btn_move_down": "Bajar",
        "menu_count_fmt": "Seleccionadas: {count} / {max} entradas de menú",
        "menu_limit_warn": "Se superó el límite máximo de entradas ({max}). Quita elementos antes de generar.",
        "badge_verified": "Verificado",
        "badge_candidate": "Candidato",
        "badge_unknown": "Sin verificar",
        "show_unverified_chk": "Mostrar IDs no verificados ausentes en el menú base",

        # Catalog Apps (31 items: 0x01..0x24)
        "app_01": "Teléfono / Registro de llamadas",
        "app_02": "Contactos",
        "app_03": "Galería",
        "app_04": "Navegador Web (Candidato)",
        "app_05": "Mensajes (SMS)",
        "app_06": "Cámara",
        "app_07": "Facebook / Red social (Candidato)",
        "app_08": "Radio FM / Snake (Candidato)",
        "app_09": "Reloj / Radio FM (Candidato)",
        "app_0A": "Música",
        "app_0B": "Navegador / Juego (Candidato)",
        "app_0C": "Ajustes",
        "app_0D": "Archivos",
        "app_0E": "Herramientas",
        "app_12": "Reproductor de video",
        "app_14": "Aplicaciones Cloud",
        "app_16": "Juego / SIM STK 1 (Candidato)",
        "app_17": "Juego / SIM STK 2 (Candidato)",
        "app_18": "Juego: Carreras (Candidato)",
        "app_19": "Juego: Doodle Jump (Candidato)",
        "app_1A": "Juego: Crossy Road (Candidato)",
        "app_1B": "Juego: Ninja Up (Candidato)",
        "app_1C": "Juego: Air Strike (Candidato)",
        "app_1D": "Juego: Snake (Candidato)",
        "app_1E": "SIM Toolkit / Juego (Candidato)",
        "app_1F": "Juego: BlackJack",
        "app_20": "Calendario",
        "app_21": "Calculadora",
        "app_22": "Grabadora de voz",
        "app_23": "Linterna",
        "app_24": "Contadores",

        # Tab 3: App Blocks & Safety
        "blocks_intro": (
            "Bloqueos estructurales basados en anclas dentro de MMIRes y ajustes NV — "
            "funcionan en múltiples variantes de firmware sin direcciones absolutas frágiles."
        ),
        "blocks_explain": (
            "Cada bloqueo redirige el puntero de un recurso hacia 0x41xxxxxx (dirección no mapeada). "
            "Al intentar abrir la aplicación, la CPU genera un Data Abort y el equipo se apaga en <50 ms "
            "sin daño alguno; vuelve a encender con normalidad."
        ),
        "blk_browser_title": "Bloquear Navegador / Internet",
        "blk_browser_desc": (
            "Deshabilita el navegador mediante el ítem NV 0x0286 y punteros de MMIRes "
            "(apaga el teléfono al abrirlo), y lo retira del menú."
        ),
        "blk_radio_title": "Bloquear Radio FM",
        "blk_radio_desc": (
            "Parchea los descriptores de acceso directo e imágenes ABMR de interfaz/fondo de la Radio FM "
            "en MMIRes (apaga al abrirla), y la quita del menú."
        ),
        "blk_icon24_title": "Bloquear Icono Compartido 24x24",
        "blk_icon24_desc": (
            "Limpia la paleta y coloca el byte de control 0x41 en un recurso ABMR 24x24 (asociado a Radio FM "
            "o Snake según la variante de ROM). Recomendado para bloqueo completo."
        ),
        "blk_cloud_title": "Quitar Aplicación Cloud",
        "blk_cloud_desc": (
            "Elimina Cloud (0x14) de la tabla de menú en NV. No requiere parche adicional en MMIRes."
        ),
        "blk_gradient_title": "Parche Cosmético de Degradado",
        "blk_gradient_desc": (
            "Aplana 10 bytes en una rampa de degradado de MMIRes a 0x30 siguiendo compilaciones verificadas."
        ),
        "blk_status_ready": "Listo",
        "blk_status_applied": "Ya aplicado",
        "blk_status_partial": "Aplicado parcialmente",
        "blk_status_unsupported": "Ancla no encontrada en esta ROM",
        "allow_unverified_chk": "Permitir agregar IDs no verificados ausentes en la ROM base",
        "allow_unverified_desc": (
            "Agregar IDs no verificados no daña el equipo, pero puede mostrar espacios en blanco "
            "o iconos faltantes si el firmware no implementa ese ID."
        ),

        # Tab 4: Boot Logo
        "logo_intro": (
            "Visualiza, exporta y reemplaza las dos ranuras de logo de arranque en MMIRes sin herramientas externas."
        ),
        "logo_explain": (
            "Decodifica y recodifica imágenes BMP comprimidas con RLE RGB565 (0x1003) de Spreadtrum y actualiza "
            "la tabla sres y los remolques de 12 bytes. Ejecuta una autoprueba byte a byte antes de modificar."
        ),
        "logo_slot_fmt": "Ranura {slot} ({w}x{h})",
        "logo_orig_lbl": "Original:",
        "logo_new_lbl": "Vista previa (Nuevo):",
        "logo_mode_keep": "Mantener original",
        "logo_mode_image": "Imagen personalizada",
        "logo_mode_black": "Pantalla negra sólida",
        "logo_fit_lbl": "Ajuste de imagen:",
        "logo_fit_contain": "Contener (centrada, sin deformar)",
        "logo_fit_cover": "Cubrir (llenar pantalla, recortar bordes)",
        "logo_fit_stretch": "Estirar (ajustar exactamente)",
        "logo_same_all": "Usar la misma configuración en ambas ranuras",
        "logo_export_png": "Exportar logos originales a PNG",
        "logo_selftest_ok": "Autoprueba de códec RLE: CORRECTA (idéntico byte a byte)",
        "logo_selftest_fail": "Autoprueba de códec RLE: FALLÓ — variante de firmware no compatible",
        "logo_slots_ok": "{count} slot(s) OK",
        "logo_slots_fail": "{count} slot(s) — falló verificación de códec",
        "logo_no_pil": "Pillow no está instalado. Vista previa y conversión deshabilitadas (pip install pillow).",
        "hide_hmd_logo_chk": "Dejar todos los slots de logo en pantalla negra (RLE seguro)",
        "hide_hmd_logo_desc": (
            "Reemplaza de forma segura todos los slots de arranque por negro sólido usando el códec RLE 0x1003 verificado "
            "(se omite automáticamente si ya configuraste logos personalizados arriba)."
        ),

        # Tab 5: Languages & T9
        "lang_t9_intro": (
            "Inspecciona los idiomas compilados en MMIRes, carga un MMIRes editado externamente "
            "o trasplanta diccionarios predictivos XT9."
        ),
        "lang_table_title": "Idiomas compilados (sección 'lang')",
        "lang_rename_title": "Renombrar etiqueta del slot de idioma",
        "lang_rename_hint": "Máximo {max_len} caracteres ASCII.",
        "lang_ascii_warn": (
            "Los nombres de slot en MMIRes deben usar solo caracteres ASCII (máximo 19). "
            "Nota: los nombres visibles en el menú del kernel firmado no pueden modificarse."
        ),
        "custom_mmi_lbl": "Archivo MMIRes editado externamente (.bin):",
        "custom_mmi_hint": (
            "Opcional: selecciona un mmi_res.bin válido (debe iniciar con la firma 'sres')."
        ),
        "t9_table_title": "Diccionarios predictivos XT9 detectados",
        "t9_src_lbl": "MMIRes o .PAC de origen para trasplante T9:",
        "t9_dst_slot_lbl": "Slot de destino (sobrescribir):",
        "t9_src_slot_lbl": "Slot de origen (copiar desde):",
        "t9_keep_id_chk": "Conservar el byte de ID de idioma del destino (recomendado)",
        "t9_preview_fit_ok": "Encaja correctamente: origen {src_size} B <= destino {dst_size} B ({pad} B de relleno)",
        "t9_preview_fit_fail": "Demasiado grande para el destino: origen {src_size} B > destino {dst_size} B",
        "t9_en": "Inglés / Latino",
        "t9_he": "Hebreo",
        "t9_es": "Español",
        "t9_ar": "Árabe",
        "t9_fr": "Francés",
        "t9_de": "Alemán",
        "t9_it": "Italiano",
        "t9_pt": "Portugués",
        "t9_ru": "Ruso",
        "t9_bn": "Bengalí",
        "t9_pl": "Polaco",
        "t9_sv": "Sueco",
        "t9_da": "Danés",
        "t9_tr": "Turco",
        "t9_fa": "Persa",
        "t9_hi": "Hindi",
        "t9_uk": "Ucraniano",
        "t9_unknown": "Desconocido",

        # Tab 6: USB/BSL Phone Tools
        "phone_intro": (
            "Comunicación USB directa con el teléfono mediante el protocolo BSL de Unisoc "
            "(BootROM -> FDL1 -> FDL2)."
        ),
        "brom_guide_title": "Cómo entrar en modo descarga BROM",
        "brom_guide_steps": (
            "1. Apaga el teléfono y retira la batería durante 5 segundos.\n"
            "2. Mantén pulsada la tecla de selección izquierda (Left Soft Key) o la tecla '*'.\n"
            "3. Sin soltar, conecta el cable USB y espera al puerto COM SPRD/Diag."
        ),
        "fdl_source_lbl": "Origen de FDL1 / FDL2:",
        "fdl_auto_pac": "Extraer automáticamente del .PAC cargado",
        "fdl_custom_files": "Seleccionar archivos fdl1.bin / fdl2.bin manualmente",
        "fdl1_lbl": "Archivo FDL1:",
        "fdl2_lbl": "Archivo FDL2:",
        "nv_size_lbl": "Tamaño NV (bytes):",
        "out_folder_lbl": "Carpeta de salida / respaldos:",
        "btn_backup": "1. Respaldar NV en vivo",
        "desc_backup": (
            "Lee FixNV y RunNV del dispositivo y los guarda con verificación SHA-256. "
            "¡Realiza este respaldo SIEMPRE antes de flashear o modificar nada!"
        ),
        "btn_diagnose": "2. Diagnóstico y huella RF",
        "desc_diagnose": (
            "Muestra modelo, versión de firmware, SKU, bandas, IMEI y huella única de calibración RF "
            "(detecta si se escribió la NV de otro teléfono)."
        ),
        "btn_extract": "3. Extraer particiones",
        "desc_extract": (
            "Volcado de solo lectura de las particiones flash con soporte para reanudar mediante "
            "manifest.json y protección contra mezcla de IMEI."
        ),
        "extract_full_chk": "Extracción completa (todas las particiones legibles del chip)",
        "btn_restore": "4. Restaurar NV desde respaldo",
        "desc_restore": (
            "Restaura calibración RF, parámetros de región/bandas o NV completa desde un respaldo válido "
            "(realiza una copia de seguridad automática de la NV actual antes de escribir)."
        ),
        "restore_mode_cal": "Solo calibración RF (13 bloques de fábrica)",
        "restore_mode_region": "Solo región, SKU y bandas (conserva IMEI y calibración)",
        "restore_mode_full": "NV completa (¡SOLO desde un respaldo de ESTE MISMO equipo!)",
        "dry_run_chk": "Simulacro (Dry-Run: muestra diferencias sin escribir)",
        "erase_run_chk": "Borrar RunNV tras escribir (recomendado)",
        "erase_user_chk": "Borrar UserNV (Advertencia: reinicia caché de red y estado de usuario)",
        "btn_reset_nv": "5. Reiniciar RunNV / UserNV",
        "desc_reset_nv": (
            "Borra RunNV y UserNV en el teléfono para forzar al módem a reconstruir el estado desde FixNV."
        ),
        "btn_imei": "6. Recuperar IMEI original",
        "desc_imei": (
            "Restaura los IMEI originales de fábrica tras pérdida o corrupción de NVRAM "
            "(verifica dígito Luhn y guarda respaldo previo de seguridad)."
        ),
        "imei1_lbl": "IMEI 1 (15 dígitos):",
        "imei2_lbl": "IMEI 2 (15 dígitos):",
        "imei_disclaimer": (
            "Aviso importante: Utilizar exclusivamente para restaurar los IMEI originales de fábrica "
            "impresos en la etiqueta del teléfono/caja tras una falla de NVRAM. Se prohíbe clonar o alterar IMEIs."
        ),

        # Build & Confirm dialogs / CLI
        "build_summary_title": "Confirmar generación de ROM",
        "build_summary_body": (
            "Origen: {src}\n"
            "Salida: {dst}\n"
            "Ítems en menú: {menu_count}\n"
            "Bloqueos activos: {blocks}\n"
            "Cambios de logo: {logos}\n"
            "Cambios de idioma / T9: {lang_t9}\n\n"
            "{golden_rule}"
        ),
        "overwrite_src_err": "No se puede sobrescribir el archivo .PAC de origen. Elige un nombre de salida nuevo.",
        "build_success_msg": (
            "ROM personalizada generada y verificada correctamente:\n{path}\n\n"
            "Recuerda: desmarca 'EraseUserNV' al flashear."
        ),
        "cli_desc": "Herramienta abierta de personalización y mantenimiento para Nokia 4G (Unisoc T117 / UMS9117)",
        "cli_missing_serial": "pyserial no está instalado (necesario para herramientas USB/BSL). Instala con: pip install pyserial",
        "cli_missing_pil": "Pillow no está instalado (necesario para conversión de imágenes de logo). Instala con: pip install pillow",

        # GUI Helper Keys
        "btn_clear": "Limpiar",
        "none_label": "Ninguno",
        "yes_label": "Sí",
        "no_label": "No",
        "part_status_editable": "Editable (NV / MMIRes)",
        "part_status_protected_rsa": "Protegida (SHA-256 + RSA)",
        "part_status_protected": "Protegida (SHA-256)",
        "part_status_control": "Control / Vacía",
        "dhtb_ok_short": "Firmada (OK)",
        "dhtb_fail_short": "Firma errónea",
        "dhtb_none_short": "-",
        "choose_out_dir": "Seleccionar carpeta de salida",
        "choose_extracted_dir": "Seleccionar carpeta con particiones extraídas",
        "choose_pac_compare": "Seleccionar archivo .PAC para comparar",
        "choose_template_pac": "Seleccionar archivo .PAC plantilla base",
        "choose_dhtb_file": "Seleccionar binario para verificar firma DHTB",
        "use_loaded_template_q": "¿Usar el .PAC cargado actualmente como plantilla?\n{path}",
        "unpack_done_msg": "Se extrajeron {count} partición(es) en:\n{path}",
        "pack_done_msg": ".PAC empaquetado correctamente:\n{path}\nReemplazadas: {replaced}  |  Sin cambios: {unchanged}",
        "verify_match_msg": "Verificación correcta: las {count} particiones protegidas coinciden por SHA-256.",
        "verify_diff_msg": "Diferencias encontradas en {count} partición(es):\n{details}",
        "menu_layout_fmt": "Tabla: {layout}  |  Máximo: {max_slots}  |  Original: {stock_count}",
        "app_unknown_fmt": "App desconocida (0x{id_hex})",
        "unverified_blocked_msg": (
            "Se marcaron IDs sin verificar ({ids}). Habilita 'Permitir agregar IDs no verificados' en la Pestaña 3 antes de generar."
        ),
        "logo_unsupported_state": "No se pudo analizar la tabla de logos en este MMIRes.",
        "logo_export_done": "Se exportaron {count} imagen(es) PNG en:\n{path}",
        "col_slot": "Slot",
        "col_id": "ID",
        "col_lang_name": "Nombre",
        "col_t9_lang": "Idioma",
        "col_t9_data_sz": "Tamaño datos",
        "col_t9_cap_sz": "Capacidad slot",
        "col_t9_keymap": "Mapa de teclas",
        "lang_rename_example": "Formato: 3:English, 5:Spanish",
        "lang_rename_ok": "Válido ({count} cambio(s))",
        "lang_rename_err": "Inválido: {detail}",
        "invalid_mmi_file": "Archivo MMIRes inválido: falta la cabecera 'sres'.",
        "nv_size_auto": "Auto (desde PAC / 723880)",
        "resume_dir_lbl": "Carpeta para reanudar (opcional):",
        "restore_file_lbl": "Archivo respaldo FixNV (.bin):",
        "restore_mode_lbl": "Modo de restauración:",
        "luhn_valid": "Luhn OK",
        "luhn_invalid": "Inválido (15 dígitos + Luhn)",
        "confirm_restore_msg": (
            "¿Confirmar restauración de NV en el teléfono?\n"
            "Modo: {mode}\n"
            "Simulacro: {dry_run}\n"
            "Borrar RunNV: {erase_run}\n"
            "Borrar UserNV: {erase_user}"
        ),
        "confirm_reset_nv_msg": (
            "¿Borrar las particiones NV de ejecución seleccionadas en el teléfono?\n"
            "Borrar RunNV: {erase_run}\n"
            "Borrar UserNV: {erase_user}"
        ),
        "confirm_imei_msg": (
            "¿Escribir los IMEI originales de fábrica en NVRAM?\n"
            "IMEI 1: {imei1}\n"
            "IMEI 2: {imei2}\n"
            "Simulacro: {dry_run}"
        ),
        "op_done_msg": "Operación completada: {op}",
        "op_cancelled_msg": "Operación cancelada: {op}",
    },
}


class Translator:
    """Runtime translator holding the active UI language and resolving formatted keys."""

    def __init__(self, lang: str | None = None) -> None:
        if lang is None:
            self._lang = detect_system_language()
        else:
            self._lang = "en"
            self.set_lang(lang)

    @staticmethod
    def _normalize_lang(lang: str) -> str:
        if not isinstance(lang, str) or not lang.strip():
            raise ValueError(f"Unsupported language: {lang!r}")
        matched = _match_lang_tag(lang)
        if matched is None or matched not in SUPPORTED_LANGS:
            raise ValueError(
                f"Unsupported language: {lang!r}. Supported: {SUPPORTED_LANGS}"
            )
        return matched

    @property
    def lang(self) -> str:
        return self._lang

    def get_lang(self) -> str:
        return self._lang

    def set_lang(self, lang: str) -> None:
        self._lang = self._normalize_lang(lang)

    def t(self, key: str, **kwargs: Any) -> str:
        """Resolve `key` in the active language (falling back to English, then `key`)."""
        table = STRINGS.get(self._lang, STRINGS["en"])
        template = self._lookup(table, key)
        if template is None:
            template = self._lookup(STRINGS["en"], key)
        if template is None:
            return key
        if kwargs:
            return _SAFE_FMT.format(template, **kwargs)
        return template

    @staticmethod
    def _lookup(table: dict[str, str], key: str) -> str | None:
        if key in table:
            return table[key]
        if key.startswith("app_"):
            alt = "app_" + key[4:].upper()
            if alt in table:
                return table[alt]
        return None

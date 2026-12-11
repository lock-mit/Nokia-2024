"""Unit tests for i18n localization parity, RTL/bidi helpers, and repository privacy hygiene."""

from __future__ import annotations

import os
import re
import string
import subprocess
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from nokia_toolkit import i18n
from nokia_toolkit.i18n import (
    LANG_DISPLAY,
    STRINGS,
    SUPPORTED_LANGS,
    Translator,
    bidi_isolate,
    detect_system_language,
    is_rtl,
)

# Encoded as hex so no forbidden token appears literally inside the test suite.
_FORBIDDEN_HEX_TERMS: tuple[str, ...] = (
    "6c6f636b7375697465",
    "34706461",
    "31312e3137",
    "31312e3138",
    "31312e3139",
    "636f6d70656e64696f",
    "7265736f766572",
    "656e61636f6d",
    "617267656e74696e61",
    "636c61756465",
    "6f707573",
    "616e746967726176697479",
    "3335323137383835",
    "3335313736383838",
    "3836373430303032",
    "6b617368657220657370616e6f6c",
    "636f6e6669726d61646120706f7220656c207573756172696f",
    "656c2070726f6772616d6120717565207472616a6f",
)

_FORBIDDEN_BINARY_EXTS: frozenset[str] = frozenset({
    ".pac",
    ".bin",
    ".exe",
    ".jpg",
    ".dll",
})

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    "build",
    "dist",
})


class TestI18n(unittest.TestCase):
    """Tests for translation key parity, placeholders, RTL/bidi, and locale detection."""

    def test_strings_key_and_placeholder_parity(self) -> None:
        self.assertEqual(SUPPORTED_LANGS, ("he", "en", "es"))
        self.assertEqual(set(STRINGS.keys()), set(SUPPORTED_LANGS))
        self.assertEqual(set(LANG_DISPLAY.keys()), set(SUPPORTED_LANGS))

        he_keys = set(STRINGS["he"].keys())
        en_keys = set(STRINGS["en"].keys())
        es_keys = set(STRINGS["es"].keys())
        self.assertEqual(he_keys, en_keys)
        self.assertEqual(en_keys, es_keys)

        formatter = string.Formatter()
        for key in sorted(he_keys):
            placeholders_by_lang = {}
            for lang in SUPPORTED_LANGS:
                val = STRINGS[lang][key]
                self.assertIsInstance(val, str)
                self.assertTrue(val.strip(), msg=f"Empty string for {lang}:{key}")
                fields = Counter(
                    field_name
                    for _, field_name, _, _ in formatter.parse(val)
                    if field_name is not None
                )
                placeholders_by_lang[lang] = fields
            self.assertEqual(
                placeholders_by_lang["he"],
                placeholders_by_lang["en"],
                msg=f"Placeholder mismatch between he and en for key {key!r}",
            )
            self.assertEqual(
                placeholders_by_lang["en"],
                placeholders_by_lang["es"],
                msg=f"Placeholder mismatch between en and es for key {key!r}",
            )

    def test_translator_switching_and_safe_formatting(self) -> None:
        tr = Translator("en")
        self.assertEqual(tr.lang, "en")
        self.assertEqual(tr.get_lang(), "en")

        tr.set_lang("es_ES")
        self.assertEqual(tr.lang, "es")
        tr.set_lang("iw")
        self.assertEqual(tr.lang, "he")

        self.assertEqual(tr.t("nonexistent_key_xyz"), "nonexistent_key_xyz")
        # Missing format placeholders must not raise KeyError
        formatted = tr.t("usb_connected", unused="x")
        self.assertIn("{port}", formatted)

        with self.assertRaises(ValueError):
            Translator("fr")
        with self.assertRaises(ValueError):
            tr.set_lang("")

    def test_gui_and_cli_i18n_keys_exist(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        known = set(STRINGS["en"].keys())
        for rel in ("nokia_toolkit/gui.py", "nokia_toolkit/cli.py"):
            txt = (repo_root / rel).read_text(encoding="utf-8")
            used = set(re.findall(r"\btr\.t\(\s*['\"]([a-zA-Z0-9_]+)['\"]", txt))
            missing = sorted(used - known)
            self.assertEqual(missing, [], msg=f"Missing i18n keys in {rel}: {missing}")

    def test_is_rtl_and_bidi_isolate(self) -> None:
        self.assertTrue(is_rtl("he"))
        self.assertTrue(is_rtl("HE"))
        self.assertTrue(is_rtl("he_IL"))
        self.assertTrue(is_rtl("he-IL"))
        self.assertFalse(is_rtl("en"))
        self.assertFalse(is_rtl("es"))
        self.assertFalse(is_rtl(""))

        self.assertEqual(bidi_isolate(""), "")
        wrapped = bidi_isolate("0x02A8")
        self.assertEqual(wrapped, "\u20660x02A8\u2069")
        # Idempotent when already wrapped
        self.assertEqual(bidi_isolate(wrapped), wrapped)

    def test_detect_system_language(self) -> None:
        # Windows UI language path (Hebrew 0x040D, Spanish 0x0C0A, English 0x0409)
        win_he = SimpleNamespace(windll=SimpleNamespace(kernel32=SimpleNamespace(GetUserDefaultUILanguage=lambda: 0x040D)))
        with mock.patch.object(i18n, "ctypes", win_he):
            self.assertEqual(detect_system_language(), "he")

        win_es = SimpleNamespace(windll=SimpleNamespace(kernel32=SimpleNamespace(GetUserDefaultUILanguage=lambda: 0x0C0A)))
        with mock.patch.object(i18n, "ctypes", win_es):
            self.assertEqual(detect_system_language(), "es")

        # Fallback to locale.getlocale() when no Windows UI match
        no_win = SimpleNamespace(windll=None)
        with mock.patch.object(i18n, "ctypes", no_win):
            with mock.patch.object(i18n.locale, "getlocale", return_value=("he_IL", "UTF-8")):
                self.assertEqual(detect_system_language(), "he")
            with mock.patch.object(i18n.locale, "getlocale", return_value=("es_MX", "UTF-8")):
                self.assertEqual(detect_system_language(), "es")

            # Fallback to environment variables then default 'en'
            with mock.patch.object(i18n.locale, "getlocale", return_value=(None, None)):
                with mock.patch.dict(os.environ, {"LANG": "he_IL.UTF-8"}, clear=True):
                    self.assertEqual(detect_system_language(), "he")
                with mock.patch.dict(os.environ, {"LC_ALL": "es_ES.UTF-8"}, clear=True):
                    self.assertEqual(detect_system_language(), "es")
                with mock.patch.dict(os.environ, {"LANG": "fr_FR.UTF-8"}, clear=True):
                    self.assertEqual(detect_system_language(), "en")


class TestRepositoryPrivacyAndHygiene(unittest.TestCase):
    """Repository-wide scanner enforcing privacy, zero-attribution, and no binary artifacts."""

    def test_zero_forbidden_strings_and_zero_binary_extensions(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self.assertTrue((repo_root / "nokia_toolkit").is_dir())

        forbidden_terms = [bytes.fromhex(h).decode("ascii") for h in _FORBIDDEN_HEX_TERMS]
        text_hits: list[tuple[str, int]] = []
        binary_hits: list[str] = []
        scanned_files = 0

        for path in repo_root.rglob("*"):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(repo_root).parts
            if any(part in _SKIP_DIRS for part in rel_parts):
                continue
            # Allow locally compiled gitignored executable at repo root.
            if rel_parts == ("Nokia_4G_Customizer.exe",):
                continue

            scanned_files += 1
            if path.suffix.lower() in _FORBIDDEN_BINARY_EXTS:
                binary_hits.append(str(path.relative_to(repo_root)))
                continue

            content_lower = path.read_text(encoding="utf-8", errors="ignore").lower()
            for idx, term in enumerate(forbidden_terms):
                if term in content_lower:
                    text_hits.append((str(path.relative_to(repo_root)), idx))

        # Verify git never tracks any ignored binary build artifact if initialized.
        if (repo_root / ".git").is_dir():
            tracked = subprocess.check_output(
                [
                    "git",
                    "-c",
                    f"safe.directory={repo_root.as_posix()}",
                    "-C",
                    str(repo_root),
                    "ls-files",
                ],
                text=True,
                encoding="utf-8",
            ).splitlines()
            tracked_bins = [
                f for f in tracked if Path(f).suffix.lower() in _FORBIDDEN_BINARY_EXTS
            ]
            self.assertEqual(tracked_bins, [], msg=f"Binary tracked by git: {tracked_bins}")

        self.assertGreater(scanned_files, 0)
        self.assertEqual(binary_hits, [], msg=f"Forbidden binary file(s) present: {binary_hits}")
        self.assertEqual(text_hits, [], msg=f"Forbidden privacy/attribution token index hit(s): {text_hits}")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Unified entry point for the Nokia 4G ROM Customizer & Unisoc Tool.

Launches the Tkinter desktop GUI when invoked with no CLI subcommand (including
double-clicking the executable or dragging and dropping a single ``.pac`` file),
and routes all subcommands and help flags to ``nokia_toolkit.cli``.
"""

from __future__ import annotations

import inspect
import sys
from typing import Any, Sequence

from nokia_toolkit.i18n import Translator


def _configure_stdio() -> None:
    """Ensure UTF-8 console output when streams are attached."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _extract_early_lang(argv: list[str]) -> tuple[str | None, list[str], bool]:
    """Extract an optional ``--lang`` flag from ``argv`` without consuming CLI args.

    Returns ``(lang_value, remaining_tokens, valid_syntax)``.
    """
    lang: str | None = None
    remaining: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            remaining.extend(argv[i:])
            break
        if tok == "--lang":
            if i + 1 >= len(argv):
                return None, argv, False
            lang = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--lang="):
            lang = tok.split("=", 1)[1]
            i += 1
            continue
        remaining.append(tok)
        i += 1
    return lang, remaining, True


def _is_valid_lang(lang: str | None) -> bool:
    if lang is None:
        return True
    try:
        Translator(lang)
        return True
    except ValueError:
        return False


def _launch_gui(initial_pac: str | None = None, lang: str | None = None) -> int:
    """Invoke ``nokia_toolkit.gui.launch_gui`` cleanly."""
    from nokia_toolkit.gui import launch_gui

    kwargs: dict[str, Any] = {"initial_pac": initial_pac}
    if lang is not None:
        try:
            params = inspect.signature(launch_gui).parameters
            if "lang" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["lang"] = Translator(lang).lang
        except (ValueError, TypeError):
            pass

    result = launch_gui(**kwargs)
    return int(result) if isinstance(result, int) else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch between GUI mode and CLI subcommands."""
    _configure_stdio()
    args = list(sys.argv[1:] if argv is None else argv)

    early_lang, remaining, syntax_ok = _extract_early_lang(args)
    if syntax_ok and _is_valid_lang(early_lang):
        has_help_or_version = any(
            tok in ("-h", "--help", "-V", "--version") for tok in remaining
        )
        if not has_help_or_version:
            if not remaining:
                return _launch_gui(initial_pac=None, lang=early_lang)
            if (
                len(remaining) == 1
                and not remaining[0].startswith("-")
                and remaining[0].lower().endswith(".pac")
            ):
                return _launch_gui(initial_pac=remaining[0], lang=early_lang)

    from nokia_toolkit.cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())

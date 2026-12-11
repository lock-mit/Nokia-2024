# -*- coding: utf-8 -*-
"""Unified, RTL-aware, trilingual Tkinter desktop GUI for Nokia 4G ROM Customizer."""

from __future__ import annotations

import base64
import ctypes
from io import BytesIO
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

try:
    from PIL import Image, ImageTk

    HAS_PIL = True
except ImportError:  # pragma: no cover - optional runtime dependency
    Image = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    HAS_PIL = False

from . import bsl_transport, mmi_engine, nv_engine, pac_core, phone_ops
from .icons_data import ICON_B64
from .i18n import LANG_DISPLAY, STRINGS, SUPPORTED_LANGS, Translator, is_rtl
from .mmi_engine import (
    BLOCKS,
    LogoError,
    build_customized_pac,
    inspect_anchors,
    lang_entries,
    lang_rename,
    logo_decode,
    logo_rows_from_image,
    logo_rows_solid,
    logo_save_png,
    logo_selftest,
    logo_tail,
    rgb565_to_rgb,
    t9_blocks,
)
from .nv_engine import (
    APP_BY_ID,
    APP_CATALOG,
    KOSHER_ADD,
    KOSHER_REMOVE,
    NvItems,
    imei_luhn_ok,
    is_run_nv,
)
from .pac_core import (
    PAC_MAGIC,
    Pac,
    PacError,
    PacSafetyError,
    build_pac_from_extracted,
    dhtb_verify,
    is_mutable_entry,
)

# Palette & styling tokens
BG_APP = "#F4F6F9"
BG_CARD = "#FFFFFF"
BG_HEADER = "#162436"
BG_HEADER_SUB = "#20344D"
BG_INFO = "#EFF6FF"
BG_WARN = "#FFFBEB"
BG_ROW_SEL = "#DBEAFE"
BG_LOG = "#0F172A"
FG_LOG = "#E2E8F0"
FG_DARK = "#1E293B"
FG_MUTED = "#64748B"
BORDER_SUBTLE = "#CBD5E1"

BADGE_STYLES: dict[str, tuple[str, str]] = {
    "ok": ("#DCFCE7", "#166534"),
    "warn": ("#FEF3C7", "#92400E"),
    "err": ("#FEE2E2", "#991B1B"),
    "info": ("#DBEAFE", "#1E40AF"),
    "neutral": ("#E2E8F0", "#334155"),
    "accent": ("#1D4ED8", "#FFFFFF"),
}

BLOCK_ORDER: tuple[str, ...] = ("browser", "radio", "icon24", "cloud", "gradient")
NV_SIZE_PRESETS: tuple[str, ...] = ("723880", "723896", "723872", "723240")
LOGO_MODES: tuple[str, ...] = ("keep", "image", "black")
LOGO_FITS: tuple[str, ...] = ("contain", "cover", "stretch")
RESTORE_MODES: tuple[str, ...] = ("cal", "region", "full")

PREVIEW_W = 90
PREVIEW_H = 120
ICON_SIZE = 26


def _is_descendant(widget: tk.Misc | None, ancestor: tk.Misc) -> bool:
    """Return True if `widget` is `ancestor` or nested beneath `ancestor`."""
    cur = widget
    while cur is not None:
        if cur == ancestor:
            return True
        master = getattr(cur, "master", None)
        if master is not None:
            cur = master
            continue
        try:
            parent_name = cur.winfo_parent()
        except tk.TclError:
            return False
        if not parent_name:
            return False
        try:
            cur = cur.nametowidget(parent_name)
        except KeyError:
            return False
    return False


class ToolTip:
    """Lightweight hover tooltip clamped inside the display bounds."""

    def __init__(
        self,
        widget: tk.Misc,
        text_or_fn: str | Callable[[], str],
        delay_ms: int = 450,
    ) -> None:
        self.widget = widget
        self.text_or_fn = text_or_fn
        self.delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._cancel, add="+")
        widget.bind("<ButtonPress>", self._cancel, add="+")
        widget.bind("<Destroy>", self._cancel, add="+")

    def _schedule(self, _event: tk.Event[Any] | None = None) -> None:
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self, _event: tk.Event[Any] | None = None) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None

    def _show(self) -> None:
        self._after_id = None
        try:
            if not self.widget.winfo_exists():
                return
        except tk.TclError:
            return
        text = self.text_or_fn() if callable(self.text_or_fn) else self.text_or_fn
        if not text:
            return

        win = tk.Toplevel(self.widget)
        win.wm_overrideredirect(True)
        try:
            win.wm_attributes("-topmost", True)
        except tk.TclError:
            pass

        lbl = tk.Label(
            win,
            text=text,
            background="#1E293B",
            foreground="#F8FAFC",
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=5,
            wraplength=340,
            justify="left",
        )
        lbl.pack()
        win.update_idletasks()

        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        tw = win.winfo_reqwidth()
        th = win.winfo_reqheight()

        x = self.widget.winfo_rootx() + 14
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        if x + tw > sw - 12:
            x = max(8, sw - tw - 12)
        if y + th > sh - 12:
            y = max(8, self.widget.winfo_rooty() - th - 6)
        win.wm_geometry(f"+{x}+{y}")
        self._tip_win = win


class _ScrollableFrame(ttk.Frame):
    """Vertically scrollable container backed by a Canvas and registered with the app."""

    def __init__(
        self,
        parent: tk.Misc,
        registry: list["_ScrollableFrame"],
        bg: str = BG_APP,
        height: int | None = None,
        rtl: bool = False,
    ) -> None:
        super().__init__(parent)
        self._registry = registry
        self.canvas = tk.Canvas(
            self,
            background=bg,
            highlightthickness=0,
            borderwidth=0,
            **({"height": height} if height is not None else {}),
        )
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)

        self.inner = ttk.Frame(self.canvas, style="App.TFrame")
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.vsb.pack(side=("left" if rtl else "right"), fill="y")
        self.canvas.pack(side=("right" if rtl else "left"), fill="both", expand=True)

        self.inner.bind("<Configure>", self._on_inner_configure, add="+")
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._registry.append(self)

    def _on_inner_configure(self, _event: tk.Event[Any] | None = None) -> None:
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event: tk.Event[Any]) -> None:
        try:
            self.canvas.itemconfigure(self._win_id, width=event.width)
        except tk.TclError:
            pass

    def _on_destroy(self, event: tk.Event[Any]) -> None:
        if event.widget is self and self in self._registry:
            self._registry.remove(self)


def _pil_resample_lanczos() -> Any:
    return getattr(Image, "Resampling", Image).LANCZOS


def _rows_to_ppm_bytes(rows: list[list[int]]) -> bytes:
    """Encode RGB565 pixel rows into a binary PPM (P6) buffer for native Tk fallback."""
    h = len(rows)
    w = len(rows[0]) if h else 0
    header = f"P6\n{w} {h}\n255\n".encode("ascii")
    buf = bytearray(header)
    for row in rows:
        for val in row:
            r, g, b = rgb565_to_rgb(val)
            buf.append(r)
            buf.append(g)
            buf.append(b)
    return bytes(buf)


def _make_preview_photo_from_rows(
    rows: list[list[int]],
    box_w: int = PREVIEW_W,
    box_h: int = PREVIEW_H,
) -> tk.PhotoImage | None:
    """Render RGB565 pixel rows into a scaled Tk PhotoImage."""
    if not rows or not rows[0]:
        return None
    h = len(rows)
    w = len(rows[0])
    scale = min(box_w / max(w, 1), box_h / max(h, 1))
    pw = max(1, round(w * scale))
    ph = max(1, round(h * scale))

    if HAS_PIL:
        buf = bytearray(w * h * 3)
        idx = 0
        for row in rows:
            for val in row:
                r, g, b = rgb565_to_rgb(val)
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b
                idx += 3
        im = Image.frombytes("RGB", (w, h), bytes(buf))
        if (pw, ph) != (w, h):
            im = im.resize((pw, ph), _pil_resample_lanczos())
        return ImageTk.PhotoImage(im)

    ppm = _rows_to_ppm_bytes(rows)
    img = tk.PhotoImage(data=ppm)
    step = max(1, round(max(w / box_w, h / box_h)))
    if step > 1:
        img = img.subsample(step, step)
    return img


class CustomizerApp:
    """Main Tkinter desktop application controller for Nokia 4G ROM Customizer."""

    def __init__(
        self,
        root: tk.Tk,
        initial_pac: str | None = None,
        lang: str | None = None,
    ) -> None:
        self.root = root
        self.tr = Translator(lang)
        self._alive = True
        self._is_busy = False
        self._logo_syncing = False
        self._rebuilding_ui = False

        self._msg_queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.cancel_event = threading.Event()
        self._scroll_frames: list[_ScrollableFrame] = []
        self._icon_cache: dict[int, tk.PhotoImage] = {}
        self._blank_icon: tk.PhotoImage | None = None
        self._logo_orig_photos: dict[int, tk.PhotoImage] = {}
        self._logo_new_photos: dict[int, tk.PhotoImage] = {}
        self._log_lines: list[str] = []

        # Loaded firmware state
        self.pac: Pac | None = None
        self.pac_path: str = ""
        self.orig_nv_bytes: bytes | None = None
        self.orig_mmi_bytes: bytes | None = None
        self.orig_menu_info: dict[str, Any] | None = None
        self.orig_menu_ids: list[int] = []
        self.boot_profile: dict[str, Any] = {}
        self.anchors_info: dict[str, Any] | None = None
        self.logo_recs: list[dict[str, Any]] = []
        self.logo_selftest_res: list[dict[str, Any]] = []
        self.logo_orig_rows: dict[int, list[list[int]]] = {}
        self.lang_list: list[dict[str, Any]] = []
        self.t9_dst_list: list[dict[str, Any]] = []
        self.t9_src_list: list[dict[str, Any]] = []
        self.t9_src_mmi_bytes: bytes | None = None

        # Persistent UI/edit state preserved across language rebuilds
        self.active_tab_idx: int = 0
        self.menu_order: list[int] = [item["id"] for item in APP_CATALOG]
        self.menu_selected: set[int] = set()
        self.menu_focused_id: int | None = None
        self.menu_item_vars: dict[int, tk.BooleanVar] = {}

        self.progress_var = tk.DoubleVar(value=0.0)
        self.status_var = tk.StringVar(value=self.tr.t("ready"))
        self.usb_port_var = tk.StringVar(value="")

        self.menu_search_var = tk.StringVar(value="")
        self.show_unverified_var = tk.BooleanVar(value=False)

        self.block_vars: dict[str, tk.BooleanVar] = {
            k: tk.BooleanVar(value=False) for k in BLOCK_ORDER
        }
        self.allow_unverified_var = tk.BooleanVar(value=False)

        self.logo_same_all_var = tk.BooleanVar(value=True)
        self.hide_hmd_logo_var = tk.BooleanVar(value=False)
        self.logo_slot_state: dict[int, dict[str, str]] = {}
        self._logo_slot_widgets: dict[int, dict[str, Any]] = {}

        self.custom_mmi_path_var = tk.StringVar(value="")
        self.custom_mmi_bytes: bytes | None = None
        self.lang_rename_var = tk.StringVar(value="")
        self.t9_src_path_var = tk.StringVar(value="")
        self.t9_dst_idx: int | None = None
        self.t9_src_idx: int | None = None
        self.t9_keep_id_var = tk.BooleanVar(value=True)

        self.fdl_mode_var = tk.StringVar(value="pac")
        self.fdl1_path_var = tk.StringVar(value="")
        self.fdl2_path_var = tk.StringVar(value="")
        self.nv_size_choice_var = tk.StringVar(value="auto")
        self.out_folder_var = tk.StringVar(value=os.path.abspath("backups"))
        self.extract_full_var = tk.BooleanVar(value=False)
        self.extract_resume_var = tk.StringVar(value="")
        self.restore_file_var = tk.StringVar(value="")
        self.restore_mode_var = tk.StringVar(value="cal")
        self.dry_run_var = tk.BooleanVar(value=False)
        self.erase_run_var = tk.BooleanVar(value=True)
        self.erase_user_var = tk.BooleanVar(value=False)
        self.reset_run_var = tk.BooleanVar(value=True)
        self.reset_user_var = tk.BooleanVar(value=True)
        self.imei1_var = tk.StringVar(value="")
        self.imei2_var = tk.StringVar(value="")

        # Widget refs refreshed on build
        self.main_container: ttk.Frame | None = None
        self.notebook: ttk.Notebook | None = None
        self.log_text: tk.Text | None = None
        self._busy_disable_widgets: list[tk.Misc] = []
        self._cancel_btn: ttk.Button | None = None

        self._setup_window()
        self._configure_styles()
        self._load_app_icons()
        self._bind_traces()
        self._bind_global_mousewheel()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(50, self._poll_queue)
        self.root.after(200, self._poll_usb_once)
        self.root.after(1500, self._poll_usb)

        if initial_pac:
            self.root.after(100, lambda p=initial_pac: self.load_pac_file(p))

    # ------------------------------------------------------------------
    # Window, Styles, MouseWheel & Icons
    # ------------------------------------------------------------------
    def _setup_window(self) -> None:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        win_w = min(1180, max(640, sw - 60))
        win_h = min(860, max(520, sh - 80))
        pos_x = max(0, (sw - win_w) // 2)
        pos_y = max(0, (sh - win_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.minsize(min(840, max(560, sw - 40)), min(580, max(440, sh - 60)))
        self.root.configure(background=BG_APP)
        self.root.title(self.tr.t("app_title"))

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("clam", "alt", "default"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        base_family = "Segoe UI" if sys.platform.startswith("win") else "TkDefaultFont"
        self._font_normal = (base_family, 9)
        self._font_bold = (base_family, 9, "bold")
        self._font_title = (base_family, 12, "bold")
        self._font_small = (base_family, 8)
        self._font_mono = ("Consolas" if sys.platform.startswith("win") else "Courier New", 9)

        style.configure(".", font=self._font_normal, background=BG_APP, foreground=FG_DARK)
        style.configure("App.TFrame", background=BG_APP)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("Info.TFrame", background=BG_INFO)
        style.configure("Warn.TFrame", background=BG_WARN)

        style.configure("TNotebook", background=BG_APP, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(12, 6), font=self._font_bold)
        style.map(
            "TNotebook.Tab",
            background=[("selected", BG_CARD), ("!selected", "#E2E8F0")],
            foreground=[("selected", "#0F172A"), ("!selected", "#475569")],
        )

        style.configure(
            "Card.TLabelframe",
            background=BG_CARD,
            bordercolor=BORDER_SUBTLE,
            relief="solid",
            borderwidth=1,
        )
        style.configure(
            "Card.TLabelframe.Label",
            background=BG_CARD,
            foreground="#0F172A",
            font=self._font_bold,
        )

        style.configure("TCheckbutton", background=BG_CARD, foreground=FG_DARK)
        style.configure("TRadiobutton", background=BG_CARD, foreground=FG_DARK)
        style.configure("App.TCheckbutton", background=BG_APP, foreground=FG_DARK)

        style.configure(
            "Primary.TButton",
            background="#1D4ED8",
            foreground="#FFFFFF",
            font=self._font_bold,
            padding=(12, 6),
        )
        style.map(
            "Primary.TButton",
            background=[("active", "#1E40AF"), ("disabled", "#94A3B8")],
            foreground=[("disabled", "#F1F5F9")],
        )

        style.configure(
            "Action.TButton",
            background="#0F766E",
            foreground="#FFFFFF",
            font=self._font_bold,
            padding=(10, 5),
        )
        style.map(
            "Action.TButton",
            background=[("active", "#115E59"), ("disabled", "#94A3B8")],
            foreground=[("disabled", "#F1F5F9")],
        )

        style.configure(
            "Danger.TButton",
            background="#B91C1C",
            foreground="#FFFFFF",
            font=self._font_bold,
            padding=(10, 5),
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#991B1B"), ("disabled", "#94A3B8")],
            foreground=[("disabled", "#F1F5F9")],
        )

        style.configure("Treeview", rowheight=23, font=self._font_normal, background=BG_CARD)
        style.configure("Treeview.Heading", font=self._font_bold, background="#E2E8F0", foreground="#0F172A")

    def _load_app_icons(self) -> None:
        self._blank_icon = tk.PhotoImage(width=ICON_SIZE, height=ICON_SIZE)
        for app_id, b64_str in ICON_B64.items():
            try:
                if HAS_PIL:
                    raw = base64.b64decode(b64_str)
                    with Image.open(BytesIO(raw)) as im:
                        resized = im.convert("RGBA").resize((ICON_SIZE, ICON_SIZE), _pil_resample_lanczos())
                        self._icon_cache[app_id] = ImageTk.PhotoImage(resized)
                else:
                    self._icon_cache[app_id] = tk.PhotoImage(data=b64_str).subsample(2, 2)
            except Exception:
                continue

    def _bind_traces(self) -> None:
        self.menu_search_var.trace_add("write", lambda *_: self._refresh_menu_list())
        self.lang_rename_var.trace_add("write", lambda *_: self._refresh_lang_validation())
        self.fdl1_path_var.trace_add("write", lambda *_: self._refresh_dashboard())
        self.fdl2_path_var.trace_add("write", lambda *_: self._refresh_dashboard())
        self.imei1_var.trace_add("write", lambda *_: self._refresh_luhn_indicators())
        self.imei2_var.trace_add("write", lambda *_: self._refresh_luhn_indicators())

    def _bind_global_mousewheel(self) -> None:
        self.root.bind_all("<MouseWheel>", self._on_global_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._on_global_mousewheel, add="+")
        self.root.bind_all("<Button-5>", self._on_global_mousewheel, add="+")

    def _on_global_mousewheel(self, event: tk.Event[Any]) -> None:
        if not self._alive:
            return
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root) or event.widget
        except tk.TclError:
            widget = event.widget
        if widget is None:
            return
        try:
            if widget.winfo_toplevel() != self.root:
                return
        except tk.TclError:
            return

        if getattr(event, "num", None) == 4:
            units = -1
        elif getattr(event, "num", None) == 5:
            units = 1
        else:
            delta = getattr(event, "delta", 0)
            if delta == 0:
                return
            units = -1 if delta > 0 else 1
            if abs(delta) >= 240:
                units = int(-delta / 120)

        # Let overflowing Text / Treeview widgets keep their own scroll
        cur: tk.Misc | None = widget
        sf_by_inner = {sf.inner: sf for sf in self._scroll_frames if sf.winfo_exists()}
        sf_by_canvas = {sf.canvas: sf for sf in self._scroll_frames if sf.winfo_exists()}

        while cur is not None:
            if isinstance(cur, (tk.Text, ttk.Treeview)):
                try:
                    top, bot = cur.yview()
                    if (top, bot) != (0.0, 1.0):
                        return
                except tk.TclError:
                    pass
            target_sf = sf_by_inner.get(cur) or sf_by_canvas.get(cur)
            if target_sf is not None:
                try:
                    top, bot = target_sf.canvas.yview()
                    if (top, bot) != (0.0, 1.0):
                        target_sf.canvas.yview_scroll(units, "units")
                        return
                except tk.TclError:
                    pass
            cur = getattr(cur, "master", None)

    # ------------------------------------------------------------------
    # Directionality & Layout Helpers
    # ------------------------------------------------------------------
    def _rtl(self) -> bool:
        return is_rtl(self.tr.lang)

    def _side_start(self) -> str:
        return "right" if self._rtl() else "left"

    def _side_end(self) -> str:
        return "left" if self._rtl() else "right"

    def _anchor_start(self) -> str:
        return "e" if self._rtl() else "w"

    def _justify_start(self) -> str:
        return "right" if self._rtl() else "left"

    def _label_anchor(self) -> str:
        return "ne" if self._rtl() else "nw"

    def _make_card(self, parent: tk.Misc, title: str = "") -> ttk.LabelFrame | ttk.Frame:
        if title:
            return ttk.LabelFrame(
                parent,
                text=title,
                style="Card.TLabelframe",
                labelanchor=self._label_anchor(),
                padding=(10, 8),
            )
        return ttk.Frame(parent, style="Card.TFrame", padding=(10, 8))

    def _make_info_banner(self, parent: tk.Misc, text: str, warn: bool = False) -> tk.Frame:
        bg = BG_WARN if warn else BG_INFO
        border = "#FCD34D" if warn else "#BFDBFE"
        fg = "#92400E" if warn else "#1E3A8A"
        frame = tk.Frame(parent, bg=bg, highlightbackground=border, highlightthickness=1, padx=10, pady=7)
        lbl = tk.Label(
            frame,
            text=text,
            bg=bg,
            fg=fg,
            font=self._font_normal,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=760,
        )
        lbl.pack(fill="x", expand=True)
        frame.bind(
            "<Configure>",
            lambda e, target=lbl: target.configure(wraplength=max(300, e.width - 28)),
            add="+",
        )
        return frame

    def _make_badge(self, parent: tk.Misc, text: str, kind: str = "neutral") -> tk.Label:
        bg, fg = BADGE_STYLES.get(kind, BADGE_STYLES["neutral"])
        return tk.Label(
            parent,
            text=text,
            bg=bg,
            fg=fg,
            font=self._font_bold,
            padx=8,
            pady=3,
            relief="flat",
        )

    def _set_badge(self, lbl: tk.Label | None, text: str, kind: str) -> None:
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
            bg, fg = BADGE_STYLES.get(kind, BADGE_STYLES["neutral"])
            lbl.configure(text=text, bg=bg, fg=fg)
        except tk.TclError:
            pass

    def _grid_picker_row(
        self,
        parent: tk.Misc,
        row: int,
        label_text: str,
        var: tk.StringVar,
        browse_cmd: Callable[[], None],
        clear_cmd: Callable[[], None] | None = None,
        btn_text: str | None = None,
        entry_readonly: bool = False,
    ) -> tuple[ttk.Entry, ttk.Button, ttk.Button | None]:
        rtl = self._rtl()
        lbl = ttk.Label(
            parent,
            text=label_text,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            background=BG_CARD,
        )
        ent = ttk.Entry(parent, textvariable=var, state="readonly" if entry_readonly else "normal")
        browse_btn = ttk.Button(parent, text=btn_text or self.tr.t("btn_browse"), command=browse_cmd)
        clear_btn = (
            ttk.Button(parent, text=self.tr.t("btn_clear"), command=clear_cmd)
            if clear_cmd is not None
            else None
        )

        self._busy_disable_widgets.append(browse_btn)
        if clear_btn is not None:
            self._busy_disable_widgets.append(clear_btn)

        if rtl:
            col = 0
            if clear_btn is not None:
                clear_btn.grid(row=row, column=col, padx=(0, 4), pady=4, sticky="w")
                col += 1
            browse_btn.grid(row=row, column=col, padx=(0, 6), pady=4, sticky="w")
            col += 1
            ent.grid(row=row, column=col, padx=6, pady=4, sticky="ew")
            parent.grid_columnconfigure(col, weight=1)
            col += 1
            lbl.grid(row=row, column=col, padx=(8, 0), pady=4, sticky="e")
        else:
            lbl.grid(row=row, column=0, padx=(0, 8), pady=4, sticky="w")
            ent.grid(row=row, column=1, padx=6, pady=4, sticky="ew")
            parent.grid_columnconfigure(1, weight=1)
            browse_btn.grid(row=row, column=2, padx=(4, 0), pady=4, sticky="e")
            if clear_btn is not None:
                clear_btn.grid(row=row, column=3, padx=(4, 0), pady=4, sticky="e")

        return ent, browse_btn, clear_btn

    # ------------------------------------------------------------------
    # Full UI Build & Live Language Switch
    # ------------------------------------------------------------------
    def _switch_language(self, new_lang: str) -> None:
        if self._is_busy or new_lang == self.tr.lang:
            return
        if self.notebook is not None:
            try:
                self.active_tab_idx = self.notebook.index(self.notebook.select())
            except tk.TclError:
                pass
        self.tr.set_lang(new_lang)
        self.root.title(self.tr.t("app_title"))
        self.status_var.set(self.tr.t("ready"))
        self._build_ui()

    def _build_ui(self) -> None:
        self._rebuilding_ui = True
        try:
            self._scroll_frames.clear()
            self._busy_disable_widgets.clear()
            self._logo_slot_widgets.clear()

            if self.main_container is not None:
                self.main_container.destroy()

            self.main_container = ttk.Frame(self.root, style="App.TFrame")
            self.main_container.pack(fill="both", expand=True)

            self._build_header_and_dashboard(self.main_container)
            self._build_notebook(self.main_container)
            self._build_bottom_bar_and_log(self.main_container)

            self._refresh_all_views()
            self._restore_log_lines()

            if self.notebook is not None and 0 <= self.active_tab_idx < self.notebook.index("end"):
                self.notebook.select(self.active_tab_idx)
        finally:
            self._rebuilding_ui = False

    def _build_header_and_dashboard(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        header = tk.Frame(parent, bg=BG_HEADER, padx=14, pady=9)
        header.pack(fill="x")

        # Title + Language Switcher + Load PAC
        top_row = tk.Frame(header, bg=BG_HEADER)
        top_row.pack(fill="x")

        title_lbl = tk.Label(
            top_row,
            text=self.tr.t("app_title"),
            bg=BG_HEADER,
            fg="#FFFFFF",
            font=self._font_title,
            anchor=self._anchor_start(),
        )
        title_lbl.pack(side=side_s)

        ctrl_box = tk.Frame(top_row, bg=BG_HEADER)
        ctrl_box.pack(side=side_e)

        load_btn = ttk.Button(
            ctrl_box,
            text=self.tr.t("load_pac"),
            style="Primary.TButton",
            command=self._prompt_load_pac,
        )
        load_btn.pack(side=side_e, padx=4)
        self._busy_disable_widgets.append(load_btn)

        lang_frame = tk.Frame(ctrl_box, bg=BG_HEADER_SUB, padx=4, pady=2)
        lang_frame.pack(side=side_e, padx=(8, 8))

        lang_lbl = tk.Label(
            lang_frame,
            text=self.tr.t("lang_label"),
            bg=BG_HEADER_SUB,
            fg="#CBD5E1",
            font=self._font_small,
        )
        lang_lbl.pack(side=side_s, padx=4)

        for code in SUPPORTED_LANGS:
            is_cur = code == self.tr.lang
            btn = tk.Button(
                lang_frame,
                text=LANG_DISPLAY[code],
                bg="#1D4ED8" if is_cur else "#334155",
                fg="#FFFFFF",
                activebackground="#2563EB",
                activeforeground="#FFFFFF",
                relief="flat",
                font=self._font_bold if is_cur else self._font_small,
                padx=7,
                pady=2,
                cursor="hand2",
                command=lambda c=code: self._switch_language(c),
            )
            btn.pack(side="left", padx=2)
            self._busy_disable_widgets.append(btn)

        # Loaded PAC banner
        self.pac_banner_lbl = tk.Label(
            header,
            text=self.tr.t("no_pac_loaded"),
            bg=BG_HEADER,
            fg="#CBD5E1",
            font=self._font_normal,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
        )
        self.pac_banner_lbl.pack(fill="x", pady=(6, 0))

        # Status dashboard strip
        dash = tk.Frame(parent, bg="#E8EEF5", padx=12, pady=6)
        dash.pack(fill="x")

        self.badge_crc = self._make_badge(dash, "CRC: -", "neutral")
        self.badge_anchors = self._make_badge(dash, self.tr.t("status_anchors", ok="-", total="-"), "neutral")
        self.badge_logos = self._make_badge(dash, self.tr.t("status_logos", status="-"), "neutral")
        self.badge_langs = self._make_badge(dash, self.tr.t("status_langs", count="-"), "neutral")
        self.badge_t9 = self._make_badge(dash, self.tr.t("status_t9", count="-"), "neutral")
        self.badge_fdl = self._make_badge(dash, self.tr.t("status_fdl_missing"), "neutral")
        self.badge_usb = self._make_badge(dash, self.tr.t("usb_waiting"), "neutral")

        for b in (
            self.badge_crc,
            self.badge_anchors,
            self.badge_logos,
            self.badge_langs,
            self.badge_t9,
            self.badge_fdl,
        ):
            b.pack(side=side_s, padx=3, pady=2)
        self.badge_usb.pack(side=side_e, padx=3, pady=2)

        ToolTip(self.badge_crc, lambda: self.tr.t("overview_intro"))
        ToolTip(self.badge_anchors, lambda: self.tr.t("blocks_intro"))
        ToolTip(self.badge_logos, lambda: self.tr.t("logo_intro"))
        ToolTip(self.badge_langs, lambda: self.tr.t("lang_table_title"))
        ToolTip(self.badge_t9, lambda: self.tr.t("t9_table_title"))
        ToolTip(self.badge_fdl, lambda: self.tr.t("fdl_source_lbl"))
        ToolTip(self.badge_usb, lambda: self.tr.t("brom_guide_steps"))

    def _build_notebook(self, parent: ttk.Frame) -> None:
        self.notebook = ttk.Notebook(parent)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(6, 4))

        tab_specs = [
            ("tab_overview", self._build_tab_overview),
            ("tab_menu", self._build_tab_menu),
            ("tab_blocks", self._build_tab_blocks),
            ("tab_logo", self._build_tab_logo),
            ("tab_lang_t9", self._build_tab_lang_t9),
            ("tab_phone", self._build_tab_phone),
        ]
        for title_key, builder in tab_specs:
            outer = ttk.Frame(self.notebook, style="App.TFrame")
            self.notebook.add(outer, text=self.tr.t(title_key))
            sf = _ScrollableFrame(outer, self._scroll_frames, rtl=self._rtl())
            sf.pack(fill="both", expand=True)
            builder(sf.inner)

    def _build_bottom_bar_and_log(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        bottom = ttk.Frame(parent, style="App.TFrame", padding=(10, 2, 10, 8))
        bottom.pack(fill="x")

        # Build & progress bar row
        bar = ttk.Frame(bottom, style="App.TFrame")
        bar.pack(fill="x", pady=(0, 5))

        self.build_btn = ttk.Button(
            bar,
            text=self.tr.t("build_rom_btn"),
            style="Primary.TButton",
            command=self._on_build_pac_clicked,
        )
        self.build_btn.pack(side=side_e, padx=4)
        self._busy_disable_widgets.append(self.build_btn)
        ToolTip(self.build_btn, lambda: self.tr.t("golden_rule_banner"))

        self.progress_bar = ttk.Progressbar(
            bar,
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
            length=220,
        )
        self.progress_bar.pack(side=side_s, padx=(0, 8))

        status_lbl = ttk.Label(
            bar,
            textvariable=self.status_var,
            anchor=self._anchor_start(),
            font=self._font_bold,
        )
        status_lbl.pack(side=side_s, fill="x", expand=True, padx=4)

        # Log drawer
        log_card = self._make_card(bottom, self.tr.t("log_title"))
        log_card.pack(fill="x")

        log_hdr = ttk.Frame(log_card, style="Card.TFrame")
        log_hdr.pack(fill="x", pady=(0, 4))

        gr_lbl = ttk.Label(
            log_hdr,
            text=self.tr.t("golden_rule_banner"),
            background=BG_CARD,
            foreground="#1E40AF",
            font=self._font_small,
            anchor=self._anchor_start(),
        )
        gr_lbl.pack(side=side_s, fill="x", expand=True)

        copy_btn = ttk.Button(log_hdr, text=self.tr.t("copy_log"), command=self._copy_log)
        clear_btn = ttk.Button(log_hdr, text=self.tr.t("clear_log"), command=self._clear_log)
        clear_btn.pack(side=side_e, padx=2)
        copy_btn.pack(side=side_e, padx=2)

        log_box_frame = ttk.Frame(log_card, style="Card.TFrame")
        log_box_frame.pack(fill="x")

        self.log_text = tk.Text(
            log_box_frame,
            height=6,
            wrap="word",
            bg=BG_LOG,
            fg=FG_LOG,
            insertbackground=FG_LOG,
            font=self._font_mono,
            relief="flat",
            state="disabled",
            padx=8,
            pady=5,
        )
        log_vsb = ttk.Scrollbar(log_box_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_vsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_vsb.pack(side="right", fill="y")

    # ------------------------------------------------------------------
    # Tab 1: Overview & PAC Tools
    # ------------------------------------------------------------------
    def _build_tab_overview(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, self.tr.t("overview_intro")).pack(fill="x", pady=(0, 8))

        gr_card = self._make_card(wrap, self.tr.t("golden_rule_title"))
        gr_card.pack(fill="x", pady=(0, 8))
        ttk.Label(
            gr_card,
            text=self.tr.t("golden_rule_desc"),
            background=BG_CARD,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=980,
        ).pack(fill="x")
        ttk.Label(
            gr_card,
            text=self.tr.t("help_overview"),
            background=BG_CARD,
            foreground="#0F766E",
            font=self._font_small,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=980,
        ).pack(fill="x", pady=(6, 0))

        btn_row = ttk.Frame(wrap, style="App.TFrame")
        btn_row.pack(fill="x", pady=(0, 8))
        for key, cmd in (
            ("btn_unpack_pac", self._on_unpack_pac),
            ("btn_verify_pac", self._on_verify_two_pacs),
            ("btn_pack_extracted", self._on_pack_extracted),
            ("btn_check_dhtb", self._on_check_dhtb),
        ):
            btn = ttk.Button(btn_row, text=self.tr.t(key), command=cmd)
            btn.pack(side=side_s, padx=4, pady=2)
            self._busy_disable_widgets.append(btn)

        part_card = self._make_card(wrap, self.tr.t("partitions_title"))
        part_card.pack(fill="both", expand=True)

        cols = ("idx", "fid", "fname", "size", "signed", "status")
        self.part_tree = ttk.Treeview(part_card, columns=cols, show="headings", height=12)
        headings = {
            "idx": (self.tr.t("col_idx"), 48, "center"),
            "fid": (self.tr.t("col_fid"), 150, "w"),
            "fname": (self.tr.t("col_fname"), 220, "w"),
            "size": (self.tr.t("col_size"), 115, "e"),
            "signed": (self.tr.t("col_signed"), 125, "center"),
            "status": (self.tr.t("col_status"), 210, self._anchor_start()),
        }
        for c, (txt, width, anch) in headings.items():
            self.part_tree.heading(c, text=txt)
            self.part_tree.column(c, width=width, anchor=anch, stretch=(c in ("fname", "status")))

        vsb = ttk.Scrollbar(part_card, orient="vertical", command=self.part_tree.yview)
        self.part_tree.configure(yscrollcommand=vsb.set)
        self.part_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

    # ------------------------------------------------------------------
    # Tab 2: Main Menu
    # ------------------------------------------------------------------
    def _build_tab_menu(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, f"{self.tr.t('menu_intro')}\n{self.tr.t('menu_explain')}").pack(
            fill="x", pady=(0, 8)
        )

        # Layout metadata + counters
        meta_bar = ttk.Frame(wrap, style="App.TFrame")
        meta_bar.pack(fill="x", pady=(0, 6))

        self.menu_layout_lbl = self._make_badge(meta_bar, "-", "info")
        self.menu_layout_lbl.pack(side=side_s, padx=2)

        self.menu_count_lbl = self._make_badge(
            meta_bar,
            self.tr.t("menu_count_fmt", count=0, max=0),
            "neutral",
        )
        self.menu_count_lbl.pack(side=side_e, padx=2)

        self.menu_limit_warn_lbl = tk.Label(
            wrap,
            text="",
            bg=BG_APP,
            fg="#B91C1C",
            font=self._font_bold,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
        )
        self.menu_limit_warn_lbl.pack(fill="x", pady=(0, 4))

        # Toolbar: search + action buttons
        tools = self._make_card(wrap)
        tools.pack(fill="x", pady=(0, 8))

        row1 = ttk.Frame(tools, style="Card.TFrame")
        row1.pack(fill="x", pady=(0, 6))

        ttk.Label(row1, text=self.tr.t("menu_search"), background=BG_CARD).pack(side=side_s, padx=4)
        search_ent = ttk.Entry(row1, textvariable=self.menu_search_var, width=28)
        search_ent.pack(side=side_s, padx=4)
        ttk.Button(
            row1,
            text=self.tr.t("btn_clear"),
            command=lambda: self.menu_search_var.set(""),
        ).pack(side=side_s, padx=2)

        unv_chk = ttk.Checkbutton(
            row1,
            text=self.tr.t("show_unverified_chk"),
            variable=self.show_unverified_var,
            command=self._refresh_menu_list,
        )
        unv_chk.pack(side=side_e, padx=4)

        row2 = ttk.Frame(tools, style="Card.TFrame")
        row2.pack(fill="x")

        for key, cmd in (
            ("btn_select_all", self._menu_select_all),
            ("btn_deselect_all", self._menu_deselect_all),
            ("btn_kosher_preset", self._menu_apply_kosher),
            ("btn_move_up", lambda: self._menu_move(-1)),
            ("btn_move_down", lambda: self._menu_move(1)),
        ):
            ttk.Button(row2, text=self.tr.t(key), command=cmd).pack(side=side_s, padx=3, pady=2)

        # Scrollable apps list
        list_card = self._make_card(wrap)
        list_card.pack(fill="both", expand=True)
        self.menu_scroll = _ScrollableFrame(
            list_card, self._scroll_frames, bg=BG_CARD, height=340, rtl=self._rtl()
        )
        self.menu_scroll.pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # Tab 3: Blocks & Safety
    # ------------------------------------------------------------------
    def _build_tab_blocks(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, f"{self.tr.t('blocks_intro')}\n{self.tr.t('blocks_explain')}").pack(
            fill="x", pady=(0, 8)
        )

        self._block_widgets: dict[str, tuple[ttk.Checkbutton, tk.Label]] = {}
        for key in BLOCK_ORDER:
            card = self._make_card(wrap)
            card.pack(fill="x", pady=4)

            top = ttk.Frame(card, style="Card.TFrame")
            top.pack(fill="x")

            chk = ttk.Checkbutton(
                top,
                text=self.tr.t(f"blk_{key}_title"),
                variable=self.block_vars[key],
                command=lambda k=key: self._on_block_toggled(k),
            )
            chk.pack(side=side_s, anchor=self._anchor_start())

            badge = self._make_badge(top, self.tr.t("blk_status_unsupported"), "neutral")
            badge.pack(side=side_e, padx=4)

            desc_lbl = ttk.Label(
                card,
                text=self.tr.t(f"blk_{key}_desc"),
                background=BG_CARD,
                foreground=FG_MUTED,
                anchor=self._anchor_start(),
                justify=self._justify_start(),
                wraplength=920,
            )
            desc_lbl.pack(fill="x", pady=(4, 0), padx=18)
            self._block_widgets[key] = (chk, badge)

        # Allow unverified IDs card
        unv_card = self._make_card(wrap)
        unv_card.pack(fill="x", pady=(8, 4))
        ttk.Checkbutton(
            unv_card,
            text=self.tr.t("allow_unverified_chk"),
            variable=self.allow_unverified_var,
        ).pack(anchor=self._anchor_start())
        ttk.Label(
            unv_card,
            text=self.tr.t("allow_unverified_desc"),
            background=BG_CARD,
            foreground=FG_MUTED,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=920,
        ).pack(fill="x", pady=(4, 0), padx=18)

    # ------------------------------------------------------------------
    # Tab 4: Boot Logo
    # ------------------------------------------------------------------
    def _build_tab_logo(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, f"{self.tr.t('logo_intro')}\n{self.tr.t('logo_explain')}").pack(
            fill="x", pady=(0, 8)
        )

        if not HAS_PIL:
            self._make_info_banner(wrap, self.tr.t("logo_no_pil"), warn=True).pack(fill="x", pady=(0, 8))

        ctrl = ttk.Frame(wrap, style="App.TFrame")
        ctrl.pack(fill="x", pady=(0, 8))

        self.logo_selftest_lbl = self._make_badge(ctrl, "-", "neutral")
        self.logo_selftest_lbl.pack(side=side_s, padx=2)

        export_btn = ttk.Button(
            ctrl,
            text=self.tr.t("logo_export_png"),
            command=self._on_export_logo_pngs,
        )
        export_btn.pack(side=side_e, padx=4)
        self._busy_disable_widgets.append(export_btn)

        self.same_all_chk = ttk.Checkbutton(
            ctrl,
            text=self.tr.t("logo_same_all"),
            variable=self.logo_same_all_var,
            style="App.TCheckbutton",
            command=self._on_logo_same_all_toggled,
        )
        self.same_all_chk.pack(side=side_e, padx=10)

        self.logo_slots_container = ttk.Frame(wrap, style="App.TFrame")
        self.logo_slots_container.pack(fill="x", pady=(0, 8))

        hmd_card = self._make_card(wrap)
        hmd_card.pack(fill="x", pady=4)
        ttk.Checkbutton(
            hmd_card,
            text=self.tr.t("hide_hmd_logo_chk"),
            variable=self.hide_hmd_logo_var,
        ).pack(anchor=self._anchor_start())
        ttk.Label(
            hmd_card,
            text=self.tr.t("hide_hmd_logo_desc"),
            background=BG_CARD,
            foreground=FG_MUTED,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=920,
        ).pack(fill="x", pady=(4, 0), padx=18)

    # ------------------------------------------------------------------
    # Tab 5: Languages & T9
    # ------------------------------------------------------------------
    def _build_tab_lang_t9(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()

        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, self.tr.t("lang_t9_intro")).pack(fill="x", pady=(0, 8))

        # Compiled languages card
        lang_card = self._make_card(wrap, self.tr.t("lang_table_title"))
        lang_card.pack(fill="x", pady=(0, 8))

        self.lang_tree = ttk.Treeview(lang_card, columns=("slot", "id", "name"), show="headings", height=6)
        self.lang_tree.heading("slot", text=self.tr.t("col_slot"))
        self.lang_tree.heading("id", text=self.tr.t("col_id"))
        self.lang_tree.heading("name", text=self.tr.t("col_lang_name"))
        self.lang_tree.column("slot", width=70, anchor="center")
        self.lang_tree.column("id", width=120, anchor="center")
        self.lang_tree.column("name", width=260, anchor=self._anchor_start(), stretch=True)

        l_vsb = ttk.Scrollbar(lang_card, orient="vertical", command=self.lang_tree.yview)
        self.lang_tree.configure(yscrollcommand=l_vsb.set)
        self.lang_tree.pack(side="left", fill="x", expand=True)
        l_vsb.pack(side="right", fill="y")

        # Slot rename card
        ren_card = self._make_card(wrap, self.tr.t("lang_rename_title"))
        ren_card.pack(fill="x", pady=(0, 8))

        ttk.Label(
            ren_card,
            text=f"{self.tr.t('lang_rename_hint', max_len=19)}  {self.tr.t('lang_rename_example')}",
            background=BG_CARD,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
        ).pack(fill="x")

        ren_row = ttk.Frame(ren_card, style="Card.TFrame")
        ren_row.pack(fill="x", pady=4)
        ttk.Entry(ren_row, textvariable=self.lang_rename_var, width=42).pack(
            side=side_s, fill="x", expand=True, padx=4
        )
        self.lang_valid_lbl = self._make_badge(ren_row, "-", "neutral")
        self.lang_valid_lbl.pack(side=side_s, padx=6)

        ttk.Label(
            ren_card,
            text=self.tr.t("lang_ascii_warn"),
            background=BG_CARD,
            foreground=FG_MUTED,
            font=self._font_small,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=920,
        ).pack(fill="x")

        # Custom MMIRes loader
        mmi_card = self._make_card(wrap, self.tr.t("custom_mmi_lbl"))
        mmi_card.pack(fill="x", pady=(0, 8))
        mmi_grid = ttk.Frame(mmi_card, style="Card.TFrame")
        mmi_grid.pack(fill="x")
        self._grid_picker_row(
            mmi_grid,
            0,
            self.tr.t("custom_mmi_lbl"),
            self.custom_mmi_path_var,
            browse_cmd=self._on_browse_custom_mmi,
            clear_cmd=self._on_clear_custom_mmi,
            entry_readonly=True,
        )
        ttk.Label(
            mmi_card,
            text=self.tr.t("custom_mmi_hint"),
            background=BG_CARD,
            foreground=FG_MUTED,
            font=self._font_small,
            anchor=self._anchor_start(),
        ).pack(fill="x")

        # T9 dictionaries & transplant card
        t9_card = self._make_card(wrap, self.tr.t("t9_table_title"))
        t9_card.pack(fill="both", expand=True)

        t9_cols = ("idx", "id", "lang", "data_sz", "cap_sz", "keymap")
        self.t9_tree = ttk.Treeview(t9_card, columns=t9_cols, show="headings", height=6)
        t9_heads = {
            "idx": (self.tr.t("col_idx"), 45, "center"),
            "id": (self.tr.t("col_id"), 65, "center"),
            "lang": (self.tr.t("col_t9_lang"), 150, self._anchor_start()),
            "data_sz": (self.tr.t("col_t9_data_sz"), 110, "e"),
            "cap_sz": (self.tr.t("col_t9_cap_sz"), 110, "e"),
            "keymap": (self.tr.t("col_t9_keymap"), 280, "w"),
        }
        for c, (txt, width, anch) in t9_heads.items():
            self.t9_tree.heading(c, text=txt)
            self.t9_tree.column(c, width=width, anchor=anch, stretch=(c == "keymap"))

        t9_tree_box = ttk.Frame(t9_card, style="Card.TFrame")
        t9_tree_box.pack(fill="x", pady=(0, 8))
        t9_vsb = ttk.Scrollbar(t9_tree_box, orient="vertical", command=self.t9_tree.yview)
        self.t9_tree.configure(yscrollcommand=t9_vsb.set)
        self.t9_tree.pack(side="left", fill="x", expand=True)
        t9_vsb.pack(side="right", fill="y")

        t9_src_grid = ttk.Frame(t9_card, style="Card.TFrame")
        t9_src_grid.pack(fill="x")
        self._grid_picker_row(
            t9_src_grid,
            0,
            self.tr.t("t9_src_lbl"),
            self.t9_src_path_var,
            browse_cmd=self._on_browse_t9_source,
            clear_cmd=self._on_clear_t9_source,
            entry_readonly=True,
        )

        swap_grid = ttk.Frame(t9_card, style="Card.TFrame")
        swap_grid.pack(fill="x", pady=6)

        self.t9_dst_combo = ttk.Combobox(swap_grid, state="readonly", width=44)
        self.t9_src_combo = ttk.Combobox(swap_grid, state="readonly", width=44)
        self.t9_dst_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_t9_combo_changed())
        self.t9_src_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_t9_combo_changed())

        dst_lbl = ttk.Label(swap_grid, text=self.tr.t("t9_dst_slot_lbl"), background=BG_CARD)
        src_lbl = ttk.Label(swap_grid, text=self.tr.t("t9_src_slot_lbl"), background=BG_CARD)
        if self._rtl():
            self.t9_dst_combo.grid(row=0, column=0, padx=4, pady=3, sticky="ew")
            dst_lbl.grid(row=0, column=1, padx=6, pady=3, sticky="e")
            self.t9_src_combo.grid(row=1, column=0, padx=4, pady=3, sticky="ew")
            src_lbl.grid(row=1, column=1, padx=6, pady=3, sticky="e")
            swap_grid.grid_columnconfigure(0, weight=1)
        else:
            dst_lbl.grid(row=0, column=0, padx=(0, 8), pady=3, sticky="w")
            self.t9_dst_combo.grid(row=0, column=1, padx=4, pady=3, sticky="ew")
            src_lbl.grid(row=1, column=0, padx=(0, 8), pady=3, sticky="w")
            self.t9_src_combo.grid(row=1, column=1, padx=4, pady=3, sticky="ew")
            swap_grid.grid_columnconfigure(1, weight=1)

        ttk.Checkbutton(
            t9_card,
            text=self.tr.t("t9_keep_id_chk"),
            variable=self.t9_keep_id_var,
        ).pack(anchor=self._anchor_start(), pady=(2, 4))

        self.t9_fit_lbl = self._make_badge(t9_card, "-", "neutral")
        self.t9_fit_lbl.pack(anchor=self._anchor_start(), pady=2)

    # ------------------------------------------------------------------
    # Tab 6: USB / BSL Phone Tools
    # ------------------------------------------------------------------
    def _build_tab_phone(self, parent: ttk.Frame) -> None:
        side_s = self._side_start()
        side_e = self._side_end()

        wrap = ttk.Frame(parent, style="App.TFrame", padding=10)
        wrap.pack(fill="both", expand=True)

        self._make_info_banner(wrap, self.tr.t("phone_intro")).pack(fill="x", pady=(0, 8))

        if getattr(bsl_transport, "serial", None) is None:
            self._make_info_banner(wrap, self.tr.t("cli_missing_serial"), warn=True).pack(
                fill="x", pady=(0, 8)
            )

        # BROM Guide
        guide_card = self._make_card(wrap, self.tr.t("brom_guide_title"))
        guide_card.pack(fill="x", pady=(0, 8))
        ttk.Label(
            guide_card,
            text=self.tr.t("brom_guide_steps"),
            background=BG_CARD,
            anchor=self._anchor_start(),
            justify=self._justify_start(),
            wraplength=920,
        ).pack(fill="x")

        # FDL, NV Size, Output Folder, Cancel
        cfg_card = self._make_card(wrap, self.tr.t("fdl_source_lbl"))
        cfg_card.pack(fill="x", pady=(0, 8))

        radio_row = ttk.Frame(cfg_card, style="Card.TFrame")
        radio_row.pack(fill="x", pady=(0, 4))
        ttk.Radiobutton(
            radio_row,
            text=self.tr.t("fdl_auto_pac"),
            variable=self.fdl_mode_var,
            value="pac",
            command=self._on_fdl_mode_changed,
        ).pack(side=side_s, padx=6)
        ttk.Radiobutton(
            radio_row,
            text=self.tr.t("fdl_custom_files"),
            variable=self.fdl_mode_var,
            value="custom",
            command=self._on_fdl_mode_changed,
        ).pack(side=side_s, padx=6)

        self._cancel_btn = ttk.Button(
            radio_row,
            text=self.tr.t("cancel_btn"),
            style="Danger.TButton",
            state="disabled",
            command=self._on_cancel_phone_op,
        )
        self._cancel_btn.pack(side=side_e, padx=4)

        cfg_grid = ttk.Frame(cfg_card, style="Card.TFrame")
        cfg_grid.pack(fill="x")
        self.fdl1_entry, self.fdl1_btn, _ = self._grid_picker_row(
            cfg_grid, 0, self.tr.t("fdl1_lbl"), self.fdl1_path_var, self._on_browse_fdl1
        )
        self.fdl2_entry, self.fdl2_btn, _ = self._grid_picker_row(
            cfg_grid, 1, self.tr.t("fdl2_lbl"), self.fdl2_path_var, self._on_browse_fdl2
        )
        self._grid_picker_row(
            cfg_grid, 2, self.tr.t("out_folder_lbl"), self.out_folder_var, self._on_browse_out_folder
        )

        nv_row = ttk.Frame(cfg_card, style="Card.TFrame")
        nv_row.pack(fill="x", pady=(6, 0))
        ttk.Label(nv_row, text=self.tr.t("nv_size_lbl"), background=BG_CARD).pack(side=side_s, padx=4)
        self.nv_size_combo = ttk.Combobox(nv_row, state="readonly", width=28)
        self._populate_nv_size_combo()
        self.nv_size_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_nv_size_selected())
        self.nv_size_combo.pack(side=side_s, padx=6)

        # 6 Phone Operations
        # 1. Backup
        c1 = self._make_card(wrap)
        c1.pack(fill="x", pady=4)
        b1 = ttk.Button(c1, text=self.tr.t("btn_backup"), style="Action.TButton", command=self._on_phone_backup)
        b1.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b1)
        ttk.Label(
            c1, text=self.tr.t("desc_backup"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)

        # 2. Diagnose
        c2 = self._make_card(wrap)
        c2.pack(fill="x", pady=4)
        b2 = ttk.Button(c2, text=self.tr.t("btn_diagnose"), style="Action.TButton", command=self._on_phone_diagnose)
        b2.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b2)
        ttk.Label(
            c2, text=self.tr.t("desc_diagnose"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)

        # 3. Extract ROM
        c3 = self._make_card(wrap)
        c3.pack(fill="x", pady=4)
        c3_top = ttk.Frame(c3, style="Card.TFrame")
        c3_top.pack(fill="x")
        b3 = ttk.Button(c3_top, text=self.tr.t("btn_extract"), style="Action.TButton", command=self._on_phone_extract)
        b3.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b3)
        ttk.Label(
            c3_top, text=self.tr.t("desc_extract"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)
        c3_opts = ttk.Frame(c3, style="Card.TFrame")
        c3_opts.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(
            c3_opts, text=self.tr.t("extract_full_chk"), variable=self.extract_full_var
        ).pack(anchor=self._anchor_start())
        c3_res_grid = ttk.Frame(c3_opts, style="Card.TFrame")
        c3_res_grid.pack(fill="x")
        self._grid_picker_row(
            c3_res_grid,
            0,
            self.tr.t("resume_dir_lbl"),
            self.extract_resume_var,
            browse_cmd=self._on_browse_resume_dir,
            clear_cmd=lambda: self.extract_resume_var.set(""),
        )

        # 4. Restore NV
        c4 = self._make_card(wrap)
        c4.pack(fill="x", pady=4)
        c4_top = ttk.Frame(c4, style="Card.TFrame")
        c4_top.pack(fill="x")
        b4 = ttk.Button(c4_top, text=self.tr.t("btn_restore"), style="Action.TButton", command=self._on_phone_restore)
        b4.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b4)
        ttk.Label(
            c4_top, text=self.tr.t("desc_restore"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)

        c4_grid = ttk.Frame(c4, style="Card.TFrame")
        c4_grid.pack(fill="x", pady=(6, 0))
        self._grid_picker_row(
            c4_grid, 0, self.tr.t("restore_file_lbl"), self.restore_file_var, self._on_browse_restore_file
        )
        c4_modes = ttk.Frame(c4, style="Card.TFrame")
        c4_modes.pack(fill="x", pady=3)
        ttk.Label(c4_modes, text=self.tr.t("restore_mode_lbl"), background=BG_CARD).pack(
            anchor=self._anchor_start()
        )
        for mkey, tkey in (
            ("cal", "restore_mode_cal"),
            ("region", "restore_mode_region"),
            ("full", "restore_mode_full"),
        ):
            ttk.Radiobutton(
                c4_modes, text=self.tr.t(tkey), variable=self.restore_mode_var, value=mkey
            ).pack(anchor=self._anchor_start(), padx=12)

        c4_chks = ttk.Frame(c4, style="Card.TFrame")
        c4_chks.pack(fill="x", pady=2)
        ttk.Checkbutton(c4_chks, text=self.tr.t("dry_run_chk"), variable=self.dry_run_var).pack(
            side=side_s, padx=6
        )
        ttk.Checkbutton(c4_chks, text=self.tr.t("erase_run_chk"), variable=self.erase_run_var).pack(
            side=side_s, padx=6
        )
        ttk.Checkbutton(c4_chks, text=self.tr.t("erase_user_chk"), variable=self.erase_user_var).pack(
            side=side_s, padx=6
        )

        # 5. Reset RunNV / UserNV
        c5 = self._make_card(wrap)
        c5.pack(fill="x", pady=4)
        c5_top = ttk.Frame(c5, style="Card.TFrame")
        c5_top.pack(fill="x")
        b5 = ttk.Button(c5_top, text=self.tr.t("btn_reset_nv"), style="Danger.TButton", command=self._on_phone_reset_nv)
        b5.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b5)
        ttk.Label(
            c5_top, text=self.tr.t("desc_reset_nv"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)
        c5_chks = ttk.Frame(c5, style="Card.TFrame")
        c5_chks.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(c5_chks, text=self.tr.t("erase_run_chk"), variable=self.reset_run_var).pack(
            side=side_s, padx=6
        )
        ttk.Checkbutton(c5_chks, text=self.tr.t("erase_user_chk"), variable=self.reset_user_var).pack(
            side=side_s, padx=6
        )

        # 6. Original IMEI Recovery
        c6 = self._make_card(wrap)
        c6.pack(fill="x", pady=4)
        c6_top = ttk.Frame(c6, style="Card.TFrame")
        c6_top.pack(fill="x")
        b6 = ttk.Button(c6_top, text=self.tr.t("btn_imei"), style="Danger.TButton", command=self._on_phone_imei)
        b6.pack(side=side_s, padx=4)
        self._busy_disable_widgets.append(b6)
        ttk.Label(
            c6_top, text=self.tr.t("desc_imei"), background=BG_CARD,
            anchor=self._anchor_start(), justify=self._justify_start(), wraplength=720,
        ).pack(side=side_s, fill="x", expand=True, padx=8)

        self._make_info_banner(c6, self.tr.t("imei_disclaimer"), warn=True).pack(fill="x", pady=6)

        imei_grid = ttk.Frame(c6, style="Card.TFrame")
        imei_grid.pack(fill="x")
        self.luhn1_lbl = self._make_badge(imei_grid, "-", "neutral")
        self.luhn2_lbl = self._make_badge(imei_grid, "-", "neutral")
        l1 = ttk.Label(imei_grid, text=self.tr.t("imei1_lbl"), background=BG_CARD)
        l2 = ttk.Label(imei_grid, text=self.tr.t("imei2_lbl"), background=BG_CARD)
        e1 = ttk.Entry(imei_grid, textvariable=self.imei1_var, width=22)
        e2 = ttk.Entry(imei_grid, textvariable=self.imei2_var, width=22)

        if self._rtl():
            self.luhn1_lbl.grid(row=0, column=0, padx=6, pady=3)
            e1.grid(row=0, column=1, padx=4, pady=3)
            l1.grid(row=0, column=2, padx=6, pady=3, sticky="e")
            self.luhn2_lbl.grid(row=1, column=0, padx=6, pady=3)
            e2.grid(row=1, column=1, padx=4, pady=3)
            l2.grid(row=1, column=2, padx=6, pady=3, sticky="e")
        else:
            l1.grid(row=0, column=0, padx=(0, 8), pady=3, sticky="w")
            e1.grid(row=0, column=1, padx=4, pady=3)
            self.luhn1_lbl.grid(row=0, column=2, padx=6, pady=3)
            l2.grid(row=1, column=0, padx=(0, 8), pady=3, sticky="w")
            e2.grid(row=1, column=1, padx=4, pady=3)
            self.luhn2_lbl.grid(row=1, column=2, padx=6, pady=3)

        self._update_fdl_controls_state()

    # ------------------------------------------------------------------
    # PAC Loading & Derived State Synchronization
    # ------------------------------------------------------------------
    def _prompt_load_pac(self) -> None:
        if self._is_busy:
            return
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("load_pac"),
            filetypes=[("Spreadtrum/Unisoc PAC", "*.pac"), ("All files", "*.*")],
        )
        if path:
            self.load_pac_file(path)

    def load_pac_file(self, path: str) -> bool:
        """Load a .PAC firmware container (strict_crc=False, blocking EraseDU)."""
        try:
            pac = Pac(path, strict_crc=False)
        except Exception as exc:
            self._log(f"[ERR] Failed to load PAC {path}: {exc}")
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return False

        if pac.has_erase_du():
            self._log(f"[BLOCKED] EraseDU detected in {os.path.basename(path)}")
            messagebox.showerror(
                self.tr.t("error_title"),
                self.tr.t("erase_du_blocked"),
                parent=self.root,
            )
            return False

        self.pac = pac
        self.pac_path = os.path.abspath(path)

        e_nv = pac.entry("NV")
        e_mmi = pac.entry("MMIRes")
        self.orig_nv_bytes = pac.payload(e_nv) if e_nv and e_nv["size"] else None
        self.orig_mmi_bytes = pac.payload(e_mmi) if e_mmi and e_mmi["size"] else None
        self.boot_profile = pac.extract_boot_profile()

        # Reset edit selections cleanly to stock baseline
        self.custom_mmi_path_var.set("")
        self.custom_mmi_bytes = None
        self.lang_rename_var.set("")
        self.hide_hmd_logo_var.set(False)
        self.logo_slot_state.clear()

        for bkey in BLOCK_ORDER:
            self.block_vars[bkey].set(False)

        self.orig_menu_info = None
        self.orig_menu_ids = []
        if self.orig_nv_bytes:
            try:
                nv = NvItems(self.orig_nv_bytes)
                self.orig_menu_info = nv.read_menu()
                self.orig_menu_ids = list(self.orig_menu_info["ids"])
            except Exception as exc:
                self._log(f"[WARN] Could not parse NV 0x02A8 menu: {exc}")

        seen_ids: set[int] = set()
        order: list[int] = []
        for mid in self.orig_menu_ids:
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                order.append(mid)
        for item in APP_CATALOG:
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                order.append(item["id"])
        self.menu_order = order
        self.menu_selected = set(self.orig_menu_ids)
        self.menu_focused_id = order[0] if order else None

        c1_ok, c2_ok = pac.crc_ok()
        self._log(
            f"[LOAD] {os.path.basename(self.pac_path)} | partitions={pac.count} | "
            f"size={pac.total_size:,} B | CRC=({c1_ok}, {c2_ok})"
        )
        self._refresh_all_views()
        return True

    def _active_mmi_bytes(self) -> bytes | None:
        return self.custom_mmi_bytes if self.custom_mmi_bytes is not None else self.orig_mmi_bytes

    def _recompute_mmi_analysis(self) -> None:
        mmi = self._active_mmi_bytes()
        if not mmi:
            self.anchors_info = None
            self.logo_recs = []
            self.logo_selftest_res = []
            self.logo_orig_rows = {}
            self.lang_list = []
            self.t9_dst_list = []
            return

        try:
            self.anchors_info = inspect_anchors(mmi)
        except Exception:
            self.anchors_info = None

        self.logo_recs = []
        self.logo_selftest_res = []
        self.logo_orig_rows = {}
        try:
            self.logo_recs = logo_tail(mmi)
            self.logo_selftest_res = logo_selftest(mmi)
            for rec in self.logo_recs:
                sec = mmi[rec["off"] : rec["off"] + rec["size"]]
                _hdr, rows = logo_decode(sec)
                self.logo_orig_rows[rec["slot"]] = rows
        except LogoError:
            self.logo_recs = []
            self.logo_selftest_res = []
            self.logo_orig_rows = {}

        # Preserve or initialize slot state dynamically for 1 or N slots
        valid_slots = {rec["slot"] for rec in self.logo_recs}
        for k in list(self.logo_slot_state):
            if k not in valid_slots:
                del self.logo_slot_state[k]
        for rec in self.logo_recs:
            self.logo_slot_state.setdefault(
                rec["slot"], {"mode": "keep", "path": "", "fit": "contain"}
            )

        self.lang_list = lang_entries(mmi)
        self.t9_dst_list = t9_blocks(mmi)

    def _refresh_mmi_derived_views(self) -> None:
        self._recompute_mmi_analysis()
        self._refresh_dashboard()
        self._refresh_blocks_tab()
        self._refresh_logo_tab()
        self._refresh_lang_t9_tab()

    def _refresh_all_views(self) -> None:
        self._recompute_mmi_analysis()
        self._refresh_dashboard()
        self._refresh_overview_tab()
        self._refresh_menu_list()
        self._refresh_blocks_tab()
        self._refresh_logo_tab()
        self._refresh_lang_t9_tab()
        self._refresh_luhn_indicators()
        self._populate_nv_size_combo()
        self._update_fdl_controls_state()

    def _refresh_dashboard(self) -> None:
        if self.pac is None:
            self.pac_banner_lbl.configure(text=self.tr.t("no_pac_loaded"))
            self._set_badge(self.badge_crc, "CRC: -", "neutral")
            self._set_badge(self.badge_anchors, self.tr.t("status_anchors", ok="-", total="-"), "neutral")
            self._set_badge(self.badge_logos, self.tr.t("status_logos", status="-"), "neutral")
            self._set_badge(self.badge_langs, self.tr.t("status_langs", count="-"), "neutral")
            self._set_badge(self.badge_t9, self.tr.t("status_t9", count="-"), "neutral")
        else:
            c1_ok, c2_ok = self.pac.crc_ok()
            crc_ok = c1_ok and c2_ok
            crc_txt = self.tr.t("status_crc_ok") if crc_ok else self.tr.t("status_crc_bad")
            self.pac_banner_lbl.configure(
                text=self.tr.t(
                    "pac_loaded_banner",
                    name=os.path.basename(self.pac_path),
                    count=self.pac.count,
                    size=f"{self.pac.total_size:,}",
                    crc=crc_txt,
                )
            )
            self._set_badge(self.badge_crc, crc_txt, "ok" if crc_ok else "err")

            if self.anchors_info:
                ok_c = self.anchors_info["ok_count"]
                tot_c = self.anchors_info["total_count"]
                kind = "ok" if ok_c == tot_c else ("warn" if ok_c > 0 else "err")
                self._set_badge(self.badge_anchors, self.tr.t("status_anchors", ok=ok_c, total=tot_c), kind)
            else:
                self._set_badge(self.badge_anchors, self.tr.t("status_anchors", ok=0, total=0), "err")

            if self.logo_selftest_res:
                all_ok = all(item.get("round_trip") for item in self.logo_selftest_res)
                st_str = (
                    self.tr.t("logo_slots_ok", count=len(self.logo_selftest_res))
                    if all_ok
                    else self.tr.t("logo_slots_fail", count=len(self.logo_selftest_res))
                )
                self._set_badge(self.badge_logos, self.tr.t("status_logos", status=st_str), "ok" if all_ok else "err")
            else:
                self._set_badge(self.badge_logos, self.tr.t("status_logos", status="N/A"), "warn")

            self._set_badge(
                self.badge_langs,
                self.tr.t("status_langs", count=len(self.lang_list)),
                "ok" if self.lang_list else "warn",
            )
            self._set_badge(
                self.badge_t9,
                self.tr.t("status_t9", count=len(self.t9_dst_list)),
                "ok" if self.t9_dst_list else "warn",
            )

        # FDL readiness
        fdl_ready, fdl_src = self._check_fdl_readiness()
        if fdl_ready:
            self._set_badge(self.badge_fdl, self.tr.t("status_fdl_ready", source=fdl_src), "ok")
        else:
            self._set_badge(self.badge_fdl, self.tr.t("status_fdl_missing"), "warn")

    def _check_fdl_readiness(self) -> tuple[bool, str]:
        if self.fdl_mode_var.get() == "pac":
            f1 = self.boot_profile.get("fdl1")
            f2 = self.boot_profile.get("fdl2")
            return bool(f1 and f2), "PAC"
        p1 = self.fdl1_path_var.get().strip()
        p2 = self.fdl2_path_var.get().strip()
        return bool(p1 and p2 and os.path.isfile(p1) and os.path.isfile(p2)), "Custom"

    def _refresh_overview_tab(self) -> None:
        if not hasattr(self, "part_tree") or not self.part_tree.winfo_exists():
            return
        for iid in self.part_tree.get_children():
            self.part_tree.delete(iid)
        if self.pac is None:
            return

        for entry in self.pac.entries:
            size = int(entry["size"])
            if size == 0:
                dhtb_lbl = self.tr.t("dhtb_none_short")
                stat_lbl = self.tr.t("part_status_control")
            else:
                pay = self.pac.payload(entry)
                if pay[:4] == b"DHTB":
                    dv = dhtb_verify(pay)
                    dhtb_lbl = self.tr.t("dhtb_ok_short") if dv["valid"] else self.tr.t("dhtb_fail_short")
                else:
                    dhtb_lbl = self.tr.t("dhtb_none_short")

                if is_mutable_entry(entry):
                    stat_lbl = self.tr.t("part_status_editable")
                elif pay[:4] == b"DHTB":
                    stat_lbl = self.tr.t("part_status_protected_rsa")
                else:
                    stat_lbl = self.tr.t("part_status_protected")

            self.part_tree.insert(
                "",
                "end",
                values=(
                    entry["idx"],
                    entry["fid"],
                    entry["fname"],
                    f"{size:,}",
                    dhtb_lbl,
                    stat_lbl,
                ),
            )

    # ------------------------------------------------------------------
    # Tab 2: Menu Rendering & Actions
    # ------------------------------------------------------------------
    def _app_display_name(self, app_id: int) -> str:
        key = f"app_{app_id:02X}"
        if key in STRINGS["en"]:
            return self.tr.t(key)
        return self.tr.t("app_unknown_fmt", id_hex=f"{app_id:02X}")

    def _visible_menu_ids(self) -> list[int]:
        stock_set = set(self.orig_menu_ids)
        show_unv = self.show_unverified_var.get()
        query = self.menu_search_var.get().strip().lower()

        visible: list[int] = []
        for app_id in self.menu_order:
            cat = APP_BY_ID.get(app_id)
            in_stock = app_id in stock_set
            is_ver = bool(cat and cat.get("verified", False))
            if not (in_stock or is_ver or show_unv):
                continue
            if query:
                name = self._app_display_name(app_id).lower()
                hex_tok = f"0x{app_id:02x}"
                key_tok = str(cat.get("key", "")).lower() if cat else ""
                if query not in name and query not in hex_tok and query not in f"{app_id:02x}" and query not in key_tok:
                    continue
            visible.append(app_id)
        return visible

    def _refresh_menu_list(self) -> None:
        if not hasattr(self, "menu_scroll") or not self.menu_scroll.winfo_exists():
            return
        try:
            y_pos = self.menu_scroll.canvas.yview()[0]
        except tk.TclError:
            y_pos = 0.0

        inner = self.menu_scroll.inner
        for child in inner.winfo_children():
            child.destroy()
        self.menu_item_vars.clear()

        visible = self._visible_menu_ids()
        side_s = self._side_start()
        side_e = self._side_end()

        for app_id in visible:
            is_sel_row = app_id == self.menu_focused_id
            row_bg = BG_ROW_SEL if is_sel_row else BG_CARD
            row = tk.Frame(inner, bg=row_bg, highlightbackground="#E2E8F0", highlightthickness=1, padx=6, pady=3)
            row.pack(fill="x", pady=1)

            var = tk.BooleanVar(value=(app_id in self.menu_selected))
            self.menu_item_vars[app_id] = var

            chk = tk.Checkbutton(
                row,
                variable=var,
                bg=row_bg,
                activebackground=row_bg,
                command=lambda aid=app_id, v=var: self._on_menu_check_changed(aid, v),
            )
            chk.pack(side=side_s, padx=3)

            icon = self._icon_cache.get(app_id, self._blank_icon)
            icon_lbl = tk.Label(row, image=icon, bg=row_bg)
            icon_lbl.pack(side=side_s, padx=4)

            hex_lbl = tk.Label(
                row,
                text=f"0x{app_id:02X}",
                bg="#E2E8F0",
                fg="#0F172A",
                font=self._font_mono,
                padx=5,
                pady=1,
            )
            hex_lbl.pack(side=side_s, padx=4)

            name_lbl = tk.Label(
                row,
                text=self._app_display_name(app_id),
                bg=row_bg,
                fg=FG_DARK,
                font=self._font_normal,
                anchor=self._anchor_start(),
            )
            name_lbl.pack(side=side_s, fill="x", expand=True, padx=6)

            cat = APP_BY_ID.get(app_id)
            if cat is None:
                b_txt, b_kind = self.tr.t("badge_unknown"), "warn"
            elif cat.get("verified", False):
                b_txt, b_kind = self.tr.t("badge_verified"), "ok"
            else:
                b_txt, b_kind = self.tr.t("badge_candidate"), "warn"
            badge = self._make_badge(row, b_txt, b_kind)
            badge.pack(side=side_e, padx=4)

            for w in (row, icon_lbl, hex_lbl, name_lbl, badge):
                w.bind("<Button-1>", lambda _e, aid=app_id: self._on_menu_row_clicked(aid))

        self._refresh_menu_counters()
        self.menu_scroll.inner.update_idletasks()
        try:
            self.menu_scroll.canvas.yview_moveto(y_pos)
        except tk.TclError:
            pass

    def _refresh_menu_counters(self) -> None:
        if not hasattr(self, "menu_count_lbl") or not self.menu_count_lbl.winfo_exists():
            return
        max_slots = self.orig_menu_info["max_slots"] if self.orig_menu_info else 0
        layout = self.orig_menu_info["layout"] if self.orig_menu_info else "-"
        stock_cnt = len(self.orig_menu_ids)
        self._set_badge(
            self.menu_layout_lbl,
            self.tr.t("menu_layout_fmt", layout=layout, max_slots=max_slots, stock_count=stock_cnt),
            "info",
        )
        sel_cnt = sum(1 for x in self.menu_order if x in self.menu_selected)
        over = max_slots > 0 and sel_cnt > max_slots
        self._set_badge(
            self.menu_count_lbl,
            self.tr.t("menu_count_fmt", count=sel_cnt, max=max_slots),
            "err" if over else "ok",
        )
        self.menu_limit_warn_lbl.configure(
            text=self.tr.t("menu_limit_warn", max=max_slots) if over else ""
        )

    def _on_menu_row_clicked(self, app_id: int) -> None:
        self.menu_focused_id = app_id
        self._refresh_menu_list()

    def _on_menu_check_changed(self, app_id: int, var: tk.BooleanVar) -> None:
        if var.get():
            self.menu_selected.add(app_id)
        else:
            self.menu_selected.discard(app_id)
        self.menu_focused_id = app_id
        self._refresh_menu_counters()

    def _menu_select_all(self) -> None:
        for app_id in self._visible_menu_ids():
            self.menu_selected.add(app_id)
        self._refresh_menu_list()

    def _menu_deselect_all(self) -> None:
        for app_id in self._visible_menu_ids():
            self.menu_selected.discard(app_id)
        self._refresh_menu_list()

    def _menu_apply_kosher(self) -> None:
        for app_id in KOSHER_REMOVE:
            self.menu_selected.discard(app_id)
        for app_id in KOSHER_ADD:
            if app_id not in self.menu_order:
                self.menu_order.append(app_id)
            self.menu_selected.add(app_id)
        self._refresh_menu_list()

    def _menu_move(self, direction: int) -> None:
        if self.menu_focused_id is None:
            return
        visible = self._visible_menu_ids()
        if self.menu_focused_id not in visible:
            return
        vis_idx = visible.index(self.menu_focused_id)
        target_vis_idx = vis_idx + direction
        if not (0 <= target_vis_idx < len(visible)):
            return
        a_id = visible[vis_idx]
        b_id = visible[target_vis_idx]
        ia = self.menu_order.index(a_id)
        ib = self.menu_order.index(b_id)
        self.menu_order[ia], self.menu_order[ib] = self.menu_order[ib], self.menu_order[ia]
        self._refresh_menu_list()

    # ------------------------------------------------------------------
    # Tab 3: Blocks & Safety
    # ------------------------------------------------------------------
    def _refresh_blocks_tab(self) -> None:
        if not hasattr(self, "_block_widgets"):
            return
        blocks_rep = self.anchors_info.get("blocks", {}) if self.anchors_info else {}
        status_map = {
            "ready": ("blk_status_ready", "info"),
            "already_applied": ("blk_status_applied", "ok"),
            "partial": ("blk_status_partial", "warn"),
            "unsupported": ("blk_status_unsupported", "err"),
        }
        for key, (chk, badge) in self._block_widgets.items():
            if not chk.winfo_exists():
                continue
            if self.pac is None and self.custom_mmi_bytes is None:
                st = "unsupported"
            else:
                st = blocks_rep.get(key, {}).get("status", "unsupported")
            tkey, bkind = status_map.get(st, ("blk_status_unsupported", "err"))
            self._set_badge(badge, self.tr.t(tkey), bkind)
            if st == "unsupported":
                self.block_vars[key].set(False)
                chk.configure(state="disabled")
            else:
                chk.configure(state="normal")

    def _on_block_toggled(self, key: str) -> None:
        if self.block_vars[key].get():
            for mid in BLOCKS.get(key, {}).get("menu_remove", ()):
                self.menu_selected.discard(mid)
            self._refresh_menu_list()

    # ------------------------------------------------------------------
    # Tab 4: Boot Logo
    # ------------------------------------------------------------------
    def _mode_display(self, mode_key: str) -> str:
        return self.tr.t(f"logo_mode_{mode_key}")

    def _fit_display(self, fit_key: str) -> str:
        return self.tr.t(f"logo_fit_{fit_key}")

    def _refresh_logo_tab(self) -> None:
        if not hasattr(self, "logo_slots_container") or not self.logo_slots_container.winfo_exists():
            return

        self._logo_slot_widgets.clear()
        self._logo_orig_photos.clear()
        self._logo_new_photos.clear()
        for child in self.logo_slots_container.winfo_children():
            child.destroy()

        if self.logo_selftest_res and all(r.get("round_trip") for r in self.logo_selftest_res):
            self._set_badge(self.logo_selftest_lbl, self.tr.t("logo_selftest_ok"), "ok")
        elif self._active_mmi_bytes() is not None:
            self._set_badge(self.logo_selftest_lbl, self.tr.t("logo_selftest_fail"), "err")
        else:
            self._set_badge(self.logo_selftest_lbl, "-", "neutral")

        if not self.logo_recs:
            ttk.Label(
                self.logo_slots_container,
                text=self.tr.t("logo_unsupported_state") if self._active_mmi_bytes() else self.tr.t("no_pac_loaded"),
                foreground=FG_MUTED,
                anchor=self._anchor_start(),
            ).pack(fill="x", pady=8)
            return

        if len(self.logo_recs) <= 1:
            self.same_all_chk.configure(state="disabled")
        else:
            self.same_all_chk.configure(state="normal")

        side_s = self._side_start()
        mode_labels = [self._mode_display(m) for m in LOGO_MODES]
        fit_labels = [self._fit_display(f) for f in LOGO_FITS]
        can_edit = bool(self.logo_selftest_res and all(r.get("round_trip") for r in self.logo_selftest_res))

        for rec in self.logo_recs:
            slot = int(rec["slot"])
            w = int(rec["width"])
            h = int(rec["height"])
            st = self.logo_slot_state.setdefault(slot, {"mode": "keep", "path": "", "fit": "contain"})

            card = self._make_card(self.logo_slots_container, self.tr.t("logo_slot_fmt", slot=slot, w=w, h=h))
            card.pack(fill="x", pady=5)

            body = ttk.Frame(card, style="Card.TFrame")
            body.pack(fill="x")

            # Preview boxes
            prev_box = ttk.Frame(body, style="Card.TFrame")
            prev_box.pack(side=side_s, padx=6)

            orig_col = ttk.Frame(prev_box, style="Card.TFrame")
            orig_col.pack(side=side_s, padx=6)
            ttk.Label(orig_col, text=self.tr.t("logo_orig_lbl"), background=BG_CARD, font=self._font_small).pack()
            orig_frame = tk.Frame(orig_col, width=PREVIEW_W + 4, height=PREVIEW_H + 4, bg="#111827", relief="solid", bd=1)
            orig_frame.pack_propagate(False)
            orig_frame.pack(pady=3)
            orig_lbl = tk.Label(orig_frame, bg="#111827", fg="#94A3B8")
            orig_lbl.pack(expand=True, fill="both")

            new_col = ttk.Frame(prev_box, style="Card.TFrame")
            new_col.pack(side=side_s, padx=6)
            ttk.Label(new_col, text=self.tr.t("logo_new_lbl"), background=BG_CARD, font=self._font_small).pack()
            new_frame = tk.Frame(new_col, width=PREVIEW_W + 4, height=PREVIEW_H + 4, bg="#111827", relief="solid", bd=1)
            new_frame.pack_propagate(False)
            new_frame.pack(pady=3)
            new_lbl = tk.Label(new_frame, bg="#111827", fg="#94A3B8")
            new_lbl.pack(expand=True, fill="both")

            orig_rows = self.logo_orig_rows.get(slot)
            if orig_rows:
                orig_ph = _make_preview_photo_from_rows(orig_rows, PREVIEW_W, PREVIEW_H)
                if orig_ph is not None:
                    self._logo_orig_photos[slot] = orig_ph
                    orig_lbl.configure(image=orig_ph, text="")

            # Controls column
            ctrl_col = ttk.Frame(body, style="Card.TFrame")
            ctrl_col.pack(side=side_s, fill="both", expand=True, padx=8)

            mode_var = tk.StringVar(value=self._mode_display(st["mode"]))
            path_var = tk.StringVar(value=st["path"])
            fit_var = tk.StringVar(value=self._fit_display(st["fit"]))

            mode_combo = ttk.Combobox(
                ctrl_col,
                textvariable=mode_var,
                values=mode_labels,
                state="readonly" if can_edit else "disabled",
                width=28,
            )
            fit_combo = ttk.Combobox(
                ctrl_col,
                textvariable=fit_var,
                values=fit_labels,
                state="readonly" if (can_edit and HAS_PIL) else "disabled",
                width=28,
            )

            mode_row = ttk.Frame(ctrl_col, style="Card.TFrame")
            mode_row.pack(fill="x", pady=3)
            mode_combo.pack(side=side_s, padx=2)

            fit_row = ttk.Frame(ctrl_col, style="Card.TFrame")
            fit_row.pack(fill="x", pady=3)
            ttk.Label(fit_row, text=self.tr.t("logo_fit_lbl"), background=BG_CARD).pack(side=side_s, padx=4)
            fit_combo.pack(side=side_s, padx=2)

            path_grid = ttk.Frame(ctrl_col, style="Card.TFrame")
            path_grid.pack(fill="x", pady=3)
            path_ent, path_btn, path_clr = self._grid_picker_row(
                path_grid,
                0,
                self.tr.t("logo_mode_image") + ":",
                path_var,
                browse_cmd=lambda s=slot: self._on_browse_logo_image(s),
                clear_cmd=lambda s=slot: self._on_clear_logo_image(s),
            )
            if not can_edit or not HAS_PIL:
                path_ent.configure(state="disabled")
                path_btn.configure(state="disabled")
                if path_clr is not None:
                    path_clr.configure(state="disabled")

            self._logo_slot_widgets[slot] = {
                "w": w,
                "h": h,
                "orig_lbl": orig_lbl,
                "new_lbl": new_lbl,
                "mode_var": mode_var,
                "path_var": path_var,
                "fit_var": fit_var,
                "mode_combo": mode_combo,
                "fit_combo": fit_combo,
            }

            mode_combo.bind("<<ComboboxSelected>>", lambda _e, s=slot: self._on_logo_slot_changed(s, "mode"))
            fit_combo.bind("<<ComboboxSelected>>", lambda _e, s=slot: self._on_logo_slot_changed(s, "fit"))
            path_var.trace_add("write", lambda *_a, s=slot: self._on_logo_path_traced(s))

            self._update_logo_slot_preview(slot)

    def _resolve_logo_mode_key(self, disp: str) -> str:
        for m in LOGO_MODES:
            if disp == self._mode_display(m):
                return m
        return "keep"

    def _resolve_logo_fit_key(self, disp: str) -> str:
        for f in LOGO_FITS:
            if disp == self._fit_display(f):
                return f
        return "contain"

    def _on_logo_same_all_toggled(self) -> None:
        if not self.logo_same_all_var.get() or not self.logo_recs:
            return
        src_slot = self.logo_recs[0]["slot"]
        for rec in self.logo_recs:
            s = rec["slot"]
            if self.logo_slot_state.get(s, {}).get("mode", "keep") != "keep":
                src_slot = s
                break
        self._propagate_logo_slot(src_slot)

    def _propagate_logo_slot(self, source_slot: int) -> None:
        if self._logo_syncing or not self.logo_same_all_var.get():
            return
        src = dict(self.logo_slot_state.get(source_slot, {"mode": "keep", "path": "", "fit": "contain"}))
        self._logo_syncing = True
        try:
            for rec in self.logo_recs:
                s = rec["slot"]
                if s == source_slot:
                    continue
                self.logo_slot_state[s] = dict(src)
                wmap = self._logo_slot_widgets.get(s)
                if wmap:
                    wmap["mode_var"].set(self._mode_display(src["mode"]))
                    wmap["fit_var"].set(self._fit_display(src["fit"]))
                    wmap["path_var"].set(src["path"])
                self._update_logo_slot_preview(s)
        finally:
            self._logo_syncing = False

    def _on_logo_slot_changed(self, slot: int, field: str) -> None:
        if self._logo_syncing or self._rebuilding_ui:
            return
        wmap = self._logo_slot_widgets.get(slot)
        if not wmap:
            return
        st = self.logo_slot_state.setdefault(slot, {"mode": "keep", "path": "", "fit": "contain"})
        if field == "mode":
            st["mode"] = self._resolve_logo_mode_key(wmap["mode_var"].get())
        elif field == "fit":
            st["fit"] = self._resolve_logo_fit_key(wmap["fit_var"].get())
        self._update_logo_slot_preview(slot)
        self._propagate_logo_slot(slot)

    def _on_logo_path_traced(self, slot: int) -> None:
        if self._logo_syncing or self._rebuilding_ui:
            return
        wmap = self._logo_slot_widgets.get(slot)
        if not wmap:
            return
        new_path = wmap["path_var"].get()
        st = self.logo_slot_state.setdefault(slot, {"mode": "keep", "path": "", "fit": "contain"})
        st["path"] = new_path
        if new_path.strip() and st["mode"] == "keep":
            st["mode"] = "image"
            self._logo_syncing = True
            try:
                wmap["mode_var"].set(self._mode_display("image"))
            finally:
                self._logo_syncing = False
        self._update_logo_slot_preview(slot)
        self._propagate_logo_slot(slot)

    def _on_browse_logo_image(self, slot: int) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("logo_mode_image"),
            filetypes=[
                ("Images", "*.png;*.jpg;*.jpeg;*.bmp;*.gif;*.webp"),
                ("All files", "*.*"),
            ],
        )
        if not path:
            return
        wmap = self._logo_slot_widgets.get(slot)
        if wmap:
            st = self.logo_slot_state.setdefault(slot, {"mode": "keep", "path": "", "fit": "contain"})
            st["mode"] = "image"
            self._logo_syncing = True
            try:
                wmap["mode_var"].set(self._mode_display("image"))
            finally:
                self._logo_syncing = False
            wmap["path_var"].set(path)

    def _on_clear_logo_image(self, slot: int) -> None:
        wmap = self._logo_slot_widgets.get(slot)
        if wmap:
            st = self.logo_slot_state.setdefault(slot, {"mode": "keep", "path": "", "fit": "contain"})
            st["mode"] = "keep"
            st["path"] = ""
            self._logo_syncing = True
            try:
                wmap["mode_var"].set(self._mode_display("keep"))
                wmap["path_var"].set("")
            finally:
                self._logo_syncing = False
            self._update_logo_slot_preview(slot)
            self._propagate_logo_slot(slot)

    def _update_logo_slot_preview(self, slot: int) -> None:
        wmap = self._logo_slot_widgets.get(slot)
        st = self.logo_slot_state.get(slot)
        if not wmap or not st or not wmap["new_lbl"].winfo_exists():
            return
        w, h = wmap["w"], wmap["h"]
        mode = st["mode"]
        new_lbl: tk.Label = wmap["new_lbl"]

        rows: list[list[int]] | None = None
        if mode == "keep":
            rows = self.logo_orig_rows.get(slot)
        elif mode == "black":
            rows = logo_rows_solid((0, 0, 0), w, h)
        elif mode == "image":
            img_path = st["path"].strip()
            if img_path and os.path.isfile(img_path) and HAS_PIL:
                try:
                    rows = logo_rows_from_image(img_path, w, h, fit=st["fit"])
                except Exception:
                    rows = None

        if rows:
            ph = _make_preview_photo_from_rows(rows, PREVIEW_W, PREVIEW_H)
            if ph is not None:
                self._logo_new_photos[slot] = ph
                new_lbl.configure(image=ph, text="")
                return
        self._logo_new_photos.pop(slot, None)
        new_lbl.configure(image="", text="-")

    def _on_export_logo_pngs(self) -> None:
        if not HAS_PIL:
            messagebox.showwarning(self.tr.t("warning_title"), self.tr.t("cli_missing_pil"), parent=self.root)
            return
        if not self.logo_recs:
            messagebox.showinfo(self.tr.t("info_title"), self.tr.t("logo_unsupported_state"), parent=self.root)
            return
        out_dir = filedialog.askdirectory(parent=self.root, title=self.tr.t("choose_out_dir"))
        if not out_dir:
            return
        saved = 0
        try:
            for rec in self.logo_recs:
                slot = int(rec["slot"])
                rows = self.logo_orig_rows.get(slot)
                if not rows:
                    continue
                out_file = os.path.join(out_dir, f"logo_slot{slot}_{rec['width']}x{rec['height']}.png")
                logo_save_png(rows, out_file)
                self._log(f"[LOGO] Exported {out_file}")
                saved += 1
        except Exception as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return
        messagebox.showinfo(
            self.tr.t("info_title"),
            self.tr.t("logo_export_done", count=saved, path=out_dir),
            parent=self.root,
        )

    # ------------------------------------------------------------------
    # Tab 5: Languages & T9
    # ------------------------------------------------------------------
    def _refresh_lang_t9_tab(self) -> None:
        if hasattr(self, "lang_tree") and self.lang_tree.winfo_exists():
            for iid in self.lang_tree.get_children():
                self.lang_tree.delete(iid)
            for item in self.lang_list:
                self.lang_tree.insert(
                    "",
                    "end",
                    values=(item["slot"], f"0x{item['id']:04X}", item["name"] or "(empty)"),
                )

        if hasattr(self, "t9_tree") and self.t9_tree.winfo_exists():
            for iid in self.t9_tree.get_children():
                self.t9_tree.delete(iid)
            for blk in self.t9_dst_list:
                lang_name = self.tr.t(f"t9_{blk['lang_code']}")
                d_sz = f"{blk['data_len']:,}" if blk["data_len"] is not None else "?"
                c_sz = f"{blk['slot_len']:,}" if blk["slot_len"] is not None else "?"
                km = (blk.get("keymap") or "")[:45]
                self.t9_tree.insert(
                    "",
                    "end",
                    values=(blk["index"], f"0x{blk['id']:02X}", lang_name, d_sz, c_sz, km),
                )

        self._refresh_t9_combos()
        self._refresh_lang_validation()

    def _parse_and_validate_lang_renames(self) -> tuple[bool, list[tuple[int, str]], str]:
        raw = self.lang_rename_var.get().strip()
        if not raw:
            return True, [], ""
        parsed: list[tuple[int, str]] = []
        for token in raw.split(","):
            tok = token.strip()
            if not tok:
                continue
            if ":" not in tok:
                return False, [], "slot:Name"
            slot_s, name = tok.split(":", 1)
            try:
                slot = int(slot_s.strip())
            except ValueError:
                return False, [], f"slot={slot_s!r}"
            if self.lang_list and not (0 <= slot < len(self.lang_list)):
                return False, [], f"slot {slot} out of 0..{len(self.lang_list) - 1}"
            if not name.isascii():
                return False, [], "ASCII only"
            if "\x00" in name:
                return False, [], "NUL byte"
            if len(name.encode("ascii")) > 19:
                return False, [], f"{len(name)} > 19"
            parsed.append((slot, name))
        return True, parsed, ""

    def _refresh_lang_validation(self) -> None:
        if not hasattr(self, "lang_valid_lbl") or not self.lang_valid_lbl.winfo_exists():
            return
        raw = self.lang_rename_var.get().strip()
        if not raw:
            self._set_badge(self.lang_valid_lbl, self.tr.t("none_label"), "neutral")
            return
        ok, parsed, err = self._parse_and_validate_lang_renames()
        if ok:
            self._set_badge(self.lang_valid_lbl, self.tr.t("lang_rename_ok", count=len(parsed)), "ok")
        else:
            self._set_badge(self.lang_valid_lbl, self.tr.t("lang_rename_err", detail=err), "err")

    def _on_browse_custom_mmi(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("custom_mmi_lbl"),
            filetypes=[("MMIRes binary", "*.bin"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except OSError as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return
        if len(blob) < 4 or blob[:4] != b"sres":
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("invalid_mmi_file"), parent=self.root)
            return
        self.custom_mmi_path_var.set(path)
        self.custom_mmi_bytes = blob
        self._log(f"[MMI] Loaded custom MMIRes: {os.path.basename(path)} ({len(blob):,} B)")
        self._refresh_mmi_derived_views()

    def _on_clear_custom_mmi(self) -> None:
        self.custom_mmi_path_var.set("")
        self.custom_mmi_bytes = None
        self._refresh_mmi_derived_views()

    def _on_browse_t9_source(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("t9_src_lbl"),
            filetypes=[("PAC or MMIRes", "*.pac;*.bin"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            if raw[:4] == b"sres":
                mmi = raw
            elif len(raw) >= 0x84C and int.from_bytes(raw[0x844:0x848], "little") == PAC_MAGIC:
                src_pac = Pac(raw, strict_crc=False)
                if src_pac.has_erase_du():
                    messagebox.showerror(self.tr.t("error_title"), self.tr.t("erase_du_blocked"), parent=self.root)
                    return
                entry = src_pac.entry("MMIRes")
                if entry is None or not entry["size"]:
                    raise PacError("Source PAC has no MMIRes partition")
                mmi = src_pac.payload(entry)
            else:
                messagebox.showerror(self.tr.t("error_title"), self.tr.t("invalid_mmi_file"), parent=self.root)
                return
        except Exception as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return

        self.t9_src_path_var.set(path)
        self.t9_src_mmi_bytes = mmi
        self.t9_src_list = t9_blocks(mmi)
        self.t9_src_idx = 0 if self.t9_src_list else None
        self._log(f"[T9] Loaded source ({len(self.t9_src_list)} dicts): {os.path.basename(path)}")
        self._refresh_t9_combos()

    def _on_clear_t9_source(self) -> None:
        self.t9_src_path_var.set("")
        self.t9_src_mmi_bytes = None
        self.t9_src_list = []
        self.t9_src_idx = None
        self._refresh_t9_combos()

    def _format_t9_slot_item(self, blk: dict[str, Any], is_target: bool) -> str:
        lang_name = self.tr.t(f"t9_{blk['lang_code']}")
        sz = blk["slot_len"] if is_target else blk["data_len"]
        sz_s = f"{sz:,} B" if sz is not None else "? B"
        return f"#{blk['index']} [0x{blk['id']:02X}] {lang_name} ({sz_s})"

    def _refresh_t9_combos(self) -> None:
        if not hasattr(self, "t9_dst_combo") or not self.t9_dst_combo.winfo_exists():
            return

        dst_vals = [self._format_t9_slot_item(b, True) for b in self.t9_dst_list]
        self.t9_dst_combo.configure(values=dst_vals)
        if dst_vals:
            if self.t9_dst_idx is None or not (0 <= self.t9_dst_idx < len(dst_vals)):
                self.t9_dst_idx = 0
            self.t9_dst_combo.current(self.t9_dst_idx)
        else:
            self.t9_dst_idx = None
            self.t9_dst_combo.set("")

        src_vals = [self._format_t9_slot_item(b, False) for b in self.t9_src_list]
        self.t9_src_combo.configure(values=src_vals)
        if src_vals:
            if self.t9_src_idx is None or not (0 <= self.t9_src_idx < len(src_vals)):
                self.t9_src_idx = 0
            self.t9_src_combo.current(self.t9_src_idx)
        else:
            self.t9_src_idx = None
            self.t9_src_combo.set("")

        self._refresh_t9_fit_label()

    def _on_t9_combo_changed(self) -> None:
        di = self.t9_dst_combo.current()
        si = self.t9_src_combo.current()
        self.t9_dst_idx = di if di >= 0 else None
        self.t9_src_idx = si if si >= 0 else None
        self._refresh_t9_fit_label()

    def _refresh_t9_fit_label(self) -> None:
        if not hasattr(self, "t9_fit_lbl") or not self.t9_fit_lbl.winfo_exists():
            return
        if (
            self.t9_dst_idx is None
            or self.t9_src_idx is None
            or not (0 <= self.t9_dst_idx < len(self.t9_dst_list))
            or not (0 <= self.t9_src_idx < len(self.t9_src_list))
        ):
            self._set_badge(self.t9_fit_lbl, "-", "neutral")
            return
        d = self.t9_dst_list[self.t9_dst_idx]
        s = self.t9_src_list[self.t9_src_idx]
        s_len = s.get("data_len")
        d_cap = d.get("slot_len")
        if s_len is None or d_cap is None:
            self._set_badge(self.t9_fit_lbl, "?", "warn")
            return
        if s_len <= d_cap:
            self._set_badge(
                self.t9_fit_lbl,
                self.tr.t("t9_preview_fit_ok", src_size=f"{s_len:,}", dst_size=f"{d_cap:,}", pad=f"{d_cap - s_len:,}"),
                "ok",
            )
        else:
            self._set_badge(
                self.t9_fit_lbl,
                self.tr.t("t9_preview_fit_fail", src_size=f"{s_len:,}", dst_size=f"{d_cap:,}"),
                "err",
            )

    # ------------------------------------------------------------------
    # Tab 6: Phone Tools Helpers & Actions
    # ------------------------------------------------------------------
    def _populate_nv_size_combo(self) -> None:
        if not hasattr(self, "nv_size_combo") or not self.nv_size_combo.winfo_exists():
            return
        auto_lbl = self.tr.t("nv_size_auto")
        choices = [auto_lbl, *NV_SIZE_PRESETS]
        self.nv_size_combo.configure(values=choices)
        cur = self.nv_size_choice_var.get()
        if cur == "auto" or cur not in NV_SIZE_PRESETS:
            self.nv_size_combo.current(0)
        else:
            self.nv_size_combo.current(choices.index(cur))

    def _on_nv_size_selected(self) -> None:
        idx = self.nv_size_combo.current()
        if idx <= 0:
            self.nv_size_choice_var.set("auto")
        else:
            self.nv_size_choice_var.set(NV_SIZE_PRESETS[idx - 1])

    def _resolve_nv_size(self) -> int:
        choice = self.nv_size_choice_var.get()
        if choice == "auto":
            if self.orig_nv_bytes:
                return len(self.orig_nv_bytes)
            return bsl_transport.DEFAULT_NV_SIZE
        return int(choice)

    def _on_fdl_mode_changed(self) -> None:
        self._update_fdl_controls_state()
        self._refresh_dashboard()

    def _update_fdl_controls_state(self) -> None:
        if not hasattr(self, "fdl1_entry") or not self.fdl1_entry.winfo_exists():
            return
        state = "normal" if self.fdl_mode_var.get() == "custom" else "disabled"
        self.fdl1_entry.configure(state=state)
        self.fdl2_entry.configure(state=state)
        self.fdl1_btn.configure(state=state)
        self.fdl2_btn.configure(state=state)

    def _on_browse_fdl1(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("fdl1_lbl"),
            filetypes=[("FDL1 binary", "*.bin"), ("All files", "*.*")],
        )
        if path:
            self.fdl1_path_var.set(path)

    def _on_browse_fdl2(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("fdl2_lbl"),
            filetypes=[("FDL2 binary", "*.bin"), ("All files", "*.*")],
        )
        if path:
            self.fdl2_path_var.set(path)

    def _on_browse_out_folder(self) -> None:
        path = filedialog.askdirectory(parent=self.root, title=self.tr.t("out_folder_lbl"))
        if path:
            self.out_folder_var.set(path)

    def _on_browse_resume_dir(self) -> None:
        path = filedialog.askdirectory(parent=self.root, title=self.tr.t("resume_dir_lbl"))
        if path:
            self.extract_resume_var.set(path)

    def _on_browse_restore_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("restore_file_lbl"),
            filetypes=[("NV Backup binary", "*.bin"), ("All files", "*.*")],
        )
        if path:
            self.restore_file_var.set(path)

    def _refresh_luhn_indicators(self) -> None:
        for var, lbl_attr in ((self.imei1_var, "luhn1_lbl"), (self.imei2_var, "luhn2_lbl")):
            lbl = getattr(self, lbl_attr, None)
            if lbl is None or not lbl.winfo_exists():
                continue
            val = var.get().strip()
            if not val:
                self._set_badge(lbl, "-", "neutral")
            elif imei_luhn_ok(val):
                self._set_badge(lbl, self.tr.t("luhn_valid"), "ok")
            else:
                self._set_badge(lbl, self.tr.t("luhn_invalid"), "err")

    def _preflight_phone_op(self) -> tuple[bytes | str, bytes | str, bytes | None, str, int] | None:
        if getattr(bsl_transport, "serial", None) is None:
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("cli_missing_serial"), parent=self.root)
            return None

        if self.fdl_mode_var.get() == "pac":
            f1 = self.boot_profile.get("fdl1")
            f2 = self.boot_profile.get("fdl2")
            xml_b = self.boot_profile.get("xml")
            if not f1 or not f2:
                messagebox.showerror(self.tr.t("error_title"), self.tr.t("status_fdl_missing"), parent=self.root)
                return None
            fdl1: bytes | str = f1
            fdl2: bytes | str = f2
        else:
            p1 = self.fdl1_path_var.get().strip()
            p2 = self.fdl2_path_var.get().strip()
            if not (p1 and p2 and os.path.isfile(p1) and os.path.isfile(p2)):
                messagebox.showerror(self.tr.t("error_title"), self.tr.t("status_fdl_missing"), parent=self.root)
                return None
            fdl1 = p1
            fdl2 = p2
            xml_b = None

        out_dir = self.out_folder_var.get().strip() or os.path.abspath("backups")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return None

        return fdl1, fdl2, xml_b, out_dir, self._resolve_nv_size()

    def _on_cancel_phone_op(self) -> None:
        if self._is_busy:
            self.cancel_event.set()
            self._log("[CANCEL] Cancellation requested by user...")

    def _on_phone_backup(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, _xml, out_dir, nv_size = pre
        self._start_worker(
            self.tr.t("btn_backup"),
            lambda: phone_ops.op_backup(
                fdl1,
                fdl2,
                out_dir,
                nv_size=nv_size,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    def _on_phone_diagnose(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, _xml, out_dir, nv_size = pre
        self._start_worker(
            self.tr.t("btn_diagnose"),
            lambda: phone_ops.op_diagnose(
                fdl1,
                fdl2,
                out_dir,
                reference_dirs=[out_dir],
                nv_size=nv_size,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    def _on_phone_extract(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, xml_b, out_dir, nv_size = pre
        full_dump = self.extract_full_var.get()
        resume_dir = self.extract_resume_var.get().strip() or None
        if resume_dir and not os.path.isdir(resume_dir):
            messagebox.showerror(self.tr.t("error_title"), f"Invalid resume folder: {resume_dir}", parent=self.root)
            return
        self._start_worker(
            self.tr.t("btn_extract"),
            lambda: phone_ops.op_extract_rom(
                fdl1,
                fdl2,
                out_dir,
                full_dump=full_dump,
                resume_dir=resume_dir,
                xml_bytes=xml_b,
                nv_size=nv_size,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    def _on_phone_restore(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, _xml, out_dir, nv_size = pre
        ref_path = self.restore_file_var.get().strip()
        if not ref_path or not os.path.isfile(ref_path):
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("restore_file_lbl"), parent=self.root)
            return
        try:
            with open(ref_path, "rb") as fh:
                head = fh.read(4)
            if is_run_nv(head):
                raise ValueError("Selected file is a RunNV journal (VNTS), not FixNV")
        except Exception as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return

        mode = self.restore_mode_var.get()
        dry_run = self.dry_run_var.get()
        erase_run = self.erase_run_var.get()
        erase_user = self.erase_user_var.get()

        yn = lambda b: self.tr.t("yes_label") if b else self.tr.t("no_label")
        msg = self.tr.t(
            "confirm_restore_msg",
            mode=mode,
            dry_run=yn(dry_run),
            erase_run=yn(erase_run),
            erase_user=yn(erase_user),
        )
        if not messagebox.askyesno(self.tr.t("confirm_title"), msg, parent=self.root):
            return

        self._start_worker(
            self.tr.t("btn_restore"),
            lambda: phone_ops.op_restore_nv(
                fdl1,
                fdl2,
                ref_path,
                mode=mode,
                out_dir=out_dir,
                erase_run=erase_run,
                erase_user=erase_user,
                dry_run=dry_run,
                nv_size=nv_size,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    def _on_phone_reset_nv(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, _xml, _out_dir, _nv_size = pre
        erase_run = self.reset_run_var.get()
        erase_user = self.reset_user_var.get()
        if not erase_run and not erase_user:
            messagebox.showwarning(self.tr.t("warning_title"), "Select RunNV and/or UserNV", parent=self.root)
            return

        yn = lambda b: self.tr.t("yes_label") if b else self.tr.t("no_label")
        if not messagebox.askyesno(
            self.tr.t("confirm_title"),
            self.tr.t("confirm_reset_nv_msg", erase_run=yn(erase_run), erase_user=yn(erase_user)),
            parent=self.root,
        ):
            return

        self._start_worker(
            self.tr.t("btn_reset_nv"),
            lambda: phone_ops.op_reset_nv_cache(
                fdl1,
                fdl2,
                erase_run=erase_run,
                erase_user=erase_user,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    def _on_phone_imei(self) -> None:
        pre = self._preflight_phone_op()
        if not pre:
            return
        fdl1, fdl2, _xml, out_dir, nv_size = pre
        im1 = self.imei1_var.get().strip()
        im2 = self.imei2_var.get().strip()
        if not (imei_luhn_ok(im1) and imei_luhn_ok(im2) and im1 != im2):
            messagebox.showerror(
                self.tr.t("error_title"),
                f"{self.tr.t('luhn_invalid')} ({im1!r}, {im2!r})",
                parent=self.root,
            )
            return

        dry_run = self.dry_run_var.get()
        erase_run = self.erase_run_var.get()
        erase_user = self.erase_user_var.get()
        yn = lambda b: self.tr.t("yes_label") if b else self.tr.t("no_label")
        if not messagebox.askyesno(
            self.tr.t("confirm_title"),
            self.tr.t("confirm_imei_msg", imei1=im1, imei2=im2, dry_run=yn(dry_run)),
            parent=self.root,
        ):
            return

        self._start_worker(
            self.tr.t("btn_imei"),
            lambda: phone_ops.op_recover_imei(
                fdl1,
                fdl2,
                im1,
                im2,
                out_dir=out_dir,
                erase_run=erase_run,
                erase_user=erase_user,
                dry_run=dry_run,
                nv_size=nv_size,
                log_cb=self._worker_log,
                prog_cb=self._worker_progress,
                cancel_event=self.cancel_event,
            ),
            cancellable=True,
        )

    # ------------------------------------------------------------------
    # Tab 1 Actions (Unpack, Verify Two PACs, Pack Extracted, Check DHTB)
    # ------------------------------------------------------------------
    def _on_unpack_pac(self) -> None:
        if self.pac is None:
            messagebox.showinfo(self.tr.t("info_title"), self.tr.t("no_pac_loaded"), parent=self.root)
            return
        out_dir = filedialog.askdirectory(parent=self.root, title=self.tr.t("choose_out_dir"))
        if not out_dir:
            return
        pac_ref = self.pac

        def _job() -> dict[str, Any]:
            files = pac_ref.unpack(out_dir)
            self._worker_log(f"[UNPACK] {len(files)} partition(s) extracted to {out_dir}")
            return {"count": len(files), "path": out_dir}

        self._start_worker(self.tr.t("btn_unpack_pac"), _job, notify_unpack=True)

    def _on_verify_two_pacs(self) -> None:
        if self.pac is not None:
            path_a = self.pac_path
        else:
            path_a = filedialog.askopenfilename(
                parent=self.root,
                title=self.tr.t("choose_template_pac"),
                filetypes=[("PAC", "*.pac"), ("All files", "*.*")],
            )
            if not path_a:
                return
        path_b = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("choose_pac_compare"),
            filetypes=[("PAC", "*.pac"), ("All files", "*.*")],
        )
        if not path_b:
            return

        def _job() -> dict[str, Any]:
            pa = Pac(path_a, strict_crc=False)
            pb = Pac(path_b, strict_crc=False)
            ma = pa.sha256_map()
            mb = pb.sha256_map()
            all_idxs = sorted(set(ma) | set(mb))
            protected_diffs: list[str] = []
            mutable_diffs: list[str] = []
            protected_checked = 0
            for idx in all_idxs:
                va = ma.get(idx)
                vb = mb.get(idx)
                is_mut = idx < len(pa.entries) and is_mutable_entry(pa.entries[idx])
                if va != vb:
                    fid = (va or vb or ("?", "?", ""))[0]
                    tag = "MUTABLE" if is_mut else "PROTECTED"
                    self._worker_log(
                        f"[VERIFY {tag} DIFF] #{idx} ({fid}): "
                        f"{va[2][:12] if va else '-'} vs {vb[2][:12] if vb else '-'}"
                    )
                    if is_mut:
                        mutable_diffs.append(f"#{idx} {fid}")
                    else:
                        protected_diffs.append(f"#{idx} {fid}")
                elif not is_mut:
                    protected_checked += 1
            self._worker_log(
                f"[VERIFY] CRC_A={pa.crc_ok()} | CRC_B={pb.crc_ok()} | "
                f"mutable_diffs={mutable_diffs} | protected_diffs={protected_diffs}"
            )
            return {
                "diffs": protected_diffs,
                "mutable_diffs": mutable_diffs,
                "protected_checked": protected_checked,
            }

        self._start_worker(self.tr.t("btn_verify_pac"), _job, notify_verify=True)

    def _on_pack_extracted(self) -> None:
        tpl_path = ""
        if self.pac is not None and self.pac_path:
            if messagebox.askyesno(
                self.tr.t("confirm_title"),
                self.tr.t("use_loaded_template_q", path=self.pac_path),
                parent=self.root,
            ):
                tpl_path = self.pac_path
        if not tpl_path:
            tpl_path = filedialog.askopenfilename(
                parent=self.root,
                title=self.tr.t("choose_template_pac"),
                filetypes=[("PAC", "*.pac"), ("All files", "*.*")],
            )
            if not tpl_path:
                return

        try:
            if Pac(tpl_path, strict_crc=False).has_erase_du():
                messagebox.showerror(self.tr.t("error_title"), self.tr.t("erase_du_blocked"), parent=self.root)
                return
        except Exception as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return

        part_dir = filedialog.askdirectory(parent=self.root, title=self.tr.t("choose_extracted_dir"))
        if not part_dir:
            return

        out_path = filedialog.asksaveasfilename(
            parent=self.root,
            title=self.tr.t("btn_pack_extracted"),
            defaultextension=".pac",
            filetypes=[("PAC", "*.pac"), ("All files", "*.*")],
        )
        if not out_path:
            return
        if os.path.normcase(os.path.abspath(out_path)) == os.path.normcase(os.path.abspath(tpl_path)):
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("overwrite_src_err"), parent=self.root)
            return

        def _job() -> dict[str, Any]:
            res = build_pac_from_extracted(tpl_path, part_dir, out_path)
            self._worker_log(
                f"[PACK] Built {out_path} ({res['total_size']:,} B, replaced={len(res['replaced'])})"
            )
            return res

        self._start_worker(self.tr.t("btn_pack_extracted"), _job, notify_pack=True)

    def _on_check_dhtb(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title=self.tr.t("choose_dhtb_file"),
            filetypes=[("Binary", "*.bin;*.img;*"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            info = dhtb_verify(path)
        except Exception as exc:
            messagebox.showerror(self.tr.t("error_title"), str(exc), parent=self.root)
            return
        msg = (
            f"File: {os.path.basename(path)}\n"
            f"has_dhtb: {info['has_dhtb']}\n"
            f"valid: {info['valid']}\n"
            f"declared_size: {info['declared_size']:,}\n"
            f"actual_size: {info['actual_size']:,}\n"
            f"detail: {info['detail']}"
        )
        self._log(f"[DHTB] {os.path.basename(path)} -> valid={info['valid']} ({info['detail']})")
        messagebox.showinfo(self.tr.t("info_title"), msg, parent=self.root)

    # ------------------------------------------------------------------
    # Build Custom .PAC Flow
    # ------------------------------------------------------------------
    def _on_build_pac_clicked(self) -> None:
        if self._is_busy:
            return
        if self.pac is None:
            messagebox.showinfo(self.tr.t("info_title"), self.tr.t("no_pac_loaded"), parent=self.root)
            return
        if not all(self.pac.crc_ok()):
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("status_crc_bad"), parent=self.root)
            return

        # Menu validation
        ordered_menu = [x for x in self.menu_order if x in self.menu_selected]
        if self.orig_menu_info and len(ordered_menu) > self.orig_menu_info["max_slots"]:
            messagebox.showerror(
                self.tr.t("error_title"),
                self.tr.t("menu_limit_warn", max=self.orig_menu_info["max_slots"]),
                parent=self.root,
            )
            return

        stock_set = set(self.orig_menu_ids)
        unverified_added = [
            x
            for x in ordered_menu
            if x not in stock_set and (x not in APP_BY_ID or not APP_BY_ID[x].get("verified", False))
        ]
        allow_unv = self.allow_unverified_var.get()
        if unverified_added and not allow_unv:
            ids_str = ", ".join(f"0x{x:02X}" for x in unverified_added)
            messagebox.showerror(
                self.tr.t("error_title"),
                self.tr.t("unverified_blocked_msg", ids=ids_str),
                parent=self.root,
            )
            return

        # Language rename validation
        ok_ren, parsed_renames, ren_err = self._parse_and_validate_lang_renames()
        if not ok_ren:
            messagebox.showerror(
                self.tr.t("error_title"),
                self.tr.t("lang_rename_err", detail=ren_err),
                parent=self.root,
            )
            return

        # T9 swap preparation & fit validation
        t9_swaps: list[tuple[bytes, int, int, bool]] = []
        t9_summary_str = ""
        if self.t9_src_mmi_bytes is not None and self.t9_dst_idx is not None and self.t9_src_idx is not None:
            d_blk = self.t9_dst_list[self.t9_dst_idx]
            s_blk = self.t9_src_list[self.t9_src_idx]
            if (s_blk.get("data_len") or 0) > (d_blk.get("slot_len") or 0):
                messagebox.showerror(
                    self.tr.t("error_title"),
                    self.tr.t(
                        "t9_preview_fit_fail",
                        src_size=s_blk.get("data_len", 0),
                        dst_size=d_blk.get("slot_len", 0),
                    ),
                    parent=self.root,
                )
                return
            t9_swaps.append(
                (self.t9_src_mmi_bytes, self.t9_dst_idx, self.t9_src_idx, self.t9_keep_id_var.get())
            )
            t9_summary_str = f"T9 #{self.t9_src_idx} -> #{self.t9_dst_idx}"

        # Boot logo spec validation
        logo_spec: dict[int, dict[str, Any]] = {}
        logo_summary_parts: list[str] = []
        for rec in self.logo_recs:
            slot = int(rec["slot"])
            st = self.logo_slot_state.get(slot, {"mode": "keep", "path": "", "fit": "contain"})
            mode = st["mode"]
            if mode == "keep":
                continue
            if mode == "black":
                logo_spec[slot] = {"mode": "black"}
                logo_summary_parts.append(f"#{slot}:black")
            elif mode == "image":
                if not HAS_PIL:
                    messagebox.showerror(self.tr.t("error_title"), self.tr.t("cli_missing_pil"), parent=self.root)
                    return
                img_p = st["path"].strip()
                if not img_p or not os.path.isfile(img_p):
                    messagebox.showerror(
                        self.tr.t("error_title"),
                        f"Slot {slot}: invalid image path {img_p!r}",
                        parent=self.root,
                    )
                    return
                logo_spec[slot] = {"mode": "image", "path": img_p, "fit": st["fit"]}
                logo_summary_parts.append(f"#{slot}:{os.path.basename(img_p)}({st['fit']})")

        selected_blocks = [k for k in BLOCK_ORDER if self.block_vars[k].get()]
        hide_hmd = self.hide_hmd_logo_var.get()
        custom_mmi = self.custom_mmi_bytes

        # Ask output path and block overwriting source PAC
        src_dir = os.path.dirname(self.pac_path)
        src_stem = os.path.splitext(os.path.basename(self.pac_path))[0]
        out_path = filedialog.asksaveasfilename(
            parent=self.root,
            title=self.tr.t("build_rom_btn"),
            initialdir=src_dir,
            initialfile=f"{src_stem}_custom.pac",
            defaultextension=".pac",
            filetypes=[("PAC firmware", "*.pac"), ("All files", "*.*")],
        )
        if not out_path:
            return
        if os.path.normcase(os.path.abspath(out_path)) == os.path.normcase(os.path.abspath(self.pac_path)):
            messagebox.showerror(self.tr.t("error_title"), self.tr.t("overwrite_src_err"), parent=self.root)
            return

        # Pre-build confirmation summary modal
        none_s = self.tr.t("none_label")
        blocks_str = ", ".join(selected_blocks) if selected_blocks else none_s
        if hide_hmd and not logo_summary_parts:
            logo_summary_parts.append("HMD-hide")
        logos_str = ", ".join(logo_summary_parts) if logo_summary_parts else none_s

        lt9_parts: list[str] = []
        if custom_mmi is not None:
            lt9_parts.append(f"Custom MMIRes ({os.path.basename(self.custom_mmi_path_var.get())})")
        if parsed_renames:
            lt9_parts.append(f"Lang renames: {len(parsed_renames)}")
        if t9_summary_str:
            lt9_parts.append(t9_summary_str)
        lang_t9_str = ", ".join(lt9_parts) if lt9_parts else none_s

        summary = self.tr.t(
            "build_summary_body",
            src=self.pac_path,
            dst=out_path,
            menu_count=len(ordered_menu),
            blocks=blocks_str,
            logos=logos_str,
            lang_t9=lang_t9_str,
            golden_rule=self.tr.t("golden_rule_banner"),
        )
        if not messagebox.askyesno(self.tr.t("build_summary_title"), summary, parent=self.root):
            return

        pac_obj = self.pac

        def _build_job() -> dict[str, Any]:
            def _prog(ratio: float, msg: str = "") -> None:
                self._worker_progress(ratio)
                if msg:
                    self._worker_log(f"[BUILD] {msg}")

            _built, report = build_customized_pac(
                pac_obj,
                menu_ids=ordered_menu,
                blocks=selected_blocks,
                custom_mmi=custom_mmi,
                lang_renames=parsed_renames,
                t9_swaps=t9_swaps,
                logo_spec=logo_spec or None,
                allow_unverified=allow_unv,
                out_path=out_path,
                progress_cb=_prog,
                hide_hmd_logo=hide_hmd,
            )
            for w in report.get("warnings", []):
                self._worker_log(f"[WARN] {w}")
            self._worker_log(
                f"[OK] Saved {out_path} ({report['total_size']:,} B) | "
                f"SHA-256 verified: {report['protected_partitions_verified']} partitions"
            )
            return report

        self._start_worker(self.tr.t("build_rom_btn"), _build_job, notify_build=out_path)

    # ------------------------------------------------------------------
    # Background Worker Thread + Queue Polling + USB Polling
    # ------------------------------------------------------------------
    def _set_busy(self, busy: bool, cancellable: bool = False) -> None:
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        for w in self._busy_disable_widgets:
            try:
                if w.winfo_exists():
                    w.configure(state=state)
            except tk.TclError:
                pass
        if not busy:
            self._update_fdl_controls_state()
            if len(self.logo_recs) <= 1 and hasattr(self, "same_all_chk") and self.same_all_chk.winfo_exists():
                self.same_all_chk.configure(state="disabled")
        if self._cancel_btn is not None and self._cancel_btn.winfo_exists():
            self._cancel_btn.configure(state=("normal" if (busy and cancellable) else "disabled"))

        self.status_var.set(self.tr.t("working") if busy else self.tr.t("ready"))
        if not busy:
            self.progress_var.set(0.0)

    def _start_worker(
        self,
        op_name: str,
        fn: Callable[[], Any],
        *,
        cancellable: bool = False,
        notify_build: str | None = None,
        notify_unpack: bool = False,
        notify_verify: bool = False,
        notify_pack: bool = False,
    ) -> None:
        if self._is_busy:
            return
        self.cancel_event.clear()
        self.progress_var.set(0.0)
        self._set_busy(True, cancellable=cancellable)
        self._log(f"=== {op_name} ===")

        def _runner() -> None:
            try:
                res = fn()
                self._msg_queue.put(
                    ("done", op_name, res, notify_build, notify_unpack, notify_verify, notify_pack)
                )
            except bsl_transport.BslCancelled as exc:
                self._msg_queue.put(("error", op_name, str(exc), True))
            except Exception as exc:
                self._msg_queue.put(("error", op_name, str(exc), False))

        threading.Thread(target=_runner, daemon=True).start()

    def _worker_log(self, text: str) -> None:
        self._msg_queue.put(("log", str(text)))

    def _worker_progress(self, ratio: float) -> None:
        self._msg_queue.put(("progress", max(0.0, min(1.0, float(ratio))) * 100.0))

    def _poll_queue(self) -> None:
        if not self._alive:
            return
        try:
            while True:
                item = self._msg_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "progress":
                    self.progress_var.set(item[1])
                elif kind == "done":
                    _k, op_name, res, notify_build, notify_unpack, notify_verify, notify_pack = item
                    self.progress_var.set(100.0)
                    self._set_busy(False)
                    self._handle_worker_done(
                        op_name, res, notify_build, notify_unpack, notify_verify, notify_pack
                    )
                elif kind == "error":
                    _k, op_name, err_msg, is_cancelled = item
                    self._set_busy(False)
                    if is_cancelled:
                        self._log(f"[CANCELLED] {op_name}: {err_msg}")
                        messagebox.showinfo(
                            self.tr.t("info_title"),
                            self.tr.t("op_cancelled_msg", op=op_name),
                            parent=self.root,
                        )
                    else:
                        self._log(f"[ERR] {op_name}: {err_msg}")
                        messagebox.showerror(self.tr.t("error_title"), err_msg, parent=self.root)
        except queue.Empty:
            pass
        if self._alive:
            self.root.after(50, self._poll_queue)

    def _handle_worker_done(
        self,
        op_name: str,
        res: Any,
        notify_build: str | None,
        notify_unpack: bool,
        notify_verify: bool,
        notify_pack: bool,
    ) -> None:
        if notify_build:
            messagebox.showinfo(
                self.tr.t("info_title"),
                self.tr.t("build_success_msg", path=notify_build),
                parent=self.root,
            )
            return
        if notify_unpack and isinstance(res, dict):
            messagebox.showinfo(
                self.tr.t("info_title"),
                self.tr.t("unpack_done_msg", count=res["count"], path=res["path"]),
                parent=self.root,
            )
            return
        if notify_verify and isinstance(res, dict):
            diffs = res.get("diffs", [])
            if not diffs:
                messagebox.showinfo(
                    self.tr.t("info_title"),
                    self.tr.t("verify_match_msg", count=res.get("protected_checked", 0)),
                    parent=self.root,
                )
            else:
                messagebox.showwarning(
                    self.tr.t("warning_title"),
                    self.tr.t("verify_diff_msg", count=len(diffs), details="\n".join(diffs)),
                    parent=self.root,
                )
            return
        if notify_pack and isinstance(res, dict):
            messagebox.showinfo(
                self.tr.t("info_title"),
                self.tr.t(
                    "pack_done_msg",
                    path=res["out_path"],
                    replaced=len(res.get("replaced", [])),
                    unchanged=res.get("unchanged_count", 0),
                ),
                parent=self.root,
            )
            return

        if isinstance(res, dict):
            if "nv_path" in res:
                self._log(f"[SUMMARY] NV={res.get('nv_path')} | SHA256={str(res.get('nv_sha256', ''))[:16]}...")
            elif "snapshot_path" in res:
                self._log(
                    f"[SUMMARY] Fingerprint={str(res.get('cal_fingerprint', ''))[:16]}... "
                    f"({res.get('cal_blocks', 0)} blocks) | Matches={len(res.get('cal_matches', []))}"
                )
            elif "manifest_path" in res:
                self._log(
                    f"[SUMMARY] Output={res.get('out_dir')} | Partitions={len(res.get('partitions', []))}"
                )
            elif "changed_bytes" in res:
                self._log(f"[SUMMARY] Written={res.get('written')} | ChangedBytes={res.get('changed_bytes')}")
            elif "erase_size" in res:
                self._log(
                    f"[SUMMARY] Erased RunNV={res.get('erased_run')} UserNV={res.get('erased_user')}"
                )

        messagebox.showinfo(
            self.tr.t("info_title"),
            self.tr.t("op_done_msg", op=op_name),
            parent=self.root,
        )

    def _poll_usb_once(self) -> None:
        if not self._alive:
            return
        try:
            ports = bsl_transport.find_sprd_ports()
        except Exception:
            ports = []
        if ports:
            port_str = ", ".join(p["device"] for p in ports if p.get("device"))
            self.usb_port_var.set(port_str)
            self._set_badge(self.badge_usb, self.tr.t("usb_connected", port=port_str), "ok")
        else:
            self.usb_port_var.set("")
            self._set_badge(self.badge_usb, self.tr.t("usb_waiting"), "neutral")

    def _poll_usb(self) -> None:
        if not self._alive:
            return
        self._poll_usb_once()
        if self._alive:
            self.root.after(1500, self._poll_usb)

    # ------------------------------------------------------------------
    # Logging & Lifecycle
    # ------------------------------------------------------------------
    def _log(self, msg: str) -> None:
        self._log_lines.append(msg)
        if len(self._log_lines) > 1500:
            self._log_lines = self._log_lines[-1000:]
        if self.log_text is None or not self.log_text.winfo_exists():
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _restore_log_lines(self) -> None:
        if self.log_text is None or not self.log_text.winfo_exists() or not self._log_lines:
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "\n".join(self._log_lines) + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _copy_log(self) -> None:
        txt = "\n".join(self._log_lines)
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)

    def _clear_log(self) -> None:
        self._log_lines.clear()
        if self.log_text is not None and self.log_text.winfo_exists():
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")

    def _on_close(self) -> None:
        self._alive = False
        self.cancel_event.set()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def launch_gui(initial_pac: str | None = None, lang: str | None = None) -> int:
    """Launch the Nokia 4G ROM Customizer Tkinter GUI and enter the main loop."""
    if sys.platform.startswith("win"):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    root = tk.Tk()
    CustomizerApp(root, initial_pac=initial_pac, lang=lang)
    root.mainloop()
    return 0


__all__ = ["ToolTip", "CustomizerApp", "launch_gui"]

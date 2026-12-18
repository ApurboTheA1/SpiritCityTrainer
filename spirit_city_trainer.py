"""
Spirit City: Lofi Sessions — All-in-One Desktop Trainer
Cozy Dark-Mode UI built on top of ue_engine.SpiritCityEngine.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import shutil
import threading
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from ue_engine import (
    ACT_NAMES,
    LOC_NAMES,
    NOOK_NAMES,
    SOUND_DISPLAY_NAMES,
    TOD_NAMES,
    GameSnapshot,
    SpiritCityEngine,
    SpiritInfo,
    evaluate_spirit_match,
    find_pid,
    format_required_location,
    validate_room_state,
)

APP_NAME = "Spirit City: Lofi Sessions — Trainer"
APP_VERSION = "1.1.0"
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trainer_config.json")

# --- Cozy Lofi Color Palette ---
BG = "#13131f"
CARD = "#1c1c2e"
SURFACE = "#26263d"
ACCENT = "#a78bfa"
ACCENT_HOVER = "#c4b5fd"
GOLD = "#f6c177"
MINT = "#73daca"
ROSE = "#eb6f92"
TEXT = "#e0def4"
MUTED = "#908caa"
BORDER = "#313244"
MATCH_BG = "#1f3a33"

FILTER_VALUES = ("All", "Bedroom", "Kitchen", "Train", "Garden", "Library", "Discovered", "Undiscovered", "Lurable")


# --- Pure Config / Validation Helpers ---
def coerce_number(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    return min(float(hi), max(float(lo), num))


def coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return bool(default)


def coerce_choice(value: Any, choices: Sequence[str], default: str) -> str:
    if isinstance(value, str) and value in choices:
        return value
    return default


def load_json_config(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_config(path: str, data: Dict[str, Any]) -> bool:
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


# --- DPI Helpers ---
def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def apply_dpi_scaling(root: tk.Tk) -> None:
    try:
        user32 = ctypes.WinDLL("user32")
        gdi32 = ctypes.WinDLL("gdi32")
        user32.GetDC.restype = ctypes.c_void_p
        user32.GetDC.argtypes = [ctypes.c_void_p]
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gdi32.GetDeviceCaps.restype = ctypes.c_int
        hdc = user32.GetDC(None)
        dpi = gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
        user32.ReleaseDC(None, hdc)
        if dpi and dpi > 0:
            root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:
        pass


# --- Background Engine Worker ---
JobTuple = Tuple[str, Callable[[], Any], Optional[Callable[[Any], None]], Optional[Callable[[Exception], None]]]
ResultTuple = Tuple[
    str, bool, Any, Optional[Callable[[Any], None]], Optional[Callable[[Exception], None]], Optional[Exception]
]


class EngineWorker:
    """Single background thread that serializes all engine access off the Tk main thread."""

    def __init__(self) -> None:
        self._jobs: "queue.Queue[Optional[JobTuple]]" = queue.Queue()
        self._results: "queue.Queue[ResultTuple]" = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="spirit-engine-worker", daemon=True)
        self._thread.start()

    def submit(
        self,
        label: str,
        fn: Callable[[], Any],
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        self._jobs.put((label, fn, on_done, on_error))

    def drain(self) -> List[ResultTuple]:
        items: List[ResultTuple] = []
        while True:
            try:
                items.append(self._results.get_nowait())
            except queue.Empty:
                break
        return items

    def shutdown_with(self, final_fn: Callable[[], Any], timeout: float = 4.0) -> bool:
        """Drop queued jobs, run *final_fn* on the worker thread, then stop."""
        try:
            while True:
                self._jobs.get_nowait()
        except queue.Empty:
            pass
        self._jobs.put(("shutdown", final_fn, None, None))
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    def _loop(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            label, fn, on_done, on_error = job
            try:
                result = fn()
            except Exception as exc:
                if label == "shutdown":
                    return
                self._results.put((label, False, None, on_done, on_error, exc))
            else:
                if label == "shutdown":
                    return
                self._results.put((label, True, result, on_done, on_error, None))


@dataclass
class _MultiplierChannel:
    """Binds a multiplier toggle, slider, presets, custom input, and engine setter."""

    var_on: tk.BooleanVar
    var_slider: tk.DoubleVar
    var_custom: tk.StringVar
    lbl_big: tk.Label
    push: Callable[[Optional[float]], None]
    value_now: Callable[[], float]


class SpiritCityTrainerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        dpi_scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.root.geometry(f"{int(960 * dpi_scale)}x{int(810 * dpi_scale)}")
        self.root.minsize(int(840 * dpi_scale), int(700 * dpi_scale))
        self.root.configure(bg=BG)

        self.cfg = load_json_config(CONFIG_PATH)
        cfg = self.cfg

        self.engine = SpiritCityEngine()
        self.worker = EngineWorker()

        # Async / lifecycle state
        self._closing = False
        self._attached = False
        self._attach_inflight = False
        self._auto_attach_enabled = coerce_bool(cfg.get("auto_attach"), True)
        self._next_attach_check = 0.0
        self._poll_due = 0.0
        self._poll_inflight = False
        self._suppress_snapshot_vars_until = 0.0
        self._debounce_ids: Dict[str, str] = {}
        self._last_poll_error_at = 0.0
        self._last_auto_attach_error_at = 0.0

        # Cached snapshot / spirit state
        self._last_room: Dict[str, Any] = {}
        self._last_snap: Optional[GameSnapshot] = None
        self._spirits: List[SpiritInfo] = []
        self._spirit_match: Dict[int, Tuple[bool, str]] = {}
        self._spirit_name_map: Dict[int, str] = {}
        self._render_sig: Any = None
        self._all_spirits_cache: List[SpiritInfo] = []
        self._selected_spirit_id: Optional[int] = None
        self._selected_friend_sid: Optional[int] = None

        # Log state
        self._log_lines: Deque[str] = deque(maxlen=2000)
        self._log_window: Optional[tk.Toplevel] = None
        self._log_text: Optional[tk.Text] = None

        # Header & progression variables
        self.var_status = tk.StringVar(value="Waiting to attach...")
        self.var_lvl_badge = tk.StringVar(value="LVL --")
        self.var_xp_text = tk.StringVar(value="XP: -- / --")
        self.var_credits_text = tk.StringVar(value="Spirit Credits: --")
        self.var_spirits_text = tk.StringVar(value="Spirits: -- / --")
        self.var_playtime_text = tk.StringVar(value="Playtime Today: --")
        self.var_xp_telemetry = tk.StringVar(value="Intercepted XP Calls: 0  |  Last Gain: --")

        self.var_free_shop = tk.BooleanVar(value=coerce_bool(cfg.get("free_shop"), False))
        self.var_unlim_daily = tk.BooleanVar(value=coerce_bool(cfg.get("unlimited_daily"), False))

        self.var_grant_xp = tk.StringVar(value="500")
        self.var_grant_xp_use_mult = tk.BooleanVar(value=False)
        self.var_grant_cr = tk.StringVar(value="5000")
        self.var_set_xp = tk.StringVar(value="")
        self.var_set_lvl = tk.StringVar(value="")
        self.var_sync_xp_on_lvl = tk.BooleanVar(value=True)
        self.var_set_cr = tk.StringVar(value="")

        # World / Speed / Pomodoro variables (restored from config)
        init_speed = coerce_number(cfg.get("game_speed"), 1.0, 0.1, 20.0)
        self.var_game_speed = tk.DoubleVar(value=init_speed)
        self.var_speed_label = tk.StringVar(value=f"{init_speed:.2f}x")
        self.var_sync_clock = tk.BooleanVar(value=True)
        self.var_tod_label = tk.StringVar(value="Current: --")
        self.var_train_speed = tk.DoubleVar(value=coerce_number(cfg.get("train_speed"), 1000.0, 0.0, 5000.0))
        self.var_train_shake = tk.DoubleVar(value=coerce_number(cfg.get("train_shake"), 1.0, 0.0, 5.0))
        self.var_pomo_status = tk.StringVar(value="Timer / Pomodoro: --")
        self.var_stopwatch_sec = tk.StringVar(value="3600")
        self.var_muted = tk.BooleanVar(value=False)
        self.var_hide_ui = tk.BooleanVar(value=False)
        self.var_parallax = tk.DoubleVar(value=coerce_number(cfg.get("parallax"), 20.0, 0.0, 100.0))
        self.var_playtime_min = tk.StringVar(value=str(cfg.get("playtime_min", "60")))

        # Spirits variables
        self.var_fast_lure_on = tk.BooleanVar(value=coerce_bool(cfg.get("fast_lure_on"), False))
        self.var_fast_lure_sec = tk.DoubleVar(value=coerce_number(cfg.get("fast_lure_sec"), 0.05, 0.05, 5.0))
        self.var_max_friend_val = tk.StringVar(value=str(cfg.get("max_friend_val", "999")))
        self.var_edit_friend_val = tk.StringVar(value="999")
        self.var_room_state_str = tk.StringVar(value="Current Room: Connecting to game...")
        self.var_spirit_filter = tk.StringVar(value=coerce_choice(cfg.get("filter"), FILTER_VALUES, "All"))
        self.var_search = tk.StringVar(value=str(cfg.get("search", "") or "")[:80])
        self.var_match_count = tk.StringVar(value="Matched now: --")
        self.var_selected_spirit_name = tk.StringVar(value="No Companion Selected (Click a companion in the table)")
        self.var_selected_spirit_clues = tk.StringVar(
            value="Select any spirit companion in the table above to view its exact required room, spot, activity, and audio conditions."
        )
        self.var_selected_spirit_match = tk.StringVar(value="")
        self.lbl_selected_match: Optional[tk.Label] = None

        # Tools & status variables
        self.var_pkgs_label = tk.StringVar(value="Owned Content Packages: --")
        self.var_toast = tk.StringVar(value="Ready.")

        self._setup_styles()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.var_search.trace_add("write", lambda *_: self._schedule_search_render())

        self.root.after(40, self._tick)

    # --- Styling & Reusable Widget Helpers ---
    def _setup_styles(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=SURFACE,
            foreground=MUTED,
            padding=(14, 8),
            font=("Segoe UI", 10, "bold"),
            borderwidth=0,
        )
        style.map("TNotebook.Tab", background=[("selected", CARD)], foreground=[("selected", ACCENT_HOVER)])
        style.configure("TProgressbar", troughcolor=SURFACE, background=MINT, thickness=10, borderwidth=0)
        style.configure(
            "Treeview", background=SURFACE, foreground=TEXT, fieldbackground=SURFACE, rowheight=24, borderwidth=0
        )
        style.configure(
            "Treeview.Heading", background=CARD, foreground=ACCENT_HOVER, font=("Segoe UI", 9, "bold"), borderwidth=0
        )
        style.map("Treeview", background=[("selected", "#3b3b5c")])

    def _card(self, parent: tk.Widget, title: str, accent: str = ACCENT) -> tk.Frame:
        outer = tk.Frame(parent, bg=BORDER, padx=1, pady=1)
        outer.pack(fill="x", padx=12, pady=6)
        inner = tk.Frame(outer, bg=CARD, padx=14, pady=10)
        inner.pack(fill="x")
        tk.Label(inner, text=title, bg=CARD, fg=accent, font=("Segoe UI", 10, "bold"), anchor="w").pack(
            fill="x", pady=(0, 6)
        )
        return inner

    def _collapsible_card(self, parent: tk.Widget, title: str, accent: str = MUTED) -> tk.Frame:
        outer = tk.Frame(parent, bg=BORDER, padx=1, pady=1)
        outer.pack(fill="x", padx=12, pady=6)
        inner = tk.Frame(outer, bg=CARD, padx=14, pady=8)
        inner.pack(fill="x")
        body = tk.Frame(inner, bg=CARD)
        state = {"open": False}

        def toggle() -> None:
            state["open"] = not state["open"]
            btn.configure(text=("▾ " if state["open"] else "▸ ") + title)
            if state["open"]:
                body.pack(fill="x", pady=(8, 0))
            else:
                body.pack_forget()

        btn = tk.Button(
            inner,
            text="▸ " + title,
            command=toggle,
            bg=CARD,
            fg=accent,
            activebackground=CARD,
            activeforeground=accent,
            relief="flat",
            bd=0,
            cursor="hand2",
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        )
        btn.pack(fill="x")
        return body

    def _btn(
        self,
        parent: tk.Widget,
        text: str,
        cmd: Callable[[], None],
        bg: str = SURFACE,
        fg: str = TEXT,
        padx: int = 10,
        pady: int = 4,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg,
            fg=fg,
            activebackground=ACCENT,
            activeforeground="#11111b",
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
            padx=padx,
            pady=pady,
        )

    def _check(
        self,
        parent: tk.Widget,
        text: str,
        var: tk.BooleanVar,
        cmd: Callable[[], None],
        bold: bool = False,
        fg: str = TEXT,
    ) -> tk.Checkbutton:
        font = ("Segoe UI", 9, "bold") if bold else ("Segoe UI", 9)
        return tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            command=cmd,
            bg=CARD,
            fg=fg,
            selectcolor=SURFACE,
            activebackground=CARD,
            activeforeground=TEXT,
            font=font,
        )

    def _entry(
        self,
        parent: tk.Widget,
        var: tk.StringVar,
        width: int = 8,
        on_enter: Optional[Callable[[], None]] = None,
    ) -> tk.Entry:
        ent = tk.Entry(parent, textvariable=var, width=width, bg=SURFACE, fg=TEXT, insertbackground=TEXT, relief="flat")
        if on_enter:
            ent.bind("<Return>", lambda _: on_enter())
        return ent

    def _scale(
        self,
        parent: tk.Widget,
        var: tk.DoubleVar,
        frm: float,
        to: float,
        res: float,
        cmd: Optional[Callable[[str], None]] = None,
        accent: str = ACCENT,
        length: Optional[int] = None,
        showvalue: bool = False,
    ) -> tk.Scale:
        kwargs = dict(
            from_=frm,
            to=to,
            resolution=res,
            orient="horizontal",
            variable=var,
            bg=CARD,
            fg=TEXT,
            troughcolor=SURFACE,
            highlightthickness=0,
            activebackground=accent,
            showvalue=showvalue,
        )
        if cmd is not None:
            kwargs["command"] = cmd
        if length is not None:
            kwargs["length"] = length
        return tk.Scale(parent, **kwargs)

    def _scrollable_tab(self, notebook: ttk.Notebook, title: str) -> tk.Frame:
        container = tk.Frame(notebook, bg=BG)
        notebook.add(container, text=title)
        canvas = tk.Canvas(container, bg=BG, highlightthickness=0)
        vbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        inner.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        def _on_wheel(ev: tk.Event) -> None:
            canvas.yview_scroll(int(-1 * (ev.delta / 120)), "units")

        canvas.bind("<Enter>", lambda _: canvas.bind_all("<MouseWheel>", _on_wheel))
        canvas.bind("<Leave>", lambda _: canvas.unbind_all("<MouseWheel>"))
        return inner

    def _build_multiplier_card(
        self,
        parent: tk.Frame,
        title: str,
        toggle_label: str,
        accent: str,
        default_enabled: bool,
        presets: Sequence[Tuple[float, str]],
        engine_setter: Callable[[bool, float], None],
        telemetry_var: Optional[tk.StringVar] = None,
        initial_enabled: Optional[bool] = None,
        initial_value: float = 1.0,
        short_name: str = "Multiplier",
    ) -> _MultiplierChannel:
        card = self._card(parent, title, accent)
        enabled_init = default_enabled if initial_enabled is None else initial_enabled
        initial_value = max(0.0, float(initial_value))
        var_on = tk.BooleanVar(value=enabled_init)
        var_slider = tk.DoubleVar(value=min(50.0, initial_value))
        var_custom = tk.StringVar(value=f"{initial_value:g}")

        top = tk.Frame(card, bg=CARD)
        top.pack(fill="x", pady=(0, 6))
        lbl_big = tk.Label(top, text=f"{initial_value:.2f}x", bg=CARD, fg=accent, font=("Segoe UI", 15, "bold"))

        def value_now() -> float:
            try:
                val = float(var_custom.get() or var_slider.get())
            except ValueError:
                val = float(var_slider.get())
            return max(0.0, val)

        def push(override: Optional[float] = None) -> None:
            val = override if override is not None else value_now()
            enabled = bool(var_on.get())
            if self._attached:
                self._submit(
                    f"Set {short_name} multiplier",
                    lambda e=engine_setter, on=enabled, v=val: e(on, v),
                )

        def on_slider(_: str = "") -> None:
            val = round(float(var_slider.get()), 2)
            lbl_big.configure(text=f"{val:.2f}x")
            var_custom.set(f"{val:.2f}")
            push(val)

        def set_val(val: float) -> None:
            val = max(0.0, float(val))
            if val <= 50.0:
                var_slider.set(val)
            var_custom.set(f"{val:g}")
            lbl_big.configure(text=f"{val:.2f}x")
            var_on.set(True)
            push(val)

        def apply_custom() -> None:
            try:
                set_val(float(var_custom.get()))
            except ValueError:
                self._toast(f"Invalid {short_name} multiplier number.")

        chk = self._check(top, toggle_label, var_on, lambda: push(), bold=True)
        chk.configure(font=("Segoe UI", 10, "bold"))
        chk.pack(side="left")
        lbl_big.pack(side="right")

        self._scale(card, var_slider, 0.0, 50.0, 0.25, cmd=on_slider, accent=accent).pack(fill="x", pady=(0, 6))

        prow = tk.Frame(card, bg=CARD)
        prow.pack(fill="x", pady=(0, 4 if telemetry_var else 0))
        for val, lbl in presets:
            self._btn(prow, lbl, lambda v=val: set_val(v), padx=8, pady=3).pack(side="left", padx=(0, 4))

        tk.Label(prow, text="Custom:", bg=CARD, fg=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=(10, 4))
        self._entry(prow, var_custom, width=7, on_enter=apply_custom).pack(side="left", padx=(0, 4))
        self._btn(prow, "Apply", apply_custom, bg=accent, fg="#11111b", padx=8, pady=3).pack(side="left")

        if telemetry_var is not None:
            tk.Label(card, textvariable=telemetry_var, bg=CARD, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(
                fill="x", pady=(4, 0)
            )

        return _MultiplierChannel(
            var_on=var_on,
            var_slider=var_slider,
            var_custom=var_custom,
            lbl_big=lbl_big,
            push=push,
            value_now=value_now,
        )

    # --- Build Full UI ---
    def _build_ui(self) -> None:
        hdr = tk.Frame(self.root, bg=CARD, padx=16, pady=12)
        hdr.pack(fill="x")

        top_row = tk.Frame(hdr, bg=CARD)
        top_row.pack(fill="x")
        tk.Label(
            top_row,
            text=f"Spirit City: Lofi Sessions  —  Trainer  v{APP_VERSION}",
            bg=CARD,
            fg=ACCENT_HOVER,
            font=("Segoe UI", 14, "bold"),
        ).pack(side="left")

        btn_box = tk.Frame(top_row, bg=CARD)
        btn_box.pack(side="right")
        self._btn(btn_box, "Log", self._show_log).pack(side="right", padx=(6, 0))
        self._btn(btn_box, "Save Game", self._act_save, bg="#2d3b55", fg=MINT).pack(side="right", padx=(6, 0))
        self._btn(btn_box, "Re-Attach", self.attach_game, bg=ACCENT, fg="#11111b").pack(side="right")

        self.lbl_status = tk.Label(hdr, textvariable=self.var_status, bg=CARD, fg=GOLD, font=("Segoe UI", 9), anchor="w")
        self.lbl_status.pack(fill="x", pady=(4, 8))

        stats_row = tk.Frame(hdr, bg=SURFACE, padx=10, pady=8)
        stats_row.pack(fill="x")
        tk.Label(
            stats_row, textvariable=self.var_lvl_badge, bg=ACCENT, fg="#11111b", font=("Segoe UI", 10, "bold"), padx=8, pady=2
        ).pack(side="left", padx=(0, 10))
        tk.Label(stats_row, textvariable=self.var_xp_text, bg=SURFACE, fg=MINT, font=("Segoe UI", 10, "bold")).pack(
            side="left", padx=(0, 14)
        )
        tk.Label(stats_row, textvariable=self.var_credits_text, bg=SURFACE, fg=GOLD, font=("Segoe UI", 10, "bold")).pack(
            side="left", padx=(0, 14)
        )
        tk.Label(stats_row, textvariable=self.var_spirits_text, bg=SURFACE, fg=TEXT, font=("Segoe UI", 9)).pack(
            side="left", padx=(0, 14)
        )
        tk.Label(stats_row, textvariable=self.var_playtime_text, bg=SURFACE, fg=MUTED, font=("Segoe UI", 9)).pack(
            side="right"
        )

        self.pb_xp = ttk.Progressbar(hdr, mode="determinate", maximum=100)
        self.pb_xp.pack(fill="x", pady=(6, 0))

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=4, pady=4)

        self._build_progression_tab(self._scrollable_tab(nb, "EXP & Progression"))
        self._build_world_tab(self._scrollable_tab(nb, "World, Speed & Timer"))
        self._build_spirits_tab(self._scrollable_tab(nb, "Spirits & Friendship"))
        self._build_tools_tab(self._scrollable_tab(nb, "Unlocks & Tools"))

        foot = tk.Frame(self.root, bg=CARD, padx=14, pady=6)
        foot.pack(fill="x", side="bottom")
        tk.Label(foot, textvariable=self.var_toast, bg=CARD, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x")

    # --- Tab 1: Progression & Multipliers ---
    def _build_progression_tab(self, parent: tk.Frame) -> None:
        cfg = self.cfg
        self.xp_mult = self._build_multiplier_card(
            parent,
            title="EXP Earned Multiplier (All Sources: Minute Ticks, Pomodoro, Todo, Login, Spirits)",
            toggle_label="Enable EXP Multiplier",
            accent=MINT,
            default_enabled=True,
            presets=[(0.0, "0x"), (0.5, "0.5x"), (1.0, "1x"), (2.0, "2x"), (5.0, "5x"), (10.0, "10x"), (25.0, "25x"), (50.0, "50x"), (100.0, "100x")],
            engine_setter=self.engine.set_xp_multiplier,
            telemetry_var=self.var_xp_telemetry,
            initial_enabled=coerce_bool(cfg.get("xp_enabled"), True),
            initial_value=coerce_number(cfg.get("xp_value"), 1.0, 0.0, 1e6),
            short_name="XP",
        )

        self.cr_mult = self._build_multiplier_card(
            parent,
            title="Spirit Credits Earned Multiplier",
            toggle_label="Enable Credits Multiplier",
            accent=GOLD,
            default_enabled=False,
            presets=[(1.0, "1x"), (2.0, "2x"), (5.0, "5x"), (10.0, "10x"), (25.0, "25x"), (50.0, "50x")],
            engine_setter=self.engine.set_credits_multiplier,
            initial_enabled=coerce_bool(cfg.get("cr_enabled"), False),
            initial_value=coerce_number(cfg.get("cr_value"), 1.0, 0.0, 1e6),
            short_name="Credits",
        )

        c_tog = self._card(parent, "Economy & Daily Bonuses")
        self._check(
            c_tog,
            "Free Shop / Zero Cost Purchases  (Wardrobe, Room, Garden, Train, Library & Skins cost 0 Credits)",
            self.var_free_shop,
            self._push_free_shop,
            bold=True,
        ).pack(anchor="w", pady=2)
        self._check(
            c_tog,
            "Unlimited Daily EXP & Credits Bonus  (Keeps +100 EXP & +100 Credits active for every Todo/Pomo)",
            self.var_unlim_daily,
            self._toggle_unlim_daily,
            bold=True,
        ).pack(anchor="w", pady=2)

        c_ed = self._collapsible_card(parent, "Instant Grant & Exact Stat Editors (Advanced)", MUTED)
        row_gxp = tk.Frame(c_ed, bg=CARD)
        row_gxp.pack(fill="x", pady=3)
        tk.Label(row_gxp, text="Grant XP (Native + Level-Up):", bg=CARD, fg=TEXT, width=24, anchor="w").pack(side="left")
        self._entry(row_gxp, self.var_grant_xp, width=10, on_enter=self._act_grant_xp).pack(side="left", padx=(0, 6))
        self._btn(row_gxp, "Grant XP", self._act_grant_xp, bg=MINT, fg="#11111b").pack(side="left", padx=(0, 4))
        for amt in (100, 500, 1000, 5000):
            self._btn(row_gxp, f"+{amt}", lambda a=amt: self._act_grant_xp_amt(a), padx=6, pady=3).pack(
                side="left", padx=(0, 3)
            )
        self._check(row_gxp, "Use Mult", self.var_grant_xp_use_mult, lambda: None, fg=MUTED).pack(side="left", padx=(4, 0))

        row_gcr = tk.Frame(c_ed, bg=CARD)
        row_gcr.pack(fill="x", pady=3)
        tk.Label(row_gcr, text="Grant Spirit Credits (Native):", bg=CARD, fg=TEXT, width=24, anchor="w").pack(side="left")
        self._entry(row_gcr, self.var_grant_cr, width=10, on_enter=self._act_grant_credits).pack(side="left", padx=(0, 6))
        self._btn(row_gcr, "Grant Credits", self._act_grant_credits, bg=GOLD, fg="#11111b").pack(side="left", padx=(0, 4))
        for amt in (500, 5000, 50000, 500000):
            self._btn(row_gcr, f"+{amt:,}", lambda a=amt: self._act_grant_credits_amt(a), padx=6, pady=3).pack(
                side="left", padx=(0, 3)
            )

        tk.Frame(c_ed, bg=BORDER, height=1).pack(fill="x", pady=8)

        row_set = tk.Frame(c_ed, bg=CARD)
        row_set.pack(fill="x", pady=2)
        tk.Label(row_set, text="Set Exact Total XP:", bg=CARD, fg=MUTED).pack(side="left")
        self._entry(row_set, self.var_set_xp, width=9, on_enter=self._act_set_xp).pack(side="left", padx=4)
        self._btn(row_set, "Set XP", self._act_set_xp).pack(side="left", padx=(0, 12))

        tk.Label(row_set, text="Set Level:", bg=CARD, fg=MUTED).pack(side="left")
        self._entry(row_set, self.var_set_lvl, width=6, on_enter=self._act_set_lvl).pack(side="left", padx=4)
        self._btn(row_set, "Set Lvl", self._act_set_lvl).pack(side="left", padx=(0, 6))
        self._check(row_set, "Sync XP", self.var_sync_xp_on_lvl, lambda: None, fg=MUTED).pack(side="left")

        row_set2 = tk.Frame(c_ed, bg=CARD)
        row_set2.pack(fill="x", pady=(6, 0))
        tk.Label(row_set2, text="Set Exact Credits:", bg=CARD, fg=MUTED).pack(side="left")
        self._entry(row_set2, self.var_set_cr, width=10, on_enter=self._act_set_credits).pack(side="left", padx=4)
        self._btn(row_set2, "Set Credits", self._act_set_credits).pack(side="left", padx=(0, 14))
        self._btn(row_set2, "Trigger Level Up (+500 Credits)", self._act_level_up, bg=ACCENT, fg="#11111b").pack(side="right")

    # --- Tab 2: World, Speed & Timer ---
    def _build_world_tab(self, parent: tk.Frame) -> None:
        c_spd = self._card(parent, "Game Speed (WorldSettings TimeDilation)", ACCENT)
        r_spd = tk.Frame(c_spd, bg=CARD)
        r_spd.pack(fill="x")
        tk.Label(r_spd, text="Speed Multiplier (affects animations, luring & world):", bg=CARD, fg=TEXT).pack(side="left")
        tk.Label(r_spd, textvariable=self.var_speed_label, bg=CARD, fg=ACCENT_HOVER, font=("Segoe UI", 13, "bold")).pack(
            side="right"
        )
        self._scale(c_spd, self.var_game_speed, 0.1, 20.0, 0.1, cmd=self._on_speed_slider, accent=ACCENT).pack(
            fill="x", pady=4
        )
        p_spd = tk.Frame(c_spd, bg=CARD)
        p_spd.pack(fill="x")
        for v, lbl in ((0.5, "0.5x Slow"), (1.0, "1.0x Normal"), (2.0, "2x"), (5.0, "5x"), (10.0, "10x"), (20.0, "20x")):
            self._btn(p_spd, lbl, lambda val=v: self._set_speed(val), padx=10, pady=3).pack(side="left", padx=(0, 5))

        c_tod = self._card(parent, "Time of Day & Lighting Override", GOLD)
        r_tod = tk.Frame(c_tod, bg=CARD)
        r_tod.pack(fill="x", pady=(0, 6))
        self._check(
            r_tod,
            "Sync with Real-Life Clock (uncheck to lock custom lighting)",
            self.var_sync_clock,
            self._act_toggle_clock,
        ).pack(side="left")
        tk.Label(r_tod, textvariable=self.var_tod_label, bg=CARD, fg=GOLD, font=("Segoe UI", 9, "bold")).pack(side="right")
        b_tod = tk.Frame(c_tod, bg=CARD)
        b_tod.pack(fill="x")
        for idx, lbl in ((0, "Morning (0)"), (1, "Day (1)"), (2, "Sunset (2)"), (3, "Night (3)")):
            self._btn(b_tod, lbl, lambda s=idx: self._act_set_tod(s), padx=12, pady=4).pack(side="left", padx=(0, 6))

        c_pom = self._card(parent, "Pomodoro, Focus Timer & Stopwatch", MINT)
        tk.Label(c_pom, textvariable=self.var_pomo_status, bg=CARD, fg=TEXT, font=("Segoe UI", 9, "bold"), anchor="w").pack(
            fill="x", pady=(0, 6)
        )
        r_pom = tk.Frame(c_pom, bg=CARD)
        r_pom.pack(fill="x")
        self._btn(
            r_pom, "Complete Active Timer / Pomodoro Segment (1s)", self._act_complete_timer, bg=MINT, fg="#11111b"
        ).pack(side="left", padx=(0, 12))
        tk.Label(r_pom, text="Set Stopwatch (sec):", bg=CARD, fg=MUTED).pack(side="left")
        self._entry(r_pom, self.var_stopwatch_sec, width=8, on_enter=self._act_set_stopwatch).pack(side="left", padx=4)
        self._btn(r_pom, "Set", self._act_set_stopwatch).pack(side="left")

        c_misc = self._collapsible_card(parent, "Train Controls, Audio, Camera & Playtime (Cosmetic)", MUTED)
        r_tr1 = tk.Frame(c_misc, bg=CARD)
        r_tr1.pack(fill="x", pady=2)
        tk.Label(r_tr1, text="Train Speed:", bg=CARD, fg=TEXT, width=18, anchor="w").pack(side="left")
        self._scale(r_tr1, self.var_train_speed, 0, 5000, 50, length=340, showvalue=True).pack(side="left", padx=6)
        self._btn(r_tr1, "Apply Speed", self._act_train_speed).pack(side="left")

        r_tr2 = tk.Frame(c_misc, bg=CARD)
        r_tr2.pack(fill="x", pady=2)
        tk.Label(r_tr2, text="Train Shake Mult:", bg=CARD, fg=TEXT, width=18, anchor="w").pack(side="left")
        self._scale(r_tr2, self.var_train_shake, 0.0, 5.0, 0.1, length=340, showvalue=True).pack(side="left", padx=6)
        self._btn(r_tr2, "Apply Shake", self._act_train_shake).pack(side="left")

        r_m1 = tk.Frame(c_misc, bg=CARD)
        r_m1.pack(fill="x", pady=2)
        self._check(r_m1, "Mute All Audio", self.var_muted, self._act_mute).pack(side="left", padx=(0, 16))
        self._check(r_m1, "Hide In-Game UI", self.var_hide_ui, self._act_hide_ui).pack(side="left", padx=(0, 16))
        tk.Label(r_m1, text="Playtime Today (min):", bg=CARD, fg=MUTED).pack(side="left", padx=(10, 4))
        self._entry(r_m1, self.var_playtime_min, width=6, on_enter=self._act_playtime).pack(side="left", padx=(0, 4))
        self._btn(r_m1, "Set", self._act_playtime).pack(side="left")

        r_m2 = tk.Frame(c_misc, bg=CARD)
        r_m2.pack(fill="x", pady=(6, 0))
        tk.Label(r_m2, text="Camera Parallax Strength:", bg=CARD, fg=TEXT).pack(side="left")
        self._scale(r_m2, self.var_parallax, 0, 100, 1, cmd=self._on_parallax_slider, length=320, showvalue=True).pack(
            side="left", padx=8
        )

    # --- Tab 3: Spirits & Friendship ---
    def _build_spirits_tab(self, parent: tk.Frame) -> None:
        c_lure = self._card(parent, "Live Player Room Setup & Fast Luring", MINT)

        r_room = tk.Frame(c_lure, bg=CARD)
        r_room.pack(fill="x", pady=(0, 6))
        tk.Label(
            r_room,
            textvariable=self.var_room_state_str,
            bg=CARD,
            fg=GOLD,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        self._btn(r_room, "🔄 Refresh", self._refresh_spirits_tree, bg=SURFACE, fg=TEXT).pack(side="right")

        r_l1 = tk.Frame(c_lure, bg=CARD)
        r_l1.pack(fill="x", pady=(0, 6))
        self._check(
            r_l1,
            "Fast Spirit Luring (Ticks rapidly when room conditions match)",
            self.var_fast_lure_on,
            self._push_fast_lure,
            bold=True,
        ).pack(side="left")
        self._scale(
            r_l1, self.var_fast_lure_sec, 0.05, 5.0, 0.05, cmd=lambda _: self._on_fast_lure_slider(), length=220, showvalue=True
        ).pack(side="left", padx=8)
        self._btn(r_l1, "⚡ Lure Now", self._act_apply_lure_now, bg=MINT, fg="#11111b").pack(side="right")

        r_fr = tk.Frame(c_lure, bg=CARD)
        r_fr.pack(fill="x", pady=(4, 0))
        tk.Label(r_fr, text="Friendship Score:", bg=CARD, fg=TEXT).pack(side="left")
        self._entry(r_fr, self.var_max_friend_val, width=7, on_enter=self._act_max_friendships).pack(side="left", padx=6)
        self._btn(r_fr, "💖 Max All Discovered Friendships", self._act_max_friendships, bg=ACCENT, fg="#11111b").pack(
            side="left", padx=(0, 10)
        )
        self._btn(r_fr, "🌟 Unlock & Max ALL 76 Companions", self._act_discover_all_spirits, bg=GOLD, fg="#11111b").pack(
            side="left"
        )

        c_tbl = self._card(parent, "Spiritdex Companions & Discovery Clues (Click any companion to inspect)", GOLD)

        r_search = tk.Frame(c_tbl, bg=CARD)
        r_search.pack(fill="x", pady=(0, 6))
        tk.Label(r_search, text="Search:", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))
        self._entry(r_search, self.var_search, width=32).pack(side="left", padx=(0, 10))
        tk.Label(r_search, textvariable=self.var_match_count, bg=CARD, fg=MINT, font=("Segoe UI", 9, "bold")).pack(
            side="right"
        )

        r_fil = tk.Frame(c_tbl, bg=CARD)
        r_fil.pack(fill="x", pady=(0, 6))
        tk.Label(r_fil, text="Filter:", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))
        for cat_label, cat_val in [
            ("All (76)", "All"),
            ("Bedroom (27)", "Bedroom"),
            ("Kitchen (12)", "Kitchen"),
            ("Train (11)", "Train"),
            ("Garden (13)", "Garden"),
            ("Library (13)", "Library"),
            ("Discovered", "Discovered"),
            ("Undiscovered", "Undiscovered"),
            ("🎯 Lurable Now", "Lurable"),
        ]:
            self._btn(
                r_fil,
                cat_label,
                lambda c=cat_val: self._set_spirit_filter(c),
                bg=SURFACE,
                fg=TEXT,
                padx=6,
                pady=2,
            ).pack(side="left", padx=2)

        cols = ("id", "name", "category", "match", "status", "friendship", "clues")
        self.tree_spirits = ttk.Treeview(c_tbl, columns=cols, show="headings", height=11)
        for col, heading, width, anchor in (
            ("id", "ID", 45, "center"),
            ("name", "Companion Name", 135, "w"),
            ("category", "Category", 72, "center"),
            ("match", "Match", 52, "center"),
            ("status", "Status", 90, "center"),
            ("friendship", "Friendship", 76, "center"),
            ("clues", "Luring Clues & Conditions Required", 380, "w"),
        ):
            self.tree_spirits.heading(col, text=heading)
            self.tree_spirits.column(col, width=width, anchor=anchor)
        self.tree_spirits.tag_configure("match", background=MATCH_BG, foreground=MINT)

        sb_y = ttk.Scrollbar(c_tbl, orient="vertical", command=self.tree_spirits.yview)
        self.tree_spirits.configure(yscrollcommand=sb_y.set)
        self.tree_spirits.pack(side="left", fill="both", expand=True)
        sb_y.pack(side="right", fill="y")
        self.tree_spirits.bind("<<TreeviewSelect>>", self._on_spirit_selected)

        c_sel = self._card(parent, "Selected Companion Inspector & Actions", ACCENT)

        tk.Label(
            c_sel,
            textvariable=self.var_selected_spirit_name,
            bg=CARD,
            fg=GOLD,
            font=("Segoe UI", 11, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        tk.Label(
            c_sel,
            textvariable=self.var_selected_spirit_clues,
            bg=CARD,
            fg=TEXT,
            justify="left",
            anchor="w",
            wraplength=840,
        ).pack(fill="x", pady=(0, 4))

        self.lbl_selected_match = tk.Label(
            c_sel,
            textvariable=self.var_selected_spirit_match,
            bg=CARD,
            fg=MINT,
            font=("Segoe UI", 9, "bold"),
            justify="left",
            anchor="w",
            wraplength=840,
        )
        self.lbl_selected_match.pack(fill="x", pady=(0, 8))

        r_act = tk.Frame(c_sel, bg=CARD)
        r_act.pack(fill="x")
        self._btn(r_act, "🪄 Auto-Setup All", self._act_auto_setup, bg=GOLD, fg="#11111b").pack(side="left", padx=(0, 6))
        self._btn(r_act, "⚡ Match TOD", self._act_match_tod, bg=MINT, fg="#11111b").pack(side="left", padx=(0, 6))
        self._btn(r_act, "🎵 Auto-Play Sound", self._act_auto_play_sound, bg=SURFACE, fg=TEXT).pack(side="left", padx=(0, 8))
        self._btn(r_act, "✨ Instant Discover Selected", self._act_discover_selected, bg=ACCENT, fg="#11111b").pack(
            side="left", padx=(0, 14)
        )
        tk.Label(r_act, text="Set Friendship:", bg=CARD, fg=MUTED).pack(side="left")
        self._entry(r_act, self.var_edit_friend_val, width=7, on_enter=self._act_set_selected_friendship).pack(
            side="left", padx=6
        )
        self._btn(r_act, "Apply Score", self._act_set_selected_friendship, bg=SURFACE, fg=TEXT).pack(side="left")

    # --- Tab 4: Unlocks, Steam & Dev Tools ---
    def _build_tools_tab(self, parent: tk.Frame) -> None:
        c_dlc = self._card(parent, "Content Packages (DLC Slots)", GOLD)
        tk.Label(c_dlc, textvariable=self.var_pkgs_label, bg=CARD, fg=TEXT, anchor="w").pack(fill="x", pady=(0, 6))
        self._btn(c_dlc, "Unlock All Content Packages in Memory (IDs 0..12) + Save", self._act_unlock_pkgs, bg=GOLD, fg="#11111b").pack(
            anchor="w"
        )

        c_stm = self._card(parent, "Steam Achievements Sync", MINT)
        tk.Label(
            c_stm,
            text="Triggers Spirit City's built-in retroactive Steam achievement checks for your current Level & Spirits.",
            bg=CARD,
            fg=MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))
        self._btn(c_stm, "Sync Level & Spirit Steam Achievements", self._act_sync_steam, bg=MINT, fg="#11111b").pack(
            anchor="w"
        )

        c_bak = self._card(parent, "Save File Backup Utility")
        tk.Label(
            c_bak,
            text=r"Creates a timestamped copy of %LOCALAPPDATA%\SpiritCity\Saved\SaveGames before experimenting.",
            bg=CARD,
            fg=MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))
        self._btn(c_bak, "Backup SaveGames Folder Now", self._act_backup_saves, bg="#2d3b55", fg=MINT).pack(anchor="w")

        c_dev = self._collapsible_card(parent, "Built-in Developer Widgets (Advanced)", MUTED)
        r_dev = tk.Frame(c_dev, bg=CARD)
        r_dev.pack(fill="x")
        self._btn(r_dev, "Show WBP_CheatMenu", lambda: self._act_dev_menu("cheat", True), bg=SURFACE).pack(
            side="left", padx=(0, 6)
        )
        self._btn(r_dev, "Hide WBP_CheatMenu", lambda: self._act_dev_menu("cheat", False)).pack(side="left", padx=(0, 14))
        self._btn(r_dev, "Show WBP_DebugMenu", lambda: self._act_dev_menu("debug", True), bg=SURFACE).pack(
            side="left", padx=(0, 6)
        )
        self._btn(r_dev, "Hide WBP_DebugMenu", lambda: self._act_dev_menu("debug", False)).pack(side="left")

    # --- Async Infrastructure & Polling ---
    def _submit(
        self,
        label: str,
        fn: Callable[[], Any],
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        self.worker.submit(label, fn, on_done, on_error)

    def _drain_results(self) -> None:
        for label, ok, result, on_done, on_error, exc in self.worker.drain():
            if ok:
                if on_done is not None:
                    try:
                        on_done(result)
                    except Exception as cb_exc:
                        self._log(f"{label} UI callback error: {cb_exc}")
                else:
                    self._log(f"{label} ✓")
            else:
                err = exc or RuntimeError("unknown error")
                if on_error is not None:
                    try:
                        on_error(err)
                    except Exception:
                        pass
                else:
                    self._toast(f"{label} failed: {err}")

    def _tick(self) -> None:
        if self._closing:
            return
        self._drain_results()
        now = time.monotonic()
        if self._attached and not self._poll_inflight and now >= self._poll_due:
            self._poll_inflight = True
            self._poll_due = now + 0.6
            self._submit("Poll state", self._fetch_state, on_done=self._on_state, on_error=self._on_poll_error)
        elif (
            not self._attached
            and not self._attach_inflight
            and self._auto_attach_enabled
            and now >= self._next_attach_check
        ):
            self._next_attach_check = now + 2.0
            self._attach_inflight = True
            self._submit(
                "Auto-attach", self._auto_attach_job, on_done=self._on_auto_attach_done, on_error=self._on_auto_attach_error
            )
        self.root.after(40, self._tick)

    def _fetch_state(self) -> Tuple[GameSnapshot, Dict[str, Any], List[SpiritInfo]]:
        snap = self.engine.get_snapshot()
        if not snap.attached:
            return snap, {}, []
        room = self.engine.get_room_state()
        spirits = self.engine.get_spirits()
        return snap, room, spirits

    def _auto_attach_job(self) -> bool:
        if not find_pid():
            return False
        self.engine.attach()
        return True

    def _on_auto_attach_done(self, result: Any) -> None:
        if result:
            self._on_attach_success(result)
        else:
            self._attach_inflight = False

    def _on_auto_attach_error(self, exc: Exception) -> None:
        self._attach_inflight = False
        now = time.monotonic()
        if now - self._last_auto_attach_error_at > 10.0:
            self._last_auto_attach_error_at = now
            self._log(f"Auto-attach skipped: {exc}")

    def _on_poll_error(self, exc: Exception) -> None:
        self._poll_inflight = False
        now = time.monotonic()
        if now - self._last_poll_error_at > 5.0:
            self._last_poll_error_at = now
            self._toast(f"Poll error: {exc}")

    def _on_state(self, state: Tuple[GameSnapshot, Dict[str, Any], List[SpiritInfo]]) -> None:
        self._poll_inflight = False
        snap, room, spirits = state
        if not snap.attached:
            if self._attached:
                self._attached = False
                self.var_status.set("○ GAME CLOSED  |  Waiting for Spirit City to launch...")
                self.lbl_status.configure(fg=ROSE)
                self._toast("Game closed — detached cleanly.")
                self._submit("Detach", self.engine.detach)
                self._last_room = {}
                self._spirits = []
                self._spirit_match = {}
                self._render_sig = None
            return

        self._last_snap = snap
        self._update_ui_from_snapshot(snap)
        if self.var_unlim_daily.get() and (
            not snap.daily_login_avail or not snap.daily_todo_avail or not snap.daily_pomo_avail
        ):
            self._submit("Refresh daily bonuses", lambda: self.engine.set_daily_bonuses_available(True, True, True))

        if room:
            self._last_room = room
            self._update_room_state_view(room)
        self._spirits = spirits
        self._all_spirits_cache = spirits
        self._spirit_name_map = {s.spirit_id: s.display_name for s in spirits}
        self._recompute_matches()
        self._render_spirits_if_needed()
        self._update_selected_companion_view()

    def _recompute_matches(self) -> None:
        names = self._spirit_name_map
        room = self._last_room
        self._spirit_match = {
            s.spirit_id: evaluate_spirit_match(s, room, lambda sid: names.get(sid, f"ID #{sid}")) for s in self._spirits
        }

    def _on_attach_success(self, _result: Any = None) -> None:
        self._attach_inflight = False
        self._attached = True
        ver = self.engine.exe_version or "unknown"
        self.var_status.set(
            f"● CONNECTED  |  PID {self.engine.pid}  |  Base 0x{self.engine.base:X}  |  Game v{ver}  |  x64 Hook Active"
        )
        self.lbl_status.configure(fg=MINT)
        self._toast("Attached & x64 hook installed cleanly!")
        self._apply_saved_settings()
        self._poll_due = 0.0

    def _apply_saved_settings(self) -> None:
        xp_on = bool(self.xp_mult.var_on.get())
        xp_val = self.xp_mult.value_now()
        cr_on = bool(self.cr_mult.var_on.get())
        cr_val = self.cr_mult.value_now()
        free_shop = bool(self.var_free_shop.get())
        fast_on = bool(self.var_fast_lure_on.get())
        fast_sec = float(self.var_fast_lure_sec.get())
        unlim = bool(self.var_unlim_daily.get())

        def job() -> None:
            self.engine.set_xp_multiplier(xp_on, xp_val)
            self.engine.set_credits_multiplier(cr_on, cr_val)
            self.engine.set_free_shop(free_shop)
            self.engine.set_fast_lure(fast_on, fast_sec)
            if unlim:
                self.engine.set_daily_bonuses_available(True, True, True)

        self._submit("Apply saved settings", job)

    def _update_ui_from_snapshot(self, s: GameSnapshot) -> None:
        self.var_lvl_badge.set(f"LVL {s.level}")
        self.var_xp_text.set(f"XP: {s.xp:,}  ({s.xp_left_next:,} to LVL {s.level + 1})")
        self.var_credits_text.set(f"Credits: {s.credits:,}")
        self.var_spirits_text.set(f"Spirits: {s.discovered_count} / {s.total_spirits}")

        mins, secs = divmod(s.playtime_today_sec, 60)
        hrs, mins = divmod(mins, 60)
        self.var_playtime_text.set(f"Today: {hrs}h {mins:02d}m {secs:02d}s")
        self.pb_xp["value"] = round(s.xp_progress_norm * 100.0, 1)

        if s.xp_calls > 0:
            self.var_xp_telemetry.set(f"Intercepted XP Calls: {s.xp_calls}  |  Last Gain: {s.last_raw_xp} → {s.last_mult_xp} XP")

        tod_names = {0: "Morning (0)", 1: "Day (1)", 2: "Sunset (2)", 3: "Night (3)"}
        self.var_tod_label.set(f"Current: {tod_names.get(s.time_of_day, s.time_of_day)}")
        if time.monotonic() >= self._suppress_snapshot_vars_until:
            self.var_sync_clock.set(s.sync_real_clock)
            self.var_muted.set(s.is_muted)
            self.var_hide_ui.set(s.is_ui_hidden)
            self.var_speed_label.set(f"{s.time_dilation:.2f}x")
        self.var_pkgs_label.set(f"Owned Content Packages ({len(s.owned_packages)}): {s.owned_packages}")

        st_map = {0: "Stopped", 1: "Running", 2: "Paused"}
        pomo_str = f"Pomodoro: {st_map.get(s.pomo_state, s.pomo_state)} (Seg {s.pomo_segment + 1}, Loops {s.pomo_loops})"
        tmr_str = f"Timer: {st_map.get(s.timer_state, s.timer_state)} ({int(s.timer_passed)}/{int(s.timer_length)}s)"
        sw_str = f"Stopwatch: {st_map.get(s.stopwatch_state, s.stopwatch_state)} ({s.stopwatch_passed}s)"
        self.var_pomo_status.set(f"{pomo_str}   |   {tmr_str}   |   {sw_str}")

    def _update_room_state_view(self, room: Dict[str, Any]) -> None:
        active_s = room.get("active_sounds", [])
        snd_str = ", ".join(f"'{SOUND_DISPLAY_NAMES.get(snd, snd)}'" for snd in active_s) if active_s else "None (All Sounds OFF)"
        eq_str = room.get("equipped_companion") or "None"
        text = (
            f"🏠 Current Setup: {room['location_name']}  |  Spot: {room['nook_name']}  |  Activity: {room['activity_name']}  |  TOD: {room['time_of_day_name']}\n"
            f"🎵 Active Soundscapes: {snd_str}\n"
            f"🐾 Equipped Companion: {eq_str}"
        )
        valid, warning = validate_room_state(room)
        if not valid:
            text += f"\n⚠️ {warning}"
        self.var_room_state_str.set(text)

    def _log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        self._log_lines.append(line)
        if self._log_text is not None:
            try:
                self._log_text.configure(state="normal")
                self._log_text.insert("end", line + "\n")
                self._log_text.see("end")
                self._log_text.configure(state="disabled")
            except Exception:
                pass

    def _toast(self, msg: str) -> None:
        self.var_toast.set(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
        self._log(msg)

    def _show_log(self) -> None:
        if self._log_window is not None and self._log_window.winfo_exists():
            self._log_window.lift()
            return
        win = tk.Toplevel(self.root)
        win.title("Activity Log")
        win.geometry("760x460")
        win.configure(bg=BG)
        txt = tk.Text(win, bg=SURFACE, fg=TEXT, insertbackground=TEXT, relief="flat", wrap="word", state="disabled")
        sb = ttk.Scrollbar(win, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        sb.pack(side="right", fill="y", pady=8, padx=(0, 8))
        txt.configure(state="normal")
        txt.insert("end", "\n".join(self._log_lines) + ("\n" if self._log_lines else ""))
        txt.configure(state="disabled")
        self._log_window = win
        self._log_text = txt

        def on_close() -> None:
            self._log_window = None
            self._log_text = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", on_close)

    def _debounce(self, key: str, delay_ms: int, fn: Callable[[], None]) -> None:
        prev = self._debounce_ids.pop(key, None)
        if prev:
            try:
                self.root.after_cancel(prev)
            except Exception:
                pass
        self._debounce_ids[key] = self.root.after(delay_ms, fn)

    def _save_config(self) -> None:
        data = {
            "xp_enabled": bool(self.xp_mult.var_on.get()),
            "xp_value": coerce_number(self.xp_mult.value_now(), 1.0, 0.0, 1e6),
            "cr_enabled": bool(self.cr_mult.var_on.get()),
            "cr_value": coerce_number(self.cr_mult.value_now(), 1.0, 0.0, 1e6),
            "free_shop": bool(self.var_free_shop.get()),
            "unlimited_daily": bool(self.var_unlim_daily.get()),
            "game_speed": coerce_number(self.var_game_speed.get(), 1.0, 0.1, 20.0),
            "train_speed": coerce_number(self.var_train_speed.get(), 1000.0, 0.0, 5000.0),
            "train_shake": coerce_number(self.var_train_shake.get(), 1.0, 0.0, 5.0),
            "parallax": coerce_number(self.var_parallax.get(), 20.0, 0.0, 100.0),
            "playtime_min": str(self.var_playtime_min.get())[:16],
            "fast_lure_on": bool(self.var_fast_lure_on.get()),
            "fast_lure_sec": coerce_number(self.var_fast_lure_sec.get(), 0.05, 0.05, 5.0),
            "max_friend_val": str(self.var_max_friend_val.get())[:16],
            "filter": coerce_choice(self.var_spirit_filter.get(), FILTER_VALUES, "All"),
            "search": str(self.var_search.get())[:80],
            "auto_attach": bool(self._auto_attach_enabled),
        }
        save_json_config(CONFIG_PATH, data)

    # --- Connection ---
    def attach_game(self) -> None:
        if self._attach_inflight:
            return
        self._attach_inflight = True
        self._toast("Attaching to Spirit City...")
        self._submit("Attach", self.engine.attach, on_done=self._on_attach_success, on_error=self._on_attach_error)

    def _on_attach_error(self, exc: Exception) -> None:
        self._attach_inflight = False
        self._attached = False
        self.var_status.set(f"○ NOT ATTACHED  |  {exc}")
        self.lbl_status.configure(fg=ROSE)
        self._toast(f"Attach failed: {exc}")

    def _refresh_spirits_tree(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._poll_due = 0.0
        self._toast("Refreshing room state & companion list...")

    # --- Handlers: Economy & Direct Stats ---
    def _push_free_shop(self) -> None:
        enabled = bool(self.var_free_shop.get())
        if self._attached:
            self._submit("Set free shop", lambda: self.engine.set_free_shop(enabled))
        self._toast(f"Free Shop {'ENABLED (0 Credits)' if enabled else 'disabled'}.")

    def _toggle_unlim_daily(self) -> None:
        enabled = bool(self.var_unlim_daily.get())
        if enabled and self._attached:
            self._submit(
                "Set unlimited daily bonuses",
                lambda: self.engine.set_daily_bonuses_available(True, True, True),
            )
        self._toast(f"Unlimited Daily Bonuses {'ENABLED' if enabled else 'disabled'}.")

    def _read_int_field(self, var: tk.StringVar, name: str) -> Optional[int]:
        try:
            return int(str(var.get()).strip())
        except ValueError:
            self._toast(f"Invalid {name} value.")
            return None

    def _read_float_field(self, var: tk.StringVar, name: str) -> Optional[float]:
        try:
            val = float(str(var.get()).strip())
            if not math.isfinite(val):
                raise ValueError
            return val
        except ValueError:
            self._toast(f"Invalid {name} value.")
            return None

    def _act_grant_xp(self) -> None:
        amt = self._read_int_field(self.var_grant_xp, "XP amount")
        if amt is not None:
            self._grant_xp(amt)

    def _act_grant_xp_amt(self, amt: int) -> None:
        self._grant_xp(amt)

    def _grant_xp(self, amt: int) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        use_mult = bool(self.var_grant_xp_use_mult.get())
        self._submit(
            "Grant XP",
            lambda: self.engine.add_xp(amt, notify=True, bypass_multiplier=not use_mult),
            on_done=lambda _: self._toast(f"Granted +{amt:,} XP natively!"),
        )

    def _act_grant_credits(self) -> None:
        amt = self._read_int_field(self.var_grant_cr, "credits amount")
        if amt is not None:
            self._grant_credits(amt)

    def _act_grant_credits_amt(self, amt: int) -> None:
        self._grant_credits(amt)

    def _grant_credits(self, amt: int) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit(
            "Grant Credits",
            lambda: self.engine.add_credits(amt, bypass_multiplier=True),
            on_done=lambda _: self._toast(f"Granted +{amt:,} Spirit Credits natively!"),
        )

    def _act_set_xp(self) -> None:
        val = self._read_int_field(self.var_set_xp, "XP")
        if val is None or not self._attached:
            return
        self._submit("Set XP", lambda: self.engine.set_xp(val), on_done=lambda _: self._toast("Updated Total XP!"))

    def _act_set_lvl(self) -> None:
        val = self._read_int_field(self.var_set_lvl, "level")
        if val is None or not self._attached:
            return
        sync = bool(self.var_sync_xp_on_lvl.get())
        self._submit(
            "Set level", lambda: self.engine.set_level(val, sync_xp=sync), on_done=lambda _: self._toast("Updated Level!")
        )

    def _act_set_credits(self) -> None:
        val = self._read_int_field(self.var_set_cr, "credits")
        if val is None or not self._attached:
            return
        self._submit(
            "Set credits", lambda: self.engine.set_credits(val), on_done=lambda _: self._toast("Updated Spirit Credits!")
        )

    def _act_level_up(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit(
            "Trigger level up", self.engine.trigger_level_up, on_done=lambda _: self._toast("Triggered Level Up (+500 Credits)!")
        )

    def _act_save(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit("Save game", self.engine.trigger_save, on_done=lambda _: self._toast("Saved progression cleanly to disk!"))

    # --- Handlers: World, Speed, Pomodoro ---
    def _on_speed_slider(self, _: str = "") -> None:
        val = float(self.var_game_speed.get())
        self.var_speed_label.set(f"{val:.2f}x")
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._debounce("speed", 150, self._apply_speed_from_var)

    def _apply_speed_from_var(self) -> None:
        val = float(self.var_game_speed.get())
        self.var_speed_label.set(f"{val:.2f}x")
        if self._attached:
            self._submit("Set game speed", lambda: self.engine.set_game_speed(val))

    def _set_speed(self, val: float) -> None:
        self.var_game_speed.set(val)
        self.var_speed_label.set(f"{val:.2f}x")
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._apply_speed_from_var()
        self._toast(f"Game Speed set to {val:.2f}x")

    def _act_toggle_clock(self) -> None:
        if not self._attached:
            return
        sync = bool(self.var_sync_clock.get())
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0

        def job() -> None:
            snap = self.engine.get_snapshot()
            self.engine.set_time_of_day(snap.time_of_day, sync)

        self._submit(
            "Toggle real-clock sync", job, on_done=lambda _: self._toast(f"Real-Life Clock Sync: {'ON' if sync else 'OFF'}")
        )

    def _act_set_tod(self, scenario: int) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self.var_sync_clock.set(False)
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._submit(
            "Set time of day",
            lambda: self.engine.set_time_of_day(scenario, sync_real_clock=False),
            on_done=lambda _: self._after_tod_change(scenario),
        )

    def _after_tod_change(self, scenario: int) -> None:
        self._toast(f"Changed Time of Day to {TOD_NAMES.get(scenario, scenario)}!")
        self._poll_due = 0.0

    def _act_complete_timer(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit("Complete active timer", self.engine.complete_active_timer, on_done=self._toast)

    def _act_set_stopwatch(self) -> None:
        val = self._read_int_field(self.var_stopwatch_sec, "stopwatch seconds")
        if val is None or not self._attached:
            return
        self._submit(
            "Set stopwatch",
            lambda: self.engine.set_stopwatch_seconds(val),
            on_done=lambda _: self._toast("Updated Stopwatch TimePassed!"),
        )

    def _act_train_speed(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        val = float(self.var_train_speed.get())
        self._submit(
            "Set train speed",
            lambda: self.engine.set_train_params(speed=val),
            on_done=lambda _: self._toast("Updated Train Speed!"),
        )

    def _act_train_shake(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        val = float(self.var_train_shake.get())
        self._submit(
            "Set train shake",
            lambda: self.engine.set_train_params(shake=val),
            on_done=lambda _: self._toast("Updated Train Shake Multiplier!"),
        )

    def _act_mute(self) -> None:
        if not self._attached:
            return
        muted = bool(self.var_muted.get())
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._submit("Set mute", lambda: self.engine.set_mute(muted), on_done=lambda _: self._toast("Updated Mute state."))

    def _act_hide_ui(self) -> None:
        if not self._attached:
            return
        hidden = bool(self.var_hide_ui.get())
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._submit(
            "Set UI hidden", lambda: self.engine.set_ui_hidden(hidden), on_done=lambda _: self._toast("Updated UI visibility.")
        )

    def _act_playtime(self) -> None:
        mins = self._read_float_field(self.var_playtime_min, "playtime minutes")
        if mins is None or not self._attached:
            return
        seconds = max(0, int(mins * 60))
        self._submit(
            "Set playtime",
            lambda: self.engine.set_playtime_today(seconds),
            on_done=lambda _: self._toast("Updated Playtime Today!"),
        )

    def _on_parallax_slider(self, _: str = "") -> None:
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._debounce("parallax", 180, self._apply_parallax_from_var)

    def _apply_parallax_from_var(self) -> None:
        if not self._attached:
            return
        val = float(self.var_parallax.get())
        self._submit("Set parallax", lambda: self.engine.set_parallax_strength(val))

    # --- Handlers: Spirits ---
    def _push_fast_lure(self) -> None:
        enabled = bool(self.var_fast_lure_on.get())
        sec = float(self.var_fast_lure_sec.get())
        if self._attached:
            self._submit("Set fast luring", lambda: self.engine.set_fast_lure(enabled, sec))

    def _on_fast_lure_slider(self) -> None:
        self._debounce("fast_lure", 180, self._push_fast_lure)

    def _act_apply_lure_now(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self.var_fast_lure_on.set(True)
        sec = float(self.var_fast_lure_sec.get())

        def job() -> int:
            self.engine.set_fast_lure(True, sec)
            self.engine.apply_lure_timer_now(sec)
            self.engine.trigger_luring_check()
            return self.engine.advance_lure_timer(60)

        def done(adv: Any) -> None:
            self._toast(f"⚡ Evaluated luring conditions & advanced lure timer ({adv} ticks)!")
            self._poll_due = 0.0

        self._submit("Lure now", job, on_done=done)

    def _set_spirit_filter(self, cat: str) -> None:
        self.var_spirit_filter.set(cat)
        self._render_sig = None
        self._render_spirits()

    def _schedule_search_render(self) -> None:
        self._debounce("search", 180, self._apply_search_render)

    def _apply_search_render(self) -> None:
        self._render_sig = None
        self._render_spirits()

    def _compute_render_sig(self) -> Any:
        room = self._last_room
        room_sig = (
            room.get("location_id"),
            room.get("nook_id"),
            room.get("activity_id"),
            room.get("time_of_day_id"),
            tuple(room.get("active_sounds", ())),
            room.get("equipped_companion"),
        )
        spirit_sig = tuple((s.spirit_id, s.discovered, s.luring, s.friendship) for s in self._spirits)
        return (room_sig, spirit_sig, self.var_spirit_filter.get(), self.var_search.get().strip().lower())

    def _render_spirits_if_needed(self) -> None:
        if self._compute_render_sig() != self._render_sig:
            self._render_spirits()

    def _render_spirits(self) -> None:
        if not hasattr(self, "tree_spirits"):
            return
        spirits = self._spirits
        mode = self.var_spirit_filter.get()
        query = self.var_search.get().strip().lower()

        matched_count = sum(1 for s in spirits if self._spirit_match.get(s.spirit_id, (False, ""))[0])
        self.var_match_count.set(f"Matched now: {matched_count} / {len(spirits)}")

        filtered: List[SpiritInfo] = []
        for s in spirits:
            is_matched = self._spirit_match.get(s.spirit_id, (False, ""))[0]
            if mode == "Discovered" and not s.discovered:
                continue
            if mode == "Undiscovered" and s.discovered:
                continue
            if mode == "Lurable" and not is_matched:
                continue
            if mode not in ("All", "Discovered", "Undiscovered", "Lurable") and s.category.lower() != mode.lower():
                continue
            if query:
                sound_terms = " ".join(SOUND_DISPLAY_NAMES.get(x, x) for x in s.required_sounds)
                hay = f"{s.display_name} {s.code_name} {s.category} {s.clues_summary} {sound_terms}".lower()
                if query not in hay:
                    continue
            filtered.append(s)

        self.tree_spirits.delete(*self.tree_spirits.get_children())
        for s in filtered:
            matched, _ = self._spirit_match.get(s.spirit_id, (False, ""))
            status = "Discovered" if s.discovered else ("Luring..." if s.luring else "Undiscovered")
            fstr = str(s.friendship) if s.friendship is not None else "-"
            tags = ("match",) if matched else ()
            self.tree_spirits.insert(
                "",
                "end",
                iid=str(s.spirit_id),
                values=(s.spirit_id, s.display_name, s.category, "✅" if matched else "—", status, fstr, s.clues_summary),
                tags=tags,
            )
        if self._selected_spirit_id is not None and self.tree_spirits.exists(str(self._selected_spirit_id)):
            self.tree_spirits.selection_set(str(self._selected_spirit_id))
        self._render_sig = self._compute_render_sig()

    def _on_spirit_selected(self, _: tk.Event) -> None:
        sel = self.tree_spirits.selection()
        if not sel:
            return
        self._selected_spirit_id = int(sel[0])
        self._selected_friend_sid = None
        self._update_selected_companion_view()

    def _selected_spirit(self) -> Optional[SpiritInfo]:
        if self._selected_spirit_id is None:
            return None
        return next((sp for sp in self._spirits if sp.spirit_id == self._selected_spirit_id), None)

    def _update_selected_companion_view(self) -> None:
        if self._selected_spirit_id is None:
            self.var_selected_spirit_name.set("No Companion Selected (Click a companion in the table)")
            self.var_selected_spirit_clues.set(
                "Select any spirit companion in the table above to view its exact required room, spot, activity, and audio conditions."
            )
            self.var_selected_spirit_match.set("")
            return

        s = self._selected_spirit()
        if not s:
            return

        status_str = "Discovered" if s.discovered else ("Luring..." if s.luring else "Undiscovered")
        fstr = f"{s.friendship} pts" if s.friendship is not None else "None"
        self.var_selected_spirit_name.set(
            f"Companion: {s.display_name}  (ID #{s.spirit_id})  |  Category: {s.category}  |  Status: {status_str}  |  Friendship: {fstr}"
        )

        nook_req = "/".join(NOOK_NAMES.get(n, str(n)) for n in s.required_rel_locs) if s.required_rel_locs else "Any Spot"
        act_req = "/".join(ACT_NAMES.get(a, str(a)) for a in s.required_acts) if s.required_acts else "Any Activity"
        tod_req = "/".join(TOD_NAMES.get(t, str(t)) for t in s.required_tods) if s.required_tods else "Any Time of Day"
        snd_req = ", ".join(f"'{SOUND_DISPLAY_NAMES.get(snd, snd)}'" for snd in s.required_sounds) if s.required_sounds else "Any Audio / None Required"
        dur_req = f"{s.minutes} minutes" if s.minutes > 0 else "Instant"
        loc_name = format_required_location(s.required_locs)

        clues_lines = [
            f"📋 Requirements to Lure {s.display_name}:",
            f"  • Room: {loc_name}   • Spot/Nook: {nook_req}   • Time of Day: {tod_req}",
            f"  • Activity: {act_req}   • Soundscape Audio: {snd_req}   • Luring Duration: {dur_req}",
        ]
        if s.required_equipped_spirits:
            eq_names = [self._spirit_name_map.get(eid, f"ID #{eid}") for eid in s.required_equipped_spirits]
            clues_lines.append(f"  • Required Equipped Companion: {', '.join(eq_names)}")
        if s.required_wearing:
            clues_lines.append(f"  • Required Background / Customization: {', '.join(s.required_wearing)}")

        self.var_selected_spirit_clues.set("\n".join(clues_lines))

        matched, match_msg = self._spirit_match.get(s.spirit_id, (False, "Waiting for room state..."))
        self.var_selected_spirit_match.set(match_msg)
        if self.lbl_selected_match:
            self.lbl_selected_match.configure(fg=MINT if matched else GOLD)

        if s.friendship is not None and self._selected_friend_sid != s.spirit_id:
            self.var_edit_friend_val.set(str(s.friendship))
            self._selected_friend_sid = s.spirit_id

    def _act_match_tod(self) -> None:
        s = self._selected_spirit()
        if s is None:
            self._toast("Select a companion first.")
            return
        if not s.required_tods:
            self._toast("Selected companion does not require a specific Time of Day.")
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        target_tod = s.required_tods[0]
        self.var_sync_clock.set(False)
        self._suppress_snapshot_vars_until = time.monotonic() + 1.0
        self._submit(
            "Match time of day",
            lambda: self.engine.set_time_of_day(target_tod, sync_real_clock=False),
            on_done=lambda _: self._after_match_tod(target_tod, s.display_name),
        )

    def _after_match_tod(self, target_tod: int, name: str) -> None:
        self._toast(f"Switched Time of Day to {TOD_NAMES.get(target_tod, target_tod)} for {name}!")
        self._poll_due = 0.0

    def _act_auto_play_sound(self) -> None:
        s = self._selected_spirit()
        if s is None:
            self._toast("Select a companion first.")
            return
        if not s.required_sounds:
            self._toast("Selected companion does not require any specific Soundscape audio.")
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        sounds = list(s.required_sounds)

        def job() -> List[str]:
            activated: List[str] = []
            for snd in sounds:
                if self.engine.set_soundscape_active(snd, active=True, volume=0.5, trigger_check=False):
                    activated.append(snd)
            self.engine.trigger_luring_check()
            return activated

        def done(activated: Any) -> None:
            if activated:
                shown = ", ".join(SOUND_DISPLAY_NAMES.get(x, x) for x in activated)
                self._toast(f"🎵 Turned ON {shown}! Luring conditions evaluated.")
            else:
                self._toast("Could not update soundscape in game memory.")
            self._poll_due = 0.0

        self._submit("Auto-play soundscape", job, on_done=done)

    def _act_auto_setup(self) -> None:
        s = self._selected_spirit()
        if s is None:
            self._toast("Select a companion first.")
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        required_tods = list(s.required_tods)
        required_sounds = list(s.required_sounds)
        loc_id = s.required_locs[0] if s.required_locs and 4 not in s.required_locs else None
        nook_id = s.required_rel_locs[0] if s.required_rel_locs else None
        act_id = s.required_acts[0] if s.required_acts else None

        def job() -> List[str]:
            applied: List[str] = []
            if required_tods:
                self.engine.set_time_of_day(required_tods[0], sync_real_clock=False)
                applied.append(f"TOD={TOD_NAMES.get(required_tods[0], required_tods[0])}")
            for snd in required_sounds:
                if self.engine.set_soundscape_active(snd, active=True, volume=0.5, trigger_check=False):
                    applied.append(f"Sound={SOUND_DISPLAY_NAMES.get(snd, snd)}")
            if self.engine.set_room_state(location_id=loc_id, nook_id=nook_id, activity_id=act_id):
                applied.append("Room/Spot/Activity")
            self.engine.trigger_luring_check()
            return applied

        def done(applied: Any) -> None:
            if required_tods:
                self.var_sync_clock.set(False)
                self._suppress_snapshot_vars_until = time.monotonic() + 1.0
            if applied:
                self._toast("🪄 Auto-Setup applied: " + ", ".join(applied))
            else:
                self._toast("No specific room conditions to apply for this companion.")
            self._poll_due = 0.0

        self._submit("Auto-setup companion", job, on_done=done)

    def _act_discover_selected(self) -> None:
        s = self._selected_spirit()
        if s is None or self._selected_spirit_id is None:
            self._toast("Select a companion in the table first.")
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        sid = self._selected_spirit_id
        name = s.display_name
        val = self._read_int_field(self.var_edit_friend_val, "friendship")
        if val is None:
            return

        def job() -> Tuple[bool, str]:
            ok = self.engine.discover_spirit(sid, friendship=val)
            return ok, self.engine.last_save_error

        def done(result: Any) -> None:
            ok, err = result
            if ok:
                self._toast(f"✨ Discovered {name}! Saved to Spiritdex with {val} Friendship.")
            elif err:
                self._toast(f"Discovered {name} in memory; save not written: {err}")
            else:
                self._toast(f"Discovered {name}.")
            self._poll_due = 0.0

        self._submit("Discover companion", job, on_done=done)

    def _act_discover_all_spirits(self) -> None:
        if not messagebox.askyesno(
            "Unlock All Spirits",
            "This will mark ALL 76 Spirit companions as Discovered across all categories (Bedroom, Kitchen, Train, Garden, Library) and max their Friendship scores.\n\nProceed?",
        ):
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        val = self._read_int_field(self.var_max_friend_val, "friendship")
        if val is None:
            return

        def job() -> Tuple[int, str]:
            cnt = self.engine.discover_all_spirits(friendship=val)
            return cnt, self.engine.last_save_error

        def done(result: Any) -> None:
            cnt, err = result
            msg = f"🌟 Unlocked & Maxed all {cnt} Spirit Companions!"
            if err:
                msg += f" (save warning: {err})"
            self._toast(msg)
            self._poll_due = 0.0

        self._submit("Unlock all companions", job, on_done=done)

    def _act_max_friendships(self) -> None:
        if not messagebox.askyesno(
            "Max All Friendships",
            "Set the max friendship score on every discovered companion and persist it to the Spiritdex save?",
        ):
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        val = self._read_int_field(self.var_max_friend_val, "friendship")
        if val is None:
            return

        def job() -> Tuple[int, str]:
            cnt = self.engine.max_all_friendships(val)
            return cnt, self.engine.last_save_error

        def done(result: Any) -> None:
            cnt, err = result
            msg = f"Updated Friendship score to {val} on {cnt} companions & saved to Spiritdex!"
            if err:
                msg += f" (save warning: {err})"
            self._toast(msg)
            self._poll_due = 0.0

        self._submit("Max all friendships", job, on_done=done)

    def _act_set_selected_friendship(self) -> None:
        s = self._selected_spirit()
        if s is None or self._selected_spirit_id is None:
            self._toast("Select a Spirit in the table first.")
            return
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        val = self._read_int_field(self.var_edit_friend_val, "friendship")
        if val is None:
            return
        sid = self._selected_spirit_id
        name = s.display_name

        def job() -> Tuple[bool, str]:
            ok = self.engine.set_spirit_friendship(sid, val)
            return ok, self.engine.last_save_error

        def done(result: Any) -> None:
            ok, err = result
            if ok:
                self._toast(f"Set {name} Friendship to {val} & saved!")
            else:
                self._toast(f"Failed to set Friendship for {name}. {err if err else ''}".strip())
            self._selected_friend_sid = None
            self._poll_due = 0.0

        self._submit("Set friendship", job, on_done=done)

    # --- Handlers: Unlocks, Steam, Dev, Backups ---
    def _act_unlock_pkgs(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return

        def job() -> List[int]:
            pkgs = self.engine.unlock_all_content_packages()
            self.engine.trigger_save()
            return pkgs

        self._submit("Unlock content packages", job, on_done=lambda pkgs: self._toast(f"Unlocked packages in memory: {pkgs}"))

    def _act_sync_steam(self) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit(
            "Sync Steam achievements",
            self.engine.sync_steam_achievements,
            on_done=lambda _: self._toast("Triggered Steam Level & Spirit achievements check!"),
        )

    def _act_dev_menu(self, which: str, visible: bool) -> None:
        if not self._attached:
            self._toast("Not attached to Spirit City!")
            return
        self._submit(
            "Toggle dev menu",
            lambda: self.engine.toggle_dev_menu(which, visible),
            on_done=lambda _: self._toast(f"{which} menu -> {'Visible' if visible else 'Collapsed'}"),
        )

    def _act_backup_saves(self) -> None:
        def job() -> str:
            src = os.path.join(os.environ.get("LOCALAPPDATA", ""), "SpiritCity", "Saved", "SaveGames")
            if not os.path.isdir(src):
                raise RuntimeError("SaveGames directory not found!")
            stamp = datetime.now().strftime("TrainerBackup_%Y-%m-%d_%H-%M-%S")
            dst = os.path.join(os.environ.get("LOCALAPPDATA", ""), "SpiritCity", "Saved", "SaveGamesBackup", stamp)
            shutil.copytree(src, dst)
            return dst

        self._submit("Backup saves", job, on_done=lambda dst: self._toast(f"Backed up SaveGames to {dst}"))

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self._save_config()
        except Exception:
            pass
        try:
            stopped = self.worker.shutdown_with(self.engine.detach, timeout=4.0)
        except Exception:
            stopped = False
        if not stopped:
            try:
                self.engine.detach()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    apply_dpi_scaling(root)
    SpiritCityTrainerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

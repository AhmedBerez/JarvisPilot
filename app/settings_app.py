"""Jarvis Pilot Settings — native Windows desktop settings app.

One Tkinter window (standard library only: no browser, no web server, no
extra packages) that edits the settings the wake listener, speech worker,
and LLM router read:

  * assistant name, personality preset, custom instructions
  * wake word preset or custom openWakeWord model
  * microphone, wake sensitivity, microphone gain
  * Kokoro voice (male/female filter) and speaking speed
  * capability switches (shell, files, apps, screen, web, power, integrations)
  * Spotify, Discord and coding-IDE integrations
  * everyday / reasoning / screen-vision models
  * optional custom OpenAI-compatible API/model and cloud fallback
  * start with Windows, worker idle timeout, good-night dry run
  * start / stop / restart Jarvis, live service status, system check

Launched from Start Menu > Jarvis Pilot > Settings, or directly with the
install virtualenv's pythonw.exe.  Persistence and validation rules live in
``settings_core.py``; reusable widgets live in ``settings_widgets.py``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import settings_core as core  # noqa: E402
import ide_integration  # noqa: E402
import discord_integration  # noqa: E402
import spotify_integration  # noqa: E402
from settings_widgets import (  # noqa: E402
    COLORS,
    F_BODY,
    F_BODY_BOLD,
    F_BUTTON,
    F_MICRO,
    F_MONO,
    F_SECTION,
    F_SMALL,
    F_SMALL_BOLD,
    F_STATUS,
    F_SUBTITLE,
    F_TITLE,
    FONT,
    FlatButton,
    NavItem,
    ScrollArea,
    Slider,
    ToggleSwitch,
    auto_wrap,
    combo_values,
    configure_styles,
    make_card,
    make_combobox,
)

VISION_AUTO = "Auto (Jarvis chooses)"
MIC_AUTO = "Automatic (recommended)"
VOICE_GENDER_ALL = "All voices"
VOICE_GENDER_MALE = "Male voices"
VOICE_GENDER_FEMALE = "Female voices"
VOICE_GENDER_CHOICES = (VOICE_GENDER_ALL, VOICE_GENDER_MALE, VOICE_GENDER_FEMALE)
SPOTIFY_DASHBOARD_URL = "https://developer.spotify.com/dashboard"
DISCORD_DEVELOPER_PORTAL_URL = "https://discord.com/developers/applications"
NAV_ITEMS = [
    ("overview", "Overview"),
    ("assistant", "Assistant"),
    ("wake", "Wake Word"),
    ("voice", "Voice & Mic"),
    ("access", "Access"),
    ("integrations", "Integrations"),
    ("models", "Models"),
    ("behavior", "Behavior"),
    ("diagnostics", "Diagnostics"),
]
#: (capability key, Settings field, toggle title, hint) for the Access page.
ACCESS_SPECS = [
    (
        "shell",
        "access_shell",
        "Shell and coding tools",
        "Run terminal commands, write and run code, and use coding tools. "
        "Turn off to keep Jarvis strictly conversational.",
    ),
    (
        "files",
        "access_files",
        "File and document access",
        "Read, write and patch files, create documents, and use saved tasks that "
        "work with files.",
    ),
    (
        "apps",
        "access_apps",
        "App control",
        "Open and close apps on this PC, including launching Spotify or Discord.",
    ),
    (
        "screen",
        "access_screen",
        "Screen and browser control",
        "Look at the screen, click buttons, and use the browser tools.",
    ),
    (
        "web",
        "access_web",
        "Web search",
        "Search the web for current information.",
    ),
    (
        "power",
        "access_power",
        "Power controls",
        "Good-night shutdown and restarting services.",
    ),
    (
        "integrations",
        "access_integrations",
        "Integration commands",
        "Spotify playback, Discord mute/deafen, and opening projects in your coding IDE.",
    ),
]
STATUS_COLORS = {
    "ok": COLORS["ok"],
    "warn": COLORS["warn"],
    "danger": COLORS["danger"],
    "muted": COLORS["muted"],
}


class SettingsApp(tk.Tk):
    def __init__(
        self,
        paths: core.AppPaths,
        *,
        env: core.EnvStore | None = None,
        shortcuts: core.ShortcutOps | None = None,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.env = env or core.RegistryEnvStore(notify=True)
        self.shortcuts = shortcuts or core.WindowsShortcutOps()
        self.current = core.Settings()
        self._loading = True
        self._busy = False
        self._dirty = False
        self._status_text = "All changes saved"
        self._status_kind = "muted"
        self._queue: queue.Queue = queue.Queue()
        self._status: core.ServiceStatus | None = None
        self._refreshing = False
        self._refresh_generation = 0
        self._devices_loading = False
        self._check_running = False
        self._start_button: tk.Button | None = None
        self._stop_button: tk.Button | None = None
        self._installed_models: list[str] = []
        self._models_known = False
        self._mic_devices: list[core.InputDevice] = []
        self._mic_map: dict[str, str] = {MIC_AUTO: ""}
        self._vision_map: dict[str, str] = {VISION_AUTO: ""}
        self._voice_map: dict[str, str] = {}
        self._summary_labels: dict[str, tk.Label] = {}
        self._slider_labels: dict[str, tk.Label] = {}
        self._check_button: tk.Button | None = None
        self._key_label: tk.Label | None = None
        self._custom_key_label: tk.Label | None = None
        self._models_info: tk.Label | None = None
        self._custom_api_key_saved = core.custom_api_key_present(paths)
        self._output: tk.Text | None = None
        self._nav: dict[str, NavItem] = {}
        self._pages: dict[str, ScrollArea] = {}
        self.current_page = "overview"
        # New pages / integrations state
        self._wake_map: dict[str, str] = {}
        self._ide_map: dict[str, str] = {}
        self._personality_map: dict[str, str] = {}
        self._wake_combo: ttk.Combobox | None = None
        self._wake_phrase_entry: tk.Entry | None = None
        self._wake_path_entry: tk.Entry | None = None
        self._wake_path_browse: tk.Button | None = None
        self._wake_preview_label: tk.Label | None = None
        self._personality_combo: ttk.Combobox | None = None
        self._personality_desc: tk.Label | None = None
        self._instructions_text: tk.Text | None = None
        self._instructions_count: tk.Label | None = None
        self._gender_combo: ttk.Combobox | None = None
        self._spotify_status_label: tk.Label | None = None
        self._spotify_connect_button: tk.Button | None = None
        self._spotify_disconnect_button: tk.Button | None = None
        self._spotify_connected = core.spotify_connected(paths)
        self._spotify_busy = False
        self._discord_status_label: tk.Label | None = None
        self._discord_connect_button: tk.Button | None = None
        self._discord_disconnect_button: tk.Button | None = None
        self._discord_bot_status_label: tk.Label | None = None
        self._discord_bot_token_entry: tk.Entry | None = None
        self._discord_bot_clear_button: tk.Button | None = None
        self._discord_connected = core.discord_connected(paths)
        self._discord_busy = False
        self._discord_bot_token_saved = core.discord_bot_token_present(paths)
        self._default_ide_combo: ttk.Combobox | None = None
        self._custom_ide_name_entry: tk.Entry | None = None
        self._custom_ide_path_entry: tk.Entry | None = None
        self._custom_ide_browse: tk.Button | None = None
        self._ide_status_label: tk.Label | None = None
        self._ide_detected: dict[str, str] = {}
        self._ide_probing = False

        self._configure_window()
        self._create_vars()
        self._build_layout()
        self._build_pages()
        for combo in (
            self._wake_combo,
            self._personality_combo,
            self._gender_combo,
            self._default_ide_combo,
        ):
            if combo is not None:
                combo.configure(state="readonly")
        self._bind_events()

        self.current = core.load_settings(self.paths, self.env)
        self._load_form(self.current)
        self._loading = False
        self._update_slider_labels()
        self._update_summary()
        self._update_dirty_state()
        self.show_page("overview")
        self.after(80, self._poll_queue)
        self.after(140, self._start_background_load)
        self.after(15000, self._auto_refresh)

    # ------------------------------------------------------------------
    # window + variables
    # ------------------------------------------------------------------

    def _configure_window(self) -> None:
        self.title("Jarvis Pilot Settings")
        self.configure(bg=COLORS["bg"])
        configure_styles(self)
        # Follow the Windows display scaling: point-sized fonts scale through
        # Tk's "scaling" value, and the window/minimum sizes scale to match.
        dpi = 96.0
        screen_w, screen_h = 1920, 1080
        try:
            dpi = float(self.winfo_fpixels("1i"))
            screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        except tk.TclError:
            pass
        if dpi > 0:
            try:
                self.tk.call("tk", "scaling", dpi / 72.0)
            except tk.TclError:
                pass
        scale = max(1.0, min(1.75, dpi / 96.0))
        width = min(int(1040 * scale), max(900, screen_w - 40))
        height = min(int(720 * scale), max(600, screen_h - 80))
        min_w = min(int(940 * scale), width)
        min_h = min(int(620 * scale), height)
        self.minsize(min_w, min_h)
        try:
            self.update_idletasks()
            x = max(0, (screen_w - width) // 2)
            y = max(0, (screen_h - height) // 3)
            self.geometry(f"{width}x{height}+{x}+{y}")
        except tk.TclError:
            self.geometry(f"{width}x{height}")
        try:
            if self.paths.icon_file.is_file():
                self.iconbitmap(default=str(self.paths.icon_file))
        except tk.TclError:
            pass

    def _create_vars(self) -> None:
        self.var_mic = tk.StringVar(value=MIC_AUTO)
        self.var_threshold = tk.DoubleVar(value=core.DEFAULT_WAKE_THRESHOLD)
        self.var_gain = tk.DoubleVar(value=core.DEFAULT_MIC_GAIN)
        self.var_light = tk.StringVar(value=core.DEFAULT_LIGHT_MODEL)
        self.var_big = tk.StringVar(value=core.DEFAULT_BIG_MODEL)
        self.var_vision = tk.StringVar(value=VISION_AUTO)
        self.var_voice = tk.StringVar(value="")
        self.var_speed = tk.DoubleVar(value=core.DEFAULT_VOICE_SPEED)
        self.var_cloud = tk.BooleanVar(value=False)
        self.var_local_only = tk.BooleanVar(value=False)
        self.var_dryrun = tk.BooleanVar(value=False)
        self.var_idle = tk.DoubleVar(value=core.DEFAULT_IDLE_MINUTES)
        self.var_autostart = tk.BooleanVar(value=False)
        # Assistant identity & personality
        self.var_assistant_name = tk.StringVar(value=core.DEFAULT_ASSISTANT_NAME)
        self.var_personality = tk.StringVar(
            value=core.persona_mod.personality(core.DEFAULT_PERSONALITY).label
        )
        # Wake word
        self.var_wake_model = tk.StringVar(value=core.wake_label(core.DEFAULT_WAKE_MODEL))
        self.var_wake_phrase = tk.StringVar(value=core.DEFAULT_WAKE_PHRASE)
        self.var_wake_model_path = tk.StringVar(value="")
        # Voice filter (UI only; not persisted)
        self.var_voice_gender = tk.StringVar(value=VOICE_GENDER_ALL)
        # Access switches
        self.var_access: dict[str, tk.BooleanVar] = {
            key: tk.BooleanVar(value=True) for key, _field, _title, _hint in ACCESS_SPECS
        }
        # Integrations
        self.var_spotify_enabled = tk.BooleanVar(value=False)
        self.var_spotify_client_id = tk.StringVar(value="")
        self.var_spotify_redirect = tk.StringVar(value=core.DEFAULT_SPOTIFY_REDIRECT_URI)
        self.var_discord_enabled = tk.BooleanVar(value=True)
        self.var_discord_mute_hotkey = tk.StringVar(value=core.DEFAULT_DISCORD_MUTE_HOTKEY)
        self.var_discord_deafen_hotkey = tk.StringVar(value=core.DEFAULT_DISCORD_DEAFEN_HOTKEY)
        self.var_discord_rpc_enabled = tk.BooleanVar(value=False)
        self.var_discord_client_id = tk.StringVar(value="")
        self.var_discord_bot_enabled = tk.BooleanVar(value=False)
        # Write-only: never loaded from disk and never part of _collect().
        self.var_discord_bot_token = tk.StringVar(value="")
        self.var_discord_default_guild = tk.StringVar(value="")
        # Custom OpenAI-compatible API & model (key is write-only like above)
        self.var_custom_api_enabled = tk.BooleanVar(value=False)
        self.var_custom_api_base_url = tk.StringVar(value="")
        self.var_custom_api_model = tk.StringVar(value="")
        self.var_custom_api_key = tk.StringVar(value="")
        self.var_ide_enabled = tk.BooleanVar(value=True)
        self.var_default_ide = tk.StringVar(value=core.ide_label(core.DEFAULT_IDE))
        self.var_custom_ide_name = tk.StringVar(value="")
        self.var_custom_ide_path = tk.StringVar(value="")
        self.var_projects_dir = tk.StringVar(value="")
        self._form_vars = [
            self.var_mic,
            self.var_threshold,
            self.var_gain,
            self.var_light,
            self.var_big,
            self.var_vision,
            self.var_voice,
            self.var_speed,
            self.var_cloud,
            self.var_local_only,
            self.var_dryrun,
            self.var_idle,
            self.var_autostart,
            self.var_assistant_name,
            self.var_personality,
            self.var_wake_model,
            self.var_wake_phrase,
            self.var_wake_model_path,
            *self.var_access.values(),
            self.var_spotify_enabled,
            self.var_spotify_client_id,
            self.var_spotify_redirect,
            self.var_discord_enabled,
            self.var_discord_mute_hotkey,
            self.var_discord_deafen_hotkey,
            self.var_discord_rpc_enabled,
            self.var_discord_client_id,
            self.var_discord_bot_enabled,
            self.var_discord_default_guild,
            self.var_custom_api_enabled,
            self.var_custom_api_base_url,
            self.var_custom_api_model,
            self.var_ide_enabled,
            self.var_default_ide,
            self.var_custom_ide_name,
            self.var_custom_ide_path,
            self.var_projects_dir,
        ]
        self._slider_vars = {
            "threshold": self.var_threshold,
            "gain": self.var_gain,
            "speed": self.var_speed,
            "idle": self.var_idle,
        }

    # ------------------------------------------------------------------
    # layout: sidebar + main area + footer
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(2, weight=1)

        sidebar = tk.Frame(self, bg=COLORS["sidebar"], width=212)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.pack_propagate(False)

        divider = tk.Frame(self, bg=COLORS["border"], width=1)
        divider.grid(row=0, column=1, sticky="ns")

        # brand
        brand = tk.Frame(sidebar, bg=COLORS["sidebar"])
        brand.pack(fill="x", padx=18, pady=(20, 22))
        logo_photo = None
        logo_path = self.paths.icon_file.parent / "logo-72.png"
        if logo_path.is_file():
            try:
                logo_photo = tk.PhotoImage(file=str(logo_path)).subsample(2)
            except (tk.TclError, OSError):
                logo_photo = None
        if logo_photo is not None:
            self._brand_logo_photo = logo_photo
            tk.Label(
                brand, image=logo_photo, bg=COLORS["sidebar"], bd=0
            ).pack(side="left")
        else:
            logo = tk.Canvas(
                brand, width=36, height=36, bg=COLORS["sidebar"], highlightthickness=0, bd=0
            )
            logo.pack(side="left")
            logo.create_oval(1, 1, 35, 35, fill="#2563eb", outline="")
            logo.create_oval(2, 2, 34, 34, fill=COLORS["accent"], outline="")
            logo.create_oval(25, 3, 34, 12, fill="#fde047", outline=COLORS["sidebar"], width=1)
            logo.create_text(17, 19, text="J", fill=COLORS["accent_text"], font=(FONT, 16, "bold"))
        brand_text = tk.Frame(brand, bg=COLORS["sidebar"])
        brand_text.pack(side="left", padx=(10, 0))
        tk.Label(
            brand_text,
            text="JARVIS PILOT",
            bg=COLORS["sidebar"],
            fg=COLORS["text"],
            font=(FONT, 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            brand_text,
            text="SETTINGS",
            bg=COLORS["sidebar"],
            fg=COLORS["faint"],
            font=(FONT, 8, "bold"),
        ).pack(anchor="w", pady=(1, 0))

        # navigation
        nav = tk.Frame(sidebar, bg=COLORS["sidebar"])
        nav.pack(fill="x", padx=10, pady=(2, 0))
        for key, label in NAV_ITEMS:
            item = NavItem(nav, label, lambda name=key: self.show_page(name))
            item.pack(fill="x", pady=2)
            self._nav[key] = item

        # sidebar footer
        bottom = tk.Frame(sidebar, bg=COLORS["sidebar"])
        bottom.pack(side="bottom", fill="x", padx=20, pady=18)
        tk.Label(
            bottom,
            text=f"Version {core.APP_VERSION}",
            bg=COLORS["sidebar"],
            fg=COLORS["faint"],
            font=F_SMALL_BOLD,
        ).pack(anchor="w")
        tk.Label(
            bottom,
            text="Local-first · Apache-2.0",
            bg=COLORS["sidebar"],
            fg=COLORS["faint"],
            font=F_SMALL,
        ).pack(anchor="w", pady=(2, 0))

        # main column
        main = tk.Frame(self, bg=COLORS["bg"])
        main.grid(row=0, column=2, sticky="nsew")
        main.grid_rowconfigure(0, weight=1)
        main.grid_columnconfigure(0, weight=1)
        self._page_container = tk.Frame(main, bg=COLORS["bg"])
        self._page_container.grid(row=0, column=0, sticky="nsew")
        self._page_container.grid_rowconfigure(0, weight=1)
        self._page_container.grid_columnconfigure(0, weight=1)

        tk.Frame(main, bg=COLORS["border"], height=1).grid(row=1, column=0, sticky="ew")
        footer = tk.Frame(main, bg=COLORS["footer"])
        footer.grid(row=2, column=0, sticky="ew")

        left = tk.Frame(footer, bg=COLORS["footer"])
        left.pack(side="left", padx=24, pady=12)
        self._status_dot = tk.Label(
            left, text="●", bg=COLORS["footer"], fg=COLORS["muted"], font=(FONT, 9)
        )
        self._status_dot.pack(side="left")
        self._status_label = tk.Label(
            left,
            text=self._status_text,
            bg=COLORS["footer"],
            fg=COLORS["muted"],
            font=F_SMALL,
        )
        self._status_label.pack(side="left", padx=(7, 0))

        right = tk.Frame(footer, bg=COLORS["footer"])
        right.pack(side="right", padx=20, pady=10)
        self._save_button = FlatButton(
            right, "Save changes", lambda: self._save(), kind="secondary", padx=16, pady=8
        )
        self._save_button.pack(side="left", padx=(0, 8))
        self._save_restart_button = FlatButton(
            right,
            "Save & Restart Jarvis",
            self._on_save_restart,
            kind="primary",
            padx=18,
            pady=8,
        )
        self._save_restart_button.pack(side="left")

    # ------------------------------------------------------------------
    # page builders
    # ------------------------------------------------------------------

    def _new_page(self, key: str) -> tk.Frame:
        area = ScrollArea(self._page_container, bg=COLORS["bg"])
        area.grid(row=0, column=0, sticky="nsew")
        self._pages[key] = area
        return area.inner

    def _page_header(self, parent: tk.Frame, title: str, subtitle: str) -> None:
        header = tk.Frame(parent, bg=COLORS["bg"])
        header.pack(fill="x", padx=28, pady=(22, 4))
        tk.Label(
            header, text=title, bg=COLORS["bg"], fg=COLORS["text"], font=F_TITLE
        ).pack(anchor="w")
        subtitle_label = tk.Label(
            header,
            text=subtitle,
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            font=F_SUBTITLE,
            justify="left",
        )
        subtitle_label.pack(fill="x", anchor="w", pady=(4, 0))
        auto_wrap(subtitle_label, header, margin=2)

    def _build_pages(self) -> None:
        self._build_overview(self._new_page("overview"))
        self._build_assistant_page(self._new_page("assistant"))
        self._build_wake_page(self._new_page("wake"))
        self._build_voice_page(self._new_page("voice"))
        self._build_access_page(self._new_page("access"))
        self._build_integrations_page(self._new_page("integrations"))
        self._build_models_page(self._new_page("models"))
        self._build_behavior_page(self._new_page("behavior"))
        self._build_diagnostics_page(self._new_page("diagnostics"))

    def _separator(self, parent: tk.Frame, row: int, *, pady: int = 14) -> None:
        tk.Frame(parent, bg=COLORS["border"], height=1).grid(
            row=row, column=0, sticky="ew", pady=pady
        )

    def _section_label(self, parent: tk.Frame, text: str) -> tk.Label:
        return tk.Label(
            parent, text=text, bg=COLORS["card"], fg=COLORS["text"], font=F_SECTION
        )

    def _slider_block(
        self,
        parent: tk.Frame,
        row: int,
        *,
        title: str,
        hint: str,
        variable: tk.DoubleVar,
        minimum: float,
        maximum: float,
        step: float,
        value_key: str,
    ) -> None:
        block = tk.Frame(parent, bg=COLORS["card"])
        block.grid(row=row, column=0, sticky="ew")
        block.grid_columnconfigure(0, weight=1)
        tk.Label(
            block, text=title, bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).grid(row=0, column=0, sticky="w")
        hint_label = auto_wrap(
            tk.Label(
                block,
                text=hint,
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            block,
            margin=2,
        )
        hint_label.grid(row=1, column=0, sticky="w", pady=(2, 8))
        controls = tk.Frame(block, bg=COLORS["card"])
        controls.grid(row=2, column=0, sticky="ew")
        Slider(
            controls,
            variable,
            minimum=minimum,
            maximum=maximum,
            step=step,
            width=340,
            bg=COLORS["card"],
        ).pack(side="left")
        value = tk.Label(
            controls, text="", bg=COLORS["card"], fg=COLORS["accent"], font=F_BODY_BOLD
        )
        value.pack(side="left", padx=(14, 0))
        self._slider_labels[value_key] = value

    def _toggle_row(
        self,
        parent: tk.Frame,
        row: int,
        *,
        title: str,
        hint: str,
        variable: tk.BooleanVar,
    ) -> ToggleSwitch:
        frame = tk.Frame(parent, bg=COLORS["card"])
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)
        left = tk.Frame(frame, bg=COLORS["card"])
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(
            left, text=title, bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(anchor="w")
        hint_label = auto_wrap(
            tk.Label(
                left,
                text=hint,
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            left,
            margin=2,
        )
        hint_label.pack(anchor="w", pady=(2, 0))
        switch = ToggleSwitch(frame, variable, bg=COLORS["card"])
        switch.grid(row=0, column=1, sticky="e", padx=(18, 0))
        return switch

    def _model_row(
        self,
        parent: tk.Frame,
        row: int,
        *,
        title: str,
        hint: str,
        variable: tk.StringVar,
    ) -> ttk.Combobox:
        frame = tk.Frame(parent, bg=COLORS["card"])
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)
        left = tk.Frame(frame, bg=COLORS["card"])
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(
            left, text=title, bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(anchor="w")
        hint_label = auto_wrap(
            tk.Label(
                left,
                text=hint,
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            left,
            margin=2,
        )
        hint_label.pack(anchor="w", pady=(2, 0))
        combo = make_combobox(frame, variable, width=24)
        combo.grid(row=0, column=1, sticky="e", padx=(18, 0))
        return combo

    def _make_entry(
        self,
        parent: tk.Misc,
        variable: tk.StringVar,
        *,
        width: int = 30,
        show: str | None = None,
    ) -> tk.Entry:
        return tk.Entry(
            parent,
            textvariable=variable,
            width=width,
            show=show or "",
            bg=COLORS["input"],
            fg=COLORS["text"],
            insertbackground=COLORS["text"],
            disabledbackground=COLORS["card"],
            disabledforeground=COLORS["faint"],
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["accent"],
            font=F_BODY,
        )

    def _entry_row(
        self,
        parent: tk.Frame,
        row: int,
        *,
        title: str,
        hint: str,
        variable: tk.StringVar,
        width: int = 30,
        buttons: list[tuple[str, object, str]] | None = None,
        show: str | None = None,
    ) -> tuple[tk.Entry, list[tk.Button]]:
        frame = tk.Frame(parent, bg=COLORS["card"])
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)
        left = tk.Frame(frame, bg=COLORS["card"])
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(
            left, text=title, bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(anchor="w")
        hint_label = auto_wrap(
            tk.Label(
                left,
                text=hint,
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            left,
            margin=2,
        )
        hint_label.pack(anchor="w", pady=(2, 0))
        right = tk.Frame(frame, bg=COLORS["card"])
        right.grid(row=0, column=1, sticky="e", padx=(18, 0))
        entry = self._make_entry(right, variable, width=width, show=show)
        entry.pack(side="left", ipady=4)
        created: list[tk.Button] = []
        for label, command, kind in buttons or []:
            button = FlatButton(
                right, label, command, kind=kind, padx=10, pady=5, font=F_SMALL_BOLD
            )
            button.pack(side="left", padx=(8, 0))
            created.append(button)
        return entry, created

    def _tip_banner(self, parent: tk.Frame, text: str, *, pady=(16, 24)) -> None:
        tip = tk.Frame(
            parent,
            bg=COLORS["accent_soft"],
            highlightbackground=COLORS["accent_soft_border"],
            highlightthickness=1,
        )
        tip.pack(fill="x", padx=28, pady=pady)
        label = auto_wrap(
            tk.Label(
                tip,
                text=text,
                bg=COLORS["accent_soft"],
                fg="#9fd8f5",
                font=F_SMALL,
                justify="left",
                padx=14,
                pady=11,
                anchor="w",
            ),
            tip,
            margin=30,
        )
        label.pack(fill="x")

    # -- overview ------------------------------------------------------

    def _status_card(
        self,
        parent: tk.Frame,
        column: int,
        *,
        title: str,
        subtitle: str,
        actions: bool = False,
    ) -> dict:
        outer, inner = make_card(parent, padx=16, pady=14)
        outer.grid(
            row=0, column=column, sticky="nsew", padx=(0, 0 if column == 2 else 12)
        )
        tk.Label(
            inner, text=title, bg=COLORS["card"], fg=COLORS["faint"], font=F_MICRO
        ).pack(anchor="w")
        row = tk.Frame(inner, bg=COLORS["card"])
        row.pack(anchor="w", pady=(8, 4))
        dot = tk.Canvas(
            row, width=12, height=12, bg=COLORS["card"], highlightthickness=0, bd=0
        )
        dot.pack(side="left", padx=(0, 8))
        dot_item = dot.create_oval(2, 2, 10, 10, fill=COLORS["faint"], outline="")
        status = tk.Label(
            row, text="—", bg=COLORS["card"], fg=COLORS["text"], font=F_STATUS
        )
        status.pack(side="left")
        sub = auto_wrap(
            tk.Label(
                inner,
                text=subtitle,
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        sub.pack(anchor="w", fill="x")
        buttons = None
        if actions:
            buttons = tk.Frame(inner, bg=COLORS["card"])
            buttons.pack(anchor="w", pady=(12, 0))
            start = FlatButton(
                buttons, "Start Jarvis", self._on_start, kind="primary",
                padx=12, pady=5, font=F_SMALL_BOLD,
            )
            start.pack(side="left", padx=(0, 8))
            stop = FlatButton(
                buttons, "Stop", self._on_stop, kind="secondary",
                padx=12, pady=5, font=F_SMALL_BOLD,
            )
            stop.pack(side="left")
            self._start_button = start
            self._stop_button = stop
        return {"canvas": dot, "dot": dot_item, "status": status, "sub": sub}

    def _build_overview(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Overview",
            "Your local voice assistant at a glance. Changes apply when Jarvis restarts.",
        )
        cards = tk.Frame(parent, bg=COLORS["bg"])
        cards.pack(fill="x", padx=28, pady=(14, 0))
        for column in range(3):
            cards.grid_columnconfigure(column, weight=1, uniform="overview")
        self._listener_card = self._status_card(
            cards, 0, title="VOICE LISTENER", subtitle="Checking status…", actions=True
        )
        self._router_card = self._status_card(
            cards, 1, title="LLM ROUTER", subtitle="Checking status…"
        )
        self._ollama_card = self._status_card(
            cards, 2, title="OLLAMA", subtitle="Checking status…"
        )

        outer, inner = make_card(parent, padx=18, pady=16)
        outer.pack(fill="x", padx=28, pady=(16, 0))
        tk.Label(
            inner,
            text="ACTIVE CONFIGURATION",
            bg=COLORS["card"],
            fg=COLORS["faint"],
            font=F_MICRO,
        ).pack(anchor="w")
        grid = tk.Frame(inner, bg=COLORS["card"])
        grid.pack(fill="x", pady=(10, 0))
        grid.grid_columnconfigure(0, weight=1, uniform="summary")
        grid.grid_columnconfigure(1, weight=1, uniform="summary")
        items = [
            ("assistant", "Assistant"),
            ("wake", "Wake word"),
            ("voice", "Voice"),
            ("mic", "Microphone"),
            ("light", "Everyday model"),
            ("big", "Reasoning model"),
            ("vision", "Screen vision model"),
            ("mode", "Mode"),
            ("access", "Access"),
            ("integrations", "Integrations"),
        ]
        for index, (key, label) in enumerate(items):
            row, column = divmod(index, 2)
            cell = tk.Frame(grid, bg=COLORS["card"])
            cell.grid(
                row=row,
                column=column,
                sticky="new",
                padx=(0, 24) if column == 0 else (24, 0),
                pady=8,
            )
            tk.Label(
                cell, text=label.upper(), bg=COLORS["card"], fg=COLORS["faint"], font=F_MICRO
            ).pack(anchor="w")
            value = auto_wrap(
                tk.Label(
                    cell,
                    text="—",
                    bg=COLORS["card"],
                    fg=COLORS["text"],
                    font=F_BODY_BOLD,
                    justify="left",
                ),
                cell,
                margin=2,
                minimum=160,
            )
            value.pack(anchor="w", fill="x", pady=(3, 0))
            self._summary_labels[key] = value

        tip = tk.Frame(
            parent,
            bg=COLORS["accent_soft"],
            highlightbackground=COLORS["accent_soft_border"],
            highlightthickness=1,
        )
        tip.pack(fill="x", padx=28, pady=(16, 24))
        tip_label = auto_wrap(
            tk.Label(
                tip,
                text="Most settings take effect when Jarvis restarts. Use “Save & Restart Jarvis” "
                "to apply them immediately; voice commands keep working with any unsaved edits.",
                bg=COLORS["accent_soft"],
                fg="#9fd8f5",
                font=F_SMALL,
                justify="left",
                padx=14,
                pady=11,
                anchor="w",
            ),
            tip,
            margin=30,
        )
        tip_label.pack(fill="x")

    # -- assistant -----------------------------------------------------

    def _build_assistant_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Assistant",
            "Give your assistant a name and a personality. These shape how it introduces "
            "itself and speaks with you.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Identity").grid(
            row=0, column=0, sticky="w", pady=(0, 12)
        )
        self._entry_row(
            inner,
            1,
            title="Assistant name",
            hint="Used when Jarvis refers to itself and in the wake hint. Default: Jarvis.",
            variable=self.var_assistant_name,
            width=24,
        )
        self._separator(inner, 2, pady=16)
        self._personality_combo = self._model_row(
            inner,
            3,
            title="Personality preset",
            hint="Sets the tone of spoken replies. Every preset can be combined with "
            "your own custom instructions below.",
            variable=self.var_personality,
        )
        self._personality_desc = auto_wrap(
            tk.Label(
                inner,
                text="",
                bg=COLORS["card"],
                fg=COLORS["accent"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        self._personality_desc.grid(row=4, column=0, sticky="w", pady=(8, 0))
        self._separator(inner, 5, pady=16)

        block = tk.Frame(inner, bg=COLORS["card"])
        block.grid(row=6, column=0, sticky="ew")
        block.grid_columnconfigure(0, weight=1)
        head = tk.Frame(block, bg=COLORS["card"])
        head.grid(row=0, column=0, sticky="ew")
        tk.Label(
            head, text="Custom instructions", bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(side="left")
        self._instructions_count = tk.Label(
            head,
            text=f"0 / {core.INSTRUCTIONS_MAX}",
            bg=COLORS["card"],
            fg=COLORS["faint"],
            font=F_SMALL,
        )
        self._instructions_count.pack(side="right")
        hint_label = auto_wrap(
            tk.Label(
                block,
                text="Optional. Tell Jarvis how to speak, what to call you, or any standing "
                "preferences. Required when you choose the Custom only preset.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            block,
            margin=2,
        )
        hint_label.grid(row=1, column=0, sticky="w", pady=(2, 8))
        text_frame = tk.Frame(
            block,
            bg=COLORS["input"],
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["accent"],
            highlightthickness=1,
        )
        text_frame.grid(row=2, column=0, sticky="ew")
        text = tk.Text(
            text_frame,
            height=6,
            bg=COLORS["input"],
            fg=COLORS["text"],
            insertbackground=COLORS["text"],
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=F_BODY,
            wrap="word",
            padx=10,
            pady=8,
        )
        text.pack(fill="both", expand=True)
        self._instructions_text = text

        self._tip_banner(
            parent,
            "Your existing custom system prompt is kept as-is; the assistant name and "
            "personality are added as a short block after it. Changes apply after Jarvis restarts.",
        )

    # -- wake word -----------------------------------------------------

    def _build_wake_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Wake Word",
            "Choose the phrase that wakes Jarvis while it is idle. Sensitivity, microphone "
            "gain and voice live under Voice & Mic.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Wake word").grid(row=0, column=0, sticky="w")
        desc = auto_wrap(
            tk.Label(
                inner,
                text="Pick a ready-made openWakeWord wake word, or use your own custom model. "
                "Ready-made choices other than Hey Jarvis download once on first restart "
                "(internet needed once).",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        desc.grid(row=1, column=0, sticky="w", pady=(4, 12))
        self._wake_combo = self._model_row(
            inner,
            2,
            title="Wake word",
            hint="While idle, Jarvis listens only for this wake word. Default: Hey Jarvis.",
            variable=self.var_wake_model,
        )
        self._wake_preview_label = tk.Label(
            inner,
            text="",
            bg=COLORS["card"],
            fg=COLORS["accent"],
            font=F_SMALL_BOLD,
        )
        self._wake_preview_label.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self._separator(inner, 4, pady=16)

        self._section_label(inner, "Custom wake word").grid(row=5, column=0, sticky="w")
        custom_desc = auto_wrap(
            tk.Label(
                inner,
                text="Choose “Custom openWakeWord model” above to use these fields. A custom "
                "phrase needs an openWakeWord model file trained for that exact phrase "
                "(.onnx or .tflite).",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        custom_desc.grid(row=6, column=0, sticky="w", pady=(4, 12))
        self._wake_phrase_entry, _ = self._entry_row(
            inner,
            7,
            title="Spoken wake phrase",
            hint="What you say to wake Jarvis. Used for the on-screen hint and speech "
            "recognition hints, for example “Computer”.",
            variable=self.var_wake_phrase,
            width=26,
        )
        self._separator(inner, 8, pady=12)
        self._wake_path_entry, wake_buttons = self._entry_row(
            inner,
            9,
            title="Model file",
            hint="openWakeWord model trained for your phrase (.onnx or .tflite).",
            variable=self.var_wake_model_path,
            width=24,
            buttons=[("Browse…", self._browse_wake_model, "secondary")],
        )
        self._wake_path_browse = wake_buttons[0] if wake_buttons else None
        self._tip_banner(
            parent,
            "Save, then click “Save & Restart Jarvis” to apply a new wake word. A custom "
            "model that is missing or invalid falls back to Hey Jarvis and is noted in the "
            "listener log.",
        )

    # -- access --------------------------------------------------------

    def _build_access_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Access",
            "Decide which abilities your assistant has. Turning a switch off hides those tools "
            "from the AI and blocks the matching spoken commands.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Capabilities").grid(
            row=0, column=0, sticky="w", pady=(0, 4)
        )
        row = 1
        for index, (key, _field, title, hint) in enumerate(ACCESS_SPECS):
            if index:
                self._separator(inner, row, pady=13)
                row += 1
            self._toggle_row(
                inner,
                row,
                title=title,
                hint=hint,
                variable=self.var_access[key],
            )
            row += 1
        self._tip_banner(
            parent,
            "Access changes take effect after Jarvis restarts. Confirmations still apply to "
            "sensitive actions whenever a capability is on.",
        )

    # -- integrations --------------------------------------------------

    def _build_integrations_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Integrations",
            "Optional add-ons: control Spotify playback, mute or deafen Discord, and open "
            "coding projects in your IDE.",
        )

        # Spotify card
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Spotify").grid(row=0, column=0, sticky="w", pady=(0, 10))
        self._toggle_row(
            inner,
            1,
            title="Enable Spotify commands",
            hint="Say “play <song> on Spotify”, “pause Spotify”, “next song on Spotify” or "
            "“what's playing on Spotify”.",
            variable=self.var_spotify_enabled,
        )
        self._separator(inner, 2, pady=14)
        self._entry_row(
            inner,
            3,
            title="Spotify Client ID",
            hint="From your own free Spotify developer app. Only the Client ID is needed; "
            "no client secret is stored.",
            variable=self.var_spotify_client_id,
            width=32,
        )
        link_row = tk.Frame(inner, bg=COLORS["card"])
        link_row.grid(row=4, column=0, sticky="w", pady=(6, 0))
        FlatButton(
            link_row,
            "Open Spotify Developer Dashboard",
            self._open_spotify_dashboard,
            kind="ghost",
            padx=10,
            pady=4,
            font=F_SMALL_BOLD,
        ).pack(side="left")
        self._separator(inner, 5, pady=12)
        self._entry_row(
            inner,
            6,
            title="Redirect URI",
            hint="Add this exact address as a Redirect URI in your Spotify app. "
            f"Default: {core.DEFAULT_SPOTIFY_REDIRECT_URI}",
            variable=self.var_spotify_redirect,
            width=32,
        )
        self._separator(inner, 7, pady=14)
        conn = tk.Frame(inner, bg=COLORS["card"])
        conn.grid(row=8, column=0, sticky="ew")
        conn.grid_columnconfigure(0, weight=1)
        left = tk.Frame(conn, bg=COLORS["card"])
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(
            left, text="Connection", bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(anchor="w")
        self._spotify_status_label = auto_wrap(
            tk.Label(
                left,
                text="Not connected",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            left,
            margin=2,
        )
        self._spotify_status_label.pack(anchor="w", pady=(2, 0))
        btns = tk.Frame(conn, bg=COLORS["card"])
        btns.grid(row=0, column=1, sticky="e", padx=(18, 0))
        self._spotify_connect_button = FlatButton(
            btns,
            "Connect Spotify",
            self._on_spotify_connect,
            kind="primary",
            padx=12,
            pady=6,
            font=F_SMALL_BOLD,
        )
        self._spotify_connect_button.pack(side="left", padx=(0, 8))
        self._spotify_disconnect_button = FlatButton(
            btns,
            "Disconnect",
            self._on_spotify_disconnect,
            kind="secondary",
            padx=12,
            pady=6,
            font=F_SMALL_BOLD,
        )
        self._spotify_disconnect_button.pack(side="left")
        spotify_note = auto_wrap(
            tk.Label(
                inner,
                text="Playback control needs Spotify Premium and an active Spotify player; "
                "free accounts can connect, but Spotify may refuse playback commands. "
                "Authorization opens in your browser. Tokens stay on this PC and are never shown.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        spotify_note.grid(row=9, column=0, sticky="w", pady=(12, 0))

        # Discord card
        outer2, inner2 = make_card(parent)
        outer2.pack(fill="x", padx=28, pady=(16, 0))
        inner2.grid_columnconfigure(0, weight=1)
        self._section_label(inner2, "Discord").grid(row=0, column=0, sticky="w", pady=(0, 10))
        self._toggle_row(
            inner2,
            1,
            title="Enable Discord commands",
            hint="Say “mute Discord”, “unmute Discord”, “deafen on Discord” or “undeafen on "
            "Discord”. Jarvis brings Discord to the front and presses your mute or deafen "
            "hotkey — no bot token or account login needed.",
            variable=self.var_discord_enabled,
        )
        self._separator(inner2, 2, pady=14)
        self._entry_row(
            inner2,
            3,
            title="Mute hotkey",
            hint="Discord's default is Ctrl+Shift+M. Use the same combination you set in "
            "Discord → User Settings → Keybinds.",
            variable=self.var_discord_mute_hotkey,
            width=18,
        )
        self._separator(inner2, 4, pady=10)
        self._entry_row(
            inner2,
            5,
            title="Deafen hotkey",
            hint="Discord's default is Ctrl+Shift+D. Modifiers (Ctrl, Alt, Shift, Win) "
            "plus one letter or number.",
            variable=self.var_discord_deafen_hotkey,
            width=18,
        )
        self._separator(inner2, 6, pady=14)
        self._toggle_row(
            inner2,
            7,
            title="Full Discord RPC control (optional)",
            hint="Uses your own Discord Developer app to control Discord's state: join or "
            "leave voice channels, exact mute/deafen, call and mic volume, push-to-talk, "
            "camera, screen share and soundboard — with hotkey fallback for mute/deafen.",
            variable=self.var_discord_rpc_enabled,
        )
        self._entry_row(
            inner2,
            8,
            title="Discord Client ID (Application ID)",
            hint="From the Discord Developer Portal → your app → General Information. "
            "In the same app: OAuth2 → add exactly http://127.0.0.1 as the first redirect "
            "URI (no trailing slash) and turn on Public Client, then copy the Application "
            "ID here. Only the Client ID is stored — no client secret.",
            variable=self.var_discord_client_id,
            width=26,
            buttons=[("Open Developer Portal", self._open_discord_portal, "ghost")],
        )
        dconn = tk.Frame(inner2, bg=COLORS["card"])
        dconn.grid(row=9, column=0, sticky="ew", pady=(10, 0))
        dconn.grid_columnconfigure(0, weight=1)
        dleft = tk.Frame(dconn, bg=COLORS["card"])
        dleft.grid(row=0, column=0, sticky="ew")
        tk.Label(
            dleft, text="Connection", bg=COLORS["card"], fg=COLORS["text"], font=F_BODY_BOLD
        ).pack(anchor="w")
        self._discord_status_label = auto_wrap(
            tk.Label(
                dleft,
                text="Not connected",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            dleft,
            margin=2,
        )
        self._discord_status_label.pack(anchor="w", pady=(2, 0))
        dbtns = tk.Frame(dconn, bg=COLORS["card"])
        dbtns.grid(row=0, column=1, sticky="e", padx=(18, 0))
        self._discord_connect_button = FlatButton(
            dbtns,
            "Connect Discord",
            self._on_discord_connect,
            kind="primary",
            padx=12,
            pady=6,
            font=F_SMALL_BOLD,
        )
        self._discord_connect_button.pack(side="left", padx=(0, 8))
        self._discord_disconnect_button = FlatButton(
            dbtns,
            "Disconnect",
            self._on_discord_disconnect,
            kind="secondary",
            padx=12,
            pady=6,
            font=F_SMALL_BOLD,
        )
        self._discord_disconnect_button.pack(side="left")
        self._separator(inner2, 10, pady=14)
        self._toggle_row(
            inner2,
            11,
            title="Discord bot actions (optional)",
            hint="Send and read channel messages, create invites, delete the bot's last "
            "message, create text or voice channels, and list servers and channels. "
            "Requires your own bot token. A bot cannot change your account status (online, "
            "idle, DND), control your local mute, or read your DMs.",
            variable=self.var_discord_bot_enabled,
        )
        self._discord_bot_token_entry, bot_buttons = self._entry_row(
            inner2,
            12,
            title="Discord bot token",
            hint="Discord Developer Portal → your app → Bot → Reset Token. Stored privately "
            "in discord_bot_token.json on this PC; never shown again, never written to "
            "integrations.json, logs, or spoken replies.",
            variable=self.var_discord_bot_token,
            width=34,
            show="\u2022",
            buttons=[("Clear token", self._on_discord_clear_bot_token, "secondary")],
        )
        self._discord_bot_clear_button = bot_buttons[0] if bot_buttons else None
        self._discord_bot_status_label = auto_wrap(
            tk.Label(
                inner2,
                text="",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner2,
            margin=2,
        )
        self._discord_bot_status_label.grid(row=13, column=0, sticky="w", pady=(8, 0))
        self._separator(inner2, 14, pady=14)
        self._entry_row(
            inner2,
            15,
            title="Default Discord server (optional)",
            hint="Server name or ID used when a bot command doesn't name one. Leave blank "
            "to use the only server the bot is in, or to be asked when there are several.",
            variable=self.var_discord_default_guild,
            width=24,
        )
        invite_row = tk.Frame(inner2, bg=COLORS["card"])
        invite_row.grid(row=16, column=0, sticky="w", pady=(10, 0))
        FlatButton(
            invite_row,
            "Copy bot invite link",
            self._copy_bot_invite,
            kind="ghost",
            padx=10,
            pady=5,
            font=F_SMALL_BOLD,
        ).pack(side="left")
        discord_note = auto_wrap(
            tk.Label(
                inner2,
                text="Hotkeys are toggles: saying “mute” while already muted unmutes. "
                "RPC authorization opens a prompt in the Discord desktop app; the bridge "
                "stays running while full RPC control is on so Discord keeps your voice "
                "settings. For the prompt to work, http://127.0.0.1 must be the first "
                "redirect URI under OAuth2 → Redirects, Public Client must be on, and "
                "your Discord account must be added under App Testers. "
                "The bot invite link requests permissions 76817 (View Channels, "
                "Send Messages, Manage Messages, Read Message History, Manage Channels, "
                "Create Invite). Tokens stay on this PC and are never shown.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner2,
            margin=2,
        )
        discord_note.grid(row=17, column=0, sticky="w", pady=(10, 0))

        # Coding IDEs card
        outer3, inner3 = make_card(parent)
        outer3.pack(fill="x", padx=28, pady=(16, 24))
        inner3.grid_columnconfigure(0, weight=1)
        self._section_label(inner3, "Coding IDEs").grid(row=0, column=0, sticky="w", pady=(0, 10))
        self._toggle_row(
            inner3,
            1,
            title="Enable IDE and project commands",
            hint="Say “open project Alpha”, “open project Alpha in IntelliJ” or "
            "“open workspace in VS Code”.",
            variable=self.var_ide_enabled,
        )
        self._separator(inner3, 2, pady=14)
        self._default_ide_combo = self._model_row(
            inner3,
            3,
            title="Default IDE",
            hint="Auto picks the first installed IDE: VS Code, Cursor, IntelliJ IDEA, "
            "PyCharm, Android Studio, then Notepad++.",
            variable=self.var_default_ide,
        )
        self._separator(inner3, 4, pady=12)
        self._entry_row(
            inner3,
            5,
            title="Projects folder",
            hint="Where your coding projects live, one folder per project. Leave empty to use "
            "JarvisWorkspace\\projects.",
            variable=self.var_projects_dir,
            width=26,
            buttons=[("Browse…", self._browse_projects_dir, "secondary")],
        )
        self._separator(inner3, 6, pady=12)
        self._custom_ide_name_entry, _ = self._entry_row(
            inner3,
            7,
            title="Custom IDE name",
            hint="Shown in replies when using a custom IDE. Example: Windsurf.",
            variable=self.var_custom_ide_name,
            width=26,
        )
        self._separator(inner3, 8, pady=12)
        self._custom_ide_path_entry, custom_buttons = self._entry_row(
            inner3,
            9,
            title="Custom IDE executable",
            hint="Full path to the .exe (or .cmd) used when Default IDE is Custom IDE.",
            variable=self.var_custom_ide_path,
            width=24,
            buttons=[("Browse…", self._browse_custom_ide, "secondary")],
        )
        self._custom_ide_browse = custom_buttons[0] if custom_buttons else None
        self._separator(inner3, 10, pady=14)
        detect = tk.Frame(inner3, bg=COLORS["card"])
        detect.grid(row=11, column=0, sticky="ew")
        detect.grid_columnconfigure(0, weight=1)
        self._ide_status_label = auto_wrap(
            tk.Label(
                detect,
                text="Checking which IDEs are installed…",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            detect,
            margin=2,
        )
        self._ide_status_label.grid(row=0, column=0, sticky="w")
        FlatButton(
            detect, "Re-detect", self._probe_ides, kind="ghost", padx=10, pady=4, font=F_SMALL_BOLD
        ).grid(row=0, column=1, sticky="e", padx=(12, 0))

    # -- voice & mic ---------------------------------------------------

    def _build_voice_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Voice & Mic",
            "Tune how Jarvis hears you and how it sounds. Defaults work well on most PCs.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)

        head = tk.Frame(inner, bg=COLORS["card"])
        head.grid(row=0, column=0, sticky="ew")
        self._section_label(head, "Microphone").pack(side="left")
        FlatButton(
            head, "Refresh devices", self._refresh_devices, kind="ghost",
            padx=10, pady=4, font=F_SMALL_BOLD,
        ).pack(side="right")
        mic_desc = auto_wrap(
            tk.Label(
                inner,
                text="The microphone the wake listener listens to. Automatic prefers a connected "
                "headset, otherwise the Windows default input. Changes appear after restarting Jarvis.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        mic_desc.grid(row=1, column=0, sticky="w", pady=(2, 8))
        self._mic_combo = make_combobox(inner, self.var_mic, width=60)
        self._mic_combo.grid(row=2, column=0, sticky="ew")

        self._separator(inner, 3, pady=16)
        self._slider_block(
            inner, 4,
            title="Wake sensitivity",
            hint="How confident the wake model must be before Jarvis starts listening. "
            "Lower is more sensitive; higher is stricter. Default 0.35.",
            variable=self.var_threshold,
            minimum=core.WAKE_THRESHOLD_RANGE[0],
            maximum=core.WAKE_THRESHOLD_RANGE[1],
            step=0.01,
            value_key="threshold",
        )
        self._separator(inner, 5, pady=16)
        self._slider_block(
            inner, 6,
            title="Microphone gain",
            hint="Software boost applied to the mic before wake-word detection. "
            "Helps quiet headset microphones. Default 2.0×.",
            variable=self.var_gain,
            minimum=core.MIC_GAIN_RANGE[0],
            maximum=core.MIC_GAIN_RANGE[1],
            step=0.1,
            value_key="gain",
        )

        outer2, inner2 = make_card(parent)
        outer2.pack(fill="x", padx=28, pady=(16, 24))
        inner2.grid_columnconfigure(0, weight=1)
        self._section_label(inner2, "Voice").grid(row=0, column=0, sticky="w")
        voice_desc = auto_wrap(
            tk.Label(
                inner2,
                text="Kokoro voice used for spoken replies. Use the voice style filter to show "
                "male or female voices. bm_george is pre-downloaded; other voices download on "
                "first use (internet needed once).",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner2,
            margin=2,
        )
        voice_desc.grid(row=1, column=0, sticky="w", pady=(2, 8))
        gender_row = tk.Frame(inner2, bg=COLORS["card"])
        gender_row.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        tk.Label(
            gender_row,
            text="Voice style",
            bg=COLORS["card"],
            fg=COLORS["text"],
            font=F_BODY_BOLD,
        ).pack(side="left")
        self._gender_combo = make_combobox(gender_row, self.var_voice_gender, width=20)
        self._gender_combo["values"] = tuple(VOICE_GENDER_CHOICES)
        self._gender_combo.pack(side="right")
        self._voice_combo = make_combobox(inner2, self.var_voice, width=60)
        self._voice_combo.grid(row=3, column=0, sticky="ew")
        self._separator(inner2, 4, pady=16)
        self._slider_block(
            inner2, 5,
            title="Voice speed",
            hint="Kokoro speaking rate. 1.00× is the natural pace; lower is slower, higher is faster.",
            variable=self.var_speed,
            minimum=core.VOICE_SPEED_RANGE[0],
            maximum=core.VOICE_SPEED_RANGE[1],
            step=0.05,
            value_key="speed",
        )

    # -- models --------------------------------------------------------

    def _build_models_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Models",
            "Choose which local Ollama model handles each kind of request, or add your own "
            "OpenAI-compatible API and model.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)

        head = tk.Frame(inner, bg=COLORS["card"])
        head.grid(row=0, column=0, sticky="ew")
        self._section_label(head, "Local models").pack(side="left")
        FlatButton(
            head, "Refresh models", self._refresh_models, kind="ghost",
            padx=10, pady=4, font=F_SMALL_BOLD,
        ).pack(side="right")
        models_desc = auto_wrap(
            tk.Label(
                inner,
                text="Pick from the models installed in Ollama. Add more in a terminal with:  ollama pull <model>",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        models_desc.grid(row=1, column=0, sticky="w", pady=(2, 12))

        self._light_combo = self._model_row(
            inner, 2,
            title="Everyday model",
            hint="Fast chat, tools, and quick commands. Default qwen3.5:2b (about 2 GB VRAM).",
            variable=self.var_light,
        )
        self._separator(inner, 3, pady=12)
        self._big_combo = self._model_row(
            inner, 4,
            title="Reasoning model",
            hint="Loaded only for hard tasks: coding, documents, long prompts. "
            "Default qwen3.5:9b (about 6 GB VRAM).",
            variable=self.var_big,
        )
        self._separator(inner, 5, pady=12)
        self._vision_combo = self._model_row(
            inner, 6,
            title="Screen vision model",
            hint="Used when Jarvis looks at the screen to find buttons. "
            "Auto uses qwen3.5:2b when it is installed.",
            variable=self.var_vision,
        )
        self._models_info = auto_wrap(
            tk.Label(
                inner,
                text="Checking Ollama…",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        self._models_info.grid(row=7, column=0, sticky="w", pady=(12, 0))

        # Custom OpenAI-compatible API & model
        outer_custom, inner_custom = make_card(parent)
        outer_custom.pack(fill="x", padx=28, pady=(16, 0))
        inner_custom.grid_columnconfigure(0, weight=1)
        self._section_label(inner_custom, "Custom API & model (optional)").grid(
            row=0, column=0, sticky="w", pady=(0, 12)
        )
        self._toggle_row(
            inner_custom, 1,
            title="Use my custom API & model",
            hint="Connect any OpenAI-compatible chat completions API (OpenAI, Groq, "
            "DeepSeek, OpenRouter, LM Studio, vLLM, and others). When switched on, Jarvis "
            "sends chat requests to your API and falls back to local Ollama only if it fails. "
            "Turn on cloud tiers below to also allow Gemini and OpenRouter fallback.",
            variable=self.var_custom_api_enabled,
        )
        self._separator(inner_custom, 2, pady=14)
        self._entry_row(
            inner_custom, 3,
            title="API base URL",
            hint="Base URL ending in /v1 (or the full /chat/completions address). HTTPS is "
            "required; http:// is allowed only for localhost.",
            variable=self.var_custom_api_base_url,
            width=38,
        )
        self._separator(inner_custom, 4, pady=12)
        self._entry_row(
            inner_custom, 5,
            title="Model name",
            hint="Exact model ID from your provider, for example gpt-4o-mini, deepseek-chat, "
            "or llama-3.3-70b-versatile.",
            variable=self.var_custom_api_model,
            width=30,
        )
        self._separator(inner_custom, 6, pady=12)
        self._entry_row(
            inner_custom, 7,
            title="API key (optional)",
            hint="Stored privately in custom_api_key.json on this PC; never shown again, never "
            "written to integrations.json, logs, or spoken replies. Leave blank to keep a saved "
            "key. Not required for local servers without authentication.",
            variable=self.var_custom_api_key,
            width=34,
            show="\u2022",
            buttons=[("Clear key", self._on_custom_clear_api_key, "secondary")],
        )
        self._custom_key_label = auto_wrap(
            tk.Label(
                inner_custom,
                text="Custom API key: not set",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner_custom,
            margin=2,
        )
        self._custom_key_label.grid(row=8, column=0, sticky="w", pady=(8, 0))

        outer2, inner2 = make_card(parent)
        outer2.pack(fill="x", padx=28, pady=(16, 0))
        inner2.grid_columnconfigure(0, weight=1)
        self._section_label(inner2, "Cloud fallback (optional)").grid(
            row=0, column=0, sticky="w", pady=(0, 12)
        )
        self._toggle_row(
            inner2, 1,
            title="Enable cloud tiers",
            hint="Off by default. When enabled, requests may also fall back to Gemini, "
            "then OpenRouter, before staying local. Your custom API above, when switched on, "
            "is tried first. Requires your own API keys.",
            variable=self.var_cloud,
        )
        key_box = tk.Frame(inner2, bg=COLORS["card"])
        key_box.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        self._key_label = tk.Label(
            key_box,
            text="Checking cloud keys…",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=F_SMALL_BOLD,
            justify="left",
            anchor="w",
        )
        self._key_label.pack(anchor="w")
        key_hint = auto_wrap(
            tk.Label(
                key_box,
                text="Gemini and OpenRouter keys are read from Windows user environment "
                "variables or %USERPROFILE%\\.openjarvis\\.env. Your custom API key can be "
                "saved above. Keys are never shown, spoken, or logged here.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            key_box,
            margin=2,
        )
        key_hint.pack(anchor="w", fill="x", pady=(3, 0))
        self._separator(inner2, 3, pady=16)
        self._toggle_row(
            inner2, 4,
            title="Local-only mode",
            hint="When on, Jarvis ignores cloud fallback even if it is enabled above — "
            "the same as saying “go local”. Turn it off (or say “go online”) to allow "
            "cloud requests again.",
            variable=self.var_local_only,
        )

        shortcuts_note = auto_wrap(
            tk.Label(
                parent,
                text="Voice shortcuts still work from anywhere: “use big model”, “fast mode”, "
                "“go local”, and “go online”.",
                bg=COLORS["bg"],
                fg=COLORS["faint"],
                font=F_SMALL,
                justify="left",
            ),
            parent,
            margin=62,
        )
        shortcuts_note.pack(anchor="w", fill="x", padx=30, pady=(12, 24))

    # -- behavior ------------------------------------------------------

    def _build_behavior_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Behavior",
            "Startup and background behavior. Changes are written to your user settings when you save.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Startup").grid(row=0, column=0, sticky="w", pady=(0, 12))
        self._toggle_row(
            inner, 1,
            title="Start Jarvis with Windows",
            hint="Creates a shortcut named Jarvis.lnk in your Startup folder so “Hey Jarvis” "
            "is listening as soon as you sign in. Takes effect when you save.",
            variable=self.var_autostart,
        )

        outer2, inner2 = make_card(parent)
        outer2.pack(fill="x", padx=28, pady=(16, 0))
        inner2.grid_columnconfigure(0, weight=1)
        self._section_label(inner2, "Worker & safety").grid(
            row=0, column=0, sticky="w", pady=(0, 10)
        )
        self._slider_block(
            inner2, 1,
            title="Worker idle timeout",
            hint="The warm speech worker (Whisper + Kokoro) exits after this long without "
            "a command to free memory. The wake listener keeps running. Default 5 minutes.",
            variable=self.var_idle,
            minimum=core.IDLE_MINUTES_RANGE[0],
            maximum=core.IDLE_MINUTES_RANGE[1],
            step=1,
            value_key="idle",
        )
        self._separator(inner2, 2, pady=16)
        self._toggle_row(
            inner2, 3,
            title="Good-night dry run",
            hint="Practice mode: Jarvis speaks the warning and closes windowed apps, "
            "but never shuts down the PC. Turn off to allow real shutdowns.",
            variable=self.var_dryrun,
        )

        tip = tk.Frame(
            parent,
            bg=COLORS["accent_soft"],
            highlightbackground=COLORS["accent_soft_border"],
            highlightthickness=1,
        )
        tip.pack(fill="x", padx=28, pady=(16, 24))
        behavior_tip = auto_wrap(
            tk.Label(
                tip,
                text="Tip: the microphone, voice, model, and advanced env settings are stored "
                "as per-user settings — no administrator rights are needed.",
                bg=COLORS["accent_soft"],
                fg="#9fd8f5",
                font=F_SMALL,
                justify="left",
                padx=14,
                pady=11,
                anchor="w",
            ),
            tip,
            margin=30,
        )
        behavior_tip.pack(fill="x")

    # -- diagnostics ---------------------------------------------------

    def _build_diagnostics_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "Diagnostics",
            "Check the install, open its folders, and see what the installer detected.",
        )
        outer, inner = make_card(parent)
        outer.pack(fill="x", padx=28, pady=(14, 0))
        inner.grid_columnconfigure(0, weight=1)
        self._section_label(inner, "Tools & folders").grid(row=0, column=0, sticky="w")
        buttons = tk.Frame(inner, bg=COLORS["card"])
        buttons.grid(row=1, column=0, sticky="w", pady=(12, 2))
        self._check_button = FlatButton(
            buttons, "Run system check", self._run_system_check, kind="primary",
            padx=14, pady=7, font=F_SMALL_BOLD,
        )
        self._check_button.pack(side="left", padx=(0, 8))
        for label, target in (
            ("Open install folder", self.paths.root),
            ("Open config folder", self.paths.config_home),
            ("Open logs", self.paths.wake_dir),
        ):
            FlatButton(
                buttons, label, lambda path=target: self._open_path(path), kind="secondary",
                padx=12, pady=7, font=F_SMALL_BOLD,
            ).pack(side="left", padx=(0, 8))
        check_hint = auto_wrap(
            tk.Label(
                inner,
                text="The system check runs the installer's read-only --check: it detects CPU, "
                "RAM, GPU/VRAM, disk space, uv, Ollama, and the recommended model tier.",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=F_SMALL,
                justify="left",
            ),
            inner,
            margin=2,
        )
        check_hint.grid(row=2, column=0, sticky="w", pady=(8, 0))

        outer2, inner2 = make_card(parent, padx=16, pady=14)
        outer2.pack(fill="x", padx=28, pady=(16, 24))
        inner2.grid_columnconfigure(0, weight=1)
        self._section_label(inner2, "Output").grid(row=0, column=0, sticky="w", pady=(0, 10))
        text_frame = tk.Frame(inner2, bg=COLORS["code_bg"])
        text_frame.grid(row=1, column=0, sticky="ew")
        text = tk.Text(
            text_frame,
            height=18,
            width=40,
            bg=COLORS["code_bg"],
            fg=COLORS["code_fg"],
            insertbackground=COLORS["text"],
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=F_MONO,
            wrap="word",
            padx=14,
            pady=12,
            selectbackground="#1d4ed8",
            selectforeground="#ffffff",
            state="disabled",
        )
        text.pack(side="left", fill="both", expand=True)
        text.bind("<MouseWheel>", self._output_wheel)
        self._output = text
        self._set_text(self._diagnostics_header())

    # ------------------------------------------------------------------
    # events & form state
    # ------------------------------------------------------------------

    def _bind_events(self) -> None:
        for var in self._form_vars:
            var.trace_add("write", self._on_form_change)
        self.var_discord_bot_token.trace_add("write", self._on_discord_token_change)
        self.var_custom_api_key.trace_add("write", self._on_custom_api_key_change)
        self.var_voice_gender.trace_add("write", self._on_voice_gender_change)
        if self._instructions_text is not None:
            self._instructions_text.bind("<<Modified>>", self._on_instructions_modified)
        self.bind("<Control-s>", lambda _event: self._save())
        self.bind_all("<MouseWheel>", self._on_mousewheel)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_form_change(self, *_args) -> None:
        if self._loading:
            return
        self._sync_wake_phrase()
        self._set_wake_editable()
        self._update_wake_preview()
        self._update_personality_desc()
        self._update_instructions_count()
        self._update_ide_states()
        self._update_spotify_ui()
        self._update_discord_ui()
        self._update_slider_labels()
        self._update_dirty_state()

    def _on_discord_token_change(self, *_args) -> None:
        if self._loading:
            return
        self._update_discord_ui()
        self._update_dirty_state()

    def _on_custom_api_key_change(self, *_args) -> None:
        if self._loading:
            return
        self._update_custom_api_ui()
        self._update_dirty_state()

    def _on_voice_gender_change(self, *_args) -> None:
        if self._loading:
            return
        current = self._voice_map.get(self.var_voice.get(), self.var_voice.get())
        self._rebuild_voice_choices(current)
        self._update_dirty_state()

    def _on_instructions_modified(self, _event=None) -> None:
        widget = self._instructions_text
        if widget is None:
            return
        try:
            modified = bool(widget.edit_modified())
        except tk.TclError:
            return
        if not modified:
            return
        widget.edit_modified(False)
        self._on_form_change()

    # -- dynamic field state -------------------------------------------

    def _wake_model_id(self) -> str:
        return self._wake_map.get(self.var_wake_model.get(), self.var_wake_model.get())

    def _sync_wake_phrase(self) -> None:
        model = self._wake_model_id()
        if model != core.CUSTOM_WAKE_MODEL:
            canonical = core.wake_phrase_for_model(model)
            if self.var_wake_phrase.get() != canonical:
                self.var_wake_phrase.set(canonical)

    def _assistant_display_name(self) -> str:
        name = core.persona_mod.clean_name(self.var_assistant_name.get())
        if not name or core.persona_mod.name_error(name):
            return core.DEFAULT_ASSISTANT_NAME
        return name

    def _set_wake_editable(self) -> None:
        custom = self._wake_model_id() == core.CUSTOM_WAKE_MODEL
        state = "normal" if custom else "disabled"
        for widget in (self._wake_phrase_entry, self._wake_path_entry):
            if widget is not None:
                widget.configure(state=state)
        if self._wake_path_browse is not None:
            self._wake_path_browse.set_disabled(not custom)

    def _update_wake_preview(self) -> None:
        label = self._wake_preview_label
        if label is None:
            return
        model = self._wake_model_id()
        name = self._assistant_display_name()
        if model == core.CUSTOM_WAKE_MODEL:
            phrase = re.sub(r"\s+", " ", self.var_wake_phrase.get()).strip() or "Custom wake word"
            text = f"Custom wake phrase: \u201c{phrase}\u201d  \u00b7  say it to wake {name}."
        else:
            phrase = core.wake_phrase_for_model(model)
            text = f"Say \u201c{phrase}\u201d to wake {name}."
        label.configure(text=text)

    def _update_personality_desc(self) -> None:
        label = self._personality_desc
        if label is None:
            return
        pid = self._personality_map.get(self.var_personality.get(), self.var_personality.get())
        preset = core.persona_mod.personality(pid)
        label.configure(text=preset.description)

    def _instruction_text_value(self) -> str:
        widget = self._instructions_text
        if widget is None:
            return ""
        try:
            raw = widget.get("1.0", "end-1c")
        except tk.TclError:
            return ""
        return core.persona_mod.clean_instructions(raw)

    def _update_instructions_count(self) -> None:
        label = self._instructions_count
        if label is None:
            return
        count = len(self._instruction_text_value())
        over = count > core.INSTRUCTIONS_MAX
        label.configure(
            text=f"{count} / {core.INSTRUCTIONS_MAX}",
            fg=COLORS["danger"] if over else COLORS["faint"],
        )

    def _ide_id(self) -> str:
        return self._ide_map.get(self.var_default_ide.get(), self.var_default_ide.get())

    def _update_ide_states(self) -> None:
        custom = self._ide_id() == "custom"
        state = "normal" if custom else "disabled"
        for widget in (self._custom_ide_name_entry, self._custom_ide_path_entry):
            if widget is not None:
                widget.configure(state=state)
        if self._custom_ide_browse is not None:
            self._custom_ide_browse.set_disabled(not custom)

    def _update_spotify_ui(self) -> None:
        connected = bool(self._spotify_connected)
        if self._spotify_status_label is not None:
            client_id = self.var_spotify_client_id.get().strip()
            if self._spotify_busy:
                text = "Waiting for Spotify authorization in your browser\u2026"
                color = COLORS["warn"]
            elif connected:
                text = "Connected \u2014 Spotify commands are ready to use."
                color = COLORS["ok"]
            elif client_id:
                text = "Not connected \u2014 click Connect Spotify to authorize in your browser."
                color = COLORS["warn"]
            else:
                text = "Not connected \u2014 paste your Client ID above, then click Connect Spotify."
                color = COLORS["muted"]
            self._spotify_status_label.configure(text=text, fg=color)
        if self._spotify_connect_button is not None:
            self._spotify_connect_button.set_disabled(self._spotify_busy)
        if self._spotify_disconnect_button is not None:
            self._spotify_disconnect_button.set_disabled(self._spotify_busy or not connected)

    def _update_discord_ui(self) -> None:
        rpc_on = bool(self.var_discord_rpc_enabled.get())
        enabled = bool(self.var_discord_enabled.get())
        client_id = self.var_discord_client_id.get().strip()
        connected = bool(self._discord_connected)
        if self._discord_status_label is not None:
            if self._discord_busy:
                text = "Waiting for Discord authorization in the Discord app\u2026"
                color = COLORS["warn"]
            elif connected:
                text = "Connected \u2014 full Discord RPC control is ready to use."
                color = COLORS["ok"]
            elif not enabled:
                text = "Discord commands are turned off above."
                color = COLORS["muted"]
            elif not rpc_on:
                text = (
                    "Hotkey control only \u2014 turn on full RPC control, then click "
                    "Connect Discord."
                )
                color = COLORS["muted"]
            elif not client_id:
                text = (
                    "Add your Discord Client ID (Application ID), then click "
                    "Connect Discord."
                )
                color = COLORS["warn"]
            else:
                text = (
                    "Not connected \u2014 click Connect Discord and approve in the "
                    "Discord app."
                )
                color = COLORS["warn"]
            self._discord_status_label.configure(text=text, fg=color)
        can_connect = not self._discord_busy and enabled and rpc_on and bool(client_id)
        if self._discord_connect_button is not None:
            self._discord_connect_button.set_disabled(not can_connect)
        if self._discord_disconnect_button is not None:
            self._discord_disconnect_button.set_disabled(self._discord_busy or not connected)

        typed_token = self.var_discord_bot_token.get().strip()
        bot_on = bool(self.var_discord_bot_enabled.get())
        stored = bool(self._discord_bot_token_saved)
        if self._discord_bot_status_label is not None:
            if typed_token and bot_on:
                text = (
                    "New bot token entered \u2014 click Save to store it privately and "
                    "enable bot actions."
                )
                color = COLORS["warn"]
            elif typed_token:
                text = "New bot token entered \u2014 click Save to store it privately."
                color = COLORS["warn"]
            elif stored and bot_on:
                text = "Bot token stored privately \u2014 message and server commands are on."
                color = COLORS["ok"]
            elif stored:
                text = "Bot token stored privately \u2014 turn on bot actions to use it."
                color = COLORS["muted"]
            elif bot_on:
                text = (
                    "Paste your Discord bot token above and click Save before bot "
                    "actions can run."
                )
                color = COLORS["warn"]
            else:
                text = "No bot token stored. Bot actions are off."
                color = COLORS["muted"]
            self._discord_bot_status_label.configure(text=text, fg=color)
        if self._discord_bot_clear_button is not None:
            self._discord_bot_clear_button.set_disabled(not stored and not typed_token)

    def _update_custom_api_ui(self) -> None:
        label = self._custom_key_label
        if label is None:
            return
        typed = bool(self.var_custom_api_key.get().strip())
        if typed:
            text = "Custom API key: new key will be saved privately when you save."
            color = COLORS["warn"]
        elif self._custom_api_key_saved:
            text = "Custom API key: saved privately on this PC."
            color = COLORS["ok"]
        else:
            text = "Custom API key: not set (optional for local servers without authentication)."
            color = COLORS["muted"]
        label.configure(text=text, fg=color)

    def _format_slider_value(self, key: str) -> str:
        value = float(self._slider_vars[key].get())
        if key == "threshold":
            text = f"{value:.2f}"
            default = abs(value - core.DEFAULT_WAKE_THRESHOLD) < 0.005
        elif key == "gain":
            text = f"{value:.1f}×"
            default = abs(value - core.DEFAULT_MIC_GAIN) < 0.05
        elif key == "speed":
            text = f"{value:.2f}×"
            default = abs(value - core.DEFAULT_VOICE_SPEED) < 0.005
        else:
            text = f"{int(round(value))} min"
            default = int(round(value)) == core.DEFAULT_IDLE_MINUTES
        return text + ("  ·  default" if default else "")

    def _update_slider_labels(self) -> None:
        for key, label in self._slider_labels.items():
            label.configure(text=self._format_slider_value(key))

    def _update_summary(self) -> None:
        settings = self.current

        def put(key: str, text: str) -> None:
            label = self._summary_labels.get(key)
            if label is not None:
                label.configure(text=text)

        personality = core.persona_mod.personality(settings.personality)
        put("assistant", f"{settings.assistant_name}  ·  {personality.label}")
        if settings.wake_model == core.CUSTOM_WAKE_MODEL:
            put("wake", f"{settings.wake_phrase}  ·  custom model")
        else:
            put("wake", f"{core.wake_phrase_for_model(settings.wake_model)}  ·  preset")
        put("light", settings.light_model)
        put("big", settings.big_model)
        put("vision", settings.vision_model or "Auto (qwen3.5:2b / first available)")
        mic = "Automatic"
        if settings.input_device:
            mic = settings.input_device
            for device in self._mic_devices:
                if str(device.index) == settings.input_device:
                    mic = f"{device.name} (#{device.index})"
                    break
        put("mic", mic)
        put("voice", f"{settings.voice_id}  ·  {settings.voice_speed:.2f}×")
        if settings.cloud_tiers:
            mode = "Cloud fallback enabled" + ("  ·  local-only override" if settings.local_only else "")
            if settings.custom_api_enabled:
                mode += "  ·  custom API first"
        elif settings.custom_api_enabled:
            mode = "Custom API & model"
            if settings.local_only:
                mode += "  ·  local-only override"
        else:
            mode = "Local-only" if settings.local_only else "Local-first  ·  cloud fallback off"
        put("mode", mode)
        enabled_access = sum(
            1 for _key, field, _title, _hint in ACCESS_SPECS if bool(getattr(settings, field))
        )
        total_access = len(ACCESS_SPECS)
        put(
            "access",
            "All capabilities enabled"
            if enabled_access == total_access
            else f"{enabled_access} of {total_access} capabilities enabled",
        )
        parts = [
            "Spotify on" if settings.spotify_enabled else "Spotify off",
            (
                "Discord on (full RPC)"
                if settings.discord_enabled and settings.discord_rpc_enabled
                else ("Discord on" if settings.discord_enabled else "Discord off")
            ),
        ]
        if settings.ide_enabled:
            parts.append(f"IDE: {core.ide_label(settings.default_ide)}")
        else:
            parts.append("IDE off")
        put("integrations", "  ·  ".join(parts))

    def _compute_dirty(self) -> bool:
        if self.var_discord_bot_token.get().strip() or self.var_custom_api_key.get().strip():
            return True
        try:
            return self._collect() != self.current
        except Exception:
            return True

    def _update_dirty_state(self) -> None:
        self._dirty = self._compute_dirty()
        self.title("Jarvis Pilot Settings — Unsaved changes" if self._dirty else "Jarvis Pilot Settings")
        self._update_footer()

    def _update_footer(self) -> None:
        if self._busy or not self._dirty:
            text, kind = self._status_text, self._status_kind
        else:
            text, kind = "Unsaved changes", "warn"
        self._status_label.configure(text=text)
        self._status_dot.configure(fg=STATUS_COLORS.get(kind, COLORS["muted"]))

    def _set_status(self, text: str, kind: str = "muted") -> None:
        self._status_text = text
        self._status_kind = kind
        self._update_footer()

    def show_page(self, name: str) -> None:
        area = self._pages.get(name)
        if area is None:
            return
        self.current_page = name
        area.tkraise()
        area.canvas.yview_moveto(0.0)
        for key, item in self._nav.items():
            item.set_active(key == name)
        if name == "overview" and self._status is None and not self._refreshing:
            self._start_background_refresh()

    def _on_mousewheel(self, event) -> None:
        if not isinstance(event.widget, tk.Misc):
            return
        if isinstance(event.widget, tk.Text):
            return
        area = self._pages.get(self.current_page)
        if area is not None:
            area.scroll_by_wheel(event.delta)

    # ------------------------------------------------------------------
    # form <-> settings
    # ------------------------------------------------------------------

    def _collect(self) -> core.Settings:
        mic_display = self.var_mic.get()
        mic_stored = self._mic_map.get(mic_display, "" if mic_display == MIC_AUTO else mic_display)
        vision_display = self.var_vision.get()
        vision_stored = self._vision_map.get(vision_display, "" if vision_display == VISION_AUTO else vision_display)
        voice_display = self.var_voice.get()
        voice_id = self._voice_map.get(voice_display, voice_display)
        wake_model = self._wake_model_id()
        if wake_model == core.CUSTOM_WAKE_MODEL:
            wake_phrase = re.sub(r"\s+", " ", self.var_wake_phrase.get()).strip()
            wake_path = self.var_wake_model_path.get().strip()
        else:
            wake_phrase = core.wake_phrase_for_model(wake_model)
            wake_path = ""
        personality = self._personality_map.get(
            self.var_personality.get(), self.var_personality.get()
        )
        ide_display = self.var_default_ide.get()
        default_ide = self._ide_map.get(ide_display, ide_display)
        mute_hotkey_raw = self.var_discord_mute_hotkey.get().strip()
        deafen_hotkey_raw = self.var_discord_deafen_hotkey.get().strip()
        access: dict[str, bool] = {
            field: bool(self.var_access[key].get())
            for key, field, _title, _hint in ACCESS_SPECS
        }
        return core.Settings(
            input_device=mic_stored.strip(),
            wake_threshold=round(float(self.var_threshold.get()), 2),
            mic_gain=round(float(self.var_gain.get()), 1),
            light_model=self.var_light.get().strip(),
            big_model=self.var_big.get().strip(),
            vision_model=vision_stored.strip(),
            voice_id=voice_id.strip(),
            voice_speed=round(float(self.var_speed.get()), 2),
            cloud_tiers=bool(self.var_cloud.get()),
            local_only=bool(self.var_local_only.get()),
            goodnight_dryrun=bool(self.var_dryrun.get()),
            worker_idle_minutes=int(round(float(self.var_idle.get()))),
            start_with_windows=bool(self.var_autostart.get()),
            wake_model=wake_model,
            wake_phrase=wake_phrase,
            wake_model_path=wake_path,
            assistant_name=core.persona_mod.clean_name(self.var_assistant_name.get()),
            personality=personality,
            custom_instructions=self._instruction_text_value(),
            **access,
            spotify_enabled=bool(self.var_spotify_enabled.get()),
            spotify_client_id=self.var_spotify_client_id.get().strip(),
            spotify_redirect_uri=self.var_spotify_redirect.get().strip(),
            discord_enabled=bool(self.var_discord_enabled.get()),
            discord_mute_hotkey=core.normalize_hotkey(mute_hotkey_raw) or mute_hotkey_raw.lower(),
            discord_deafen_hotkey=core.normalize_hotkey(deafen_hotkey_raw) or deafen_hotkey_raw.lower(),
            discord_rpc_enabled=bool(self.var_discord_rpc_enabled.get()),
            discord_client_id=self.var_discord_client_id.get().strip(),
            discord_bot_enabled=bool(self.var_discord_bot_enabled.get()),
            discord_default_guild=self.var_discord_default_guild.get().strip(),
            ide_enabled=bool(self.var_ide_enabled.get()),
            default_ide=default_ide,
            custom_ide_name=self.var_custom_ide_name.get().strip(),
            custom_ide_path=self.var_custom_ide_path.get().strip(),
            projects_dir=self.var_projects_dir.get().strip(),
            custom_api_enabled=bool(self.var_custom_api_enabled.get()),
            custom_api_base_url=self.var_custom_api_base_url.get().strip(),
            custom_api_model=self.var_custom_api_model.get().strip(),
        )

    def _populate_wake_choices(self, model_id: str) -> None:
        if self._wake_combo is None:
            return
        values: list[str] = []
        mapping: dict[str, str] = {}
        for candidate, label, _phrase in core.WAKE_MODELS:
            mapping[label] = candidate
            values.append(label)
        custom_label = core.wake_label(core.CUSTOM_WAKE_MODEL)
        mapping[custom_label] = core.CUSTOM_WAKE_MODEL
        values.append(custom_label)
        if model_id and model_id not in mapping.values():
            label = core.wake_label(model_id)
            mapping[label] = model_id
            values.append(label)
        self._wake_map = mapping
        self._wake_combo["values"] = tuple(values)
        chosen = next(
            (label for label, value in mapping.items() if value == model_id), values[0]
        )
        self.var_wake_model.set(chosen)

    def _populate_personality_choices(self, personality_id: str) -> None:
        if self._personality_combo is None:
            return
        values: list[str] = []
        mapping: dict[str, str] = {}
        for preset in core.persona_mod.PERSONALITIES:
            mapping[preset.label] = preset.id
            values.append(preset.label)
        self._personality_map = mapping
        self._personality_combo["values"] = tuple(values)
        chosen = next(
            (label for label, value in mapping.items() if value == personality_id),
            values[0],
        )
        self.var_personality.set(chosen)

    def _populate_ide_choices(self, ide_id: str) -> None:
        if self._default_ide_combo is None:
            return
        values: list[str] = []
        mapping: dict[str, str] = {}
        for candidate, label in core.IDE_CHOICES:
            mapping[label] = candidate
            values.append(label)
        self._ide_map = mapping
        self._default_ide_combo["values"] = tuple(values)
        chosen = next(
            (label for label, value in mapping.items() if value == ide_id),
            values[0],
        )
        self.var_default_ide.set(chosen)

    def _load_form(self, settings: core.Settings) -> None:
        was_loading = self._loading
        self._loading = True
        try:
            self.var_threshold.set(settings.wake_threshold)
            self.var_gain.set(settings.mic_gain)
            self.var_light.set(settings.light_model)
            self.var_big.set(settings.big_model)
            self.var_speed.set(settings.voice_speed)
            self.var_cloud.set(bool(settings.cloud_tiers))
            self.var_local_only.set(bool(settings.local_only))
            self.var_dryrun.set(bool(settings.goodnight_dryrun))
            self.var_idle.set(settings.worker_idle_minutes)
            self.var_autostart.set(bool(settings.start_with_windows))
            # Assistant
            self.var_assistant_name.set(settings.assistant_name)
            self._populate_personality_choices(settings.personality)
            if self._instructions_text is not None:
                self._instructions_text.delete("1.0", "end")
                self._instructions_text.insert("1.0", settings.custom_instructions)
                self._instructions_text.edit_modified(False)
            # Wake word
            self._populate_wake_choices(settings.wake_model)
            self.var_wake_phrase.set(settings.wake_phrase)
            self.var_wake_model_path.set(settings.wake_model_path)
            # Access
            for key, field, _title, _hint in ACCESS_SPECS:
                self.var_access[key].set(bool(getattr(settings, field)))
            # Integrations
            self.var_spotify_enabled.set(bool(settings.spotify_enabled))
            self.var_spotify_client_id.set(settings.spotify_client_id)
            self.var_spotify_redirect.set(settings.spotify_redirect_uri)
            self.var_discord_enabled.set(bool(settings.discord_enabled))
            self.var_discord_mute_hotkey.set(settings.discord_mute_hotkey)
            self.var_discord_deafen_hotkey.set(settings.discord_deafen_hotkey)
            self.var_discord_rpc_enabled.set(bool(settings.discord_rpc_enabled))
            self.var_discord_client_id.set(settings.discord_client_id)
            self.var_discord_bot_enabled.set(bool(settings.discord_bot_enabled))
            self.var_discord_bot_token.set("")
            self.var_discord_default_guild.set(settings.discord_default_guild)
            self.var_ide_enabled.set(bool(settings.ide_enabled))
            self._populate_ide_choices(settings.default_ide)
            self.var_custom_ide_name.set(settings.custom_ide_name)
            self.var_custom_ide_path.set(settings.custom_ide_path)
            self.var_projects_dir.set(settings.projects_dir)
            self.var_custom_api_enabled.set(bool(settings.custom_api_enabled))
            self.var_custom_api_base_url.set(settings.custom_api_base_url)
            self.var_custom_api_model.set(settings.custom_api_model)
            self.var_custom_api_key.set("")
            self._spotify_connected = core.spotify_connected(self.paths)
            self._discord_connected = core.discord_connected(self.paths)
            self._discord_bot_token_saved = core.discord_bot_token_present(self.paths)
            self._custom_api_key_saved = core.custom_api_key_present(self.paths, self.env)

            self._ensure_model_choice(self._light_combo, self.var_light)
            self._ensure_model_choice(self._big_combo, self.var_big)
            self._rebuild_mic_choices(settings.input_device)
            self._rebuild_vision_choices(settings.vision_model)
            self._rebuild_voice_choices(settings.voice_id)
        finally:
            self._loading = was_loading
        self._set_wake_editable()
        self._update_wake_preview()
        self._update_personality_desc()
        self._update_instructions_count()
        self._update_ide_states()
        self._update_spotify_ui()
        self._update_discord_ui()
        self._update_custom_api_ui()
        self._update_slider_labels()
        self._update_summary()
        self._update_dirty_state()

    def _ensure_model_choice(self, combo: ttk.Combobox, var: tk.StringVar) -> None:
        value = var.get().strip()
        values = combo_values(combo)
        if not values:
            values = [core.DEFAULT_LIGHT_MODEL, core.DEFAULT_BIG_MODEL]
        if value and value not in values:
            values.append(value)
        combo["values"] = tuple(values)

    @staticmethod
    def _mic_label(device: core.InputDevice) -> str:
        suffix = ", default" if device.is_default else ""
        return f"{device.name}  (#{device.index}{suffix})"

    def _rebuild_mic_choices(self, stored: str) -> None:
        stored = (stored or "").strip()
        values = [MIC_AUTO]
        mapping: dict[str, str] = {MIC_AUTO: ""}
        for device in self._mic_devices:
            label = self._mic_label(device)
            mapping[label] = str(device.index)
            values.append(label)
        if stored and stored not in mapping.values():
            label = f"{stored}  (saved value)"
            mapping[label] = stored
            values.append(label)
        self._mic_map = mapping
        self._mic_combo["values"] = tuple(values)
        chosen = next((label for label, value in mapping.items() if value == stored), MIC_AUTO)
        self.var_mic.set(chosen)

    def _rebuild_vision_choices(self, stored: str) -> None:
        stored = (stored or "").strip()
        values = [VISION_AUTO]
        mapping: dict[str, str] = {VISION_AUTO: ""}
        models = list(self._installed_models)
        for model in sorted(set(models) | {core.DEFAULT_VISION_MODEL}, key=str.lower):
            if model in models or not self._models_known:
                label = model
            else:
                label = f"{model} (not installed)"
            mapping[label] = model
            values.append(label)
        if stored and stored not in mapping.values():
            label = f"{stored} (saved)"
            mapping[label] = stored
            values.append(label)
        self._vision_map = mapping
        self._vision_combo["values"] = tuple(values)
        chosen = next((label for label, value in mapping.items() if value == stored), VISION_AUTO)
        self.var_vision.set(chosen)

    def _rebuild_voice_choices(self, voice_id: str) -> None:
        stored = (voice_id or "").strip()
        choice = self.var_voice_gender.get()
        wanted = ""
        if choice == VOICE_GENDER_MALE:
            wanted = "male"
        elif choice == VOICE_GENDER_FEMALE:
            wanted = "female"
        values: list[str] = []
        mapping: dict[str, str] = {}
        catalog = list(core.KOKORO_VOICES)
        for vid, description in catalog:
            if wanted and core.VOICE_GENDER.get(vid) != wanted:
                continue
            display = f"{vid}  \u00b7  {description}"
            mapping[display] = vid
            values.append(display)
        if stored and stored not in mapping.values():
            description = next(
                (desc for vid, desc in catalog if vid == stored), "custom"
            )
            display = f"{stored}  \u00b7  {description}"
            mapping = {display: stored, **mapping}
            values.insert(0, display)
        if not values:
            values = [f"{core.DEFAULT_VOICE_ID}  \u00b7  default"]
            mapping = {values[0]: core.DEFAULT_VOICE_ID}
        self._voice_map = mapping
        self._voice_combo["values"] = tuple(values)
        chosen = next((display for display, value in mapping.items() if value == stored), values[0])
        self.var_voice.set(chosen)

    def _apply_model_choices(self, installed: list[str]) -> None:
        models = sorted({str(name).strip() for name in installed if str(name).strip()}, key=str.lower)
        if not models:
            return
        self._installed_models = models
        for combo, var, extra in (
            (self._light_combo, self.var_light, {core.DEFAULT_LIGHT_MODEL}),
            (self._big_combo, self.var_big, {core.DEFAULT_BIG_MODEL}),
        ):
            current = var.get().strip()
            choices = set(models) | extra | ({current} if current else set())
            combo["values"] = tuple(sorted(choices, key=str.lower))
        stored_vision = self._vision_map.get(self.var_vision.get(), "")
        was_loading = self._loading
        self._loading = True
        try:
            self._rebuild_vision_choices(stored_vision)
        finally:
            self._loading = was_loading

    def _apply_devices(self, devices: list[core.InputDevice]) -> None:
        self._mic_devices = list(devices)
        stored = self._mic_map.get(self.var_mic.get(), "")
        was_loading = self._loading
        self._loading = True
        try:
            self._rebuild_mic_choices(stored)
        finally:
            self._loading = was_loading
        self._update_summary()
        self._update_dirty_state()

    # ------------------------------------------------------------------
    # background probes
    # ------------------------------------------------------------------

    def _start_background_load(self) -> None:
        self._start_background_refresh()
        self._refresh_devices()
        self._probe_ides()

    def _start_background_refresh(self, *, force: bool = False) -> None:
        if self._refreshing and not force:
            return
        self._refresh_generation += 1
        generation = self._refresh_generation
        self._refreshing = True
        paths, env = self.paths, self.env

        def work() -> None:
            try:
                status = core.collect_status(paths, env)
            except Exception:
                status = core.ServiceStatus()
            self._queue.put(("status", (generation, status)))

        threading.Thread(target=work, name="settings-status", daemon=True).start()

    def _refresh_models(self) -> None:
        self._start_background_refresh(force=True)
        self._set_status("Refreshing status…", "muted")

    def _refresh_devices(self) -> None:
        if self._devices_loading:
            return
        self._devices_loading = True

        def work() -> None:
            try:
                devices = core.list_input_devices()
            except Exception:
                devices = []
            self._queue.put(("devices", devices))

        threading.Thread(target=work, name="settings-devices", daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        self.after(80, self._poll_queue)

    def _handle_event(self, kind: str, payload) -> None:
        if kind == "status":
            generation, status = payload
            if generation != self._refresh_generation:
                return
            self._refreshing = False
            self._apply_status(status)
        elif kind == "devices":
            self._devices_loading = False
            self._apply_devices(payload)
        elif kind == "ides":
            self._ide_probing = False
            self._ide_detected = dict(payload or {})
            self._update_ide_status()
        elif kind == "spotify_connected":
            self._spotify_busy = False
            self._spotify_connected = True
            info = payload if isinstance(payload, dict) else {}
            client_id = str(info.get("client_id") or self.var_spotify_client_id.get()).strip()
            redirect = str(info.get("redirect_uri") or self.var_spotify_redirect.get()).strip()
            self.current.spotify_client_id = client_id
            self.current.spotify_redirect_uri = redirect
            self._update_spotify_ui()
            self._update_summary()
            self._update_dirty_state()
            self._set_status("Spotify connected. Save any other changes, then restart Jarvis.", "ok")
        elif kind == "spotify_failed":
            self._spotify_busy = False
            self._update_spotify_ui()
            self._set_status("Spotify was not connected.", "danger")
            messagebox.showerror("Spotify connection failed", str(payload), parent=self)
        elif kind == "spotify_disconnected":
            self._spotify_busy = False
            self._spotify_connected = False
            self._update_spotify_ui()
            self._set_status("Spotify disconnected.", "muted")
        elif kind == "discord_connected":
            self._discord_busy = False
            self._discord_connected = True
            info = payload if isinstance(payload, dict) else {}
            client_id = str(info.get("client_id") or self.var_discord_client_id.get()).strip()
            self.current.discord_client_id = client_id
            self.current.discord_rpc_enabled = True
            self._update_discord_ui()
            self._update_summary()
            self._update_dirty_state()
            self._set_status(
                "Discord connected. Save any other changes, then restart Jarvis.", "ok"
            )
        elif kind == "discord_failed":
            self._discord_busy = False
            self._update_discord_ui()
            self._set_status("Discord was not connected.", "danger")
            messagebox.showerror("Discord connection failed", str(payload), parent=self)
        elif kind == "discord_disconnected":
            self._discord_busy = False
            self._discord_connected = False
            self._update_discord_ui()
            self._set_status("Discord disconnected.", "muted")
        elif kind == "check":
            self._check_running = False
            self._set_text(str(payload))
            if self._check_button is not None:
                self._check_button.set_disabled(False)
        elif kind == "started":
            self._set_busy(False)
            self._set_status("Jarvis is starting…", "ok")
            self.after(1100, lambda: self._start_background_refresh(force=True))
        elif kind == "start_failed":
            self._set_busy(False)
            self._set_status("Could not start Jarvis.", "danger")
            messagebox.showerror("Could not start Jarvis", str(payload), parent=self)
        elif kind == "stopped":
            self._set_busy(False)
            self._set_status("Jarvis stopped.", "muted")
            self.after(350, lambda: self._start_background_refresh(force=True))
        elif kind == "restarted":
            self._set_busy(False)
            self._set_status("Jarvis restarted with the saved settings.", "ok")
            self.after(900, lambda: self._start_background_refresh(force=True))
        elif kind == "restart_failed":
            self._set_busy(False)
            self._set_status("Could not restart Jarvis.", "danger")
            messagebox.showerror("Could not restart Jarvis", str(payload), parent=self)

    def _set_card(self, card: dict, ok: bool, text: str, subtitle: str) -> None:
        card["canvas"].itemconfigure(card["dot"], fill=COLORS["ok"] if ok else COLORS["faint"])
        card["status"].configure(text=text, fg=COLORS["text"] if ok else COLORS["muted"])
        card["sub"].configure(text=subtitle)

    def _apply_status(self, status: core.ServiceStatus) -> None:
        self._status = status
        if status.ollama_ok:
            self._models_known = True
            self._apply_model_choices(status.ollama_models)

        if status.listener:
            self._set_card(
                self._listener_card, True, "Running",
                f"Listening for “{self.current.wake_phrase}”. Say the wake word, then speak.",
            )
        else:
            self._set_card(
                self._listener_card, False, "Stopped",
                "Not running. Start it here or from Start Menu › Jarvis Pilot › Jarvis.",
            )

        detail = status.router_detail or {}
        if status.router_ok:
            if not detail.get("cloud_enabled", False):
                mode = "local-first · cloud off"
            elif status.router_state.get("local_only", False) or detail.get("local_only", False):
                mode = "cloud enabled · local-only"
            else:
                mode = "cloud fallback allowed"
            self._set_card(
                self._router_card, True, "Online",
                f"127.0.0.1 · {mode}. Starts and stops with Jarvis.",
            )
        else:
            self._set_card(
                self._router_card, False, "Offline",
                "Starts together with the wake listener.",
            )

        models = status.ollama_models
        if status.ollama_ok:
            if models:
                noun = "model" if len(models) == 1 else "models"
                self._set_card(
                    self._ollama_card, True, "Running",
                    f"{len(models)} {noun} installed: " + ", ".join(models),
                )
            else:
                self._set_card(
                    self._ollama_card, True, "Running",
                    "No models installed yet. Run: ollama pull qwen3.5:2b",
                )
        else:
            self._set_card(
                self._ollama_card, False, "Unreachable",
                "Start the Ollama app or run: ollama serve",
            )

        if self._models_info is not None:
            if status.ollama_ok and models:
                self._models_info.configure(
                    text=f"Installed in Ollama ({len(models)}): " + ", ".join(models),
                    fg=COLORS["muted"],
                )
            elif status.ollama_ok:
                self._models_info.configure(
                    text="Ollama is running, but no models are installed yet. Run: ollama pull qwen3.5:2b",
                    fg=COLORS["warn"],
                )
            else:
                self._models_info.configure(
                    text="Ollama is unreachable — showing saved values. Start Ollama, then click “Refresh models”.",
                    fg=COLORS["warn"],
                )

        if self._key_label is not None:
            gemini = "set" if status.keys.get("gemini") else "not set"
            openrouter = "set" if status.keys.get("openrouter") else "not set"
            custom = "set" if status.keys.get("custom") else "not set"
            text = (
                f"Gemini API key: {gemini}   ·   OpenRouter API key: {openrouter}"
                f"   ·   Custom API key: {custom}"
            )
            if not (
                status.keys.get("gemini")
                or status.keys.get("openrouter")
                or status.keys.get("custom")
            ):
                text += "   ·   no keys found, cloud fallback stays dormant"
            self._key_label.configure(text=text)

    # ------------------------------------------------------------------
    # integration actions
    # ------------------------------------------------------------------

    def _browse_wake_model(self) -> None:
        if self._wake_model_id() != core.CUSTOM_WAKE_MODEL:
            return
        path = filedialog.askopenfilename(
            parent=self,
            title="Choose an openWakeWord model",
            filetypes=[
                ("openWakeWord model", "*.onnx *.tflite"),
                ("ONNX model", "*.onnx"),
                ("TFLite model", "*.tflite"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.var_wake_model_path.set(path)

    def _browse_custom_ide(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="Choose your IDE executable",
            filetypes=[
                ("Programs", "*.exe *.cmd *.bat"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.var_custom_ide_path.set(path)

    def _browse_projects_dir(self) -> None:
        path = filedialog.askdirectory(
            parent=self,
            title="Choose the folder that holds your coding projects",
            mustexist=False,
        )
        if path:
            self.var_projects_dir.set(path)

    def _open_spotify_dashboard(self) -> None:
        try:
            opened = webbrowser.open(SPOTIFY_DASHBOARD_URL)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "Could not open your browser",
                f"Open this address manually:\n{SPOTIFY_DASHBOARD_URL}\n\n{exc}",
                parent=self,
            )
            return
        if opened is False:
            messagebox.showinfo(
                "Open the Spotify Developer Dashboard",
                "Open this address in your browser:\n" + SPOTIFY_DASHBOARD_URL,
                parent=self,
            )

    def _on_spotify_connect(self) -> None:
        if self._spotify_busy:
            return
        client_id = self.var_spotify_client_id.get().strip()
        redirect = self.var_spotify_redirect.get().strip()
        errors = core.spotify_field_errors(client_id, redirect)
        if errors:
            messagebox.showerror(
                "Check Spotify settings",
                "\n".join(f"\u2022 {error}" for error in errors),
                parent=self,
            )
            return
        self._spotify_busy = True
        self._update_spotify_ui()
        self._set_status("Waiting for Spotify authorization in your browser\u2026", "warn")
        paths = self.paths

        def work() -> None:
            try:
                tokens = spotify_integration.run_oauth_flow(client_id, redirect)
            except Exception as exc:  # noqa: BLE001 - report to the user
                self._queue.put(("spotify_failed", str(exc)))
                return
            if not isinstance(tokens, dict) or not (
                str(tokens.get("refresh_token") or "").strip()
                or str(tokens.get("access_token") or "").strip()
            ):
                self._queue.put(("spotify_failed", "Spotify did not return an access token."))
                return
            try:
                core.store_spotify_connection(
                    paths,
                    client_id=client_id,
                    redirect_uri=redirect,
                    token_payload=tokens,
                )
            except Exception as exc:  # noqa: BLE001
                self._queue.put(
                    ("spotify_failed", f"Could not save the Spotify connection: {exc}")
                )
                return
            self._queue.put(
                ("spotify_connected", {"client_id": client_id, "redirect_uri": redirect})
            )

        threading.Thread(target=work, name="settings-spotify", daemon=True).start()

    def _on_spotify_disconnect(self) -> None:
        if self._spotify_busy:
            return
        try:
            core.disconnect_spotify(self.paths)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Could not disconnect Spotify", str(exc), parent=self)
            return
        self._spotify_connected = False
        self._update_spotify_ui()
        self._set_status("Spotify disconnected.", "muted")

    def _open_discord_portal(self) -> None:
        try:
            opened = webbrowser.open(DISCORD_DEVELOPER_PORTAL_URL)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "Could not open your browser",
                f"Open this address manually:\n{DISCORD_DEVELOPER_PORTAL_URL}\n\n{exc}",
                parent=self,
            )
            return
        if opened is False:
            messagebox.showinfo(
                "Open the Discord Developer Portal",
                "Open this address in your browser:\n" + DISCORD_DEVELOPER_PORTAL_URL,
                parent=self,
            )

    def _on_discord_connect(self) -> None:
        if self._discord_busy:
            return
        if not self.var_discord_enabled.get():
            messagebox.showerror(
                "Check Discord settings",
                "Turn on \u201cEnable Discord commands\u201d first.",
                parent=self,
            )
            return
        if not self.var_discord_rpc_enabled.get():
            messagebox.showerror(
                "Check Discord settings",
                "Turn on \u201cFull Discord RPC control\u201d before connecting.",
                parent=self,
            )
            return
        client_id = self.var_discord_client_id.get().strip()
        problem = discord_integration.client_id_error(client_id)
        if problem:
            messagebox.showerror("Check Discord settings", problem, parent=self)
            return
        if not self.current.discord_enabled:
            messagebox.showerror(
                "Save Discord settings first",
                "Click Save to enable Discord commands, then click Connect Discord again.",
                parent=self,
            )
            return
        self._discord_busy = True
        self._update_discord_ui()
        self._set_status(
            "Waiting for Discord authorization in the Discord app\u2026", "warn"
        )
        paths = self.paths
        config_home = paths.config_home

        def work() -> None:
            try:
                tokens = discord_integration.connect_rpc(config_home, client_id=client_id)
            except Exception as exc:  # noqa: BLE001 - report to the user
                self._queue.put(("discord_failed", str(exc)))
                return
            if not isinstance(tokens, dict) or not str(
                tokens.get("access_token") or ""
            ).strip():
                self._queue.put(
                    ("discord_failed", "Discord did not return an access token.")
                )
                return
            try:
                core.store_discord_connection(
                    paths, client_id=client_id, token_payload=tokens
                )
            except Exception as exc:  # noqa: BLE001
                self._queue.put(
                    ("discord_failed", f"Could not save the Discord connection: {exc}")
                )
                return
            self._queue.put(("discord_connected", {"client_id": client_id}))

        threading.Thread(target=work, name="settings-discord", daemon=True).start()

    def _on_discord_disconnect(self) -> None:
        if self._discord_busy:
            return
        self._discord_busy = True
        self._update_discord_ui()
        self._set_status("Disconnecting Discord\u2026", "muted")
        config_home = self.paths.config_home

        def work() -> None:
            try:
                discord_integration.disconnect_rpc(config_home)
            except Exception as exc:  # noqa: BLE001
                self._queue.put(
                    ("discord_failed", f"Could not disconnect Discord: {exc}")
                )
                return
            try:
                core.clear_discord_tokens(self.paths)
            except Exception:
                pass
            self._queue.put(("discord_disconnected", True))

        threading.Thread(
            target=work, name="settings-discord-disconnect", daemon=True
        ).start()

    def _on_custom_clear_api_key(self) -> None:
        try:
            core.clear_custom_api_key(self.paths)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "Could not clear the custom API key", str(exc), parent=self
            )
            return
        self._custom_api_key_saved = core.custom_api_key_present(
            self.paths, self.env
        )
        self._loading = True
        try:
            self.var_custom_api_key.set("")
        finally:
            self._loading = False
        self._update_custom_api_ui()
        self._update_dirty_state()
        self._set_status("Saved custom API key cleared.", "muted")

    def _on_discord_clear_bot_token(self) -> None:
        try:
            core.clear_discord_bot_token(self.paths)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "Could not clear the Discord bot token", str(exc), parent=self
            )
            return
        self._discord_bot_token_saved = False
        was_enabled = bool(self.current.discord_bot_enabled)
        if was_enabled:
            try:
                core.write_integrations(self.paths, {"discord_bot_enabled": False})
            except Exception:
                pass
            self.current.discord_bot_enabled = False
        self._loading = True
        try:
            self.var_discord_bot_token.set("")
            self.var_discord_bot_enabled.set(False)
        finally:
            self._loading = False
        self._update_discord_ui()
        self._update_summary()
        self._update_dirty_state()
        self._set_status("Discord bot token cleared. Bot actions are off.", "muted")

    def _copy_bot_invite(self) -> None:
        client_id = self.var_discord_client_id.get().strip()
        problem = discord_integration.client_id_error(client_id)
        if problem:
            messagebox.showerror("Check Discord settings", problem, parent=self)
            return
        url = discord_integration.bot_invite_url(client_id)
        if not url:
            messagebox.showerror(
                "Could not build the bot invite link",
                "Enter a valid Discord Client ID (Application ID) first.",
                parent=self,
            )
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(url)
            self.update_idletasks()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "Could not copy the bot invite link",
                f"{url}\n\n{exc}",
                parent=self,
            )
            return
        messagebox.showinfo(
            "Bot invite link copied",
            "Paste this link into your browser to add the bot to your server:\n\n" + url,
            parent=self,
        )
        self._set_status("Bot invite link copied to the clipboard.", "ok")

    def _probe_ides(self) -> None:
        if self._ide_probing:
            return
        self._ide_probing = True
        if self._ide_status_label is not None:
            self._ide_status_label.configure(
                text="Checking which IDEs are installed\u2026", fg=COLORS["muted"]
            )

        def work() -> None:
            try:
                installed = ide_integration.detect_installed()
            except Exception:  # noqa: BLE001 - detection is best effort
                installed = {}
            self._queue.put(("ides", installed))

        threading.Thread(target=work, name="settings-ides", daemon=True).start()

    def _update_ide_status(self) -> None:
        label = self._ide_status_label
        if label is None:
            return
        label.configure(
            text=ide_integration.describe_installed(self._ide_detected),
            fg=COLORS["muted"],
        )

    # ------------------------------------------------------------------
    # saving & actions
    # ------------------------------------------------------------------

    def _save(self, *, restart: bool = False) -> bool:
        if self._busy:
            return False
        try:
            desired = self._collect()
        except Exception as exc:  # noqa: BLE001 - malformed field value
            messagebox.showerror("Check your settings", str(exc), parent=self)
            return False
        errors = core.validate_settings(desired)
        typed_token = self.var_discord_bot_token.get().strip()
        token_problem = core.bot_token_validation_error(
            typed_token, self.paths, required=bool(desired.discord_bot_enabled)
        )
        typed_custom_key = self.var_custom_api_key.get().strip()
        if token_problem:
            errors.append(token_problem)
        custom_key_problem = core.custom_api_key_validation_error(typed_custom_key)
        if custom_key_problem:
            errors.append(custom_key_problem)
        if errors:
            messagebox.showerror(
                "Check your settings",
                "\n".join(f"• {error}" for error in errors),
                parent=self,
            )
            self._set_status("Some values need attention.", "danger")
            return False
        token_saved = False
        if typed_token:
            try:
                core.write_discord_bot_token(self.paths, typed_token)
            except Exception as exc:  # noqa: BLE001 - never echo the token
                messagebox.showerror(
                    "Could not save the Discord bot token", str(exc), parent=self
                )
                self._set_status("Could not save the Discord bot token.", "danger")
                return False
            self._discord_bot_token_saved = True
            self._loading = True
            try:
                self.var_discord_bot_token.set("")
            finally:
                self._loading = False
            token_saved = True
            self._update_discord_ui()
        custom_key_saved = False
        if typed_custom_key:
            try:
                core.write_custom_api_key(self.paths, typed_custom_key)
            except Exception as exc:  # noqa: BLE001 - never echo the key
                messagebox.showerror(
                    "Could not save the custom API key", str(exc), parent=self
                )
                self._set_status("Could not save the custom API key.", "danger")
                return False
            self._custom_api_key_saved = True
            self._loading = True
            try:
                self.var_custom_api_key.set("")
            finally:
                self._loading = False
            custom_key_saved = True
            self._update_custom_api_ui()
        if desired == self.current:
            self._update_dirty_state()
            if token_saved and custom_key_saved:
                self._set_status(
                    "Discord bot token and custom API key saved privately.", "ok"
                )
            elif custom_key_saved:
                self._set_status("Custom API key saved privately.", "ok")
            elif token_saved:
                self._set_status("Discord bot token saved privately.", "ok")
            else:
                self._set_status("No changes to save.", "muted")
            if restart:
                self._restart_jarvis()
            return True
        try:
            core.save_settings(
                self.current,
                desired,
                self.paths,
                env=self.env,
                shortcuts=self.shortcuts,
            )
        except Exception as exc:  # noqa: BLE001 - surface save errors to the user
            messagebox.showerror("Could not save settings", str(exc), parent=self)
            self._set_status("Could not save settings.", "danger")
            return False
        self.current = desired
        self._update_summary()
        self._update_discord_ui()
        self._update_custom_api_ui()
        self._update_dirty_state()
        self._set_status("Saved · restart Jarvis to apply the new settings", "ok")
        if restart:
            self._restart_jarvis()
        return True

    def _on_save_restart(self) -> None:
        self._save(restart=True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if hasattr(self, "_save_button"):
            self._save_button.set_disabled(self._busy)
            self._save_restart_button.set_disabled(self._busy)
        for button in (self._start_button, self._stop_button):
            if button is not None:
                button.set_disabled(self._busy)
        self._update_footer()

    def _on_start(self) -> None:
        if self._busy:
            return
        if core.listener_running():
            self._set_status("Jarvis is already running.", "muted")
            self._start_background_refresh(force=True)
            return
        self._set_busy(True)
        self._set_status("Starting Jarvis…", "muted")
        paths, env = self.paths, self.env

        def work() -> None:
            try:
                pid = core.start_listener(paths, env)
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("start_failed", str(exc)))
                return
            self._queue.put(("started", pid))

        threading.Thread(target=work, name="settings-start", daemon=True).start()

    def _on_stop(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self._set_status("Stopping Jarvis…", "muted")
        paths = self.paths

        def work() -> None:
            try:
                core.stop_listener(paths)
            except Exception:  # noqa: BLE001 - stopping is best effort
                pass
            self._queue.put(("stopped", True))

        threading.Thread(target=work, name="settings-stop", daemon=True).start()

    def _restart_jarvis(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self._set_status("Restarting Jarvis…", "muted")
        paths, env = self.paths, self.env

        def work() -> None:
            try:
                core.stop_listener(paths)
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline and core.listener_running():
                    time.sleep(0.12)
                time.sleep(0.35)
                pid = core.start_listener(paths, env)
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("restart_failed", str(exc)))
                return
            self._queue.put(("restarted", pid))

        threading.Thread(target=work, name="settings-restart", daemon=True).start()

    def _auto_refresh(self) -> None:
        if not self._busy:
            self._start_background_refresh()
        try:
            self.after(15000, self._auto_refresh)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # diagnostics & folders
    # ------------------------------------------------------------------

    def _python_for_scripts(self) -> Path:
        python = self.paths.root / ".venv" / "Scripts" / "python.exe"
        if python.is_file():
            return python
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            sibling = executable.with_name("python.exe")
            if sibling.is_file():
                return sibling
        return executable

    def _check_script(self) -> Path | None:
        for candidate in (
            self.paths.root / "installer" / "install.py",
            self.paths.app_dir.parent / "installer" / "install.py",
        ):
            if candidate.is_file():
                return candidate
        return None

    def _diagnostics_header(self) -> str:
        config_state = "found" if self.paths.config_file.is_file() else "not created yet"
        return "\n".join(
            [
                f"{core.APP_NAME} {core.APP_VERSION} — diagnostics",
                f"Install folder : {self.paths.root}",
                f"Config folder  : {self.paths.config_home}  (config.toml {config_state})",
                f"Wake listener  : {self.paths.wake_dir}",
                f"Python         : {self._python_for_scripts()}",
            ]
        )

    def _set_text(self, text: str) -> None:
        if self._output is None:
            return
        self._output.configure(state="normal")
        self._output.delete("1.0", "end")
        self._output.insert("1.0", text)
        self._output.configure(state="disabled")
        try:
            self._output.yview_moveto(0.0)
        except tk.TclError:
            pass

    def _output_wheel(self, event) -> str:
        if self._output is None:
            return "break"
        self._output.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _run_system_check(self) -> None:
        if self._check_running:
            return
        header = self._diagnostics_header()
        script = self._check_script()
        if script is None:
            self._set_text(
                header
                + "\n\nSystem check is unavailable because installer/install.py was not found.\n"
                "Re-run the installer to restore the installer folder."
            )
            return
        self._check_running = True
        if self._check_button is not None:
            self._check_button.set_disabled(True)
        self._set_text(header + "\n\nRunning system check…")
        python = self._python_for_scripts()
        command = [str(python), "-X", "utf8", "-u", str(script), "--check"]
        env = core.merged_environment(self.paths, self.env)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        cwd = self.paths.root

        def work() -> None:
            parts = [header, ""]
            try:
                result = core._run_hidden(command, timeout=90.0, cwd=cwd, env=env)
                output = (result.stdout or "").strip()
                error = (result.stderr or "").strip()
                parts.append(output or "(no output)")
                if error:
                    parts.extend(["", "stderr:", error])
                if result.returncode != 0:
                    parts.extend(["", f"check exited with code {result.returncode}"])
            except subprocess.TimeoutExpired:
                parts.append("System check timed out after 90 seconds.")
            except Exception as exc:  # noqa: BLE001
                parts.append(f"Could not run the system check: {exc}")
            self._queue.put(("check", "\n".join(parts)))

        threading.Thread(target=work, name="settings-check", daemon=True).start()

    def _open_path(self, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Could not open folder", f"{path}\n\n{exc}", parent=self)

    def _on_close(self) -> None:
        if self._busy and not messagebox.askyesno(
            "Jarvis is busy",
            "A start, stop, or restart is still in progress. Close the settings window anyway?",
            parent=self,
        ):
            return
        if self._dirty and not messagebox.askyesno(
            "Unsaved changes",
            "You have unsaved changes. Close without saving?",
            parent=self,
        ):
            return
        self.destroy()


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def enable_dpi_awareness() -> None:
    """Ask Windows for crisp (non-blurred) text on scaled displays."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def run_smoke_test(paths: core.AppPaths) -> int:
    """Build every page, edit + save through the real pipeline, and exit.

    Uses in-memory environment/shortcut stores so nothing outside the
    temporary ``paths`` is touched.  Used by CI and the validation suite.
    """
    paths.config_home.mkdir(parents=True, exist_ok=True)
    env = core.MemoryEnvStore()
    shortcuts = core.MemoryShortcutOps()
    app = SettingsApp(paths, env=env, shortcuts=shortcuts)
    try:
        app.update_idletasks()
        app.update()
        for key, _label in NAV_ITEMS:
            app.show_page(key)
            app.update_idletasks()
            app.update()
        friendly = next(
            preset.label for preset in core.persona_mod.PERSONALITIES if preset.id == "friendly"
        )
        alexa_label = core.wake_label("alexa")
        vscode_label = core.ide_label("vscode")
        app.var_threshold.set(0.4)
        app.var_cloud.set(True)
        app.var_assistant_name.set("Friday")
        app.var_personality.set(friendly)
        app.var_wake_model.set(alexa_label)
        app.var_access["web"].set(False)
        fake_token = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        app.var_spotify_enabled.set(True)
        app.var_spotify_client_id.set("0123456789abcdef0123456789abcdef")
        app.var_discord_enabled.set(False)
        app.var_discord_mute_hotkey.set("Ctrl + Alt + M")
        app.var_discord_deafen_hotkey.set("alt+shift+d")
        app.var_discord_rpc_enabled.set(True)
        app.var_discord_client_id.set("123456789012345678")
        app.var_discord_bot_enabled.set(True)
        app.var_discord_bot_token.set(fake_token)
        app.var_discord_default_guild.set("Alpha")
        fake_custom_key = "tk-smoke-custom-key-0123456789"
        app.var_custom_api_enabled.set(True)
        app.var_custom_api_base_url.set("https://api.example.com/v1")
        app.var_custom_api_model.set("deepseek-chat")
        app.var_custom_api_key.set(fake_custom_key)
        app.var_default_ide.set(vscode_label)
        app.update_idletasks()
        if not app._dirty:
            raise RuntimeError("Dirty tracking did not notice the form edits")
        if not app._save():
            raise RuntimeError("Saving through the settings form failed")
        if app._dirty:
            raise RuntimeError("The form is still marked dirty after saving")
        if app.var_discord_bot_token.get():
            raise RuntimeError("The typed Discord bot token was not cleared after saving")
        if app.var_custom_api_key.get():
            raise RuntimeError("The typed custom API key was not cleared after saving")
        expected_env = {
            core.ENV_WAKE_THRESHOLD: "0.40",
            core.ENV_CLOUD_TIERS: "1",
            core.ENV_ASSISTANT_NAME: "Friday",
            core.ENV_PERSONALITY: "friendly",
            core.ENV_WAKE_MODEL: "alexa",
            core.ENV_ACCESS_WEB: "0",
            core.ENV_DISCORD_MUTE_HOTKEY: "ctrl+alt+m",
            core.ENV_DISCORD_DEAFEN_HOTKEY: "alt+shift+d",
        }
        for name, value in expected_env.items():
            if env.get(name) != value:
                raise RuntimeError(f"{name} was not written correctly")
        integrations = core.read_integrations(paths)
        if set(integrations) != set(core.INTEGRATION_FIELDS):
            raise RuntimeError("integrations.json is missing fields")
        if not integrations["spotify_enabled"]:
            raise RuntimeError("Spotify enable flag was not persisted")
        if integrations["spotify_client_id"] != "0123456789abcdef0123456789abcdef":
            raise RuntimeError("Spotify client id was not persisted")
        if integrations["discord_enabled"] is not False:
            raise RuntimeError("Discord toggle was not persisted")
        if integrations.get("discord_rpc_enabled") is not True:
            raise RuntimeError("Discord RPC toggle was not persisted")
        if integrations.get("discord_client_id") != "123456789012345678":
            raise RuntimeError("Discord client id was not persisted")
        if integrations.get("discord_bot_enabled") is not True:
            raise RuntimeError("Discord bot toggle was not persisted")
        if integrations.get("discord_default_guild") != "Alpha":
            raise RuntimeError("Discord default server was not persisted")
        if integrations.get("custom_api_enabled") is not True:
            raise RuntimeError("Custom API enable flag was not persisted")
        if integrations.get("custom_api_base_url") != "https://api.example.com/v1":
            raise RuntimeError("Custom API base URL was not persisted")
        if integrations.get("custom_api_model") != "deepseek-chat":
            raise RuntimeError("Custom API model was not persisted")
        raw_integrations = paths.integrations_file.read_text(encoding="utf-8")
        if fake_token in raw_integrations or "bot_token" in raw_integrations:
            raise RuntimeError("integrations.json must never contain the bot token")
        if fake_custom_key in raw_integrations or "api_key" in raw_integrations:
            raise RuntimeError("integrations.json must never contain the custom API key")
        if not paths.custom_api_key_file.is_file():
            raise RuntimeError("The custom API key file was not written")
        custom_payload = json.loads(
            paths.custom_api_key_file.read_text(encoding="utf-8")
        )
        if custom_payload.get("api_key") != fake_custom_key:
            raise RuntimeError("The custom API key file did not store the key")
        if not core.custom_api_key_present(paths):
            raise RuntimeError("The stored custom API key was not detected")
        if not paths.discord_bot_token_file.is_file():
            raise RuntimeError("The Discord bot token file was not written")
        token_payload = json.loads(paths.discord_bot_token_file.read_text(encoding="utf-8"))
        if token_payload.get("token") != fake_token:
            raise RuntimeError("The Discord bot token file did not store the token")
        if not core.discord_bot_token_present(paths):
            raise RuntimeError("The stored Discord bot token was not detected")
        core.write_discord_tokens(
            paths,
            {
                "access_token": "smoke-access",
                "refresh_token": "smoke-refresh",
                "expires_at": 4102444800,
            },
        )
        if not core.discord_connected(paths):
            raise RuntimeError("Saved Discord tokens were not detected")
        core.clear_discord_tokens(paths)
        if core.discord_connected(paths):
            raise RuntimeError("Cleared Discord tokens were still detected")
        if integrations["default_ide"] != "vscode":
            raise RuntimeError("Default IDE was not persisted")
        reloaded = core.load_settings(paths, env)
        expected = {
            "assistant_name": "Friday",
            "personality": "friendly",
            "wake_model": "alexa",
            "wake_phrase": "Alexa",
            "access_web": False,
            "spotify_enabled": True,
            "discord_enabled": False,
            "discord_mute_hotkey": "ctrl+alt+m",
            "discord_deafen_hotkey": "alt+shift+d",
            "discord_rpc_enabled": True,
            "discord_client_id": "123456789012345678",
            "discord_bot_enabled": True,
            "discord_default_guild": "Alpha",
            "custom_api_enabled": True,
            "custom_api_base_url": "https://api.example.com/v1",
            "custom_api_model": "deepseek-chat",
            "default_ide": "vscode",
        }
        for field, value in expected.items():
            if getattr(reloaded, field) != value:
                raise RuntimeError(f"Reloaded {field} did not match the saved value")
        if reloaded != app.current:
            raise RuntimeError("Reloaded settings differ from the saved form state")
        core.clear_custom_api_key(paths)
        if core.custom_api_key_present(paths, env):
            raise RuntimeError("Cleared custom API key was still detected")
        app.var_wake_model.set(core.wake_label(core.CUSTOM_WAKE_MODEL))
        app.update_idletasks()
        if not app._dirty:
            raise RuntimeError("Changing the wake word did not mark the form dirty")
        app._load_form(app.current)
        app.show_page("overview")
        app.update_idletasks()
        app.update()
    finally:
        try:
            app.destroy()
        except tk.TclError:
            pass
    print(f"smoke-test OK: {len(NAV_ITEMS)} pages built, saved and reloaded cleanly")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="jarvis-settings",
        description="Jarvis Pilot Settings — configure the local voice assistant.",
    )
    parser.add_argument(
        "--root", default="", help="install folder (default: folder containing app/)"
    )
    parser.add_argument(
        "--config-home",
        default="",
        help="config folder (default: OPENJARVIS_HOME or ~/.openjarvis)",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="build every page with temporary paths, exercise save, and exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.smoke_test:
        with tempfile.TemporaryDirectory(prefix="jarvis-settings-smoke-") as tmp:
            root = args.root or str(Path(tmp) / "install")
            config_home = args.config_home or str(Path(tmp) / "config")
            paths = core.resolve_paths(root, config_home)
            enable_dpi_awareness()
            return run_smoke_test(paths)

    paths = core.resolve_paths(args.root or None, args.config_home or None)
    enable_dpi_awareness()
    try:
        app = SettingsApp(paths)
        app.mainloop()
    except Exception:  # noqa: BLE001 - pythonw has no console, so log + dialog
        details = traceback.format_exc()
        log_path = paths.config_home / "settings-error.log"
        try:
            paths.config_home.mkdir(parents=True, exist_ok=True)
            log_path.write_text(details, encoding="utf-8")
        except OSError:
            pass
        try:
            messagebox.showerror(
                "Jarvis Pilot Settings",
                "The settings app could not start.\n\n"
                + details.strip().splitlines()[-1]
                + f"\n\nDetails were written to {log_path}",
            )
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Small Tkinter widget toolkit for the Jarvis Pilot settings app.

Standard library only.  Everything here is presentation; persistence and
validation rules live in ``settings_core.py``.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

FONT = "Segoe UI"
F_TITLE = (FONT, 19, "bold")
F_SUBTITLE = (FONT, 10)
F_SECTION = (FONT, 11, "bold")
F_BODY = (FONT, 10)
F_BODY_BOLD = (FONT, 10, "bold")
F_SMALL = (FONT, 9)
F_SMALL_BOLD = (FONT, 9, "bold")
F_BUTTON = (FONT, 10, "bold")
F_MICRO = (FONT, 8, "bold")
F_STATUS = (FONT, 15, "bold")
F_MONO = ("Consolas", 10)

COLORS = {
    "bg": "#0b1017",
    "sidebar": "#0e141d",
    "nav_hover": "#131c29",
    "nav_active": "#152131",
    "card": "#121a24",
    "input": "#0d141d",
    "footer": "#0c121b",
    "border": "#1e2a3a",
    "border_strong": "#2a3a50",
    "text": "#e8eef6",
    "muted": "#8b9bb0",
    "faint": "#64748b",
    "accent": "#38bdf8",
    "accent_hover": "#7dd3fc",
    "accent_text": "#06121d",
    "accent_soft": "#0f2233",
    "accent_soft_border": "#1c3d55",
    "ok": "#34d399",
    "warn": "#fbbf24",
    "danger": "#f87171",
    "danger_bg": "#3a1d22",
    "danger_hover": "#4c2329",
    "secondary_bg": "#1a2636",
    "secondary_hover": "#243449",
    "ghost_hover": "#1a2534",
    "track_off": "#2a3646",
    "code_bg": "#080c12",
    "code_fg": "#c9d6e5",
}

_BUTTON_KINDS = {
    "primary": {
        "bg": COLORS["accent"],
        "fg": COLORS["accent_text"],
        "hover": COLORS["accent_hover"],
        "disabled_fg": "#4b5a6b",
        "disabled_bg": "#1c2f40",
    },
    "secondary": {
        "bg": COLORS["secondary_bg"],
        "fg": COLORS["text"],
        "hover": COLORS["secondary_hover"],
        "disabled_fg": COLORS["faint"],
        "disabled_bg": "#141d29",
    },
    "ghost": {
        "bg": COLORS["card"],
        "fg": COLORS["muted"],
        "hover": COLORS["ghost_hover"],
        "disabled_fg": COLORS["faint"],
        "disabled_bg": COLORS["card"],
    },
    "danger": {
        "bg": COLORS["danger_bg"],
        "fg": COLORS["danger"],
        "hover": COLORS["danger_hover"],
        "disabled_fg": COLORS["faint"],
        "disabled_bg": "#1f1519",
    },
}


# ---------------------------------------------------------------------------
# layout helpers
# ---------------------------------------------------------------------------


def make_card(parent: tk.Misc, *, padx: int = 18, pady: int = 16) -> tuple[tk.Frame, tk.Frame]:
    """A bordered card; returns ``(outer, inner)``."""
    outer = tk.Frame(
        parent,
        bg=COLORS["card"],
        highlightbackground=COLORS["border"],
        highlightcolor=COLORS["border"],
        highlightthickness=1,
        bd=0,
    )
    inner = tk.Frame(outer, bg=COLORS["card"])
    inner.pack(fill="both", expand=True, padx=padx, pady=pady)
    return outer, inner


def make_combobox(
    parent: tk.Misc, textvariable: tk.StringVar, *, width: int = 36
) -> ttk.Combobox:
    combo = ttk.Combobox(
        parent,
        textvariable=textvariable,
        state="readonly",
        style="Dark.TCombobox",
        width=width,
        font=F_BODY,
    )
    # Readonly comboboxes change selection on mouse-wheel by default; block it.
    combo.bind("<MouseWheel>", lambda _event: "break")
    return combo


def configure_styles(root: tk.Tk) -> None:
    """Dark ttk styling for comboboxes and scrollbars (clam theme allows colors)."""
    root.option_add("*TCombobox*Listbox.background", COLORS["input"])
    root.option_add("*TCombobox*Listbox.foreground", COLORS["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", "#1d4ed8")
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    root.option_add("*TCombobox*Listbox.font", F_BODY)
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Dark.TCombobox",
        fieldbackground=COLORS["input"],
        background=COLORS["input"],
        foreground=COLORS["text"],
        arrowcolor=COLORS["muted"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["input"],
        darkcolor=COLORS["input"],
        selectbackground=COLORS["input"],
        selectforeground=COLORS["text"],
        padding=(8, 5),
        relief="flat",
        font=F_BODY,
    )
    style.map(
        "Dark.TCombobox",
        fieldbackground=[("readonly", COLORS["input"]), ("disabled", COLORS["card"])],
        foreground=[("readonly", COLORS["text"]), ("disabled", COLORS["faint"])],
        selectbackground=[("readonly", COLORS["input"])],
        selectforeground=[("readonly", COLORS["text"])],
        background=[
            ("readonly", COLORS["input"]),
            ("active", COLORS["input"]),
            ("pressed", COLORS["input"]),
        ],
        arrowcolor=[("active", COLORS["accent"]), ("disabled", COLORS["faint"])],
        bordercolor=[("focus", COLORS["accent"]), ("!focus", COLORS["border"])],
        lightcolor=[("focus", COLORS["accent"]), ("!focus", COLORS["input"])],
        darkcolor=[("focus", COLORS["accent"]), ("!focus", COLORS["input"])],
    )
    style.configure(
        "Dark.Vertical.TScrollbar",
        background=COLORS["border_strong"],
        troughcolor=COLORS["bg"],
        bordercolor=COLORS["bg"],
        arrowcolor=COLORS["muted"],
        lightcolor=COLORS["border_strong"],
        darkcolor=COLORS["border_strong"],
        relief="flat",
        arrowsize=12,
        width=10,
    )
    style.map("Dark.Vertical.TScrollbar", background=[("active", COLORS["muted"])])


# ---------------------------------------------------------------------------
# widgets
# ---------------------------------------------------------------------------


class FlatButton(tk.Button):
    """Flat, colored button (tk.Button honors bg on Windows; ttk.Button does not)."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command=None,
        *,
        kind: str = "secondary",
        padx: int = 14,
        pady: int = 7,
        font=F_BUTTON,
        **kwargs,
    ) -> None:
        self._kind = kind if kind in _BUTTON_KINDS else "secondary"
        palette = _BUTTON_KINDS[self._kind]
        self._bg = palette["bg"]
        self._hover = palette["hover"]
        super().__init__(
            parent,
            text=text,
            command=command,
            bg=palette["bg"],
            fg=palette["fg"],
            activebackground=palette["hover"],
            activeforeground=palette["fg"],
            disabledforeground=palette["disabled_fg"],
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=font,
            padx=padx,
            pady=pady,
            cursor="hand2",
            takefocus=1,
            **kwargs,
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _is_disabled(self) -> bool:
        return str(self["state"]) == "disabled"

    def _on_enter(self, _event) -> None:
        if not self._is_disabled():
            self.configure(bg=self._hover)

    def _on_leave(self, _event) -> None:
        if not self._is_disabled():
            self.configure(bg=self._bg)

    def set_disabled(self, disabled: bool) -> None:
        self.configure(state="disabled" if disabled else "normal")
        palette = _BUTTON_KINDS[self._kind]
        self.configure(bg=palette["disabled_bg"] if disabled else palette["bg"])


class ToggleSwitch(tk.Canvas):
    """Pill-shaped on/off switch bound to a BooleanVar."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.BooleanVar,
        command=None,
        *,
        bg: str,
        width: int = 46,
        height: int = 26,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            takefocus=1,
        )
        self.variable = variable
        self.command = command
        self._cw = width
        self._ch = height
        self._focused = False
        self.bind("<Button-1>", self._toggle)
        self.bind("<space>", self._toggle)
        self.bind("<Return>", self._toggle)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        variable.trace_add("write", lambda *_args: self._draw())
        self._draw()

    def _on_focus_in(self, _event) -> None:
        self._focused = True
        self._draw()

    def _on_focus_out(self, _event) -> None:
        self._focused = False
        self._draw()

    def _toggle(self, _event=None) -> str:
        self.variable.set(not bool(self.variable.get()))
        if self.command:
            self.command()
        return "break"

    def _draw(self) -> None:
        self.delete("all")
        on = bool(self.variable.get())
        bg = self.cget("bg")
        w, h = self._cw, self._ch
        track = COLORS["accent"] if on else COLORS["track_off"]
        r = (h - 4) / 2.0
        # pill = left cap + right cap + connecting rectangle
        self.create_oval(1, 2, 2 * r + 1, h - 2, fill=track, outline=track)
        self.create_oval(w - 2 * r - 1, 2, w - 1, h - 2, fill=track, outline=track)
        self.create_rectangle(r + 1, 2, w - r - 1, h - 2, fill=track, outline=track)
        if self._focused:
            self.create_oval(0, 1, 2 * r + 2, h - 1, outline="#e0f2fe", width=1)
            self.create_oval(w - 2 * r - 2, 1, w, h - 1, outline="#e0f2fe", width=1)
        knob = h - 8
        x = (w - 4 - knob) if on else 4
        self.create_oval(x, 4, x + knob, 4 + knob, fill="#ffffff", outline="")
        if on:
            self.create_oval(x + knob * 0.32, 4 + knob * 0.32, x + knob * 0.68, 4 + knob * 0.68, fill=COLORS["accent_text"], outline="")
        # keep the canvas background visible around the pill
        self.configure(bg=bg)


class Slider(tk.Canvas):
    """Canvas slider with a thin track, accent fill, and drag/keyboard control."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.DoubleVar,
        *,
        minimum: float,
        maximum: float,
        step: float,
        width: int = 340,
        height: int = 28,
        command=None,
        bg: str | None = None,
    ) -> None:
        self._bg = bg or COLORS["card"]
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=self._bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            takefocus=1,
        )
        self.variable = variable
        self.minimum = float(minimum)
        self.maximum = float(maximum)
        self.step = float(step)
        self.command = command
        self._cw = width
        self._ch = height
        self._focused = False
        self.bind("<Button-1>", self._on_pointer)
        self.bind("<B1-Motion>", self._on_pointer)
        self.bind("<Left>", lambda _event: self._nudge(-1))
        self.bind("<Right>", lambda _event: self._nudge(1))
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        variable.trace_add("write", self._on_variable)
        self._draw()

    def _on_variable(self, *_args) -> None:
        self._draw()

    def _on_focus_in(self, _event) -> None:
        self._focused = True
        self._draw()

    def _on_focus_out(self, _event) -> None:
        self._focused = False
        self._draw()

    def _pad(self) -> float:
        return 10.0

    def _value_to_x(self, value: float) -> float:
        span = self.maximum - self.minimum
        frac = 0.0 if span <= 0 else (float(value) - self.minimum) / span
        frac = max(0.0, min(1.0, frac))
        return self._pad() + frac * (self._cw - 2 * self._pad())

    def _quantize(self, value: float) -> float:
        steps = round((value - self.minimum) / self.step)
        snapped = self.minimum + steps * self.step
        snapped = max(self.minimum, min(self.maximum, snapped))
        return round(snapped, 6)

    def _x_to_value(self, x: float) -> float:
        frac = (float(x) - self._pad()) / max(1.0, self._cw - 2 * self._pad())
        frac = max(0.0, min(1.0, frac))
        return self._quantize(self.minimum + frac * (self.maximum - self.minimum))

    def _apply(self, value: float) -> None:
        value = self._quantize(value)
        try:
            current = float(self.variable.get())
        except (tk.TclError, ValueError):
            current = float("nan")
        if abs(current - value) > 1e-9 or current != current:
            self.variable.set(value)
            if self.command:
                self.command()

    def _on_pointer(self, event) -> None:
        self.focus_set()
        self._apply(self._x_to_value(event.x))

    def _nudge(self, direction: int) -> str:
        try:
            current = float(self.variable.get())
        except (tk.TclError, ValueError):
            current = self.minimum
        self._apply(current + direction * self.step)
        return "break"

    def _draw(self) -> None:
        self.delete("all")
        try:
            value = float(self.variable.get())
        except (tk.TclError, ValueError):
            value = self.minimum
        cy = self._ch / 2.0
        x0 = self._pad()
        x1 = self._cw - self._pad()
        x = self._value_to_x(value)
        self.create_line(x0, cy, x1, cy, width=4, capstyle="round", fill=COLORS["track_off"])
        if x > x0 + 0.5:
            self.create_line(x0, cy, x, cy, width=4, capstyle="round", fill=COLORS["accent"])
        r = 7.0
        if self._focused:
            self.create_oval(
                x - r - 3.5,
                cy - r - 3.5,
                x + r + 3.5,
                cy + r + 3.5,
                fill=self._bg,
                outline=COLORS["accent"],
                width=1.5,
            )
        self.create_oval(x - r, cy - r, x + r, cy + r, fill="#f8fafc", outline="")


class NavItem(tk.Frame):
    """Sidebar navigation entry with an accent indicator bar when active."""

    def __init__(self, parent: tk.Misc, text: str, command) -> None:
        super().__init__(parent, bg=COLORS["sidebar"], cursor="hand2")
        self._command = command
        self._active = False
        self.indicator = tk.Frame(self, width=3, bg=COLORS["sidebar"])
        self.indicator.pack(side="left", fill="y")
        self.indicator.pack_propagate(False)
        self.label = tk.Label(
            self,
            text=text,
            bg=COLORS["sidebar"],
            fg=COLORS["muted"],
            font=(FONT, 10, "bold"),
            anchor="w",
            padx=12,
            pady=8,
        )
        self.label.pack(side="left", fill="both", expand=True)
        for widget in (self, self.label):
            widget.bind("<Button-1>", self._on_click)
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)

    def _on_click(self, _event) -> None:
        self._command()

    def _paint(self, bg: str, fg: str, indicator: str) -> None:
        self.configure(bg=bg)
        self.label.configure(bg=bg, fg=fg)
        self.indicator.configure(bg=indicator)

    def _on_enter(self, _event) -> None:
        if not self._active:
            self._paint(COLORS["nav_hover"], COLORS["text"], COLORS["nav_hover"])

    def _on_leave(self, _event) -> None:
        if not self._active:
            self._paint(COLORS["sidebar"], COLORS["muted"], COLORS["sidebar"])

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active:
            self._paint(COLORS["nav_active"], COLORS["text"], COLORS["accent"])
        else:
            self._paint(COLORS["sidebar"], COLORS["muted"], COLORS["sidebar"])


def auto_wrap(
    label: tk.Label, container: tk.Misc, *, margin: int = 0, minimum: int = 120
) -> tk.Label:
    """Keep ``label``'s wraplength equal to its container width minus margin.

    Labels with a fixed wraplength either clip when the window is narrowed or
    leave dead space on wide windows; binding to the container avoids both.
    """
    def on_configure(event) -> None:
        width = max(minimum, int(event.width) - margin)
        try:
            current = int(float(label.cget("wraplength") or 0))
        except (tk.TclError, ValueError):
            current = 0
        if abs(current - width) > 1:
            try:
                label.configure(wraplength=width)
            except tk.TclError:
                pass

    container.bind("<Configure>", on_configure, add="+")
    return label


class ScrollArea(tk.Frame):
    """Vertically scrollable page container; ``inner`` holds page content.

    The scrollbar only appears when it is needed.
    """

    def __init__(self, parent: tk.Misc, *, bg: str = COLORS["bg"]) -> None:
        super().__init__(parent, bg=bg)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vbar = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self.canvas.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self._vbar_visible = False
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    def _update_scrollbar(self) -> None:
        try:
            needs = self.inner.winfo_reqheight() > self.canvas.winfo_height() + 1
        except tk.TclError:
            needs = False
        if needs and not self._vbar_visible:
            self.vbar.grid(row=0, column=1, sticky="ns")
            self._vbar_visible = True
        elif not needs and self._vbar_visible:
            self.vbar.grid_remove()
            self._vbar_visible = False

    def _on_inner_configure(self, _event) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self._update_scrollbar()

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._window, width=event.width)
        self._update_scrollbar()

    def scroll_by_wheel(self, delta: int) -> None:
        try:
            if self.inner.winfo_reqheight() > self.canvas.winfo_height() + 1:
                self.canvas.yview_scroll(int(-delta / 120), "units")
        except tk.TclError:
            pass


def combo_values(combo: ttk.Combobox) -> list[str]:
    """Return a combobox's values as a plain list (Tk may return str or tuple)."""
    raw = combo.cget("values")
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            return [str(item) for item in combo.tk.splitlist(raw)]
        except tk.TclError:
            return [raw]
    return [str(item) for item in raw]

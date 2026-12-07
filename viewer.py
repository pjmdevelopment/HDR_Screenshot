"""
Screenshot editor / preview window.

Shown after a capture when "After capture → Open editor" is selected.  Lets the
user annotate the tone-mapped SDR image (rectangle, ellipse, arrow, line, pen,
highlighter, text, blur/redact, crop) and then **Save** (PNG/JPG), **Copy** to
the clipboard, or **Pin** the result as a floating always-on-top window.
Every toolbar control has a hover tooltip.
**New shot** re-runs the region selection and reuses this window for the result.

Design
──────
  • Built as a tk.Toplevel of the shared UI root (passed in), so it lives on the
    UI thread alongside the toolbar/overlay/toast.  Call ``create_viewer`` from
    the UI thread (ui.open_viewer marshals this for you).

  • Annotations are stored as plain dicts in *full-image* coordinates (the
    authoritative model).  Two renderers draw them with Pillow:
        – a fast one onto a pre-scaled display copy (shown on the canvas),
        – a full-resolution one used only for Save / Copy / Pin.
    During an active drag the in-progress shape is drawn as a lightweight canvas
    item; on release it is committed to the model and the display is re-rendered
    once.  This keeps interaction snappy on 4K while output stays full-res.

  • No move/select of committed shapes — use Undo.  (Kept intentionally simple.)

  • "New shot" hands control back to the capture layer via the ``on_new``
    callback and *withdraws* this window rather than destroying it: if the user
    cancels the selection the editor comes back untouched, and only a capture
    that actually reaches ``create_viewer`` replaces it.
"""
from __future__ import annotations

import math
import os
import tkinter as tk
from tkinter import filedialog
from typing import Callable

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageTk

import clipboard_win

# ── Palette (matches ui.py) ───────────────────────────────────────────────────
_BG       = "#1f1f2b"
_BG_HOV   = "#2c2c3d"
_FG       = "#e6e6e6"
_ACCENT   = "#3b6ea5"
_ACCENT_H = "#4f86c6"
_FONT     = ("Segoe UI", 10)

# Drawing colour swatches
_SWATCHES = [
    ("#ff3b30", (255, 59, 48),   "Red"),
    ("#ffcc00", (255, 204, 0),   "Yellow"),
    ("#34c759", (52, 199, 89),   "Green"),
    ("#0a84ff", (10, 132, 255),  "Blue"),
    ("#ffffff", (255, 255, 255), "White"),
    ("#1a1a1a", (26, 26, 26),    "Black"),
]

# Stroke-width presets (in full-image pixels): Small / Medium / Large
_WIDTHS = {"S": 3, "M": 6, "L": 10}
_WIDTH_TIPS = {"S": "Thin", "M": "Medium", "L": "Thick"}

# The highlighter is a broad marker: its stroke is this many times the chosen
# S/M/L width (12 / 24 / 40 px), drawn at one of these opacities (alpha 0–255).
_HL_WIDTH_MULT = 4
_HL_OPACITIES = {"30%": 77, "50%": 128, "70%": 179}
_HL_DEFAULT_OPACITY = "50%"

# Hover delay before a toolbar tooltip appears.
_TIP_DELAY_MS = 450

# Tools and the toolbar glyphs that select them
_TOOLS = [
    ("rect",      "▭",  "Rectangle"),
    ("ellipse",   "◯",  "Ellipse"),
    ("arrow",     "↗",  "Arrow"),
    ("line",      "／",  "Line"),
    ("pen",       "✎",  "Pen"),
    ("highlight", "▤",  "Highlighter — translucent marker"),
    ("text",      "T",  "Text — click to place, Enter to finish"),
    ("blur",      "░",  "Blur / redact"),
    ("crop",      "⛶",  "Crop — drag the area to keep"),
]

_MAX_UNDO = 30

# Milliseconds to wait after withdrawing the editor for a "New shot" so the
# compositor produces an editor-free frame.  Only needed when the window could
# not be excluded from capture (pre-Windows 10 2004).
_NEW_SETTLE_MS = 130

# Keep references to floating pinned windows so they are not garbage-collected.
_pins: list[tk.Toplevel] = []

# The editor that hid itself for a "New shot" and is waiting to be either
# replaced by the fresh capture or restored if the user cancels.  Only ever
# touched from the UI thread.
_pending_replace: "_Viewer | None" = None

# Every editor that has been opened and not yet closed, so single-instance mode
# can close them all when a new capture arrives.  UI thread only.
_viewers: "list[_Viewer]" = []


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, max(8, size))
        except Exception:
            continue
    return ImageFont.load_default()


def _blend_stroke(img: Image.Image, pts: list, col: tuple, width: int,
                  alpha: int) -> Image.Image:
    """Blend a translucent marker stroke through *pts* onto *img*.

    The stroke is drawn into a coverage mask rather than as a semi-transparent
    line, so where it crosses itself it stays one even tint instead of
    darkening — like a real highlighter."""
    if len(pts) < 2:
        return img
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    d.line(pts, fill=alpha, width=width, joint="curve")
    r = width / 2.0
    for (x, y) in (pts[0], pts[-1]):            # round the two ends
        d.ellipse((x - r, y - r, x + r, y + r), fill=alpha)
    solid = Image.new(img.mode, img.size, col + ((255,) if img.mode == "RGBA" else ()))
    return Image.composite(solid, img, mask)


class _Tooltip:
    """Small hover hint for a widget: appears after a short delay, hides on
    leave or click.  Its window is a child of the widget, so it goes away with
    the editor."""

    def __init__(self, widget: tk.Misc, text: str) -> None:
        self._widget = widget
        self._text = text
        self._after: str | None = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>",       self._schedule, add="+")
        widget.bind("<Leave>",       self._hide,     add="+")
        widget.bind("<ButtonPress>", self._hide,     add="+")

    def _schedule(self, _e=None) -> None:
        self._cancel()
        self._after = self._widget.after(_TIP_DELAY_MS, self._show)

    def _cancel(self) -> None:
        if self._after is not None:
            try:
                self._widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self) -> None:
        self._after = None
        if self._tip is not None:
            return
        try:
            tip = tk.Toplevel(self._widget)
            tip.overrideredirect(True)
            tip.attributes("-topmost", True)    # above an "Always on top" editor
            tk.Label(tip, text=self._text, bg="#2c2c3d", fg=_FG, font=_FONT,
                     padx=7, pady=3, bd=1, relief="solid").pack()
            tip.update_idletasks()
            w = self._widget
            tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
            x = w.winfo_rootx() + (w.winfo_width() - tw) // 2
            y = w.winfo_rooty() + w.winfo_height() + 4
            if y + th > w.winfo_screenheight():      # no room below: go above
                y = w.winfo_rooty() - th - 4
            x = min(max(0, x), w.winfo_screenwidth() - tw)
            tip.geometry(f"+{x}+{y}")
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, _e=None) -> None:
        self._cancel()
        tip, self._tip = self._tip, None
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                pass


def _render(base_rgb: Image.Image, shapes: list[dict], scale: float) -> Image.Image:
    """Draw *shapes* (full-image coords) onto a copy of *base_rgb*, scaling each
    coordinate/width by *scale*.  Returns an RGB image the size of *base_rgb*."""
    img = base_rgb.convert("RGBA")

    for s in shapes:
        t   = s["type"]
        col = tuple(s["color"])
        w   = max(1, int(round(s["width"] * scale)))
        pts = [(x * scale, y * scale) for (x, y) in s["points"]]
        draw = ImageDraw.Draw(img)

        if t in ("rect", "ellipse"):
            (x1, y1), (x2, y2) = pts[0], pts[1]
            box = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
            fill = col + (255,) if s.get("fill") else None
            if t == "rect":
                draw.rectangle(box, outline=col + (255,), width=w, fill=fill)
            else:
                draw.ellipse(box, outline=col + (255,), width=w, fill=fill)

        elif t in ("line", "pen"):
            if len(pts) >= 2:
                draw.line(pts, fill=col + (255,), width=w, joint="curve")

        elif t == "arrow":
            (x1, y1), (x2, y2) = pts[0], pts[1]
            draw.line([(x1, y1), (x2, y2)], fill=col + (255,), width=w)
            ang  = math.atan2(y2 - y1, x2 - x1)
            head = max(10.0, w * 4.0)
            for da in (math.radians(150), math.radians(-150)):
                hx = x2 + head * math.cos(ang + da)
                hy = y2 + head * math.sin(ang + da)
                draw.line([(x2, y2), (hx, hy)], fill=col + (255,), width=w)

        elif t == "highlight":
            img = _blend_stroke(img, pts, col, w,
                                s.get("opacity", _HL_OPACITIES[_HL_DEFAULT_OPACITY]))

        elif t == "text":
            draw.text(pts[0], s.get("text", ""), fill=col + (255,),
                      font=_font(int(round(s.get("fontsize", 24) * scale))))

        elif t == "blur":
            (x1, y1), (x2, y2) = pts[0], pts[1]
            box = (int(min(x1, x2)), int(min(y1, y2)),
                   int(max(x1, x2)), int(max(y1, y2)))
            if box[2] - box[0] > 1 and box[3] - box[1] > 1:
                region = img.crop(box).filter(
                    ImageFilter.GaussianBlur(radius=max(4, int(round(12 * scale)))))
                img.paste(region, box)

    return img.convert("RGB")


class _Viewer:
    def __init__(self, root: tk.Misc, image: Image.Image, *,
                 save_folder: str, suggested_name: str, jpg_quality: int,
                 exclude_fn: Callable[[tk.Misc], bool] | None,
                 on_new: Callable[[Callable[[], None]], None] | None = None,
                 always_on_top: bool = False,
                 on_aot_changed: Callable[[bool], None] | None = None) -> None:
        self._base_full   = image.convert("RGB")
        self._save_folder = save_folder
        self._suggested   = suggested_name
        self._jpg_quality = int(jpg_quality)
        self._exclude_fn  = exclude_fn
        self._on_new      = on_new
        self._on_aot_changed = on_aot_changed
        self._start_on_top = bool(always_on_top)

        self._shapes: list[dict] = []
        self._undo: list[tuple[Image.Image, list[dict]]] = []
        self._redo: list[tuple[Image.Image, list[dict]]] = []

        self._tool  = "rect"
        self._color = _SWATCHES[0][1]
        self._width = _WIDTHS["M"]
        self._fill  = False
        self._opacity = _HL_OPACITIES[_HL_DEFAULT_OPACITY]

        self._drag_start: tuple[int, int] | None = None
        self._pen_pts: list[tuple[int, int]] = []
        self._preview_ids: list[int] = []
        # Live highlighter preview: the display as it was when the stroke
        # started, and the pending redraw (coalesced to one per ~frame).
        self._hl_base: Image.Image | None = None
        self._hl_after: str | None = None
        self._text_entry: tk.Entry | None = None
        self._undo_btn: tk.Button | None = None
        self._redo_btn: tk.Button | None = None

        # ── Display scale ──────────────────────────────────────────────────
        self._win = tk.Toplevel(root)
        self._win.title("HDR Screenshot — Editor")
        self._win.configure(bg=_BG)
        sw = self._win.winfo_screenwidth()
        sh = self._win.winfo_screenheight()
        self._max_w = int(sw * 0.92)
        self._max_h = int(sh * 0.84)
        self._recompute_scale()

        self._excluded = False
        if exclude_fn:
            try:
                self._excluded = bool(exclude_fn(self._win))
            except Exception:
                pass

        self._build_ui()
        self._render_display()
        self._center()
        self._win.protocol("WM_DELETE_WINDOW", self._win.destroy)
        # Bound on the Toplevel, which sits in every child widget's bindtags, so
        # the shortcuts also fire while focus is in the text-annotation Entry.
        self._win.bind("<Control-z>",       lambda _e: self._do_undo())
        self._win.bind("<Control-y>",       lambda _e: self._do_redo())
        self._win.bind("<Control-Shift-Z>", lambda _e: self._do_redo())
        self._win.bind("<Control-n>", lambda _e: self._do_new())
        self._win.bind("<Escape>",    lambda _e: self._win.destroy())
        _viewers.append(self)

    # ── Geometry ───────────────────────────────────────────────────────────

    def _recompute_scale(self) -> None:
        w, h = self._base_full.size
        self._scale = min(1.0, self._max_w / w, self._max_h / h)
        self._disp_size = (max(1, int(w * self._scale)),
                           max(1, int(h * self._scale)))
        self._base_disp = self._base_full.resize(self._disp_size, Image.LANCZOS)

    def _center(self) -> None:
        self._win.update_idletasks()
        w = self._win.winfo_reqwidth()
        h = self._win.winfo_reqheight()
        sw = self._win.winfo_screenwidth()
        sh = self._win.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        self._win.geometry(f"+{x}+{y}")

    # ── UI construction ─────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        # Top toolbar: tools, colours, widths, fill, undo/redo
        top = tk.Frame(self._win, bg=_BG, padx=6, pady=5)
        top.pack(fill="x")

        self._tool_buttons: dict[str, tk.Button] = {}
        for tool, glyph, tip in _TOOLS:
            b = tk.Button(top, text=glyph, font=("Segoe UI", 11), width=2,
                          bg=_BG_HOV, fg=_FG, activebackground=_ACCENT_H,
                          activeforeground=_FG, relief="flat", bd=0,
                          cursor="hand2",
                          command=lambda t=tool: self._set_tool(t))
            b.pack(side="left", padx=1)
            self._tool_buttons[tool] = b
            _Tooltip(b, tip)

        tk.Frame(top, bg="#3a3a4d", width=1, height=22).pack(side="left", padx=8)

        # Each swatch sits in a 2px frame that lights up for the current colour
        # (a Button's own highlight ring does not draw on Windows).
        self._swatch_rings: dict[tuple, tk.Frame] = {}
        for hexcol, rgb, name in _SWATCHES:
            ring = tk.Frame(top, bg=_BG, padx=2, pady=2)
            ring.pack(side="left")
            sw = tk.Button(ring, bg=hexcol, activebackground=hexcol, width=2,
                           relief="flat", bd=1, cursor="hand2",
                           command=lambda c=rgb: self._set_color(c))
            sw.pack()
            self._swatch_rings[rgb] = ring
            _Tooltip(sw, name)

        tk.Frame(top, bg="#3a3a4d", width=1, height=22).pack(side="left", padx=8)

        self._width_buttons: dict[str, tk.Button] = {}
        for name, _val in _WIDTHS.items():
            b = tk.Button(top, text=name, font=_FONT, width=2,
                          bg=_BG_HOV, fg=_FG, activebackground=_ACCENT_H,
                          activeforeground=_FG, relief="flat", bd=0,
                          cursor="hand2",
                          command=lambda n=name: self._set_width(n))
            b.pack(side="left", padx=1)
            self._width_buttons[name] = b
            _Tooltip(b, f"{_WIDTH_TIPS[name]} line / text size")

        self._fill_var = tk.BooleanVar(value=False)
        self._fill_cb = tk.Checkbutton(
            top, text="Fill", variable=self._fill_var,
            command=self._on_fill, bg=_BG, fg=_FG, selectcolor=_BG,
            activebackground=_BG, activeforeground=_FG, font=_FONT,
            bd=0, highlightthickness=0)
        self._fill_cb.pack(side="left", padx=(8, 2))
        _Tooltip(self._fill_cb, "Fill rectangles and ellipses solid")

        # Highlighter opacity — only shown while the highlighter is selected.
        self._opacity_frame = tk.Frame(top, bg=_BG)
        tk.Label(self._opacity_frame, text="Opacity", bg=_BG, fg="#9a9aae",
                 font=_FONT).pack(side="left", padx=(8, 3))
        self._opacity_buttons: dict[str, tk.Button] = {}
        for name in _HL_OPACITIES:
            b = tk.Button(self._opacity_frame, text=name, font=_FONT,
                          bg=_BG_HOV, fg=_FG, activebackground=_ACCENT_H,
                          activeforeground=_FG, relief="flat", bd=0, padx=4,
                          cursor="hand2",
                          command=lambda n=name: self._set_opacity(n))
            b.pack(side="left", padx=1)
            self._opacity_buttons[name] = b
            _Tooltip(b, f"Highlighter opacity {name}")

        self._history_sep = tk.Frame(top, bg="#3a3a4d", width=1, height=22)
        self._history_sep.pack(side="left", padx=8)
        self._undo_btn = self._btn(top, "↶ Undo", self._do_undo, accent=False)
        self._redo_btn = self._btn(top, "↷ Redo", self._do_redo, accent=False)
        _Tooltip(self._undo_btn, "Undo (Ctrl+Z)")
        _Tooltip(self._redo_btn, "Redo (Ctrl+Y)")
        self._sync_history_buttons()

        # Canvas
        self._canvas = tk.Canvas(self._win, width=self._disp_size[0],
                                 height=self._disp_size[1], bg="#101018",
                                 highlightthickness=0, bd=0, cursor="crosshair")
        self._canvas.pack()
        self._img_id = self._canvas.create_image(0, 0, anchor="nw")
        self._canvas.bind("<ButtonPress-1>",   self._on_press)
        self._canvas.bind("<B1-Motion>",       self._on_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_release)

        # Bottom bar: status + actions
        bot = tk.Frame(self._win, bg=_BG, padx=6, pady=6)
        bot.pack(fill="x")

        # "New shot" sits on the left, away from the output actions — it feeds
        # the editor rather than emitting from it.
        if self._on_new is not None:
            _Tooltip(self._btn(bot, "✛ New shot", self._do_new, accent=False),
                     "Take a new region screenshot into this editor (Ctrl+N)")

        self._status = tk.Label(bot, text="", bg=_BG, fg="#9a9aae", font=_FONT)
        self._status.pack(side="left", padx=4)

        for text, cmd, accent, tip in (
            ("Close",   self._win.destroy, False, "Close without saving (Esc)"),
            ("💾 Save", self._do_save,     True,  "Save as PNG or JPG…"),
            ("⧉ Copy",  self._do_copy,     True,  "Copy the image to the clipboard"),
            ("📌 Pin",  self._do_pin,      False,
             "Pin as a floating always-on-top image "
             "(drag to move, double- or right-click to close)"),
        ):
            b = self._btn(bot, text, cmd, accent=accent)
            b.pack_configure(side="right")
            _Tooltip(b, tip)

        self._aot_var = tk.BooleanVar(value=self._start_on_top)
        aot = tk.Checkbutton(bot, text="Always on top", variable=self._aot_var,
                             command=self._on_aot, bg=_BG, fg=_FG, selectcolor=_BG,
                             activebackground=_BG, activeforeground=_FG, font=_FONT,
                             bd=0, highlightthickness=0)
        aot.pack(side="right", padx=8)
        _Tooltip(aot, "Keep this editor above other windows")

        self._set_tool("rect")
        self._set_width("M")
        self._set_color(self._color)
        self._set_opacity(_HL_DEFAULT_OPACITY)
        if self._start_on_top:
            self._apply_aot()

    def _btn(self, parent: tk.Misc, text: str, cmd: Callable,
             accent: bool = True) -> tk.Button:
        bg = _ACCENT if accent else _BG_HOV
        hov = _ACCENT_H if accent else _BG
        b = tk.Button(parent, text=text, command=cmd, font=_FONT, bg=bg, fg=_FG,
                      activebackground=hov, activeforeground=_FG,
                      disabledforeground="#63637a", relief="flat",
                      bd=0, padx=10, pady=4, cursor="hand2")
        b.pack(side="left", padx=3)
        # Skip the hover tint while disabled, or a dead button still lights up.
        b.bind("<Enter>", lambda _e: b.configure(bg=hov)
               if str(b["state"]) != "disabled" else None)
        b.bind("<Leave>", lambda _e: b.configure(bg=bg))
        return b

    # ── Tool / style selection ───────────────────────────────────────────────

    def _set_tool(self, tool: str) -> None:
        self._commit_text_entry()
        self._tool = tool
        for t, b in self._tool_buttons.items():
            b.configure(bg=_ACCENT if t == tool else _BG_HOV)
        self._canvas.configure(cursor="xterm" if tool == "text" else "crosshair")
        if tool == "highlight":
            self._opacity_frame.pack(side="left", before=self._history_sep)
        else:
            self._opacity_frame.pack_forget()

    def _set_color(self, rgb: tuple) -> None:
        self._color = rgb
        for c, ring in self._swatch_rings.items():
            ring.configure(bg=_FG if c == rgb else _BG)

    def _set_opacity(self, name: str) -> None:
        self._opacity = _HL_OPACITIES[name]
        for n, b in self._opacity_buttons.items():
            b.configure(bg=_ACCENT if n == name else _BG_HOV)

    def _set_width(self, name: str) -> None:
        self._width = _WIDTHS[name]
        for n, b in self._width_buttons.items():
            b.configure(bg=_ACCENT if n == name else _BG_HOV)

    def _on_fill(self) -> None:
        self._fill = bool(self._fill_var.get())

    def _on_aot(self) -> None:
        self._apply_aot()
        # Remember the choice so the next editor opens the same way.
        if self._on_aot_changed is not None:
            try:
                self._on_aot_changed(bool(self._aot_var.get()))
            except Exception as exc:
                print(f"[viewer] could not save always-on-top: {exc}")

    def _apply_aot(self) -> None:
        try:
            self._win.attributes("-topmost", bool(self._aot_var.get()))
        except Exception:
            pass

    # ── Coordinate helpers ───────────────────────────────────────────────────

    def _to_img(self, cx: float, cy: float) -> tuple[int, int]:
        w, h = self._base_full.size
        x = min(max(int(round(cx / self._scale)), 0), w)
        y = min(max(int(round(cy / self._scale)), 0), h)
        return x, y

    def _disp_w(self) -> int:
        return max(1, int(round(self._width * self._scale)))

    def _hexcolor(self) -> str:
        return "#%02x%02x%02x" % self._color

    def _clear_preview(self) -> None:
        for cid in self._preview_ids:
            self._canvas.delete(cid)
        self._preview_ids.clear()

    # ── Canvas interaction ───────────────────────────────────────────────────

    def _on_press(self, e: tk.Event) -> None:
        if self._tool == "text":
            self._place_text_entry(e.x, e.y)
            return
        self._drag_start = (e.x, e.y)
        self._pen_pts = [(e.x, e.y)]
        if self._tool == "highlight":
            self._hl_base = _render(self._base_disp, self._shapes, self._scale)

    def _on_drag(self, e: tk.Event) -> None:
        if self._tool == "text" or self._drag_start is None:
            return
        self._clear_preview()
        x0, y0 = self._drag_start
        col = self._hexcolor()
        w = self._disp_w()

        if self._tool in ("rect", "ellipse"):
            fn = self._canvas.create_rectangle if self._tool == "rect" else self._canvas.create_oval
            fill = col if self._fill else ""
            self._preview_ids.append(
                fn(x0, y0, e.x, e.y, outline=col, width=w, fill=fill))
        elif self._tool in ("line", "arrow"):
            self._preview_ids.append(
                self._canvas.create_line(x0, y0, e.x, e.y, fill=col, width=w,
                                         arrow="last" if self._tool == "arrow" else None))
        elif self._tool in ("blur", "crop"):
            self._preview_ids.append(
                self._canvas.create_rectangle(x0, y0, e.x, e.y, outline="#cccccc",
                                              width=1, dash=(4, 2)))
        elif self._tool == "highlight":
            # Drawn into the display image itself, so the preview is as
            # translucent as the result rather than a solid canvas line.
            self._pen_pts.append((e.x, e.y))
            if self._hl_after is None:
                self._hl_after = self._win.after(15, self._draw_hl_preview)
        elif self._tool == "pen":
            self._pen_pts.append((e.x, e.y))
            self._preview_ids.append(
                self._canvas.create_line(*sum(self._pen_pts, ()), fill=col,
                                         width=w, smooth=True))

    def _on_release(self, e: tk.Event) -> None:
        if self._tool == "text" or self._drag_start is None:
            return
        self._clear_preview()
        if self._hl_after is not None:
            self._win.after_cancel(self._hl_after)
            self._hl_after = None
        self._hl_base = None
        x0, y0 = self._drag_start
        self._drag_start = None
        p1 = self._to_img(x0, y0)
        p2 = self._to_img(e.x, e.y)

        if self._tool == "crop":
            self._apply_crop(p1, p2)
            self._pen_pts = []
            return

        shape: dict | None = None
        if self._tool in ("rect", "ellipse", "arrow", "line", "blur"):
            if abs(p2[0] - p1[0]) < 3 and abs(p2[1] - p1[1]) < 3:
                return                                  # ignore stray clicks
            shape = {"type": self._tool, "color": self._color,
                     "width": self._width, "fill": self._fill,
                     "points": [p1, p2]}
        elif self._tool in ("pen", "highlight"):
            pts = [self._to_img(cx, cy) for (cx, cy) in self._pen_pts]
            if len(pts) >= 2:
                shape = {"type": self._tool, "color": self._color,
                         "width": self._width, "points": pts}
                if self._tool == "highlight":
                    shape["width"] = self._width * _HL_WIDTH_MULT
                    shape["opacity"] = self._opacity
        self._pen_pts = []

        if shape is not None:
            self._commit(shape)
        elif self._tool == "highlight":
            self._render_display()          # drop any half-drawn preview

    def _draw_hl_preview(self) -> None:
        """Show the stroke so far, blended exactly as it will be rendered.

        Only the stroke's bounding box is re-blended, and shown as a canvas
        image laid over the display: rebuilding the full-size display image on
        every mouse move is far too slow on a large screenshot."""
        self._hl_after = None
        if self._hl_base is None or len(self._pen_pts) < 2:
            return
        w = max(1, int(round(self._width * _HL_WIDTH_MULT * self._scale)))
        pad = w // 2 + 2
        bw, bh = self._hl_base.size
        xs = [p[0] for p in self._pen_pts]
        ys = [p[1] for p in self._pen_pts]
        x0, y0 = max(0, min(xs) - pad), max(0, min(ys) - pad)
        x1, y1 = min(bw, max(xs) + pad), min(bh, max(ys) + pad)
        if x1 <= x0 or y1 <= y0:
            return
        pts = [(x - x0, y - y0) for (x, y) in self._pen_pts]
        patch = _blend_stroke(self._hl_base.crop((x0, y0, x1, y1)), pts,
                              self._color, w, self._opacity)
        self._hl_photo = ImageTk.PhotoImage(patch)
        self._clear_preview()
        self._preview_ids.append(self._canvas.create_image(
            x0, y0, anchor="nw", image=self._hl_photo))

    # ── Text entry ───────────────────────────────────────────────────────────

    def _place_text_entry(self, cx: int, cy: int) -> None:
        self._commit_text_entry()
        entry = tk.Entry(self._canvas, bg="#ffffff", fg=self._hexcolor(),
                         insertbackground=self._hexcolor(),
                         font=("Segoe UI", max(9, int(self._width * 2.2))))
        self._text_entry = entry
        self._text_pos = self._to_img(cx, cy)
        win_id = self._canvas.create_window(cx, cy, anchor="nw", window=entry)
        self._preview_ids.append(win_id)
        entry.focus_set()
        entry.bind("<Return>",  lambda _e: self._commit_text_entry())
        entry.bind("<Escape>",  lambda _e: self._cancel_text_entry())
        entry.bind("<FocusOut>", lambda _e: self._commit_text_entry())

    def _cancel_text_entry(self) -> None:
        if self._text_entry is not None:
            self._text_entry = None
            self._clear_preview()

    def _commit_text_entry(self) -> None:
        if self._text_entry is None:
            return
        text = self._text_entry.get().strip()
        self._text_entry = None
        self._clear_preview()
        if text:
            self._commit({"type": "text", "color": self._color,
                          "width": self._width, "fontsize": max(16, self._width * 4),
                          "text": text, "points": [self._text_pos]})

    # ── Crop ──────────────────────────────────────────────────────────────────

    def _apply_crop(self, p1: tuple[int, int], p2: tuple[int, int]) -> None:
        box = (min(p1[0], p2[0]), min(p1[1], p2[1]),
               max(p1[0], p2[0]), max(p1[1], p2[1]))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            return
        self._push_undo()
        self._base_full = self._base_full.crop(box)
        dx, dy = box[0], box[1]
        for s in self._shapes:
            s["points"] = [(px - dx, py - dy) for (px, py) in s["points"]]
        self._recompute_scale()
        self._render_display()

    # ── Model / undo ─────────────────────────────────────────────────────────
    # Each undo entry snapshots (base_full, shapes).  The base only changes on a
    # crop, so non-crop entries simply re-reference the current base (no copy).

    def _commit(self, shape: dict) -> None:
        self._push_undo()
        self._shapes.append(shape)
        self._render_display()

    def _snapshot(self) -> tuple[Image.Image, list[dict]]:
        return (self._base_full, [dict(s) for s in self._shapes])

    # NOTE: this must not be called ``_restore`` — that name belongs to the
    # "New shot" cancel callback below, and a second definition of it silently
    # shadowed this one, so every Undo/Redo raised TypeError into Tk's callback
    # handler (invisible in a --windowed build) and appeared to do nothing.
    def _apply_snapshot(self, snap: tuple[Image.Image, list[dict]]) -> None:
        base, shapes = snap
        rescale = base is not self._base_full
        self._base_full = base
        self._shapes = shapes
        if rescale:
            self._recompute_scale()
        self._render_display()
        self._sync_history_buttons()

    def _push_undo(self) -> None:
        self._undo.append(self._snapshot())
        if len(self._undo) > _MAX_UNDO:
            self._undo.pop(0)
        self._redo.clear()
        self._sync_history_buttons()

    def _do_undo(self) -> None:
        self._commit_text_entry()
        if not self._undo:
            return
        self._redo.append(self._snapshot())
        self._apply_snapshot(self._undo.pop())

    def _do_redo(self) -> None:
        self._commit_text_entry()
        if not self._redo:
            return
        self._undo.append(self._snapshot())
        self._apply_snapshot(self._redo.pop())

    def _sync_history_buttons(self) -> None:
        """Grey out Undo/Redo when their stack is empty, so the buttons show
        whether there is anything to step back to."""
        for btn, stack in ((self._undo_btn, self._undo),
                           (self._redo_btn, self._redo)):
            if btn is None:
                continue
            on = bool(stack)
            btn.configure(state="normal" if on else "disabled",
                          fg=_FG if on else "#63637a",
                          cursor="hand2" if on else "")

    # ── Rendering ─────────────────────────────────────────────────────────────

    def _render_display(self) -> None:
        disp = _render(self._base_disp, self._shapes, self._scale)
        self._photo = ImageTk.PhotoImage(disp)
        self._canvas.itemconfig(self._img_id, image=self._photo)
        self._canvas.configure(width=self._disp_size[0], height=self._disp_size[1])

    def _render_full(self) -> Image.Image:
        return _render(self._base_full, self._shapes, 1.0)

    def _flash(self, msg: str) -> None:
        self._status.configure(text=msg)
        self._win.after(2500, lambda: self._status.configure(text=""))

    # ── Actions ───────────────────────────────────────────────────────────────

    def _do_save(self) -> None:
        try:
            os.makedirs(self._save_folder, exist_ok=True)
        except Exception:
            pass
        path = filedialog.asksaveasfilename(
            parent=self._win, title="Save screenshot",
            initialdir=self._save_folder, initialfile=self._suggested,
            defaultextension=".png",
            filetypes=[("PNG image", "*.png"), ("JPEG image", "*.jpg")],
        )
        if not path:
            return
        try:
            out = self._render_full()
            ext = os.path.splitext(path)[1].lower()
            if ext in (".jpg", ".jpeg"):
                out.save(path, format="JPEG", quality=self._jpg_quality)
            else:
                out.save(path, format="PNG")
            self._flash(f"Saved → {os.path.basename(path)}")
        except Exception as exc:
            self._flash(f"Save failed: {exc}")

    def _do_copy(self) -> None:
        try:
            clipboard_win.copy_image(self._render_full())
            self._flash("Copied to clipboard ✓")
        except Exception as exc:
            self._flash(f"Copy failed: {exc}")

    def _do_pin(self) -> None:
        img = self._render_full()
        _pin_image(self._win.master, img, self._scale, self._exclude_fn)
        self._flash("Pinned")

    # ── Re-capture ────────────────────────────────────────────────────────────

    def _do_new(self) -> None:
        """Hide this editor and ask the capture layer for another screenshot.
        The result opens a fresh editor that takes this window's place; a
        cancelled selection restores this one via ``_restore_window``."""
        global _pending_replace
        if self._on_new is None or _pending_replace is not None:
            return
        self._commit_text_entry()
        _pending_replace = self
        self._win.withdraw()
        delay = 0 if self._excluded else _NEW_SETTLE_MS
        self._win.after(delay, lambda: self._on_new(self._restore_window))

    def _restore_window(self) -> None:
        """Bring the editor back after a "New shot" that produced no capture."""
        global _pending_replace
        if _pending_replace is self:
            _pending_replace = None
        try:
            self._win.deiconify()
            self._win.lift()
            self._flash("New shot cancelled")
        except Exception:
            pass

    def _discard(self) -> None:
        try:
            self._win.destroy()
        except Exception:
            pass

    def _alive(self) -> bool:
        try:
            return bool(self._win.winfo_exists())
        except Exception:
            return False


def _pin_image(root: tk.Misc, img: Image.Image, scale: float,
               exclude_fn: Callable[[tk.Misc], bool] | None) -> None:
    """Drop *img* as a frameless, draggable, always-on-top window."""
    pin = tk.Toplevel(root)
    pin.overrideredirect(True)
    pin.attributes("-topmost", True)
    pin.configure(bg=_ACCENT)
    if exclude_fn:
        try:
            exclude_fn(pin)
        except Exception:
            pass

    disp = img if scale >= 1.0 else img.resize(
        (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
        Image.LANCZOS)
    photo = ImageTk.PhotoImage(disp)
    lbl = tk.Label(pin, image=photo, bd=0)
    lbl.image = photo                       # keep ref
    lbl.pack(padx=2, pady=2)                 # 2px accent border

    state = {"x": 0, "y": 0}
    lbl.bind("<ButtonPress-1>", lambda e: state.update(x=e.x, y=e.y))
    lbl.bind("<B1-Motion>", lambda e: pin.geometry(
        f"+{pin.winfo_x() + e.x - state['x']}+{pin.winfo_y() + e.y - state['y']}"))
    lbl.bind("<Double-Button-1>", lambda _e: _close_pin(pin))
    lbl.bind("<Button-3>",        lambda _e: _close_pin(pin))

    sw, sh = pin.winfo_screenwidth(), pin.winfo_screenheight()
    pin.update_idletasks()
    pin.geometry(f"+{(sw - pin.winfo_reqwidth()) // 2}+{(sh - pin.winfo_reqheight()) // 2}")
    _pins.append(pin)


def _close_pin(pin: tk.Toplevel) -> None:
    try:
        _pins.remove(pin)
    except ValueError:
        pass
    try:
        pin.destroy()
    except Exception:
        pass


def create_viewer(root: tk.Misc, image: Image.Image, *,
                  save_folder: str, suggested_name: str = "screenshot",
                  jpg_quality: int = 92,
                  exclude_fn: Callable[[tk.Misc], bool] | None = None,
                  on_new: Callable[[Callable[[], None]], None] | None = None,
                  single_instance: bool = False,
                  always_on_top: bool = False,
                  on_aot_changed: Callable[[bool], None] | None = None) -> None:
    """Open the editor for *image*.  Must be called on the UI thread.

    *on_new* (optional) wires up the "New shot" button: it is called with a
    ``restore`` callback and should start another capture that ends in a further
    ``create_viewer``, or invoke ``restore`` if nothing was captured.

    With *single_instance* every editor already open is closed first, without
    saving, so only the new capture's editor remains.  Pinned images stay.

    *always_on_top* sets the initial "Always on top" state, and
    *on_aot_changed* is told each time the user toggles it."""
    global _pending_replace
    # A capture reached us, so the editor waiting on "New shot" is superseded.
    old, _pending_replace = _pending_replace, None
    if old is not None:
        old._discard()
    # Forget editors the user has already closed.
    _viewers[:] = [v for v in _viewers if v._alive()]
    if single_instance:
        for v in list(_viewers):
            v._discard()
        _viewers.clear()
    _Viewer(root, image, save_folder=save_folder, suggested_name=suggested_name,
            jpg_quality=jpg_quality, exclude_fn=exclude_fn, on_new=on_new,
            always_on_top=always_on_top, on_aot_changed=on_aot_changed)

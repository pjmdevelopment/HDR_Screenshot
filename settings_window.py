"""
Settings window (customtkinter), hosted on the shared UI root.

Why it is built this way
────────────────────────
This window used to own a *private* ``ctk.CTk()`` root and run its own
``mainloop`` on a fresh thread for every open.  That is what made the app feel
flaky, for three separate reasons — all of them fixed here:

  1. **A second Tk interpreter on a second thread.**  customtkinter's
     ``ScalingTracker`` keeps one process-global window registry and drives it
     from a single 100 ms ``after`` loop.  With windows living on two different
     interpreters that loop ends up touching a window it does not own, which
     raises out of the Tk callback and silently stops rescheduling — and its
     ``update_loop_running`` latch is never cleared, so it never restarts.
     Everything is now a Toplevel of the one root in :mod:`ui`, on the UI
     thread, exactly like the toolbar / overlay / editor / toast.

  2. **A leaked keyboard hook per abandoned "Change" click.**  Each hotkey
     capture installs a low-level Windows keyboard hook (WH_KEYBOARD_LL) and
     nothing ever stopped it, so clicking "Change" and then closing the window
     left the hook running for the rest of the session — on top of the hook
     ``GlobalHotKeys`` needs.  :class:`_HotkeyCapture` now has ``stop()`` and the
     window calls it on close.

  3. **The dark-titlebar repaint race.**  ctk paints the dark titlebar by
     ``withdraw()``-ing the window and scheduling a ``deiconify()`` 5 ms later —
     but only if ``state()`` happened to read ``"normal"`` at withdraw time.
     When it did not, the window stayed withdrawn: "Settings didn't open".
     ``_deactivate_windows_window_header_manipulation`` turns that dance off and
     :meth:`_set_dark_titlebar` sets the DWM attribute directly *before* the
     window is first mapped, which needs no repaint at all.

customtkinter is still imported lazily (it is slow to import) — only when the
user actually opens Settings.

Public API
──────────
    create_settings(root, cfg, on_save)   — build on the UI thread (used by ui)
    open_standalone(cfg, on_save)         — fallback when the UI root is down
"""
import ctypes
import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog
from typing import Callable

import autostart
import config as cfg

_BASE_RES = sys._MEIPASS if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
_ICON_PATH = os.path.join(_BASE_RES, "app.ico")

# CTkToplevel schedules its own iconbitmap() 200 ms after construction and does
# not check whether the caller already set one, so ours has to be re-applied
# after that fires.
_ICON_REAPPLY_MS = 260

_TM_MODES = {
    "Windows (OBS-style)":          "windows",
    "Windows + highlight roll-off": "windows_rolloff",
    "ACES (filmic) [test]":         "aces",
    "Reinhard (photo) [test]":      "reinhard",
}

_TM_MODES_R = {v: k for k, v in _TM_MODES.items()}

_PC_MODES = {
    "Save & copy instantly": "instant",
    "Open editor first":     "preview",
}

_PC_MODES_R = {v: k for k, v in _PC_MODES.items()}

_SM_MODES = {
    "SDR image (PNG / JPG)": "sdr",
    "HDR (AVIF)":            "hdr",
    "SDR + HDR":             "both",
}

_SM_MODES_R = {v: k for k, v in _SM_MODES.items()}


_NOT_SET = "Not set"

# Settings row key → (config key, default combo).
_HOTKEYS = {
    "fullscreen": ("hotkey_fullscreen", "<ctrl>+<shift>+h"),
    "region":     ("hotkey_region",     "<ctrl>+<shift>+r"),
    "window":     ("hotkey_window",     "<ctrl>+<shift>+w"),
}


# Config keys the Settings window edits — and the only ones its Save writes.
_OWNED_KEYS = (
    "save_folder", "save_mode", "tonemapping", "sdr_white_nits",
    "hotkeys_enabled", "capture_cursor", "post_capture",
    "editor_single_instance",
    *(cfg_key for cfg_key, _default in _HOTKEYS.values()),
)


def _format_hotkey(hk: str) -> str:
    """'<ctrl>+<shift>+h'  →  'Ctrl+Shift+H';  '' (cleared)  →  'Not set'"""
    if not hk or not hk.strip():
        return _NOT_SET
    parts = hk.split("+")
    out = []
    for p in parts:
        p = p.strip()
        if p.startswith("<") and p.endswith(">"):
            out.append(p[1:-1].capitalize())
        else:
            out.append(p.upper())
    return "+".join(out)


def _set_dark_titlebar(window: tk.Misc) -> None:
    """Ask DWM for a dark titlebar on *window*.

    Called while the window is still withdrawn, so the attribute is in place
    before the first paint and no withdraw/deiconify repaint dance is needed.
    """
    try:
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1)
        for attr in (20, 19):      # DWMWA_USE_IMMERSIVE_DARK_MODE, pre-20H1
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                return
    except Exception:
        pass


class _HotkeyCapture:
    """
    Listens for the next key combination via pynput and returns it as a
    '<mod>+<mod>+key' string.  Runs in a background thread.

    Logic:
      • Modifier keys (Ctrl/Shift/Alt/Cmd) accumulate in _pressed.
      • The combo is snapped the moment a *non-modifier* key is pressed —
        at that point we know the full combination.
      • We then wait until ALL keys are physically released before calling
        on_done, so pynput's GlobalHotKeys does not see the tail of the
        key-down event and accidentally trigger the new hotkey immediately.

    ``stop()`` must be called if the capture is abandoned (window closed, or a
    different "Change" button pressed).  Each live capture holds a low-level
    Windows keyboard hook (WH_KEYBOARD_LL); leaking one per abandoned click is
    what used to degrade global hotkeys the longer Settings had been open.
    """

    def __init__(self, on_done: Callable[[str], None]) -> None:
        self._on_done = on_done
        self._pressed: set = set()
        self._combo: str | None = None   # snapped when the trigger key is pressed
        self._listener = None
        self._finished = False
        # start() runs on a worker thread while stop() is called from the UI
        # thread, so the two race whenever a capture is abandoned immediately
        # (click "Change", then close the window).  Losing that race used to
        # leave the hook installed with nothing holding a reference to it.
        self._lock = threading.Lock()

    def start(self) -> None:
        from pynput import keyboard as kb

        _MODIFIERS = {
            kb.Key.ctrl,    kb.Key.ctrl_l,  kb.Key.ctrl_r,
            kb.Key.shift,   kb.Key.shift_l, kb.Key.shift_r,
            kb.Key.alt,     kb.Key.alt_l,   kb.Key.alt_r,
            kb.Key.cmd,     kb.Key.cmd_l,   kb.Key.cmd_r,
        }

        def on_press(key):
            self._pressed.add(key)
            # Snap the combo on the first non-modifier key press
            if key not in _MODIFIERS and self._combo is None:
                self._combo = self._build_combo()

        def on_release(key):
            self._pressed.discard(key)
            # Fire only after all keys are physically up AND we have a combo
            if not self._pressed and self._combo:
                with self._lock:
                    if self._finished:
                        return
                    self._finished = True
                    listener, self._listener = self._listener, None
                if listener is not None:
                    listener.stop()
                self._on_done(self._combo)

        listener = kb.Listener(on_press=on_press, on_release=on_release)
        with self._lock:
            if self._finished:      # stop() got here first — never install it
                return
            self._listener = listener
        listener.start()

    def stop(self) -> None:
        """Tear the hook down without reporting a result."""
        with self._lock:
            self._finished = True
            listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass

    def _build_combo(self) -> str:
        from pynput import keyboard as kb

        _MOD_MAP = {
            kb.Key.ctrl:    "<ctrl>",
            kb.Key.ctrl_l:  "<ctrl>",
            kb.Key.ctrl_r:  "<ctrl>",
            kb.Key.shift:   "<shift>",
            kb.Key.shift_l: "<shift>",
            kb.Key.shift_r: "<shift>",
            kb.Key.alt:     "<alt>",
            kb.Key.alt_l:   "<alt>",
            kb.Key.alt_r:   "<alt>",
            kb.Key.cmd:     "<cmd>",
            kb.Key.cmd_l:   "<cmd>",
            kb.Key.cmd_r:   "<cmd>",
        }

        mods_seen: set[str] = set()
        chars: list[str] = []

        for k in self._pressed:
            mod = _MOD_MAP.get(k)
            if mod:
                mods_seen.add(mod)
            elif hasattr(k, "char") and k.char:
                c = k.char
                # Ctrl held → pynput gives control-char (e.g. Ctrl+S = \x13).
                # Normalise back to the printable letter.
                if len(c) == 1 and ord(c) < 32:
                    c = chr(ord(c) + 96)   # \x13 (19) → chr(115) = 's'
                chars.append(c.lower())
            elif hasattr(k, "name"):
                chars.append(f"<{k.name}>")

        # Order: ctrl, shift, alt, cmd, then character
        ordered_mods = [m for m in ("<ctrl>", "<shift>", "<alt>", "<cmd>") if m in mods_seen]
        parts = ordered_mods + chars
        return "+".join(parts) if parts else ""


# ── Lazy ctk window class ─────────────────────────────────────────────────────
# Built once on first Settings open so importing this module does not pull in
# customtkinter (which is slow to import).

_WINDOW_CLS = None

# The live window, so a second "Settings…" click focuses it instead of stacking
# another one.  Only ever touched from the UI thread.
_open_window = None


def _window_class():
    global _WINDOW_CLS
    if _WINDOW_CLS is not None:
        return _WINDOW_CLS

    import customtkinter as ctk

    # Take the dark titlebar into our own hands rather than letting ctk
    # withdraw/deiconify the window to repaint it — see the module docstring.
    # ctk's DPI handling is left alone: dxcam already makes the process
    # per-monitor DPI aware at import (long before any window exists), so ctk's
    # own SetProcessDpiAwareness call is a no-op and its scaling is correct.
    ctk.CTkToplevel._deactivate_windows_window_header_manipulation = True

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")

    PAD_X = 18
    LABEL_W = 150
    FIELD_W = 260

    class SettingsWindow(ctk.CTkToplevel):
        _HK_HINT = "Right-click a shortcut or press ✕ to clear it."

        def __init__(self, master, current_cfg: dict,
                     on_save: Callable[[dict], None]) -> None:
            super().__init__(master)

            self._cfg     = dict(current_cfg)
            self._on_save = on_save
            self._capture: _HotkeyCapture | None = None
            self._capture_target: str | None = None

            # Stay hidden until the UI is built and the titlebar is dark, then
            # map once — no flicker, and no way to end up withdrawn forever.
            self.withdraw()
            self.title("HDR Screenshot — Settings")
            self.resizable(False, False)
            self.protocol("WM_DELETE_WINDOW", self._close)
            self.bind("<Escape>", lambda _e: self._close())

            self._build_ui()
            self._apply_icon()
            _set_dark_titlebar(self)
            self._size_and_centre()
            self.deiconify()
            self.lift()
            self.focus_force()
            # ctk re-sets its own titlebar icon 200 ms in; put ours back after.
            self.after(_ICON_REAPPLY_MS, self._apply_icon)

        # ── Window chrome ───────────────────────────────────────────────────

        def _apply_icon(self) -> None:
            if not os.path.exists(_ICON_PATH):
                return
            try:
                self.iconbitmap(_ICON_PATH)
            except Exception:
                pass

        def _size_and_centre(self) -> None:
            """Size to the content, then centre it on screen."""
            self.update_idletasks()
            w = self.winfo_reqwidth()
            h = self.winfo_reqheight()

            # CTkToplevel.geometry() re-applies the window scaling factor, while
            # winfo_req* already reports real pixels — hand it back the unscaled
            # size or the window comes out oversized on a scaled display.  (The
            # +x+y part is passed through untouched, so it stays in real pixels.)
            try:
                scale = self._get_window_scaling() or 1.0
            except Exception:
                scale = 1.0
            gw = max(1, int(round(w / scale)))
            gh = max(1, int(round(h / scale)))

            x = max(0, (self.winfo_screenwidth() - w) // 2)
            y = max(0, (self.winfo_screenheight() - h) // 3)
            self.geometry(f"{gw}x{gh}+{x}+{y}")

        # ── UI construction ─────────────────────────────────────────────────

        def _section(self, title: str) -> "ctk.CTkFrame":
            """A titled group box; returns the frame rows go into."""
            ctk.CTkLabel(self, text=title.upper(), anchor="w",
                         font=ctk.CTkFont(size=11, weight="bold"),
                         text_color="#7f8da3").pack(
                fill="x", padx=PAD_X, pady=(12, 3))
            frame = ctk.CTkFrame(self)
            frame.pack(fill="x", padx=PAD_X)
            frame.columnconfigure(1, weight=1)
            return frame

        def _row(self, parent, row: int, label: str) -> None:
            ctk.CTkLabel(parent, text=label, anchor="w", width=LABEL_W).grid(
                row=row, column=0, sticky="w", padx=(12, 8), pady=5)

        def _build_ui(self) -> None:
            # ── Capture ─────────────────────────────────────────────────────
            cap = self._section("Capture")

            self._row(cap, 0, "Save folder")
            self._folder_var = tk.StringVar(master=self, value=self._cfg["save_folder"])
            ctk.CTkEntry(cap, textvariable=self._folder_var, width=FIELD_W - 90).grid(
                row=0, column=1, sticky="ew", pady=5)
            ctk.CTkButton(cap, text="Browse…", width=80,
                          command=self._browse_folder).grid(
                row=0, column=2, sticky="e", padx=(8, 12), pady=5)

            self._row(cap, 1, "Save format")
            self._sm_var = tk.StringVar(
                master=self,
                value=_SM_MODES_R.get(self._cfg.get("save_mode", "sdr"),
                                      _SM_MODES_R["sdr"]))
            ctk.CTkOptionMenu(cap, variable=self._sm_var,
                              values=list(_SM_MODES.keys()), width=FIELD_W).grid(
                row=1, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=5)

            self._row(cap, 2, "After capture")
            self._pc_var = tk.StringVar(
                master=self,
                value=_PC_MODES_R[self._cfg.get("post_capture", "instant")])
            ctk.CTkOptionMenu(cap, variable=self._pc_var,
                              values=list(_PC_MODES.keys()), width=FIELD_W).grid(
                row=2, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=5)

            self._cursor_var = tk.BooleanVar(
                master=self, value=bool(self._cfg.get("capture_cursor", False)))
            ctk.CTkCheckBox(cap, text="Include the mouse cursor",
                            variable=self._cursor_var).grid(
                row=3, column=0, columnspan=3, sticky="w", padx=12, pady=(2, 4))

            self._single_editor_var = tk.BooleanVar(
                master=self,
                value=bool(self._cfg.get("editor_single_instance", False)))
            ctk.CTkCheckBox(cap, text="Editor always single instance",
                            variable=self._single_editor_var).grid(
                row=4, column=0, columnspan=3, sticky="w", padx=12, pady=(4, 0))
            ctk.CTkLabel(
                cap, anchor="w", text_color="#7f8da3", font=ctk.CTkFont(size=11),
                text="A new capture closes the open editor without saving it.").grid(
                row=5, column=0, columnspan=3, sticky="w", padx=(40, 12),
                pady=(0, 10))

            # ── Image ───────────────────────────────────────────────────────
            img = self._section("Image")

            self._row(img, 0, "Tone mapping")
            self._tm_var = tk.StringVar(master=self,
                                        value=_TM_MODES_R[self._cfg["tonemapping"]])
            ctk.CTkOptionMenu(img, variable=self._tm_var,
                              values=list(_TM_MODES.keys()), width=FIELD_W).grid(
                row=0, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=5)

            self._row(img, 1, "SDR brightness")
            nits = ctk.CTkFrame(img, fg_color="transparent")
            nits.grid(row=1, column=1, columnspan=2, sticky="ew",
                      padx=(0, 12), pady=(5, 10))

            self._nits_var = tk.IntVar(
                master=self, value=int(self._cfg.get("sdr_white_nits", 250)))
            self._nits_lbl = ctk.CTkLabel(nits, text="%d nits" % self._nits_var.get(),
                                          width=64, anchor="e")
            self._nits_lbl.pack(side="right")

            def _on_nits(val):
                v = int(round(float(val) / 10) * 10)
                self._nits_var.set(v)
                self._nits_lbl.configure(text="%d nits" % v)

            ctk.CTkSlider(nits, from_=160, to=480, variable=self._nits_var,
                          command=_on_nits).pack(side="left", fill="x", expand=True)

            # ── Hotkeys ─────────────────────────────────────────────────────
            hk = self._section("Hotkeys")

            self._hotkeys_var = tk.BooleanVar(
                master=self, value=bool(self._cfg.get("hotkeys_enabled", True)))
            ctk.CTkCheckBox(hk, text="Enable global hotkeys",
                            variable=self._hotkeys_var).grid(
                row=0, column=0, columnspan=3, sticky="w", padx=12, pady=(10, 2))

            self._hk_vars: dict[str, tk.StringVar] = {}
            rows = (
                ("fullscreen", "Full screen"),
                ("region",     "Region"),
                ("window",     "Window"),
            )
            for i, (key, label) in enumerate(rows, start=1):
                cfg_key, default = _HOTKEYS[key]
                self._row(hk, i, label)
                var = tk.StringVar(
                    master=self,
                    value=_format_hotkey(self._cfg.get(cfg_key, default)))
                self._hk_vars[key] = var
                combo_lbl = ctk.CTkLabel(hk, textvariable=var, anchor="w")
                combo_lbl.grid(row=i, column=1, sticky="ew", pady=5)

                btns = ctk.CTkFrame(hk, fg_color="transparent")
                btns.grid(row=i, column=2, padx=(8, 12), pady=5)
                change = ctk.CTkButton(btns, text="Change", width=80,
                                       command=lambda k=key: self._start_capture(k))
                change.pack(side="left")
                ctk.CTkButton(btns, text="✕", width=30, fg_color="gray30",
                              hover_color="gray40",
                              command=lambda k=key: self._clear_hotkey(k)).pack(
                    side="left", padx=(6, 0))

                # Right-click the combo (or its Change button) to clear it.
                for w in (combo_lbl, change):
                    w.bind("<Button-3>", lambda _e, k=key: self._clear_hotkey(k))

            self._hk_hint = ctk.CTkLabel(
                hk, text=self._HK_HINT, anchor="w", text_color="#7f8da3",
                font=ctk.CTkFont(size=11))
            self._hk_hint.grid(row=4, column=0, columnspan=3, sticky="w",
                               padx=12, pady=(0, 10))

            # ── System ──────────────────────────────────────────────────────
            sysf = self._section("System")
            self._autostart_var = tk.BooleanVar(master=self,
                                                value=autostart.is_enabled())
            ctk.CTkCheckBox(sysf, text="Start with Windows",
                            variable=self._autostart_var).grid(
                row=0, column=0, sticky="w", padx=12, pady=10)

            # ── Buttons ─────────────────────────────────────────────────────
            btns = ctk.CTkFrame(self, fg_color="transparent")
            btns.pack(fill="x", padx=PAD_X, pady=(16, 14))
            ctk.CTkButton(btns, text="Save", width=120,
                          command=self._save).pack(side="right")
            ctk.CTkButton(btns, text="Cancel", width=120, fg_color="gray30",
                          hover_color="gray40",
                          command=self._close).pack(side="right", padx=(0, 10))

        # ── Helpers ─────────────────────────────────────────────────────────

        def _browse_folder(self) -> None:
            folder = filedialog.askdirectory(
                initialdir=self._folder_var.get(),
                title="Select save folder",
                parent=self,
            )
            if folder:
                self._folder_var.set(folder)

        def _start_capture(self, which: str) -> None:
            """Begin listening for a new hotkey combo for *which*."""
            self._cancel_capture()

            cfg_key = _HOTKEYS[which][0]
            var = self._hk_vars[which]
            previous = var.get()
            var.set("Press a combo…")
            self._hk_hint.configure(text="Listening — press the new combination.")

            def on_done(combo: str) -> None:
                # Fires on the pynput listener thread; hop back to the UI thread
                # and bail out if the window closed while we were listening.
                def _apply() -> None:
                    if self._capture_target != which:
                        return
                    self._capture = None
                    self._capture_target = None
                    if combo:
                        self._cfg[cfg_key] = combo
                        var.set(_format_hotkey(combo))
                        self._hk_hint.configure(
                            text="Saved on “Save”.")
                    else:
                        var.set(previous)
                        self._hk_hint.configure(text=self._HK_HINT)
                self._ui(_apply)

            self._capture_target = which
            self._capture = _HotkeyCapture(on_done)
            threading.Thread(target=self._capture.start, daemon=True).start()

        def _cancel_capture(self) -> None:
            """Drop any in-flight hotkey capture and its keyboard hook."""
            capture, self._capture = self._capture, None
            target, self._capture_target = self._capture_target, None
            if capture is not None:
                capture.stop()
            if target is not None and target in self._hk_vars:
                key, default = _HOTKEYS[target]
                self._hk_vars[target].set(
                    _format_hotkey(self._cfg.get(key, default)))

        def _clear_hotkey(self, which: str) -> None:
            """Unset *which*'s shortcut (applied on Save)."""
            self._cancel_capture()
            self._cfg[_HOTKEYS[which][0]] = ""
            self._hk_vars[which].set(_NOT_SET)
            self._hk_hint.configure(text="Cleared — saved on “Save”.")

        def _ui(self, fn: Callable[[], None]) -> None:
            """Run *fn* on the UI thread, ignoring a window that has gone away."""
            try:
                if self.winfo_exists():
                    self.after(0, fn)
            except Exception:
                pass

        def _save(self) -> None:
            self._cfg["save_folder"]     = self._folder_var.get()
            self._cfg["save_mode"]       = _SM_MODES[self._sm_var.get()]
            self._cfg["tonemapping"]     = _TM_MODES[self._tm_var.get()]
            self._cfg["sdr_white_nits"]  = int(self._nits_var.get())
            self._cfg["hotkeys_enabled"] = bool(self._hotkeys_var.get())
            self._cfg["capture_cursor"]  = bool(self._cursor_var.get())
            self._cfg["post_capture"]    = _PC_MODES[self._pc_var.get()]
            self._cfg["editor_single_instance"] = bool(self._single_editor_var.get())

            # Only the options this window edits.  The rest of self._cfg is a
            # snapshot from when Settings opened, and writing it back would undo
            # anything changed meanwhile elsewhere (toolbar mode/size/visibility,
            # the editor's "Always on top").
            edits = {k: self._cfg[k] for k in _OWNED_KEYS if k in self._cfg}
            wants_autostart = bool(self._autostart_var.get())
            on_save = self._on_save
            self._close()

            # Off the UI thread: writing config, flipping the registry key and
            # re-registering the global hotkeys must not stall the toolbar.
            def _commit() -> None:
                saved = cfg.load()          # current on-disk state…
                saved.update(edits)         # …with this window's edits on top
                try:
                    cfg.save(saved)
                except Exception as exc:
                    print(f"[settings] config save failed: {exc}")
                try:
                    autostart.enable() if wants_autostart else autostart.disable()
                except Exception as exc:
                    print(f"[settings] autostart update failed: {exc}")
                try:
                    on_save(saved)
                except Exception as exc:
                    print(f"[settings] apply failed: {exc}")

            threading.Thread(target=_commit, daemon=True).start()

        def _close(self) -> None:
            global _open_window
            self._cancel_capture()
            if _open_window is self:
                _open_window = None
            try:
                self.destroy()
            except Exception:
                pass

    _WINDOW_CLS = SettingsWindow
    return _WINDOW_CLS


# ── Public entry points ───────────────────────────────────────────────────────

def create_settings(root, current_cfg: dict,
                    on_save: Callable[[dict], None]) -> None:
    """Open (or re-focus) the settings window as a Toplevel of *root*.

    Must be called on the UI thread — ``ui.open_settings`` marshals for you."""
    global _open_window

    if _open_window is not None:
        try:
            if _open_window.winfo_exists():
                _open_window.deiconify()
                _open_window.lift()
                _open_window.focus_force()
                return
        except Exception:
            pass
        _open_window = None

    try:
        _open_window = _window_class()(root, current_cfg, on_save)
    except Exception as exc:
        _open_window = None
        print(f"[settings] could not open settings window: {exc}")


def open_standalone(current_cfg: dict, on_save: Callable[[dict], None]) -> None:
    """Fallback for when the shared UI root is not running: own a private root
    on a dedicated thread.  Only reachable if ``ui.start()`` failed."""
    def _run():
        import customtkinter as ctk
        root = ctk.CTk()
        root.withdraw()
        create_settings(root, current_cfg, on_save)
        root.mainloop()

    threading.Thread(target=_run, daemon=True).start()

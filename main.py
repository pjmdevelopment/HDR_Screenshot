"""
HDR Screenshot Tool — main entry point.

Architecture
────────────
  • pystray runs the tray icon in the *main* thread (required on Windows).
    Its `setup` callback fires once the icon is ready; everything else starts
    from there.

  • pynput GlobalHotKeys runs in a background thread.  It is restarted
    whenever the user saves new hotkeys in Settings.

  • Each screenshot job runs in a short-lived daemon thread so the hotkey
    thread is never blocked.

  • The region-selection overlay (tkinter) runs in its own daemon thread so
    it can own a fresh Tk root without conflicting with pystray.
"""
import ctypes
import os
import sys
import threading
import time
from datetime import datetime
from typing import Callable

import pystray
from PIL import Image

import capture
import clipboard_win
import config as cfg
import hdr_detect
import hdr_export
import notification
import tonemapping
import tray_win
import ui
from capture import MonitorInfo

# Seconds to wait after hiding the toolbar so the compositor produces a
# toolbar-free frame before we grab.
_TOOLBAR_SETTLE_S = 0.12

# ── Single-instance guard ─────────────────────────────────────────────────────

_MUTEX_NAME = "Global\\HDRScreenshotToolMutex"
_mutex_handle = None   # тримаємо посилання щоб GC не прибрав


def _ensure_single_instance() -> None:
    global _mutex_handle
    _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            0,
            "HDR Screenshot Tool вже запущено.\nЗнайдіть іконку в системному треї.",
            "HDR Screenshot Tool",
            0x40 | 0x1000,  # MB_ICONINFORMATION | MB_SETFOREGROUND
        )
        sys.exit(0)


# ── State ─────────────────────────────────────────────────────────────────────
_config: dict = cfg.load()
_config_lock  = threading.Lock()

_hotkey_listener      = None
_hotkey_listener_lock = threading.Lock()

_capture_lock = threading.Lock()   # prevent overlapping captures

_icon: pystray.Icon | None = None  # set in main()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _notify(message: str, title: str = "HDR Screenshot",
            image_path: str | None = None) -> None:
    """Показує toast-сповіщення; при наявності image_path — з мініатюрою та кліком."""
    notification.show(title, message, image_path=image_path, fallback_icon=_icon)


def _hdr_label(monitor: MonitorInfo) -> str:
    """Return '[HDR]' or '[SDR]' based on the monitor's current mode."""
    try:
        return "[HDR]" if hdr_detect.is_hdr_on_monitor(monitor.idx) else "[SDR]"
    except Exception:
        return ""


# ── Screenshot workflow ───────────────────────────────────────────────────────

def _process_and_save(
    frame,
    monitor: MonitorInfo,
    save_folder: str,
    mode: str,
    tm_method: str,
    sdr_white_nits: float = 250.0,
) -> tuple[Image.Image, str]:
    """Tone-map / save files per *mode*.
    Returns (sdr_image, notify_path) where *notify_path* is the best path to
    show in the toast (SDR PNG preferred; HDR PNG as fallback)."""
    ts = _timestamp()
    os.makedirs(save_folder, exist_ok=True)

    sdr_img: Image.Image | None = None
    sdr_path: str | None = None
    hdr_path: str | None = None

    if mode in ("sdr", "both"):
        sdr_img = tonemapping.to_sdr(
            frame, method=tm_method, sdr_white_nits=sdr_white_nits
        )
        sdr_path = os.path.join(save_folder, f"hdr_sdr_{ts}.png")
        sdr_img.save(sdr_path, format="PNG")

    if mode in ("hdr", "both"):
        hdr_path = _save_hdr_file(frame, save_folder, ts)

    if sdr_img is None:
        sdr_img = tonemapping.to_sdr(
            frame, method=tm_method, sdr_white_nits=sdr_white_nits
        )

    notify_path = sdr_path or hdr_path or ""
    return sdr_img, notify_path


def _save_hdr_file(frame, save_folder: str, ts: str) -> str:
    """Write the raw HDR frame as a true-HDR AVIF (PQ / Rec.2020) when
    pillow-heif is available, otherwise a 16-bit linear PNG.  Returns the path."""
    if hdr_export.is_available():
        path = os.path.join(save_folder, f"hdr_{ts}.avif")
        try:
            hdr_export.save_hdr_avif(frame, path)
            return path
        except Exception as exc:
            print(f"[main] AVIF HDR export failed ({exc}); using 16-bit PNG")
    path = os.path.join(save_folder, f"hdr_raw_{ts}.png")
    tonemapping.save_hdr_png(frame, path)
    return path


def _open_preview(frame, c: dict) -> None:
    """Tone-map *frame* and hand it to the annotation editor instead of saving
    immediately (used when post_capture == 'preview').  The true-HDR file (if
    enabled) is still written from the raw frame — the editor only annotates the
    SDR rendition."""
    ts = _timestamp()
    if c.get("save_mode", "sdr") in ("hdr", "both"):
        try:
            os.makedirs(c["save_folder"], exist_ok=True)
            _save_hdr_file(frame, c["save_folder"], ts)
        except Exception as exc:
            print(f"[main] HDR save (preview) failed: {exc}")

    img = tonemapping.to_sdr(
        frame, method=c["tonemapping"],
        sdr_white_nits=c.get("sdr_white_nits", 250),
    )
    ui.open_viewer(
        img,
        save_folder=c["save_folder"],
        suggested_name=f"hdr_sdr_{ts}",
        jpg_quality=int(c.get("jpg_quality", 92)),
        on_new=_new_from_viewer,
        single_instance=bool(c.get("editor_single_instance", False)),
        always_on_top=bool(c.get("editor_always_on_top", False)),
        on_aot_changed=lambda on: _apply_config({"editor_always_on_top": on}),
    )


def _new_from_viewer(on_cancelled: Callable[[], None]) -> None:
    """Back the editor's "New shot" button: run another region capture that
    lands straight back in the editor, replacing the window that asked for it.

    Runs the capture on a worker thread — the editor calls this from the UI
    thread, which ``select_region`` needs free to drive the overlay.  If nothing
    was captured (cancelled selection, grab failure, another capture already in
    flight) *on_cancelled* puts the old editor back."""
    def _work() -> None:
        opened = False
        try:
            opened = _do_region(force_preview=True, force_fresh=True)
        finally:
            if not opened:
                ui.run_on_ui(on_cancelled)

    threading.Thread(target=_work, daemon=True).start()


def _hide_toolbar_for_capture() -> bool:
    """Ensure the toolbar isn't in the shot.  On Windows 10 2004+ the bar is
    excluded from capture, so nothing needs to happen (fast path).  Otherwise
    withdraw it and let a toolbar-free frame settle.  Returns True if the bar
    was withdrawn and must be restored + a fresh grab forced."""
    if ui.toolbar_excluded_from_capture():
        return False
    was_visible = ui.is_toolbar_visible()
    if was_visible:
        ui.hide_toolbar_transient()
        time.sleep(_TOOLBAR_SETTLE_S)   # let the toolbar-free frame settle
    return was_visible


def _do_fullscreen() -> None:
    """Capture the monitor under the cursor, save, copy to clipboard."""
    if not _capture_lock.acquire(blocking=False):
        return
    was_visible = False
    try:
        with _config_lock:
            c = dict(_config)

        was_visible = _hide_toolbar_for_capture()
        mon = capture.cursor_monitor()
        frame = capture.grab(
            mon, fresh=was_visible,
            cursor=c.get("capture_cursor", False),
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )
        if frame is None:
            _notify("Capture failed — is dxcam installed?", "Error")
            return

        if c.get("post_capture", "instant") == "preview":
            _open_preview(frame, c)
            return

        sdr_img, notify_path = _process_and_save(
            frame, mon, c["save_folder"], c["save_mode"], c["tonemapping"],
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )

        clipboard_win.copy_image(sdr_img)
        label = _hdr_label(mon)
        _notify(
            f"{label} Monitor {mon.idx} saved → {c['save_folder']}",
            image_path=notify_path,
        )

    except Exception as exc:
        _notify(f"Error: {exc}", "Error")
    finally:
        if was_visible:
            ui.show_toolbar_transient()
        _capture_lock.release()


def _do_region(force_preview: bool = False, force_fresh: bool = False) -> bool:
    """Capture full frame, show region overlay on correct monitor, crop, save.

    *force_preview* sends the result to the editor regardless of the configured
    post-capture action, and *force_fresh* rejects any cached frame — both are
    set when the editor's "New shot" button drives the capture (the editor has
    just withdrawn itself and must not appear in the new frame).

    Returns True when the capture was handed to the editor."""
    if not _capture_lock.acquire(blocking=False):
        return False
    was_visible = False
    try:
        with _config_lock:
            c = dict(_config)

        was_visible = _hide_toolbar_for_capture()
        mon = capture.cursor_monitor()
        frame = capture.grab(
            mon, fresh=was_visible or force_fresh,
            cursor=c.get("capture_cursor", False),
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )
        if frame is None:
            _notify("Capture failed — is dxcam installed?", "Error")
            return False

        preview = tonemapping.to_sdr(
            frame, method=c["tonemapping"],
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )
        mode = c.get("capture_mode", "free")
        size = (int(c.get("fixed_width", 800)), int(c.get("fixed_height", 600)))
        region = ui.select_region(preview, mon, mode=mode, size=size)

        if region is None:
            return False                    # user cancelled

        x1, y1, x2, y2 = region
        cropped = frame[y1:y2, x1:x2]

        if force_preview or c.get("post_capture", "instant") == "preview":
            _open_preview(cropped, c)
            return True

        sdr_img, notify_path = _process_and_save(
            cropped, mon, c["save_folder"], c["save_mode"], c["tonemapping"],
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )

        clipboard_win.copy_image(sdr_img)
        label = _hdr_label(mon)
        _notify(
            f"{label} Region saved → {c['save_folder']}",
            image_path=notify_path,
        )
        return False

    except Exception as exc:
        _notify(f"Error: {exc}", "Error")
        return False
    finally:
        if was_visible:
            ui.show_toolbar_transient()
        _capture_lock.release()


def _do_window() -> None:
    """Capture just the active (foreground) window.

    Hotkey-only by design: clicking a toolbar/tray control would make *that*
    window the foreground one, so the active window must be read at the moment a
    global hotkey fires."""
    if not _capture_lock.acquire(blocking=False):
        return
    was_visible = False
    try:
        with _config_lock:
            c = dict(_config)

        rect = capture.foreground_window_rect()   # read BEFORE hiding toolbar
        if rect is None:
            _notify("No active window to capture", "Error")
            return

        was_visible = _hide_toolbar_for_capture()
        mon = capture.monitor_for_rect(rect)
        frame = capture.grab(
            mon, fresh=was_visible,
            cursor=c.get("capture_cursor", False),
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )
        if frame is None:
            _notify("Capture failed — is dxcam installed?", "Error")
            return

        # Window rect → monitor-local pixels, clamped to the monitor.
        x1 = max(0, rect[0] - mon.left)
        y1 = max(0, rect[1] - mon.top)
        x2 = min(mon.width,  rect[2] - mon.left)
        y2 = min(mon.height, rect[3] - mon.top)
        if x2 <= x1 or y2 <= y1:
            _notify("Active window is off-screen", "Error")
            return
        cropped = frame[y1:y2, x1:x2]

        if c.get("post_capture", "instant") == "preview":
            _open_preview(cropped, c)
            return

        sdr_img, notify_path = _process_and_save(
            cropped, mon, c["save_folder"], c["save_mode"], c["tonemapping"],
            sdr_white_nits=c.get("sdr_white_nits", 250),
        )

        clipboard_win.copy_image(sdr_img)
        label = _hdr_label(mon)
        _notify(
            f"{label} Window saved → {c['save_folder']}",
            image_path=notify_path,
        )

    except Exception as exc:
        _notify(f"Error: {exc}", "Error")
    finally:
        if was_visible:
            ui.show_toolbar_transient()
        _capture_lock.release()


# ── Hotkey management ─────────────────────────────────────────────────────────

def _start_hotkey_listener() -> None:
    global _hotkey_listener

    with _config_lock:
        enabled   = _config.get("hotkeys_enabled", True)
        hk_full   = _config["hotkey_fullscreen"]
        hk_region = _config["hotkey_region"]
        hk_window = _config.get("hotkey_window", "<ctrl>+<shift>+w")

    # Always tear down any existing listener first, then re-register only when
    # hotkeys are enabled (toolbar + tray work regardless).
    with _hotkey_listener_lock:
        if _hotkey_listener:
            _hotkey_listener.stop()
            _hotkey_listener = None
        if not enabled:
            return

        from pynput import keyboard

        # An empty combo means the user cleared that hotkey in Settings.
        bindings = (
            (hk_full,   _do_fullscreen),
            (hk_region, _do_region),
            (hk_window, _do_window),
        )
        hotkeys = {
            hk: (lambda fn=fn: threading.Thread(target=fn, daemon=True).start())
            for hk, fn in bindings if hk and hk.strip()
        }
        if not hotkeys:
            return
        try:
            listener = keyboard.GlobalHotKeys(hotkeys)
            listener.start()
            _hotkey_listener = listener
        except Exception as exc:
            _notify(f"Hotkey registration failed: {exc}", "Error")


def _restart_hotkeys_after_save(new_cfg: dict) -> None:
    global _config
    with _config_lock:
        _config = new_cfg
    capture.set_idle_release_secs(new_cfg.get("idle_release_secs", 120))
    _start_hotkey_listener()


def _apply_config(partial: dict) -> None:
    """Persist partial config changes coming from the toolbar (mode/size,
    toolbar visibility).  Source of truth is _config."""
    global _config
    with _config_lock:
        _config.update(partial)
        snapshot = dict(_config)
    try:
        cfg.save(snapshot)
    except Exception as exc:
        print(f"[main] config save failed: {exc}")


# ── Tray icon ─────────────────────────────────────────────────────────────────

def _load_tray_icon() -> Image.Image:
    base = sys._MEIPASS if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
    icon_path = os.path.join(base, "app.ico")
    if os.path.exists(icon_path):
        return Image.open(icon_path)
    return Image.new("RGB", (64, 64), color=(30, 30, 60))


def _open_settings() -> None:
    with _config_lock:
        current = dict(_config)
    # Marshals onto the UI thread and builds a Toplevel of the shared root, so
    # this returns immediately whether it is the tray thread or the toolbar
    # calling.
    ui.open_settings(current, _restart_hotkeys_after_save)


def _on_settings(_icon, _item) -> None:
    _open_settings()


def _on_new_region(_icon, _item) -> None:
    threading.Thread(target=_do_region, daemon=True).start()


def _on_fullscreen(_icon, _item) -> None:
    threading.Thread(target=_do_fullscreen, daemon=True).start()


def _on_toggle_toolbar(_icon, _item) -> None:
    if ui.is_toolbar_visible():
        ui.hide_toolbar()
    else:
        ui.show_toolbar()


def _on_quit(icon, _item) -> None:
    with _hotkey_listener_lock:
        if _hotkey_listener:
            _hotkey_listener.stop()
    try:
        capture.release_all_cameras()
    except Exception:
        pass
    try:
        ui.stop()
    except Exception:
        pass
    icon.stop()


def _refresh_tray_menu() -> None:
    """Re-evaluate the tray menu's dynamic checkmarks (e.g. 'Show toolbar')."""
    if _icon is not None:
        try:
            _icon.update_menu()
        except Exception:
            pass


def _start_ui() -> None:
    """Bring up the shared UI root + floating toolbar with our handlers."""
    with _config_lock:
        snapshot = dict(_config)
    capture.set_idle_release_secs(snapshot.get("idle_release_secs", 120))
    ui.start(snapshot, {
        "new_region":   _do_region,
        "fullscreen":   _do_fullscreen,
        "open_settings": _open_settings,
        "apply_config": _apply_config,
        "refresh_menu": _refresh_tray_menu,
    })


def _setup(icon: pystray.Icon) -> None:
    icon.visible = True
    _start_ui()
    _start_hotkey_listener()
    # The menu was built before the UI thread started, so its "Show toolbar"
    # checkmark was baked in as unchecked.  Now that the toolbar's real state is
    # known, refresh the menu so the initial checkmark is correct.
    icon.update_menu()


def main() -> None:
    global _icon

    _ensure_single_instance()

    menu = pystray.Menu(
        pystray.MenuItem("New screenshot", _on_new_region),
        pystray.MenuItem("Full screen", _on_fullscreen),
        pystray.MenuItem("Show toolbar", _on_toggle_toolbar,
                         checked=lambda _item: ui.is_toolbar_visible()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Settings…", _on_settings),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _on_quit),
    )

    _icon = tray_win.Icon(
        name="HDRScreenshot",
        icon=_load_tray_icon(),
        title="HDR Screenshot",
        menu=menu,
    )

    _icon.run(setup=_setup)

    # _icon.run() returns once the tray loop ends (Quit → icon.stop()), so the
    # tray icon has already been removed cleanly by this point.  Force-terminate
    # now: a screenshot leaves a live Direct3D11 device + COM-initialised
    # threads (FP16Capture / dxcam Desktop Duplication) that can stall the normal
    # interpreter shutdown and leave the process lingering in Task Manager.
    os._exit(0)


if __name__ == "__main__":
    main()

"""Config management — loads/saves config.json in %LOCALAPPDATA%\\HDRScreenshotTool\\."""
import json
import os
import sys

# Exe: %LOCALAPPDATA%\HDRScreenshotTool\ — завжди є права запису,
#      незалежно від того де лежить exe (Program Files тощо).
# Вихідний код: поруч зі скриптом — зручно для розробки.
if getattr(sys, 'frozen', False):
    _BASE_DIR = os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
        "HDRScreenshotTool",
    )
    os.makedirs(_BASE_DIR, exist_ok=True)
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(_BASE_DIR, "config.json")

DEFAULTS: dict = {
    "save_folder": os.path.join(os.path.expanduser("~"), "Pictures", "HDRScreenshots"),
    "save_mode": "sdr",           # "sdr" (PNG/JPG) | "hdr" (AVIF PQ/Rec.2020) | "both"
    "tonemapping": "windows",     # "windows" (рекомендовано) | "aces" | "reinhard"
    "sdr_white_nits": 250,        # SDR reference white in nits (160–480); higher = darker output
    "hotkey_fullscreen": "<ctrl>+<shift>+h",
    "hotkey_region": "<ctrl>+<shift>+r",
    "hotkey_window": "<ctrl>+<shift>+w",   # capture active window (hotkey only)
                                  # any hotkey may be "" = not set (no shortcut)
    "hotkeys_enabled": True,      # global hotkeys on/off (toolbar/tray work regardless)
    "show_toolbar": True,         # floating toolbar visible — remembered across launches
    "capture_mode": "free",       # region select mode: "free" (drag) | "fixed" (stamp)
    "fixed_width": 800,           # stamp-mode box width  (px)
    "fixed_height": 600,          # stamp-mode box height (px)
    "idle_release_secs": 120,     # release cached cameras after N s idle (0 = never)
    "post_capture": "instant",    # after capture: "instant" (save+copy) | "preview" (editor)
    "editor_single_instance": False,  # a new capture closes any open editor (unsaved)
    "editor_always_on_top": False,    # editor's "Always on top" — remembered from the editor
    "jpg_quality": 92,            # default JPEG quality used by the editor's Save
    "capture_cursor": False,      # composite the mouse cursor into captures
}


def load() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            return {**DEFAULTS, **saved}
        except Exception:
            pass
    return DEFAULTS.copy()


def save(cfg: dict) -> None:
    os.makedirs(_BASE_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)

"""
A pystray tray icon whose menu is placed correctly for *any* taskbar edge.

Why this exists
───────────────
pystray pops the notification-area menu with a hard-coded alignment and no
exclusion rectangle (``pystray/_win32.py``)::

    TrackPopupMenuEx(hmenu,
                     TPM_RIGHTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD,
                     x, y, hwnd, None)

``TPM_BOTTOMALIGN`` means "put the menu's *bottom* edge at the cursor", which is
only right when the taskbar sits at the bottom of the screen.  Move the taskbar
to the top and the cursor is at y≈20, so the requested rectangle starts at a
negative y; Windows then applies its on-screen correction and flips the menu
downwards, dropping it below the taskbar.  Passing ``NULL`` for ``TPMPARAMS``
also opts out of the one mechanism — ``rcExclude`` — that exists specifically so
tray menus never overlap the taskbar.

The fix is to ask the shell where the taskbar actually is
(``SHAppBarMessage(ABM_GETTASKBARPOS)``), derive the alignment from its edge,
and hand Windows the taskbar rectangle to avoid:

    edge     vertical      horizontal     axis to preserve
    ───────  ────────────  ─────────────  ────────────────
    bottom   BOTTOMALIGN   RIGHTALIGN     TPM_HORIZONTAL
    top      TOPALIGN      RIGHTALIGN     TPM_HORIZONTAL
    left     BOTTOMALIGN   LEFTALIGN      TPM_VERTICAL
    right    BOTTOMALIGN   RIGHTALIGN     TPM_VERTICAL

TPM_HORIZONTAL/TPM_VERTICAL pick which alignment the system honours first when
it has to move the menu off ``rcExclude``.  A horizontal taskbar spans the full
width, so sliding sideways cannot help — keep the horizontal alignment and let
Windows move the menu vertically.  A vertical taskbar is the mirror image.

Mind the coordinate space
─────────────────────────
Only ``uEdge`` is taken from ABM_GETTASKBARPOS; its ``rc`` is deliberately
ignored.  That rectangle comes back in *physical* pixels even in a DPI-unaware
process, while GetCursorPos/TrackPopupMenuEx/GetWindowRect all speak the
process' *virtualised* space — measured here at 125%: ABM_GETTASKBARPOS says
(0, 0, 3840, 38) but the desktop is 3072×1728 and the bar is 30px.  Handing that
rect straight to ``rcExclude`` would over-reserve by the scale factor.  The
reserved band is therefore reconstructed from SPI_GETWORKAREA, which *is*
virtualised, so the numbers are right whatever DPI mode the process ends up in.

Public API
──────────
    Icon(...)
        Drop-in replacement for ``pystray.Icon`` with the corrected placement.
        Falls back to plain ``pystray.Icon`` if the active pystray backend is
        not the win32 one.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

import pystray

# Private library handles: pystray sets ``argtypes`` on the *shared*
# ``ctypes.windll.user32`` function objects, so bind our own instance rather
# than fight it over the prototype of TrackPopupMenuEx.
_user32  = ctypes.WinDLL("user32",  use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_WM_LBUTTONUP = 0x0202
_WM_RBUTTONUP = 0x0205

_ABM_GETTASKBARPOS = 0x00000005
_ABE_LEFT, _ABE_TOP, _ABE_RIGHT, _ABE_BOTTOM = 0, 1, 2, 3

_SPI_GETWORKAREA = 0x0030
_SM_CXSCREEN, _SM_CYSCREEN = 0, 1

_TPM_LEFTALIGN   = 0x0000
_TPM_RIGHTALIGN  = 0x0008
_TPM_TOPALIGN    = 0x0000
_TPM_BOTTOMALIGN = 0x0020
_TPM_HORIZONTAL  = 0x0000
_TPM_VERTICAL    = 0x0040
_TPM_RETURNCMD   = 0x0100


class APPBARDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize",           wt.DWORD),
        ("hWnd",             wt.HWND),
        ("uCallbackMessage", wt.UINT),
        ("uEdge",            wt.UINT),
        ("rc",               wt.RECT),
        ("lParam",           wt.LPARAM),
    ]


class TPMPARAMS(ctypes.Structure):
    _fields_ = [
        ("cbSize",    wt.UINT),
        ("rcExclude", wt.RECT),
    ]


_shell32.SHAppBarMessage.argtypes = (wt.DWORD, ctypes.POINTER(APPBARDATA))
_shell32.SHAppBarMessage.restype  = ctypes.c_size_t          # UINT_PTR

_user32.GetCursorPos.argtypes = (ctypes.POINTER(wt.POINT),)
_user32.GetCursorPos.restype  = wt.BOOL

_user32.SetForegroundWindow.argtypes = (wt.HWND,)
_user32.SetForegroundWindow.restype  = wt.BOOL

_user32.SystemParametersInfoW.argtypes = (
    wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT)
_user32.SystemParametersInfoW.restype = wt.BOOL

_user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
_user32.GetSystemMetrics.restype  = ctypes.c_int

# pystray hands us HMENU/HWND as plain Python ints (its restype is c_void_p,
# which ctypes unwraps to int), so the prototype must be declared or the handles
# would be truncated to 32 bits on the way in.
_user32.TrackPopupMenuEx.argtypes = (
    wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, wt.HWND,
    ctypes.POINTER(TPMPARAMS))
_user32.TrackPopupMenuEx.restype = ctypes.c_int

# Alignment per taskbar edge; see the table in the module docstring.
_EDGE_FLAGS = {
    _ABE_BOTTOM: _TPM_RIGHTALIGN | _TPM_BOTTOMALIGN | _TPM_HORIZONTAL,
    _ABE_TOP:    _TPM_RIGHTALIGN | _TPM_TOPALIGN    | _TPM_HORIZONTAL,
    _ABE_LEFT:   _TPM_LEFTALIGN  | _TPM_BOTTOMALIGN | _TPM_VERTICAL,
    _ABE_RIGHT:  _TPM_RIGHTALIGN | _TPM_BOTTOMALIGN | _TPM_VERTICAL,
}

# Used when the shell will not tell us where the taskbar is; matches what
# pystray does unconditionally.
_FALLBACK_FLAGS = _EDGE_FLAGS[_ABE_BOTTOM]


# ── Taskbar geometry ──────────────────────────────────────────────────────────

def _taskbar_edge() -> int | None:
    """Which screen edge the taskbar is docked to, or None if the shell won't say.

    ABM_GETTASKBARPOS reports the *primary* taskbar, which is the one that owns
    the notification area — secondary per-monitor taskbars have no tray — so it
    is the right query even on multi-monitor setups.
    """
    data = APPBARDATA()
    data.cbSize = ctypes.sizeof(APPBARDATA)
    try:
        if not _shell32.SHAppBarMessage(_ABM_GETTASKBARPOS, ctypes.byref(data)):
            return None
    except OSError:
        return None
    return data.uEdge


def _reserved_band(edge: int) -> wt.RECT | None:
    """The strip the taskbar reserves, in this process' coordinate space.

    Returns None when the taskbar reserves nothing — i.e. it is set to auto-hide,
    in which case the work area covers the whole screen and a menu drawn under
    the hidden bar is normal (the bar slides out over it).  The alignment flags
    alone still put the menu on the correct side of the cursor.
    """
    work = wt.RECT()
    if not _user32.SystemParametersInfoW(
            _SPI_GETWORKAREA, 0, ctypes.byref(work), 0):
        return None

    w = _user32.GetSystemMetrics(_SM_CXSCREEN)
    h = _user32.GetSystemMetrics(_SM_CYSCREEN)

    if edge == _ABE_TOP and work.top > 0:
        return wt.RECT(0, 0, w, work.top)
    if edge == _ABE_BOTTOM and work.bottom < h:
        return wt.RECT(0, work.bottom, w, h)
    if edge == _ABE_LEFT and work.left > 0:
        return wt.RECT(0, 0, work.left, h)
    if edge == _ABE_RIGHT and work.right < w:
        return wt.RECT(work.right, 0, w, h)
    return None


def _menu_placement() -> tuple[int, TPMPARAMS | None]:
    """Return (TrackPopupMenuEx flags, exclusion rect) for the current taskbar."""
    edge = _taskbar_edge()
    if edge is None:
        return _FALLBACK_FLAGS, None

    flags = _EDGE_FLAGS.get(edge, _FALLBACK_FLAGS)

    band = _reserved_band(edge)
    if band is None:
        return flags, None

    params = TPMPARAMS()
    params.cbSize = ctypes.sizeof(TPMPARAMS)
    params.rcExclude = band
    return flags, params


# ── Icon ──────────────────────────────────────────────────────────────────────

class _Win32Icon(pystray.Icon):
    """``pystray.Icon`` with :meth:`_on_notify` re-implemented for placement.

    pystray binds ``self._on_notify`` into its message-handler table inside
    ``__init__``, so overriding the method here is enough to take over the
    right-click path; everything else is untouched.
    """

    def _on_notify(self, wparam, lparam):
        if lparam == _WM_LBUTTONUP:
            self()
        elif self._menu_handle and lparam == _WM_RBUTTONUP:
            self._popup_menu()

    def _popup_menu(self) -> None:
        # TrackPopupMenuEx misbehaves unless our window owns the foreground.
        _user32.SetForegroundWindow(self._hwnd)

        point = wt.POINT()
        _user32.GetCursorPos(ctypes.byref(point))

        flags, exclude = _menu_placement()

        hmenu, descriptors = self._menu_handle
        index = _user32.TrackPopupMenuEx(
            hmenu,
            flags | _TPM_RETURNCMD,
            point.x,
            point.y,
            self._menu_hwnd,
            ctypes.byref(exclude) if exclude is not None else None)
        if index > 0:
            descriptors[index - 1](self)


# pystray picks its backend at import time; only the win32 one has the
# _menu_hwnd/_menu_handle internals the override reaches into.
Icon = _Win32Icon if pystray.Icon.__module__ == "pystray._win32" else pystray.Icon

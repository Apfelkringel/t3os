"""X11 keyboard helpers for desktop_mcp.py.

Xlib exits the process if the screen goes away, so these run in a process of their own.
"""

import ctypes
import sys

XKB_USE_CORE_KBD = 0x0100  # XkbUseCoreKbd from <X11/extensions/XKB.h>
LOCK_MASK = 1 << 1  # LockMask (Caps Lock) from <X11/X.h>


class XkbStateRec(ctypes.Structure):
    """XkbStateRec from <X11/extensions/XKBstr.h>."""

    _fields_ = [
        ("group", ctypes.c_ubyte),
        ("locked_group", ctypes.c_ubyte),
        ("base_group", ctypes.c_ushort),
        ("latched_group", ctypes.c_ushort),
        ("mods", ctypes.c_ubyte),
        ("base_mods", ctypes.c_ubyte),
        ("latched_mods", ctypes.c_ubyte),
        ("locked_mods", ctypes.c_ubyte),
        ("compat_state", ctypes.c_ubyte),
        ("grab_mods", ctypes.c_ubyte),
        ("compat_grab_mods", ctypes.c_ubyte),
        ("lookup_mods", ctypes.c_ubyte),
        ("compat_lookup_mods", ctypes.c_ubyte),
        ("ptr_buttons", ctypes.c_ushort),
    ]


def _load_x11():
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XSync.restype = ctypes.c_int
    x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(XkbStateRec)]
    x11.XkbGetState.restype = ctypes.c_int
    x11.XkbLockModifiers.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    x11.XkbLockModifiers.restype = ctypes.c_int
    return x11


def clear_caps_lock() -> bool:
    """Clears Caps Lock without touching other locks (such as Num Lock). Returns whether it was on."""
    x11 = _load_x11()
    display = x11.XOpenDisplay(None)
    if not display:
        sys.exit("cannot open display")
    try:
        state = XkbStateRec()
        if x11.XkbGetState(display, XKB_USE_CORE_KBD, ctypes.byref(state)) != 0:
            sys.exit("cannot read Caps Lock state")
        if not (state.locked_mods & LOCK_MASK):
            return False
        if not x11.XkbLockModifiers(display, XKB_USE_CORE_KBD, LOCK_MASK, 0):
            sys.exit("cannot clear Caps Lock")
        x11.XSync(display, 0)
        return True
    finally:
        x11.XCloseDisplay(display)


def restore_caps_lock() -> None:
    """Restores Caps Lock without touching other locks (such as Num Lock)."""
    x11 = _load_x11()
    display = x11.XOpenDisplay(None)
    if not display:
        sys.exit("cannot open display")
    try:
        if not x11.XkbLockModifiers(display, XKB_USE_CORE_KBD, LOCK_MASK, LOCK_MASK):
            sys.exit("cannot restore Caps Lock")
        x11.XSync(display, 0)
    finally:
        x11.XCloseDisplay(display)


def main(argv: list) -> None:
    if len(argv) == 1 and argv[0] == "clear-caps":
        if clear_caps_lock():
            sys.stdout.write("1")
        return
    if len(argv) == 1 and argv[0] == "restore-caps":
        restore_caps_lock()
        return
    sys.exit("usage: x11_keyboard.py <clear-caps|restore-caps>")


if __name__ == "__main__":
    main(sys.argv[1:])

"""X11 keyboard helpers for desktop_mcp.py.

Xlib exits the process if the screen goes away, so these run in a process of their own.
"""

import ctypes
import sys

XKB_USE_CORE_KBD = 0x0100  # XkbUseCoreKbd from <X11/extensions/XKB.h>
XKB_KEY_SYMS_MASK = 1 << 1  # XkbKeySymsMask from <X11/extensions/XKB.h>
XKB_NUM_GROUPS_MASK = 0x0F  # XkbNumGroups(g) from <X11/extensions/XKBstr.h>
LOCK_MASK = 1 << 1  # LockMask (Caps Lock) from <X11/X.h>
XI_ALL_DEVICES = 0  # XIAllDevices from <X11/extensions/XI2.h>
XI_SLAVE_KEYBOARD = 4  # XISlaveKeyboard from <X11/extensions/XI2.h>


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


class XIDeviceInfo(ctypes.Structure):
    """XIDeviceInfo from <X11/extensions/XInput2.h>."""

    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("name", ctypes.c_char_p),
        ("use", ctypes.c_int),
        ("attachment", ctypes.c_int),
        ("enabled", ctypes.c_int),
        ("num_classes", ctypes.c_int),
        ("classes", ctypes.c_void_p),
    ]


class XkbSymMapRec(ctypes.Structure):
    """XkbSymMapRec from <X11/extensions/XKBstr.h>."""

    _fields_ = [
        ("kt_index", ctypes.c_ubyte * 4),
        ("group_info", ctypes.c_ubyte),
        ("width", ctypes.c_ubyte),
        ("offset", ctypes.c_ushort),
    ]


class XkbClientMapRec(ctypes.Structure):
    """XkbClientMapRec from <X11/extensions/XKBstr.h>."""

    _fields_ = [
        ("size_types", ctypes.c_ubyte),
        ("num_types", ctypes.c_ubyte),
        ("types", ctypes.c_void_p),
        ("size_syms", ctypes.c_ushort),
        ("num_syms", ctypes.c_ushort),
        ("syms", ctypes.POINTER(ctypes.c_ulong)),
        ("key_sym_map", ctypes.POINTER(XkbSymMapRec)),
        ("modmap", ctypes.c_void_p),
    ]


class XkbDescRec(ctypes.Structure):
    """XkbDescRec from <X11/extensions/XKBstr.h>."""

    _fields_ = [
        ("dpy", ctypes.c_void_p),
        ("flags", ctypes.c_ushort),
        ("device_spec", ctypes.c_ushort),
        ("min_key_code", ctypes.c_ubyte),
        ("max_key_code", ctypes.c_ubyte),
        ("ctrls", ctypes.c_void_p),
        ("server", ctypes.c_void_p),
        ("map", ctypes.POINTER(XkbClientMapRec)),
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
    x11.XkbGetMap.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    x11.XkbGetMap.restype = ctypes.POINTER(XkbDescRec)
    x11.XkbFreeKeyboard.argtypes = [ctypes.POINTER(XkbDescRec), ctypes.c_uint, ctypes.c_int]
    x11.XkbFreeKeyboard.restype = None
    return x11


def _find_xtest_keyboard(display) -> int:
    """Returns the XI2 device id of the XTEST slave keyboard, or XkbUseCoreKbd."""
    try:
        xi = ctypes.CDLL("libXi.so.6")
    except OSError:
        return XKB_USE_CORE_KBD
    xi.XIQueryDevice.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    xi.XIQueryDevice.restype = ctypes.POINTER(XIDeviceInfo)
    xi.XIFreeDeviceInfo.argtypes = [ctypes.POINTER(XIDeviceInfo)]
    xi.XIFreeDeviceInfo.restype = None
    count = ctypes.c_int()
    devices = xi.XIQueryDevice(display, XI_ALL_DEVICES, ctypes.byref(count))
    if not devices:
        return XKB_USE_CORE_KBD
    try:
        for i in range(count.value):
            if devices[i].use == XI_SLAVE_KEYBOARD and b"XTEST" in (devices[i].name or b""):
                return devices[i].deviceid
    finally:
        xi.XIFreeDeviceInfo(devices)
    return XKB_USE_CORE_KBD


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


def spare_keys(mark: int, mark_text: str) -> list:
    """Lists free and mark-borrowed keycodes on the XTEST keyboard.

    Uses XkbGetMap rather than libXi's XGetDeviceKeyMapping, which packs 32-bit wire
    keysyms into a 64-bit KeySym* buffer on LP64.
    """
    x11 = _load_x11()
    display = x11.XOpenDisplay(None)
    if not display:
        sys.exit("cannot open display")
    try:
        device_spec = _find_xtest_keyboard(display)
        desc = x11.XkbGetMap(display, XKB_KEY_SYMS_MASK, device_spec)
        if not desc or not desc.contents.map:
            sys.exit("cannot read keyboard map")
        try:
            cm = desc.contents.map.contents
            if not cm.key_sym_map or (cm.num_syms and not cm.syms):
                sys.exit("cannot read keyboard map")
            lines = []
            for kc in range(desc.contents.min_key_code, desc.contents.max_key_code + 1):
                sm = cm.key_sym_map[kc]
                groups = sm.group_info & XKB_NUM_GROUPS_MASK
                count = groups * sm.width
                if sm.offset + count > cm.num_syms:
                    sys.exit("invalid keyboard map")
                syms = [cm.syms[sm.offset + i] for i in range(count)]
                if not any(syms):
                    lines.append(f"keycode {kc:3d} =")
                elif groups == 3 and sm.width and syms[2 * sm.width] == mark and not any(syms[2 * sm.width + 1:]):
                    lines.append(f"keycode {kc:3d} = _ _ _ _ {mark_text}")
            return lines
        finally:
            x11.XkbFreeKeyboard(desc, 0, 1)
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
    if len(argv) == 2 and argv[0] == "spare-keys":
        lines = spare_keys(int(argv[1], 16), argv[1])
        if lines:
            sys.stdout.write("\n".join(lines) + "\n")
        return
    sys.exit("usage: x11_keyboard.py <clear-caps|restore-caps|spare-keys MARK>")


if __name__ == "__main__":
    main(sys.argv[1:])

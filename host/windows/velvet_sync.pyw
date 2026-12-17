"""Keep the Velvet keyboard in sync with Windows: Blender layer and layout.

Windows counterpart of the Hyprland daemon in ~/nix (home/velvet-sync.py).
The qube dongle firmware (host_layers/ in this repo) accepts two Raw HID
commands; this script polls the foreground window and sends both:

- Blender layer (0xB0, layer index, 1/0): on while the foreground window
  belongs to blender.exe (numpad digits on nav, plain modifiers, see the
  keymap). While on, it is repeated every HEARTBEAT seconds: the firmware
  drops the layer by itself after ~35 s without a repeat (script stopped, PC
  rebooted into Linux), and the repeat restores it after a replug.
- In Blender the layout is always English (and the layer En): Russian only
  breaks its hotkeys, and the keyboard has no En/Ru switch there. On focus
  the script switches the window to English and reverts any change; when
  Blender loses focus, the previous layout comes back. (With "Let me use a
  different input method for each app window" on, Windows does that itself.)
- OS layout (0xB1, layout index: 0 = English, 1 = Russian): the En/Ru layer
  follows the Windows layout when it changed without this keyboard (another
  keyboard, Win+Space, boot). Sent when the layout of the foreground window
  changes and when the dongle is (re)found.

Report: 32 bytes to the dongle's Raw HID interface (usage page 0xFF60,
usage 0x61).

Setup:
  1. Install Python 3 (python.org, "Add python.exe to PATH").
  2. pip install hidapi
  3. Turn NumLock on at boot, otherwise Windows (and Blender) treat numpad
     keys as arrows / Home / End:
       reg add "HKCU\\Control Panel\\Keyboard" /v InitialKeyboardIndicators /t REG_SZ /d 2 /f
       reg add "HKU\\.DEFAULT\\Control Panel\\Keyboard" /v InitialKeyboardIndicators /t REG_SZ /d 2 /f
     (the second one needs an admin prompt; it covers the login screen).
  4. Make the keyboard's En/Ru keys switch Windows too. They send F13 / F14
     (Linux-only xkb trick) and then Left Alt+Shift+1 / Left Alt+Shift+2:
     Settings -> Time & language -> Typing -> Advanced keyboard settings ->
     Input language hot keys -> "Switch to English (United States)" ->
     Change Key Sequence -> Enable, Left Alt + Shift, key 1; the same for
     Russian with key 2.
  5. Autostart: Win+R -> shell:startup, create a shortcut there to
       pythonw.exe "<path>\\velvet_sync.pyw"
     pythonw runs it without a console window.

Debug: run it with python.exe instead of pythonw.exe to see the log.
"""

import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

import hid  # pip install hidapi

BLENDER_LAYER = 2  # index of the blender layer in velvet_v3_ui_ruen.keymap
BLENDER_EXE = "blender.exe"
LANG_ENGLISH = 0x09  # primary language ids of the layouts
LANG_RUSSIAN = 0x19
POLL = 0.1
HEARTBEAT = 5.0

CMD_HOST_LAYER = 0xB0
CMD_OS_LAYOUT = 0xB1
REPORT_SIZE = 32
VID, PID = 0x1D50, 0x615E  # the dongle (ZMK defaults)
USAGE_PAGE, USAGE = 0xFF60, 0x61

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WM_INPUTLANGCHANGEREQUEST = 0x0050
SPI_GETTHREADLOCALINPUTSETTINGS = 0x104E
LAYOUT_RETRY = 0.5  # s between layout requests to the same window

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetKeyboardLayout.restype = ctypes.c_void_p  # HKL
user32.GetKeyboardLayout.argtypes = [wt.DWORD]
user32.GetKeyboardLayoutList.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_void_p]
user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]


def log(message: str) -> None:
    if sys.stderr:  # None under pythonw
        print(message, file=sys.stderr, flush=True)


def foreground() -> tuple[str, int | None]:
    """Exe name of the foreground window and its layout index (0 en, 1 ru)."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", None
    pid = wt.DWORD()
    thread = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    hkl = user32.GetKeyboardLayout(thread) or 0
    # Low word of HKL is the language id, its low 10 bits the primary language.
    layout = 1 if (hkl & 0x3FF) == LANG_RUSSIAN else 0

    exe = ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if handle:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                exe = os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)
    return exe, (layout if hkl else None)


def layout_per_window() -> bool:
    value = wt.BOOL()
    user32.SystemParametersInfoW(SPI_GETTHREADLOCALINPUTSETTINGS, 0, ctypes.byref(value), 0)
    return bool(value.value)


def request_layout(language: int) -> None:
    """Ask the foreground window to switch to the layout of this language."""
    count = user32.GetKeyboardLayoutList(0, None)
    layouts = (ctypes.c_void_p * count)()
    user32.GetKeyboardLayoutList(count, layouts)
    for hkl in layouts:
        if ((hkl or 0) & 0x3FF) == language:
            user32.PostMessageW(user32.GetForegroundWindow(), WM_INPUTLANGCHANGEREQUEST, 0, hkl)
            return
    log(f"no keyboard layout for language {language:#x}")


class Dongle:
    def __init__(self) -> None:
        self.dev = None
        self.missing_logged = False

    def ensure_open(self) -> bool:
        """Open the dongle if it is not open. True = opened just now."""
        if self.dev is not None:
            return False
        for info in hid.enumerate(VID, PID):
            if info.get("usage_page") == USAGE_PAGE and info.get("usage") == USAGE:
                dev = hid.device()
                try:
                    dev.open_path(info["path"])
                except OSError as e:
                    log(f"cannot open raw HID: {e}")
                    return False
                self.dev = dev
                self.missing_logged = False
                log(f"using {info['path']!r}")
                return True
        if not self.missing_logged:
            log("dongle raw HID interface not found")
            self.missing_logged = True
        return False

    def send(self, *payload: int) -> bool:
        if self.dev is None:
            return False
        report = bytes(payload).ljust(REPORT_SIZE, b"\0")
        try:
            # First byte is the report ID: Raw HID has none, so 0.
            if self.dev.write(b"\0" + report) > 0:
                return True
            log("write failed")
        except OSError as e:
            log(f"write failed: {e}")
        self.dev.close()
        self.dev = None  # reopened on the next heartbeat, then all is resent
        return False


def main() -> None:
    dongle = Dongle()
    sent_blender = sent_layout = None
    last_blender = 0.0
    last_check = float("-inf")
    was_blender = restore_russian = False
    last_request = float("-inf")
    try:
        while True:
            exe, layout = foreground()
            blender = exe == BLENDER_EXE
            now = time.monotonic()

            if not exe:
                pass  # no foreground window (focus is moving): decide on the next poll
            elif blender:
                if not was_blender:
                    restore_russian = layout == 1 and not layout_per_window()
                if layout == 1 and now - last_request >= LAYOUT_RETRY:
                    request_layout(LANG_ENGLISH)
                    last_request = now
            elif was_blender and restore_russian:
                request_layout(LANG_RUSSIAN)
                restore_russian = False
            if exe:
                was_blender = blender

            if now - last_check >= HEARTBEAT:
                last_check = now
                if dongle.ensure_open():
                    sent_blender = None  # new dongle: resend all
                # hidapi does not tell a replugged dongle from the old one
                # until a write fails, so the layout goes out every heartbeat:
                # a dongle that rebooted into En catches up within 5 s.
                sent_layout = None

            if dongle.dev is not None:
                if layout is not None and layout != sent_layout:
                    if dongle.send(CMD_OS_LAYOUT, layout):
                        sent_layout = layout
                # Only an "on" layer needs repeating; "off" is the default anyway.
                if blender != sent_blender or blender and now - last_blender >= HEARTBEAT:
                    if dongle.send(CMD_HOST_LAYER, BLENDER_LAYER, int(blender)):
                        sent_blender = blender
                        last_blender = now

            time.sleep(POLL)
    finally:
        dongle.send(CMD_HOST_LAYER, BLENDER_LAYER, 0)


if __name__ == "__main__":
    main()

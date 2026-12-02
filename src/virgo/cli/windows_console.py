"""Cancellable plain-console forms using native Windows keyboard events."""

from __future__ import annotations

import codecs
import ctypes
import msvcrt
import sys
import threading
from contextlib import ExitStack

import win32con
import win32console
import win32event

from .._win32 import DWORD, HANDLE, bind_api


def _console(stream):
    return win32console.PyConsoleScreenBufferType(msvcrt.get_osfhandle(stream.fileno()))


def supports_vt() -> bool:
    """Probe the borrowed CRT handles and restore every mode we changed."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_mode = bind_api(kernel, "GetConsoleMode", [HANDLE, ctypes.POINTER(DWORD)])
    set_mode = bind_api(kernel, "SetConsoleMode", [HANDLE, DWORD])
    modes = []
    for stream, flag in ((sys.stdin, 0x0200), (sys.stdout, 0x0004)):
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = DWORD()
        if not get_mode(handle, ctypes.byref(mode)):
            return False
        modes.append((handle, mode.value, flag))
    with ExitStack() as restore:
        for handle, mode, flag in reversed(modes):  # Enable output before requesting VT input.
            if not mode & flag:
                if not set_mode(handle, mode | flag):
                    return False
                restore.callback(set_mode, handle, mode)
    return True


def read_answer(
    waiting: threading.Event, ready: threading.Event | None, *, password: bool,
    idle_prompt: threading.Event | None = None,
) -> str | None:
    console = _console(sys.stdin)
    # ReadConsoleInput bypasses line editing and echo. Only echo visible form fields.
    decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")
    value: list[str] = []
    if ready is not None:
        ready.set()
    handoff = False
    try:
        while not waiting.is_set():
            if idle_prompt is not None and idle_prompt.is_set() and not value and not decoder.getstate()[0]:
                handoff = True
                return None
            if win32event.WaitForSingleObject(console, 50) == win32event.WAIT_TIMEOUT:
                continue
            (event,) = console.ReadConsoleInput(1)
            if event.EventType != win32console.KEY_EVENT:
                continue
            # Alt+numpad delivers the composed character when the Alt key is released.
            if not event.KeyDown and event.VirtualKeyCode != win32con.VK_MENU:
                continue
            char = event.Char
            if char in ("\r", "\n"):
                return "".join(value)
            if char == "\x1a" and not value:  # Ctrl-Z at the start of a line
                raise EOFError
            if char == "\b":
                for _ in range(min(event.RepeatCount, len(value))):
                    value.pop()
                    if not password:
                        sys.stdout.write("\b \b")
            elif char >= " " or char == "\t":
                # A KEY_EVENT carries one UTF-16 code unit, including for pasted text.
                chars = decoder.decode(char.encode("utf-16-le", "surrogatepass") * event.RepeatCount)
                value.extend(chars)
                if not password:
                    sys.stdout.write(chars)
            if not password:
                sys.stdout.flush()
        return None
    finally:
        if waiting.is_set():
            console.FlushConsoleInputBuffer()
        if not handoff:
            print(flush=True)

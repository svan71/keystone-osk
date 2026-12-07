# SPDX-FileCopyrightText: 2026 keystoneosk
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import fcntl
import os
import queue
import struct
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from keystone_osk.geometry import PositionedKey


KeyEvent = tuple[int, int]
ErrorHandler = Callable[[Exception], None]
ClipboardReader = Callable[[], "str | None"]
ClipboardWriter = Callable[[str], bool]


UINPUT_DEVICE_PATH = "/dev/uinput"
UINPUT_DEVICE_NAME = "Keystone virtual keyboard"

# Pause between the events of one key press (modifier down, key down, key up,
# modifier up) so the focused app sees the modifier before the key.
KEY_EVENT_DELAY_MS = 12
MODIFIED_DELETE_KEY_DELAY_MS = 40

# Pause after each typed character. A long snippet written in one burst can
# overflow the compositor's event buffer and drop keys.
TEXT_CHAR_DELAY_MS = 1

# The compositor needs a moment to adopt a new input device; events sent
# before that are lost. The app opens the device at startup (prepare), so this
# wait is normally over before the first tap.
UINPUT_SETTLE_DELAY_S = 0.6

# How long the pasted text must stay on the clipboard before the previous
# clipboard content is restored. The target app reads the clipboard when it
# processes the Ctrl+V keystroke, which happens after the key events are sent.
CLIPBOARD_RESTORE_DELAY_S = 0.35

# The focused app must process the new Wayland clipboard offer before the
# Ctrl+V keystroke arrives, or the paste is silently empty. Live on GNOME:
# ~60-90ms always fails; 150ms is intermittent in real use (the target app is
# busy with popup-close/focus events right after a picker tap, even though
# idle-app probes pass at 120ms); 250ms is reliable. Do not lower again.
CLIPBOARD_SETTLE_DELAY_S = 0.25


KEYCODES = {
    "`": 41,
    "Esc": 1,
    "1": 2,
    "2": 3,
    "3": 4,
    "4": 5,
    "5": 6,
    "6": 7,
    "7": 8,
    "8": 9,
    "9": 10,
    "0": 11,
    "-": 12,
    "=": 13,
    "Backspace": 14,
    "Tab": 15,
    "q": 16,
    "w": 17,
    "e": 18,
    "r": 19,
    "t": 20,
    "y": 21,
    "u": 22,
    "i": 23,
    "o": 24,
    "p": 25,
    "[": 26,
    "]": 27,
    "Enter": 28,
    "Ctrl": 29,
    "a": 30,
    "s": 31,
    "d": 32,
    "f": 33,
    "g": 34,
    "h": 35,
    "j": 36,
    "k": 37,
    "l": 38,
    ";": 39,
    "'": 40,
    "Shift": 42,
    "\\": 43,
    "z": 44,
    "x": 45,
    "c": 46,
    "v": 47,
    "b": 48,
    "n": 49,
    "m": 50,
    ",": 51,
    ".": 52,
    "/": 53,
    "Alt": 56,
    "Space": 57,
    "Caps": 58,
    "F1": 59,
    "F2": 60,
    "F3": 61,
    "F4": 62,
    "F5": 63,
    "F6": 64,
    "F7": 65,
    "F8": 66,
    "F9": 67,
    "F10": 68,
    "Num": 69,
    "NumLock": 69,
    "KP7": 71,
    "KP8": 72,
    "KP9": 73,
    "KPMinus": 74,
    "KP4": 75,
    "KP5": 76,
    "KP6": 77,
    "KPPlus": 78,
    "KP1": 79,
    "KP2": 80,
    "KP3": 81,
    "KP0": 82,
    "KPDot": 83,
    "ScrLk": 70,
    "F11": 87,
    "F12": 88,
    "KPEnter": 96,
    "KPSlash": 98,
    "PrtSc": 99,
    "AltGr": 100,
    "Home": 102,
    "Up": 103,
    "PgUp": 104,
    "Left": 105,
    "Right": 106,
    "End": 107,
    "Down": 108,
    "PgDn": 109,
    "Insert": 110,
    "Delete": 111,
    "Pause": 119,
    "Super": 125,
    "Menu": 127,
    "KPStar": 55,
    "*": 55,
    "+": 78,
}


def keycode_for(label: str) -> int:
    try:
        return KEYCODES[label]
    except KeyError as exc:
        raise ValueError(f"No keycode mapped for {label!r}") from exc


def key_events(label: str, modifiers: Sequence[str] = ()) -> list[KeyEvent]:
    """The (keycode, pressed) events for one key press with held modifiers."""
    events = [(keycode_for(modifier), 1) for modifier in modifiers]
    code = keycode_for(label)
    events.extend(((code, 1), (code, 0)))
    events.extend((keycode_for(modifier), 0) for modifier in reversed(modifiers))
    return events


def key_event_delay_ms(label: str, modifiers: Sequence[str] = ()) -> int:
    return MODIFIED_DELETE_KEY_DELAY_MS if label == "Delete" and modifiers else KEY_EVENT_DELAY_MS


# US-layout characters by key, unshifted then shifted. The virtual keyboard
# sends raw keycodes, so typed text assumes the session uses a US layout.
_US_TEXT_ROWS = (
    ("`1234567890-=", "~!@#$%^&*()_+"),
    ("qwertyuiop[]\\", "QWERTYUIOP{}|"),
    ("asdfghjkl;'", 'ASDFGHJKL:"'),
    ("zxcvbnm,./", "ZXCVBNM<>?"),
)
_SHIFT_KEYCODE = KEYCODES["Shift"]


def _build_text_keymap() -> dict[str, tuple[int, bool]]:
    keymap: dict[str, tuple[int, bool]] = {
        " ": (KEYCODES["Space"], False),
        "\n": (KEYCODES["Enter"], False),
        "\t": (KEYCODES["Tab"], False),
    }
    for plain, shifted in _US_TEXT_ROWS:
        for plain_char, shifted_char in zip(plain, shifted, strict=True):
            code = KEYCODES[plain_char]
            keymap[plain_char] = (code, False)
            keymap[shifted_char] = (code, True)
    return keymap


TEXT_KEYMAP = _build_text_keymap()


def text_is_typeable(text: str) -> bool:
    return all(char in TEXT_KEYMAP for char in text)


def text_char_events(char: str) -> list[KeyEvent]:
    """The events that type one US-layout character."""
    try:
        code, shifted = TEXT_KEYMAP[char]
    except KeyError as exc:
        raise ValueError(f"No key mapped for character {char!r}") from exc
    if shifted:
        return [(_SHIFT_KEYCODE, 1), (code, 1), (code, 0), (_SHIFT_KEYCODE, 0)]
    return [(code, 1), (code, 0)]


_EV_SYN = 0
_EV_KEY = 1
_SYN_REPORT = 0
_BUS_VIRTUAL = 0x06
# ioctl request numbers from <linux/uinput.h>.
_UI_DEV_CREATE = 0x5501
_UI_DEV_DESTROY = 0x5502
_UI_DEV_SETUP = 0x405C5503
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565
_INPUT_EVENT = struct.Struct("llHHi")
_UINPUT_SETUP = struct.Struct("HHHH80sI")


class UinputKeyboard:
    """A virtual keyboard created through /dev/uinput.

    The device is created on first use and lives until close(). The kernel
    removes it when the process exits."""

    def __init__(
        self,
        path: str = UINPUT_DEVICE_PATH,
        sleeper: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._path = path
        self._sleep = sleeper or time.sleep
        self._clock = clock or time.monotonic
        self._fd: int | None = None
        self._ready_at = 0.0

    def open(self) -> None:
        if self._fd is not None:
            return
        fd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
            for code in sorted(set(KEYCODES.values())):
                fcntl.ioctl(fd, _UI_SET_KEYBIT, code)
            name = UINPUT_DEVICE_NAME.encode("ascii")
            fcntl.ioctl(fd, _UI_DEV_SETUP, _UINPUT_SETUP.pack(_BUS_VIRTUAL, 0x4B53, 0x4F4B, 1, name, 0))
            fcntl.ioctl(fd, _UI_DEV_CREATE)
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        self._ready_at = self._clock() + UINPUT_SETTLE_DELAY_S

    def emit(self, events: Sequence[KeyEvent], delay_ms: int = 0) -> None:
        self.open()
        remaining = self._ready_at - self._clock()
        if remaining > 0:
            self._sleep(remaining)
        try:
            for index, (code, pressed) in enumerate(events):
                if index and delay_ms > 0:
                    self._sleep(delay_ms / 1000)
                os.write(self._fd, _INPUT_EVENT.pack(0, 0, _EV_KEY, code, pressed))
                os.write(self._fd, _INPUT_EVENT.pack(0, 0, _EV_SYN, _SYN_REPORT, 0))
        except OSError:
            # The device is unusable (for example removed); recreate it on the
            # next call instead of failing forever.
            self.close()
            raise

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.ioctl(fd, _UI_DEV_DESTROY)
        except OSError:
            pass
        os.close(fd)


def numlock_is_on(led_root: str = "/sys/class/leds") -> bool | None:
    readable = False
    try:
        brightness_paths = sorted(Path(led_root).glob("*numlock*/brightness"))
    except OSError:
        return None
    for brightness_path in brightness_paths:
        try:
            value = brightness_path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        readable = True
        if value == "1":
            return True
    return False if readable else None


class UinputBackend:
    def __init__(
        self,
        device: object | None = None,
        clipboard_reader: ClipboardReader | None = None,
        clipboard_writer: ClipboardWriter | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._device = device or UinputKeyboard()
        self._clipboard_reader = clipboard_reader
        self._clipboard_writer = clipboard_writer
        self._sleep = sleeper or time.sleep

    def prepare(self) -> None:
        """Create the virtual keyboard ahead of the first key press."""
        self._device.open()

    def close(self) -> None:
        self._device.close()

    def press_key(self, key: PositionedKey) -> None:
        self._press(key.label)

    def press_key_with_modifiers(self, key: PositionedKey, modifiers: Sequence[str]) -> None:
        self._press(key.label, modifiers)

    def _press(self, label: str, modifiers: Sequence[str] = ()) -> None:
        self._device.emit(key_events(label, modifiers), delay_ms=key_event_delay_ms(label, modifiers))

    def _type_keys(self, text: str) -> None:
        # Characters with no US-layout key are skipped, like other typing tools do.
        for char in text:
            if char not in TEXT_KEYMAP:
                continue
            self._device.emit(text_char_events(char))
            self._sleep(TEXT_CHAR_DELAY_MS / 1000)

    def type_text(self, text: str) -> None:
        if text_is_typeable(text):
            self._type_keys(text)
            return
        previous = self._clipboard_reader() if self._clipboard_reader is not None else None
        writer_ok = self._clipboard_writer is not None and self._clipboard_writer(text)
        if not writer_ok:
            self._type_keys(text)
            return
        # Wait for the focused app to process the new clipboard offer before
        # sending Ctrl+V; without this, the paste arrives before the Wayland
        # clipboard handshake completes and is silently empty (~60ms races,
        # live-verified on GNOME).
        self._sleep(CLIPBOARD_SETTLE_DELAY_S)
        try:
            self._press("v", ("Ctrl",))
        finally:
            self._restore_clipboard(previous)

    def _restore_clipboard(self, previous: str | None) -> None:
        # Runs on the worker thread, so queued backend actions wait until the
        # restore lands — a follow-up type_text cannot race the old content.
        if previous is None:
            return
        if self._clipboard_writer is None:
            return
        self._sleep(CLIPBOARD_RESTORE_DELAY_S)
        self._clipboard_writer(previous)

    def type_unicode_text(self, text: str) -> None:
        for char in text:
            self._press("u", ("Ctrl", "Shift"))
            for digit in f"{ord(char):x}":
                self._press(digit)
            self._press("Enter")

    def ensure_numlock_on(self) -> None:
        if numlock_is_on() is not False:
            return
        try:
            self._press("NumLock")
        except OSError:
            pass


_STOP = object()


class BackendWorkerQueue:
    def __init__(self, backend: object | None = None, error_handler: ErrorHandler | None = None) -> None:
        self._backend = backend or UinputBackend()
        self._error_handler = error_handler
        self._tasks: queue.Queue[tuple[str, tuple[object, ...]] | object] = queue.Queue()
        self._lock = threading.Lock()
        self._closed = False
        self._worker = threading.Thread(target=self._run, name="keystone-backend-worker", daemon=True)
        self._worker.start()

    def press_key(self, key: PositionedKey) -> None:
        self._enqueue("press_key", key)

    def press_key_with_modifiers(self, key: PositionedKey, modifiers: Sequence[str]) -> None:
        self._enqueue("press_key_with_modifiers", key, tuple(modifiers))

    def type_text(self, text: str) -> None:
        self._enqueue("type_text", text)

    def type_unicode_text(self, text: str) -> None:
        self._enqueue("type_unicode_text", text)

    def ensure_numlock_on(self) -> None:
        self._enqueue("ensure_numlock_on")

    def prepare(self) -> None:
        self._enqueue("prepare")

    def wait_idle(self) -> None:
        self._tasks.join()

    def shutdown(self, timeout: float = 1.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._tasks.put(_STOP)
        self._worker.join(timeout)

    def _enqueue(self, method: str, *args: object) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("backend worker is shut down")
            self._tasks.put((method, args))

    def _run(self) -> None:
        while True:
            task = self._tasks.get()
            try:
                if task is _STOP:
                    close = getattr(self._backend, "close", None)
                    if close is not None:
                        close()
                    return
                method, args = task
                getattr(self._backend, method)(*args)
            except Exception as exc:
                self._report_error(exc)
            finally:
                self._tasks.task_done()

    def _report_error(self, exc: Exception) -> None:
        if self._error_handler is None:
            return
        try:
            self._error_handler(exc)
        except Exception:
            pass

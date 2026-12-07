# SPDX-FileCopyrightText: 2026 keystoneosk
# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import glob
import os
import select
import struct
import threading
import time

import pytest

import keystone_osk.backend as backend_module
from keystone_osk.backend import (
    KEY_EVENT_DELAY_MS,
    TEXT_KEYMAP,
    BackendWorkerQueue,
    UinputBackend,
    UinputKeyboard,
    key_event_delay_ms,
    key_events,
    keycode_for,
    text_char_events,
    text_is_typeable,
)
from keystone_osk.geometry import PositionedKey, Rect

# ---------------------------------------------------------------------------
# ClipboardWriter type alias used by injection tests
# ---------------------------------------------------------------------------
ClipboardWriter = object  # written by injected callable returning bool


def key(label: str) -> PositionedKey:
    return PositionedKey(label.lower(), label, Rect(0, 0, 1, 1))


def test_persistent_keyboard_window_uses_backend_worker_queue(app, tmp_path, monkeypatch) -> None:
    from PySide6.QtCore import QSize

    from keystone_osk.app import KeyboardWindow

    monkeypatch.setenv("KEYSTONE_OSK_STATE_FILE", str(tmp_path / "window-state.json"))
    window = KeyboardWindow(startup_size=QSize(620, 260), persist_window_state=True)
    try:
        assert isinstance(window.backend, BackendWorkerQueue)
    finally:
        window._shutdown_backend()


def test_backend_worker_queue_runs_events_in_order() -> None:
    calls: list[tuple[str, str, tuple[str, ...]]] = []

    class Backend:
        def press_key(self, value: PositionedKey) -> None:
            calls.append(("press", value.label, ()))

        def press_key_with_modifiers(self, value: PositionedKey, modifiers: tuple[str, ...]) -> None:
            calls.append(("modified", value.label, modifiers))

        def type_text(self, text: str) -> None:
            calls.append(("text", text, ()))

        def type_unicode_text(self, text: str) -> None:
            calls.append(("unicode", text, ()))

    worker = BackendWorkerQueue(Backend())
    try:
        worker.press_key(key("a"))
        worker.press_key_with_modifiers(key("Delete"), ("Ctrl", "Alt"))
        worker.type_text("hello")
        worker.type_unicode_text("😀")
        worker.wait_idle()
    finally:
        worker.shutdown()

    assert calls == [
        ("press", "a", ()),
        ("modified", "Delete", ("Ctrl", "Alt")),
        ("text", "hello", ()),
        ("unicode", "😀", ()),
    ]


def test_backend_worker_queue_does_not_parallelize_events() -> None:
    first_started = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []

    class Backend:
        def press_key(self, value: PositionedKey) -> None:
            first_started.set()
            release_first.wait(1)
            calls.append(value.label)

        def type_text(self, text: str) -> None:
            calls.append(text)

    worker = BackendWorkerQueue(Backend())
    try:
        worker.press_key(key("a"))
        assert first_started.wait(1)
        worker.type_text("after")
        assert calls == []
        release_first.set()
        worker.wait_idle()
    finally:
        worker.shutdown()

    assert calls == ["a", "after"]


def test_backend_worker_queue_reports_failures_and_keeps_running() -> None:
    errors: list[str] = []
    calls: list[str] = []

    class Backend:
        def press_key(self, value: PositionedKey) -> None:
            raise RuntimeError(f"failed {value.label}")

        def type_text(self, text: str) -> None:
            calls.append(text)

    worker = BackendWorkerQueue(Backend(), error_handler=lambda exc: errors.append(str(exc)))
    try:
        worker.press_key(key("a"))
        worker.type_text("still-runs")
        worker.wait_idle()
    finally:
        worker.shutdown()

    assert errors == ["failed a"]
    assert calls == ["still-runs"]


def test_backend_worker_queue_rejects_events_after_shutdown() -> None:
    worker = BackendWorkerQueue()
    worker.shutdown()

    with pytest.raises(RuntimeError, match="shut down"):
        worker.press_key(key("a"))


class FakeDevice:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[list[tuple[int, int]], int]] = []
        self.opened = 0
        self.closed = 0
        self.fail = fail

    def open(self) -> None:
        self.opened += 1

    def close(self) -> None:
        self.closed += 1

    def emit(self, events, delay_ms: int = 0) -> None:
        self.calls.append((list(events), delay_ms))
        if self.fail:
            raise OSError("uinput write failed")


CTRL_V = ([(29, 1), (47, 1), (47, 0), (29, 0)], KEY_EVENT_DELAY_MS)


def typed(text: str) -> list[tuple[list[tuple[int, int]], int]]:
    return [(text_char_events(char), 0) for char in text]


def test_ctrl_alt_delete_uses_delete_keycode_and_slow_delay() -> None:
    assert key_events("Delete", modifiers=("Ctrl", "Alt")) == [
        (29, 1),
        (56, 1),
        (111, 1),
        (111, 0),
        (56, 0),
        (29, 0),
    ]
    assert key_event_delay_ms("Delete", ("Ctrl", "Alt")) == 40
    assert key_event_delay_ms("Delete") == KEY_EVENT_DELAY_MS
    assert key_event_delay_ms("a", ("Ctrl",)) == KEY_EVENT_DELAY_MS

def test_key_events_can_address_keypad_keycodes() -> None:
    assert key_events("KP7") == [(71, 1), (71, 0)]
    assert key_events("KPSlash") == [(98, 1), (98, 0)]
    assert key_events("KPEnter") == [(96, 1), (96, 0)]

def test_key_events_can_address_numlock() -> None:
    assert key_events("NumLock") == [(69, 1), (69, 0)]

def test_text_keymap_covers_every_printable_ascii_character() -> None:
    printable = {chr(code) for code in range(32, 127)}
    assert printable | {"\n", "\t"} == set(TEXT_KEYMAP)

def test_text_char_events_use_shift_only_for_shifted_characters() -> None:
    assert text_char_events("a") == [(30, 1), (30, 0)]
    assert text_char_events("A") == [(42, 1), (30, 1), (30, 0), (42, 0)]
    assert text_char_events("@") == [(42, 1), (3, 1), (3, 0), (42, 0)]
    assert text_char_events("*") == [(42, 1), (9, 1), (9, 0), (42, 0)]
    assert text_char_events("+") == [(42, 1), (13, 1), (13, 0), (42, 0)]
    assert text_char_events("\\") == [(43, 1), (43, 0)]
    assert text_char_events("|") == [(42, 1), (43, 1), (43, 0), (42, 0)]
    assert text_char_events(" ") == [(57, 1), (57, 0)]
    assert text_char_events("\n") == [(28, 1), (28, 0)]
    with pytest.raises(ValueError):
        text_char_events("é")

def test_text_is_typeable_only_for_us_layout_characters() -> None:
    assert text_is_typeable("you@example.com ~|\n")
    assert not text_is_typeable("héllo")
    assert not text_is_typeable("😀")

def test_numlock_is_on_reads_led_brightness(tmp_path) -> None:
    led = tmp_path / "input3::numlock"
    led.mkdir()
    brightness = led / "brightness"

    brightness.write_text("1", encoding="utf-8")
    assert backend_module.numlock_is_on(str(tmp_path)) is True

    brightness.write_text("0", encoding="utf-8")
    assert backend_module.numlock_is_on(str(tmp_path)) is False

def test_numlock_is_on_returns_none_without_readable_led(tmp_path) -> None:
    assert backend_module.numlock_is_on(str(tmp_path)) is None

def test_uinput_backend_presses_keys_through_the_device() -> None:
    device = FakeDevice()
    backend = UinputBackend(device=device)

    backend.press_key(key("a"))
    backend.press_key_with_modifiers(key("Delete"), ("Ctrl", "Alt"))

    assert device.calls == [
        ([(30, 1), (30, 0)], KEY_EVENT_DELAY_MS),
        ([(29, 1), (56, 1), (111, 1), (111, 0), (56, 0), (29, 0)], 40),
    ]

def test_uinput_backend_prepare_and_close_reach_the_device() -> None:
    device = FakeDevice()
    backend = UinputBackend(device=device)

    backend.prepare()
    backend.close()

    assert (device.opened, device.closed, device.calls) == (1, 1, [])

def test_uinput_backend_ensures_numlock_on_when_led_is_off(monkeypatch) -> None:
    device = FakeDevice()
    monkeypatch.setattr(backend_module, "numlock_is_on", lambda: False)

    UinputBackend(device=device).ensure_numlock_on()

    assert device.calls == [([(69, 1), (69, 0)], KEY_EVENT_DELAY_MS)]

def test_uinput_backend_does_not_toggle_when_numlock_is_on_or_unknown(monkeypatch) -> None:
    device = FakeDevice()
    backend = UinputBackend(device=device)

    monkeypatch.setattr(backend_module, "numlock_is_on", lambda: True)
    backend.ensure_numlock_on()
    monkeypatch.setattr(backend_module, "numlock_is_on", lambda: None)
    backend.ensure_numlock_on()

    assert device.calls == []

def test_uinput_backend_ensure_numlock_on_is_graceful_when_toggle_fails(monkeypatch) -> None:
    monkeypatch.setattr(backend_module, "numlock_is_on", lambda: False)

    UinputBackend(device=FakeDevice(fail=True)).ensure_numlock_on()

def test_backend_worker_queue_forwards_ensure_numlock_on() -> None:
    calls: list[str] = []

    class Backend:
        def ensure_numlock_on(self) -> None:
            calls.append("ensure")

    worker = BackendWorkerQueue(Backend())
    try:
        worker.ensure_numlock_on()
        worker.wait_idle()
    finally:
        worker.shutdown()

    assert calls == ["ensure"]

def test_backend_worker_queue_prepares_then_closes_backend_on_shutdown() -> None:
    calls: list[str] = []

    class Backend:
        def prepare(self) -> None:
            calls.append("prepare")

        def close(self) -> None:
            calls.append("close")

    worker = BackendWorkerQueue(Backend())
    worker.prepare()
    worker.wait_idle()
    worker.shutdown()

    assert calls == ["prepare", "close"]

def test_uinput_backend_types_ascii_text_as_key_events_without_clipboard() -> None:
    device = FakeDevice()
    clipboard_reader_calls = []
    sleeps: list[float] = []

    def clipboard_reader():
        clipboard_reader_calls.append(True)
        return None

    backend = UinputBackend(device=device, clipboard_reader=clipboard_reader, sleeper=sleeps.append)

    backend.type_text("you@Example.com")

    assert device.calls == typed("you@Example.com")
    assert sleeps == [backend_module.TEXT_CHAR_DELAY_MS / 1000] * len("you@Example.com")
    assert clipboard_reader_calls == [], "clipboard must not be read for ASCII text"

def test_uinput_backend_types_unicode_text_via_injected_writer() -> None:
    # Writer is called with the text; settle sleep and Ctrl+V follow.
    device = FakeDevice()
    writer_calls: list[str] = []

    def writer(text: str) -> bool:
        writer_calls.append(text)
        return True

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: None,
        clipboard_writer=writer,
        sleeper=lambda _delay: None,
    )

    backend.type_text("😀")

    assert writer_calls == ["😀"]
    assert device.calls == [CTRL_V]


def test_uinput_backend_types_only_mapped_characters_when_writer_returns_false() -> None:
    device = FakeDevice()

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: None,
        clipboard_writer=lambda text: False,
        sleeper=lambda _delay: None,
    )

    backend.type_text("😀")

    assert device.calls == []


def test_uinput_backend_types_only_mapped_characters_when_writer_is_none() -> None:
    device = FakeDevice()

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: None,
        clipboard_writer=None,
        sleeper=lambda _delay: None,
    )

    backend.type_text("héllo")

    assert device.calls == typed("hllo")


def test_uinput_backend_settles_clipboard_before_paste_keystroke() -> None:
    # Settle sleep must fire after the writer is called but before Ctrl+V.
    events: list[tuple] = []

    def writer(text: str) -> bool:
        events.append(("write", text))
        return True

    class Device(FakeDevice):
        def emit(self, key_events_, delay_ms: int = 0) -> None:
            events.append(("emit", list(key_events_)))

    def sleeper(delay):
        events.append(("sleep", delay))

    backend = UinputBackend(
        device=Device(),
        clipboard_reader=lambda: "previous-content",
        clipboard_writer=writer,
        sleeper=sleeper,
    )

    backend.type_text("héllo")

    write_idx = next(i for i, e in enumerate(events) if e[0] == "write")
    ctrl_v_idx = next(i for i, e in enumerate(events) if e == ("emit", CTRL_V[0]))
    settle_idx = next(
        i for i, e in enumerate(events) if e == ("sleep", backend_module.CLIPBOARD_SETTLE_DELAY_S)
    )
    assert write_idx < settle_idx < ctrl_v_idx, (
        f"settle sleep must be between writer call and Ctrl+V, got events: {events}"
    )


def test_uinput_backend_restores_previous_clipboard_after_paste() -> None:
    device = FakeDevice()
    writer_calls: list[str] = []
    sleeps: list[float] = []

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: "previous-content",
        clipboard_writer=lambda text: writer_calls.append(text) or True,
        sleeper=sleeps.append,
    )

    backend.type_text("héllo")

    assert writer_calls == ["héllo", "previous-content"]
    assert device.calls == [CTRL_V]
    assert sleeps == [backend_module.CLIPBOARD_SETTLE_DELAY_S, backend_module.CLIPBOARD_RESTORE_DELAY_S]


def test_uinput_backend_restores_clipboard_even_when_paste_fails() -> None:
    device = FakeDevice(fail=True)
    writer_calls: list[str] = []

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: "previous-content",
        clipboard_writer=lambda text: writer_calls.append(text) or True,
        sleeper=lambda _delay: None,
    )

    with pytest.raises(OSError):
        backend.type_text("héllo")

    assert writer_calls == ["héllo", "previous-content"]
    assert device.calls == [CTRL_V]


def test_uinput_backend_skips_restore_when_clipboard_was_unreadable() -> None:
    device = FakeDevice()
    writer_calls: list[str] = []

    def sleeper(delay):
        # The settle sleep (CLIPBOARD_SETTLE_DELAY_S) is expected before Ctrl+V.
        # The restore sleep (CLIPBOARD_RESTORE_DELAY_S) must NOT fire when there
        # is nothing to restore.
        if delay == backend_module.CLIPBOARD_RESTORE_DELAY_S:
            pytest.fail("must not sleep for restore when there is nothing to restore")

    backend = UinputBackend(
        device=device,
        clipboard_reader=lambda: None,
        clipboard_writer=lambda text: writer_calls.append(text) or True,
        sleeper=sleeper,
    )

    backend.type_text("héllo")

    assert writer_calls == ["héllo"]
    assert device.calls == [CTRL_V]


def test_uinput_backend_reader_none_means_no_restore() -> None:
    # When reader is None, previous is always None — no restore call.
    writer_calls: list[str] = []

    backend = UinputBackend(
        device=FakeDevice(),
        clipboard_reader=None,
        clipboard_writer=lambda text: writer_calls.append(text) or True,
        sleeper=lambda _delay: None,
    )

    backend.type_text("héllo")

    # writer called for the text but NOT for any restore
    assert writer_calls == ["héllo"]

def test_uinput_backend_types_unicode_text_with_linux_unicode_input() -> None:
    device = FakeDevice()

    UinputBackend(device=device).type_unicode_text("🔥")

    assert [events for events, _delay in device.calls] == [
        [(29, 1), (42, 1), (22, 1), (22, 0), (42, 0), (29, 0)],
        [(2, 1), (2, 0)],
        [(33, 1), (33, 0)],
        [(6, 1), (6, 0)],
        [(3, 1), (3, 0)],
        [(6, 1), (6, 0)],
        [(28, 1), (28, 0)],
    ]


class FakeUinputKernel:
    """Records what UinputKeyboard asks of os/fcntl instead of the kernel."""

    def __init__(self, monkeypatch) -> None:
        self.ioctls: list[tuple[int, object]] = []
        self.writes: list[tuple[int, int, int]] = []
        self.opened: list[str] = []
        self.closed: list[int] = []
        self.fail_writes = False
        monkeypatch.setattr(backend_module.os, "open", self._open)
        monkeypatch.setattr(backend_module.os, "write", self._write)
        monkeypatch.setattr(backend_module.os, "close", self.closed.append)
        monkeypatch.setattr(backend_module.fcntl, "ioctl", lambda fd, request, arg=0: self.ioctls.append((request, arg)))

    def _open(self, path, flags):
        self.opened.append(path)
        return 100 + len(self.opened)

    def _write(self, fd, data):
        if self.fail_writes:
            raise OSError("device gone")
        _sec, _usec, event_type, code, value = struct.unpack("llHHi", data)
        self.writes.append((event_type, code, value))
        return len(data)


def test_uinput_keyboard_creates_one_device_with_every_keycode(monkeypatch) -> None:
    kernel = FakeUinputKernel(monkeypatch)
    keyboard = UinputKeyboard(sleeper=lambda _delay: None)

    keyboard.open()
    keyboard.open()

    assert kernel.opened == ["/dev/uinput"]
    requests = [request for request, _arg in kernel.ioctls]
    assert requests[0] == 0x40045564 and kernel.ioctls[0][1] == 1
    key_bits = {arg for request, arg in kernel.ioctls if request == 0x40045565}
    assert key_bits == set(backend_module.KEYCODES.values())
    assert requests[-2:] == [0x405C5503, 0x5501]
    assert b"Keystone virtual keyboard" in kernel.ioctls[-2][1]


def test_uinput_keyboard_writes_each_event_with_a_sync_and_delay(monkeypatch) -> None:
    kernel = FakeUinputKernel(monkeypatch)
    sleeps: list[float] = []
    keyboard = UinputKeyboard(sleeper=sleeps.append, clock=lambda: 0.0)

    keyboard.emit([(29, 1), (47, 1), (47, 0), (29, 0)], delay_ms=12)

    assert kernel.writes == [
        (1, 29, 1), (0, 0, 0),
        (1, 47, 1), (0, 0, 0),
        (1, 47, 0), (0, 0, 0),
        (1, 29, 0), (0, 0, 0),
    ]
    # One settle wait for the new device, then a pause between the four events.
    assert sleeps == [backend_module.UINPUT_SETTLE_DELAY_S, 0.012, 0.012, 0.012]


def test_uinput_keyboard_skips_settle_wait_once_device_is_adopted(monkeypatch) -> None:
    FakeUinputKernel(monkeypatch)
    now = [0.0]
    sleeps: list[float] = []
    keyboard = UinputKeyboard(sleeper=sleeps.append, clock=lambda: now[0])

    keyboard.open()
    now[0] = 5.0
    keyboard.emit([(30, 1), (30, 0)])

    assert sleeps == []


def test_uinput_keyboard_recreates_device_after_a_write_failure(monkeypatch) -> None:
    kernel = FakeUinputKernel(monkeypatch)
    keyboard = UinputKeyboard(sleeper=lambda _delay: None)

    kernel.fail_writes = True
    with pytest.raises(OSError):
        keyboard.emit([(30, 1), (30, 0)])
    kernel.fail_writes = False
    keyboard.emit([(30, 1), (30, 0)])

    assert len(kernel.opened) == 2
    assert kernel.closed == [101]
    assert kernel.writes == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]


def test_uinput_keyboard_close_destroys_the_device_once(monkeypatch) -> None:
    kernel = FakeUinputKernel(monkeypatch)
    keyboard = UinputKeyboard(sleeper=lambda _delay: None)

    keyboard.open()
    keyboard.close()
    keyboard.close()

    assert kernel.ioctls[-1][0] == 0x5502
    assert kernel.closed == [101]


@pytest.mark.skipif(not os.access("/dev/uinput", os.W_OK), reason="needs write access to /dev/uinput")
def test_real_uinput_device_delivers_events_to_the_kernel() -> None:
    # Presses only Shift: harmless to whatever window has focus.
    keyboard = UinputKeyboard()
    keyboard.open()
    try:
        sysname = fcntl.ioctl(keyboard._fd, 0x80005500 | (64 << 16) | 44, b"\0" * 64).split(b"\0")[0].decode()
        nodes: list[str] = []
        deadline = time.monotonic() + 3
        while not nodes and time.monotonic() < deadline:
            nodes = glob.glob(f"/sys/devices/virtual/input/{sysname}/event*")
            time.sleep(0.02)
        assert nodes, "kernel did not create an event node"
        node = "/dev/input/" + os.path.basename(nodes[0])
        while not os.access(node, os.R_OK) and time.monotonic() < deadline:
            time.sleep(0.02)
        if not os.access(node, os.R_OK):
            pytest.skip(f"no read access to {node}")
        reader = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
        try:
            keyboard.emit([(42, 1), (42, 0)], delay_ms=1)
            seen: list[tuple[int, int, int]] = []
            while select.select([reader], [], [], 0.3)[0]:
                data = os.read(reader, 24 * 64)
                for offset in range(0, len(data), 24):
                    _sec, _usec, event_type, code, value = struct.unpack("llHHi", data[offset : offset + 24])
                    seen.append((event_type, code, value))
        finally:
            os.close(reader)
    finally:
        keyboard.close()

    assert seen == [(1, 42, 1), (0, 0, 0), (1, 42, 0), (0, 0, 0)]


@pytest.mark.parametrize("label,code", [
    ("KP0", 82), ("KP1", 79), ("KP2", 80), ("KP3", 81), ("KP4", 75),
    ("KP5", 76), ("KP6", 77), ("KP7", 71), ("KP8", 72), ("KP9", 73),
    ("KPDot", 83), ("KPMinus", 74), ("KPPlus", 78), ("KPEnter", 96),
    ("KPSlash", 98), ("KPStar", 55),
])
def test_keycode_for_keypad_names(label, code) -> None:
    assert keycode_for(label) == code

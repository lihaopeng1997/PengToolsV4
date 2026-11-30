# -*- coding: utf-8 -*-
import ctypes
from ctypes import wintypes

from PyQt6.QtCore import QAbstractNativeEventFilter, pyqtSignal, QObject


WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
VK_P = 0x50


def parse_hotkey_spec(spec: str) -> tuple[int, int] | None:
    """Parse 'Alt+Shift+D' / 'Ctrl+Shift+P' into Win32 (modifiers, vk_code)."""
    raw = str(spec or '').strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.replace(' ', '').split('+') if p.strip()]
    if len(parts) < 2:
        return None
    modifiers = 0
    vk_code = 0
    for part in parts:
        low = part.lower()
        if low in ('ctrl', 'control'):
            modifiers |= MOD_CONTROL
        elif low == 'alt':
            modifiers |= MOD_ALT
        elif low == 'shift':
            modifiers |= MOD_SHIFT
        elif len(part) == 1 and part.isalnum():
            vk_code = ord(part.upper())
        else:
            return None
    if not modifiers or not vk_code:
        return None
    return modifiers, vk_code


class _NativeHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback, hotkey_id):
        super().__init__()
        self._callback = callback
        self._hotkey_id = hotkey_id

    def nativeEventFilter(self, event_type, message):
        msg = wintypes.MSG.from_address(int(message))
        if msg.message == WM_HOTKEY and msg.wParam == self._hotkey_id:
            self._callback()
            return True, 0
        return False, 0


class HotkeyService(QObject):
    registration_failed = pyqtSignal()

    def __init__(self, app, callback, hotkey_id=0x5047, spec: str = 'Ctrl+Shift+P'):
        super().__init__()
        self._app = app
        self._callback = callback
        self._hotkey_id = hotkey_id
        self._spec = str(spec if spec is not None else 'Ctrl+Shift+P').strip()
        self._filter = _NativeHotkeyFilter(callback, hotkey_id)
        self._registered = False

    @property
    def spec(self) -> str:
        return self._spec

    def register(self):
        if self._registered:
            return True
        parsed = parse_hotkey_spec(self._spec)
        if parsed is None:
            return False
        modifiers, vk_code = parsed
        self._app.installNativeEventFilter(self._filter)
        self._registered = bool(
            ctypes.windll.user32.RegisterHotKey(
                None, self._hotkey_id, modifiers, vk_code
            )
        )
        if not self._registered:
            self._app.removeNativeEventFilter(self._filter)
            self.registration_failed.emit()
        return self._registered

    def rebind(self, spec: str) -> bool:
        cleaned = str(spec or '').strip()
        if cleaned == self._spec and (self._registered or not cleaned):
            return True
        self.unregister()
        self._spec = cleaned
        if not cleaned:
            return True
        return self.register()

    def unregister(self):
        if not self._registered:
            return
        ctypes.windll.user32.UnregisterHotKey(None, self._hotkey_id)
        self._app.removeNativeEventFilter(self._filter)
        self._registered = False

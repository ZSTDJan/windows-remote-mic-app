"""Native title-bar colors and display-resume recovery for the settings window."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import os
import sys
from typing import Callable, NamedTuple, Optional
from uuid import UUID


_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_WM_SIZE = 0x0005
_WM_POWERBROADCAST = 0x0218
_WM_DPICHANGED = 0x02E0
_PBT_POWERSETTINGCHANGE = 0x8013
_DISPLAY_STATUS = UUID("2b84c20e-ad23-4ddf-93db-05ffbd7efca5").bytes_le
_DISPLAY_SETTLE_MS = 200


class _DisplayGeometry(NamedTuple):
    pixels: tuple[int, int]
    dpi: int
    logical: tuple[int, int]
    scale: float
    content: tuple[float, float]

    def size_mismatch(self) -> bool:
        # Qt rounds native dimensions to whole logical pixels before the
        # renderer converts them back. Half a logical pixel grows with DPI.
        tolerance = max(1, math.ceil(self.scale / 2))
        return any(abs(pixel - round(logical * self.scale)) > tolerance
                   for pixel, logical in zip(self.pixels, self.logical))

    def layout_mismatch(self) -> bool:
        return any(abs(content - logical) > 1
                   for content, logical in zip(self.content, self.logical))


def _colorref(color: object) -> int:
    """Convert a QColor-like object to Windows COLORREF (0x00BBGGRR)."""

    red = int(color.red())  # type: ignore[attr-defined]
    green = int(color.green())  # type: ignore[attr-defined]
    blue = int(color.blue())  # type: ignore[attr-defined]
    if not all(0 <= channel <= 255 for channel in (red, green, blue)):
        raise ValueError("color channel outside 0..255")
    return red | (green << 8) | (blue << 16)


def _load_set_window_attribute() -> Callable[..., int]:
    set_attribute = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    set_attribute.argtypes = (
        wintypes.HWND,
        wintypes.DWORD,
        wintypes.LPCVOID,
        wintypes.DWORD,
    )
    set_attribute.restype = ctypes.c_long
    return set_attribute


def apply_settings_window_chrome(
    window: object,
    *,
    platform: Optional[str] = None,
    set_window_attribute: Optional[Callable[..., int]] = None,
) -> bool:
    """Keep the native caption consistent with the QML shell when activated."""

    current_platform = sys.platform if platform is None else platform
    if current_platform != "win32":
        return False

    try:
        hwnd = int(window.winId())  # type: ignore[attr-defined]
        property_value = window.property  # type: ignore[attr-defined]
        colors = (
            (_DWMWA_BORDER_COLOR, property_value("nativeBorderColor")),
            (_DWMWA_CAPTION_COLOR, property_value("nativeCaptionColor")),
            (_DWMWA_TEXT_COLOR, property_value("nativeCaptionTextColor")),
        )
        colorrefs = tuple((attribute, _colorref(color)) for attribute, color in colors)
        setter = set_window_attribute or _load_set_window_attribute()
    except (AttributeError, OSError, TypeError, ValueError):
        return False

    applied = True
    for attribute, colorref in colorrefs:
        value = wintypes.DWORD(colorref)
        try:
            result = setter(
                wintypes.HWND(hwnd),
                wintypes.DWORD(attribute),
                ctypes.byref(value),
                wintypes.DWORD(ctypes.sizeof(value)),
            )
        except (OSError, TypeError, ValueError):
            applied = False
            continue
        applied = applied and result == 0
    return applied


def _load_display_api():
    user = ctypes.WinDLL("user32")
    handle = wintypes.HWND
    rect = ctypes.POINTER(wintypes.RECT)
    for method, arguments, result in (
        (user.RegisterPowerSettingNotification, (handle, ctypes.c_void_p, wintypes.DWORD), handle),
        (user.UnregisterPowerSettingNotification, (handle,), wintypes.BOOL),
        (user.GetClientRect, (handle, rect), wintypes.BOOL),
        (user.GetWindowRect, (handle, rect), wintypes.BOOL),
        (user.GetDpiForWindow, (handle,), wintypes.UINT),
        (user.IsZoomed, (handle,), wintypes.BOOL),
        (user.SendMessageW, (handle, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM), ctypes.c_ssize_t),
    ):
        method.argtypes = arguments
        method.restype = result
    return user


def _display_geometry(user, hwnd, window):
    client = wintypes.RECT()
    if not user.GetClientRect(hwnd, ctypes.byref(client)):
        return None
    pixels = client.right - client.left, client.bottom - client.top
    if not all(0 < size <= 0xffff for size in pixels):
        return None
    content = window.contentItem().size()
    return _DisplayGeometry(pixels, user.GetDpiForWindow(hwnd),
                            (window.width(), window.height()), window.devicePixelRatio(),
                            (content.width(), content.height()))


def _resync_display_geometry(user, hwnd, window, geometry, *, use_native_dpi):
    if not (geometry.size_mismatch() or geometry.layout_mismatch()):
        return

    if use_native_dpi and geometry.dpi and abs(geometry.dpi - round(geometry.scale * 96)) > 1:
        frame = wintypes.RECT()
        if user.GetWindowRect(hwnd, ctypes.byref(frame)):
            # Reapply the actual DPI using the current outer rectangle so Qt
            # updates its screen and scale without moving or resizing the window.
            dpi = geometry.dpi
            user.SendMessageW(hwnd, _WM_DPICHANGED, dpi | (dpi << 16), ctypes.addressof(frame))

    current = _display_geometry(user, hwnd, window)
    if current is None:
        return
    if current.size_mismatch():
        width, height = current.pixels
        user.SendMessageW(hwnd, _WM_SIZE, 2 if user.IsZoomed(hwnd) else 0, width | (height << 16))
        current = _display_geometry(user, hwnd, window)

    if current is not None and current.layout_mismatch():
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtGui import QResizeEvent

        # Qt may already have the right window size while its Quick scene still
        # has the previous layout. A same-size event updates the existing scene.
        size = window.size()
        QCoreApplication.sendEvent(window, QResizeEvent(size, size))
    window.update()


def watch_settings_display(app, window, hwnd):
    """Watch actual Windows monitor power-on events for the live settings window."""
    platform_name = getattr(app, "platformName", None)
    if sys.platform != "win32" or not hwnd or not callable(platform_name) or platform_name() != "windows":
        return None

    from PySide6.QtCore import QAbstractNativeEventFilter, QTimer, Qt
    from PySide6.QtGui import QWindow

    try:
        user = _load_display_api()
    except (AttributeError, OSError):
        return None
    use_native_dpi = not any(os.environ.get(key) for key in (
        "QT_ENABLE_HIGHDPI_SCALING", "QT_SCALE_FACTOR", "QT_SCREEN_SCALE_FACTORS",
        "QT_SCALE_FACTOR_ROUNDING_POLICY",
    ))

    class DisplayRecovery(QAbstractNativeEventFilter):
        def __init__(self):
            super().__init__()
            self.power_off = False
            self.pending = False
            self.previous = None
            self.attempts = 0
            self.timer = QTimer(window)
            self.timer.setSingleShot(True)
            self.timer.setTimerType(Qt.TimerType.PreciseTimer)
            self.timer.setInterval(_DISPLAY_SETTLE_MS)
            self.timer.timeout.connect(self.check)
            self.registration = None

        def start(self):
            app.installNativeEventFilter(self)
            guid = ctypes.create_string_buffer(_DISPLAY_STATUS)
            self.registration = user.RegisterPowerSettingNotification(hwnd, guid, 0)
            if not self.registration:
                app.removeNativeEventFilter(self)
                self.timer.deleteLater()
                return False
            window.visibilityChanged.connect(self.schedule)
            return True

        def nativeEventFilter(self, event_type, message):
            if event_type == b"windows_generic_MSG":
                msg = wintypes.MSG.from_address(int(message))
                if (msg.hWnd == hwnd and msg.message == _WM_POWERBROADCAST
                        and msg.wParam == _PBT_POWERSETTINGCHANGE and msg.lParam):
                    header = ctypes.string_at(msg.lParam, 20)
                    if header[:16] == _DISPLAY_STATUS and int.from_bytes(header[16:], "little") == 4:
                        state = ctypes.c_uint32.from_address(msg.lParam + 20).value
                        if state == 0:
                            self.power_off = True
                            self.pending = False
                            self.timer.stop()
                        elif state == 1 and self.power_off:
                            self.power_off = False
                            self.pending = True
                            self.previous = None
                            self.attempts = 0
                            self.schedule()
            return False, 0

        def schedule(self, *_):
            if self.pending and window.visibility() in (QWindow.Windowed, QWindow.Maximized):
                self.timer.start()

        def check(self):
            if not self.pending or window.visibility() not in (QWindow.Windowed, QWindow.Maximized):
                return
            if int(window.winId()) != hwnd:
                self.pending = False
                return
            current = _display_geometry(user, hwnd, window)
            if current is None or not (current.size_mismatch() or current.layout_mismatch()):
                self.pending = False
                return
            self.attempts += 1
            if current != self.previous and self.attempts < 3:
                self.previous = current
                self.schedule()
                return
            self.pending = False
            if current == self.previous:
                _resync_display_geometry(user, hwnd, window, current, use_native_dpi=use_native_dpi)

        def close(self):
            self.timer.stop()
            window.visibilityChanged.disconnect(self.schedule)
            app.removeNativeEventFilter(self)
            user.UnregisterPowerSettingNotification(self.registration)
            self.timer.deleteLater()

    recovery = DisplayRecovery()
    return recovery if recovery.start() else None

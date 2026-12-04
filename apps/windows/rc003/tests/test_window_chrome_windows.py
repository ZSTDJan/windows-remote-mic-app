"""Tests for native Windows title-bar colors and display recovery."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import unittest
from unittest import mock

from ovb_rc003 import window_chrome_windows


class _Color:
    def __init__(self, red: int, green: int, blue: int) -> None:
        self._channels = red, green, blue

    def red(self) -> int:
        return self._channels[0]

    def green(self) -> int:
        return self._channels[1]

    def blue(self) -> int:
        return self._channels[2]


class _Window:
    def __init__(self) -> None:
        self._properties = {
            "nativeBorderColor": _Color(216, 216, 216),
            "nativeCaptionColor": _Color(229, 229, 229),
            "nativeCaptionTextColor": _Color(23, 25, 29),
        }

    def winId(self) -> int:
        return 4321

    def property(self, name: str) -> object:
        return self._properties[name]


class WindowChromeWindowsTests(unittest.TestCase):
    def test_non_windows_is_a_noop(self) -> None:
        self.assertFalse(
            window_chrome_windows.apply_settings_window_chrome(
                _Window(),
                platform="linux",
            )
        )

    def test_applies_border_caption_and_text_colors(self) -> None:
        calls: list[tuple[int, int, int]] = []

        def set_attribute(hwnd, attribute, value, size) -> int:
            calls.append(
                (
                    int(hwnd.value),
                    int(attribute.value),
                    ctypes.cast(value, ctypes.POINTER(ctypes.c_uint32)).contents.value,
                )
            )
            self.assertEqual(int(size.value), ctypes.sizeof(ctypes.c_uint32))
            return 0

        self.assertTrue(
            window_chrome_windows.apply_settings_window_chrome(
                _Window(),
                platform="win32",
                set_window_attribute=set_attribute,
            )
        )
        self.assertEqual(
            calls,
            [
                (4321, 34, 0x00D8D8D8),
                (4321, 35, 0x00E5E5E5),
                (4321, 36, 0x001D1917),
            ],
        )

    def test_missing_qml_properties_fails_without_touching_dwm(self) -> None:
        class MissingProperties:
            def winId(self) -> int:
                return 4321

        touched = False

        def set_attribute(*_args) -> int:
            nonlocal touched
            touched = True
            return 0

        self.assertFalse(
            window_chrome_windows.apply_settings_window_chrome(
                MissingProperties(),
                platform="win32",
                set_window_attribute=set_attribute,
            )
        )
        self.assertFalse(touched)


class DisplayRecoveryTests(unittest.TestCase):
    def test_normal_fractional_rounding_requires_no_recovery(self) -> None:
        window = mock.Mock()
        user = mock.Mock()
        native = window_chrome_windows._DisplayGeometry(
            (1074, 823), 144, (716, 549), 1.5, (716, 549)
        )
        window_chrome_windows._resync_display_geometry(
            user, 4321, window, native, use_native_dpi=True
        )
        self.assertFalse(user.mock_calls)
        window.update.assert_not_called()

    def test_rounding_tolerance_grows_with_display_scale(self) -> None:
        normal = window_chrome_windows._DisplayGeometry(
            (2642, 1962), 384, (661, 491), 4.0, (661, 491)
        )
        self.assertFalse(normal.size_mismatch())
        self.assertTrue(normal._replace(pixels=(2640, 1960)).size_mismatch())

    def test_stale_native_dpi_and_size_are_restored_using_the_current_rectangle(self) -> None:
        stale = window_chrome_windows._DisplayGeometry(
            (1080, 840), 144, (720, 560), 1.0, (720, 560)
        )
        restored = window_chrome_windows._DisplayGeometry(
            (1080, 840), 144, (720, 560), 1.5, (720, 560)
        )
        user = mock.Mock()
        window = mock.Mock()
        sent = []

        def get_frame(_hwnd, output):
            output._obj.left, output._obj.top = 10, 20
            output._obj.right, output._obj.bottom = 1110, 910
            return True

        def send(_hwnd, message, wparam, lparam):
            data = lparam
            if message == 0x02e0:
                rect = wintypes.RECT.from_address(lparam)
                data = rect.left, rect.top, rect.right, rect.bottom
            sent.append((message, wparam, data))

        user.GetWindowRect.side_effect = get_frame
        user.SendMessageW.side_effect = send
        user.IsZoomed.return_value = True
        with mock.patch.object(window_chrome_windows, "_display_geometry", side_effect=(stale, restored)):
            window_chrome_windows._resync_display_geometry(
                user, 4321, window, stale, use_native_dpi=True
            )
        self.assertEqual(sent, [
            (0x02e0, 144 | (144 << 16), (10, 20, 1110, 910)),
            (0x0005, 2, 1080 | (840 << 16)),
        ])
        window.update.assert_called_once_with()

    def test_matching_native_size_can_have_stale_qml_layout(self) -> None:
        native = window_chrome_windows._DisplayGeometry(
            (1080, 840), 144, (1080, 840), 1.0, (720, 560)
        )
        self.assertFalse(native.size_mismatch())
        self.assertTrue(native.layout_mismatch())


if __name__ == "__main__":
    unittest.main()

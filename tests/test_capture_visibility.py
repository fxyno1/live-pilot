"""Tests for keeping Live Pilot visible in user screenshots/recordings while
temporarily excluding registered overlay windows during Live Pilot's own capture_screen().
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import sys
import unittest
from unittest import mock

import numpy as np
from PIL import ImageGrab

from live_pilot import screen_agent as sa


class TestTemporaryOverlayExclusion(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_hwnds = set(sa._OVERLAY_CAPTURE_HWNDS)
        self._orig_depth = sa._OVERLAY_EXCLUDE_DEPTH
        sa._OVERLAY_CAPTURE_HWNDS.clear()
        sa._OVERLAY_EXCLUDE_DEPTH = 0

    def tearDown(self) -> None:
        sa._OVERLAY_CAPTURE_HWNDS.clear()
        sa._OVERLAY_CAPTURE_HWNDS.update(self._orig_hwnds)
        sa._OVERLAY_EXCLUDE_DEPTH = self._orig_depth

    def test_nested_exclusion_and_restore_on_exception(self) -> None:
        calls = []

        def fake_set(hwnd: int, affinity: int) -> bool:
            calls.append((hwnd, affinity))
            return True

        with (
            mock.patch.object(sa, "_set_hwnd_display_affinity", side_effect=fake_set),
            mock.patch.object(sa, "_dwm_flush") as mock_flush,
            mock.patch.object(sa, "os") as mock_os,
            mock.patch.object(sa, "_user32") as mock_u32,
        ):
            mock_os.name = "nt"
            mock_u32.IsWindow.return_value = 1

            self.assertTrue(sa.register_overlay_hwnd(12345))
            self.assertEqual(calls, [(12345, sa._WDA_NONE)])
            self.assertIn(12345, sa.list_registered_overlay_hwnds())

            calls.clear()
            with self.assertRaises(RuntimeError):
                with sa.temporarily_exclude_overlays():
                    self.assertEqual(calls, [(12345, sa._WDA_EXCLUDEFROMCAPTURE)])
                    self.assertEqual(mock_flush.call_count, 1)
                    with sa.temporarily_exclude_overlays():
                        # Nested enter must not re-toggle or re-flush
                        self.assertEqual(calls, [(12345, sa._WDA_EXCLUDEFROMCAPTURE)])
                        self.assertEqual(mock_flush.call_count, 1)
                    # Nested exit must keep excluded until outer exit
                    self.assertEqual(calls, [(12345, sa._WDA_EXCLUDEFROMCAPTURE)])
                    raise RuntimeError("boom")

            self.assertEqual(calls, [(12345, sa._WDA_EXCLUDEFROMCAPTURE), (12345, sa._WDA_NONE)])
            self.assertEqual(sa._OVERLAY_EXCLUDE_DEPTH, 0)

            sa.unregister_overlay_hwnd(12345)
            self.assertNotIn(12345, sa.list_registered_overlay_hwnds())

    @unittest.skipUnless(sys.platform == "win32" and os.environ.get("LIVE_PILOT_NO_GUI_TESTS") != "1", "Win32 GUI only")
    def test_real_win32_overlay_visible_externally_and_excluded_internally(self) -> None:
        import tkinter as tk

        sa.enable_dpi_awareness()
        root = tk.Tk()
        try:
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.geometry("220x140+360+360")
            tk.Frame(root, bg="#ff00ff").pack(fill="both", expand=True)
            root.update()
            hwnd = int(ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id())

            self.assertTrue(sa.register_overlay_hwnd(hwnd, default_visible=True))
            sa._dwm_flush()

            def pink_ratio(img) -> float:
                crop = np.asarray(img.crop((360, 360, 580, 500)).convert("RGB"))
                m = (crop[:, :, 0] > 200) & (crop[:, :, 1] < 80) & (crop[:, :, 2] > 200)
                return float(m.mean())

            ext_before = pink_ratio(ImageGrab.grab(all_screens=False))
            internal_frame = sa.capture_screen(eager_vlm=False)
            internal_ratio = pink_ratio(internal_frame.image)
            sa._dwm_flush()
            ext_after = pink_ratio(ImageGrab.grab(all_screens=False))

            self.assertGreater(ext_before, 0.9, f"Expected overlay visible to external grab, got {ext_before}")
            self.assertLess(internal_ratio, 0.05, f"Expected overlay excluded from capture_screen(), got {internal_ratio}")
            self.assertGreater(ext_after, 0.9, f"Expected overlay visible again after capture_screen(), got {ext_after}")
        finally:
            try:
                sa.unregister_overlay_hwnd(hwnd)
            except Exception:
                pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()

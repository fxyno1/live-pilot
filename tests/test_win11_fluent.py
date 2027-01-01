"""Unit and rendering tests for Windows 11 Fluent UI theme, caption cards, and overlay integration."""

from __future__ import annotations

import unittest

from PIL import Image, ImageDraw, ImageFont

from live_pilot.win11_fluent import (
    _wrap_text_pixels,
    build_fluent_theme,
    render_fluent_caption_rgba,
    render_rounded_button_image,
    render_rounded_surface_image,
)


class TestWin11FluentThemeAndCaption(unittest.TestCase):
    def test_light_and_dark_themes_have_required_tokens(self) -> None:
        lt = build_fluent_theme(mode="light")
        dk = build_fluent_theme(mode="dark")
        self.assertFalse(lt.dark)
        self.assertTrue(dk.dark)
        self.assertNotEqual(lt.surface, dk.surface)
        self.assertNotEqual(lt.text_primary, dk.text_primary)
        for st in ("idle", "thinking", "success", "waiting", "failed", "stopped"):
            self.assertIn(st, lt.state_colors)
            self.assertIn(st, dk.state_colors)
            self.assertEqual(len(lt.state_badge_bg[st]), 4)
            self.assertEqual(lt.state_badge_bg[st][3], 255)
            self.assertEqual(dk.state_badge_bg[st][3], 255)

    def test_caption_renderer_single_and_multiline(self) -> None:
        for mode in ("light", "dark"):
            th = build_fluent_theme(mode=mode)
            img1 = render_fluent_caption_rgba("已切换到卫星图。", state="success", theme=th, dpi_scale=1.25)
            self.assertIsNotNone(img1)
            assert img1 is not None
            self.assertEqual(img1.mode, "RGBA")
            self.assertGreater(img1.width, 120)
            self.assertGreater(img1.height, 40)

            long_txt = (
                "已提交成功：Issue #16798 已创建，页面跳转到 ruanyf/weekly 的 Issue 详情页，"
                "标题和正文 Markdown（项目介绍、主要特点、实测演示、相关链接）均已正常渲染。"
            )
            img2 = render_fluent_caption_rgba(long_txt, state="success", theme=th, dpi_scale=1.25, max_width_logical=460)
            self.assertIsNotNone(img2)
            assert img2 is not None
            self.assertGreater(img2.height, img1.height)
            self.assertLessEqual(img2.width, int(460 * 1.25) + 80)

        self.assertIsNone(render_fluent_caption_rgba("   ", state="idle"))

    def test_pixel_wrapper_respects_max_lines_and_ellipsis(self) -> None:
        img = Image.new("RGBA", (16, 16))
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default()
        long_text = "这是一段非常长的中文和English混合测试文案" * 10
        lines = _wrap_text_pixels(draw, long_text, font, max_width=140, max_lines=3)
        self.assertLessEqual(len(lines), 3)
        self.assertTrue(lines[-1].endswith("…"))

    def test_get_self_hwnds_includes_aa_caption_window(self) -> None:
        from types import SimpleNamespace
        from live_pilot.skydive_overlay_app import SkydiveOverlayApp

        app = object.__new__(SkydiveOverlayApp)
        app.bar_hwnd = 101
        app.overlay_hwnd = 102
        app._aa_cursor_win = SimpleNamespace(hwnd=103)
        app._aa_caption_win = SimpleNamespace(hwnd=104)
        app._annotations = []
        app._popup_hwnds = set()

        hwnds = app._get_self_hwnds()
        self.assertEqual(hwnds, [101, 102, 103, 104])

    def test_settings_dialog_win11_collects_and_preserves_fields(self) -> None:
        import os
        import sys
        import tkinter as tk
        from live_pilot.cloud_brain import BrainSettings
        from live_pilot.settings_dialog import SettingsDialog

        if sys.platform != "win32" or os.environ.get("LIVE_PILOT_NO_GUI_TESTS") == "1":
            self.skipTest("Win32 GUI only")
        root = tk.Tk()
        root.withdraw()
        try:
            cur = BrainSettings(
                provider="cloud",
                api_base="https://api.deepseek.com",
                api_key="sk-keep-me",
                cloud_model="deepseek-flash",
                vision_enabled=True,
                restore_anchor=True,
                thinking_mode="disabled",
                auto_observe_after_action=True,
                asr_backend="hybrid",
            )
            dlg = SettingsDialog(root, cur, on_save=lambda _s: None)
            self.assertEqual(dlg._active_preset_id, "deepseek")
            dlg._select_thinking("low")
            collected = dlg._collect_settings()
            self.assertEqual(collected.api_key, "sk-keep-me")
            self.assertEqual(collected.asr_backend, "hybrid")
            self.assertEqual(collected.thinking_mode, "low")
            self.assertTrue(collected.restore_anchor)
            self.assertTrue(collected.auto_observe_after_action)
            dlg.win.destroy()
        finally:
            root.destroy()

    def test_rounded_button_and_surface_renderers(self) -> None:
        btn_img = render_rounded_button_image(
            text="保存并应用",
            bg_hex="#0067C0",
            fg_hex="#FFFFFF",
            parent_bg_hex="#F3F3F5",
            radius=6,
            padx=16,
            pady=7,
            bold=True,
        )
        self.assertEqual(btn_img.mode, "RGB")
        self.assertGreater(btn_img.width, 60)
        self.assertGreater(btn_img.height, 24)
        # Corner pixel should match parent_bg (#F3F3F5) within LANCZOS AA tolerance, NOT button fill #0067C0
        c0 = btn_img.getpixel((0, 0))
        self.assertTrue(all(abs(a - b) <= 4 for a, b in zip(c0, (243, 243, 245))), f"unexpected corner {c0}")

        surf_img = render_rounded_surface_image(
            240, 34,
            bg_hex="#FFFFFF",
            parent_bg_hex="#F3F3F5",
            border_hex="#DCDCE2",
            accent_bottom_hex="#0067C0",
            radius=6,
        )
        self.assertEqual(surf_img.size, (240, 34))
        s0 = surf_img.getpixel((0, 0))
        self.assertTrue(all(abs(a - b) <= 4 for a, b in zip(s0, (243, 243, 245))), f"unexpected surface corner {s0}")


if __name__ == "__main__":
    unittest.main()

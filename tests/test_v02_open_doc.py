"""Unit and regression tests for Live Pilot v0.2 (open_document, UIA background executor, Pilot pointer)."""

from __future__ import annotations

import ast
import io
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from live_pilot.paths import ROOT as REPO_ROOT
from live_pilot.assistant_local import Action, Cancelled, Gate, LocalModel, direct_action, validate_plan
from live_pilot.assistant_windows import BackgroundWindowActions, Target
from live_pilot.doc_actions import (
    ExplorerItem,
    normalize_spoken_filename,
    parse_choice_index,
    read_document_safe,
    resolve_explorer_target,
    validate_safe_path,
)
from live_pilot.explorer_uia import ExplorerSnapshot


def make_minimal_docx(path: Path, paragraphs: list[str], table_rows: list[list[str]] | None = None) -> None:
    """Create a valid minimal OOXML .docx archive using pure stdlib."""
    def _esc(s: str) -> str:
        return (
            s.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    parts = []
    for p in paragraphs:
        parts.append(f"<w:p><w:r><w:t>{_esc(p)}</w:t></w:r></w:p>")
    if table_rows:
        rows_xml = []
        for row in table_rows:
            cells_xml = "".join(
                f"<w:tc><w:p><w:r><w:t>{_esc(cell)}</w:t></w:r></w:p></w:tc>"
                for cell in row
            )
            rows_xml.append(f"<w:tr>{cells_xml}</w:tr>")
        parts.append(f"<w:tbl>{''.join(rows_xml)}</w:tbl>")

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(parts)}<w:sectPr/></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", rels.encode("utf-8"))
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))


class DocParsingTests(unittest.TestCase):
    def test_spoken_extension_normalization(self):
        self.assertEqual(normalize_spoken_filename("项目说明点提艾克斯提"), "项目说明.txt")
        self.assertEqual(normalize_spoken_filename("「项目说明 点 提艾克斯提」"), "项目说明.txt")
        self.assertEqual(normalize_spoken_filename("会议纪要点迪欧西艾克斯"), "会议纪要.docx")
        self.assertEqual(normalize_spoken_filename("笔记点马可当"), "笔记.md")
        self.assertEqual(normalize_spoken_filename("项目说明 . txt"), "项目说明.txt")
        self.assertEqual(parse_choice_index("第一个"), 1)
        self.assertEqual(parse_choice_index("选2"), 2)
        self.assertEqual(parse_choice_index("打开第3个"), 3)
        self.assertIsNone(parse_choice_index("打开1.txt"))

    def test_all_seven_phrasings_and_fast_path(self):
        m = LocalModel()
        tok = threading.Event()
        cases = {
            "打开文档": Action("open_selected", ""),
            "打开这个文档": Action("open_selected", ""),
            "打开项目说明点提艾克斯提": Action("open_document", "项目说明.txt"),
            "打开项目说明.txt": Action("open_document", "项目说明.txt"),
            "打开项目说明文档": Action("open_document", "项目说明文档"),
            "双击项目说明": Action("open_document", "项目说明"),
            "点击文档": Action("click", "文档"),
            "进入文档文件夹": Action("open_folder", "文档"),
            "打开文档文件夹": Action("open_folder", "文档"),
            "选中项目说明.txt": Action("click_item", "项目说明.txt"),
            "第一个": Action("select_choice", "1"),
            "选2": Action("select_choice", "2"),
        }
        for phrase, expected in cases.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(direct_action(phrase), expected)
                self.assertEqual(m.plan(phrase, tok), [expected])
        self.assertIsNone(m.proc)

    def test_validate_plan_v02_constraints(self):
        self.assertEqual(validate_plan({"steps": [{"op": "open_selected", "value": ""}]}), [Action("open_selected", "")])
        for bad in (
            {"op": "open_document", "value": ""},
            {"op": "open_folder", "value": "   "},
            {"op": "select_choice", "value": "0"},
            {"op": "select_choice", "value": "10"},
            {"op": "select_choice", "value": "第一"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_plan({"steps": [bad]})


class SafeResolutionAndReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lp_v02_unit_"))
        self.root = self.tmp / "auth"
        self.outside = self.tmp / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.token_txt = secrets.token_hex(8)
        self.token_docx = secrets.token_hex(8)
        self.p_txt = self.root / "项目说明.txt"
        self.p_docx = self.root / "项目说明.docx"
        self.p_gbk = self.root / "中文GBK.txt"
        self.p_dir = self.root / "文档"
        self.p_sub = self.p_dir / "子说明.txt"
        self.p_bat = self.root / "bad.bat"
        self.p_lnk = self.root / "escape.lnk"
        self.p_pdf = self.root / "spec.pdf"
        self.p_out = self.outside / "secret.txt"

        self.p_txt.write_text(f"TXT正文-{self.token_txt}\n第二行", encoding="utf-8")
        make_minimal_docx(self.p_docx, [f"DOCX正文-{self.token_docx}"], [["栏A", "值B"]])
        self.p_gbk.write_bytes("老编码中文内容".encode("gb18030"))
        self.p_dir.mkdir()
        self.p_sub.write_text("子目录内容", encoding="utf-8")
        self.p_bat.write_text("@echo off\r\necho nope\r\n", encoding="utf-8")
        self.p_lnk.write_bytes(b"fake-lnk")
        self.p_pdf.write_bytes(b"%PDF-1.4")
        self.p_out.write_text("OUTSIDE_SECRET", encoding="utf-8")

        self.items = (
            ExplorerItem("项目说明.txt", str(self.p_txt), False, ext=".txt"),
            ExplorerItem("项目说明.docx", str(self.p_docx), False, ext=".docx"),
            ExplorerItem("中文GBK.txt", str(self.p_gbk), False, ext=".txt"),
            ExplorerItem("文档", str(self.p_dir), True),
            ExplorerItem("bad.bat", str(self.p_bat), False, ext=".bat"),
            ExplorerItem("escape.lnk", str(self.p_lnk), False, is_link=True, ext=".lnk"),
            ExplorerItem("spec.pdf", str(self.p_pdf), False, ext=".pdf"),
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ambiguity_never_guesses_first(self):
        for q in ("项目说明", "项目说明文档", "双击说明"):
            res = resolve_explorer_target(q if q != "双击说明" else "项目说明", self.items, (), str(self.root), mode="open_document")
            self.assertEqual(res.status, "ambiguous", f"query={q}")
            self.assertEqual({c.name for c in res.choices}, {"项目说明.docx", "项目说明.txt"})
        # Exact extension disambiguates unambiguously
        res_txt = resolve_explorer_target("项目说明点提艾克斯提", self.items, (), str(self.root), mode="open_document")
        self.assertEqual(res_txt.status, "matched")
        self.assertEqual(res_txt.item.name, "项目说明.txt")
        # Explicit nonexistent extension must NOT fall back to another extension
        res_miss = resolve_explorer_target("项目说明.md", self.items, (), str(self.root), mode="open_document")
        self.assertEqual(res_miss.status, "not_found")

    def test_open_selected_and_folder_distinction(self):
        r0 = resolve_explorer_target("", self.items, (), str(self.root), mode="open_selected")
        self.assertEqual(r0.status, "no_selection")
        r1 = resolve_explorer_target("", self.items, (self.items[0],), str(self.root), mode="open_selected")
        self.assertEqual(r1.status, "matched")
        self.assertEqual(r1.item.name, "项目说明.txt")
        r2 = resolve_explorer_target("", self.items, (self.items[0], self.items[1]), str(self.root), mode="open_selected")
        self.assertEqual(r2.status, "ambiguous")
        rf = resolve_explorer_target("文档", self.items, (), str(self.root), mode="open_folder")
        self.assertEqual(rf.status, "matched")
        self.assertTrue(rf.item.is_folder)
        rc = resolve_explorer_target("文档", self.items, (), str(self.root), mode="click_item")
        self.assertEqual(rc.status, "matched")
        self.assertEqual(rc.item.name, "文档")

    def test_security_blocks_traversal_unc_exec_shortcut_junction(self):
        for bad_q in ("..\\outside\\secret.txt", "C:\\Windows\\notepad.exe", "\\\\srv\\share\\a.txt", "bad.bat", "escape.lnk"):
            res = resolve_explorer_target(bad_q, self.items, (), str(self.root), mode="open_document")
            self.assertEqual(res.status, "blocked", f"should block {bad_q}, got {res}")

        ok, _, _ = validate_safe_path(str(self.p_out), str(self.root))
        self.assertFalse(ok)
        ok_rel, _, _ = validate_safe_path("项目说明.txt", str(self.root))
        self.assertFalse(ok_rel)
        ok_unc, _, _ = validate_safe_path("\\\\localhost\\c$\\a.txt", str(self.root))
        self.assertFalse(ok_unc)
        ok_dotdot, _, _ = validate_safe_path(str(self.root / ".." / "outside" / "secret.txt"), str(self.root))
        self.assertFalse(ok_dotdot)
        ok_exe, _, _ = validate_safe_path(str(self.p_bat), str(self.root))
        self.assertFalse(ok_exe)
        ok_lnk, _, _ = validate_safe_path(str(self.p_lnk), str(self.root))
        self.assertFalse(ok_lnk)

        if sys.platform == "win32":
            junction = self.root / "j_escape"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(self.outside)],
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0 and junction.exists():
                ok_j, _, _ = validate_safe_path(str(junction / "secret.txt"), str(self.root))
                self.assertFalse(ok_j)
                # Remove junction cleanly without deleting target contents
                subprocess.run(["cmd", "/c", "rmdir", str(junction)], capture_output=True)

    def test_safe_reader_txt_gbk_docx_and_rejects_bad_docx(self):
        d_txt = read_document_safe(str(self.p_txt), str(self.root))
        self.assertIn(self.token_txt, d_txt.text)
        self.assertEqual(d_txt.viewer_mode, "assistant_internal")

        d_gbk = read_document_safe(str(self.p_gbk), str(self.root))
        self.assertEqual(d_gbk.text, "老编码中文内容")
        self.assertEqual(d_gbk.encoding_used, "gb18030")

        d_docx = read_document_safe(str(self.p_docx), str(self.root))
        self.assertIn(self.token_docx, d_docx.text)
        self.assertIn("栏A | 值B", d_docx.text)

        bad_docx = self.root / "corrupt.docx"
        with zipfile.ZipFile(bad_docx, "w") as zf:
            zf.writestr("not_word.xml", b"<x/>")
        with self.assertRaisesRegex(ValueError, "document.xml"):
            read_document_safe(str(bad_docx), str(self.root))

        with self.assertRaisesRegex(ValueError, "暂不支持"):
            read_document_safe(str(self.p_pdf), str(self.root))


class BackgroundExecutorTests(unittest.TestCase):
    def _make_actor(self, *, uia, on_doc=None, on_ptr=None, auth_root="", is_running=True):
        target = Target(hwnd=12345, pid=999, title="TestDir", cls="CabinetWClass")
        grounder = Mock()
        grounder.ocr = Mock()
        gate = Gate()
        listener = Mock()
        listener.is_running = is_running
        ask = Mock()
        return BackgroundWindowActions(
            target, grounder, gate, listener, ask, uia,
            auth_root=auth_root,
            on_pointer=on_ptr,
            on_document_opened=on_doc,
        ), gate

    def test_background_executor_source_never_calls_sendinput_or_setforeground(self):
        src = (REPO_ROOT / "live_pilot/assistant_windows.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BackgroundWindowActions")
        forbidden = {"SendInput", "SetCursorPos", "SetForegroundWindow", "send", "bring"}
        for node in ast.walk(cls_node):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, forbidden)
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, forbidden)

    def test_unsupported_actions_fail_explicitly_without_fallback(self):
        uia = Mock()
        uia.inspect_explorer.return_value = ExplorerSnapshot(ok=False, is_explorer=False)
        uia.invoke_control.return_value = {"ok": False, "error": "uia_control_not_found"}
        uia.scroll.return_value = {"ok": False, "error": "uia_scroll_unsupported"}
        uia.set_value.return_value = {"ok": False, "error": "uia_value_target_not_found"}
        actor, gate = self._make_actor(uia=uia)
        actor.guard_window_alive = Mock()

        for act in (
            Action("key", "回车"),
            Action("icon", "设置"),
            Action("open_document", "a.txt"),
            Action("click", "不存在"),
            Action("scroll", "下"),
            Action("type", "你好"),
        ):
            with self.subTest(action=act):
                with self.assertRaises((ValueError, RuntimeError)):
                    actor.perform(act, gate.change())

    def test_viewer_failure_never_reports_success_and_pdf_skips_select(self):
        tmp = Path(tempfile.mkdtemp(prefix="lp_v02_exec_"))
        try:
            txt = tmp / "doc.txt"
            txt.write_text("HELLO", encoding="utf-8")
            pdf = tmp / "doc.pdf"
            pdf.write_bytes(b"%PDF")
            uia = Mock()
            uia.select_item.return_value = {"ok": True, "selected": True}
            states = []
            actor, gate = self._make_actor(
                uia=uia,
                auth_root=str(tmp),
                on_doc=lambda _d: False,
                on_ptr=lambda st, *_a: states.append(st),
            )
            actor.guard_window_alive = Mock()

            with self.assertRaisesRegex(RuntimeError, "未能确认文档已显示"):
                actor.open_resolved_item(ExplorerItem("doc.txt", str(txt), False, ext=".txt"), gate.change())
            self.assertEqual(states[-1], "failed")

            uia.select_item.reset_mock()
            with self.assertRaisesRegex(ValueError, "暂不支持"):
                actor.open_resolved_item(ExplorerItem("doc.pdf", str(pdf), False, ext=".pdf"), gate.change())
            uia.select_item.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_double_esc_freeze_blocks_execution(self):
        uia = Mock()
        actor, gate = self._make_actor(uia=uia)
        actor.guard_window_alive = Mock()
        tok = gate.change()
        gate.change(freeze=True)
        with self.assertRaises(Cancelled):
            actor.perform(Action("open_document", "a.txt"), tok)
        uia.inspect_explorer.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows")
    def test_preview_panel_and_user_yield(self):
        import tkinter as tk
        from live_pilot import assistant_windows as win
        from live_pilot.pilot_pointer import PilotPreviewPanel

        # Preview panel renders notice and pointer states cleanly
        root = tk.Tk()
        root.withdraw()
        try:
            panel = PilotPreviewPanel(root)
            panel.pack()
            panel.set_notice("目标窗口已最小化", "waiting")
            panel.set_frame(None, (0, 0), notice="无画面")
            panel.set_pointer((50, 60), bbox_client=(10, 40, 120, 80), state="success", label="已打开")
            root.update_idletasks()
        finally:
            root.destroy()

        # User mouse button held inside target window forces yield
        uia = Mock()
        actor, _ = self._make_actor(uia=uia)
        with patch.object(win.u, "IsWindow", return_value=1), \
             patch.object(win, "get_window_pid", return_value=999), \
             patch.object(win, "field", return_value="CabinetWClass"), \
             patch.object(win.u, "GetAsyncKeyState", return_value=0x8000), \
             patch.object(win.u, "GetCursorPos", return_value=1), \
             patch.object(win.u, "WindowFromPoint", return_value=555), \
             patch.object(win.u, "GetAncestor", return_value=12345):
            with self.assertRaisesRegex(RuntimeError, "让出控制"):
                actor.guard_window_alive()


if __name__ == "__main__":
    unittest.main()

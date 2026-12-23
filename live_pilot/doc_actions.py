"""
Safe document resolution, spoken-extension normalization, ambiguity handling, and
non-activating read-only TXT / DOCX reader for Live Pilot v0.2.

Security invariants:
- Strictly confined to the currently authorized directory (`auth_root`).
- Rejects path traversal (`..`), absolute escapes, UNC paths, symlinks/junctions/reparse points.
- Rejects shortcuts (`.lnk`, `.url`, `.scf`, `.pif`) and executables/scripts.
- NEVER guesses the first item when multiple matches exist (returns structured choices).
- NEVER treats file contents or OCR text as commands.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

READABLE_TEXT_EXTS = {".txt", ".md", ".log", ".csv", ".json"}
READABLE_DOCX_EXTS = {".docx"}
READABLE_EXTS = READABLE_TEXT_EXTS | READABLE_DOCX_EXTS

BLOCKED_SHORTCUT_EXTS = {".lnk", ".url", ".scf", ".pif"}
BLOCKED_EXEC_EXTS = {
    ".exe", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".msi", ".msp", ".scr", ".com", ".reg", ".hta", ".dll",
    ".cpl", ".py", ".pyw", ".jar", ".sh",
}

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_MAX_TEXT_BYTES = 2 * 1024 * 1024       # 2 MiB
_MAX_DOCX_ZIP_BYTES = 10 * 1024 * 1024  # 10 MiB archive
_MAX_DOCX_XML_BYTES = 8 * 1024 * 1024   # 8 MiB uncompressed document.xml
_MAX_DOCX_ENTRIES = 256
_MAX_DISPLAY_CHARS = 120_000

_SPOKEN_EXT_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:点|dot|\.)\s*(?:提\s*艾\s*克\s*斯\s*提|t\s*x\s*t|文本|text)\s*$", re.I), ".txt"),
    (re.compile(r"(?:点|dot|\.)\s*(?:迪\s*欧\s*西\s*艾\s*克\s*斯|d\s*o\s*c\s*x|word\s*文档)\s*$", re.I), ".docx"),
    (re.compile(r"(?:点|dot|\.)\s*(?:d\s*o\s*c|迪\s*欧\s*西)\s*$", re.I), ".doc"),
    (re.compile(r"(?:点|dot|\.)\s*(?:m\s*d|马\s*可\s*当|markdown)\s*$", re.I), ".md"),
    (re.compile(r"(?:点|dot|\.)\s*(?:p\s*d\s*f|皮\s*迪\s*艾\s*夫)\s*$", re.I), ".pdf"),
)

_CHOICE_NUM_MAP = {
    "1": 1, "一": 1, "第一": 1, "第一个": 1, "头一个": 1, "选1": 1, "选一": 1, "打开1": 1, "打开第一个": 1,
    "2": 2, "二": 2, "两": 2, "第二": 2, "第二个": 2, "选2": 2, "选二": 2, "打开2": 2, "打开第二个": 2,
    "3": 3, "三": 3, "第三": 3, "第三个": 3, "选3": 3, "选三": 3, "打开3": 3, "打开第三个": 3,
    "4": 4, "四": 4, "第四": 4, "第四个": 4, "选4": 4, "选四": 4,
    "5": 5, "五": 5, "第五": 5, "第五个": 5, "选5": 5, "选五": 5,
    "6": 6, "六": 6, "第六": 6, "第六个": 6, "选6": 6, "选六": 6,
    "7": 7, "七": 7, "第七": 7, "第七个": 7,
    "8": 8, "八": 8, "第八": 8, "第八个": 8,
    "9": 9, "九": 9, "第九": 9, "第九个": 9,
}


def normalize_spoken_filename(raw: str) -> str:
    """Normalize spoken Chinese/English file extensions like '项目说明点提艾克斯提' -> '项目说明.txt'."""
    s = (raw or "").strip().strip("「」『』《》\"'“”‘’。！!，,？?")
    s = re.sub(r"^(?:这个|那个|这份|那份|名为|叫做|叫)\s*", "", s)
    for pat, ext in _SPOKEN_EXT_RULES:
        if pat.search(s):
            s = pat.sub(ext, s).strip()
            break
    # Collapse spaces around literal dot before common extension
    s = re.sub(r"\s*\.\s*([a-zA-Z0-9]{1,8})$", r".\1", s)
    return s.strip()


def parse_choice_index(raw: str) -> Optional[int]:
    """Parse '1', '第一个', '选2', '打开第3个' into 1-based choice index."""
    s = re.sub(r"\s+", "", (raw or "").strip("。！!，,？?"))
    if s in _CHOICE_NUM_MAP:
        return _CHOICE_NUM_MAP[s]
    m = re.fullmatch(r"(?:选|选择|打开)?第?([1-9])(?:个|项|份)?", s)
    if m:
        return int(m.group(1))
    return None


@dataclass(frozen=True)
class ExplorerItem:
    name: str
    path: str
    is_folder: bool
    is_link: bool = False
    ext: str = ""
    size_bytes: int = 0
    bbox_client: Optional[Tuple[int, int, int, int]] = None  # (x0, y0, x1, y1) inside client area
    bbox_screen: Optional[Tuple[int, int, int, int]] = None  # physical desktop rect
    selected: bool = False

    @property
    def effective_ext(self) -> str:
        if self.ext:
            return self.ext.lower()
        return Path(self.name).suffix.lower() if not self.is_folder else ""

    @property
    def stem(self) -> str:
        if self.is_folder:
            return self.name
        return Path(self.name).stem

    @property
    def display_label(self) -> str:
        return f"[文件夹] {self.name}" if self.is_folder else self.name


@dataclass(frozen=True)
class Resolution:
    status: str  # "matched" | "ambiguous" | "not_found" | "blocked" | "no_selection"
    item: Optional[ExplorerItem] = None
    choices: Tuple[ExplorerItem, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class DocumentContent:
    name: str
    path: str
    ext: str
    size_bytes: int
    sha256_prefix: str
    text: str
    truncated: bool = False
    viewer_mode: str = "assistant_internal"  # always explicit vs "external_app"
    encoding_used: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = int(getattr(st, "st_file_attributes", 0))
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return True
    return False


def validate_safe_path(
    candidate_path: str,
    auth_root: str,
    *,
    expect_folder: Optional[bool] = None,
    allow_non_readable_ext: bool = False,
) -> Tuple[bool, str, Optional[Path]]:
    """
    Strictly validate that `candidate_path` resides directly inside `auth_root` with no
    traversal, UNC escape, symlink/junction, shortcut, or executable extension.
    """
    if not candidate_path or not auth_root:
        return False, "缺少授权目录或目标路径", None
    if candidate_path.startswith("\\\\") or auth_root.startswith("\\\\"):
        return False, "已拒绝 UNC 网络路径", None
    if "\x00" in candidate_path:
        return False, "路径包含非法字符", None

    # Block raw traversal segments before resolving
    norm_raw = candidate_path.replace("/", "\\")
    if "..\\" in norm_raw or norm_raw.endswith("\\..") or norm_raw == "..":
        return False, "已拒绝越界路径（包含 ..）", None

    try:
        root = Path(auth_root).resolve(strict=True)
    except OSError:
        return False, "授权目录不可访问", None
    if not root.is_dir():
        return False, "授权路径不是文件夹", None

    raw_p = Path(candidate_path)
    if not raw_p.is_absolute():
        return False, "拒绝相对路径（需使用资源管理器真实项目路径）", None

    if _is_reparse_or_symlink(raw_p):
        return False, "已拒绝符号链接或目录联接", None

    try:
        resolved = raw_p.resolve(strict=True)
    except OSError:
        return False, "目标文件不存在或无法访问", None

    try:
        resolved.relative_to(root)
    except ValueError:
        return False, "已拒绝越出当前授权目录的路径", None

    if _is_reparse_or_symlink(resolved):
        return False, "已拒绝符号链接或目录联接", None

    # Check every intermediate component between root and resolved
    cur = resolved
    while cur != root:
        if _is_reparse_or_symlink(cur):
            return False, "已拒绝经过符号链接或联接的路径", None
        if cur.parent == cur:
            return False, "路径超出授权目录", None
        cur = cur.parent

    if expect_folder is True and not resolved.is_dir():
        return False, "目标不是文件夹", None
    if expect_folder is False and not resolved.is_file():
        return False, "目标不是普通文件", None

    if resolved.is_file():
        ext = resolved.suffix.lower()
        if ext in BLOCKED_SHORTCUT_EXTS:
            return False, f"已拒绝快捷方式文件（{ext}）", None
        if ext in BLOCKED_EXEC_EXTS:
            return False, f"已拒绝可执行或脚本文件（{ext}）", None
        if not allow_non_readable_ext and ext not in READABLE_EXTS:
            return False, f"助手内只读查看器暂不支持打开 {ext or '无扩展名'} 文件（可在确认后用系统默认应用打开）", None

    return True, "", resolved


def _item_safety_check(item: ExplorerItem, auth_root: str, *, allow_folder: bool) -> Tuple[bool, str]:
    if item.is_link:
        return False, f"已拒绝快捷方式：{item.name}"
    ext = item.effective_ext
    if not item.is_folder:
        if ext in BLOCKED_SHORTCUT_EXTS:
            return False, f"已拒绝快捷方式文件（{ext}）：{item.name}"
        if ext in BLOCKED_EXEC_EXTS:
            return False, f"已拒绝可执行或脚本文件（{ext}）：{item.name}"
    if item.is_folder and not allow_folder:
        return False, f"「{item.name}」是文件夹，不是文档"
    ok, reason, _ = validate_safe_path(
        item.path,
        auth_root,
        expect_folder=True if item.is_folder else False,
        allow_non_readable_ext=True,
    )
    return ok, reason


def resolve_explorer_target(
    query: str,
    items: Sequence[ExplorerItem],
    selected_items: Sequence[ExplorerItem],
    auth_root: str,
    *,
    mode: str = "open_document",  # "open_document" | "open_selected" | "open_folder" | "click_item"
) -> Resolution:
    """
    Resolve a user command against real Explorer items with strict ambiguity & security guards.
    Never guesses the first item when multiple candidates match!
    """
    q_clean = normalize_spoken_filename(query)

    # Reject explicit path traversal or drive/UNC path requests right away
    if q_clean and (
        ".." in q_clean
        or ":\\" in q_clean
        or ":/" in q_clean
        or q_clean.startswith("\\\\")
        or "/" in q_clean
        or "\\" in q_clean
    ):
        # Allow if it literally matches an authorized absolute path inside auth_root? No, fail closed on raw path text!
        return Resolution("blocked", reason=f"已拒绝越界或外部路径指令：{q_clean}")

    if mode == "open_selected":
        if not selected_items:
            return Resolution("no_selection", reason="当前文件夹里没有选中任何文档。请先选中一个文件，或说出文件名")
        if len(selected_items) > 1:
            ordered = tuple(sorted(selected_items, key=lambda x: (x.is_folder, x.name.casefold())))
            return Resolution("ambiguous", choices=ordered, reason="选中了多个项目，请点选或说出编号")
        it = selected_items[0]
        ok, err = _item_safety_check(it, auth_root, allow_folder=True)
        if not ok:
            return Resolution("blocked", item=it, reason=err)
        return Resolution("matched", item=it)

    if not q_clean:
        return Resolution("not_found", reason="未指定要操作的文件或文件夹名称")

    q_cf = q_clean.casefold()
    q_has_ext = bool(re.search(r"\.[a-z0-9]{1,8}$", q_cf))

    if mode == "open_folder":
        folders = [it for it in items if it.is_folder and it.name.casefold() == q_cf]
        if not folders:
            folders = [it for it in items if it.is_folder and q_cf in it.name.casefold()]
        if not folders:
            return Resolution("not_found", reason=f"当前目录中未找到文件夹「{q_clean}」")
        if len(folders) > 1:
            return Resolution("ambiguous", choices=tuple(sorted(folders, key=lambda x: x.name.casefold())), reason="找到多个同名文件夹，请选编号")
        it = folders[0]
        ok, err = _item_safety_check(it, auth_root, allow_folder=True)
        return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)

    allow_folder = (mode == "click_item")
    pool = list(items)

    # 1. Exact full filename match (e.g. "项目说明.txt" or folder "文档")
    exact_full = [it for it in pool if it.name.casefold() == q_cf]
    if exact_full:
        # Distinguish "打开文档" when a folder named "文档" exists vs a file named "文档"
        if mode == "open_document":
            files_only = [it for it in exact_full if not it.is_folder]
            folders_only = [it for it in exact_full if it.is_folder]
            if files_only:
                exact_full = files_only
            elif folders_only:
                it = folders_only[0]
                ok, err = _item_safety_check(it, auth_root, allow_folder=True)
                return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)
        if len(exact_full) > 1:
            ordered = tuple(sorted(exact_full, key=lambda x: (x.is_folder, x.name.casefold())))
            return Resolution("ambiguous", choices=ordered, reason="存在多个同名项目，请点选或说出编号")
        it = exact_full[0]
        ok, err = _item_safety_check(it, auth_root, allow_folder=allow_folder or it.is_folder)
        return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)

    # If user explicitly gave an extension (e.g. "项目说明.txt"), DO NOT silently match ".docx"!
    if q_has_ext:
        return Resolution("not_found", reason=f"当前目录中未找到「{q_clean}」")

    # 2. Stem match (e.g. "项目说明" matches both "项目说明.txt" and "项目说明.docx" -> AMBIGUOUS!)
    stem_candidates = [q_cf]
    # Also handle spoken "项目说明文档" / "项目说明文件" -> stem "项目说明"
    for suf in ("文档", "文件"):
        if q_cf.endswith(suf) and len(q_cf) > len(suf):
            stem_candidates.append(q_cf[: -len(suf)])

    for stem_q in stem_candidates:
        matches = [it for it in pool if (not it.is_folder or allow_folder) and it.stem.casefold() == stem_q]
        if matches:
            ordered = tuple(sorted(matches, key=lambda x: (x.is_folder, x.name.casefold())))
            if len(ordered) > 1:
                return Resolution(
                    "ambiguous",
                    choices=ordered,
                    reason=f"找到 {len(ordered)} 个名为「{stem_q}」的文件，请点选或说出编号",
                )
            it = ordered[0]
            ok, err = _item_safety_check(it, auth_root, allow_folder=allow_folder)
            return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)

    # 3. Also check if a folder matches the stem when mode == open_document (e.g. "文档")
    if mode == "open_document":
        dir_matches = [it for it in pool if it.is_folder and it.name.casefold() in stem_candidates]
        if len(dir_matches) == 1:
            it = dir_matches[0]
            ok, err = _item_safety_check(it, auth_root, allow_folder=True)
            return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)

    # 4. Unique substring fallback (still NEVER guesses when >= 2 match!)
    sub_matches = []
    for stem_q in stem_candidates:
        if len(stem_q) < 2:
            continue
        sub_matches = [it for it in pool if (not it.is_folder or allow_folder) and stem_q in it.stem.casefold()]
        if sub_matches:
            break
    if sub_matches:
        ordered = tuple(sorted(sub_matches, key=lambda x: (x.is_folder, x.name.casefold())))
        if len(ordered) > 1:
            return Resolution(
                "ambiguous",
                choices=ordered,
                reason=f"匹配到 {len(ordered)} 个相近项目，请点选或说出编号",
            )
        it = ordered[0]
        ok, err = _item_safety_check(it, auth_root, allow_folder=allow_folder)
        return Resolution("matched", item=it) if ok else Resolution("blocked", item=it, reason=err)

    return Resolution("not_found", reason=f"当前目录中未找到「{q_clean}」")


def _decode_text_bytes(raw: bytes) -> Tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def _read_docx_text(path: Path) -> Tuple[str, Dict[str, Any]]:
    """Pure-stdlib DOCX text extractor (paragraphs + tables, zip-bomb guarded)."""
    file_size = path.stat().st_size
    if file_size > _MAX_DOCX_ZIP_BYTES:
        raise ValueError("DOCX 文件超过 10 MB 只读预览上限")

    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_DOCX_ENTRIES:
            raise ValueError("DOCX 压缩包条目过多，已拒绝读取")
        if "word/document.xml" not in zf.namelist():
            raise ValueError("不是有效的 DOCX 文档（缺少 word/document.xml）")
        doc_info = zf.getinfo("word/document.xml")
        if doc_info.file_size > _MAX_DOCX_XML_BYTES:
            raise ValueError("DOCX 正文 XML 过大，已拒绝读取")
        xml_bytes = zf.read("word/document.xml")

    root = ET.fromstring(xml_bytes)
    # Strip namespaces cleanly so WordprocessingML tags match regardless of prefix
    def _tag(el: ET.Element) -> str:
        return el.tag.rsplit("}", 1)[-1]

    blocks: List[str] = []
    body = next((c for c in root if _tag(c) == "body"), root)

    def _extract_para(p_el: ET.Element) -> str:
        parts: List[str] = []
        for node in p_el.iter():
            t = _tag(node)
            if t == "t" and node.text:
                parts.append(node.text)
            elif t == "tab":
                parts.append("\t")
            elif t in ("br", "cr"):
                parts.append("\n")
        return "".join(parts)

    para_count = 0
    table_count = 0
    for child in body:
        ct = _tag(child)
        if ct == "p":
            txt = _extract_para(child)
            blocks.append(txt)
            para_count += 1
        elif ct == "tbl":
            table_count += 1
            for tr in child:
                if _tag(tr) != "tr":
                    continue
                cells: List[str] = []
                for tc in tr:
                    if _tag(tc) != "tc":
                        continue
                    c_lines = [_extract_para(p) for p in tc if _tag(p) == "p"]
                    cells.append(" / ".join(x for x in c_lines if x))
                blocks.append(" | ".join(cells))

    # Preserve intentional empty paragraphs sparingly, strip trailing blank lines
    text = "\n".join(blocks).rstrip("\n")
    return text, {"paragraphs": para_count, "tables": table_count}


def read_document_safe(candidate_path: str, auth_root: str) -> DocumentContent:
    """
    Validate and safely read a TXT/MD/LOG/CSV/JSON or DOCX file inside `auth_root`.
    Raises `ValueError` with a clear Chinese reason if blocked or unsupported.
    """
    ok, reason, resolved = validate_safe_path(candidate_path, auth_root, expect_folder=False, allow_non_readable_ext=False)
    if not ok or resolved is None:
        raise ValueError(reason)

    raw = resolved.read_bytes()
    size_bytes = len(raw)
    sha_prefix = hashlib.sha256(raw).hexdigest()[:12]
    ext = resolved.suffix.lower()
    meta: Dict[str, Any] = {}
    encoding_used = ""

    if ext in READABLE_TEXT_EXTS:
        if size_bytes > _MAX_TEXT_BYTES:
            raise ValueError("文本文件超过 2 MB 只读预览上限")
        text, encoding_used = _decode_text_bytes(raw)
    elif ext in READABLE_DOCX_EXTS:
        text, meta = _read_docx_text(resolved)
        encoding_used = "docx-xml-utf8"
    else:
        raise ValueError(f"暂不支持助手内打开 {ext} 文件")

    truncated = False
    if len(text) > _MAX_DISPLAY_CHARS:
        text = text[:_MAX_DISPLAY_CHARS]
        truncated = True

    return DocumentContent(
        name=resolved.name,
        path=str(resolved),
        ext=ext,
        size_bytes=size_bytes,
        sha256_prefix=sha_prefix,
        text=text,
        truncated=truncated,
        viewer_mode="assistant_internal",
        encoding_used=encoding_used,
        meta=meta,
    )

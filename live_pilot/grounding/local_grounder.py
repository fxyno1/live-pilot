"""
Local Fast Grounding Service for Live Pilot:
- Tier 1: Persistent zero-disk Windows built-in WinRT OCR (Windows.Media.Ocr, zh-Hans-CN) -> ~50 ms/frame,
          works on ANY Windows window including browsers, Electron, Qt, Tk, and pure Canvas!
- Tier 2: Optional local VLM fallback (e.g. Ollama qwen3-vl:4b on RTX 4060) for icon-only / non-text targets.
- Exposes BOTH:
  1. Live Pilot's `GroundingProvider` Python interface (for future native executors)
  2. Loopback-only OpenAI-compatible `POST /v1/chat/completions` HTTP endpoint that plugs directly into
     untouched `icode-dive-sidecar.exe --grounding-url http://127.0.0.1:<port>/v1 --grounding-model local-fast-grounder`.
"""

from __future__ import annotations

import base64
import difflib
import json
import re
import statistics
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from ..backend import GroundingProvider

# Persistent zero-disk PowerShell WinRT OCR worker script (reads 1 JSON line, writes 1 UTF-8 JSON line)
_WINRT_OCR_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
Function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null

$engine = $null
try {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new("zh-Hans-CN"))
} catch { $engine = $null }
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    [Console]::Out.WriteLine('{"ready":false,"error":"no_winrt_ocr_language"}')
    [Console]::Out.Flush()
    exit 1
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if (-not $line) { continue }
    try {
        $req = $line | ConvertFrom-Json
        if ($req.cmd -eq 'quit') { break }
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $bytes = [Convert]::FromBase64String([string]$req.image_b64)
        $mem = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
        $writer = [Windows.Storage.Streams.DataWriter]::new($mem.GetOutputStreamAt(0))
        $writer.WriteBytes($bytes)
        $null = Await ($writer.StoreAsync()) ([UInt32])
        $writer.DetachStream() | Out-Null
        $writer.Dispose()
        $mem.Seek(0)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($mem)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $w = [int]$decoder.PixelWidth
        $h = [int]$decoder.PixelHeight
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $sw.Stop()
        $bmp.Dispose()
        $mem.Dispose()

        $textAngle = 0.0
        $cosA = 1.0
        $sinA = 0.0
        $imgCx = $w / 2.0
        $imgCy = $h / 2.0
        if ($null -ne $res.TextAngle) {
            $textAngle = [double]$res.TextAngle
            if ([math]::Abs($textAngle) -gt 0.05) {
                $rad = $textAngle * [math]::PI / 180.0
                $cosA = [math]::Cos($rad)
                $sinA = [math]::Sin($rad)
            }
        }
        $outLines = New-Object System.Collections.ArrayList
        foreach ($l in @($res.Lines)) {
            $outWords = New-Object System.Collections.ArrayList
            foreach ($wd in @($l.Words)) {
                $r = $wd.BoundingRect
                $wx = [double]$r.X
                $wy = [double]$r.Y
                $ww = [double]$r.Width
                $wh = [double]$r.Height
                if ([math]::Abs($textAngle) -gt 0.05) {
                    # Un-rotate WinRT OCR deskewed coordinates back to true pixel space
                    $dx = ($wx + $ww / 2.0) - $imgCx
                    $dy = ($wy + $wh / 2.0) - $imgCy
                    $wx = ($imgCx + $dx * $cosA - $dy * $sinA) - $ww / 2.0
                    $wy = ($imgCy + $dx * $sinA + $dy * $cosA) - $wh / 2.0
                }
                [void]$outWords.Add([ordered]@{
                    text = [string]$wd.Text
                    x    = [math]::Round($wx, 1)
                    y    = [math]::Round($wy, 1)
                    w    = [math]::Round($ww, 1)
                    h    = [math]::Round($wh, 1)
                })
            }
            [void]$outLines.Add([ordered]@{
                text  = [string]$l.Text
                words = $outWords
            })
        }
        $payload = [ordered]@{
            ok         = $true
            width      = $w
            height     = $h
            text_angle = [math]::Round($textAngle, 3)
            elapsed_ms = [math]::Round($sw.Elapsed.TotalMilliseconds, 2)
            lines      = $outLines
        }
        [Console]::Out.WriteLine(($payload | ConvertTo-Json -Depth 6 -Compress))
        [Console]::Out.Flush()
    } catch {
        $errObj = [ordered]@{ ok = $false; error = $_.Exception.Message }
        [Console]::Out.WriteLine(($errObj | ConvertTo-Json -Compress))
        [Console]::Out.Flush()
    }
}
"""

_QUERY_PROMPT_RE = re.compile(r'Locate the UI target from this voice instruction:\s*("(?:\\.|[^"\\])*")')
_STRIP_PUNCT_RE = re.compile(r'[\s「」『』《》【】\[\]"\'`·•.,，。:：;；!！?？()（）\-_|/\\]+')
_TRAILING_UI_NOUNS = ("按钮", "选项", "菜单项", "菜单", "图标", "链接", "标签", "卡片", "项", "button", "btn", "tab", "link", "item")
_LEADING_VERBS = ("点击选中", "点击", "选中", "选择", "按下", "单击", "双击", "click", "select", "press")


class WinRTOcrWorker:
    """Persistent in-memory Windows.Media.Ocr worker (~50 ms/frame, zero disk writes)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None

    def start(self) -> None:
        with self._lock:
            self._ensure_started_locked()

    def _ensure_started_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._close_locked()
        encoded = base64.b64encode(_WINRT_OCR_PS_SCRIPT.encode("utf-16le")).decode("ascii")
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        if not ready_line:
            err = proc.stderr.read() if proc.stderr else ""
            proc.kill()
            raise RuntimeError(f"WinRT OCR worker failed to start: {err.strip()}")
        ready = json.loads(ready_line)
        if not ready.get("ready"):
            proc.kill()
            raise RuntimeError(f"WinRT OCR engine unavailable: {ready}")
        self._proc = proc

    def recognize(self, image_bytes: bytes) -> Dict[str, Any]:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        req_line = json.dumps({"image_b64": b64}) + "\n"
        with self._lock:
            for attempt in range(2):
                self._ensure_started_locked()
                assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
                try:
                    self._proc.stdin.write(req_line)
                    self._proc.stdin.flush()
                    resp_line = self._proc.stdout.readline()
                    if not resp_line:
                        raise RuntimeError("WinRT OCR worker closed stdout")
                    return json.loads(resp_line)
                except Exception:
                    self._close_locked()
                    if attempt == 1:
                        raise
        raise RuntimeError("WinRT OCR worker unreachable")

    def _close_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write('{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


def _normalize_text(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", text).lower()


def _query_variants(query: str) -> List[Tuple[str, float]]:
    """Generate (normalized_query, penalty) variants preserving exact button text priority."""
    raw = _normalize_text(query)
    if not raw:
        return []
    variants: List[Tuple[str, float]] = [(raw, 0.0)]
    seen = {raw}

    def _add(v: str, pen: float) -> None:
        if v and len(v) >= 2 and v not in seen:
            seen.add(v)
            variants.append((v, pen))

    # Strip trailing UI noun suffixes ("刷新列表按钮" -> "刷新列表")
    cur = raw
    for suf in _TRAILING_UI_NOUNS:
        if cur.endswith(suf) and len(cur) - len(suf) >= 2:
            stripped = cur[: -len(suf)]
            _add(stripped, 0.02)
            cur = stripped
            break

    # Strip leading action verbs ("点击选中草稿B" -> "草稿B")
    for base, base_pen in list(variants):
        for verb in _LEADING_VERBS:
            if base.startswith(verb) and len(base) - len(verb) >= 2:
                _add(base[len(verb) :], base_pen + 0.03)

    return variants


def _collapse_line_with_word_map(words: List[Dict[str, Any]]) -> Tuple[str, List[int]]:
    """Collapse words to normalized string and record the source word index for each character."""
    chars: List[str] = []
    char_to_word: List[int] = []
    for w_idx, wd in enumerate(words):
        norm_w = _normalize_text(str(wd.get("text", "")))
        for ch in norm_w:
            chars.append(ch)
            char_to_word.append(w_idx)
    return "".join(chars), char_to_word


def _span_bbox(words: List[Dict[str, Any]], w_indices: List[int]) -> Tuple[float, float, float, float]:
    xs = [float(words[i]["x"]) for i in w_indices]
    ys = [float(words[i]["y"]) for i in w_indices]
    x2s = [float(words[i]["x"]) + float(words[i]["w"]) for i in w_indices]
    y2s = [float(words[i]["y"]) + float(words[i]["h"]) for i in w_indices]
    return min(xs), min(ys), max(x2s), max(y2s)


def _clamp_norm(val: float, span: float) -> int:
    if span <= 0:
        return 0
    return max(0, min(1000, int(round(val * 1000.0 / span))))


def match_query_to_ocr_lines(
    query: str,
    lines: List[Dict[str, Any]],
    img_w: int,
    img_h: int,
    min_confidence: float = 0.72,
) -> Dict[str, Any]:
    """
    Match a natural-language UI target query against WinRT OCR lines/words and return
    an OpenAI-grounding-compatible result on a 0..1000 normalized grid.
    """
    variants = _query_variants(query)
    if not variants or not lines or img_w <= 0 or img_h <= 0:
        return {"found": False, "confidence": 0.0, "label": ""}

    candidates: List[Dict[str, Any]] = []

    for line in lines:
        words = line.get("words") or []
        if not words:
            continue
        collapsed, char_to_word = _collapse_line_with_word_map(words)
        if not collapsed:
            continue
        line_len = len(collapsed)

        for q_norm, q_penalty in variants:
            q_len = len(q_norm)
            if q_len == 0:
                continue

            # 1. Exact substring match inside collapsed line
            start = collapsed.find(q_norm)
            if start >= 0:
                end = start + q_len
                w_idxs = sorted(set(char_to_word[start:end]))
                x0, y0, x1, y1 = _span_bbox(words, w_idxs)
                coverage = q_len / max(1, line_len)
                # Strongly favor dedicated button/item labels over long status/title bars
                score = 0.76 + 0.22 * coverage - q_penalty
                if collapsed == q_norm:
                    score += 0.08
                # Soft penalty for OS title bar (top 5.5% of window)
                cy = (y0 + y1) / 2.0
                if cy < img_h * 0.055:
                    score -= 0.14
                # Soft penalty for long status/log bars (> 12 chars & low coverage)
                if line_len >= 12 and coverage < 0.45:
                    score -= 0.15
                candidates.append(
                    {
                        "score": min(0.99, max(0.0, score)),
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "label": str(line.get("text", "")).strip(),
                        "exact": True,
                    }
                )
                break  # Already found exact match on this line for highest-priority variant

            # 2. Fuzzy sliding-window match for minor 1-char OCR confusions (e.g. 面扳 vs 面板)
            if q_len >= 3 and line_len >= max(2, q_len - 1):
                best_ratio = 0.0
                best_span: Optional[Tuple[int, int]] = None
                win_sizes = sorted({max(2, q_len - 1), q_len, min(line_len, q_len + 1)})
                for wsz in win_sizes:
                    if wsz > line_len:
                        continue
                    for s_i in range(0, line_len - wsz + 1):
                        sub = collapsed[s_i : s_i + wsz]
                        r = difflib.SequenceMatcher(None, q_norm, sub).ratio()
                        if r > best_ratio:
                            best_ratio = r
                            best_span = (s_i, s_i + wsz)
                if best_span is not None and best_ratio >= 0.74:
                    w_idxs = sorted(set(char_to_word[best_span[0] : best_span[1]]))
                    x0, y0, x1, y1 = _span_bbox(words, w_idxs)
                    coverage = (best_span[1] - best_span[0]) / max(1, line_len)
                    score = best_ratio * (0.72 + 0.20 * coverage) - q_penalty
                    cy = (y0 + y1) / 2.0
                    if cy < img_h * 0.055:
                        score -= 0.14
                    if line_len >= 12 and coverage < 0.45:
                        score -= 0.15
                    candidates.append(
                        {
                            "score": min(0.94, max(0.0, score)),
                            "x0": x0,
                            "y0": y0,
                            "x1": x1,
                            "y1": y1,
                            "label": str(line.get("text", "")).strip(),
                            "exact": False,
                        }
                    )

    if not candidates:
        return {"found": False, "confidence": 0.0, "label": ""}

    candidates.sort(key=lambda c: c["score"], reverse=True)
    best = candidates[0]
    conf = float(best["score"])

    # Ambiguity check: if another far-away candidate scores nearly identically, reduce confidence
    bx = (best["x0"] + best["x1"]) / 2.0
    by = (best["y0"] + best["y1"]) / 2.0
    for other in candidates[1:]:
        ox = (other["x0"] + other["x1"]) / 2.0
        oy = (other["y0"] + other["y1"]) / 2.0
        dist = ((bx - ox) ** 2 + (by - oy) ** 2) ** 0.5
        if dist > max(img_w, img_h) * 0.06 and (best["score"] - other["score"]) < 0.03:
            conf = min(conf, 0.65)
            break

    if conf < min_confidence:
        return {"found": False, "confidence": round(conf, 3), "label": best["label"]}

    nx0 = _clamp_norm(best["x0"], img_w)
    ny0 = _clamp_norm(best["y0"], img_h)
    nx1 = _clamp_norm(best["x1"], img_w)
    ny1 = _clamp_norm(best["y1"], img_h)
    nw = max(1, min(1000 - nx0, nx1 - nx0))
    nh = max(1, min(1000 - ny0, ny1 - ny0))
    ncx = max(0, min(1000, int(round((nx0 + nx1) / 2.0))))
    ncy = max(0, min(1000, int(round((ny0 + ny1) / 2.0))))

    return {
        "found": True,
        "point": {"x": ncx, "y": ncy},
        "bounds": {"x": nx0, "y": ny0, "width": nw, "height": nh},
        "confidence": round(conf, 3),
        "label": best["label"].replace(" ", ""),
    }


def extract_query_from_openai_messages(messages: List[Dict[str, Any]]) -> Tuple[str, Optional[bytes]]:
    """Extract target query string and raw image bytes from sidecar's OpenAI chat-completions payload."""
    query = ""
    img_bytes: Optional[bytes] = None
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            m = _QUERY_PROMPT_RE.search(content)
            if m:
                try:
                    query = str(json.loads(m.group(1)))
                except Exception:
                    query = m.group(1).strip('"')
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    txt = str(part.get("text", ""))
                    m = _QUERY_PROMPT_RE.search(txt)
                    if m:
                        try:
                            query = str(json.loads(m.group(1)))
                        except Exception:
                            query = m.group(1).strip('"')
                    elif not query and txt.strip():
                        query = txt.strip()
                elif ptype == "image_url":
                    url = str((part.get("image_url") or {}).get("url", ""))
                    if "," in url and url.startswith("data:image/"):
                        b64_part = url.split(",", 1)[1]
                        img_bytes = base64.b64decode(b64_part)
    return query.strip(), img_bytes


def _validate_vlm_reply(reply: Optional[Dict[str, Any]]) -> str:
    """Validate normalized wire coordinates before counting a usable hit."""
    if reply is None or type(reply.get("found")) is not bool:
        return "invalid_vlm"
    if not reply["found"]:
        return "miss"

    def number(value: Any, limit: int = 1000) -> bool:
        # Also excludes booleans, NaN and infinities without coercing strings.
        return type(value) in (int, float) and 0 <= value <= limit

    if not number(reply.get("confidence"), 1) or not isinstance(reply.get("label", ""), str):
        return "invalid_vlm"
    if "point" not in reply and "bounds" not in reply:
        return "invalid_vlm"
    if "point" in reply:
        p = reply["point"]
        if isinstance(p, list) and len(p) == 2:
            p = reply["point"] = {"x": p[0], "y": p[1]}
        if not isinstance(p, dict) or not all(number(p.get(k)) for k in ("x", "y")):
            return "invalid_vlm"
    if "bounds" in reply:
        b = reply["bounds"]
        if not isinstance(b, dict) or not all(number(b.get(k)) for k in ("x", "y", "width", "height")):
            return "invalid_vlm"
        if not (0 < b["width"] <= 1000 - b["x"] and 0 < b["height"] <= 1000 - b["y"]):
            return "invalid_vlm"
    # Same default as sidecar/internal/config/config.go. The sidecar checks again.
    return "tier2" if reply["confidence"] >= 0.55 else "low_confidence_vlm"


class LocalFastGrounder(GroundingProvider):
    """
    Two-tier local GroundingProvider:
    - Tier 1: Windows WinRT OCR (~50 ms, CPU, zero VRAM, handles buttons/lists/Canvas/Browser text)
    - Tier 2 (optional): Local OpenAI-compatible VLM (e.g. Ollama qwen3-vl:4b on RTX 4060) for icon-only targets
    """

    def __init__(
        self,
        ocr_worker: Optional[WinRTOcrWorker] = None,
        vlm_fallback_url: str = "",
        vlm_fallback_model: str = "",
        vlm_timeout_sec: float = 8.0,
    ) -> None:
        self.ocr = ocr_worker or WinRTOcrWorker()
        self.vlm_fallback_url = vlm_fallback_url.strip()
        self.vlm_fallback_model = vlm_fallback_model.strip()
        self.vlm_timeout_sec = vlm_timeout_sec
        self._stats_lock = threading.Lock()
        self._total_calls = 0
        self._tier1_hits = 0
        self._tier2_hits = 0
        self._invalid_vlm = 0
        self._low_confidence_vlm = 0
        self._misses = 0
        self._latencies_ms: List[float] = []

    def warmup(self) -> None:
        self.ocr.start()

    def close(self) -> None:
        self.ocr.close()

    def stats(self) -> Dict[str, Any]:
        with self._stats_lock:
            lats = list(self._latencies_ms)
            return {
                "total_calls": self._total_calls,
                "tier1_ocr_hits": self._tier1_hits,
                "tier2_vlm_hits": self._tier2_hits,
                "invalid_vlm": self._invalid_vlm,
                "low_confidence_vlm": self._low_confidence_vlm,
                "misses": self._misses,
                "p50_ms": round(statistics.median(lats), 2) if lats else None,
                "last_ms": round(lats[-1], 2) if lats else None,
            }

    def _call_vlm_fallback(self, raw_body: Dict[str, Any]) -> Optional[str]:
        if not self.vlm_fallback_url or not self.vlm_fallback_model:
            return None
        base = self.vlm_fallback_url.rstrip("/")

        # Ollama's OpenAI /v1/chat/completions ignores top-level `think: false` for Qwen3-VL;
        # use native Ollama `/api/chat` with `think: false` + `format: "json"` when targeting Ollama!
        is_ollama = (":11434" in base) or base.endswith("/api/chat")
        if is_ollama:
            root = base[:-3] if base.endswith("/v1") else base
            endpoint = root if root.endswith("/api/chat") else f"{root}/api/chat"
            ollama_msgs: List[Dict[str, Any]] = []
            for m in raw_body.get("messages") or []:
                role = str(m.get("role", "user"))
                content = m.get("content")
                if isinstance(content, str):
                    ollama_msgs.append({"role": role, "content": content})
                elif isinstance(content, list):
                    texts: List[str] = []
                    images: List[str] = []
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        if part.get("type") == "text":
                            texts.append(str(part.get("text", "")))
                        elif part.get("type") == "image_url":
                            u = str((part.get("image_url") or {}).get("url", ""))
                            if "," in u and u.startswith("data:image/"):
                                images.append(u.split(",", 1)[1])
                    msg_obj: Dict[str, Any] = {"role": role, "content": "\n".join(texts)}
                    if images:
                        msg_obj["images"] = images
                    ollama_msgs.append(msg_obj)
            # Qwen3-VL in Ollama may emit <think> tokens even with think=false; prefilling an
            # empty closed think block forces immediate JSON output (~460ms on RTX 4060!).
            if "qwen3" in self.vlm_fallback_model.lower():
                ollama_msgs.append({"role": "assistant", "content": "<think>\n</think>\n"})
            payload = {
                "model": self.vlm_fallback_model,
                "stream": False,
                "think": False,
                "keep_alive": "10m",
                "options": {"temperature": 0, "num_predict": 140},
                "messages": ollama_msgs,
            }
            if "qwen3" not in self.vlm_fallback_model.lower():
                payload["format"] = "json"
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.vlm_timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    content = (data.get("message") or {}).get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
            except Exception:
                return None
            return None

        endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        fwd = dict(raw_body)
        fwd["model"] = self.vlm_fallback_model
        fwd.setdefault("temperature", 0)
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(fwd, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.vlm_timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                choices = data.get("choices") or []
                if choices:
                    content = (choices[0].get("message") or {}).get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
        except Exception:
            return None
        return None

    def locate_openai(self, raw_body: Dict[str, Any]) -> Tuple[Dict[str, Any], str, float]:
        """Handle one OpenAI /v1/chat/completions grounding request; returns (wire_dict, tier, elapsed_ms)."""
        t0 = time.perf_counter()
        messages = list(raw_body.get("messages") or [])
        query, img_bytes = extract_query_from_openai_messages(messages)
        if not query or not img_bytes:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self._record("miss", elapsed)
            return {"found": False, "confidence": 0.0, "label": ""}, "invalid", elapsed

        # Tier 1: Fast local WinRT OCR (~50 ms)
        ocr_res = self.ocr.recognize(img_bytes)
        if ocr_res.get("ok"):
            matched = match_query_to_ocr_lines(
                query=query,
                lines=list(ocr_res.get("lines") or []),
                img_w=int(ocr_res.get("width") or 0),
                img_h=int(ocr_res.get("height") or 0),
            )
            if matched.get("found"):
                elapsed = (time.perf_counter() - t0) * 1000.0
                self._record("tier1", elapsed)
                return matched, "tier1_winrt_ocr", elapsed

        # Tier 2: Optional local VLM fallback for icon-only / non-text targets
        vlm_text = self._call_vlm_fallback(raw_body)
        outcome = "miss"
        if vlm_text:
            parsed = self._parse_json_object(vlm_text)
            outcome = _validate_vlm_reply(parsed)
            if outcome == "tier2" and parsed is not None:
                elapsed = (time.perf_counter() - t0) * 1000.0
                self._record("tier2", elapsed)
                wire = {k: parsed[k] for k in ("found", "point", "bounds", "confidence", "label") if k in parsed}
                return wire, "tier2_local_vlm", elapsed

        elapsed = (time.perf_counter() - t0) * 1000.0
        self._record(outcome, elapsed)
        return {"found": False, "confidence": 0.0, "label": ""}, outcome, elapsed

    @staticmethod
    def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
        s = text.strip()
        if s.startswith("```"):
            s = re.sub(r"^```(?:json)?\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        start = s.find("{")
        end = s.rfind("}")
        if start >= 0 and end > start:
            s = s[start : end + 1]
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def _record(self, outcome: str, elapsed_ms: float) -> None:
        with self._stats_lock:
            self._total_calls += 1
            if outcome == "tier1":
                self._tier1_hits += 1
            elif outcome == "tier2":
                self._tier2_hits += 1
            else:
                self._misses += 1
                if outcome == "invalid_vlm":
                    self._invalid_vlm += 1
                elif outcome == "low_confidence_vlm":
                    self._low_confidence_vlm += 1
            self._latencies_ms.append(elapsed_ms)

    def locate(
        self,
        image_bytes: bytes,
        query: str,
        window_info: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Direct Python GroundingProvider interface (for future native executors)."""
        t0 = time.perf_counter()
        ocr_res = self.ocr.recognize(image_bytes)
        if not ocr_res.get("ok"):
            elapsed = (time.perf_counter() - t0) * 1000.0
            self._record("miss", elapsed)
            return {"found": False, "confidence": 0.0, "elapsed_ms": round(elapsed, 2)}
        matched = match_query_to_ocr_lines(
            query=query,
            lines=list(ocr_res.get("lines") or []),
            img_w=int(ocr_res.get("width") or 0),
            img_h=int(ocr_res.get("height") or 0),
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        self._record("tier1" if matched.get("found") else "miss", elapsed)
        out = dict(matched)
        out["elapsed_ms"] = round(elapsed, 2)
        return out


class LocalGroundingServer:
    """Loopback-only OpenAI-compatible HTTP server wrapping LocalFastGrounder."""

    def __init__(
        self,
        grounder: Optional[LocalFastGrounder] = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.grounder = grounder or LocalFastGrounder()
        self.host = host
        self._requested_port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.recent_calls: List[Dict[str, Any]] = []
        self._calls_lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def start(self, warmup: bool = True) -> str:
        if warmup:
            self.grounder.warmup()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/health":
                    self._send_json(200, {"ok": True, "stats": outer.grounder.stats()})
                elif self.path == "/stats":
                    self._send_json(200, outer.grounder.stats())
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                if self.path not in ("/v1/chat/completions", "/chat/completions"):
                    self._send_json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    self._send_json(400, {"error": f"bad_json: {exc}"})
                    return

                result, tier, elapsed_ms = outer.grounder.locate_openai(body)
                query, _ = extract_query_from_openai_messages(list(body.get("messages") or []))
                with outer._calls_lock:
                    outer.recent_calls.append(
                        {
                            "ts": time.strftime("%H:%M:%S"),
                            "query": query,
                            "tier": tier,
                            "found": bool(result.get("found")),
                            "point": result.get("point"),
                            "confidence": result.get("confidence"),
                            "elapsed_ms": round(elapsed_ms, 2),
                        }
                    )
                resp = {
                    "id": f"local-ground-{int(time.time() * 1000)}",
                    "object": "chat.completion",
                    "model": str(body.get("model") or "local-fast-grounder"),
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(result, ensure_ascii=False),
                            },
                        }
                    ],
                }
                self._send_json(200, resp)

        self._server = ThreadingHTTPServer((self.host, self._requested_port), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.grounder.close()

"""
Cloud OpenAI-compatible Brain Client & persistent local settings store for Live Pilot.

Design & security guarantees:
- Settings are stored in `~/.live_pilot/settings.json` (OUTSIDE the git repository) so API keys
  are never committed to GitHub or logged to traces.
- Supports DeepSeek (`deepseek-chat`), Qwen-VL (`qwen-vl-max`), Gemini OpenAI-compat
  (`gemini-2.5-flash`), OpenAI (`gpt-4.1-mini`), custom OpenAI-compatible endpoints, and local
  Ollama (`gemma4:e2b`, `qwen3-vl:4b`, `qwen3-vl:8b`, etc.).
- Strict `token` cancellation checks and timeouts; API keys are never echoed in errors or logs.
- Matches `OllamaBrainClient`'s exact `warm()` / `chat_with_tools()` / `close()` contract so
  `SkydiveOverlayApp` can hot-swap models cleanly at runtime.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .agent_brain import DEFAULT_BRAIN_MODEL
from .assistant_local import Cancelled, check

SETTINGS_PATH = Path.home() / ".live_pilot" / "settings.json"

CLOUD_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "api_base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "vision_enabled": False,
        "note": "推理强、便宜快速（纯文本，配合本地 OCR 点击文字；纯图标走本地兜底）",
    },
    {
        "id": "qwen_vl",
        "label": "通义 Qwen-VL",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-max",
        "vision_enabled": True,
        "note": "支持直接看截图 + 工具调用，可识别任意无字图标",
    },
    {
        "id": "gemini",
        "label": "Gemini",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "vision_enabled": True,
        "note": "原生多模态，看图速度与综合操作能力强",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "api_base": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "vision_enabled": True,
        "note": "支持看截图 + 稳定工具调用",
    },
    {
        "id": "custom",
        "label": "自定义",
        "api_base": "",
        "model": "",
        "vision_enabled": False,
        "note": "任意兼容 /chat/completions 的服务（含 vLLM / LM Studio / 中转站）",
    },
]


@dataclass
class BrainSettings:
    provider: str = "ollama"  # "ollama" | "cloud"
    ollama_model: str = DEFAULT_BRAIN_MODEL
    api_base: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    cloud_model: str = "deepseek-chat"
    vision_enabled: bool = False
    restore_anchor: bool = True

    @property
    def active_model(self) -> str:
        return (self.cloud_model.strip() if self.provider == "cloud" else self.ollama_model.strip()) or DEFAULT_BRAIN_MODEL

    def redacted_summary(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.active_model,
            "api_base": self.api_base,
            "has_api_key": bool(self.api_key),
            "vision_enabled": self.vision_enabled,
            "restore_anchor": self.restore_anchor,
        }


def list_local_ollama_models(models_dir: Optional[str] = None) -> List[str]:
    """Scan local Ollama manifests without spawning an Ollama server."""
    root = Path(models_dir or os.environ.get("OLLAMA_MODELS", "D:/Ollama/models")) / "manifests"
    found: List[str] = []
    if root.is_dir():
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            parts = p.relative_to(root).parts
            if len(parts) >= 3:
                tag = parts[-1]
                name = parts[-2]
                repo = f"{name}:{tag}"
                if repo not in found:
                    found.append(repo)
    if DEFAULT_BRAIN_MODEL not in found:
        found.insert(0, DEFAULT_BRAIN_MODEL)
    # Prioritize strong vision & general models first
    order = {"gemma4:e2b": 0, "qwen3-vl:8b": 1, "qwen3-vl:4b": 2}
    found.sort(key=lambda m: (order.get(m, 50), m))
    return found


def load_settings(path: Optional[Path] = None) -> BrainSettings:
    cfg_path = path or SETTINGS_PATH
    data: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    s = BrainSettings(
        provider="cloud" if str(data.get("provider") or "").lower() == "cloud" else "ollama",
        ollama_model=str(data.get("ollama_model") or DEFAULT_BRAIN_MODEL),
        api_base=str(data.get("api_base") or "https://api.deepseek.com/v1"),
        api_key=str(data.get("api_key") or ""),
        cloud_model=str(data.get("cloud_model") or "deepseek-chat"),
        vision_enabled=bool(data.get("vision_enabled", False)),
        restore_anchor=bool(data.get("restore_anchor", True)),
    )
    # Optional environment overrides (never persisted automatically)
    env_base = os.environ.get("LIVE_PILOT_API_BASE", "").strip()
    env_key = os.environ.get("LIVE_PILOT_API_KEY", "").strip()
    env_model = os.environ.get("LIVE_PILOT_MODEL", "").strip()
    if env_base:
        s.api_base = env_base
    if env_key:
        s.api_key = env_key
    if env_model:
        s.cloud_model = env_model
        if env_base or env_key:
            s.provider = "cloud"
    return s


def save_settings(settings: BrainSettings, path: Optional[Path] = None) -> Path:
    cfg_path = path or SETTINGS_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(settings)
    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cfg_path)
    return cfg_path


def _chat_completions_url(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("请先填写 API Base URL")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _to_openai_messages(messages: List[Dict[str, Any]], *, supports_vision: bool) -> List[Dict[str, Any]]:
    """Convert internal Ollama-shaped messages into strict OpenAI Chat Completions format.

    Ensures every assistant `tool_calls` entry has a unique `id`, JSON-string `arguments`,
    and every following `role == "tool"` message carries the matching `tool_call_id`.
    """
    out: List[Dict[str, Any]] = []
    pending_ids: List[str] = []
    seq = 0
    for msg in messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content", "")
        if role == "assistant" and msg.get("tool_calls"):
            oai_tcs: List[Dict[str, Any]] = []
            pending_ids = []
            for tc in msg["tool_calls"]:
                seq += 1
                fn = tc.get("function") or {}
                cid = str(tc.get("id") or f"call_{seq}")
                args = fn.get("arguments")
                if isinstance(args, dict):
                    args_str = json.dumps(args, ensure_ascii=False)
                elif isinstance(args, str):
                    args_str = args if args.strip() else "{}"
                else:
                    args_str = "{}"
                oai_tcs.append({
                    "id": cid,
                    "type": "function",
                    "function": {"name": str(fn.get("name") or ""), "arguments": args_str},
                })
                pending_ids.append(cid)
            out.append({
                "role": "assistant",
                "content": content if content else None,
                "tool_calls": oai_tcs,
            })
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or (pending_ids.pop(0) if pending_ids else f"call_{seq or 1}"))
            out.append({
                "role": "tool",
                "tool_call_id": cid,
                "content": str(content or ""),
            })
        elif role == "user" and isinstance(content, list):
            if supports_vision:
                out.append({"role": "user", "content": content})
            else:
                txt_parts = [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
                out.append({"role": "user", "content": "\n".join(txt_parts).strip()})
        else:
            out.append({"role": role, "content": str(content or "")})
    return out


class OpenAICompatBrainClient:
    """Generic OpenAI-compatible HTTP client (DeepSeek, Qwen-VL, Gemini, OpenAI, custom)."""

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        vision_enabled: bool = False,
        timeout_s: float = 35.0,
    ) -> None:
        self.api_base = (api_base or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.supports_vision = bool(vision_enabled)
        self.timeout_s = float(timeout_s)
        self._closed = False
        self._last_vram_info: Dict[str, Any] = {"backend": "cloud"}

    def warm(self, model: Optional[str] = None) -> float:
        if model:
            self.model = model
        return 0.0

    def close(self) -> None:
        self._closed = True

    def _sanitize_error(self, msg: str) -> str:
        s = str(msg or "")
        if self.api_key and len(self.api_key) >= 6:
            s = s.replace(self.api_key, "***")
        return s[:220]

    def _post_json(self, body: Dict[str, Any], *, timeout_s: float) -> Dict[str, Any]:
        url = _chat_completions_url(self.api_base)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
        except urllib.error.HTTPError as err:
            detail = ""
            try:
                err_txt = err.read().decode("utf-8", errors="replace")
                err_json = json.loads(err_txt)
                detail = str((err_json.get("error") or {}).get("message") or err_txt[:160])
            except Exception:
                detail = err.reason or str(err.code)
            raise RuntimeError(f"HTTP {err.code}: {self._sanitize_error(detail)}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError) as err:
            raise RuntimeError(f"网络请求失败：{self._sanitize_error(str(err))}") from None

    def test_connection(self) -> Tuple[bool, float, str]:
        t0 = time.perf_counter()
        if not self.model:
            return False, 0.0, "请填写模型名称"
        if not self.api_base:
            return False, 0.0, "请填写 API Base URL"
        try:
            resp = self._post_json(
                {
                    "model": self.model,
                    "messages": [{"role": "user", "content": "只回复 OK"}],
                    "max_tokens": 8,
                    "temperature": 0.0,
                },
                timeout_s=15.0,
            )
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            choices = resp.get("choices") or []
            reply = str(((choices[0].get("message") or {}).get("content") or "") if choices else "").strip()
            return True, ms, reply or "连接成功"
        except Exception as err:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return False, ms, self._sanitize_error(str(err))

    def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        token: Any,
        *,
        model: Optional[str] = None,
        timeout_s: Optional[float] = None,
        max_tokens: int = 320,
        use_native_tools: bool = True,
        on_text_chunk: Optional[Callable[[str], None]] = None,
        format_schema: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        if self._closed:
            raise Cancelled
        check(token)
        t0 = time.perf_counter()
        active_model = (model or self.model).strip()
        body: Dict[str, Any] = {
            "model": active_model,
            "messages": _to_openai_messages(messages, supports_vision=self.supports_vision),
            "temperature": 0.1,
            "max_tokens": max(64, int(max_tokens)),
        }
        if use_native_tools and tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        elif format_schema is not None:
            body["response_format"] = {"type": "json_object"}
        elif tools:
            tool_hint = ", ".join(t["function"]["name"] for t in tools[:28])
            oai_msgs = body["messages"]
            if oai_msgs and oai_msgs[0].get("role") == "system":
                oai_msgs[0] = {
                    **oai_msgs[0],
                    "content": f'{oai_msgs[0]["content"]}\n\n请只输出 JSON：{{"tool":"工具名","args":{{...}}}}。可用工具：{tool_hint}',
                }
            body["response_format"] = {"type": "json_object"}

        resp = self._post_json(body, timeout_s=float(timeout_s or self.timeout_s))
        check(token)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        choices = resp.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        content = str(msg.get("content") or "")
        if content and on_text_chunk is not None:
            on_text_chunk(content)
        tool_calls: List[Dict[str, Any]] = []
        for idx, tc in enumerate(msg.get("tool_calls") or [], start=1):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            parsed_args: Any = raw_args
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    parsed_args = {}
            tool_calls.append({
                "id": str(tc.get("id") or f"call_{idx}"),
                "function": {
                    "name": str(fn.get("name") or ""),
                    "arguments": parsed_args if isinstance(parsed_args, dict) else {},
                },
            })
        usage = resp.get("usage") or {}
        meta = {
            "wall_ms": wall_ms,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "backend": "cloud",
        }
        return tool_calls, content, meta


def create_brain_client(settings: BrainSettings):
    """Build either `OllamaBrainClient` or `OpenAICompatBrainClient` from `BrainSettings`."""
    if settings.provider == "cloud" and settings.api_base.strip():
        return OpenAICompatBrainClient(
            api_base=settings.api_base,
            api_key=settings.api_key,
            model=settings.cloud_model,
            vision_enabled=settings.vision_enabled,
        )
    from .agent_brain import OllamaBrainClient
    return OllamaBrainClient(model=settings.ollama_model or DEFAULT_BRAIN_MODEL)

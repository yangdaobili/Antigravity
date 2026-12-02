"""配置、密钥存储和提示词改写。"""

import ctypes
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path


CONFIG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PromptCapsule"
_BUNDLED_RULES_PATH = Path(__file__).with_name("prompt_rules.md")


def _default_rules_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).with_name("prompt_rules.md")
    return _BUNDLED_RULES_PATH


RULES_PATH = _default_rules_path()
DEFAULT_CONFIG = {
    "provider": "antigravity",
    "model": "gemini-4-hydrogen-low",
    "style_mode": "concise",
    "prompt_scene": "general",
    "api_base_url": "",
    "window_pos": None,
    "only_in_antigravity": False,
    "dock_to_input": True,
}
PROMPT_SCENES = (("general", "通用"), ("coding", "编程"), ("writing", "写作"))
_SCENE_INSTRUCTIONS = {
    "general": "当前场景：通用日常。按五要素自然补全角色、背景、任务与输出结构。",
    "coding": "当前场景：编程开发。严格约束修改范围，原样保留文件名、命令与报错栈，明确输出步骤与自检验证要求。",
    "writing": "当前场景：内容写作。明确目标读者、表达风格、结构篇幅，并禁止杜撰事实或数据。",
}
BUILTIN_MODELS = (
    ("", "自动默认 · 防失效"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen · 极速"),
    ("gemini-4-carbon-low", "Gemini 4 Carbon · 精修"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 · 文笔"),
)
API_PRESETS = (
    ("deepseek", "DeepSeek", "https://api.deepseek.com", "deepseek-chat"),
    ("gemini", "Gemini直连", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
    ("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-72B-Instruct"),
    ("openai", "OpenAI", "https://api.openai.com/v1", "gpt-4o-mini"),
    ("custom", "自定义", "", ""),
)
SCHEMA = {
    "type": "object",
    "properties": {
        "action_type": {"type": "string", "enum": ["rewrite", "clarify"]},
        "optimized_prompt": {"type": "string"},
        "explanation": {"type": "string"},
        "questions": {
            "type": "array", "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {key: {"type": "string"} for key in ("id", "label", "placeholder")},
                "required": ["id", "label", "placeholder"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["action_type", "optimized_prompt", "explanation"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class ClarifyQuestion:
    id: str
    label: str
    placeholder: str = ""


@dataclass(frozen=True)
class OptimizeResult:
    optimized_prompt: str
    explanation: str
    action_type: str
    questions: tuple[ClarifyQuestion, ...] = ()


def compose_clarified_prompt(
    base_prompt: str,
    questions: tuple[ClarifyQuestion, ...] | list[ClarifyQuestion],
    answers: dict[str, str],
) -> str:
    values = [(question, (answers.get(question.id) or "").strip()) for question in questions]
    replacements = {f"{{{{{question.id}}}}}": answer or "（请按通用最佳方案处理）"
                    for question, answer in values}
    tokens = [token for token in replacements if token in base_prompt]
    if tokens:
        # Replace in one pass so the user's own text is preserved verbatim.
        return re.sub("|".join(map(re.escape, tokens)), lambda match: replacements[match[0]], base_prompt)
    filled = [f"- {question.label}：{answer}" for question, answer in values if answer]
    if filled:
        return base_prompt.rstrip() + "\n\n【补充关键信息】\n" + "\n".join(filled)
    return base_prompt.strip()


def _write_bytes(path: Path, data: bytes, *, overwrite: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp_path = Path(file.name)
    try:
        with file:
            file.write(data)
        if overwrite:
            tmp_path.replace(path)
        else:
            # On Windows, rename publishes the file only if the destination is still absent.
            tmp_path.rename(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _write_json(path: Path, value: dict) -> None:
    _write_bytes(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def load_config() -> dict:
    try:
        cfg = json.loads((CONFIG_DIR / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DEFAULT_CONFIG.copy()
    except (ValueError, OSError):
        raise RuntimeError("无法读取胶囊配置，请检查 config.json。") from None
    if not isinstance(cfg, dict):
        raise RuntimeError("胶囊配置 config.json 应为 JSON 对象。")
    config = {**DEFAULT_CONFIG, **cfg}
    scene = config["prompt_scene"]
    if not isinstance(scene, str) or scene not in _SCENE_INSTRUCTIONS:
        config["prompt_scene"] = DEFAULT_CONFIG["prompt_scene"]
    model = config["model"]
    if config["provider"] == "antigravity" and (
        model is None or (isinstance(model, str) and model.startswith("gemini-3.8-flash"))
    ):
        config["model"] = DEFAULT_CONFIG["model"]
    return config


def save_config(cfg: dict) -> None:
    _write_json(CONFIG_DIR / "config.json", cfg)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.c_void_p)]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("密钥加密存储需要 Windows DPAPI。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    operation.restype = wintypes.BOOL
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = _DataBlob(len(data), ctypes.addressof(buffer))
    output = _DataBlob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            code = ctypes.get_last_error()
            raise RuntimeError(f"Windows 无法加密或解密已保存的 API 密钥（错误码 {code}）。")
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.memset(buffer, 0, ctypes.sizeof(buffer))
        if output.pbData:
            if not protect:
                ctypes.memset(output.pbData, 0, output.cbData)
            free(output.pbData)


def _api_key_path(path: Path | None) -> Path:
    return Path(path) if path is not None else CONFIG_DIR / "secret.dpapi"


def has_api_key(path: Path | None = None) -> bool:
    return _api_key_path(path).is_file()


def delete_api_key(path: Path | None = None) -> bool:
    try:
        _api_key_path(path).unlink()
    except FileNotFoundError:
        return False
    except OSError:
        raise RuntimeError("无法清除已保存的 API 密钥。") from None
    return True


def save_api_key(api_key: str, path: Path | None = None) -> Path:
    destination = _api_key_path(path)
    try:
        encrypted = _dpapi(api_key.encode("utf-8"), protect=True)
        _write_bytes(destination, encrypted)
    except (OSError, UnicodeError):
        raise RuntimeError("无法保存加密后的 API 密钥。") from None
    return destination


def load_api_key(path: Path | None = None) -> str:
    source = _api_key_path(path)
    try:
        encrypted = source.read_bytes()
        return _dpapi(encrypted, protect=False).decode("utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        raise RuntimeError("无法读取已保存的 API 密钥。") from None


def ensure_rules_file() -> Path:
    if getattr(sys, "frozen", False) and not RULES_PATH.is_file():
        try:
            _write_bytes(RULES_PATH, _BUNDLED_RULES_PATH.read_bytes(), overwrite=False)
        except OSError:
            if not RULES_PATH.is_file():
                return _BUNDLED_RULES_PATH
    return RULES_PATH


def load_rules_text(rules_path: Path | None = None) -> str:
    try:
        return (rules_path if rules_path is not None else ensure_rules_file()).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise RuntimeError("无法读取 prompt_rules.md，请确认文件存在并以 UTF-8 保存。") from None


def _find_agy() -> Path:
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        installed = Path(local_appdata) / "agy" / "bin" / "agy.exe"
        if installed.is_file():
            return installed
    executable = shutil.which("agy")
    if executable:
        return Path(executable).resolve()
    raise RuntimeError("找不到 Antigravity CLI，请先安装 agy。")


def _result(value: object) -> OptimizeResult:
    if isinstance(value, dict):
        action = value.get("action_type")
        prompt = value.get("optimized_prompt")
        explanation = value.get("explanation")
        if (action in ("rewrite", "clarify") and isinstance(prompt, str) and prompt.strip()
                and isinstance(explanation, str) and explanation.strip()):
            questions = []
            raw_questions = value.get("questions")
            if isinstance(raw_questions, list):
                for index, item in enumerate(raw_questions, 1):
                    if not isinstance(item, dict):
                        continue
                    label = item.get("label")
                    if not isinstance(label, str) or not label.strip():
                        continue
                    question_id = item.get("id")
                    placeholder = item.get("placeholder")
                    questions.append(ClarifyQuestion(
                        question_id.strip() if isinstance(question_id, str) and question_id.strip() else f"q{index}",
                        label.strip(), placeholder if isinstance(placeholder, str) else "",
                    ))
                    if len(questions) == 3:
                        break
            return OptimizeResult(prompt, explanation, action, tuple(questions))
    raise RuntimeError("模型返回的改写结果不完整，请重试。")


def _extract_result(response: object) -> OptimizeResult:
    if isinstance(response, str):
        decoder = json.JSONDecoder()
        for index, char in enumerate(response):
            if char == "{":
                try:
                    value, _ = decoder.raw_decode(response, index)
                    return _result(value)
                except (ValueError, RuntimeError):
                    continue
    raise RuntimeError("模型没有返回有效的改写 JSON，请重试。")


def _parse_agy_output(stdout: bytes) -> OptimizeResult:
    try:
        envelope = json.loads(stdout.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        raise RuntimeError("内置模型没有返回可读取的 JSON，请检查 agy 的登录与网络。") from None
    if not isinstance(envelope, dict):
        raise RuntimeError("内置模型返回了无法识别的结果。")
    if envelope.get("status") != "SUCCESS":
        raise RuntimeError(envelope.get("error") or "内置模型调用失败")
    structured = envelope.get("structured_output")
    return _result(structured) if structured else _extract_result(envelope.get("response", ""))


def _optimize_agy(full_prompt: str, model_name: str, *, timeout: int = 70) -> OptimizeResult:
    agy_exe = _find_agy()
    isolated_ws = Path(tempfile.gettempdir()) / "prompt_capsule_isolated_ws"
    schema_path = isolated_ws / "schema.json"
    _write_json(schema_path, SCHEMA)
    model_args = ["--model", model_name] if model_name != "" else []
    try:
        process = subprocess.run(
            [
                str(agy_exe),
                *model_args,
                "--output-format", "json",
                "--json-schema", str(schema_path),
                "--disable-slash-commands",
                "--print-timeout", f"{min(60, timeout)}s",
                f"-p={full_prompt}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=str(isolated_ws),
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("内置模型响应超时，请稍后重试。") from None
    except OSError:
        raise RuntimeError("无法启动 Antigravity CLI，请检查 agy 的安装。") from None
    return _parse_agy_output(process.stdout)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _api_completion(full_prompt: str, cfg: dict, api_key: str, *, max_tokens: int | None = None) -> str:
    base_url = str(cfg.get("api_base_url") or "").strip().rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise RuntimeError("请先配置 OpenAI 兼容 API 的 HTTP 或 HTTPS 地址。")
    model = str(cfg.get("model") or "").strip()
    if not model:
        raise RuntimeError("请先填写直连 API 的模型名称。")
    body = {"model": model, "messages": [{"role": "user", "content": full_prompt}], "temperature": 0.3}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30 if max_tokens else 60) as response:
            envelope = json.load(response)
        content = envelope["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Empty completion")
    except urllib.error.HTTPError as error:
        error.close()
        raise RuntimeError(f"兼容 API 请求失败（HTTP {error.code}）。") from None
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("兼容 API 请求失败，请检查服务地址、密钥和网络。") from None
    return content


def _optimize_api(full_prompt: str, cfg: dict, api_key_override: str | None = None) -> OptimizeResult:
    api_key = load_api_key() if api_key_override is None else api_key_override
    return _extract_result(_api_completion(full_prompt, cfg, api_key))


def test_connection(cfg: dict, temp_api_key: str | None = None) -> tuple[bool, str, float]:
    start = time.monotonic()
    provider = cfg.get("provider")
    key = temp_api_key or ""
    try:
        if provider == "antigravity":
            model = cfg.get("model")
            if model is None:
                model = DEFAULT_CONFIG["model"]
            _optimize_agy('仅返回 JSON：{"action_type":"rewrite","optimized_prompt":"OK","explanation":"OK"}',
                          model, timeout=30)
            message = "内置模型连接正常"
        elif provider == "openai_compatible":
            key = key or load_api_key()
            _api_completion("只回复 OK。", cfg, key, max_tokens=16)
            message = "直连 API 畅通"
        else:
            raise RuntimeError("配置中的模型服务不可用，请检查 provider。")
    except (RuntimeError, OSError) as error:
        if provider == "antigravity":
            message = "内置模型连接失败，请检查 agy 的安装、登录状态和网络。"
        else:
            message = str(error) if isinstance(error, RuntimeError) else "无法连接，请检查配置和网络。"
        if key:
            message = message.replace(key, "••••")
        return False, message, time.monotonic() - start
    elapsed = time.monotonic() - start
    return True, f"{message}（耗时 {elapsed:.1f} 秒）", elapsed


def optimize_text(user_text: str) -> OptimizeResult:
    cfg = load_config()
    style = cfg["style_mode"]
    if style not in ("concise", "detailed"):
        raise RuntimeError("提示词档位须为 concise 或 detailed。")
    scene = cfg["prompt_scene"]
    if not isinstance(scene, str) or scene not in _SCENE_INSTRUCTIONS:
        scene = DEFAULT_CONFIG["prompt_scene"]
    full_prompt = (
        f"{load_rules_text()}\n\n当前档位：{style}\n{_SCENE_INSTRUCTIONS[scene]}\n"
        "请勿调用任何工具，仅对下方【用户原始输入】进行提示词改写并按 JSON Schema 输出。\n"
        f"JSON Schema: {json.dumps(SCHEMA, ensure_ascii=False)}\n\n"
        f"【用户原始输入】\n{user_text}"
    )
    if cfg["provider"] == "openai_compatible":
        return _optimize_api(full_prompt, cfg)
    if cfg["provider"] == "antigravity":
        return _optimize_agy(full_prompt, cfg["model"])
    raise RuntimeError("配置中的模型服务不可用，请检查 provider。")

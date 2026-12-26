"""Optional BYOK OpenAI-compatible model adapter (phase 29).

This module never stores or logs API keys, full prompts or message bodies.
- The API key is kept in memory for the current process or delegated to an
  optional system credential backend (`keyring`) when available.
- Errors carry only a code, a short message and non-content metadata.
- Connection checking sends a fixed minimal request with no project content.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT = 20.0
MAX_RESPONSE_BYTES = 512_000


class ModelProviderError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class InMemoryCredentialStore:
    """Process-local secret storage: secrets disappear when the process ends."""

    backend = "memory_only"

    def __init__(self):
        self._values: dict[str, str] = {}

    def set(self, key: str, value: str) -> dict:
        if not isinstance(value, str) or not value:
            raise ModelProviderError("bad_secret", "API Key 必须是非空字符串。")
        self._values[str(key)] = value
        return {"backend": self.backend, "stored": True, "persisted": False}

    def get(self, key: str) -> str | None:
        return self._values.get(str(key))

    def delete(self, key: str) -> bool:
        return self._values.pop(str(key), None) is not None


class SystemCredentialStore:
    """Delegate to the OS credential store through optional `keyring`."""

    backend = "system_keyring"

    def __init__(self, service: str = "AgentTransfer"):
        try:
            import keyring  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise ModelProviderError(
                "credential_store_unavailable",
                "系统凭据存储不可用；仅在本次运行内保存密钥。",
                {"detail": type(exc).__name__},
            ) from exc
        self._keyring = keyring
        self.service = service

    def set(self, key: str, value: str) -> dict:
        self._keyring.set_password(self.service, str(key), value)
        return {"backend": self.backend, "stored": True, "persisted": True}

    def get(self, key: str) -> str | None:
        try:
            return self._keyring.get_password(self.service, str(key))
        except Exception:  # noqa: BLE001
            return None

    def delete(self, key: str) -> bool:
        try:
            self._keyring.delete_password(self.service, str(key))
            return True
        except Exception:  # noqa: BLE001
            return False


MEMORY_STORE = InMemoryCredentialStore()


def open_credential_store(prefer_system: bool = True):
    if not prefer_system:
        return MEMORY_STORE
    try:
        return SystemCredentialStore()
    except ModelProviderError:
        return MEMORY_STORE


def validate_config(config: dict | None) -> dict:
    if not isinstance(config, dict):
        raise ModelProviderError("bad_model_config", "模型配置必须是对象。")
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    model = str(config.get("model") or "").strip()
    api_key = config.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        raise ModelProviderError("bad_model_config", "api_key 必须是字符串。")
    if not base_url:
        raise ModelProviderError("bad_model_config", "base_url 不能为空。")
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ModelProviderError(
            "bad_model_config", "base_url 必须是 http(s) URL。", {"base_url_host": None}
        )
    if not model:
        raise ModelProviderError("bad_model_config", "model 不能为空。")
    timeout = config.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ModelProviderError("bad_model_config", "timeout 必须是正数。")
    key = api_key
    if not key and config.get("secret_ref"):
        key = MEMORY_STORE.get(str(config["secret_ref"]))
    return {
        "base_url": base_url,
        "endpoint_host": parsed.netloc,
        "endpoint": base_url + "/chat/completions",
        "model": model,
        "api_key": key or "",
        "timeout": float(timeout),
        "secret_ref": str(config.get("secret_ref") or ""),
    }


def _post_json(url: str, payload: dict, api_key: str, timeout: float) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        if code in (401, 403):
            raise ModelProviderError(
                "model_auth_failed", "模型服务鉴权失败。", {"status": code}
            ) from exc
        if code == 429:
            raise ModelProviderError(
                "model_rate_limited", "模型服务限流。", {"status": code}
            ) from exc
        if code == 402:
            raise ModelProviderError(
                "model_billing", "模型服务余额不足。", {"status": code}
            ) from exc
        raise ModelProviderError(
            "model_unavailable", "模型服务返回错误。", {"status": code}
        ) from exc
    except (TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise ModelProviderError("model_timeout", "模型请求超时。") from exc
        raise ModelProviderError(
            "model_unavailable", "无法连接模型服务。", {"reason": type(reason).__name__}
        ) from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ModelProviderError("model_bad_response", "模型响应超过大小上限。")
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ModelProviderError("model_bad_response", "模型响应不是合法 JSON。") from exc
    if not isinstance(parsed, dict):
        raise ModelProviderError("model_bad_response", "模型响应结构异常。")
    return parsed


def check_connection(config: dict | None) -> dict:
    """Minimal request containing no project content."""
    resolved = validate_config(config)
    payload = {
        "model": resolved["model"],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
        "stream": False,
    }
    started = time.perf_counter()
    try:
        parsed = _post_json(
            resolved["endpoint"], payload, resolved["api_key"], resolved["timeout"]
        )
    except ModelProviderError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "endpoint_host": resolved["endpoint_host"],
            "model": resolved["model"],
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    choices = parsed.get("choices")
    ok = isinstance(choices, list) and len(choices) > 0
    return {
        "ok": bool(ok),
        "code": None if ok else "model_bad_response",
        "message": None if ok else "模型响应缺少 choices。",
        "endpoint_host": resolved["endpoint_host"],
        "model": resolved["model"],
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def request_json_completion(
    config: dict | None,
    messages: list[dict],
    *,
    max_tokens: int = 1800,
) -> dict:
    """Send one bounded chat completion and return parsed JSON content.

    Callers must already have explicit consent and must not put secrets or
    unapproved candidate text into `messages`.
    """
    resolved = validate_config(config)
    if not isinstance(messages, list) or not messages:
        raise ModelProviderError("bad_model_request", "模型消息不能为空。")
    payload = {
        "model": resolved["model"],
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": 0,
        "stream": False,
    }
    try:
        parsed = _post_json(
            resolved["endpoint"], payload, resolved["api_key"], resolved["timeout"]
        )
    except ModelProviderError as exc:
        if exc.code in ("model_timeout", "model_rate_limited", "model_billing", "model_unavailable", "model_auth_failed"):
            raise
        raise ModelProviderError("model_unavailable", "模型调用失败。", {"cause": exc.code}) from exc
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ModelProviderError("model_bad_response", "模型响应缺少 choices。")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ModelProviderError("model_empty_response", "模型返回空响应。")
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ModelProviderError("model_bad_response", "模型输出不是合法 JSON。") from exc
    return {
        "document": document,
        "model": resolved["model"],
        "endpoint_host": resolved["endpoint_host"],
        "raw_chars": len(content),
    }

"""Chat helper for research-desk reasoning agents (OpenAI or Gemini)."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("LLMClient")

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
GEMINI_CHAT_URL = (
    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
)
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_MODEL = DEFAULT_OPENAI_MODEL
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
_GPT5_MODEL_RE = re.compile(r"^gpt-5", re.IGNORECASE)
_MAX_KEY_LENGTH = 512
PROVIDERS = ("openai", "gemini")

_API_KEY: ContextVar[Optional[str]] = ContextVar("desk_llm_api_key", default=None)
_MODEL: ContextVar[Optional[str]] = ContextVar("desk_llm_model", default=None)
_PROVIDER: ContextVar[Optional[str]] = ContextVar("desk_llm_provider", default=None)
_BASE_ENV: ContextVar[Optional[Dict[str, Optional[str]]]] = ContextVar(
    "desk_llm_base_env", default=None
)
_ENV_LOCK = threading.RLock()
_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "LLM_PROVIDER",
)

MISSING_KEY_MESSAGE = (
    "This research desk requires an OpenAI or Gemini API key for agent reasoning. "
    "Paste a key in the GUI, pass --openai-api-key, or set OPENAI_API_KEY / "
    "GEMINI_API_KEY. WACC, DCF, operations, and growth-path stay in Python; "
    "Competitive, Qualitative, industry/macro, company/products, valuation-mix, "
    "assumption architect, assumption reviewer, writer, and independent auditor must call the model."
)


class LLMNotConfiguredError(RuntimeError):
    """A reasoning agent ran without credentials."""


class LLMCallError(RuntimeError):
    """The chat request failed or returned unusable content."""


def redact_secrets(text: str) -> str:
    """Strip API keys, tokens, and auth headers from logs and error strings."""
    if not text:
        return text
    redacted = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***", str(text))
    redacted = re.sub(r"AIza[0-9A-Za-z_-]{8,}", "AIza***", redacted)
    redacted = re.sub(r"AQ\.[A-Za-z0-9_-]{8,}", "AQ.***", redacted)
    redacted = re.sub(r"tvly-[A-Za-z0-9_-]{8,}", "tvly-***", redacted)
    redacted = re.sub(r"(Bearer\s+)\S+", r"\1***", redacted, flags=re.IGNORECASE)
    redacted = re.sub(
        r"((?:X-Finnhub-Token|X-API-Key)\s*[:=]\s*)\S+",
        r"\1***",
        redacted,
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"([?&](?:token|api_key|apikey|key)=)[^&\s\"'<>]+",
        r"\1***",
        redacted,
        flags=re.IGNORECASE,
    )


def _clean_model(value: Optional[str]) -> Optional[str]:
    model = (value or "").strip()
    if not model:
        return None
    if not _MODEL_RE.fullmatch(model):
        raise ValueError("Model name contains invalid characters.")
    return model


def _clean_api_key(value: Optional[str]) -> str:
    key = (value or "").strip()
    if len(key) > _MAX_KEY_LENGTH:
        raise ValueError("API key is unexpectedly long.")
    return key


def _clean_provider(value: Optional[str]) -> Optional[str]:
    provider = (value or "").strip().lower()
    if not provider or provider == "auto":
        return None
    if provider not in PROVIDERS:
        raise ValueError("AI provider must be openai, gemini, or auto.")
    return provider


def infer_provider(
    api_key: str = "",
    model: str = "",
    explicit: Optional[str] = None,
) -> str:
    cleaned = _clean_provider(explicit)
    if cleaned:
        return cleaned
    model_l = (model or "").lower()
    if model_l.startswith("gemini"):
        return "gemini"
    key = api_key or ""
    if key.startswith("AIza") or key.startswith("AQ."):
        return "gemini"
    if key.startswith("sk-"):
        return "openai"
    if _clean_api_key(os.getenv("GEMINI_API_KEY")) or _clean_api_key(
        os.getenv("GOOGLE_API_KEY")
    ):
        if not _clean_api_key(os.getenv("OPENAI_API_KEY")):
            return "gemini"
    return "openai"


def _default_model(provider: str) -> str:
    if provider == "gemini":
        return (
            _clean_model(os.getenv("GEMINI_MODEL"))
            or DEFAULT_GEMINI_MODEL
        )
    return _clean_model(os.getenv("OPENAI_MODEL")) or DEFAULT_OPENAI_MODEL


def _coerce_model(provider: str, model: Optional[str]) -> str:
    cleaned = _clean_model(model)
    if provider == "gemini":
        if cleaned and cleaned.lower().startswith("gemini"):
            return cleaned
        return _default_model("gemini")
    if cleaned and not cleaned.lower().startswith("gemini"):
        return cleaned
    return _default_model("openai")


def _env_api_key(provider: str) -> str:
    openai_key = _clean_api_key(os.getenv("OPENAI_API_KEY"))
    gemini_key = _clean_api_key(os.getenv("GEMINI_API_KEY")) or _clean_api_key(
        os.getenv("GOOGLE_API_KEY")
    )
    if provider == "gemini":
        if gemini_key:
            return gemini_key
        if openai_key and not openai_key.startswith("sk-"):
            return openai_key
        return ""
    if openai_key:
        return openai_key
    if gemini_key and not (gemini_key.startswith("AIza") or gemini_key.startswith("AQ.")):
        return gemini_key
    return ""


_OPENAI_MODEL_PREFIXES = ("gpt-", "o1", "o3", "o4", "chatgpt")


def _model_vendor_hint(model: Optional[str]) -> Optional[str]:
    token = (model or "").strip().lower()
    if not token:
        return None
    if token.startswith("gemini"):
        return "gemini"
    if token.startswith(_OPENAI_MODEL_PREFIXES):
        return "openai"
    return None


def resolve_llm() -> Tuple[str, str, str]:
    ctx_key = _clean_api_key(_API_KEY.get())
    ctx_model = _clean_model(_MODEL.get())
    ctx_provider = _PROVIDER.get()
    # If caller supplied an explicit session key or model without an explicit session provider,
    # infer provider from the session key/model rather than a stale env LLM_PROVIDER.
    model_hint = _model_vendor_hint(ctx_model) if not ctx_key else None
    explicit = ctx_provider or model_hint or (
        None if (ctx_key or ctx_model) else os.getenv("LLM_PROVIDER")
    )
    probe_key = ctx_key or _clean_api_key(os.getenv("OPENAI_API_KEY")) or _clean_api_key(
        os.getenv("GEMINI_API_KEY")
    ) or _clean_api_key(os.getenv("GOOGLE_API_KEY"))
    provider = infer_provider(probe_key, ctx_model or "", explicit)
    key = ctx_key or _env_api_key(provider)
    model = _coerce_model(provider, ctx_model)
    return key, model, provider


def resolve_credentials() -> Tuple[str, str]:
    key, model, _provider = resolve_llm()
    return key, model


def llm_configured() -> bool:
    return bool(resolve_llm()[0])


def require_llm() -> Tuple[str, str]:
    key, model, _provider = resolve_llm()
    if not key:
        raise LLMNotConfiguredError(MISSING_KEY_MESSAGE)
    return key, model


def chat_url_for(provider: str) -> str:
    if provider == "gemini":
        return GEMINI_CHAT_URL
    return OPENAI_CHAT_URL


def _omit_temperature(_model: str, provider: str) -> bool:
    """OpenAI GPT-5.x rejects temperature=0; omit it for every OpenAI model."""
    return provider != "gemini"


def _use_reasoning_none(model: str, provider: str) -> bool:
    if provider == "gemini":
        return False
    return bool(_GPT5_MODEL_RE.match((model or "").strip()))


def _unwrap_error_payload(data: Any) -> Optional[Dict[str, Any]]:
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    return data if isinstance(data, dict) else None


def _response_error_blob(response: requests.Response) -> str:
    chunks = [str(getattr(response, "text", "") or ""), str(getattr(response, "reason", "") or "")]
    try:
        data = _unwrap_error_payload(response.json())
        if data is not None:
            err = data.get("error")
            if isinstance(err, dict):
                chunks.append(str(err.get("message") or ""))
                chunks.append(str(err.get("param") or ""))
                chunks.append(str(err.get("code") or ""))
            elif err:
                chunks.append(str(err))
    except Exception:
        pass
    return " ".join(chunks).lower()


def _message_text(payload: Any) -> str:
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return ""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    return str(content).strip()


@contextmanager
def llm_session(
    *,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
) -> Iterator[None]:
    """Use a per-run key/model without writing them to disk."""
    cleaned_key = _clean_api_key(api_key)
    cleaned_model = _clean_model(model)
    cleaned_provider = _clean_provider(provider)
    if not cleaned_key and not cleaned_model and not cleaned_provider:
        yield
        return

    _ENV_LOCK.acquire()
    previous = {name: os.environ.get(name) for name in _ENV_KEYS}
    tokens: List[Tuple[ContextVar[Any], Any]] = []
    try:
        base_env = _BASE_ENV.get()
        if base_env is None:
            base_env = dict(previous)
            tokens.append((_BASE_ENV, _BASE_ENV.set(base_env)))
        has_outer = bool(_API_KEY.get() or _MODEL.get() or _PROVIDER.get())
        outer_provider = resolve_llm()[2] if has_outer else None
        if cleaned_provider:
            target_provider: Optional[str] = cleaned_provider
        elif cleaned_key:
            target_provider = infer_provider(cleaned_key, cleaned_model or "", None)
        elif cleaned_model:
            target_provider = _model_vendor_hint(cleaned_model) or outer_provider
        else:
            target_provider = outer_provider

        switching_provider = (
            has_outer
            and target_provider is not None
            and outer_provider is not None
            and target_provider != outer_provider
        )
        if switching_provider:
            # Restore pre-session environment so an outer session's injected key/model
            # cannot leak across providers via os.environ inside the inner session.
            for name in _ENV_KEYS:
                orig = base_env.get(name)
                if orig is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = orig
        if cleaned_key:
            tokens.append((_API_KEY, _API_KEY.set(cleaned_key)))
        elif switching_provider:
            # Never inherit an outer provider's secret into a different provider's session.
            tokens.append((_API_KEY, _API_KEY.set(None)))
        if cleaned_model:
            tokens.append((_MODEL, _MODEL.set(cleaned_model)))
        elif switching_provider:
            tokens.append((_MODEL, _MODEL.set(None)))
        if cleaned_provider:
            tokens.append((_PROVIDER, _PROVIDER.set(cleaned_provider)))
        elif switching_provider:
            tokens.append((_PROVIDER, _PROVIDER.set(None)))
        key, resolved_model, resolved_provider = resolve_llm()
        os.environ["LLM_PROVIDER"] = resolved_provider
        if resolved_provider == "gemini":
            if key:
                os.environ["GEMINI_API_KEY"] = key
            os.environ["GEMINI_MODEL"] = resolved_model
        else:
            if key:
                os.environ["OPENAI_API_KEY"] = key
            os.environ["OPENAI_MODEL"] = resolved_model
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
        for name in _ENV_KEYS:
            prior = previous[name]
            if prior is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = prior
        _ENV_LOCK.release()


_JSON_OBJ_START_RE = re.compile(r'^\{\s*"(?:\\.|[^"\\])*"\s*:')


def parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    if not text or not str(text).strip():
        return None
    payload = str(text).strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", payload, re.DOTALL)
    if fenced:
        try:
            val = json.loads(fenced.group(1))
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            pass
    if payload.startswith("```"):
        payload = re.sub(r"^```(?:json)?\s*", "", payload)
        payload = re.sub(r"\s*```$", "", payload)
    try:
        value = json.loads(payload)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        idx = payload.find("{")
        while idx != -1:
            snippet = payload[idx:]
            try:
                obj, _ = decoder.raw_decode(snippet)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                # If a genuine top-level JSON object failed to decode (e.g. truncated),
                # do not descend into nested `{...}` fragments and return an inner object.
                if _JSON_OBJ_START_RE.match(snippet):
                    return None
            idx = payload.find("{", idx + 1)
        return None


def _error_from_response(response: requests.Response, provider: str) -> str:
    try:
        data = _unwrap_error_payload(response.json())
        message = ""
        if data is not None:
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
            elif err:
                message = str(err)
        message = message or response.reason or f"HTTP {response.status_code}"
    except Exception:
        message = response.reason or f"HTTP {response.status_code}"
    label = "Gemini" if provider == "gemini" else "OpenAI"
    if response.status_code == 401:
        return (
            f"{label} rejected the API key. Check the GUI key, OPENAI_API_KEY, "
            "or GEMINI_API_KEY."
        )
    if response.status_code == 404:
        return redact_secrets(
            f"{label} could not find that model. {message}".strip()
        )
    return redact_secrets(message)


def chat_text(
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.0,
    timeout: int = 90,
    json_mode: bool = False,
    required: bool = False,
) -> Optional[str]:
    """Return model text. required=True raises instead of returning None."""
    api_key, model, provider = resolve_llm()
    if not api_key:
        if required:
            raise LLMNotConfiguredError(MISSING_KEY_MESSAGE)
        return None
    url = chat_url_for(provider)
    use_json_mode = json_mode
    omit_temperature = _omit_temperature(model, provider)
    use_reasoning_none = _use_reasoning_none(model, provider)
    last_error = f"{provider} request failed."
    retried_transient = False
    retried_network = False
    for _attempt in range(5):
        body: Dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if not omit_temperature:
            body["temperature"] = temperature
        if use_reasoning_none:
            body["reasoning_effort"] = "none"
        if use_json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            response = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=timeout,
            )
            err_text = _response_error_blob(response)
            if (
                use_json_mode
                and response.status_code == 400
                and "json" in err_text
            ):
                use_json_mode = False
                continue
            if (
                "temperature" in body
                and response.status_code == 400
                and "temperature" in err_text
            ):
                omit_temperature = True
                continue
            if (
                use_reasoning_none
                and response.status_code == 400
                and "reasoning" in err_text
            ):
                use_reasoning_none = False
                continue
            if (
                response.status_code in {429, 500, 502, 503, 504}
                and not retried_transient
            ):
                retried_transient = True
                time.sleep(1.0)
                continue
            if not response.ok:
                last_error = _error_from_response(response, provider)
                if required:
                    raise LLMCallError(last_error)
                logger.error("LLM chat call failed: %s", last_error)
                return None
            content = _message_text(response.json())
            if not content:
                last_error = f"{provider} returned an empty response."
                if required:
                    raise LLMCallError(last_error)
                return None
            return content
        except LLMCallError:
            raise
        except Exception as exc:
            last_error = redact_secrets(str(exc) or f"{provider} request failed.")
            logger.error("LLM chat call failed (%s): %s", type(exc).__name__, last_error)
            if not retried_network:
                retried_network = True
                time.sleep(0.5)
                continue
            if required:
                raise LLMCallError(last_error) from exc
            return None
    if required:
        raise LLMCallError(last_error)
    return None


def chat_json(
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.0,
    timeout: int = 90,
    required: bool = False,
) -> Optional[Dict[str, Any]]:
    text = chat_text(
        messages,
        temperature=temperature,
        timeout=timeout,
        json_mode=True,
        required=required,
    )
    parsed = parse_json_object(text or "")
    if parsed is None:
        if required:
            raise LLMCallError("The model did not return a JSON object.")
        return None
    return parsed

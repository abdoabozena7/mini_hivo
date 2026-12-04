"""Provider endpoint defaults and credential-scope validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
import re
from types import MappingProxyType
from unicodedata import category
from urllib.parse import urlsplit


@dataclass(frozen=True)
class CloudPresetSpec:
    name: str
    label: str
    default_base_url: str
    default_model: str
    env_keys: tuple[str, ...]


CLOUD_PRESETS: Mapping[str, CloudPresetSpec] = MappingProxyType({
    spec.name: spec for spec in (
        CloudPresetSpec("openai", "OpenAI", "https://api.openai.com/v1", "gpt-4o-mini",
                        ("HIVO_CLOUD_API_KEY", "OPENAI_API_KEY")),
        CloudPresetSpec("groq", "Groq", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b", ("GROQ_API_KEY",)),
        CloudPresetSpec("nvidia", "NVIDIA", "https://integrate.api.nvidia.com/v1", "z-ai/glm-5.3-flash", ("NVIDIA_API_KEY",)),
        CloudPresetSpec("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "qwen/qwen3.8-27b", ("OPENROUTER_API_KEY",)),
        CloudPresetSpec("cerebras", "Cerebras", "https://api.cerebras.ai/v1", "qwen-3.8-27b", ("CEREBRAS_API_KEY",)),
        CloudPresetSpec("gemini", "Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                        "gemini-3-flash-preview", ("GEMINI_API_KEY",)),
        CloudPresetSpec("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat", ("DEEPSEEK_API_KEY",)),
    )
})

_LOOPBACK = re.compile(r"http://(localhost|127\.0\.0\.1|\[::1\]):([0-9]+)/?", re.IGNORECASE | re.ASCII)


def normalize_ollama_loopback_url(raw_url: str) -> str:
    """Require literal loopback HTTP and an explicit port, without a non-root path."""
    match = _LOOPBACK.fullmatch(raw_url) if isinstance(raw_url, str) else None
    if match is None:
        raise ValueError("Ollama URL must use loopback HTTP with an explicit port and no credentials, path, query, or fragment.")
    port = match[2].lstrip("0")
    if not port or len(port) > 5 or int(port) > 65535:
        raise ValueError("Ollama port must be between 1 and 65535.")
    host = "127.0.0.1" if match[1].casefold() == "localhost" else match[1]
    return f"http://{host}:{port}"


def validate_local_model_tag(tag: str) -> str:
    """Normalize an installed, non-cloud Ollama model tag."""
    error = "Pass an explicit installed, non-cloud Ollama model tag without whitespace or control characters."
    if not isinstance(tag, str) or any(category(char) in {"Cc", "Cf", "Cs"} for char in tag):
        raise ValueError(error)
    tag = tag.strip().strip("\"'").strip()
    if not tag or any(char.isspace() for char in tag) or tag.casefold().endswith((":cloud", "-cloud")):
        raise ValueError(error)
    return tag


def _matches_preset(base_url: str, canonical: str) -> bool:
    if not isinstance(base_url, str) or any(char in "\\?#" or char.isspace() or not char.isprintable() for char in base_url):
        return False
    try:
        actual, expected = urlsplit(base_url), urlsplit(canonical)
        return (
            actual.scheme == expected.scheme
            and re.fullmatch(re.escape(expected.netloc) + r"(?::[0-9]+)?", actual.netloc, re.IGNORECASE | re.ASCII) is not None
            and actual.port in (None, 443)
            and actual.path.removesuffix("/") == expected.path
        )
    except ValueError:
        return False


def resolve_preset_api_key(
    preset: str,
    *,
    base_url: str | None = None,
    in_memory_secrets: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve an explicitly supplied endpoint key, or an env key for the canonical URL only.

    Callers should supply in-memory secrets already scoped to the requested endpoint.
    """
    if in_memory_secrets is not None and (key := in_memory_secrets.get(preset, "").strip()):
        return key
    spec = CLOUD_PRESETS.get(preset)
    if spec is None or (base_url is not None and not _matches_preset(base_url, spec.default_base_url)):
        return None
    env = os.environ if environ is None else environ
    return next((value for name in spec.env_keys if (value := env.get(name, "").strip())), None)


def build_models_endpoint_url(base_url: str) -> str:
    """Append the OpenAI-compatible models path without adding a duplicate API version."""
    parsed = urlsplit(base_url)
    path = parsed.path.rstrip("/")
    suffix = "/v1/models" if path in {"", "/api"} else "/models"
    return parsed._replace(path=path + suffix).geturl()

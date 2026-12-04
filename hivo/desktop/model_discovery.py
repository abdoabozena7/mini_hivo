"""Provider settings, endpoint-scoped credentials, and offline-testable discovery and health checks."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from http.client import HTTPException
import json
import os
import re
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from hivo.app_core import endpoints
from hivo.providers import EndpointConfig, ProviderError, ollama_worker

from .runtime_common import ServiceError, _json, _text


_EMBEDDING_MODEL = re.compile(
    r"(?:^|[-_])(?:embed(?:ding(?:gemma|s)?)?|bge|e5|all-minilm)(?:$|[-_0-9])", re.I,
)

_ProviderPresets = Mapping[str, EndpointConfig]
_ProviderKeys = Mapping[tuple[str, str], str]


def _provider_detail(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}."
    # The streaming adapter suppresses the raw exception in tracebacks, but retains its type.
    underlying = (exc.__cause__ or exc.__context__) if isinstance(exc, ProviderError) else exc
    if isinstance(underlying, URLError) and not isinstance(underlying, HTTPError):
        underlying = underlying.reason
    detail = str(exc).strip() if isinstance(exc, ProviderError) else ""
    transport = ""
    if isinstance(underlying, ConnectionRefusedError):
        transport = "Connection refused."
    elif isinstance(underlying, TimeoutError):
        transport = "Connection timed out."
    elif isinstance(underlying, ConnectionError):
        transport = str(underlying).strip() or "Connection interrupted."
    elif isinstance(underlying, (OSError, HTTPException)) and not isinstance(underlying, HTTPError):
        transport = "Could not connect to the configured endpoint."
    if transport and transport.rstrip(".").casefold() not in detail.casefold():
        detail = f"{detail} {transport}".strip()
    return detail or "The provider could not complete the request."


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _cloud_url(value: object) -> str:
    url = _text(value, "Cloud planner URL", limit=512)
    parsed = urlsplit(url)
    if (
        not parsed.hostname or parsed.scheme not in {"http", "https"} or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment or "\\" in url
        or any(c.isspace() for c in url) or parsed.port == 0
        or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"})
    ):
        raise ServiceError(400, "Cloud planner URL must use HTTPS or loopback HTTP, without credentials.")
    return url.rstrip("/")


def _discovery_base_url(value: object, *, ollama: bool) -> str:
    message = ("Ollama discovery requires a loopback HTTP URL with an explicit port, without credentials, a query, or a fragment." if ollama
               else "Model discovery requires HTTPS or loopback HTTP without credentials, a query, or a fragment.")
    url = _text(value, "Provider base URL", limit=512)
    try:
        parsed = urlsplit(url)
        hostname, port = parsed.hostname, parsed.port
        if not hostname or any(c in "\\?#" or ord(c) <= 32 or ord(c) == 127 for c in url) or port == 0:
            raise ValueError
        host = f"[{hostname}]" if ":" in hostname else hostname
        if not hostname.isascii() or not re.fullmatch(re.escape(host) + r"(?::[0-9]+)?", parsed.netloc, re.I):
            raise ValueError
        if ollama:
            # Discovery may address a path prefix; only the origin is a worker URL.
            origin = endpoints.normalize_ollama_loopback_url(parsed._replace(path="").geturl())
            return origin + parsed.path.rstrip("/")
        if parsed.scheme == "http":
            if hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError
            if hostname == "localhost":
                host = "127.0.0.1"
        elif parsed.scheme != "https":
            raise ValueError
    except ValueError:
        raise ServiceError(400, message) from None
    if port is not None:
        host += f":{port}"
    return parsed._replace(netloc=host).geturl().rstrip("/")


def _local_worker_url(value: object) -> str:
    return endpoints.normalize_ollama_loopback_url(value)


def _openai_model_list_url(base_url: str) -> str:
    return endpoints.build_models_endpoint_url(base_url)


def _cloud_presets() -> dict[str, EndpointConfig]:
    from hivo.providers import (
        cerebras_orchestrator, gemini_orchestrator, groq_orchestrator, nvidia_nim_orchestrator, openrouter_orchestrator,
    )

    factories = {"groq": groq_orchestrator, "nvidia": nvidia_nim_orchestrator, "openrouter": openrouter_orchestrator,
                 "cerebras": cerebras_orchestrator, "gemini": gemini_orchestrator}
    presets = {}
    for name, spec in endpoints.CLOUD_PRESETS.items():
        url, model, key_env = spec.default_base_url, spec.default_model, spec.env_keys[-1]
        if name == "openai":
            url = os.environ.get("HIVO_CLOUD_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or url
            model = os.environ.get("HIVO_CLOUD_MODEL") or model
        factory = factories.get(name)
        presets[name] = (replace(factory(model, api_key_env=key_env), base_url=url) if factory else
                         EndpointConfig("openai_compat", url, model, api_key_env=key_env))
    return presets


def initial_provider_settings(saved: str | None, presets: _ProviderPresets) -> dict:
    """Load persisted settings or form defaults from provider presets and the environment."""
    preset = os.environ.get("HIVO_CLOUD_PRESET", "openai")
    preset = preset if preset in presets else "openai"
    cloud, local = presets[preset], ollama_worker()
    settings = json.loads(saved) if saved is not None else {
        "mode": "auto", "cloud_preset": preset,
        "cloud_planner": {"base_url": _cloud_url(cloud.base_url), "model": cloud.model},
        "ollama": {
            "base_url": _local_worker_url(os.environ.get("OLLAMA_BASE_URL") or local.base_url),
            "model": os.environ.get("HIVO_WORKER_MODEL") or os.environ.get("OLLAMA_MODEL") or local.model,
        },
    }
    settings["ollama"]["model"] = endpoints.validate_local_model_tag(settings["ollama"]["model"])
    return settings


def endpoint_key(preset: str, url: str, *, presets: _ProviderPresets, keys: _ProviderKeys) -> str | None:
    """Return the key for this exact endpoint, using environment keys only for preset URLs."""
    if preset not in presets:
        return None
    registered = keys.get((preset, url))
    return endpoints.resolve_preset_api_key(
        preset, base_url=url, in_memory_secrets={preset: registered} if registered is not None else None,
    )


def _discovery_key(preset: str, model_url: str, *, presets: _ProviderPresets, keys: _ProviderKeys) -> str | None:
    spec = endpoints.CLOUD_PRESETS.get(preset)
    if spec is None or preset not in presets:
        return None
    # Compare complete model URLs so equivalent discovery paths share only their own endpoint's key.
    candidates = [base for saved_preset, base in keys if preset == saved_preset] + [spec.default_base_url]
    for base in candidates:
        try:
            candidate = _openai_model_list_url(_discovery_base_url(base, ollama=False))
        except ServiceError:
            continue
        if candidate == model_url and (key := endpoint_key(preset, base, presets=presets, keys=keys)):
            return key
    return None


def public_provider_settings(settings: dict, *, configured: bool, keys: _ProviderKeys) -> dict:
    """Return the Studio settings view without exposing registered credentials."""
    settings = json.loads(_json(settings))
    settings["cloud_planner"]["configured"] = configured
    settings["ollama_base_url"] = settings["ollama"]["base_url"]
    settings["worker_model"] = settings["ollama"]["model"]
    settings["keys_saved"] = sorted({preset for preset, _ in keys})
    if settings["mode"] == "local_only" or (
        settings["mode"] == "auto" and settings["cloud_preset"] == "openai" and not configured
    ):
        settings["cloud_preset"] = "local_only"
    return settings


def checked_api_key(value: object) -> str:
    """Validate key text before it is stored or used in an HTTP header."""
    key = _text(value, "API key", limit=4096)
    if not key.isascii() or not key.isprintable() or any(char.isspace() for char in key):
        raise ServiceError(400, "API key contains invalid characters.")
    return key


def normalize_provider_settings(
    data: Mapping, settings: Mapping, *, presets: _ProviderPresets, stored_keys: Iterable[str],
) -> tuple[dict, str | None]:
    """Validate settings updates and return a secret-free record plus the optional key."""
    cloud = data.get("cloud_planner", data.get("orchestrator", {}))
    worker = data.get("ollama", data.get("worker", {}))
    if not isinstance(cloud, Mapping) or not isinstance(worker, Mapping):
        raise ServiceError(400, "Provider configurations must be JSON objects.")
    preset = data.get("cloud_preset", settings["cloud_preset"])
    mode = data.get("mode", settings["mode"])
    if preset == "local_only":
        preset, mode = settings["cloud_preset"], "local_only"
    elif "cloud_preset" in data and "mode" not in data:
        mode = "auto"
    if not isinstance(preset, str) or preset not in presets or mode not in ("auto", "hybrid", "local_only"):
        raise ServiceError(400, "Unknown provider preset or execution mode.")
    old_cloud, old_worker = settings["cloud_planner"], settings["ollama"]
    if preset != settings["cloud_preset"]:
        cfg = presets[preset]
        old_cloud = {"base_url": cfg.base_url, "model": cfg.model}
    key = cloud.get("api_key", data.get("api_key", data.get("cloud_api_key")))
    if key is not None:
        key = checked_api_key(key)
    url = _cloud_url(cloud.get("base_url", data.get("cloud_base_url", old_cloud["base_url"])))
    model = _text(cloud.get("model", data.get("cloud_model", old_cloud["model"])), "Cloud model", limit=240)
    worker_url = _local_worker_url(worker.get("base_url", data.get("ollama_base_url", old_worker["base_url"])))
    try:
        worker_model = endpoints.validate_local_model_tag(
            worker.get("model", data.get("worker_model", data.get("ollama_model", old_worker["model"])))
        )
    except ValueError as exc:
        raise ServiceError(400, str(exc)) from exc
    if len(worker_model) > 240:
        raise ServiceError(400, "Worker model tag is too long.")
    if any(secret and any(secret in value for value in (url, model, worker_url, worker_model))
           for secret in (*stored_keys, key)):
        raise ServiceError(400, "Do not include API keys in non-secret settings.")
    return {"mode": mode, "cloud_preset": preset, "cloud_planner": {"base_url": url, "model": model},
            "ollama": {"base_url": worker_url, "model": worker_model}}, key


def probe_provider(url: str, headers: dict | None = None, *, timeout: float = 2) -> dict:
    """Fetch bounded provider JSON without environment proxies or redirects."""
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(Request(url, headers=headers or {}), timeout=timeout) as response:
        raw = response.read(512_001)
        if len(raw) > 512_000:
            raise ValueError("Provider response exceeds the size limit.")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid diagnostic response.")
        return payload


@dataclass(frozen=True)
class _DiscoveryRequest:
    provider: str
    base_url: str
    url: str
    key: str | None = field(repr=False)
    extra_secret: str | None = field(repr=False)


def prepare_model_discovery(
    data: Mapping, settings: Mapping, *, presets: _ProviderPresets, keys: _ProviderKeys,
) -> _DiscoveryRequest:
    """Resolve the discovery URL and credentials while settings and keys are stable."""
    provider = data.get("provider_type", data.get("providerType", "ollama"))
    if provider not in ("ollama", "openai_compatible"):
        raise ServiceError(400, "Unknown model discovery provider type.")
    ollama = provider == "ollama"
    requested_key = data.get("api_key", data.get("apiKey"))
    key = None
    defaults = settings["ollama" if ollama else "cloud_planner"]
    preset = data.get("preset", settings["cloud_preset"])
    base_url = _discovery_base_url(data.get("base_url", data.get("baseUrl", defaults["base_url"])), ollama=ollama)
    url = base_url + "/api/tags" if ollama else _openai_model_list_url(base_url)
    if not ollama:
        if requested_key is not None and requested_key != "":
            key = checked_api_key(requested_key)
        elif isinstance(preset, str):
            key = _discovery_key(preset, url, presets=presets, keys=keys)
    if key and key in base_url:
        raise ServiceError(400, "Do not include API keys in the provider URL.")
    extra_secret = key or (requested_key if isinstance(requested_key, str) else None)
    return _DiscoveryRequest(provider, base_url, url, key, extra_secret)


class _Probe(Protocol):
    def __call__(self, url: str, headers: dict | None = None, *, timeout: float = 2) -> dict: ...


def discover_provider_models(
    request: _DiscoveryRequest, *, probe_fn: _Probe, redact: Callable[[str, str | None], str],
) -> dict:
    """Discover selectable models with bounded, redacted results."""
    provider = request.provider
    ollama = provider == "ollama"
    key, extra_secret = request.key, request.extra_secret
    result = {"valid": False, "provider_type": provider, "base_url": redact(request.base_url, extra_secret),
              "models": [], "error": None}
    try:
        payload = probe_fn(request.url, {"Authorization": f"Bearer {key}"} if key else None, timeout=4 if ollama else 6)
        rows = payload.get("models" if ollama else "data")
        if not isinstance(rows, list):
            raise ValueError("Invalid provider model list.")
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        detail = ("The provider returned an invalid model list." if isinstance(exc, (ValueError, RecursionError))
                  else _provider_detail(exc))
        return {**result, "error": redact(detail, extra_secret)}

    models = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = row.get("name" if ollama else "id")
        if not isinstance(ident, str) or not ident.strip() or len(ident) > 240 or not ident.isprintable():
            continue
        if ollama and _EMBEDDING_MODEL.search(ident.rsplit("/", 1)[-1].partition(":")[0]):
            continue
        display = row.get("name")
        if not isinstance(display, str) or not display.strip() or len(display) > 240 or not display.isprintable():
            display = ident
        model_id = redact(ident, extra_secret)
        if model_id and model_id not in models:
            models[model_id] = {"id": model_id, "name": redact(display, extra_secret) or model_id,
                                "provider_id": provider, "is_local": ollama, "supports_tools": True}
        if len(models) >= 2000:
            break
    return {**result, "valid": True, "models": list(models.values())}


def check_provider_health(settings: Mapping, key: str | None, *, probe_fn: _Probe) -> dict:
    """Check cloud authentication and the configured local model's availability."""
    cloud = settings["cloud_planner"]
    if settings["mode"] == "local_only" or not key:
        cloud_status = {"status": "unconfigured", "detail": "No cloud key is needed for local-only Ollama runs."}
    else:
        try:
            probe_fn(_openai_model_list_url(cloud["base_url"]), {"Authorization": f"Bearer {key}"})
            cloud_status = {"status": "ok", "detail": "Cloud planner endpoint accepted the configured key."}
        except (OSError, ValueError):
            cloud_status = {"status": "error", "detail": "Cloud planner endpoint could not be authenticated or reached."}
    ollama = settings["ollama"]
    try:
        model_rows = probe_fn(ollama["base_url"] + "/api/tags").get("models", [])
        models = [r["name"] for r in model_rows if isinstance(r, dict) and isinstance(r.get("name"), str)]
        names = {m.casefold() for m in models}
        wanted = ollama["model"].casefold()
        installed = wanted in names or (":" not in wanted and wanted + ":latest" in names)
        ollama_status = {"status": "ok" if installed else "warn", "models": models,
                         "detail": "Ollama worker is ready." if installed else "Ollama is reachable but the worker model is not installed."}
    except (OSError, ValueError, TypeError):
        ollama_status = {"status": "error", "detail": "Ollama was not reachable at its configured loopback address."}
    return {"cloud_planner": cloud_status, "ollama": ollama_status}

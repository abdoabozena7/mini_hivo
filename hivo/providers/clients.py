"""Stdlib-only OpenAI-compatible cloud client and local Ollama worker client."""

from __future__ import annotations

from contextlib import closing, suppress
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException
from ipaddress import ip_address
import json
import re
from threading import Event
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from .env import resolve_api_key
from .streaming import (
    ProviderStreamInterruptedError,
    ThinkTagStreamFilter,
    ToolCallStreamAssembler,
    _StreamFrames,
    _load_stream_json,
)
from .types import (
    EndpointConfig,
    ModelResponse,
    ProviderConfigError,
    ProviderError,
    ProviderType,
    TokenUsage,
    _GeminiReplayToolCall,
    _wire_tool_calls,
)

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_SAFE_RATE_HEADER_PREFIXES = ("x-ratelimit-", "retry-after", "x-request-id")


@dataclass(frozen=True)
class RawHttpResponse:
    status_code: int
    text: str
    headers: dict[str, str]


TransportFn = Callable[[str, dict[str, Any], dict[str, str], float], RawHttpResponse]
StreamTransportFn = Callable[[str, str, dict[str, str], bytes, float], Iterable[bytes]]


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_literal_loopback(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        return False


def _wire_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _default_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    *,
    open_url: Callable[..., Any] | None = None,
) -> RawHttpResponse:
    body = _wire_json(payload).encode("utf-8")
    req_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "MiniHivo/0.5",
        **headers,
    }
    try:
        request = Request(url, data=body, headers=req_headers, method="POST")
        response = (open_url or urlopen)(request, timeout=timeout)
    except HTTPError as exc:
        response = exc
    except ValueError:
        raise OSError("Invalid provider HTTP request.") from None
    with response as resp:
        raw_text = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in (resp.headers.items() if resp.headers else ())}
        return RawHttpResponse(int(resp.status), raw_text, resp_headers)


def extract_rate_limit_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    out: dict[str, str] = {}
    for key, val in headers.items():
        low = str(key).lower()
        if any(low.startswith(prefix) for prefix in _SAFE_RATE_HEADER_PREFIXES):
            out[low] = str(val)
    return out


def strip_think_blocks(text: str) -> tuple[str, int]:
    """Strip inline ``<think>...</think>`` sections and return ``(clean_text, stripped_chars)``."""
    if not text or "<think" not in text.lower():
        return text, 0
    removed = 0

    def _count(match: re.Match[str]) -> str:
        nonlocal removed
        removed += len(match.group(1))
        return ""

    cleaned = _THINK_BLOCK_RE.sub(_count, text)
    unclosed = _UNCLOSED_THINK_RE.search(cleaned)
    if unclosed:
        removed += len(unclosed.group(0))
        cleaned = cleaned[: unclosed.start()]
    return cleaned.strip(), removed


def _reported_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _raw_tool_calls_valid(raw_calls: Any, wire_format: ProviderType) -> bool | None:
    if raw_calls is None or raw_calls == []:
        return None
    if not isinstance(raw_calls, list):
        return False
    ids: set[str] = set()
    for call in raw_calls:
        fn = call.get("function") if isinstance(call, Mapping) else None
        if not isinstance(fn, Mapping) or _reported_string(fn.get("name")) is None:
            return False
        args = fn.get("arguments")
        if wire_format == "openai_compat":
            call_id = _reported_string(call.get("id"))
            if call_id is None or call_id in ids or call.get("type") != "function" or not isinstance(args, str):
                return False
            ids.add(call_id)
        elif not isinstance(args, Mapping):
            return False
    return True


def normalize_tool_calls(raw_calls: Any) -> tuple[dict[str, Any], ...]:
    """Normalize OpenAI/Ollama tool calls so ``function.arguments`` is parsed when valid JSON."""
    return _normalize_tool_calls(raw_calls)


def _normalize_tool_calls(
    raw_calls: Any, *, replay_owner: object | None = None
) -> tuple[dict[str, Any], ...]:
    if isinstance(raw_calls, dict):
        raw_calls = [raw_calls]
    if not isinstance(raw_calls, list):
        return ()

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(fn.get("name") or item.get("name") or "").strip()
        if not name:
            continue
        call_id = str(item.get("id") or f"call_{idx + 1}")
        raw_args = fn.get("arguments") if "arguments" in fn else item.get("arguments", {})
        if isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                parsed_args: Any = {}
            else:
                try:
                    parsed_args = json.loads(stripped)
                except json.JSONDecodeError:
                    # Preserve raw malformed JSON so ToolProtocolAdapter emits a self-correcting error.
                    parsed_args = raw_args
        elif raw_args is None:
            parsed_args = {}
        else:
            parsed_args = raw_args
        call = {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": parsed_args},
        }
        if replay_owner is not None:
            extra = item.get("extra_content")
            google = extra.get("google") if isinstance(extra, Mapping) else None
            signature = _reported_string(google.get("thought_signature")) if isinstance(google, Mapping) else None
            if signature is not None:
                call = _GeminiReplayToolCall(call, replay_owner, signature)
        normalized.append(call)
    return tuple(normalized)


def _coerce_int_opt(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _openai_usage(raw_usage: Any) -> TokenUsage:
    usage = raw_usage if isinstance(raw_usage, Mapping) else {}
    completion = usage.get("completion_tokens_details")
    prompt = usage.get("prompt_tokens_details")
    return TokenUsage(
        prompt_tokens=_coerce_int_opt(usage.get("prompt_tokens")),
        completion_tokens=_coerce_int_opt(usage.get("completion_tokens")),
        total_tokens=_coerce_int_opt(usage.get("total_tokens")),
        reasoning_tokens=_coerce_int_opt(completion.get("reasoning_tokens")) if isinstance(completion, Mapping) else None,
        cached_tokens=_coerce_int_opt(prompt.get("cached_tokens")) if isinstance(prompt, Mapping) else None,
    )


def _ollama_usage(body: Mapping[str, Any]) -> TokenUsage:
    prompt = _coerce_int_opt(body.get("prompt_eval_count"))
    completion = _coerce_int_opt(body.get("eval_count"))
    return TokenUsage(prompt, completion, prompt + completion if prompt is not None and completion is not None else None)


_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)\b", re.IGNORECASE)


def _parse_duration_seconds(raw: str | None) -> float | None:
    """Parse plain seconds ('3', '2.5') or Go-style durations ('24.917s', '1m5.2s', '500ms')."""
    if not raw:
        return None
    text = raw.strip()
    try:
        val = float(text)
        return val if val > 0 else None
    except ValueError:
        pass
    matches = _DURATION_PART_RE.findall(text)
    if not matches:
        return None
    total = 0.0
    for num_str, unit in matches:
        num = float(num_str)
        u = unit.lower()
        if u == "ms":
            total += num / 1000.0
        elif u == "s":
            total += num
        elif u == "m":
            total += num * 60.0
        elif u == "h":
            total += num * 3600.0
    return total if total > 0 else None


def _parse_retry_after(headers: Mapping[str, str], default_sec: float, *, status_code: int = 429) -> float:
    retry_after = _parse_duration_seconds(headers.get("retry-after"))
    if retry_after is not None:
        return min(retry_after, 60.0)
    if status_code == 429:
        # Prefer token-window reset (typically seconds on TPM caps like Groq 8K TPM).
        for key in ("x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
            reset_sec = _parse_duration_seconds(headers.get(key))
            if reset_sec is not None and reset_sec <= 60.0:
                return min(reset_sec + 0.25, 60.0)
    return default_sec


def _remaining_budget(
    deadline_monotonic: float | None,
    provider_type: ProviderType,
    *,
    phase: str,
    reserve: float = 0.0,
) -> float | None:
    if deadline_monotonic is None:
        return None
    remaining = deadline_monotonic - time.monotonic() - reserve
    if remaining <= 0:
        raise ProviderError(
            f"Run deadline exceeded {phase}.",
            provider_type=provider_type,
            deadline_exceeded=True,
        ) from None
    return remaining


def _is_timeout(exc: BaseException) -> bool:
    return any(
        isinstance(error.reason if isinstance(error, URLError) else error, TimeoutError)
        for error in (exc, exc.__cause__)
    )


def _post_with_retries(
    config: EndpointConfig,
    transport: TransportFn,
    sleep: Callable[[float], None],
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    deadline_monotonic: float | None,
) -> tuple[RawHttpResponse, float]:
    provider_type = config.provider_type
    cloud = provider_type == "openai_compat"
    label = "Cloud provider" if cloud else "Ollama"
    attempt = 0
    while True:
        remaining = _remaining_budget(deadline_monotonic, provider_type, phase="before provider request")
        timeout = config.timeout_sec if remaining is None else min(config.timeout_sec, remaining)
        t0 = time.perf_counter()
        try:
            response = transport(url, payload, headers, timeout)
        except (OSError, HTTPException) as exc:
            _remaining_budget(deadline_monotonic, provider_type, phase="during provider request")
            failure = "request timed out" if _is_timeout(exc) else "transport error"
            error = ProviderError(f"{label} {failure}.", retryable=True, provider_type=provider_type)
            response = None
        else:
            # A socket timeout is not a wall-clock budget. Never accept a late reply.
            _remaining_budget(deadline_monotonic, provider_type, phase="while waiting for provider response")
            if response.status_code == 200:
                return response, (time.perf_counter() - t0) * 1000.0
            error = ProviderError(
                f"{label} HTTP {response.status_code}.",
                status_code=response.status_code,
                retryable=response.status_code in _RETRYABLE_STATUS_CODES,
                provider_type=provider_type,
            )

        if not error.retryable or attempt >= config.max_retries:
            raise error
        delay = config.retry_backoff_sec * (2 ** attempt if cloud else attempt + 1)
        if cloud and response is not None:
            delay = _parse_retry_after(response.headers, delay, status_code=response.status_code)
        remaining = _remaining_budget(
            deadline_monotonic, provider_type, phase="during provider retry backoff", reserve=0.05
        )
        if remaining is not None:
            delay = min(delay, remaining)
        if delay > 0:
            sleep(delay)
        attempt += 1


def _decode_success(response: RawHttpResponse, provider_type: ProviderType) -> Mapping[str, Any]:
    try:
        body = json.loads(response.text)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, Mapping):
        raise ProviderError(
            "Provider returned an invalid JSON object (HTTP 200).",
            status_code=200,
            provider_type=provider_type,
        )
    return body


def _prepare_wire_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    wire_format: ProviderType,
    replay_owner: object | None = None,
) -> list[dict[str, Any]]:
    """Serialize canonical messages into OpenAI-compatible or Ollama wire format."""
    prepared: list[dict[str, Any]] = []
    for raw in messages:
        msg: dict[str, Any] = {
            "role": str(raw.get("role", "user")),
            "content": "" if raw.get("content") is None else str(raw.get("content")),
        }
        if raw.get("role") == "tool":
            if wire_format == "openai_compat":
                msg["tool_call_id"] = str(raw.get("tool_call_id") or "call_1")
                if raw.get("name"):
                    msg["name"] = str(raw["name"])
            elif name := raw.get("tool_name") or raw.get("name"):
                msg["tool_name"] = str(name)
        elif raw.get("role") == "assistant" and raw.get("tool_calls"):
            calls = _wire_tool_calls(raw["tool_calls"], wire_format=wire_format, replay_owner=replay_owner)
            if calls:
                msg["tool_calls"] = calls
        prepared.append(msg)
    return prepared


def _stream_opener(url: str, *, local: bool, headers: Mapping[str, str]) -> Callable[..., Any]:
    if local and _is_literal_loopback(url):
        return build_opener(ProxyHandler({}), _RejectRedirects()).open
    if any(key.lower() == "authorization" for key in headers):
        return build_opener(_RejectRedirects()).open
    return urlopen


def _default_stream_transport(
    url: str, method: str, headers: dict[str, str], body: bytes, timeout: float,
    *, open_url: Callable[..., Any], rate_headers: dict[str, str],
) -> Iterator[bytes]:
    request = Request(url, data=body, headers=headers, method=method)
    with open_url(request, timeout=timeout) as response:
        if response.status != 200:
            raise HTTPError(url, response.status, "", response.headers, None)
        rate_headers.update(extract_rate_limit_headers(response.headers))
        read = getattr(response, "read1", None) or response.read
        while chunk := read(1024):
            yield chunk


class _StreamReply:
    def __init__(self, config: EndpointConfig, on_text_delta: Callable[[str], None] | None) -> None:
        self.config = config
        self.cloud = config.provider_type == "openai_compat"
        self.frames = _StreamFrames(sse=self.cloud)
        self.thinking = ThinkTagStreamFilter(self._emit)
        self.tools = ToolCallStreamAssembler(config.provider_type)
        self.visible: list[str] = []
        self.on_text_delta = on_text_delta
        self.emitted_any_delta = False
        self.separate_reasoning_chars = 0
        self.reported_model: str | None = None
        self.reported_role: str | None = None
        self.finish_reason = ""
        self.usage = TokenUsage()
        self.done = False

    def interrupted(self, message: str, *, deadline_exceeded: bool = False) -> ProviderStreamInterruptedError:
        return ProviderStreamInterruptedError(
            message, partial_text="".join(self.visible), provider_type=self.config.provider_type,
            deadline_exceeded=deadline_exceeded,
        )

    def feed(self, chunk: bytes, check_budget: Callable[[], float | None], *, final: bool = False) -> bool:
        try:
            records = self.frames.feed(chunk, final=final)
        except (UnicodeDecodeError, TypeError):
            raise self.interrupted("Provider stream contained invalid UTF-8 bytes.") from None
        for record in records:
            check_budget()
            self._accept(record)
            check_budget()
            if self.done:
                break
        return self.done

    def _accept(self, record: str) -> None:
        if self.cloud and record.strip() == "[DONE]":
            self.done = True
            return
        try:
            body = _load_stream_json(record)
        except (ValueError, RecursionError):
            raise self.interrupted("Provider stream contained invalid JSON.") from None
        if not isinstance(body, Mapping):
            raise self.interrupted("Provider stream contained a non-object JSON record.")
        if body.get("error") is not None:
            raise self.interrupted("Provider reported an error while streaming.")
        self.reported_model = _reported_string(body.get("model")) or self.reported_model
        if self.cloud:
            if isinstance(body.get("usage"), Mapping):
                self.usage = _openai_usage(body["usage"])
            choices = body.get("choices")
            if choices is None:
                return
            if not isinstance(choices, list) or not all(isinstance(choice, Mapping) for choice in choices):
                raise self.interrupted("Provider stream contained invalid choices.")
            choice = next((choice for i, choice in enumerate(choices) if choice.get("index", i) == 0), None)
            if choice is None:
                return
            message = choice.get("delta")
            finish = _reported_string(choice.get("finish_reason"))
        else:
            message = body.get("message")
            self.done = body.get("done") is True
            finish = (_reported_string(body.get("done_reason")) or "stop") if self.done else None
            if "prompt_eval_count" in body or "eval_count" in body:
                self.usage = _ollama_usage(body)
        if finish:
            if self.finish_reason and self.finish_reason != finish:
                raise self.interrupted("Provider stream reported conflicting finish reasons.")
            self.finish_reason = finish
        if message is None:
            return
        if not isinstance(message, Mapping):
            raise self.interrupted("Provider stream contained an invalid message delta.")
        self.reported_role = _reported_string(message.get("role")) or self.reported_role
        reasoning, thinking = message.get("reasoning_content"), message.get("thinking")
        primary, fallback = (reasoning, thinking) if self.cloud else (thinking, reasoning)
        self.separate_reasoning_chars += len(str(primary or message.get("reasoning") or fallback or ""))
        self.tools.add(message.get("tool_calls"))
        content = message.get("content")
        if content is not None:
            self.thinking.feed(content if isinstance(content, str) else _wire_json(content))

    def _emit(self, visible: str) -> None:
        self.visible.append(visible)
        if self.on_text_delta is not None:
            self.emitted_any_delta = True
            self.on_text_delta(visible)

    def response(
        self, latency_ms: float, rate_headers: dict[str, str], replay_owner: object | None,
    ) -> ModelResponse:
        if not self.done:
            raise self.interrupted("Provider stream ended before its completion marker.")
        visible = "".join(self.visible)
        calls = self.tools.finalize(finish_reason=self.finish_reason, partial_text=visible, replay_owner=replay_owner)
        visible += self.thinking.finish()
        return ModelResponse(
            role=self.reported_role or "assistant",
            content=visible.strip() if self.thinking.had_inline_think else visible,
            tool_calls=calls,
            reasoning_chars=self.thinking.reasoning_chars + self.separate_reasoning_chars,
            finish_reason=self.finish_reason,
            usage=self.usage,
            latency_ms=latency_ms,
            model=self.reported_model or self.config.model,
            provider_type=self.config.provider_type,
            rate_limit_headers=rate_headers if self.cloud else {},
            reported_model=self.reported_model,
            reported_role=self.reported_role,
            raw_tool_calls_valid=True if calls else None,
        )


class _StreamRequestError(ProviderError):
    """Transport failure before any stream bytes arrived; may be retryable."""


def _read_stream_chunks(
    transport: StreamTransportFn, url: str, headers: dict[str, str], body: bytes, timeout: float,
    *, reply: _StreamReply, check_budget: Callable[[], float | None], rate_headers: dict[str, str],
) -> Iterator[bytes]:
    source = iterator = None
    started = False
    try:
        check_budget()
        source = transport(url, "POST", headers, body, timeout)
        iterator = iter(source)
        while True:
            check_budget()
            try:
                chunk = next(iterator)
            except StopIteration:
                check_budget()
                return
            check_budget()
            if chunk:
                started = True
                yield chunk
    except HTTPError as exc:
        with suppress(OSError, HTTPException):
            exc.close()
        check_budget()
        if started:
            raise reply.interrupted("Provider HTTP stream was interrupted.") from None
        rate_headers.update(extract_rate_limit_headers(exc.headers))
        raise _StreamRequestError(
            f"Provider stream HTTP {exc.code}.", status_code=exc.code,
            retryable=exc.code in _RETRYABLE_STATUS_CODES, provider_type=reply.config.provider_type,
        ) from None
    except (OSError, HTTPException, ValueError) as exc:
        check_budget()
        failure = "timed out" if _is_timeout(exc) else "failed"
        if started:
            raise reply.interrupted(f"Provider stream read {failure}.") from None
        raise _StreamRequestError(
            f"Provider stream request {failure}.", retryable=not isinstance(exc, ValueError),
            provider_type=reply.config.provider_type,
        ) from None
    finally:
        for resource in (source,) if source is iterator else (iterator, source):
            close = getattr(resource, "close", None)
            if callable(close):
                with suppress(OSError, HTTPException):
                    close()


def _chat_stream(
    config: EndpointConfig, transport: StreamTransportFn | None, sleep: Callable[[float], None],
    url: str, payload: dict[str, Any], headers: dict[str, str], *,
    deadline_monotonic: float | None, on_text_delta: Callable[[str], None] | None,
    cancel_event: Event | None, replay_owner: object | None = None,
) -> ModelResponse:
    cloud = config.provider_type == "openai_compat"
    headers = {
        "Accept": "text/event-stream" if cloud else "application/x-ndjson",
        "Content-Type": "application/json",
        "User-Agent": "MiniHivo/0.5",
        **headers,
    }
    body = _wire_json(payload).encode("utf-8")
    for attempt in range(config.max_retries + 1):
        reply = _StreamReply(config, on_text_delta)
        rate_headers: dict[str, str] = {}

        def check_budget() -> float | None:
            if cancel_event is not None and cancel_event.is_set():
                raise reply.interrupted("Provider stream was cancelled.")
            if deadline_monotonic is None:
                return None
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise reply.interrupted("Run deadline exceeded while streaming.", deadline_exceeded=True)
            return remaining

        remaining = check_budget()
        timeout = config.timeout_sec if remaining is None else min(config.timeout_sec, remaining)
        open_stream = transport if transport is not None else partial(
            _default_stream_transport, open_url=_stream_opener(url, local=not cloud, headers=headers),
            rate_headers=rate_headers,
        )
        started = time.perf_counter()
        try:
            with closing(_read_stream_chunks(
                open_stream, url, headers, body, timeout, reply=reply, check_budget=check_budget,
                rate_headers=rate_headers,
            )) as chunks:
                for chunk in chunks:
                    if reply.feed(chunk, check_budget):
                        break
                else:
                    reply.feed(b"", check_budget, final=True)
        except _StreamRequestError as exc:
            if reply.emitted_any_delta or not exc.retryable or attempt == config.max_retries:
                raise
            delay = config.retry_backoff_sec * (2 ** attempt if cloud else attempt + 1)
            if cloud and exc.status_code is not None:
                delay = _parse_retry_after(rate_headers, delay, status_code=exc.status_code)
            remaining = check_budget()
            if remaining is not None:
                delay = min(delay, remaining)
            if delay > 0:
                sleep(delay)
            continue
        check_budget()
        result = reply.response((time.perf_counter() - started) * 1000.0, rate_headers, replay_owner)
        check_budget()
        return result
    raise AssertionError("Unreachable provider retry state.")


class OpenAICompatClient:
    """Thin OpenAI-compatible ``/chat/completions`` client for cloud orchestrators."""

    def __init__(
        self,
        config: EndpointConfig,
        *,
        api_key: str | None = None,
        dotenv_path: str | None = None,
        transport: TransportFn | None = None,
        stream_transport: StreamTransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if config.provider_type != "openai_compat":
            raise ProviderConfigError(
                f"OpenAICompatClient requires provider_type='openai_compat', got {config.provider_type!r}"
            )
        self.config = config
        self._explicit_api_key = api_key
        self._dotenv_path = dotenv_path
        self._transport = transport or _default_post_json
        self._sleep = sleep_fn
        self._stream_transport = stream_transport
        self._replay_owner = object()

    def _auth_headers(self) -> dict[str, str]:
        key = (
            self._explicit_api_key
            if self._explicit_api_key is not None
            else resolve_api_key(self.config.api_key_env, dotenv_path=self._dotenv_path)
        )
        headers = dict(self.config.extra_headers)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _build_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        think: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": _prepare_wire_messages(
                messages, wire_format="openai_compat", replay_owner=self._replay_owner
            ),
            "temperature": self.config.temperature if temperature is None else float(temperature),
            "max_tokens": self.config.max_tokens if max_tokens is None else int(max_tokens),
            "stream": False,
        }
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = "auto"

        effective_think = self.config.think if think is None else bool(think)
        if effective_think:
            if self.config.reasoning_format:
                payload["reasoning_format"] = self.config.reasoning_format
            if self.config.reasoning_effort:
                payload["reasoning_effort"] = self.config.reasoning_effort

        if response_format is not None:
            mode = self.config.structured_mode
            if mode == "json_schema":
                if "type" in response_format and response_format.get("type") in {"json_schema", "json_object"}:
                    payload["response_format"] = dict(response_format)
                else:
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "structured_response",
                            "strict": True,
                            "schema": dict(response_format),
                        },
                    }
            elif mode == "json_object":
                payload["response_format"] = {"type": "json_object"}
            # mode == "prompt": rely on prompt instructions + caller JSON validation

        for key, value in self.config.extra_body:
            payload[key] = value
        return payload

    def serialized_history_chars(self, messages: Sequence[Mapping[str, Any]]) -> int:
        """Return the JSON character count of the history actually sent to this endpoint."""
        return len(_wire_json(self._build_payload(messages)["messages"]))

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        think: bool | None = None,
        deadline_monotonic: float | None = None,
    ) -> ModelResponse:
        url = f"{self.config.base_url}/chat/completions"
        headers = self._auth_headers()
        payload = self._build_payload(
            messages,
            tools=tools,
            response_format=response_format,
            temperature=temperature,
            max_tokens=max_tokens,
            think=think,
        )

        resp, latency_ms = _post_with_retries(
            self.config, self._transport, self._sleep, url, payload, headers, deadline_monotonic
        )
        result = self._parse_success(
            _decode_success(resp, "openai_compat"),
            latency_ms=latency_ms,
            rate_headers=extract_rate_limit_headers(resp.headers),
        )
        _remaining_budget(deadline_monotonic, "openai_compat", phase="while decoding provider response")
        return result

    def chat_stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_schema: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        deadline_monotonic: float | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        cancel_event: Event | None = None,
    ) -> ModelResponse:
        """Stream visible text; return tool calls only after the terminal SSE event."""
        payload = self._build_payload(
            messages, tools=tools, response_format=response_schema, temperature=temperature, max_tokens=max_tokens,
        )
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})
        return _chat_stream(
            self.config, self._stream_transport, self._sleep, f"{self.config.base_url}/chat/completions",
            payload, self._auth_headers(), deadline_monotonic=deadline_monotonic, on_text_delta=on_text_delta,
            cancel_event=cancel_event, replay_owner=self._replay_owner,
        )

    def _parse_success(
        self,
        body: Mapping[str, Any],
        *,
        latency_ms: float,
        rate_headers: dict[str, str],
    ) -> ModelResponse:
        if body.get("error"):
            raise ProviderError(
                "Cloud provider returned an error object (HTTP 200).",
                status_code=200,
                retryable=False,
                provider_type="openai_compat",
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise ProviderError(
                "Cloud provider response missing choices[0].",
                status_code=200,
                retryable=False,
                provider_type="openai_compat",
            )
        choice = choices[0]
        msg = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}

        raw_content = msg.get("content")
        if raw_content is None:
            content_str = ""
        elif isinstance(raw_content, str):
            content_str = raw_content
        else:
            content_str = json.dumps(raw_content, ensure_ascii=False)

        clean_content, inline_think_chars = strip_think_blocks(content_str)
        separate_reasoning = (
            msg.get("reasoning_content")
            or msg.get("reasoning")
            or msg.get("thinking")
            or ""
        )
        reasoning_chars = inline_think_chars + len(str(separate_reasoning))
        raw_calls = msg.get("tool_calls")
        tool_calls = _normalize_tool_calls(raw_calls, replay_owner=self._replay_owner)
        reported_model = _reported_string(body.get("model"))
        reported_role = _reported_string(msg.get("role"))

        usage = _openai_usage(body.get("usage"))
        return ModelResponse(
            role=reported_role or "assistant",
            content=clean_content,
            tool_calls=tool_calls,
            reasoning_chars=reasoning_chars,
            finish_reason=_reported_string(choice.get("finish_reason")) or "",
            usage=usage,
            latency_ms=latency_ms,
            model=reported_model or self.config.model,
            provider_type="openai_compat",
            raw_status=200,
            rate_limit_headers=rate_headers,
            reported_model=reported_model,
            reported_role=reported_role,
            raw_tool_calls_valid=_raw_tool_calls_valid(raw_calls, "openai_compat"),
        )


class OllamaClient:
    """Thin local Ollama ``/api/chat`` client enforcing 4 GB VRAM-safe worker defaults."""

    def __init__(
        self,
        config: EndpointConfig,
        *,
        transport: TransportFn | None = None,
        stream_transport: StreamTransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if config.provider_type != "ollama":
            raise ProviderConfigError(
                f"OllamaClient requires provider_type='ollama', got {config.provider_type!r}"
            )
        self.config = config
        if transport is not None:
            self._transport = transport
        elif _is_literal_loopback(config.base_url):
            opener = build_opener(ProxyHandler({}), _RejectRedirects())
            self._transport = partial(_default_post_json, open_url=opener.open)
        else:
            self._transport = _default_post_json
        self._sleep = sleep_fn
        self._stream_transport = stream_transport

    def _build_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        think: bool | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "temperature": self.config.temperature if temperature is None else float(temperature),
            "num_predict": self.config.max_tokens if max_tokens is None else int(max_tokens),
        }
        if self.config.num_ctx is not None:
            options["num_ctx"] = int(self.config.num_ctx)

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": _prepare_wire_messages(messages, wire_format="ollama"),
            "stream": False,
            "think": self.config.think if think is None else bool(think),
            "options": options,
        }
        if self.config.keep_alive:
            payload["keep_alive"] = self.config.keep_alive
        if tools:
            payload["tools"] = list(tools)
        if response_format is not None:
            payload["format"] = (
                dict(response_format) if isinstance(response_format, Mapping) else response_format
            )
        for key, value in self.config.extra_body:
            payload[key] = value
        return payload

    def serialized_history_chars(self, messages: Sequence[Mapping[str, Any]]) -> int:
        """Return the JSON character count of the history actually sent to this endpoint."""
        return len(_wire_json(self._build_payload(messages)["messages"]))

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        think: bool | None = None,
        deadline_monotonic: float | None = None,
    ) -> ModelResponse:
        url = f"{self.config.base_url}/api/chat"
        headers = dict(self.config.extra_headers)
        payload = self._build_payload(
            messages,
            tools=tools,
            response_format=response_format,
            temperature=temperature,
            max_tokens=max_tokens,
            think=think,
        )

        resp, latency_ms = _post_with_retries(
            self.config, self._transport, self._sleep, url, payload, headers, deadline_monotonic
        )
        result = self._parse_success(_decode_success(resp, "ollama"), latency_ms=latency_ms)
        _remaining_budget(deadline_monotonic, "ollama", phase="while decoding provider response")
        return result

    def chat_stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_schema: Mapping[str, Any] | str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        deadline_monotonic: float | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        cancel_event: Event | None = None,
    ) -> ModelResponse:
        """Stream visible text; return tool calls only once Ollama reports done."""
        payload = self._build_payload(
            messages, tools=tools, response_format=response_schema, temperature=temperature, max_tokens=max_tokens,
        )
        payload["stream"] = True
        return _chat_stream(
            self.config, self._stream_transport, self._sleep, f"{self.config.base_url}/api/chat",
            payload, dict(self.config.extra_headers), deadline_monotonic=deadline_monotonic,
            on_text_delta=on_text_delta, cancel_event=cancel_event,
        )

    def _parse_success(self, body: Mapping[str, Any], *, latency_ms: float) -> ModelResponse:
        if body.get("error"):
            raise ProviderError(
                "Ollama returned an error object (HTTP 200).",
                status_code=200,
                retryable=False,
                provider_type="ollama",
            )
        msg = body.get("message") if isinstance(body.get("message"), Mapping) else {}
        raw_content = msg.get("content")
        if raw_content is None:
            content_str = ""
        elif isinstance(raw_content, str):
            content_str = raw_content
        else:
            content_str = json.dumps(raw_content, ensure_ascii=False)

        clean_content, inline_think_chars = strip_think_blocks(content_str)
        separate_thinking = msg.get("thinking") or msg.get("reasoning") or ""
        reasoning_chars = inline_think_chars + len(str(separate_thinking))
        raw_calls = msg.get("tool_calls")
        tool_calls = normalize_tool_calls(raw_calls)
        reported_model = _reported_string(body.get("model"))
        reported_role = _reported_string(msg.get("role"))
        done = body.get("done")
        finish_reason = (
            "incomplete" if done is False else
            _reported_string(body.get("done_reason")) or ("stop" if done is True else "")
        )

        return ModelResponse(
            role=reported_role or "assistant",
            content=clean_content,
            tool_calls=tool_calls,
            reasoning_chars=reasoning_chars,
            finish_reason=finish_reason,
            usage=_ollama_usage(body),
            latency_ms=latency_ms,
            model=reported_model or self.config.model,
            provider_type="ollama",
            raw_status=200,
            rate_limit_headers={},
            reported_model=reported_model,
            reported_role=reported_role,
            raw_tool_calls_valid=_raw_tool_calls_valid(raw_calls, "ollama"),
        )


ModelClient = OpenAICompatClient | OllamaClient


def create_client(
    config: EndpointConfig,
    *,
    api_key: str | None = None,
    dotenv_path: str | None = None,
    transport: TransportFn | None = None,
    stream_transport: StreamTransportFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ModelClient:
    """Create the appropriate provider client strictly from ``EndpointConfig``."""
    if config.provider_type == "openai_compat":
        return OpenAICompatClient(
            config,
            api_key=api_key,
            dotenv_path=dotenv_path,
            transport=transport,
            stream_transport=stream_transport,
            sleep_fn=sleep_fn,
        )
    if config.provider_type == "ollama":
        return OllamaClient(config, transport=transport, stream_transport=stream_transport, sleep_fn=sleep_fn)
    raise ProviderConfigError(f"Unsupported provider_type: {config.provider_type!r}")


def probe_endpoint_health(config: EndpointConfig, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Return metadata-route health without generating; ``model_present`` is Ollama-only."""
    local = config.provider_type == "ollama"
    report: dict[str, Any] = {
        "ok": False, "provider_type": config.provider_type, "model": config.model,
        "status_code": None, "model_present": None, "error": None,
    }
    try:
        headers = dict(config.extra_headers) if local else OpenAICompatClient(config)._auth_headers()
        url = f"{config.base_url}/api/tags" if local else f"{config.base_url}/models"
        request = Request(url, headers={"Accept": "application/json", **headers}, method="GET")
        open_url = _stream_opener(url, local=local, headers=headers)
        with open_url(request, timeout=timeout_sec) as response:
            report["status_code"] = response.status
            if response.status != 200:
                report["error"] = f"Provider HTTP {response.status}."
                return report
            body = _load_stream_json(response.read().decode("utf-8"))
    except ProviderConfigError as exc:
        report["error"] = str(exc)
        return report
    except HTTPError as exc:
        with suppress(OSError, HTTPException):
            exc.close()
        report.update(status_code=exc.code, error=f"Provider HTTP {exc.code}.")
        return report
    except (OSError, HTTPException):
        report["error"] = "Provider health request failed."
        return report
    except (ValueError, RecursionError):
        report["error"] = "Invalid provider health response or request."
        return report

    models = body.get("models" if local else "data") if isinstance(body, Mapping) else None
    if not isinstance(models, list) or body.get("error") is not None:
        report["error"] = "Provider health response did not contain a model list."
    elif local:
        def with_default_tag(name: str) -> str:
            return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"

        requested = with_default_tag(config.model)
        models_found = any(
            isinstance(name, str) and with_default_tag(name) == requested
            for item in models if isinstance(item, Mapping) for name in (item.get("name"), item.get("model"))
        )
        report.update(ok=models_found, model_present=models_found)
        if not models_found:
            report["error"] = "Configured Ollama model is not listed."
    else:
        report["ok"] = True
    return report

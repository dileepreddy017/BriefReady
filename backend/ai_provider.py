import json
import math
import os
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-oss-20b"
DEFAULT_OPENROUTER_TIMEOUT_SECONDS = 15


class AIProviderError(Exception):
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        error_category: str | None = None,
        provider_error_type: str | None = None,
        provider_error_code: str | None = None,
        provider_error_message: str | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_category = error_category
        self.provider_error_type = provider_error_type
        self.provider_error_code = provider_error_code
        self.provider_error_message = provider_error_message


def _sanitize_provider_value(
    value: Any,
    api_key: str,
    request_contents: tuple[str, ...],
    limit: int,
) -> str | None:
    if not isinstance(value, str):
        return None
    for private_value in (api_key, *request_contents):
        if private_value:
            value = value.replace(private_value, "[redacted]")
    value = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", value)
    value = re.sub(r"(?i)\bsk-or-v1-[a-z0-9]+", "[redacted]", value)
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    return " ".join(value.split())[:limit] or None


def _read_provider_error(
    error: HTTPError,
    api_key: str,
    request_contents: tuple[str, ...],
) -> tuple[str | None, str | None, str | None]:
    try:
        response_body = error.read(8192)
        response_data: Any = json.loads(response_body)
    except (AttributeError, OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None, None, None

    error_data = response_data.get("error") if isinstance(response_data, dict) else None
    if not isinstance(error_data, dict):
        return None, None, None
    return (
        _sanitize_provider_value(error_data.get("type"), api_key, request_contents, 100),
        _sanitize_provider_value(error_data.get("code"), api_key, request_contents, 100),
        _sanitize_provider_value(
            error_data.get("message"),
            api_key,
            request_contents,
            500,
        ),
    )


def _is_unsupported_model(
    status_code: int,
    provider_error_code: str | None,
    provider_error_message: str | None,
) -> bool:
    if status_code not in (400, 404, 422):
        return False
    details = " ".join((provider_error_code or "", provider_error_message or "")).casefold()
    return any(
        marker in details
        for marker in (
            "model_not_found",
            "model_not_available",
            "model_decommissioned",
            "unsupported_model",
            "model_not_supported",
            "model is not supported",
            "model not found",
            "model does not exist",
            "model is unavailable",
            "model unavailable",
            "model is not available",
        )
    ) or bool(
        re.search(
            r"\bmodel\b.{0,80}\b(?:not found|not available|unsupported|"
            r"does not exist|doesn't exist|decommissioned)\b",
            details,
        )
    )


def _http_error(
    error: HTTPError,
    api_key: str,
    request_contents: tuple[str, ...],
) -> AIProviderError:
    provider_error_type, provider_error_code, provider_error_message = (
        _read_provider_error(error, api_key, request_contents)
    )
    if error.code == 401:
        category = "authentication"
        message = "OpenRouter rejected the API key"
    elif error.code == 403:
        category = "permission"
        message = "OpenRouter API key lacks permission for this request"
    elif error.code == 429:
        category = "rate_limit"
        message = "OpenRouter rate limit reached"
    elif _is_unsupported_model(
        error.code,
        provider_error_code,
        provider_error_message,
    ):
        category = "unsupported_model"
        message = "OpenRouter model is unavailable or unsupported"
    elif error.code in (400, 422):
        category = "malformed_request"
        message = "OpenRouter rejected a malformed request"
    elif 500 <= error.code <= 599:
        category = "service_unavailable"
        message = "OpenRouter service is temporarily unavailable"
    else:
        category = "api_error"
        message = f"OpenRouter API request failed (HTTP {error.code})"
    return AIProviderError(
        message,
        status_code=error.code,
        error_category=category,
        provider_error_type=provider_error_type,
        provider_error_code=provider_error_code,
        provider_error_message=provider_error_message,
    )


def is_configured() -> bool:
    return bool(os.getenv("OPENROUTER_API_KEY", "").strip())


def get_model() -> str:
    model = os.getenv("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip()
    if not model:
        raise AIProviderError("OpenRouter model is not configured")
    return model


def _get_timeout() -> float:
    try:
        timeout = float(os.getenv(
            "OPENROUTER_TIMEOUT_SECONDS",
            str(DEFAULT_OPENROUTER_TIMEOUT_SECONDS),
        ))
    except ValueError as exc:
        raise AIProviderError("OpenRouter timeout configuration is invalid") from exc
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 120:
        raise AIProviderError("OpenRouter timeout configuration is invalid")
    return timeout


def _retry_delay(error: HTTPError) -> float | None:
    if error.code not in (429, 503):
        return None
    retry_after = error.headers.get("Retry-After") if error.headers else None
    if retry_after is None:
        return 0.2 if error.code == 503 else None
    try:
        delay = float(retry_after)
    except ValueError:
        return None
    return delay if 0 <= delay <= 1 else None


def _response_content(response_body: bytes) -> str:
    try:
        response_data: Any = json.loads(response_body)
        content = response_data["choices"][0]["message"]["content"]
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        IndexError,
        TypeError,
    ) as exc:
        raise AIProviderError("OpenRouter returned an invalid API response") from exc
    if not isinstance(content, str) or not content.strip():
        raise AIProviderError("OpenRouter returned an empty response")
    return content


def generate_json_completion(
    system_prompt: str,
    user_prompt: str,
    schema_name: str,
    schema: dict[str, Any],
) -> str:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise AIProviderError("OpenRouter API key is not configured")
    model = get_model()
    timeout = _get_timeout()
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": schema,
            },
        },
    }).encode("utf-8")
    request = Request(
        OPENROUTER_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    for attempt in range(2):
        try:
            with urlopen(request, timeout=timeout) as response:
                return _response_content(response.read())
        except HTTPError as exc:
            delay = _retry_delay(exc) if attempt == 0 else None
            if delay is not None:
                time.sleep(delay)
                continue
            raise _http_error(
                exc,
                api_key,
                (system_prompt, user_prompt),
            ) from exc
        except TimeoutError as exc:
            raise AIProviderError("OpenRouter request timed out") from exc
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise AIProviderError("OpenRouter request timed out") from exc
            raise AIProviderError("OpenRouter service is unreachable") from exc
        except OSError as exc:
            raise AIProviderError("OpenRouter service is unreachable") from exc

    raise AIProviderError("OpenRouter request failed")

import json
import math
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
DEFAULT_GROQ_TIMEOUT_SECONDS = 15


class AIProviderError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def is_configured() -> bool:
    return bool(os.getenv("GROQ_API_KEY", "").strip())


def get_model() -> str:
    model = os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip()
    if not model:
        raise AIProviderError("Groq model is not configured")
    return model


def _get_timeout() -> float:
    try:
        timeout = float(os.getenv(
            "GROQ_TIMEOUT_SECONDS",
            str(DEFAULT_GROQ_TIMEOUT_SECONDS),
        ))
    except ValueError as exc:
        raise AIProviderError("Groq timeout configuration is invalid") from exc
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 120:
        raise AIProviderError("Groq timeout configuration is invalid")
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
        raise AIProviderError("Groq returned an invalid API response") from exc
    if not isinstance(content, str) or not content.strip():
        raise AIProviderError("Groq returned an empty response")
    return content


def generate_json_completion(
    system_prompt: str,
    user_prompt: str,
    schema_name: str,
    schema: dict[str, Any],
) -> str:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise AIProviderError("Groq API key is not configured")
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
        GROQ_API_URL,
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
            if exc.code in (401, 403):
                raise AIProviderError(
                    "Groq rejected the API key", status_code=exc.code
                ) from exc
            if exc.code == 429:
                message = "Groq rate limit reached"
            elif 500 <= exc.code <= 599:
                message = "Groq service is temporarily unavailable"
            else:
                message = f"Groq API request failed (HTTP {exc.code})"
            raise AIProviderError(message, status_code=exc.code) from exc
        except TimeoutError as exc:
            raise AIProviderError("Groq request timed out") from exc
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise AIProviderError("Groq request timed out") from exc
            raise AIProviderError("Groq service is unreachable") from exc
        except OSError as exc:
            raise AIProviderError("Groq service is unreachable") from exc

    raise AIProviderError("Groq request failed")

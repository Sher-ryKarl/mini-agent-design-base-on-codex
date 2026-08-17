"""Provider-neutral response extraction and structured-output validation."""

from __future__ import annotations

import json
from typing import Any, Mapping


class OutputValidationError(ValueError):
    """Raised when a provider response has no valid answer object."""


def extract_response_text(payload: Mapping[str, Any]) -> str:
    direct = payload.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    parts: list[str] = []
    for item in payload.get("output") or ():
        if not isinstance(item, Mapping):
            continue
        for content in item.get("content") or ():
            if not isinstance(content, Mapping):
                continue
            content_type = content.get("type")
            text = content.get("text")
            if isinstance(text, str) and text.strip() and content_type in {
                None,
                "output_text",
                "text",
            }:
                parts.append(text.strip())

    if not parts:
        choices = payload.get("choices") or ()
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            message = choice.get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                if message["content"].strip():
                    parts.append(message["content"].strip())

    if not parts:
        raise OutputValidationError("provider response contains no answer content")
    return "\n".join(parts)


def parse_structured_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    text = extract_response_text(payload)
    lines = text.splitlines()
    if (
        len(lines) >= 3
        and lines[0].strip().lower() in {"```", "```json"}
        and lines[-1].strip() == "```"
    ):
        text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OutputValidationError("provider answer is not valid JSON object") from exc
    if not isinstance(parsed, dict):
        raise OutputValidationError("provider answer is not valid JSON object")
    return parsed

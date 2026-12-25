"""Explicit/discovered request limits. Never trim a request to make it fit."""

from __future__ import annotations

import json
import math
from typing import Any

from xgent_app.attachments import AttachmentContextError

DEFAULT_OUTPUT_RESERVE = 4096


class ConversationRequest(list):
    def __init__(self, history: list, limits: dict, system_prompt: str):
        super().__init__(history)
        self.limits = limits
        self.system_prompt = system_prompt


def limits_from_model_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for source, target in (
        ("context_length", "context_window"),
        ("context_window", "context_window"),
        ("inputTokenLimit", "max_input_tokens"),
        ("outputTokenLimit", "max_output_tokens"),
        ("max_images", "max_images"),
        ("max_files", "max_files"),
        ("max_file_bytes", "max_file_bytes"),
        ("max_request_bytes", "max_request_bytes"),
    ):
        value = metadata.get(source)
        minimum = 0 if target in {"max_images", "max_files"} else 1
        if type(value) is int and value >= minimum:
            result[target] = value
    if isinstance(metadata.get("supports_images"), bool):
        result["supports_images"] = metadata["supports_images"]
    architecture = metadata.get("architecture") or {}
    modalities = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if isinstance(modalities, list) and modalities:
        result["supports_images"] = "image" in modalities
    return result


def validate_limits(limits: dict) -> dict:
    if not isinstance(limits, dict):
        raise AttachmentContextError("Model request limits must be a JSON object")
    result = dict(limits)
    numeric_keys = (
        "context_window", "max_input_tokens", "max_output_tokens", "max_images",
        "max_request_bytes", "output_reserve_tokens", "image_token_budget",
        "max_files", "max_file_bytes",
    )
    unknown = result.keys() - {*numeric_keys, "supports_images"}
    if unknown:
        raise AttachmentContextError(f"Unknown model request limits: {sorted(unknown, key=str)}")
    for key in numeric_keys:
        if key not in result:
            continue
        value = result[key]
        minimum = 0 if key in {"max_images", "max_files"} else 1
        if type(value) is not int or value < minimum:
            raise AttachmentContextError(f"Invalid model request limit: {key}={value!r}")
    if "supports_images" in result and not isinstance(result["supports_images"], bool):
        raise AttachmentContextError("supports_images must be a boolean")
    return result


def reserved_output_tokens(limits: dict, max_tokens: int | None) -> int | None:
    if max_tokens is not None:
        if type(max_tokens) is not int or max_tokens <= 0:
            raise AttachmentContextError("Output token reservation must be a positive integer")
        return max_tokens
    if any(key in limits for key in (
        "context_window", "max_input_tokens", "max_output_tokens", "output_reserve_tokens",
    )):
        return limits.get("output_reserve_tokens", min(
            DEFAULT_OUTPUT_RESERVE, limits.get("max_output_tokens", DEFAULT_OUTPUT_RESERVE),
        ))
    return None


def estimate_text_tokens(text: str) -> int:
    """Estimate LLM token count accurately across CJK, code, and Latin text.

    Raw UTF-8 byte counting overestimates Chinese text by 2-3x (3 bytes per char
    vs ~1.25 tokens per CJK char) and overestimates ASCII by ~3-4x.  This fast
    pure-Python heuristic stays conservative enough to protect context windows
    while avoiding premature false rejections on Chinese conversations.
    """
    if not text:
        return 0
    cjk = 0
    ascii_chars = 0
    other = 0
    for ch in text:
        code = ord(ch)
        if code < 128:
            ascii_chars += 1
        elif (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3000 <= code <= 0x30FF
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk += 1
        else:
            other += 1
    # Conservative calibration: ~1.25 tok/CJK char, ~0.32 tok/ASCII char, ~1.4 tok/other
    return max(1, math.ceil(cjk * 1.25 + ascii_chars * 0.32 + other * 1.4))


def estimate_input_tokens(history: list, system_prompt: str, limits: dict) -> int:
    # Without a provider tokenizer, CJK/ASCII calibrated estimation gives a
    # conservative budget without over-penalizing Chinese UTF-8 multi-byte text.
    # Images are estimated from their pixel patches; upstream remains authoritative.
    # Native documents/audio/video have unknown token costs and are not estimated.
    tokens = estimate_text_tokens(system_prompt) + 16
    for message in history:
        tokens += 16
        if message.get('native_calls'):
            tokens += estimate_text_tokens(json.dumps(message['native_calls'], ensure_ascii=False))
        content = message.get("content")
        if isinstance(content, str):
            tokens += estimate_text_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    tokens += estimate_text_tokens(str(part.get("text", "")))
                elif part.get("type") == "image":
                    width, height = part.get("width") or 1024, part.get("height") or 1024
                    tokens += limits.get(
                        "image_token_budget",
                        max(4096, math.ceil(width / 32) * math.ceil(height / 32) * 4),
                    )
    return tokens


def validate_request_body(body: dict, history: list) -> None:
    if not isinstance(history, ConversationRequest):
        return
    limits = history.limits
    images = [part for msg in history if isinstance(msg.get("content"), list)
              for part in msg["content"] if part.get("type") == "image"]
    if images and limits.get("supports_images") is False:
        raise AttachmentContextError("The selected model does not support images")
    if limits.get("max_images") is not None and len(images) > limits["max_images"]:
        raise AttachmentContextError(
            f"Image count {len(images)} exceeds model limit {limits['max_images']}"
        )
    if limits.get("max_request_bytes") is not None:
        size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > limits["max_request_bytes"]:
            raise AttachmentContextError(
                f"Full request body is {size} bytes; limit is {limits['max_request_bytes']}"
            )
    output = (body.get("max_output_tokens") or body.get("max_completion_tokens") or body.get("max_tokens")
              or body.get("generationConfig", {}).get("maxOutputTokens")
              or limits.get("output_reserve_tokens", DEFAULT_OUTPUT_RESERVE))
    if limits.get("max_output_tokens") is not None and output > limits["max_output_tokens"]:
        raise AttachmentContextError(
            f"Output reservation {output} exceeds model limit {limits['max_output_tokens']}"
        )
    if "context_window" not in limits and "max_input_tokens" not in limits:
        return
    native = any(part.get("type") == "binary" for msg in history
                 if isinstance(msg.get("content"), list) for part in msg["content"])
    estimate_label = ("Text/image portion estimate (native file tokens require API validation)"
                      if native else "Full input conservative estimate")
    tokens = estimate_input_tokens(history, history.system_prompt, limits)
    if body.get('tools'):
        tokens += estimate_text_tokens(json.dumps(body['tools'], ensure_ascii=False))
    if limits.get("max_input_tokens") is not None and tokens > limits["max_input_tokens"]:
        raise AttachmentContextError(
            f"{estimate_label} {tokens} tokens exceeds input limit "
            f"{limits['max_input_tokens']} (output reservation: {output})"
        )
    if limits.get("context_window") is not None and tokens + output > limits["context_window"]:
        raise AttachmentContextError(
            f"{estimate_label} {tokens} + output reservation {output} "
            f"exceeds context window {limits['context_window']}"
        )

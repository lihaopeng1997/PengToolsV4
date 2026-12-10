"""Local byte measurement after all model request fields have been assembled.

This counts the JSON HTTP body, including any adapter-private continuation.
It is not a provider tokenizer or a measurement of the server chat template.
Only detached scalar measurements leave this module; request content is not
included in receipts, error messages or a module cache.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any


def validate_request_byte_limit(value: object) -> None:
    if value is not None and (type(value) is not int or value <= 0):
        raise ValueError('max_request_bytes must be a positive integer or None')


class RequestEncodingError(RuntimeError):
    def __init__(self) -> None:
        super().__init__('model_request_encoding')


class RequestInputLimitExceeded(RuntimeError):
    def __init__(self, *, input_bytes: int, limit_bytes: int) -> None:
        if type(input_bytes) is not int or input_bytes < 0:
            raise ValueError('input_bytes must be a non-negative integer')
        validate_request_byte_limit(limit_bytes)
        if limit_bytes is None:
            raise ValueError('limit_bytes is required')
        self.input_bytes = input_bytes
        self.limit_bytes = limit_bytes
        super().__init__('final_request_input_bytes')


@dataclass(frozen=True, slots=True)
class RequestMeasurement:
    input_bytes: int
    limit_bytes: int | None

    def __post_init__(self) -> None:
        if type(self.input_bytes) is not int or self.input_bytes < 0:
            raise ValueError('input_bytes must be a non-negative integer')
        validate_request_byte_limit(self.limit_bytes)


def encode_model_request(body: Mapping[str, Any]) -> bytes:
    """Use the existing transport's JSON shape, including its spaces."""
    try:
        if not isinstance(body, Mapping):
            raise TypeError
        return json.dumps(dict(body), ensure_ascii=False).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, OverflowError):
        # Encoding errors can include private values in their original text.
        pass
    # Raise outside the handler so the encoding exception is not chained.
    raise RequestEncodingError()


_MAX_VISION_WIRE_BYTES = 24 * 1024 * 1024  # 最多容纳单轮 4 张（单张 ≤ 3MB，总计 ≤ 10MB）图片的 Base64 Data URL 及富余载荷
_VERIFIED_IMAGE_DATA_URL_PREFIXES = (
    'data:image/png;base64,',
    'data:image/jpeg;base64,',
    'data:image/webp;base64,',
    'data:image/gif;base64,',
    'data:image/bmp;base64,',
)


def _verified_image_data_url_bytes(body: Mapping[str, Any]) -> int:
    """Count UTF-8 bytes belonging exclusively to verified image data URLs."""
    messages = body.get('messages')
    if not isinstance(messages, (list, tuple)):
        return 0
    total = 0
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        content = message.get('content')
        if not isinstance(content, (list, tuple)):
            continue
        for part in content:
            if not isinstance(part, Mapping) or part.get('type') != 'image_url':
                continue
            image_obj = part.get('image_url')
            if not isinstance(image_obj, Mapping):
                continue
            url = image_obj.get('url')
            if isinstance(url, str) and url.startswith(_VERIFIED_IMAGE_DATA_URL_PREFIXES):
                total += len(url.encode('utf-8'))
    return total


def measure_model_request(
    body: Mapping[str, Any],
    *,
    max_request_bytes: int | None,
    max_wire_bytes: int | None = None,
) -> RequestMeasurement:
    validate_request_byte_limit(max_request_bytes)
    validate_request_byte_limit(max_wire_bytes)
    wire_bytes = len(encode_model_request(body))
    if max_request_bytes is None or wire_bytes <= max_request_bytes:
        return RequestMeasurement(wire_bytes, max_request_bytes)

    # Separate verified local image Base64 payloads from text prompt bytes so
    # multimodal screenshots (>370KB) do not trip the text request ceiling while
    # text content remains strictly bounded by max_request_bytes.
    vision_bytes = _verified_image_data_url_bytes(body)
    if vision_bytes > 0:
        text_bytes = max(0, wire_bytes - vision_bytes)
        wire_limit = max(
            max_request_bytes,
            _MAX_VISION_WIRE_BYTES if max_wire_bytes is None else max_wire_bytes,
        )
        if text_bytes <= max_request_bytes and wire_bytes <= wire_limit:
            return RequestMeasurement(text_bytes, max_request_bytes)
        if text_bytes > max_request_bytes:
            raise RequestInputLimitExceeded(input_bytes=text_bytes, limit_bytes=max_request_bytes)
        raise RequestInputLimitExceeded(input_bytes=wire_bytes, limit_bytes=wire_limit)

    raise RequestInputLimitExceeded(input_bytes=wire_bytes, limit_bytes=max_request_bytes)

"""Private client for the self-hosted LyoSU QuotLy renderer.

The API is intentionally loopback-only in production. Sender usernames are
removed recursively before a request is sent; display names remain intact.
"""
from __future__ import annotations

import asyncio
import io
import os
from typing import Any

import httpx

DEFAULT_QUOTE_API_URL = "http://127.0.0.1:3000"
_RENDER_SEMAPHORE = asyncio.Semaphore(2)


def strip_quote_usernames(value: Any) -> Any:
    """Return a JSON-safe copy without Telegram username/via attribution fields."""
    if isinstance(value, dict):
        return {
            key: strip_quote_usernames(item)
            for key, item in value.items()
            if key not in {"username", "viaBot", "via_bot"}
        }
    if isinstance(value, list):
        return [strip_quote_usernames(item) for item in value]
    return value


def quote_api_endpoint(output_type: str = "quote", image_format: str = "webp") -> str:
    """Build the upstream endpoint path without accepting arbitrary URL paths."""
    allowed_types = {"quote", "image", "stories", "png"}
    allowed_formats = {"webp", "png"}
    if output_type not in allowed_types or image_format not in allowed_formats:
        raise ValueError("Unsupported QuotLy output type or image format")
    base = os.getenv("XYRON_QUOTE_API_URL", DEFAULT_QUOTE_API_URL).rstrip("/")
    extension = "png" if output_type in {"image", "stories", "png"} or image_format == "png" else "webp"
    return f"{base}/generate.{extension}"


async def render_quotly(
    payload: dict[str, Any],
    *,
    output_type: str = "quote",
    image_format: str = "webp",
) -> io.BytesIO:
    """Render with the self-hosted upstream API and return Telegram-ready bytes."""
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is not configured for the QuotLy renderer")

    request_payload = strip_quote_usernames(dict(payload))
    request_payload.update({
        "type": output_type,
        "format": image_format,
        "botToken": token,
        "ext": "png" if output_type in {"image", "stories", "png"} or image_format == "png" else "webp",
    })

    timeout = httpx.Timeout(connect=4.0, read=50.0, write=10.0, pool=4.0)
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    async with _RENDER_SEMAPHORE:
        async with httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False) as client:
            response = await client.post(
                quote_api_endpoint(output_type, image_format),
                json=request_payload,
                headers={"Accept": "image/png, image/webp"},
            )
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
            expected = "image/png" if request_payload["ext"] == "png" else "image/webp"
            if content_type != expected:
                detail = response.text[:300] if content_type.startswith("application/json") else content_type
                raise RuntimeError(f"QuotLy renderer returned {content_type or 'an unknown content type'}: {detail}")
            if not response.content:
                raise RuntimeError("QuotLy renderer returned an empty image")
            output = io.BytesIO(response.content)
            output.name = f"xyron_quote.{request_payload['ext']}"
            output.seek(0)
            return output

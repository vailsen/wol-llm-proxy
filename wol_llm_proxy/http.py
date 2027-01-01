"""Small helpers of all HTTP sides."""

from __future__ import annotations

import json

from fastapi import Request
from fastapi.responses import JSONResponse

RETRY_AFTER_S = 30


def error(status: int, message: str, **extra) -> JSONResponse:
    headers = {"Retry-After": str(RETRY_AFTER_S)} if status == 503 else None
    return JSONResponse({"error": message, **extra}, status_code=status, headers=headers)


async def json_body(request: Request) -> dict:
    """The body as an object; no body or no object means no options."""
    try:
        data = json.loads(await request.body() or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}

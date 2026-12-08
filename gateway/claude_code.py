"""
Anthropic Messages API-compatible endpoint for Claude Code.

Claude Code can route its traffic through this gateway by setting:
    ANTHROPIC_BASE_URL=http://localhost:8000

This module implements POST /v1/messages with:
  - Streaming (SSE) and non-streaming modes
  - Per-developer authentication via gateway keys (x-api-key header)
  - Budget enforcement before forwarding
  - Audit logging of every request
  - Pass-through to the real Anthropic API

The gateway does NOT route Claude Code to non-Claude models (per Anthropic's
docs) and does NOT cache agent traffic (cached answers to tool-use turns
replay stale actions).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .audit import AuditEntry, AuditLog
from .cost import estimate_tokens
from .developer_keys import DeveloperKeyStore


class MessagesRequest(BaseModel):
    model: str
    max_tokens: int = 4096
    messages: List[Dict[str, Any]]
    system: Optional[Any] = None
    stream: Optional[bool] = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    top_k: Optional[int] = None
    stop_sequences: Optional[List[str]] = None
    tools: Optional[List[dict]] = None
    tool_choice: Optional[Any] = None
    metadata: Optional[dict] = None


ANTHROPIC_API_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"

_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=300.0)
    return _client


def _extract_prompt_text(messages: List[dict]) -> str:
    parts = []
    for m in messages:
        c = m.get("content", "")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for block in c:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(block.get("text", ""))
    return "\n".join(parts)


def _passthrough_headers(original_headers: dict) -> dict:
    """Forward headers the Claude Code compatibility guide lists."""
    forward = {}
    for key in ("anthropic-version", "anthropic-beta", "anthropic-dangerous-direct-browser-access"):
        val = original_headers.get(key)
        if val:
            forward[key] = val
    return forward


async def handle_messages(
    request: Request,
    body: MessagesRequest,
    key_store: DeveloperKeyStore,
    audit_log: AuditLog,
    x_api_key: str = Header(None),
):
    dk, err = key_store.validate(x_api_key or "")
    if dk is None:
        raise HTTPException(status_code=401, detail={"error": {"type": "authentication_error", "message": err}})

    upstream_key = os.getenv("ANTHROPIC_API_KEY")
    if not upstream_key:
        raise HTTPException(status_code=503, detail={"error": {"type": "api_error", "message": "no upstream API key configured"}})

    headers = {
        "x-api-key": upstream_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    headers.update(_passthrough_headers(dict(request.headers)))

    payload = body.model_dump(exclude_none=True)

    if body.stream:
        return await _stream_response(request, payload, headers, dk, x_api_key, key_store, audit_log, body.model)
    else:
        return await _sync_response(payload, headers, dk, x_api_key, key_store, audit_log, body.model)


async def _sync_response(
    payload: dict,
    headers: dict,
    dk,
    raw_key: str,
    key_store: DeveloperKeyStore,
    audit_log: AuditLog,
    model: str,
) -> dict:
    t0 = time.perf_counter()
    client = _get_client()
    try:
        resp = await client.post(f"{ANTHROPIC_API_URL}/v1/messages", headers=headers, json=payload)
        latency_ms = (time.perf_counter() - t0) * 1000
        data = resp.json()

        if resp.status_code != 200:
            audit_log.record(AuditEntry(
                timestamp=time.time(), developer=dk.developer, model=model,
                tokens_in=0, tokens_out=0, cost_usd=0.0,
                latency_ms=round(latency_ms, 1), status="error",
                error=data.get("error", {}).get("message", str(resp.status_code)),
            ))
            raise HTTPException(status_code=resp.status_code, detail=data)

        usage = data.get("usage", {})
        tokens_in = usage.get("input_tokens", 0)
        tokens_out = usage.get("output_tokens", 0)
        cost = _compute_cost(model, tokens_in, tokens_out)

        key_store.record_spend(raw_key, cost)
        audit_log.record(AuditEntry(
            timestamp=time.time(), developer=dk.developer, model=model,
            tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost,
            latency_ms=round(latency_ms, 1), status="ok",
        ))
        return data

    except httpx.HTTPError as e:
        latency_ms = (time.perf_counter() - t0) * 1000
        audit_log.record(AuditEntry(
            timestamp=time.time(), developer=dk.developer, model=model,
            tokens_in=0, tokens_out=0, cost_usd=0.0,
            latency_ms=round(latency_ms, 1), status="error", error=str(e)[:200],
        ))
        raise HTTPException(status_code=502, detail={"error": {"type": "api_error", "message": str(e)[:200]}})


async def _stream_response(
    request: Request,
    payload: dict,
    headers: dict,
    dk,
    raw_key: str,
    key_store: DeveloperKeyStore,
    audit_log: AuditLog,
    model: str,
) -> StreamingResponse:
    payload["stream"] = True

    async def generate():
        t0 = time.perf_counter()
        tokens_in = 0
        tokens_out = 0
        client = _get_client()
        try:
            async with client.stream(
                "POST", f"{ANTHROPIC_API_URL}/v1/messages",
                headers=headers, json=payload, timeout=300.0,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    yield f"event: error\ndata: {body.decode()}\n\n"
                    return

                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        data_str = line[6:]
                        yield f"data: {data_str}\n\n"
                        try:
                            evt = json.loads(data_str)
                            if evt.get("type") == "message_start":
                                usage = evt.get("message", {}).get("usage", {})
                                tokens_in = usage.get("input_tokens", 0)
                            elif evt.get("type") == "message_delta":
                                usage = evt.get("usage", {})
                                tokens_out = usage.get("output_tokens", 0)
                        except (json.JSONDecodeError, KeyError):
                            pass
                    elif line.startswith("event: "):
                        yield f"event: {line[7:]}\n"
                    elif line.strip() == "":
                        pass
                    else:
                        yield f"{line}\n"

        except Exception as e:
            yield f"event: error\ndata: {json.dumps({'type': 'error', 'error': {'type': 'api_error', 'message': str(e)[:200]}})}\n\n"
        finally:
            latency_ms = (time.perf_counter() - t0) * 1000
            cost = _compute_cost(model, tokens_in, tokens_out)
            key_store.record_spend(raw_key, cost)
            audit_log.record(AuditEntry(
                timestamp=time.time(), developer=dk.developer, model=model,
                tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost,
                latency_ms=round(latency_ms, 1), status="ok", stream=True,
            ))

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_ANTHROPIC_PRICING = {
    "claude-opus-4-8":    (15.00, 75.00),
    "claude-opus-4-6":    (15.00, 75.00),
    "claude-sonnet-4-6":  (3.00,  15.00),
    "claude-sonnet-4-5":  (3.00,  15.00),
    "claude-haiku-4-5":   (0.80,   4.00),
    "claude-haiku-3-5":   (0.80,   4.00),
}
_DEFAULT_PRICING = (3.00, 15.00)


def _compute_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    for prefix, (pin, pout) in _ANTHROPIC_PRICING.items():
        if model.startswith(prefix):
            return (tokens_in / 1e6) * pin + (tokens_out / 1e6) * pout
    pin, pout = _DEFAULT_PRICING
    return (tokens_in / 1e6) * pin + (tokens_out / 1e6) * pout

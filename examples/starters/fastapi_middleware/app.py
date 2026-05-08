"""
FastAPI starter — multi-provider chat endpoint with persistent
SQLite-backed resilience state.

Run:
    pip install 'resilient-llm-router[sqlite]' fastapi uvicorn httpx
    export GROQ_API_KEY=...        # or any subset of:
    export CEREBRAS_API_KEY=...
    export GEMINI_API_KEY=...
    uvicorn app:app --reload

Then:
    curl -X POST http://localhost:8000/chat \
         -H "Content-Type: application/json" \
         -d '{"prompt": "hello"}'
    curl http://localhost:8000/state

The router persists state in ./resilience.db so if you restart, an
exhausted provider stays skipped until its quota period rolls over.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from resilient_llm_router import Router
from resilient_llm_router.sqlite_state import SqliteState

# ---------------- provider definitions ----------------

PROVIDERS: list[dict[str, Any]] = [
    {
        "name": "groq",
        "model": "llama-3.3-70b-versatile",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "api_key_env": "GROQ_API_KEY",
    },
    {
        "name": "cerebras",
        "model": "qwen-3-235b-a22b-instruct-2507",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "api_key_env": "CEREBRAS_API_KEY",
    },
    {
        "name": "gemini",
        "model": "gemini-2.0-flash",
        "url": ("https://generativelanguage.googleapis.com/v1beta/openai/"
                "chat/completions"),
        "api_key_env": "GEMINI_API_KEY",
    },
]


# ---------------- lifecycle ----------------

state = SqliteState("./resilience.db")
router = Router(state=state, error_streak_to_open=3, store_error_body=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await state.init()
    await router.seed_caps()
    yield
    await state.close()


app = FastAPI(title="Multi-Provider LLM Chat", lifespan=lifespan)


# ---------------- request / response ----------------

class ChatRequest(BaseModel):
    prompt: str
    max_tokens: int = 200


class ChatResponse(BaseModel):
    text: str
    provider: str
    model: str
    attempts: int


# ---------------- routing logic ----------------

async def call_provider(p: dict[str, Any], prompt: str, max_tokens: int) -> dict:
    """OpenAI-compatible POST. Returns dict with text or _error info."""
    api_key = os.getenv(p["api_key_env"])
    if not api_key:
        return {"text": None, "_error": {
            "status_code": None, "body": f"{p['api_key_env']} not set",
        }}

    headers = {"Authorization": f"Bearer {api_key}",
               "Content-Type": "application/json"}
    body = {
        "model": p["model"],
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(p["url"], headers=headers, json=body)
            if r.status_code == 200:
                data = r.json()
                content = (data.get("choices", [{}])[0]
                              .get("message", {}).get("content", ""))
                usage = data.get("usage", {})
                return {
                    "text": content,
                    "tokens_in": usage.get("prompt_tokens", 0),
                    "tokens_out": usage.get("completion_tokens", 0),
                    "_response_headers": dict(r.headers),
                }
            ra = r.headers.get("retry-after")
            return {"text": None, "_error": {
                "status_code": r.status_code,
                "body": r.text[:500],
                "retry_after": int(ra) if ra and ra.isdigit() else None,
                "headers": dict(r.headers),
            }}
    except httpx.RequestError as e:
        return {"text": None, "_error": {"status_code": None, "body": str(e)}}


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    """Try each provider in order until one succeeds."""
    attempts = 0
    last_error = None

    for p in PROVIDERS:
        decision = await router.guard(
            provider=p["name"], model=p["model"],
            estimated_input_tokens=len(req.prompt) // 4,
            estimated_output_tokens=req.max_tokens,
        )
        if not decision.allow:
            # Skip this provider — it's open / rate-limited / quota-exhausted.
            # Keep going down the list.
            continue

        attempts += 1
        result = await call_provider(p, req.prompt, req.max_tokens)
        success = result.get("text") is not None
        err = result.get("_error", {})

        await router.record_outcome(
            provider=p["name"], model=p["model"],
            success=success,
            status_code=err.get("status_code"),
            error_message=err.get("body"),
            retry_after_seconds=err.get("retry_after"),
            response_headers=result.get("_response_headers") or err.get("headers"),
            tokens_in=result.get("tokens_in", 0),
            tokens_out=result.get("tokens_out", 0),
        )

        if success:
            return ChatResponse(
                text=result["text"],
                provider=p["name"], model=p["model"],
                attempts=attempts,
            )
        last_error = err

    raise HTTPException(
        status_code=503,
        detail={
            "message": "All providers failed",
            "attempts": attempts,
            "last_error": last_error,
        },
    )


@app.get("/state")
async def state_dump():
    """Diagnostics: show what the router currently thinks."""
    out = {}
    for p in PROVIDERS:
        circuit = await state.get_circuit(p["name"], p["model"], "default")
        blocks = await state.get_rate_limit_blocks(p["name"], p["model"], "default")
        quotas = await state.get_quota_state(p["name"], p["model"], "default")
        out[p["name"]] = {
            "circuit": circuit,
            "rate_limit_blocks": blocks,
            "quotas": quotas,
        }
    return out


@app.get("/health")
async def health():
    return {"ok": True}

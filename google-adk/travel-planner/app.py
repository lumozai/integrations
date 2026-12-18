"""FastAPI service that hosts the ADK travel planner (orchestrator + city expert, in-process)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from shared.tracing import configure_tracing, instrument_fastapi_app, set_span_attributes

SERVICE_NAME = "travel-planner"

# Tracing must be configured before the agents are imported: importing them
# builds the models and embeds the city guides, and the OpenInference
# instrumentors only see objects and calls made after they are installed.
# The exporter reads OTEL_ENDPOINT and LUMOZ_API_KEY, so load .env first.
load_dotenv(Path(__file__).resolve().parent / ".env")
configure_tracing(SERVICE_NAME)

from agents import orchestrator_agent  # noqa: E402
from shared.adk_runtime import AgentRuntime  # noqa: E402


logger = logging.getLogger(__name__)


runtime = AgentRuntime(agent=orchestrator_agent, app_name="travel_orchestrator")
app = FastAPI(title="Travel Planner Agent", version="0.1.0")
instrument_fastapi_app(app, service_name=SERVICE_NAME)


class ChatRequest(BaseModel):
    message: str
    user_id: str = "demo_user"
    session_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    answer: str
    messages: list[str]
    session_id: str
    agent: str = "travel_orchestrator"


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME}


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    if request.metadata:
        message = f"{request.message}\n\nClient metadata: {json.dumps(request.metadata)}"
    else:
        message = request.message

    # Resolve the session before tagging the request span, so the first turn
    # (sent without a session_id) carries the generated id too.
    session_id = await runtime.get_or_create_session(
        user_id=request.user_id, session_id=request.session_id
    )
    set_span_attributes(
        {
            "user.id": request.user_id,
            "session.id": session_id,
        }
    )

    try:
        result = await runtime.run(
            message=message,
            user_id=request.user_id,
            session_id=session_id,
        )
    except Exception as exc:
        logger.exception("travel_orchestrator failed to handle chat request")
        raise HTTPException(
            status_code=500,
            detail={
                "error": "travel_orchestrator_failed",
                "type": type(exc).__name__,
                "message": str(exc),
            },
        ) from exc
    return ChatResponse(answer=result.text, messages=result.messages, session_id=result.session_id)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        reload=False,
    )

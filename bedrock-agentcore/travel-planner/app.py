"""AgentCore Runtime entrypoint for the LangGraph travel planner.

BedrockAgentCoreApp serves the AgentCore contract on port 8080: POST /invocations and GET /ping.

Request payload:  {"message": "...", "user_id": "demo_user"}   ("prompt" is accepted for "message")
Response:         {"answer": "...", "session_id": "...", "agent": "travel_orchestrator"}

The session id comes from AgentCore (the runtimeSessionId of InvokeAgentRuntime, passed in the
X-Amzn-Bedrock-AgentCore-Runtime-Session-Id header). It is the LangGraph thread_id, so the in-memory
checkpointer keeps the conversation for follow-up turns until the AgentCore session ends.
It is also the OpenInference session.id on every span, so Lumoz groups the turns into one session.

Run locally: uv run python app.py
"""

from __future__ import annotations

import logging
import threading
import uuid

from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from openinference.instrumentation import using_attributes
from starlette.responses import JSONResponse

from travel_planner.agents import orchestrator
from travel_planner.tracing import configure_tracing

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("travel_planner")
app = BedrockAgentCoreApp()

_session_locks: dict[str, threading.Lock] = {}
_registry_lock = threading.Lock()


def _session_lock(session_id: str) -> threading.Lock:
    with _registry_lock:
        return _session_locks.setdefault(session_id, threading.Lock())


@app.entrypoint
def invoke(payload: dict, context: RequestContext):
    message = str(payload.get("message") or payload.get("prompt") or "").strip()
    if not message:
        return JSONResponse({"error": "payload needs a non-empty 'message'"}, status_code=400)
    user_id = str(payload.get("user_id") or "demo_user")
    session_id = context.session_id or str(payload.get("session_id") or f"local-{uuid.uuid4()}")

    # Per request, not at import (see tracing.py).
    configure_tracing()
    with _session_lock(session_id), using_attributes(session_id=session_id, user_id=user_id):
        result = orchestrator().invoke(
            {"messages": [{"role": "user", "content": message}]},
            config={"configurable": {"thread_id": session_id}},
        )
    return {"answer": result["messages"][-1].text.strip(), "session_id": session_id, "agent": "travel_orchestrator"}


if __name__ == "__main__":
    app.run()

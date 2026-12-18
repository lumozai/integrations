# Travel Planner (single process)

A Google ADK example with one FastAPI service and a terminal chat client.

This is the same travel planning concierge scenario as [multi-agent-http](../multi-agent-http),
minus the HTTP hop between agents:

- The user chats with the `travel_orchestrator` agent.
- The orchestrator uses its own LLM and local tools for itinerary structure and budget estimates.
- The orchestrator calls the `city_expert` agent in-process, via an ADK `AgentTool`, instead of over HTTP.
- The city expert answers using RAG: a `search_city_guide` retriever tool backed by a Chroma vector store built from the markdown guides in `agents/city_docs/`.
- Both agents run in the same runtime, so there is a single trace with no cross-service network hop to propagate.

## Architecture

```text
Terminal client
    |
    | POST /chat
    v
Travel Planner FastAPI app :8000
    |
    v
ADK travel_orchestrator agent
    |-- create_itinerary_skeleton tool
    |-- estimate_trip_budget tool
    `-- city_expert AgentTool (in-process call, no network hop)
            |
            v
        ADK city_expert agent
            `-- search_city_guide tool (called once per topic)
                    `-- Chroma retrieval + OpenAI embedding
```

## Environment

```bash
cp .env.example .env
```

Edit `.env`:

```bash
OPENAI_API_KEY=your_openai_api_key
LLM_MODEL=gpt-5.4-mini

LUMOZ_API_KEY=your_client_id:your_client_secret
OTEL_ENDPOINT=https://api.lumoz.ai/proxy/v1/traces
```

`OTEL_ENDPOINT` and `LUMOZ_API_KEY` are optional for local development, but required to export traces to Lumoz.

```bash
uv sync
```

## Run

Terminal 1:

```bash
uv run python app.py
```

The server listens on `127.0.0.1:8000`. Set `HOST` and `PORT` to change that; the
`/chat` endpoint has no authentication and spends your OpenAI credits, so only
expose it on networks you trust.

Terminal 2:

```bash
uv run python client.py
```

Try:

```text
Plan a 3-day San Diego trip with beaches, tacos, and one family-friendly activity.
```

Then follow up:

```text
Make it cheaper and add more outdoor time.
```

## View Traces in Lumoz

1. Run the app and send the two prompts above from the client
2. Open [Lumoz Console](https://console.lumoz.ai) and go to **Home**
3. Click the **travel-planner** app card
4. Open the **Explore** tab, then the **Traces** view, and click a trace to see the orchestrator, its tools, and the city expert's retrieval calls
5. Open the **Sessions** view to see both turns of the conversation as one session

## Eval

A basic DeepEval tool-correctness check lives in `tests/`. It runs the
`travel_orchestrator` agent directly (no running server needed) and asserts
it calls all three of its tools — `create_itinerary_skeleton`,
`estimate_trip_budget`, and `city_expert` — for a normal trip request.

```bash
uv run pytest tests/
```

## HTTP Endpoint

```bash
curl -X POST http://localhost:8000/chat \
  -H "content-type: application/json" \
  -d '{
    "user_id": "demo_user",
    "session_id": "demo_session",
    "message": "Plan a 3-day San Diego trip with beaches, tacos, and family activities"
  }'
```

## Lumoz Tracing

`app.py` calls `configure_tracing` before it imports the agents, because the
OpenInference instrumentors only capture models and calls created after they are
installed. It then calls `instrument_fastapi_app` for FastAPI server tracing, and
tags each request span with `user.id` and `session.id`. Because `city_expert` is wired in as an `AgentTool`
rather than called over HTTP, its run shows up as a nested span under the
orchestrator's tool call in the same trace — there is no outbound HTTP client span
and no trace-header propagation to configure.

Expected trace shape:

```text
POST /chat
`-- travel_orchestrator ADK run
    |-- create_itinerary_skeleton tool
    |-- estimate_trip_budget tool
    `-- city_expert AgentTool call
        `-- city_expert ADK run
            `-- search_city_guide tool call (repeated per topic)
                `-- Chroma similarity search + OpenAI embedding call
```

The local recommendation data is intentionally small so the example is easy to
understand. Add more cities by dropping another markdown file into
`agents/city_docs/` — no code changes needed, since the RAG index is built
from every `.md` file in that directory at startup.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- OpenAI API key (for the agents and the city guide embeddings; the eval calls OpenAI too)
- Lumoz API key (optional, for observability)

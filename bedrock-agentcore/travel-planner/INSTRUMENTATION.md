# Instrumenting a LangGraph agent on AgentCore Runtime with Lumoz

The agents are LangGraph, so tracing uses OpenInference's `LangChainInstrumentor`: it captures a span for every
agent, model call, tool call and retrieval without manual spans. What is specific to AgentCore is where the
API key comes from, when tracing is set up, and which session id to use.

## Dependencies

From `pyproject.toml`:

```text
opentelemetry-sdk
opentelemetry-exporter-otlp-proto-http
openinference-instrumentation-langchain
```

## 1. Configure the exporter

See [`travel_planner/tracing.py`](travel_planner/tracing.py) → `_configure()`.

```python
resource = Resource.create({
    "service.name": "lumoz-travel-planner",
    "deployment.environment": os.environ.get("DEPLOYMENT_ENVIRONMENT", "development"),
})
provider = TracerProvider(resource=resource)
token = base64.b64encode(key.encode()).decode()          # key is "client_id:client_secret"
provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, headers={"authorization": f"Basic {token}"}))
)
trace.set_tracer_provider(provider)
LangChainInstrumentor().instrument(tracer_provider=provider)
```

## 2. Get the API key from Secrets Manager on AgentCore

Locally the key comes from `LUMOZ_API_KEY` in `.env`. On AgentCore the runtime reads the Secrets Manager
secret named by `LUMOZ_SECRET_ID` with its execution role, so the key is not in the image or in the runtime's
environment variables. See `_lumoz_api_key()`:

```python
key = os.environ.get("LUMOZ_API_KEY")
if not key and os.environ.get("LUMOZ_SECRET_ID"):
    client = boto3.Session(region_name=REGION).client("secretsmanager")
    key = client.get_secret_value(SecretId=os.environ["LUMOZ_SECRET_ID"])["SecretString"]
```

If the endpoint or key is missing, tracing stays off and the agent still answers.

## 3. Set up tracing on the first request, before the graph is built

On AgentCore, import-time code runs when a runtime version is created, not when a session starts. A secret
created after the deploy would never be read if tracing were configured at import. So `app.py` calls
`configure_tracing()` at the start of each request. It does the work once, and if the key is missing it
tries again at most every 5 minutes.

The graph is built lazily by `orchestrator()`, after `configure_tracing()`, so the instrumentor is in place
before any LangChain object exists:

```python
@app.entrypoint
def invoke(payload: dict, context: RequestContext):
    ...
    configure_tracing()                                   # first, before the graph is built
    with using_attributes(session_id=session_id, user_id=user_id):
        result = orchestrator().invoke(
            {"messages": [{"role": "user", "content": message}]},
            config={"configurable": {"thread_id": session_id}},
        )
```

## 4. Use the AgentCore session id

`context.session_id` is the `runtimeSessionId` the client passed to `InvokeAgentRuntime`. The example uses it
for three things:

- the OpenInference `session.id` (via `using_attributes`), so the turns of a chat group into one session in Lumoz
- the LangGraph `thread_id`, so the in-memory checkpointer keeps the conversation
- AgentCore routes every request with that id to the same microVM, which is what makes the in-memory state work

`user.id` comes from the request payload.

## 5. Environment variables

| Variable | Where | Value |
|---|---|---|
| `OTEL_ENDPOINT` | `.env` locally, set by `deploy_agent.py` on AgentCore | `https://api.lumoz.ai/proxy/v1/traces` |
| `LUMOZ_API_KEY` | `.env`, local runs only | `client_id:client_secret` |
| `LUMOZ_SECRET_ID` | set by `deploy_agent.py` on AgentCore | `lumoz-travel-planner/lumoz-api-key` |
| `DEPLOYMENT_ENVIRONMENT` | `.env` locally, `RUNTIME_DEPLOYMENT_ENVIRONMENT` for AgentCore | `development`, `production` |

"""OpenTelemetry export to Lumoz, with OpenInference's LangChain instrumentation (covers LangGraph).

The Lumoz API key comes from, in order:
1. LUMOZ_API_KEY in the environment (local development, from .env)
2. the Secrets Manager secret named by LUMOZ_SECRET_ID (on AgentCore, read with the execution role)

The secret's value can be the raw "client_id:client_secret" string or JSON with a LUMOZ_API_KEY key.
Tracing is skipped, not fatal, if either the endpoint or the key is missing, and retried at most
every RETRY_SECONDS. app.py calls this on each request, not at import: on AgentCore, import-time code
runs once when the runtime version is created, so a secret added later would otherwise never be read.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from openinference.instrumentation.langchain import LangChainInstrumentor
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .config import REGION, SERVICE_NAME

logger = logging.getLogger(__name__)
RETRY_SECONDS = 300
_configured = False
_last_attempt = 0.0
_lock = threading.Lock()


def _lumoz_api_key() -> str | None:
    key = os.environ.get("LUMOZ_API_KEY")
    if key:
        return key
    secret_id = os.environ.get("LUMOZ_SECRET_ID")
    if not secret_id:
        return None
    try:
        client = boto3.Session(region_name=REGION).client("secretsmanager")
        value = client.get_secret_value(SecretId=secret_id)["SecretString"]
    except (ClientError, BotoCoreError) as exc:
        logger.warning("Lumoz tracing off: could not read secret %s (%s)", secret_id, type(exc).__name__)
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value.strip()
    return parsed.get("LUMOZ_API_KEY") if isinstance(parsed, dict) else None


def configure_tracing() -> bool:
    """Install the Lumoz exporter and LangChain instrumentation once. Returns True if traces are exported."""
    global _configured, _last_attempt
    if _configured:
        return True
    if _last_attempt and time.monotonic() - _last_attempt < RETRY_SECONDS:
        return False
    with _lock:
        if _configured:
            return True
        _last_attempt = time.monotonic()
        _configured = _configure()
        return _configured


def _configure() -> bool:
    endpoint = os.environ.get("OTEL_ENDPOINT")
    key = _lumoz_api_key() if endpoint else None
    if not (endpoint and key):
        logger.warning("Lumoz tracing off: set OTEL_ENDPOINT and LUMOZ_API_KEY (or LUMOZ_SECRET_ID)")
        return False

    resource = Resource.create(
        {
            "service.name": SERVICE_NAME,
            "deployment.environment": os.environ.get("DEPLOYMENT_ENVIRONMENT", "development"),
        }
    )
    provider = TracerProvider(resource=resource)
    token = base64.b64encode(key.encode()).decode()
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, headers={"authorization": f"Basic {token}"}))
    )
    trace.set_tracer_provider(provider)
    LangChainInstrumentor().instrument(tracer_provider=provider)
    logger.info("Lumoz tracing on: %s", endpoint)
    return True

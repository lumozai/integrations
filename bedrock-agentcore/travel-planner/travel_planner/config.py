"""Settings for the travel planner, read from the environment (and .env when run locally)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from langchain_aws import ChatBedrockConverse

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")

SERVICE_NAME = "lumoz-travel-planner"
REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"

# Claude Sonnet 4.6 through the US cross-region inference profile.
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-sonnet-4-6")
# Amazon Titan Text Embeddings V2 for the city guide index.
EMBED_MODEL_ID = os.environ.get("EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0")


def get_model() -> ChatBedrockConverse:
    """Bedrock chat model. Credentials: the execution role on AgentCore, AWS_PROFILE locally."""
    return ChatBedrockConverse(model=MODEL_ID, region_name=REGION)

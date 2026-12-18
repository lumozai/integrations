"""Shared configuration for the travel planner service."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google.adk.labs.openai import OpenAIResponsesLlm


ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")


DEFAULT_MODEL = "gpt-5.4-mini"


def get_model() -> OpenAIResponsesLlm:
    """Build the ADK OpenAI Responses API model from environment configuration."""
    model_name = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    return OpenAIResponsesLlm(model=model_name)

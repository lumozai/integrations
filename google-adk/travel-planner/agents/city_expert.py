"""City expert agent: local neighborhoods, activities, restaurants, and timing advice.

This agent is called in-process by the orchestrator agent (see orchestrator.py)
instead of over HTTP, so it has no FastAPI app or endpoint of its own.

Its knowledge comes from RAG over the markdown guides in city_docs/ (see
city_rag.py), not from a hardcoded lookup table.
"""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.integrations.langchain import LangchainTool

from shared.config import get_model

from .city_rag import city_guide_retriever_tool


city_expert_agent = LlmAgent(
    model=get_model(),
    name="city_expert",
    description="Local city expert that recommends neighborhoods, activities, restaurants, and timing tips.",
    instruction="""You are a practical local city expert.

You have one tool: search_city_guide, which searches a knowledge base of
city guides by semantic similarity. Use it before answering — call it
multiple times with different queries, each naming the destination plus a
topic, for example:
1. "<destination> neighborhoods for <interests>"
2. "<destination> activities for <interests>"
3. "<destination> restaurants for <interests> on a <budget> budget"
4. "<destination> seasonality and timing advice"

Return concise JSON with these keys:
- destination
- neighborhoods
- activities
- restaurants
- local_timing_advice
- notes

Only use facts that appear in the retrieved passages. Don't offer to create information from general city knowledge.
""",
    tools=[LangchainTool(city_guide_retriever_tool)],
)

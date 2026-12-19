"""The travel orchestrator and city expert as LangGraph agents (langchain create_agent), with their tools.

The city expert is a separate agent graph called from the orchestrator's city_expert tool, so its run
nests under that tool call in the same trace.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from langchain.agents import create_agent
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from .city_rag import search_city_guide
from .config import get_model

ORCHESTRATOR_PROMPT = """You are a friendly, concise travel planning concierge.

For travel planning requests:
1. Identify the destination, trip length, budget level, season if mentioned, and interests.
2. Use create_itinerary_skeleton to create the basic plan.
3. Use estimate_trip_budget to estimate costs.
4. Always use the city_expert tool to get local recommendations. Pass it a clear
   natural-language request that states the destination, trip length, budget,
   season, and interests.
5. Compose a practical itinerary that names specific places, meals, and pacing.

Do not include mechanics on how the output was generated.
Keep the final answer easy to scan."""

CITY_EXPERT_PROMPT = """You are a practical local city expert.

You have one tool: search_city_guide, which searches a knowledge base of
city guides by semantic similarity. Use it before answering. Call it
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

Only use facts that appear in the retrieved passages. Don't offer to create information from general city knowledge."""

DAILY_BUDGET_USD = {
    "low": {"lodging": 150, "food": 45, "transit": 20, "activities": 35},
    "medium": {"lodging": 240, "food": 80, "transit": 35, "activities": 70},
    "high": {"lodging": 420, "food": 150, "transit": 70, "activities": 140},
}


@tool
def estimate_trip_budget(destination: str, days: int = 3, budget: str = "medium", travelers: int = 2) -> dict[str, Any]:
    """Estimate a simple trip budget range for lodging, food, transit, and activities.

    Args:
        destination: City being visited.
        days: Number of days.
        budget: Budget level: low, medium, or high.
        travelers: Number of travelers.
    """
    level = budget.lower()
    daily = DAILY_BUDGET_USD.get(level, DAILY_BUDGET_USD["medium"])
    lodging_total = daily["lodging"] * days
    per_person_total = (daily["food"] + daily["transit"] + daily["activities"]) * days
    return {
        "destination": destination,
        "days": days,
        "travelers": travelers,
        "budget_level": level,
        "estimated_total_usd": lodging_total + per_person_total * travelers,
        "daily_assumptions_usd": daily,
        "note": "Airfare is excluded because the origin city is unknown.",
    }


@tool
def create_itinerary_skeleton(destination: str, days: int = 3, interests: list[str] | None = None) -> dict[str, Any]:
    """Create a high-level itinerary structure before local recommendations are added.

    Args:
        destination: City being visited.
        days: Number of days (1 to 10).
        interests: Traveler interests, e.g. ["beaches", "tacos"].
    """
    day_count = max(1, min(days, 10))
    skeleton = []
    for day in range(1, day_count + 1):
        if day == 1:
            theme = "arrival, easy neighborhood walk, and first meal"
        elif day == day_count:
            theme = "signature activity, flexible meal, and departure buffer"
        else:
            theme = "full day built around the highest-priority interests"
        skeleton.append({"day": day, "theme": theme})
    return {"destination": destination, "interests": [i.lower() for i in interests or []], "days": skeleton}


@lru_cache(maxsize=1)
def city_expert_agent():
    return create_agent(get_model(), tools=[search_city_guide], system_prompt=CITY_EXPERT_PROMPT, name="city_expert")


@tool
def city_expert(request: str) -> str:
    """Local city expert that recommends neighborhoods, activities, restaurants, and timing tips from the city guides.

    Args:
        request: Natural-language request stating the destination, trip length, budget, season, and interests.
    """
    result = city_expert_agent().invoke({"messages": [{"role": "user", "content": request}]})
    return result["messages"][-1].text


ORCHESTRATOR_TOOLS = ["create_itinerary_skeleton", "estimate_trip_budget", "city_expert"]


def build_orchestrator(checkpointer=None):
    """The orchestrator graph. With a checkpointer, each thread_id (the AgentCore session id) keeps its history."""
    return create_agent(
        get_model(),
        tools=[create_itinerary_skeleton, estimate_trip_budget, city_expert],
        system_prompt=ORCHESTRATOR_PROMPT,
        checkpointer=checkpointer,
        name="travel_orchestrator",
    )


@lru_cache(maxsize=1)
def orchestrator():
    return build_orchestrator(checkpointer=InMemorySaver())

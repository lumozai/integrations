"""Orchestrator agent: itinerary structure, budget, and city expert coordination.

Unlike the multi-agent-http example, the city expert is not a separate service
called over HTTP. It runs in the same process and is wired in as an ADK
AgentTool, so calling it is a normal (in-memory) tool call.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import LlmAgent
from google.adk.tools.agent_tool import AgentTool

from shared.config import get_model

from .city_expert import city_expert_agent
from .utils import parse_interests


def estimate_trip_budget(
    destination: str,
    days: int = 3,
    budget: str = "medium",
    travelers: int = 2,
) -> dict[str, Any]:
    """Estimate a simple trip budget range for lodging, food, transit, and activities."""
    level = budget.lower()
    daily_by_level = {
        "low": {"lodging": 150, "food": 45, "transit": 20, "activities": 35},
        "medium": {"lodging": 240, "food": 80, "transit": 35, "activities": 70},
        "high": {"lodging": 420, "food": 150, "transit": 70, "activities": 140},
    }
    daily = daily_by_level.get(level, daily_by_level["medium"])
    lodging_total = daily["lodging"] * days
    per_person_total = (daily["food"] + daily["transit"] + daily["activities"]) * days
    total = lodging_total + per_person_total * travelers

    return {
        "destination": destination,
        "days": days,
        "travelers": travelers,
        "budget_level": level,
        "estimated_total_usd": total,
        "daily_assumptions_usd": daily,
        "note": "Airfare is excluded because the origin city is unknown.",
    }


def create_itinerary_skeleton(
    destination: str,
    days: int = 3,
    interests_json: str = "[]",
) -> dict[str, Any]:
    """Create a high-level itinerary structure before local recommendations are added."""
    interests = parse_interests(interests_json)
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

    return {
        "destination": destination,
        "interests": interests,
        "days": skeleton,
    }


orchestrator_agent = LlmAgent(
    model=get_model(),
    name="travel_orchestrator",
    description="User-facing travel planning concierge that coordinates local expert recommendations.",
    instruction="""You are a friendly, concise travel planning concierge.

For travel planning requests:
1. Identify the destination, trip length, budget level, season if mentioned, and interests.
2. Use create_itinerary_skeleton to create the basic plan.
3. Use estimate_trip_budget to estimate costs.
4. Always use the city_expert tool to get local recommendations. Pass it a clear
   natural-language request that states the destination, trip length, budget,
   season, and interests.
5. Compose a practical itinerary that names specific places, meals, and pacing.

Do not include mechanics on how the output was generated. 
Keep the final answer easy to scan.""",
    tools=[
        create_itinerary_skeleton,
        estimate_trip_budget,
        AgentTool(agent=city_expert_agent),
    ],
)

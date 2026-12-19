"""Tool-selection check for the travel orchestrator, against Bedrock (needs AWS credentials with Bedrock access, e.g. AWS_PROFILE in .env).

A normal trip request should make the orchestrator call all three of its tools,
including the city_expert sub-agent, instead of answering from general knowledge.
"""

from __future__ import annotations

from travel_planner.agents import ORCHESTRATOR_TOOLS, build_orchestrator


def test_orchestrator_calls_planning_and_city_expert_tools():
    result = build_orchestrator().invoke(
        {"messages": [{"role": "user", "content": "Plan a 3-day San Diego trip with beaches, tacos, and one family-friendly activity."}]}
    )
    called = [call["name"] for message in result["messages"] for call in getattr(message, "tool_calls", None) or []]
    assert result["messages"][-1].text.strip()
    assert set(ORCHESTRATOR_TOOLS) <= set(called), f"tools called: {called}"

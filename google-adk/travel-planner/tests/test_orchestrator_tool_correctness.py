"""Basic DeepEval tool-correctness check for the travel_orchestrator agent.

Confirms the orchestrator calls all three of its tools for a normal trip
request - create_itinerary_skeleton, estimate_trip_budget, and the
city_expert sub-agent (wired in as an AgentTool) - instead of skipping one
and answering from its own general knowledge.
"""

from __future__ import annotations

import asyncio

from deepeval import assert_test
from deepeval.metrics import ToolCorrectnessMetric
from deepeval.test_case import LLMTestCase, ToolCall
from google.genai import types

from agents import orchestrator_agent
from shared.adk_runtime import AgentRuntime


def _run_and_collect_tool_calls(message: str) -> tuple[str, list[str]]:
    async def _run() -> tuple[str, list[str]]:
        runtime = AgentRuntime(agent=orchestrator_agent, app_name="travel_orchestrator_eval")
        session_id = await runtime.get_or_create_session(user_id="eval_user", session_id=None)

        tool_names: list[str] = []
        final_text = ""
        async for event in runtime.runner.run_async(
            user_id="eval_user",
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text=message)]),
        ):
            parts = getattr(getattr(event, "content", None), "parts", None) or []
            for part in parts:
                function_call = getattr(part, "function_call", None)
                if function_call and function_call.name:
                    tool_names.append(function_call.name)
                text = getattr(part, "text", None)
                if text:
                    final_text = text
        return final_text, tool_names

    return asyncio.run(_run())


def test_orchestrator_calls_planning_and_city_expert_tools():
    message = "Plan a 3-day San Diego trip with beaches, tacos, and one family-friendly activity."
    answer, tools_called = _run_and_collect_tool_calls(message)

    test_case = LLMTestCase(
        input=message,
        actual_output=answer,
        tools_called=[ToolCall(name=name) for name in tools_called],
        expected_tools=[
            ToolCall(name="create_itinerary_skeleton"),
            ToolCall(name="estimate_trip_budget"),
            ToolCall(name="city_expert"),
        ],
    )

    assert_test(test_case, [ToolCorrectnessMetric(threshold=1.0)])

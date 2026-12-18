"""Small helpers shared by the travel planner agents."""

from __future__ import annotations

import json


def parse_interests(interests_json: str | list[str] | None) -> list[str]:
    if isinstance(interests_json, list):
        return [str(item).lower() for item in interests_json]
    if not interests_json:
        return []
    try:
        parsed = json.loads(interests_json)
        if isinstance(parsed, list):
            return [str(item).lower() for item in parsed]
    except json.JSONDecodeError:
        pass
    return [item.strip().lower() for item in str(interests_json).split(",") if item.strip()]

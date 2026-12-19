# AgentCore Runtime needs an ARM64 image that serves /invocations and /ping on port 8080.
FROM --platform=linux/arm64 ghcr.io/astral-sh/uv:python3.11-bookworm-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

COPY app.py ./
COPY travel_planner ./travel_planner

EXPOSE 8080
# Run the synced venv directly: `uv run` would try to sync the dev group at startup.
CMD [".venv/bin/python", "app.py"]

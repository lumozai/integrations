"""Create or update the travel planner AgentCore Runtime from an image in ECR.

Runs as the deployer role (DEPLOY_PROFILE), waits until the runtime is READY, and saves the runtime ARN
as AGENT_RUNTIME_ARN in .env for client.py. Settings come from the environment or .env (see .env.example).

Usage: uv run python deploy_agent.py <image-tag>
"""

import os
import sys
import time
from pathlib import Path

import boto3
from dotenv import load_dotenv, set_key

ROOT_DIR = Path(__file__).resolve().parent
ENV_FILE = ROOT_DIR / ".env"
load_dotenv(ENV_FILE)


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


REGION = env("AWS_REGION", "us-east-1")
AGENT_NAME = env("AGENT_NAME", "lumoz_travel_planner")
ECR_REPOSITORY = env("ECR_REPOSITORY", "lumoz-travel-planner")
# DEPLOY_PROFILE unset means the standard credential chain.
session = boto3.Session(profile_name=env("DEPLOY_PROFILE"), region_name=REGION)
ACCOUNT = env("AWS_ACCOUNT_ID") or session.client("sts").get_caller_identity()["Account"]
REPO_URI = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{ECR_REPOSITORY}"
# Role name from infra/agentcore-travel-planner.yaml.
ROLE_ARN = env("RUNTIME_ROLE_ARN", f"arn:aws:iam::{ACCOUNT}:role/LumozTravelPlannerRuntimeRole")

# Plain settings only. The Lumoz API key is read from Secrets Manager by the execution role at startup.
ENVIRONMENT = {
    "AWS_REGION": REGION,
    "MODEL_ID": env("MODEL_ID", "us.anthropic.claude-sonnet-4-6"),
    "EMBED_MODEL_ID": env("EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0"),
    "OTEL_ENDPOINT": env("OTEL_ENDPOINT", "https://api.lumoz.ai/proxy/v1/traces"),
    "LUMOZ_SECRET_ID": env("LUMOZ_SECRET_ID", "lumoz-travel-planner/lumoz-api-key"),
    "DEPLOYMENT_ENVIRONMENT": env("RUNTIME_DEPLOYMENT_ENVIRONMENT", "production"),
}

if len(sys.argv) != 2:
    sys.exit("Usage: uv run python deploy_agent.py <image-tag>   (build_image.sh prints the tag)")
tag = sys.argv[1]
client = session.client("bedrock-agentcore-control")

params = dict(
    agentRuntimeArtifact={"containerConfiguration": {"containerUri": f"{REPO_URI}:{tag}"}},
    networkConfiguration={"networkMode": "PUBLIC"},
    roleArn=ROLE_ARN,
    environmentVariables=ENVIRONMENT,
    lifecycleConfiguration={"idleRuntimeSessionTimeout": 900, "maxLifetime": 3600},
)



def find_runtime(name: str) -> dict | None:
    """The runtime with this name, searching every page of ListAgentRuntimes."""
    kwargs: dict = {}
    while True:
        page = client.list_agent_runtimes(**kwargs)
        for runtime in page["agentRuntimes"]:
            if runtime["agentRuntimeName"] == name:
                return runtime
        if not page.get("nextToken"):
            return None
        kwargs["nextToken"] = page["nextToken"]


existing = find_runtime(AGENT_NAME)
if existing:
    runtime_id = existing["agentRuntimeId"]
    response = client.update_agent_runtime(agentRuntimeId=runtime_id, **params)
    print(f"Updated {AGENT_NAME} to {tag}")
else:
    response = client.create_agent_runtime(agentRuntimeName=AGENT_NAME, **params)
    runtime_id = response["agentRuntimeId"]
    print(f"Created {AGENT_NAME} with {tag}")

arn = response["agentRuntimeArn"]
print(f"Agent Runtime ARN: {arn}")
# The ARN is stable across updates (each update adds a version), so client.py can keep using it.
ENV_FILE.touch(exist_ok=True)
set_key(ENV_FILE, "AGENT_RUNTIME_ARN", arn, quote_mode="never")
print(f"Saved AGENT_RUNTIME_ARN to {ENV_FILE.name}")

for _ in range(120):
    r = client.get_agent_runtime(agentRuntimeId=runtime_id)
    if not r["status"].endswith("ING"):
        break
    time.sleep(5)
print(f"Status: {r['status']}  version: {r.get('agentRuntimeVersion')}")
if r.get("failureReason"):
    print(f"Failure reason: {r['failureReason']}")
    sys.exit(1)

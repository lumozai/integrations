"""Terminal chat client for the travel planner.

By default it calls the deployed agent on AgentCore Runtime with InvokeAgentRuntime, as the
invoke-only role (INVOKE_PROFILE in .env). With --local it calls the app on localhost:8080.

One session id is kept for the whole chat, so follow-up turns reach the same conversation.

Usage:
  uv run python client.py                      # AgentCore (AGENT_RUNTIME_ARN in .env)
  uv run python client.py --local              # local app (uv run python app.py)
  uv run python client.py -m "Plan a 2-day New York trip"   # one message, then exit
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from pathlib import Path

import boto3
import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
load_dotenv(ROOT_DIR / ".env")
REGION = os.environ.get("AWS_REGION") or "us-east-1"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Chat with the travel planner agent.")
    parser.add_argument("--local", action="store_true", help="Call the local app instead of AgentCore.")
    parser.add_argument("--url", default="http://localhost:8080/invocations", help="Local /invocations URL.")
    parser.add_argument("--arn", default=None, help="AgentCore Runtime ARN (default: AGENT_RUNTIME_ARN).")
    parser.add_argument(
        "--profile",
        default=os.environ.get("INVOKE_PROFILE") or None,
        help="AWS profile for InvokeAgentRuntime (default: INVOKE_PROFILE, else the standard credential chain).",
    )
    parser.add_argument("--user-id", default="demo_user")
    parser.add_argument("--session-id", default=None, help="Continue an existing session (33+ characters).")
    parser.add_argument("-m", "--message", default=None, help="Send one message and exit.")
    return parser.parse_args()


def runtime_arn(arg: str | None) -> str:
    arn = arg or os.environ.get("AGENT_RUNTIME_ARN")
    if not arn:
        raise SystemExit("No runtime ARN: deploy first, or pass --arn / set AGENT_RUNTIME_ARN.")
    return arn


class Chat:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        # AgentCore requires a runtimeSessionId of at least 33 characters.
        self.session_id = args.session_id or f"travel-{uuid.uuid4()}"
        if not args.local:
            self.arn = runtime_arn(args.arn)
            session = boto3.Session(profile_name=args.profile, region_name=REGION)
            self.agentcore = session.client("bedrock-agentcore")

    def send(self, message: str) -> dict:
        payload = {"message": message, "user_id": self.args.user_id}
        if self.args.local:
            response = requests.post(
                self.args.url,
                json=payload,
                headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": self.session_id},
                timeout=300,
            )
            body = response.json()
            if not response.ok:
                raise RuntimeError(f"HTTP {response.status_code}: {json.dumps(body)}")
            return body
        response = self.agentcore.invoke_agent_runtime(
            agentRuntimeArn=self.arn,
            runtimeSessionId=self.session_id,
            payload=json.dumps(payload),
            contentType="application/json",
            accept="application/json",
            qualifier="DEFAULT",
        )
        return json.loads(response["response"].read())


def main() -> None:
    args = parse_args()
    chat = Chat(args)
    target = args.url if args.local else chat.arn
    print(f"Chatting with {target}\nSession: {chat.session_id}")

    if args.message:
        print(f"\nAssistant: {chat.send(args.message).get('answer', '')}\n")
        return

    print("Type 'quit' or press Ctrl-D to exit.\n")
    while True:
        try:
            message = input("You: ").strip()
        except EOFError:
            print()
            return
        if not message:
            continue
        if message.lower() in {"quit", "exit"}:
            return
        try:
            body = chat.send(message)
        except Exception as exc:  # show the error and keep the chat open
            print(f"\nRequest failed: {exc}\n")
            continue
        if "error" in body:
            print(f"\nAgent error: {body['error']}\n")
            continue
        print(f"\nAssistant: {body.get('answer', '')}\n")


if __name__ == "__main__":
    main()

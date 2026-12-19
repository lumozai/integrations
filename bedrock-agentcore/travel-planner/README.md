# Travel Planner on Amazon Bedrock AgentCore Runtime

A LangGraph travel concierge deployed to [Amazon Bedrock AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agents-tools-runtime.html),
using Bedrock models and traced to Lumoz with OpenInference.

- The user chats with the `travel_orchestrator` agent.
- The orchestrator uses local tools for the itinerary structure and the budget estimate.
- The orchestrator calls the `city_expert` agent through a tool. The city expert answers with RAG: a
  `search_city_guide` tool over an in-memory vector store built from the guides in `travel_planner/city_docs/`.
- Both agents run in one container, so each turn is one trace.
- The AgentCore session id is the LangGraph `thread_id` and the OpenInference `session.id`, so follow-up
  turns keep their context and show up as one session in Lumoz.

No vector database, no OpenAI key: the chat model is Claude Sonnet 4.6 and the embeddings are Amazon Titan
Text Embeddings V2, both through Bedrock.

## Architecture

```text
client.py (terminal)
    |
    | InvokeAgentRuntime (SigV4, invoke-only IAM role)
    v
AgentCore Runtime: this container, ARM64, POST /invocations and GET /ping on :8080
    |
    v
LangGraph travel_orchestrator  (ChatBedrockConverse)
    |-- create_itinerary_skeleton tool
    |-- estimate_trip_budget tool
    `-- city_expert tool
            |
            v
        LangGraph city_expert  (ChatBedrockConverse)
            `-- search_city_guide tool
                    `-- InMemoryVectorStore + BedrockEmbeddings (Titan V2)

Spans --OTLP/HTTP--> Lumoz
```

## Layout

```text
app.py                          AgentCore entrypoint (BedrockAgentCoreApp); sets session.id and user.id
client.py                       Terminal chat client: AgentCore by default, --local for localhost
travel_planner/agents.py        travel_orchestrator and city_expert agents and their tools
travel_planner/city_rag.py      search_city_guide tool over city_docs/*.md
travel_planner/tracing.py       Lumoz OTLP exporter and LangChain instrumentation
travel_planner/config.py        Model ids and region
tests/                          Tool-selection check (calls Bedrock)
Dockerfile                      ARM64 image, as AgentCore Runtime requires
build_image.sh                  Builds the image in CodeBuild (native ARM64) and pushes it to ECR
deploy_agent.py                 Creates or updates the runtime and saves its ARN to .env
infra/agentcore-travel-planner.yaml   CloudFormation: ECR, IAM roles, CodeBuild
```

See [INSTRUMENTATION.md](INSTRUMENTATION.md) for the tracing setup.

## Prerequisites

- Python 3.11+, [uv](https://docs.astral.sh/uv/) and `zip`
- AWS CLI v2 and an AWS account where you can create IAM roles
- A region with AgentCore Runtime. The defaults use `us-east-1`, which matches the `us.` cross-region
  inference profile for Claude.
- Bedrock access to `us.anthropic.claude-sonnet-4-6` and `amazon.titan-embed-text-v2:0` in that region.
  Check the model catalog in the Bedrock console.
- A Lumoz API key (optional; the agent runs without one, it just doesn't export traces)

## Run locally

Local runs call Bedrock with your own credentials. Nothing is deployed.

```bash
cp .env.example .env    # set AWS_PROFILE if you don't use the default credentials; LUMOZ_API_KEY is optional
uv sync
uv run python app.py                      # terminal 1, serves :8080
uv run python client.py --local           # terminal 2
uv run pytest -q                          # tool-selection check
```

Try `Plan a 3-day San Diego trip with beaches, tacos, and one family-friendly activity.`, then
`Make it cheaper and add more outdoor time.`

## Deploy to AgentCore Runtime

### 1. Create the AWS resources

`infra/agentcore-travel-planner.yaml` creates:

| Resource | Name | Purpose |
|---|---|---|
| ECR repository | `lumoz-travel-planner` | Agent image (immutable tags, scan on push) |
| Execution role | `LumozTravelPlannerRuntimeRole` | Assumed by AgentCore to run the container: pull the image, write logs, call Bedrock, read the Lumoz secret |
| S3 bucket and CodeBuild project | `lumoz-travel-planner-build-<account>-<region>`, `lumoz-travel-planner-build` | Builds the ARM64 image natively, so you don't need Docker or an ARM machine |
| Deployer role | `LumozTravelPlannerDeployerRole` | Upload source, start builds, create and update the runtime. No Bedrock model access. |
| Invoker role | `LumozTravelPlannerInvokerRole` | `bedrock-agentcore:InvokeAgentRuntime` on this runtime only |

Deploy it as an administrator. `DeployerPrincipalArn` is the IAM user or role that will assume the deployer
role; `InvokerPrincipalArn` defaults to the same principal.

```bash
aws cloudformation deploy \
  --stack-name lumoz-travel-planner \
  --template-file infra/agentcore-travel-planner.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --region us-east-1 \
  --parameter-overrides DeployerPrincipalArn=arn:aws:iam::<account-id>:user/<your-user>
```

### 2. Add AWS CLI profiles for the two roles

In `~/.aws/config`, with `source_profile` set to the profile of the principal you passed above:

```ini
[profile travel-planner-deployer]
role_arn = arn:aws:iam::<account-id>:role/LumozTravelPlannerDeployerRole
source_profile = <your-profile>
region = us-east-1

[profile travel-planner-invoker]
role_arn = arn:aws:iam::<account-id>:role/LumozTravelPlannerInvokerRole
source_profile = <your-profile>
region = us-east-1
```

Then in `.env`:

```bash
DEPLOY_PROFILE=travel-planner-deployer
INVOKE_PROFILE=travel-planner-invoker
```

### 3. Store the Lumoz API key (optional)

The runtime reads the key from Secrets Manager, so it never appears in the image or the runtime's
environment variables. The execution role can read secrets under `lumoz-travel-planner/` only.

```bash
read -rs LUMOZ_API_KEY    # paste client_id:client_secret; keeps it out of shell history
aws secretsmanager create-secret --region us-east-1 \
  --name lumoz-travel-planner/lumoz-api-key \
  --secret-string "$LUMOZ_API_KEY"
unset LUMOZ_API_KEY
```

The value can be the raw `client_id:client_secret` string or JSON with a `LUMOZ_API_KEY` key.

### 4. Build, deploy, chat

```bash
./build_image.sh                          # builds in CodeBuild, pushes to ECR, prints the image tag
uv run python deploy_agent.py <tag>       # creates or updates the runtime; saves AGENT_RUNTIME_ARN to .env
uv run python client.py                   # chat as the invoker role
uv run python client.py -m "Plan a 2-day New York trip"   # one message, then exit
```

Each deploy of a new tag creates a new runtime version; the runtime ARN stays the same.

All names (account, region, repository, roles, bucket, CodeBuild project, secret) come from `.env`, with
defaults that match the CloudFormation template. See `.env.example`.

## View in Lumoz

Each chat turn is one trace, rooted at `travel_orchestrator`, under the service name `lumoz-travel-planner`.
Turns from one client session share a `session.id`.

```text
travel_orchestrator (CHAIN)
|-- ChatBedrockConverse (LLM: messages, model, token counts)
|-- create_itinerary_skeleton, estimate_trip_budget (TOOL)
`-- city_expert (TOOL)
    `-- city_expert (CHAIN)
        |-- ChatBedrockConverse (LLM)
        `-- search_city_guide (TOOL) -> VectorStoreRetriever (RETRIEVER: 4 documents)
```

The runtime logs `Lumoz tracing on` on the first request of a session, or a warning if the key or endpoint
is missing. Logs are in CloudWatch under `/aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT`.

## Clean up

```bash
# Delete the runtime (as the deployer)
aws bedrock-agentcore-control delete-agent-runtime --profile travel-planner-deployer --region us-east-1 \
  --agent-runtime-id <runtime-id>          # the last part of AGENT_RUNTIME_ARN

# Empty the build bucket, then delete the stack (the ECR repository is emptied on delete)
aws s3 rm s3://lumoz-travel-planner-build-<account-id>-us-east-1 --recursive
aws cloudformation delete-stack --stack-name lumoz-travel-planner --region us-east-1
aws secretsmanager delete-secret --secret-id lumoz-travel-planner/lumoz-api-key --region us-east-1
```

## Notes

- **Agent name.** `deploy_agent.py` updates any runtime in the account and region named `AGENT_NAME`, and
  the roles only allow runtimes with the stack's `AgentName`. To run a second copy, give the stack a
  different `AgentName` (`--parameter-overrides ... AgentName=my_travel_planner`) and set the same value
  as `AGENT_NAME` in `.env`.
- **Session state is in memory.** The LangGraph checkpointer lives in the container. AgentCore keeps a
  session on the same microVM until it is idle for 15 minutes or reaches 1 hour (`lifecycleConfiguration`
  in `deploy_agent.py`); after that the conversation starts fresh.
- **Clients.** `client.py` signs requests with IAM (SigV4). For a browser app, call the runtime from a
  backend that holds the invoker role, or configure a JWT authorizer on the runtime instead of IAM.

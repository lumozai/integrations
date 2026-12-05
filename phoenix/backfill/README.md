# Phoenix → Lumoz Backfill

Copy traces you already have in [Arize Phoenix](https://github.com/Arize-ai/phoenix) into Lumoz.

The script reads spans from a Phoenix project, rebuilds them as the OpenTelemetry (OTLP) spans your application originally sent, and posts them to Lumoz. It remembers how far it got, so you can run it again later and it sends only what is new.

Use it to bring history into Lumoz when you start using Lumoz after Phoenix. To send **new** traces to both tools going forward, add a second exporter to your application instead — see the other examples in this repo.

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env    # then fill in your keys
```

| Variable | Required | Purpose |
|---|---|---|
| `LUMOZ_API_KEY` | yes | Your Lumoz API key (`client_id:client_secret`) |
| `PHOENIX_API_KEY` | no | Only if your Phoenix server requires authentication |
| `PHOENIX_COLLECTOR_ENDPOINT` | no | Phoenix URL. Default `http://localhost:6006` |
| `OTEL_ENDPOINT` | no | Lumoz ingest endpoint. Default `https://api.lumoz.ai/proxy/v1/traces` |
| `REDACT_SALT` | no | Salt for `hash` redaction, at least 16 bytes. Default: generated once in `~/.lumoz/redact_salt` (see [Redacting PII](#redacting-pii)) |

Values set in your shell override `.env`. Not sure your key and network work? Run [`connectivity/test_connectivity.py`](../../connectivity) first.

## Run

Run it with no arguments and it asks for what it needs:

```bash
uv run phoenix_to_lumoz.py
```

```
Connecting to Phoenix at http://localhost:6006 ...
  connected: 2 project(s) found
Loading the Phoenix client library (slow on the first run) ...
Phoenix projects:
  1. travel-planner
  2. default
Phoenix project (number or name): 1
Lumoz app [travel-planner]:
Lumoz env [phoenix]: prod
Framework that emitted these spans (name, or Enter to skip): langchain
Days of history to read [30]: 7
travel-planner -> app=travel-planner env=prod: reading 2026-10-17T... .. 2026-10-24T...
Counting what is new (nothing is sent yet) ...
  128 spans read from Phoenix
Send 128 spans from 'travel-planner' to Lumoz app=travel-planner env=prod? [Y/n]: y
Reading from Phoenix and sending in batches to https://api.lumoz.ai/proxy/v1/traces ...
  sent 128 of 128 spans (through 2026-10-24T17:57:24.022466+00:00)
Done: 128 spans sent.
```

Or pass everything as flags to run without prompts:

```bash
uv run phoenix_to_lumoz.py --project travel-planner --app travel-planner --env prod \
    --framework langchain --days 7 --yes
```

Try `--dry-run` first to read and convert without sending anything.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `--project` | prompted | Phoenix project to read |
| `--app` | the Phoenix project name | Lumoz app name (sent as `service.name`) |
| `--env` | `phoenix` | Lumoz environment (sent as `deployment.environment`) |
| `--days` | `30` | How far back to read |
| `--framework` | none | Library that produced the spans, e.g. `langchain`, `openai`, `google_adk`. See `--list-frameworks` |
| `--allow-unknown-framework` | off | Accept a `--framework` that is not in the list |
| `--redact` | off | Redact PII before sending. See [Redacting PII](#redacting-pii) |
| `--redact-config` | none | YAML with custom patterns and per-attribute rules; implies `--redact` |
| `--hash` | off | Replace matches with stable hashed codes instead of placeholders; implies `--redact` |
| `--show-redactions` | off | Print what was redacted, with samples of the **original** text |
| `--ignore-watermark` | off | Re-read the whole `--days` window instead of resuming |
| `--dry-run` | off | Read and convert only; sends nothing and keeps the watermark |
| `-y`, `--yes` | off | Skip the confirmation prompt |
| `--phoenix-url` | `http://localhost:6006` | Phoenix server |
| `--endpoint` | see above | Lumoz ingest endpoint |
| `--state-file` | `~/.lumoz/phoenix_backfill_state.json` | Where progress is stored |

If you leave out `--project`, `--app` or `--env`, the script asks for those and for the framework, whether to redact PII (default no), days and whether to resume. If you pass all three it runs without asking.

## Resuming

Progress is saved per **Phoenix project + app + env**, so each combination has its own position. After each batch is accepted by Lumoz the position moves forward; if a run is interrupted (Ctrl-C prints what it was doing and how much was saved), the next one continues where it stopped. A run reads from the later of the saved position and `--days` ago.

Spans that reach Phoenix *after* the saved position has passed their start time are not picked up by a normal run. To catch those, re-read the window with `--ignore-watermark`. That can send spans a second time.

## Redacting PII

Redaction is **off by default**. Add `--redact` to remove personal data from spans on your machine, before they are sent.

It uses the Lumoz redaction library, `lumoz-redaction`, which is not published yet. Until it is, install it into this project's environment from a Lumoz checkout. The library runs on patterns only: it downloads no language model and makes no network calls.

```bash
uv pip install -e <path to mvp>/platform-services/lumoz-redaction
```

`uv sync` removes packages that are not in `uv.lock`, including this one, so run the install again after `uv sync`. Use `uv run --no-sync` to keep it.

```bash
uv run --no-sync phoenix_to_lumoz.py --redact --dry-run --show-redactions   # preview first
uv run --no-sync phoenix_to_lumoz.py --redact                               # then send
```

```
PII redaction: on (mask, settings e84948012570)
...
Redacted 11 item(s) in 2 span(s):
       1  CREDIT_CARD      llm.input_messages.*.message.content
       1  EMAIL_ADDRESS    llm.input_messages.*.message.content
       1  PHONE_NUMBER     llm.input_messages.*.message.content
       1  secret name      api_key
       ...
Samples (these show the ORIGINAL text; do not share this output):
  EMAIL_ADDRESS    llm.input_messages.*.message.content: 'jane.doe@example.com' -> [REDACTED:EMAIL_ADDRESS]
  SECRET           output.value: 'Bear…' -> [REDACTED:SECRET]
```

**What it finds:** email addresses, phone numbers with a `+` country code or with separators or parentheses, IPv4 and IPv6 addresses, payment cards that pass the Luhn check, US SSN, ITIN, passport, driver's licence and bank numbers, Indian PAN, GSTIN and passport numbers, IBANs, crypto wallet addresses, common API keys and tokens, and private keys. A bare run of digits is not treated as a phone number.

**How it handles each attribute:**

- Every text value is scanned: inputs and outputs, message contents, tool parameters, `metadata` and other JSON values, `user.id` and `session.id`, event names and attributes such as exception messages, the span name and the status message. JSON-string attributes such as `metadata` are scanned after they are decoded, exactly as they will be sent. Each match becomes `[REDACTED:EMAIL_ADDRESS]` and so on. The attribute name helps detection: a card number under `payment.card_number` is found even without separators.
- An attribute with a credential name, such as `api_key`, `password` or `token`, is removed.
- An attribute whose name contains personal data is removed.
- **Left as-is by default:** `openinference.span.kind`, MIME types, `llm.model_name`, `llm.provider`, `llm.system`, `llm.finish_reason`, `tool.name` and token counts. Add a rule in the config to change any of them. If `user.id` or `session.id` are opaque IDs, add `user.id: keep`.

**Hash mode.** With `--hash` (or `action: hash` in the config), each match becomes a stable code instead, such as `[REDACTED:EMAIL_ADDRESS:2a92beb963f6]`. The same value gets the same code everywhere, so traces from the same user still group together in Lumoz. API keys and other secrets are always `[REDACTED:SECRET]`.

The code is keyed with a salt, taken from the first of: `REDACT_SALT`, `salt:` in the config, or `~/.lumoz/redact_salt`. If none exists, the first hashing run generates a random salt into `~/.lumoz/redact_salt`, readable only by you, and says so. A salt file that other users can read is refused. Back that file up and use the same salt on every run and every machine: a different salt gives every value a different code. Keep it secret: anyone with the salt can test guesses against a code. The salt is never sent to Lumoz.

### Config file

`--redact-config redact.yaml` lets you add your own patterns, turn detectors off, and set rules for specific attributes. See [`redact.example.yaml`](redact.example.yaml):

```yaml
patterns:
  - name: employee_id
    regex: 'EMP-\d{6}'               # ignores case
recognizers:                         # Presidio's recognizer format, for scores and deny lists
  - name: Codename recognizer
    supported_entity: CODENAME
    deny_list: [Project Phoenix]
attributes:
  metadata.customer_email: drop     # drop | mask | hash | keep
  metadata.account_number: hash
action: mask                        # mask or hash for detector matches
```

- `patterns` become placeholders named after the pattern, such as `[REDACTED:EMPLOYEE_ID]`. Regexes use Python regex syntax and ignore case, as in Presidio.
- `recognizers` takes [Presidio's recognizer format](https://microsoft.github.io/presidio/analyzer/adding_recognizers/): `name`, `supported_entity`, `patterns` with a `score`, and `deny_list`. Presidio runs them as-is. Context words and languages other than English are not supported.
- `detectors` picks the built-in detectors: `email`, `phone`, `ip`, `credit_card`, `ssn`, `us_ids`, `india_ids`, `iban`, `crypto` and `secret`. `secret` is always on.
- Attribute rules use `*` wildcards on the attribute name, with or without the `event.` prefix for event attributes. Rules also reach fields inside JSON attributes such as `metadata`: `metadata.customer_email` matches the `customer_email` field of the decoded `metadata` object. The first matching rule wins, and rules override the detectors and the default list above. `mask` and `hash` replace the whole value with `[REDACTED:VALUE]` or `[REDACTED:VALUE:<code>]`. A `drop`, `mask` or `hash` rule on an object applies to the whole object. A `keep` rule also applies to descendants unless an earlier rule matches a child. Every original key is checked before its value is processed. A credential or PII key and its subtree are removed, including under `keep`, and the key is excluded from report labels.
- `skip` adds attributes to leave untouched. Their names are still checked.

### Things to know

- **Best effort, not a guarantee.** It does not find names, street addresses or other free-text identifiers. Run with `--dry-run --show-redactions` on your own data and review the output before sending.
- **Nothing is sent unscanned.** An attribute too large to scan (over 4 MB) is removed and listed in the report. If the span name or status message cannot be scanned, or redaction fails, the script stops rather than send the span.
- **Past runs are not re-redacted.** Spans already sent stay as they were sent. The script records a fingerprint of the redaction settings (including the salt, never the salt itself) with the saved position and warns when they change between runs.
- **Redacted text in JSON.** A match inside a JSON value is replaced, and the JSON stays valid.
- **Very dense values are slow.** A single value with thousands of matches, such as a tool result listing 4,000 email addresses, takes a few seconds to redact.
- `--show-redactions` prints the original text, except secrets, which show only their first characters. Keep that output private.

Tests: `uv run --no-sync python -m unittest test_redact test_otlp_redaction -v` (no network or Phoenix server needed; needs the library installed). `test_otlp_redaction` checks the serialized OTLP span and loads the Phoenix client library, which is slow on the first run.

## What is copied

What Phoenix keeps is rebuilt as it was sent: span and trace IDs, parent links, names, start and end times, status, events, and all attributes, including the OpenInference span kind, messages, token counts, and JSON-valued attributes such as `metadata`.

Phoenix does not keep everything it receives, so a few things cannot be restored:

| Not stored by Phoenix | What the script does |
|---|---|
| Resource attributes (`service.name`, `deployment.environment`, …) | Sets `service.name` and `deployment.environment` from `--app` and `--env`, and `project.name` from the Phoenix project |
| Which library emitted the span | Set it with `--framework`; otherwise it is left blank |
| Span links, trace state, flags, OTel span kind | Left out |

Also from Phoenix's own storage: timestamps have microsecond precision, and the key order inside JSON-valued attributes may differ from the original.

Every backfilled span carries the resource attribute `backfill.source=phoenix`.

### `--framework` names

Run `uv run phoenix_to_lumoz.py --list-frameworks` for the full list. They are the [OpenInference](https://github.com/Arize-ai/openinference) instrumentation names, written with underscores (`llama_index`, `openai_agents`, `claude_agent_sdk`, …) plus a few others such as `google_adk`, `vercel_ai` and `mastra`. A typo gets a suggestion:

```
Unknown framework 'langchian'. Did you mean: langchain, langchain_v0?
```

LangGraph applications are traced by the LangChain instrumentation, so use `langchain`.

## Large projects and big requests

- Spans are sent in batches of up to 500, and each request is kept under a size limit. If Lumoz still answers `413 Request Too Long`, the script splits the batch in half and retries, as many times as needed.
- A single span too large for Lumoz to accept stops the run with a message naming it. The saved position does not move past it.
- Phoenix servers older than the version that added sorting return spans newest-first. The script detects this and reads the whole window into memory to sort it. For a very large window, use a smaller `--days`.

## Troubleshooting

| Symptom | Check |
|---|---|
| `Set LUMOZ_API_KEY` | Put the key in `.env` or export it |
| `403` mentioning `Credential` / `Signature` | The request reached the wrong endpoint. Use the default endpoint or the one Lumoz gave you |
| `401` / `403` otherwise | Key format is `client_id:client_secret`; try `connectivity/test_connectivity.py` |
| `Input ended before every question was answered` | Running without a terminal: pass `--project`, `--app` and `--env` |
| `Nothing new to send` | Everything in the window was already sent. Use `--ignore-watermark` to re-read it |
| Stops at `Connecting to Phoenix` or `Cannot reach …` | The connection attempt gives up after 10 seconds. Check the URL and that the server is running. |
| Cannot reach Phoenix | Check `PHOENIX_COLLECTOR_ENDPOINT` / `--phoenix-url`, and `PHOENIX_API_KEY` if auth is on |

## Notes

- The script imports `phoenix.trace`, which is internal to the Phoenix package, so `pyproject.toml` pins `arize-phoenix`. This is the client library only; your Phoenix **server** can be any version.
- Your Phoenix data is only read, never changed.
- Redaction applies to what is sent to Lumoz. It never modifies Phoenix.

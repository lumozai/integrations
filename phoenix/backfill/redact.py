"""Client-side PII redaction for spans, applied before anything is sent to Lumoz.

Uses the lumoz-redaction library. Best-effort pattern matching, not a compliance guarantee: it
finds emails, phone numbers, IP addresses, payment cards, US and Indian ID numbers, bank and
crypto identifiers, API keys and private keys. It does not find names or street addresses.
Review a `--show-redactions` sample on your own data.

Each attribute is redacted on its own, with its name as context:
  * a structural attribute in SKIP (span kind, MIME types, model name, token counts) is kept as-is;
  * an attribute with a credential name (api_key, password, token, ...) is removed;
  * an attribute whose name contains PII is removed;
  * every other value is scanned, including JSON values, and each match is replaced.
An attribute that cannot be scanned completely is removed, never sent unscanned.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections import Counter
from typing import Any, Optional

SAMPLES_PER_TYPE = 3
SALT_MIN_BYTES = 16

# Large LLM inputs and outputs are common, so allow up to 4 MB per attribute and 16 MB per span.
FIELD_BYTES = 4_000_000
SPAN_BYTES = 16_000_000

# Attributes that are structure, not content.
SKIP = (
    "openinference.span.kind",
    "input.mime_type",
    "output.mime_type",
    "llm.model_name",
    "llm.provider",
    "llm.system",
    "llm.finish_reason",
    "tool.name",
    "*.token_count.*",
)

INSTALL_HINT = (
    "Redaction needs the lumoz-redaction library, which is not published yet. Install it into this "
    "project's environment from a Lumoz checkout:\n"
    "  uv pip install -e <path to mvp>/platform-services/lumoz-redaction"
)

_OMISSION_LABELS = {"credential_key": "secret name", "sensitive_key": "PII in name"}


class RedactionError(Exception):
    """Redaction failed; the caller must stop rather than send the span unredacted."""


class ConfigError(Exception):
    pass


def _generalize(key: str) -> str:
    """llm.input_messages.3.message.content -> llm.input_messages.*.message.content"""
    return re.sub(r"\.\d+(?=\.|$)", ".*", key)


def _groups(analyzer_results: list[Any]) -> list[tuple[int, int]]:
    """Original-text ranges of the replaced spans: overlapping matches merge into one range,
    the way the library merges them before replacing. Touching matches stay separate."""
    ranges: list[list[int]] = []
    for r in sorted(analyzer_results, key=lambda r: (r.start, r.end)):
        if ranges and r.start < ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], r.end)
        else:
            ranges.append([r.start, r.end])
    return [(s, e) for s, e in ranges]


def _at(value: Any, path: tuple) -> Any:
    for step in path:
        value = value[step]
    return value


def _shown(entity: str, original: str) -> str:
    """Sample text for the report. Secrets show only their first characters."""
    if entity == "SECRET":
        return repr(original[:4] + "…")
    return repr(original)


class Redactor:
    def __init__(self, salt: Optional[str] = None) -> None:
        try:
            import lumoz_redaction
        except ImportError:
            raise ConfigError(INSTALL_HINT) from None
        self._lib = lumoz_redaction
        salt = salt or None
        self.mode = "hash" if salt else "mask"
        try:
            self._redactor = lumoz_redaction.Redactor.from_config(
                {"action": self.mode}, hash_salt=salt
            )
        except lumoz_redaction.ConfigError as e:
            raise ConfigError(f"REDACT_SALT: {e}") from None
        policy = self._redactor.policy
        settings = {
            "library": _dist_version(),
            "policy": [policy.version, list(policy.entities), policy.min_score, policy.action],
            "skip": list(SKIP),
            # the salt itself is never stored: only a fingerprint, so a changed salt is noticed
            "salt": hashlib.sha256(b"phoenix-backfill:" + salt.encode()).hexdigest() if salt else "",
        }
        self.settings_id = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:12]
        self.counts: Counter[tuple[str, str]] = Counter()  # (what, generalized attribute)
        self.samples: dict[str, list[tuple[str, str, str]]] = {}
        self.spans_touched = 0
        self.values_redacted = 0

    # -- public ------------------------------------------------------------ #
    def redact_span(self, span: dict[str, Any]) -> dict[str, Any]:
        """Return a redacted copy of a Phoenix REST span; the input is not modified."""
        before = self.values_redacted
        budget = self._lib.Budget(field_bytes=FIELD_BYTES, request_bytes=SPAN_BYTES)
        try:
            out = dict(span)
            out["name"] = self._text(span.get("name") or "", "<span name>", budget)
            out["status_message"] = self._text(span.get("status_message") or "", "<status message>", budget)
            out["attributes"] = self._attributes(span.get("attributes") or {}, "", budget)
            out["events"] = [
                {**e, "attributes": self._attributes(e.get("attributes") or {}, "event.", budget)}
                for e in span.get("events", [])
            ]
        except RedactionError as e:
            raise RedactionError(f"span {span.get('context', {}).get('span_id')}: {e}") from None
        except Exception as e:  # fail closed: never fall back to the raw span
            raise RedactionError(f"span {span.get('context', {}).get('span_id')}: {e}") from e
        if self.values_redacted > before:
            self.spans_touched += 1
        return out

    def report(self, show_samples: bool = False) -> str:
        if not self.counts:
            return "No PII found."
        lines = [f"Redacted {self.values_redacted} item(s) in {self.spans_touched} span(s):"]
        for (what, attr), n in sorted(self.counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {n:>6}  {what:<16} {attr}")
        if show_samples and self.samples:
            lines.append("Samples (these show the ORIGINAL text; do not share this output):")
            for what, items in sorted(self.samples.items()):
                for attr, original, replacement in items:
                    lines.append(f"  {what:<16} {attr}: {original} -> {replacement}")
        return "\n".join(lines)

    # -- internals --------------------------------------------------------- #
    def _text(self, text: str, label: str, budget: Any) -> str:
        if not text:
            return text
        result = self._redactor.redact_value(text, budget=budget)
        if result.disposition != "redacted":
            # The span name and status message are required fields, so stop instead of dropping.
            reasons = ", ".join(result.metadata["reason_codes"])
            raise RedactionError(f"{label} could not be scanned ({reasons})")
        self._record(text, result.metadata, label, wrapped=False)
        return result.value

    def _attributes(self, attrs: dict[str, Any], prefix: str, budget: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in attrs.items():
            full = prefix + key
            if any(fnmatch.fnmatchcase(key, p) for p in SKIP):
                out[key] = value
                continue
            # One entry per call, so the name is the context for its value and each attribute
            # gets its own size limit.
            entry = {key: value}
            result = self._redactor.redact_value(entry, budget=budget)
            if result.disposition != "redacted":
                reasons = ", ".join(result.metadata["reason_codes"])
                self._count(f"removed ({reasons})", full)
                continue
            self._record(entry, result.metadata, full, wrapped=True)
            out.update(result.value)
        return out

    def _record(self, original: Any, metadata: dict, label: str, *, wrapped: bool) -> None:
        for omission in metadata["omissions"]:
            what = _OMISSION_LABELS.get(omission["reason"], f"removed ({omission['reason']})")
            self._count(what, label)
        for p in metadata["passes"]:
            anon = p["anonymizer_result"]
            if anon is None:
                continue
            items = sorted(anon.items, key=lambda it: it.start)
            ranges = _groups(p["analyzer_results"])
            if p["target"] == "key":
                # The whole entry was removed and counted as an omission above; only sample it.
                target, replacement = p["path"][-1], "(removed)"
            else:
                target, replacement = _at(original, p["path"]) if wrapped else original, None
                if not isinstance(target, str):
                    target = str(target)  # numbers are scanned as their text
            for i, item in enumerate(items):
                if replacement is None:
                    self._count(item.entity_type, label)
                if len(ranges) == len(items):
                    start, end = ranges[i]
                    shown = _shown(item.entity_type, target[start:end])
                    self._sample(item.entity_type, label, shown, replacement or item.text)

    def _count(self, what: str, key: str) -> None:
        self.counts[(what, _generalize(key))] += 1
        self.values_redacted += 1

    def _sample(self, what: str, key: str, original: str, replacement: str) -> None:
        bucket = self.samples.setdefault(what, [])
        if len(bucket) < SAMPLES_PER_TYPE:
            bucket.append((_generalize(key), original, replacement))


def _dist_version() -> Optional[str]:
    try:
        from importlib.metadata import version

        return version("lumoz-redaction")
    except Exception:
        return None

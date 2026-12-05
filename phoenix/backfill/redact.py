"""Client-side PII redaction for spans, applied before anything is sent to Lumoz.

Uses redaction from lumoz-utils. Best-effort pattern matching, not a compliance guarantee: it
finds emails, phone numbers, IP addresses, payment cards, US and Indian ID numbers, bank and
crypto identifiers, API keys and private keys, plus any patterns you add. It does not find names
or street addresses. Review a `--show-redactions` sample on your own data.

Rules, in order of precedence for each attribute:
  1. `attributes` in the config (glob on the attribute key): drop | mask | hash | keep
  2. built-in skip list (+ `skip` in the config): left untouched
  3. otherwise the value is scanned with the enabled detectors and your patterns, with the
     attribute name as context. An attribute with a credential name (api_key, password, ...) or
     with PII in its name is removed. An attribute that cannot be scanned completely is removed,
     never sent unscanned.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import yaml

SAMPLES_PER_TYPE = 3

# Large LLM inputs and outputs are common, so allow up to 4 MB per attribute and 16 MB per span.
FIELD_BYTES = 4_000_000
SPAN_BYTES = 16_000_000

# Attributes that are structure, not content. user.id and session.id are scanned: add a `keep`
# rule for them if they are opaque IDs.
DEFAULT_SKIP = (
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

# Detector names in the config -> library entity types. Library entity names are accepted too.
DETECTORS = {
    "email": ("EMAIL_ADDRESS",),
    "phone": ("PHONE_NUMBER",),
    "ip": ("IP_ADDRESS",),
    "credit_card": ("CREDIT_CARD",),
    "ssn": ("US_SSN",),
    "secret": ("SECRET",),
    "us_ids": ("US_ITIN", "US_PASSPORT", "US_DRIVER_LICENSE", "US_BANK_NUMBER"),
    "india_ids": ("IN_PAN", "IN_GSTIN", "IN_PASSPORT"),
    "iban": ("IBAN_CODE",),
    "crypto": ("CRYPTO",),
}
_ATTR_ACTIONS = ("drop", "mask", "hash", "keep")
_ALLOWED_CONFIG_KEYS = {"detectors", "patterns", "recognizers", "action", "salt", "attributes", "skip"}
_PATTERN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
SALT_MIN_BYTES = 16
DEFAULT_SALT_FILE = Path.home() / ".lumoz" / "redact_salt"
REMOVED_NAME = "<removed attribute name>"
DEFAULT_PATTERN_SCORE = 0.85

INSTALL_HINT = (
    "Redaction needs lumoz-utils. Install it into this project's environment with GitHub access:\n"
    "  uv pip install 'lumoz-utils @ git+https://github.com/lumozai/lumoz-utils.git@v0.1.0'\n"
    "Then run the backfill with uv run --no-sync."
)

_FAILURES = {"detection_failed", "anonymization_failed"}
_OMISSION_LABELS = {"credential_key": "secret name", "sensitive_key": "PII in name"}
_OMIT_ATTRIBUTE = object()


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


def _entities(detectors: Optional[list[Any]]) -> Optional[list[str]]:
    """Map config detector names to library entity types. SECRET is always on."""
    if detectors is None:
        return None
    if not isinstance(detectors, list):
        raise ConfigError("detectors must be a list")
    out: list[str] = []
    for d in detectors:
        if isinstance(d, str) and d in DETECTORS:
            out.extend(DETECTORS[d])
        elif isinstance(d, str) and d.isupper():
            out.append(d)
        else:
            raise ConfigError(f"unknown detector {d!r}; valid: {', '.join(DETECTORS)} or a library entity type")
    if "SECRET" not in out:
        out.append("SECRET")
    return list(dict.fromkeys(out))


def _pattern_recognizers(patterns: Optional[list[Any]]) -> list[dict[str, Any]]:
    """Short form `{name, regex[, score]}` -> a Presidio-style recognizer for entity NAME."""
    out = []
    if not isinstance(patterns or [], list):
        raise ConfigError("patterns must be a list")
    for p in patterns or []:
        if not isinstance(p, dict) or not p.get("name") or not p.get("regex") or set(p) - {"name", "regex", "score"}:
            raise ConfigError("each pattern needs 'name' and 'regex' (and optionally 'score')")
        name = str(p["name"])
        if not _PATTERN_NAME.fullmatch(name):
            raise ConfigError(f"pattern {name!r}: name must be letters, digits and underscores, starting with a letter")
        out.append({
            "name": f"pattern {name}",
            "supported_entity": name.upper(),
            "patterns": [{"name": name, "regex": p["regex"], "score": p.get("score", DEFAULT_PATTERN_SCORE)}],
        })
    return out


def _read_salt_file(salt_file: Path) -> str:
    mode = salt_file.stat().st_mode
    if mode & 0o077:
        raise ConfigError(f"{salt_file} can be read by other users; run: chmod 600 {salt_file}")
    salt = salt_file.read_text().strip()
    if not salt:
        raise ConfigError(f"{salt_file} is empty; delete it to generate a new salt")
    return salt


def resolve_salt(config_salt: Optional[str], salt_file: Path = DEFAULT_SALT_FILE) -> tuple[str, Optional[str]]:
    """Return (salt, note). Order: REDACT_SALT, `salt:` in the config, the salt file. If none is
    set, a random salt is generated and stored in the salt file (owner-only), so codes stay the
    same across runs. The salt itself is never printed."""
    salt = os.environ.get("REDACT_SALT") or config_salt
    if salt:
        return salt, None
    try:
        return _read_salt_file(salt_file), None
    except FileNotFoundError:
        pass
    except OSError as e:
        raise ConfigError(f"cannot read the salt file {salt_file}: {e.strerror}") from None
    # Write a complete owner-only file under a temporary name, then link it into place: the link
    # fails if another run got there first, so a reader never sees a partial file.
    salt = secrets.token_hex(32)
    tmp = salt_file.with_name(f".{salt_file.name}.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        salt_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(salt + "\n")
        try:
            os.link(tmp, salt_file)
        except FileExistsError:
            return _read_salt_file(salt_file), None
    except OSError as e:
        raise ConfigError(f"cannot write the salt file {salt_file}: {e.strerror}") from None
    finally:
        tmp.unlink(missing_ok=True)
    return salt, (f"generated a new hashing salt in {salt_file}; back it up: "
                  "if it is lost or changed, the same value gets a different code")


class Redactor:
    def __init__(
        self,
        detectors: Optional[list[Any]] = None,
        patterns: Optional[list[dict[str, Any]]] = None,
        recognizers: Optional[list[dict[str, Any]]] = None,
        action: str = "mask",
        salt: Optional[str] = None,
        attributes: Optional[dict[str, str]] = None,
        skip: Optional[list[str]] = None,
    ) -> None:
        try:
            import lumoz_utils.redaction as redaction
        except ImportError:
            raise ConfigError(INSTALL_HINT) from None
        self._lib = redaction
        if action not in ("mask", "hash"):
            raise ConfigError("action must be 'mask' or 'hash'")
        self._rules = dict(attributes or {})
        bad = {k: v for k, v in self._rules.items() if v not in _ATTR_ACTIONS}
        if bad:
            raise ConfigError(f"attribute actions must be one of {_ATTR_ACTIONS}: {bad}")
        if not isinstance(skip or [], list):
            raise ConfigError("skip must be a list")
        self._skip = list(DEFAULT_SKIP) + list(skip or [])
        self.uses_hash = action == "hash" or "hash" in self._rules.values()
        if self.uses_hash and not salt:
            raise ConfigError("hashing needs a salt")
        if salt and len(salt.encode("utf-8", "replace")) < SALT_MIN_BYTES:
            raise ConfigError(f"the salt must be at least {SALT_MIN_BYTES} bytes")
        if recognizers is not None and not isinstance(recognizers, list):
            raise ConfigError("recognizers must be a list")
        config: dict[str, Any] = {
            "action": action,
            "recognizers": _pattern_recognizers(patterns) + list(recognizers or []),
        }
        entities = _entities(detectors)
        if entities is not None:
            config["entities"] = entities
        try:
            self._redactor = redaction.Redactor.from_config(
                config, hash_salt=salt if action == "hash" else None
            )
            # Whole-value `hash` rules need a hashing redactor even when matches are masked.
            self._hasher = (
                self._redactor if action == "hash"
                else redaction.Redactor.from_config({"action": "hash"}, hash_salt=salt)
                if self.uses_hash else None
            )
        except redaction.ConfigError as e:
            raise ConfigError(str(e)) from None
        self.mode = action
        policy = self._redactor.policy
        settings = {
            "library": _dist_version(),
            "config": config,
            "entities": list(policy.entities),
            "attributes": list(self._rules.items()),  # order matters: the first match wins
            "skip": self._skip,
            # the salt itself is never stored: only a fingerprint, so a changed salt is noticed
            "salt": hashlib.sha256(b"phoenix-backfill:" + salt.encode()).hexdigest() if self.uses_hash else "",
        }
        self.settings_id = hashlib.sha256(
            json.dumps(settings, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]
        self.counts: Counter[tuple[str, str]] = Counter()  # (what, generalized attribute)
        self.samples: dict[str, list[tuple[str, str, str]]] = {}
        self.spans_touched = 0
        self.values_redacted = 0

    @classmethod
    def from_config(
        cls, path: Optional[Path], *, salt_file: Path = DEFAULT_SALT_FILE, hash_mode: bool = False
    ) -> tuple["Redactor", Optional[str]]:
        """Build a Redactor from a YAML config (or the defaults). Returns (redactor, note)."""
        cfg: dict[str, Any] = {}
        if path is not None:
            # Errors name the line, never quote the file: it may contain the salt.
            try:
                cfg = yaml.safe_load(Path(path).read_text()) or {}
            except OSError as e:
                raise ConfigError(f"cannot read {path}: {e.strerror}") from None
            except yaml.YAMLError as e:
                mark = getattr(e, "problem_mark", None)
                where = f" at line {mark.line + 1}" if mark is not None else ""
                raise ConfigError(f"{path}: invalid YAML{where}") from None
            if not isinstance(cfg, dict):
                raise ConfigError(f"{path}: expected a mapping at the top level")
            extra = set(cfg) - _ALLOWED_CONFIG_KEYS
            if extra:
                raise ConfigError(f"{path}: unknown key(s) {sorted(extra)}; allowed: {sorted(_ALLOWED_CONFIG_KEYS)}")
        action = "hash" if hash_mode else cfg.get("action", "mask")
        attributes = cfg.get("attributes")
        if attributes is not None and not isinstance(attributes, dict):
            raise ConfigError("attributes must be a mapping of attribute pattern to action")
        needs_salt = action == "hash" or "hash" in (attributes or {}).values()
        salt, note = (None, None)
        if needs_salt:
            config_salt = cfg.get("salt")
            salt, note = resolve_salt(str(config_salt) if config_salt else None, salt_file)
        redactor = cls(
            detectors=cfg.get("detectors"),
            patterns=cfg.get("patterns"),
            recognizers=cfg.get("recognizers"),
            action=action,
            salt=salt,
            attributes=attributes,
            skip=cfg.get("skip"),
        )
        return redactor, note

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
                {
                    **e,
                    "name": self._text(e.get("name") or "", "<event name>", budget),
                    "attributes": self._attributes(e.get("attributes") or {}, "event.", budget),
                }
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
    def _rule_for(
        self, path: str, prefix: str, inherited_keep: int | None,
    ) -> tuple[int | None, str | None]:
        """Match the path with or without the event prefix, in configuration order."""
        for index, (pattern, action) in enumerate(self._rules.items()):
            if inherited_keep is not None and index >= inherited_keep:
                return inherited_keep, "keep"
            if fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(prefix + path, pattern):
                return index, action
        return None, None

    def _skipped(self, key: str) -> bool:
        return any(fnmatch.fnmatchcase(key, p) for p in self._skip)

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

    def _whole(self, rule: str, value: Any) -> str:
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
        if rule == "hash":
            return self._hasher.placeholder("VALUE", text)
        return "[REDACTED:VALUE]"

    def _attributes(
        self, attrs: dict[str, Any], prefix: str, budget: Any, *,
        parent: str = "", depth: int = 1, inherited_keep: int | None = None,
        skipped: bool = False,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in attrs.items():
            path = f"{parent}.{key}" if parent else key
            redacted = self._attribute(
                key, value, prefix, path, budget, depth, inherited_keep, skipped,
            )
            if redacted is not _OMIT_ATTRIBUTE:
                out[key] = redacted
        return out

    def _attribute(
        self, key: str, value: Any, prefix: str, path: str, budget: Any,
        depth: int, inherited_keep: int | None, skipped: bool,
    ) -> Any:
        label = prefix + path
        index, rule = self._rule_for(path, prefix, inherited_keep)
        skipped = skipped or self._skipped(path)
        keep = rule == "keep" or (rule is None and skipped)
        walk_children = isinstance(value, dict) and bool(self._rules)
        if rule is None and not keep and not walk_children:
            return self._scan_attribute(key, value, prefix, label, budget)

        # Check the original key before applying a rule or visiting its children.
        if not self._check_name(key, prefix, budget):
            return _OMIT_ATTRIBUTE
        if rule == "drop":
            self._count("drop", label)
            return _OMIT_ATTRIBUTE
        if rule in ("mask", "hash"):
            self._count(rule, label)
            return self._whole(rule, value)
        return self._children(
            value, prefix, path, budget, depth, index if rule == "keep" else None, skipped,
        )

    def _children(
        self, value: Any, prefix: str, path: str, budget: Any,
        depth: int, inherited_keep: int | None, skipped: bool,
    ) -> Any:
        if not isinstance(value, (dict, list)):
            return value
        if depth >= budget.max_depth:
            self._count("removed (depth_exceeded)", prefix + path)
            return _OMIT_ATTRIBUTE
        if isinstance(value, dict):
            return self._attributes(
                value, prefix, budget, parent=path, depth=depth + 1,
                inherited_keep=inherited_keep, skipped=skipped,
            )
        # Retain list values under an inherited keep or skip, while checking object keys.
        out = []
        for index, item in enumerate(value):
            child = self._children(
                item, prefix, f"{path}.{index}", budget, depth + 1, inherited_keep, skipped,
            )
            if child is not _OMIT_ATTRIBUTE:
                out.append(child)
        return out

    def _scan_attribute(self, key: str, value: Any, prefix: str, label: str, budget: Any) -> Any:
        entry = {key: value}
        result = self._redactor.redact_value(entry, budget=budget)
        if result.disposition != "redacted":
            reasons = result.metadata["reason_codes"]
            if set(reasons) & _FAILURES:
                raise RedactionError(f"attribute could not be redacted ({', '.join(reasons)})")
            if self._check_name(key, prefix, budget):
                self._count(f"removed ({', '.join(reasons)})", label)
            return _OMIT_ATTRIBUTE
        if key in result.value:
            self._record(entry, result.metadata, label, wrapped=True)
            return result.value[key]
        self._record(entry, result.metadata, prefix + REMOVED_NAME, wrapped=True)
        return _OMIT_ATTRIBUTE

    def _check_name(self, key: str, prefix: str, budget: Any) -> bool:
        """True if the library keeps an attribute with this name; otherwise count the removal."""
        entry = {key: None}
        result = self._redactor.redact_value(entry, budget=budget)
        if result.disposition != "redacted":
            reasons = result.metadata["reason_codes"]
            if set(reasons) & _FAILURES:
                raise RedactionError(f"attribute name could not be checked ({', '.join(reasons)})")
            self._count(f"removed ({', '.join(reasons)})", prefix + REMOVED_NAME)
            return False
        if key in result.value:
            return True
        self._record(entry, result.metadata, prefix + REMOVED_NAME, wrapped=True)
        return False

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

        return version("lumoz-utils")
    except Exception:
        return None

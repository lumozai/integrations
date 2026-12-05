"""Redaction checked on the serialized OTLP span, after Phoenix's own decoding and encoding.

Run: uv run --no-sync python -m unittest test_otlp_redaction -v   (no network; loads the Phoenix
client library, which takes a while on the first run; needs lumoz-redaction installed)
"""

import json
import logging
import unittest
from unittest.mock import patch

from google.protobuf.json_format import MessageToDict

import phoenix_to_lumoz
from redact import RedactionError, Redactor

PII = ("jane@example.com", "hunter2", "bob@example.com", "219-09-9999")


def rest_span():
    return {
        "name": "lookup for bob@example.com",
        "context": {"trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331"},
        "span_kind": "LLM",
        "parent_id": None,
        "start_time": "2026-12-01T10:00:00+00:00",
        "end_time": "2026-12-01T10:00:01+00:00",
        "status_code": "OK",
        "status_message": "",
        "attributes": {
            # A JSON-string attribute: Phoenix decodes it before encoding, which turns the escaped
            # email into plain text, so the scan must see the decoded form.
            "metadata": '{"contact": "jane\\u0040example.com", "password": "hunter2", "note": "SSN 219-09-9999"}',
            "user.id": "jane@example.com",
            "input.value": "hello",
        },
        "events": [{"name": "failed for bob@example.com", "timestamp": "2026-12-01T10:00:00.5+00:00",
                    "attributes": {"exception.message": "no user jane@example.com"}}],
    }


class SerializedOtlp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        phoenix_to_lumoz.load_phoenix()

    def test_no_pii_reaches_the_otlp_payload(self):
        otlp = phoenix_to_lumoz.to_otlp_span(rest_span(), Redactor())
        payload = json.dumps(MessageToDict(otlp))
        for value in PII:
            self.assertNotIn(value, payload)
        attrs = {a["key"]: a["value"] for a in MessageToDict(otlp)["attributes"]}
        metadata = json.loads(attrs["metadata"]["stringValue"])
        self.assertEqual(metadata, {"contact": "[REDACTED:EMAIL_ADDRESS]", "note": "SSN [REDACTED:US_SSN]"})
        self.assertEqual(attrs["user.id"]["stringValue"], "[REDACTED:EMAIL_ADDRESS]")

    def test_example_rules_apply_inside_decoded_metadata(self):
        redactor = Redactor(salt="test-salt-0123456789abcdef", attributes={
            "metadata.customer_email": "drop", "metadata.account_number": "hash", "*": "keep"})
        span = rest_span()
        span["attributes"] = {
            "metadata": '{"customer_email": "x@example.com", "account_number": "ACCT-99", "password": "p1"}'
        }
        otlp = phoenix_to_lumoz.to_otlp_span(span, redactor)
        attrs = {a["key"]: a["value"] for a in MessageToDict(otlp)["attributes"]}
        metadata = json.loads(attrs["metadata"]["stringValue"])
        self.assertEqual(list(metadata), ["account_number"])
        self.assertTrue(metadata["account_number"].startswith("[REDACTED:VALUE:"))

    def test_credential_subtrees_and_whole_object_rules(self):
        def export(metadata, redactor):
            span = rest_span()
            span["attributes"] = {"metadata": json.dumps(metadata)}
            otlp = phoenix_to_lumoz.to_otlp_span(span, redactor)
            return {a["key"]: a["value"] for a in MessageToDict(otlp)["attributes"]}

        metadata = {
            "password": {"hint": "example"},
            "a.b": "literal",
            "a": {"b": "nested"},
            "empty": {},
            "list": [{"password": {"hint": "example"}, "note": "ok"}],
        }
        for redactor in (Redactor(), Redactor(attributes={"*": "keep"})):
            with self.subTest(rules=redactor._rules):
                attrs = export(metadata, redactor)
                self.assertEqual(json.loads(attrs["metadata"]["stringValue"]), {
                    "a.b": "literal", "a": {"b": "nested"}, "empty": {}, "list": [{"note": "ok"}],
                })

        self.assertNotIn("metadata", export(metadata, Redactor(attributes={"metadata": "drop"})))
        redactor = Redactor(salt="test-salt-0123456789abcdef", attributes={"metadata": "hash"})
        attrs = export(metadata, redactor)
        self.assertEqual(attrs["metadata"]["stringValue"], redactor._whole("hash", metadata))

    def test_without_redactor_the_span_is_unchanged(self):
        payload = json.dumps(MessageToDict(phoenix_to_lumoz.to_otlp_span(rest_span())))
        self.assertIn("hunter2", payload)

    def test_custom_regex_timeout_stops_export_with_the_logger_disabled(self):
        from presidio_analyzer import pattern_recognizer

        redactor = Redactor(patterns=[{"name": "employee", "regex": r"EMP-\d{6}"}], detectors=[])
        span = rest_span()
        span.update(name="", attributes={"record": "EMP-123456"}, events=[])
        logger = logging.getLogger("presidio-analyzer")
        with patch.object(logger, "disabled", True), patch.object(pattern_recognizer, "REGEX_TIMEOUT_SECONDS", 0):
            with self.assertRaisesRegex(RedactionError, "detection_failed"):
                phoenix_to_lumoz.to_otlp_span(span, redactor)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for startup form validation and persisted configuration."""
import unittest
from types import SimpleNamespace

from pydantic import ValidationError

from app.api.v1.endpoints.one_click_cve import OneClickCveGuidancePayload
from app.services.one_click_cve.guidance import parse_guidance, saved_guidance
from app.services.one_click_cve.runner import _refresh_batch_summary


class StartupConfiguration(unittest.IsolatedAsyncioTestCase):
    def test_normalize_and_validate(self):
        prompt = "a" * 3999 + "😀"
        parsed = OneClickCveGuidancePayload(prompt=" " + prompt + " ", language=" " * 50 + "python ")
        self.assertEqual(parsed.prompt, prompt)
        self.assertEqual(parsed.language, "python")
        for payload in (
            {"prompt": prompt + "x"}, {"language": "x" * 41},
            {"keywords": [str(i) for i in range(9)]}, {"keywords": ["a:b"]},
            {"min_severity": "invalid"}, {"min_cvss": float("nan")},
        ):
            with self.assertRaises(ValidationError):
                OneClickCveGuidancePayload(**payload)
        self.assertEqual(OneClickCveGuidancePayload(keywords=[" a ", "a"]).keywords, ["a"])

    def test_zero_and_legacy(self):
        self.assertFalse(parse_guidance({"min_stars": 0}).is_empty())
        self.assertFalse(parse_guidance({"min_cvss": 0}).is_empty())
        batch = SimpleNamespace(
            summary_json={"guidance": {"prompt": "legacy", "min_cvss": 7}},
            user_prompt="saved", filters_json={"min_cvss": 0},
        )
        self.assertEqual(saved_guidance(batch).prompt, "saved")
        self.assertEqual(saved_guidance(batch).min_cvss, 0)
        batch.user_prompt, batch.filters_json = None, None
        self.assertEqual(saved_guidance(batch).prompt, "legacy")
        batch.summary_json = None
        self.assertTrue(saved_guidance(batch).is_empty())

    async def test_refresh_preserves_configuration(self):
        class Result:
            def scalars(self):
                return self

            def all(self):
                return []

        class Database:
            async def execute(self, stmt):
                return Result()

        batch = SimpleNamespace(id="mock", requested_count=1,
                                summary_json={"guidance": {"prompt": "kept"},
                                              "prefer_security_advisory": False})
        await _refresh_batch_summary(Database(), batch)
        self.assertEqual(batch.summary_json["guidance"]["prompt"], "kept")
        self.assertFalse(batch.summary_json["prefer_security_advisory"])

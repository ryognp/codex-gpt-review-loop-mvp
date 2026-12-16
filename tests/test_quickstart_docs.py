import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "START_HERE_JA.md"
SCHEMA = ROOT / "schemas" / "review.schema.json"


class QuickstartReviewFlowTests(unittest.TestCase):
    def assert_review_flow_matches_schema(self, guide):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        accepted = schema["properties"]["verdict"]["enum"]
        verdicts = set(re.findall(r"^([A-Z][A-Z_]+) →", guide, flags=re.MULTILINE))
        self.assertGreaterEqual(len(verdicts), 2, "The guide must show review outcomes")
        unknown = sorted(verdicts - set(accepted))
        self.assertFalse(unknown, "Unknown reviewer verdicts: " + ", ".join(unknown))

    def test_japanese_quickstart_review_flow_matches_schema(self):
        self.assert_review_flow_matches_schema(GUIDE.read_text(encoding="utf-8"))

    def test_check_rejects_the_old_verdict_spelling(self):
        with self.assertRaisesRegex(AssertionError, "REQUEST_CHANGES"):
            self.assert_review_flow_matches_schema("APPROVE → 完了\nREQUEST_CHANGES → 修正")

    def test_check_accepts_supported_verdicts(self):
        self.assert_review_flow_matches_schema("APPROVE → 完了\nCHANGES_REQUIRED → 修正")

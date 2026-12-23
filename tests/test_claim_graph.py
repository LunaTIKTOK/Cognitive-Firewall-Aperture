import unittest

from claim_graph import build_claim_graph, decompose_claim, extract_entities
from verify import evaluate_input


class ClaimGraphTests(unittest.TestCase):
    def test_simple_claim(self) -> None:
        text = "Coinbase supports USDC settlements"
        graph = build_claim_graph(text, claim_type="factual")
        self.assertGreaterEqual(len(graph.atomic_claims), 1)
        self.assertGreaterEqual(len(graph.assumptions), 1)
        self.assertGreaterEqual(len(graph.required_evidence), 1)

    def test_compound_claim(self) -> None:
        text = "Coinbase will dominate agent payments and USDC will become primary settlement because fees are lower"
        atomic = decompose_claim(text)
        self.assertGreaterEqual(len(atomic), 2)
        graph = build_claim_graph(text, claim_type="forward_looking")
        self.assertGreaterEqual(len(graph.atomic_claims), 2)
        self.assertTrue(any(item.type in {"comparison", "validation", "constraint_check"} for item in graph.required_evidence))

    def test_forward_looking_claim(self) -> None:
        text = "OpenAI API will reduce token cost next quarter"
        graph = build_claim_graph(text, claim_type="forward_looking")
        self.assertEqual(graph.time_scope, "forward_looking")
        self.assertTrue(any(item.type == "validation" for item in graph.required_evidence))

    def test_time_scope_word_boundaries(self) -> None:
        cases = [
            ("The device is powered", "present"),
            ("This label", None),
            ("willow tree", None),
            ("The spare lamp", None),
            ("A nearby tree", None),
            ("The lights ARE on.", "present"),
            ("Today, the lamp works", "present"),
            ("The lamp will glow", "forward_looking"),
            ("The lamp is going to glow", "forward_looking"),
            ("The lamp is ready by Friday", "forward_looking"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(build_claim_graph(text).time_scope, expected)

    def test_numeric_grouping_and_clause_commas(self) -> None:
        text = "The count is 1,200,000, the limit is 2,500"
        atomic = decompose_claim(text)
        self.assertEqual([item.text for item in atomic], [
            "The count is 1,200,000", "the limit is 2,500",
        ])
        self.assertTrue(all(item.independently_testable for item in atomic))

    def test_uncertain_split_preserves_qualifiers(self) -> None:
        for text in (
            "The device is powered, at night",
            "In cold weather, the device is powered",
            "The device is powered and only during daylight",
            "The device is powered because of stored energy",
            "The device is powered; indoors; the lamp is bright",
            "The device is powered and leadership changes",
            "The device is powered, replacement parts available",
            "The device is powered and improvement plans",
        ):
            with self.subTest(text=text):
                atomic = decompose_claim(text)
                self.assertEqual([item.text for item in atomic], [text])
                self.assertFalse(atomic[0].independently_testable)

    def test_recognized_segments_keep_order_deduplication_and_ids(self) -> None:
        first = "The device is powered"
        second = "The lamp is bright"
        atomic = decompose_claim(f"{first} and {second}; {first}.")
        self.assertEqual([item.text for item in atomic], [first, second])
        self.assertEqual([item.id for item in atomic], [
            decompose_claim(first)[0].id, decompose_claim(second)[0].id,
        ])
        self.assertTrue(all(item.independently_testable for item in atomic))

    def test_empty_and_unrecognized_text(self) -> None:
        self.assertEqual(decompose_claim("   "), [])
        atomic = decompose_claim("This label")
        self.assertEqual([item.text for item in atomic], ["This label"])
        self.assertFalse(atomic[0].independently_testable)

    def test_vague_claim(self) -> None:
        text = "This system is better"
        graph = build_claim_graph(text, claim_type="opinion")
        self.assertGreaterEqual(len(graph.required_evidence), 1)
        entities = extract_entities(text)
        self.assertGreaterEqual(len(entities), 1)

    def test_evaluate_input_includes_claim_graph(self) -> None:
        payload = evaluate_input("Coinbase will dominate agent payments", expected_benefit=100, benefit_confidence=0.4)
        self.assertIn("claim_graph", payload)
        self.assertIsInstance(payload["claim_graph"], dict)
        self.assertGreaterEqual(len(payload["claim_graph"]["assumptions"]), 1)


if __name__ == "__main__":
    unittest.main()

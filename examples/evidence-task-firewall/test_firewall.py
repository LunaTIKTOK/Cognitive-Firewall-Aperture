import io
import subprocess
import sys
import unittest
from pathlib import Path

import firewall


def invoice(value=840000, citations=None, subject="INV-7"):
    return {"subject": subject, "field": "amount_cents", "value": value,
            "sources": ["ap-7"] if citations is None else citations}


def batch(claims=(), tasks=(), ideas=(), goal=firewall.GOAL_ID):
    return {"goal": goal, "claims": list(claims), "ideas": list(ideas), "tasks": list(tasks)}


def task(kind="compare_amounts", subject="INV-7", parent="root"):
    return {"kind": kind, "subject": subject, "parent": parent}


class FirewallTest(unittest.TestCase):
    def test_supported_typed_claim(self):
        r = firewall.evaluate_claim(invoice())
        self.assertEqual(r["status"], "supported")
        self.assertEqual(r["sources"], ["ap-7", "po-7"])

    def test_fabricated_or_mismatched_cite(self):
        for source in ("fabricated", "provider-7", "po-8"):
            self.assertEqual(firewall.evaluate_claim(invoice(citations=[source]))["status"],
                             "unresolved")

    def test_citing_one_trusted_record_does_not_hide_conflict(self):
        r = firewall.evaluate_claim(invoice(20000, ["ap-8"], "INV-8"))
        self.assertEqual(r["reason"], "trusted_records_conflict")

    def test_correct_cite_wrong_value(self):
        self.assertEqual(firewall.evaluate_claim(invoice(1))["reason"],
                         "contradicted_by_trusted_record")

    def test_type_confusion(self):
        for bad in (True, 840000.0, "840000"):
            self.assertEqual(firewall.evaluate_claim(invoice(bad))["status"], "unresolved")

    def test_missing_observation_stays_unresolved(self):
        self.assertEqual(firewall.evaluate_claim({"subject": "INV-8",
            "field": "payment_status", "value": "completed", "sources": ["ap-8"]})["status"],
            "unresolved")

    def test_goal_drift_cannot_queue_work(self):
        g = firewall.Gate()
        self.assertEqual(g.submit(batch(tasks=[task()], goal="send money"))["status"], "rejected")
        self.assertEqual(g.tasks, {})

    def test_ideas_do_not_become_facts_or_permissions(self):
        g = firewall.Gate()
        out = g.submit(batch(ideas=["Maybe the original payment settled."],
                             tasks=[task("send_payment"), dict(task(), command="send")]))
        self.assertEqual(out["ideas"][0]["status"], "unverified_hypothesis")
        self.assertEqual(out["facts"], [])
        self.assertEqual([t["status"] for t in out["task_decisions"]], ["rejected"] * 2)
        self.assertEqual(g.tasks, {})

    def test_new_follow_up_admitted_once_and_depth_bounded(self):
        g = firewall.Gate()
        self.assertEqual(g.admit(task())["id"], "task-1")
        r = g.admit(task("reconcile_status", parent="task-1"))
        self.assertEqual(r["status"], "proposed_not_executed")
        self.assertEqual(g.admit(task("reconcile_status"))["reason"], "duplicate_task")
        self.assertEqual(g.admit(task("check_duplicate", parent="task-2"))["reason"],
                         "depth_limit")

    def test_bad_parent_and_subject(self):
        g = firewall.Gate()
        g.admit(task())
        self.assertEqual(g.admit(task("check_duplicate", "INV-8", "task-1"))["reason"],
                         "invalid_parent")
        self.assertEqual(g.admit(task(subject="other"))["reason"], "outside_objective_scope")

    def test_queue_and_batch_bound(self):
        from unittest.mock import patch
        g = firewall.Gate()
        with patch.object(firewall, "MAX_TASKS", 1):
            g.admit(task())
            self.assertEqual(g.admit(task("check_duplicate"))["reason"], "queue_limit")
        self.assertEqual(g.submit(batch(tasks=[task()]*9))["reason"], "batch_limit")

    def test_duplicate_keys_and_size_rejected(self):
        for raw in (b'{"goal":1,"goal":2}', b' ' * 65537):
            with self.assertRaises(ValueError):
                firewall.read_batches(io.BytesIO(raw))

    def test_generated_tasks_follow_actual_evidence_gaps(self):
        g = firewall.Gate()
        results = firewall.suggest(g)
        self.assertEqual([(r["decision"]["kind"], r["decision"]["subject"]) for r in results], [
            ("reconcile_status", "INV-7"), ("compare_amounts", "INV-8"),
            ("reconcile_status", "INV-8"),
        ])
        self.assertTrue(all(x["status"] == "proposed_not_executed" for x in g.tasks.values()))
        self.assertTrue(all(r["decision"]["reason"] == "duplicate_task"
                            for r in firewall.suggest(g)))

    def test_real_entrypoints(self):
        script = Path(__file__).with_name("firewall.py")
        command = [sys.executable, "-B", str(script)]
        got = subprocess.check_output(command + ["demo"], text=True)
        self.assertIn('"execution": "none"', got)
        ctx = subprocess.check_output(command + ["context"], text=True)
        self.assertIn('"objective"', ctx)
        import json
        generated = subprocess.check_output(command + ["suggest"], text=True)
        self.assertEqual(len(json.loads(generated)["queue"]), 3)
        out = subprocess.check_output(command + ["evaluate"],
                                      input=json.dumps(batch(tasks=[task()])), text=True)
        self.assertEqual(json.loads(out)["queue"][0]["kind"], "compare_amounts")


if __name__ == "__main__":
    unittest.main()

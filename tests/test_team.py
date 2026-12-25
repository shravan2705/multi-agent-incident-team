import json
import subprocess
import sys
import unittest
from pathlib import Path

from incident.llm import ClaudeBrain
from incident.offline import ChangesBrain, LogsBrain, MetricsBrain, offline_brains
from incident.team import SPECIALISTS, TOOLS, Agent, Team, world_tool
from incident.world import World

quiet = lambda *a, **k: None
ROOT = Path(__file__).resolve().parent.parent


def specialist(role, brain, world=None):
    w = world or World()
    return Agent(role, SPECIALISTS[role], TOOLS[role], lambda n, a: world_tool(w, n, a), brain, quiet)


class WorldTest(unittest.TestCase):
    def test_metrics_are_the_same_in_every_process(self):
        code = "from incident.world import World; print(World().metric('checkout','p95_latency_ms', 840)[:3])"
        runs = {subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True).stdout
                for _ in range(2)}
        self.assertEqual(len(runs), 1)

    def test_rollback_validates_and_recovers(self):
        w = World()
        with self.assertRaises(ValueError):
            w.rollback("payments", "v1.0.0")
        self.assertEqual(w.changes, [])
        w.rollback("payments", "v2.13.2")
        self.assertLess(w.metric("checkout", "error_rate", w.now - 3)[-1][1], 0.02)


class SpecialistTest(unittest.TestCase):
    def test_metrics_finds_breaches_and_ignores_red_herrings(self):
        a = specialist("metrics", MetricsBrain()).ask("Which services are breaching their SLOs?")
        self.assertIn("payments since 14:06", a)
        self.assertIn("checkout since 14:07", a)
        self.assertIn("Healthy: web, inventory", a)       # web's CPU spike at 13:40 is not an SLO breach

    def test_changes_ranks_the_closest_deploy(self):
        a = specialist("changes", ChangesBrain()).ask("What changed? The incident started at 14:06.")
        self.assertTrue(a.startswith("Top suspect: payments v2.14.0"))
        self.assertIn("Rollback target: v2.13.2", a)
        self.assertIn("Less likely: inventory v3.2.1", a)

    def test_logs_finds_origin_and_downstream(self):
        a = specialist("logs", LogsBrain()).ask("What errors do checkout and payments log since 14:01?")
        self.assertIn("Likely origin: payments", a)
        self.assertIn("checkout (downstream of payments)", a)


class TeamTest(unittest.TestCase):
    def run_team(self, approve):
        world = World()
        team = Team(world, offline_brains(), lambda change: approve, log=quiet)
        return team, world, team.respond("Checkout error rate alert firing.")

    def test_approved_rollback_resolves_and_is_verified(self):
        team, world, summary = self.run_team(True)
        self.assertTrue(summary.startswith("RESOLVED"))
        self.assertEqual(world.changes, ["14:30 rollback payments v2.14.0 -> v2.13.2"])
        self.assertIn("**Resolved.** Between 14:06 and 14:32 UTC", team.report)
        self.assertIn("Duration:** 26 minutes", team.report)

    def test_declined_rollback_changes_nothing(self):
        team, world, summary = self.run_team(False)
        self.assertTrue(summary.startswith("MITIGATION PENDING"))
        self.assertEqual(world.changes, [])
        self.assertIn("**Identified.**", team.report)

    def test_commander_context_stays_small(self):
        team, _, _ = self.run_team(True)
        s = team.stats()
        specialists = sum(v["chars_read"] for k, v in s.items() if k != "commander")
        self.assertLess(s["commander"]["chars_read"] * 10, specialists)

    def test_failed_rollback_is_escalated_not_retried(self):
        world = World()
        world.rollback = lambda *a: (_ for _ in ()).throw(ValueError("deploy system unavailable"))
        team = Team(world, offline_brains(), lambda c: True, log=quiet)
        summary = team.respond("Checkout errors.")
        self.assertIn("The rollback failed", summary)
        self.assertIsNone(team.report)


class LiveShapeTest(unittest.TestCase):
    def test_commander_delegates_through_tools(self):
        try:
            import anthropic
        except ImportError:
            self.skipTest("anthropic not installed")
        try:
            import httpx2 as httpx     # anthropic 1.0 and later
        except ImportError:
            import httpx               # anthropic 0.x, the last to support Python 3.9
        sent = []
        replies = [
            {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "toolu_1", "name": "ask_changes_agent",
                                                     "input": {"question": "What changed? Started 14:06."}}]},
            {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Payments deploy is the suspect."}]},
        ]

        def handler(req):
            sent.append(json.loads(req.content))
            return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                             "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
                                             **replies[len(sent) - 1]})

        client = anthropic.Anthropic(api_key="t", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        brains = {**offline_brains(), "commander": ClaudeBrain(client=client)}
        out = Team(World(), brains, lambda c: False, log=quiet).respond("page")
        self.assertEqual(out, "Payments deploy is the suspect.")
        self.assertEqual({t["name"] for t in sent[0]["tools"]},
                         {"ask_metrics_agent", "ask_logs_agent", "ask_changes_agent", "ask_comms_agent", "rollback"})
        result = sent[1]["messages"][2]["content"][0]
        self.assertTrue(result["content"].startswith("Top suspect: payments v2.14.0"))


if __name__ == "__main__":
    unittest.main()

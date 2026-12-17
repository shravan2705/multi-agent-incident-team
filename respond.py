"""Page the incident team and watch them work.

    python respond.py                    # offline; you approve the rollback when asked
    python respond.py --approve yes      # approve without asking
    python respond.py --approve no       # see what happens when on-call says no
    python respond.py --live             # every agent is Claude
"""
import argparse
import json
from pathlib import Path

from incident.llm import ClaudeBrain
from incident.offline import offline_brains
from incident.team import Team
from incident.world import World

PAGE = "Checkout error rate alert firing at 14:30 UTC; customers report failed payments."

p = argparse.ArgumentParser()
p.add_argument("--approve", choices=["ask", "yes", "no"], default="ask")
p.add_argument("--live", action="store_true")
a = p.parse_args()


def approve(change):
    print(f"\n  >>> APPROVAL NEEDED: rollback {change['service']} to {change['to_version']}\n      reason: {change['reason']}")
    if a.approve != "ask":
        print(f"      on-call: {a.approve} (--approve {a.approve})\n")
        return a.approve == "yes"
    return input("      approve? [y/N] ").strip().lower() == "y"


world = World()
brains = ({r: ClaudeBrain() for r in ("commander", "metrics", "logs", "changes", "comms")} if a.live else offline_brains())
team = Team(world, brains, approve)
print(f"PAGE: {PAGE}\n")
summary = team.respond(PAGE)
print(f"\n{'=' * 78}\n{summary}\n{'=' * 78}")

Path("results").mkdir(exist_ok=True)
if team.report:
    Path("results/incident-report.md").write_text(team.report + "\n")
print("\nWho did what:")
print(f"  {'agent':<10} {'model calls':>11} {'tool calls':>10} {'chars read':>10}")
for role, s in team.stats().items():
    print(f"  {role:<10} {s['model_calls']:>11} {s['tool_calls']:>10} {s['chars_read']:>10,}")
print(f"\nChanges made: {world.changes or 'none'}")
print("Report: results/incident-report.md" if team.report else "")

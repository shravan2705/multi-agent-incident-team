"""Agents, their tools, and how the commander delegates to specialists.

Each specialist is a full agent with its own system prompt, its own tools and its own
conversation. The commander's tools ARE the specialists ("agents as tools"): it asks a
question, the specialist works through the raw data, and only its short answer comes back.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

from .world import DEPLOYS, SLO, World, hhmm, minutes

SPECIALISTS = {
    "metrics": ("You are the metrics specialist on an incident team. Use query_metric to find which services break "
                f"their SLOs (p95 latency > {SLO['p95_latency_ms']:.0f} ms or error rate > {SLO['error_rate']:.0%}), "
                "since when, and how bad they are now. Answer in 2-4 sentences with exact times and numbers."),
    "logs": ("You are the logs specialist on an incident team. Use search_logs to find the errors behind the symptoms. "
             "Group similar lines, give counts and first-seen times, and say which service is the likely origin "
             "and which are only downstream. Answer in 2-5 sentences. Quote at most one log line per pattern."),
    "changes": ("You are the change specialist on an incident team. Use list_deploys and deploy_diff to find what "
                "changed shortly before the incident started, rank suspects by timing, read the diff of the top "
                "suspect, and name the version to roll back to. Answer in 2-5 sentences."),
    "comms": ("You are the communications lead on an incident team. From the commander's brief, write (1) a short "
              "customer status-page update with no internal jargon, and (2) a blameless internal incident summary "
              "with timeline, root cause, impact, mitigation and 3 follow-up actions. Use only facts in the brief."),
}

COMMANDER = ("You are the incident commander. You do not read logs or metrics yourself: you delegate to your "
             "specialists (ask_metrics_agent, ask_logs_agent, ask_changes_agent), combine their findings, and decide. "
             "Ask independent questions in parallel. Mitigate first: if a recent deploy is the cause, roll it back "
             "with rollback (a human must approve), then have the metrics agent verify recovery. Finally give "
             "ask_comms_agent a brief with timeline, root cause, impact and mitigation, and finish with a summary.")

_q = {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}
TOOLS = {
    "metrics": [{"name": "query_metric", "description": "Per-minute values for one service metric since a time (HH:MM).",
                 "input_schema": {"type": "object", "required": ["service", "metric", "since"], "properties": {
                     "service": {"type": "string", "enum": ["web", "checkout", "payments", "inventory"]},
                     "metric": {"type": "string", "enum": ["p95_latency_ms", "error_rate", "cpu", "rps"]},
                     "since": {"type": "string", "description": "HH:MM"}}}}],
    "logs": [{"name": "search_logs", "description": "Log lines for one service at or above a level since a time (HH:MM).",
              "input_schema": {"type": "object", "required": ["service"], "properties": {
                  "service": {"type": "string", "enum": ["web", "checkout", "payments", "inventory"]},
                  "level": {"type": "string", "enum": ["INFO", "WARN", "ERROR"]},
                  "since": {"type": "string"}, "contains": {"type": "string"}}}}],
    "changes": [{"name": "list_deploys", "description": "Deploys in the last N hours.",
                 "input_schema": {"type": "object", "properties": {"hours": {"type": "integer"}}}},
                {"name": "deploy_diff", "description": "Changelog of one deployed version.",
                 "input_schema": {"type": "object", "required": ["service", "version"], "properties": {
                     "service": {"type": "string"}, "version": {"type": "string"}}}}],
    "comms": [],
    "commander": [
        {"name": "ask_metrics_agent", "description": "Ask the metrics specialist a question.", "input_schema": _q},
        {"name": "ask_logs_agent", "description": "Ask the logs specialist a question.", "input_schema": _q},
        {"name": "ask_changes_agent", "description": "Ask the change/deploy specialist a question.", "input_schema": _q},
        {"name": "ask_comms_agent", "description": "Give the comms lead a brief; get back the status update and summary.",
         "input_schema": {"type": "object", "properties": {"brief": {"type": "string"}}, "required": ["brief"]}},
        {"name": "rollback", "description": "Roll a service back to its previous version. Needs human approval.",
         "input_schema": {"type": "object", "required": ["service", "to_version", "reason"], "properties": {
             "service": {"type": "string"}, "to_version": {"type": "string"}, "reason": {"type": "string"}}}},
    ],
}


def world_tool(world: World, name: str, args: Dict[str, Any]) -> str:
    if name == "query_metric":
        return json.dumps(world.metric(args["service"], args["metric"], minutes(args.get("since", "13:00"))))
    if name == "search_logs":
        lines = world.logs(args["service"], args.get("level", "ERROR"), args.get("since", "13:00"), args.get("contains", ""))
        return json.dumps({"count": len(lines), "lines": [f"{l['time']} {l['level']} {l['msg']}" for l in lines[:400]]})
    if name == "list_deploys":
        since = world.now - 60 * int(args.get("hours", 2))
        return json.dumps([{k: d[k] for k in ("time", "service", "version", "previous", "author")}
                           for d in DEPLOYS if minutes(d["time"]) >= since])
    if name == "deploy_diff":
        d = next((d for d in DEPLOYS if d["service"] == args["service"] and d["version"] == args["version"]), None)
        if not d:
            raise ValueError(f"no deploy {args['service']} {args['version']}")
        return json.dumps(d)
    raise ValueError(f"unknown tool {name}")


class Agent:
    def __init__(self, name: str, system: str, tools: List[Dict[str, Any]], run_tool: Callable[[str, Dict], str],
                 brain, log: Callable[[str], None], indent: int = 0, max_steps: int = 10):
        self.name, self.system, self.tools, self.run_tool, self.brain = name, system, tools, run_tool, brain
        self.log, self.pad, self.max_steps = log, "    " * indent, max_steps
        self.stats = {"model_calls": 0, "tool_calls": 0, "chars_read": 0}

    def ask(self, task: str) -> str:
        messages: List[Dict[str, Any]] = [{"role": "user", "content": task}]
        for _ in range(self.max_steps):
            self.stats["model_calls"] += 1
            reply = self.brain.respond(self.system, messages, self.tools)
            messages.append({"role": "assistant", "content": reply["content"]})
            calls = [b for b in reply["content"] if b["type"] == "tool_use"]
            if not calls:
                return "\n".join(b["text"] for b in reply["content"] if b["type"] == "text").strip()
            for b in reply["content"]:
                if b["type"] == "text" and b["text"].strip():
                    self.log(f"{self.pad}[{self.name}] {b['text']}")
            results = []
            for c in calls:
                self.stats["tool_calls"] += 1
                arg = c["input"].get("question") or ("(brief)" if "brief" in c["input"] else json.dumps(c["input"]))
                self.log(f"{self.pad}[{self.name}] -> {c['name']}: {arg}")
                try:
                    out, err = self.run_tool(c["name"], c["input"]), False
                except (ValueError, KeyError) as exc:
                    out, err = f"Error: {exc}", True
                self.stats["chars_read"] += len(out)
                if c["name"].startswith("ask_") or c["name"] == "rollback":
                    first = out.splitlines()[0] if out else ""
                    more = "..." if len(first) > 150 or len(out) > len(first) else ""
                    self.log(f"{self.pad}[{self.name}] <- {first[:150]}{more}")
                results.append({"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err})
            messages.append({"role": "user", "content": results})
        return "[stopped: too many steps]"


class Team:
    """Wires a commander to its specialists. `brains` maps role -> brain."""

    def __init__(self, world: World, brains: Dict[str, Any], approve: Callable[[Dict[str, Any]], bool],
                 log: Callable[[str], None] = print):
        self.world, self.approve, self.log = world, approve, log
        self.specialists = {role: Agent(role, SPECIALISTS[role], TOOLS[role],
                                        lambda n, a: world_tool(world, n, a), brains[role], log, indent=1)
                            for role in SPECIALISTS}
        self.commander = Agent("commander", COMMANDER, TOOLS["commander"], self._commander_tool,
                               brains["commander"], log)
        self.report: Optional[str] = None

    def _commander_tool(self, name: str, args: Dict[str, Any]) -> str:
        if name == "rollback":
            if not self.approve(args):
                return "DECLINED by the on-call engineer. Do not retry. Report it as the recommended mitigation."
            return self.world.rollback(args["service"], args["to_version"])
        role = name[len("ask_"):-len("_agent")]
        if role == "comms":
            self.report = self.specialists["comms"].ask(args["brief"])
            return self.report
        return self.specialists[role].ask(args["question"])

    def respond(self, page: str) -> str:
        return self.commander.ask(page)

    def stats(self) -> Dict[str, Dict[str, int]]:
        return {"commander": self.commander.stats, **{r: a.stats for r, a in self.specialists.items()}}

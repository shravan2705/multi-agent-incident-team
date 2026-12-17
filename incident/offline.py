"""Offline stand-ins for the five agents, so the demo runs free with no API key.

Each one is a small rule-based reasoner that works only from what its tools return
(metrics, logs, deploys) or what it is told. None of them is told the answer. They
understand a narrow set of questions; use --live to let Claude play every role.
"""
from __future__ import annotations

import itertools
import json
import re
from collections import Counter
from statistics import median
from typing import Any, Dict, List

from .world import SERVICES, SLO, hhmm, minutes

_ids = itertools.count(1)


def call(_tool, **args):
    return {"type": "tool_use", "id": f"toolu_offline_{next(_ids):03d}", "name": _tool, "input": args}


def say(text, *calls):
    return {"stop_reason": "tool_use" if calls else "end_turn", "content": [{"type": "text", "text": text}, *calls]}


def history(messages) -> List[Dict[str, Any]]:
    calls, results = [], {}
    for m in messages:
        if isinstance(m["content"], list):
            for b in m["content"]:
                if b.get("type") == "tool_use":
                    calls.append(b)
                elif b.get("type") == "tool_result":
                    results[b["tool_use_id"]] = b
    out = []
    for c in calls:
        r = results.get(c["id"], {})
        content = r.get("content", "")
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            data = content
        out.append({"name": c["name"], "input": c["input"], "result": data, "error": r.get("is_error", False)})
    return out


def times_in(text):
    return re.findall(r"\b(\d\d:\d\d)\b", text)


def services_in(text):
    return [s for s in SERVICES if re.search(rf"\b{s}\b", text)] or SERVICES


# --------------------------------------------------------------------------- specialists
class MetricsBrain:
    label = "metrics (offline)"

    def respond(self, system, messages, tools):
        q = messages[0]["content"]
        verify = bool(re.search(r"verify|recover", q, re.I))
        since = times_in(q)[-1] if verify and times_in(q) else "13:00"
        svcs = services_in(q) if verify else SERVICES
        hist = history(messages)
        if not hist:
            return say(f"Pulling p95 latency and error rate for {', '.join(svcs)} since {since}.",
                       *[call("query_metric", service=s, metric=m, since=since)
                         for s in svcs for m in ("p95_latency_ms", "error_rate")])
        series = {(h["input"]["service"], h["input"]["metric"]): h["result"] for h in hist}
        rows = []
        for s in svcs:
            lat, err = series[(s, "p95_latency_ms")], series[(s, "error_rate")]
            bad = [l[1] > SLO["p95_latency_ms"] or e[1] > SLO["error_rate"] for l, e in zip(lat, err)]
            i = len(bad)
            while i > 0 and bad[i - 1]:
                i -= 1
            rows.append({"service": s, "bad_now": bad[-1], "since": lat[i][0] if i < len(bad) else None,
                         "lat_now": lat[-1][1], "err_now": err[-1][1], "now": lat[-1][0],
                         "lat_before": median(v for _, v in lat[:i]) if i else None,
                         "err_before": median(v for _, v in err[:i]) if i else None,
                         "ok_since": next((lat[j][0] for j in range(len(bad)) if not any(bad[j:])), None)})
        breaching = [r for r in rows if r["bad_now"]]
        if verify:
            parts = []
            for r in rows:
                if r["bad_now"]:
                    parts.append(f"{r['service']} still breaching (p95 {r['lat_now']:,} ms, errors {r['err_now']:.1%})")
                else:
                    parts.append(f"{r['service']} within SLO since {r['ok_since']} (p95 {r['lat_now']:,} ms, "
                                 f"errors {r['err_now']:.1%} at {r['now']})")
            head = "NOT recovered: " if breaching else "Recovered: "
            return say(head + "; ".join(parts) + ".")
        if not breaching:
            return say(f"No service is breaching its SLO at {rows[0]['now']}.")
        parts = [f"{r['service']} since {r['since']} (p95 {r['lat_now']:,} ms vs {r['lat_before']:,.0f} ms before, "
                 f"errors {r['err_now']:.1%} vs {r['err_before']:.1%})" for r in sorted(breaching, key=lambda r: r["since"])]
        healthy = [r["service"] for r in rows if not r["bad_now"]]
        return say("SLO breaches, still ongoing at " + rows[0]["now"] + ": " + "; ".join(parts) + ". "
                   f"Healthy: {', '.join(healthy)}.")


class LogsBrain:
    label = "logs (offline)"

    @staticmethod
    def pattern(line):
        msg = line.split(" ", 2)[2]
        return re.sub(r"\s*\(.*?\)", "", re.sub(r"\d+(\.\d+)?s\b", "Ns", msg)).strip()

    def respond(self, system, messages, tools):
        q = messages[0]["content"]
        svcs = services_in(q)
        since = (times_in(q) or ["13:00"])[0]
        hist = history(messages)
        errors = {h["input"]["service"]: h["result"] for h in hist if h["input"].get("level") == "ERROR"}
        if not errors:
            return say(f"Searching ERROR logs for {', '.join(svcs)} since {since}.",
                       *[call("search_logs", service=s, level="ERROR", since=since) for s in svcs])
        found = {}
        for s, r in errors.items():
            pats = Counter(self.pattern(l) for l in r["lines"])
            first = {}
            for l in r["lines"]:
                first.setdefault(self.pattern(l), l.split()[0])
            found[s] = [(p, n, first[p]) for p, n in pats.most_common()]
        downstream = {s: m.group(1) for s, pats in found.items() for p, _, _ in pats[:1]
                      for m in [re.search(r"upstream (\w+)", p)] if m}
        origins = [s for s in found if found[s] and s not in downstream]
        origin = origins[0] if origins else None
        dep = re.match(r"([\w-]+) timeout", found[origin][0][0]).group(1) if origin and found[origin] else None
        warns = next((h for h in hist if h["input"].get("level") == "WARN"), None)
        if dep and not warns:
            return say(f"{origin}'s top error is about {dep}. Checking for slow {dep} calls too.",
                       call("search_logs", service=origin, level="WARN", since=since, contains=dep))
        text = [f"Likely origin: {origin}."] if origin else ["No clear origin in these logs."]
        for s in sorted(found, key=lambda s: s != origin):
            if not found[s]:
                text.append(f"{s}: no errors since {since}.")
                continue
            p, n, t = found[s][0]
            role = f" (downstream of {downstream[s]})" if s in downstream else ""
            extra = ""
            if s == origin and warns:
                slow = [l for l in warns["result"]["lines"] if " WARN " in l]
                extra = f", plus {len(slow)} slow {dep} responses of 6-10 s"
            rest = "; ".join(f'{n2} x "{p2}"' for p2, n2, _ in found[s][1:3])
            text.append(f'{s}{role}: {n} x "{p}" since {t}{extra}' + (f"; background: {rest}" if rest else "") + ".")
        for s, up in downstream.items():
            if up == origin and dep:
                waits = lambda svc: (re.search(r"after (\d+)ms", found[svc][0][0]) or re.search("()", "")).group(1)
                text.append(f"{s.capitalize()} gives up on {origin} after {waits(s)} ms while {origin} waits up to "
                            f"{waits(origin)} ms on {dep}, so every slow {dep} call becomes a failed {s}.")
        return say(" ".join(text))


class ChangesBrain:
    label = "changes (offline)"

    def respond(self, system, messages, tools):
        q = messages[0]["content"]
        start = minutes((times_in(q) or ["23:59"])[0])
        hist = history(messages)
        deploys = next((h["result"] for h in hist if h["name"] == "list_deploys"), None)
        if deploys is None:
            return say("Listing deploys from the last 2 hours.", call("list_deploys", hours=2))
        before = sorted((d for d in deploys if minutes(d["time"]) <= start), key=lambda d: start - minutes(d["time"]))
        if not before:
            return say(f"Nothing was deployed in the 2 hours before {hhmm(start)}. A deploy is unlikely to be the cause.")
        top = before[0]
        diff = next((h["result"] for h in hist if h["name"] == "deploy_diff"), None)
        if diff is None:
            return say(f"{top['service']} {top['version']} went out {start - minutes(top['time'])} min before the "
                       "incident. Reading its diff.", call("deploy_diff", service=top["service"], version=top["version"]))
        gap = start - minutes(top["time"])
        others = "; ".join(f"{d['service']} {d['version']} at {d['time']} ({start - minutes(d['time'])} min earlier)"
                           for d in before[1:])
        return say(f"Top suspect: {top['service']} {top['version']} deployed {top['time']} by {top['author']}, "
                   f"{gap} min before the incident started. It changes: " + "; ".join(diff["changes"]) + ". "
                   f"Rollback target: {top['previous']}." + (f" Less likely: {others}." if others else ""))


class CommsBrain:
    label = "comms (offline)"

    def respond(self, system, messages, tools):
        b = json.loads(messages[0]["content"])
        resolved = b["status"] == "resolved"
        status = (f"**Resolved.** Between {b['started']} and {b['recovered']} UTC, some customers could not complete "
                  "checkout. Payments are working normally again. If a payment failed during this time, you were "
                  "not charged and can try again. We're sorry for the disruption."
                  if resolved else
                  f"**Identified.** Since {b['started']} UTC, some customers cannot complete checkout. We've found the "
                  "cause and are applying a fix. If a payment fails, you have not been charged. Next update in 30 minutes.")
        timeline = "\n".join(f"| {t} | {e} |" for t, e in b["timeline"])
        dur = (f"{minutes(b['recovered']) - minutes(b['started'])} minutes" if resolved else "ongoing")
        return say(f"""## Status page update

{status}

## Incident summary (internal, blameless)

**Status:** {b['status']} · **Duration:** {dur} · **Services:** {', '.join(b['services'])}

| Time (UTC) | Event |
|---|---|
{timeline}

**Root cause.** {b['root_cause']}

**Impact.** {b['impact']}

**Mitigation.** {b['mitigation']}

**Follow-up actions**
1. Give the fraud-api call a timeout well under checkout's 5 s budget, or make it asynchronous, so a slow dependency can't fail payments.
2. Ship risky flags such as `fraud_check_v2` to a small canary first, with automatic rollback on error-rate SLOs.
3. Page on checkout error rate within 2 minutes: this time detection took {minutes(b['detected']) - minutes(b['started'])} minutes.""")


# --------------------------------------------------------------------------- commander
class CommanderBrain:
    label = "commander (offline)"

    def respond(self, system, messages, tools):
        hist = history(messages)
        got = {h["name"]: h for h in hist}
        page = messages[0]["content"]
        if "ask_metrics_agent" not in got:
            return say(f"Paged: {page} Getting the facts before acting.",
                       call("ask_metrics_agent", question="Which services are breaching their SLOs in the last 90 "
                            "minutes, since when, and how bad is it right now?"))
        survey = next(h["result"] for h in hist if h["name"] == "ask_metrics_agent")
        breaches = re.findall(r"(\w+) since (\d\d:\d\d)", survey)
        if not breaches:
            return say(f"Metrics show no SLO breach: {survey} Closing the page as a false alarm.")
        start = min(t for _, t in breaches)
        svcs = [s for s, _ in breaches]
        if "ask_changes_agent" not in got:
            return say(f"{' and '.join(svcs)} broke at {start}. Asking the changes and logs agents at the same time.",
                       call("ask_changes_agent", question=f"What was deployed in the last 2 hours? The incident "
                            f"started at {start}. Rank suspects and read the top suspect's diff."),
                       call("ask_logs_agent", question=f"What errors do {' and '.join(svcs)} log since "
                            f"{hhmm(minutes(start) - 5)}? Which service is the origin?"))
        changes, logs = got["ask_changes_agent"]["result"], got["ask_logs_agent"]["result"]
        V = r"(v\d+(?:\.\d+)*)"
        sus = re.search(rf"Top suspect: (\w+) {V} deployed (\d\d:\d\d).*Rollback target: {V}", changes)
        origin = re.search(r"Likely origin: (\w+)", logs)
        rb = got.get("rollback")
        if rb is None:
            if sus and origin and sus.group(1) == origin.group(1):
                svc, ver, at, target = sus.groups()
                return say(f"Logs point at {svc}, and {svc} {ver} shipped at {at}, just before the breach. "
                           f"Mitigating first: rolling {svc} back to {target}.",
                           call("rollback", service=svc, to_version=target,
                                reason=f"{svc} {ver} (deployed {at}) is the likely cause; logs show {svc} is the origin"))
            return say("The changes and the logs don't point at the same service, so I won't roll anything back blind. "
                       f"Escalating to the service owners.\n\nChanges: {changes}\n\nLogs: {logs}")
        svc, ver, at, target = sus.groups()
        declined = "DECLINED" in str(rb["result"])
        if rb["error"] and not declined:
            return say(f"The rollback failed: {rb['result']} Escalating to the {svc} owners; not retrying blind.")
        verify = [h for h in hist if h["name"] == "ask_metrics_agent"][1:]
        if not declined and not verify:
            done = times_in(rb["result"])[0]
            return say("Rollback applied. Checking that it worked.",
                       call("ask_metrics_agent", question=f"We rolled back {svc} to {target} at {done}. "
                            f"Verify recovery for {', '.join(svcs)} since {done}."))
        if "ask_comms_agent" not in got:
            recovered = None
            if verify and verify[0]["result"].startswith("Recovered"):
                recovered = max(times_in(verify[0]["result"])[::2])
            now = "14:30"
            timeline = [(at, f"{svc} {ver} deployed"), (start, f"{' and '.join(svcs)} breach SLOs; checkout failing"),
                        (now, "on-call paged; incident team assembled")]
            if declined:
                timeline.append((now, f"rollback of {svc} to {target} proposed, declined by on-call"))
            else:
                timeline += [(times_in(rb["result"])[0], f"{svc} rolled back to {target}"),
                             (recovered, "error rate and latency back within SLO")]
            brief = {"status": "resolved" if recovered else "mitigation pending", "started": start,
                     "detected": now, "recovered": recovered, "services": svcs, "timeline": timeline,
                     "root_cause": f"{svc} {ver}, deployed at {at}, changed: "
                                   + (re.search(r"It changes: (.*?)\. Rollback", changes) or re.search("(.*)", changes)).group(1)
                                   + ". " + logs.rstrip(".").split(". ")[-1] + ".",
                     "impact": "Customers could not complete checkout. "
                               + re.sub(r"^SLO breaches, still ongoing at \d\d:\d\d: ", "Measured: ",
                                        survey.split(" Healthy:")[0].strip()),
                     "mitigation": (verify[0]["result"] if verify else
                                    f"Recommended: roll {svc} back to {target}. Not applied: declined by on-call.")}
            return say("Handing the facts to comms.", call("ask_comms_agent", brief=json.dumps(brief)))
        return say(f"{'RESOLVED' if not declined else 'MITIGATION PENDING'}: {svc} {ver} caused the outage "
                   f"({' and '.join(svcs)} broken from {start}). "
                   + (f"Rolled back to {target}; {verify[0]['result']}" if not declined else
                      f"Recommended rollback to {target} was declined; it still needs a decision.")
                   + " Status update and incident summary written by comms.")


def offline_brains():
    return {"commander": CommanderBrain(), "metrics": MetricsBrain(), "logs": LogsBrain(),
            "changes": ChangesBrain(), "comms": CommsBrain()}

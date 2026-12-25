# multi-agent-incident-team — an AI incident commander and its specialist agents

[![ci](https://github.com/shravan2705/multi-agent-incident-team/actions/workflows/ci.yml/badge.svg)](https://github.com/shravan2705/multi-agent-incident-team/actions/workflows/ci.yml)

Checkout is failing and the pager goes off. Instead of one agent drowning in logs, a **commander
agent** runs the incident the way a real incident team does, delegating to **four specialist agents**:

<picture>
  <source media="(prefers-color-scheme: dark) and (max-width: 600px)" srcset="docs/flow-dark-narrow.svg">
  <source media="(max-width: 600px)" srcset="docs/flow-light-narrow.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/flow-dark.svg">
  <img src="docs/flow-light.svg" width="100%" alt="An alert goes to the commander agent, which delegates to metrics, logs, changes and comms specialists. Rollback needs a human's approval. After the rollback, the commander verifies recovery with the metrics specialist.">
</picture>

Each specialist is a full agent with its **own system prompt, own tools and own conversation**.
It reads the raw data and sends back only a few sentences. The commander's "tools" *are* the
specialists. This pattern is called **agents as tools** (or orchestrator–workers).

Python standard library only. Runs offline with rule-based stand-ins for every agent, or
`--live` to make every agent Claude.

---

## Quick start

You need Python 3.9 or newer. Nothing to install for the offline mode.

```bash
git clone https://github.com/shravan2705/multi-agent-incident-team
cd multi-agent-incident-team

python3 respond.py                  # you approve or decline the rollback when asked
python3 respond.py --approve yes
python3 respond.py --approve no     # on-call says no: nothing changes, comms reports it as pending
python3 -m unittest discover -s tests -v
```

The report lands in `results/incident-report.md`.

## The incident (simulated, all made up)

| Time (UTC) | What happened | |
|---|---|---|
| 13:10 | inventory v3.2.1 deployed | red herring |
| 13:40 | web CPU spike from a report job, over by 13:50 | red herring |
| 14:05 | **payments v2.14.0** deployed: calls fraud-api synchronously on every charge, 10 s timeout | the cause |
| 14:06 | payments starts timing out on fraud-api | |
| 14:07 | checkout (5 s timeout to payments) starts failing | customers can't pay |
| 14:30 | the team is paged | |

The agents aren't told any of this. They find it through their tools: per-minute metrics,
about 1,100 log lines, and the deploy history.

## Real output

`python3 respond.py --approve yes` (long lines shortened):

```text
PAGE: Checkout error rate alert firing at 14:30 UTC; customers report failed payments.

[commander] -> ask_metrics_agent: Which services are breaching their SLOs in the last 90 minutes, since when, and how bad is it right now?
    [metrics] -> query_metric: {"service": "web", "metric": "p95_latency_ms", "since": "13:00"}
    ... 8 queries: p95 latency and error rate for 4 services
[commander] <- SLO breaches, still ongoing at 14:30: payments since 14:06 (p95 8,529 ms vs 206 ms before, errors 6.4% vs 0.4%); checkout since 14:07 (...)
[commander] payments and checkout broke at 14:06. Asking the changes and logs agents at the same time.
[commander] -> ask_changes_agent: What was deployed in the last 2 hours? The incident started at 14:06. Rank suspects and read the top suspect's diff.
    [changes] -> list_deploys: {"hours": 2}
    [changes] payments v2.14.0 went out 1 min before the incident. Reading its diff.
    [changes] -> deploy_diff: {"service": "payments", "version": "v2.14.0"}
[commander] <- Top suspect: payments v2.14.0 deployed 14:05 by team-payments, 1 min before the incident started. It changes: Call fraud-api synchronously on every ch...
[commander] -> ask_logs_agent: What errors do payments and checkout log since 14:01? Which service is the origin?
    [logs] -> search_logs: {"service": "checkout", "level": "ERROR", "since": "14:01"}
    [logs] -> search_logs: {"service": "payments", "level": "ERROR", "since": "14:01"}
    [logs] payments's top error is about fraud-api. Checking for slow fraud-api calls too.
    [logs] -> search_logs: {"service": "payments", "level": "WARN", "since": "14:01", "contains": "fraud-api"}
[commander] <- Likely origin: payments. payments: 261 x "fraud-api timeout after 10000ms" since 14:06, plus 100 slow fraud-api responses of 6-10 s. checkout (downstr...
[commander] Logs point at payments, and payments v2.14.0 shipped at 14:05, just before the breach. Mitigating first: rolling payments back to v2.13.2.
[commander] -> rollback: {"service": "payments", "to_version": "v2.13.2", "reason": "payments v2.14.0 (deployed 14:05) is the likely cause; logs show payments is the origin"}

  >>> APPROVAL NEEDED: rollback payments to v2.13.2
      reason: payments v2.14.0 (deployed 14:05) is the likely cause; logs show payments is the origin
      on-call: yes (--approve yes)

[commander] <- payments rolled back to v2.13.2 at 14:30. It is now 14:40.
[commander] -> ask_metrics_agent: We rolled back payments to v2.13.2 at 14:30. Verify recovery for payments, checkout since 14:30.
[commander] <- Recovered: checkout within SLO since 14:32 (p95 405 ms, errors 0.4% at 14:40); payments within SLO since 14:32 (p95 199 ms, errors 0.4% at 14:40).
[commander] -> ask_comms_agent: (brief)

==============================================================================
RESOLVED: payments v2.14.0 caused the outage (payments and checkout broken from 14:06). Rolled back to v2.13.2; Recovered: checkout within SLO since 14:32 (...)
==============================================================================

Who did what:
  agent      model calls tool calls chars read
  commander            6          6      2,882
  metrics              4         12     13,430
  logs                 3          3     70,122
  changes              3          2        499
  comms                1          0          0
```

**Look at the last table.** The specialists read about **84,000 characters** of raw metrics, logs
and diffs. The commander read **2,882**: just their findings. That's the main reason to split an
agent into a team. Each context stays small and focused, so the agent deciding never has to wade
through raw logs.

### The report comms wrote (`results/incident-report.md`)

```markdown
## Status page update

**Resolved.** Between 14:06 and 14:32 UTC, some customers could not complete checkout. Payments are working
normally again. If a payment failed during this time, you were not charged and can try again. We're sorry for the disruption.

## Incident summary (internal, blameless)

**Status:** resolved · **Duration:** 26 minutes · **Services:** payments, checkout

| Time (UTC) | Event |
|---|---|
| 14:05 | payments v2.14.0 deployed |
| 14:06 | payments and checkout breach SLOs; checkout failing |
| 14:30 | on-call paged; incident team assembled |
| 14:30 | payments rolled back to v2.13.2 |
| 14:32 | error rate and latency back within SLO |

**Root cause.** payments v2.14.0, deployed at 14:05, changed: Call fraud-api synchronously on every charge
(timeout 10000 ms); New feature flag fraud_check_v2 (default ON); Upgrade HTTP client library. Checkout gives
up on payments after 5000 ms while payments waits up to 10000 ms on fraud-api, so every slow fraud-api call
becomes a failed checkout.

**Follow-up actions**
1. Give the fraud-api call a timeout well under checkout's 5 s budget, or make it asynchronous, ...
2. Ship risky flags such as `fraud_check_v2` to a small canary first, with automatic rollback on error-rate SLOs.
3. Page on checkout error rate within 2 minutes: this time detection took 24 minutes.
```

With `--approve no`, nothing is changed. The status page says **"Identified… we're working on a
fix"**, and the summary records the rollback as *recommended, declined by on-call*.

## Design decisions worth copying

What each agent read during the incident above:

<picture>
  <source media="(prefers-color-scheme: dark) and (max-width: 600px)" srcset="docs/results-dark-narrow.svg">
  <source media="(max-width: 600px)" srcset="docs/results-light-narrow.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/results-dark.svg">
  <img src="docs/results-light.svg" width="100%" alt="The logs agent reads 70,122 characters, metrics 13,430, the commander 2,882 and changes 499.">
</picture>

| Decision | Why |
|---|---|
| **Specialists are tools of the commander** | The commander needs no new machinery: `ask_logs_agent(question)` is a tool call like any other |
| **Narrow tools per specialist** | The logs agent can't touch deploys and the comms agent has no tools at all. Each agent can only do its own job |
| **Only the commander can change anything** | `rollback` is the single write action, and it goes through a human approval callback |
| **Validate the action, not just the intent** | `rollback` only accepts the deploy's actual previous version. A wrong target is an error, and the commander escalates instead of retrying blind |
| **Mitigate, then verify** | After the rollback the commander asks the metrics agent to confirm recovery before declaring it resolved |
| **Comms writes only from the brief** | The comms agent gets a structured brief (timeline, cause, impact, mitigation), not raw data. Its prompt says to use only those facts |
| **Red herrings in the data** | A harmless deploy and a CPU spike. The metrics agent reports web as healthy, and the changes agent ranks the inventory deploy as less likely |

## Use Claude for every agent (`--live`)

```bash
pip install -r requirements.txt     # the anthropic SDK, only needed for --live
ant auth login                      # or: export ANTHROPIC_API_KEY=...  (ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)
python3 respond.py --live
```

- All five agents use `claude-opus-5-5` with adaptive thinking. In a real deployment you'd often
  give the specialists a smaller, cheaper model and keep the strongest one for the commander.
- **The offline agents are rule-based** and understand only the question shapes this demo uses.
  They reason only from their tool results, but they are not general. Live mode is where the
  pattern shows its real flexibility.
- A full run is roughly 15–25 API calls, usually well under a dollar.
- The commander asks two specialists in one turn. This demo runs them one after another; a
  production version would run them concurrently.

## Security view

How this project maps to the [OWASP Top 10 for Agentic Applications](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/), including what it does **not** cover.

| Risk | Control in this repo | Proof | Not covered |
|---|---|---|---|
| **ASI03 Identity and Privilege Abuse** | Each specialist gets only its own tools; only the commander can request a rollback | `test_commander_delegates_through_tools` | Agents share one process and have no separate credentials |
| **ASI08 Cascading Failures** | A failed rollback is escalated to a person instead of retried | `test_failed_rollback_is_escalated_not_retried` | Several incidents at once |
| **ASI07 Insecure Inter-Agent Communication** | Specialists send back short findings, not raw logs | `test_commander_context_stays_small` | Findings are not signed or verified, so a hostile log line could influence one |

## Files

```
incident/world.py     the simulated system: metrics, logs, deploys, rollback (fixed seeds)
incident/team.py      prompts, per-agent tools, the Agent loop, and Team (commander + specialists)
incident/offline.py   rule-based stand-ins for all five agents
incident/llm.py       ClaudeBrain for --live
respond.py            page the team; --approve yes|no|ask; --live
tests/                10 tests: world, each specialist, approve/decline/failed rollback, context size, live request shape
```

## Related

[build-ai-agents](https://github.com/shravan2705/build-ai-agents) (one agent, from scratch) ·
[ai-network-troubleshooter](https://github.com/shravan2705/ai-network-troubleshooter) ·
[sql-analyst-agent](https://github.com/shravan2705/sql-analyst-agent) ·
[self-healing-code-agent](https://github.com/shravan2705/self-healing-code-agent)

MIT licensed. All services, logs, metrics and teams are fictional.

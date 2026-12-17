"""A simulated production system in the middle of an incident. Everything is made up.

Story (one day, times in UTC):
  13:10  inventory v3.2.1 deployed            harmless (a red herring)
  13:40  web CPU spike from a report job       resolved by 13:50 (another red herring)
  14:05  payments v2.14.0 deployed             adds a synchronous fraud-api call, 10 s timeout
  14:06  payments starts timing out on fraud-api
  14:07  checkout (5 s timeout to payments) starts failing: customers can't pay
  14:30  "now": the team is paged
A rollback of payments takes effect about 2 minutes after it's applied.
"""
from __future__ import annotations

import random
import zlib
from typing import Dict, List, Optional

SERVICES = ["web", "checkout", "payments", "inventory"]
SLO = {"p95_latency_ms": 800.0, "error_rate": 0.02}
START, NOW = 13 * 60, 14 * 60 + 30


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def minutes(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


DEPLOYS = [
    {"time": "13:10", "service": "inventory", "version": "v3.2.1", "previous": "v3.2.0", "author": "team-inventory",
     "changes": ["Cache warm-up on start", "Bump base image patch version"]},
    {"time": "14:05", "service": "payments", "version": "v2.14.0", "previous": "v2.13.2", "author": "team-payments",
     "changes": ["Call fraud-api synchronously on every charge (timeout 10000 ms)",
                 "New feature flag fraud_check_v2 (default ON)", "Upgrade HTTP client library"]},
]


class World:
    def __init__(self, seed: int = 3):
        self.rng = random.Random(seed)
        self.now = NOW
        self.versions = {"web": "v5.8.0", "checkout": "v4.1.3", "payments": "v2.14.0", "inventory": "v3.2.1"}
        self.rollback_at: Optional[int] = None
        self.changes: List[str] = []
        self._logs = self._make_logs()

    # ------------------------------------------------------------------ state
    def broken(self, t: int) -> bool:
        return t >= 14 * 60 + 6 and (self.rollback_at is None or t < self.rollback_at + 2)

    def rollback(self, service: str, to_version: str) -> str:
        dep = next((d for d in DEPLOYS if d["service"] == service and d["version"] == self.versions[service]), None)
        if dep is None or dep["previous"] != to_version:
            raise ValueError(f"{service} is on {self.versions[service]}; the only rollback target is "
                             f"{dep['previous'] if dep else 'none'}")
        self.versions[service] = to_version
        if service == "payments":
            self.rollback_at = self.now
        self.changes.append(f"{hhmm(self.now)} rollback {service} {dep['version']} -> {to_version}")
        applied = hhmm(self.now)
        self.now += 10                       # the team waits 10 minutes before checking
        self._logs = self._make_logs()
        return f"{service} rolled back to {to_version} at {applied}. It is now {hhmm(self.now)}."

    # ------------------------------------------------------------------ metrics
    def metric(self, service: str, name: str, since: int) -> List[list]:
        if service not in SERVICES:
            raise ValueError(f"unknown service {service}; services: {', '.join(SERVICES)}")
        rng = random.Random(zlib.crc32(f"{service}/{name}".encode()))
        out = []
        for t in range(max(START, since), self.now + 1):
            jitter = rng.uniform(0.9, 1.1)
            bad = self.broken(t) and (service != "checkout" or t >= 14 * 60 + 7)
            if name == "p95_latency_ms":
                base = {"web": 120, "checkout": 380, "payments": 210, "inventory": 90}[service]
                if bad and service == "payments":
                    base = 9_400
                elif bad and service == "checkout":
                    base = 5_050
                elif bad and service == "web":
                    base = 180
                v = round(base * jitter)
            elif name == "error_rate":
                base = 0.004
                if bad and service == "checkout":
                    base = 0.079
                elif bad and service == "payments":
                    base = 0.061
                v = round(base * jitter, 4)
            elif name == "cpu":
                base = 0.35 + (0.5 if service == "web" and 13 * 60 + 40 <= t < 13 * 60 + 50 else 0)
                v = round(min(0.99, base * jitter), 2)
            elif name == "rps":
                v = round({"web": 220, "checkout": 34, "payments": 31, "inventory": 140}[service] * jitter)
            else:
                raise ValueError("metrics: p95_latency_ms, error_rate, cpu, rps")
            out.append([hhmm(t), v])
        return out

    # ------------------------------------------------------------------ logs
    def _make_logs(self) -> List[Dict[str, str]]:
        rng = random.Random(11)
        logs = []
        for t in range(START, self.now + 1):
            for svc in SERVICES:
                logs.append({"time": hhmm(t), "service": svc, "level": "INFO",
                             "msg": f"GET /health 200 in {rng.randint(2, 9)}ms"})
            if t == 13 * 60 + 10:
                logs.append({"time": hhmm(t), "service": "inventory", "level": "INFO", "msg": "started v3.2.1, cache warmed in 4.2s"})
            if 13 * 60 + 40 <= t < 13 * 60 + 50:
                logs.append({"time": hhmm(t), "service": "web", "level": "WARN", "msg": "cpu above 80%: nightly-report job running"})
            if t == 14 * 60 + 5:
                logs.append({"time": hhmm(t), "service": "payments", "level": "INFO", "msg": "started v2.14.0 (fraud_check_v2=on)"})
            if self.broken(t):
                for _ in range(rng.randint(8, 12)):
                    logs.append({"time": hhmm(t), "service": "payments", "level": "ERROR",
                                 "msg": f"fraud-api timeout after 10000ms (charge ch_{rng.randint(10**5, 10**6 - 1)})"})
                for _ in range(rng.randint(3, 5)):
                    logs.append({"time": hhmm(t), "service": "payments", "level": "WARN",
                                 "msg": f"fraud-api slow response: {rng.uniform(6, 9.9):.1f}s"})
                if t >= 14 * 60 + 7:
                    for _ in range(rng.randint(12, 18)):
                        logs.append({"time": hhmm(t), "service": "checkout", "level": "ERROR",
                                     "msg": f"upstream payments timed out after 5000ms (POST /checkout order {rng.randint(10**4, 10**5 - 1)})"})
            elif t > START and rng.random() < 0.05:
                logs.append({"time": hhmm(t), "service": "checkout", "level": "ERROR",
                             "msg": f"card declined by issuer (order {rng.randint(10**4, 10**5 - 1)})"})
            if self.rollback_at is not None and t == self.rollback_at:
                logs.append({"time": hhmm(t), "service": "payments", "level": "INFO", "msg": "started v2.13.2"})
        return logs

    def logs(self, service: str, level: str = "ERROR", since: str = "13:00", contains: str = "") -> List[Dict[str, str]]:
        order = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}
        return [l for l in self._logs if l["service"] == service and order[l["level"]] >= order[level.upper()]
                and minutes(l["time"]) >= minutes(since) and contains.lower() in l["msg"].lower()]

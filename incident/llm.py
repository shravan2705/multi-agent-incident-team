"""The agent's brain: real Claude, or an offline stand-in with the same interface.

    brain.respond(system, messages, tools) -> {"stop_reason": ..., "content": [blocks]}
"""
from __future__ import annotations

from typing import Any, Dict, List

MODEL = "claude-opus-5-5"


class ClaudeBrain:
    label = "Claude"

    def __init__(self, model: str = MODEL, client=None):
        if client is None:
            import anthropic  # only needed for --live
            client = anthropic.Anthropic()   # ANTHROPIC_API_KEY or an `ant auth login` profile
        self.client, self.model = client, model

    def respond(self, system: str, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        resp = self.client.beta.messages.create(
            model=self.model, max_tokens=16000, system=system, messages=messages, tools=tools,
            thinking={"type": "adaptive"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            return {"stop_reason": "refusal", "content": [{"type": "text", "text": "[the model declined this request]"}]}
        return {"stop_reason": resp.stop_reason,
                "content": [b.model_dump(by_alias=True, exclude_none=True) for b in resp.content]}

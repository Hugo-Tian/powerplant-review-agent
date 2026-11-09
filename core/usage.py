"""Token usage accounting for model calls (what the provider reported, never an estimate).

Two sources:
* openJiuwen: each model response (``AssistantMessage``) carries ``usage_metadata`` with
  ``input_tokens``, ``output_tokens`` and, when the provider reports it, ``cache_read_tokens``;
* OpenAI-compatible HTTP responses (our own LLMClient): ``usage`` with ``prompt_tokens``,
  ``completion_tokens`` and DeepSeek's ``prompt_cache_hit_tokens`` (or OpenAI's
  ``prompt_tokens_details.cached_tokens``).
"""
from __future__ import annotations


def empty() -> dict:
    return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_hit_tokens": 0}


def add_jiuwen(acc: dict, response) -> dict:
    """Add one openJiuwen model response's usage_metadata to ``acc``."""
    meta = getattr(response, "usage_metadata", None)
    acc["calls"] += 1
    if meta is not None:
        acc["input_tokens"] += int(getattr(meta, "input_tokens", 0) or 0)
        acc["output_tokens"] += int(getattr(meta, "output_tokens", 0) or 0)
        acc["cache_hit_tokens"] += int(getattr(meta, "cache_read_tokens", 0) or 0)
    return acc


def add_openai(acc: dict, usage: dict | None) -> dict:
    """Add one OpenAI-compatible ``usage`` object to ``acc``."""
    usage = usage or {}
    acc["calls"] += 1
    acc["input_tokens"] += int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    acc["output_tokens"] += int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        hit = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    acc["cache_hit_tokens"] += int(hit or 0)
    return acc


def merge(*items: dict | None) -> dict:
    out = empty()
    for u in items:
        for k in out:
            out[k] += int((u or {}).get(k) or 0)
    return out

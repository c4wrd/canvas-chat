"""Relative cost / intelligence / speed ratings for the model picker.

These are deliberately coarse, *relative* ratings meant for at-a-glance
comparison in the UI -- not real prices or benchmark scores. They are
editorial estimates by model class, so edit ``RATING_RULES`` when a model is
rated unfairly or a new family ships.

Scales:
    cost_tier     0 = free / local, 1 = $ budget, 2 = $$ standard,
                  3 = $$$ premium, 4 = $$$$ flagship
    intelligence  1-5 (5 = strongest reasoning / capability)
    speed         1-5 (5 = fastest responses)

Rules are checked in order against the lower-cased model id; the first match
wins. A model that matches nothing gets no ratings and the UI simply omits the
badges (better than showing a misleading guess).
"""

from __future__ import annotations

import re

# (regex, cost_tier, intelligence, speed)
RATING_RULES: list[tuple[str, int, int, int]] = [
    # Local models: free to run, quality/speed depend on the user's hardware.
    (r"^ollama", 0, 2, 3),
    # Anthropic
    (r"fable", 4, 5, 2),
    (r"opus-5", 4, 5, 2),
    (r"opus", 4, 4, 2),
    (r"sonnet", 3, 4, 3),
    (r"haiku", 1, 3, 5),
    # OpenAI (the *-pro variants are the slowest / priciest)
    (r"openai/.*-pro$", 4, 5, 1),
    (r"gpt-4o-mini", 1, 2, 5),
    (r"gpt-4o", 2, 3, 4),
    (r"(^|[-/])luna($|[-/])", 1, 3, 5),
    (r"(^|[-/])terra($|[-/])", 2, 4, 4),
    (r"(^|[-/])sol($|[-/])", 3, 5, 3),
    (r"(^|[-/])astra($|[-/])", 4, 5, 3),
    (r"gpt-5\.[45]", 3, 4, 3),
    # Google
    (r"flash-lite", 1, 2, 5),
    (r"flash", 1, 3, 5),
    (r"gemini-4", 3, 5, 3),
    (r"gemini-helium", 2, 4, 4),
    (r"gemini-[\d.]+-pro", 3, 4, 3),
    # Open-weight models served by Groq / GitHub / OpenRouter
    (r"gpt-oss-120b", 1, 3, 5),
    (r"gpt-oss-20b", 1, 2, 5),
    (r"qwen3\.8-27b", 1, 3, 5),
    (r"deepseek.*r1", 1, 4, 2),
    (r"llama-3\.3-70b", 1, 3, 4),
]

_COMPILED = [(re.compile(p), c, i, s) for p, c, i, s in RATING_RULES]


def rate_model(model_id: str) -> dict[str, int] | None:
    """Return ``{"cost_tier", "intelligence", "speed"}`` for a model id, or None."""
    needle = model_id.lower()
    for pattern, cost, intelligence, speed in _COMPILED:
        if pattern.search(needle):
            return {"cost_tier": cost, "intelligence": intelligence, "speed": speed}
    return None


def apply_ratings(model: dict) -> dict:
    """Fill in missing rating keys on a model dict (explicit values win)."""
    ratings = rate_model(model["id"])
    if ratings:
        for key, value in ratings.items():
            model.setdefault(key, value)
    return model

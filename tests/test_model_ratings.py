"""Tests for the model picker's relative cost/intelligence/speed ratings."""

from canvas_chat import app as app_module
from canvas_chat.model_ratings import apply_ratings, rate_model


def test_every_registry_model_is_rated_within_range():
    for model in app_module.MODEL_REGISTRY:
        ratings = rate_model(model["id"])
        assert ratings is not None, f"{model['id']} has no rating rule"
        assert 0 <= ratings["cost_tier"] <= 4
        assert 1 <= ratings["intelligence"] <= 5
        assert 1 <= ratings["speed"] <= 5


def test_relative_ordering_makes_sense():
    haiku = rate_model("anthropic/claude-haiku-5-5")
    opus = rate_model("anthropic/claude-opus-5-5")
    assert haiku["cost_tier"] < opus["cost_tier"]
    assert haiku["speed"] > opus["speed"]
    assert haiku["intelligence"] < opus["intelligence"]


def test_local_models_are_free():
    assert rate_model("ollama_chat/llama3")["cost_tier"] == 0


def test_unknown_model_is_unrated():
    assert rate_model("acme/mystery-model") is None


def test_apply_ratings_does_not_override_explicit_values():
    model = apply_ratings({"id": "anthropic/claude-haiku-5-5", "cost_tier": 4})
    assert model["cost_tier"] == 4
    assert model["intelligence"] == 3


def test_models_endpoint_includes_ratings():
    info = app_module._to_model_info(app_module.MODEL_REGISTRY[0])
    assert info.cost_tier is not None
    assert info.intelligence is not None
    assert info.speed is not None

import asyncio

import litellm
from fastapi.testclient import TestClient

import canvas_chat.app as app_module
from canvas_chat.app import app
from canvas_chat.config import AppConfig


def test_provider_models_copilot_without_api_key(monkeypatch):
    """Copilot models should be available without api_key in request."""
    monkeypatch.setattr(
        litellm,
        "github_copilot_models",
        {"github_copilot/gpt-4o", "github_copilot/gpt-4o-mini"},
    )

    client = TestClient(app)
    response = client.post("/api/provider-models", json={"provider": "github_copilot"})

    assert response.status_code == 200
    data = response.json()
    assert data, "Expected copilot models in response"
    ids = {model["id"] for model in data}
    assert "github_copilot/gpt-4o" in ids
    assert all(model["provider"] == "GitHub Copilot" for model in data)


def test_provider_models_copilot_blocked_in_admin_mode(monkeypatch):
    """Copilot models should be blocked in admin mode."""
    admin_config = AppConfig(models=[], plugins=[], admin_mode=True)
    monkeypatch.setattr(app_module, "get_admin_config", lambda: admin_config)

    client = TestClient(app)
    response = client.post("/api/provider-models", json={"provider": "github_copilot"})

    assert response.status_code == 400
    assert "admin mode" in response.json()["detail"].lower()


# --- OpenRouter tests ---


class _FakeResponse:
    """Minimal fake httpx.Response for testing fetch functions."""

    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeAsyncClient:
    """Fake httpx.AsyncClient that returns a canned OpenRouter models response.

    Usage: monkeypatch httpx.AsyncClient in the app module to this class.
    """

    def __init__(self, *args, **kwargs):
        self._headers = kwargs.get("headers", {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, headers=None):
        # Return text chat, vision, and non-text image-only models.
        payload = {
            "data": [
                {
                    "id": "openai/gpt-4o",
                    "name": "OpenAI: GPT-4o",
                    "context_length": 128000,
                    "modality": "text+image->text",
                    "architecture": {
                        "input_modalities": ["text", "image"],
                        "output_modalities": ["text"],
                    },
                },
                {
                    "id": "meta-llama/llama-3.3-70b-instruct",
                    "name": "Meta: Llama 3.3 70B Instruct",
                    "context_length": 128000,
                    "modality": "text->text",
                    "architecture": {
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                    },
                },
                {
                    # Image-only output model: should be filtered out.
                    "id": "openai/dall-e-3",
                    "name": "OpenAI: DALL-E 3",
                    "context_length": 4096,
                    "modality": "text->image",
                    "architecture": {
                        "input_modalities": ["text"],
                        "output_modalities": ["image"],
                    },
                },
            ]
        }
        return _FakeResponse(200, payload)


def test_fetch_openrouter_models_parses_and_filters(monkeypatch):
    """fetch_openrouter_models should prefix IDs and filter non-text models."""
    monkeypatch.setattr(app_module.httpx, "AsyncClient", _FakeAsyncClient)

    models = asyncio.run(app_module.fetch_openrouter_models("sk-or-test"))

    # DALL-E (image-only output) should be filtered out.
    ids = {m["id"] for m in models}
    assert "openrouter/openai/gpt-4o" in ids
    assert "openrouter/meta-llama/llama-3.3-70b-instruct" in ids
    assert "openrouter/openai/dall-e-3" not in ids, (
        "Image-only model should be filtered"
    )

    # All models should be tagged with the OpenRouter provider.
    assert all(m["provider"] == "OpenRouter" for m in models)

    # Vision capability should be derived from input_modalities/modality.
    by_id = {m["id"]: m for m in models}
    assert by_id["openrouter/openai/gpt-4o"]["supports_vision"] is True
    assert (
        by_id["openrouter/meta-llama/llama-3.3-70b-instruct"]["supports_vision"]
        is False
    )

    # Context window should be passed through from OpenRouter's response.
    assert by_id["openrouter/openai/gpt-4o"]["context_window"] == 128000


def test_provider_models_openrouter_routes_and_merges_registry(monkeypatch):
    """The /api/provider-models endpoint should merge OpenRouter registry entries."""

    async def fake_fetch(api_key):
        return [
            {
                "id": "openrouter/openai/gpt-4o",
                "name": "OpenAI: GPT-4o",
                "provider": "OpenRouter",
                "context_window": 128000,
                "supports_vision": True,
            }
        ]

    monkeypatch.setattr(app_module, "fetch_openrouter_models", fake_fetch)

    client = TestClient(app)
    response = client.post(
        "/api/provider-models",
        json={"provider": "openrouter", "api_key": "sk-or-test"},
    )

    assert response.status_code == 200
    data = response.json()
    ids = {m["id"] for m in data}

    # Dynamically-fetched model is present.
    assert "openrouter/openai/gpt-4o" in ids
    # Static registry models for OpenRouter should be merged in (not duplicated).
    assert "openrouter/openai/gpt-6-luna" in ids
    assert "openrouter/anthropic/claude-sonnet-5.5" in ids
    # All merged entries share the OpenRouter provider name.
    assert all(m["provider"] == "OpenRouter" for m in data)


def test_provider_models_openrouter_requires_api_key(monkeypatch):
    """OpenRouter should require an API key (unlike the public models endpoint)."""
    client = TestClient(app)
    response = client.post("/api/provider-models", json={"provider": "openrouter"})

    assert response.status_code == 400
    assert "api key" in response.json()["detail"].lower()


def test_provider_registry_name_covers_openrouter():
    """PROVIDER_REGISTRY_NAME should map openrouter -> OpenRouter for the merge step.

    This guards against the latent str.capitalize() bug that produced "Openrouter"
    (and "Openai" for openai), which would have skipped registry merging.
    """
    assert app_module.PROVIDER_REGISTRY_NAME["openrouter"] == "OpenRouter"
    assert app_module.PROVIDER_REGISTRY_NAME["openai"] == "OpenAI"
    assert app_module.PROVIDER_REGISTRY_NAME["github_copilot"] == "GitHub Copilot"


def test_model_registry_includes_current_openai_gpt5_models():
    """Static registry should expose current OpenAI GPT-5 models."""
    by_id = {model["id"]: model for model in app_module.MODEL_REGISTRY}

    for model_id, name in [
        ("openai/gpt-5.6-sol-pro", "GPT-5.6 Sol Pro"),
        ("openai/gpt-5.6-sol", "GPT-5.6 Sol"),
        ("openai/gpt-5.6-terra", "GPT-5.6 Terra"),
        ("openai/gpt-5.6-luna", "GPT-5.6 Luna"),
        ("openai/gpt-5.5-pro", "GPT-5.5 Pro"),
        ("openai/gpt-5.5", "GPT-5.5"),
        ("openai/gpt-5.4", "GPT-5.4"),
    ]:
        assert by_id[model_id]["name"] == name
        assert by_id[model_id]["provider"] == "OpenAI"
        assert by_id[model_id]["context_window"] == 1050000
        assert by_id[model_id]["supports_reasoning"] is True
        assert by_id[model_id]["supports_xhigh_reasoning"] is True
        assert by_id[model_id]["supports_vision"] is True


def test_model_registry_includes_current_anthropic_and_gemini_models():
    """Static registry should expose current Anthropic and Gemini models."""
    by_id = {model["id"]: model for model in app_module.MODEL_REGISTRY}

    assert by_id["anthropic/claude-opus-4-8"]["name"] == "Claude Opus 4.8"
    assert by_id["anthropic/claude-opus-4-8"]["provider"] == "Anthropic"
    assert by_id["anthropic/claude-opus-4-8"]["context_window"] == 1000000
    assert by_id["anthropic/claude-opus-4-8"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-opus-4-8"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-opus-4-8"]["supports_vision"] is True

    assert by_id["anthropic/claude-fable-5"]["name"] == "Claude Fable 5"
    assert by_id["anthropic/claude-fable-5"]["provider"] == "Anthropic"
    assert by_id["anthropic/claude-fable-5"]["context_window"] == 1000000
    assert by_id["anthropic/claude-fable-5"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-fable-5"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-fable-5"]["supports_vision"] is True

    assert by_id["anthropic/claude-sonnet-5"]["name"] == "Claude Sonnet 5"
    assert by_id["anthropic/claude-sonnet-5"]["provider"] == "Anthropic"
    assert by_id["anthropic/claude-sonnet-5"]["context_window"] == 1000000
    assert by_id["anthropic/claude-sonnet-5"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-sonnet-5"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-sonnet-5"]["supports_vision"] is True

    for model_id, name in [
        ("gemini/gemini-3.7-flash", "Gemini 3.7 Flash"),
        ("gemini/gemini-3.5-flash", "Gemini 3.5 Flash"),
    ]:
        assert by_id[model_id]["name"] == name
        assert by_id[model_id]["provider"] == "Google"
        assert by_id[model_id]["context_window"] == 1048576
        assert by_id[model_id]["supports_reasoning"] is True
        assert by_id[model_id]["supports_vision"] is True


def test_anthropic_static_provider_models_include_opus_4_8():
    """Anthropic provider fetch list should include Claude Opus 4.8."""
    by_id = {model["id"]: model for model in app_module.ANTHROPIC_MODELS}

    assert by_id["anthropic/claude-opus-4-8"]["name"] == "Claude Opus 4.8"
    assert by_id["anthropic/claude-opus-4-8"]["context_window"] == 1000000
    assert by_id["anthropic/claude-opus-4-8"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-opus-4-8"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-opus-4-8"]["supports_vision"] is True

    assert by_id["anthropic/claude-fable-5"]["name"] == "Claude Fable 5"
    assert by_id["anthropic/claude-fable-5"]["context_window"] == 1000000
    assert by_id["anthropic/claude-fable-5"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-fable-5"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-fable-5"]["supports_vision"] is True

    assert by_id["anthropic/claude-sonnet-5"]["name"] == "Claude Sonnet 5"
    assert by_id["anthropic/claude-sonnet-5"]["context_window"] == 1000000
    assert by_id["anthropic/claude-sonnet-5"]["supports_reasoning"] is True
    assert by_id["anthropic/claude-sonnet-5"]["supports_xhigh_reasoning"] is True
    assert by_id["anthropic/claude-sonnet-5"]["supports_vision"] is True


NEW_FRONTIER_MODELS = [
    (
        "openrouter/google/gemini-helium",
        "Gemini Helium (via OpenRouter)",
        "OpenRouter",
        1048576,
        False,
    ),
    (
        "openrouter/openai/gpt-6.3-astra",
        "GPT-6.3 Astra (via OpenRouter)",
        "OpenRouter",
        1050000,
        True,
    ),
    ("groq/qwen/qwen3.8-27b", "Qwen 3.8 27B", "Groq", 131072, False),
    ("gemini/gemini-helium", "Gemini Helium", "Google", 1048576, True),
    ("openai/gpt-6.3-astra", "GPT-6.3 Astra", "OpenAI", 1050000, True),
    ("anthropic/claude-fable-5-2", "Claude Fable 5.2", "Anthropic", 1000000, True),
    ("anthropic/claude-opus-5-5", "Claude Opus 5.5", "Anthropic", 1000000, True),
    ("anthropic/claude-sonnet-5-5", "Claude Sonnet 5.5", "Anthropic", 1000000, True),
    ("anthropic/claude-haiku-5-5", "Claude Haiku 5.5", "Anthropic", 1000000, True),
    ("openai/gpt-6.2-astra", "GPT-6.2 Astra", "OpenAI", 1050000, True),
    ("openai/gpt-6.2-sol", "GPT-6.2 Sol", "OpenAI", 1050000, True),
    ("openai/gpt-6.1-terra", "GPT-6.1 Terra", "OpenAI", 1050000, True),
    ("openai/gpt-6-luna", "GPT-6 Luna", "OpenAI", 1050000, True),
    ("gemini/gemini-4-neon", "Gemini 4 Neon", "Google", 1048576, True),
    ("gemini/gemini-4-hydrogen", "Gemini 4 Hydrogen", "Google", 1048576, True),
    ("gemini/gemini-4-carbon", "Gemini 4 Carbon", "Google", 1048576, False),
    ("gemini/gemini-3.8-flash", "Gemini 3.8 Flash", "Google", 1048576, False),
]


def test_model_registry_includes_latest_frontier_models():
    """Static registry should expose each provider's newest models."""
    by_id = {model["id"]: model for model in app_module.MODEL_REGISTRY}

    for model_id, name, provider, ctx, xhigh in NEW_FRONTIER_MODELS:
        model = by_id[model_id]
        assert model["name"] == name
        assert model["provider"] == provider
        assert model["context_window"] == ctx
        assert model["supports_reasoning"] is True
        assert model.get("supports_xhigh_reasoning", False) is xhigh
        assert model["supports_vision"] is True


def test_anthropic_static_list_matches_registry():
    """The Anthropic provider list should mirror the registry's Anthropic entries."""
    registry = [m for m in app_module.MODEL_REGISTRY if m["provider"] == "Anthropic"]
    assert app_module.ANTHROPIC_MODELS == registry


def test_model_registry_drops_retired_models():
    """Models that providers have shut down should not be offered."""
    ids = {model["id"] for model in app_module.MODEL_REGISTRY}
    ids |= {model["id"] for model in app_module.ANTHROPIC_MODELS}
    retired = {
        "openai/gpt-3.5-turbo",
        "openai/gpt-4-turbo",
        "anthropic/claude-3-opus-20240229",
        "anthropic/claude-3-5-haiku-20241022",
        "anthropic/claude-3-5-sonnet-20241022",
        "anthropic/claude-3-7-sonnet-20250219",
        "anthropic/claude-sonnet-4-20250514",
        "anthropic/claude-opus-4-20250514",
        "anthropic/claude-sonnet-4-5-20250929",
        "gemini/gemini-1.5-pro",
        "gemini/gemini-1.5-flash",
        "gemini/gemini-2.0-flash",
        "gemini/gemini-3.1-flash-lite-preview",
        "groq/llama-3.1-70b-versatile",
        "groq/mixtral-8x7b-32768",
        "openrouter/anthropic/claude-3.5-sonnet",
        "openrouter/google/gemini-2.0-flash-exp:free",
    }
    assert not ids & retired


def test_context_window_fallback_for_new_families():
    """Unknown variants of new families should get the right context window."""
    get = app_module.get_context_window
    assert get("openai/gpt-6.3-nova") == 1050000
    assert get("groq/openai/gpt-oss-120b") == 131072
    assert get("anthropic/claude-opus-5-6") == 1000000
    assert get("anthropic/claude-haiku-5-6") == 1000000
    assert get("gemini/gemini-4-xenon") == 1048576


def test_new_claude_models_drop_temperature_via_litellm():
    """LiteLLM must strip temperature for Claude models that reject sampling params.

    The app hard-codes temperature for titles/summaries and relies on
    litellm.drop_params to remove it for models that return a 400.
    """
    from litellm.llms.anthropic.chat.transformation import AnthropicConfig

    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"):
        mapped = AnthropicConfig().map_openai_params(
            {"temperature": 0.3}, {}, model, drop_params=True
        )
        assert "temperature" not in mapped

    mapped = AnthropicConfig().map_openai_params(
        {"reasoning_effort": "high"}, {}, "claude-opus-5-5", drop_params=True
    )
    assert mapped["thinking"]["type"] == "adaptive"
    assert mapped["output_config"]["effort"] == "high"


def test_helper_reasoning_limits_for_reasoning_models():
    """Short helper calls on reasoning models get low effort and room to answer."""
    kwargs = {"model": "gemini/gemini-4-neon", "max_tokens": 50}
    app_module.apply_helper_reasoning_limits(kwargs)
    assert kwargs["reasoning_effort"] == "low"
    assert kwargs["max_tokens"] == app_module.HELPER_REASONING_MIN_MAX_TOKENS

    kwargs = {"model": "anthropic/claude-opus-5-5", "max_tokens": 30}
    app_module.apply_helper_reasoning_limits(kwargs)
    assert kwargs["reasoning_effort"] == "low"
    assert kwargs["max_tokens"] >= 2048


def test_helper_reasoning_limits_leave_plain_models_alone():
    """Non-reasoning models keep their original small budget and no effort."""
    kwargs = {"model": "openai/gpt-4o-mini", "max_tokens": 50}
    app_module.apply_helper_reasoning_limits(kwargs)
    assert kwargs == {"model": "openai/gpt-4o-mini", "max_tokens": 50}


def test_live_chat_filter_accepts_new_families():
    for model in ("gpt-6.3-astra", "minimaxai/minimax-m2.7", "meta-models/muse-spark-open"):
        assert app_module.is_chat_model(model)
    for model in ("gpt-6-audio", "gpt-6-image", "gpt-6-realtime"):
        assert not app_module.is_chat_model(model)


def test_anthropic_discovery_merges_pages_and_registry(monkeypatch):
    class Client(_FakeAsyncClient):
        async def get(self, url, headers, params):
            assert url == "https://api.anthropic.com/v1/models"
            assert headers["x-api-key"] == "test-key"
            if "after_id" in params:
                assert params["after_id"] == "claude-new"
                return _FakeResponse(200, {"data": [{"id": "claude-opus-5-5"}]})
            return _FakeResponse(
                200,
                {
                    "data": [
                        {
                            "id": "claude-new",
                            "display_name": "Claude New",
                            "max_input_tokens": 345678,
                            "capabilities": {
                                "thinking": {"supported": True},
                                "image_input": {"supported": True},
                                "effort": {"xhigh": {"supported": True}},
                            },
                        },
                        {"id": "claude-old", "lifecycle": "retired"},
                    ],
                    "has_more": True,
                    "last_id": "claude-new",
                },
            )

    monkeypatch.setattr(app_module.httpx, "AsyncClient", Client)
    response = TestClient(app).post(
        "/api/provider-models", json={"provider": "anthropic", "api_key": "test-key"}
    )
    assert response.status_code == 200
    models = {m["id"]: m for m in response.json()}
    assert len(models) == len(response.json())
    assert "anthropic/claude-old" not in models
    assert "anthropic/claude-fable-5-2" in models
    assert models["anthropic/claude-opus-5-5"]["supports_vision"]
    new = models["anthropic/claude-new"]
    assert new["name"] == "Claude New"
    assert new["context_window"] == 345678
    assert new["supports_reasoning"] and new["supports_xhigh_reasoning"]
    assert new["supports_vision"]


def test_anthropic_discovery_falls_back_on_error(monkeypatch):
    class Client(_FakeAsyncClient):
        async def get(self, url, headers, params):
            return _FakeResponse(503, {})

    monkeypatch.setattr(app_module.httpx, "AsyncClient", Client)
    models = asyncio.run(app_module.fetch_anthropic_models("test"))
    assert models == app_module.ANTHROPIC_MODELS

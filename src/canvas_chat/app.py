# /// script
# dependencies = [
#     "fastapi>=0.115.0",
#     "uvicorn>=0.32.0",
#     "litellm>=1.50.0",
#     "sse-starlette>=2.0.0",
#     "pydantic>=2.0.0",
#     "exa-py>=1.0.0",
# ]
# ///
"""
Canvas Chat - A visual, non-linear chat interface.

Conversations are nodes on an infinite canvas, allowing branching,
merging, and exploration of topics as a DAG.
"""

import asyncio
import base64
import importlib.util
import json
import logging
import os
import sys
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, TypeVar
from uuid import uuid4

import httpx
import litellm
from exa_py import Exa
from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from canvas_chat import __version__
from canvas_chat.agents.models import (
    AgentConfigsResponse,
    AgentRunRequest,
    AgentRunResponse,
    AgentStatusResponse,
)
from canvas_chat.artifact_store import ArtifactStore
from canvas_chat.config import AppConfig, is_github_copilot_enabled
from canvas_chat.file_upload_registry import FileUploadRegistry
from canvas_chat.firebase_admin_init import (
    get_firestore_client,
    is_firebase_available,
    verify_id_token,
)
from canvas_chat.mcp_client import MCPManager, get_mcp_manager, set_mcp_manager
from canvas_chat.model_ratings import apply_ratings

# Import built-in file upload handler plugins (registers them)
# Import built-in URL fetch handler plugins (registers them)
from canvas_chat.plugins import (
    code_handler,  # noqa: F401
    git_repo_handler,  # noqa: F401
    matrix_handler,  # noqa: F401
    pdf_handler,  # noqa: F401
    pdf_url_handler,  # noqa: F401
    youtube_handler,  # noqa: F401
)
from canvas_chat.plugins.pdf_handler import MAX_PDF_SIZE
from canvas_chat.tool_registry import ToolRegistry
from canvas_chat.url_fetch_registry import UrlFetchRegistry

# Configure logging
_log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(level=_log_level)
logger = logging.getLogger(__name__)

# Configure litellm
litellm.drop_params = True  # Drop unsupported params gracefully

# Enable debugging if LITELLM_LOG is set
litellm_log_level = os.environ.get("LITELLM_LOG", "").upper()
if litellm_log_level:
    litellm.set_verbose = True
    logger.info(f"LiteLLM debugging enabled with log level: {litellm_log_level}")

    # Configure litellm's logger if specific level is set
    litellm_logger = logging.getLogger("LiteLLM")
    if litellm_log_level == "DEBUG":
        litellm_logger.setLevel(logging.DEBUG)
    elif litellm_log_level == "INFO":
        litellm_logger.setLevel(logging.INFO)
    elif litellm_log_level == "WARNING":
        litellm_logger.setLevel(logging.WARNING)
    elif litellm_log_level == "ERROR":
        litellm_logger.setLevel(logging.ERROR)

# LangSmith observability — auto-enable if LANGSMITH_API_KEY is set.
# When unset, langsmith is never imported and there is zero runtime cost.
LANGSMITH_ENABLED = bool(os.environ.get("LANGSMITH_API_KEY"))
if LANGSMITH_ENABLED:
    os.environ.setdefault("LANGSMITH_PROJECT", "canvas-chat")
    os.environ.setdefault("LANGSMITH_TRACING", "true")
    litellm.callbacks = ["langsmith"]
    litellm.success_callback = ["langsmith"]
    litellm.failure_callback = ["langsmith"]
    logger.info(
        "LangSmith tracing enabled (project=%s)",
        os.environ["LANGSMITH_PROJECT"],
    )
else:
    logger.info("LangSmith tracing disabled (set LANGSMITH_API_KEY to enable)")


def maybe_traceable(name: str, run_type: str = "chain"):
    """Apply langsmith @traceable when LANGSMITH_ENABLED, else no-op decorator."""
    if not LANGSMITH_ENABLED:
        return lambda fn: fn
    from langsmith import traceable

    return traceable(name=name, run_type=run_type)


def _trace_metadata(endpoint: str, request: Any = None, **extra: Any) -> dict:
    """Build a metadata dict for LangSmith traces / litellm metadata kwarg."""
    md: dict[str, Any] = {"endpoint": endpoint}
    if request is not None:
        for attr in ("node_id", "chat_id", "model", "reasoning_effort"):
            val = getattr(request, attr, None)
            if val is not None:
                md[attr] = val
        if getattr(request, "enable_tools", False):
            tools = getattr(request, "tools", None) or []
            md["tools_enabled"] = list(tools)
    md.update({k: v for k, v in extra.items() if v is not None})
    return md


# Dev mode detection and live reload support
# Uvicorn sets this env var when running with --reload
DEV_MODE = (
    os.environ.get("WATCHFILES_FORCE_POLLING") is not None
    or os.environ.get("CANVAS_CHAT_DEV_MODE") == "true"
)
SERVER_START_TIME = str(time.time())

# In dev mode the browser polls /dev/reload ~1 Hz for hot reload, which
# floods uvicorn's access log. Silence just that path; leave every other
# request's access log untouched.
if DEV_MODE:

    class _SilenceDevReload(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                args = record.args or ()
                # Uvicorn access log shape: (client_addr, request_line, status, ...)
                if len(args) >= 2 and "/dev/reload" in str(args[1]):
                    return False
            except Exception:
                pass
            return "/dev/reload" not in record.getMessage()

    logging.getLogger("uvicorn.access").addFilter(_SilenceDevReload())


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Connect to configured MCP servers at startup, disconnect at shutdown.

    get_admin_config()/load_python_plugins() are defined further down this
    module; that's fine since this body only runs once the whole module has
    finished loading (at actual app startup).
    """
    config = get_admin_config()
    if config.mcp_servers:
        manager = MCPManager(config.mcp_servers)
        set_mcp_manager(manager)
        await manager.start()
    yield
    manager = get_mcp_manager()
    if manager:
        await manager.stop()


app = FastAPI(title="Canvas Chat", version=__version__, lifespan=_lifespan)


# Disable caching in dev mode
@app.middleware("http")
async def dev_no_cache_middleware(request: Request, call_next):
    """Add no-cache headers to static files in dev mode."""
    response = await call_next(request)
    if DEV_MODE and request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# --- Optional Firebase Auth Middleware ---
# Extracts uid from Authorization: Bearer <idToken> header when present.
# Unauthenticated requests proceed normally (auth is optional).
@app.middleware("http")
async def firebase_auth_middleware(request: Request, call_next):
    """Extract Firebase Auth uid from Bearer token if present."""
    request.state.uid = None
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer ") and is_firebase_available():
        token = auth_header[7:]
        decoded = verify_id_token(token)
        if decoded:
            request.state.uid = decoded.get("uid")
    response = await call_next(request)
    return response


# --- Artifact Store (lazy init) ---
_artifact_store: ArtifactStore | None = None


def get_artifact_store() -> ArtifactStore | None:
    """Get or create the artifact store (requires Firebase)."""
    global _artifact_store
    if _artifact_store is not None:
        return _artifact_store
    client = get_firestore_client()
    if client is None:
        return None
    _artifact_store = ArtifactStore(client)
    return _artifact_store


# Register plugin-specific endpoints (must be after app creation)
git_repo_handler.register_endpoints(app)
code_handler.register_endpoints(app)
matrix_handler.register_endpoints(app)

# --- Configuration Management ---
# This is initialized at module load time based on environment variables
# set by the CLI (--config and --admin-mode flags)
_app_config: AppConfig | None = None


def get_admin_config() -> AppConfig:
    """Get the application configuration, initializing if needed.

    Returns configuration in one of three modes:
    1. Admin mode: Server-side API keys from config file
    2. Normal mode with config: Pre-populated models, users provide keys
    3. No config: Empty config, users provide everything
    """
    global _app_config
    if _app_config is None:
        config_path_str = os.environ.get("CANVAS_CHAT_CONFIG_PATH")
        admin_mode = os.environ.get("CANVAS_CHAT_ADMIN_MODE") == "true"

        if config_path_str:
            try:
                config_path = Path(config_path_str)
                _app_config = AppConfig.load(config_path, admin_mode=admin_mode)

                if admin_mode:
                    logger.info(
                        f"Admin mode: {len(_app_config.models)} models configured "
                        f"(server-side keys)"
                    )
                else:
                    logger.info(
                        f"Config loaded: {len(_app_config.models)} models configured "
                        f"(users provide keys via UI)"
                    )

                if _app_config.plugins:
                    logger.info(f"Loaded {len(_app_config.plugins)} plugin(s)")
                    # Load Python plugins dynamically
                    load_python_plugins(_app_config)
            except Exception as e:
                logger.error(f"Failed to load config: {e}")
                _app_config = AppConfig.empty()
        else:
            _app_config = AppConfig.empty()
    return _app_config


def load_python_plugins(config: AppConfig) -> None:
    """Load Python plugins from config dynamically.

    Python plugins are imported as modules, which triggers their registration
    with registries (e.g., FileUploadRegistry) via side-effect imports.

    Args:
        config: AppConfig with plugins to load
    """
    for plugin in config.plugins:
        if plugin.py_path:
            try:
                # Load the Python module dynamically
                spec = importlib.util.spec_from_file_location(
                    plugin.plugin_id, plugin.py_path
                )
                if spec is None or spec.loader is None:
                    logger.warning(
                        f"Failed to create spec for Python plugin: {plugin.py_path}"
                    )
                    continue

                module = importlib.util.module_from_spec(spec)
                # Add to sys.modules so imports within the plugin work correctly
                sys.modules[plugin.plugin_id] = module
                spec.loader.exec_module(module)

                logger.info(
                    f"Loaded Python plugin: {plugin.py_path.name} "
                    f"(id: {plugin.plugin_id})"
                )
            except Exception as e:
                logger.error(
                    f"Failed to load Python plugin {plugin.py_path}: {e}",
                    exc_info=True,
                )


# Mount static files
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/health")
async def health_check(request: Request):
    """Simple health check endpoint used by CI to verify deployment.

    Returns a short JSON payload with status and optional service info.
    Attempts a lightweight readiness probe for optional local services (e.g., Ollama).
    If the optional service is not reachable, the endpoint still returns 200 but
    includes the service status so CI can choose how to interpret it.
    """
    result = {"status": "ok", "service": "canvas-chat"}

    # Check optional Ollama readiness (non-fatal)
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.get(f"{OLLAMA_BASE_URL}/api/tags")
            result["ollama"] = resp.status_code == 200
    except Exception:
        result["ollama"] = False

    return result


@app.get("/dev/reload")
async def dev_reload_check():
    """Dev mode endpoint for live reload.

    Returns the server start time. Client polls this and reloads when it changes.
    Only active in dev mode.
    """
    return {"startTime": SERVER_START_TIME, "devMode": DEV_MODE}


# --- Pydantic Models ---


class Message(BaseModel):
    """A single message in the conversation.

    Content can be a string (text-only) or a list of content parts (multimodal).
    Multimodal format: [{"type": "text", "text": "..."},
    {"type": "image_url", "image_url": {"url": "data:..."}}]
    """

    role: str  # "user", "assistant", "system"
    content: str | list


class ChatRequest(BaseModel):
    """Request body for chat endpoint."""

    messages: list[Message]
    model: str = "openai/gpt-6-luna"
    api_key: str | None = None
    base_url: str | None = None
    # None means: don't send a temperature and let the provider use its own
    # native default. A value is only sent when the user explicitly sets one.
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None  # "none", "low", "medium", "high", "xhigh"
    # Tool calling options
    enable_tools: bool = False
    tools: list[str] | None = None  # Specific tool IDs, or None for all enabled
    max_tool_iterations: int = 10
    # Observability metadata (optional, used for LangSmith traces)
    node_id: str | None = None
    chat_id: str | None = None


class SummarizeRequest(BaseModel):
    """Request body for summarize endpoint."""

    messages: list[Message]
    model: str = "openai/gpt-6-luna"
    api_key: str | None = None
    base_url: str | None = None
    node_id: str | None = None
    chat_id: str | None = None


class CopilotAuthStartResponse(BaseModel):
    """Response body for starting Copilot device flow."""

    verification_url: str
    user_code: str
    device_code: str
    interval: int
    expires_in: int


class CopilotAuthCompleteRequest(BaseModel):
    """Request body for completing Copilot device flow."""

    device_code: str
    interval: int = 5
    expires_in: int = 900


class CopilotAuthRefreshRequest(BaseModel):
    """Request body for refreshing Copilot API key."""

    access_token: str


class CopilotAuthResponse(BaseModel):
    """Response body for Copilot auth completion/refresh."""

    access_token: str
    api_key: str
    expires_at: int


class ModelInfo(BaseModel):
    """Information about an available model."""

    id: str
    name: str
    provider: str
    context_window: int
    supports_reasoning: bool = False
    supports_xhigh_reasoning: bool = False
    supports_vision: bool = False
    # Relative, at-a-glance ratings (see model_ratings.py); None = unrated.
    cost_tier: int | None = None  # 0 free/local .. 4 flagship
    intelligence: int | None = None  # 1..5
    speed: int | None = None  # 1..5


def _to_model_info(model: dict) -> ModelInfo:
    """Build a ModelInfo, adding cost/intelligence/speed ratings."""
    return ModelInfo(**apply_ratings(dict(model)))


class ExaSearchRequest(BaseModel):
    """Request body for Exa search endpoint."""

    query: str
    api_key: str
    num_results: int = 5
    search_type: str = "auto"  # "auto", "neural", "keyword"


class ExaSearchResult(BaseModel):
    """A single Exa search result."""

    title: str
    url: str
    snippet: str
    published_date: str | None = None
    author: str | None = None


class ExaResearchRequest(BaseModel):
    """Request body for Exa research endpoint."""

    instructions: str
    api_key: str
    model: str = "exa-research"  # "exa-research" or "exa-research-pro"


class ExaGetContentsRequest(BaseModel):
    """Request body for Exa get-contents endpoint."""

    url: str
    api_key: str


class ExaContentsResult(BaseModel):
    """Result from Exa get-contents."""

    title: str
    url: str
    text: str
    published_date: str | None = None
    author: str | None = None


class DDGSearchRequest(BaseModel):
    """Request body for DuckDuckGo search endpoint."""

    query: str
    max_results: int = 10


class DDGSearchResult(BaseModel):
    """A single DuckDuckGo search result."""

    title: str
    url: str
    snippet: str


class DDGResearchRequest(BaseModel):
    """Request body for DDG-based deep research fallback endpoint.

    This is used when Exa's /research is unavailable (no Exa API key).
    The backend orchestrates an iterative search -> fetch -> summarize loop
    using DuckDuckGo + free URL fetching + the user's selected LLM.
    """

    instructions: str
    context: str | None = None
    model: str
    api_key: str | None = None
    base_url: str | None = None
    max_iterations: int = 4
    max_sources: int = 40
    max_queries_per_iteration: int = 4
    max_results_per_query: int = 10


class DDGResearchSource(BaseModel):
    """A single discovered source for DDG-based research."""

    url: str
    title: str
    snippet: str | None = None
    summary: str
    iteration: int
    query: str


# --- Perplexity API Models ---


class PerplexityChatRequest(BaseModel):
    """Request body for Perplexity chat endpoint."""

    query: str
    api_key: str
    model: str = "sonar"  # "sonar" (fast) or "sonar-pro" (deep research)
    search_domain_filter: list[str] | None = None  # List of domains to search
    search_recency_filter: str | None = None  # "day", "week", "month", "year"
    context: str | None = None  # Optional context from selected nodes


class PerplexitySearchRequest(BaseModel):
    """Request body for Perplexity search endpoint."""

    query: str
    api_key: str
    num_results: int = 5


class PerplexityResponsesRequest(BaseModel):
    """Request body for Perplexity responses API endpoint."""

    input: str | list[str]
    preset: str | None = None
    model: str | None = None
    instructions: str | None = None
    max_steps: int = 3
    reasoning_effort: str | None = None
    tools: list[str] | None = None
    api_key: str
    stream: bool = True
    context: str | None = None
    # Search filtering options (passed to web_search_options)
    search_domain_filter: list[str] | None = None
    search_recency_filter: str | None = None  # hour, day, week, month, year
    search_after_date: str | None = None  # MM/DD/YYYY format
    search_before_date: str | None = None  # MM/DD/YYYY format
    search_language_filter: list[str] | None = None  # ISO language codes


class PerplexityCitation(BaseModel):
    """A single citation from Perplexity response."""

    title: str
    url: str


class PerplexitySearchResult(BaseModel):
    """A single Perplexity search result."""

    title: str
    url: str
    snippet: str


# --- Google Deep Research Models ---


class DeepResearchStartRequest(BaseModel):
    """Request body for starting a Google Deep Research task."""

    query: str  # Research query/instructions
    context: str | None = None  # Optional context from selected nodes
    images: list[str] | None = (
        None  # Optional base64-encoded images for multimodal context
    )
    api_key: str  # Google/Gemini API key
    model: Literal["standard", "max"] = "standard"
    collaborative_planning: bool = False


class DeepResearchStartResponse(BaseModel):
    """Response from starting a deep research task."""

    interaction_id: str  # Unique ID to track this research task
    status: str  # "started"


class DeepResearchStatusResponse(BaseModel):
    """Response from checking deep research status."""

    interaction_id: str
    status: str  # "in_progress", "completed", "failed", "not_found"
    error: str | None = None


class DeepResearchReviseRequest(BaseModel):
    """Request body for revising or approving a deep research plan."""

    feedback: str = ""
    approve: bool = False


class ProviderModelsRequest(BaseModel):
    """Request body for fetching models from a provider."""

    # "openai", "anthropic", "google", "groq", "github", "github_copilot",
    # "openrouter"
    provider: str
    api_key: str | None = None


class CommitteeRequest(BaseModel):
    """
    Request model for the committee feature.

    The committee feature allows multiple LLMs to respond to a question,
    optionally review each other's responses, and then have a chairman
    model synthesize a final answer.
    """

    question: str  # The question to ask the committee
    context: list[Message]  # Conversation history for context
    models: list[str]  # Committee member models (2-5 models)
    chairman_model: str  # Model that synthesizes the final answer
    api_keys: dict[str, str]  # Provider -> API key mapping
    base_url: str | None = None
    include_review: bool = False  # Whether to include review/ranking stage
    node_id: str | None = None
    chat_id: str | None = None


# --- Model Registry ---

# Common models with their context windows
# Users can still use any LiteLLM-supported model
MODEL_REGISTRY: list[dict] = [
    # OpenAI
    {
        "id": "openai/gpt-6.2-astra",
        "name": "GPT-6.2 Astra",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-6.2-sol",
        "name": "GPT-6.2 Sol",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-6.1-terra",
        "name": "GPT-6.1 Terra",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-6-luna",
        "name": "GPT-6 Luna",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.6-sol-pro",
        "name": "GPT-5.6 Sol Pro",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.6-sol",
        "name": "GPT-5.6 Sol",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.6-terra",
        "name": "GPT-5.6 Terra",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.6-luna",
        "name": "GPT-5.6 Luna",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.5-pro",
        "name": "GPT-5.5 Pro",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.5",
        "name": "GPT-5.5",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-5.4",
        "name": "GPT-5.4",
        "provider": "OpenAI",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-4o",
        "name": "GPT-4o (deprecated)",
        "provider": "OpenAI",
        "context_window": 128000,
        "supports_vision": True,
    },
    {
        "id": "openai/gpt-4o-mini",
        "name": "GPT-4o Mini (deprecated)",
        "provider": "OpenAI",
        "context_window": 128000,
        "supports_vision": True,
    },
    # Anthropic
    {
        "id": "anthropic/claude-fable-5-2",
        "name": "Claude Fable 5.2",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-fable-5-1",
        "name": "Claude Fable 5.1",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-fable-5",
        "name": "Claude Fable 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-5",
        "name": "Claude Opus 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-8",
        "name": "Claude Opus 4.8",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-7",
        "name": "Claude Opus 4.7",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-6",
        "name": "Claude Opus 4.6",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-5",
        "name": "Claude Sonnet 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-haiku-5-5",
        "name": "Claude Haiku 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-haiku-4-5",
        "name": "Claude Haiku 4.5",
        "provider": "Anthropic",
        "context_window": 200000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-5",
        "name": "Claude Opus 4.5 (deprecated)",
        "provider": "Anthropic",
        "context_window": 200000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    # Google
    {
        "id": "gemini/gemini-4-neon",
        "name": "Gemini 4 Neon",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-4-hydrogen",
        "name": "Gemini 4 Hydrogen",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-4-carbon",
        "name": "Gemini 4 Carbon",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.8-flash",
        "name": "Gemini 3.8 Flash",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.7-flash",
        "name": "Gemini 3.7 Flash",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.6-flash",
        "name": "Gemini 3.6 Flash",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.5-flash",
        "name": "Gemini 3.5 Flash",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.5-flash-lite",
        "name": "Gemini 3.5 Flash Lite",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.1-pro-preview",
        "name": "Gemini 3.1 Pro Preview",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3.1-flash-lite",
        "name": "Gemini 3.1 Flash Lite",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-3-flash-preview",
        "name": "Gemini 3 Flash Preview",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-2.5-pro",
        "name": "Gemini 2.5 Pro",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-2.5-flash",
        "name": "Gemini 2.5 Flash",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "gemini/gemini-2.5-flash-lite",
        "name": "Gemini 2.5 Flash Lite",
        "provider": "Google",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    # Groq
    {
        "id": "groq/openai/gpt-oss-120b",
        "name": "GPT-OSS 120B",
        "provider": "Groq",
        "context_window": 131072,
        "supports_reasoning": True,
    },
    {
        "id": "groq/openai/gpt-oss-20b",
        "name": "GPT-OSS 20B",
        "provider": "Groq",
        "context_window": 131072,
        "supports_reasoning": True,
    },
    {
        "id": "groq/llama-3.3-70b-versatile",
        "name": "Llama 3.3 70B",
        "provider": "Groq",
        "context_window": 131072,
    },
    # GitHub Models (requires GitHub PAT with models:read scope)
    {
        "id": "github/gpt-4o",
        "name": "GPT-4o",
        "provider": "GitHub",
        "context_window": 128000,
    },
    {
        "id": "github/gpt-4o-mini",
        "name": "GPT-4o Mini",
        "provider": "GitHub",
        "context_window": 128000,
    },
    {
        "id": "github/Llama-3.3-70B-Instruct",
        "name": "Llama 3.3 70B",
        "provider": "GitHub",
        "context_window": 128000,
    },
    {
        "id": "github/DeepSeek-R1",
        "name": "DeepSeek R1",
        "provider": "GitHub",
        "context_window": 64000,
    },
    # OpenRouter (aggregates many upstream providers behind one API)
    {
        "id": "openrouter/openai/gpt-6-sol",
        "name": "GPT-6 Sol (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openrouter/openai/gpt-6-luna",
        "name": "GPT-6 Luna (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 1050000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openrouter/anthropic/claude-sonnet-5.5",
        "name": "Claude Sonnet 5.5 (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openrouter/google/gemini-3.8-flash",
        "name": "Gemini 3.8 Flash (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 1048576,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "openrouter/meta-llama/llama-3.3-70b-instruct",
        "name": "Llama 3.3 70B (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 131072,
    },
    {
        "id": "openrouter/deepseek/deepseek-v4-flash",
        "name": "DeepSeek V4 Flash (via OpenRouter)",
        "provider": "OpenRouter",
        "context_window": 1048576,
    },
]


def get_api_key_for_provider(provider: str, request_key: str | None) -> str | None:
    """Get API key from request or fall back to environment."""
    if request_key:
        return request_key
    # LiteLLM will automatically check environment variables
    return None


def extract_provider(model: str) -> str:
    """Extract provider from model string."""
    if "/" in model:
        return model.split("/")[0]
    # Default to OpenAI for models without prefix
    return "openai"


GITHUB_COPILOT_API_BASE = os.getenv(
    "GITHUB_COPILOT_API_BASE", "https://api.githubcopilot.com"
)
GITHUB_COPILOT_CLIENT_ID = "Iv1.b507a08c87ecfe98"
GITHUB_COPILOT_DEVICE_CODE_URL = "https://github.com/login/device/code"
GITHUB_COPILOT_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_COPILOT_API_KEY_URL = "https://api.github.com/copilot_internal/v2/token"
GITHUB_COPILOT_EDITOR_VERSION = "vscode/1.85.1"
GITHUB_COPILOT_PLUGIN_VERSION = "copilot/1.155.0"
GITHUB_COPILOT_USER_AGENT = "GithubCopilot/1.155.0"


def get_copilot_headers(model: str) -> dict:
    """Return extra headers needed for GitHub Copilot models.

    GitHub Copilot API requires specific headers for IDE authentication.
    See: https://docs.litellm.ai/docs/providers/github_copilot
    """
    if model.startswith("github_copilot/"):
        return {
            "editor-version": GITHUB_COPILOT_EDITOR_VERSION,
            "editor-plugin-version": GITHUB_COPILOT_PLUGIN_VERSION,
            "user-agent": GITHUB_COPILOT_USER_AGENT,
            "copilot-integration-id": "vscode-chat",
            "openai-intent": "conversation-panel",
            "x-github-api-version": "2025-04-01",
            "x-request-id": str(uuid4()),
            "x-vscode-user-agent-library-version": "electron-fetch",
            "x-initiator": "user",
        }
    return {}


def add_copilot_headers(kwargs: dict, model: str) -> dict:
    """Add GitHub Copilot headers if needed."""
    copilot_headers = get_copilot_headers(model)
    if copilot_headers:
        kwargs["extra_headers"] = {**kwargs.get("extra_headers", {}), **copilot_headers}
    return kwargs


def is_copilot_model(model: str | None) -> bool:
    """Check if a model is a GitHub Copilot model."""
    return bool(model and model.startswith("github_copilot/"))


def ensure_copilot_allowed() -> None:
    """Raise if Copilot is requested when disabled or in admin mode."""
    if not is_github_copilot_enabled():
        raise HTTPException(
            status_code=400,
            detail="GitHub Copilot is disabled on this deployment",
        )
    if get_admin_config().admin_mode:
        raise HTTPException(
            status_code=400,
            detail="GitHub Copilot is not available in admin mode",
        )


def prepare_copilot_openai_request(
    kwargs: dict, model: str, api_key: str | None
) -> dict:
    """Transform Copilot requests into OpenAI-compatible calls."""
    if not is_copilot_model(model):
        return kwargs

    ensure_copilot_allowed()

    if not api_key:
        raise HTTPException(
            status_code=401,
            detail=(
                "COPILOT_AUTH_REQUIRED: "
                "Open Settings → GitHub Copilot authentication "
                "to connect your account."
            ),
        )

    kwargs["model"] = model.split("/", 1)[1]
    kwargs["base_url"] = GITHUB_COPILOT_API_BASE
    add_copilot_headers(kwargs, model)

    return kwargs


def get_copilot_auth_headers(access_token: str | None = None) -> dict:
    """Headers for GitHub Copilot device flow + token exchange."""
    headers = {
        "accept": "application/json",
        "editor-version": GITHUB_COPILOT_EDITOR_VERSION,
        "editor-plugin-version": GITHUB_COPILOT_PLUGIN_VERSION,
        "user-agent": GITHUB_COPILOT_USER_AGENT,
        "content-type": "application/json",
    }
    if access_token:
        headers["authorization"] = f"token {access_token}"
    return headers


async def request_copilot_device_code() -> dict[str, Any]:
    """Request a GitHub Copilot device code."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            GITHUB_COPILOT_DEVICE_CODE_URL,
            headers=get_copilot_auth_headers(),
            json={"client_id": GITHUB_COPILOT_CLIENT_ID, "scope": "read:user"},
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("device_code") or not data.get("user_code"):
            raise HTTPException(status_code=400, detail="Invalid device code response")
        return data


async def poll_copilot_access_token(
    device_code: str, interval: int, expires_in: int
) -> str:
    """Poll for Copilot access token after device auth."""
    deadline = time.monotonic() + expires_in
    poll_interval = max(interval, 1)
    async with httpx.AsyncClient(timeout=10.0) as client:
        while time.monotonic() < deadline:
            response = await client.post(
                GITHUB_COPILOT_ACCESS_TOKEN_URL,
                headers=get_copilot_auth_headers(),
                json={
                    "client_id": GITHUB_COPILOT_CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            response.raise_for_status()
            data = response.json()
            if data.get("access_token"):
                return data["access_token"]
            error = data.get("error")
            if error == "authorization_pending":
                await asyncio.sleep(poll_interval)
                continue
            if error == "slow_down":
                poll_interval += 5
                await asyncio.sleep(poll_interval)
                continue
            raise HTTPException(status_code=400, detail=f"Copilot auth failed: {error}")
    raise HTTPException(
        status_code=400, detail="Timed out waiting for Copilot authentication"
    )


async def fetch_copilot_api_key(access_token: str) -> dict[str, Any]:
    """Exchange GitHub access token for Copilot API key."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            GITHUB_COPILOT_API_KEY_URL,
            headers=get_copilot_auth_headers(access_token),
        )
        response.raise_for_status()
        data = response.json()
        token = data.get("token")
        if not token:
            raise HTTPException(
                status_code=400, detail="Copilot token response missing API key"
            )
        return data


OLLAMA_BASE_URL = "http://localhost:11434"


async def fetch_ollama_models() -> list[dict]:
    """Fetch available models from local Ollama instance."""
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get(f"{OLLAMA_BASE_URL}/api/tags")
            if response.status_code == 200:
                data = response.json()
                models = []
                for model in data.get("models", []):
                    name = model.get("name", "")
                    # Clean up model name for display (remove :latest suffix)
                    display_name = name.replace(":latest", "")
                    models.append(
                        {
                            "id": f"ollama_chat/{name}",
                            "name": display_name,
                            "provider": "Ollama",
                            "context_window": 128000,  # Default, varies by model
                        }
                    )
                return models
    except (httpx.RequestError, httpx.TimeoutException):
        # Ollama not running or not accessible
        pass
    return []


# Provider-specific model fetching functions
PROVIDER_ENDPOINTS = {
    "openai": "https://api.openai.com/v1/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "github": "https://models.inference.ai.azure.com/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
}

# Maps the lowercase provider key (from request.provider) to the display name
# used in MODEL_REGISTRY entries. ``str.capitalize()`` mishandles multi-case
# names ("openai" -> "Openai" != "OpenAI"), so we look up explicitly and only
# fall back to capitalize() for unknown providers.
PROVIDER_REGISTRY_NAME = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "groq": "Groq",
    "github": "GitHub",
    "github_copilot": "GitHub Copilot",
    "openrouter": "OpenRouter",
    "ollama": "Ollama",
}

# Context windows for known models (used as fallback)
KNOWN_CONTEXT_WINDOWS = {
    # More-specific patterns first (dict iteration order preserved in Python 3.7+)
    "gpt-oss": 131072,
    "gpt-6": 1050000,
    "gpt-5": 1050000,
    "gpt-4o": 128000,
    "gpt-4o-mini": 128000,
    "gpt-4-turbo": 128000,
    "gpt-4": 8192,
    "gpt-3.5-turbo": 16385,
    "claude-fable-5": 1000000,
    "claude-opus-5": 1000000,
    "claude-sonnet-5": 1000000,
    "claude-haiku-5": 1000000,
    "claude-opus-4-8": 1000000,
    "claude-opus-4-7": 1000000,
    "claude-opus-4-6": 1000000,
    "claude-sonnet-4-6": 1000000,
    "claude-3": 200000,
    "claude-3.5": 200000,
    "claude-sonnet-4": 200000,
    "claude-opus-4": 200000,
    "gemini-4": 1048576,
    "gemini-3": 1048576,
    "gemini-2.5": 1048576,
    "gemini-2.0": 1048576,
    "gemini-2": 1048576,
    "gemini-1.5": 2000000,
    "llama": 128000,
    "mixtral": 32768,
}


# Floor for max_tokens on short helper calls (titles, summaries, query refinement)
# when the model reasons. Thinking tokens count against max_tokens, so newer
# models that think by default (Claude 5.5, GPT-6, Gemini 4) can spend a small
# budget entirely on reasoning and return no text at all.
HELPER_REASONING_MIN_MAX_TOKENS = 2048


def _model_supports_reasoning(model_id: str) -> bool:
    """Best-effort check for whether a model reasons (registry, then LiteLLM)."""
    for entry in MODEL_REGISTRY:
        if entry["id"] == model_id:
            return bool(entry.get("supports_reasoning"))
    try:
        return bool(litellm.supports_reasoning(model=model_id))
    except Exception:
        return False


def apply_helper_reasoning_limits(kwargs: dict) -> dict:
    """Keep short helper calls from returning empty text on reasoning models.

    For reasoning models, request low effort and raise max_tokens to a floor
    that leaves room for both thinking and the answer. Non-reasoning models
    are left unchanged. Mutates and returns kwargs.
    """
    if not _model_supports_reasoning(kwargs.get("model", "")):
        return kwargs
    kwargs.setdefault("reasoning_effort", "low")
    if kwargs.get("max_tokens") is not None:
        kwargs["max_tokens"] = max(
            kwargs["max_tokens"], HELPER_REASONING_MIN_MAX_TOKENS
        )
    return kwargs


def get_context_window(model_id: str) -> int:
    """Estimate context window for a model based on known patterns."""
    model_lower = model_id.lower()
    for pattern, ctx in KNOWN_CONTEXT_WINDOWS.items():
        if pattern in model_lower:
            return ctx
    return 128000  # Default


def is_chat_model(model_id: str) -> bool:
    """Filter for models that support chat completions."""
    model_lower = model_id.lower()
    # Include chat-capable models
    chat_patterns = [
        "gpt-3.5",
        "gpt-4",
        "gpt-5",
        "gpt-oss",
        "chatgpt",
        "claude",
        "gemini",
        "llama",
        "mixtral",
        "deepseek",
        "qwen",
        "compound",  # Groq compound models
    ]
    # Exclude non-chat models
    exclude_patterns = [
        "whisper",
        "tts",
        "dall-e",
        "embedding",
        "moderation",
        "guard",  # Safety/guard models
        "safeguard",
        "realtime",  # Realtime API models
        "audio",  # Audio models
        "turbo-instruct",  # Legacy instruct models (not chat)
        "image",  # Image generation models
    ]

    if any(exc in model_lower for exc in exclude_patterns):
        return False
    return any(pat in model_lower for pat in chat_patterns)


async def fetch_openai_models(api_key: str) -> list[dict]:
    """Fetch available models from OpenAI."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                PROVIDER_ENDPOINTS["openai"],
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if response.status_code == 200:
                data = response.json()
                models = []
                for m in data.get("data", []):
                    model_id = m.get("id", "")
                    if is_chat_model(model_id):
                        models.append(
                            {
                                "id": f"openai/{model_id}",
                                "name": model_id,
                                "provider": "OpenAI",
                                "context_window": get_context_window(model_id),
                            }
                        )
                return models
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to fetch OpenAI models: {e}")
    return []


async def fetch_groq_models(api_key: str) -> list[dict]:
    """Fetch available models from Groq."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                PROVIDER_ENDPOINTS["groq"],
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if response.status_code == 200:
                data = response.json()
                models = []
                for m in data.get("data", []):
                    model_id = m.get("id", "")
                    # Filter out non-chat models (TTS, whisper, guard, etc.)
                    if not is_chat_model(model_id):
                        continue
                    models.append(
                        {
                            "id": f"groq/{model_id}",
                            "name": model_id,
                            "provider": "Groq",
                            "context_window": m.get(
                                "context_window", get_context_window(model_id)
                            ),
                        }
                    )
                return models
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to fetch Groq models: {e}")
    return []


async def fetch_github_models(api_key: str) -> list[dict]:
    """Fetch available models from GitHub Models."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                PROVIDER_ENDPOINTS["github"],
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if response.status_code == 200:
                data = response.json()
                models = []
                for m in data if isinstance(data, list) else data.get("data", []):
                    model_id = m.get("id", "") or m.get("name", "")
                    if model_id:
                        models.append(
                            {
                                "id": f"github/{model_id}",
                                "name": model_id,
                                "provider": "GitHub",
                                "context_window": get_context_window(model_id),
                            }
                        )
                return models
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to fetch GitHub models: {e}")
    return []


async def fetch_openrouter_models(api_key: str) -> list[dict]:
    """Fetch available models from OpenRouter.

    OpenRouter aggregates many upstream providers (OpenAI, Anthropic, Google,
    Meta, Mistral, etc.) behind a single OpenAI-compatible API. Upstream model
    IDs already include their provider (e.g., "openai/gpt-4o"); we prefix with
    "openrouter/" so LiteLLM routes the call through OpenRouter's endpoint.

    The model-list endpoint is public, but we send the API key when available
    for higher rate limits. Only text-output chat models are returned; image,
    audio, and embedding-only models are filtered out.
    """
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            response = await client.get(
                PROVIDER_ENDPOINTS["openrouter"],
                headers=headers,
            )
            if response.status_code == 200:
                data = response.json()
                models = []
                for m in data.get("data", []):
                    upstream_id = m.get("id", "")
                    if not upstream_id:
                        continue

                    # Filter to text-output chat models using OpenRouter's
                    # architecture metadata, falling back to the modality string.
                    architecture = m.get("architecture", {}) or {}
                    output_modalities = architecture.get("output_modalities") or []
                    modality = (m.get("modality", "") or "").lower()
                    if output_modalities:
                        if "text" not in output_modalities:
                            continue
                    elif (
                        modality and "->text" not in modality and "text" not in modality
                    ):
                        continue

                    litellm_id = f"openrouter/{upstream_id}"
                    context_window = m.get("context_length") or get_context_window(
                        upstream_id
                    )
                    input_modalities = architecture.get("input_modalities") or []
                    supports_vision = "image" in input_modalities or "image" in modality
                    models.append(
                        {
                            "id": litellm_id,
                            "name": m.get("name", upstream_id),
                            "provider": "OpenRouter",
                            "context_window": context_window,
                            "supports_vision": supports_vision,
                        }
                    )
                return models
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to fetch OpenRouter models: {e}")
    return []


async def fetch_github_copilot_models() -> list[dict]:
    """Fetch available models from LiteLLM's GitHub Copilot registry."""
    models = []
    for model_id in sorted(litellm.github_copilot_models):
        if not is_chat_model(model_id):
            continue
        name = model_id.split("/", 1)[1] if "/" in model_id else model_id
        models.append(
            {
                "id": model_id,
                "name": name,
                "provider": "GitHub Copilot",
                "context_window": get_context_window(name),
            }
        )
    return models


async def fetch_google_models(api_key: str) -> list[dict]:
    """Fetch available models from Google AI."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"https://generativelanguage.googleapis.com/v1/models?key={api_key}",
            )
            if response.status_code == 200:
                data = response.json()
                models = []
                for m in data.get("models", []):
                    # Model name format: "models/gemini-1.5-pro"
                    full_name = m.get("name", "")
                    model_id = full_name.replace("models/", "")
                    display_name = m.get("displayName", model_id)
                    # Only include generative models
                    if "generateContent" in m.get("supportedGenerationMethods", []):
                        models.append(
                            {
                                "id": f"gemini/{model_id}",
                                "name": display_name,
                                "provider": "Google",
                                "context_window": m.get("inputTokenLimit", 1000000),
                            }
                        )
                return models
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to fetch Google models: {e}")
    return []


# Anthropic doesn't have a models list API, so we use a static list
ANTHROPIC_MODELS = [
    {
        "id": "anthropic/claude-fable-5-2",
        "name": "Claude Fable 5.2",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-fable-5-1",
        "name": "Claude Fable 5.1",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-fable-5",
        "name": "Claude Fable 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-5",
        "name": "Claude Opus 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-8",
        "name": "Claude Opus 4.8",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-7",
        "name": "Claude Opus 4.7",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-6",
        "name": "Claude Opus 4.6",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-5",
        "name": "Claude Sonnet 5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-haiku-5-5",
        "name": "Claude Haiku 5.5",
        "provider": "Anthropic",
        "context_window": 1000000,
        "supports_reasoning": True,
        "supports_xhigh_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-haiku-4-5",
        "name": "Claude Haiku 4.5",
        "provider": "Anthropic",
        "context_window": 200000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    {
        "id": "anthropic/claude-opus-4-5",
        "name": "Claude Opus 4.5 (deprecated)",
        "provider": "Anthropic",
        "context_window": 200000,
        "supports_reasoning": True,
        "supports_vision": True,
    },
]


async def fetch_anthropic_models(api_key: str) -> list[dict]:
    """Return static Anthropic models (no list API available)."""
    # Verify the API key is valid by checking format
    if api_key and api_key.startswith("sk-ant-"):
        return ANTHROPIC_MODELS
    return []


def _enrich_model_capabilities(model: dict, registry_by_id: dict) -> None:
    """Fill in capability flags for a dynamically-fetched model.

    Priority: registry entry > LiteLLM model_cost > False.
    Mutates model in place; only sets keys that are missing.
    """
    reg = registry_by_id.get(model["id"])
    if reg:
        model.setdefault("supports_reasoning", reg.get("supports_reasoning", False))
        model.setdefault(
            "supports_xhigh_reasoning", reg.get("supports_xhigh_reasoning", False)
        )
        model.setdefault("supports_vision", reg.get("supports_vision", False))
        return

    # Fall back to LiteLLM's model_cost table (bare model name without provider prefix)
    bare_name = model["id"].split("/", 1)[-1]
    litellm_info = litellm.model_cost.get(bare_name, {})
    model.setdefault("supports_reasoning", bool(litellm_info.get("supports_reasoning")))
    model.setdefault(
        "supports_xhigh_reasoning",
        bool(litellm_info.get("supports_xhigh_reasoning_effort")),
    )
    model.setdefault("supports_vision", bool(litellm_info.get("supports_vision")))


# --- Routes ---


@app.get("/", response_class=HTMLResponse)
async def root():
    """Serve the main application."""
    index_path = STATIC_DIR / "index.html"
    html = index_path.read_text()

    # Inject plugin script tags if plugins are configured
    config = get_admin_config()
    if config.plugins:
        plugin_scripts = []
        for plugin in config.plugins:
            # Only inject JS plugins (Python plugins are loaded on backend)
            if plugin.js_path:
                plugin_url = f"/api/plugins/{plugin.js_path.name}"
                plugin_scripts.append(
                    f'        <script type="module" src="{plugin_url}"></script>'
                )

        # Inject before the closing </body> tag
        if plugin_scripts:
            plugin_html = "\n".join(plugin_scripts)
            html = html.replace(
                "</body>",
                f"\n        <!-- Custom plugins -->\n{plugin_html}\n    </body>",
            )

    # Inject live reload script in dev mode
    if DEV_MODE:
        live_reload_script = """
        <!-- Dev mode live reload -->
        <script>
        (function() {
            let lastStartTime = null;
            const POLL_INTERVAL = 1000;

            async function checkReload() {
                try {
                    const res = await fetch('/dev/reload');
                    const data = await res.json();
                    if (lastStartTime === null) {
                        lastStartTime = data.startTime;
                        console.log(
                            '[LiveReload] Connected, server start time:',
                            lastStartTime);
                    } else if (data.startTime !== lastStartTime) {
                        console.log('[LiveReload] Server restarted, reloading...');
                        location.reload();
                    }
                } catch (e) {
                    // Server probably restarting, will retry
                }
            }

            setInterval(checkReload, POLL_INTERVAL);
            checkReload();
            console.log('[LiveReload] Dev mode active - watching for changes');
        })();
        </script>
"""
        html = html.replace("</body>", f"{live_reload_script}    </body>")

    return HTMLResponse(content=html)


@app.get("/api/config")
async def get_config():
    """Get application configuration for the frontend.

    Returns admin mode status and available models.
    In admin mode, returns admin-configured models (without secrets).
    In normal mode, returns empty models (frontend will fetch from providers).
    """
    config = get_admin_config()
    return {
        "adminMode": config.admin_mode,
        "models": config.get_frontend_models() if config.admin_mode else [],
    }


@app.get("/api/plugins")
async def list_plugins():
    """List available plugin files.

    Returns plugin information for JavaScript plugins configured in config.yaml.
    Python-only plugins are not listed (they're backend-only).
    """
    config = get_admin_config()
    if not config.plugins:
        return {"plugins": []}

    plugins_info = []
    for plugin in config.plugins:
        # Only list JS plugins (Python plugins are backend-only)
        if plugin.js_path:
            plugins_info.append(
                {
                    "name": plugin.js_path.name,
                    "url": f"/api/plugins/{plugin.js_path.name}",
                    "id": plugin.plugin_id,
                }
            )

    return {"plugins": plugins_info}


@app.get("/api/plugins/{plugin_name}")
async def serve_plugin(plugin_name: str):
    """Serve a plugin JavaScript file.

    Args:
        plugin_name: Name of the plugin file (e.g., "my-poll-node.js")

    Returns:
        The plugin file contents as JavaScript

    Raises:
        HTTPException: If plugin not found
    """
    config = get_admin_config()

    if not config.plugins:
        raise HTTPException(status_code=404, detail="Plugins not configured")

    # Find the plugin by JS filename
    plugin = None
    for p in config.plugins:
        if p.js_path and p.js_path.name == plugin_name:
            plugin = p
            break

    if plugin is None or not plugin.js_path:
        raise HTTPException(status_code=404, detail=f"Plugin '{plugin_name}' not found")

    try:
        content = plugin.js_path.read_text()
        return HTMLResponse(content=content, media_type="application/javascript")
    except Exception as e:
        logger.error(f"Error serving plugin {plugin_name}: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to load plugin: {str(e)}"
        ) from e


# --- Credential Injection for Admin Mode ---


# TypeVar for any request with model, api_key, and base_url fields
T = TypeVar("T")


def inject_admin_credentials(request: T) -> T:
    """Inject admin credentials into a request if admin mode is enabled.

    Works with any request object that has `model`, `api_key`, and optionally
    `base_url` attributes (e.g., ChatRequest, SummarizeRequest, etc.).

    In normal mode (admin mode disabled), this is a no-op.

    Args:
        request: Any request object with model/api_key/base_url fields

    Returns:
        The same request object, with credentials injected if in admin mode

    Raises:
        HTTPException: If admin mode is enabled but the requested model
            is not configured or the API key env var is not set.
    """
    config = get_admin_config()

    if not config.admin_mode:
        return request

    model_id = getattr(request, "model", None)
    if model_id is None:
        return request

    if is_copilot_model(model_id):
        raise HTTPException(
            status_code=400,
            detail="GitHub Copilot is not available in admin mode",
        )

    api_key, base_url = config.resolve_credentials(model_id)

    if api_key is None:
        raise HTTPException(
            status_code=400,
            detail=f"Model '{model_id}' not available in admin mode",
        )

    # Inject credentials into the request
    request.api_key = api_key
    if base_url and hasattr(request, "base_url"):
        request.base_url = base_url

    return request


def inject_admin_credentials_committee(request: CommitteeRequest) -> CommitteeRequest:
    """Inject admin credentials into a CommitteeRequest if admin mode is enabled.

    CommitteeRequest is special because it has multiple models (committee members
    plus chairman) and uses api_keys dict instead of a single api_key field.

    In admin mode, we populate the api_keys dict with credentials for all models
    used in the request.

    Args:
        request: CommitteeRequest with models, chairman_model, and api_keys fields

    Returns:
        The same request object, with api_keys populated if in admin mode

    Raises:
        HTTPException: If admin mode is enabled but a requested model
            is not configured or the API key env var is not set.
    """
    config = get_admin_config()

    if not config.admin_mode:
        return request

    # Collect all models that need credentials
    all_models = list(request.models) + [request.chairman_model]

    if any(is_copilot_model(model_id) for model_id in all_models):
        raise HTTPException(
            status_code=400,
            detail="GitHub Copilot is not available in admin mode",
        )

    # Build api_keys dict from admin config
    admin_api_keys: dict[str, str] = {}
    for model_id in all_models:
        api_key, base_url = config.resolve_credentials(model_id)

        if api_key is None:
            raise HTTPException(
                status_code=400,
                detail=f"Model '{model_id}' not available in admin mode",
            )

        # Extract provider from model_id (e.g., "openai/gpt-4o" -> "openai")
        provider = extract_provider(model_id)
        admin_api_keys[provider] = api_key

        # If base_url is configured, set it on the request
        # (all models in a committee share the same base_url)
        if base_url and request.base_url is None:
            request.base_url = base_url

    # Replace the api_keys dict with admin-provided credentials
    request.api_keys = admin_api_keys

    return request


@app.get("/api/models")
async def list_models() -> list[ModelInfo]:
    """List available models, including dynamically fetched Ollama models."""
    # Start with static registry models
    models = [_to_model_info(m) for m in MODEL_REGISTRY]

    # Fetch Ollama models dynamically
    ollama_models = await fetch_ollama_models()
    models.extend([_to_model_info(m) for m in ollama_models])

    return models


@app.get("/api/tools")
async def list_tools() -> list[dict]:
    """List available LLM tools.

    Returns a list of tools that can be used with the chat endpoint
    when enable_tools is True.
    """
    return ToolRegistry.list_tools_info()


@app.get("/api/mcp/status")
async def mcp_status() -> list[dict]:
    """Report connection status for configured MCP servers.

    Never includes secrets (command/args/env/headers/url) — just enough
    to show whether each server is connected and how many tools it exposed.
    """
    manager = get_mcp_manager()
    return manager.get_status() if manager else []


@app.post("/api/provider-models")
async def get_provider_models(request: ProviderModelsRequest) -> list[ModelInfo]:
    """Fetch available models from a specific provider using the provided API key."""
    provider = request.provider.lower()
    api_key = request.api_key

    if provider == "github_copilot":
        ensure_copilot_allowed()
    elif not api_key:
        raise HTTPException(status_code=400, detail="API key is required")

    models: list[dict] = []

    if provider == "openai":
        models = await fetch_openai_models(api_key)
    elif provider == "anthropic":
        models = await fetch_anthropic_models(api_key)
    elif provider == "google":
        models = await fetch_google_models(api_key)
    elif provider == "groq":
        models = await fetch_groq_models(api_key)
    elif provider == "github":
        models = await fetch_github_models(api_key)
    elif provider == "github_copilot":
        models = await fetch_github_copilot_models()
    elif provider == "openrouter":
        models = await fetch_openrouter_models(api_key)
    else:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {provider}")

    # Enrich dynamically-fetched models with capability flags from registry / LiteLLM.
    registry_by_id = {m["id"]: m for m in MODEL_REGISTRY}
    for model in models:
        _enrich_model_capabilities(model, registry_by_id)

    # Merge in static registry models for this provider that the live API didn't return.
    # This ensures preview/new models always appear even if the provider API omits them.
    existing_ids = {m["id"] for m in models}
    registry_provider = PROVIDER_REGISTRY_NAME.get(
        provider, provider.capitalize()
    )  # "google" -> "Google", "openrouter" -> "OpenRouter"
    for reg_model in MODEL_REGISTRY:
        if (
            reg_model["provider"] == registry_provider
            and reg_model["id"] not in existing_ids
        ):
            models.insert(0, reg_model)

    return [_to_model_info(m) for m in models]


@app.post("/api/chat")
async def chat(request: ChatRequest, http_request: Request):
    """
    Stream a chat completion response.

    The frontend sends the full conversation context (resolved from the DAG).
    We proxy to LiteLLM and stream the response back via SSE.

    When enable_tools is True, this implements an agentic loop:
    1. Send messages + tools to LLM
    2. If LLM returns tool_calls, execute them and append results
    3. Repeat until LLM returns content without tool_calls or max iterations reached
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    # Build kwargs for litellm
    kwargs = {
        "model": request.model,
        "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        "stream": True,
    }

    # Only send temperature when the user explicitly set one; otherwise let the
    # provider apply its own default (e.g. OpenAI/Anthropic/Google default to 1.0).
    if request.temperature is not None:
        kwargs["temperature"] = request.temperature

    if request.max_tokens:
        kwargs["max_tokens"] = request.max_tokens

    # Add reasoning_effort if provided (maps to provider-specific thinking params)
    if request.reasoning_effort and request.reasoning_effort != "none":
        kwargs["reasoning_effort"] = request.reasoning_effort

    # Add API key if provided
    if request.api_key:
        kwargs["api_key"] = request.api_key

    # Add base URL if provided (for custom LLM proxies)
    if request.base_url:
        kwargs["base_url"] = request.base_url

    kwargs = prepare_copilot_openai_request(kwargs, request.model, request.api_key)

    # Add tools if enabled
    tools_enabled = request.enable_tools
    openai_tools = []
    if tools_enabled:
        openai_tools = ToolRegistry.get_openai_tools(request.tools)
        if openai_tools:
            kwargs["tools"] = openai_tools
            kwargs["tool_choice"] = "auto"

    # LangSmith metadata — attached to every litellm call in this request.
    # Each agentic-loop iteration becomes a separate trace tagged with the
    # same chat_id/node_id, so they're trivially groupable in the LangSmith UI.
    kwargs["metadata"] = _trace_metadata("chat", request)

    async def generate():
        """Generate SSE events from the LLM stream with optional tool calling loop."""
        try:
            # Copy messages for the agentic loop (we may add tool results)
            messages = kwargs["messages"].copy()
            iteration = 0
            max_iterations = request.max_tool_iterations

            while True:
                iteration += 1
                if iteration > max_iterations:
                    yield {
                        "event": "error",
                        "data": f"Max tool iterations ({max_iterations}) reached",
                    }
                    break

                # Update messages in kwargs (with per-iteration metadata)
                loop_kwargs = {
                    **kwargs,
                    "messages": messages,
                    "metadata": {**kwargs["metadata"], "iteration": iteration},
                }

                response = await litellm.acompletion(**loop_kwargs)

                # Collect the streamed response
                content_parts = []
                tool_calls_data: dict[int, dict] = {}  # index -> {id, name, arguments}
                finish_reason = None

                async for chunk in response:
                    # Check for thinking/reasoning content (extended thinking)
                    if chunk.choices and hasattr(
                        chunk.choices[0].delta, "reasoning_content"
                    ):
                        reasoning = chunk.choices[0].delta.reasoning_content
                        if reasoning:
                            yield {"event": "thinking", "data": reasoning}

                    # Regular content
                    if chunk.choices and chunk.choices[0].delta.content:
                        content = chunk.choices[0].delta.content
                        content_parts.append(content)
                        yield {"event": "message", "data": content}

                    # Tool calls (streamed incrementally)
                    if (
                        tools_enabled
                        and chunk.choices
                        and hasattr(chunk.choices[0].delta, "tool_calls")
                        and chunk.choices[0].delta.tool_calls
                    ):
                        for tc in chunk.choices[0].delta.tool_calls:
                            idx = tc.index if hasattr(tc, "index") else 0
                            if idx not in tool_calls_data:
                                tool_calls_data[idx] = {
                                    "id": "",
                                    "name": "",
                                    "arguments": "",
                                }
                            if tc.id:
                                tool_calls_data[idx]["id"] = tc.id
                            if tc.function and tc.function.name:
                                tool_calls_data[idx]["name"] = tc.function.name
                            if tc.function and tc.function.arguments:
                                tool_calls_data[idx]["arguments"] += (
                                    tc.function.arguments
                                )

                    # Track finish reason
                    if chunk.choices and chunk.choices[0].finish_reason:
                        finish_reason = chunk.choices[0].finish_reason

                # Check if we have tool calls to execute
                if tools_enabled and tool_calls_data and finish_reason == "tool_calls":
                    # Build assistant message with tool_calls
                    full_content = "".join(content_parts)
                    assistant_message = {
                        "role": "assistant",
                        "content": full_content if full_content else None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": tc["arguments"],
                                },
                            }
                            for tc in tool_calls_data.values()
                        ],
                    }
                    messages.append(assistant_message)

                    # Execute each tool call
                    for tc in tool_calls_data.values():
                        tool_id = tc["id"]
                        tool_name = tc["name"]
                        try:
                            arguments = (
                                json.loads(tc["arguments"]) if tc["arguments"] else {}
                            )
                        except json.JSONDecodeError:
                            arguments = {}

                        # Emit tool_call event
                        yield {
                            "event": "tool_call",
                            "data": json.dumps(
                                {
                                    "id": tool_id,
                                    "name": tool_name,
                                    "arguments": arguments,
                                }
                            ),
                        }

                        # Execute the tool
                        try:
                            result = await ToolRegistry.execute_tool(
                                tool_name, arguments
                            )
                        except Exception as e:
                            logger.error(f"Tool execution error ({tool_name}): {e}")
                            result = {"error": str(e)}

                        # Emit tool_result event
                        yield {
                            "event": "tool_result",
                            "data": json.dumps(
                                {
                                    "id": tool_id,
                                    "name": tool_name,
                                    "result": result,
                                }
                            ),
                        }

                        # Add tool result to messages
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_id,
                                "content": json.dumps(result),
                            }
                        )

                    # Continue the loop to get the next response
                    continue
                else:
                    # No tool calls or tools not enabled - we're done
                    yield {"event": "done", "data": ""}
                    break

        except litellm.AuthenticationError as e:
            error_msg = str(e)
            # Check for GitHub Copilot auth issues
            if (
                "github_copilot" in request.model.lower()
                or "copilot" in error_msg.lower()
            ):
                yield {
                    "event": "error",
                    "data": (
                        "COPILOT_AUTH_REQUIRED: "
                        "Open Settings → GitHub Copilot authentication "
                        "to connect your account. "
                        f"Original error: {error_msg}"
                    ),
                }
            else:
                yield {"event": "error", "data": f"Authentication failed: {error_msg}"}

        except litellm.RateLimitError as e:
            yield {"event": "error", "data": f"Rate limit exceeded: {e}"}
        except litellm.APIError as e:
            yield {"event": "error", "data": f"API error: {e}"}
        except Exception as e:
            error_msg = str(e)
            # Also check for Copilot auth in general exceptions
            if request.model.startswith("github_copilot/") and (
                "auth" in error_msg.lower()
                or "device" in error_msg.lower()
                or "token" in error_msg.lower()
            ):
                yield {
                    "event": "error",
                    "data": (
                        "COPILOT_AUTH_REQUIRED: "
                        "Open Settings → GitHub Copilot authentication "
                        "to connect your account. "
                        f"Error: {error_msg}"
                    ),
                }
            else:
                yield {"event": "error", "data": f"Error: {error_msg}"}

    return EventSourceResponse(generate())


@app.post("/api/summarize")
async def summarize(request: SummarizeRequest):
    """
    Generate a summary of a conversation branch.

    Used for creating summary nodes that condense long branches.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    # Build the summarization prompt
    conversation = "\n".join([f"{m.role}: {m.content}" for m in request.messages])

    summary_prompt = f"""Please provide a concise summary of the following conversation.
Focus on the key points, decisions, and insights discussed.

Conversation:
{conversation}

Summary:"""

    kwargs = {
        "model": request.model,
        "messages": [{"role": "user", "content": summary_prompt}],
        "temperature": 0.3,  # Lower temperature for more consistent summaries
        "max_tokens": 500,
        "metadata": _trace_metadata("summarize", request),
    }
    apply_helper_reasoning_limits(kwargs)

    if request.api_key:
        kwargs["api_key"] = request.api_key

    if request.base_url:
        kwargs["base_url"] = request.base_url

    kwargs = prepare_copilot_openai_request(kwargs, request.model, request.api_key)

    try:
        response = await litellm.acompletion(**kwargs)
        summary = response.choices[0].message.content
        return {"summary": summary}
    except Exception as e:
        error_msg = str(e)
        if request.model.startswith("github_copilot/") and (
            "auth" in error_msg.lower() or "token" in error_msg.lower()
        ):
            raise HTTPException(
                status_code=401,
                detail=(
                    "COPILOT_AUTH_REQUIRED: "
                    "Open Settings → GitHub Copilot authentication "
                    "to connect your account."
                ),
            ) from e
        raise HTTPException(status_code=500, detail=error_msg) from e


@app.post("/api/github-copilot/auth/start", response_model=CopilotAuthStartResponse)
async def start_copilot_auth():
    """Start GitHub Copilot device authentication."""
    if not is_github_copilot_enabled():
        raise HTTPException(
            status_code=410,
            detail="GitHub Copilot is disabled on this deployment",
        )
    ensure_copilot_allowed()
    data = await request_copilot_device_code()
    return CopilotAuthStartResponse(
        verification_url=data.get("verification_uri")
        or data.get("verification_url")
        or "https://github.com/login/device",
        user_code=data["user_code"],
        device_code=data["device_code"],
        interval=int(data.get("interval", 5)),
        expires_in=int(data.get("expires_in", 900)),
    )


@app.post("/api/github-copilot/auth/complete", response_model=CopilotAuthResponse)
async def complete_copilot_auth(request: CopilotAuthCompleteRequest):
    """Complete GitHub Copilot device authentication."""
    if not is_github_copilot_enabled():
        raise HTTPException(
            status_code=410,
            detail="GitHub Copilot is disabled on this deployment",
        )
    ensure_copilot_allowed()
    access_token = await poll_copilot_access_token(
        request.device_code, request.interval, request.expires_in
    )
    api_key_info = await fetch_copilot_api_key(access_token)
    expires_at = api_key_info.get("expires_at") or int(time.time()) + 3600
    return CopilotAuthResponse(
        access_token=access_token,
        api_key=api_key_info["token"],
        expires_at=int(expires_at),
    )


@app.post("/api/github-copilot/auth/refresh", response_model=CopilotAuthResponse)
async def refresh_copilot_auth(request: CopilotAuthRefreshRequest):
    """Refresh GitHub Copilot API key using stored access token."""
    if not is_github_copilot_enabled():
        raise HTTPException(
            status_code=410,
            detail="GitHub Copilot is disabled on this deployment",
        )
    ensure_copilot_allowed()
    api_key_info = await fetch_copilot_api_key(request.access_token)
    expires_at = api_key_info.get("expires_at") or int(time.time()) + 3600
    return CopilotAuthResponse(
        access_token=request.access_token,
        api_key=api_key_info["token"],
        expires_at=int(expires_at),
    )


@app.get("/api/token-count")
async def estimate_tokens(text: str, model: str = "openai/gpt-4o"):
    """
    Estimate token count for a piece of text.

    Used for context budget visualization.
    """
    try:
        # LiteLLM has a token counting utility
        count = litellm.token_counter(model=model, text=text)
        return {"tokens": count, "model": model}
    except Exception:
        # Fallback: rough estimate (4 chars per token)
        return {"tokens": len(text) // 4, "model": model, "estimated": True}


@app.get("/api/config/flags")
async def get_config_flags() -> dict:
    """
    Get feature flags for the frontend.

    This allows the backend to control which features are available
    without requiring code changes or frontend deployments.
    """
    return {
        "githubCopilotEnabled": is_github_copilot_enabled(),
    }


class RefineQueryRequest(BaseModel):
    """Request body for refining a user query with context."""

    user_query: str  # What the user typed (e.g., "how does this work?")
    context: str  # The context from selected text or parent nodes
    command_type: str = "search"  # "search", "research", or "factcheck"
    model: str = "openai/gpt-6-luna"
    api_key: str | None = None
    base_url: str | None = None
    node_id: str | None = None
    chat_id: str | None = None


class RefinedQueryOutput(BaseModel):
    """Structured output for refined query - used with LLM structured generation."""

    refined_query: str = Field(
        ...,
        description=(
            "The refined, context-aware query or instructions. "
            "Resolve all pronouns and vague references using the provided context. "
            "Make it specific, actionable, and include key technical terms. "
            "For search queries: keep concise (under 15 words). "
            "For research: 1-2 complete sentences with clear scope. "
            "For factcheck: a clear declarative statement."
        ),
    )


@app.post("/api/refine-query")
async def refine_query(request: RefineQueryRequest):
    """
    Use an LLM to refine a user query using surrounding context.

    This resolves pronouns and vague references like "how does this work?"
    into specific queries based on the surrounding context.
    Works for search queries, research instructions, and factcheck claims.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    logger.info(
        f"Refine query: user_query='{request.user_query}', "
        f"command_type={request.command_type}, "
        f"context_length={len(request.context)}"
    )

    # Different prompts for search vs research vs factcheck
    if request.command_type == "factcheck":
        system_prompt = """You are a fact-checking assistant. Given a user's query and context, extract or clarify the factual claim(s) to be verified.

Rules:
- Resolve any pronouns or vague references (like "this", "it", "that") using the context
- Make the claim specific and verifiable
- Include key facts, names, numbers, or dates from the context
- Keep it as a clear declarative statement
- If the context is a list of claims (numbered or bulleted), return the full list of claims as a single string, one per line

Examples:
- User: "is this true?" Context: "The Eiffel Tower was built in 1889..." → "The Eiffel Tower was built in 1889"
- User: "verify this claim" Context: "Python is the most popular programming language..." → "Python is the most popular programming language"
- User: "fact check" Context: "Einstein failed math as a student..." → "Albert Einstein failed math as a student"
- User: "verify these" Context: "1. Claim one\n2. Claim two" → "Claim one\nClaim two" """  # noqa: E501
    elif request.command_type == "research":
        system_prompt = """You are a research instructions optimizer. Given a user's research request and the context it refers to, generate clear, specific research instructions.

Rules:
- Resolve any pronouns or vague references (like "this", "it", "that") using the context
- Make the instructions specific and actionable
- Include key technical terms from the context
- Keep it concise but complete (1-2 sentences)

Examples:
- User: "research more about this" Context: "Toffoli Gate (CCNOT)..." → "Research the Toffoli gate (CCNOT) in quantum computing, including its applications, implementation, and relationship to reversible computing"
- User: "find alternatives" Context: "gradient descent optimization..." → "Research alternative optimization algorithms to gradient descent, comparing their convergence properties and use cases"
- User: "explain how this works" Context: "transformer attention mechanism..." → "Research how the transformer attention mechanism works, including self-attention, multi-head attention, and their computational complexity" """  # noqa: E501
    else:
        system_prompt = """You are a search query optimizer. Given a user's question and the context it refers to, generate an effective web search query.

Rules:
- Resolve any pronouns or vague references (like "this", "it", "that") using the context
- Make the query specific and searchable
- Include key technical terms from the context
- Keep it concise (under 15 words typically)

Examples:
- User: "how does this work?" Context: "Toffoli Gate (CCNOT)..." → "how Toffoli gate CCNOT quantum computing works"
- User: "explain this better" Context: "gradient descent optimization..." → "gradient descent optimization algorithm explained"
- User: "what are alternatives?" Context: "React framework..." → "React framework alternatives comparison" """  # noqa: E501

    try:
        # Check if model supports structured outputs
        # LiteLLM's supports_response_schema checks if model supports
        # response_format
        supports_structured = litellm.supports_response_schema(
            model=request.model, custom_llm_provider=None
        )

        kwargs = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": (
                        f"User query: {request.user_query}\n\n"
                        f"Context:\n{request.context[:2000]}"
                    ),
                },
            ],
            "temperature": 0.3,
            "max_tokens": 150,
            "metadata": _trace_metadata(
                "refine_query", request, command_type=request.command_type
            ),
        }
        apply_helper_reasoning_limits(kwargs)

        # Add API key if provided
        if request.api_key:
            kwargs["api_key"] = request.api_key
        if request.base_url:
            kwargs["base_url"] = request.base_url

        # Use structured generation if supported
        if supports_structured:
            logger.info(f"Using structured generation for model {request.model}")
            try:
                kwargs["response_format"] = RefinedQueryOutput
                response = await litellm.acompletion(**kwargs)

                # With structured generation, response is already parsed
                if hasattr(response, "choices") and response.choices:
                    # LiteLLM returns structured object directly in message content
                    content = response.choices[0].message.content
                    if isinstance(content, str):
                        # Parse JSON if returned as string
                        import json

                        parsed = json.loads(content)
                        refined_query = parsed.get("refined_query", "").strip()
                    elif hasattr(content, "refined_query"):
                        # Direct object access
                        refined_query = content.refined_query.strip()
                    else:
                        # Fallback: treat as dict
                        refined_query = content.get("refined_query", "").strip()
                else:
                    logger.warning("Unexpected structured response format")
                    refined_query = request.user_query
            except Exception as structured_error:
                # If structured generation fails, fall back to regular completion
                logger.warning(
                    f"Structured generation failed for {request.model}: "
                    f"{structured_error}. Falling back to regular completion."
                )
                # Remove response_format and retry with regular completion
                kwargs.pop("response_format", None)
                response = await litellm.acompletion(**kwargs)
                refined_query = (response.choices[0].message.content or "").strip()

                # Remove quotes if the LLM wrapped the query in them
                if refined_query.startswith('"') and refined_query.endswith('"'):
                    refined_query = refined_query[1:-1]
        else:
            logger.info(
                f"Model {request.model} doesn't support structured generation, "
                "using regular completion"
            )
            response = await litellm.acompletion(**kwargs)
            refined_query = (response.choices[0].message.content or "").strip()

            # Remove quotes if the LLM wrapped the query in them
            if refined_query.startswith('"') and refined_query.endswith('"'):
                refined_query = refined_query[1:-1]

        # If LLM returned empty, fall back to original query
        if not refined_query:
            logger.warning("LLM returned empty refined query, using original")
            refined_query = request.user_query

        logger.info(f"Refined query: '{refined_query}'")
        return {"original_query": request.user_query, "refined_query": refined_query}

    except Exception as e:
        logger.error(f"Failed to refine query: {e}")
        logger.error(traceback.format_exc())
        # Fall back to the original query if LLM fails
        return {
            "original_query": request.user_query,
            "refined_query": request.user_query,
        }


class ImageGenerationRequest(BaseModel):
    """Request body for AI image generation."""

    prompt: str  # Text description of the desired image
    model: str = "gemini/gemini-3-pro-image-preview"  # Image generation model
    size: str = "1024x1024"  # Image dimensions
    quality: str = "hd"  # "standard" or "hd" (DALL-E 3)
    n: int = 1  # Number of images to generate
    api_key: str | None = None  # User's API key
    base_url: str | None = None  # Optional base URL
    node_id: str | None = None
    chat_id: str | None = None


@app.post("/api/generate-image")
async def generate_image(request: ImageGenerationRequest):
    """
    Generate an image from a text prompt using AI.

    Supports multiple providers:
    - OpenAI: dall-e-3, dall-e-2
    - Google: gemini/gemini-3-pro-image-preview, gemini/imagen-4.0-generate-001
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    # Validate API key exists
    if not request.api_key and not get_admin_config().admin_mode:
        raise HTTPException(
            status_code=400,
            detail="API key required. Please configure in Settings.",
        )

    logger.info(
        f"Image generation request: model={request.model}, "
        f"size={request.size}, quality={request.quality}"
    )

    try:
        # Call litellm.aimage_generation
        response = await litellm.aimage_generation(
            prompt=request.prompt,
            model=request.model,
            size=request.size,
            quality=request.quality,
            n=request.n,
            api_key=request.api_key,
            api_base=request.base_url,
            metadata=_trace_metadata(
                "generate_image", request, size=request.size, quality=request.quality
            ),
        )

        # Log the response for debugging
        logger.debug(f"Image generation response type: {type(response)}")
        logger.debug(f"Image generation response: {response}")
        if hasattr(response, "data"):
            logger.debug(f"Response data length: {len(response.data)}")
            logger.debug(f"Response data: {response.data}")
        else:
            logger.warning(
                f"Response has no 'data' attribute. Attributes: {dir(response)}"
            )

        # Get the generated image
        if not hasattr(response, "data") or not response.data:
            logger.error(f"Empty or missing data in response: {response}")
            raise HTTPException(
                status_code=500,
                detail=f"No image data returned from provider. Response: {response}",
            )
        image_data = response.data[0]

        # Handle URL or base64 response
        if image_data.url:
            # Download image from URL and convert to base64
            logger.info(f"Downloading image from URL: {image_data.url[:50]}...")
            async with httpx.AsyncClient(timeout=60.0) as client:
                img_response = await client.get(image_data.url)
                img_response.raise_for_status()
                image_bytes = img_response.content
                image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        elif image_data.b64_json:
            # Already base64
            image_base64 = image_data.b64_json
        else:
            raise HTTPException(
                status_code=500, detail="No image data returned from provider"
            )

        logger.info("Image generated successfully")

        # Return base64 image
        return {
            "imageData": image_base64,
            "mimeType": "image/png",
            "revised_prompt": getattr(image_data, "revised_prompt", None),
        }

    except litellm.AuthenticationError as e:
        logger.error(f"Authentication error: {e}")
        raise HTTPException(
            status_code=401,
            detail=f"Authentication failed: {str(e)}. Please check your API key.",
        ) from e
    except litellm.RateLimitError as e:
        logger.error(f"Rate limit error: {e}")
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Please try again later.",
        ) from e
    except Exception as e:
        logger.error(f"Image generation error: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/exa/search")
async def exa_search(request: ExaSearchRequest):
    """
    Search the web using Exa's neural search API.

    Returns search results that can be displayed as nodes on the canvas.
    """
    logger.info(
        f"Exa search request: query='{request.query}', "
        f"num_results={request.num_results}"
    )

    try:
        exa = Exa(api_key=request.api_key)

        # Perform search with text content
        logger.info("Calling Exa search_and_contents...")
        results = exa.search_and_contents(
            request.query,
            type=request.search_type,
            num_results=request.num_results,
            text={"max_characters": 1500},
        )
        logger.info(f"Exa returned {len(results.results)} results")

        # Format results
        formatted_results = []
        for i, result in enumerate(results.results):
            logger.debug(
                f"Processing result {i}: title={result.title}, url={result.url}"
            )
            formatted_results.append(
                ExaSearchResult(
                    title=result.title or "Untitled",
                    url=result.url,
                    snippet=result.text[:500] if result.text else "",
                    published_date=result.published_date,
                    author=result.author,
                )
            )

        logger.info(f"Successfully formatted {len(formatted_results)} results")
        return {
            "query": request.query,
            "results": formatted_results,
            "num_results": len(formatted_results),
        }

    except Exception as e:
        logger.error(f"Exa search failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/ddg/search")
async def ddg_search(request: DDGSearchRequest):
    """
    Search the web using DuckDuckGo.

    This is a free fallback for users who don't have an Exa API key.
    Returns search results in the same format as Exa search.
    """
    logger.info(
        f"DDG search request: query='{request.query}', "
        f"max_results={request.max_results}"
    )

    try:
        from ddgs import DDGS

        with DDGS() as ddgs:
            results = list(ddgs.text(request.query, max_results=request.max_results))

        formatted_results = []
        for result in results:
            formatted_results.append(
                DDGSearchResult(
                    title=result.get("title", "Untitled"),
                    url=result.get("href", ""),
                    snippet=result.get("body", ""),
                )
            )

        logger.info(f"DDG returned {len(formatted_results)} results")
        return {
            "query": request.query,
            "results": formatted_results,
            "num_results": len(formatted_results),
            "provider": "duckduckgo",
        }

    except Exception as e:
        logger.error(f"DDG search failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- DDG Deep Research (fallback) prompt templates ---

DDG_RESEARCH_QUERY_GEN_SYSTEM_PROMPT = """You are a web research assistant.
Your job is to turn a user's research instructions (and optional context) into
effective DuckDuckGo search queries.

Output rules (strict):
- Output ONLY valid JSON.
- Output must be a JSON array of strings.
- 3 to 6 queries.
- Each query should be concise (<= 12 words) and specific.
- Avoid quotes around the entire query.
- Avoid duplicate or near-duplicate queries.
"""

DDG_RESEARCH_PAGE_SUMMARY_SYSTEM_PROMPT = """You are a research assistant.
Given a user's research instructions and the content of a web page, write a
tailored summary that directly helps answer the instructions.

Write in markdown. Rules:
- Start with 1-2 sentences of the most relevant takeaway.
- Then add 3-6 bullet points of supporting details (only from the page).
- If the page is irrelevant, say so briefly and suggest what would be relevant.
- Do NOT invent facts not present in the page.
"""

DDG_RESEARCH_ADJACENT_QUERY_SYSTEM_PROMPT = """You are a research assistant.
Given the user's research instructions and what we've learned so far, propose
new DuckDuckGo search queries to explore intellectually adjacent ideas (related
mechanisms, alternatives, critiques, edge cases, or applications).

Output rules (strict):
- Output ONLY valid JSON.
- Output must be a JSON array of strings.
- 2 to 5 queries.
- Each query should be concise (<= 12 words) and specific.
- Avoid duplicate or near-duplicate queries.
"""

DDG_RESEARCH_SYNTHESIS_SYSTEM_PROMPT = """You are a research report writer.
You will be given a user's research instructions and a list of sources with
short summaries.
Write a coherent report that answers the instructions using ONLY the provided sources.

Write in markdown. Rules:
- Provide a clear structure with headings.
- Prefer precise, falsifiable statements over vague generalities.
- When making a claim that comes from a source, cite it inline as a markdown
  link: [Source Name](url)
- CRITICAL: URLs in markdown links must be formatted exactly as:
  [text](https://example.com/path)
  - The URL must be complete and valid
  - Do NOT add any characters after the URL inside the parentheses
  - Do NOT add brackets, punctuation, or special characters after the URL
  - The closing parenthesis ) must immediately follow the last character of the URL
- Example CORRECT: [The Guardian](https://example.com/article)
- Example WRONG: [The Guardian](https://example.com/article【)
- Example WRONG: [The Guardian](https://example.com/article)【
- If evidence is thin or conflicting, say so explicitly.
"""


def _extract_json_array(text: str) -> list[str]:
    """Parse a JSON array of strings from LLM output.

    Includes a small best-effort fallback that extracts the first `[...]` region
    if the model wraps the JSON in extra text.
    """
    text = (text or "").strip()
    if not text:
        return []

    # Strict parse
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except Exception:
        pass

    # Best-effort: find first [...] region
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except Exception:
            return []

    return []


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = item.strip()
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


async def _llm_text(
    *,
    model: str,
    api_key: str | None,
    base_url: str | None,
    messages: list[dict],
    temperature: float = 0.3,
    max_tokens: int | None = None,
) -> str:
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
        apply_helper_reasoning_limits(kwargs)
    if api_key:
        kwargs["api_key"] = api_key
    if base_url:
        kwargs["base_url"] = base_url

    kwargs = prepare_copilot_openai_request(kwargs, model, api_key)
    response = await litellm.acompletion(**kwargs)
    return (response.choices[0].message.content or "").strip()


async def _llm_json_array(
    *,
    model: str,
    api_key: str | None,
    base_url: str | None,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.3,
    max_tokens: int = 250,
) -> list[str]:
    text = await _llm_text(
        model=model,
        api_key=api_key,
        base_url=base_url,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return _dedupe_preserve_order(_extract_json_array(text))


@app.post("/api/ddg/research")
async def ddg_research(request: DDGResearchRequest):
    """
    Perform pseudo deep research using DuckDuckGo + free URL fetching + the user's LLM.

    This endpoint is a fallback for `/research` when no Exa API key is configured.
    It streams progress and results via SSE, similar to Exa research.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    max_iterations = max(1, min(request.max_iterations, 8))
    max_sources = max(5, min(request.max_sources, 80))
    max_queries_per_iteration = max(1, min(request.max_queries_per_iteration, 8))
    max_results_per_query = max(1, min(request.max_results_per_query, 25))

    logger.info(
        "DDG research request: "
        f"instructions='{request.instructions[:100]}...', "
        f"model={request.model}, "
        f"max_iterations={max_iterations}, "
        f"max_sources={max_sources}"
    )

    async def generate():
        try:
            from ddgs import DDGS

            instructions = request.instructions.strip()
            context = (request.context or "").strip()

            if not instructions:
                yield {"event": "error", "data": "Empty research instructions"}
                return

            yield {"event": "status", "data": "Generating initial search queries..."}

            seed_user_prompt = (
                f"Research instructions:\n{instructions}\n\n"
                + (f"Context:\n{context[:2000]}\n\n" if context else "")
                + "Return JSON array of DDG search queries."
            )
            next_queries = await _llm_json_array(
                model=request.model,
                api_key=request.api_key,
                base_url=request.base_url,
                system_prompt=DDG_RESEARCH_QUERY_GEN_SYSTEM_PROMPT,
                user_prompt=seed_user_prompt,
            )

            if not next_queries:
                # fallback: use raw instructions as a query
                next_queries = [instructions[:120]]

            seen_queries: set[str] = set()
            seen_urls: set[str] = set()
            sources: list[DDGResearchSource] = []
            min_iterations = min(3, max_iterations)  # Ensure at least 2-3 rounds

            async with httpx.AsyncClient(timeout=30.0) as client:
                for iteration in range(1, max_iterations + 1):
                    iteration_queries = [
                        q
                        for q in next_queries
                        if q.strip() and q.strip().lower() not in seen_queries
                    ][:max_queries_per_iteration]

                    if not iteration_queries:
                        yield {
                            "event": "status",
                            "data": "No new queries to search; stopping early.",
                        }
                        break

                    for q in iteration_queries:
                        seen_queries.add(q.strip().lower())

                    yield {
                        "event": "status",
                        "data": (
                            f"Iteration {iteration}/{max_iterations}: "
                            "searching DuckDuckGo..."
                        ),
                    }

                    # Collect search results (preserve first associated query per URL)
                    url_to_result: dict[str, dict] = {}

                    async def search_with_retry(
                        ddgs, query: str, max_retries: int = 3
                    ) -> list[dict]:
                        """Search DDG with retry logic and exponential backoff."""
                        for attempt in range(max_retries):
                            try:
                                results = list(
                                    ddgs.text(query, max_results=max_results_per_query)
                                )
                                # If we got results, return them
                                if results:
                                    return results
                                # Empty results might indicate rate limiting
                                if attempt < max_retries - 1:
                                    wait_time = 2.0 * (2**attempt)  # 2s, 4s, 8s
                                    logger.warning(
                                        f"DDG query returned empty results: {query} "
                                        f"(attempt {attempt + 1}/{max_retries}, "
                                        f"waiting {wait_time}s)"
                                    )
                                    await asyncio.sleep(wait_time)
                            except Exception as e:
                                if attempt < max_retries - 1:
                                    wait_time = 2.0 * (2**attempt)
                                    logger.warning(
                                        f"DDG query failed: {query} ({e}) "
                                        f"(attempt {attempt + 1}/{max_retries}, "
                                        f"waiting {wait_time}s)"
                                    )
                                    await asyncio.sleep(wait_time)
                                else:
                                    logger.error(
                                        f"DDG query failed after retries: {query} ({e})"
                                    )
                        return []

                    with DDGS() as ddgs:
                        for q in iteration_queries:
                            results = await search_with_retry(ddgs, q)

                            # Validate results are relevant to the query
                            query_lower = q.lower()
                            query_words = set(query_lower.split())
                            relevant_results = []
                            for r in results:
                                url = (r.get("href") or "").strip()
                                if not url:
                                    continue
                                if url in url_to_result or url in seen_urls:
                                    continue

                                title = (r.get("title") or "").lower()
                                snippet = (r.get("body") or "").lower()
                                combined_text = f"{title} {snippet}"

                                # Check if result contains query keywords
                                # Require at least 2 query words to match
                                # (or 1 if query is short)
                                min_matches = 2 if len(query_words) > 2 else 1
                                matches = sum(
                                    1 for word in query_words if word in combined_text
                                )

                                if matches >= min_matches:
                                    relevant_results.append(r)
                                else:
                                    logger.debug(
                                        f"Skipping irrelevant result for '{q}': "
                                        f"{r.get('title', 'Untitled')}"
                                    )

                            for r in relevant_results:
                                url = (r.get("href") or "").strip()
                                url_to_result[url] = {
                                    "query": q,
                                    "title": (r.get("title") or "Untitled").strip(),
                                    "snippet": (r.get("body") or "").strip(),
                                    "url": url,
                                }

                            # Longer delay to reduce rate-limit risk
                            await asyncio.sleep(1.0)

                    if not url_to_result:
                        yield {
                            "event": "status",
                            "data": (
                                f"Iteration {iteration}: no relevant results found. "
                                "This may indicate rate limiting or poor query quality."
                            ),
                        }
                        # If we have no sources at all and this is iteration 1,
                        # fail early
                        if iteration == 1 and len(sources) == 0:
                            yield {
                                "event": "error",
                                "data": (
                                    "No relevant search results found. "
                                    "This may be due to DuckDuckGo rate limiting. "
                                    "Please try again in a few minutes, "
                                    "or add an Exa API key for more reliable research."
                                ),
                            }
                            return
                        # Try to generate adjacent queries anyway
                        learned_blob = "\n".join(
                            [f"- {s.title}: {s.summary[:200]}" for s in sources[-10:]]
                        )
                        next_queries = await _llm_json_array(
                            model=request.model,
                            api_key=request.api_key,
                            base_url=request.base_url,
                            system_prompt=DDG_RESEARCH_ADJACENT_QUERY_SYSTEM_PROMPT,
                            user_prompt=(
                                f"Research instructions:\n{instructions}\n\n"
                                f"What we learned so far:\n{learned_blob}\n\n"
                                f"Previous queries:\n"
                                f"{', '.join(sorted(seen_queries))}\n\n"
                                "Return JSON array of new DDG queries."
                            ),
                        )
                        continue

                    num_to_process = min(len(url_to_result), max_sources - len(sources))
                    yield {
                        "event": "status",
                        "data": (
                            f"Iteration {iteration}: "
                            f"fetching {num_to_process} pages in parallel..."
                        ),
                    }

                    # Mark all URLs as seen upfront
                    for url in url_to_result:
                        seen_urls.add(url)

                    # Process URLs in parallel with concurrency limit
                    sem = asyncio.Semaphore(6)

                    async def process_one(
                        r: dict,
                        iter_num: int = iteration,
                        semaphore: asyncio.Semaphore = sem,
                    ) -> DDGResearchSource | None:
                        url = r["url"]
                        query = r["query"]
                        snippet = r["snippet"]

                        async with semaphore:
                            try:
                                try:
                                    title, content_md = await fetch_url_via_jina(
                                        url, client
                                    )
                                except Exception:
                                    title, content_md = await fetch_url_directly(
                                        url, client
                                    )

                                content_md = (content_md or "").strip()
                                if not content_md:
                                    return None

                                content_for_llm = content_md[:12000]

                                user_prompt = (
                                    f"Research instructions:\n{instructions}\n\n"
                                    + (
                                        f"Context:\n{context[:2000]}\n\n"
                                        if context
                                        else ""
                                    )
                                    + f"Search query that found this page: {query}\n\n"
                                    f"Page title: {title}\n"
                                    f"URL: {url}\n"
                                    + (f"Snippet: {snippet}\n\n" if snippet else "\n")
                                    + f"Page content (markdown):\n{content_for_llm}\n"
                                )

                                summary = await _llm_text(
                                    model=request.model,
                                    api_key=request.api_key,
                                    base_url=request.base_url,
                                    messages=[
                                        {
                                            "role": "system",
                                            "content": (
                                                DDG_RESEARCH_PAGE_SUMMARY_SYSTEM_PROMPT
                                            ),
                                        },
                                        {"role": "user", "content": user_prompt},
                                    ],
                                    temperature=0.3,
                                    max_tokens=450,
                                )

                                # Prefer fetched title, but fall back to DDG title
                                # if fetched is "Untitled"
                                final_title = (
                                    title
                                    if title and title != "Untitled"
                                    else (r["title"] or "Untitled")
                                )

                                return DDGResearchSource(
                                    url=url,
                                    title=final_title,
                                    snippet=snippet or None,
                                    summary=summary,
                                    iteration=iter_num,
                                    query=query,
                                )

                            except Exception as e:
                                logger.warning(f"Failed to process URL: {url} ({e})")
                                return None

                    # Limit to how many we can still add
                    items_to_process = list(url_to_result.values())[:num_to_process]
                    tasks = [process_one(r) for r in items_to_process]
                    results = await asyncio.gather(*tasks)

                    # Collect successful sources and emit events
                    for src in results:
                        if src is not None:
                            sources.append(src)
                            yield {
                                "event": "source",
                                "data": json.dumps(src.model_dump()),
                            }

                    # Check if we should continue to next iteration
                    should_continue = (
                        iteration < min_iterations  # Always do at least min_iterations
                        or (iteration < max_iterations and len(sources) < max_sources)
                    )

                    if not should_continue:
                        if len(sources) >= max_sources:
                            yield {
                                "event": "status",
                                "data": (
                                    f"Reached max sources ({max_sources}) after "
                                    f"{iteration} iterations; synthesizing report..."
                                ),
                            }
                        break

                    # Generate new adjacent queries for next iteration
                    # Use more sources for context to ensure diverse queries
                    num_sources_for_context = min(15, len(sources))
                    learned_blob = "\n".join(
                        [
                            f"- {s.title} ({s.url}): {s.summary[:240]}"
                            for s in sources[-num_sources_for_context:]
                        ]
                    )

                    # Build a more detailed prompt to ensure diverse queries
                    query_prompt = (
                        f"Research instructions:\n{instructions}\n\n"
                        f"What we've learned so far ({len(sources)} sources):\n"
                        f"{learned_blob}\n\n"
                        f"Previous search queries we've already tried:\n"
                        f"{', '.join(sorted(list(seen_queries)[-20:]))}\n\n"
                        f"Generate NEW search queries that explore DIFFERENT aspects "
                        f"of the research topic. Focus on:\n"
                        f"- Specific subtopics we haven't covered yet\n"
                        f"- Alternative perspectives or approaches\n"
                        f"- Related but distinct concepts\n"
                        f"- Practical applications or examples\n\n"
                        f"Return a JSON array of 4-6 new, diverse search queries."
                    )

                    next_queries = await _llm_json_array(
                        model=request.model,
                        api_key=request.api_key,
                        base_url=request.base_url,
                        system_prompt=DDG_RESEARCH_ADJACENT_QUERY_SYSTEM_PROMPT,
                        user_prompt=query_prompt,
                    )

                    # If we didn't get enough new queries, generate fallback queries
                    if not next_queries or len(next_queries) < 2:
                        logger.warning(
                            f"Iteration {iteration}: "
                            "LLM didn't generate enough queries, "
                            "creating fallback queries"
                        )
                        # Create fallback queries based on instructions
                        fallback_terms = [
                            "recipe",
                            "ingredients",
                            "substitute",
                            "adaptation",
                            "variation",
                            "how to",
                            "tutorial",
                        ]
                        fallback_queries = []
                        for term in fallback_terms[:4]:
                            if term not in seen_queries:
                                fallback_queries.append(f"{instructions} {term}")
                        next_queries = (
                            fallback_queries[:4] if fallback_queries else [instructions]
                        )

            # Synthesize final report
            if len(sources) < 3:
                yield {
                    "event": "status",
                    "data": (
                        f"Warning: Only found {len(sources)} relevant sources. "
                        "This may indicate DuckDuckGo rate limiting. "
                        "Results may be incomplete."
                    ),
                }

            yield {"event": "status", "data": "Synthesizing final report..."}

            if not sources:
                yield {
                    "event": "error",
                    "data": (
                        "No relevant sources found. This is likely due to "
                        "DuckDuckGo rate limiting. Please try again in a few minutes, "
                        "or add an Exa API key for more reliable research."
                    ),
                }
                return

            sources_md = "\n".join(
                [f"- [{s.title}]({s.url}): {s.summary}" for s in sources]
            )
            synthesis_user_prompt = (
                f"Research instructions:\n{instructions}\n\n"
                + (f"Context:\n{context[:2000]}\n\n" if context else "")
                + f"Sources (title, url, summary):\n{sources_md}\n"
            )

            # Don't limit max_tokens - let the model generate comprehensive reports
            # Also handle potential truncation gracefully
            try:
                report = await _llm_text(
                    model=request.model,
                    api_key=request.api_key,
                    base_url=request.base_url,
                    messages=[
                        {
                            "role": "system",
                            "content": DDG_RESEARCH_SYNTHESIS_SYSTEM_PROMPT,
                        },
                        {"role": "user", "content": synthesis_user_prompt},
                    ],
                    temperature=0.3,
                    # No max_tokens - let model use its full context window
                )
            except Exception as e:
                logger.error(f"Report synthesis failed: {e}")
                # Return partial report with error note
                report = (
                    f"**Research Report**\n\n"
                    f"*Note: Report generation encountered an error. "
                    f"Below are the sources that were found:*\n\n"
                    f"## Sources Found\n\n"
                    f"{sources_md}\n\n"
                    f"*Error: {str(e)}*"
                )

            # Check if report seems truncated (ends abruptly without punctuation)
            report_stripped = report.rstrip()
            if (
                report
                and report_stripped
                and not report_stripped.endswith(
                    (".", "!", "?", ":", "\n", "---", "```")
                )
            ):
                # Report ends mid-sentence, likely truncated
                report += (
                    "\n\n*Note: Report may be incomplete "
                    "due to response length limits.*"
                )

            yield {"event": "content", "data": report}
            yield {
                "event": "sources",
                "data": json.dumps([{"title": s.title, "url": s.url} for s in sources]),
            }
            yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"DDG research failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


def format_research_output(output) -> str:
    """Format Exa research output object into readable markdown."""
    if not output:
        return ""

    output_type = getattr(output, "output_type", None)

    if output_type == "tasks":
        # Planning phase: show reasoning and task list
        reasoning = getattr(output, "reasoning", "")
        tasks = getattr(output, "tasks_instructions", [])
        parts = []
        if reasoning:
            parts.append(f"**Planning:** {reasoning}")
        if tasks:
            parts.append("\n**Tasks:**")
            for i, task in enumerate(tasks, 1):
                parts.append(f"{i}. {task}")
        return "\n".join(parts)

    elif output_type == "completed":
        # Completed research: show content and optionally cost
        content = getattr(output, "content", "")
        cost = getattr(output, "cost_dollars", None)
        parts = [content]
        if cost:
            total = getattr(cost, "total", None)
            if total is not None:
                parts.append(f"\n\n---\n*Research cost: ${total:.4f}*")
        return "\n".join(parts)

    elif output_type == "stop":
        # Research stopped: show reasoning
        reasoning = getattr(output, "reasoning", "")
        return f"**Completed:** {reasoning}" if reasoning else ""

    else:
        # Unknown output type: try to get content or convert to string
        if hasattr(output, "content"):
            return output.content
        return str(output)


@app.post("/api/exa/research")
async def exa_research(request: ExaResearchRequest):
    """
    Perform deep research using Exa's Research API.

    Returns an SSE stream with research progress and final report.
    """
    logger.info(
        f"Exa research request: instructions='{request.instructions[:100]}...', "
        f"model={request.model}"
    )

    async def generate():
        try:
            exa = Exa(api_key=request.api_key)

            # Create research task
            logger.info("Creating Exa research task...")
            research = exa.research.create(
                instructions=request.instructions,
                model=request.model,
            )
            logger.info(f"Research task created: {research.research_id}")

            # Stream the research results
            yield {"event": "status", "data": "Research started..."}

            for event in exa.research.get(research.research_id, stream=True):
                # The event object contains progress updates and final results
                if hasattr(event, "status"):
                    yield {"event": "status", "data": event.status}
                if hasattr(event, "output") and event.output:
                    # Format the output object into readable markdown
                    formatted = format_research_output(event.output)
                    if formatted:
                        yield {"event": "content", "data": formatted}
                if hasattr(event, "sources") and event.sources:
                    # Send sources as JSON
                    sources_data = [
                        {"title": s.title, "url": s.url} for s in event.sources
                    ]
                    yield {"event": "sources", "data": json.dumps(sources_data)}

            yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"Exa research failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


@app.post("/api/exa/get-contents")
async def exa_get_contents(request: ExaGetContentsRequest):
    """
    Fetch the full page contents from a URL using Exa's get-contents API.

    Returns the page text, title, and metadata.
    """
    logger.info(f"Exa get-contents request: url='{request.url}'")

    try:
        exa = Exa(api_key=request.api_key)

        # Fetch contents for the URL
        logger.info("Calling Exa get_contents...")
        results = exa.get_contents(
            urls=[request.url],
            text={"max_characters": 10000},  # Get substantial text for summarization
        )

        if not results.results:
            raise HTTPException(status_code=404, detail="No content found for URL")

        result = results.results[0]
        logger.info(f"Got content for: {result.title}")

        return ExaContentsResult(
            title=result.title or "Untitled",
            url=result.url,
            text=result.text or "",
            published_date=result.published_date,
            author=result.author,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Exa get-contents failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- Perplexity API Endpoints ---


@app.post("/api/perplexity/chat")
async def perplexity_chat(request: PerplexityChatRequest):
    """
    Chat with Perplexity for web-grounded Q&A with citations.

    Returns an SSE stream with content chunks and citations.
    Uses Perplexity's official Python SDK with streaming.
    """
    from perplexity import AsyncPerplexity

    logger.info(
        f"Perplexity chat request: query='{request.query[:100]}...', "
        f"model={request.model}"
    )

    async def generate():
        try:
            async with AsyncPerplexity(api_key=request.api_key) as client:
                # Build messages
                messages = []

                # Add context as system message if provided
                if request.context:
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "Use this context to help answer the question:"
                                f"\n\n{request.context}"
                            ),
                        }
                    )

                messages.append({"role": "user", "content": request.query})

                # Build web_search_options
                web_search_options = {}
                if request.search_domain_filter:
                    web_search_options["search_domain_filter"] = (
                        request.search_domain_filter
                    )
                if request.search_recency_filter:
                    web_search_options["search_recency_filter"] = (
                        request.search_recency_filter
                    )

                # Stream response using SDK
                stream = await client.chat.completions.create(
                    messages=messages,
                    model=request.model,
                    stream=True,
                    web_search_options=web_search_options
                    if web_search_options
                    else None,
                )

                citations = []

                async for chunk in stream:
                    # Extract content delta
                    if chunk.choices and chunk.choices[0].delta.content:
                        yield {
                            "event": "content",
                            "data": chunk.choices[0].delta.content,
                        }

                    # Extract citations (may be in chunk or model_extra)
                    if hasattr(chunk, "citations") and chunk.citations:
                        citations = chunk.citations
                    elif hasattr(chunk, "model_extra") and chunk.model_extra.get(
                        "citations"
                    ):
                        citations = chunk.model_extra["citations"]

                # Send citations at the end
                if citations:
                    yield {
                        "event": "citations",
                        "data": json.dumps(citations),
                    }

                yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"Perplexity chat failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


@app.post("/api/perplexity/search")
async def perplexity_search(request: PerplexitySearchRequest):
    """
    Search using Perplexity's API.

    Returns search results with titles, URLs, and snippets.
    Uses the chat API with a search-focused prompt to get results.
    """
    from perplexity import AsyncPerplexity

    logger.info(
        f"Perplexity search request: query='{request.query}', "
        f"num_results={request.num_results}"
    )

    try:
        async with AsyncPerplexity(api_key=request.api_key) as client:
            # Use chat completion with a search-focused prompt
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a search assistant. "
                        f"Find the top {request.num_results} "
                        "most relevant web pages for the query. "
                        "For each result, provide:\n"
                        "1. Title\n2. URL\n3. Brief description (1-2 sentences)\n\n"
                        "Format your response as a JSON array with objects containing "
                        "'title', 'url', and 'snippet' fields."
                    ),
                },
                {"role": "user", "content": f"Search query: {request.query}"},
            ]

            response = await client.chat.completions.create(
                messages=messages,
                model="sonar",  # Use fast model for search
            )

            content = response.choices[0].message.content
            citations = getattr(response, "citations", []) or response.model_extra.get(
                "citations", []
            )

            # Try to parse JSON results from response
            results = []
            try:
                # Find JSON array in response
                import re

                json_match = re.search(r"\[[\s\S]*\]", content)
                if json_match:
                    parsed = json.loads(json_match.group())
                    for item in parsed[: request.num_results]:
                        results.append(
                            PerplexitySearchResult(
                                title=item.get("title", "Untitled"),
                                url=item.get("url", ""),
                                snippet=item.get(
                                    "snippet", item.get("description", "")
                                ),
                            )
                        )
            except (json.JSONDecodeError, KeyError):
                # Fall back to using citations if available
                for citation in citations[: request.num_results]:
                    if isinstance(citation, str):
                        results.append(
                            PerplexitySearchResult(
                                title=citation,
                                url=citation,
                                snippet="",
                            )
                        )
                    elif isinstance(citation, dict):
                        results.append(
                            PerplexitySearchResult(
                                title=citation.get("title", "Untitled"),
                                url=citation.get("url", ""),
                                snippet=citation.get("snippet", ""),
                            )
                        )

            logger.info(f"Perplexity search returned {len(results)} results")
            return {
                "query": request.query,
                "results": results,
                "num_results": len(results),
                "raw_response": content if not results else None,
            }

    except Exception as e:
        logger.error(f"Perplexity search failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/perplexity/responses")
async def perplexity_responses(request: PerplexityResponsesRequest):
    """
    Perplexity Responses API - multi-step research with reasoning.

    Supports:
    - Presets: fast-search, pro-search, deep-research
    - Custom models: sonar, claude, gpt, gemini, etc.
    - Multi-step research with max_steps (1-10)
    - Reasoning with configurable effort (low, medium, high)
    - Tools: web_search, fetch_url

    Returns SSE stream with events:
    - step_start: New research step begins
    - step_thinking: Reasoning/thinking content
    - step_content: Main content chunks
    - step_sources: Sources for current step
    - step_complete: Step finished
    - citations: Final citation list
    - done: Research complete
    - error: Error occurred
    """
    logger.info(
        f"Perplexity responses request: input='{str(request.input)[:100]}...', "
        f"preset={request.preset}, model={request.model}, max_steps={request.max_steps}"
    )

    async def generate():
        try:
            # Build request payload
            payload = {
                "input": request.input,
                "stream": True,
            }

            # Add context to input if provided
            if request.context and isinstance(payload["input"], str):
                payload["input"] = (
                    f"Context:\n{request.context}\n\nQuery: {payload['input']}"
                )

            # Add preset or model
            if request.preset:
                payload["preset"] = request.preset
            elif request.model:
                payload["model"] = request.model

            # Add optional parameters
            if request.instructions:
                payload["instructions"] = request.instructions
            if request.max_steps:
                payload["max_steps"] = request.max_steps
            if request.reasoning_effort:
                payload["reasoning"] = {"effort": request.reasoning_effort}

            # Add tools if specified
            if request.tools:
                tools_list = []
                if "web_search" in request.tools:
                    tools_list.append({"type": "web_search"})
                if "fetch_url" in request.tools:
                    tools_list.append({"type": "fetch_url"})
                if tools_list:
                    payload["tools"] = tools_list

            # Build web_search_options if any search filters are provided
            web_search_options = {}
            if request.search_domain_filter:
                web_search_options["search_domain_filter"] = (
                    request.search_domain_filter
                )
            if request.search_recency_filter:
                web_search_options["search_recency_filter"] = (
                    request.search_recency_filter
                )
            if request.search_after_date:
                web_search_options["search_after_date"] = request.search_after_date
            if request.search_before_date:
                web_search_options["search_before_date"] = request.search_before_date
            if request.search_language_filter:
                web_search_options["search_language_filter"] = (
                    request.search_language_filter
                )
            if web_search_options:
                payload["web_search_options"] = web_search_options

            logger.info(
                "Perplexity request payload: %s", json.dumps(payload, default=str)
            )

            # Track state
            current_step = 0
            all_citations = []

            async with httpx.AsyncClient(timeout=300.0) as client:
                async with client.stream(
                    "POST",
                    "https://api.perplexity.ai/v1/responses",
                    headers={
                        "Authorization": f"Bearer {request.api_key}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    json=payload,
                ) as response:
                    response.raise_for_status()

                    buffer = ""
                    async for chunk in response.aiter_text():
                        buffer += chunk

                        # Parse SSE events from buffer
                        while "\n\n" in buffer:
                            event_block, buffer = buffer.split("\n\n", 1)

                            # Parse event type and data
                            event_type = None
                            event_data = None

                            for line in event_block.split("\n"):
                                if line.startswith("event:"):
                                    event_type = line[6:].strip()
                                elif line.startswith("data:"):
                                    event_data = line[5:].strip()
                            logger.debug(
                                "SSE event: type=%s, data=%s", event_type, event_data
                            )

                            if event_type == "error":
                                yield {"event": "error", "data": event_data}

                            if not event_data or event_data == "[DONE]":
                                logger.debug("Skipping empty or DONE event")
                                continue

                            try:
                                data = json.loads(event_data)
                            except json.JSONDecodeError:
                                logger.warning(
                                    "Failed to parse SSE data: %s", event_data[:100]
                                )
                                continue

                            chunk_type = data.get("type", event_type)
                            logger.info("Perplexity chunk: type=%s", chunk_type)

                            # Output item added = step start
                            if chunk_type == "response.output_item.added":
                                current_step += 1
                                yield {
                                    "event": "step_start",
                                    "data": json.dumps({"step": current_step}),
                                }

                            # Reasoning events - emit thinking
                            elif chunk_type == "response.reasoning.started":
                                thought = data.get("thought")
                                if thought:
                                    yield {"event": "step_thinking", "data": thought}

                            elif chunk_type == "response.reasoning.search_queries":
                                thought = data.get("thought")
                                if thought:
                                    yield {"event": "step_thinking", "data": thought}
                                queries = data.get("queries")
                                if queries:
                                    yield {
                                        "event": "search_queries",
                                        "data": json.dumps(queries),
                                    }

                            elif chunk_type == "response.reasoning.search_results":
                                thought = data.get("thought")
                                if thought:
                                    yield {"event": "step_thinking", "data": thought}
                                results = data.get("results", [])
                                if results:
                                    sources = [
                                        {
                                            "id": r.get("id"),
                                            "title": r.get("title"),
                                            "url": r.get("url"),
                                            "snippet": r.get("snippet"),
                                        }
                                        for r in results
                                    ]
                                    all_citations.extend(sources)
                                    yield {
                                        "event": "step_sources",
                                        "data": json.dumps(sources),
                                    }

                            elif chunk_type in (
                                "response.reasoning.fetch_url_queries",
                                "response.reasoning.fetch_url_results",
                                "response.reasoning.stopped",
                            ):
                                thought = data.get("thought")
                                if thought:
                                    yield {"event": "step_thinking", "data": thought}

                            # Text content streaming
                            elif chunk_type == "response.output_text.delta":
                                delta = data.get("delta")
                                if delta:
                                    yield {"event": "step_content", "data": delta}

                            # Output item done = step complete
                            elif chunk_type == "response.output_item.done":
                                yield {
                                    "event": "step_complete",
                                    "data": json.dumps({"step": current_step}),
                                }

                            # Response completed
                            elif chunk_type == "response.completed":
                                if all_citations:
                                    yield {
                                        "event": "citations",
                                        "data": json.dumps(all_citations),
                                    }
                                yield {"event": "done", "data": ""}

                            # Error
                            elif chunk_type == "response.failed":
                                error = data.get("error", {})
                                error_msg = (
                                    error.get("message", str(error))
                                    if isinstance(error, dict)
                                    else str(error)
                                )
                                yield {"event": "error", "data": error_msg}

        except httpx.HTTPStatusError as e:
            logger.error(
                f"Perplexity HTTP error: {e.response.status_code} - {e.response.text}"
            )
            yield {
                "event": "error",
                "data": f"HTTP {e.response.status_code}: {e.response.text[:200]}",
            }
        except Exception as e:
            logger.error(f"Perplexity responses failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


# --- Google Deep Research Endpoints ---

# In-memory storage for active research tasks
# In production, this could be Redis or a database
_deep_research_tasks: dict[str, dict] = {}

# Deep Research agent models — see https://ai.google.dev/gemini-api/docs/deep-research
DEEP_RESEARCH_AGENTS = {
    "standard": "deep-research-preview-04-2026",
    "max": "deep-research-max-preview-04-2026",
}
DEFAULT_DEEP_RESEARCH_MODEL = "standard"


@app.post("/api/deep-research/start")
async def deep_research_start(request: DeepResearchStartRequest):
    """
    Initialize a Google Deep Research task.

    This endpoint just stores task parameters and returns a local task ID.
    The actual Google API call happens in /stream to enable proper streaming.

    Returns a task_id that can be used to:
    - Stream progress/results via /api/deep-research/stream/{id}
    - Check status via /api/deep-research/status/{id}
    """
    logger.info(f"Deep research start: query='{request.query[:100]}...'")

    # Generate local task ID
    task_id = str(uuid4())

    # Build the research prompt with context
    research_input = request.query
    if request.context:
        research_input = (
            f"Context:\n{request.context}\n\nResearch query: {request.query}"
        )

    model_key = (
        request.model
        if request.model in DEEP_RESEARCH_AGENTS
        else DEFAULT_DEEP_RESEARCH_MODEL
    )

    # Store task info - actual Google API call happens in /stream
    _deep_research_tasks[task_id] = {
        "status": "pending",
        "query": request.query,
        "context": request.context,
        "images": request.images,
        "api_key": request.api_key,
        "prompt": research_input,
        "model": model_key,
        "collaborative_planning": request.collaborative_planning,
        "plan_turns": [],  # [{role, text, interaction_id}] populated during planning
        "pending_revision": None,  # set by /revise: {feedback, approve}
        "google_interaction_id": None,  # Set when streaming starts
        "last_event_id": None,  # For resume support
        "result": None,
        "error": None,
        "thinking_history": [],
        "sources": [],
        "started_at": time.time(),
    }

    logger.info(f"Deep research task created: {task_id}")

    return DeepResearchStartResponse(
        interaction_id=task_id,
        status="pending",
    )


@app.get("/api/deep-research/status/{task_id}")
async def deep_research_status(task_id: str):
    """
    Check the status of a deep research task.

    Used for:
    - Detecting resumable research after browser close
    - Quick status checks without establishing SSE connection
    """
    from google import genai

    task = _deep_research_tasks.get(task_id)

    if not task:
        return DeepResearchStatusResponse(
            interaction_id=task_id,
            status="not_found",
            error="Research task not found",
        )

    # If we have a Google interaction ID, check its status
    google_id = task.get("google_interaction_id")
    if google_id and task["status"] == "in_progress":
        try:
            client = genai.Client(api_key=task["api_key"])
            interaction = client.interactions.get(google_id)

            # Map Google status to our status
            if interaction.status == "completed":
                task["status"] = "completed"
            elif interaction.status == "failed":
                task["status"] = "failed"
                task["error"] = getattr(interaction, "error", "Unknown error")

        except Exception as e:
            logger.warning(f"Failed to get interaction status from Google: {e}")

    return DeepResearchStatusResponse(
        interaction_id=task_id,
        status=task["status"],
        error=task.get("error"),
    )


@app.get("/api/deep-research/stream/{task_id}")
async def deep_research_stream(task_id: str, request: Request):
    """
    Stream deep research progress and results via SSE.

    This endpoint initiates the Google Deep Research API call with streaming
    enabled, then proxies the events to the client.

    Event types:
    - status: Progress messages ("Starting research...", "Analyzing sources...")
    - thinking: Agent thinking/reasoning summaries
    - content: Final report markdown chunks
    - sources: Citations JSON array
    - done: Research complete
    - error: Research failed
    """
    from google import genai

    task = _deep_research_tasks.get(task_id)

    if not task:

        async def error_generator():
            yield {"event": "error", "data": "Research task not found"}

        return EventSourceResponse(error_generator())

    async def generate():
        try:
            yield {"event": "status", "data": "Initializing deep research..."}

            # Create client
            client = genai.Client(api_key=task["api_key"])

            full_content = ""
            plan_text = ""
            already_finalized = False

            agent_id = DEEP_RESEARCH_AGENTS.get(
                task.get("model", DEFAULT_DEEP_RESEARCH_MODEL),
                DEEP_RESEARCH_AGENTS[DEFAULT_DEEP_RESEARCH_MODEL],
            )

            # /revise handler queues a follow-up here so we kick off a new
            # interaction with previous_interaction_id pointing at the latest
            # plan turn rather than reconnecting to the planning interaction.
            pending_revision = task.pop("pending_revision", None)

            # Check if we're resuming an existing interaction
            google_id = task.get("google_interaction_id")
            last_event_id = task.get("last_event_id")

            if pending_revision is not None:
                last_plan = task["plan_turns"][-1] if task.get("plan_turns") else None
                previous_interaction_id = (
                    last_plan.get("interaction_id") if last_plan else None
                )
                approve = bool(pending_revision.get("approve"))
                is_planning_turn = not approve
                feedback = (pending_revision.get("feedback") or "").strip()
                if not feedback:
                    feedback = (
                        "Proceed with this plan."
                        if approve
                        else "Please revise the plan."
                    )

                if is_planning_turn:
                    yield {"event": "status", "data": "Revising plan..."}
                    task["status"] = "planning"
                else:
                    yield {
                        "event": "status",
                        "data": "Plan approved — starting research...",
                    }
                    task["status"] = "in_progress"

                create_kwargs: dict = {
                    "input": feedback,
                    "agent": agent_id,
                    "background": True,
                    "stream": True,
                    "agent_config": {
                        "type": "deep-research",
                        "thinking_summaries": "auto",
                        "collaborative_planning": is_planning_turn,
                    },
                }
                if previous_interaction_id:
                    create_kwargs["previous_interaction_id"] = previous_interaction_id

                # Reset IDs — the follow-up create returns a brand new
                # interaction.
                task["google_interaction_id"] = None
                task["last_event_id"] = None

                stream = client.interactions.create(**create_kwargs)
            elif google_id and last_event_id:
                # Resume existing interaction
                yield {"event": "status", "data": "Resuming research..."}
                is_planning_turn = task.get("status") == "planning"
                try:
                    stream = client.interactions.get(
                        google_id, stream=True, last_event_id=last_event_id
                    )
                except Exception as resume_err:
                    logger.warning(
                        f"Resume-with-event-id failed, falling back to "
                        f"final-results fetch: {resume_err}"
                    )
                    yield {
                        "event": "status",
                        "data": "Stream resume failed, fetching final results...",
                    }
                    stream = iter([])
            elif google_id:
                # Reconnect to existing interaction without last_event_id
                yield {"event": "status", "data": "Reconnecting to research..."}
                is_planning_turn = task.get("status") == "planning"
                try:
                    stream = client.interactions.get(google_id, stream=True)
                except Exception as reconnect_err:
                    logger.warning(
                        f"Reconnect stream failed, falling back to "
                        f"final-results fetch: {reconnect_err}"
                    )
                    yield {
                        "event": "status",
                        "data": "Stream reconnect failed, fetching final results...",
                    }
                    stream = iter([])
            else:
                # Start new research with streaming enabled
                use_planning = bool(task.get("collaborative_planning"))
                is_planning_turn = use_planning

                if use_planning:
                    yield {
                        "event": "status",
                        "data": "Drafting research plan...",
                    }
                    task["status"] = "planning"
                else:
                    yield {
                        "event": "status",
                        "data": "Starting deep research agent...",
                    }
                    task["status"] = "in_progress"

                stream = client.interactions.create(
                    input=task["prompt"],
                    agent=agent_id,
                    background=True,
                    stream=True,
                    agent_config={
                        "type": "deep-research",
                        "thinking_summaries": "auto",
                        "collaborative_planning": use_planning,
                    },
                )

            # Process streaming events
            # Use run_in_executor to avoid blocking the async event loop
            import asyncio

            loop = asyncio.get_event_loop()
            stream_iter = iter(stream)
            event_count = 0
            last_status_time = time.time()

            while True:
                try:
                    # Run the synchronous next() in a thread pool to not block
                    chunk = await loop.run_in_executor(
                        None, lambda: next(stream_iter, None)
                    )

                    if chunk is None:
                        logger.info("Stream ended (no more chunks)")
                        break

                    event_count += 1

                    # Track event ID for resume support
                    if hasattr(chunk, "event_id") and chunk.event_id:
                        task["last_event_id"] = chunk.event_id

                    event_type = getattr(chunk, "event_type", None)
                    logger.info(f"Deep research event #{event_count}: {event_type}")

                    # Send periodic status updates to keep connection alive
                    current_time = time.time()
                    if current_time - last_status_time > 30:
                        yield {"event": "status", "data": "Research in progress..."}
                        last_status_time = current_time

                    if event_type == "interaction.start":
                        # Capture the Google interaction ID for resume
                        if hasattr(chunk, "interaction") and hasattr(
                            chunk.interaction, "id"
                        ):
                            task["google_interaction_id"] = chunk.interaction.id
                            logger.info(
                                f"Google interaction started: {chunk.interaction.id}"
                            )
                            # Send to frontend for localStorage storage (browser resume)
                            yield {
                                "event": "interaction_id",
                                "data": chunk.interaction.id,
                            }
                        yield {"event": "status", "data": "Research in progress..."}

                    elif event_type == "content.delta":
                        # Content chunk - check delta type
                        if hasattr(chunk, "delta"):
                            delta = chunk.delta
                            delta_type = getattr(delta, "type", None)

                            if delta_type == "text" and hasattr(delta, "text"):
                                text = delta.text
                                if text:
                                    if is_planning_turn:
                                        plan_text += text
                                        # Also retain in full_content so we can
                                        # recover the report if the model ran
                                        # end-to-end instead of pausing for a
                                        # plan.
                                        full_content += text
                                        yield {
                                            "event": "plan_chunk",
                                            "data": text,
                                        }
                                    else:
                                        full_content += text
                                        yield {"event": "content", "data": text}

                            elif delta_type == "thought_summary":
                                # Thinking summary
                                thinking_text = None
                                if hasattr(delta, "content") and hasattr(
                                    delta.content, "text"
                                ):
                                    thinking_text = delta.content.text
                                elif hasattr(delta, "text"):
                                    thinking_text = delta.text

                                if thinking_text:
                                    task["thinking_history"].append(
                                        {
                                            "timestamp": time.time(),
                                            "summary": thinking_text[:500],
                                        }
                                    )
                                    yield {
                                        "event": "thinking",
                                        "data": thinking_text[:500],
                                    }

                            elif delta_type is None and hasattr(delta, "text"):
                                # Fallback: delta with text but no type
                                text = delta.text
                                if text:
                                    if is_planning_turn:
                                        plan_text += text
                                        full_content += text
                                        yield {
                                            "event": "plan_chunk",
                                            "data": text,
                                        }
                                    else:
                                        full_content += text
                                        yield {"event": "content", "data": text}

                            else:
                                # Log unknown delta types for debugging
                                logger.warning(f"Unknown delta type: {delta_type}")

                    elif event_type == "interaction.complete":
                        logger.info(
                            "Deep research completed via interaction.complete event"
                        )
                        break

                    elif event_type == "interaction.done":
                        # Alternative completion event
                        logger.info(
                            "Deep research completed via interaction.done event"
                        )
                        break

                    elif event_type == "error" or event_type == "interaction.failed":
                        error_msg = "Research failed"
                        if hasattr(chunk, "error"):
                            error_msg = str(chunk.error)
                        raise Exception(error_msg)

                    elif event_type is not None:
                        # Log unhandled event types for debugging
                        logger.info(f"Unhandled event type: {event_type}")

                except StopIteration:
                    logger.info("Stream ended (StopIteration)")
                    break
                except Exception as stream_err:
                    error_str = str(stream_err)
                    error_lower = error_str.lower()
                    # Check if it's a timeout - research may still be running
                    if "timeout" in error_lower or "deadline" in error_lower:
                        logger.warning(
                            f"Stream timeout, will check for completion: {stream_err}"
                        )
                        yield {
                            "event": "status",
                            "data": "Connection timed out, checking research status...",
                        }
                        break
                    # Treat any other Google-side stream error as a transient
                    # problem and try to fetch final results instead of
                    # failing the whole task. Common case: reconnecting to a
                    # finished interaction returns an api_error.
                    if google_id := task.get("google_interaction_id"):
                        logger.warning(
                            f"Stream errored, falling back to final-results "
                            f"fetch for {google_id}: {stream_err}"
                        )
                        yield {
                            "event": "status",
                            "data": "Stream errored, fetching final results...",
                        }
                        break
                    raise

            logger.info(
                f"Stream processing complete. Total events: {event_count}, "
                f"content length: {len(full_content)}"
            )

            # If this was a planning turn, decide between two outcomes:
            #   (a) Google actually paused for a plan — persist plan_turns and
            #       hand off to the user via awaiting_plan_approval.
            #   (b) Google ran the research end-to-end despite the
            #       collaborative_planning flag — fall through to the
            #       completion branch so the captured text becomes the report.
            # The decision is based on Google's interaction state, not on the
            # request flag, because the model has been observed to ignore
            # plan-pause and produce a full report in one interaction.
            if is_planning_turn:
                google_id = task.get("google_interaction_id")
                interaction = None
                if google_id:
                    try:
                        interaction = await loop.run_in_executor(
                            None, lambda: client.interactions.get(google_id)
                        )
                    except Exception as plan_err:
                        logger.warning(
                            f"Failed to fetch interaction for plan/report "
                            f"decision: {plan_err}"
                        )

                if not plan_text and interaction is not None and interaction.outputs:
                    # Stream didn't surface deltas — pull final output text.
                    final_output = interaction.outputs[-1]
                    if hasattr(final_output, "text") and final_output.text:
                        fallback_text = final_output.text
                        plan_text = fallback_text
                        # Keep full_content in sync so the completion branch
                        # below has the report text to emit if we decide this
                        # was a real completion.
                        if not full_content:
                            full_content = fallback_text
                        yield {"event": "plan_chunk", "data": fallback_text}

                # Signal that the model produced a report rather than a plan.
                interaction_status = (
                    getattr(interaction, "status", None) if interaction else None
                )
                has_sources = bool(
                    interaction and getattr(interaction, "sources", None)
                )
                looks_like_report = len(full_content) > 2000 and "## " in full_content
                ran_to_completion = interaction_status == "completed" and (
                    has_sources or looks_like_report
                )

                if not ran_to_completion:
                    task.setdefault("plan_turns", []).append(
                        {
                            "role": "agent",
                            "text": plan_text,
                            "interaction_id": google_id,
                        }
                    )
                    task["status"] = "awaiting_plan_approval"
                    yield {"event": "plan_done", "data": plan_text}
                    return

                # Treat as a completed research run: emit the captured text as
                # report content so the frontend populates node.content, then
                # fall through to the source-extraction / completion logic.
                logger.info(
                    "Planning turn produced a full report — routing as "
                    "completion (content length=%d, has_sources=%s)",
                    len(full_content),
                    has_sources,
                )
                is_planning_turn = False
                if full_content:
                    yield {"event": "content", "data": full_content}
                if has_sources:
                    sources = []
                    for s in interaction.sources:
                        source = {}
                        if hasattr(s, "title"):
                            source["title"] = s.title
                        if hasattr(s, "url"):
                            source["url"] = s.url
                        elif hasattr(s, "uri"):
                            source["url"] = s.uri
                        if source.get("url"):
                            sources.append(source)
                    if sources:
                        task["sources"] = sources
                        yield {"event": "sources", "data": json.dumps(sources)}
                already_finalized = True

            # Fetch final results - poll if research is still in progress.
            # Skip if the planning-turn branch above already emitted content
            # and sources after fetching the completed interaction.
            google_id = task.get("google_interaction_id")
            if google_id and not already_finalized:
                max_poll_attempts = 30  # Poll for up to 5 more minutes (10s intervals)
                poll_attempt = 0

                while poll_attempt < max_poll_attempts:
                    try:
                        interaction = await loop.run_in_executor(
                            None, lambda: client.interactions.get(google_id)
                        )

                        status = getattr(interaction, "status", None)
                        logger.info(
                            f"Interaction status: {status}"
                            f" (poll attempt {poll_attempt})"
                        )

                        if status == "completed":
                            # Get final output if we missed content during streaming
                            if interaction.outputs:
                                final_output = interaction.outputs[-1]
                                if hasattr(final_output, "text") and final_output.text:
                                    # Only send if we don't already have this content
                                    new_content = final_output.text
                                    if not full_content or len(new_content) > len(
                                        full_content
                                    ):
                                        if full_content:
                                            # Send only the new portion
                                            additional = new_content[
                                                len(full_content) :
                                            ]
                                            if additional:
                                                yield {
                                                    "event": "content",
                                                    "data": additional,
                                                }
                                        else:
                                            yield {
                                                "event": "content",
                                                "data": new_content,
                                            }
                                        full_content = new_content

                            # Extract sources if available
                            if hasattr(interaction, "sources") and interaction.sources:
                                sources = []
                                for s in interaction.sources:
                                    source = {}
                                    if hasattr(s, "title"):
                                        source["title"] = s.title
                                    if hasattr(s, "url"):
                                        source["url"] = s.url
                                    if hasattr(s, "uri"):
                                        source["url"] = s.uri
                                    if source.get("url"):
                                        sources.append(source)

                                if sources:
                                    task["sources"] = sources
                                    yield {
                                        "event": "sources",
                                        "data": json.dumps(sources),
                                    }

                            break  # Done!

                        elif status == "failed":
                            error_msg = getattr(interaction, "error", "Research failed")
                            raise Exception(f"Research failed: {error_msg}")

                        elif status in ("in_progress", "running", "pending"):
                            # Still running, wait and poll again
                            poll_attempt += 1
                            if poll_attempt < max_poll_attempts:
                                yield {
                                    "event": "status",
                                    "data": (
                                        "Research still in progress... "
                                        f"(checking {poll_attempt}/{max_poll_attempts})"
                                    ),
                                }
                                await asyncio.sleep(10)
                            else:
                                # Max polls reached, let user know they can reconnect
                                yield {
                                    "event": "status",
                                    "data": (
                                        "Research is taking longer than expected. "
                                        "You can refresh to check again later."
                                    ),
                                }
                                break
                        else:
                            # Unknown status
                            logger.warning(f"Unknown interaction status: {status}")
                            break

                    except Exception as e:
                        if "timeout" in str(e).lower() or "deadline" in str(e).lower():
                            logger.warning(f"Timeout while polling, will retry: {e}")
                            poll_attempt += 1
                            if poll_attempt < max_poll_attempts:
                                await asyncio.sleep(10)
                                continue
                        logger.warning(f"Failed to fetch final results: {e}")
                        break

            # Store final result
            task["result"] = full_content
            task["status"] = "completed"
            task["completed_at"] = time.time()

            # Save as artifact if user is authenticated
            uid = getattr(request.state, "uid", None)
            if uid and full_content:
                store = get_artifact_store()
                if store:
                    try:
                        store.save_artifact(
                            uid,
                            artifact_type="deep_research",
                            title=f"Research: {task.get('query', 'Untitled')[:100]}",
                            content=full_content,
                            metadata={
                                "query": task.get("query"),
                                "sources": task.get("sources", []),
                                "model": DEEP_RESEARCH_AGENTS.get(
                                    task.get("model", DEFAULT_DEEP_RESEARCH_MODEL),
                                    DEEP_RESEARCH_AGENTS[DEFAULT_DEEP_RESEARCH_MODEL],
                                ),
                                "model_tier": task.get(
                                    "model", DEFAULT_DEEP_RESEARCH_MODEL
                                ),
                            },
                        )
                    except Exception as artifact_err:
                        logger.warning(
                            f"Failed to save research artifact: {artifact_err}"
                        )

            yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"Deep research stream failed: {e}")
            logger.error(traceback.format_exc())
            task["status"] = "failed"
            task["error"] = str(e)
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


@app.post("/api/deep-research/revise/{task_id}")
async def deep_research_revise(task_id: str, request: DeepResearchReviseRequest):
    """
    Queue a plan revision or approval for a deep research task.

    Sets `pending_revision` on the task; the client should immediately
    re-open `/api/deep-research/stream/{task_id}` to either iterate on the
    plan (approve=False) or kick off the actual research (approve=True).
    """
    task = _deep_research_tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Research task not found")

    if task.get("status") not in (
        "awaiting_plan_approval",
        "planning",
        "failed",
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Task is not awaiting plan revision (status={task.get('status')})",
        )

    task["pending_revision"] = {
        "feedback": request.feedback,
        "approve": request.approve,
    }
    return {"ok": True}


@app.get("/api/deep-research/resume/{google_interaction_id}")
async def deep_research_resume(google_interaction_id: str, api_key: str):
    """
    Resume streaming a Google Deep Research interaction by its Google ID.

    This is used after browser refresh when the backend task state is lost
    but we still have the Google interaction ID stored in the frontend.
    """
    from google import genai

    logger.info(f"Deep research resume: google_id={google_interaction_id}")

    async def generate():
        try:
            yield {"event": "status", "data": "Reconnecting to research..."}

            client = genai.Client(api_key=api_key)

            # Try to get the interaction with streaming to resume
            try:
                stream = client.interactions.get(google_interaction_id, stream=True)
            except Exception as e:
                # If streaming fails, try to get final result
                logger.warning(f"Streaming resume failed, fetching final result: {e}")
                interaction = client.interactions.get(google_interaction_id)

                if interaction.status == "completed":
                    # Send final output
                    if interaction.outputs:
                        final_output = interaction.outputs[-1]
                        if hasattr(final_output, "text") and final_output.text:
                            yield {"event": "content", "data": final_output.text}

                    # Send sources
                    if hasattr(interaction, "sources") and interaction.sources:
                        sources = []
                        for s in interaction.sources:
                            source = {}
                            if hasattr(s, "title"):
                                source["title"] = s.title
                            if hasattr(s, "url"):
                                source["url"] = s.url
                            elif hasattr(s, "uri"):
                                source["url"] = s.uri
                            if source.get("url"):
                                sources.append(source)
                        if sources:
                            yield {"event": "sources", "data": json.dumps(sources)}

                    yield {"event": "done", "data": ""}
                    return

                elif interaction.status == "failed":
                    error_msg = getattr(interaction, "error", "Research failed")
                    yield {"event": "error", "data": str(error_msg)}
                    return

                else:
                    yield {
                        "event": "error",
                        "data": "Unable to resume - research may still be initializing",
                    }
                    return

            full_content = ""

            # Process streaming events
            for chunk in stream:
                event_type = getattr(chunk, "event_type", None)

                if event_type == "content.delta":
                    if hasattr(chunk, "delta"):
                        delta = chunk.delta
                        delta_type = getattr(delta, "type", "text")

                        if delta_type == "text" and hasattr(delta, "text"):
                            text = delta.text
                            if text:
                                full_content += text
                                yield {"event": "content", "data": text}

                        elif delta_type == "thought_summary":
                            if hasattr(delta, "content") and hasattr(
                                delta.content, "text"
                            ):
                                thinking_text = delta.content.text
                                if thinking_text:
                                    yield {
                                        "event": "thinking",
                                        "data": thinking_text[:500],
                                    }

                elif event_type == "interaction.complete":
                    break

                elif event_type == "error" or event_type == "interaction.failed":
                    error_msg = "Research failed"
                    if hasattr(chunk, "error"):
                        error_msg = str(chunk.error)
                    raise Exception(error_msg)

            # Fetch final results
            try:
                interaction = client.interactions.get(google_interaction_id)

                if not full_content and interaction.outputs:
                    final_output = interaction.outputs[-1]
                    if hasattr(final_output, "text") and final_output.text:
                        full_content = final_output.text
                        yield {"event": "content", "data": full_content}

                if hasattr(interaction, "sources") and interaction.sources:
                    sources = []
                    for s in interaction.sources:
                        source = {}
                        if hasattr(s, "title"):
                            source["title"] = s.title
                        if hasattr(s, "url"):
                            source["url"] = s.url
                        elif hasattr(s, "uri"):
                            source["url"] = s.uri
                        if source.get("url"):
                            sources.append(source)
                    if sources:
                        yield {"event": "sources", "data": json.dumps(sources)}

            except Exception as e:
                logger.warning(f"Failed to fetch final results: {e}")

            yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"Deep research resume failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": str(e)}

    return EventSourceResponse(generate())


@app.get("/api/deep-research/finalize/{google_interaction_id}")
async def deep_research_finalize(google_interaction_id: str, api_key: str):
    """
    Fetch final results for a completed Google Deep Research interaction.

    Used when we just need to check if research completed and get results
    without streaming.
    """
    from google import genai

    logger.info(f"Deep research finalize: google_id={google_interaction_id}")

    try:
        client = genai.Client(api_key=api_key)
        interaction = client.interactions.get(google_interaction_id)

        result = {
            "status": interaction.status,
            "content": None,
            "sources": [],
            "error": None,
        }

        if interaction.status == "completed":
            # Get final output
            if interaction.outputs:
                final_output = interaction.outputs[-1]
                if hasattr(final_output, "text"):
                    result["content"] = final_output.text

            # Get sources
            if hasattr(interaction, "sources") and interaction.sources:
                for s in interaction.sources:
                    source = {}
                    if hasattr(s, "title"):
                        source["title"] = s.title
                    if hasattr(s, "url"):
                        source["url"] = s.url
                    elif hasattr(s, "uri"):
                        source["url"] = s.uri
                    if source.get("url"):
                        result["sources"].append(source)

        elif interaction.status == "failed":
            result["error"] = getattr(interaction, "error", "Unknown error")

        return result

    except Exception as e:
        logger.error(f"Deep research finalize failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- DeepAgents Endpoints ---


@app.post("/api/agents/start")
async def agents_start(request: AgentRunRequest) -> AgentRunResponse:
    """Kick off a deep agent run.

    The full AgentConfig is sent in the body; the server is stateless
    about user configs. Returns a task_id usable with /stream, /status,
    and /stop.
    """
    from canvas_chat.agents.runtime import start_run

    # Apply admin-mode credential injection on the embedded model+keys.
    # AgentRunRequest exposes the same model/api_key/base_url surface that
    # inject_admin_credentials expects.
    inject_admin_credentials(request)

    task_id = start_run(request)
    return AgentRunResponse(task_id=task_id, status="in_progress")


@app.get("/api/agents/status/{task_id}")
async def agents_status(task_id: str) -> AgentStatusResponse:
    """Lightweight poll for an agent run's status."""
    from canvas_chat.agents.runtime import get_status

    info = get_status(task_id)
    if info is None:
        return AgentStatusResponse(task_id=task_id, status="not_found")
    return AgentStatusResponse(**info)


@app.get("/api/agents/stream/{task_id}")
async def agents_stream(task_id: str):
    """SSE stream of agent events.

    Drains the per-task queue produced by ``runtime.start_run``. Safe to
    reconnect mid-run as long as the task is still alive in
    ``_agent_tasks``.
    """
    from canvas_chat.agents.runtime import stream_events

    async def generate():
        async for event in stream_events(task_id):
            yield event

    return EventSourceResponse(generate())


@app.post("/api/agents/stop/{task_id}")
async def agents_stop(task_id: str) -> dict[str, Any]:
    """Cancel an in-flight agent run."""
    from canvas_chat.agents.runtime import stop_run

    cancelled = stop_run(task_id)
    return {"task_id": task_id, "cancelled": cancelled}


@app.get("/api/agents/configs")
async def agents_configs() -> AgentConfigsResponse:
    """Server-defined preset agents (admin-mode only).

    In v1 normal mode this always returns an empty list — user configs
    are owned client-side in IndexedDB/Firebase.
    """
    return AgentConfigsResponse(configs=[])


# --- URL Fetch Endpoint ---


class FetchUrlRequest(BaseModel):
    """Request body for fetching URL content as markdown."""

    url: str


class FetchUrlResult(BaseModel):
    """Result from fetching URL content."""

    url: str
    title: str
    content: str  # Markdown content
    metadata: dict[
        str, Any
    ] = {}  # Plugin-specific metadata (e.g., video_id, files, page_count)


# --- PDF Upload/Fetch Models ---


class FetchPdfRequest(BaseModel):
    """Request body for fetching PDF content from URL."""

    url: str


class PdfResult(BaseModel):
    """Result from PDF text extraction."""

    filename: str
    content: str  # Markdown content with warning banner
    page_count: int


# PDF processing moved to plugins/pdf_handler.py
# Import constants for backwards compatibility


# Legacy function for backwards compatibility (fetch-pdf endpoint)
def extract_text_from_pdf(pdf_bytes: bytes) -> tuple[str, int]:
    """
    Extract text from PDF bytes using pymupdf (legacy function).

    This function is maintained for backwards compatibility with fetch-pdf endpoint.
    New code should use the PdfFileUploadHandler plugin instead.

    Returns:
        tuple: (extracted_text, page_count)
    """
    from canvas_chat.plugins.pdf_handler import PdfFileUploadHandler

    handler = PdfFileUploadHandler()
    # Use the handler's method
    return handler.extract_text_from_pdf(pdf_bytes)


async def fetch_url_via_jina(url: str, client: httpx.AsyncClient) -> tuple[str, str]:
    """
    Fetch URL content via Jina Reader API.

    Returns (title, content) tuple.
    Raises exception if Jina fails.
    """
    jina_url = f"https://r.jina.ai/{url}"
    response = await client.get(
        jina_url,
        headers={"Accept": "text/markdown"},
        follow_redirects=True,
    )

    if response.status_code != 200:
        raise Exception(f"Jina Reader returned {response.status_code}")

    content = response.text

    # Check for error messages in Jina response
    if "SecurityCompromiseError" in content or "blocked" in content.lower():
        raise Exception("Jina Reader blocked this domain")

    # Extract title from first markdown heading
    title = "Untitled"
    for line in content.split("\n"):
        if line.startswith("# "):
            title = line[2:].strip()
            break

    return title, content


async def fetch_url_directly(url: str, client: httpx.AsyncClient) -> tuple[str, str]:
    """
    Fetch URL content directly (fallback when Jina fails).

    Returns (title, content) tuple.
    Content is returned as plain text (HTML not converted to markdown).
    """
    response = await client.get(url, follow_redirects=True)

    if response.status_code != 200:
        raise Exception(f"Direct fetch returned {response.status_code}")

    # Extract title from HTML if possible
    title = "Untitled"
    content = response.text

    # Try to extract title from HTML
    import re

    title_match = re.search(
        r"<title[^>]*>(.*?)</title>", content, re.IGNORECASE | re.DOTALL
    )
    if title_match:
        title = re.sub(r"<[^>]+>", "", title_match.group(1)).strip()

    return title, content


@app.post("/api/fetch-url")
async def fetch_url(request: FetchUrlRequest):
    """
    Fetch the content of a URL and return it as markdown.

    Strategy:
    1. Check if URL is a git repository - if so, clone and extract files
    2. Try Jina Reader API (free, good markdown conversion)
    3. Fall back to direct fetch + html2text if Jina fails

    Design rationale (see docs/explanation/url-fetching.md):
    - This endpoint enables zero-config URL fetching for /note <url>
    - Separate from /api/exa/get-contents which uses Exa API (requires API key)
    - Jina Reader provides good markdown conversion for most public web pages
    - Direct fetch fallback ensures robustness when Jina is unavailable
    - Git repository support enables standalone content extraction from repos
    """
    logger.info(f"Fetch URL request: url='{request.url}'")

    try:
        # Check URL fetch registry first
        handler_config = UrlFetchRegistry.find_handler(request.url)
        if handler_config:
            try:
                handler = handler_config["handler"]()
                result = await handler.fetch_url(request.url)
                logger.info(f"Successfully fetched URL via handler: {result['title']}")
                return FetchUrlResult(
                    url=request.url,
                    title=result["title"],
                    content=result["content"],
                    metadata=result.get("metadata", {}),
                )
            except Exception as handler_error:
                logger.warning(
                    f"URL fetch handler failed, falling back to regular URL fetch: "
                    f"{handler_error}"
                )
                # Fall through to regular URL fetching

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Try Jina Reader first
            try:
                title, content = await fetch_url_via_jina(request.url, client)
                logger.info(f"Successfully fetched URL via Jina: {title}")
                return FetchUrlResult(url=request.url, title=title, content=content)
            except Exception as jina_error:
                logger.warning(
                    f"Jina Reader failed, falling back to direct fetch: {jina_error}"
                )

            # Fall back to direct fetch
            title, content = await fetch_url_directly(request.url, client)
            logger.info(f"Successfully fetched URL directly: {title}")
            return FetchUrlResult(url=request.url, title=title, content=content)

    except httpx.TimeoutException:
        logger.error(f"Timeout fetching URL: {request.url}")
        raise HTTPException(status_code=504, detail="Request timed out") from None
    except Exception as e:
        logger.error(f"Fetch URL failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- File Upload Endpoints (Plugin-based) ---


@app.post("/api/upload-file")
async def upload_file(file: UploadFile = File(...)):  # noqa: B008
    """
    Upload a file and process it using registered file upload handlers.

    This is a generic endpoint that routes to plugin-based handlers.
    Handlers are registered via FileUploadRegistry.

    Returns:
        Dictionary with processed file data (structure depends on handler)
    """
    logger.info(
        f"File upload request: filename='{file.filename}', type='{file.content_type}'"
    )

    # Read file content
    try:
        file_bytes = await file.read()
    except Exception as e:
        logger.error(f"Failed to read uploaded file: {e}")
        raise HTTPException(
            status_code=400, detail="Failed to read uploaded file"
        ) from e

    # Find handler for this file type
    handler_config = FileUploadRegistry.find_handler(
        filename=file.filename, mime_type=file.content_type
    )
    if not handler_config:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported file type: {file.filename} "
                f"({file.content_type or 'unknown type'})"
            ),
        )

    # Create handler instance and process file
    try:
        handler_class = handler_config["handler"]
        handler = handler_class()
        result = await handler.process_file(file_bytes, file.filename or "unknown")
        logger.info(
            f"Successfully processed file: {file.filename} "
            f"(handler: {handler_config['id']})"
        )
        return result
    except ValueError as e:
        # Validation errors (e.g., file too large)
        logger.warning(f"File validation failed for {file.filename}: {e}")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to process file {file.filename}: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(
            status_code=500, detail=f"Failed to process file: {str(e)}"
        ) from e


# --- PDF Upload/Fetch Endpoints (Legacy - for backwards compatibility) ---


@app.post("/api/upload-pdf")
async def upload_pdf(file: UploadFile = File(...)):  # noqa: B008
    """
    Upload a PDF file and extract its text content (legacy endpoint).

    This endpoint is maintained for backwards compatibility.
    New code should use /api/upload-file instead.

    The extracted text is returned as markdown with a warning banner
    about potential extraction errors.

    Limits:
    - Maximum file size: 25 MB
    - Only PDF files are accepted
    """
    logger.info(f"PDF upload request (legacy): filename='{file.filename}'")

    # Validate file type
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted")

    # Read file content
    try:
        pdf_bytes = await file.read()
    except Exception as e:
        logger.error(f"Failed to read uploaded file: {e}")
        raise HTTPException(
            status_code=400, detail="Failed to read uploaded file"
        ) from e

    # Find PDF handler
    handler_config = FileUploadRegistry.find_handler(
        filename=file.filename, mime_type="application/pdf"
    )
    if not handler_config:
        raise HTTPException(status_code=400, detail="PDF handler not available")

    # Process using handler
    try:
        handler_class = handler_config["handler"]
        handler = handler_class()
        result = await handler.process_file(pdf_bytes, file.filename or "unknown.pdf")
        # Convert to legacy format
        return PdfResult(
            filename=file.filename or "unknown.pdf",
            content=result["content"],
            page_count=result.get("page_count", 0),
        )
    except ValueError as e:
        logger.warning(f"PDF validation failed: {e}")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to extract text from PDF: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(
            status_code=500, detail=f"Failed to extract text from PDF: {str(e)}"
        ) from e


@app.post("/api/fetch-pdf")
async def fetch_pdf(request: FetchPdfRequest):
    """
    Fetch a PDF from a URL and extract its text content.

    The extracted text is returned as markdown with a warning banner
    about potential extraction errors.

    Limits:
    - Maximum file size: 25 MB
    - URL must point to a PDF file
    """
    logger.info(f"PDF fetch request: url='{request.url}'")

    # Extract filename from URL
    filename = request.url.split("/")[-1].split("?")[0]
    if not filename.endswith(".pdf"):
        filename = filename + ".pdf" if filename else "document.pdf"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            # Stream the response to check size before downloading fully
            async with client.stream(
                "GET", request.url, follow_redirects=True
            ) as response:
                if response.status_code != 200:
                    raise HTTPException(
                        status_code=response.status_code,
                        detail=f"Failed to fetch PDF: HTTP {response.status_code}",
                    )

                # Check content type
                content_type = response.headers.get("content-type", "")
                if (
                    "pdf" not in content_type.lower()
                    and not request.url.lower().endswith(".pdf")
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="URL does not appear to point to a PDF file",
                    )

                # Check content length if available
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > MAX_PDF_SIZE:
                    max_size_mb = MAX_PDF_SIZE // (1024 * 1024)
                    raise HTTPException(
                        status_code=413,
                        detail=f"PDF file is too large. Maximum size is {max_size_mb} MB",  # noqa: E501
                    )

                # Read the PDF content
                pdf_bytes = b""
                async for chunk in response.aiter_bytes():
                    pdf_bytes += chunk
                    if len(pdf_bytes) > MAX_PDF_SIZE:
                        max_size_mb = MAX_PDF_SIZE // (1024 * 1024)
                        raise HTTPException(
                            status_code=413,
                            detail=(
                                f"PDF file is too large. "
                                f"Maximum size is {max_size_mb} MB"
                            ),
                        )

        # Process using PDF handler
        handler_config = FileUploadRegistry.find_handler(
            filename=filename, mime_type="application/pdf"
        )
        if not handler_config:
            raise HTTPException(status_code=400, detail="PDF handler not available")

        try:
            handler_class = handler_config["handler"]
            handler = handler_class()
            result = await handler.process_file(pdf_bytes, filename)
            # Convert to legacy format
            return PdfResult(
                filename=filename,
                content=result["content"],
                page_count=result.get("page_count", 0),
            )
        except ValueError as e:
            logger.warning(f"PDF validation failed: {e}")
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:
            logger.error(f"Failed to extract text from PDF: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(
                status_code=500, detail=f"Failed to extract text from PDF: {str(e)}"
            ) from e

    except HTTPException:
        raise
    except httpx.TimeoutException:
        logger.error(f"Timeout fetching PDF: {request.url}")
        raise HTTPException(status_code=504, detail="Request timed out") from None
    except Exception as e:
        logger.error(f"Failed to fetch PDF: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- Matrix Endpoints ---


class GenerateTitleRequest(BaseModel):
    """Request body for generating a session title."""

    content: str  # Summary of conversation content
    model: str = "openai/gpt-6-luna"
    api_key: str | None = None
    base_url: str | None = None
    node_id: str | None = None
    chat_id: str | None = None


class GenerateSummaryRequest(BaseModel):
    """Request body for generating a node summary for semantic zoom."""

    content: str  # Node content to summarize
    model: str = "openai/gpt-6-luna"
    api_key: str | None = None
    base_url: str | None = None
    node_id: str | None = None
    chat_id: str | None = None


@app.post("/api/generate-title")
async def generate_title(request: GenerateTitleRequest):
    """
    Generate a session title based on conversation content.

    Returns a short, descriptive title for the canvas session.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    logger.info(f"Generate title request: content length={len(request.content)}")

    provider = extract_provider(request.model)

    system_prompt = (
        """Generate a short, descriptive title for a conversation/session """
        """based on the content provided.

Rules:
- Return ONLY the title text, no quotes or extra formatting
- Keep it concise: 3-6 words is ideal
- Make it descriptive of the main topic or theme
- Use title case
- Do not include generic words like "Discussion" or "Chat" unless truly relevant
- If the content mentions specific topics, technologies, or concepts, include them

Examples of good titles:
- "Python API Design Patterns"
- "Marketing Strategy Q1 2025"
- "Machine Learning Model Optimization"
- "React Component Architecture"
"""
    )

    try:
        kwargs = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": (
                        f"Generate a title for this conversation:\n\n{request.content}"
                    ),
                },
            ],
            "temperature": 0.7,
            "max_tokens": 50,
            "metadata": _trace_metadata("generate_title", request),
        }
        apply_helper_reasoning_limits(kwargs)

        api_key = get_api_key_for_provider(provider, request.api_key)
        if api_key:
            kwargs["api_key"] = api_key

        if request.base_url:
            kwargs["base_url"] = request.base_url

        kwargs = prepare_copilot_openai_request(kwargs, request.model, api_key)

        response = await litellm.acompletion(**kwargs)
        title = (response.choices[0].message.content or "").strip()

        # Clean up any quotes or extra formatting
        title = title.strip("\"'")

        logger.info(f"Generated title: {title}")
        return {"title": title}

    except Exception as e:
        logger.error(f"Generate title failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/generate-summary")
async def generate_summary(request: GenerateSummaryRequest):
    """
    Generate a short summary of node content for semantic zoom.

    Returns a concise 5-10 word summary suitable for display when zoomed out.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials(request)

    logger.info(f"Generate summary request: content length={len(request.content)}")

    provider = extract_provider(request.model)

    system_prompt = (
        """Generate a very short summary (5-10 words) """
        """for the following content.

Rules:
- Return ONLY the summary text, no quotes or formatting
- Be concise and descriptive
- Capture the main topic or key point
- Use sentence case
- Do not start with "This is about" or similar phrases

Examples:
- "Python decorator patterns for caching"
- "Marketing budget allocation for Q2"
- "Debugging React state management issues"
- "Benefits of microservices architecture"
"""
    )

    try:
        kwargs = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": f"Summarize this content:\n\n{request.content[:2000]}",  # noqa: E501
                },
            ],
            "temperature": 0.5,
            "max_tokens": 30,
        }
        apply_helper_reasoning_limits(kwargs)

        api_key = get_api_key_for_provider(provider, request.api_key)
        if api_key:
            kwargs["api_key"] = api_key

        if request.base_url:
            kwargs["base_url"] = request.base_url

        kwargs = prepare_copilot_openai_request(kwargs, request.model, api_key)

        response = await litellm.acompletion(**kwargs)
        content = response.choices[0].message.content

        # Handle None or empty content from LLM
        if not content:
            logger.warning("LLM returned empty content for summary, using fallback")
            # Return fallback instead of raising error
            fallback = " ".join(request.content[:100].split()[:8])
            return {"summary": fallback + "..." if len(fallback) >= 50 else fallback}

        summary = content.strip()

        # Clean up any quotes or extra formatting
        summary = summary.strip("\"'")

        # Final check for empty summary after cleanup
        if not summary:
            logger.warning("Summary is empty after cleanup, using fallback")
            # Return fallback instead of raising error
            fallback = " ".join(request.content[:100].split()[:8])
            return {"summary": fallback + "..." if len(fallback) >= 50 else fallback}

        logger.info(f"Generated summary: {summary}")
        return {"summary": summary}

    except litellm.APIConnectionError as e:
        # Handle Gemini MAX_TOKENS bug in LiteLLM
        error_str = str(e).lower()
        if "max_tokens" in error_str or "finishreason" in error_str:
            logger.warning(
                f"Gemini MAX_TOKENS parsing error (LiteLLM bug): {e}. "
                "Using fallback summary."
            )
            # Return a fallback: use first few words of content
            fallback = " ".join(request.content[:100].split()[:8])
            return {"summary": fallback + "..." if len(fallback) >= 50 else fallback}
        # Re-raise other APIConnectionErrors
        raise

    except Exception as e:
        logger.error(f"Generate summary failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e)) from e


# --- Committee Endpoint ---


def get_api_key_for_model(model: str, api_keys: dict[str, str]) -> str | None:
    """Get the API key for a model from the api_keys dict."""
    provider = extract_provider(model)
    # Map provider names to storage keys
    provider_map = {
        "openai": "openai",
        "anthropic": "anthropic",
        "gemini": "google",
        "google": "google",
        "groq": "groq",
        "github": "github",
        "github_copilot": "github_copilot",
        "ollama": None,  # Ollama doesn't need API key
        "ollama_chat": None,
    }
    key_name = provider_map.get(provider.lower())
    if key_name:
        return api_keys.get(key_name)
    return None


async def stream_single_opinion(
    index: int,
    model: str,
    question: str,
    context: list[dict],
    api_key: str | None,
    base_url: str | None,
    queue: asyncio.Queue,
    trace_metadata: dict | None = None,
):
    """Stream a single committee member's opinion to the queue."""
    try:
        # Send start event
        await queue.put(
            {"event": "opinion_start", "data": {"index": index, "model": model}}
        )

        system_prompt = (
            """You are a committee member providing your independent opinion. """
            """Analyze the question thoughtfully and provide your perspective. """
            """Be specific and substantive in your response."""
        )

        messages = [{"role": "system", "content": system_prompt}]

        # Add conversation context
        for msg in context:
            messages.append({"role": msg["role"], "content": msg["content"]})

        # Add the question
        messages.append({"role": "user", "content": question})

        kwargs = {
            "model": model,
            "messages": messages,
            "temperature": 0.7,
            "stream": True,
            "metadata": {
                **(trace_metadata or {"endpoint": "committee"}),
                "phase": "opinion",
                "committee_index": index,
                "model": model,
            },
        }

        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            kwargs["base_url"] = base_url

        kwargs = prepare_copilot_openai_request(kwargs, model, api_key)

        response = await litellm.acompletion(**kwargs)
        full_content = ""

        async for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                content = chunk.choices[0].delta.content
                full_content += content
                await queue.put(
                    {
                        "event": "opinion_chunk",
                        "data": {"index": index, "content": content},
                    }
                )

        await queue.put(
            {
                "event": "opinion_done",
                "data": {"index": index, "full_content": full_content},
            }
        )

        return full_content

    except Exception as e:
        logger.error(f"Opinion {index} failed: {e}")
        await queue.put(
            {"event": "opinion_error", "data": {"index": index, "error": str(e)}}
        )
        return None


async def stream_single_review(
    reviewer_index: int,
    reviewer_model: str,
    question: str,
    opinions: list[dict],  # {"index": int, "model": str, "content": str}
    api_key: str | None,
    base_url: str | None,
    queue: asyncio.Queue,
    trace_metadata: dict | None = None,
):
    """Stream a single committee member's review of other opinions."""
    try:
        await queue.put(
            {
                "event": "review_start",
                "data": {"reviewer_index": reviewer_index, "model": reviewer_model},
            }
        )

        # Build the review prompt with anonymized opinions
        other_opinions = [op for op in opinions if op["index"] != reviewer_index]
        opinions_text = "\n\n".join(
            [
                f"**Opinion {chr(65 + i)}:**\n{op['content']}"
                for i, op in enumerate(other_opinions)
            ]
        )

        system_prompt = (
            """You are reviewing and ranking other committee members' opinions. """
            """For each opinion, briefly comment on its strengths and weaknesses. """
            """Then rank them from best to worst with a brief justification. """
            """Be constructive and specific in your critique."""
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"""Question: {question}

Here are the other committee members' opinions:

{opinions_text}

Please review and rank these opinions.""",
            },
        ]

        kwargs = {
            "model": reviewer_model,
            "messages": messages,
            "temperature": 0.5,
            "stream": True,
            "metadata": {
                **(trace_metadata or {"endpoint": "committee"}),
                "phase": "review",
                "reviewer_index": reviewer_index,
                "model": reviewer_model,
            },
        }

        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            kwargs["base_url"] = base_url

        kwargs = prepare_copilot_openai_request(kwargs, reviewer_model, api_key)

        response = await litellm.acompletion(**kwargs)
        full_content = ""

        async for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                content = chunk.choices[0].delta.content
                full_content += content
                await queue.put(
                    {
                        "event": "review_chunk",
                        "data": {"reviewer_index": reviewer_index, "content": content},
                    }
                )

        await queue.put(
            {
                "event": "review_done",
                "data": {
                    "reviewer_index": reviewer_index,
                    "full_content": full_content,
                },
            }
        )

        return full_content

    except Exception as e:
        logger.error(f"Review {reviewer_index} failed: {e}")
        await queue.put(
            {
                "event": "review_error",
                "data": {"reviewer_index": reviewer_index, "error": str(e)},
            }
        )
        return None


@app.post("/api/committee")
async def committee(request: CommitteeRequest):
    """
    Run an LLM committee to answer a question.

    Multiple models respond in parallel, optionally review each other's
    responses, then a chairman model synthesizes the final answer.

    Returns an SSE stream with opinion, review, and synthesis events.
    """
    # Inject admin credentials if in admin mode
    inject_admin_credentials_committee(request)

    logger.info(
        f"Committee request: question='{request.question[:50]}...', "
        f"models={request.models}, chairman={request.chairman_model}, "
        f"include_review={request.include_review}"
    )

    # Validate request
    if len(request.models) < 2:
        raise HTTPException(
            status_code=400, detail="At least 2 committee models required"
        )
    if len(request.models) > 5:
        raise HTTPException(
            status_code=400, detail="Maximum 5 committee models allowed"
        )

    # Build base trace metadata once; opinion/review/synthesis all share it
    base_md = _trace_metadata("committee", request)

    async def generate():
        try:
            # Convert context messages to dicts
            context = [{"role": m.role, "content": m.content} for m in request.context]

            # Phase 1: Gather opinions in parallel
            queue: asyncio.Queue = asyncio.Queue()
            opinion_tasks = []

            for i, model in enumerate(request.models):
                api_key = get_api_key_for_model(model, request.api_keys)
                task = asyncio.create_task(
                    stream_single_opinion(
                        index=i,
                        model=model,
                        question=request.question,
                        context=context,
                        api_key=api_key,
                        base_url=request.base_url,
                        queue=queue,
                        trace_metadata=base_md,
                    )
                )
                opinion_tasks.append(task)

            # Stream events from queue while tasks are running
            opinions_done = 0
            opinions = {}  # index -> {"model": str, "content": str}

            while opinions_done < len(request.models):
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=0.1)
                    yield {"event": event["event"], "data": json.dumps(event["data"])}

                    if event["event"] == "opinion_done":
                        opinions_done += 1
                        idx = event["data"]["index"]
                        opinions[idx] = {
                            "index": idx,
                            "model": request.models[idx],
                            "content": event["data"]["full_content"],
                        }
                    elif event["event"] == "opinion_error":
                        opinions_done += 1

                except TimeoutError:
                    # Check if all tasks are done
                    if all(task.done() for task in opinion_tasks):
                        # Drain remaining queue events
                        while not queue.empty():
                            event = await queue.get()
                            yield {
                                "event": event["event"],
                                "data": json.dumps(event["data"]),
                            }
                            if event["event"] == "opinion_done":
                                idx = event["data"]["index"]
                                opinions[idx] = {
                                    "index": idx,
                                    "model": request.models[idx],
                                    "content": event["data"]["full_content"],
                                }
                        break
                    continue

            # Wait for all opinion tasks to complete
            await asyncio.gather(*opinion_tasks, return_exceptions=True)

            # Phase 2: Reviews (if enabled)
            reviews = {}
            if request.include_review and len(opinions) > 1:
                review_queue: asyncio.Queue = asyncio.Queue()
                review_tasks = []
                opinions_list = list(opinions.values())

                for i, model in enumerate(request.models):
                    if i not in opinions:
                        continue  # Skip failed opinions
                    api_key = get_api_key_for_model(model, request.api_keys)
                    task = asyncio.create_task(
                        stream_single_review(
                            reviewer_index=i,
                            reviewer_model=model,
                            question=request.question,
                            opinions=opinions_list,
                            api_key=api_key,
                            base_url=request.base_url,
                            queue=review_queue,
                            trace_metadata=base_md,
                        )
                    )
                    review_tasks.append(task)

                # Stream review events
                reviews_done = 0
                expected_reviews = len(
                    [i for i in range(len(request.models)) if i in opinions]
                )

                while reviews_done < expected_reviews:
                    try:
                        event = await asyncio.wait_for(review_queue.get(), timeout=0.1)
                        yield {
                            "event": event["event"],
                            "data": json.dumps(event["data"]),
                        }

                        if event["event"] == "review_done":
                            reviews_done += 1
                            idx = event["data"]["reviewer_index"]
                            reviews[idx] = event["data"]["full_content"]
                        elif event["event"] == "review_error":
                            reviews_done += 1

                    except TimeoutError:
                        if all(task.done() for task in review_tasks):
                            while not review_queue.empty():
                                event = await review_queue.get()
                                yield {
                                    "event": event["event"],
                                    "data": json.dumps(event["data"]),
                                }
                                if event["event"] == "review_done":
                                    idx = event["data"]["reviewer_index"]
                                    reviews[idx] = event["data"]["full_content"]
                            break
                        continue

                await asyncio.gather(*review_tasks, return_exceptions=True)

            # Phase 3: Chairman synthesis
            yield {
                "event": "synthesis_start",
                "data": json.dumps({"model": request.chairman_model}),
            }

            # Build synthesis prompt
            opinions_text = "\n\n".join(
                [
                    f"**{opinions[i]['model']}:**\n{opinions[i]['content']}"
                    for i in sorted(opinions.keys())
                ]
            )

            reviews_text = ""
            if reviews:
                reviews_text = "\n\n**Reviews:**\n" + "\n\n".join(
                    [
                        f"*Review by {request.models[i]}:*\n{reviews[i]}"
                        for i in sorted(reviews.keys())
                    ]
                )

            synthesis_prompt = (
                f"""You are the chairman synthesizing """
                f"""the committee's responses.

Question: {request.question}

**Committee Opinions:**

{opinions_text}
{reviews_text}

Please synthesize these perspectives into a comprehensive, balanced answer.
Highlight areas of agreement and note any significant disagreements.
Provide your own assessment of the most accurate and helpful response."""
            )

            chairman_api_key = get_api_key_for_model(
                request.chairman_model, request.api_keys
            )

            kwargs = {
                "model": request.chairman_model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a chairman synthesizing committee opinions "
                            "into a final, comprehensive answer."
                        ),
                    },
                    {"role": "user", "content": synthesis_prompt},
                ],
                "temperature": 0.5,
                "stream": True,
                "metadata": {
                    **base_md,
                    "phase": "synthesis",
                    "model": request.chairman_model,
                },
            }

            if chairman_api_key:
                kwargs["api_key"] = chairman_api_key
            if request.base_url:
                kwargs["base_url"] = request.base_url

            kwargs = prepare_copilot_openai_request(
                kwargs, request.chairman_model, chairman_api_key
            )

            response = await litellm.acompletion(**kwargs)
            synthesis_content = ""

            async for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content:
                    content = chunk.choices[0].delta.content
                    synthesis_content += content
                    yield {
                        "event": "synthesis_chunk",
                        "data": json.dumps({"content": content}),
                    }

            yield {
                "event": "synthesis_done",
                "data": json.dumps({"full_content": synthesis_content}),
            }
            yield {"event": "done", "data": ""}

        except Exception as e:
            logger.error(f"Committee failed: {e}")
            logger.error(traceback.format_exc())
            yield {"event": "error", "data": json.dumps({"message": str(e)})}

    return EventSourceResponse(generate())


# --- WebRTC Signaling Server ---
# Compatible with y-webrtc signaling protocol
# Stateless, room-based peer discovery for local-first multiplayer


class SignalingConnectionManager:
    """
    Manages WebSocket connections for WebRTC signaling.

    This is a stateless, in-memory implementation that:
    - Groups connections by topic (room ID)
    - Relays messages between peers in the same topic
    - Automatically cleans up when connections close
    - Compatible with y-webrtc's signaling protocol
    """

    def __init__(self):
        # topic -> set of websockets
        self.topics: dict[str, set[WebSocket]] = {}
        # websocket -> set of subscribed topics
        self.subscriptions: dict[WebSocket, set[str]] = {}

    async def connect(self, websocket: WebSocket):
        """Accept a new WebSocket connection."""
        await websocket.accept()
        self.subscriptions[websocket] = set()
        logger.info(f"Signaling: New connection, total={len(self.subscriptions)}")

    def disconnect(self, websocket: WebSocket):
        """Clean up when a connection closes."""
        # Remove from all subscribed topics
        topics_to_check = self.subscriptions.get(websocket, set()).copy()
        for topic in topics_to_check:
            if topic in self.topics:
                self.topics[topic].discard(websocket)
                if not self.topics[topic]:
                    del self.topics[topic]
                    logger.debug(f"Signaling: Topic '{topic}' removed (empty)")

        # Remove subscription record
        self.subscriptions.pop(websocket, None)
        logger.info(f"Signaling: Connection closed, total={len(self.subscriptions)}")

    def subscribe(self, websocket: WebSocket, topics: list[str]):
        """Subscribe a connection to topics."""
        for topic in topics:
            if topic not in self.topics:
                self.topics[topic] = set()
            self.topics[topic].add(websocket)
            self.subscriptions[websocket].add(topic)
            peer_count = len(self.topics[topic])
            logger.debug(f"Signaling: Subscribed to '{topic}', peers={peer_count}")

    def unsubscribe(self, websocket: WebSocket, topics: list[str]):
        """Unsubscribe a connection from topics."""
        for topic in topics:
            if topic in self.topics:
                self.topics[topic].discard(websocket)
                if not self.topics[topic]:
                    del self.topics[topic]
            if websocket in self.subscriptions:
                self.subscriptions[websocket].discard(topic)

    async def broadcast(self, topic: str, message: dict, exclude: WebSocket):
        """Broadcast a message to all peers in a topic except the sender."""
        if topic not in self.topics:
            return

        peers = self.topics[topic]
        message["clients"] = len(peers)

        disconnected = []
        for peer in peers:
            if peer == exclude:
                continue
            try:
                await peer.send_json(message)
            except Exception:
                disconnected.append(peer)

        # Clean up disconnected peers
        for peer in disconnected:
            self.disconnect(peer)

    def get_peer_count(self, topic: str) -> int:
        """Get number of peers in a topic."""
        return len(self.topics.get(topic, set()))


# Singleton connection manager
signaling_manager = SignalingConnectionManager()


@app.websocket("/signal")
async def signaling_endpoint(websocket: WebSocket):
    """
    WebRTC signaling endpoint compatible with y-webrtc.

    Protocol:
    - subscribe: {"type": "subscribe", "topics": ["room-id"]}
    - unsubscribe: {"type": "unsubscribe", "topics": ["room-id"]}
    - publish: {"type": "publish", "topic": "room-id", ...}
    - ping: {"type": "ping"} -> responds with {"type": "pong"}

    The server relays publish messages to all other peers in the same topic.
    No message content is stored - purely ephemeral relay.
    """
    await signaling_manager.connect(websocket)

    try:
        while True:
            try:
                data = await websocket.receive_json()
            except Exception:
                # Connection closed or invalid JSON
                break

            msg_type = data.get("type")

            if msg_type == "subscribe":
                topics = data.get("topics", [])
                if isinstance(topics, list):
                    signaling_manager.subscribe(websocket, topics)

            elif msg_type == "unsubscribe":
                topics = data.get("topics", [])
                if isinstance(topics, list):
                    signaling_manager.unsubscribe(websocket, topics)

            elif msg_type == "publish":
                topic = data.get("topic")
                if topic:
                    await signaling_manager.broadcast(topic, data, exclude=websocket)

            elif msg_type == "ping":
                try:
                    await websocket.send_json({"type": "pong"})
                except Exception:
                    break

    except WebSocketDisconnect:
        pass
    finally:
        signaling_manager.disconnect(websocket)


@app.get("/api/signaling/status")
async def signaling_status():
    """
    Get current signaling server status.

    Returns topic counts for monitoring. No sensitive data exposed.
    """
    return {
        "status": "ok",
        "connections": len(signaling_manager.subscriptions),
        "topics": len(signaling_manager.topics),
        "topic_sizes": {
            topic: len(peers) for topic, peers in signaling_manager.topics.items()
        },
    }


# =============================================================================
# Artifacts API (requires Firebase Auth)
# =============================================================================


@app.get("/api/artifacts")
async def list_artifacts(request: Request, type: str | None = None):
    """List the authenticated user's artifacts."""
    uid = getattr(request.state, "uid", None)
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    store = get_artifact_store()
    if not store:
        raise HTTPException(status_code=503, detail="Artifact store not available")

    return store.list_artifacts(uid, type_filter=type)


@app.get("/api/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str, request: Request):
    """Get a single artifact by ID for the authenticated user."""
    uid = getattr(request.state, "uid", None)
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    store = get_artifact_store()
    if not store:
        raise HTTPException(status_code=503, detail="Artifact store not available")

    artifact = store.get_artifact(uid, artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail="Artifact not found")

    return artifact

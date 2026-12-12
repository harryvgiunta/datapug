"""DataPug AI runtime: OMP agent orchestration and stateless OpenAI-compatible utilities."""

from .client import AIConfig, AIError, AIUsage, CredentialEcho, complete_once, discover_models
from .runtime import OmpSessionRuntime

__all__ = [
    "AIConfig",
    "AIError",
    "AIUsage",
    "CredentialEcho",
    "OmpSessionRuntime",
    "complete_once",
    "discover_models",
]

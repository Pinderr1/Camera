"""Interactive Guardian (Phase 2): the owner's phone app talking with the Sentinel
Brain. Off by default (`interactive.enabled`, which needs `brain.enabled`).
See docs/interactive.md. The core (settings, devices, outbox, push,
conversation, service) is standard library only; `routes` is the FastAPI edge."""

from .settings import InteractiveSettings, validate_interactive

__all__ = ["InteractiveSettings", "validate_interactive"]

"""Sentinel Brain: perception -> context -> identity evidence -> memory -> reasoning ->
recommendation -> owner feedback, shared by every Sentinel device (docs/brain.md).

Off by default (`brain.enabled`). The core (contracts, routine, identity_fusion,
presence, expectations, reasoning, questions, preferences, memory, service) is
standard library only; `routes` is the FastAPI edge."""

from .settings import BrainSettings, validate_brain

__all__ = ["BrainSettings", "validate_brain"]

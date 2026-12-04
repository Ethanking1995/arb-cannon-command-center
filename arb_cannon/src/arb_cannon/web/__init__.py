"""Arb Cannon v2.0 FastAPI web terminal package (127.0.0.1:8088, HITL only)."""

from __future__ import annotations

from arb_cannon.web.app import app, create_app, main

__all__ = ["app", "create_app", "main"]

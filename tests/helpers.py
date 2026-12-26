"""Shared helpers for network-free provider tests."""

from unittest.mock import AsyncMock, MagicMock


def response_context(payload: object) -> MagicMock:
    """Return an HTTP response context without opening a connection."""
    response = MagicMock(status=200, headers={})
    response.json = AsyncMock(return_value=payload)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context

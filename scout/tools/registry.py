"""Source-controlled registration for read-only research. No discovery or runtime loading."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

import httpx


def schema(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    required = list(properties) if required is None else required
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


@dataclass(frozen=True)
class Reader:
    """Only GET on the task client. Trusted Python code, not a sandbox."""
    get: Callable[..., httpx.Response]


@dataclass(frozen=True)
class ResearchTool:
    schema: dict
    handler: Callable[[Reader, dict], dict]
    subtasks: bool = False
    log_search: bool = False

    @property
    def name(self) -> str:
        return self.schema["function"]["name"]


def register(tools: Iterable[ResearchTool], *, reserved: set[str]) -> Mapping[str, ResearchTool]:
    """Build once, in declaration order. Never let a definition replace another dispatcher."""
    registered = {}
    for tool in tools:
        name = tool.name
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise ValueError(f"Invalid research tool name {name!r}")
        if name in reserved or name in registered:
            raise ValueError(f"Duplicate or reserved research tool name {name!r}")
        if not callable(tool.handler):
            raise TypeError(f"Missing research handler for {name}")
        registered[name] = tool
    return MappingProxyType(registered)

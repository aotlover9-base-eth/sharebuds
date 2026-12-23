"""Shared data models for the command line and future window."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Device:
    """An available physical audio output with a stable user-facing ID."""

    id: str
    name: str
    node_name: str
    kind: str
    card: str | None = None
    profile: str | None = None
    codec: str | None = None
    battery: int | None = None

"""Reading a frame from ``GET /api/frames``, whichever server it came from.

v1 has ``ip``, ``agent_url`` and ``agent_version``. v2 has an ``agent`` object
instead, which is null until an agent has been enrolled, and its ``name`` can
be null too.
"""
from __future__ import annotations


def has_agent(frame: dict) -> bool:
    """Whether the frame has an agent, connected or not."""
    return bool(frame.get("agent") or frame.get("agent_url"))


def agent_connected(frame: dict) -> bool:
    """Whether the agent can be reached. v1 doesn't say, so there: has one."""
    if "agent" in frame:
        return bool(frame["agent"] and frame["agent"].get("connected"))
    return has_agent(frame)


def agent_version(frame: dict) -> str | None:
    if "agent" in frame:
        return frame["agent"].get("version") if frame["agent"] else None
    return frame.get("agent_version")


def frame_name(frame: dict) -> str:
    """The frame's name, or what the FrameIT admin UI shows without one."""
    return (
        frame.get("name")
        or frame.get("ip")
        or (frame.get("agent") or {}).get("hostname")
        or f"Frame {frame['id']}"
    )

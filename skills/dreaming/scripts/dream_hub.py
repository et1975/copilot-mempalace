"""MemPalace hub transport. Never fall back to opening a local collection."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class HubResult:
    handled: bool
    value: dict | None
    unknown_outcome: bool


def palace_path() -> str:
    if path := os.environ.get("MEMPALACE_PALACE_PATH"):
        return path
    from mempalace.config import MempalaceConfig

    return str(MempalaceConfig().palace_path)


def hub_call(tool: str, args: dict, *, palace: str | None = None,
             timeout: float = 5.0) -> HubResult:
    from mempalace.hub_client import forward_tool_call

    handled, value = forward_tool_call(
        palace if palace is not None else palace_path(), tool, args, timeout=timeout,
    )
    return HubResult(handled, value, handled and value is None)

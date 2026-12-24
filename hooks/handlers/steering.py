"""Opt-in, parent-only estimate notifications."""
from _hooklib.budget import Deadline
from _hooklib.payload import Payload
from dispatch import BUDGET_MS, Handler
import task_steering


def run(payload: Payload, config: dict, deadline: Deadline) -> str | None:
    event = task_steering.normalize(payload.data)
    return task_steering.steer(event, task_steering.parse_config(config),
                               failure=payload.event == "post_tool_failure", deadline=deadline)


HANDLER = Handler("steering", frozenset(BUDGET_MS["steering"]), None,
                  BUDGET_MS["steering"], "inline", run)

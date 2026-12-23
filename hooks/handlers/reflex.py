"""Run the standalone recall audit in the dispatcher's pre-tool slot."""
from importlib import import_module

from dispatch import BUDGET_MS, Handler


_audit = import_module("palace-reflex").audit


def run(payload, config, deadline):
    if deadline.remaining_ms():
        return _audit(payload.session_id or "", payload.tool_name, payload.tool_args)


HANDLER = Handler("reflex", frozenset(BUDGET_MS["reflex"]), None, BUDGET_MS["reflex"],
                  "inline", run)

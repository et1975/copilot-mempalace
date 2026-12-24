"""Forward lifecycle events to the transcript adapter in the save process group."""
import json
import subprocess
import sys
import time

import copilot_transcript
from dispatch import BUDGET_MS, EXIT_RESERVE_MS, Handler


_EVENTS = {"agent_stop": "Stop", "pre_compact": "PreCompact", "session_end": "SessionEnd"}


def run(payload, config, deadline):
    data = dict(payload.data, session_id=payload.session_id)
    if not copilot_transcript.map_hook(data.get("hook_event_name")):
        data["hook_event_name"] = _EVENTS[payload.event]
    if "transcriptPath" in data and "transcript_path" not in data:
        data["transcript_path"] = data["transcriptPath"]

    # The stdlib adapter still records skips and unavailable-interpreter failures.
    # Only an explicit MEMPALACE_PYTHON can launch the actual capture worker.
    interpreter = copilot_transcript._mempalace_python() or sys.executable
    # Leave time to persist a timeout receipt before the dispatcher kills the group.
    limit = time.monotonic() + (deadline.remaining_ms() - EXIT_RESERVE_MS) / 1000
    subprocess.run([interpreter, copilot_transcript.__file__, "--deadline", str(limit)],
                   input=json.dumps(data).encode(), stdout=subprocess.DEVNULL, check=True)


HANDLER = Handler("save", frozenset(_EVENTS), None, BUDGET_MS["save"], "subprocess", run)

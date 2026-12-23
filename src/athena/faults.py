"""Fault-injection hook used by the crash-resume test. A no-op unless ATHENA_FAULT_HOLD_AFTER_TOOL is set."""

from __future__ import annotations

import logging
import time

from athena.config import Settings

log = logging.getLogger(__name__)


def hold_after_tool(tool_name: str, settings: Settings) -> None:
    """Pause after a tool's side effect has committed and before the graph checkpoints the step.

    This is the worst moment for a worker to die: the effect exists but the checkpoint does not know it.
    The test kills the worker during this pause and checks that the resumed run does not repeat the effect.
    """
    if settings.fault_hold_after_tool and settings.fault_hold_after_tool == tool_name:
        log.warning("fault injection: holding %.0fs after %s committed", settings.fault_hold_seconds, tool_name)
        time.sleep(settings.fault_hold_seconds)

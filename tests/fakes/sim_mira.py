"""The ``mira`` command with its timers shortened, for the end-to-end simulation.

Polling and resuming otherwise wait 20 and 30 seconds per round; nothing else is
changed.
"""

from __future__ import annotations

from mira.cli import main
from mira.platforms import review_jobs
from mira.platforms.github import poller

_TICK = 0.3
_step = poller.Poller.step


async def _quick_step(self: poller.Poller) -> float:
    return min(await _step(self), _TICK)


poller.Poller.step = _quick_step
review_jobs.resume_loop.__defaults__ = (_TICK,)

if __name__ == "__main__":
    main()

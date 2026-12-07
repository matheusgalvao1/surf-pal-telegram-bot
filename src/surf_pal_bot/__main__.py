"""Entry point: `surf-pal-bot` or `python -m surf_pal_bot`."""

from __future__ import annotations

import asyncio
import faulthandler

from .bot import BOOT_TIMEOUT_SECONDS, run, setup_logging
from .config import Settings


def main() -> None:
    # Arm this before anything else that could hang. A wedged boot used to be
    # indistinguishable from a dead machine: no logs, no port, no crash. Now it
    # dumps every thread's stack to stderr and exits, so `fly logs` says where.
    faulthandler.dump_traceback_later(BOOT_TIMEOUT_SECONDS, exit=True)
    setup_logging()
    try:
        asyncio.run(run(Settings()))
    finally:
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    main()

"""Entry point: `surf-pal-bot` or `python -m surf_pal_bot`."""

from __future__ import annotations

import asyncio

from .bot import run, setup_logging
from .config import Settings


def main() -> None:
    setup_logging()
    asyncio.run(run(Settings()))


if __name__ == "__main__":
    main()

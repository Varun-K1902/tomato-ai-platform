"""Restarts a frozen gateway.

One endless calculation would stop every request, including the health check. Docker only restarts a program that
exits, so we make a frozen one exit. The timer runs outside Python, so it works even when Python itself is stuck.
"""
import asyncio
import faulthandler

FROZEN_SECONDS = 20


async def exit_if_frozen() -> None:
    try:
        while True:
            # Starting the timer again cancels the old one. If we are stuck and never get here, it logs where and exits.
            faulthandler.dump_traceback_later(FROZEN_SECONDS, exit=True)
            await asyncio.sleep(FROZEN_SECONDS / 4)
    finally:
        faulthandler.cancel_dump_traceback_later()

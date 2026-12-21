"""Bounded work with FIFO ordering for overlapping resources."""

import asyncio
import logging
import time
from collections import Counter

logger = logging.getLogger(__name__)
stats = Counter()


async def run_ordered(jobs, worker, *, limit, name):
    """Each job is (value, resource keys). Waiting on a sibling uses no worker slot."""
    semaphore = asyncio.Semaphore(limit)
    tails = {}
    tasks = []

    async def run(value, predecessors):
        stats[name + "_waiting"] += 1
        try:
            for previous in predecessors:
                await previous
            await semaphore.acquire()
        finally:
            stats[name + "_waiting"] -= 1
        stats[name + "_active"] += 1
        start = time.monotonic()
        try:
            await worker(value)
        finally:
            semaphore.release()
            stats[name + "_active"] -= 1
            stats[name + "_processed"] += 1
            stats[name + "_total_ms"] += round((time.monotonic() - start) * 1000)

    try:
        for value, keys in jobs:
            task = asyncio.create_task(run(value, {tails[key] for key in keys if key in tails}))
            tasks.append(task)
            for key in keys:
                tails[key] = task
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def monitor_lag():
    loop = asyncio.get_running_loop()
    while True:
        due = loop.time() + 1
        await asyncio.sleep(1)
        lag = max(0, round((loop.time() - due) * 1000))
        stats["loop_lag_ms"] = lag
        stats["loop_peak_ms"] = max(stats["loop_peak_ms"], lag)
        if lag >= 250:
            logger.warning("Event loop delayed by %d ms", lag)

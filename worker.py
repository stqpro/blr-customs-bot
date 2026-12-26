import argparse
import asyncio
import logging
import os
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter

import db
from api import BorderAPI
from runtime import configure, heartbeat


def notification_text(row):
    car = row["vehicle_regnum"]
    return {
        "called": f"🟢 Автомобиль {car} вызван в пункт пропуска!",
        "cancelled": f"🔴 Очередь для автомобиля {car} была аннулирована.",
        "position": f"🔔 Автомобиль {car} переместился на позицию {row['position']}.",
        "left": f"🎉 Автомобиль {car} покинул очередь!",
    }[row["event"]]


async def deliver(filename, bot):
    messages = db.pending(filename)
    for row in messages:
        try:
            await bot.send_message(row["telegram_id"], notification_text(row))
        except TelegramForbiddenError:
            db.acknowledge(filename, row["id"], blocked=True)
        except TelegramRetryAfter as exc:
            logging.warning("Telegram rate limit, retry in %d s", exc.retry_after)
            return exc.retry_after
        except (TelegramAPIError, TimeoutError) as exc:
            logging.warning("Notification deferred: %s", type(exc).__name__)
        else:
            db.acknowledge(filename, row["id"])
    return 0


async def poll_queues(filename, api):
    checkpoints = db.active_checkpoints(filename)
    successful = 0
    for checkpoint_id in checkpoints:
        try:
            snapshot = await api.queue(checkpoint_id)
        except Exception as exc:
            logging.error("Queue request failed: %s", type(exc).__name__)
            snapshot = None
        try:
            db.apply_snapshot(filename, checkpoint_id, snapshot)
            if snapshot is not None:
                successful += 1
                logging.info("Checkpoint %s updated, complete categories: %s",
                             checkpoint_id, sorted(snapshot.complete_types))
        except Exception as exc:
            logging.error("Checkpoint update failed: %s", type(exc).__name__)
    logging.info("Checkpoints updated: %d/%d", successful, len(checkpoints))
    return successful == len(checkpoints)


async def dry_run(filename, api):
    """Check remote data against a temporary copy. Never open a Telegram session."""
    checkpoints = await api.checkpoints()
    if checkpoints is None:
        return False
    logging.info("Checkpoint directory: %d entries", len(checkpoints))
    with TemporaryDirectory() as directory:
        copy = Path(directory) / "preview.db"
        if Path(filename).is_file():
            with db.connection(filename) as source, db.connection(copy) as target:
                source.backup(target)
        db.init_database(copy)
        if not db.active_checkpoints(copy):
            sample = next((cp for cp in checkpoints if cp.count_all), None)
            if sample is None:
                logging.warning("No active queues available to verify monitoring")
                return False
            result = await api.queue(sample.id)
            if result is None:
                return False
            logging.info("Sample queue complete categories: %s", sorted(result.complete_types))
            return True
        success = await poll_queues(copy, api)
        logging.info("Pending notifications by type: %s",
                     dict(Counter(row["event"] for row in db.pending(copy))))
        return success


async def run_worker(*, preview=False):
    if preview:
        filename = configure("API_TOKEN")
        async with aiohttp.ClientSession() as session:
            if not await dry_run(filename, BorderAPI(session)):
                raise SystemExit(1)
        return
    filename = configure()
    interval = int(os.getenv("UPDATE_INTERVAL_SECONDS", "120"))
    if interval < 1:
        raise ValueError("UPDATE_INTERVAL_SECONDS must be positive")
    db.init_database(filename)
    async with Bot(token=os.environ["TELEGRAM_BOT_TOKEN"]) as bot, aiohttp.ClientSession() as session:
        api = BorderAPI(session)
        retry_at = 0
        while True:
            try:
                updated = await poll_queues(filename, api)
                if time.monotonic() >= retry_at:
                    delay = await deliver(filename, bot)
                    retry_at = time.monotonic() + delay
                if updated:
                    heartbeat()
            except Exception as exc:
                logging.error("Worker cycle failed: %s", type(exc).__name__)
            await asyncio.sleep(interval)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    asyncio.run(run_worker(preview=parser.parse_args().dry_run))

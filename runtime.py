import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

HEARTBEAT = Path("/tmp/heartbeat")


def configure(*required):
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    # Framework debug/error messages can contain full URLs and Telegram updates.
    for name in ("aiogram", "aiohttp", "redis"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    for name in ("TELEGRAM_BOT_TOKEN", "API_URL", "MONITORING_TOKEN", *required):
        if not os.getenv(name, "").strip():
            raise RuntimeError(f"Missing configuration: {name}")
    return os.getenv("DB_FILENAME", "/sqlite_data/bot.db")


def heartbeat():
    HEARTBEAT.touch()


if __name__ == "__main__":
    limit = int(os.getenv("UPDATE_INTERVAL_SECONDS", "120")) + 180
    sys.exit(0 if HEARTBEAT.exists() and time.time() - HEARTBEAT.stat().st_mtime < limit else 1)

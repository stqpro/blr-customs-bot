import os
import sys
import sqlite3
import asyncio
import logging
import logging.handlers
from collections import defaultdict
from dotenv import load_dotenv
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from db import get_vehicles_in_queue, init_database

def setup_logging():
    """Configures logging to both console and a rotating file."""
    log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    
    # File handler
    log_file = "/logs/bot.log"
    file_handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8'
    )
    file_handler.setFormatter(log_formatter)
    file_handler.setLevel(logging.DEBUG)

    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(log_formatter)
    console_handler.setLevel(logging.INFO)

    # Root logger
    # Remove existing handlers to avoid duplicate logs
    root_logger = logging.getLogger()
    if root_logger.handlers:
        root_logger.handlers.clear()
        
    root_logger.setLevel(logging.DEBUG) # Set root logger to the lowest level
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

async def run_worker():
    """Main worker function to check for status/position changes and notify users."""
    load_dotenv()
    setup_logging()

    # --- Get config from .env ---
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    update_interval = int(os.getenv("UPDATE_INTERVAL_SECONDS", 120))
    

    if not bot_token: # Only check bot_token now
        logging.critical("Missing critical environment variables: TELEGRAM_BOT_TOKEN")
        sys.exit(1)

    # Ensure DB is initialized and migrated
    init_database(db_filename)

    bot = Bot(token=bot_token)
    logging.info("Worker started.")

    while True:
        try:
            conn = sqlite3.connect(db_filename)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM trackings WHERE is_active = 1")
            active_trackings = cursor.fetchall()

            if not active_trackings:
                logging.info("No active trackings. Sleeping...")
                conn.close()
                await asyncio.sleep(update_interval)
                continue

            trackings_by_checkpoint = defaultdict(list)
            for tracking in active_trackings:
                trackings_by_checkpoint[tracking['checkpoint_id']].append(tracking)

            for checkpoint_id, trackings in trackings_by_checkpoint.items():
                logging.info(f"Checking checkpoint {checkpoint_id} for {len(trackings)} trackings.")
                live_queue = get_vehicles_in_queue(checkpoint_id)

                # If API call fails, live_queue will be None. Skip this checkpoint.
                if live_queue is None:
                    logging.warning(f"Skipping checkpoint {checkpoint_id} due to API error.")
                    continue
                
                live_queue_map = {
                    vehicle['regnum'].upper().replace(" ", "").replace("-", ""): {
                        "pos": vehicle.get('order_id'),
                        "status": vehicle['status'],
                        "regnum": vehicle['regnum']
                    }
                    for vehicle in live_queue
                }

                for tracking in trackings:
                    telegram_id = tracking['telegram_id']
                    last_position = tracking['last_position']
                    last_notified_position = tracking['last_notified_position']
                    # Defensively get last_status, as older rows might not have it
                    last_status = tracking['last_status'] if 'last_status' in tracking.keys() else None
                    tracking_id = tracking['id']
                    
                    normalized_regnum = tracking['vehicle_regnum'].upper().replace(" ", "").replace("-", "")
                    vehicle_info = live_queue_map.get(normalized_regnum)

                    if vehicle_info:
                        # Car is still in the queue
                        new_pos = vehicle_info['pos']
                        new_status = vehicle_info['status']
                        original_regnum = vehicle_info['regnum']

                        # Update last_position on every check
                        cursor.execute("UPDATE trackings SET last_position = ?, last_changed_date = CURRENT_TIMESTAMP WHERE id = ?", (new_pos, tracking_id))
                        conn.commit()

                        # Priority 1: Check for status change
                        if new_status != last_status:
                            notification_text = None
                            if new_status == 3:
                                notification_text = f"🟢 Автомобиль *{original_regnum}* вызван в пункт пропуска!"
                            elif new_status == 9:
                                notification_text = f"🔴 Очередь для автомобиля *{original_regnum}* была аннулирована."
                            
                            if notification_text:
                                try:
                                    await bot.send_message(telegram_id, notification_text, parse_mode="Markdown")
                                    # We only update the status, not deactivating the tracking anymore
                                    cursor.execute("UPDATE trackings SET last_status = ?, last_notified_position = ?, last_changed_date = CURRENT_TIMESTAMP WHERE id = ?", (new_status, new_pos, tracking_id))
                                    conn.commit()
                                    logging.info(f"Notified user {telegram_id} for {original_regnum} of status change to {new_status}")
                                except TelegramAPIError as e:
                                    logging.error(f"Failed to send status change message to {telegram_id}: {e}")
                        
                        # Priority 2: Check for position change (only if status is still 2)
                        elif new_status == 2 and new_pos is not None:
                            # Determine threshold based on current position
                            if new_pos > 100:
                                position_threshold = 100
                            elif new_pos > 50:
                                position_threshold = 20
                            else:
                                position_threshold = 10

                            if last_notified_position is None or abs(new_pos - last_notified_position) >= position_threshold:
                                try:
                                    await bot.send_message(telegram_id, f"🔔 Автомобиль *{original_regnum}* переместился на позицию *{new_pos}*.", parse_mode="Markdown")
                                    cursor.execute("UPDATE trackings SET last_notified_position = ?, last_changed_date = CURRENT_TIMESTAMP WHERE id = ?", (new_pos, tracking_id))
                                    conn.commit()
                                    logging.info(f"Notified user {telegram_id} for {original_regnum} of position change to {new_pos} (threshold: {position_threshold})")
                                except TelegramAPIError as e:
                                    logging.error(f"Failed to send position change message to {telegram_id}: {e}")

                    else:
                        # Car is no longer in the queue
                        try:
                            await bot.send_message(telegram_id, f"🎉 Автомобиль *{tracking['vehicle_regnum']}* покинул очередь!", parse_mode="Markdown")
                            cursor.execute("UPDATE trackings SET is_active = 0 WHERE id = ?", (tracking_id,))
                            conn.commit()
                            logging.info(f"Deactivated tracking for {tracking['vehicle_regnum']} for user {telegram_id}.")
                        except TelegramAPIError as e:
                            logging.error(f"Failed to send deactivation message to {telegram_id}: {e}")

            conn.close()

        except Exception as e:
            logging.error(f"An error occurred in the worker loop: {e}", exc_info=True)
        
        logging.info(f"Worker loop finished. Sleeping for {update_interval} seconds.")
        await asyncio.sleep(update_interval)

if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        logging.info("Worker stopped manually.")
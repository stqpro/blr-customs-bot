import os
import sqlite3
import requests
import logging
import time
from dataclasses import dataclass
from typing import List, Optional

# --- Data Classes ---
# This is still needed for the API response, but not for the DB
@dataclass
class Checkpoint:
    id: str
    name: str
    address: str
    phone: str
    count_all: int
    count_car: int
    count_truck: int
    count_bus: int
    count_motorcycle: int

    @classmethod
    def from_dict(cls, data: dict):
        return cls(
            id=data.get("id"),
            name=data.get("name"),
            address=data.get("address"),
            phone=data.get("phone"),
            count_all=data.get("countAll"),
            count_car=data.get("countCar"),
            count_truck=data.get("countTruck"),
            count_bus=data.get("countBus"),
            count_motorcycle=data.get("countMotorcycle"),
        )

# --- Database Functions ---

def init_database(db_filename: str):
    """Initializes the database and creates tables if they don't exist."""
    conn = sqlite3.connect(db_filename)
    cursor = conn.cursor()
    
    # Create trackings table without foreign key and with checkpoint_name
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trackings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, 
            telegram_id INTEGER NOT NULL, 
            checkpoint_id TEXT NOT NULL, 
            checkpoint_name TEXT NOT NULL,
            vehicle_regnum TEXT NOT NULL, 
            vehicle_type TEXT, 
            last_position INTEGER, 
            last_notified_position INTEGER,
            last_status INTEGER, 
            last_changed_date DATETIME, 
            is_active BOOLEAN DEFAULT 1, 
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # Ensure the UNIQUE constraint/index exists, which is crucial for ON CONFLICT
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_trackings_user_checkpoint_vehicle ON trackings (telegram_id, checkpoint_id, vehicle_regnum);")

    conn.commit()
    conn.close()

def add_tracking_to_db(db_filename: str, telegram_id: int, checkpoint_id: str, checkpoint_name: str, regnum: str, vehicle_type: str, initial_position: int, initial_status: int) -> bool:
    """Adds or updates a vehicle to track in the database. Returns True on success, False on failure."""
    conn = sqlite3.connect(db_filename)
    cursor = conn.cursor()
    try:
        sql = """INSERT INTO trackings (telegram_id, checkpoint_id, checkpoint_name, vehicle_regnum, vehicle_type, last_position, last_notified_position, last_status, is_active, last_changed_date, created_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                 ON CONFLICT(telegram_id, checkpoint_id, vehicle_regnum) 
                 DO UPDATE SET checkpoint_name=excluded.checkpoint_name, vehicle_type=excluded.vehicle_type, last_position=excluded.last_position, last_notified_position=excluded.last_position, last_status=excluded.last_status, is_active=1, last_changed_date=CURRENT_TIMESTAMP;"""
        cursor.execute(sql, (telegram_id, checkpoint_id, checkpoint_name, regnum.upper(), vehicle_type, initial_position, initial_position, initial_status))
        conn.commit()
        logging.info(f"Added/Updated tracking for user {telegram_id}, regnum {regnum.upper()} at {checkpoint_id} with pos {initial_position} and status {initial_status}")
        return True
    except sqlite3.Error as e:
        logging.error(f"Database error in add_tracking_to_db: {e}")
        return False
    finally:
        conn.close()

def get_trackings_for_user(db_filename: str, telegram_id: int) -> List[dict]:
    """Retrieves all active trackings for a specific user."""
    conn = sqlite3.connect(db_filename)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    # Select checkpoint_name directly from the trackings table
    sql = """
        SELECT 
            id, 
            vehicle_regnum, 
            checkpoint_name,
            last_position,
            last_status,
            vehicle_type
        FROM trackings
        WHERE telegram_id = ? AND is_active = 1
        ORDER BY created_at DESC
    """
    cursor.execute(sql, (telegram_id,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def deactivate_tracking_in_db(db_filename: str, tracking_id: int, telegram_id: int) -> bool:
    """Deactivates a specific tracking entry owned by a user by setting is_active to 0."""
    conn = sqlite3.connect(db_filename)
    cursor = conn.cursor()
    try:
        # The WHERE clause ensures a user can only deactivate their own trackings
        cursor.execute("UPDATE trackings SET is_active = 0, last_changed_date = CURRENT_TIMESTAMP WHERE id = ? AND telegram_id = ?", (tracking_id, telegram_id))
        conn.commit()
        if cursor.rowcount > 0:
            logging.info(f"User {telegram_id} deactivated tracking entry {tracking_id}.")
            return True
        else:
            logging.warning(f"User {telegram_id} attempted to deactivate non-existent or unauthorized tracking entry {tracking_id}.")
            return False
    except sqlite3.Error as e:
        logging.error(f"Database error in deactivate_tracking_in_db: {e}")
        return False
    finally:
        conn.close()


def reset_notified_position_for_user(db_filename: str, telegram_id: int):
    """Resets the last_notified_position to the current last_position for all user's trackings."""
    conn = sqlite3.connect(db_filename)
    cursor = conn.cursor()
    try:
        sql = "UPDATE trackings SET last_notified_position = last_position WHERE telegram_id = ? AND is_active = 1"
        cursor.execute(sql, (telegram_id,))
        conn.commit()
        logging.info(f"Reset notified position for user {telegram_id} for {cursor.rowcount} trackings.")
    except sqlite3.Error as e:
        logging.error(f"Database error in reset_notified_position_for_user: {e}")
    finally:
        conn.close()


# --- Data Fetching ---

def get_all_checkpoints_from_api() -> List[Checkpoint]:
    """Fetches the list of all available checkpoints from the API with retries."""
    api_url = os.getenv("API_URL")
    api_token = os.getenv("API_TOKEN")
    if not api_url or not api_token:
        logging.error("API_URL and API_TOKEN must be set in the .env file.")
        return []
    
    retries = 3
    for i in range(retries):
        try:
            response = requests.get(api_url + "/checkpoint", params={"token": api_token}, timeout=10)
            response.raise_for_status()
            api_data = response.json()
            logging.info(f"Fetched {len(api_data.get('result', []))} checkpoints from API.")
            return [Checkpoint.from_dict(item) for item in api_data["result"]]
        except requests.exceptions.RequestException as e:
            logging.warning(f"Attempt {i + 1} of {retries} failed for get_all_checkpoints_from_api: {e}")
            if i < retries - 1:
                time.sleep(5)
            else:
                logging.error(f"All {retries} attempts failed for get_all_checkpoints_from_api.")
        except (KeyError, TypeError) as e:
            logging.error(f"Error parsing JSON response in get_all_checkpoints_from_api: {e}")
            break # Do not retry on JSON parsing errors
    
    return []

def get_vehicles_in_queue(checkpoint_id: str) -> Optional[List[dict]]:
    """Fetches the list of vehicles in the queue for a specific checkpoint with retries."""
    api_url = os.getenv("API_URL")
    monitoring_token = os.getenv("MONITORING_TOKEN")
    if not api_url or not monitoring_token:
        logging.error("API_URL and MONITORING_TOKEN must be set.")
        return None

    retries = 3
    for i in range(retries):
        try:
            response = requests.get(
                f"{api_url}/monitoring-new",
                params={"token": monitoring_token, "checkpointId": checkpoint_id},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()

            all_vehicles = []
            queue_map = {
                "truckLiveQueue": "truck", "truckPriority": "truck", "truckGpk": "truck",
                "busLiveQueue": "bus", "busPriority": "bus",
                "carLiveQueue": "car", "carPriority": "car",
                "motorcycleLiveQueue": "motorcycle", "motorcyclePriority": "motorcycle"
            }
            
            for queue_name, vehicle_type in queue_map.items():
                if queue_name in data and data[queue_name]:
                    for vehicle in data[queue_name]:
                        vehicle['type'] = vehicle_type
                        all_vehicles.append(vehicle)
            
            return [
                { "regnum": v['regnum'], "status": v['status'], "type": v['type'], "order_id": v.get('order_id') }
                for v in all_vehicles if 'regnum' in v and 'status' in v and 'type' in v
            ]
        except requests.exceptions.RequestException as e:
            logging.warning(f"Attempt {i + 1} of {retries} failed for get_vehicles_in_queue ({checkpoint_id}): {e}")
            if i < retries - 1:
                time.sleep(5)
            else:
                logging.error(f"All {retries} attempts failed for get_vehicles_in_queue ({checkpoint_id}).")
        except (KeyError, TypeError, ValueError) as e:
            logging.error(f"Error parsing monitoring JSON response for {checkpoint_id}: {e}")
            return None # Do not retry on JSON parsing errors

    return None
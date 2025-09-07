# BLR Customs Bot

Telegram bot for monitoring queues at border checkpoints.

## Features

*   **Real-time Queue Status:** Get up-to-date information on vehicle queues (cars, trucks, buses) at various border checkpoints.
*   **Vehicle Tracking:** Add your vehicle by registration number to track its position and status in the queue.
*   **Notifications:** Receive automatic notifications when your vehicle's status changes (e.g., called to checkpoint, registration annulled) or its position in the queue significantly shifts.
*   **Tracked Vehicle Management:** View a list of your currently tracked vehicles and easily deactivate tracking for any of them.
*   **API Resilience:** Built-in retry mechanism for API calls to handle temporary network issues or service unresponsiveness.
*   **Detailed Logging:** Comprehensive logging to a file (`bot.log`) for troubleshooting and monitoring.

## Setup and Installation

This project uses Docker and Docker Compose for easy setup and deployment.

### Prerequisites

*   [Docker](https://www.docker.com/get-started)
*   [Docker Compose](https://docs.docker.com/compose/install/)

### 1. Environment Variables (`.env` file)

Create a `.env` file in the root directory of the project (next to `docker-compose.yml`) and fill in the following variables:

```
TELEGRAM_BOT_TOKEN=YOUR_TELEGRAM_BOT_TOKEN
API_URL=https://api.example.com/
API_TOKEN=YOUR_API_TOKEN
MONITORING_TOKEN=YOUR_MONITORING_TOKEN
DB_FILENAME=/sqlite_data/bot.db
REDIS_HOST=redis
REDIS_PORT=6379
UPDATE_INTERVAL_SECONDS=60
POSITION_CHANGE_THRESHOLD=5
```

*   `TELEGRAM_BOT_TOKEN`: Your Telegram Bot API token (get it from BotFather).
*   `API_URL`: Base URL for the border API (e.g., `https://belarusborder.by/api`).
*   `API_TOKEN`: API token for general checkpoint information.
*   `MONITORING_TOKEN`: API token for real-time vehicle monitoring data.
*   `DB_FILENAME`: Name of the SQLite database file (e.g., `/sqlite_data/bot.db`).
*   `REDIS_HOST`: Hostname for the Redis server (used for FSM storage, `redis` for Docker Compose).
*   `REDIS_PORT`: Port for the Redis server.
*   `UPDATE_INTERVAL_SECONDS`: How often the worker checks for updates (in seconds, default 60).
*   `POSITION_CHANGE_THRESHOLD`: Minimum position change to trigger a notification (default 5).

### 2. Run with Docker Compose

Navigate to the project's root directory in your terminal and run:

```bash
docker-compose up --build -d
```

*   `--build`: Builds the Docker images (necessary for the first run or after code changes).
*   `-d`: Runs the services in detached mode (in the background).

To stop the services:

```bash
docker-compose down
```

## Usage

Interact with the bot via Telegram.

### Commands and Buttons

*   `/start`: Initiates the conversation and displays the main keyboard.
*   **📊 Обстановка на границе**: Fetches and displays the current queue situation at all active border checkpoints. This data is fetched live from the API upon request.
*   **➕ Добавить авто**: Starts a guided process to add your vehicle for tracking. You will be asked to select a checkpoint and enter your vehicle's registration number.
*   **🚗 Мои автомобили**: Shows a list of all vehicles you are currently tracking. Each vehicle will have an option to deactivate its tracking.
*   **❌ Отмена**: Cancels any ongoing operation (e.g., adding a car).
*   **⬅️ Назад**: Navigates back in the "Add Car" flow.

## Database Schema (Simplified)

The bot uses a SQLite database (`bot.db` by default) to store tracking information.

### `trackings` table

Stores information about vehicles being tracked by users.

| Column Name        | Type      | Description                                                              |
| :----------------- | :-------- | :----------------------------------------------------------------------- |
| `id`               | `INTEGER` | Primary key, auto-incrementing.                                          |
| `telegram_id`      | `INTEGER` | Telegram user ID who is tracking the vehicle.                            |
| `checkpoint_id`    | `TEXT`    | Unique ID of the border checkpoint.                                      |
| `checkpoint_name`  | `TEXT`    | Name of the border checkpoint (e.g., "Брест").                           |
| `vehicle_regnum`   | `TEXT`    | Vehicle registration number (normalized to uppercase, no spaces/dashes). |
| `vehicle_type`     | `TEXT`    | Type of vehicle (e.g., "car", "truck").                                  |
| `last_position`    | `INTEGER` | Last known position of the vehicle in the queue.                         |
| `last_status`      | `INTEGER` | Last known status of the vehicle (e.g., 2 for in queue, 3 for called).   |
| `last_changed_date`| `DATETIME`| Timestamp of the last status or position change, or reactivation.        |
| `is_active`        | `BOOLEAN` | `1` if actively tracking, `0` if deactivated (soft delete).              |
| `created_at`       | `DATETIME`| Timestamp when the tracking was first added.                             |

## Troubleshooting and Logging

Detailed logs are written to `bot.log` in the project's root directory. This file rotates automatically to prevent excessive growth. If you encounter issues, check this file for error messages and debugging information.

```bash
# To view logs in real-time (if running with docker-compose up):
docker-compose logs -f
```

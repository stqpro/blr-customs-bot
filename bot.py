import os
import sys
import sqlite3
import asyncio
import logging
import logging.handlers
from dotenv import load_dotenv
import redis.asyncio as redis

from aiogram import Bot, Dispatcher, Router, types, F
from aiogram.filters import CommandStart, Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Message,
)

# Import shared functions from db.py
from db import (
    init_database,
    add_tracking_to_db,
    get_vehicles_in_queue,
    get_trackings_for_user,
    deactivate_tracking_in_db,
    get_all_checkpoints_from_api,
    reset_notified_position_for_user
)
import traceback


async def on_error(event: types.ErrorEvent):
    """
    Global error handler. Catches all exceptions and sends a report to the admin chat.
    """
    update = event.update
    exception = event.exception
    admin_chat_id = os.getenv("ADMIN_CHAT_ID")
    if not admin_chat_id:
        logging.error("ADMIN_CHAT_ID environment variable not set. Cannot send error report.")
        return

    # Format the traceback
    tb_lines = traceback.format_exception(type(exception), exception, exception.__traceback__)
    tb_text = "".join(tb_lines)

    # Prepare the message
    error_message = (
        f"<b>Unhandled Exception Occurred</b>\n\n"
        f"<b>Type:</b> {type(exception).__name__}\n"
        f"<b>Message:</b> <pre>{exception}</pre>\n\n"
        f"<b>Update JSON:</b>\n<pre>{update.model_dump_json(indent=2, exclude_none=True)}</pre>\n\n"
        f"<b>Traceback:</b>\n<pre>{tb_text}</pre>"
    )

    # Truncate the message if it's too long for Telegram
    if len(error_message) > 4096:
        error_message = error_message[:4090] + "...</pre>"

    try:
        await update.bot.send_message(
            chat_id=admin_chat_id,
            text=error_message,
            parse_mode="HTML"
        )
    except Exception as e:
        logging.error(f"CRITICAL: Failed to send exception report to admin chat: {e}")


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

# --- Constants for Keyboard Buttons ---
KB_CHECKPOINTS = "📊 Обстановка на границе"
KB_ADD_TRACK = "➕ Добавить авто"
KB_MY_CARS = "🚗 Мои автомобили"
KB_INFO = "ℹ️ О боте"
KB_CANCEL = "❌ Отмена"
KB_BACK = "⬅️ Назад"

# --- CallbackData ---
class CarCallbackData(CallbackData, prefix="car"):
    action: str
    tracking_id: int
    car_regnum: str

# --- Helper Functions ---
def get_car_message_text(car: dict) -> str:
    """Generates the text for a single car message."""
    vehicle_emoji_map = {
        "car": "🚗",
        "truck": "🚚",
        "bus": "🚌",
        "motorcycle": "🏍️",
    }
    vehicle_emoji = vehicle_emoji_map.get(car.get('vehicle_type'), '❓')

    if car['last_status'] == 2:
        status_text = f"прибыл в ЗО\n*Позиция*: {car['last_position']}"
    elif car['last_status'] == 3:
        status_text = "вызван в ПП"
    elif car['last_status'] == 9:
        status_text = "аннулирован"
    else:
        status_text = "неизвестен"

    return f"{vehicle_emoji} *{car['vehicle_regnum']}*\n\n*Пункт пропуска*: {car['checkpoint_name']}\n*Статус*: {status_text}"

# --- Keyboards ---
def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=KB_CHECKPOINTS)],
            [KeyboardButton(text=KB_ADD_TRACK), KeyboardButton(text=KB_MY_CARS)],
            [KeyboardButton(text=KB_INFO)],
        ],
        resize_keyboard=True,
    )

def get_cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=KB_CANCEL)]], resize_keyboard=True
    )

def get_back_cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=KB_BACK), KeyboardButton(text=KB_CANCEL)]
        ],
        resize_keyboard=True,
    )

# --- FSM States ---
class TrackForm(StatesGroup):
    checkpoint = State()
    regnum = State()

# --- Telegram Bot Logic ---

router = Router()

@router.message(CommandStart())
async def start_command(message: Message, state: FSMContext):
    await state.clear() # Clear any previous state
    await message.answer(
        "Привет! Я бот для мониторинга очередей на границе.",
        reply_markup=get_main_keyboard(),
    )

@router.message(Command("cancel"))
@router.message(F.text == KB_CANCEL)
async def cancel_handler(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state is None:
        await message.answer("Нечего отменять.", reply_markup=get_main_keyboard())
        return

    logging.info(f"Cancelling state {current_state} for user {message.from_user.id}")
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=get_main_keyboard())

@router.message(F.text == KB_INFO)
async def info_command(message: Message):
    info_text = '''ℹ️ *О боте*

Этот бот помогает отслеживать вашу позицию в электронной очереди на границе с Республикой Беларусь.

*Как это работает*
1.  Вы добавляете свой автомобиль для отслеживания, указывая пункт пропуска и гос. номер.
2.  Бот периодически проверяет официальные данные.
3.  Когда позиция вашего автомобиля в очереди или его статус изменяется, бот присылает вам уведомление.

*Правила отправки уведомлений об изменении позиции*
Бот присылает уведомление, только если изменение в очереди является "значительным". Это сделано, чтобы не беспокоить вас по пустякам.

Правила следующие:
- Если ваша позиция в очереди *больше 100*, уведомление придет при смещении на *100* позиций.
- Если ваша позиция *от 51 до 100*, уведомление придет при смещении на *20* позиций.
- Если ваша позиция *50 или меньше*, уведомление придет при смещении на *10* позиций.

Уведомления об изменении *статуса* (например, "Вызван в пункт пропуска") приходят всегда и моментально.
'''
    await message.answer(info_text, parse_mode="Markdown")

@router.message(F.text == KB_ADD_TRACK)
async def track_start(message: Message, state: FSMContext):
    checkpoints = get_all_checkpoints_from_api()

    if not checkpoints:
        await message.answer(
            "Не могу получить список пунктов пропуска. Попробуйте позже.",
            reply_markup=get_main_keyboard(),
        )
        return

    # Filter to only include checkpoints with queues
    active_checkpoints = [cp for cp in checkpoints if cp.count_all > 0]
    
    # Store map of name -> id for the next step
    checkpoint_map = {cp.name: cp.id for cp in active_checkpoints}
    await state.update_data(checkpoint_map=checkpoint_map)

    checkpoint_buttons = [KeyboardButton(text=cp.name) for cp in active_checkpoints]

    keyboard_layout = []
    for i in range(0, len(checkpoint_buttons), 2):
        row = checkpoint_buttons[i:i+2]
        keyboard_layout.append(row)

    cancel_button = KeyboardButton(text=KB_CANCEL)
    if len(checkpoint_buttons) % 2 != 0:
        keyboard_layout[-1].append(cancel_button)
    else:
        keyboard_layout.append([cancel_button])

    keyboard = ReplyKeyboardMarkup(keyboard=keyboard_layout, resize_keyboard=True)

    await state.set_state(TrackForm.checkpoint)
    await message.answer("Выберите *пункт пропуска*.", reply_markup=keyboard, parse_mode="Markdown")


@router.message(TrackForm.regnum, F.text == KB_BACK)
async def track_back_handler(message: Message, state: FSMContext):
    await track_start(message, state)

@router.message(TrackForm.checkpoint, F.text)
async def track_checkpoint_chosen(message: Message, state: FSMContext):
    if message.text == KB_CANCEL:
        await cancel_handler(message, state)
        return
        
    checkpoint_name = message.text
    data = await state.get_data()
    checkpoint_map = data.get("checkpoint_map", {})
    
    checkpoint_id = checkpoint_map.get(checkpoint_name)

    if not checkpoint_id:
        await message.answer("Пожалуйста, выберите *пункт пропуска* из списка.", parse_mode="Markdown")
        return

    await state.update_data(checkpoint_id=checkpoint_id, checkpoint_name=checkpoint_name)
    await state.set_state(TrackForm.regnum)
    await message.answer(
        "Теперь введите номер вашего автомобиля _(например, 1234AB7)_. Используйте только цифры и *латинские* буквы.",
        reply_markup=get_back_cancel_keyboard(),
        parse_mode="Markdown"
    )

@router.message(TrackForm.regnum, F.text)
async def track_regnum_entered(message: Message, state: FSMContext):
    data = await state.get_data()
    checkpoint_id = data.get("checkpoint_id")
    checkpoint_name = data.get("checkpoint_name")
    user_regnum = message.text
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")

    normalized_user_regnum = user_regnum.upper().replace(" ", "").replace("-", "")
    live_queue = get_vehicles_in_queue(checkpoint_id)

    if not live_queue:
        await message.answer(
            f"Не удалось получить информацию об очереди для пункта *{checkpoint_name}*. Попробуйте позже.",
            parse_mode="Markdown",
            reply_markup=get_main_keyboard(),
        )
        await state.clear()
        return

    found_car_details = None
    for vehicle_data in live_queue:
        normalized_api_regnum = vehicle_data['regnum'].upper().replace(" ", "").replace("-", "")
        if normalized_api_regnum == normalized_user_regnum:
            found_car_details = vehicle_data
            break

    if found_car_details:
        car_status = found_car_details.get('status')
        car_regnum = found_car_details.get('regnum')
        car_type = found_car_details.get('type', 'unknown')

        if car_status == 2:
            position = found_car_details.get('order_id')
            success = add_tracking_to_db(
                db_filename, message.from_user.id, checkpoint_id, checkpoint_name, 
                car_regnum, car_type, position, car_status
            )
            if success:
                await message.answer(
                    f"✅ Автомобиль *{car_regnum}* найден в очереди на пункте *{checkpoint_name}*.\n"
                    f"*Текущая позиция*: {position}.\n\n"
                    f"Я сообщу вам об изменении статуса или позиции.",
                    parse_mode="Markdown",
                    reply_markup=get_main_keyboard(),
                )
            else:
                await message.answer(
                    "Произошла ошибка при сохранении данных. Пожалуйста, попробуйте позже.",
                    reply_markup=get_main_keyboard(),
                )
            await state.clear()
        elif car_status == 3:
            await message.answer(
                f"🟡 Автомобиль *{car_regnum}* уже вызван в пункт пропуска *{checkpoint_name}* и не может быть добавлен на отслеживание.",
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()
        elif car_status == 9:
            await message.answer(
                f"🔴 Регистрация для автомобиля *{car_regnum}* в очереди на пункте *{checkpoint_name}* была аннулирована.",
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()
        else:
            await message.answer(
                f"Автомобиль *{car_regnum}* найден, но его статус ({car_status}) не подходит для отслеживания.",
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()

    else:
        # Car not found
        await message.answer(
            f"❌ Автомобиль с номером *{user_regnum.upper()}* не найден в очереди на пункте *{checkpoint_name}*.\n\n"
            f"Пожалуйста, проверьте правильность номера и попробуйте еще раз.",
            parse_mode="Markdown",
            reply_markup=get_back_cancel_keyboard(),
        )

@router.message(F.text == KB_CHECKPOINTS)
async def checkpoints_command(message: Message):
    status_message = await message.answer("🔄 Обновляю данные...", parse_mode="Markdown")
    
    checkpoints = get_all_checkpoints_from_api()

    if not checkpoints:
        await status_message.edit_text("❗️ Не удалось получить данные об обстановке на границе. Попробуйте позже.", parse_mode="Markdown")
        return

    message_lines = ["*Актуальная обстановка на пунктах пропуска*"]
    for cp in sorted(checkpoints, key=lambda x: x.name):
        if cp.count_all > 0:
            line = (
                f"\n*- {cp.name}*\n"
                f"🚗 {cp.count_car} | 🚚 {cp.count_truck} | 🚌 {cp.count_bus}"
            )
            message_lines.append(line)
    
    await status_message.edit_text("\n".join(message_lines), parse_mode="Markdown")


@router.message(F.text == KB_MY_CARS)
async def my_cars_command(message: Message):
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    
    # Reset notified position before showing the list
    reset_notified_position_for_user(db_filename, message.from_user.id)
    
    user_cars = get_trackings_for_user(db_filename, message.from_user.id)

    if not user_cars:
        await message.answer("У вас нет отслеживаемых автомобилей.")
        return
    
    for car in user_cars:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="❌ Удалить",
                callback_data=CarCallbackData(action="confirm_delete", tracking_id=car['id'], car_regnum=car['vehicle_regnum']).pack()
            )
        ]])
        await message.answer(
            get_car_message_text(car),
            reply_markup=keyboard,
            parse_mode="Markdown"
        )

@router.callback_query(CarCallbackData.filter(F.action == "confirm_delete"))
async def confirm_delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=CarCallbackData(action="delete", tracking_id=callback_data.tracking_id, car_regnum=callback_data.car_regnum).pack()),
            InlineKeyboardButton(text="❌ Нет, оставить", callback_data=CarCallbackData(action="cancel_delete", tracking_id=callback_data.tracking_id, car_regnum=callback_data.car_regnum).pack())
        ]
    ])
    await query.message.edit_text(
        f"Вы уверены, что хотите удалить автомобиль *{callback_data.car_regnum}* из отслеживания?",
        reply_markup=keyboard,
        parse_mode="Markdown"
    )

@router.callback_query(CarCallbackData.filter(F.action == "delete"))
async def delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    tracking_id = callback_data.tracking_id
    
    success = deactivate_tracking_in_db(db_filename, tracking_id, query.from_user.id)

    if success:
        await query.answer(f"Автомобиль {callback_data.car_regnum} удален.")
        await query.message.edit_text(f"✅ Автомобиль *{callback_data.car_regnum}* удален из отслеживания.", parse_mode="Markdown")
    else:
        await query.answer("❗️ Не удалось удалить автомобиль.", show_alert=True)
        await cancel_delete_car_callback(query, callback_data)


@router.callback_query(CarCallbackData.filter(F.action == "cancel_delete"))
async def cancel_delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    user_cars = get_trackings_for_user(db_filename, query.from_user.id)
    car_data = next((car for car in user_cars if car['id'] == callback_data.tracking_id), None)

    if car_data:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="❌ Удалить",
                callback_data=CarCallbackData(action="confirm_delete", tracking_id=car_data['id'], car_regnum=car_data['vehicle_regnum']).pack()
            )
        ]])
        await query.message.edit_text(
            get_car_message_text(car_data),
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
    else:
        await query.message.edit_text(f"Автомобиль *{callback_data.car_regnum}* уже был удален.", parse_mode="Markdown")


async def main():
    load_dotenv()
    setup_logging()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    redis_host = os.getenv("REDIS_HOST", "redis")
    redis_port = int(os.getenv("REDIS_PORT", 6379))

    if not bot_token or "YOUR_TOKEN_HERE" in bot_token:
        logging.critical("Error: TELEGRAM_BOT_TOKEN must be set.")
        sys.exit(1)

    init_database(db_filename)

    redis_client = redis.Redis(host=redis_host, port=redis_port)
    storage = RedisStorage(redis=redis_client)

    bot = Bot(token=bot_token)
    dp = Dispatcher(storage=storage)
    dp.include_router(router)

    # Register the global error handler
    dp.errors.register(on_error)

    logging.info("Starting bot...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot stopped manually.")

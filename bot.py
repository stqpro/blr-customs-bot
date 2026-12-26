import asyncio
import logging
import os
import re
from uuid import uuid4

import aiohttp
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

from api import BorderAPI, normalize
from db import (
    init_database,
    add_tracking_to_db,
    get_trackings_for_user,
    deactivate_tracking_in_db,
    mark_viewed,
)
from runtime import configure, heartbeat


async def on_error(event: types.ErrorEvent):
    incident = uuid4().hex[:12]
    report = f"Bot error {incident}: {type(event.exception).__name__}"
    logging.error(report)
    admin_chat_id = os.getenv("ADMIN_CHAT_ID")
    if admin_chat_id:
        try:
            await event.update.bot.send_message(chat_id=admin_chat_id, text=report)
        except Exception as exc:
            logging.error("Admin notification failed: %s", type(exc).__name__)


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
        status_text = f"прибыл в ЗО\nПозиция: {car['last_position']}"
    elif car['last_status'] == 3:
        status_text = "вызван в ПП"
    elif car['last_status'] == 9:
        status_text = "аннулирован"
    else:
        status_text = "неизвестен"

    return f"{vehicle_emoji} {car['vehicle_regnum']}\n\nПункт пропуска: {car['checkpoint_name']}\nСтатус: {status_text}"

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

Уведомления об изменении *статуса* (например, "Вызван в пункт пропуска") отправляются после очередной успешной проверки. Выход из очереди подтверждается двумя проверками.
'''
    await message.answer(info_text, parse_mode="Markdown")

@router.message(F.text == KB_ADD_TRACK)
async def track_start(message: Message, state: FSMContext, api: BorderAPI):
    await state.clear()
    checkpoints = await api.checkpoints()

    if checkpoints is None:
        await message.answer(
            "Не могу получить список пунктов пропуска. Попробуйте позже.",
            reply_markup=get_main_keyboard(),
        )
        return

    # Filter to only include checkpoints with queues
    active_checkpoints = [cp for cp in checkpoints if cp.count_all > 0]

    if not active_checkpoints:
        await message.answer("Сейчас нет активных очередей.", reply_markup=get_main_keyboard())
        return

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
async def track_back_handler(message: Message, state: FSMContext, api: BorderAPI):
    await track_start(message, state, api)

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
async def track_regnum_entered(message: Message, state: FSMContext, api: BorderAPI):
    data = await state.get_data()
    checkpoint_id = data.get("checkpoint_id")
    checkpoint_name = data.get("checkpoint_name")
    user_regnum = message.text
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")

    normalized_user_regnum = normalize(user_regnum)
    if not re.fullmatch(r"[A-Za-z0-9 -]{1,24}", user_regnum) or not normalized_user_regnum:
        await message.answer("Введите номер латинскими буквами и цифрами.")
        return
    snapshot = await api.queue(checkpoint_id)
    if snapshot is None:
        await message.answer("Не удалось получить данные очереди. Повторите ввод позже.",
                             reply_markup=get_back_cancel_keyboard())
        return
    found_car_details = snapshot.vehicles.get(normalized_user_regnum)

    if found_car_details:
        car_status = found_car_details.status
        car_regnum = found_car_details.regnum
        car_type = found_car_details.kind

        if car_status == 2:
            position = found_car_details.position
            success = add_tracking_to_db(
                db_filename, message.from_user.id, checkpoint_id, checkpoint_name,
                car_regnum, car_type, position, car_status
            )
            if success:
                await message.answer(
                    f"✅ Автомобиль {car_regnum} найден в очереди на пункте {checkpoint_name}.\n"
                    f"Текущая позиция: {position}.\n\n"
                    f"Я сообщу вам об изменении статуса или позиции.",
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
                f"🟡 Автомобиль {car_regnum} уже вызван в пункт пропуска {checkpoint_name} и не может быть добавлен на отслеживание.",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()
        elif car_status == 9:
            await message.answer(
                f"🔴 Регистрация для автомобиля {car_regnum} в очереди на пункте {checkpoint_name} была аннулирована.",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()
        else:
            await message.answer(
                f"Автомобиль {car_regnum} найден, но его статус ({car_status}) не подходит для отслеживания.",
                reply_markup=get_main_keyboard(),
            )
            await state.clear()

    else:
        # Car not found
        await message.answer(
            f"❌ Автомобиль с номером {user_regnum.upper()} не найден в очереди на пункте {checkpoint_name}.\n\n"
            f"Пожалуйста, проверьте правильность номера и попробуйте еще раз.",
            reply_markup=get_back_cancel_keyboard(),
        )

@router.message(F.text == KB_CHECKPOINTS)
async def checkpoints_command(message: Message, api: BorderAPI):
    status_message = await message.answer("🔄 Обновляю данные...")

    checkpoints = await api.checkpoints()

    if checkpoints is None:
        await status_message.edit_text("❗️ Не удалось получить данные об обстановке на границе. Попробуйте позже.")
        return

    message_lines = ["Актуальная обстановка на пунктах пропуска"]
    for cp in sorted(checkpoints, key=lambda x: x.name):
        if cp.count_all > 0:
            line = (
                f"\n- {cp.name}\n"
                f"🚗 {cp.count_car} | 🚚 {cp.count_truck} | 🚌 {cp.count_bus}"
            )
            message_lines.append(line)

    if len(message_lines) == 1:
        message_lines.append("Сейчас нет активных очередей.")
    await status_message.edit_text("\n".join(message_lines))


@router.message(F.text == KB_MY_CARS)
async def my_cars_command(message: Message):
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")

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
        )
        if car["last_status"] == 2:
            mark_viewed(db_filename, message.from_user.id, car["id"], car["last_position"])


@router.callback_query(CarCallbackData.filter(F.action == "confirm_delete"))
async def confirm_delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    await query.answer()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=CarCallbackData(action="delete", tracking_id=callback_data.tracking_id, car_regnum=callback_data.car_regnum).pack()),
            InlineKeyboardButton(text="❌ Нет, оставить", callback_data=CarCallbackData(action="cancel_delete", tracking_id=callback_data.tracking_id, car_regnum=callback_data.car_regnum).pack())
        ]
    ])
    await query.message.edit_text(
        f"Вы уверены, что хотите удалить автомобиль {callback_data.car_regnum} из отслеживания?",
        reply_markup=keyboard,
    )

@router.callback_query(CarCallbackData.filter(F.action == "delete"))
async def delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    db_filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    tracking_id = callback_data.tracking_id

    success = deactivate_tracking_in_db(db_filename, tracking_id, query.from_user.id)

    if success:
        await query.answer(f"Автомобиль {callback_data.car_regnum} удален.")
        await query.message.edit_text(f"✅ Автомобиль {callback_data.car_regnum} удален из отслеживания.")
    else:
        await query.answer("❗️ Не удалось удалить автомобиль.", show_alert=True)
        await show_car(query, callback_data)


@router.callback_query(CarCallbackData.filter(F.action == "cancel_delete"))
async def cancel_delete_car_callback(query: types.CallbackQuery, callback_data: CarCallbackData):
    await query.answer()
    await show_car(query, callback_data)


async def show_car(query: types.CallbackQuery, callback_data: CarCallbackData):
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
        )
    else:
        await query.message.edit_text(f"Автомобиль {callback_data.car_regnum} уже был удален.")


async def check_storage(client):
    while True:
        try:
            await client.ping()
            heartbeat()
        except redis.RedisError as exc:
            logging.error("Redis unavailable: %s", type(exc).__name__)
        await asyncio.sleep(30)


async def main():
    filename = configure("API_TOKEN")
    init_database(filename)
    client = redis.Redis(host=os.getenv("REDIS_HOST", "redis"),
                         port=int(os.getenv("REDIS_PORT", "6379")))
    dp = Dispatcher(storage=RedisStorage(redis=client))
    dp.include_router(router)
    dp.errors.register(on_error)

    async with Bot(token=os.environ["TELEGRAM_BOT_TOKEN"]) as bot, aiohttp.ClientSession() as session:
        await bot.me()
        monitor = asyncio.create_task(check_storage(client))
        try:
            await dp.start_polling(bot, api=BorderAPI(session), close_bot_session=False)
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())

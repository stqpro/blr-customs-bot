import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import bot
import db
import worker
from api import Checkpoint, parse_queue


def snapshot(status=2, pos=55):
    return parse_queue({"carLiveQueue": [{"regnum": "AB-12", "status": status, "order_id": pos}],
                        "carPriority": []})


class TrackingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = str(Path(directory.name) / "test.db")
        env = patch.dict(os.environ, DB_FILENAME=self.file)
        env.start()
        self.addCleanup(env.stop)
        self.telegram = AsyncMock()
        db.init_database(self.file)
        self.add()

    def add(self, num="ab12", cp="A", pos=55):
        self.assertTrue(db.add_tracking_to_db(self.file, 1, cp, "Test", num, "car", pos, 2))

    def cars(self):
        return db.get_trackings_for_user(self.file, 1)

    def update(self, data):
        db.apply_snapshot(self.file, "A", data)

    def test_backup(self):
        backup = db.backup_database(self.file)
        self.add(cp="B")
        self.assertEqual(len(db.get_trackings_for_user(backup, 1)), 1)
        self.assertEqual(len(self.cars()), 2)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_migrate_old_schema(self):
        old = self.file + ".old"
        with db.connection(old) as conn:
            conn.execute("""CREATE TABLE trackings (
                id INTEGER PRIMARY KEY, telegram_id INTEGER, checkpoint_id TEXT,
                checkpoint_name TEXT, vehicle_regnum TEXT, vehicle_type TEXT,
                last_position INTEGER, last_status INTEGER, last_changed_date DATETIME,
                is_active BOOLEAN DEFAULT 1, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
            for num in ("AB-12", "AB12"):
                conn.execute("""INSERT INTO trackings
                    (telegram_id, checkpoint_id, vehicle_regnum, last_position, last_status)
                    VALUES (1,'A',?,65,2)""", (num,))
        db.init_database(old)
        cars = db.get_trackings_for_user(old, 1)
        self.assertEqual(len(cars), 1)
        self.assertEqual(cars[0]["last_notified_position"], 65)
        with db.connection(old) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trackings").fetchone()[0], 2)
            conn.execute("UPDATE trackings SET last_notified_position=90")
        db.init_database(old)
        self.assertEqual(db.get_trackings_for_user(old, 1)[0]["last_notified_position"], 90)
        self.assertTrue(db.add_tracking_to_db(old, 2, "A", "Test", "ABC", "car", 10, 2))

    def test_delete_ownership_reactivation_and_normalization(self):
        key = self.cars()[0]["id"]
        self.add("AB-12")
        self.assertEqual(len(self.cars()), 1)
        self.update(snapshot(3))
        self.assertFalse(db.deactivate_tracking_in_db(self.file, key, 2))
        self.assertEqual(len(db.pending(self.file)), 1)
        self.assertTrue(db.deactivate_tracking_in_db(self.file, key, 1))
        self.assertFalse(db.pending(self.file))
        self.assertFalse(self.cars())
        self.add("AB 12")
        self.assertEqual(self.cars()[0]["id"], key)

    async def test_confirmation_requires_consecutive_complete_snapshots(self):
        empty = parse_queue({"carLiveQueue": [], "carPriority": []})
        partial = parse_queue({"carLiveQueue": []})
        for result in (empty, None, empty, partial, empty, snapshot(), empty):
            self.update(result)
            self.assertTrue(self.cars())
            self.assertFalse(db.pending(self.file))
        self.update(empty)
        self.assertFalse(self.cars())
        self.telegram.send_message.side_effect = TimeoutError
        await worker.deliver(self.file, self.telegram)
        self.assertEqual(db.pending(self.file)[0]["event"], "left")
        self.telegram.send_message.side_effect = None
        await worker.deliver(self.file, self.telegram)
        self.assertFalse(db.pending(self.file))

    async def test_repeat_call_and_return(self):
        for status, pos in [(3, None), (3, None), (2, 40), (2, 20), (3, None),
                            (9, None), (2, 30), (9, None)]:
            self.update(snapshot(status, pos))
            self.assertEqual(self.cars()[0]["last_status"], status)
            await worker.deliver(self.file, self.telegram)
        calls = self.telegram.send_message.await_args_list
        self.assertEqual([x.args[1][0] for x in calls], ["🟢", "🔔", "🟢", "🔴", "🔴"])

    async def test_retry_after_restart(self):
        self.update(snapshot(3))
        self.telegram.send_message.side_effect = TimeoutError
        await worker.deliver(self.file, self.telegram)
        self.assertEqual(self.cars()[0]["last_status"], 3)
        db.init_database(self.file)
        self.update(snapshot(3))
        self.telegram.send_message.side_effect = None
        await worker.deliver(self.file, self.telegram)
        await worker.deliver(self.file, self.telegram)
        self.assertEqual(self.telegram.send_message.await_count, 2)

    def test_thresholds(self):
        for pos, threshold in ((50, 10), (51, 20), (100, 20), (101, 100)):
            with self.subTest(pos=pos):
                self.add(pos=pos + threshold - 1)
                self.update(snapshot(2, pos))
                self.assertFalse(db.pending(self.file))
                self.add(pos=pos + threshold)
                self.update(snapshot(2, pos))
                self.assertEqual(db.pending(self.file)[0]["event"], "position")

    async def test_isolate_failed_checkpoint(self):
        self.add(cp="B")
        api = AsyncMock()
        async def queue(checkpoint_id):
            if checkpoint_id == "A":
                raise ValueError("invalid")
            return snapshot(3)
        api.queue.side_effect = queue
        await worker.poll_queues(self.file, api)
        self.assertEqual(api.queue.await_count, 2)
        self.assertEqual(db.pending(self.file)[0]["event"], "called")

    async def test_dry_run_leaves_original_untouched(self):
        api = AsyncMock()
        api.checkpoints.return_value = [Checkpoint("A", "Test", 1, 1, 0, 0)]
        api.queue.return_value = snapshot(3)
        self.assertTrue(await worker.dry_run(self.file, api))
        self.assertEqual(self.cars()[0]["last_status"], 2)
        self.assertFalse(db.pending(self.file))

    async def test_mark_only_seen_positions(self):
        self.update(snapshot(2, 40))
        message = Mock()
        message.from_user.id = 1
        message.answer = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await bot.my_cars_command(message)
        self.assertEqual(self.cars()[0]["last_notified_position"], 55)
        message.answer.side_effect = None
        await bot.my_cars_command(message)
        self.assertEqual(self.cars()[0]["last_notified_position"], 40)
        self.assertFalse(db.pending(self.file))

    async def test_add_dialog(self):
        message = Mock()
        message.from_user.id = 1
        message.answer = AsyncMock()
        state, api = AsyncMock(), AsyncMock()
        api.checkpoints.return_value = [Checkpoint("B", "Test", 1, 1, 0, 0)]
        await bot.track_start(message, state, api)
        state.set_state.assert_awaited_with(bot.TrackForm.checkpoint)
        state.get_data.return_value = {"checkpoint_map": {"Test": "B"}}
        message.text = "Test"
        await bot.track_checkpoint_chosen(message, state)
        state.set_state.assert_awaited_with(bot.TrackForm.regnum)
        state.get_data.return_value = {"checkpoint_id": "B", "checkpoint_name": "Test"}
        message.text = "**"
        await bot.track_regnum_entered(message, state, api)
        api.queue.assert_not_called()
        message.text = "ab 12"
        api.queue.return_value = snapshot()
        await bot.track_regnum_entered(message, state, api)
        self.assertEqual(len(self.cars()), 2)
        state.clear.assert_awaited()

    async def test_delete_callback_and_cancel(self):
        data = bot.CarCallbackData(action="delete", tracking_id=self.cars()[0]["id"],
                                   car_regnum="AB12")
        query = AsyncMock()
        query.from_user.id = 1
        await bot.cancel_delete_car_callback(query, data)
        self.assertTrue(self.cars())
        query.answer.assert_awaited_once()
        query.answer.reset_mock()
        await bot.delete_car_callback(query, data)
        self.assertFalse(self.cars())
        query.answer.assert_awaited_once()

    async def test_admin_report_is_redacted(self):
        event = Mock(exception=ValueError("private"))
        event.update.bot = AsyncMock()
        with patch.dict(os.environ, ADMIN_CHAT_ID="1"), self.assertLogs(level="ERROR") as logs:
            await bot.on_error(event)
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn("private", event.update.bot.send_message.await_args.kwargs["text"])
        event.update.model_dump_json.assert_not_called()

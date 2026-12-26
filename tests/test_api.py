import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

import bot
from api import DEFAULT_USER_AGENT, BorderAPI, parse_checkpoints, parse_queue


class ParsingTests(unittest.TestCase):
    def test_bad_data_is_not_empty(self):
        for value in (None, {}, {"error": "down"}, {"success": False, "carLiveQueue": []},
                      {"partial": True, "carLiveQueue": []}, {"carLiveQueue": None}, {"carLiveQueue": [{"regnum": "AB"}]},
                      {"carLiveQueue": [{"regnum": "AB", "status": 2, "order_id": "NaN"}]}):
            with self.subTest(data=value), self.assertRaises((ValueError, KeyError)):
                parse_queue(value)

    def test_typed_fields(self):
        data = {"carLiveQueue": [{"regnum": "a-b 12", "status": "2", "order_id": "42"}]}
        result = parse_queue(data)
        self.assertEqual(result.vehicles["AB12"].position, 42)
        self.assertEqual(result.vehicles["AB12"].status, 2)
        self.assertNotIn("car", result.complete_types)
        self.assertIn("car", parse_queue({**data, "carPriority": []}).complete_types)
        check = parse_checkpoints({"result": [{"id": 1, "name": "Test", "countAll": "3",
                                              "countCar": 1, "countTruck": 2, "countBus": 0}]})
        self.assertEqual(check[0].count_all, 3)


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        self.requests = []
        self.responses = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

        async def handler(request):
            self.requests.append(request)
            self.started.set()
            await self.release.wait()
            return self.responses.pop(0)

        app.router.add_get("/{path}", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        env = patch.dict(os.environ, API_URL=str(server.make_url("/")), API_USER_AGENT="",
                         API_TOKEN="private", MONITORING_TOKEN="private")
        env.start()
        self.addCleanup(env.stop)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.api = BorderAPI(session)

    async def test_default_user_agent_on_both_endpoints(self):
        self.release.set()
        self.responses = [web.json_response({"result": []}), web.json_response({"carLiveQueue": []})]
        await self.api.checkpoints()
        await self.api.queue("A")
        self.assertEqual([r.path for r in self.requests], ["/checkpoint", "/monitoring-new"])
        for request in self.requests:
            self.assertEqual(request.headers.getall("User-Agent"), [DEFAULT_USER_AGENT])

    async def test_unavailable(self):
        self.release.set()
        for code in (401, 403):
            self.responses.append(web.Response(status=code))
            with self.assertLogs(level="WARNING") as logs:
                self.assertIsNone(await self.api.queue("A"))
            self.assertNotIn("private", str(logs.output))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0].path, "/monitoring-new")
        self.assertEqual(self.requests[0].query["checkpointId"], "A")

    async def test_timeout_has_bounded_retries(self):
        with patch.object(self.api.session, "get", side_effect=TimeoutError) as get, \
                patch("api.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertIsNone(await self.api.queue("A"))
            self.assertEqual(get.call_count, 3)
            self.assertEqual(sleep.await_count, 2)

    async def test_invalid_body(self):
        self.release.set()
        for response in (web.Response(text="bad"), web.json_response({"error": "down"})):
            self.responses.append(response)
            self.assertIsNone(await self.api.queue("A"))

    async def test_429_preserves_custom_user_agent_on_retry(self):
        self.release.set()
        self.responses = [web.Response(status=429, headers={"Retry-After": "0"}),
                          web.json_response({"carLiveQueue": [], "carPriority": []})]
        with patch.dict(os.environ, API_USER_AGENT="CustomClient/1.0"):
            result = await BorderAPI(self.api.session).queue("A")
        self.assertEqual(result.vehicles, {})
        self.assertEqual([r.headers["User-Agent"] for r in self.requests], ["CustomClient/1.0"] * 2)

    async def test_slow_api_does_not_block_start(self):
        self.responses = [web.json_response({"result": []})]
        task = asyncio.create_task(self.api.checkpoints())
        try:
            await asyncio.wait_for(self.started.wait(), 2)
            message = AsyncMock()
            await asyncio.wait_for(bot.start_command(message, AsyncMock()), 1)
            message.answer.assert_awaited_once()
            self.assertFalse(task.done())
        finally:
            self.release.set()
            self.assertEqual(await task, [])


@unittest.skipUnless(os.getenv("TEST_REDIS_URL"), "Requires isolated test Redis")
class RedisTests(unittest.IsolatedAsyncioTestCase):
    async def test_storage(self):
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.redis import RedisStorage
        storage = RedisStorage.from_url(os.environ["TEST_REDIS_URL"])
        self.addAsyncCleanup(storage.close)
        key = StorageKey(bot_id=10, chat_id=20, user_id=30)
        await storage.set_state(key, bot.TrackForm.regnum)
        self.assertEqual(await storage.get_state(key), bot.TrackForm.regnum.state)
        await storage.set_state(key, None)
        self.assertIsNone(await storage.get_state(key))

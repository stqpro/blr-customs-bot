"""Border API. Never log request URLs: the provider uses query-string tokens."""
import asyncio
import logging
import os
import re
from dataclasses import dataclass

import aiohttp

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

QUEUES = {
    "truck": ("truckLiveQueue", "truckPriority", "truckGpk"),
    "bus": ("busLiveQueue", "busPriority"),
    "car": ("carLiveQueue", "carPriority"),
    "motorcycle": ("motorcycleLiveQueue", "motorcyclePriority"),
}


def normalize(regnum: str) -> str:
    return regnum.upper().replace(" ", "").replace("-", "")


def integer(value) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Invalid integer")
    return value


@dataclass(frozen=True)
class Checkpoint:
    id: str
    name: str
    count_all: int
    count_car: int
    count_truck: int
    count_bus: int


@dataclass(frozen=True)
class Vehicle:
    regnum: str
    kind: str
    status: int
    position: int | None


@dataclass(frozen=True)
class Snapshot:
    vehicles: dict[str, Vehicle]
    complete_types: set[str]


def validate(data):
    if (not isinstance(data, dict) or data.get("error") or data.get("errors")
            or data.get("success") is False or data.get("ok") is False
            or data.get("partial") or data.get("complete") is False):
        raise ValueError("Invalid API response")


def parse_checkpoints(data) -> list[Checkpoint]:
    validate(data)
    if not isinstance(data.get("result"), list):
        raise ValueError("Missing checkpoint list")
    result = []
    for item in data["result"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid checkpoint")
        key, name = item["id"], item["name"]
        if (type(key) not in (int, str) or not str(key).strip()
                or not isinstance(name, str) or not name.strip()):
            raise ValueError("Invalid checkpoint identity")
        result.append(Checkpoint(str(key), name, integer(item["countAll"]),
                                 integer(item["countCar"]), integer(item["countTruck"]),
                                 integer(item["countBus"])))
    return result


def parse_queue(data) -> Snapshot:
    validate(data)
    vehicles = {}
    complete = set()
    seen = False
    for kind, names in QUEUES.items():
        if all(name in data for name in names):
            complete.add(kind)
        for name in names:
            if name not in data:
                continue
            seen = True
            if not isinstance(data[name], list):
                raise ValueError("Invalid queue")
            for item in data[name]:
                if not isinstance(item, dict) or not isinstance(item.get("regnum"), str):
                    raise ValueError("Invalid vehicle")
                key = normalize(item["regnum"])
                if not key or len(key) > 32:
                    raise ValueError("Invalid plate")
                status = integer(item["status"])
                pos = item.get("order_id")
                if pos is not None or status == 2:
                    pos = integer(pos)
                vehicle = Vehicle(item["regnum"], kind, status, pos)
                if key in vehicles and vehicles[key] != vehicle:
                    raise ValueError("Ambiguous vehicle")
                vehicles[key] = vehicle
    if not seen:
        raise ValueError("No known queues")
    return Snapshot(vehicles, complete)


class BorderAPI:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.base = os.environ["API_URL"].rstrip("/")
        self.user_agent = os.getenv("API_USER_AGENT", "").strip() or DEFAULT_USER_AGENT

    async def _get(self, path, parser, **params):
        for attempt in range(3):
            delay = 2 ** attempt
            try:
                async with self.session.get(
                    f"{self.base}/{path}", params=params, allow_redirects=False,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        return parser(await response.json(content_type=None))
                    logging.warning("API %s HTTP %d", path, response.status)
                    if response.status == 429:
                        retry = response.headers.get("Retry-After")
                        if retry:
                            if not re.fullmatch(r"[0-9]{1,6}", retry) or int(retry) > 30:
                                return None
                            delay = int(retry)
                    elif response.status < 500:
                        return None
            except (aiohttp.ClientError, TimeoutError) as exc:
                logging.warning("API %s transport error %s", path, type(exc).__name__)
            except (KeyError, ValueError, TypeError):
                logging.warning("API %s invalid response", path)
                return None
            if attempt < 2:
                await asyncio.sleep(delay)
        return None

    async def checkpoints(self) -> list[Checkpoint] | None:
        return await self._get("checkpoint", parse_checkpoints, token=os.environ["API_TOKEN"])

    async def queue(self, checkpoint_id: str) -> Snapshot | None:
        return await self._get("monitoring-new", parse_queue,
                               token=os.environ["MONITORING_TOKEN"], checkpointId=checkpoint_id)

"""A long DeepSeek paste may arrive as several Telegram messages."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot.json_paste import NEED_MORE, PasteBuffer, json_object_closed


async def run() -> None:
    packet = (
        '{"schema_version":"1.0","idempotency_key":"k","source":"deepseek",'
        '"actions":[{"op":"ingredient.upsert","name":"Банан","category":"fruit"}]}'
    )
    assert json_object_closed(packet)
    assert not json_object_closed(packet[:40])
    assert json_object_closed(packet[:40] + packet[40:])

    applied: list[str] = []

    async def apply(text: str) -> None:
        applied.append(text)

    async def reply(text: str) -> None:
        applied.append(text)

    whole = PasteBuffer(wait_sec=0.05)
    assert await whole.push(1, packet, reply, apply) == "applied"
    assert applied == [packet]

    applied.clear()
    parts = PasteBuffer(wait_sec=0.2)
    assert await parts.push(2, packet[:40], reply, apply) == "buffered"
    assert await parts.push(2, packet[40:], reply, apply) == "applied"
    assert applied == [packet]

    notes: list[str] = []

    async def note(text: str) -> None:
        notes.append(text)

    waiting = PasteBuffer(wait_sec=0.05)
    assert await waiting.push(3, packet[:40], note, apply) == "buffered"
    await asyncio.sleep(0.12)
    assert notes == [NEED_MORE]

    quiet = PasteBuffer(wait_sec=0.05)
    assert await quiet.push(4, "привет", note, apply) == "ignored"
    print("test_json_paste OK")


if __name__ == "__main__":
    asyncio.run(run())

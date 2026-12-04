"""Glue a long DeepSeek answer that Telegram splits across messages."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

NEED_MORE = (
    "Это ещё не весь ответ из DeepSeek.\n"
    "Вставьте оставшийся кусок следующим сообщением — я склею."
)

Apply = Callable[[str], Awaitable[None]]
Reply = Callable[[str], Awaitable[object]]


def json_object_closed(text: str) -> bool:
    """True when the first `{...}` object has a matching closing brace."""
    start = text.find("{")
    if start < 0:
        return False
    depth = 0
    in_str = False
    escape = False
    opened = False
    for ch in text[start:]:
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            depth += 1
            opened = True
        elif ch == "}":
            depth -= 1
            if opened and depth == 0:
                return True
    return False


def looks_like_json_fragment(text: str) -> bool:
    sample = text.strip()
    if not sample:
        return False
    if sample[0] in '{[}],"\'`':
        return True
    marks = ('"op"', '"name"', '"actions"', '"barcode"', "schema_version", "{", "}")
    return any(mark in sample for mark in marks)


def _might_be_json_start(text: str) -> bool:
    sample = text.lstrip()
    if sample.startswith("{") or sample.startswith("```"):
        return True
    return "schema_version" in sample


def plan_paste(pending: str | None, text: str) -> tuple[str, str]:
    """Decide what to do with the next pasted piece.

    Returns ``apply`` with the full text, ``buffer`` with the text so far,
    or ``ignore`` when this message is not part of a JSON paste.
    """
    if pending and "schema_version" in text and "schema_version" in pending:
        pending = None
    if pending and not looks_like_json_fragment(text):
        return "ignore", pending
    joined = text if not pending else pending + text
    if json_object_closed(joined):
        return "apply", joined
    if not pending and not _might_be_json_start(text):
        return "ignore", text
    return "buffer", joined


@dataclass
class _Slot:
    text: str
    generation: int
    task: asyncio.Task[None] | None
    reply: Reply
    apply: Apply
    notified: bool


class PasteBuffer:
    def __init__(self, wait_sec: float = 1.5) -> None:
        self.wait_sec = wait_sec
        self._slots: dict[int, _Slot] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def clear(self, user_id: int) -> None:
        slot = self._slots.pop(user_id, None)
        if slot and slot.task and not slot.task.done():
            slot.task.cancel()

    def _lock(self, user_id: int) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_id] = lock
        return lock

    async def push(self, user_id: int, text: str, reply: Reply, apply: Apply) -> str:
        """Take one pasted piece. Returns applied, buffered, or ignored."""
        async with self._lock(user_id):
            slot = self._slots.get(user_id)
            pending = slot.text if slot else None
            action, joined = plan_paste(pending, text)
            if action == "ignore":
                return "ignored"
            if slot and slot.task and not slot.task.done():
                slot.task.cancel()
            if action == "apply":
                self._slots.pop(user_id, None)
                apply_fn: Apply | None = apply
            else:
                generation = slot.generation + 1 if slot else 1
                slot = _Slot(joined, generation, None, reply, apply, False)
                self._slots[user_id] = slot
                slot.task = asyncio.create_task(self._flush(user_id, generation))
                apply_fn = None
        if apply_fn is not None:
            await apply_fn(joined)
            return "applied"
        return "buffered"

    async def _flush(self, user_id: int, generation: int) -> None:
        try:
            await asyncio.sleep(self.wait_sec)
        except asyncio.CancelledError:
            return
        async with self._lock(user_id):
            slot = self._slots.get(user_id)
            if slot is None or slot.generation != generation:
                return
            if json_object_closed(slot.text):
                self._slots.pop(user_id, None)
                apply: Apply | None = slot.apply
                text = slot.text
                reply: Reply | None = None
            elif slot.notified:
                return
            else:
                slot.notified = True
                apply = None
                text = ""
                reply = slot.reply
        if apply is not None:
            await apply(text)
        elif reply is not None:
            await reply(NEED_MORE)


paste_buffer = PasteBuffer()

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from telethon import types
from telethon.errors import MessageIdInvalidError, MsgIdInvalidError

from burst_guard.cleanup import CleanupService
from burst_guard.logging import log_event
from burst_guard.metrics import Metrics
from burst_guard.models import CleanupRequest
from burst_guard.state import BurstStateService

DICE_EMOJI = "🎲"
type Session = tuple[int, int, int | None]  # chat, sender, forum topic


class DiceClient(Protocol):
    async def send_reply(
        self,
        entity: int,
        message: str,
        reply_to_message_id: int | None,
        *,
        parse_mode: str | None = None,
    ) -> object: ...

    async def send_dice(self, entity: int, reply_to_message_id: int) -> object: ...


def has_dice_media(message: object) -> bool:
    """Match strict-target photo/image media; exclude stickers, GIFs, voice, and files."""
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPhoto):
        return True
    if not isinstance(media, types.MessageMediaDocument):
        return False
    if getattr(message, "gif", None) is not None or getattr(message, "sticker", None) is not None:
        return False
    if getattr(message, "voice", None) is not None:
        return False
    document = getattr(media, "document", None)
    if document is None:
        return False
    mime_type = (getattr(document, "mime_type", None) or "").lower()
    if mime_type == "application/x-tgsticker":
        return False
    attributes = getattr(document, "attributes", None) or ()
    for attr in attributes:
        if isinstance(attr, (types.DocumentAttributeAnimated, types.DocumentAttributeSticker)):
            return False
        if isinstance(attr, types.DocumentAttributeAudio) and attr.voice:
            return False
    return mime_type.startswith("image/")


def dice_value(message: object) -> int | None:
    media = getattr(message, "media", None)
    if (
        not isinstance(media, types.MessageMediaDice)
        or media.emoticon != DICE_EMOJI
        or getattr(message, "fwd_from", None) is not None
        or getattr(message, "via_bot_id", None) is not None
    ):
        return None
    value = media.value
    return value if isinstance(value, int) and 1 <= value <= 6 else None


@dataclass(frozen=True, slots=True)
class _Challenge:
    prompt_id: int
    deadline: float
    timer: asyncio.Task[None]


class DiceService:
    """Each prompt has its own deadline. Claim a video before awaiting Telegram I/O."""

    def __init__(
        self,
        client: DiceClient,
        cleanup: CleanupService,
        metrics: Metrics,
        logger: logging.Logger,
        *,
        state: BurstStateService,
        timeout_seconds: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._cleanup = cleanup
        self._metrics = metrics
        self._logger = logger
        self._state = state
        self._timeout = timeout_seconds
        self._clock = clock
        self._sleep = sleep
        self._pending: dict[Session, dict[int, _Challenge]] = {}
        self._timers: set[asyncio.Task[None]] = set()
        self._closed = False

    async def challenge(
        self,
        session: Session,
        video_id: int,
        username: str | None,
        url_keys: frozenset[str] = frozenset(),
        *,
        initial_output_id: int | None = None,
    ) -> None:
        if self._closed or video_id in self._pending.get(session, {}):
            return
        chat_id, sender_id, topic_id = session
        await self._state.register_dice_source(
            chat_id,
            video_id,
            topic_id,
            url_keys,
            initial_output_id=initial_output_id,
        )
        mention = (
            f"@{username.removeprefix('@')}"
            if username
            else f'<a href="tg://user?id={sender_id}">@用户</a>'
        )
        prompt = (
            f"{mention} 请在 {self._timeout} 秒内掷出 {DICE_EMOJI}。点数大于我才能保留这条视频。"
        )
        parse_mode = None if username else "html"
        try:
            try:
                sent = await self._client.send_reply(
                    chat_id, prompt, video_id, parse_mode=parse_mode
                )
            except (MessageIdInvalidError, MsgIdInvalidError):
                # The sender may have removed the link before Telegram accepted our reply.
                sent = await self._client.send_reply(
                    chat_id, prompt, topic_id, parse_mode=parse_mode
                )
            prompt_id = getattr(sent, "id", None)
            if not isinstance(prompt_id, int):
                raise ValueError("Telegram did not return a prompt ID")
        except Exception as exc:
            await self._state.resolve_dice_source(chat_id, video_id, discard=False)
            self._send_failed(session, video_id, "prompt", exc)
            return

        if self._closed:
            await self._state.resolve_dice_source(chat_id, video_id, discard=False)
            return
        queue = self._pending.setdefault(session, {})
        if video_id in queue:
            return
        deadline = self._clock() + self._timeout
        timer = asyncio.create_task(
            self._expire(session, video_id, prompt_id, deadline), name=f"dice-{chat_id}-{video_id}"
        )
        self._timers.add(timer)
        timer.add_done_callback(self._timers.discard)
        queue[video_id] = _Challenge(prompt_id, deadline, timer)
        self._metrics.increment("dice_challenges")
        log_event(
            self._logger,
            logging.INFO,
            "dice_challenge_sent",
            chat_id=chat_id,
            sender_id=sender_id,
            message_id=video_id,
            timeout_seconds=self._timeout,
        )

    async def roll(self, session: Session, message_id: int, value: int) -> None:
        queue = self._pending.get(session)
        if not queue:
            return
        now = self._clock()
        for video_id, challenge in queue.items():
            if message_id > challenge.prompt_id and now < challenge.deadline:
                self._remove(session, video_id)
                challenge.timer.cancel()
                break
        else:
            return

        chat_id, sender_id, _ = session
        try:
            sent = await self._client.send_dice(chat_id, message_id)
            bot_value = dice_value(sent)
            if bot_value is None:
                raise ValueError("Telegram did not return a valid dice roll")
        except Exception as exc:
            await self._state.resolve_dice_source(chat_id, video_id, discard=False)
            self._send_failed(session, video_id, "roll", exc)
            return

        won = value > bot_value
        self._metrics.increment("dice_won" if won else "dice_lost")
        log_event(
            self._logger,
            logging.INFO,
            "dice_decided",
            chat_id=chat_id,
            sender_id=sender_id,
            message_id=video_id,
            user_value=value,
            bot_value=bot_value,
            retained=won,
        )
        if won:
            await self._state.resolve_dice_source(chat_id, video_id, discard=False)
        else:
            await self._delete(chat_id, video_id, "dice_lost")

    async def _expire(
        self, session: Session, video_id: int, prompt_id: int, deadline: float
    ) -> None:
        await self._sleep(max(0.0, deadline - self._clock()))
        self._remove(session, video_id)
        self._metrics.increment("dice_timeouts")
        chat_id = session[0]
        if await self._delete(chat_id, video_id, "dice_timeout"):
            try:
                await self._client.send_reply(chat_id, "掷骰超时。已删除这条视频。", prompt_id)
            except Exception as exc:
                self._send_failed(session, video_id, "timeout_notice", exc)

    def _remove(self, session: Session, video_id: int) -> None:
        queue = self._pending[session]
        del queue[video_id]
        if not queue:
            del self._pending[session]

    async def _delete(self, chat_id: int, video_id: int, reason: str) -> bool:
        outputs = await self._state.resolve_dice_source(chat_id, video_id, discard=True)
        request = CleanupRequest(
            chat_id, (video_id, *outputs), reason, f"dice-{chat_id}-{video_id}"
        )
        report = await self._cleanup.execute(request)
        return report.deleted > 0

    def _send_failed(self, session: Session, video_id: int, stage: str, exc: Exception) -> None:
        self._metrics.increment("dice_send_failed")
        log_event(
            self._logger,
            logging.ERROR,
            "dice_send_failed",
            chat_id=session[0],
            sender_id=session[1],
            message_id=video_id,
            stage=stage,
            error_type=type(exc).__name__,
        )

    async def close(self) -> None:
        self._closed = True
        for task in self._timers:
            task.cancel()
        for session, queue in self._pending.items():
            for video_id in queue:
                await self._state.resolve_dice_source(session[0], video_id, discard=False)
        self._pending.clear()
        if self._timers:
            await asyncio.gather(*self._timers, return_exceptions=True)

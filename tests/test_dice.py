from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest
from telethon import types
from telethon.errors import ChatAdminRequiredError, MessageIdInvalidError

from burst_guard.app import TelegramMessageAdapter
from burst_guard.cleanup import CleanupService
from burst_guard.config import Settings
from burst_guard.dice import DiceService
from burst_guard.handlers import TelegramUpdateHandler
from burst_guard.metrics import Metrics
from burst_guard.state import BurstStateService

LOGGER = logging.getLogger("test-dice")
SESSION = (-1001, 101, None)
DOUYIN_SHORT = "https://v.douyin.com/YqdXutcS0mc/"
DOUYIN_EXPANDED = "https://www.iesdouyin.com/share/video/7719820017793329083/"


def die(value: int, emoji: str = "🎲") -> types.MessageMediaDice:
    return types.MessageMediaDice(value=value, emoticon=emoji)


def document(mime: str, *attributes: object) -> types.MessageMediaDocument:
    return types.MessageMediaDocument(
        document=types.Document(1, 0, b"", None, mime, 100, 1, list(attributes))
    )


def event(
    message_id: int,
    *,
    sender_id: int | None = 101,
    username: str | None = None,
    chat_id: int = -1001,
    bot: bool = False,
    is_group: bool = True,
    **fields: Any,
) -> SimpleNamespace:
    message = types.Message(message_id, types.PeerChat(-chat_id), **fields)
    sender = SimpleNamespace(username=username, bot=bot)
    return SimpleNamespace(
        chat_id=chat_id,
        sender_id=sender_id,
        is_group=is_group,
        message=message,
        get_sender=AsyncMock(return_value=sender),
    )


def parser_video(
    message_id: int,
    url: str | None = None,
    *,
    reply_to: int | None = None,
    topic: int | None = None,
    sender_id: int = 88,
    bot: bool = True,
    chat_id: int = -1001,
) -> SimpleNamespace:
    header = None
    if reply_to or topic:
        header = types.MessageReplyHeader(
            reply_to_msg_id=reply_to or topic,
            reply_to_top_id=topic if reply_to else None,
            forum_topic=topic is not None,
        )
    return event(
        message_id,
        sender_id=sender_id,
        bot=bot,
        chat_id=chat_id,
        media=document("video/mp4"),
        reply_to=header,
        message="Source" if url else "",
        entities=[types.MessageEntityTextUrl(0, 6, url)] if url else [],
    )


class Telegram:
    def __init__(self) -> None:
        self.send_message = AsyncMock(
            side_effect=lambda *args, reply_to, **kwargs: SimpleNamespace(id=reply_to + 1)
        )
        self.send_file = AsyncMock(return_value=SimpleNamespace(media=die(3)))
        self.delete_messages = AsyncMock()
        self.metrics = Metrics()
        self.adapter = TelegramMessageAdapter(self)

    def cleanup(self, *, dry_run: bool = False) -> CleanupService:
        return CleanupService(
            self,
            batch_size=100,
            retry_limit=0,
            dry_run=dry_run,
            metrics=self.metrics,
            logger=LOGGER,
        )


@pytest.fixture
def telegram() -> Telegram:
    return Telegram()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def handler(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[TelegramUpdateHandler]:
    settings = settings_factory(
        dice_enabled=True,
        dry_run=getattr(request, "param", False),
        threshold=2,
        parser_sender_ids="88",
        video_domains="youtube.com,bilibili.com,douyin.com",
        idempotency_ttl_seconds=10,
    )
    monkeypatch.setattr(
        "burst_guard.handlers.DiceService",
        partial(DiceService, clock=lambda: clock.now, sleep=clock.sleep),
    )
    handler = TelegramUpdateHandler(
        settings,
        BurstStateService(
            settings.threshold, settings.idempotency_ttl_seconds, clock=lambda: clock.now
        ),
        telegram.cleanup(dry_run=settings.dry_run),
        telegram.metrics,
        LOGGER,
        dice_client=telegram.adapter,
    )
    try:
        yield handler
    finally:
        await handler.close()


@pytest.mark.parametrize(
    "fields",
    [
        {"media": document("application/octet-stream", types.DocumentAttributeVideo(1, 10, 10))},
        {
            "media": document(
                "application/octet-stream", types.DocumentAttributeVideo(1, 10, 10, True)
            )
        },
        {"media": document("VIDEO/webm")},
        {"message": "看 https://m.youtube.com/1 和 https://youtube.com/2"},
        {"message": "https://youtube.com/1", "media": document("image/jpeg")},
        {"message": "youtube.com/1", "entities": [types.MessageEntityUrl(0, 13)]},
        {
            "message": "看这里",
            "entities": [types.MessageEntityTextUrl(0, 3, "https://youtube.com/1")],
        },
    ],
    ids=["video", "video-note", "video-document", "text", "caption", "url", "text-link"],
)
async def test_candidate_prompts_once_and_mentions_username(
    handler: TelegramUpdateHandler, telegram: Telegram, fields: dict[str, Any]
) -> None:
    video = event(10, sender_id=202, username="Video_User", **fields)
    await handler(video)
    await handler(video)

    telegram.send_message.assert_awaited_once()
    prompt = telegram.send_message.await_args
    assert prompt.args[0] == -1001 and prompt.kwargs["reply_to"] == 10
    assert "@Video_User" in prompt.args[1] and "30 秒" in prompt.args[1] and "🎲" in prompt.args[1]
    telegram.delete_messages.assert_not_awaited()


async def test_separate_caption_and_id_mention_without_username(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    video = event(10)
    video.message.caption = "https://youtube.com/1"
    await handler(video)

    prompt = telegram.send_message.await_args
    assert 'href="tg://user?id=101"' in prompt.args[1]
    assert prompt.kwargs["parse_mode"] == "html"


async def test_non_candidates_are_ignored(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    media = document("video/mp4")
    for message in (
        event(1, media=media, sender_id=999),
        event(2, media=media, sender_id=None, username="video_user"),
        event(3, media=media, bot=True),
        event(4, media=media, sender_id=88, username="Video_User"),
        event(5, media=media, chat_id=-9999),
        event(6, media=media, is_group=False),
        event(7, media=media, out=True),
        event(8, message="ordinary"),
        event(9, media=document("image/png")),
        event(10, media=document("video/mp4", types.DocumentAttributeAnimated())),
        event(11, message="https://youtube.com.evil.org/1"),
        event(12, message="https://youtube.com/1", sender_id=999),
    ):
        await handler(message)

    telegram.send_message.assert_not_awaited()
    telegram.delete_messages.assert_not_awaited()


@pytest.mark.parametrize(("value", "deleted"), [(6, False), (3, True), (1, True)])
async def test_user_must_strictly_beat_telegram_roll(
    handler: TelegramUpdateHandler, telegram: Telegram, value: int, deleted: bool
) -> None:
    await handler(event(10, media=document("video/mp4")))
    await handler(event(12, media=die(value)))
    await handler(event(13, media=die(6)))

    telegram.send_file.assert_awaited_once()
    roll = telegram.send_file.await_args
    assert roll.args[0] == -1001 and roll.kwargs["reply_to"] == 12
    assert isinstance(roll.args[1], types.InputMediaDice) and roll.args[1].emoticon == "🎲"
    assert telegram.delete_messages.await_args_list == ([call(-1001, (10,))] if deleted else [])


async def test_only_fresh_authentic_dice_from_same_user_chat_and_topic_count(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    topic = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7)
    await handler(event(10, message="https://youtube.com/1", reply_to=topic))
    for invalid in (
        event(8, media=die(6), reply_to=topic),
        event(12, media=die(6), reply_to=topic, sender_id=202, username="Video_User"),
        event(13, media=die(6), reply_to=topic, chat_id=-1002),
        event(14, media=die(6), reply_to=topic, fwd_from=types.MessageFwdHeader(None)),
        event(15, media=die(6, "🎯"), reply_to=topic),
        event(16, message="🎲", reply_to=topic),
        event(17, media=die(7), reply_to=topic),
        event(18, media=die(0), reply_to=topic),
        event(19, media=die(6), reply_to=topic, via_bot_id=999),
        event(20, media=die(6)),
        event(21, media=die(6), reply_to=topic, bot=True),
        event(22, media=die(6), reply_to=topic, out=True),
    ):
        await handler(invalid)
    telegram.send_file.assert_not_awaited()

    reply = types.MessageReplyHeader(forum_topic=True, reply_to_top_id=7, reply_to_msg_id=11)
    await handler(event(23, media=die(2), reply_to=reply))
    telegram.delete_messages.assert_awaited_once_with(-1001, (10,))


async def test_fifo_rolls_do_not_reenter_the_random_window_or_reuse_one_die(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    for message_id in (10, 20, 30):
        await handler(event(message_id, message="https://youtube.com/1"))
    telegram.delete_messages.assert_not_awaited()

    first_roll = event(32, media=die(6))
    await asyncio.gather(handler(first_roll), handler(first_roll))
    await handler(event(33, media=die(3)))
    await handler(event(34, media=die(1)))
    assert telegram.send_file.await_count == 3
    assert telegram.delete_messages.await_args_list == [call(-1001, (20,)), call(-1001, (30,))]


async def test_challenge_is_claimed_before_bot_roll_finishes(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    released = asyncio.Event()

    async def slow_roll(*args: object, **kwargs: object) -> object:
        await released.wait()
        return SimpleNamespace(media=die(4))

    telegram.send_file.side_effect = slow_roll
    await handler(event(10, media=document("video/mp4")))
    rolls = [asyncio.create_task(handler(event(i, media=die(3)))) for i in (12, 13)]
    await asyncio.sleep(0)
    released.set()
    await asyncio.gather(*rolls)
    telegram.send_file.assert_awaited_once()
    telegram.delete_messages.assert_awaited_once_with(-1001, (10,))


@pytest.mark.parametrize("stage", ["prompt", "roll", "invalid_result"])
async def test_send_failure_keeps_video_and_does_not_consume_more_rolls(
    handler: TelegramUpdateHandler, telegram: Telegram, stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    if stage == "prompt":
        telegram.send_message.side_effect = OSError("private details")
    elif stage == "roll":
        telegram.send_file.side_effect = OSError("private details")
    else:
        telegram.send_file.return_value = None
    await handler(event(10, message="https://youtube.com/private"))
    await handler(event(12, media=die(1)))
    await handler(event(13, media=die(1)))
    await handler(parser_video(14, "https://youtube.com/private"))

    assert telegram.send_file.await_count == (0 if stage == "prompt" else 1)
    telegram.delete_messages.assert_not_awaited()
    assert "dice_send_failed" in caplog.messages and "private" not in caplog.text


@pytest.mark.parametrize("match", ["reply", "url", "fifo"])
async def test_douyin_timeout_includes_parser_video_even_when_ttl_is_shorter(
    handler: TelegramUpdateHandler, telegram: Telegram, clock: Clock, match: str
) -> None:
    await handler(event(415291, message=f"{DOUYIN_SHORT} 07/21 :6pm NJi:/ S@Y.ZM"))
    await asyncio.sleep(0)
    clock.now = 20
    video = parser_video(
        415293,
        DOUYIN_SHORT if match == "url" else DOUYIN_EXPANDED,
        reply_to=415291 if match == "reply" else None,
        sender_id=88 if match == "fifo" else 500,
        bot=match != "fifo",
    )
    await handler(video)
    await handler(video)
    telegram.send_message.assert_awaited_once()
    telegram.delete_messages.assert_not_awaited()

    await clock.wake(30)
    telegram.delete_messages.assert_awaited_once_with(-1001, (415291, 415293))
    assert telegram.metrics.get("duplicate_updates") == 1
    assert "超时" in telegram.send_message.await_args.args[1]


@pytest.mark.parametrize("value", [1, 3])
async def test_loss_or_tie_deletes_all_outputs_and_late_expanded_url(
    handler: TelegramUpdateHandler, telegram: Telegram, value: int
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(parser_video(12, DOUYIN_EXPANDED))
    await handler(parser_video(13, reply_to=10, sender_id=500))
    await handler(parser_video(14, DOUYIN_SHORT, sender_id=500))
    await handler(parser_video(15, DOUYIN_EXPANDED, sender_id=500))
    await handler(event(16, media=die(value)))
    telegram.delete_messages.assert_awaited_once_with(-1001, (10, 12, 13, 14, 15))

    late = parser_video(17, DOUYIN_EXPANDED)
    await handler(late)
    await handler(late)
    assert telegram.delete_messages.await_args_list == [
        call(-1001, (10, 12, 13, 14, 15)),
        call(-1001, (17,)),
    ]
    assert telegram.metrics.get("deletions_planned") == 6
    assert telegram.metrics.get("candidate_messages") == 1


async def test_win_keeps_early_and_late_parser_videos_without_consuming_next_link(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(parser_video(12, DOUYIN_EXPANDED))
    await handler(event(13, media=die(6)))
    await handler(event(20, message="https://youtube.com/other"))
    await handler(event(22, media=die(1)))
    await handler(parser_video(23, DOUYIN_EXPANDED))
    await handler(parser_video(24, DOUYIN_SHORT))
    await handler(parser_video(25, reply_to=10))
    await handler(parser_video(26))

    assert telegram.delete_messages.await_args_list == [call(-1001, (20,)), call(-1001, (26,))]
    assert telegram.metrics.get("dice_won") == 1


@pytest.mark.parametrize("result", ["timeout", "loss", "win"])
async def test_first_output_after_decision_obeys_result_until_ttl(
    handler: TelegramUpdateHandler, telegram: Telegram, clock: Clock, result: str
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    if result == "timeout":
        await asyncio.sleep(0)
        await clock.wake(30)
    else:
        await handler(event(12, media=die(6 if result == "win" else 1)))
    clock.now += 9
    await handler(parser_video(13, DOUYIN_EXPANDED))
    await handler(parser_video(14, reply_to=10))
    clock.now += 1
    await handler(parser_video(15, DOUYIN_EXPANDED))
    await handler(parser_video(16, reply_to=10))

    expected = [] if result == "win" else [call(-1001, (i,)) for i in (10, 13, 14)]
    assert telegram.delete_messages.await_args_list == expected


@pytest.mark.parametrize("reject_batch", [False, True], ids=["ignored-id", "invalid-id"])
@pytest.mark.parametrize("times_out", [False, True], ids=["loss", "timeout"])
async def test_user_deleted_link_does_not_strand_parser_video(
    handler: TelegramUpdateHandler,
    telegram: Telegram,
    clock: Clock,
    reject_batch: bool,
    times_out: bool,
) -> None:
    visible = {10}

    async def delete(chat_id: int, ids: tuple[int, ...]) -> object:
        if reject_batch and 10 in ids:
            raise MessageIdInvalidError(None)
        removed = visible.intersection(ids)
        visible.difference_update(ids)
        return [types.messages.AffectedMessages(pts=100, pts_count=len(removed))]

    telegram.delete_messages.side_effect = delete
    await handler(event(10, message=DOUYIN_SHORT))
    visible.remove(10)
    visible.add(12)
    await handler(parser_video(12, DOUYIN_EXPANDED))
    if times_out:
        await asyncio.sleep(0)
        await clock.wake(30)
        assert telegram.metrics.get("dice_timeouts") == 1
    else:
        await handler(event(13, media=die(2)))
        assert telegram.metrics.get("dice_lost") == 1
    assert not visible
    assert telegram.metrics.get("deletions_planned") == 2
    assert telegram.metrics.get("deletions_failed") == int(reject_batch)


@pytest.mark.parametrize("topic", [None, 7])
async def test_link_disappears_before_challenge_prompt_is_delivered(
    handler: TelegramUpdateHandler, telegram: Telegram, topic: int | None
) -> None:
    telegram.send_message.side_effect = [MessageIdInvalidError(None), SimpleNamespace(id=11)]
    header = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic) if topic else None
    await handler(event(10, message=DOUYIN_SHORT, reply_to=header))
    assert [c.kwargs["reply_to"] for c in telegram.send_message.await_args_list] == [10, topic]
    await handler(parser_video(12, DOUYIN_EXPANDED, topic=topic))
    await handler(event(13, media=die(1), reply_to=header))
    telegram.delete_messages.assert_awaited_once_with(-1001, (10, 12))


async def test_bare_bv_matches_full_source_before_fifo_and_handles_late_outputs(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    full = "https://www.bilibili.com/video/BV1vN7G6uE2Q?spm_id_from=123"
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(event(20, message="推荐 BV1vN7G6uE2Q"))
    await handler(parser_video(22, full))
    await handler(parser_video(23))
    await handler(event(24, media=die(5)))
    await handler(event(25, media=die(1)))
    await handler(parser_video(26, full, sender_id=500))

    assert telegram.delete_messages.await_args_list == [call(-1001, (20, 22)), call(-1001, (26,))]


async def test_other_senders_links_and_unknown_replies_cannot_steal_a_challenge(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    other = "https://youtube.com/other"
    await handler(event(5, sender_id=999, message=other))
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(event(12, media=die(1)))
    await handler(parser_video(13, reply_to=3))
    await handler(parser_video(14))
    await handler(parser_video(15, other))
    await handler(parser_video(16, DOUYIN_SHORT, reply_to=5))
    await handler(parser_video(17, reply_to=10, bot=False, sender_id=999))
    await handler(parser_video(18, DOUYIN_EXPANDED))

    telegram.send_message.assert_awaited_once()
    assert telegram.delete_messages.await_args_list == [call(-1001, (10,)), call(-1001, (18,))]


@pytest.mark.parametrize("other_target", [False, True], ids=["non-target", "winner"])
async def test_shared_link_is_protected_but_explicit_replies_are_unambiguous(
    handler: TelegramUpdateHandler, telegram: Telegram, other_target: bool
) -> None:
    await handler(event(10, message=DOUYIN_SHORT, sender_id=101 if other_target else 999))
    if other_target:
        await handler(event(12, media=die(6)))
    await handler(event(20, message=DOUYIN_SHORT))
    await handler(parser_video(22, DOUYIN_SHORT))
    await handler(parser_video(23, DOUYIN_SHORT, reply_to=20))
    await handler(event(24, media=die(3)))
    await handler(parser_video(25, DOUYIN_SHORT))
    await handler(parser_video(26, DOUYIN_SHORT, reply_to=10))
    telegram.delete_messages.assert_awaited_once_with(-1001, (20, 23))


@pytest.mark.parametrize("winner", [None, 1, 2])
async def test_shared_output_waits_until_all_matching_challenges_lose(
    handler: TelegramUpdateHandler, telegram: Telegram, winner: int | None
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(event(20, message=DOUYIN_SHORT))
    await handler(parser_video(22, DOUYIN_SHORT))
    await handler(event(23, media=die(6 if winner == 1 else 1)))
    first = [] if winner == 1 else [call(-1001, (10,))]
    assert telegram.delete_messages.await_args_list == first
    await handler(event(24, media=die(6 if winner == 2 else 1)))
    if winner != 2:
        first.append(call(-1001, (20,) if winner else (20, 22)))
    assert telegram.delete_messages.await_args_list == first


async def test_direct_reply_to_video_takes_priority_over_link_queue(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(event(20, media=document("video/webm")))
    await handler(parser_video(22, reply_to=20))
    await handler(parser_video(23, DOUYIN_EXPANDED))
    await handler(event(24, media=die(6)))
    await handler(event(25, media=die(1)))
    telegram.delete_messages.assert_awaited_once_with(-1001, (20, 22))


async def test_only_parser_video_in_same_chat_and_topic_consumes_fifo(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    topic = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7)
    await handler(event(10, message=DOUYIN_SHORT, reply_to=topic))
    await handler(parser_video(12, topic=8))
    await handler(parser_video(13, topic=7, chat_id=-1002))
    await handler(parser_video(14, topic=7, sender_id=500))
    await handler(event(15, sender_id=88, message=DOUYIN_SHORT, reply_to=topic))
    gif = document("video/mp4", types.DocumentAttributeAnimated())
    await handler(event(16, sender_id=88, media=gif, reply_to=topic))
    await handler(parser_video(17, topic=7))
    await handler(event(18, media=die(3), reply_to=topic))
    telegram.delete_messages.assert_awaited_once_with(-1001, (10, 17))


@pytest.mark.parametrize("handler", [True], indirect=True)
async def test_parser_dry_run_plans_early_and_late_deletions_only(
    handler: TelegramUpdateHandler, telegram: Telegram, clock: Clock
) -> None:
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(parser_video(12, DOUYIN_EXPANDED))
    await asyncio.sleep(0)
    await clock.wake(30)
    await handler(parser_video(13, reply_to=10))
    assert telegram.metrics.get("deletions_planned") == 3
    telegram.delete_messages.assert_not_awaited()
    telegram.send_message.assert_awaited_once()


async def test_outputs_arriving_during_telegram_io_follow_the_decision(
    handler: TelegramUpdateHandler, telegram: Telegram
) -> None:
    async def prompt(*args: object, **kwargs: object) -> object:
        await handler(parser_video(12, DOUYIN_EXPANDED))
        return SimpleNamespace(id=11)

    async def roll(*args: object, **kwargs: object) -> object:
        await handler(parser_video(14, reply_to=10))
        return SimpleNamespace(media=die(4))

    async def delete(chat_id: int, ids: tuple[int, ...]) -> None:
        if 10 in ids:
            await handler(parser_video(15, DOUYIN_EXPANDED))

    telegram.send_message.side_effect = prompt
    telegram.send_file.side_effect = roll
    telegram.delete_messages.side_effect = delete
    await handler(event(10, message=DOUYIN_SHORT))
    await handler(event(13, media=die(3)))
    assert telegram.delete_messages.await_args_list == [
        call(-1001, (10, 12, 14)),
        call(-1001, (15,)),
    ]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.waiters: dict[float, asyncio.Event] = {}

    async def sleep(self, delay: float) -> None:
        await self.waiters.setdefault(self.now + delay, asyncio.Event()).wait()

    def service(self, telegram: Telegram, *, dry_run: bool = False) -> DiceService:
        return DiceService(
            telegram.adapter,
            telegram.cleanup(dry_run=dry_run),
            telegram.metrics,
            LOGGER,
            state=BurstStateService(2, 60, clock=lambda: self.now),
            timeout_seconds=30,
            clock=lambda: self.now,
            sleep=self.sleep,
        )

    async def wake(self, deadline: float) -> None:
        self.now = deadline
        self.waiters[deadline].set()
        await asyncio.sleep(0)


async def test_deadline_excludes_late_roll_even_before_timer_runs(telegram: Telegram) -> None:
    clock = Clock()
    service = clock.service(telegram)
    try:
        await service.challenge(SESSION, 10, None)
        await asyncio.sleep(0)
        clock.now = 5
        await service.challenge(SESSION, 20, None)
        await asyncio.sleep(0)
        clock.now = 30
        await service.roll(SESSION, 22, 6)
        await clock.wake(30)
        await clock.wake(35)
        await service.roll(SESSION, 23, 1)

        telegram.send_file.assert_awaited_once()
        telegram.delete_messages.assert_awaited_once_with(-1001, (10,))
        notice = telegram.send_message.await_args
        assert notice.kwargs["reply_to"] == 11 and "超时" in notice.args[1]
    finally:
        await service.close()


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (ChatAdminRequiredError(None), "permission"),
        (MessageIdInvalidError(None), "invalid_message"),
    ],
)
async def test_timeout_delete_failure_is_logged_without_false_notice(
    telegram: Telegram, error: Exception, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    service = clock.service(telegram)
    telegram.delete_messages.side_effect = error
    try:
        await service.challenge(SESSION, 10, None)
        await asyncio.sleep(0)
        await clock.wake(30)
        await service.roll(SESSION, 12, 1)
        telegram.send_file.assert_not_awaited()
        telegram.send_message.assert_awaited_once()
        assert any(
            record.message == "cleanup_failed" and record.fields["failure"] == failure
            for record in caplog.records
        )
    finally:
        await service.close()


async def test_dry_run_never_deletes_or_claims_timeout_deletion(telegram: Telegram) -> None:
    clock = Clock()
    service = clock.service(telegram, dry_run=True)
    try:
        await service.challenge(SESSION, 10, None)
        await service.challenge(SESSION, 20, None)
        await service.roll(SESSION, 22, 3)
        await asyncio.sleep(0)
        await clock.wake(30)
        assert telegram.metrics.get("deletions_planned") == 2
        assert telegram.send_message.await_count == 2
        telegram.delete_messages.assert_not_awaited()
    finally:
        await service.close()


async def test_shutdown_cancels_pending_challenges(telegram: Telegram) -> None:
    clock = Clock()
    service = clock.service(telegram)
    await service.challenge(SESSION, 10, None)
    await service.challenge(SESSION, 20, None)
    await asyncio.sleep(0)
    await service.close()
    await clock.wake(30)
    await service.roll(SESSION, 22, 1)
    telegram.send_file.assert_not_awaited()
    telegram.delete_messages.assert_not_awaited()


def _strict_handler(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    resolver: AsyncMock,
    *,
    strict_targets: str = "896106802",
    targets: str = "896106802,642609087",
    chat_ids: str = "-1002250066065",
) -> TelegramUpdateHandler:
    settings = settings_factory(
        dice_enabled=True,
        dry_run=False,
        chat_ids=chat_ids,
        targets=targets,
        dice_strict_targets=strict_targets,
        parser_sender_ids="7947627028",
        video_domains="youtube.com,bilibili.com,douyin.com",
        idempotency_ttl_seconds=60,
    )
    monkeypatch.setattr(
        "burst_guard.handlers.DiceService",
        partial(DiceService, clock=lambda: clock.now, sleep=clock.sleep),
    )
    return TelegramUpdateHandler(
        settings,
        BurstStateService(
            settings.threshold, settings.idempotency_ttl_seconds, clock=lambda: clock.now
        ),
        telegram.cleanup(dry_run=False),
        telegram.metrics,
        LOGGER,
        dice_client=telegram.adapter,
        message_sender_resolver=resolver,
    )


@pytest.mark.parametrize(
    "media",
    [
        types.MessageMediaPhoto(photo=None),
        document("image/png"),
    ],
)
async def test_strict_target_photo_media_triggers_dice_challenge(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    media: Any,
) -> None:
    resolver = AsyncMock(return_value=None)
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        await h(
            event(
                10, sender_id=896106802, username="DuNai_233", chat_id=-1002250066065, media=media
            )
        )
        assert telegram.send_message.await_count == 1
        assert telegram.send_message.await_args.kwargs["reply_to"] == 10
        assert "@DuNai_233" in telegram.send_message.await_args.args[1]
    finally:
        await h.close()


@pytest.mark.parametrize(
    "media",
    [
        document("video/mp4", types.DocumentAttributeAnimated()),
        document("image/webp", types.DocumentAttributeSticker("", None)),
        document("application/x-tgsticker", types.DocumentAttributeSticker("", None)),
        document(
            "video/webm",
            types.DocumentAttributeVideo(1, 10, 10),
            types.DocumentAttributeSticker("", None),
        ),
        document("audio/ogg", types.DocumentAttributeAudio(duration=3, voice=True)),
        document("application/pdf"),
        document("text/plain"),
    ],
)
async def test_strict_target_excluded_media_does_not_trigger(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    media: Any,
) -> None:
    resolver = AsyncMock(return_value=None)
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        await h(
            event(
                10, sender_id=896106802, username="DuNai_233", chat_id=-1002250066065, media=media
            )
        )
        telegram.send_message.assert_not_awaited()
    finally:
        await h.close()


async def test_strict_target_webpage_and_non_strict_photo_do_not_trigger(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = AsyncMock(return_value=None)
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        await h(
            event(
                10,
                sender_id=896106802,
                chat_id=-1002250066065,
                message="https://example.com",
                media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
            )
        )
        await h(event(11, sender_id=642609087, chat_id=-1002250066065, media=document("image/png")))
        telegram.send_message.assert_not_awaited()
    finally:
        await h.close()


async def test_bot_reply_to_deleted_strict_target_recovers_via_admin_log_and_cleans_up(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002250066065
    resolver = AsyncMock(return_value=(896106802, "DuNai_233", "admin_log"))
    telegram.send_message.side_effect = [
        MessageIdInvalidError(request=None),
        SimpleNamespace(id=415446),
        SimpleNamespace(id=415447),
    ]
    telegram.delete_messages.side_effect = [
        MessageIdInvalidError(request=None),
        MessageIdInvalidError(request=None),
        None,
    ]
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        await h(
            parser_video(
                415445,
                "https://www.bilibili.com/video/BV1EuyHzQEeU/",
                reply_to=415443,
                sender_id=7947627028,
                bot=True,
                chat_id=chat_id,
            )
        )
        resolver.assert_awaited_once_with(chat_id, 415443)
        assert telegram.send_message.await_count == 2
        assert telegram.send_message.await_args_list[0].kwargs["reply_to"] == 415443
        assert telegram.send_message.await_args_list[1].kwargs["reply_to"] is None
        await asyncio.sleep(0)
        await clock.wake(30)
        assert telegram.delete_messages.await_args_list[-1] == call(chat_id, (415445,))
    finally:
        await h.close()


async def test_bot_placeholder_then_video_starts_single_challenge_and_deletes_late_video(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002250066065
    resolver = AsyncMock(return_value=(896106802, "DuNai_233", "admin_log"))
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        placeholder = event(
            415444,
            sender_id=7947627028,
            bot=True,
            chat_id=chat_id,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=415443),
            message="▎上 传 中...",
        )
        await h(placeholder)
        assert telegram.send_message.await_count == 1
        resolver.assert_awaited_once_with(chat_id, 415443)
        await asyncio.sleep(0)
        await clock.wake(30)
        assert telegram.delete_messages.await_args_list == [call(chat_id, (415443, 415444))]

        # Late video replying to the same deleted message is immediately removed without new dice.
        await h(
            parser_video(
                415445,
                "https://www.bilibili.com/video/BV1EuyHzQEeU/",
                reply_to=415443,
                sender_id=7947627028,
                bot=True,
                chat_id=chat_id,
            )
        )
        assert resolver.await_count == 1
        assert telegram.delete_messages.await_args_list[-1] == call(chat_id, (415445,))
    finally:
        await h.close()


async def test_bot_reply_to_non_strict_target_does_not_trigger(
    settings_factory: Callable[..., Settings],
    telegram: Telegram,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002250066065
    resolver = AsyncMock(return_value=(642609087, "other_user", "message"))
    h = _strict_handler(settings_factory, telegram, clock, monkeypatch, resolver)
    try:
        await h(
            parser_video(
                500,
                "https://www.bilibili.com/video/BV1EuyHzQEeU/",
                reply_to=499,
                sender_id=7947627028,
                bot=True,
                chat_id=chat_id,
            )
        )
        resolver.assert_awaited_once_with(chat_id, 499)
        telegram.send_message.assert_not_awaited()
    finally:
        await h.close()


async def test_resolve_message_sender_uses_message_then_admin_log() -> None:
    chat_id = -1002250066065
    client = AsyncMock()
    client.get_messages.return_value = SimpleNamespace(
        sender_id=896106802, sender=SimpleNamespace(username="DuNai_233")
    )
    adapter = TelegramMessageAdapter(client, LOGGER)
    assert await adapter.resolve_message_sender(chat_id, 10) == (896106802, "DuNai_233", "message")

    client.get_messages.return_value = None
    client.get_input_entity.return_value = types.InputPeerChannel(2250066065, 0)
    deleted_msg = SimpleNamespace(id=415443, from_id=SimpleNamespace(user_id=896106802))
    client.return_value = SimpleNamespace(
        users=[SimpleNamespace(id=896106802, username="DuNai_233")],
        events=[SimpleNamespace(action=SimpleNamespace(message=deleted_msg))],
    )
    assert await adapter.resolve_message_sender(chat_id, 415443) == (
        896106802,
        "DuNai_233",
        "admin_log",
    )

    client.side_effect = ChatAdminRequiredError(request=None)
    assert await adapter.resolve_message_sender(chat_id, 415443) is None

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from burst_guard.classifier import candidate_url_keys, has_video_media
from burst_guard.cleanup import CleanupService
from burst_guard.config import Settings
from burst_guard.dice import DiceClient, DiceService, dice_value, has_dice_media
from burst_guard.interaction import InfoReplyService, ReplySender
from burst_guard.logging import log_event
from burst_guard.metrics import Metrics
from burst_guard.models import IncomingMessage
from burst_guard.notifications import SanctionNotifier
from burst_guard.state import BurstStateService

type MessageSenderResolver = Callable[[int, int], Awaitable[tuple[int, str | None, str] | None]]


def _entity_urls(message: Any) -> tuple[str, ...]:
    urls: list[str] = []
    for entity in getattr(message, "entities", None) or ():
        hidden_url = getattr(entity, "url", None)
        if hidden_url:
            urls.append(str(hidden_url))
    get_entities_text = getattr(message, "get_entities_text", None)
    if callable(get_entities_text):
        for entity, text in get_entities_text():
            if type(entity).__name__ == "MessageEntityUrl" and text:
                urls.append(str(text))
    reply_markup = getattr(message, "reply_markup", None)
    for row in getattr(reply_markup, "rows", None) or ():
        for button in getattr(row, "buttons", None) or ():
            button_url = getattr(button, "url", None)
            if button_url:
                urls.append(str(button_url))
    web_preview = getattr(message, "web_preview", None)
    for attribute in ("url", "display_url"):
        preview_url = getattr(web_preview, attribute, None)
        if preview_url:
            urls.append(str(preview_url))
    return tuple(urls)


def to_incoming_message(event: Any, sender: Any) -> IncomingMessage:
    message = event.message
    document = getattr(message, "document", None)
    sender_id = getattr(event, "sender_id", None)
    if not isinstance(sender_id, int) or sender_id <= 0:
        sender_id = None
    username = getattr(sender, "username", None)
    reply_to_message_id = getattr(message, "reply_to_msg_id", None)
    if reply_to_message_id is None:
        reply_to = getattr(message, "reply_to", None)
        reply_to_message_id = getattr(reply_to, "reply_to_msg_id", None)
    if not isinstance(reply_to_message_id, int) or reply_to_message_id <= 0:
        reply_to_message_id = None
    return IncomingMessage(
        chat_id=int(event.chat_id),
        message_id=int(message.id),
        sender_id=sender_id,
        sender_username=str(username) if username else None,
        reply_to_message_id=reply_to_message_id,
        text=getattr(message, "message", None),
        caption=getattr(message, "caption", None),
        entity_urls=_entity_urls(message),
        has_video=getattr(message, "video", None) is not None,
        has_video_note=getattr(message, "video_note", None) is not None,
        is_animated=getattr(message, "gif", None) is not None,
        is_sticker=getattr(message, "sticker", None) is not None,
        document_mime_type=getattr(document, "mime_type", None),
    )


class TelegramUpdateHandler:
    def __init__(
        self,
        settings: Settings,
        state: BurstStateService,
        cleanup: CleanupService,
        metrics: Metrics,
        logger: logging.Logger,
        *,
        notifier: SanctionNotifier | None = None,
        info_reply: InfoReplyService | None = None,
        reply_sender: ReplySender | None = None,
        dice_client: DiceClient | None = None,
        message_sender_resolver: MessageSenderResolver | None = None,
    ) -> None:
        self._settings = settings
        self._state = state
        self._cleanup = cleanup
        self._metrics = metrics
        self._logger = logger
        self._notifier = notifier
        self._info_reply = info_reply
        self._reply_sender = reply_sender
        self._message_sender_resolver = message_sender_resolver
        self._dice: DiceService | None = None
        self._parser_domains = settings.video_domains
        if settings.dice_enabled:
            if dice_client is None:
                raise ValueError("dice mode requires a Telegram dice client")
            self._dice = DiceService(
                dice_client,
                cleanup,
                metrics,
                logger,
                state=state,
                timeout_seconds=settings.dice_timeout_seconds,
            )
            if settings.video_domains & {"douyin.com", "v.douyin.com"}:
                # An expanded parser URL can identify more outputs without enabling new triggers.
                self._parser_domains = settings.video_domains | {"iesdouyin.com"}

    async def close(self) -> None:
        if self._dice is not None:
            await self._dice.close()

    async def __call__(self, event: Any) -> None:
        if not self._settings.enabled:
            return
        chat_id = getattr(event, "chat_id", None)
        if chat_id not in self._settings.chat_ids:
            return
        if not getattr(event, "is_group", False):
            return
        message = getattr(event, "message", None)
        if message is None or getattr(message, "action", None) is not None:
            return
        if getattr(message, "out", False):
            return

        sender = await event.get_sender()
        incoming = to_incoming_message(event, sender)
        if incoming.sender_id == self._settings.telegram_expected_user_id:
            return
        target_key = self._settings.target_key(incoming.sender_id, incoming.sender_username)
        is_parser_sender = incoming.sender_id in self._settings.parser_sender_ids
        topic_id = None
        if self._dice is not None:
            reply = getattr(message, "reply_to", None)
            if getattr(reply, "forum_topic", False):
                topic_id = getattr(reply, "reply_to_top_id", None) or incoming.reply_to_message_id
            if incoming.sender_id is None:
                target_key = None
        if getattr(sender, "bot", False) or is_parser_sender:
            await self._handle_parser_output(
                incoming, use_next_link_source=is_parser_sender, topic_id=topic_id
            )
            if self._dice is not None:
                await self._maybe_challenge_bot_reply(incoming, topic_id)
            return
        if self._dice is None:
            await self._maybe_info_reply(event, incoming)
        if self._dice is None and target_key is None and has_video_media(incoming):
            parser_url_keys = candidate_url_keys(incoming, self._settings.video_domains)
            if parser_url_keys or incoming.reply_to_message_id is not None:
                await self._handle_parser_output(incoming, parser_url_keys)
                return
        self._metrics.increment("group_messages_received")

        url_keys = (
            candidate_url_keys(incoming, self._settings.video_domains)
            if target_key is not None or self._dice is not None
            else frozenset()
        )
        is_strict_target = self._dice is not None and self._settings.is_dice_strict_target(
            incoming.sender_id, incoming.sender_username
        )
        candidate = bool(target_key and (url_keys or has_video_media(incoming))) or bool(
            is_strict_target and has_dice_media(message)
        )
        result = await self._state.process(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            # Dice mode shares chat-level deduplication but never enters a random window.
            target_key=target_key if self._dice is None else None,
            is_candidate=candidate,
            candidate_url_keys=url_keys,
        )
        if result.duplicate:
            self._metrics.increment("duplicate_updates")
            return
        if candidate:
            self._metrics.increment("candidate_messages")
        if self._dice is not None:
            user_roll = dice_value(message)
            if incoming.sender_id is not None and (candidate or user_roll is not None):
                session = (incoming.chat_id, incoming.sender_id, topic_id)
                if user_roll is not None:
                    await self._dice.roll(session, incoming.message_id, user_roll)
                    return
                await self._dice.challenge(
                    session, incoming.message_id, incoming.sender_username, url_keys
                )
            elif url_keys:
                await self._state.register_dice_source(
                    incoming.chat_id, incoming.message_id, topic_id, url_keys, protected=True
                )
            await self._maybe_info_reply(event, incoming)
            return
        if result.run_started:
            self._metrics.increment("target_windows_started")

        log_event(
            self._logger,
            logging.INFO,
            "message_processed",
            chat_id=incoming.chat_id,
            run_id=result.run_id,
            sender_id=incoming.sender_id,
            message_id=incoming.message_id,
            message_count=result.message_count or None,
            candidate_count=result.candidate_count or None,
            retained_message_id=result.retained_message_id,
            candidate=candidate,
        )
        if result.cleanup is not None:
            report = await self._cleanup.execute(result.cleanup)
            if self._notifier is not None and report.deleted > 0 and target_key is not None:
                await self._notifier.notify(
                    chat_id=incoming.chat_id,
                    target_key=target_key,
                    sender_id=incoming.sender_id,
                    sender_username=incoming.sender_username,
                )

    async def _maybe_challenge_bot_reply(
        self, incoming: IncomingMessage, topic_id: int | None
    ) -> None:
        if (
            self._dice is None
            or not self._settings.dice_strict_targets
            or self._message_sender_resolver is None
        ):
            return
        reply_to_id = incoming.reply_to_message_id
        if reply_to_id is None or reply_to_id == topic_id:
            return
        if await self._state.has_dice_source(incoming.chat_id, reply_to_id):
            return
        resolved = await self._message_sender_resolver(incoming.chat_id, reply_to_id)
        if resolved is None:
            return
        replied_sender_id, replied_username, lookup_source = resolved
        log_event(
            self._logger,
            logging.INFO,
            "replied_sender_resolved",
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            reply_to_message_id=reply_to_id,
            replied_sender_id=replied_sender_id,
            lookup_source=lookup_source,
        )
        if not self._settings.is_dice_strict_target(replied_sender_id, replied_username):
            return
        url_keys = candidate_url_keys(incoming, self._parser_domains)
        session = (incoming.chat_id, replied_sender_id, topic_id)
        self._metrics.increment("candidate_messages")
        await self._dice.challenge(
            session,
            reply_to_id,
            replied_username,
            url_keys,
            initial_output_id=incoming.message_id,
        )

    async def _maybe_info_reply(self, event: Any, incoming: IncomingMessage) -> None:
        if self._info_reply is not None and self._reply_sender is not None:
            await self._info_reply.maybe_reply(event, incoming, self._reply_sender)

    async def _handle_parser_output(
        self,
        incoming: IncomingMessage,
        url_keys: frozenset[str] | None = None,
        *,
        use_next_link_source: bool = False,
        topic_id: int | None = None,
    ) -> None:
        if not has_video_media(incoming):
            return
        if url_keys is None:
            url_keys = candidate_url_keys(incoming, self._parser_domains)
        if not url_keys and incoming.reply_to_message_id is None and not use_next_link_source:
            return
        self._metrics.increment("parser_outputs_received")
        result = await self._state.process_parser_output(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            url_keys=url_keys,
            reply_to_message_id=incoming.reply_to_message_id,
            use_next_link_source=use_next_link_source,
            topic_id=topic_id,
        )
        if result.duplicate:
            self._metrics.increment("duplicate_updates")
            return
        matched = result.cleanup is not None
        log_event(
            self._logger,
            logging.INFO,
            "parser_output_processed",
            chat_id=incoming.chat_id,
            run_id=result.run_id,
            sender_id=incoming.sender_id,
            message_id=incoming.message_id,
            reply_to_message_id=incoming.reply_to_message_id,
            matched_discarded_candidate=matched,
        )
        if result.cleanup is not None:
            self._metrics.increment("parser_outputs_matched")
            await self._cleanup.execute(result.cleanup)

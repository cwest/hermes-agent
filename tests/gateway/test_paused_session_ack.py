"""A message admitted onto a paused FIFO is saved, not answered: its processing reaction says so.

Before this fix the adapter lifecycle reported such a message as SUCCESS (the handler returned the
pause notice, or ``None`` for every later message of the episode), so Discord put ✅ on a message
nobody would answer. The notice was also given once per episode, so a pause outliving a restart
by hours stayed silent no matter how often the user asked.
"""
import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.session import SessionSource, build_session_key

PAUSE_MARKER = 'This conversation is paused'


def _ensure_discord_mock():
    if 'discord' in sys.modules and hasattr(sys.modules['discord'], '__file__'):
        return
    discord_mod = MagicMock()
    discord_mod.Intents.default.return_value = MagicMock()
    discord_mod.DMChannel = type('DMChannel', (), {})
    discord_mod.Thread = type('Thread', (), {})
    discord_mod.ForumChannel = type('ForumChannel', (), {})
    discord_mod.Interaction = object
    discord_mod.app_commands = SimpleNamespace(
        describe=lambda **kwargs: (lambda fn: fn),
        choices=lambda **kwargs: (lambda fn: fn),
        Choice=lambda **kwargs: SimpleNamespace(**kwargs),
    )
    ext_mod, commands_mod = MagicMock(), MagicMock()
    commands_mod.Bot = MagicMock
    ext_mod.commands = commands_mod
    sys.modules.setdefault('discord', discord_mod)
    sys.modules.setdefault('discord.ext', ext_mod)
    sys.modules.setdefault('discord.ext.commands', commands_mod)


_ensure_discord_mock()

from plugins.platforms.discord.adapter import DiscordAdapter


def _discord_adapter():
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token='***'))
    adapter._client = SimpleNamespace(get_channel=lambda _id: None, fetch_channel=AsyncMock(),
                                      user=SimpleNamespace(id=99999, name='HermesBot'))
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id='999'))

    async def hold_typing(_chat_id, interval=2.0, metadata=None, stop_event=None):
        await (stop_event or asyncio.Event()).wait()
    adapter._keep_typing = hold_typing
    return adapter


def _discord_event(message_id, text='status?'):
    raw = SimpleNamespace(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
    source = SessionSource(platform=Platform.DISCORD, chat_id='123', chat_type='dm',
                           user_id='42', user_name='Casey')
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source,
                        raw_message=raw, message_id=message_id), raw


def _added(raw):
    return [c.args[0] for c in raw.add_reaction.await_args_list]


async def _paused_authority(tmp_path, monkeypatch):
    """A real authority whose session FIFO is paused on an ``unknown`` head (a restart mid-turn)."""
    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor, Submission
    from tests.gateway.test_authority_unknown_resolution import _restarted_owner_with_unknown_head

    executed = []
    store, authority, ref, _unknown, _follower = await _restarted_owner_with_unknown_head(
        tmp_path, monkeypatch, executed)
    actor = SessionActor('human', 'p', frozenset({'session:submit'}), 'fixture')

    async def admit_native(event):
        return await authority.submit(actor, Submission(event.message_id, ref, {'text': event.text}, 'queue'))
    monkeypatch.setattr(authority, 'admit_native', admit_native)
    authority._schedule = lambda ref: SessionAuthority._schedule(authority, ref)
    return store, authority, executed


@pytest.mark.asyncio
async def test_messages_saved_behind_a_pause_get_the_pause_marker_never_a_checkmark(tmp_path, monkeypatch):
    from gateway.session_ingress import admit_message

    store, authority, executed = await _paused_authority(tmp_path, monkeypatch)
    try:
        adapter = _discord_adapter()
        adapter.set_message_handler(lambda event: admit_message(authority, event))
        first, first_raw = _discord_event('1001')
        await adapter._process_message_background(first, build_session_key(first.source))
        second, second_raw = _discord_event('1002')
        await adapter._process_message_background(second, build_session_key(second.source))

        sent = [c.kwargs.get('content', c.args[1] if len(c.args) > 1 else None)
                for c in adapter.send.await_args_list]
        assert len(sent) == 1 and PAUSE_MARKER in sent[0], sent  # one notice, on the first message
        for raw in (first_raw, second_raw):
            assert '✅' not in _added(raw), _added(raw)
            assert _added(raw) == ['👀', '⏸️'], _added(raw)
        assert executed == []  # saved, not run: the pause itself is untouched
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_an_answered_message_still_gets_the_checkmark():
    adapter = _discord_adapter()

    async def answer(_event):
        return 'the answer'
    adapter.set_message_handler(answer)
    event, raw = _discord_event('2001')
    await adapter._process_message_background(event, build_session_key(event.source))
    assert _added(raw) == ['👀', '✅'], _added(raw)


@pytest.mark.asyncio
async def test_a_paused_message_whose_notice_failed_to_send_reports_failure():
    """PAUSED only replaces a successful outcome: a notice that never reached the chat stays ❌."""
    adapter = _discord_adapter()
    adapter.send = AsyncMock(return_value=SendResult(success=False, error='boom'))

    async def parked(event):
        event._parked_behind_pause = True
        return 'notice'
    adapter.set_message_handler(parked)
    event, raw = _discord_event('2002')
    await adapter._process_message_background(event, build_session_key(event.source))
    assert '⏸️' not in _added(raw) and '✅' not in _added(raw), _added(raw)


@pytest.mark.asyncio
async def test_the_pause_notice_resurfaces_for_a_human_once_the_pause_outlives_its_bound(tmp_path, monkeypatch):
    from gateway import session_ingress
    from gateway.session_ingress import admit_message

    store, authority, _executed = await _paused_authority(tmp_path, monkeypatch)
    try:
        source = authority.sessions['s'].source
        replies = [await asyncio.wait_for(admit_message(authority, MessageEvent(
            text=t, source=source, message_id=t)), 5) for t in ('one', 'two')]
        assert PAUSE_MARKER in replies[0] and replies[1] is None, replies

        live = authority.sessions['s']
        bound = getattr(session_ingress, 'PAUSE_NOTICE_REPEAT_SECONDS', 300.0)
        live.pause_notified_at = time.monotonic() - bound - 1  # the episode's notice is old now
        bot = MessageEvent(text='bot', source=SessionSource(
            platform=source.platform, chat_id=source.chat_id, is_bot=True), message_id='bot')
        assert await asyncio.wait_for(admit_message(authority, bot), 5) is None  # bots never re-nag
        again = await asyncio.wait_for(admit_message(authority, MessageEvent(
            text='three', source=source, message_id='three')), 5)
        assert again is not None and PAUSE_MARKER in again, again
        # The repeat restarts the bound: the next human message inside it stays quiet.
        assert await asyncio.wait_for(admit_message(authority, MessageEvent(
            text='four', source=source, message_id='four')), 5) is None
    finally:
        store.close_all_db_handles()

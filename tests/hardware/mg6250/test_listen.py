"""MG6250 live events (cmd 0x21) and listen mode (cfg.MG6250_LISTEN_MODE)."""

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock

from construct import Container
import pytest

from paradox.config import config as cfg
from paradox.exceptions import StatusRequestException
from paradox.hardware.mg6250 import panel as mg6250
from paradox.hardware.mg6250.panel import (
    CMD_DATA,
    CMD_LOGIN,
    LIVE_ZONE_CHANGE,
    SERVICE_OBJECTS,
    SESSION_LOGOUT,
    Frame,
    LiveEventHandler,
    Panel,
    build_frame,
    parse_live_records,
)

# a captured reply under SET_TIME_KEY, session b4 62
from .test_frame import SET_TIME_KEY, SET_TIME_REPLY

# mg6250-push-2026-12-09-2141.log: ST F CUISINE (zone 12) opened. The label is
# the next zone's.
LIVE_ZONE_12 = bytes.fromhex(
    "de21002e000000ffffffff011f000c0114000000000000000000000253542050"
    "2043554953494e45202020206ef9"
)
# mg6250-push-2026-12-08-2030.log: a zone change and three logged events
# (armed in sleep mode, quick arming, partial arming) in one frame.
LIVE_BATCH = bytes.fromhex(
    "de21009d000000ffffffff011f000c0114000000000000000000000253542050"
    "2043554953494e4520202020e6c50000011f060401141a0c081420000100fbff"
    "0100000000000000000000000000000000e7c50000011f290401141a0c081420"
    "000100fbff0100000000000000000000000000000000e8c50000011f29030114"
    "1a0c081420000100fbff0100000000000000000000000000000000677c"
)
# mg6250-push-2026-12-09-2129.log: event 54/2 "Software log on", sent when PAI
# logged in (label garbled).
LIVE_LOG_ON = bytes.fromhex(
    "de21002e00000003c60000011f360201141a0c09151e000100fbff01d0e4ae5b"
    "d0d80b3c1745cae12d28fbc7f178"
)


@pytest.fixture
def listen(monkeypatch):
    monkeypatch.setattr(cfg, "MG6250_LISTEN_MODE", True)
    monkeypatch.setattr(cfg, "MG6250_RESYNC_INTERVAL", 900)
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    monkeypatch.setattr(mg6250, "LISTEN_IDLE_LOGOUT", 0.01)
    monkeypatch.setattr(mg6250, "LISTEN_RELOGIN_GAP", 0)


def live_panel():
    core = MagicMock()
    core.get_label.return_value = None
    panel = Panel(core)
    return panel, core


def test_parse_live_zone_change():
    (record,) = parse_live_records(Frame.parse(LIVE_ZONE_12))
    assert record.number == LIVE_ZONE_CHANGE
    assert (record.major, record.minor, record.area) == (0, 12, 1)


def test_parse_batched_logged_events():
    records = parse_live_records(Frame.parse(LIVE_BATCH))
    assert [r.number for r in records] == [LIVE_ZONE_CHANGE, 0xC5E6, 0xC5E7, 0xC5E8]
    assert [(r.major, r.minor) for r in records[1:]] == [(6, 4), (41, 4), (41, 3)]
    assert records[1].date == bytes([20, 26, 12, 8, 20, 32])


def test_live_frame_of_wrong_length_is_refused():
    frame = Frame.parse(build_frame(0x21, 0xFF, bytes(40)))
    with pytest.raises(ValueError):
        parse_live_records(frame)


def test_live_event_handler_takes_only_live_frames():
    handler = LiveEventHandler(MagicMock())
    assert handler.can_handle(Frame.parse(LIVE_ZONE_12))
    assert not handler.can_handle(Frame.parse(build_frame(CMD_DATA, 1, bytes(20))))
    assert not handler.can_handle(Container())


async def test_zone_change_asks_for_one_status_read(monkeypatch):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel._change_counter = 7
    for _ in range(3):  # a burst
        panel.handle_live_event(Frame.parse(LIVE_ZONE_12))
    assert panel._status_due and panel._change_counter is None
    core.handle_event_message.assert_not_called()  # no state in it
    await asyncio.sleep(0.05)
    core.request_status_refresh.assert_called_once()


async def test_logged_events_are_published_in_order(monkeypatch):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel._log_last = 0xC5E5
    panel.handle_live_event(Frame.parse(LIVE_BATCH))
    messages = [c.args[0].fields.value for c in core.handle_event_message.call_args_list]
    assert [(m.event.major, m.event.minor) for m in messages] == [
        (6, 4),
        (41, 4),
        (41, 3),
    ]
    assert messages[0].time == datetime.datetime(2026, 12, 8, 20, 32)
    assert panel._log_last == 0xC5E8
    await asyncio.sleep(0.05)


async def test_logged_events_the_log_reader_has_are_not_published_again(
    monkeypatch,
):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel._log_last = 0xC5E8
    panel.handle_live_event(Frame.parse(LIVE_BATCH))
    core.handle_event_message.assert_not_called()
    assert panel._log_last == 0xC5E8
    await asyncio.sleep(0.05)


async def test_a_missing_logged_event_leaves_them_to_the_log_read(monkeypatch):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel._log_last = 0xC5E0  # c5e1..c5e5 were not received
    panel.handle_live_event(Frame.parse(LIVE_BATCH))
    core.handle_event_message.assert_not_called()
    assert panel._log_last == 0xC5E0
    assert panel._status_due  # the read publishes them, in order
    await asyncio.sleep(0.05)


async def test_logged_events_before_the_log_position_is_known_are_published(
    monkeypatch,
):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel.handle_live_event(Frame.parse(LIVE_BATCH))
    assert core.handle_event_message.call_count == 3
    assert panel._log_last is None  # the first log read still sets it
    await asyncio.sleep(0.05)


# -- listen mode: status ------------------------------------------------------


def a_status(minute=5):
    return Container(
        system=Container(date=Container(time=datetime.datetime(2026, 12, 9, 21, minute))),
        zone_open={12: False},
    )


def status_panel(statuses):
    panel, core = live_panel()
    panel._change_counter = 1
    panel._read_status = AsyncMock(side_effect=statuses)
    return panel


async def test_listen_mode_reads_once_then_returns_the_cached_status(listen):
    panel = status_panel([a_status()])
    first = await panel.request_status(0)
    second = await panel.request_status(0)
    assert panel._read_status.await_count == 1
    assert second.zone_open == first.zone_open
    assert second is not first  # the core may change what it gets
    assert second.system.date.time >= first.system.date.time


async def test_cached_clock_moves_on(listen, monkeypatch):
    panel = status_panel([a_status()])
    await panel.request_status(0)
    status, read_at = panel._last_status
    panel._last_status = (status, read_at - 120)
    cached = await panel.request_status(0)
    moved = cached.system.date.time - datetime.datetime(2026, 12, 9, 21, 5)
    assert 120 <= moved.total_seconds() < 121


async def test_live_event_command_and_resync_read_again(listen):
    panel = status_panel([a_status(i) for i in range(4)])
    await panel.request_status(0)

    panel._status_due = True  # a live event
    assert (await panel.request_status(0)).system.date.time.minute == 1
    panel._change_counter = None  # a command
    assert (await panel.request_status(0)).system.date.time.minute == 2
    panel._change_counter = 1
    panel._next_resync = 0  # MG6250_RESYNC_INTERVAL elapsed
    assert (await panel.request_status(0)).system.date.time.minute == 3
    assert panel._read_status.await_count == 4


async def test_open_session_alone_does_not_read_the_status(listen):
    """Reading at each loop while the session is open restarted the idle logout
    every KEEP_ALIVE_INTERVAL: the session never closed (seen 2026-12-10)."""
    panel = status_panel([a_status(), a_status(6)])
    await panel.request_status(0)
    panel.session = Container(selector=1, mode=2)
    assert (await panel.request_status(0)).system.date.time.minute == 5
    assert panel._read_status.await_count == 1


async def test_status_loop_lets_the_session_close(listen, monkeypatch):
    monkeypatch.setattr(mg6250, "LISTEN_IDLE_LOGOUT", 0.05)
    panel, core = on_demand_panel()
    panel._change_counter = 1
    panel._read_status = AsyncMock(return_value=a_status())

    async def read():  # a real read goes through the transaction lock
        await panel.transact(SERVICE_OBJECTS, b"")
        return a_status()

    panel._read_status.side_effect = read
    await panel.request_status(0)
    assert panel.session is not None
    for _ in range(5):  # loop ticks shorter than the idle logout
        await panel.request_status(0)
        await asyncio.sleep(0.02)
    assert panel._read_status.await_count == 1
    assert panel.session is None


async def test_failed_read_is_tried_again_at_the_next_loop(listen):
    panel = status_panel([a_status(), StatusRequestException("busy"), a_status(7)])
    await panel.request_status(0)
    panel._status_due = True
    with pytest.raises(StatusRequestException):
        await panel.request_status(0)
    assert panel._status_due
    assert (await panel.request_status(0)).system.date.time.minute == 7


async def test_without_listen_mode_every_poll_reads(monkeypatch):
    monkeypatch.setattr(cfg, "MG6250_LISTEN_MODE", False)
    panel = status_panel([a_status(), a_status(6)])
    await panel.request_status(0)
    await panel.request_status(0)
    assert panel._read_status.await_count == 2


# -- listen mode: sessions on demand ------------------------------------------


def on_demand_panel(login_ok=True):
    core = AsyncMock()
    core.connection = MagicMock()
    core.send_wait.return_value = Frame.parse(SET_TIME_REPLY)
    panel = Panel(core)
    panel._on_demand = True

    async def login(password, *, locked):
        assert locked
        if login_ok:
            panel.session = Container(selector=0xB4, mode=0x62)
            panel.session_key = SET_TIME_KEY
        return login_ok

    panel._login = AsyncMock(side_effect=login)
    return panel, core


async def test_request_logs_in_then_out_when_idle(listen):
    panel, core = on_demand_panel()
    (fragment,) = await panel.transact(SERVICE_OBJECTS, b"")
    assert fragment
    panel._login.assert_awaited_once()
    assert panel.session is not None

    await asyncio.sleep(0.05)
    assert panel.session is None
    logout = core.send_wait.call_args.kwargs["message"]
    assert logout == build_frame(CMD_LOGIN, SESSION_LOGOUT, bytes([0xB4, 0x62]))


async def test_each_request_restarts_the_idle_logout(listen, monkeypatch):
    monkeypatch.setattr(mg6250, "LISTEN_IDLE_LOGOUT", 0.05)
    panel, core = on_demand_panel()
    for _ in range(3):
        await panel.transact(SERVICE_OBJECTS, b"")
        await asyncio.sleep(0.03)
    assert panel.session is not None
    panel._login.assert_awaited_once()
    await asyncio.sleep(0.1)
    assert panel.session is None


async def test_refused_login_is_a_status_error(listen):
    panel, core = on_demand_panel(login_ok=False)
    with pytest.raises(StatusRequestException, match="login refused"):
        await panel.transact(SERVICE_OBJECTS, b"")
    core.send_wait.assert_not_awaited()


async def test_no_login_on_demand_once_pai_closes_the_connection(listen):
    panel, core = on_demand_panel()
    panel.on_close_connection_sent()
    with pytest.raises(StatusRequestException, match="not logged in"):
        await panel.transact(SERVICE_OBJECTS, b"")
    panel._login.assert_not_awaited()


async def test_closing_the_connection_cancels_the_idle_logout(listen, monkeypatch):
    monkeypatch.setattr(mg6250, "LISTEN_IDLE_LOGOUT", 0.05)
    panel, core = on_demand_panel()
    await panel.transact(SERVICE_OBJECTS, b"")
    calls = core.send_wait.await_count
    panel.on_close_connection_sent()
    await asyncio.sleep(0.1)
    assert core.send_wait.await_count == calls  # no second logout


async def test_without_listen_mode_there_is_no_login_on_demand(monkeypatch):
    monkeypatch.setattr(cfg, "MG6250_LISTEN_MODE", False)
    panel, core = on_demand_panel()
    with pytest.raises(StatusRequestException, match="not logged in"):
        await panel.transact(SERVICE_OBJECTS, b"")
    panel._login.assert_not_awaited()


async def test_without_listen_mode_the_session_stays_open(monkeypatch):
    monkeypatch.setattr(cfg, "MG6250_LISTEN_MODE", False)
    monkeypatch.setattr(mg6250, "LISTEN_IDLE_LOGOUT", 0.01)
    panel, core = on_demand_panel()
    panel.session = Container(selector=0xB4, mode=0x62)
    panel.session_key = SET_TIME_KEY
    await panel.transact(SERVICE_OBJECTS, b"")
    await asyncio.sleep(0.05)
    assert panel.session is not None


async def test_lost_logout_reply_still_ends_the_session(listen):
    panel, core = on_demand_panel()
    await panel.transact(SERVICE_OBJECTS, b"")
    core.send_wait.side_effect = asyncio.TimeoutError()
    await asyncio.sleep(0.05)
    assert panel.session is None


async def test_login_and_logout_events_ask_for_no_status_read(monkeypatch):
    """Each login is logged and pushed: reading the status for it would log in
    again, and so on (seen on the panel: a login every 7 s)."""
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    panel, core = live_panel()
    panel._change_counter = 7
    panel._log_last = 0xC602
    panel.handle_live_event(Frame.parse(LIVE_LOG_ON))
    core.handle_event_message.assert_called_once()  # still published
    assert panel._log_last == 0xC603
    assert not panel._status_due and panel._change_counter == 7
    await asyncio.sleep(0.05)
    core.request_status_refresh.assert_not_called()


async def test_logout_event_asks_for_no_status_read(monkeypatch):
    monkeypatch.setattr(mg6250, "LIVE_DEBOUNCE", 0.01)
    record = bytearray(LIVE_LOG_ON[7:-2])
    record[0:4] = (0xC604).to_bytes(4, "little")
    record[7] = 3  # software log out
    panel, core = live_panel()
    panel._log_last = 0xC603
    panel.handle_live_event(Frame.parse(build_frame(0x21, record[0], bytes(record[1:]))))
    core.handle_event_message.assert_called_once()
    assert not panel._status_due
    await asyncio.sleep(0.05)
    core.request_status_refresh.assert_not_called()


# -- listen mode: logout reply, gap after a logout, busy back-off --------------

# captures/refresh-disconnect: the panel's answer to a logout, for session b4 62
LOGOUT_REPLY = build_frame(CMD_LOGIN, SESSION_LOGOUT, bytes([0x00, 0xB4, 0x62]))


def logout_answered(core, reply):
    async def send_wait(**kwargs):
        if kwargs["message"][1] == CMD_LOGIN:
            return Frame.parse(reply) if reply is not None else None
        return Frame.parse(SET_TIME_REPLY)

    core.send_wait.side_effect = send_wait


async def test_confirmed_logout_removes_the_saved_session(listen, monkeypatch, tmp_path):
    path = tmp_path / "session.json"
    path.write_text("{}")
    monkeypatch.setattr(cfg, "MG6250_SESSION_FILE", str(path))
    panel, core = on_demand_panel()
    logout_answered(core, LOGOUT_REPLY)
    await panel.transact(SERVICE_OBJECTS, b"")
    await asyncio.sleep(0.05)
    assert panel.session is None
    assert not path.exists()


@pytest.mark.parametrize(
    "reply",
    [
        build_frame(CMD_LOGIN, SESSION_LOGOUT, bytes([0x05, 0xB4, 0x62])),  # refused
        build_frame(CMD_LOGIN, SESSION_LOGOUT, bytes([0x00, 0x91, 0x69])),  # other session
        None,  # no reply
    ],
)
async def test_unconfirmed_logout_keeps_the_saved_session(
    listen, monkeypatch, tmp_path, reply
):
    path = tmp_path / "session.json"
    path.write_text("{}")
    monkeypatch.setattr(cfg, "MG6250_SESSION_FILE", str(path))
    panel, core = on_demand_panel()
    logout_answered(core, reply)
    await panel.transact(SERVICE_OBJECTS, b"")
    await asyncio.sleep(0.05)
    assert panel.session is None
    assert path.exists()


async def test_logout_waits_for_the_logout_reply_only(listen):
    panel, core = on_demand_panel()
    await panel.transact(SERVICE_OBJECTS, b"")
    await asyncio.sleep(0.05)
    expected = core.send_wait.call_args.kwargs["reply_expected"]
    assert expected(Frame.parse(LOGOUT_REPLY))
    assert not expected(Frame.parse(build_frame(CMD_LOGIN, 2, b"\x05")))  # a login reply


async def test_login_after_a_logout_waits_for_the_gap(listen, monkeypatch):
    monkeypatch.setattr(mg6250, "LISTEN_RELOGIN_GAP", 0.1)
    panel, core = on_demand_panel()
    await panel.transact(SERVICE_OBJECTS, b"")
    await asyncio.sleep(0.03)  # logged out
    assert panel.session is None
    logged_out = mg6250.time.monotonic()
    await panel.transact(SERVICE_OBJECTS, b"")
    assert panel._login.await_count == 2
    assert mg6250.time.monotonic() - logged_out >= 0.05


async def test_refused_login_backs_off(listen):
    panel, core = on_demand_panel(login_ok=False)
    with pytest.raises(StatusRequestException, match="login refused"):
        await panel.transact(SERVICE_OBJECTS, b"")
    first = panel._busy_until - mg6250.time.monotonic()
    assert 29 < first <= 30
    with pytest.raises(StatusRequestException, match="panel busy, next login"):
        await panel.transact(SERVICE_OBJECTS, b"")
    panel._login.assert_awaited_once()  # not asked again during the back-off

    panel._busy_until = 0  # back-off over, refused again: twice as long
    with pytest.raises(StatusRequestException, match="login refused"):
        await panel.transact(SERVICE_OBJECTS, b"")
    assert 59 < panel._busy_until - mg6250.time.monotonic() <= 60


async def test_busy_back_off_is_capped_and_reset_by_a_login(listen):
    panel, core = on_demand_panel(login_ok=False)
    panel._busy_count = 10
    with pytest.raises(StatusRequestException):
        await panel.transact(SERVICE_OBJECTS, b"")
    assert panel._busy_until - mg6250.time.monotonic() <= mg6250.LISTEN_BUSY_BACKOFF_MAX

    panel, core = on_demand_panel()
    panel._busy_count = 3
    await panel.transact(SERVICE_OBJECTS, b"")
    assert panel._busy_count == 0 and panel._busy_until == 0


async def test_refused_login_returns_the_cached_status(listen):
    panel = status_panel(
        [a_status(), StatusRequestException("MG6250: login refused (panel busy?)")]
    )
    await panel.request_status(0)
    panel._status_due = True  # a live event

    async def refused():
        panel._busy_until = mg6250.time.monotonic() + 30  # as _login_on_demand
        raise StatusRequestException("MG6250: login refused (panel busy?)")

    panel._read_status.side_effect = refused
    status = await panel.request_status(0)  # does not count as lost communication
    assert status.system.date.time.minute == 5
    assert panel._status_due  # read once the panel lets PAI in


async def test_no_login_tried_while_blocked(listen):
    panel = status_panel([a_status(), a_status(6)])
    await panel.request_status(0)
    panel._status_due = True
    panel._relogin_at = mg6250.time.monotonic() + 30  # just logged out
    assert (await panel.request_status(0)).system.date.time.minute == 5
    assert panel._read_status.await_count == 1
    assert panel._status_due
    panel._relogin_at = 0
    assert (await panel.request_status(0)).system.date.time.minute == 6


async def test_refused_login_without_a_status_yet_is_an_error(listen):
    panel = status_panel([StatusRequestException("MG6250: login refused (panel busy?)")])
    panel._busy_until = mg6250.time.monotonic() + 30
    with pytest.raises(StatusRequestException):
        await panel.request_status(0)

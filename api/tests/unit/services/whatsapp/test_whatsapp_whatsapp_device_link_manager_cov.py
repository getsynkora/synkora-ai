"""Device-link WhatsApp bots: restoring sessions, the neonize client thread, and answering a message."""

import base64
import json
import sys
import types
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.conversation import Conversation
from src.models.whatsapp_bot import WhatsAppConversation
from src.services.whatsapp import whatsapp_device_link_manager as mod
from src.services.whatsapp.whatsapp_device_link_manager import WhatsAppDeviceLinkManager as Manager


class FakeThread:
    """Stands in for threading.Thread: records the target so the test runs it on its own thread."""

    created: list["FakeThread"] = []

    def __init__(self, target=None, daemon=None, name=None):
        self.target, self.daemon, self.name, self.started = target, daemon, name, False
        FakeThread.created.append(self)

    def start(self):
        self.started = True


class FakeClient:
    """A neonize client: keeps the handlers registered on it and plays `script` when connected."""

    instances: list["FakeClient"] = []
    script = None
    init_error: Exception | None = None

    def __init__(self, db_path):
        if FakeClient.init_error:
            raise FakeClient.init_error
        self.db_path, self.handlers, self.connected = db_path, {}, False
        FakeClient.instances.append(self)

    def event(self, ev):
        def register(fn):
            self.handlers[ev] = fn
            return fn

        return register

    def connect(self):
        self.connected = True
        if FakeClient.script:
            FakeClient.script(self)


class MessageEv:
    pass


def _install_neonize(monkeypatch, with_message_ev=True):
    events = types.ModuleType("neonize.events")
    if with_message_ev:
        events.MessageEv = MessageEv
    client = types.ModuleType("neonize.client")
    client.NewClient = FakeClient
    pkg = types.ModuleType("neonize")
    pkg.events, pkg.client = events, client
    monkeypatch.setitem(sys.modules, "neonize", pkg)
    monkeypatch.setitem(sys.modules, "neonize.events", events)
    monkeypatch.setitem(sys.modules, "neonize.client", client)


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(Manager, "_running", {})
    monkeypatch.setattr(Manager, "_loop", None)
    monkeypatch.setattr(mod, "threading", SimpleNamespace(Thread=FakeThread))
    monkeypatch.setattr(FakeThread, "created", [])
    monkeypatch.setattr(FakeClient, "instances", [])
    monkeypatch.setattr(FakeClient, "script", None)
    monkeypatch.setattr(FakeClient, "init_error", None)
    session_dir = tmp_path / "session"

    def mkdtemp(prefix=""):
        session_dir.mkdir(exist_ok=True)
        return str(session_dir)

    monkeypatch.setattr(mod, "tempfile", SimpleNamespace(mkdtemp=mkdtemp))
    return session_dir


def _bot(**over):
    values = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "bot_name": "Shop",
        "session_data": "enc",
        "connection_type": "device_link",
        "is_active": True,
        "last_message_at": None,
    }
    values.update(over)
    return SimpleNamespace(**values)


def _session_json(content=b"sqlite-bytes"):
    return json.dumps({"session_db": base64.b64encode(content).decode()})


def _evt(text="hello", user="15551234567", server="s.whatsapp.net", from_me=False):
    sender = SimpleNamespace(User=user, Server=server)
    return SimpleNamespace(
        Message=SimpleNamespace(conversation=text),
        Info=SimpleNamespace(MessageSource=SimpleNamespace(IsFromMe=from_me, Sender=sender)),
    )


def _result(first=None, scalar=None, all_=None):
    result = MagicMock()
    result.scalars.return_value.first.return_value = first
    result.scalars.return_value.all.return_value = all_ or []
    result.scalar_one_or_none.return_value = scalar
    return result


# --------------------------------------------------------------------------- lifecycle


def test_set_event_loop_stores_the_loop():
    loop = MagicMock()
    Manager.set_event_loop(loop)
    assert Manager._loop is loop


async def test_start_all_active_bots_starts_each_and_survives_a_failure(monkeypatch):
    good, bad = _bot(), _bot()
    started = []

    async def start(bot):
        if bot is bad:
            raise RuntimeError("boom")
        started.append(bot)

    monkeypatch.setattr(Manager, "_start_bot", start)
    db = AsyncMock()
    db.execute.return_value = _result(all_=[bad, good])

    await Manager.start_all_active_bots(db)

    assert started == [good]
    assert Manager._loop is not None


async def test_start_bot_by_id_not_found():
    db = AsyncMock()
    db.execute.return_value = _result(scalar=None)
    with pytest.raises(ValueError, match="not found"):
        await Manager.start_bot_by_id(uuid.uuid4(), db)


async def test_start_bot_by_id_rejects_cloud_api_bots():
    db = AsyncMock()
    db.execute.return_value = _result(scalar=_bot(connection_type="cloud_api"))
    with pytest.raises(ValueError, match="device_link"):
        await Manager.start_bot_by_id(uuid.uuid4(), db)


async def test_start_bot_by_id_starts_the_bot(monkeypatch):
    bot = _bot()
    start = AsyncMock()
    monkeypatch.setattr(Manager, "_start_bot", start)
    db = AsyncMock()
    db.execute.return_value = _result(scalar=bot)

    await Manager.start_bot_by_id(bot.id, db)

    start.assert_awaited_once_with(bot)


async def test_stop_bot_by_id_unknown_is_a_no_op():
    Manager._running["other"] = {"client": None}
    await Manager.stop_bot_by_id("missing")
    assert list(Manager._running) == ["other"]


async def test_stop_bot_by_id_disconnects_and_removes_session_dir(tmp_path):
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    client = MagicMock()
    Manager._running["b1"] = {"client": client, "session_dir": str(session_dir)}

    await Manager.stop_bot_by_id("b1")

    client.disconnect.assert_called_once()
    assert not session_dir.exists()
    assert Manager._running == {}


async def test_stop_bot_by_id_tolerates_disconnect_and_cleanup_errors(monkeypatch):
    client = MagicMock()
    client.disconnect.side_effect = RuntimeError("gone")
    rmtree = MagicMock(side_effect=OSError("busy"))
    monkeypatch.setattr(mod, "shutil", SimpleNamespace(rmtree=rmtree))
    Manager._running["b1"] = {"client": client, "session_dir": "/nowhere"}

    await Manager.stop_bot_by_id("b1")

    rmtree.assert_called_once_with("/nowhere", ignore_errors=True)
    assert "b1" not in Manager._running


async def test_stop_all_stops_every_bot():
    one, two = MagicMock(), MagicMock()
    Manager._running.update({"a": {"client": one}, "b": {"client": two}})

    await Manager.stop_all()

    one.disconnect.assert_called_once()
    two.disconnect.assert_called_once()
    assert Manager._running == {}


# --------------------------------------------------------------------------- _start_bot


async def test_start_bot_skips_one_already_running(monkeypatch):
    bot = _bot()
    Manager._running[str(bot.id)] = {"client": "existing"}
    decrypt = MagicMock()
    monkeypatch.setattr(mod, "decrypt_value", decrypt)

    await Manager._start_bot(bot)

    decrypt.assert_not_called()
    assert FakeThread.created == []


async def test_start_bot_skips_undecryptable_session(monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda _v: "")
    await Manager._start_bot(_bot())
    assert Manager._running == {}
    assert FakeThread.created == []


async def test_start_bot_skips_unparseable_session(monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda _v: "{not json")
    await Manager._start_bot(_bot())
    assert Manager._running == {}
    assert FakeThread.created == []


async def _started(monkeypatch, bot=None):
    """Start a bot and return (bot, bot_id, the thread that would run its client)."""
    bot = bot or _bot()
    monkeypatch.setattr(mod, "decrypt_value", lambda _v: _session_json())
    await Manager._start_bot(bot)
    return bot, str(bot.id), FakeThread.created[0]


async def test_start_bot_restores_session_file_and_starts_thread(monkeypatch, clean):
    bot, bot_id, thread = await _started(monkeypatch)

    assert (clean / "session.db").read_bytes() == b"sqlite-bytes"
    assert Manager._running[bot_id] == {
        "client": None,
        "session_dir": str(clean),
        "agent_id": str(bot.agent_id),
        "bot_name": "Shop",
    }
    assert thread.started and thread.daemon is True
    assert thread.name == f"wa-bot-{bot_id[:8]}"


async def test_client_thread_cleans_up_when_neonize_cannot_be_imported(monkeypatch, clean):
    monkeypatch.setitem(sys.modules, "neonize", None)
    monkeypatch.setitem(sys.modules, "neonize.events", None)
    _bot_, bot_id, thread = await _started(monkeypatch)

    thread.target()

    assert bot_id not in Manager._running
    assert not clean.exists()


async def test_client_thread_connects_then_cleans_up(monkeypatch, clean):
    _install_neonize(monkeypatch)
    seen = {}

    def script(client):
        seen["entry_client"] = Manager._running[bot_id]["client"]

    FakeClient.script = script
    _bot_, bot_id, thread = await _started(monkeypatch)

    thread.target()

    client = FakeClient.instances[0]
    assert client.connected
    assert client.db_path == str(clean / "session.db")
    assert seen["entry_client"] is client
    assert MessageEv in client.handlers
    assert bot_id not in Manager._running
    assert not clean.exists()


async def test_client_thread_without_message_event_registers_no_handler(monkeypatch):
    _install_neonize(monkeypatch, with_message_ev=False)
    _bot_, _bot_id, thread = await _started(monkeypatch)

    thread.target()

    assert FakeClient.instances[0].handlers == {}
    assert FakeClient.instances[0].connected


async def test_client_thread_survives_client_error(monkeypatch, clean):
    _install_neonize(monkeypatch)
    FakeClient.init_error = RuntimeError("no go bridge")
    _bot_, bot_id, thread = await _started(monkeypatch)

    thread.target()

    assert bot_id not in Manager._running
    assert not clean.exists()


async def _deliver(monkeypatch, evt, loop):
    """Run the client thread with one incoming event; return the coroutines scheduled on the loop."""
    _install_neonize(monkeypatch)
    scheduled = []

    def run_threadsafe(coro, target_loop):
        coro.close()
        future = MagicMock()
        scheduled.append((target_loop, future))
        return future

    monkeypatch.setattr(mod.asyncio, "run_coroutine_threadsafe", run_threadsafe)
    process = MagicMock(wraps=mod._process_message_async)
    monkeypatch.setattr(mod, "_process_message_async", process)
    FakeClient.script = lambda client: client.handlers[MessageEv](client, evt)
    bot, bot_id, thread = await _started(monkeypatch)
    Manager._loop = loop
    thread.target()
    return bot, bot_id, scheduled, process


def _running_loop():
    loop = MagicMock()
    loop.is_running.return_value = True
    return loop


async def test_incoming_message_is_scheduled_on_the_event_loop(monkeypatch):
    loop = _running_loop()
    bot, bot_id, scheduled, process = await _deliver(monkeypatch, _evt(text=" hi ", server="lid"), loop)

    client = FakeClient.instances[0]
    process.assert_called_once_with(client, bot_id, str(bot.agent_id), "15551234567", "lid", "hi")
    assert len(scheduled) == 1 and scheduled[0][0] is loop
    callback = scheduled[0][1].add_done_callback.call_args.args[0]
    assert callback(MagicMock(exception=MagicMock(return_value=None))) is None
    # A failed coroutine is only logged.
    assert callback(MagicMock(exception=MagicMock(return_value=RuntimeError("x")))) is None


@pytest.mark.parametrize(
    "evt",
    [
        _evt(from_me=True),
        _evt(text=""),
        _evt(user=None),
    ],
    ids=["own-message", "no-text", "no-sender"],
)
async def test_incoming_message_that_needs_no_answer_is_ignored(monkeypatch, evt):
    _bot_, _bot_id, scheduled, process = await _deliver(monkeypatch, evt, _running_loop())
    assert scheduled == []
    process.assert_not_called()


async def test_incoming_message_without_is_from_me_is_still_answered(monkeypatch):
    evt = _evt()
    evt.Info = SimpleNamespace(MessageSource=SimpleNamespace(Sender=SimpleNamespace(User="1555", Server="lid")))
    _bot_, _bot_id, scheduled, process = await _deliver(monkeypatch, evt, _running_loop())
    assert len(scheduled) == 1
    assert process.call_args.args[3:] == ("1555", "lid", "hello")


@pytest.mark.parametrize("stopped", [False, True], ids=["no-loop", "loop-stopped"])
async def test_incoming_message_without_a_running_loop_is_dropped(monkeypatch, stopped):
    loop = None
    if stopped:
        loop = MagicMock()
        loop.is_running.return_value = False
    _bot_, _bot_id, scheduled, process = await _deliver(monkeypatch, _evt(), loop)
    assert scheduled == []
    process.assert_not_called()


async def test_incoming_message_handler_swallows_errors(monkeypatch):
    monkeypatch.setattr(mod, "_extract_text", MagicMock(side_effect=RuntimeError("bad event")))
    _bot_, bot_id, scheduled, _process = await _deliver(monkeypatch, _evt(), _running_loop())
    assert scheduled == []
    # The thread still ran to the end and cleaned up.
    assert bot_id not in Manager._running


# --------------------------------------------------------------------------- event helpers


def _msg(**fields):
    msg = SimpleNamespace(**fields)
    msg.DESCRIPTOR = SimpleNamespace(fields=[SimpleNamespace(name=k) for k in fields])
    return msg


def test_extract_text_plain_conversation():
    assert mod._extract_text(SimpleNamespace(Message=_msg(conversation="  hi there "))) == "hi there"


def test_extract_text_capitalised_field_without_descriptor():
    assert mod._extract_text(SimpleNamespace(Message=SimpleNamespace(Conversation="Yo"))) == "Yo"


def test_extract_text_extended_text():
    msg = _msg(conversation="", extendedTextMessage=SimpleNamespace(text=" a link "))
    assert mod._extract_text(SimpleNamespace(Message=msg)) == "a link"


def test_extract_text_extended_text_empty_falls_through_to_ephemeral():
    msg = _msg(
        extendedTextMessage=SimpleNamespace(text=""),
        ephemeralMessage=SimpleNamespace(message=SimpleNamespace(conversation=" secret ")),
    )
    assert mod._extract_text(SimpleNamespace(Message=msg)) == "secret"


def test_extract_text_nothing_readable():
    msg = _msg(ephemeralMessage=SimpleNamespace(message=SimpleNamespace(conversation="")))
    assert mod._extract_text(SimpleNamespace(Message=msg)) == ""
    assert mod._extract_text(SimpleNamespace(Message=_msg(ephemeralMessage=SimpleNamespace(message=None)))) == ""


def test_extract_text_broken_event():
    assert mod._extract_text(object()) == ""


class _Jid:
    def __init__(self, text, **attrs):
        self._text = text
        self.__dict__.update(attrs)

    def __str__(self):
        return self._text


def _sender_evt(sender):
    return SimpleNamespace(Info=SimpleNamespace(MessageSource=SimpleNamespace(Sender=sender)))


def test_extract_sender_phone_from_attribute():
    assert mod._extract_sender_phone(_sender_evt(SimpleNamespace(User=60179664801))) == "60179664801"


def test_extract_sender_phone_from_text_form():
    assert mod._extract_sender_phone(_sender_evt(_Jid('User: "60179664801"\nDevice: 19', User=""))) == "60179664801"


def test_extract_sender_phone_unknown():
    assert mod._extract_sender_phone(_sender_evt(_Jid("nothing here", User="0"))) is None
    assert mod._extract_sender_phone(object()) is None


def test_extract_sender_jid_server():
    assert mod._extract_sender_jid_server(_sender_evt(SimpleNamespace(Server="lid"))) == "lid"
    assert mod._extract_sender_jid_server(_sender_evt(_Jid("123@lid", Server=""))) == "lid"
    assert mod._extract_sender_jid_server(_sender_evt(_Jid("123@other", Server=None))) == "s.whatsapp.net"
    assert mod._extract_sender_jid_server(object()) == "s.whatsapp.net"


# --------------------------------------------------------------------------- _get_or_create_conversation


async def test_get_or_create_conversation_returns_existing():
    bot, existing = _bot(), SimpleNamespace(id=uuid.uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = _result(first=SimpleNamespace(conversation_id=existing.id))
    db.get.return_value = existing

    assert await mod._get_or_create_conversation(db, bot, "1555") is existing
    db.get.assert_awaited_once_with(Conversation, existing.id)
    db.add.assert_not_called()


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("  " + "x" * 80, "x" * 60),
        (None, "WhatsApp conversation with 1555"),
        ("   ", "WhatsApp conversation with 1555"),
    ],
)
async def test_get_or_create_conversation_creates_one(text, name):
    bot = _bot()
    db = AsyncMock()
    db.add = MagicMock()
    # A mapping whose conversation is gone is replaced by a new conversation.
    db.execute.return_value = _result(first=SimpleNamespace(conversation_id=uuid.uuid4()))
    db.get.return_value = None

    conv = await mod._get_or_create_conversation(db, bot, "1555", message_text=text)

    assert isinstance(conv, Conversation)
    assert conv.name == name and conv.agent_id == bot.agent_id
    mapping = db.add.call_args_list[1].args[0]
    assert isinstance(mapping, WhatsAppConversation)
    assert mapping.whatsapp_user_id == "1555" and mapping.whatsapp_bot_id == bot.id
    assert db.commit.await_count == 2
    db.refresh.assert_awaited_once_with(conv)


# --------------------------------------------------------------------------- _process_message_async


class FakeStream:
    events: list[str] = []
    calls: list[dict] = []
    error: Exception | None = None

    def __init__(self, agent_loader=None, chat_service=None):
        pass

    async def stream_agent_response(self, **kwargs):
        FakeStream.calls.append(kwargs)
        if FakeStream.error:
            raise FakeStream.error
        for event in FakeStream.events:
            yield event


@pytest.fixture
def pipeline(monkeypatch):
    """The agent pipeline behind a device-link message, with the DB, agent stream and neonize send faked."""
    bot = _bot()
    agent = SimpleNamespace(slug="", agent_name="Helper")
    conversation = MagicMock(id=uuid.uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    rows = {"bot": bot, "agent": agent}

    async def get(model, _id):
        return rows["bot"] if model is mod.WhatsAppBot else rows["agent"]

    db.get = AsyncMock(side_effect=get)

    class Session:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("src.core.database.get_async_session_factory", lambda: Session)
    monkeypatch.setattr("src.services.agents.chat_stream_service.ChatStreamService", FakeStream)
    monkeypatch.setattr("src.services.agents.agent_loader_service.AgentLoaderService", MagicMock())
    monkeypatch.setattr("src.services.agents.agent_manager.AgentManager", MagicMock())
    monkeypatch.setattr("src.services.agents.chat_service.ChatService", MagicMock())
    history = AsyncMock(return_value=[{"role": "user", "content": "earlier"}])
    monkeypatch.setattr(
        "src.services.conversation_service.ConversationService.get_conversation_history_cached", history
    )
    monkeypatch.setattr(mod, "_get_or_create_conversation", AsyncMock(return_value=conversation))
    send = MagicMock()
    monkeypatch.setattr(mod, "_send_reply", send)
    monkeypatch.setattr(FakeStream, "calls", [])
    monkeypatch.setattr(FakeStream, "error", None)
    monkeypatch.setattr(
        FakeStream,
        "events",
        [
            "data: " + json.dumps({"type": "status", "content": "thinking"}),
            "data: " + json.dumps({"type": "chunk", "content": "Hello "}),
            "data: not json",
            "event: ping",
            "data: " + json.dumps({"type": "chunk", "content": "there"}),
        ],
    )
    return SimpleNamespace(bot=bot, agent=agent, conversation=conversation, db=db, rows=rows, send=send, cli=object())


async def _process(pipeline):
    await mod._process_message_async(
        pipeline.cli, str(pipeline.bot.id), str(pipeline.bot.agent_id), "1555", "lid", "hi bot"
    )


async def test_process_message_replies_and_saves_both_messages(pipeline):
    await _process(pipeline)

    pipeline.send.assert_called_once_with(pipeline.cli, "1555", "lid", "Hello there")
    saved = [c.args[0] for c in pipeline.db.add.call_args_list]
    assert [(m.role, m.content) for m in saved] == [("USER", "hi bot"), ("ASSISTANT", "Hello there")]
    assert saved[0].message_metadata == {"whatsapp_user": "1555", "connection_type": "device_link"}
    assert pipeline.conversation.increment_message_count.call_count == 2
    assert pipeline.db.commit.await_count == 2
    assert pipeline.bot.last_message_at is not None and pipeline.bot.last_message_at.tzinfo is None
    call = FakeStream.calls[0]
    assert call["agent_name"] == "Helper" and call["message"] == "hi bot"
    assert call["conversation_id"] == str(pipeline.conversation.id)
    assert call["conversation_history"] == [{"role": "user", "content": "earlier"}]


@pytest.mark.parametrize("bot", [None, _bot(is_active=False)], ids=["missing", "inactive"])
async def test_process_message_ignores_missing_or_inactive_bot(pipeline, bot):
    pipeline.rows["bot"] = bot
    await _process(pipeline)
    pipeline.db.add.assert_not_called()
    assert FakeStream.calls == []


async def test_process_message_without_agent_does_nothing(pipeline):
    pipeline.rows["agent"] = None
    await _process(pipeline)
    pipeline.db.add.assert_not_called()
    pipeline.send.assert_not_called()


async def test_process_message_with_empty_agent_answer_sends_nothing(pipeline, monkeypatch):
    monkeypatch.setattr(FakeStream, "events", ["data: " + json.dumps({"type": "chunk", "content": "  "})])
    await _process(pipeline)
    pipeline.send.assert_not_called()
    assert pipeline.db.add.call_count == 1  # only the user's message
    assert pipeline.bot.last_message_at is None


async def test_process_message_rolls_back_on_error(pipeline, monkeypatch):
    monkeypatch.setattr(FakeStream, "error", RuntimeError("model down"))
    await _process(pipeline)
    pipeline.db.rollback.assert_awaited_once()
    pipeline.send.assert_not_called()


# --------------------------------------------------------------------------- _send_reply


class _WAMessage:
    def __init__(self, conversation=None):
        self.conversation = conversation


def _install_send_modules(monkeypatch, jid=True, e2e=True, utils=True):
    def jid_factory(**kwargs):
        return SimpleNamespace(**kwargs)

    pb2 = types.ModuleType("neonize.proto.Neonize_pb2")
    if jid:
        pb2.JID = jid_factory
    proto = types.ModuleType("neonize.proto")
    proto.Neonize_pb2 = pb2
    utils_msg = types.ModuleType("neonize.utils.message")
    if utils:
        utils_msg.Message = _WAMessage
    utils_pkg = types.ModuleType("neonize.utils")
    utils_pkg.message = utils_msg
    pkg = types.ModuleType("neonize")
    pkg.proto, pkg.utils = proto, utils_pkg
    e2e_mod = types.ModuleType("waE2E.WAWebProtobufsE2E_pb2")
    if e2e:
        e2e_mod.Message = _WAMessage
    e2e_pkg = types.ModuleType("waE2E")
    e2e_pkg.WAWebProtobufsE2E_pb2 = e2e_mod
    for name, module in {
        "neonize": pkg,
        "neonize.proto": proto,
        "neonize.proto.Neonize_pb2": pb2,
        "neonize.utils": utils_pkg,
        "neonize.utils.message": utils_msg,
        "waE2E": e2e_pkg,
        "waE2E.WAWebProtobufsE2E_pb2": e2e_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_send_reply_sends_truncated_text_to_the_sender_jid(monkeypatch):
    _install_send_modules(monkeypatch)
    cli = MagicMock()

    mod._send_reply(cli, "1555", "lid", "x" * 5000)

    jid, message = cli.send_message.call_args.args
    assert (jid.User, jid.Server, jid.Device) == ("1555", "lid", 0)
    assert message.conversation == "x" * 4096
    cli.send_message.assert_called_once()


def test_send_reply_gives_up_when_jid_cannot_be_built(monkeypatch):
    _install_send_modules(monkeypatch, jid=False)
    cli = MagicMock()
    mod._send_reply(cli, "1555", "lid", "hi")
    cli.send_message.assert_not_called()


def test_send_reply_falls_back_to_utils_message(monkeypatch):
    _install_send_modules(monkeypatch, e2e=False)
    cli = MagicMock()

    mod._send_reply(cli, "1555", "s.whatsapp.net", "hi")

    cli.send_message.assert_called_once()
    assert cli.send_message.call_args.args[1].conversation == "hi"


def test_send_reply_tries_both_variants_when_sending_fails(monkeypatch):
    _install_send_modules(monkeypatch)
    cli = MagicMock()
    cli.send_message.side_effect = RuntimeError("not connected")

    mod._send_reply(cli, "1555", "lid", "hi")

    assert cli.send_message.call_count == 2

"""WhatsApp Web QR linking sessions: Redis state shared by all pods and the pod-local neonize client thread."""

import base64
import json
import logging
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.whatsapp import whatsapp_web_service as mod
from src.services.whatsapp.whatsapp_web_service import WhatsAppWebService as Service

SID = "session-1234"
KEY = f"wa_qr_session:{SID}"


class FakeRedis:
    def __init__(self):
        self.store, self.ttls = {}, {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key], self.ttls[key] = value, ttl

    def delete(self, key):
        self.store.pop(key, None)

    def doc(self, key=KEY):
        return json.loads(self.store[key])


class FakeThread:
    created: list["FakeThread"] = []

    def __init__(self, target=None, daemon=None, name=None):
        self.target, self.daemon, self.name, self.started = target, daemon, name, False
        FakeThread.created.append(self)

    def start(self):
        self.started = True


class FakeClient:
    instances: list["FakeClient"] = []
    script = None

    def __init__(self, db_path):
        self.db_path, self.handlers, self.qr_callback = db_path, {}, None
        FakeClient.instances.append(self)

    def qr(self, fn):
        self.qr_callback = fn
        return fn

    def event(self, ev):
        def register(fn):
            self.handlers[ev] = fn
            return fn

        return register

    def connect(self):
        if FakeClient.script:
            FakeClient.script(self)


class ConnectedEv:
    pass


class HistorySyncEv:
    pass


class LoggedOutEv:
    pass


def _install_neonize(monkeypatch, events=(ConnectedEv, HistorySyncEv, LoggedOutEv)):
    events_mod = types.ModuleType("neonize.events")
    for ev in events:
        setattr(events_mod, ev.__name__, ev)
    client_mod = types.ModuleType("neonize.client")
    client_mod.NewClient = FakeClient
    pkg = types.ModuleType("neonize")
    pkg.events, pkg.client = events_mod, client_mod
    pkg.proto = SimpleNamespace(Message=lambda conversation=None: {"conversation": conversation})
    monkeypatch.setitem(sys.modules, "neonize", pkg)
    monkeypatch.setitem(sys.modules, "neonize.events", events_mod)
    monkeypatch.setitem(sys.modules, "neonize.client", client_mod)


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr("src.config.redis.get_redis", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(Service, "_local", {})
    monkeypatch.setattr(mod, "threading", SimpleNamespace(Thread=FakeThread))
    monkeypatch.setattr(FakeThread, "created", [])
    monkeypatch.setattr(FakeClient, "instances", [])
    monkeypatch.setattr(FakeClient, "script", None)
    session_dir = tmp_path / "session"

    def mkdtemp(prefix=""):
        session_dir.mkdir(exist_ok=True)
        return str(session_dir)

    monkeypatch.setattr(mod, "tempfile", SimpleNamespace(mkdtemp=mkdtemp))
    return session_dir


def _record(msg, *args):
    return logging.LogRecord("neonize", logging.INFO, __file__, 1, msg, args, None)


# --------------------------------------------------------------------------- log filter / capture


def test_noise_filter_drops_history_sync_noise_only():
    noise_filter = mod._NeonizeNoiseFilter()
    assert noise_filter.filter(_record("Got history chunk 3")) is False
    assert noise_filter.filter(_record("Connected to server")) is True
    # A record that cannot be formatted is let through rather than raising.
    assert noise_filter.filter(_record("%d items", "many")) is True


def test_qr_log_capture_fires_connected_once():
    fired = MagicMock()
    capture = mod._NeonizeQRLogCapture(on_connected_fn=fired)
    capture.emit(_record("unrelated line"))
    fired.assert_not_called()
    capture.emit(_record("Pair success for device"))
    capture.emit(_record("Logged in as 123"))
    fired.assert_called_once_with()
    assert capture.level == logging.DEBUG


def test_qr_log_capture_never_raises():
    fired = MagicMock(side_effect=RuntimeError("redis down"))
    capture = mod._NeonizeQRLogCapture(on_connected_fn=fired)
    capture.emit(_record("Successfully paired"))
    capture.emit(_record("%d", "bad"))
    fired.assert_called_once()
    without_callback = mod._NeonizeQRLogCapture()
    without_callback.emit(_record("Pair success"))
    assert without_callback._connected_fired is False


# --------------------------------------------------------------------------- send_text_message


def test_send_text_message_unknown_session():
    assert Service.send_text_message("nope", "+1555", "hi") is False


def test_send_text_message_without_client(monkeypatch):
    _install_neonize(monkeypatch)
    Service._local[SID] = {"client": None}
    assert Service.send_text_message(SID, "+1555", "hi") is False


def test_send_text_message_sends_to_normalised_jid(monkeypatch):
    _install_neonize(monkeypatch)
    client = MagicMock()
    Service._local[SID] = {"client": client}

    assert Service.send_text_message(SID, "+1 555 123", "hello") is True
    client.send_message.assert_called_once_with("1555123@s.whatsapp.net", {"conversation": "hello"})


def test_send_text_message_reports_failure(monkeypatch):
    _install_neonize(monkeypatch)
    client = MagicMock()
    client.send_message.side_effect = RuntimeError("not connected")
    Service._local[SID] = {"client": client}
    assert Service.send_text_message(SID, "+1555", "hi") is False


# --------------------------------------------------------------------------- Redis helpers


def test_redis_write_patch_read_delete_round_trip(redis):
    Service._redis_write(SID, {"status": "pending"})
    assert redis.doc() == {"status": "pending"}
    assert redis.ttls[KEY] == 600

    Service._redis_patch(SID, status="qr_ready", qr_data="abc")
    assert Service._redis_read(SID) == {"status": "qr_ready", "qr_data": "abc"}

    Service._redis_delete(SID)
    assert Service._redis_read(SID) is None


def test_redis_patch_creates_the_doc_when_missing(redis):
    Service._redis_patch(SID, status="connected")
    assert redis.doc() == {"status": "connected"}


def test_redis_helpers_do_nothing_without_a_client(monkeypatch):
    monkeypatch.setattr("src.config.redis.get_redis", lambda: None)
    Service._redis_write(SID, {"status": "pending"})
    Service._redis_patch(SID, status="x")
    Service._redis_delete(SID)
    assert Service._redis_read(SID) is None
    assert Service.get_status(SID) == "not_found"


def test_redis_helpers_swallow_redis_errors(monkeypatch):
    getter = MagicMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr("src.config.redis.get_redis", getter)
    Service._redis_write(SID, {"status": "pending"})
    Service._redis_patch(SID, status="x")
    Service._redis_delete(SID)
    assert Service._redis_read(SID) is None
    assert getter.call_count == 4


# --------------------------------------------------------------------------- readers


def test_readers_for_a_missing_session(redis):
    assert Service.get_qr_data(SID) is None
    assert Service.get_status(SID) == "not_found"
    assert Service.get_phone_number(SID) is None
    assert Service.get_session_data(SID) is None
    assert Service.session_belongs_to(SID, "t1") is False


def test_readers_for_a_connected_session(redis):
    Service._redis_write(
        SID,
        {"status": "connected", "qr_data": "QR", "phone_number": "+1555", "session_db_b64": "REI=", "tenant_id": "t1"},
    )
    assert Service.get_qr_data(SID) == "QR"
    assert Service.get_status(SID) == "connected"
    assert Service.get_phone_number(SID) == "+1555"
    assert json.loads(Service.get_session_data(SID)) == {"session_db": "REI=", "phone_number": "+1555"}
    assert Service.session_belongs_to(SID, "t1") is True
    assert Service.session_belongs_to(SID, "t2") is False
    assert Service.session_belongs_to(SID, None) is False


def test_readers_for_a_session_not_yet_connected(redis):
    Service._redis_write(SID, {"qr_data": None, "tenant_id": None})
    assert Service.get_status(SID) == "not_found"
    assert Service.get_session_data(SID) is None
    assert Service.session_belongs_to(SID, "t1") is False


# --------------------------------------------------------------------------- stop_session


async def test_stop_session_not_owned_by_this_pod_only_deletes_the_key(redis):
    Service._redis_write(SID, {"status": "pending"})
    await Service.stop_session(SID)
    assert KEY not in redis.store


async def test_stop_session_disconnects_and_removes_the_session_dir(redis, tmp_path):
    session_dir = tmp_path / "owned"
    session_dir.mkdir()
    client = MagicMock()
    Service._redis_write(SID, {"status": "connected"})
    Service._local[SID] = {"client": client, "session_dir": str(session_dir)}

    await Service.stop_session(SID)

    client.disconnect.assert_called_once()
    assert not session_dir.exists()
    assert SID not in Service._local and KEY not in redis.store


async def test_stop_session_tolerates_disconnect_and_cleanup_errors(redis, monkeypatch):
    client = MagicMock()
    client.disconnect.side_effect = RuntimeError("gone")
    rmtree = MagicMock(side_effect=OSError("busy"))
    monkeypatch.setattr(mod, "shutil", SimpleNamespace(rmtree=rmtree))
    Service._local[SID] = {"client": client, "session_dir": "/nowhere"}

    await Service.stop_session(SID)

    rmtree.assert_called_once_with("/nowhere", ignore_errors=True)
    assert SID not in Service._local


# --------------------------------------------------------------------------- start_session


async def test_start_session_fails_clearly_when_neonize_cannot_load(monkeypatch, redis):
    monkeypatch.setitem(sys.modules, "neonize", None)
    monkeypatch.setitem(sys.modules, "neonize.events", None)
    with pytest.raises(RuntimeError, match="neonize failed to load"):
        await Service.start_session(SID)
    assert redis.store == {} and Service._local == {}


async def _start(monkeypatch, script=None, events=(ConnectedEv, HistorySyncEv, LoggedOutEv), tenant_id="tenant-1"):
    _install_neonize(monkeypatch, events)
    FakeClient.script = script
    await Service.start_session(SID, tenant_id=tenant_id)
    return FakeThread.created[0]


async def test_start_session_publishes_pending_state_and_starts_thread(monkeypatch, redis, clean):
    thread = await _start(monkeypatch)

    assert redis.doc() == {
        "status": "pending",
        "qr_data": None,
        "phone_number": None,
        "session_db_b64": None,
        "tenant_id": "tenant-1",
    }
    assert Service._local[SID] == {"client": None, "session_dir": str(clean), "tenant_id": "tenant-1"}
    assert thread.started and thread.daemon is True and thread.name == "neonize-session-"


async def test_start_session_without_tenant_records_none(monkeypatch, redis):
    await _start(monkeypatch, tenant_id=None)
    assert redis.doc()["tenant_id"] is None


async def test_client_thread_registers_handlers_and_cleans_up(monkeypatch, redis, clean):
    seen = {}

    def script(client):
        seen["local_client"] = Service._local[SID]["client"]
        seen["capture"] = [h for h in logging.getLogger().handlers if isinstance(h, mod._NeonizeQRLogCapture)]
        seen["filters"] = [f for f in logging.getLogger().filters if isinstance(f, mod._NeonizeNoiseFilter)]
        # History sync events are swallowed.
        assert client.handlers[HistorySyncEv](client, object()) is None

    thread = await _start(monkeypatch, script)
    thread.target()

    client = FakeClient.instances[0]
    assert client.db_path == str(clean / "session.db")
    assert seen["local_client"] is client
    assert len(seen["capture"]) == 1 and len(seen["filters"]) == 1
    assert set(client.handlers) == {ConnectedEv, HistorySyncEv, LoggedOutEv}
    root = logging.getLogger()
    assert not any(isinstance(h, mod._NeonizeQRLogCapture) for h in root.handlers)
    assert not any(isinstance(f, mod._NeonizeNoiseFilter) for f in root.filters)
    assert SID not in Service._local
    assert not clean.exists()
    assert redis.doc()["status"] == "pending"


async def test_client_thread_without_known_event_classes(monkeypatch, redis):
    thread = await _start(monkeypatch, events=())
    thread.target()
    client = FakeClient.instances[0]
    assert client.handlers == {} and client.qr_callback is not None


async def test_client_thread_for_a_session_already_stopped(monkeypatch, redis):
    thread = await _start(monkeypatch)
    await Service.stop_session(SID)

    thread.target()

    assert len(FakeClient.instances) == 1
    assert Service._local == {}


async def test_client_error_marks_the_session_disconnected(monkeypatch, redis, clean):
    def script(_client):
        raise RuntimeError("go bridge crashed")

    thread = await _start(monkeypatch, script)
    thread.target()

    assert redis.doc()["status"] == "disconnected"
    assert SID not in Service._local and not clean.exists()


@pytest.mark.parametrize("raw", [b"2@abc,def,ghi", b"\xff\xfe-binary"], ids=["utf8", "latin1"])
async def test_qr_callback_publishes_a_png(monkeypatch, redis, raw):
    thread = await _start(monkeypatch, lambda client: client.qr_callback(client, raw))
    thread.target()

    doc = redis.doc()
    assert doc["status"] == "qr_ready"
    assert base64.b64decode(doc["qr_data"]).startswith(b"\x89PNG")


async def test_qr_render_failure_leaves_the_session_pending(monkeypatch, redis):
    monkeypatch.setitem(sys.modules, "qrcode", None)
    thread = await _start(monkeypatch, lambda client: client.qr_callback(client, b"qr"))
    thread.target()
    assert redis.doc()["status"] == "pending" and redis.doc()["qr_data"] is None


async def test_connected_event_stores_phone_and_session_db(monkeypatch, redis, clean):
    cli = MagicMock()
    cli.get_me.return_value = SimpleNamespace(JID=SimpleNamespace(User="60179664801"))

    def script(client):
        (clean / "session.db").write_bytes(b"sqlite")
        client.handlers[ConnectedEv](cli, object())
        client.handlers[ConnectedEv](cli, object())  # fires only once

    thread = await _start(monkeypatch, script)
    thread.target()

    doc = redis.doc()
    assert doc["status"] == "connected"
    assert doc["phone_number"] == "+60179664801"
    assert base64.b64decode(doc["session_db_b64"]) == b"sqlite"
    assert doc["tenant_id"] == "tenant-1"
    cli.get_me.assert_called_once()


class _Jid:
    def __init__(self, text, **attrs):
        self._text = text
        self.__dict__.update(attrs)

    def __str__(self):
        if self._text is None:
            raise RuntimeError("unprintable")
        return self._text


class _Unprintable:
    def __str__(self):
        raise RuntimeError("unprintable")


@pytest.mark.parametrize(
    ("me", "phone"),
    [
        (SimpleNamespace(User="+15551234"), "+15551234"),
        (_Jid('User: "60179664801"\nDevice: 19', User=""), "+60179664801"),
        (_Jid("no user here", User="0"), None),
        (_Jid(None, User=_Unprintable()), None),
    ],
    ids=["plus-prefixed", "text-form", "unknown", "unreadable"],
)
async def test_connected_event_phone_extraction(monkeypatch, redis, me, phone):
    cli = MagicMock()
    cli.get_me.return_value = me
    thread = await _start(monkeypatch, lambda client: client.handlers[ConnectedEv](cli, object()))
    thread.target()

    doc = redis.doc()
    assert doc["status"] == "connected"
    assert doc["phone_number"] == phone
    assert doc["session_db_b64"] is None  # no session file was written


async def test_connected_event_survives_get_me_and_session_file_errors(monkeypatch, redis, clean):
    cli = MagicMock()
    cli.get_me.side_effect = RuntimeError("not ready")

    def script(client):
        (clean / "session.db").mkdir()  # cannot be read as a file
        client.handlers[ConnectedEv](cli, object())

    thread = await _start(monkeypatch, script)
    thread.target()

    doc = redis.doc()
    assert doc["status"] == "connected"
    assert doc["phone_number"] is None and doc["session_db_b64"] is None


async def test_pair_success_log_line_marks_connected_once(monkeypatch, redis):
    def script(_client):
        capture = next(h for h in logging.getLogger().handlers if isinstance(h, mod._NeonizeQRLogCapture))
        capture.emit(_record("Pair success"))
        assert Service.get_status(SID) == "connected"
        # A later fallback signal changes nothing once connected.
        Service._redis_patch(SID, phone_number="+1555")
        capture._connected_fired = False
        capture.emit(_record("Pair success"))

    thread = await _start(monkeypatch, script)
    thread.target()

    assert redis.doc()["status"] == "connected"
    assert redis.doc()["phone_number"] == "+1555"


async def test_logged_out_event_marks_disconnected(monkeypatch, redis):
    thread = await _start(monkeypatch, lambda client: client.handlers[LoggedOutEv](client, object()))
    thread.target()
    assert redis.doc()["status"] == "disconnected"

"""Additional unit tests for src/core/websocket.py (limits, room auth, distributed pub/sub)."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.core import websocket as mod
from src.core.websocket import (
    ConnectionLimitExceeded,
    ConnectionManager,
    DistributedConnectionManager,
    RoomAuthorizationError,
)


def _ws(fail=False):
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock(side_effect=RuntimeError("closed") if fail else None)
    return ws


async def _connect(manager, user_id=None, tenant_id=None, fail=False):
    user_id = user_id or uuid4()
    tenant_id = tenant_id or uuid4()
    ws = _ws()
    await manager.connect(ws, user_id, tenant_id)
    ws.send_json.reset_mock()
    if fail:
        ws.send_json.side_effect = RuntimeError("closed")
    return ws, user_id, tenant_id


@pytest.fixture
def dist():
    manager = DistributedConnectionManager()
    manager._pod_id = "pod-a"
    return manager


class TestConnectionLimits:
    async def test_global_limit(self):
        manager = ConnectionManager(max_total_connections=1)
        await _connect(manager)
        ws = _ws()
        with pytest.raises(ConnectionLimitExceeded) as exc:
            await manager.connect(ws, uuid4(), uuid4())
        assert exc.value.limit_type == "global"
        assert "Server connection limit reached (1)" in exc.value.message
        ws.accept.assert_not_awaited()

    async def test_user_limit(self):
        manager = ConnectionManager(max_connections_per_user=1)
        _, user_id, tenant_id = await _connect(manager)
        with pytest.raises(ConnectionLimitExceeded) as exc:
            await manager.connect(_ws(), user_id, tenant_id)
        assert exc.value.limit_type == "user"
        assert str(exc.value) == "Too many connections for user (1)"

    async def test_tenant_limit(self):
        manager = ConnectionManager(max_connections_per_tenant=1)
        _, _, tenant_id = await _connect(manager)
        with pytest.raises(ConnectionLimitExceeded) as exc:
            await manager.connect(_ws(), uuid4(), tenant_id)
        assert exc.value.limit_type == "tenant"
        assert manager.get_tenant_connection_count(tenant_id) == 1

    async def test_debug_logging_on_connect_and_disconnect(self):
        manager = ConnectionManager()
        with patch.object(mod.logger, "isEnabledFor", return_value=True), patch.object(mod.logger, "debug") as debug:
            ws = _ws()
            user_id, tenant_id = uuid4(), uuid4()
            await manager.connect(ws, user_id, tenant_id)
            manager.disconnect(ws)
        messages = [c.args[0] for c in debug.call_args_list]
        assert any(m.startswith("WebSocket connected:") and "total_connections=1" in m for m in messages)
        assert any(m.startswith("WebSocket disconnected:") and "total_connections=0" in m for m in messages)
        assert manager.get_connection_count() == 0


class TestSending:
    async def test_send_to_user_removes_dead_connection(self):
        manager = ConnectionManager()
        dead, user_id, tenant_id = await _connect(manager, fail=True)
        alive = _ws()
        await manager.connect(alive, user_id, tenant_id)
        alive.send_json.reset_mock()

        await manager.send_to_user({"type": "x"}, user_id)

        alive.send_json.assert_awaited_once_with({"type": "x"})
        assert dead not in manager.connection_metadata
        assert manager.active_connections[user_id] == {alive}
        assert manager.get_tenant_connection_count(tenant_id) == 1

    async def test_broadcast_requires_tenant(self):
        manager = ConnectionManager()
        ws, _, _ = await _connect(manager)
        with patch.object(mod.logger, "warning") as warn:
            await manager.broadcast({"type": "announce"})
        ws.send_json.assert_not_awaited()
        warn.assert_called_once()
        assert warn.call_args.args[1] == "announce"

    async def test_broadcast_is_tenant_scoped_and_honours_exclude(self):
        manager = ConnectionManager()
        tenant_a, tenant_b = uuid4(), uuid4()
        ws_a1, _, _ = await _connect(manager, tenant_id=tenant_a)
        ws_a2, excluded_user, _ = await _connect(manager, tenant_id=tenant_a)
        ws_b, _, _ = await _connect(manager, tenant_id=tenant_b)

        await manager.broadcast({"type": "t"}, exclude={excluded_user}, tenant_id=tenant_a)

        ws_a1.send_json.assert_awaited_once_with({"type": "t"})
        ws_a2.send_json.assert_not_awaited()
        ws_b.send_json.assert_not_awaited()

    async def test_broadcast_cleans_up_failed_connections(self):
        manager = ConnectionManager()
        ws, user_id, tenant_id = await _connect(manager, fail=True)
        await manager.broadcast({"type": "t"}, tenant_id=str(tenant_id))
        assert ws not in manager.connection_metadata
        assert not manager.is_user_connected(user_id)

    async def test_ping_connections_removes_dead(self):
        manager = ConnectionManager()
        alive, _, _ = await _connect(manager)
        dead, dead_user, _ = await _connect(manager, fail=True)

        assert await manager.ping_connections() == 1

        alive.send_json.assert_awaited_once_with({"type": "ping"})
        assert dead not in manager.connection_metadata
        assert not manager.is_user_connected(dead_user)
        assert await manager.ping_connections() == 0

    async def test_connection_stats(self):
        manager = ConnectionManager(max_connections_per_user=2, max_total_connections=4, max_connections_per_tenant=3)
        _, user_id, _ = await _connect(manager)
        await manager.join_room("room-1", user_id)
        assert manager.get_connection_stats() == {
            "total_connections": 1,
            "total_users": 1,
            "total_tenants": 1,
            "total_rooms": 1,
            "limits": {"max_per_user": 2, "max_per_tenant": 3, "max_total": 4},
            "utilization": {"total_percent": 25.0},
        }

    def test_connection_stats_zero_limit(self):
        manager = ConnectionManager(max_total_connections=0)
        assert manager.get_connection_stats()["utilization"] == {"total_percent": 0}

    def test_tenant_connection_count_unknown_tenant(self):
        assert ConnectionManager().get_tenant_connection_count(uuid4()) == 0


class TestRoomAuthorization:
    def test_get_user_tenant_id_without_metadata(self):
        manager = ConnectionManager()
        user_id = uuid4()
        manager.active_connections[user_id] = {_ws()}
        assert manager.get_user_tenant_id(user_id) is None
        assert manager.get_user_tenant_id(uuid4()) is None

    async def test_join_room_requires_connection(self):
        callback = AsyncMock(return_value=True)
        manager = ConnectionManager(room_authorization_callback=callback)
        user_id = uuid4()
        with pytest.raises(RoomAuthorizationError) as exc:
            await manager.join_room("room-1", user_id)
        assert exc.value.message == "User must be connected to join a room"
        assert (exc.value.room_id, exc.value.user_id) == ("room-1", user_id)
        callback.assert_not_awaited()
        assert "room-1" not in manager.rooms

    async def test_join_room_callback_error_is_denied(self):
        manager = ConnectionManager()
        manager.set_room_authorization_callback(AsyncMock(side_effect=RuntimeError("db down")))
        _, user_id, _ = await _connect(manager)
        with pytest.raises(RoomAuthorizationError, match="Authorization check failed"):
            await manager.join_room("room-1", user_id)
        assert not manager.is_user_in_room("room-1", user_id)

    async def test_join_room_unauthorized(self):
        callback = AsyncMock(return_value=False)
        manager = ConnectionManager(room_authorization_callback=callback)
        _, user_id, tenant_id = await _connect(manager)
        with pytest.raises(RoomAuthorizationError, match="not authorized to access room room-1"):
            await manager.join_room("room-1", user_id)
        callback.assert_awaited_once_with("room-1", user_id, tenant_id)
        assert not manager.is_user_in_room("room-1", user_id)

    async def test_join_room_authorized_and_skip(self):
        callback = AsyncMock(return_value=True)
        manager = ConnectionManager(room_authorization_callback=callback)
        _, user_id, _ = await _connect(manager)
        await manager.join_room("room-1", user_id)
        assert manager.is_user_in_room("room-1", user_id)

        offline_user = uuid4()
        await manager.join_room("room-1", offline_user, skip_authorization=True)
        assert manager.is_user_in_room("room-1", offline_user)
        callback.assert_awaited_once()


class TestPubSubClient:
    async def test_direct_redis_url(self, dist, monkeypatch):
        monkeypatch.delenv("REDIS_SENTINEL_HOSTS", raising=False)
        with (
            patch("redis.asyncio.from_url", return_value="client") as from_url,
            patch("src.config.settings.settings.redis_url", "redis://cache.test:6379/0"),
        ):
            assert await dist._make_pubsub_client() == "client"
        from_url.assert_called_once_with(
            "redis://cache.test:6379/0", decode_responses=True, socket_timeout=None, socket_connect_timeout=5.0
        )

    async def test_sentinel(self, dist, monkeypatch):
        monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1:26379,s2:26380")
        monkeypatch.setenv("REDIS_MASTER_NAME", "primary")
        monkeypatch.setenv("REDIS_PASSWORD", "pw")
        with patch("redis.asyncio.sentinel.Sentinel") as sentinel_cls:
            sentinel_cls.return_value.master_for.return_value = "master-client"
            assert await dist._make_pubsub_client() == "master-client"
        sentinel_cls.assert_called_once_with([("s1", 26379), ("s2", 26380)])
        sentinel_cls.return_value.master_for.assert_called_once_with(
            "primary", password="pw", decode_responses=True, socket_timeout=None, socket_connect_timeout=5.0
        )


def _pubsub():
    pubsub = MagicMock()
    for name in ("subscribe", "psubscribe", "unsubscribe", "punsubscribe", "aclose"):
        setattr(pubsub, name, AsyncMock())
    return pubsub


class TestSubscriberLifecycle:
    async def test_start_subscribes_and_spawns_listener(self, dist):
        pubsub = _pubsub()
        redis_client = MagicMock()
        redis_client.pubsub.return_value = pubsub
        redis_client.aclose = AsyncMock()
        started = asyncio.Event()

        async def fake_listen():
            started.set()
            await asyncio.Event().wait()

        with (
            patch.object(dist, "_make_pubsub_client", AsyncMock(return_value=redis_client)),
            patch.object(dist, "_listen_for_messages", fake_listen),
        ):
            await dist.start_redis_subscriber()
            await asyncio.wait_for(started.wait(), timeout=5)

        pubsub.subscribe.assert_awaited_once_with("ws:broadcast:all")
        assert [c.args[0] for c in pubsub.psubscribe.await_args_list] == ["ws:broadcast:user:*", "ws:broadcast:room:*"]
        task = dist._subscriber_task
        assert isinstance(task, asyncio.Task)

        await dist.stop_redis_subscriber()

        assert task.cancelled()
        pubsub.unsubscribe.assert_awaited_once()
        pubsub.punsubscribe.assert_awaited_once()
        pubsub.aclose.assert_awaited_once()
        redis_client.aclose.assert_awaited_once()

    async def test_start_failure_falls_back_to_local_mode(self, dist):
        with (
            patch.object(dist, "_make_pubsub_client", AsyncMock(side_effect=ConnectionError("no redis"))),
            patch.object(mod.logger, "warning") as warn,
        ):
            await dist.start_redis_subscriber()
        assert dist._subscriber_task is None
        assert dist._redis_pubsub is None
        assert "Running in local mode" in warn.call_args.args[0]

    async def test_stop_without_start_is_safe(self, dist):
        with patch.object(mod.logger, "info") as info:
            await dist.stop_redis_subscriber()
        info.assert_called_once_with("WebSocket Redis pub/sub stopped")


def _listen_factory(*batches):
    """Each call to pubsub.listen() consumes one batch: a list of messages, optionally ending in an exception."""
    remaining = list(batches)

    def listen():
        batch = remaining.pop(0)
        if isinstance(batch, BaseException):
            raise batch

        async def gen():
            for item in batch:
                if isinstance(item, BaseException):
                    raise item
                yield item

        return gen()

    return listen


class TestListenForMessages:
    async def test_dispatches_filters_and_reconnects(self, dist):
        pubsub = _pubsub()
        dist._redis_pubsub = pubsub
        other = json.dumps({"type": "user", "user_id": "u", "source_pod": "pod-b"})
        own = json.dumps({"type": "user", "source_pod": "pod-a"})
        pubsub.listen = _listen_factory(
            [
                {"type": "subscribe", "data": 1},
                {"type": "message", "channel": "ws:broadcast:all", "data": other},
                {"type": "pmessage", "pattern": "ws:broadcast:user:*", "data": other},
                {"type": "message", "channel": "c", "data": own},
                {"type": "message", "channel": "c", "data": "{not json"},
                ConnectionError("redis restarted"),
            ],
            asyncio.CancelledError(),
        )
        handle = AsyncMock(side_effect=[None, RuntimeError("handler broke")])
        with (
            patch.object(dist, "_handle_distributed_message", handle),
            patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(mod.logger, "error") as log_error,
        ):
            await dist._listen_for_messages()

        assert [c.args[0] for c in handle.await_args_list] == ["ws:broadcast:all", "ws:broadcast:user:*"]
        assert handle.await_args_list[0].args[1]["source_pod"] == "pod-b"
        log_error.assert_called_once()
        sleep.assert_awaited_once_with(1.0)
        # Re-subscribed after the listener error
        pubsub.subscribe.assert_awaited_once_with("ws:broadcast:all")
        assert pubsub.psubscribe.await_count == 2

    async def test_backoff_doubles_and_resubscribe_errors_are_tolerated(self, dist):
        pubsub = _pubsub()
        pubsub.subscribe.side_effect = ConnectionError("still down")
        dist._redis_pubsub = pubsub
        pubsub.listen = _listen_factory(ConnectionError("a"), ConnectionError("b"), asyncio.CancelledError())
        with patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep:
            await dist._listen_for_messages()
        assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]
        assert pubsub.subscribe.await_count == 2
        pubsub.psubscribe.assert_not_awaited()


class TestHandleDistributedMessage:
    async def test_room_message_delivered_locally_without_republish(self, dist):
        ws, user_id, _ = await _connect(dist)
        excluded_ws, excluded_user, _ = await _connect(dist)
        dist.rooms["r1"] = {user_id, excluded_user}
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist._handle_distributed_message(
                "ws:broadcast:room:r1",
                {"type": "room", "room_id": "r1", "payload": {"type": "m"}, "exclude": [str(excluded_user)]},
            )
            # The distributed send_to_user override republishes per user; the room event itself is not re-sent
            assert all(c.args[1]["type"] == "user" for c in publish.await_args_list)
        ws.send_json.assert_awaited_once_with({"type": "m"})
        excluded_ws.send_json.assert_not_awaited()

    async def test_room_message_without_room_id_is_ignored(self, dist):
        ws, user_id, _ = await _connect(dist)
        dist.rooms["r1"] = {user_id}
        await dist._handle_distributed_message("c", {"type": "room", "payload": {"type": "m"}})
        ws.send_json.assert_not_awaited()

    async def test_user_message(self, dist):
        ws, user_id, _ = await _connect(dist)
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist._handle_distributed_message(
                "ws:broadcast:user:x", {"type": "user", "user_id": str(user_id), "payload": {"type": "hello"}}
            )
            await dist._handle_distributed_message("c", {"type": "user", "payload": {"type": "ignored"}})
        ws.send_json.assert_awaited_once_with({"type": "hello"})
        publish.assert_not_awaited()

    async def test_broadcast_message_is_tenant_scoped(self, dist):
        ws, _, tenant_id = await _connect(dist)
        skipped_ws, skipped_user, _ = await _connect(dist, tenant_id=tenant_id)
        other_ws, _, _ = await _connect(dist)
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist._handle_distributed_message(
                "ws:broadcast:all",
                {
                    "type": "broadcast",
                    "tenant_id": str(tenant_id),
                    "payload": {"type": "b"},
                    "exclude": [str(skipped_user)],
                },
            )
        ws.send_json.assert_awaited_once_with({"type": "b"})
        skipped_ws.send_json.assert_not_awaited()
        other_ws.send_json.assert_not_awaited()
        publish.assert_not_awaited()

    async def test_broadcast_without_tenant_is_dropped(self, dist):
        ws, _, _ = await _connect(dist)
        await dist._handle_distributed_message("ws:broadcast:all", {"type": "broadcast", "payload": {"type": "b"}})
        ws.send_json.assert_not_awaited()


class TestPublish:
    async def test_publish_adds_source_pod(self, dist):
        redis = MagicMock()
        redis.publish = AsyncMock()
        with patch("src.config.redis.get_redis_async", return_value=redis):
            await dist._publish_to_redis("chan", {"type": "user"})
        redis.publish.assert_awaited_once()
        channel, raw = redis.publish.await_args.args
        assert channel == "chan"
        assert json.loads(raw) == {"type": "user", "source_pod": "pod-a"}

    async def test_publish_failure_is_swallowed_and_logged(self, dist):
        with (
            patch("src.config.redis.get_redis_async", side_effect=ConnectionError("down")),
            patch.object(mod.logger, "debug") as debug,
        ):
            await dist._publish_to_redis("chan", {"type": "user"})
        assert "Failed to publish to Redis" in debug.call_args.args[0]

    async def test_send_to_room_publishes(self, dist):
        ws, user_id, _ = await _connect(dist)
        excluded = uuid4()
        dist.rooms["r1"] = {user_id}
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist.send_to_room("r1", {"type": "m"}, exclude={excluded})
        ws.send_json.assert_awaited_once_with({"type": "m"})
        room_calls = [c for c in publish.await_args_list if c.args[0] == "ws:broadcast:room:r1"]
        assert len(room_calls) == 1
        assert room_calls[0].args[1] == {
            "type": "room",
            "room_id": "r1",
            "payload": {"type": "m"},
            "exclude": [str(excluded)],
        }

    async def test_send_to_room_rejects_non_member_sender_locally(self, dist):
        ws, user_id, _ = await _connect(dist)
        dist.rooms["r1"] = {user_id}
        with patch.object(dist, "_publish_to_redis", AsyncMock()), patch.object(mod.logger, "warning") as warn:
            await dist.send_to_room("r1", {"type": "m"}, sender_user_id=uuid4())
        ws.send_json.assert_not_awaited()
        assert "without being a member" in warn.call_args.args[0]

    async def test_send_to_user_publishes(self, dist):
        user_id = uuid4()
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist.send_to_user({"type": "m"}, user_id)
        publish.assert_awaited_once_with(
            f"ws:broadcast:user:{user_id}", {"type": "user", "user_id": str(user_id), "payload": {"type": "m"}}
        )

    async def test_broadcast_publishes_with_tenant(self, dist):
        tenant_id, excluded = uuid4(), uuid4()
        ws, _, _ = await _connect(dist, tenant_id=tenant_id)
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist.broadcast({"type": "b"}, exclude={excluded}, tenant_id=tenant_id)
        ws.send_json.assert_awaited_once_with({"type": "b"})
        publish.assert_awaited_once_with(
            "ws:broadcast:all",
            {"type": "broadcast", "tenant_id": str(tenant_id), "payload": {"type": "b"}, "exclude": [str(excluded)]},
        )

    async def test_broadcast_without_tenant_does_not_publish(self, dist):
        with patch.object(dist, "_publish_to_redis", AsyncMock()) as publish:
            await dist.broadcast({"type": "b"})
        publish.assert_not_awaited()

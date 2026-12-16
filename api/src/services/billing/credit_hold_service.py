"""
Short-lived credit holds for chat runs.

A chat is charged after the reply, by a background task. Without a reservation, every chat that starts before that
charge lands sees the same balance, so many parallel chats could all run on the last credit and only one be paid for.
A hold reserves the cost of a chat from the moment it is admitted until its charge is applied or skipped.

Holds live in Redis, one sorted set per tenant: member ``"<amount>:<hold id>"``, score = expiry (Redis server time).
One Lua script drops expired holds, sums the live ones and adds the new hold only when
``available (from the database) - held >= cost``, so two requests can never both take the last credit.

The balance is read from the database before the script runs. A charge that commits and releases its hold between
that read and the script would leave the script comparing a stale balance against holds that no longer include the
charge. Every release therefore bumps a per-tenant counter; the script refuses to decide when the counter moved since
the caller read it, and the caller reads the balance again.

There is no fallback: when Redis cannot be reached the caller gets ``CreditHoldUnavailable`` and must refuse the chat.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# A hold outlives a crashed run by at most this long. Live runs extend it (see HOLD_REFRESH_SECONDS), and it is
# extended once more when the charge is queued, which leaves room for the deduction task's retries (about 7 minutes).
HOLD_TTL_SECONDS = 900
# How often a streaming run pushes its hold's expiry forward.
HOLD_REFRESH_SECONDS = 60
# The release counter only has to survive the few milliseconds between a balance read and the script.
_EPOCH_TTL_SECONDS = 86400
# Attempts at a decision before giving up; each retry means a charge landed for this tenant during the balance read.
_MAX_ATTEMPTS = 6

KEY_PREFIX = "billing:credit_holds"

# KEYS[1] holds, KEYS[2] release counter
# ARGV: available, cost, hold id, ttl seconds, release counter the caller saw, "1" to add the hold / "0" to only check
# Returns {status, held}: status 1 = fits (hold added when asked), 0 = does not fit, -1 = balance may be stale, retry
RESERVE = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local epoch = redis.call('GET', KEYS[2]) or '0'
if epoch ~= ARGV[5] then return {-1, 0} end
local held = 0
for _, member in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do
    local amount, id = string.match(member, '^(%d+):(.*)$')
    if id == ARGV[3] then return {1, held} end
    held = held + tonumber(amount)
end
if tonumber(ARGV[1]) - held < tonumber(ARGV[2]) then return {0, held} end
if ARGV[6] == '1' then
    redis.call('ZADD', KEYS[1], now + tonumber(ARGV[4]), ARGV[2] .. ':' .. ARGV[3])
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]) + 60)
end
return {1, held}
"""

# ARGV: hold id, ttl seconds, new hold id ("" keeps the id). Extends a live hold; never recreates an expired one.
TOUCH = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
for _, member in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do
    local amount, id = string.match(member, '^(%d+):(.*)$')
    if id == ARGV[1] then
        local new_id = ARGV[3]
        if new_id == '' then new_id = id end
        redis.call('ZREM', KEYS[1], member)
        redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), amount .. ':' .. new_id)
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]) + 60)
        return 1
    end
end
return 0
"""

# ARGV: hold id, release counter ttl. Removes the hold and bumps the release counter.
RELEASE = """
local removed = 0
for _, member in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do
    local _, id = string.match(member, '^(%d+):(.*)$')
    if id == ARGV[1] then
        redis.call('ZREM', KEYS[1], member)
        removed = removed + 1
    end
end
if removed > 0 then
    redis.call('INCR', KEYS[2])
    redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
end
return removed
"""


class CreditHoldUnavailable(Exception):
    """The hold store could not be used, so credits cannot be reserved and the chat must be refused."""


@dataclass
class HoldDecision:
    fits: bool
    available: int  # balance read from the database
    held: int  # credits reserved by other live holds


def new_hold_id() -> str:
    return f"hold_{uuid.uuid4().hex}"


def _keys(tenant_id: Any) -> list[str]:
    # The braces keep both keys in one Redis Cluster slot, which a script touching both requires.
    base = f"{KEY_PREFIX}:{{{tenant_id}}}"
    return [base, f"{base}:epoch"]


def _async_client():
    from src.config.redis import get_redis_async

    client = get_redis_async()
    if client is None:
        raise CreditHoldUnavailable("Redis is not configured")
    return client


async def check_or_reserve(
    tenant_id: Any,
    cost: int,
    read_available: Callable[[], Awaitable[int]],
    hold_id: str | None = None,
) -> HoldDecision:
    """
    Decide whether ``cost`` credits fit beside the tenant's live holds and, when ``hold_id`` is given, reserve them
    in the same atomic step. Without ``hold_id`` nothing is reserved (an early check that the reserving call repeats).

    ``read_available`` must return the balance fresh from the database on every call.
    Raises ``CreditHoldUnavailable`` when Redis fails; errors from ``read_available`` propagate unchanged.
    """
    keys = _keys(tenant_id)
    for _ in range(_MAX_ATTEMPTS):
        try:
            client = _async_client()
            epoch = await client.get(keys[1]) or "0"
        except CreditHoldUnavailable:
            raise
        except Exception as exc:
            raise CreditHoldUnavailable(f"credit hold store unreachable: {type(exc).__name__}") from exc

        available = int(await read_available())

        try:
            status, held = await client.eval(
                RESERVE,
                2,
                *keys,
                available,
                int(cost),
                hold_id or "",
                HOLD_TTL_SECONDS,
                str(epoch),
                "1" if hold_id else "0",
            )
        except Exception as exc:
            raise CreditHoldUnavailable(f"credit hold store unreachable: {type(exc).__name__}") from exc

        status, held = int(status), int(held)
        if status >= 0:
            return HoldDecision(fits=status == 1, available=available, held=held)
    raise CreditHoldUnavailable("credit balance kept changing while reserving")


async def refresh(tenant_id: Any, hold_id: str, new_id: str | None = None) -> bool:
    """
    Push a live hold's expiry forward by the full TTL, optionally renaming it (used to hand the hold to the charge
    that will release it). Returns False when the hold no longer exists. Raises ``CreditHoldUnavailable`` on Redis
    failure; a caller that cannot extend simply lets the hold run out.
    """
    try:
        client = _async_client()
        return bool(await client.eval(TOUCH, 1, _keys(tenant_id)[0], hold_id, HOLD_TTL_SECONDS, new_id or ""))
    except CreditHoldUnavailable:
        raise
    except Exception as exc:
        raise CreditHoldUnavailable(f"credit hold store unreachable: {type(exc).__name__}") from exc


async def release(tenant_id: Any, hold_id: str | None) -> bool:
    """Give a hold back (the chat did not run, or will not be charged). Never raises: an unreleased hold expires."""
    if not tenant_id or not hold_id:
        return False
    try:
        client = _async_client()
        return bool(await client.eval(RELEASE, 2, *_keys(tenant_id), hold_id, _EPOCH_TTL_SECONDS))
    except Exception as exc:
        logger.warning("Could not release credit hold %s for tenant %s: %s", hold_id, tenant_id, type(exc).__name__)
        return False


def release_sync(tenant_id: Any, hold_id: str | None) -> bool:
    """``release`` for Celery tasks (synchronous Redis client). Never raises: an unreleased hold expires."""
    if not tenant_id or not hold_id:
        return False
    try:
        from src.config.redis import get_redis

        return bool(get_redis().eval(RELEASE, 2, *_keys(tenant_id), hold_id, _EPOCH_TTL_SECONDS))
    except Exception as exc:
        logger.warning("Could not release credit hold %s for tenant %s: %s", hold_id, tenant_id, type(exc).__name__)
        return False

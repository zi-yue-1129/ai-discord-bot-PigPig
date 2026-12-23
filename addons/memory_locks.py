"""Serializes personal memory writes across Discord and the dashboard."""

import asyncio
from weakref import WeakValueDictionary


_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def user_memory_lock(user_id: str) -> asyncio.Lock:
    """Return the lock shared by all memory writers for one member.

    Args:
        user_id: Discord ID of the member whose memory will change.

    Returns:
        A lock that lives as long as a writer holds or awaits it.
    """
    key = str(user_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock

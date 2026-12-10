import asyncio

from titan.hunter.data.bus import EventBus


def test_publish_subscribe_roundtrip() -> None:
    bus = EventBus()
    sub = bus.subscribe("trade")
    bus.publish("trade", {"a": 1})
    bus.publish("trade", {"a": 2})
    assert sub.qsize() == 2


def test_bounded_queue_drops_oldest_and_counts() -> None:
    bus = EventBus()
    sub = bus.subscribe("trade", maxsize=2)
    for i in range(5):
        bus.publish("trade", i)
    assert sub.qsize() == 2
    assert sub.dropped == 3
    assert bus.stats()["dropped"] == 3
    assert bus.stats()["published"] == 5


def test_topics_are_isolated() -> None:
    bus = EventBus()
    trades = bus.subscribe("trade")
    books = bus.subscribe("book")
    bus.publish("trade", "t")
    assert trades.qsize() == 1
    assert books.qsize() == 0


def test_multiple_subscribers_each_get_events() -> None:
    bus = EventBus()
    a = bus.subscribe("trade")
    b = bus.subscribe("trade")
    bus.publish("trade", "x")
    assert a.qsize() == 1
    assert b.qsize() == 1


async def test_subscription_iterator_terminates_on_close() -> None:
    bus = EventBus()
    sub = bus.subscribe("trade")
    bus.publish("trade", 1)
    bus.publish("trade", 2)
    sub.close()
    seen = []
    async for event in sub:
        seen.append(event)
    # Events queued before close are delivered, then the iterator ends.
    assert seen == [1, 2]


async def test_close_unsubscribes() -> None:
    bus = EventBus()
    sub = bus.subscribe("trade")
    sub.close()
    bus.publish("trade", "ignored")
    assert "trade" not in bus.stats()["topics"]


async def test_bus_close_ends_all_iterators() -> None:
    bus = EventBus()
    sub = bus.subscribe("trade")

    async def consume() -> int:
        count = 0
        async for _ in sub:
            count += 1
        return count

    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    bus.publish("trade", 1)
    await bus.close()
    assert await asyncio.wait_for(task, timeout=2) == 1

# -*- coding: utf-8 -*-
"""
Тесты ленты событий FunPay (FunPayCardinal 0.1.18.2): о заказах Runner узнаёт из `api/events/get`,
список продаж читает только при запуске и при сверке.

Проверяется главное для автовыдачи: оплаченный заказ приходит ровно один раз, в том числе после
перезапуска и повторного чтения страницы, а возвращённый не приходит как новый.

Запуск:  python tests/test_events_feed.py

Сеть не нужна: аккаунт подменён, ленту, продажи и заказы отдаёт тест.
"""
import datetime
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from FunPayAPI import types  # noqa: E402
from FunPayAPI.common.enums import Currency, OrderStatuses  # noqa: E402
from FunPayAPI.updater.events import (InitialOrderEvent, NewOrderEvent, OrderFeedEvent,  # noqa: E402
                                      OrderStatusChangedEvent)
from FunPayAPI.updater.runner import Runner  # noqa: E402

PAID, CLOSED, REFUNDED = OrderStatuses.PAID, OrderStatuses.CLOSED, OrderStatuses.REFUNDED


def _full_order(order_id, status):
    return types.Order(order_id, status, None, None, None, {}, 1, 10.0, Currency.USD, None, 7, "buyer",
                       1000, "seller", "users-7-1000", None, [], "ru",
                       api_description=f"Лот {order_id}")


class _Account:
    RUNNER_MAX_OBJECTS = 10
    ORDERS_BATCH_SIZE = 100

    def __init__(self):
        self.is_initiated, self.runner, self.id = True, None, 1000
        self.orders, self.feed, self.fail_events, self.sales_calls = {}, [], 0, 0

    def pay(self, order_id, status=PAID, type_="order.paid", role="seller"):
        self.orders[order_id] = status
        self.feed.append(types.FeedEvent(str(len(self.feed) + 1), type_, datetime.datetime.now(), order_id, role))

    def get_sales(self, *args, **kwargs):
        self.sales_calls += 1
        return None, [SimpleNamespace(id=i, status=s) for i, s in self.orders.items()], "ru", {}

    def get_orders_by_ids(self, *ids, **kwargs):
        return {i: _full_order(i, self.orders[i]) for i in ids if i in self.orders}

    def get_events(self, after=None):
        if self.fail_events:
            self.fail_events -= 1
            raise ConnectionError("нет связи")
        if after is None:
            return types.EventsPage([], str(len(self.feed)), False, False)
        return types.EventsPage(self.feed[int(after):], str(len(self.feed)), False, False)


def _runner(acc, folder):
    acc.runner = None  # перезапуск бота: новый Runner на том же аккаунте
    runner = Runner(acc)
    runner.enable_events_feed(os.path.join(folder, "cursors.json"), os.path.join(folder, "orders.json"))
    return runner


def _tick(runner, tag):
    """runner/ сообщил, что в ленте есть новое, - читаем её."""
    runner.events_feed.on_runner_object({"type": "events", "id": 1000, "tag": tag, "data": True})
    runner.events_feed._EventsFeed__next_request_time = 0.0
    return list(runner._Runner__listen_feed())


def _ids(events, cls):
    return [e.order.id for e in events if isinstance(e, cls)]


def test_paid_order_comes_once():
    with tempfile.TemporaryDirectory() as folder:
        acc = _Account()
        acc.orders["OLD1"] = PAID
        runner = _runner(acc, folder)
        first = _tick(runner, "t1")
        assert _ids(first, InitialOrderEvent) == ["OLD1"] and not _ids(first, NewOrderEvent)

        acc.pay("NEW1")
        events = _tick(runner, "t2")
        assert _ids(events, NewOrderEvent) == ["NEW1"]
        order = next(e.order for e in events if isinstance(e, NewOrderEvent))
        assert (order.description, order.price, order.amount, order.buyer_username) == ("Лот NEW1", 10.0, 1, "buyer")
        assert str(order) == "Лот NEW1"

        acc.feed.append(acc.feed[-1])  # FunPay повторил событие
        assert not _ids(_tick(runner, "t3"), NewOrderEvent)


def test_restart_does_not_repeat_order():
    with tempfile.TemporaryDirectory() as folder:
        acc = _Account()
        runner = _runner(acc, folder)
        _tick(runner, "t1")
        acc.pay("NEW1")
        assert _ids(_tick(runner, "t2"), NewOrderEvent) == ["NEW1"]
        # курсор откатился (не успел сохраниться), бот перезапущен: заказ читается ещё раз
        os.remove(os.path.join(folder, "cursors.json"))
        with open(os.path.join(folder, "cursors.json"), "w") as f:
            f.write('{"1000": "0"}')
        events = _tick(_runner(acc, folder), "t3")
        assert not _ids(events, NewOrderEvent), "повторная выдача после перезапуска"


def test_closed_and_refunded():
    with tempfile.TemporaryDirectory() as folder:
        acc = _Account()
        runner = _runner(acc, folder)
        _tick(runner, "t1")
        acc.pay("A1")
        _tick(runner, "t2")
        acc.pay("A1", CLOSED, "order.closed")
        events = _tick(runner, "t3")
        assert _ids(events, OrderStatusChangedEvent) == ["A1"] and not _ids(events, NewOrderEvent)
        # оплачен и возвращён до того, как бот прочитал ленту: новым заказом быть не должен
        acc.pay("B1")
        acc.pay("B1", REFUNDED, "order.refunded")
        assert not _ids(_tick(runner, "t4"), NewOrderEvent)
        # подтверждён сразу после оплаты: новый заказ и смена статуса, по одному разу
        acc.pay("C1", CLOSED)
        acc.pay("C1", CLOSED, "order.closed")
        events = _tick(runner, "t5")
        assert _ids(events, NewOrderEvent) == ["C1"] and _ids(events, OrderStatusChangedEvent) == ["C1"]


def test_failed_read_is_repeated():
    with tempfile.TemporaryDirectory() as folder:
        acc = _Account()
        runner = _runner(acc, folder)
        _tick(runner, "t1")
        acc.pay("NEW1")
        acc.fail_events = 1
        assert not _tick(runner, "t2") and not runner.events_feed.is_healthy
        assert _ids(_tick(runner, "t2"), NewOrderEvent) == ["NEW1"], "заказ потерян после сбоя чтения"


def test_purchases_are_not_sales():
    with tempfile.TemporaryDirectory() as folder:
        acc = _Account()
        runner = _runner(acc, folder)
        _tick(runner, "t1")
        acc.pay("BUY1", role="buyer")
        events = _tick(runner, "t2")
        assert not _ids(events, NewOrderEvent)
        assert [e.feed_event.order_id for e in events if isinstance(e, OrderFeedEvent)] == ["BUY1"]


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, func in tests:
        try:
            func()
            print(f"ok    {name}")
        except Exception as ex:
            failed += 1
            print(f"FAIL  {name}: {ex!r}")
    print(f"{len(tests) - failed}/{len(tests)}")
    sys.exit(1 if failed else 0)

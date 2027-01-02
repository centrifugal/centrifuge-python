import asyncio
import unittest

import centrifuge.protocol.client_pb2 as protocol
from centrifuge import CentrifugeError, Client, SubscriptionState
from tests.fake_server import FakeCentrifugoServer, _varint_encode
from tests.test_reconnect import connect_commands, wait_until
import contextlib

LOGIN_PAGE = "<html>Please log in</html>"


class TestBadData(unittest.IsolatedAsyncioTestCase):
    """Data that can't be decoded, usually the login page of a public network: the
    client tells the app and reconnects, whenever it comes."""

    async def start(self, use_protobuf, min_delay=0.001, max_delay=0.01):
        self.server = FakeCentrifugoServer(use_protobuf=use_protobuf)
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        self.events = []
        self.client = Client(
            self.server.url,
            use_protobuf=use_protobuf,
            min_reconnect_delay=min_delay,
            max_reconnect_delay=max_delay,
        )
        self.addAsyncCleanup(self.client.disconnect)

        async def on_connecting(ctx):
            self.events.append(f"connecting {ctx.code}")

        async def on_connected(_):
            self.events.append("connected")

        async def on_disconnected(ctx):
            self.events.append(f"disconnected {ctx.code}")

        async def on_error(_):
            self.events.append("error")

        async def on_subscribed(ctx):
            self.events.append(f"subscribed {ctx.channel}")

        async def on_subscribing(ctx):
            self.events.append(f"subscribing {ctx.channel}")

        for handler in (
            on_connecting,
            on_connected,
            on_disconnected,
            on_error,
            on_subscribed,
            on_subscribing,
        ):
            setattr(self.client.events, handler.__name__, handler)

    async def test_on_an_established_connection(self):
        page = LOGIN_PAGE.encode()
        reply = protocol.Reply()
        reply.push.channel = "news"
        reply.push.subscribe.SetInParent()
        raw = reply.SerializeToString()
        before = _varint_encode(len(raw)) + raw
        cut_off = before[:-1]
        before_json = '{"push":{"channel":"news","subscribe":{}}}\n'
        for name, use_protobuf, data in (
            ("json", False, before_json + LOGIN_PAGE),
            ("json that isn't an object", False, before_json + "1"),
            ("json with a wrong id", False, before_json + '{"id":"x","error":"login"}'),
            ("json with a wrong error", False, before_json + '{"id":1,"error":"login"}'),
            ("json with a wrong push", False, before_json + '{"push":"login"}'),
            (
                "json with a wrong publication",
                False,
                before_json + '{"push":{"channel":"news","pub":1}}',
            ),
            ("protobuf", True, before + page),
            ("protobuf that is cut off", True, before + cut_off),
        ):
            with self.subTest(name):
                await self.start(use_protobuf)
                await self.client.connect()
                await self.client.ready()
                # What came before it is handled, what follows it isn't: neither a
                # message nor a close that stops the client.
                await self.server.send_raw(data)
                await self.server.send_replies([reply])
                await self.server.disconnect_close(3500, "stop")
                await wait_until(lambda: self.events.count("connected") == 2)
                self.assertEqual(
                    self.events,
                    [
                        "connecting 0",
                        "connected",
                        "subscribed news",
                        "error",
                        "subscribing news",
                        "connecting 1",
                        "connected",
                    ],
                )

    async def test_text_that_is_not_utf8(self):
        await self.start(False)
        await self.client.connect()
        await self.client.ready()
        await self.server.send_raw(b"<html>\xe9", text=True)
        await self.server.disconnect_close(3500, "stop")
        await wait_until(lambda: self.events.count("connected") == 2)
        self.assertEqual(
            self.events, ["connecting 0", "connected", "error", "connecting 1", "connected"]
        )

    async def test_error_handler_that_holds_up_the_reconnect(self):
        async def wait_for_connection():
            await self.client.ready()

        async def never_return():
            await asyncio.Event().wait()

        async def cancelled():
            raise asyncio.CancelledError

        for wait in (wait_for_connection, never_return, cancelled):
            with self.subTest(wait.__name__):
                await self.start(False)

                async def on_error(_, wait=wait):
                    self.events.append("error")
                    await wait()

                self.client.events.on_error = on_error
                await self.client.connect()
                await self.client.ready()
                await self.server.send_raw(LOGIN_PAGE)
                await self.server.disconnect_close(1001, "")
                await wait_until(lambda: self.events.count("connected") == 2)
                self.assertEqual(
                    self.events,
                    ["connecting 0", "connected", "error", "connecting 1", "connected"],
                )

    async def test_subscriptions_when_the_error_handler_disconnects_or_raises(self):
        for name in ("disconnects", "disconnects and connects", "raises"):
            with self.subTest(name):
                await self.start(False)
                sub_events = []

                async def on_subscribed(_, sub_events=sub_events):
                    sub_events.append("subscribed")

                async def on_subscribing(_, sub_events=sub_events):
                    sub_events.append("subscribing")

                sub = self.client.new_subscription("ch")
                sub.events.on_subscribed = on_subscribed
                sub.events.on_subscribing = on_subscribing
                await sub.subscribe()
                await self.client.connect()
                await sub.ready()
                push = protocol.Reply()
                push.push.channel = "news"
                push.push.subscribe.SetInParent()
                await self.server.send_replies([push])

                async def on_error(_, name=name):
                    if name == "raises":
                        raise RuntimeError("handler")
                    await self.client.disconnect()
                    if name == "disconnects and connects":
                        await self.client.connect()

                self.client.events.on_error = on_error
                await self.server.send_raw(LOGIN_PAGE)
                await wait_until(lambda sub=sub: sub.state != SubscriptionState.SUBSCRIBED)
                if name != "disconnects and connects":
                    await wait_until(lambda: self.events[-1].startswith("disconnected"))
                    await self.client.connect()
                await sub.ready()
                subscribes = [c for c in self.server.received if c.HasField("subscribe")]
                self.assertEqual(len(subscribes), 2)
                await wait_until(lambda events=sub_events: len(events) == 4)
                self.assertEqual(sub_events, ["subscribing", "subscribed"] * 2)
                self.assertEqual(self.events.count("subscribing news"), 1)

    async def test_instead_of_the_connect_reply(self):
        await self.start(False)
        send = self.server._send

        async def page_first(websocket, reply):
            if len(connect_commands(self.server)) == 1:
                await websocket.send(LOGIN_PAGE)
            else:
                await send(websocket, reply)

        self.server._send = page_first
        await self.client.connect()
        await self.client.ready()
        self.assertEqual(self.events, ["connecting 0", "error", "connected"])

    async def test_delay_grows_while_connections_end_this_way(self):
        # A faulty server may send it after every connect, which alone starts the
        # delay from the minimum.
        await self.start(False, min_delay=0.02, max_delay=30)

        async def on_connected(_):
            await self.server.send_raw(LOGIN_PAGE)

        self.client.events.on_connected = on_connected
        await self.client.connect()
        await asyncio.sleep(2)
        # About 50 or more with a delay that doesn't grow.
        self.assertIn(len(connect_commands(self.server)), range(2, 21))

    async def test_delay_grows_when_a_command_meets_the_close(self):
        # The error handler is still running when the client sends a command on the
        # connection that ended: this doesn't make it an ordinary loss.
        await self.start(False, min_delay=0.02, max_delay=30)

        send = self.server._send

        async def then_page_and_close(websocket, reply):
            await send(websocket, reply)
            await websocket.send(LOGIN_PAGE)
            await asyncio.sleep(0.01)
            await websocket.close(1001, "")

        async def on_error(_):
            self.events.append("error")
            await asyncio.sleep(0.05)

        async def publish():
            with contextlib.suppress(CentrifugeError):
                await self.client.publish("ch", {})

        self.server._send = then_page_and_close
        self.client.events.on_error = on_error
        await self.client.connect()
        publishing = []
        for _ in range(200):
            publishing.append(asyncio.create_task(publish()))
            await asyncio.sleep(0.01)
        self.assertIn(len(connect_commands(self.server)), range(2, 12))
        self.assertGreater(self.events.count("error"), 1)
        await self.client.disconnect()
        await asyncio.gather(*publishing)

    async def test_command_that_meets_the_close(self):
        # The subscribe is sent when the connection has ended already: what the
        # server sent before the end, and the code of its close, still count.
        for name, page, code in (("bad data", LOGIN_PAGE, 1001), ("stop", None, 3500)):
            with self.subTest(name):
                await self.start(False, min_delay=0.02, max_delay=30)
                send = self.server._send

                async def then_close(websocket, reply, send=send, page=page, code=code):
                    await send(websocket, reply)
                    if page:
                        await websocket.send(page)
                    await websocket.close(code, "")

                self.server._send = then_close
                await self.client.new_subscription("ch").subscribe()
                await self.client.connect()
                await asyncio.sleep(1)
                connects = len(connect_commands(self.server))
                events = list(self.events)
                await self.client.disconnect()
                if page:
                    self.assertIn(connects, range(2, 12))
                    self.assertGreaterEqual(events.count("error"), connects - 1)
                else:
                    self.assertEqual(connects, 1)
                    self.assertEqual(events[-1], "disconnected 3500")

import asyncio
import unittest

import centrifuge.protocol.client_pb2 as protocol
from centrifuge import Client
from tests.fake_server import FakeCentrifugoServer

# Subscribing to a channel nobody has published to yet may give an epoch the
# client can't keep (empty, or a placeholder chosen by the server): the stream
# is created by the first publication, which carries the real epoch. A later
# resubscribe with recovery must send that epoch.
#
# JSON protocol only: the generated protocol module has no Publication.epoch,
# so the publications are sent as raw JSON.


async def wait_until(condition, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


def _pub_push(channel, offset, epoch):
    pub = {"data": {}, "offset": offset}
    if epoch:
        pub["epoch"] = epoch
    return {"push": {"channel": channel, "pub": pub}}


class TestPublicationEpoch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeCentrifugoServer(use_protobuf=False)
        await self.server.start()
        self.client = Client(self.server.url, use_protobuf=False, min_reconnect_delay=0.05)

    async def asyncTearDown(self):
        await self.client.disconnect()
        await self.server.stop()

    async def _resubscribe_after(self, subscribe_epoch, subscribe_offset, pubs):
        self.server.on_subscribe = lambda _ch, _req: protocol.SubscribeResult(
            recoverable=True, epoch=subscribe_epoch, offset=subscribe_offset
        )
        sub = self.client.new_subscription("ch")
        subscribed = []
        publications = []

        async def on_subscribed(ctx):
            subscribed.append(ctx)

        async def on_publication(ctx):
            publications.append(ctx.pub.offset)

        sub.events.on_subscribed = on_subscribed
        sub.events.on_publication = on_publication
        await self.client.connect()
        await sub.subscribe()
        self.assertTrue(await wait_until(lambda: len(subscribed) == 1))

        for offset, epoch in pubs:
            await self.server.send_json(_pub_push("ch", offset, epoch))
        self.assertTrue(await wait_until(lambda: publications == [offset for offset, _ in pubs]))

        await self.server.close_connection()
        self.assertTrue(await wait_until(lambda: len(subscribed) == 2))
        return self.server.last_subscribe()

    async def test_placeholder_epoch_replaced_by_first_publication(self):
        req = await self._resubscribe_after("-", 0, [(1, "E1")])
        self.assertTrue(req.recover)
        self.assertEqual(req.epoch, "E1")
        self.assertEqual(req.offset, 1)

    async def test_empty_epoch_replaced_by_first_publication(self):
        req = await self._resubscribe_after("", 0, [(1, "E1")])
        self.assertTrue(req.recover)
        self.assertEqual(req.epoch, "E1")
        self.assertEqual(req.offset, 1)

    async def test_publication_without_epoch_keeps_epoch(self):
        req = await self._resubscribe_after("abc", 5, [(6, "")])
        self.assertTrue(req.recover)
        self.assertEqual(req.epoch, "abc")
        self.assertEqual(req.offset, 6)

    async def test_server_sub_placeholder_epoch_replaced_by_first_publication(self):
        self.server.connect_result.subs["news"].CopyFrom(
            protocol.SubscribeResult(recoverable=True, epoch="-", offset=0)
        )
        subscribed = []
        publications = []

        async def on_subscribed(ctx):
            subscribed.append(ctx.channel)

        async def on_publication(ctx):
            publications.append(ctx.pub.offset)

        self.client.events.on_subscribed = on_subscribed
        self.client.events.on_publication = on_publication
        await self.client.connect()
        self.assertTrue(await wait_until(lambda: subscribed == ["news"]))

        await self.server.send_json(_pub_push("news", 1, "E1"))
        self.assertTrue(await wait_until(lambda: publications == [1]))

        await self.server.close_connection()
        self.assertTrue(await wait_until(lambda: subscribed == ["news", "news"]))

        connects = [cmd for cmd in self.server.received if cmd.HasField("connect")]
        req = connects[-1].connect.subs["news"]
        self.assertTrue(req.recover)
        self.assertEqual(req.epoch, "E1")
        self.assertEqual(req.offset, 1)

    async def test_epoch_of_publication_handled_when_resubscribing(self):
        # The publication is still being handled when its session ends: it
        # counts as delivered, its epoch included.
        self.server.on_subscribe = lambda _ch, _req: protocol.SubscribeResult(
            recoverable=True, epoch="-", offset=0
        )
        sub = self.client.new_subscription("ch")

        async def on_publication(ctx):
            if ctx.pub.offset == 1:
                await sub.unsubscribe()
                await sub.subscribe()

        sub.events.on_publication = on_publication
        await self.client.connect()
        await sub.subscribe()
        await sub.ready()

        await self.server.send_json(_pub_push("ch", 1, "E1"))
        self.assertTrue(
            await wait_until(
                lambda: len([c for c in self.server.received if c.HasField("subscribe")]) == 2
            )
        )
        req = self.server.last_subscribe()
        self.assertTrue(req.recover)
        self.assertEqual(req.epoch, "E1")
        self.assertEqual(req.offset, 1)

    async def test_server_sub_epoch_of_publication_handled_across_reconnect(self):
        self.server.connect_result.subs["news"].CopyFrom(
            protocol.SubscribeResult(recoverable=True, epoch="-", offset=0)
        )
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def on_publication(_ctx):
            entered.set()
            await gate.wait()  # still running when the connection is lost

        self.client.events.on_publication = on_publication
        await self.client.connect()
        await self.client.ready()
        await self.server.send_json(_pub_push("news", 1, "E1"))
        await asyncio.wait_for(entered.wait(), timeout=3)

        def recovery_requests():
            return [
                cmd.connect.subs["news"]
                for cmd in self.server.received
                if cmd.HasField("connect") and "news" in cmd.connect.subs
            ]

        await self.server.close_connection()
        self.assertTrue(await wait_until(recovery_requests))
        req = recovery_requests()[0]
        self.assertEqual(req.epoch, "E1")
        self.assertEqual(req.offset, 1)
        gate.set()


if __name__ == "__main__":
    unittest.main()

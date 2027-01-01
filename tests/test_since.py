import unittest

import centrifuge.protocol.client_pb2 as protocol
from centrifuge import Client, StreamPosition
from centrifuge.client import SubscriptionState
from tests.fake_server import FakeCentrifugoServer
from tests.test_position import subscribe_commands, wait_until

# The since option: the first subscribe recovers from the app's position. What a
# real server answers to it is tested in test_client.py.


class TestSince(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeCentrifugoServer()
        self.result = protocol.SubscribeResult(recoverable=True, epoch="e", offset=7)
        self.server.on_subscribe = lambda _ch, _req: self.result
        await self.server.start()
        self.client = Client(self.server.url, use_protobuf=True, min_reconnect_delay=0.05)

    async def asyncTearDown(self):
        await self.client.disconnect()
        await self.server.stop()

    async def _subscribe(self, **options):
        sub = self.client.new_subscription("ch", **options)
        await self.client.connect()
        await sub.subscribe()
        return sub

    async def _request(self, sub, number):
        """The subscribe request of that number, once it is answered."""
        self.assertTrue(
            await wait_until(
                lambda: (
                    len(subscribe_commands(self.server)) == number
                    and sub.state == SubscriptionState.SUBSCRIBED
                )
            )
        )
        request = subscribe_commands(self.server)[number - 1]
        return request.recover, request.offset, request.epoch

    async def test_only_for_the_first_subscribe(self):
        since = StreamPosition(offset=3, epoch="e")
        sub = await self._subscribe(since=since)
        self.assertEqual(await self._request(sub, 1), (True, 3, "e"))
        await self.server.close_connection()
        self.assertEqual(await self._request(sub, 2), (True, 7, "e"))
        await sub.unsubscribe()
        await sub.subscribe()
        self.assertEqual(await self._request(sub, 3), (True, 7, "e"))
        self.assertEqual(since, StreamPosition(offset=3, epoch="e"))

    async def test_zero_position_asks_to_recover(self):
        sub = await self._subscribe(since=StreamPosition(offset=0, epoch=""))
        self.assertEqual(await self._request(sub, 1), (True, 0, ""))

    async def test_channel_without_recovery_is_not_asked_again(self):
        self.result = protocol.SubscribeResult()
        sub = await self._subscribe(since=StreamPosition(offset=3, epoch="e"))
        self.assertEqual(await self._request(sub, 1), (True, 3, "e"))
        await self.server.close_connection()
        self.assertEqual(await self._request(sub, 2), (False, 0, ""))

    async def test_goes_before_get_state(self):
        calls = []

        async def get_state(channel):
            calls.append(channel)
            return StreamPosition(offset=9, epoch="e")

        sub = await self._subscribe(since=StreamPosition(offset=3, epoch="e"), get_state=get_state)
        self.assertEqual(await self._request(sub, 1), (True, 3, "e"))
        self.assertEqual(calls, [])

    async def test_unrecoverable_calls_get_state(self):
        def reply(cmd):
            if not cmd.HasField("subscribe") or cmd.subscribe.epoch == "now":
                return None
            error = protocol.Error(code=112, message="unrecoverable position")
            return protocol.Reply(id=cmd.id, error=error)

        async def get_state(_channel):
            return StreamPosition(offset=9, epoch="now")

        self.server.on_command = reply
        sub = await self._subscribe(
            since=StreamPosition(offset=3, epoch="gone"),
            get_state=get_state,
            min_resubscribe_delay=0.01,
        )
        self.assertEqual(await self._request(sub, 2), (True, 9, "now"))
        first = subscribe_commands(self.server)[0]
        self.assertEqual((first.recover, first.offset, first.epoch), (True, 3, "gone"))
        self.assertTrue(first.flag & 2, "without the flag the server doesn't refuse")

    async def test_get_state_is_not_repeated_in_channel_without_recovery(self):
        # The flag that since clears there also says that the state was loaded.
        self.result = protocol.SubscribeResult()
        calls = []

        async def get_state(channel):
            calls.append(channel)
            return StreamPosition(offset=0, epoch="")

        sub = await self._subscribe(get_state=get_state)
        await self._request(sub, 1)
        await self.server.close_connection()
        await self._request(sub, 2)
        self.assertEqual(calls, ["ch"])

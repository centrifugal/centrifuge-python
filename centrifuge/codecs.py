import json
from typing import Union, Iterable, AsyncIterable, TYPE_CHECKING

from google.protobuf.json_format import MessageToDict, ParseDict
from websockets.typing import Data

import centrifuge.protocol.client_pb2 as protocol
from centrifuge.fossil import apply_delta

if TYPE_CHECKING:
    from centrifuge import Publication


def _message_fields(descriptor):
    return [field.name for field in descriptor.fields if field.message_type is not None]


# noinspection PyUnresolvedReferences
_REPLY_MESSAGES = _message_fields(protocol.Reply.DESCRIPTOR)
# noinspection PyUnresolvedReferences
_PUSH_MESSAGES = _message_fields(protocol.Push.DESCRIPTOR)


def _check_objects(value, fields):
    if not isinstance(value, dict):
        raise ValueError("a message must be an object")
    for field in fields:
        if value.get(field) is not None and not isinstance(value[field], dict):
            raise ValueError(f"{field} must be an object")


class _JsonCodec:
    """_JsonCodec is a default codec for Centrifuge library. It encodes commands using JSON."""

    @staticmethod
    def encode_commands(commands):
        return "\n".join(json.dumps(command) for command in commands)

    @staticmethod
    def decode_replies(data: bytes):
        """Yields replies one by one: those before data that can't be decoded count."""
        for line in data.strip().split(b"\n"):
            reply = json.loads(line.decode())
            _check_objects(reply, _REPLY_MESSAGES)
            if not isinstance(reply.get("id", 0), int):
                raise ValueError("id must be a number")
            if reply.get("push"):
                _check_objects(reply["push"], _PUSH_MESSAGES)
            yield reply

    @staticmethod
    def apply_delta_if_needed(prev_data: bytes, pub: "Publication"):
        if pub.delta:
            prev_data = apply_delta(prev_data, pub.data.encode("utf-8"))
            new_data = json.loads(prev_data)
        else:
            prev_data = pub.data.encode("utf-8")
            new_data = json.loads(pub.data)
        return new_data, prev_data


def _varint_encode(number):
    """Encode an integer as a varint."""
    buffer = []
    while True:
        towrite = number & 0x7F
        number >>= 7
        if number:
            buffer.append(towrite | 0x80)
        else:
            buffer.append(towrite)
            break
    return bytes(buffer)


def _varint_decode(buffer: bytes, position: int):
    """Decode a varint from buffer starting at position."""
    result = 0
    shift = 0
    while True:
        byte = buffer[position]
        position += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    return result, position


class _ProtobufCodec:
    """_ProtobufCodec encodes commands using Protobuf protocol."""

    @staticmethod
    def encode_commands(commands: Union[Data, Iterable[Data], AsyncIterable[Data]]):
        serialized_commands = []
        for command in commands:
            # noinspection PyUnresolvedReferences
            serialized = ParseDict(command, protocol.Command()).SerializeToString()
            serialized_commands.append(_varint_encode(len(serialized)) + serialized)
        return b"".join(serialized_commands)

    @staticmethod
    def decode_replies(data: bytes):
        """Yields replies one by one: those before data that can't be decoded count."""
        position = 0
        while position < len(data):
            message_length, position = _varint_decode(data, position)
            message_end = position + message_length
            if message_end > len(data):
                raise ValueError("the message is cut off")
            message_bytes = data[position:message_end]
            position = message_end
            # noinspection PyUnresolvedReferences
            reply = protocol.Reply()
            reply.ParseFromString(message_bytes)
            yield MessageToDict(reply, preserving_proto_field_name=True)

    @staticmethod
    def apply_delta_if_needed(prev_data: bytes, pub: "Publication"):
        if pub.delta:
            prev_data = apply_delta(prev_data, pub.data)
            new_data = prev_data
        else:
            prev_data = pub.data
            new_data = pub.data
        return new_data, prev_data

"""Minimal protobuf wire codec driven by the exact schema extracted from the web UI.

Only the proto3 subset used by ``driver.DriverGrpc`` is implemented: varints,
length-delimited strings/bytes/messages and fixed32 floats.  Unknown fields are
skipped so newer clients can talk to this bridge without breaking it.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

_SCHEMA_PATH = Path(__file__).with_name("schema.json")
with _SCHEMA_PATH.open("r", encoding="utf-8") as _fh:
    _raw_schema = json.load(_fh)

def _normalise_name(name: str) -> str:
    # The extracted schema contains getter-style names for a few fields
    # (IsOnline, CpuTemperater, ...).  Their actual proto/JSON names are the
    # lower-camel forms emitted by generated toObject().
    return name[:1].lower() + name[1:]


MESSAGES: dict[str, list[dict[str, Any]]] = {}
for _message in _raw_schema["messages"]:
    _fields = []
    for _field in _message["fields"]:
        _copy = dict(_field)
        _copy["name"] = _normalise_name(_copy["name"])
        _fields.append(_copy)
    MESSAGES[_message["msg"]] = _fields
MESSAGE_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    name: {field["name"]: field for field in fields}
    for name, fields in MESSAGES.items()
}
ENUMS: dict[str, list[list[Any]]] = _raw_schema.get("enums", {})

INT32_TYPES = {"int32", "sint32", "sfixed32"}
UINT32_TYPES = {"uint32", "fixed32"}
UINT64_TYPES = {"uint64", "fixed64"}
INT64_TYPES = {"int64", "sint64", "sfixed64"}
VARINT_TYPES = INT32_TYPES | UINT32_TYPES | UINT64_TYPES | INT64_TYPES | {"bool", "enum"}


class ProtoError(ValueError):
    """Raised when a protobuf payload cannot be encoded or decoded."""


def _is_message(type_name: str) -> bool:
    return type_name in MESSAGES


def _wire_type(type_name: str) -> int:
    if _is_message(type_name) or type_name in {"string", "bytes"}:
        return 2
    if type_name == "float":
        return 5
    if type_name == "double":
        return 1
    if type_name in VARINT_TYPES:
        return 0
    raise ProtoError(f"unsupported field type: {type_name}")


def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for count in range(10):
        if pos >= len(data):
            raise ProtoError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            if shift == 63 and byte > 1:
                raise ProtoError("varint overflow")
            return result, pos
        shift += 7
    raise ProtoError("varint too long")


def _is_default(type_name: str, value: Any) -> bool:
    if _is_message(type_name):
        return False
    if type_name == "bool":
        return not bool(value)
    if type_name in VARINT_TYPES:
        return value == 0
    if type_name in {"float", "double"}:
        return value == 0.0
    if type_name == "string":
        return value == ""
    if type_name == "bytes":
        return len(value) == 0
    return False


def _encode_scalar(type_name: str, value: Any) -> bytes:
    if _is_message(type_name):
        return encode(type_name, value)
    if type_name == "string":
        return str(value).encode("utf-8")
    if type_name == "bytes":
        if isinstance(value, str):
            return value.encode("latin-1")
        return bytes(value)
    if type_name == "float":
        return struct.pack("<f", float(value))
    if type_name == "double":
        return struct.pack("<d", float(value))
    if type_name == "bool":
        return encode_varint(1 if value else 0)
    if type_name in UINT32_TYPES:
        return encode_varint(int(value) & 0xFFFFFFFF)
    if type_name in UINT64_TYPES:
        return encode_varint(int(value) & 0xFFFFFFFFFFFFFFFF)
    if type_name in VARINT_TYPES:
        return encode_varint(int(value))
    raise ProtoError(f"unsupported field type: {type_name}")


def encode(message_name: str, obj: dict[str, Any]) -> bytes:
    """Encode a message dictionary.  Proto3 default scalars are omitted."""

    if message_name not in MESSAGE_FIELDS:
        raise ProtoError(f"unknown message: {message_name}")
    if obj is None:
        obj = {}
    if not isinstance(obj, dict):
        raise ProtoError(f"message {message_name} must be a dict")
    out = bytearray()
    for field in sorted(MESSAGES[message_name], key=lambda f: f["num"]):
        name = field["name"]
        if name not in obj or obj[name] is None:
            continue
        values = obj[name] if field.get("repeated") else [obj[name]]
        if not field.get("repeated") and not isinstance(values, list):
            values = [values]
        if field.get("repeated") and not isinstance(values, (list, tuple)):
            raise ProtoError(f"repeated field {message_name}.{name} must be a list")
        repeated = bool(field.get("repeated"))
        for value in values:
            if value is None:
                continue
            type_name = field["type"]
            # Proto3 omits default-valued singular scalars, but repeated fields
            # preserve every occurrence, including zero/empty elements.
            if not repeated and _is_default(type_name, value):
                continue
            wire_type = _wire_type(type_name)
            encoded = _encode_scalar(type_name, value)
            out.extend(encode_varint((field["num"] << 3) | wire_type))
            if wire_type == 2:
                out.extend(encode_varint(len(encoded)))
                out.extend(encoded)
            else:
                out.extend(encoded)
    return bytes(out)


def _skip_field(data: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _read_varint(data, pos)
        return pos
    if wire_type == 1:
        if pos + 8 > len(data):
            raise ProtoError("truncated fixed64 field")
        return pos + 8
    if wire_type == 2:
        length, pos = _read_varint(data, pos)
        if pos + length > len(data):
            raise ProtoError("truncated length-delimited field")
        return pos + length
    if wire_type == 5:
        if pos + 4 > len(data):
            raise ProtoError("truncated fixed32 field")
        return pos + 4
    raise ProtoError(f"unsupported wire type: {wire_type}")


def _convert_int(type_name: str, value: int) -> int:
    if type_name in INT32_TYPES:
        value &= 0xFFFFFFFF
        if value >= 0x80000000:
            value -= 0x100000000
        return value
    if type_name in UINT32_TYPES:
        return value & 0xFFFFFFFF
    if type_name in UINT64_TYPES:
        return value & 0xFFFFFFFFFFFFFFFF
    if type_name in INT64_TYPES:
        value &= 0xFFFFFFFFFFFFFFFF
        if value >= 0x8000000000000000:
            value -= 0x10000000000000000
        return value
    if type_name == "bool":
        return bool(value)
    return value


def decode(message_name: str, data: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Decode a protobuf message into a plain dictionary."""

    if message_name not in MESSAGE_FIELDS:
        raise ProtoError(f"unknown message: {message_name}")
    data = bytes(data)
    fields = MESSAGE_FIELDS[message_name]
    by_number = {field["num"]: field for field in fields.values()}
    result: dict[str, Any] = {}
    pos = 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        if tag == 0:
            raise ProtoError("invalid field tag 0")
        number = tag >> 3
        wire_type = tag & 0x07
        field = by_number.get(number)
        if field is None:
            pos = _skip_field(data, pos, wire_type)
            continue
        type_name = field["type"]
        expected_wire = _wire_type(type_name)
        if wire_type != expected_wire:
            raise ProtoError(
                f"wire type mismatch for {message_name}.{field['name']}: "
                f"got {wire_type}, expected {expected_wire}"
            )
        if wire_type == 0:
            raw, pos = _read_varint(data, pos)
            value = _convert_int(type_name, raw)
        elif wire_type == 1:
            if pos + 8 > len(data):
                raise ProtoError("truncated fixed64 field")
            value = struct.unpack_from("<d", data, pos)[0]
            pos += 8
        elif wire_type == 5:
            if pos + 4 > len(data):
                raise ProtoError("truncated fixed32 field")
            value = struct.unpack_from("<f", data, pos)[0]
            pos += 4
        else:
            length, pos = _read_varint(data, pos)
            end = pos + length
            if end > len(data):
                raise ProtoError("truncated length-delimited field")
            raw = data[pos:end]
            pos = end
            if _is_message(type_name):
                value = decode(type_name, raw)
            elif type_name == "string":
                try:
                    value = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ProtoError("invalid UTF-8 string") from exc
            else:
                value = raw
        name = field["name"]
        if field.get("repeated"):
            result.setdefault(name, []).append(value)
        elif name in result:
            # Last one wins for non-repeated fields (protobuf semantics), except
            # oneofs where only one field can be present anyway.
            result[name] = value
        else:
            result[name] = value
    return result


def message_name_for_field(message_name: str, field_name: str) -> str | None:
    field = MESSAGE_FIELDS.get(message_name, {}).get(field_name)
    if field and _is_message(field["type"]):
        return field["type"]
    return None

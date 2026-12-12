"""Bounded protobuf wire-format helpers (Antigravity stores steps as protobuf blobs).

Only the subset the Antigravity session format uses: varints, length-delimited
values, and fixed 32/64-bit words. Parsing is bounded so a corrupt or hostile
blob cannot exhaust memory.
"""

MAX_BLOB_BYTES = 64 * 1024 * 1024
MAX_FIELDS = 200_000


class ProtobufError(ValueError):
    """Raised when a blob is not valid protobuf wire data."""


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    value = 0
    while True:
        if pos >= len(buf):
            raise ProtobufError("truncated varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise ProtobufError("varint too long")


def parse_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    """Return (field_number, wire_type, value) with bytes for wire types 1/2/5."""
    if len(buf) > MAX_BLOB_BYTES:
        raise ProtobufError(f"blob too large: {len(buf)} bytes")
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    while pos < len(buf):
        if len(fields) > MAX_FIELDS:
            raise ProtobufError("too many fields")
        key, pos = read_varint(buf, pos)
        field, wire = key >> 3, key & 0x7
        if field == 0:
            raise ProtobufError("field number 0")
        if wire == 0:
            value, pos = read_varint(buf, pos)
        elif wire == 1:
            value = bytes(buf[pos:pos + 8])
            pos += 8
        elif wire == 2:
            length, pos = read_varint(buf, pos)
            if length < 0 or pos + length > len(buf):
                raise ProtobufError("truncated length-delimited value")
            value = bytes(buf[pos:pos + length])
            pos += length
        elif wire == 5:
            value = bytes(buf[pos:pos + 4])
            pos += 4
        else:
            raise ProtobufError(f"unsupported wire type {wire}")
        fields.append((field, wire, value))
    return fields


def parse_message(buf: bytes) -> dict[int, list[int | bytes]]:
    """Group fields by number, preserving order (protobuf allows repeats)."""
    grouped: dict[int, list[int | bytes]] = {}
    for field, _wire, value in parse_fields(buf):
        grouped.setdefault(field, []).append(value)
    return grouped


def first_bytes(message: dict[int, list[int | bytes]], field: int) -> bytes | None:
    for value in message.get(field, []):
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
    return None


def all_bytes(message: dict[int, list[int | bytes]], field: int) -> list[bytes]:
    return [bytes(v) for v in message.get(field, []) if isinstance(v, (bytes, bytearray))]


def first_int(message: dict[int, list[int | bytes]], field: int) -> int | None:
    for value in message.get(field, []):
        if isinstance(value, int):
            return value
    return None


def text_or_none(message: dict[int, list[int | bytes]], field: int) -> str | None:
    raw = first_bytes(message, field)
    if raw is None:
        return None
    return raw.decode("utf-8", "replace")


def safe_parse(buf: bytes) -> dict[int, list[int | bytes]]:
    try:
        return parse_message(buf)
    except ProtobufError:
        return {}


def encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def encode_varint_field(field: int, value: int) -> bytes:
    return encode_varint(field << 3) + encode_varint(value)


def encode_bytes_field(field: int, value: bytes) -> bytes:
    return encode_varint((field << 3) | 2) + encode_varint(len(value)) + value


def encode_text_field(field: int, value: str) -> bytes:
    return encode_bytes_field(field, value.encode("utf-8"))

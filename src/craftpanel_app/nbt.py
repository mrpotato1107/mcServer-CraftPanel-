"""Minimal reader for Minecraft NBT files (level.dat), used to read the world's game rules."""
from __future__ import annotations

import gzip
import struct
from pathlib import Path

_END, _BYTE, _SHORT, _INT, _LONG, _FLOAT, _DOUBLE = 0, 1, 2, 3, 4, 5, 6
_BYTE_ARRAY, _STRING, _LIST, _COMPOUND, _INT_ARRAY, _LONG_ARRAY = 7, 8, 9, 10, 11, 12

_FIXED = {_BYTE: ">b", _SHORT: ">h", _INT: ">i", _LONG: ">q", _FLOAT: ">f", _DOUBLE: ">d"}


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        if self.pos + count > len(self.data):
            raise ValueError("level.dat is truncated")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def unpack(self, tag: int):
        fmt = _FIXED[tag]
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def string(self) -> str:
        length = struct.unpack(">H", self.take(2))[0]
        return self.take(length).decode("utf-8", errors="replace")

    def payload(self, tag: int):
        if tag in _FIXED:
            return self.unpack(tag)
        if tag == _STRING:
            return self.string()
        if tag == _BYTE_ARRAY:
            return self.take(struct.unpack(">i", self.take(4))[0])
        if tag == _LIST:
            item_tag = self.take(1)[0]
            count = struct.unpack(">i", self.take(4))[0]
            return [self.payload(item_tag) for _ in range(count)]
        if tag == _COMPOUND:
            result = {}
            while True:
                child = self.take(1)[0]
                if child == _END:
                    return result
                name = self.string()
                result[name] = self.payload(child)
        if tag == _INT_ARRAY:
            count = struct.unpack(">i", self.take(4))[0]
            return [self.unpack(_INT) for _ in range(count)]
        if tag == _LONG_ARRAY:
            count = struct.unpack(">i", self.take(4))[0]
            return [self.unpack(_LONG) for _ in range(count)]
        raise ValueError(f"unknown NBT tag {tag}")


def read_root(path: Path) -> dict:
    """Return the root compound of a (gzip-compressed) NBT file."""
    raw = Path(path).read_bytes()
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass  # level.dat is always gzip-compressed, but be tolerant
    reader = _Reader(raw)
    if reader.take(1)[0] != _COMPOUND:
        raise ValueError("not an NBT compound")
    reader.string()
    return reader.payload(_COMPOUND)


def game_rules_from_level(path: Path) -> dict[str, str]:
    """The world's gamerules as {name: value-text}, e.g. {'keepInventory': 'false'}."""
    root = read_root(path)
    data = root.get("Data") or {}
    rules = data.get("GameRules") or {}
    return {str(name): str(value) for name, value in rules.items()}

from __future__ import annotations


def bdecode(data: bytes, index: int = 0) -> tuple[object, int]:
    if index >= len(data):
        raise ValueError("bencode 意外结束")
    token = data[index : index + 1]
    if token == b"i":
        end = data.index(b"e", index)
        return int(data[index + 1 : end]), end + 1
    if token == b"l":
        index += 1
        items: list[object] = []
        while data[index : index + 1] != b"e":
            value, index = bdecode(data, index)
            items.append(value)
        return items, index + 1
    if token == b"d":
        index += 1
        mapping: dict[bytes, object] = {}
        while data[index : index + 1] != b"e":
            key, index = bdecode(data, index)
            if not isinstance(key, bytes):
                raise ValueError("bencode 字典键必须是字符串")
            value, index = bdecode(data, index)
            mapping[key] = value
        return mapping, index + 1
    if token.isdigit():
        colon = data.index(b":", index)
        length = int(data[index:colon])
        start = colon + 1
        end = start + length
        if end > len(data):
            raise ValueError("bencode 字符串长度超出文件")
        return data[start:end], end
    raise ValueError("无法解析 bencode")


def bencode(value: object) -> bytes:
    if isinstance(value, bool):
        raise TypeError("bencode 不支持布尔值")
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode("ascii") + b":" + value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return str(len(raw)).encode("ascii") + b":" + raw
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        items: list[tuple[bytes, object]] = []
        for key, item in value.items():
            raw_key = key if isinstance(key, bytes) else str(key).encode("utf-8")
            items.append((raw_key, item))
        items.sort(key=lambda pair: pair[0])
        body = b"".join(bencode(key) + bencode(item) for key, item in items)
        return b"d" + body + b"e"
    raise TypeError(f"无法 bencode：{type(value).__name__}")

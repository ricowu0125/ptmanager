from __future__ import annotations

import hashlib

from ptmanager.bencode import bdecode
from ptmanager.models import FileNode, ParsedTorrent

_MAX_TORRENT_BYTES = 20 * 1024 * 1024


def parse_torrent(data: bytes) -> ParsedTorrent:
    if len(data) > _MAX_TORRENT_BYTES:
        raise ValueError("种子文件过大")
    if not data.startswith(b"d"):
        raise ValueError("不是种子文件")
    info_raw = _info_bytes(data)
    decoded, end = bdecode(data, 0)
    if end != len(data) or not isinstance(decoded, dict):
        raise ValueError("种子文件格式不正确")
    info = decoded.get(b"info")
    if not isinstance(info, dict):
        raise ValueError("种子缺少 info 字典")
    name = _text(info.get(b"name"))
    if not name:
        raise ValueError("种子缺少名称")
    files = _files(info, name)
    if not files:
        raise ValueError("种子里没有可用文件")
    return ParsedTorrent(
        infohash=hashlib.sha1(info_raw).hexdigest(),
        name=name,
        files=tuple(files),
        trackers=tuple(_trackers(decoded)),
    )


def _info_bytes(data: bytes) -> bytes:
    # infohash 必须用种子里原始的 info 字典字节，不能重新编码，否则键顺序一变哈希就变了。
    index = 1
    found: bytes | None = None
    while index < len(data) and data[index : index + 1] != b"e":
        key, index = bdecode(data, index)
        start = index
        _, index = bdecode(data, index)
        if key == b"info":
            found = data[start:index]
    if found is None:
        raise ValueError("种子缺少 info 字典")
    return found


def _files(info: dict[bytes, object], name: str) -> list[FileNode]:
    raw_files = info.get(b"files")
    if isinstance(raw_files, list):
        nodes: list[FileNode] = []
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            if item.get(b"attr") == b"p":
                continue
            path = item.get(b"path")
            length = item.get(b"length")
            if not isinstance(path, list) or not isinstance(length, int):
                continue
            parts = tuple(_text(piece) for piece in path)
            if _is_padding(parts):
                continue
            nodes.append(FileNode((name, *parts), length))
        return nodes
    length = info.get(b"length")
    if isinstance(length, int):
        return [FileNode((name,), length)]
    return []


def _is_padding(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    name = parts[-1]
    return "padding_file" in name or name.startswith("_____padding")


def _trackers(decoded: dict[bytes, object]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: object) -> None:
        text = _text(raw).strip()
        if text and text not in seen:
            seen.add(text)
            found.append(text)

    add(decoded.get(b"announce"))
    announce_list = decoded.get(b"announce-list")
    if isinstance(announce_list, list):
        for tier in announce_list:
            if isinstance(tier, list):
                for item in tier:
                    add(item)
            else:
                add(tier)
    return found


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, bytes):
        return ""
    for encoding in ("utf-8", "gb18030"):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            continue
    return value.decode("utf-8", errors="replace")

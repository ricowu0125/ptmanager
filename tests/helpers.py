from __future__ import annotations

from pathlib import Path

from ptmanager.bencode import bencode
from ptmanager.torrent import parse_torrent


def make_torrent(
    name: str,
    files: list[tuple[tuple[str, ...], int]],
    source: bytes = b"a",
    announce: bytes = b"http://tracker.example/announce",
) -> bytes:
    info = {
        b"name": name.encode("utf-8"),
        b"piece length": 16384,
        b"pieces": b"\x11" * 20,
        b"source": source,
        b"files": [
            {b"length": size, b"path": [part.encode("utf-8") for part in parts]}
            for parts, size in files
        ],
    }
    return bencode({b"announce": announce, b"info": info})


def write_file(root: Path, rel: str, size: int) -> Path:
    path = root.joinpath(*rel.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


class FakeQB:
    def __init__(self):
        self.torrents_data: list[dict] = []
        self.files_data: dict[str, list[dict]] = {}
        self.added: list[dict] = []
        self.added_urls: list[dict] = []
        self.rechecked: list[str] = []
        self.started: list[str] = []
        self.deleted: list[str] = []
        self.tagged: list[tuple[str, list[str]]] = []

    def torrents(self, torrent_filter: str | None = None) -> list[dict]:
        if torrent_filter == "completed":
            return [item for item in self.torrents_data if float(item.get("progress") or 0) >= 1]
        return list(self.torrents_data)

    def files(self, infohash: str) -> list[dict]:
        return self.files_data[infohash]

    def torrent(self, infohash: str) -> dict | None:
        for item in self.torrents_data:
            if str(item["hash"]).lower() == infohash.lower():
                return item
        return None

    def add_torrent(
        self,
        data: bytes,
        *,
        save_path: str,
        category: str,
        tags: list[str],
        stopped: bool,
        content_layout: str = "Original",
        filename: str = "reseed.torrent",
    ) -> None:
        parsed = parse_torrent(data)
        self.added.append(
            {
                "hash": parsed.infohash,
                "save_path": save_path,
                "category": category,
                "tags": tags,
                "stopped": stopped,
                "content_layout": content_layout,
                "filename": filename,
            }
        )
        self.torrents_data.append(
            {
                "hash": parsed.infohash,
                "name": parsed.name,
                "progress": 0,
                "state": "checkingDL",
                "save_path": save_path,
                "category": category,
                "tags": ",".join(tags),
                "size": parsed.total_bytes,
            }
        )

    def add_url(
        self,
        url: str,
        *,
        save_path: str,
        category: str,
        tags: list[str],
        stopped: bool,
        content_layout: str = "Original",
    ) -> None:
        from ptmanager.search import _parse_magnet

        infohash, dn = _parse_magnet(url)
        self.added_urls.append(
            {
                "url": url,
                "hash": infohash,
                "save_path": save_path,
                "category": category,
                "tags": tags,
                "stopped": stopped,
                "content_layout": content_layout,
            }
        )
        if infohash:
            self.torrents_data.append(
                {
                    "hash": infohash,
                    "name": dn or infohash[:12],
                    "progress": 0,
                    "state": "metaDL",
                    "save_path": save_path,
                    "category": category,
                    "tags": ",".join(tags),
                    "size": 0,
                }
            )

    def recheck(self, infohash: str) -> None:
        self.rechecked.append(infohash)

    def start(self, infohash: str) -> None:
        self.started.append(infohash)
        item = self.torrent(infohash)
        if item:
            item["state"] = "uploading"
            item["progress"] = 1

    def add_tags(self, infohash: str, tags: list[str]) -> None:
        self.tagged.append((infohash, list(tags)))
        item = self.torrent(infohash)
        if not item:
            return
        current = [part for part in str(item.get("tags") or "").split(",") if part]
        for tag in tags:
            if tag not in current:
                current.append(tag)
        item["tags"] = ",".join(current)

    def remove_tags(self, infohash: str, tags: list[str]) -> None:
        item = self.torrent(infohash)
        if not item:
            return
        current = [part for part in str(item.get("tags") or "").split(",") if part and part not in tags]
        item["tags"] = ",".join(current)

    def delete(self, infohash: str) -> None:
        self.deleted.append(infohash)
        self.torrents_data = [item for item in self.torrents_data if item["hash"] != infohash]


def add_completed(fake: FakeQB, infohash: str, name: str, category: str, save_path: Path, files: list[tuple[str, int]]) -> None:
    fake.torrents_data.append(
        {
            "hash": infohash,
            "name": name,
            "progress": 1,
            "state": "uploading",
            "save_path": str(save_path),
            "category": category,
            "tags": "",
            "size": sum(size for _, size in files),
        }
    )
    fake.files_data[infohash] = [
        {"name": rel, "size": size, "progress": 1} for rel, size in files
    ]

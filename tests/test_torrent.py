import hashlib

from ptmanager.bencode import bencode
from ptmanager.torrent import parse_torrent

from helpers import make_torrent


def test_infohash_uses_raw_info_bytes_even_when_info_is_not_sorted_at_top_level():
    info = bencode(
        {
            b"length": 3,
            b"name": b"a",
            b"piece length": 16,
            b"pieces": b"\x00" * 20,
        }
    )
    manual = b"d4:info" + info + b"8:announce11:udp://t.com" + b"e"
    parsed = parse_torrent(manual)
    assert parsed.infohash == hashlib.sha1(info).hexdigest()
    assert parsed.files[0].parts == ("a",)
    assert parsed.files[0].size == 3


def test_padding_files_are_ignored_and_source_changes_the_hash():
    left = make_torrent("Movie", [(("a.mkv",), 5)], source=b"one")
    right = make_torrent("Movie", [(("a.mkv",), 5)], source=b"two")
    assert parse_torrent(left).infohash != parse_torrent(right).infohash

    info = {
        b"name": b"Movie",
        b"piece length": 16,
        b"pieces": b"\x00" * 20,
        b"files": [
            {b"length": 5, b"path": [b"a.mkv"]},
            {b"length": 8, b"path": [b"_____padding_file_0"], b"attr": b"p"},
        ],
    }
    parsed = parse_torrent(bencode({b"info": info}))
    assert [node.parts for node in parsed.files] == [("Movie", "a.mkv")]


def test_gbk_name_decodes():
    info = {
        b"name": "电影".encode("gbk"),
        b"piece length": 16,
        b"pieces": b"\x00" * 20,
        b"length": 1,
    }
    parsed = parse_torrent(bencode({b"info": info}))
    assert parsed.name == "电影"

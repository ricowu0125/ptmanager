import httpx

from ptmanager.tmdb import TmdbClient, TmdbError


def _client(handler, key="secret"):
    return TmdbClient("" if key is None else key, transport=httpx.MockTransport(handler))


def test_chinese_title_is_preferred():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/movie"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "盗梦空间",
                            "original_title": "Inception",
                            "release_date": "2010-07-16",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"results": []})

    identity = _client(handler).identify("Inception.2010.1080p.BluRay", ["Inception.mkv"])
    assert identity.kind == "movie"
    assert identity.title == "盗梦空间"
    assert identity.year == 2010
    assert identity.fallback is False


def test_missing_chinese_title_falls_back_and_empty_key_does_not_call():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"results": [{"title": "Inception", "original_title": "Inception", "release_date": "2010-07-16"}]},
        )

    identity = _client(handler).identify("Inception.2010.mkv", ["Inception.mkv"])
    assert identity.title == "Inception"
    assert identity.fallback is True

    def explode(request: httpx.Request) -> httpx.Response:
        raise AssertionError("不应该请求 TMDB")

    try:
        _client(explode, key=None).identify("Inception", ["a.mkv"])
    except TmdbError as exc:
        assert "API Key" in str(exc)
    else:
        raise AssertionError("应该拒绝空 Key")

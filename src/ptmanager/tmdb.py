from __future__ import annotations

from dataclasses import dataclass

import httpx

from ptmanager.naming import has_cjk, looks_like_tv, search_queries


class TmdbError(RuntimeError):
    pass


@dataclass(frozen=True)
class Identity:
    kind: str
    title: str
    year: int | None
    fallback: bool


class TmdbClient:
    def __init__(
        self,
        api_key: str,
        *,
        language: str = "zh-CN",
        proxy: str = "",
        timeout: float = 20,
        transport: httpx.BaseTransport | None = None,
    ):
        self.api_key = api_key
        self.language = language
        self._client = httpx.Client(
            base_url="https://api.themoviedb.org/3",
            timeout=timeout,
            proxy=proxy or None,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def identify(self, release_name: str, file_names: list[str]) -> Identity:
        if not self.api_key:
            raise TmdbError("还没有 TMDB API Key。用 /set tmdb_key 填写")
        queries, year = search_queries(release_name)
        if not queries:
            raise TmdbError("无法从任务名提取片名")
        prefer_tv = looks_like_tv(file_names, release_name)
        order = ("tv", "movie") if prefer_tv else ("movie", "tv")
        best: tuple[int, Identity] | None = None
        for query in queries:
            for kind in order:
                for item in self._search(kind, query, year):
                    score, identity = _score(item, kind, year, prefer_tv, self.language)
                    if best is None or score > best[0]:
                        best = (score, identity)
            if best is not None and best[0] >= 50:
                break
        if best is None or best[0] < 50:
            raise TmdbError(f"TMDB 没有可靠结果：{queries[0]}")
        return best[1]

    def _search(self, kind: str, query: str, year: int | None) -> list[dict]:
        params: dict[str, str] = {
            "api_key": self.api_key,
            "query": query,
            "language": self.language,
            "include_adult": "false",
        }
        if year and kind == "movie":
            params["year"] = str(year)
        if year and kind == "tv":
            params["first_air_date_year"] = str(year)
        try:
            response = self._client.get(f"/search/{kind}", params=params)
        except httpx.HTTPError as exc:
            raise TmdbError(f"无法连接 TMDB：{exc}") from exc
        if response.status_code in {401, 403}:
            raise TmdbError("TMDB API Key 无效")
        if response.status_code >= 400:
            raise TmdbError(f"TMDB 搜索失败：HTTP {response.status_code}")
        data = response.json()
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise TmdbError("TMDB 返回无法识别")
        if results or not year:
            return [item for item in results if isinstance(item, dict)]
        return self._search(kind, query, None)


def _score(
    item: dict,
    kind: str,
    year: int | None,
    prefer_tv: bool,
    language: str,
) -> tuple[int, Identity]:
    title_key = "title" if kind == "movie" else "name"
    original_key = "original_title" if kind == "movie" else "original_name"
    title = str(item.get(title_key) or "").strip()
    original = str(item.get(original_key) or "").strip()
    item_year = _year(item, kind)
    score = 60
    if year and item_year == year:
        score += 50
    elif year and item_year and item_year != year:
        score -= 40
    if prefer_tv and kind == "tv":
        score += 20
    if not prefer_tv and kind == "movie":
        score += 10
    fallback = False
    if language.startswith("zh") and has_cjk(title):
        chosen = title
    elif language.startswith("zh") and has_cjk(original):
        chosen = original
    else:
        chosen = title or original
        fallback = language.startswith("zh")
    if not chosen:
        score = 0
        chosen = "未命名"
        fallback = True
    return score, Identity(kind=kind, title=chosen, year=item_year or year, fallback=fallback)


def _year(item: dict, kind: str) -> int | None:
    raw = item.get("release_date") if kind == "movie" else item.get("first_air_date")
    text = str(raw or "")
    if len(text) >= 4 and text[:4].isdigit():
        return int(text[:4])
    return None

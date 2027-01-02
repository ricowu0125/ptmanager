from __future__ import annotations

from contextlib import contextmanager
import json
from typing import Iterator

import httpx

from ptmanager.config import AppConfig


class QbError(RuntimeError):
    pass


class QbittorrentClient:
    def __init__(self, url: str, username: str, password: str, timeout: float = 20):
        self.base = url.rstrip("/")
        self.username = username
        self.password = password
        self._version: str | None = None
        self._client = httpx.Client(
            base_url=self.base,
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,
            headers={"Referer": self.base + "/", "Origin": self.base},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "QbittorrentClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def version(self) -> str:
        # 先试直连探测：若 qB 已开启本机/内网免登录（直接 200），无需强行提交账号密码
        try:
            probe = self._client.get("/api/v2/app/version")
        except httpx.HTTPError as exc:
            raise QbError(f"无法连接 qBittorrent：{exc}") from exc
        if probe.status_code == 200 and probe.text.strip():
            self._version = probe.text.strip()
            return self._version
        if probe.status_code == 403 and self.username:
            self._login()
            response = self._request("GET", "/api/v2/app/version")
            self._version = response.text.strip()
            return self._version
        if probe.status_code == 403:
            raise QbError("qBittorrent 拒绝访问（403）。请检查用户名密码，或确认 WebUI 主机白名单包含本机地址。")
        raise QbError(
            f"qBittorrent GET /api/v2/app/version 失败：HTTP {probe.status_code} {probe.text[:200]}"
        )

    def preferences(self) -> dict:
        self._ensure()
        response = self._request("GET", "/api/v2/app/preferences")
        data = response.json()
        if not isinstance(data, dict):
            raise QbError("qBittorrent 配置格式无法识别")
        return data

    def set_preferences(self, values: dict[str, object]) -> None:
        self._ensure()
        self._request(
            "POST",
            "/api/v2/app/setPreferences",
            data={"json": json.dumps(values, ensure_ascii=False)},
        )

    def rename_file(self, infohash: str, old_path: str, new_path: str) -> None:
        self._ensure()
        self._request(
            "POST",
            "/api/v2/torrents/renameFile",
            data={"hash": infohash, "oldPath": old_path, "newPath": new_path},
        )

    def set_location(self, infohashes: str | list[str], location: str) -> None:
        self._ensure()
        hashes = "|".join(infohashes) if isinstance(infohashes, list) else infohashes
        self._request(
            "POST",
            "/api/v2/torrents/setLocation",
            data={"hashes": hashes, "location": location},
        )

    def torrents(self, torrent_filter: str | None = None) -> list[dict]:
        self._ensure()
        params = {}
        if torrent_filter:
            params["filter"] = torrent_filter
        response = self._request("GET", "/api/v2/torrents/info", params=params)
        data = response.json()
        if not isinstance(data, list):
            raise QbError("qBittorrent 任务列表格式无法识别")
        return data

    def files(self, infohash: str) -> list[dict]:
        self._ensure()
        response = self._request("GET", "/api/v2/torrents/files", params={"hash": infohash})
        data = response.json()
        if not isinstance(data, list):
            raise QbError(f"无法读取任务文件：{infohash}")
        return data

    def torrent(self, infohash: str) -> dict | None:
        self._ensure()
        response = self._request(
            "GET",
            "/api/v2/torrents/info",
            params={"hashes": infohash.lower()},
        )
        data = response.json()
        if not isinstance(data, list) or not data:
            return None
        return data[0]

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
        self._ensure()
        form: dict[str, str] = {
            "skip_checking": "false",
            "contentLayout": content_layout,
            "tags": ",".join(tags),
        }
        if save_path:
            form["savepath"] = save_path
            form["autoTMM"] = "false"
        if content_layout == "Original":
            form["root_folder"] = "true"
        if category:
            form["category"] = category
        if stopped:
            form.update(_stop_fields(self._version or ""))
        files = {"torrents": (filename, data, "application/x-bittorrent")}
        response = self._request("POST", "/api/v2/torrents/add", data=form, files=files)
        body = response.text.strip()
        if body not in {"", "Ok.", "Ok"}:
            raise QbError(f"添加种子失败：{body[:300]}")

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
        self._ensure()
        form: dict[str, str] = {
            "urls": url,
            "skip_checking": "false",
            "contentLayout": content_layout,
            "tags": ",".join(tags),
        }
        if save_path:
            form["savepath"] = save_path
            form["autoTMM"] = "false"
        if content_layout == "Original":
            form["root_folder"] = "true"
        if category:
            form["category"] = category
        if stopped:
            form.update(_stop_fields(self._version or ""))
        response = self._request("POST", "/api/v2/torrents/add", data=form)
        body = response.text.strip()
        if body not in {"", "Ok.", "Ok"}:
            raise QbError(f"添加下载链接失败：{body[:300]}")

    def recheck(self, infohash: str) -> None:
        self._ensure()
        self._request("POST", "/api/v2/torrents/recheck", data={"hashes": infohash})

    def start(self, infohash: str) -> None:
        self._ensure()
        major = _major(self._version or "")
        paths = (
            ["/api/v2/torrents/start", "/api/v2/torrents/resume"]
            if major is None or major >= 5
            else ["/api/v2/torrents/resume", "/api/v2/torrents/start"]
        )
        self._post_first(paths, {"hashes": infohash})

    def add_tags(self, infohash: str, tags: list[str]) -> None:
        self._ensure()
        self._request(
            "POST",
            "/api/v2/torrents/addTags",
            data={"hashes": infohash, "tags": ",".join(tags)},
        )

    def remove_tags(self, infohash: str, tags: list[str]) -> None:
        self._ensure()
        self._request(
            "POST",
            "/api/v2/torrents/removeTags",
            data={"hashes": infohash, "tags": ",".join(tags)},
        )

    def delete(self, infohash: str) -> None:
        self._ensure()
        # 只移除任务，不删除磁盘上的文件。硬链接和原始下载都要留着。
        self._request(
            "POST",
            "/api/v2/torrents/delete",
            data={"hashes": infohash, "deleteFiles": "false"},
        )

    def _login(self) -> None:
        if not self.username:
            return
        try:
            response = self._client.post(
                "/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
            )
        except httpx.HTTPError as exc:
            raise QbError(f"无法连接 qBittorrent：{exc}") from exc
        body = response.text.strip()
        if response.status_code == 403:
            raise QbError("qBittorrent 拒绝访问（403）。请检查 WebUI 的主机白名单是否包含 127.0.0.1。")
        if response.status_code != 200 or body != "Ok.":
            raise QbError(f"qBittorrent 登录失败：HTTP {response.status_code} {body[:200]}")

    def _ensure(self) -> None:
        if self._version is None:
            self.version()

    def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)  # type: ignore[arg-type]
        except httpx.HTTPError as exc:
            raise QbError(f"无法连接 qBittorrent：{exc}") from exc
        if response.status_code == 403:
            raise QbError("qBittorrent 拒绝访问（403）。请检查 WebUI 的主机白名单是否包含 127.0.0.1。")
        if response.status_code >= 400:
            raise QbError(
                f"qBittorrent {method} {path} 失败：HTTP {response.status_code} {response.text[:200]}"
            )
        return response

    def _post_first(self, paths: list[str], data: dict[str, str]) -> None:
        last: QbError | None = None
        for path in paths:
            try:
                self._request("POST", path, data=data)
                return
            except QbError as exc:
                last = exc
                if "404" not in str(exc):
                    raise
        if last:
            raise last


def _major(version: str) -> int | None:
    head = version.strip().lstrip("vV").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _stop_fields(version: str) -> dict[str, str]:
    major = _major(version)
    if major is None:
        return {"paused": "true", "stopped": "true"}
    if major >= 5:
        return {"stopped": "true"}
    return {"paused": "true"}


@contextmanager
def open_qb(config: AppConfig, timeout: float | None = None) -> Iterator[QbittorrentClient]:
    client = QbittorrentClient(
        config.qbittorrent.url,
        config.qbittorrent.username,
        config.qbittorrent.password,
        timeout=config.http.timeout_seconds if timeout is None else timeout,
    )
    try:
        client.version()
        yield client
    finally:
        client.close()

import subprocess

from ptmanager.config import AppConfig, UpdateConfig
from ptmanager.updater import UpdateError, Updater, redact, resolve_checkout


def _git(cwd, *args: str) -> None:
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env={**__import__("os").environ, **env})


def _repos(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    (origin / "version.txt").write_text("1\n", encoding="utf-8")
    _git(origin, "add", "version.txt")
    _git(origin, "commit", "-m", "first")
    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True, text=True)
    return origin, work


def _config(tmp_path, origin, work, **kwargs) -> AppConfig:
    options = {
        "enabled": True,
        "repository": origin.resolve().as_uri(),
        "branch": "main",
        "checkout": str(work),
        "remote": "origin",
    }
    options.update(kwargs)
    return AppConfig(data_dir=str(tmp_path / "data"), update=UpdateConfig(**options))


def test_fast_forward_marks_restart_and_keeps_local_edits(tmp_path):
    origin, work = _repos(tmp_path)
    config = _config(tmp_path, origin, work)
    installed = []
    current = Updater(config, install=lambda root: installed.append(root)).run()
    assert current.restart is False
    assert "已经是最新" in current.message

    (origin / "version.txt").write_text("2\n", encoding="utf-8")
    _git(origin, "add", "version.txt")
    _git(origin, "commit", "-m", "second")
    updated = Updater(config, install=lambda root: installed.append(root)).run()
    assert updated.restart is True
    assert "second" in updated.message
    assert (work / "version.txt").read_text(encoding="utf-8") == "2\n"
    assert installed == []

    (work / "version.txt").write_text("local\n", encoding="utf-8")
    dirty = Updater(config).run()
    assert dirty.restart is False
    assert "未提交" in dirty.message
    assert (work / "version.txt").read_text(encoding="utf-8") == "local\n"


def test_ahead_and_failed_install_do_not_keep_the_pull(tmp_path):
    origin, work = _repos(tmp_path)
    config = _config(tmp_path, origin, work)
    (work / "local.txt").write_text("mine\n", encoding="utf-8")
    _git(work, "add", "local.txt")
    _git(work, "commit", "-m", "local only")
    ahead = Updater(config, install=lambda root: None).run()
    assert "比远程新" in ahead.message
    assert (work / "local.txt").is_file()

    _git(work, "reset", "--hard", "HEAD~1")
    (origin / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    _git(origin, "add", "pyproject.toml")
    _git(origin, "commit", "-m", "deps")

    def boom(root):
        raise UpdateError("安装失败 secret-token")

    failed = Updater(
        _config(tmp_path, origin, work, token="secret-token"),
        install=boom,
    ).run()
    assert failed.restart is False
    assert "安装失败" in failed.message
    assert "secret-token" not in failed.message
    assert not (work / "pyproject.toml").exists()


def test_disabled_auto_update_still_runs_when_asked(tmp_path):
    origin, work = _repos(tmp_path)
    config = _config(tmp_path, origin, work, enabled=False)
    assert "已关闭" in Updater(config).run().message
    assert "已经是最新" in Updater(config).run(manual=True).message


def test_docker_checkout_comes_from_the_environment(monkeypatch, tmp_path):
    explicit = AppConfig(update=UpdateConfig(checkout="/from-config"))
    monkeypatch.setenv("PT_CHECKOUT", "/from-env")
    assert resolve_checkout(explicit) == "/from-config"

    checkout = tmp_path / "opt"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setenv("PT_CHECKOUT", str(checkout))
    assert resolve_checkout(AppConfig()) == str(checkout)

    monkeypatch.setenv("PT_CHECKOUT", str(tmp_path / "empty"))
    assert resolve_checkout(AppConfig()) == ""
    configured = AppConfig(update=UpdateConfig(repository="https://github.com/example/pt.git"))
    assert resolve_checkout(configured) == str(tmp_path / "empty")


def test_redact_hides_token():
    assert redact("http failed secret", "secret") == "http failed ***"


def test_first_clone_of_package_checkout_triggers_hot_switch(tmp_path):
    origin = tmp_path / "origin"
    (origin / "src" / "ptmanager").mkdir(parents=True)
    _git(origin, "init", "-b", "main")
    (origin / "src" / "ptmanager" / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    _git(origin, "add", "src/ptmanager/__init__.py")
    _git(origin, "commit", "-m", "init pkg")

    checkout = tmp_path / "opt-pt"
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        update=UpdateConfig(
            enabled=True,
            repository=origin.resolve().as_uri(),
            branch="main",
            checkout=str(checkout),
        ),
    )
    result = Updater(config, install=lambda root: None).run()
    assert result.restart is True
    assert "热部署" in result.message
    assert (checkout / "src" / "ptmanager" / "__init__.py").is_file()


def test_git_proxy_only_applied_to_http_remotes():
    from ptmanager.config import TelegramConfig
    from ptmanager.updater import _git_proxy, _uses_http_remote

    cfg_https = AppConfig(
        telegram=TelegramConfig(proxy="http://192.168.1.4:1082"),
        update=UpdateConfig(repository="https://github.com/ricowu0125/ptmanager.git"),
    )
    assert _git_proxy(cfg_https) == "http://192.168.1.4:1082"
    assert _uses_http_remote(cfg_https, ("fetch", "--prune", "origin", "main")) is True
    assert _uses_http_remote(cfg_https, ("rev-parse", "HEAD")) is False

    cfg_file = AppConfig(
        telegram=TelegramConfig(proxy="http://192.168.1.4:1082"),
        update=UpdateConfig(repository="file:///tmp/repo"),
    )
    assert _uses_http_remote(cfg_file, ("fetch", "--prune", "origin", "main")) is False


def test_github_https_updater_downloads_tarball_and_tracks_revision(tmp_path):
    import io
    import tarfile
    import httpx
    from ptmanager.updater import current_revision, current_subject

    def make_tar(version_text: str, pyproject: str = "[project]\nname='pt'\n") -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, body in (
                ("repo-main/src/ptmanager/__init__.py", f'__version__ = "{version_text}"\n'),
                ("repo-main/pyproject.toml", pyproject),
            ):
                raw = body.encode("utf-8")
                info = tarfile.TarInfo(name=rel)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))
        return buf.getvalue()

    state = {"sha": "1111111111111111111111111111111111111111", "msg": "first release", "tar": make_tar("0.1.0")}

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.github.com" in str(request.url):
            return httpx.Response(200, json={"sha": state["sha"], "commit": {"message": state["msg"]}})
        if "codeload.github.com" in str(request.url):
            return httpx.Response(200, content=state["tar"])
        return httpx.Response(404)

    checkout = tmp_path / "opt-pt"
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        update=UpdateConfig(
            enabled=True,
            repository="https://github.com/ricowu0125/ptmanager.git",
            branch="main",
            checkout=str(checkout),
        ),
    )
    installed = []
    updater = Updater(config, install=lambda root: installed.append(root), transport=httpx.MockTransport(handler))

    res1 = updater.run()
    assert res1.restart is True
    assert current_revision(checkout) == "1111111"
    assert current_subject(checkout) == "first release"
    assert '0.1.0' in (checkout / "src" / "ptmanager" / "__init__.py").read_text(encoding="utf-8")
    assert installed == []

    # 模拟下一次有新 commit 且改动了 pyproject.toml
    state["sha"] = "2222222222222222222222222222222222222222"
    state["msg"] = "second release"
    state["tar"] = make_tar("0.2.0", "[project]\nname='pt'\nversion='0.2.0'\n")
    res2 = updater.run()
    assert res2.restart is True
    assert "1111111 → 2222222" in res2.message
    assert current_revision(checkout) == "2222222"
    assert len(installed) == 1


def test_restart_argv_puts_config_before_subcommand_and_update_lock_prevents_race(tmp_path):
    from ptmanager.updater import _UPDATE_LOCK, restart_argv

    argv = restart_argv(tmp_path / "config.yaml")
    assert argv[-3:] == ["--config", str(tmp_path / "config.yaml"), "serve"]

    config = AppConfig(update=UpdateConfig(enabled=True))
    assert _UPDATE_LOCK.acquire(blocking=False)
    try:
        busy = Updater(config).run(manual=True)
        assert busy.restart is False
        assert "正在检查或拉取更新" in busy.message
    finally:
        _UPDATE_LOCK.release()


def test_github_updater_falls_back_from_504_and_marks_transient(tmp_path):
    import httpx
    from ptmanager.config import TelegramConfig

    calls = {"n": 0}

    def flaky_then_ok(request: httpx.Request) -> httpx.Response:
        if "/info/refs" in str(request.url):
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(504, text="Gateway Timeout")
        return httpx.Response(
            200,
            json={"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "commit": {"message": "ok"}},
        )

    checkout = tmp_path / "opt-pt"
    checkout.mkdir()
    (checkout / ".ptmanager-release.json").write_text(
        '{"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "subject": "ok"}',
        encoding="utf-8",
    )
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        telegram=TelegramConfig(proxy="http://192.168.1.4:1082"),
        update=UpdateConfig(
            enabled=True,
            repository="https://github.com/ricowu0125/ptmanager.git",
            branch="main",
            checkout=str(checkout),
        ),
    )
    res = Updater(config, transport=httpx.MockTransport(flaky_then_ok)).run()
    assert calls["n"] == 2
    assert res.level == "info"
    assert "已经是最新版本" in res.message

    # 全链路都 504 时标记 transient=True
    always_504 = Updater(
        config,
        transport=httpx.MockTransport(lambda req: httpx.Response(504, text="Gateway Timeout")),
    ).run()
    assert always_504.level == "error"
    assert always_504.transient is True
    assert "504" in always_504.message


def test_github_updater_prefers_real_time_info_refs_over_cached_api(tmp_path):
    import httpx

    api_calls = {"n": 0}
    info_body = (
        "001e# service=git-upload-pack\n"
        "00000159bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb HEAD\x00multi_ack\n"
        "003dbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb refs/heads/main\n"
        "0000"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/info/refs" in url:
            return httpx.Response(200, text=info_body)
        if "api.github.com" in url:
            api_calls["n"] += 1
            return httpx.Response(403, text="rate limited")
        return httpx.Response(404)

    checkout = tmp_path / "opt-pt"
    checkout.mkdir()
    (checkout / ".ptmanager-release.json").write_text(
        '{"sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "subject": "already latest"}',
        encoding="utf-8",
    )
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        update=UpdateConfig(
            enabled=True,
            repository="https://github.com/ricowu0125/ptmanager.git",
            branch="main",
            checkout=str(checkout),
        ),
    )
    res = Updater(config, transport=httpx.MockTransport(handler)).run()
    assert res.level == "info"
    assert "bbbbbbb" in res.message
    assert "already latest" in res.message
    assert api_calls["n"] == 0


def test_find_missing_dependencies_and_fast_pip_mirror_failover(tmp_path, monkeypatch):
    from ptmanager.config import TelegramConfig
    from ptmanager.updater import _pip_install, _pip_routes, find_missing_dependencies

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = [\n  "httpx>=0.27",\n  "nonexistent-pt-dep-xyz>=1.0",\n]\n',
        encoding="utf-8",
    )
    assert find_missing_dependencies(proj) == ["nonexistent-pt-dep-xyz>=1.0"]

    cfg = AppConfig(telegram=TelegramConfig(proxy="http://192.168.1.4:1082"))
    routes = _pip_routes(cfg)
    assert routes[0][0] == "清华 PyPI 镜像"
    assert routes[1][0] == "代理官方 PyPI"
    assert routes[2][0] == "阿里云 PyPI 镜像"
    assert routes[3][0] == "官方 PyPI 直连"

    # socks5 代理不应传给 pip（避免缺少 PySocks 报错），直接走镜像
    cfg_socks = AppConfig(telegram=TelegramConfig(proxy="socks5://192.168.1.4:1080"))
    assert all(label != "代理官方 PyPI" for label, *_ in _pip_routes(cfg_socks))

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        # 第一路清华镜像超时，第二路代理成功
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 45))
        return subprocess.CompletedProcess(cmd, 0, stdout="Successfully installed", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _pip_install(proj, cfg)
    assert len(calls) == 2
    assert "-e" not in calls[0]
    assert "nonexistent-pt-dep-xyz>=1.0" in calls[0]
    assert "--proxy" in calls[1]

    # 依赖已全部满足时完全跳过 pip 调用
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["httpx>=0.27"]\n',
        encoding="utf-8",
    )
    calls.clear()
    _pip_install(proj, cfg)
    assert calls == []


def test_tarball_install_timeout_rolls_back_and_same_sha_heals_missing_deps(tmp_path):
    import io
    import tarfile
    import httpx

    def make_tar(ver: str, deps: str) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, body in (
                ("repo-main/src/ptmanager/__init__.py", f'__version__ = "{ver}"\n'),
                ("repo-main/pyproject.toml", f'[project]\nname = "pt"\ndependencies = [{deps}]\n'),
            ):
                raw = body.encode("utf-8")
                info = tarfile.TarInfo(name=rel)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))
        return buf.getvalue()

    checkout = tmp_path / "opt-pt"
    (checkout / "src" / "ptmanager").mkdir(parents=True)
    (checkout / "src" / "ptmanager" / "__init__.py").write_text('__version__ = "old"\n', encoding="utf-8")
    (checkout / "pyproject.toml").write_text('[project]\nname = "pt"\ndependencies = ["httpx>=0.27"]\n', encoding="utf-8")
    (checkout / ".ptmanager-release.json").write_text(
        '{"sha": "1111111111111111111111111111111111111111", "subject": "old"}',
        encoding="utf-8",
    )

    tar_new = make_tar("new", '"httpx>=0.27", "nonexistent-pt-dep-xyz>=1.0"')
    sha_new = "2222222222222222222222222222222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/info/refs" in url:
            return httpx.Response(200, text=f"003d{sha_new} refs/heads/main\n0000")
        if "api.github.com" in url:
            return httpx.Response(200, json={"sha": sha_new, "commit": {"message": "add dep"}})
        if "codeload.github.com" in url:
            return httpx.Response(200, content=tar_new)
        return httpx.Response(404)

    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        update=UpdateConfig(
            enabled=True,
            repository="https://github.com/ricowu0125/ptmanager.git",
            branch="main",
            checkout=str(checkout),
        ),
    )

    def timeout_install(_root):
        raise subprocess.TimeoutExpired(cmd=["pip"], timeout=45)

    res = Updater(config, install=timeout_install, transport=httpx.MockTransport(handler)).run()
    assert res.level == "error"
    assert res.transient is True
    assert "回滚" in res.message
    # 超时后必须完整回滚，不能把新 pyproject.toml 残留在磁盘
    assert 'old' in (checkout / "src" / "ptmanager" / "__init__.py").read_text(encoding="utf-8")
    assert "nonexistent-pt-dep-xyz" not in (checkout / "pyproject.toml").read_text(encoding="utf-8")

    # 即使已在最新 SHA，只要检测到缺失依赖，再次 /update 也会自动补装并触发热重启
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "pt"\ndependencies = ["nonexistent-pt-dep-xyz>=1.0"]\n',
        encoding="utf-8",
    )
    (checkout / ".ptmanager-release.json").write_text(
        f'{{"sha": "{sha_new}", "subject": "add dep"}}',
        encoding="utf-8",
    )
    healed: list[str] = []
    res2 = Updater(
        config,
        install=lambda r: healed.append(str(r)),
        transport=httpx.MockTransport(handler),
    ).run()
    assert res2.restart is True
    assert len(healed) == 1
    assert "依赖" in res2.message or "切换到仓库代码" in res2.message

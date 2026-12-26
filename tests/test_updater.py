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

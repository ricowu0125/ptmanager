from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ptmanager.config import AppConfig, UpdateConfig

log = logging.getLogger("ptmanager.updater")


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class UpdateResult:
    level: str
    message: str
    restart: bool = False
    root: str = ""


def resolve_repository(config: AppConfig) -> str:
    if config.update.repository:
        return config.update.repository
    env = os.environ.get("PT_REPOSITORY", "").strip()
    if not env:
        return ""
    try:
        return UpdateConfig(repository=env).repository
    except ValueError as exc:
        raise UpdateError(str(exc)) from exc


def resolve_checkout(config: AppConfig) -> str:
    """配置里的目录优先。Docker 通过 PT_CHECKOUT 指定卷，没有仓库时不拿空目录去更新。"""
    if config.update.checkout:
        return config.update.checkout
    env = os.environ.get("PT_CHECKOUT", "").strip()
    if not env:
        return ""
    path = Path(env)
    if (path / ".git").exists() or config.update.repository or os.environ.get("PT_REPOSITORY", "").strip():
        return env
    return ""


def pythonpath_for(root: Path) -> str:
    src = root / "src"
    if (src / "ptmanager" / "__init__.py").is_file():
        return str(src)
    return ""


def running_from(root: Path) -> bool:
    here = Path(__file__).resolve()
    try:
        here.relative_to(root.resolve())
        return True
    except ValueError:
        return False


def restart_process(config_path: Path, pythonpath: str = "") -> None:
    env = os.environ.copy()
    if pythonpath:
        existing = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part and part != pythonpath]
        env["PYTHONPATH"] = os.pathsep.join([pythonpath, *existing])
    argv = [sys.executable, "-m", "ptmanager", "serve", "--config", str(config_path)]
    os.execve(sys.executable, argv, env)


def redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class Updater:
    """从 Git 远程快进拉取。只在工作区干净时更新，不覆盖本地修改。"""

    def __init__(self, config: AppConfig, *, install=None):
        self.config = config
        self._install = install if install is not None else _pip_install

    def run(self, *, manual: bool = False) -> UpdateResult:
        options = self.config.update
        if not options.enabled and not manual:
            return UpdateResult("info", "自动更新已关闭")
        try:
            repository = resolve_repository(self.config)
            root, freshly_cloned = self._locate(repository)
            self._ensure_remote(root, repository)
            if self._dirty(root):
                raise UpdateError("代码目录有未提交的修改，已跳过自动更新")
            branch = options.branch or self._current_branch(root)
            if not branch:
                raise UpdateError("没有当前分支。请在 update.branch 里写上分支名")
            self._git(root, "fetch", "--prune", options.remote, branch)
            self._checkout(root, branch)
            local = self._rev(root, "HEAD")
            remote_ref = f"{options.remote}/{branch}"
            remote = self._rev(root, remote_ref)
            log.debug(
                "检查更新 root=%s branch=%s local=%s remote=%s running_from=%s",
                root,
                branch,
                local[:7],
                remote[:7],
                running_from(root),
            )
            if local == remote:
                subject = self._git(root, "log", "-1", "--pretty=%s").stdout.strip()
                if pythonpath_for(root) and not running_from(root):
                    if freshly_cloned and _deps_differ_from_image(root):
                        self._install(root)
                    return UpdateResult(
                        "ok",
                        f"已切换到仓库代码 {remote[:7]}：{subject}。正在原地热部署（无需重启 Docker）",
                        restart=True,
                        root=str(root),
                    )
                detail = f"（{subject}）" if subject else ""
                return UpdateResult("info", f"已经是最新版本 {local[:7]}{detail}，无需更新", root=str(root))
            if not self._is_ancestor(root, local, remote):
                if self._is_ancestor(root, remote, local):
                    raise UpdateError(f"本地提交比远程新（{local[:7]}），已跳过自动更新")
                raise UpdateError(f"本地和远程已经分叉（本地 {local[:7]}，远程 {remote[:7]}），已跳过自动更新")
            changed = self._git(root, "diff", "--name-only", local, remote).stdout.splitlines()
            self._git(root, "merge", "--ff-only", remote_ref)
            if "pyproject.toml" in changed:
                try:
                    self._install(root)
                except UpdateError:
                    self._git(root, "reset", "--hard", local)
                    raise
            subject = self._git(root, "log", "-1", "--pretty=%s").stdout.strip()
            log.info("已拉取更新 %s -> %s (%d files): %s", local[:7], remote[:7], len(changed), subject)
            return UpdateResult(
                "ok",
                f"已更新 {local[:7]} → {remote[:7]}（改动 {len(changed)} 个文件）：{subject}\n正在原地热部署（无需重启 Docker）...",
                restart=True,
                root=str(root),
            )
        except UpdateError as exc:
            return UpdateResult("error", redact(str(exc), self.config.update.token))
        except subprocess.TimeoutExpired:
            return UpdateResult("error", "拉取超时")
        except FileNotFoundError:
            return UpdateResult("error", "没有找到 git，无法自动更新")

    def _locate(self, repository: str) -> tuple[Path, bool]:
        options = self.config.update
        checkout = resolve_checkout(self.config)
        if checkout:
            path = Path(checkout)
            if (path / ".git").exists():
                return path, False
            if not repository:
                raise UpdateError(f"更新目录还不是 Git 仓库：{path}")
            if path.exists() and any(path.iterdir()):
                raise UpdateError(f"更新目录不是空的，也不是 Git 仓库：{path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            args = ["clone"]
            if options.branch:
                args.extend(["--branch", options.branch])
            args.extend([repository, str(path)])
            self._git(path.parent, *args, cwd_only=True)
            return path, True
        for root in _candidate_roots():
            if (root / ".git").exists():
                return root, False
        if repository:
            raise UpdateError("设置了仓库地址，但没有 update.checkout。自动克隆需要一个目录")
        raise UpdateError("当前代码目录不是 Git 仓库，无法自动更新")

    def _ensure_remote(self, root: Path, repository: str) -> None:
        remote = self.config.update.remote
        if not repository:
            return
        current = self._git(root, "remote", "get-url", remote, check=False)
        if current.returncode != 0:
            self._git(root, "remote", "add", remote, repository)
            return
        if current.stdout.strip() != repository:
            self._git(root, "remote", "set-url", remote, repository)

    def _checkout(self, root: Path, branch: str) -> None:
        if self._current_branch(root) == branch:
            return
        existing = self._git(root, "rev-parse", "--verify", "--quiet", branch, check=False)
        if existing.returncode == 0:
            self._git(root, "checkout", branch)
            return
        self._git(root, "checkout", "-b", branch, f"{self.config.update.remote}/{branch}")

    def _current_branch(self, root: Path) -> str:
        result = self._git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        name = result.stdout.strip()
        if result.returncode != 0 or name == "HEAD":
            return ""
        return name

    def _dirty(self, root: Path) -> bool:
        result = self._git(root, "status", "--porcelain", "--untracked-files=no")
        return bool(result.stdout.strip())

    def _rev(self, root: Path, ref: str) -> str:
        return self._git(root, "rev-parse", ref).stdout.strip()

    def _is_ancestor(self, root: Path, ancestor: str, descendant: str) -> bool:
        result = self._git(root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
        return result.returncode == 0

    def _git(self, root: Path, *args: str, check: bool = True, cwd_only: bool = False) -> subprocess.CompletedProcess[str]:
        command = ["git", "-c", f"safe.directory={root}"]
        proxy = _git_proxy(self.config)
        if proxy and _uses_http_remote(self.config, args):
            command.extend(["-c", f"http.proxy={proxy}"])
        token = self.config.update.token
        if token:
            command.extend(["-c", f"http.extraHeader=AUTHORIZATION: bearer {token}"])
        if not cwd_only:
            command.extend(["-C", str(root)])
        command.extend(args)
        try:
            result = subprocess.run(
                command,
                cwd=str(root) if cwd_only else None,
                check=False,
                capture_output=True,
                text=True,
                timeout=45,
                env=_git_env(),
            )
        except FileNotFoundError:
            raise
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "git 命令失败").strip()
            raise UpdateError(redact(detail, token))
        return result


def current_revision(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "--short", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=_git_env(),
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def current_subject(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "log", "-1", "--pretty=%s"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=_git_env(),
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _git_proxy(config: AppConfig) -> str:
    return (config.http.proxy or config.telegram.proxy or "").strip()


def _uses_http_remote(config: AppConfig, args: tuple[str, ...]) -> bool:
    if not args or args[0] not in {"fetch", "clone", "pull", "ls-remote"}:
        return False
    repo = config.update.repository or os.environ.get("PT_REPOSITORY", "").strip()
    if repo:
        return repo.startswith(("http://", "https://"))
    return True


def _deps_differ_from_image(root: Path) -> bool:
    cloned_pyproject = root / "pyproject.toml"
    if not cloned_pyproject.is_file():
        return False
    image_pyproject = Path("/app/pyproject.toml")
    if not image_pyproject.is_file():
        return False
    try:
        return cloned_pyproject.read_bytes() != image_pyproject.read_bytes()
    except OSError:
        return False


def _candidate_roots() -> list[Path]:
    here = Path(__file__).resolve()
    roots: list[Path] = []
    if here.parent.name == "ptmanager" and here.parents[1].name == "src":
        roots.append(here.parents[2])
    roots.append(Path.cwd())
    unique: list[Path] = []
    for root in roots:
        resolved = root.resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    env.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1000")
    env.setdefault("GIT_HTTP_LOW_SPEED_TIME", "20")
    return env


def _pip_install(root: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-e", str(root)],
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "安装依赖失败").strip()
        raise UpdateError(detail[-500:])

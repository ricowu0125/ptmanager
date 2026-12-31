from __future__ import annotations

import importlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ptmanager.config import AppConfig, UpdateConfig

log = logging.getLogger("ptmanager.updater")

_RELEASE_META = ".ptmanager-release.json"
_GITHUB_RE = re.compile(r"^/([^/]+)/([^/]+?)(?:\.git)?/?$")
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PIP_MIRRORS = (
    ("清华 PyPI 镜像", "https://pypi.tuna.tsinghua.edu.cn/simple", "pypi.tuna.tsinghua.edu.cn"),
    ("阿里云 PyPI 镜像", "https://mirrors.aliyun.com/pypi/simple/", "mirrors.aliyun.com"),
)
_PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "PIP_PROXY")
_UPDATE_LOCK = threading.Lock()


def update_busy() -> bool:
    return _UPDATE_LOCK.locked()


class UpdateError(RuntimeError):
    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class UpdateResult:
    level: str
    message: str
    restart: bool = False
    root: str = ""
    transient: bool = False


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
    if (
        (path / ".git").exists()
        or (path / _RELEASE_META).is_file()
        or config.update.repository
        or os.environ.get("PT_REPOSITORY", "").strip()
    ):
        return env
    return ""


def parse_github_repo(repository: str) -> tuple[str, str] | None:
    if not repository.startswith(("https://", "http://")):
        return None
    parsed = urlparse(repository)
    if (parsed.hostname or "").lower() != "github.com":
        return None
    match = _GITHUB_RE.match(parsed.path)
    if not match:
        return None
    return match.group(1), match.group(2)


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


def restart_argv(config_path: Path) -> list[str]:
    return [sys.executable, "-m", "ptmanager", "--config", str(config_path), "serve"]


def restart_process(config_path: Path, pythonpath: str = "") -> None:
    env = os.environ.copy()
    if pythonpath:
        existing = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part and part != pythonpath]
        env["PYTHONPATH"] = os.pathsep.join([pythonpath, *existing])
    os.execve(sys.executable, restart_argv(config_path), env)


def redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class Updater:
    """GitHub HTTPS 仓库直接走 OpenSSL httpx 拉取 tarball（规避容器 GnuTLS 超时）；其余仓库走 git fast-forward。"""

    def __init__(self, config: AppConfig, *, install=None, transport: httpx.BaseTransport | None = None):
        self.config = config
        self._install = install if install is not None else (lambda root: _pip_install(root, self.config))
        self._transport = transport

    def run(self, *, manual: bool = False) -> UpdateResult:
        options = self.config.update
        if not options.enabled and not manual:
            return UpdateResult("info", "自动更新已关闭")
        if not _UPDATE_LOCK.acquire(blocking=False):
            return UpdateResult("info", "后台正在检查或拉取更新，请稍候几秒后再看")
        try:
            repository = resolve_repository(self.config)
            gh = parse_github_repo(repository)
            checkout = resolve_checkout(self.config)
            if gh is not None and checkout:
                return self._run_github_http(Path(checkout), gh[0], gh[1], options.branch or "main")
            return self._run_git(repository)
        except UpdateError as exc:
            return UpdateResult(
                "error",
                redact(str(exc), self.config.update.token),
                transient=exc.transient,
            )
        except subprocess.TimeoutExpired:
            return UpdateResult("error", "拉取超时", transient=True)
        except OSError as exc:
            return UpdateResult("error", redact(f"更新失败：{exc}", self.config.update.token))
        finally:
            _UPDATE_LOCK.release()

    def _run_github_http(self, root: Path, owner: str, repo: str, branch: str) -> UpdateResult:
        if root.exists() and (root / ".git").exists() and self._dirty(root):
            raise UpdateError("代码目录有未提交的修改，已跳过自动更新")
        local = _local_sha(root)
        local_subject = current_subject(root)
        remote, subject = self._github_head(owner, repo, branch, local_sha=local, local_subject=local_subject)
        log.debug(
            "检查 GitHub 更新 root=%s repo=%s/%s branch=%s local=%s remote=%s running_from=%s",
            root,
            owner,
            repo,
            branch,
            local[:7] or "none",
            remote[:7],
            running_from(root),
        )
        if local and local == remote:
            missing = find_missing_dependencies(root)
            if pythonpath_for(root) and not running_from(root):
                if missing or _deps_differ_from_image(root):
                    self._install(root)
                return UpdateResult(
                    "ok",
                    f"已切换到仓库代码 {remote[:7]}：{subject}。正在原地热部署（无需重启 Docker）",
                    restart=True,
                    root=str(root),
                )
            if missing:
                self._install(root)
                return UpdateResult(
                    "ok",
                    f"已补齐缺失依赖（{', '.join(missing)}），正在原地热部署（无需重启 Docker）...",
                    restart=True,
                    root=str(root),
                )
            detail = f"（{subject}）" if subject else ""
            return UpdateResult("info", f"已经是最新版本 {remote[:7]}{detail}，无需更新", root=str(root))

        tar_bytes = self._github_tarball(owner, repo, remote)
        changed = self._apply_tarball(root, tar_bytes, remote, subject)
        log.info(
            "已通过 HTTPS 拉取 GitHub 更新 %s -> %s (%d 项改动): %s",
            local[:7] or "init",
            remote[:7],
            changed,
            subject,
        )
        prefix = f"已更新 {local[:7]} → {remote[:7]}" if local else f"已拉取最新版本 {remote[:7]}"
        return UpdateResult(
            "ok",
            f"{prefix}：{subject}\n正在原地热部署（无需重启 Docker）...",
            restart=True,
            root=str(root),
        )

    def _github_head(
        self,
        owner: str,
        repo: str,
        branch: str,
        *,
        local_sha: str = "",
        local_subject: str = "",
    ) -> tuple[str, str]:
        # 优先查 Git Smart HTTP info/refs：实时无 CDN 60s 缓存，也不消耗 api.github.com 匿名每小时 60 次配额
        ref_sha = self._github_ref_sha(owner, repo, branch)
        if ref_sha:
            if local_sha and ref_sha == local_sha:
                return ref_sha, local_subject
            subject = self._github_commit_subject(owner, repo, ref_sha)
            return ref_sha, subject

        url = f"https://api.github.com/repos/{owner}/{repo}/commits/{branch}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Cache-Control": "no-cache",
            "User-Agent": self.config.http.user_agent,
        }
        if self.config.update.token:
            headers["Authorization"] = f"Bearer {self.config.update.token}"
        response = self._http_get(url, headers=headers, timeout=20)
        if response.status_code == 404:
            raise UpdateError(f"找不到 GitHub 仓库或分支：{owner}/{repo}@{branch}")
        if response.status_code in {401, 403}:
            raise UpdateError(f"GitHub 接口拒绝访问（HTTP {response.status_code}）")
        if response.status_code >= 500:
            raise UpdateError(f"查询 GitHub 最新提交失败：HTTP {response.status_code}", transient=True)
        if response.status_code >= 400:
            raise UpdateError(f"查询 GitHub 最新提交失败：HTTP {response.status_code}")
        data = response.json()
        sha = str(data.get("sha") or "").strip()
        msg = str(((data.get("commit") or {}).get("message") or "")).splitlines()[0].strip() if isinstance(data, dict) else ""
        if not sha:
            raise UpdateError("GitHub 返回的提交信息无效")
        return sha, msg

    def _github_ref_sha(self, owner: str, repo: str, branch: str) -> str:
        url = f"https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack"
        headers = {
            "User-Agent": "git/2.40",
            "Cache-Control": "no-cache",
        }
        if self.config.update.token:
            headers["Authorization"] = f"Bearer {self.config.update.token}"
        try:
            response = self._http_get(url, headers=headers, timeout=15)
        except UpdateError:
            return ""
        if response.status_code != 200:
            return ""
        return _parse_info_refs_sha(response.text, branch)

    def _github_commit_subject(self, owner: str, repo: str, sha: str) -> str:
        url = f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": self.config.http.user_agent,
        }
        if self.config.update.token:
            headers["Authorization"] = f"Bearer {self.config.update.token}"
        try:
            response = self._http_get(url, headers=headers, timeout=10)
            if response.status_code != 200:
                return ""
            data = response.json()
            if isinstance(data, dict):
                return str(((data.get("commit") or {}).get("message") or "")).splitlines()[0].strip()
        except Exception:
            return ""
        return ""

    def _github_tarball(self, owner: str, repo: str, ref: str) -> bytes:
        url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
        headers = {"User-Agent": self.config.http.user_agent}
        if self.config.update.token:
            headers["Authorization"] = f"Bearer {self.config.update.token}"
        response = self._http_get(url, headers=headers, timeout=45)
        if response.status_code >= 500:
            raise UpdateError(f"下载 GitHub 代码包失败：HTTP {response.status_code}", transient=True)
        if response.status_code >= 400:
            raise UpdateError(f"下载 GitHub 代码包失败：HTTP {response.status_code}")
        return response.content

    def _http_get(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        proxy = _git_proxy(self.config)
        attempts: list[str | None] = [proxy, None] if proxy else [None]
        last_exc: Exception | None = None
        last_response: httpx.Response | None = None
        for idx, active_proxy in enumerate(attempts):
            try:
                connect_timeout = min(10.0, float(timeout))
                with httpx.Client(
                    timeout=httpx.Timeout(timeout, connect=connect_timeout),
                    follow_redirects=True,
                    proxy=None if self._transport is not None else (active_proxy or None),
                    trust_env=False,
                    transport=self._transport,
                ) as client:
                    response = client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                last_exc = exc
                log.debug("HTTPS 请求失败 proxy=%s url=%s err=%s", active_proxy or "direct", url, exc)
                continue
            if response.status_code >= 500 and idx + 1 < len(attempts):
                log.debug(
                    "HTTPS 响应 HTTP %d (proxy=%s)，切换下一链路重试",
                    response.status_code,
                    active_proxy or "direct",
                )
                last_response = response
                continue
            return response
        if last_response is not None:
            return last_response
        raise UpdateError(f"连接 GitHub 失败：{last_exc}", transient=True)

    def _apply_tarball(self, root: Path, data: bytes, sha: str, subject: str) -> int:
        root.mkdir(parents=True, exist_ok=True)
        old_pyproject = (root / "pyproject.toml").read_bytes() if (root / "pyproject.toml").is_file() else b""
        with tempfile.TemporaryDirectory(prefix=".pt-upd-", dir=root) as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "repo.tar.gz"
            archive.write_bytes(data)
            extract_dir = tmp_path / "extracted"
            extract_dir.mkdir()
            with tarfile.open(archive, "r:gz") as tf:
                members = tf.getmembers()
                for member in members:
                    member_path = Path(member.name)
                    if member_path.is_absolute() or ".." in member_path.parts:
                        raise UpdateError("代码包包含不安全路径")
                tf.extractall(extract_dir, filter="data")
            subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
            if len(subdirs) != 1:
                raise UpdateError("代码包结构无法识别")
            source = subdirs[0]
            if not (source / "src" / "ptmanager" / "__init__.py").is_file():
                raise UpdateError("代码包缺少 src/ptmanager")

            new_pyproject = (source / "pyproject.toml").read_bytes() if (source / "pyproject.toml").is_file() else b""
            needs_install = bool(new_pyproject) and (
                (old_pyproject and new_pyproject != old_pyproject)
                or (not old_pyproject and _deps_differ_from_image(source))
                or bool(find_missing_dependencies(source))
            )

            backup = tmp_path / "backup"
            backup.mkdir()
            changed = 0
            managed_names = {"src", "pyproject.toml", "README.md", "config.example.yaml", "docker", "docker-compose.yml", "Dockerfile", "tests"}
            for name in managed_names:
                dst = root / name
                src_item = source / name
                if dst.exists() or dst.is_symlink():
                    shutil.move(str(dst), str(backup / name))
                if src_item.exists():
                    shutil.move(str(src_item), str(dst))
                    changed += 1

            # 如果存在旧的 .git 目录，移除它避免后续 git status 与 tarball 文件状态冲突
            old_git = root / ".git"
            if old_git.exists():
                shutil.rmtree(old_git, ignore_errors=True)

            if needs_install:
                try:
                    self._install(root)
                except (UpdateError, subprocess.TimeoutExpired, OSError) as exc:
                    for name in managed_names:
                        dst = root / name
                        if dst.exists():
                            if dst.is_dir():
                                shutil.rmtree(dst, ignore_errors=True)
                            else:
                                dst.unlink(missing_ok=True)
                        saved = backup / name
                        if saved.exists():
                            shutil.move(str(saved), str(dst))
                    if isinstance(exc, UpdateError):
                        raise
                    if isinstance(exc, subprocess.TimeoutExpired):
                        raise UpdateError("安装依赖超时，已自动回滚", transient=True) from exc
                    raise UpdateError(f"安装依赖失败，已自动回滚：{exc}") from exc

            meta = {"sha": sha, "subject": subject}
            (root / _RELEASE_META).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            return changed

    def _run_git(self, repository: str) -> UpdateResult:
        options = self.config.update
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
        if "pyproject.toml" in changed or find_missing_dependencies(root):
            try:
                self._install(root)
            except (UpdateError, subprocess.TimeoutExpired, OSError) as exc:
                self._git(root, "reset", "--hard", local)
                if isinstance(exc, UpdateError):
                    raise
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise UpdateError("安装依赖超时，已自动回滚", transient=True) from exc
                raise UpdateError(f"安装依赖失败，已自动回滚：{exc}") from exc
        subject = self._git(root, "log", "-1", "--pretty=%s").stdout.strip()
        log.info("已拉取更新 %s -> %s (%d files): %s", local[:7], remote[:7], len(changed), subject)
        return UpdateResult(
            "ok",
            f"已更新 {local[:7]} → {remote[:7]}（改动 {len(changed)} 个文件）：{subject}\n正在原地热部署（无需重启 Docker）...",
            restart=True,
            root=str(root),
        )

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
        result = self._git(root, "status", "--porcelain", "--untracked-files=no", check=False)
        return result.returncode == 0 and bool(result.stdout.strip())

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
        except FileNotFoundError as exc:
            raise UpdateError("没有找到 git，无法自动更新") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "git 命令失败").strip()
            raise UpdateError(redact(detail, token))
        return result


def current_revision(root: Path) -> str:
    meta = _read_release_meta(root)
    if meta and meta.get("sha"):
        return str(meta["sha"])[:7]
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
    meta = _read_release_meta(root)
    if meta and meta.get("subject"):
        return str(meta["subject"])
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


def _local_sha(root: Path) -> str:
    meta = _read_release_meta(root)
    if meta and meta.get("sha"):
        return str(meta["sha"]).strip()
    if (root / ".git").exists():
        try:
            result = subprocess.run(
                ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "HEAD"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
                env=_git_env(),
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except OSError:
            pass
    return ""


def _read_release_meta(root: Path) -> dict | None:
    path = root / _RELEASE_META
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _git_proxy(config: AppConfig) -> str:
    return (config.http.proxy or config.telegram.proxy or "").strip()


def _parse_info_refs_sha(body: str, branch: str) -> str:
    if branch:
        match = re.search(
            rf"([0-9a-f]{{40}})\s+refs/heads/{re.escape(branch)}(?:\x00|\r?\n|$)",
            body,
            re.IGNORECASE,
        )
        if match:
            return match.group(1).lower()
    head = re.search(r"([0-9a-f]{40})\s+HEAD(?:\x00|\r?\n|$)", body, re.IGNORECASE)
    return head.group(1).lower() if head else ""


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


def find_missing_dependencies(root: Path) -> list[str]:
    """解析 pyproject.toml 的运行时依赖，只返回当前 Python 环境缺失或不满足版本的条目。"""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    project = data.get("project")
    if not isinstance(project, dict):
        return []
    raw_deps = project.get("dependencies")
    if not isinstance(raw_deps, list):
        return []

    try:
        from packaging.requirements import Requirement
    except ImportError:
        Requirement = None  # type: ignore[assignment,misc]

    missing: list[str] = []
    for item in raw_deps:
        spec = str(item or "").strip()
        if not spec:
            continue
        if Requirement is not None:
            try:
                req = Requirement(spec)
            except Exception:
                req = None
            if req is not None:
                if req.marker and not req.marker.evaluate():
                    continue
                try:
                    installed = importlib.metadata.version(req.name)
                except importlib.metadata.PackageNotFoundError:
                    missing.append(spec)
                    continue
                if req.specifier and not req.specifier.contains(installed, prereleases=True):
                    missing.append(spec)
                continue
        match = _DEP_NAME_RE.match(spec)
        if not match:
            continue
        try:
            importlib.metadata.version(match.group(1))
        except importlib.metadata.PackageNotFoundError:
            missing.append(spec)
    return missing


def active_code_root(config: AppConfig) -> Path | None:
    checkout = resolve_checkout(config)
    if checkout:
        path = Path(checkout)
        if (path / "pyproject.toml").is_file():
            return path
    for root in _candidate_roots():
        if (root / "pyproject.toml").is_file():
            return root
    return None


def install_missing_dependencies(root: Path, config: AppConfig | None = None) -> list[str]:
    """只安装缺失的运行时依赖，自动在清华/阿里云镜像、配置代理和官方 PyPI 间快速切换。"""
    missing = find_missing_dependencies(root)
    if not missing:
        return []
    _pip_install(root, config, packages=missing)
    return missing


def _pip_routes(config: AppConfig | None) -> list[tuple[str, list[str], dict[str, str], int]]:
    base_env = {k: v for k, v in os.environ.items() if k not in _PROXY_ENV_KEYS}
    routes: list[tuple[str, list[str], dict[str, str], int]] = []
    tsinghua_label, tsinghua_url, tsinghua_host = _PIP_MIRRORS[0]
    routes.append(
        (
            tsinghua_label,
            ["-i", tsinghua_url, "--trusted-host", tsinghua_host, "--timeout", "15", "--retries", "1"],
            dict(base_env),
            45,
        )
    )
    proxy = _git_proxy(config) if config is not None else ""
    if proxy and proxy.startswith(("http://", "https://")):
        proxy_env = dict(base_env)
        proxy_env["HTTP_PROXY"] = proxy
        proxy_env["HTTPS_PROXY"] = proxy
        routes.append(
            (
                "代理官方 PyPI",
                ["--proxy", proxy, "--timeout", "20", "--retries", "1"],
                proxy_env,
                60,
            )
        )
    aliyun_label, aliyun_url, aliyun_host = _PIP_MIRRORS[1]
    routes.append(
        (
            aliyun_label,
            ["-i", aliyun_url, "--trusted-host", aliyun_host, "--timeout", "15", "--retries", "1"],
            dict(base_env),
            45,
        )
    )
    routes.append(
        (
            "官方 PyPI 直连",
            ["--timeout", "20", "--retries", "1"],
            dict(base_env),
            60,
        )
    )
    return routes


def _pip_install(root: Path, config: AppConfig | None = None, *, packages: list[str] | None = None) -> None:
    targets = find_missing_dependencies(root) if packages is None else list(packages)
    if not targets:
        log.debug("依赖已全部满足，跳过 pip 安装")
        return

    base_cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "--prefer-binary",
    ]
    errors: list[str] = []
    for label, extra_args, env, sub_timeout in _pip_routes(config):
        log.info("正在通过%s安装缺失依赖：%s", label, ", ".join(targets))
        try:
            result = subprocess.run(
                [*base_cmd, *extra_args, *targets],
                check=False,
                capture_output=True,
                text=True,
                timeout=sub_timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            log.warning("%s安装依赖超时（%ds），尝试下一镜像/链路", label, sub_timeout)
            errors.append(f"{label}超时")
            continue
        except OSError as exc:
            errors.append(f"{label}失败：{exc}")
            continue
        if result.returncode == 0:
            importlib.invalidate_caches()
            log.info("通过%s成功安装依赖：%s", label, ", ".join(targets))
            return
        detail = (result.stderr or result.stdout or "安装依赖失败").strip()
        tail = detail.splitlines()[-1] if detail else "安装失败"
        log.warning("%s安装依赖失败：%s", label, tail[:240])
        errors.append(f"{label}：{tail[:160]}")

    summary = "；".join(errors) if errors else "安装依赖失败"
    raise UpdateError(f"安装依赖失败（{', '.join(targets)}）：{summary[-420:]}", transient=True)

from __future__ import annotations

import errno
import os
from pathlib import Path

from ptmanager.paths import safe_parts


class LinkError(Exception):
    pass


def same_inode(left: Path, right: Path) -> bool:
    left_stat = left.stat()
    right_stat = right.stat()
    return left_stat.st_dev == right_stat.st_dev and left_stat.st_ino == right_stat.st_ino


def preview_link(src: Path, dest: Path, anchor: Path) -> str:
    _check_link_inputs(src, dest, anchor)
    if dest.is_symlink():
        raise LinkError(f"目标是符号链接，不覆盖：{dest}")
    if dest.exists():
        if dest.is_file() and same_inode(src, dest):
            return "exists"
        raise LinkError(f"目标已存在且不是同一文件：{dest}")
    return "would_create"


def safe_link(src: Path, dest: Path) -> str:
    if dest.is_symlink():
        raise LinkError(f"目标是符号链接，不覆盖：{dest}")
    if dest.exists():
        if dest.is_file() and same_inode(src, dest):
            return "exists"
        raise LinkError(f"目标已存在且不是同一文件：{dest}")
    if not dest.parent.is_dir():
        raise LinkError(f"目标目录不存在：{dest.parent}")
    if src.stat().st_dev != dest.parent.stat().st_dev:
        raise LinkError(f"不在同一磁盘，无法硬链接：{src} → {dest}")
    try:
        os.link(src, dest)
    except FileExistsError:
        if dest.is_file() and same_inode(src, dest):
            return "exists"
        raise LinkError(f"目标已存在且不是同一文件：{dest}") from None
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise LinkError(f"不在同一磁盘，无法硬链接：{src} → {dest}") from exc
        raise LinkError(f"硬链接失败：{src} → {dest}（{exc.strerror}）") from exc
    return "created"


def place_link(src: Path, dest: Path, anchor: Path, *, dry_run: bool) -> str:
    status = preview_link(src, dest, anchor)
    if dry_run or status == "exists":
        return status
    dest.parent.mkdir(parents=True, exist_ok=True)
    return safe_link(src, dest)


def _check_link_inputs(src: Path, dest: Path, anchor: Path) -> None:
    if src.is_symlink():
        raise LinkError(f"源文件是符号链接：{src}")
    if not src.is_file():
        raise LinkError(f"源文件不存在：{src}")
    if not anchor.is_dir():
        raise LinkError(f"目标目录不存在：{anchor}")
    try:
        relative = dest.resolve().relative_to(anchor.resolve())
    except ValueError as exc:
        raise LinkError(f"目标路径超出目录：{dest}") from exc
    if not relative.parts or safe_parts(relative.parts) is None:
        raise LinkError(f"目标路径不安全：{dest}")
    if src.stat().st_dev != anchor.stat().st_dev:
        raise LinkError(f"不在同一磁盘，无法硬链接：{src} → {anchor}")

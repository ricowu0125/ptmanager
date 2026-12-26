from __future__ import annotations

from dataclasses import dataclass

from ptmanager.models import FileNode
from ptmanager.paths import safe_parts


@dataclass(frozen=True)
class ReseedPlan:
    mode: str
    links: tuple[tuple[str, tuple[str, ...]], ...]
    subpath: str = ""


def plan_match(local_files: list[FileNode], remote_files: list[FileNode]) -> ReseedPlan | None:
    local = _prepare(local_files)
    remote = _prepare(remote_files)
    if not local or not remote:
        return None
    if _covers(local, remote, lambda node: (node.parts, node.size)):
        return ReseedPlan("same_layout", ())

    local_stripped = _strip_root(local)
    remote_ok = _strip_root(remote) is not None
    if local_stripped and not remote_ok:
        if _covers(local_stripped, remote, lambda node: (node.parts, node.size)):
            return ReseedPlan("same_layout", (), subpath=local[0].parts[0])
    if local_stripped and remote_ok:
        mirrored = _mirror(
            local_stripped,
            remote,
            lambda node: (node.parts, node.size),
            lambda node: (node.parts[1:], node.size),
        )
        if mirrored is not None:
            return mirrored

    return _mirror(
        local,
        remote,
        lambda node: (node.parts[-1], node.size),
        lambda node: (node.parts[-1], node.size),
    )


def _prepare(files: list[FileNode]) -> list[FileNode] | None:
    if not files:
        return None
    prepared: list[FileNode] = []
    for node in files:
        parts = safe_parts(node.parts)
        if parts is None or node.size < 0:
            return None
        prepared.append(FileNode(parts, node.size, node.abs_path))
    return prepared


def _strip_root(files: list[FileNode]) -> list[FileNode] | None:
    if any(len(node.parts) < 2 for node in files):
        return None
    roots = {node.parts[0] for node in files}
    if len(roots) != 1:
        return None
    return [FileNode(node.parts[1:], node.size, node.abs_path) for node in files]


def _index(
    files: list[FileNode],
    key_of,
) -> tuple[dict[object, FileNode], set[object]]:
    found: dict[object, FileNode] = {}
    dupes: set[object] = set()
    for node in files:
        key = key_of(node)
        if key is None or key in found or key in dupes:
            dupes.add(key)
            found.pop(key, None)
            continue
        found[key] = node
    return found, dupes


def _covers(local: list[FileNode], remote: list[FileNode], key_of) -> bool:
    found, dupes = _index(local, key_of)
    for node in remote:
        key = key_of(node)
        if key is None or key in dupes or key not in found:
            return False
    return True


def _mirror(local: list[FileNode], remote: list[FileNode], local_key, remote_key) -> ReseedPlan | None:
    found, dupes = _index(local, local_key)
    links: list[tuple[str, tuple[str, ...]]] = []
    used: set[str] = set()
    for node in remote:
        key = remote_key(node)
        src = found.get(key) if key is not None and key not in dupes else None
        if src is None or not src.abs_path or src.abs_path in used:
            return None
        used.add(src.abs_path)
        links.append((src.abs_path, node.parts))
    return ReseedPlan("mirror", tuple(links))

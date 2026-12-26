from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from ptmanager.config import AppConfig, HardlinkRule
from ptmanager.fsutil import LinkError, place_link
from ptmanager.models import RESEED_CATEGORY, RESEED_TAG, StepResult
from ptmanager.paths import in_download_dir, split_rel, split_tags


class HardlinkService:
    def __init__(self, config: AppConfig):
        self.config = config

    def run(self, qb, *, dry_run: bool = False) -> list[StepResult]:
        rules = self.config.hardlink.rules
        if not rules:
            return [
                StepResult(
                    "warn",
                    "还没有硬链接规则。在 config.yaml 的 hardlink.rules 里写上分类和目标目录。",
                )
            ]

        created = exists = failed = skipped = 0
        unmatched: list[str] = []
        missing_roots: set[str] = set()
        results: list[StepResult] = []
        logged = 0
        options = self.config.hardlink

        for torrent in qb.torrents(torrent_filter="completed"):
            if not in_download_dir(
                str(torrent.get("save_path") or ""),
                self.config.paths.qb_prefix,
                self.config.paths.local_prefix,
            ):
                skipped += 1
                continue
            name = str(torrent.get("name") or torrent.get("hash") or "未命名")
            category = str(torrent.get("category") or "")
            tags = set(split_tags(str(torrent.get("tags") or "")))
            if (
                RESEED_TAG in tags
                or category == RESEED_CATEGORY
                or tags.intersection(options.skip_tags)
                or category in set(options.skip_categories)
            ):
                skipped += 1
                continue
            rule = _first_rule(category, tags, rules)
            if rule is None:
                unmatched.append(name)
                continue
            root = Path(rule.dest)
            if not root.is_dir():
                failed += 1
                if str(root) not in missing_roots:
                    missing_roots.add(str(root))
                    results.append(
                        StepResult(
                            "error",
                            f"目标目录不存在：{root}。请先手动建好这个目录，工具不会创建它，以免磁盘没挂载时写到系统盘。",
                        )
                    )
                continue
            try:
                files = qb.files(str(torrent["hash"]))
            except Exception as exc:
                failed += 1
                results.append(StepResult("error", f"《{name}》读取文件列表失败：{exc}"))
                continue
            save_path = str(torrent.get("save_path") or "")
            for item in files:
                if float(item.get("progress") or 0) < 0.999:
                    continue
                parts = split_rel(str(item.get("name") or ""))
                if parts is None:
                    failed += 1
                    results.append(StepResult("error", f"《{name}》包含不安全的路径：{item.get('name')}"))
                    continue
                rel = "/".join(parts)
                if _excluded(rel, options.exclude):
                    continue
                src = Path(save_path, *parts)
                dest = root.joinpath(*parts)
                try:
                    status = place_link(src, dest, root, dry_run=dry_run)
                except LinkError as exc:
                    failed += 1
                    if failed <= 30:
                        results.append(StepResult("error", str(exc)))
                    continue
                if status in {"created", "would_create"}:
                    created += 1
                    if logged < 40:
                        verb = "将硬链接" if dry_run else "硬链接"
                        results.append(StepResult("ok", f"{verb}《{name}》：{src} → {dest}"))
                        logged += 1
                    elif logged == 40:
                        results.append(StepResult("info", "其余硬链接不再逐条列出"))
                        logged += 1
                elif status == "exists":
                    exists += 1

        if unmatched:
            preview = "、".join(unmatched[:5])
            extra = f" 等 {len(unmatched)} 个" if len(unmatched) > 5 else ""
            results.append(StepResult("info", f"没有匹配规则：{preview}{extra}"))
        verb_new = "将新建" if dry_run else "新建"
        bits = [f"{verb_new} {created}", f"已存在 {exists}"]
        if failed:
            bits.append(f"失败 {failed}")
        if skipped:
            bits.append(f"跳过 {skipped}")
        prefix = "硬链接预览" if dry_run else "硬链接完成"
        results.append(
            StepResult(
                "info",
                prefix + "：" + "，".join(bits) + "。下载目录里的文件保持原样，做种不受影响。",
            )
        )
        return results


def _first_rule(category: str, tags: set[str], rules: list[HardlinkRule]) -> HardlinkRule | None:
    for rule in rules:
        categories = rule.categories or ["*"]
        if "*" not in categories and category not in categories:
            continue
        if set(rule.tags).issubset(tags):
            return rule
    return None


def _excluded(rel: str, patterns: list[str]) -> bool:
    base = rel.rsplit("/", 1)[-1]
    for pattern in patterns:
        if fnmatch(base, pattern) or fnmatch(rel, pattern):
            return True
        if fnmatch(base.lower(), pattern.lower()) or fnmatch(rel.lower(), pattern.lower()):
            return True
    return False

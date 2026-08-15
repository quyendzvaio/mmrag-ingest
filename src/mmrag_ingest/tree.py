from __future__ import annotations

import fnmatch
from urllib.parse import urlparse

from .config import SiteConfig, TreeRule
from .models import TreeAssignment


def _matches(url: str, patterns: tuple[str, ...]) -> bool:
    path = urlparse(url).path.rstrip("/") or "/"
    return any(
        fnmatch.fnmatch(url, pattern)
        or fnmatch.fnmatch(path, pattern)
        or path == pattern.rstrip("/")
        or path.startswith(pattern.rstrip("/") + "/")
        for pattern in patterns
    )


class TreeAssigner:
    def __init__(self, config: SiteConfig):
        self.rules = tuple(sorted(config.trees, key=lambda rule: rule.priority, reverse=True))

    def assign(self, url: str, breadcrumb: tuple[str, ...] = ()) -> TreeAssignment:
        primary: TreeRule | None = None
        reason = "fallback"
        for rule in self.rules:
            if _matches(url, rule.roots + rule.include):
                primary, reason = rule, "explicit-rule"
                break
            if breadcrumb and any(rule.label.casefold() in item.casefold() for item in breadcrumb):
                primary, reason = rule, "breadcrumb"
                break

        cross = tuple(
            rule.tree_id
            for rule in self.rules
            if rule is not primary and _matches(url, rule.cross_include)
        )
        if primary is None:
            return TreeAssignment("unclassified", cross, reason=reason)

        subtree = ""
        for subtree_id, patterns in primary.subtrees.items():
            if _matches(url, patterns):
                subtree = f"{primary.tree_id}/{subtree_id}"
                break
        return TreeAssignment(primary.tree_id, cross, subtree, reason)

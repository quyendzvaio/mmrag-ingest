from __future__ import annotations

import argparse
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from lxml import html

from .config import SiteConfig, TreeRule
from .engine import IngestionEngine
from .models import AuthorizationStatus, IdentityLinkStatus, PersonRecord


def _print(value) -> None:
    if isinstance(value, Path):
        value = {"path": str(value)}
    elif isinstance(value, list) and value and hasattr(value[0], "__dict__"):
        value = [item.__dict__ for item in value]
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _site_config(args) -> Path:
    direct = getattr(args, "config", None)
    if direct:
        return Path(direct)
    site = getattr(args, "site", None)
    if not site:
        raise SystemExit("Provide --site or --config")
    path = Path("sites") / f"{site}.yaml"
    if not path.exists():
        raise SystemExit(f"Config not found: {path}")
    return path


def _engine(args) -> IngestionEngine:
    return IngestionEngine.from_config(_site_config(args))


def command_init(args) -> None:
    config = SiteConfig.propose(args.root_url, args.data_dir)
    parsed = urlparse(args.root_url)
    root_path = parsed.path.rstrip("/")
    proposed: dict[str, str] = {}
    try:
        response = httpx.get(args.root_url, timeout=20, follow_redirects=True)
        document = html.fromstring(response.text, base_url=args.root_url)
        base_parts = [part for part in root_path.split("/") if part]
        for href in document.xpath("//a[@href]/@href"):
            target = urlparse(str(httpx.URL(args.root_url).join(href)))
            if target.hostname != parsed.hostname:
                continue
            parts = [part for part in target.path.split("/") if part]
            if parts[: len(base_parts)] != base_parts or len(parts) <= len(base_parts):
                continue
            slug = parts[len(base_parts)]
            if slug in {"tags", "search", "media", "dnn", "content"}:
                continue
            tree_id = re.sub(r"[^a-z0-9_]+", "_", slug.casefold().replace("-", "_"))
            if tree_id:
                proposed.setdefault(tree_id, "/" + "/".join(parts[: len(base_parts) + 1]))
    except (httpx.HTTPError, ValueError):
        pass
    config.trees = tuple(
        TreeRule(tree_id, tree_id.replace("_", " ").title(), roots=(path,), priority=10)
        for tree_id, path in sorted(proposed.items())
    ) or (TreeRule("root", "Root", roots=(root_path or "/",), priority=0),)
    output = Path(args.output or f"sites/{config.site_id}.yaml")
    config.dump(output)
    _print({"config": str(output), "note": "Review tree rules before the first full sync."})


def command_discover(args) -> None:
    _print(_engine(args).discover())


def command_sync(args) -> None:
    _print(_engine(args).sync())


def command_export(args) -> None:
    _print(_engine(args).export_tree(args.tree, args.format))


def command_validate(args) -> None:
    issues = _engine(args).validate(pull_models=args.pull_models)
    _print({"valid": not issues, "issues": issues})
    if issues:
        raise SystemExit(2)


def command_status(args) -> None:
    _print(_engine(args).status())


def command_search(args) -> None:
    _print(_engine(args).search(args.query, tree_ids=tuple(args.tree), limit=args.limit))


def command_register_person(args) -> None:
    status = (
        AuthorizationStatus.AUTHORIZED
        if args.authorization_evidence
        else AuthorizationStatus.PENDING
    )
    person = PersonRecord(
        person_id=args.person_id or uuid.uuid4().hex,
        display_name=args.name,
        source_profile_url=args.profile_url,
        public_role=args.role,
        authorization_status=status,
        authorization_scope=args.scope,
        authorization_evidence=args.authorization_evidence or "",
        approved_by=args.actor if status is AuthorizationStatus.AUTHORIZED else None,
        approved_at=datetime.now(timezone.utc)
        if status is AuthorizationStatus.AUTHORIZED
        else None,
    )
    _engine(args).register_person(person, args.actor)
    _print({"person_id": person.person_id, "authorization_status": status.value})


def command_review_identity(args) -> None:
    _engine(args).review_identity(args.link_id, IdentityLinkStatus(args.status), args.reviewer)
    _print({"link_id": args.link_id, "status": args.status})


def command_revoke_person(args) -> None:
    _engine(args).revoke_person(args.person_id, args.actor)
    _print({"person_id": args.person_id, "status": "revoked"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mmrag-ingest", description="Tree-aware incremental multimodal ingestion"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    initialize = subparsers.add_parser("init")
    initialize.add_argument("root_url")
    initialize.add_argument("--output")
    initialize.add_argument("--data-dir", default="data")
    initialize.set_defaults(func=command_init)

    for name, function in (
        ("discover", command_discover),
        ("sync", command_sync),
        ("validate", command_validate),
        ("status", command_status),
    ):
        command = subparsers.add_parser(name)
        command.add_argument("--site")
        command.add_argument("--config")
        if name == "validate":
            command.add_argument("--pull-models", action="store_true")
        command.set_defaults(func=function)

    export = subparsers.add_parser("export-tree")
    export.add_argument("--site")
    export.add_argument("--config")
    export.add_argument("--tree", required=True)
    export.add_argument("--format", default="pdf", choices=("pdf",))
    export.set_defaults(func=command_export)

    search = subparsers.add_parser("search")
    search.add_argument("--site")
    search.add_argument("--config")
    search.add_argument("--query", required=True)
    search.add_argument("--tree", action="append", required=True)
    search.add_argument("--limit", type=int, default=10)
    search.set_defaults(func=command_search)

    register = subparsers.add_parser(
        "person-register", help="Add a person to the closed-set authorized registry"
    )
    register.add_argument("--site")
    register.add_argument("--config")
    register.add_argument("--person-id")
    register.add_argument("--name", required=True)
    register.add_argument("--profile-url", required=True)
    register.add_argument("--role", default="")
    register.add_argument("--scope", default="")
    register.add_argument("--authorization-evidence")
    register.add_argument("--actor", required=True)
    register.set_defaults(func=command_register_person)

    review = subparsers.add_parser("identity-review", help="Confirm or reject a machine candidate")
    review.add_argument("--site")
    review.add_argument("--config")
    review.add_argument("--link-id", required=True)
    review.add_argument("--status", choices=("confirmed", "rejected"), required=True)
    review.add_argument("--reviewer", required=True)
    review.set_defaults(func=command_review_identity)

    revoke = subparsers.add_parser("person-revoke")
    revoke.add_argument("--site")
    revoke.add_argument("--config")
    revoke.add_argument("--person-id", required=True)
    revoke.add_argument("--actor", required=True)
    revoke.set_defaults(func=command_revoke_person)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import (
    AuthorizationStatus,
    EventRecord,
    FaceObservation,
    IdentityLink,
    IdentityLinkStatus,
    PageState,
    PersonRecord,
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class StateStore:
    """SQLite state boundary; biometric templates are deliberately not stored here."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._local = threading.local()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS pages (
          page_id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL DEFAULT '',
          primary_tree_id TEXT NOT NULL, cross_tree_ids TEXT NOT NULL DEFAULT '[]',
          subtree_path TEXT NOT NULL DEFAULT '', content_hash TEXT, published_at TEXT,
          state TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, miss_count INTEGER NOT NULL DEFAULT 0,
          first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, parent_url TEXT, depth INTEGER NOT NULL DEFAULT 0,
          artifact_dir TEXT
        );
        CREATE TABLE IF NOT EXISTS edges (
          source_url TEXT NOT NULL, target_url TEXT NOT NULL, last_seen TEXT NOT NULL,
          PRIMARY KEY(source_url, target_url)
        );
        CREATE TABLE IF NOT EXISTS frontier (
          url TEXT PRIMARY KEY, parent_url TEXT, depth INTEGER NOT NULL, source TEXT NOT NULL,
          status TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
          run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, report_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chunks (
          block_id TEXT PRIMARY KEY, page_id TEXT NOT NULL, page_version TEXT NOT NULL,
          tree_id TEXT NOT NULL, modality TEXT NOT NULL, text TEXT NOT NULL, payload_json TEXT NOT NULL,
          text_vector TEXT, image_vector TEXT, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS chunks_filter ON chunks(tree_id, active);
        CREATE TABLE IF NOT EXISTS processor_cache (
          cache_key TEXT PRIMARY KEY, result_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS people (
          person_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, source_profile_url TEXT NOT NULL,
          public_role TEXT NOT NULL DEFAULT '', authorization_status TEXT NOT NULL,
          authorization_scope TEXT NOT NULL DEFAULT '', authorization_evidence TEXT NOT NULL DEFAULT '',
          approved_by TEXT, approved_at TEXT, revoked_at TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
          event_id TEXT PRIMARY KEY, title TEXT NOT NULL, source_url TEXT NOT NULL,
          tree_id TEXT NOT NULL, page_id TEXT NOT NULL, page_version TEXT NOT NULL,
          occurred_at TEXT, location TEXT NOT NULL DEFAULT '', image_asset_ids TEXT NOT NULL DEFAULT '[]',
          active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS assets (
          asset_id TEXT PRIMARY KEY, source_url TEXT NOT NULL, sha256 TEXT NOT NULL,
          object_path TEXT NOT NULL, mime_type TEXT NOT NULL, etag TEXT, last_modified TEXT,
          active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS page_assets (
          page_id TEXT NOT NULL, page_version TEXT NOT NULL, event_id TEXT,
          asset_id TEXT NOT NULL, source_url TEXT, etag TEXT, last_modified TEXT,
          active INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(page_id,page_version,asset_id)
        );
        CREATE TABLE IF NOT EXISTS face_observations (
          observation_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL, source_url TEXT NOT NULL,
          page_id TEXT NOT NULL, page_version TEXT NOT NULL, event_id TEXT,
          bbox TEXT NOT NULL, anonymous_cluster_id TEXT, quality REAL NOT NULL,
          template_ref TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS identity_links (
          link_id TEXT PRIMARY KEY, observation_id TEXT NOT NULL, person_id TEXT NOT NULL,
          evidence_source TEXT NOT NULL, status TEXT NOT NULL, confidence REAL,
          reviewed_by TEXT, reviewed_at TEXT, active INTEGER NOT NULL DEFAULT 1,
          FOREIGN KEY(observation_id) REFERENCES face_observations(observation_id),
          FOREIGN KEY(person_id) REFERENCES people(person_id)
        );
        CREATE TABLE IF NOT EXISTS audit_log (
          audit_id TEXT PRIMARY KEY, action TEXT NOT NULL, actor TEXT NOT NULL,
          subject_type TEXT NOT NULL, subject_id TEXT NOT NULL, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        """
        with self._connect() as connection:
            connection.executescript(schema)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(assets)")}
            if "etag" not in columns:
                connection.execute("ALTER TABLE assets ADD COLUMN etag TEXT")
            if "last_modified" not in columns:
                connection.execute("ALTER TABLE assets ADD COLUMN last_modified TEXT")
            page_asset_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(page_assets)")
            }
            if "source_url" not in page_asset_columns:
                connection.execute("ALTER TABLE page_assets ADD COLUMN source_url TEXT")
            if "etag" not in page_asset_columns:
                connection.execute("ALTER TABLE page_assets ADD COLUMN etag TEXT")
            if "last_modified" not in page_asset_columns:
                connection.execute("ALTER TABLE page_assets ADD COLUMN last_modified TEXT")

    def page_by_url(self, url: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM pages WHERE url=?", (url,)).fetchone()
        return dict(row) if row else None

    def pages(self, active_only: bool = False, tree_id: str | None = None) -> list[dict[str, Any]]:
        clauses, values = [], []
        if active_only:
            clauses.append("active=1")
        if tree_id:
            clauses.append("primary_tree_id=?")
            values.append(tree_id)
        sql = "SELECT * FROM pages" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        with self._connect() as db:
            return [dict(row) for row in db.execute(sql, values).fetchall()]

    def upsert_page(self, **page: Any) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as db:
            db.execute(
                """INSERT INTO pages(page_id,url,title,primary_tree_id,cross_tree_ids,subtree_path,
                content_hash,published_at,state,active,miss_count,first_seen,last_seen,parent_url,depth,artifact_dir)
                VALUES(:page_id,:url,:title,:primary_tree_id,:cross_tree_ids,:subtree_path,:content_hash,
                :published_at,:state,:active,0,:first_seen,:last_seen,:parent_url,:depth,:artifact_dir)
                ON CONFLICT(page_id) DO UPDATE SET url=excluded.url,title=excluded.title,
                primary_tree_id=excluded.primary_tree_id,cross_tree_ids=excluded.cross_tree_ids,
                subtree_path=excluded.subtree_path,content_hash=excluded.content_hash,
                published_at=excluded.published_at,state=excluded.state,active=excluded.active,
                miss_count=0,last_seen=excluded.last_seen,parent_url=excluded.parent_url,
                depth=excluded.depth,artifact_dir=excluded.artifact_dir""",
                {
                    **page,
                    "cross_tree_ids": json.dumps(page.get("cross_tree_ids", [])),
                    "first_seen": page.get("first_seen", now),
                    "last_seen": now,
                    "active": int(page.get("active", True)),
                },
            )

    def record_edge(self, source: str, target: str) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO edges VALUES(?,?,?) ON CONFLICT(source_url,target_url) DO UPDATE SET last_seen=excluded.last_seen",
                (source, target, datetime.now(timezone.utc).isoformat()),
            )

    def frontier_upsert(
        self, url: str, parent_url: str | None, depth: int, source: str, status: str
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as db:
            db.execute(
                """INSERT INTO frontier VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(url) DO UPDATE SET parent_url=excluded.parent_url,depth=excluded.depth,
                source=excluded.source,status=excluded.status,last_seen=excluded.last_seen""",
                (url, parent_url, depth, source, status, now, now),
            )

    def pending_frontier(self, limit: int) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM frontier WHERE status='pending' ORDER BY depth,last_seen LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_missing_except(self, seen_urls: set[str], threshold: int) -> tuple[int, int]:
        missing = tombstoned = 0
        with self.transaction() as db:
            for row in db.execute(
                "SELECT page_id,url,miss_count FROM pages WHERE active=1"
            ).fetchall():
                if row["url"] in seen_urls:
                    continue
                count = row["miss_count"] + 1
                state = (
                    PageState.TOMBSTONED.value if count >= threshold else PageState.MISSING.value
                )
                active = 0 if count >= threshold else 1
                db.execute(
                    "UPDATE pages SET miss_count=?,state=?,active=? WHERE page_id=?",
                    (count, state, active, row["page_id"]),
                )
                if active:
                    missing += 1
                else:
                    tombstoned += 1
                    db.execute("UPDATE chunks SET active=0 WHERE page_id=?", (row["page_id"],))
        return missing, tombstoned

    def replace_chunks(self, page_id: str, rows: list[dict[str, Any]]) -> None:
        with self.transaction() as db:
            db.execute("UPDATE chunks SET active=0 WHERE page_id=?", (page_id,))
            for row in rows:
                db.execute(
                    """INSERT OR REPLACE INTO chunks(block_id,page_id,page_version,tree_id,modality,text,
                    payload_json,text_vector,image_vector,active) VALUES(?,?,?,?,?,?,?,?,?,1)""",
                    (
                        row["block_id"],
                        page_id,
                        row["page_version"],
                        row["tree_id"],
                        row["modality"],
                        row["text"],
                        json.dumps(row["payload"], ensure_ascii=False),
                        json.dumps(row.get("text_vector")),
                        json.dumps(row.get("image_vector")),
                    ),
                )

    def searchable_chunks(self, tree_ids: tuple[str, ...]) -> list[dict[str, Any]]:
        if not tree_ids:
            raise ValueError("At least one tree_id is required")
        placeholders = ",".join("?" for _ in tree_ids)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT * FROM chunks WHERE active=1 AND tree_id IN ({placeholders})", tree_ids
            ).fetchall()
        return [dict(row) for row in rows]

    def cache_get(self, key: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT result_json FROM processor_cache WHERE cache_key=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def cache_put(self, key: str, value: dict[str, Any]) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO processor_cache VALUES(?,?,?)",
                (
                    key,
                    json.dumps(value, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def save_run(self, report: dict[str, Any]) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES(?,?,?,?)",
                (
                    report["run_id"],
                    report["started_at"],
                    report.get("finished_at"),
                    json.dumps(report, ensure_ascii=False),
                ),
            )

    def latest_run(self) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT report_json FROM runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return json.loads(row[0]) if row else None

    def upsert_event(self, event: EventRecord) -> None:
        with self.transaction() as db:
            db.execute("UPDATE events SET active=0 WHERE page_id=?", (event.page_id,))
            db.execute(
                """INSERT OR REPLACE INTO events VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    event.event_id,
                    event.title,
                    event.source_url,
                    event.tree_id,
                    event.page_id,
                    event.page_version,
                    _iso(event.occurred_at),
                    event.location,
                    json.dumps(event.image_asset_ids),
                    int(event.active),
                ),
            )

    def upsert_asset(
        self,
        asset_id: str,
        source_url: str,
        sha256: str,
        object_path: str,
        mime_type: str,
        page_id: str,
        page_version: str,
        event_id: str | None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        with self.transaction() as db:
            db.execute(
                """INSERT INTO assets(asset_id,source_url,sha256,object_path,mime_type,etag,last_modified,active)
                VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(asset_id) DO UPDATE SET source_url=excluded.source_url,
                sha256=excluded.sha256,object_path=excluded.object_path,mime_type=excluded.mime_type,
                etag=excluded.etag,last_modified=excluded.last_modified,active=1""",
                (asset_id, source_url, sha256, object_path, mime_type, etag, last_modified),
            )
            db.execute(
                """INSERT OR REPLACE INTO page_assets
                (page_id,page_version,event_id,asset_id,source_url,etag,last_modified,active)
                VALUES(?,?,?,?,?,?,?,1)""",
                (page_id, page_version, event_id, asset_id, source_url, etag, last_modified),
            )

    def asset_fingerprints_for_page(self, page_id: str) -> dict[str, dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT pa.source_url,a.sha256,pa.etag,pa.last_modified FROM pages p
                JOIN page_assets pa ON pa.page_id=p.page_id AND pa.page_version=p.content_hash
                JOIN assets a ON a.asset_id=pa.asset_id WHERE p.page_id=? AND pa.active=1 AND a.active=1""",
                (page_id,),
            ).fetchall()
        return {row["source_url"]: dict(row) for row in rows}

    def register_person(self, person: PersonRecord, actor: str) -> None:
        if (
            person.authorization_status is AuthorizationStatus.AUTHORIZED
            and not person.authorization_evidence
        ):
            raise ValueError("Authorized people require authorization_evidence")
        with self.transaction() as db:
            db.execute(
                """INSERT OR REPLACE INTO people VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    person.person_id,
                    person.display_name,
                    person.source_profile_url,
                    person.public_role,
                    person.authorization_status.value,
                    person.authorization_scope,
                    person.authorization_evidence,
                    person.approved_by,
                    _iso(person.approved_at),
                    _iso(person.revoked_at),
                ),
            )
        self.audit(
            "person.register",
            actor,
            "person",
            person.person_id,
            {"status": person.authorization_status.value},
        )

    def add_face_observation(self, observation: FaceObservation) -> None:
        with self.transaction() as db:
            db.execute(
                """INSERT OR REPLACE INTO face_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    observation.observation_id,
                    observation.asset_id,
                    observation.source_url,
                    observation.page_id,
                    observation.page_version,
                    observation.event_id,
                    json.dumps(observation.bbox),
                    observation.anonymous_cluster_id,
                    observation.quality,
                    observation.template_ref,
                    int(observation.active),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def create_identity_candidate(self, link: IdentityLink, actor: str) -> None:
        with self.transaction() as db:
            person = db.execute(
                "SELECT authorization_status FROM people WHERE person_id=?", (link.person_id,)
            ).fetchone()
            if not person or person[0] != AuthorizationStatus.AUTHORIZED.value:
                raise PermissionError("Person is not in the authorized identity registry")
            observation = db.execute(
                "SELECT active FROM face_observations WHERE observation_id=?",
                (link.observation_id,),
            ).fetchone()
            if not observation or not observation[0]:
                raise ValueError("Face observation is not active")
            link.status = IdentityLinkStatus.CANDIDATE
            db.execute(
                "INSERT OR REPLACE INTO identity_links VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    link.link_id,
                    link.observation_id,
                    link.person_id,
                    link.evidence_source,
                    link.status.value,
                    link.confidence,
                    None,
                    None,
                    1,
                ),
            )
        self.audit(
            "identity.candidate",
            actor,
            "identity_link",
            link.link_id,
            {"person_id": link.person_id},
        )

    def review_identity(self, link_id: str, status: IdentityLinkStatus, reviewer: str) -> None:
        if status not in (IdentityLinkStatus.CONFIRMED, IdentityLinkStatus.REJECTED):
            raise ValueError("Review status must be confirmed or rejected")
        with self.transaction() as db:
            row = db.execute(
                """SELECT p.authorization_status,i.active,f.active FROM identity_links i
                JOIN people p ON p.person_id=i.person_id
                JOIN face_observations f ON f.observation_id=i.observation_id WHERE i.link_id=?""",
                (link_id,),
            ).fetchone()
            if (
                not row
                or row[0] != AuthorizationStatus.AUTHORIZED.value
                or not row[1]
                or not row[2]
            ):
                raise PermissionError(
                    "An active observation, link and authorized person are required"
                )
            db.execute(
                "UPDATE identity_links SET status=?,reviewed_by=?,reviewed_at=?,active=1 WHERE link_id=?",
                (status.value, reviewer, datetime.now(timezone.utc).isoformat(), link_id),
            )
        self.audit("identity.review", reviewer, "identity_link", link_id, {"status": status.value})

    def public_identities_for_event(
        self, event_id: str, actor: str = "public"
    ) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT DISTINCT p.person_id,p.display_name,p.public_role,p.source_profile_url
                FROM identity_links i JOIN people p ON p.person_id=i.person_id
                JOIN face_observations f ON f.observation_id=i.observation_id
                WHERE f.event_id=? AND f.active=1 AND i.active=1 AND i.status='confirmed'
                AND p.authorization_status='authorized'""",
                (event_id,),
            ).fetchall()
        self.audit("identity.view", actor, "event", event_id, {"count": len(rows)})
        return [dict(row) for row in rows]

    def event_images(self, query: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT e.event_id,e.title,e.source_url AS page_url,e.tree_id,e.occurred_at,e.location,
                    a.asset_id,pa.source_url AS image_url,a.mime_type
                    FROM events e JOIN page_assets pa ON pa.event_id=e.event_id AND pa.page_version=e.page_version
                    JOIN assets a ON a.asset_id=pa.asset_id
                    WHERE e.active=1 AND pa.active=1 AND a.active=1 AND (e.event_id=? OR e.title LIKE ?)""",
                (query, f"%{query}%"),
            ).fetchall()
        return [dict(row) for row in rows]

    def confirmed_images_for_person(
        self, person_id: str, actor: str = "public"
    ) -> list[dict[str, Any]]:
        with self._connect() as db:
            person = db.execute(
                "SELECT authorization_status FROM people WHERE person_id=?", (person_id,)
            ).fetchone()
            if not person or person[0] != AuthorizationStatus.AUTHORIZED.value:
                rows = []
            else:
                rows = db.execute(
                    """SELECT DISTINCT f.asset_id,f.source_url,f.event_id,e.title AS event_title
                    FROM identity_links i JOIN face_observations f ON f.observation_id=i.observation_id
                    LEFT JOIN events e ON e.event_id=f.event_id
                    WHERE i.person_id=? AND i.status='confirmed' AND i.active=1 AND f.active=1""",
                    (person_id,),
                ).fetchall()
        self.audit("identity.view", actor, "person", person_id, {"count": len(rows)})
        return [dict(row) for row in rows]

    def identity_review_queue(self, actor: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""SELECT i.link_id,i.person_id,p.display_name,i.observation_id,i.evidence_source,
                i.confidence,f.source_url,f.event_id FROM identity_links i
                JOIN people p ON p.person_id=i.person_id JOIN face_observations f ON f.observation_id=i.observation_id
                WHERE i.status='candidate' AND p.authorization_status='authorized'""").fetchall()
        self.audit(
            "identity.queue_view", actor, "identity_queue", "candidate", {"count": len(rows)}
        )
        return [dict(row) for row in rows]

    def invalidate_page_identities(self, page_id: str, actor: str = "system") -> None:
        with self.transaction() as db:
            ids = [
                row[0]
                for row in db.execute(
                    "SELECT observation_id FROM face_observations WHERE page_id=? AND active=1",
                    (page_id,),
                )
            ]
            db.execute("UPDATE face_observations SET active=0 WHERE page_id=?", (page_id,))
            for observation_id in ids:
                db.execute(
                    "UPDATE identity_links SET active=0,status='candidate',reviewed_by=NULL,reviewed_at=NULL WHERE observation_id=?",
                    (observation_id,),
                )
        if ids:
            self.audit(
                "identity.invalidate_page", actor, "page", page_id, {"observations": len(ids)}
            )

    def revoke_person(self, person_id: str, actor: str) -> list[str]:
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as db:
            db.execute(
                "UPDATE people SET authorization_status='revoked',revoked_at=? WHERE person_id=?",
                (now, person_id),
            )
            refs = [
                row[0]
                for row in db.execute(
                    """SELECT DISTINCT f.template_ref FROM face_observations f JOIN identity_links i ON i.observation_id=f.observation_id WHERE i.person_id=? AND f.template_ref IS NOT NULL""",
                    (person_id,),
                )
            ]
            db.execute("UPDATE identity_links SET active=0 WHERE person_id=?", (person_id,))
            db.execute(
                """UPDATE face_observations SET anonymous_cluster_id=NULL,template_ref=NULL
                WHERE observation_id IN (SELECT observation_id FROM identity_links WHERE person_id=?)""",
                (person_id,),
            )
        self.audit(
            "person.revoke", actor, "person", person_id, {"deleted_template_refs": len(refs)}
        )
        return refs

    def expire_observations(self, retention_days: int) -> list[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        with self.transaction() as db:
            refs = [
                row[0]
                for row in db.execute(
                    "SELECT template_ref FROM face_observations WHERE created_at<? AND template_ref IS NOT NULL",
                    (cutoff,),
                )
            ]
            db.execute(
                "UPDATE face_observations SET active=0,template_ref=NULL,anonymous_cluster_id=NULL WHERE created_at<?",
                (cutoff,),
            )
        return refs

    def audit(
        self, action: str, actor: str, subject_type: str, subject_id: str, detail: dict[str, Any]
    ) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO audit_log VALUES(?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    action,
                    actor,
                    subject_type,
                    subject_id,
                    json.dumps(detail, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

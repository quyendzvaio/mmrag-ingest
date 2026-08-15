use anyhow::{Context, Result};
use chrono::{Duration, Utc};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::Digest;
use std::{
    path::Path,
    sync::{Arc, Mutex},
};

#[derive(Clone)]
pub struct StateStore {
    connection: Arc<Mutex<Connection>>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Job {
    pub job_id: String,
    pub operation: String,
    pub artifact_uri: String,
    pub artifact_sha256: String,
    pub processor_id: String,
    pub model_version: String,
    pub prompt_version: String,
    pub options_hash: String,
    pub options: Value,
    pub status: String,
    pub attempts: usize,
}

type LeasedJobRow = (
    String,
    String,
    String,
    String,
    String,
    String,
    String,
    String,
    String,
    String,
    usize,
);

impl StateStore {
    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let connection = Connection::open(path)?;
        connection.pragma_update(None, "foreign_keys", "ON")?;
        connection.pragma_update(None, "journal_mode", "WAL")?;
        connection.pragma_update(None, "synchronous", "NORMAL")?;
        connection.execute_batch(SCHEMA)?;
        migrate_jobs_v2(&connection)?;
        Ok(Self {
            connection: Arc::new(Mutex::new(connection)),
        })
    }
    fn db(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.connection
            .lock()
            .map_err(|_| anyhow::anyhow!("state mutex poisoned"))
    }

    pub fn upsert_frontier(
        &self,
        url: &str,
        parent: Option<&str>,
        depth: usize,
        source: &str,
        status: &str,
    ) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        self.db()?.execute("INSERT INTO frontier(url,parent_url,depth,source,status,first_seen,last_seen) VALUES(?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET parent_url=excluded.parent_url,depth=excluded.depth,source=excluded.source,status=excluded.status,last_seen=excluded.last_seen", params![url,parent,depth,source,status,now,now])?;
        Ok(())
    }
    pub fn record_edges(&self, edges: &[(String, String)]) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        let mut db = self.db()?;
        let tx = db.transaction()?;
        {
            let mut statement = tx.prepare("INSERT INTO edges(source_url,target_url,last_seen) VALUES(?,?,?) ON CONFLICT(source_url,target_url) DO UPDATE SET last_seen=excluded.last_seen")?;
            for (a, b) in edges {
                statement.execute(params![a, b, now])?;
            }
        }
        tx.commit()?;
        Ok(())
    }
    #[allow(clippy::too_many_arguments)]
    pub fn upsert_page(
        &self,
        page_id: &str,
        url: &str,
        title: &str,
        tree_id: &str,
        cross_tree_ids: &[String],
        subtree: &str,
        hash: Option<&str>,
        published: Option<&str>,
        state: &str,
        active: bool,
        parent: Option<&str>,
        depth: usize,
        artifact_dir: Option<&str>,
    ) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        self.db()?.execute("INSERT INTO pages(page_id,url,title,primary_tree_id,cross_tree_ids,subtree_path,content_hash,published_at,state,active,miss_count,first_seen,last_seen,parent_url,depth,artifact_dir) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?) ON CONFLICT(page_id) DO UPDATE SET url=excluded.url,title=excluded.title,primary_tree_id=excluded.primary_tree_id,cross_tree_ids=excluded.cross_tree_ids,subtree_path=excluded.subtree_path,content_hash=excluded.content_hash,published_at=excluded.published_at,state=excluded.state,active=excluded.active,miss_count=0,last_seen=excluded.last_seen,parent_url=excluded.parent_url,depth=excluded.depth,artifact_dir=excluded.artifact_dir", params![page_id,url,title,tree_id,serde_json::to_string(cross_tree_ids)?,subtree,hash,published,state,active as i32,now,now,parent,depth,artifact_dir])?;
        Ok(())
    }
    pub fn page(&self, url: &str) -> Result<Option<Value>> {
        self.db()?.query_row("SELECT json_object('page_id',page_id,'url',url,'title',title,'primary_tree_id',primary_tree_id,'content_hash',content_hash,'published_at',published_at,'state',state,'active',active,'first_seen',first_seen,'artifact_dir',artifact_dir) FROM pages WHERE url=?", [url], |r| r.get::<_,String>(0)).optional()?.map(|s| serde_json::from_str(&s).context("invalid page JSON")).transpose()
    }
    pub fn active_pages(&self, tree: Option<&str>) -> Result<Vec<Value>> {
        let db = self.db()?;
        let mut values = Vec::new();
        let sql = if tree.is_some() {
            "SELECT json_object('page_id',page_id,'url',url,'title',title,'primary_tree_id',primary_tree_id,'content_hash',content_hash,'state',state,'active',active,'depth',depth,'artifact_dir',artifact_dir) FROM pages WHERE active=1 AND primary_tree_id=? ORDER BY depth,url"
        } else {
            "SELECT json_object('page_id',page_id,'url',url,'title',title,'primary_tree_id',primary_tree_id,'content_hash',content_hash,'state',state,'active',active,'depth',depth,'artifact_dir',artifact_dir) FROM pages WHERE active=1 ORDER BY depth,url"
        };
        let mut stmt = db.prepare(sql)?;
        let mut rows = if let Some(t) = tree {
            stmt.query([t])?
        } else {
            stmt.query([])?
        };
        while let Some(row) = rows.next()? {
            values.push(serde_json::from_str(&row.get::<_, String>(0)?)?);
        }
        Ok(values)
    }
    pub fn replace_chunks(&self, page_id: &str, rows: &[Value]) -> Result<()> {
        let mut db = self.db()?;
        let tx = db.transaction()?;
        tx.execute("UPDATE chunks SET active=0 WHERE page_id=?", [page_id])?;
        {
            let mut stmt=tx.prepare("INSERT OR REPLACE INTO chunks(block_id,page_id,page_version,tree_id,modality,text,payload_json,text_vector,image_vector,active) VALUES(?,?,?,?,?,?,?,NULL,NULL,1)")?;
            for row in rows {
                stmt.execute(params![
                    row["block_id"].as_str(),
                    page_id,
                    row["page_version"].as_str(),
                    row["tree_id"].as_str(),
                    row["modality"].as_str(),
                    row["text"].as_str(),
                    serde_json::to_string(&row["payload"])?
                ])?;
            }
        }
        tx.commit()?;
        Ok(())
    }
    #[allow(clippy::too_many_arguments)]
    pub fn upsert_asset(
        &self,
        asset_id: &str,
        source_url: &str,
        sha256: &str,
        object_path: &str,
        mime_type: &str,
        page_id: &str,
        page_version: &str,
        event_id: Option<&str>,
        etag: Option<&str>,
        last_modified: Option<&str>,
    ) -> Result<()> {
        let mut db = self.db()?;
        let tx = db.transaction()?;
        tx.execute(
            "INSERT INTO assets(asset_id,source_url,sha256,object_path,mime_type,etag,last_modified,active) VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(asset_id) DO UPDATE SET source_url=excluded.source_url,sha256=excluded.sha256,object_path=excluded.object_path,mime_type=excluded.mime_type,etag=excluded.etag,last_modified=excluded.last_modified,active=1",
            params![asset_id, source_url, sha256, object_path, mime_type, etag, last_modified],
        )?;
        tx.execute(
            "INSERT INTO page_assets(page_id,page_version,event_id,asset_id,source_url,etag,last_modified,active) VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(page_id,page_version,asset_id) DO UPDATE SET event_id=excluded.event_id,source_url=excluded.source_url,etag=excluded.etag,last_modified=excluded.last_modified,active=1",
            params![page_id, page_version, event_id, asset_id, source_url, etag, last_modified],
        )?;
        tx.commit()?;
        Ok(())
    }
    pub fn invalidate_page_relations(&self, page_id: &str) -> Result<()> {
        let mut db = self.db()?;
        let tx = db.transaction()?;
        tx.execute("UPDATE page_assets SET active=0 WHERE page_id=?", [page_id])?;
        tx.execute("UPDATE events SET active=0 WHERE page_id=?", [page_id])?;
        tx.execute(
            "UPDATE face_observations SET active=0 WHERE page_id=?",
            [page_id],
        )?;
        tx.execute(
            "UPDATE identity_links SET active=0 WHERE observation_id IN (SELECT observation_id FROM face_observations WHERE page_id=?)",
            [page_id],
        )?;
        tx.commit()?;
        Ok(())
    }
    pub fn mark_missing(&self, seen: &[String], threshold: usize) -> Result<(usize, usize)> {
        let seen: std::collections::HashSet<_> = seen.iter().collect();
        let mut db = self.db()?;
        let tx = db.transaction()?;
        let mut missing = 0;
        let mut tomb = 0;
        let pages: Vec<(String, String, usize)> = {
            let mut s = tx.prepare("SELECT page_id,url,miss_count FROM pages WHERE active=1")?;
            let values = s
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
                .collect::<rusqlite::Result<_>>()?;
            values
        };
        for (id, url, count) in pages {
            if !seen.contains(&url) {
                let next = count + 1;
                let dead = next >= threshold;
                tx.execute(
                    "UPDATE pages SET miss_count=?,state=?,active=? WHERE page_id=?",
                    params![
                        next,
                        if dead { "tombstoned" } else { "missing" },
                        (!dead) as i32,
                        id
                    ],
                )?;
                if dead {
                    tomb += 1;
                    tx.execute("UPDATE chunks SET active=0 WHERE page_id=?", [id])?;
                } else {
                    missing += 1;
                }
            }
        }
        tx.commit()?;
        Ok((missing, tomb))
    }
    pub fn save_run(&self, report: &Value) -> Result<()> {
        self.db()?.execute("INSERT OR REPLACE INTO runs(run_id,started_at,finished_at,report_json) VALUES(?,?,?,?)",params![report["run_id"].as_str(),report["started_at"].as_str(),report["finished_at"].as_str(),serde_json::to_string(report)?])?;
        Ok(())
    }
    pub fn status(&self, site_id: &str) -> Result<Value> {
        let db = self.db()?;
        let total: i64 = db.query_row("SELECT count(*) FROM pages", [], |r| r.get(0))?;
        let active: i64 = db.query_row("SELECT count(*) FROM pages WHERE active=1", [], |r| {
            r.get(0)
        })?;
        let mut by_state = serde_json::Map::new();
        {
            let mut s = db.prepare("SELECT state,count(*) FROM pages GROUP BY state")?;
            for row in s.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
                let (k, v) = row?;
                by_state.insert(k, v.into());
            }
        }
        let mut by_tree = serde_json::Map::new();
        {
            let mut s=db.prepare("SELECT primary_tree_id,count(*) FROM pages WHERE active=1 GROUP BY primary_tree_id")?;
            for row in s.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
                let (k, v) = row?;
                by_tree.insert(k, v.into());
            }
        }
        let latest: Option<String> = db
            .query_row(
                "SELECT report_json FROM runs ORDER BY started_at DESC LIMIT 1",
                [],
                |r| r.get(0),
            )
            .optional()?;
        Ok(
            serde_json::json!({"site_id":site_id,"total_pages":total,"active_pages":active,"by_state":by_state,"by_tree":by_tree,"latest_run":latest.and_then(|v|serde_json::from_str::<Value>(&v).ok())}),
        )
    }
    pub fn enqueue(&self, job: &Job) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        self.db()?.execute("INSERT INTO jobs(job_id,operation,input_hash,artifact_path,artifact_uri,artifact_sha256,processor_id,model_version,prompt_version,options_hash,options_json,status,attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET artifact_path=CASE WHEN jobs.status='succeeded' THEN jobs.artifact_path ELSE excluded.artifact_path END,artifact_uri=CASE WHEN jobs.status='succeeded' THEN jobs.artifact_uri ELSE excluded.artifact_uri END,artifact_sha256=CASE WHEN jobs.status='succeeded' THEN jobs.artifact_sha256 ELSE excluded.artifact_sha256 END,options_hash=CASE WHEN jobs.status='succeeded' THEN jobs.options_hash ELSE excluded.options_hash END,options_json=CASE WHEN jobs.status='succeeded' THEN jobs.options_json ELSE excluded.options_json END,status=CASE WHEN jobs.status='succeeded' THEN jobs.status ELSE 'pending' END,error_code=CASE WHEN jobs.status='succeeded' THEN jobs.error_code ELSE NULL END,updated_at=excluded.updated_at",params![job.job_id,job.operation,job.artifact_sha256,job.artifact_uri,job.artifact_uri,job.artifact_sha256,job.processor_id,job.model_version,job.prompt_version,job.options_hash,serde_json::to_string(&job.options)?,job.status,job.attempts,now,now])?;
        Ok(())
    }
    pub fn cached_job_result(&self, job_id: &str) -> Result<Option<Value>> {
        let value: Option<String> = self
            .db()?
            .query_row(
                "SELECT result_json FROM jobs WHERE job_id=? AND status='succeeded'",
                [job_id],
                |row| row.get(0),
            )
            .optional()?;
        value
            .map(|raw| serde_json::from_str(&raw).context("invalid cached job result"))
            .transpose()
    }
    pub fn mark_job_leased(&self, job_id: &str) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        self.db()?.execute(
            "UPDATE jobs SET status='leased',attempts=attempts+1,leased_at=?,updated_at=? WHERE job_id=?",
            params![now, now, job_id],
        )?;
        Ok(())
    }
    #[allow(dead_code)] // reserved for pull-mode workers and crash-recovery sweeps
    pub fn lease(&self, operation_prefix: &str, lease_seconds: i64) -> Result<Option<Job>> {
        let now = Utc::now();
        let expired = (now - Duration::seconds(lease_seconds)).to_rfc3339();
        let mut db = self.db()?;
        let tx = db.transaction()?;
        let row: Option<LeasedJobRow> = tx.query_row("SELECT job_id,operation,artifact_uri,artifact_sha256,processor_id,model_version,prompt_version,options_hash,options_json,status,attempts FROM jobs WHERE operation LIKE ? AND (status='pending' OR (status='leased' AND leased_at<?)) ORDER BY created_at LIMIT 1",params![format!("{operation_prefix}%"),expired],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?,r.get(5)?,r.get(6)?,r.get(7)?,r.get(8)?,r.get(9)?,r.get(10)?))).optional()?;
        let Some(v) = row else {
            tx.commit()?;
            return Ok(None);
        };
        tx.execute("UPDATE jobs SET status='leased',attempts=attempts+1,leased_at=?,updated_at=? WHERE job_id=?",params![now.to_rfc3339(),now.to_rfc3339(),v.0])?;
        tx.commit()?;
        Ok(Some(Job {
            job_id: v.0,
            operation: v.1,
            artifact_uri: v.2,
            artifact_sha256: v.3,
            processor_id: v.4,
            model_version: v.5,
            prompt_version: v.6,
            options_hash: v.7,
            options: serde_json::from_str(&v.8)?,
            status: "leased".into(),
            attempts: v.10 + 1,
        }))
    }
    pub fn finish_job(
        &self,
        job_id: &str,
        result: Option<&Value>,
        error: Option<&str>,
    ) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        let status = if error.is_some() {
            "failed"
        } else {
            "succeeded"
        };
        self.db()?.execute("UPDATE jobs SET status=?,result_json=?,error_code=?,leased_at=NULL,updated_at=? WHERE job_id=?",params![status,result.map(serde_json::to_string).transpose()?,error,now,job_id])?;
        Ok(())
    }
    pub fn enqueue_outbox(&self, operation: &str, payload: &Value) -> Result<String> {
        let encoded = serde_json::to_vec(payload)?;
        let outbox_id = hex::encode(sha2::Sha256::digest(&encoded));
        let now = Utc::now().to_rfc3339();
        self.db()?.execute(
            "INSERT INTO index_outbox(outbox_id,operation,payload_json,status,attempts,created_at,updated_at) VALUES(?,?,?,'pending',0,?,?) ON CONFLICT(outbox_id) DO UPDATE SET status=CASE WHEN index_outbox.status='succeeded' THEN index_outbox.status ELSE 'pending' END,updated_at=excluded.updated_at",
            params![outbox_id, operation, String::from_utf8(encoded)?, now, now],
        )?;
        Ok(outbox_id)
    }
    pub fn pending_counts(&self) -> Result<(i64, i64)> {
        let db = self.db()?;
        let jobs = db.query_row(
            "SELECT count(*) FROM jobs WHERE status IN ('pending','leased','failed')",
            [],
            |row| row.get(0),
        )?;
        let index = db.query_row(
            "SELECT count(*) FROM index_outbox WHERE status!='succeeded'",
            [],
            |row| row.get(0),
        )?;
        Ok((jobs, index))
    }
}

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL); INSERT INTO schema_version(version) SELECT 3 WHERE NOT EXISTS(SELECT 1 FROM schema_version);
CREATE TABLE IF NOT EXISTS pages(page_id TEXT PRIMARY KEY,url TEXT NOT NULL UNIQUE,title TEXT NOT NULL DEFAULT '',primary_tree_id TEXT NOT NULL,cross_tree_ids TEXT NOT NULL DEFAULT '[]',subtree_path TEXT NOT NULL DEFAULT '',content_hash TEXT,published_at TEXT,state TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,miss_count INTEGER NOT NULL DEFAULT 0,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,parent_url TEXT,depth INTEGER NOT NULL DEFAULT 0,artifact_dir TEXT);
CREATE TABLE IF NOT EXISTS edges(source_url TEXT NOT NULL,target_url TEXT NOT NULL,last_seen TEXT NOT NULL,PRIMARY KEY(source_url,target_url));
CREATE TABLE IF NOT EXISTS frontier(url TEXT PRIMARY KEY,parent_url TEXT,depth INTEGER NOT NULL,source TEXT NOT NULL,status TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,started_at TEXT NOT NULL,finished_at TEXT,report_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks(block_id TEXT PRIMARY KEY,page_id TEXT NOT NULL,page_version TEXT NOT NULL,tree_id TEXT NOT NULL,modality TEXT NOT NULL,text TEXT NOT NULL,payload_json TEXT NOT NULL,text_vector TEXT,image_vector TEXT,active INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS chunks_filter ON chunks(tree_id,active);
CREATE TABLE IF NOT EXISTS processor_cache(cache_key TEXT PRIMARY KEY,result_json TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(job_id TEXT PRIMARY KEY,operation TEXT NOT NULL,input_hash TEXT NOT NULL DEFAULT '',artifact_path TEXT NOT NULL DEFAULT '',artifact_uri TEXT NOT NULL DEFAULT '',artifact_sha256 TEXT NOT NULL DEFAULT '',processor_id TEXT NOT NULL,model_version TEXT NOT NULL,prompt_version TEXT NOT NULL,options_hash TEXT NOT NULL DEFAULT '',options_json TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,leased_at TEXT,result_json TEXT,error_code TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_dispatch ON jobs(status,operation,created_at);
CREATE TABLE IF NOT EXISTS index_outbox(outbox_id TEXT PRIMARY KEY,operation TEXT NOT NULL,payload_json TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS people(person_id TEXT PRIMARY KEY,display_name TEXT NOT NULL,source_profile_url TEXT NOT NULL,public_role TEXT NOT NULL DEFAULT '',authorization_status TEXT NOT NULL,authorization_scope TEXT NOT NULL DEFAULT '',authorization_evidence TEXT NOT NULL DEFAULT '',approved_by TEXT,approved_at TEXT,revoked_at TEXT);
CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY,title TEXT NOT NULL,source_url TEXT NOT NULL,tree_id TEXT NOT NULL,page_id TEXT NOT NULL,page_version TEXT NOT NULL,occurred_at TEXT,location TEXT NOT NULL DEFAULT '',image_asset_ids TEXT NOT NULL DEFAULT '[]',active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS assets(asset_id TEXT PRIMARY KEY,source_url TEXT NOT NULL,sha256 TEXT NOT NULL,object_path TEXT NOT NULL,mime_type TEXT NOT NULL,etag TEXT,last_modified TEXT,active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS page_assets(page_id TEXT NOT NULL,page_version TEXT NOT NULL,event_id TEXT,asset_id TEXT NOT NULL,source_url TEXT,etag TEXT,last_modified TEXT,active INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(page_id,page_version,asset_id));
CREATE TABLE IF NOT EXISTS face_observations(observation_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL,source_url TEXT NOT NULL,page_id TEXT NOT NULL,page_version TEXT NOT NULL,event_id TEXT,bbox TEXT NOT NULL,anonymous_cluster_id TEXT,quality REAL NOT NULL,template_ref TEXT,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS identity_links(link_id TEXT PRIMARY KEY,observation_id TEXT NOT NULL,person_id TEXT NOT NULL,evidence_source TEXT NOT NULL,status TEXT NOT NULL,confidence REAL,reviewed_by TEXT,reviewed_at TEXT,active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS audit_log(audit_id TEXT PRIMARY KEY,action TEXT NOT NULL,actor TEXT NOT NULL,subject_type TEXT NOT NULL,subject_id TEXT NOT NULL,detail_json TEXT NOT NULL,created_at TEXT NOT NULL);
"#;

fn migrate_jobs_v2(connection: &Connection) -> Result<()> {
    let columns = {
        let mut statement = connection.prepare("PRAGMA table_info(jobs)")?;
        let values = statement
            .query_map([], |row| row.get::<_, String>(1))?
            .collect::<rusqlite::Result<std::collections::HashSet<_>>>()?;
        values
    };
    for (name, sql) in [
        (
            "artifact_uri",
            "ALTER TABLE jobs ADD COLUMN artifact_uri TEXT NOT NULL DEFAULT ''",
        ),
        (
            "artifact_sha256",
            "ALTER TABLE jobs ADD COLUMN artifact_sha256 TEXT NOT NULL DEFAULT ''",
        ),
        (
            "options_hash",
            "ALTER TABLE jobs ADD COLUMN options_hash TEXT NOT NULL DEFAULT ''",
        ),
    ] {
        if !columns.contains(name) {
            connection.execute(sql, [])?;
        }
    }
    connection.execute(
        "UPDATE jobs SET artifact_uri=CASE WHEN artifact_path LIKE 'file://%' THEN artifact_path ELSE 'file://' || artifact_path END WHERE artifact_uri=''",
        [],
    )?;
    connection.execute(
        "UPDATE jobs SET artifact_sha256=input_hash WHERE artifact_sha256=''",
        [],
    )?;
    let legacy_options = {
        let mut statement =
            connection.prepare("SELECT job_id,options_json FROM jobs WHERE options_hash=''")?;
        let values = statement
            .query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        values
    };
    for (job_id, raw) in legacy_options {
        let options: Value = serde_json::from_str(&raw)?;
        let options_hash = hex::encode(sha2::Sha256::digest(serde_json::to_vec(&options)?));
        connection.execute(
            "UPDATE jobs SET options_hash=? WHERE job_id=?",
            params![options_hash, job_id],
        )?;
    }
    connection.execute(
        "UPDATE jobs SET status='obsolete',error_code='protocol_v2_requeue_required' WHERE status IN ('pending','leased','failed') AND artifact_path!='' AND artifact_uri='file://' || artifact_path",
        [],
    )?;
    connection.execute("UPDATE schema_version SET version=3", [])?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn job() -> Job {
        Job {
            job_id: "stable-job".into(),
            operation: "image.ocr".into(),
            artifact_uri: "file:///objects/abc.png".into(),
            artifact_sha256: "abc".into(),
            processor_id: "rapidocr".into(),
            model_version: "v1".into(),
            prompt_version: "".into(),
            options_hash: "empty-options".into(),
            options: json!({}),
            status: "pending".into(),
            attempts: 0,
        }
    }

    #[test]
    fn successful_job_is_idempotent_and_cached() {
        let directory = tempfile::tempdir().unwrap();
        let state = StateStore::open(&directory.path().join("state.sqlite3")).unwrap();
        state.enqueue(&job()).unwrap();
        state.mark_job_leased("stable-job").unwrap();
        state
            .finish_job("stable-job", Some(&json!({"text": "ok"})), None)
            .unwrap();
        state.enqueue(&job()).unwrap();
        assert_eq!(
            state.cached_job_result("stable-job").unwrap().unwrap()["text"],
            "ok"
        );
        assert_eq!(state.pending_counts().unwrap().0, 0);
    }

    #[test]
    fn failed_job_can_be_requeued() {
        let directory = tempfile::tempdir().unwrap();
        let state = StateStore::open(&directory.path().join("state.sqlite3")).unwrap();
        state.enqueue(&job()).unwrap();
        state
            .finish_job("stable-job", None, Some("worker_crash"))
            .unwrap();
        let mut retry = job();
        retry.artifact_uri = "file:///new-spool/abc.png".into();
        state.enqueue(&retry).unwrap();
        let leased = state.lease("image.", 0).unwrap().unwrap();
        assert_eq!(leased.job_id, "stable-job");
        assert_eq!(leased.artifact_uri, "file:///new-spool/abc.png");
        assert_eq!(leased.attempts, 1);
    }

    #[test]
    fn protocol_v1_jobs_are_migrated_but_not_dispatched() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("state.sqlite3");
        {
            let connection = Connection::open(&path).unwrap();
            connection
                .execute_batch(
                    "CREATE TABLE schema_version(version INTEGER NOT NULL);
                     INSERT INTO schema_version VALUES(2);
                     CREATE TABLE jobs(
                       job_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                       input_hash TEXT NOT NULL, artifact_path TEXT NOT NULL,
                       processor_id TEXT NOT NULL, model_version TEXT NOT NULL,
                       prompt_version TEXT NOT NULL, options_json TEXT NOT NULL,
                       status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                       leased_at TEXT, result_json TEXT, error_code TEXT,
                       created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                     );
                     INSERT INTO jobs VALUES(
                       'old-job','image.ocr','abc','/objects/abc.png','rapidocr','v1','',
                       '{}','pending',0,NULL,NULL,NULL,'now','now'
                     );",
                )
                .unwrap();
        }
        let state = StateStore::open(&path).unwrap();
        let db = state.db().unwrap();
        let row: (String, String, String, String, i64) = db
            .query_row(
                "SELECT artifact_uri,artifact_sha256,options_hash,status,(SELECT version FROM schema_version LIMIT 1) FROM jobs WHERE job_id='old-job'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)),
            )
            .unwrap();
        assert_eq!(row.0, "file:///objects/abc.png");
        assert_eq!(row.1, "abc");
        assert_eq!(row.2.len(), 64);
        assert_eq!(row.3, "obsolete");
        assert_eq!(row.4, 3);
    }
}

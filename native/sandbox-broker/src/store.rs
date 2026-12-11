//! Protected SQLite persistence for the multi-VM broker (`broker.sqlite3`)
//! and Hyper-V sandbox inventory (`sandboxes.sqlite3`).
//!
//! Schema is 100% backward-compatible with the Gate D1 Python broker while
//! additively tracking per-job `cpus` and `memory_mb` for multi-VM budgets.

use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JobRow {
    pub job_id: String,
    pub start_id: Option<String>,
    pub open: bool,
    pub sandbox_id: Option<String>,
    pub memory_mb: u32,
    pub cpus: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResourceUsage {
    pub active_sandboxes: u32,
    pub allocated_memory_mb: u32,
    pub allocated_cpus: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SandboxSpecRecord {
    pub cpu_count: u32,
    pub memory_mb: u32,
    pub disk_gb: u32,
    pub network_enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SandboxRecord {
    pub sandbox_id: String,
    pub job_id: String,
    pub backend: String,
    pub external_id: Option<String>,
    pub status: String,
    pub spec: SandboxSpecRecord,
    pub created_at: String,
    pub updated_at: String,
    pub last_error: Option<String>,
}

pub struct BrokerDb {
    conn: Connection,
}

impl BrokerDb {
    pub fn open(path: &Path) -> Result<Self, String> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("failed creating broker DB dir: {e}"))?;
        }
        let conn =
            Connection::open(path).map_err(|e| format!("failed opening broker.sqlite3: {e}"))?;
        conn.execute_batch(
            "PRAGMA synchronous=FULL;
             PRAGMA busy_timeout=10000;
             CREATE TABLE IF NOT EXISTS requests (
                 request_id TEXT PRIMARY KEY,
                 action TEXT NOT NULL
             );
             CREATE TABLE IF NOT EXISTS jobs (
                 job_id TEXT PRIMARY KEY,
                 start_id TEXT UNIQUE,
                 open INTEGER NOT NULL CHECK(open IN (0,1)),
                 sandbox_id TEXT UNIQUE,
                 memory_mb INTEGER NOT NULL DEFAULT 4096,
                 cpus INTEGER NOT NULL DEFAULT 2
             );",
        )
        .map_err(|e| format!("failed initializing broker.sqlite3: {e}"))?;

        Self::migrate(&conn)?;
        Ok(Self { conn })
    }

    fn migrate(conn: &Connection) -> Result<(), String> {
        let mut stmt = conn
            .prepare("PRAGMA table_info(jobs)")
            .map_err(|e| format!("PRAGMA table_info failed: {e}"))?;
        let cols: Vec<String> = stmt
            .query_map([], |row| row.get::<_, String>(1))
            .map_err(|e| format!("table_info query failed: {e}"))?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("table_info collect failed: {e}"))?;
        if !cols.iter().any(|c| c == "memory_mb") {
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN memory_mb INTEGER NOT NULL DEFAULT 4096",
                [],
            )
            .map_err(|e| format!("failed adding memory_mb column: {e}"))?;
        }
        if !cols.iter().any(|c| c == "cpus") {
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN cpus INTEGER NOT NULL DEFAULT 2",
                [],
            )
            .map_err(|e| format!("failed adding cpus column: {e}"))?;
        }
        Ok(())
    }

    pub fn prior_request_action(&self, request_id: &str) -> Result<Option<String>, String> {
        self.conn
            .query_row(
                "SELECT action FROM requests WHERE request_id = ?1",
                params![request_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|e| format!("prior_request_action failed: {e}"))
    }

    pub fn record_request(&self, request_id: &str, action: &str) -> Result<(), String> {
        self.conn
            .execute(
                "INSERT INTO requests (request_id, action) VALUES (?1, ?2)",
                params![request_id, action],
            )
            .map_err(|e| format!("record_request failed: {e}"))?;
        Ok(())
    }

    pub fn active_usage(&self) -> Result<ResourceUsage, String> {
        self.conn
            .query_row(
                "SELECT COUNT(*), COALESCE(SUM(memory_mb), 0), COALESCE(SUM(cpus), 0)
                 FROM jobs WHERE open = 1",
                [],
                |row| {
                    Ok(ResourceUsage {
                        active_sandboxes: row.get::<_, u32>(0)?,
                        allocated_memory_mb: row.get::<_, u32>(1)?,
                        allocated_cpus: row.get::<_, u32>(2)?,
                    })
                },
            )
            .map_err(|e| format!("active_usage failed: {e}"))
    }

    pub fn job_exists(&self, job_id: &str) -> Result<bool, String> {
        let found: Option<i32> = self
            .conn
            .query_row(
                "SELECT 1 FROM jobs WHERE job_id = ?1",
                params![job_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|e| format!("job_exists failed: {e}"))?;
        Ok(found.is_some())
    }

    pub fn insert_open_job(
        &self,
        job_id: &str,
        start_id: &str,
        memory_mb: u32,
        cpus: u32,
    ) -> Result<(), String> {
        self.conn
            .execute(
                "INSERT INTO jobs (job_id, start_id, open, memory_mb, cpus)
                 VALUES (?1, ?2, 1, ?3, ?4)",
                params![job_id, start_id, memory_mb, cpus],
            )
            .map_err(|e| format!("insert_open_job failed: {e}"))?;
        Ok(())
    }

    pub fn fence_absent_job(&self, job_id: &str) -> Result<(), String> {
        self.conn
            .execute(
                "INSERT INTO jobs (job_id, open, memory_mb, cpus) VALUES (?1, 0, 0, 0)",
                params![job_id],
            )
            .map_err(|e| format!("fence_absent_job failed: {e}"))?;
        Ok(())
    }

    pub fn bind_sandbox_id(&self, job_id: &str, sandbox_id: &str) -> Result<(), String> {
        self.conn
            .execute(
                "UPDATE jobs SET sandbox_id = ?1 WHERE job_id = ?2",
                params![sandbox_id, job_id],
            )
            .map_err(|e| format!("bind_sandbox_id failed: {e}"))?;
        Ok(())
    }

    pub fn close_job(&self, job_id: &str) -> Result<(), String> {
        self.conn
            .execute("UPDATE jobs SET open = 0 WHERE job_id = ?1", params![job_id])
            .map_err(|e| format!("close_job failed: {e}"))?;
        Ok(())
    }

    pub fn get_job_by_sandbox(&self, sandbox_id: &str) -> Result<Option<JobRow>, String> {
        self.conn
            .query_row(
                "SELECT job_id, start_id, open, sandbox_id, memory_mb, cpus
                 FROM jobs WHERE sandbox_id = ?1",
                params![sandbox_id],
                |row| {
                    Ok(JobRow {
                        job_id: row.get(0)?,
                        start_id: row.get(1)?,
                        open: row.get::<_, i32>(2)? != 0,
                        sandbox_id: row.get(3)?,
                        memory_mb: row.get(4)?,
                        cpus: row.get(5)?,
                    })
                },
            )
            .optional()
            .map_err(|e| format!("get_job_by_sandbox failed: {e}"))
    }

    pub fn get_job_by_id(&self, job_id: &str) -> Result<Option<JobRow>, String> {
        self.conn
            .query_row(
                "SELECT job_id, start_id, open, sandbox_id, memory_mb, cpus
                 FROM jobs WHERE job_id = ?1",
                params![job_id],
                |row| {
                    Ok(JobRow {
                        job_id: row.get(0)?,
                        start_id: row.get(1)?,
                        open: row.get::<_, i32>(2)? != 0,
                        sandbox_id: row.get(3)?,
                        memory_mb: row.get(4)?,
                        cpus: row.get(5)?,
                    })
                },
            )
            .optional()
            .map_err(|e| format!("get_job_by_id failed: {e}"))
    }
}

pub struct SandboxStore {
    conn: Connection,
}

impl SandboxStore {
    pub fn open(path: &Path) -> Result<Self, String> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("failed creating sandbox store dir: {e}"))?;
        }
        let conn =
            Connection::open(path).map_err(|e| format!("failed opening sandboxes.sqlite3: {e}"))?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA busy_timeout=10000;
             CREATE TABLE IF NOT EXISTS sandboxes (
                 sandbox_id TEXT PRIMARY KEY,
                 job_id TEXT NOT NULL,
                 backend TEXT NOT NULL,
                 external_id TEXT,
                 status TEXT NOT NULL,
                 spec_json TEXT NOT NULL,
                 created_at TEXT NOT NULL,
                 updated_at TEXT NOT NULL,
                 last_error TEXT
             );
             CREATE INDEX IF NOT EXISTS sandboxes_job_created_idx ON sandboxes(job_id, created_at);",
        )
        .map_err(|e| format!("failed initializing sandboxes.sqlite3: {e}"))?;
        Ok(Self { conn })
    }

    pub fn create(&self, record: &SandboxRecord) -> Result<(), String> {
        let spec_json = serde_json::to_string(&record.spec)
            .map_err(|e| format!("failed serializing spec: {e}"))?;
        self.conn
            .execute(
                "INSERT INTO sandboxes
                 (sandbox_id, job_id, backend, external_id, status, spec_json, created_at, updated_at, last_error)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                params![
                    record.sandbox_id,
                    record.job_id,
                    record.backend,
                    record.external_id,
                    record.status,
                    spec_json,
                    record.created_at,
                    record.updated_at,
                    record.last_error,
                ],
            )
            .map_err(|e| format!("sandbox store create failed: {e}"))?;
        Ok(())
    }

    pub fn update_status(
        &self,
        sandbox_id: &str,
        status: &str,
        updated_at: &str,
        last_error: Option<&str>,
    ) -> Result<(), String> {
        self.conn
            .execute(
                "UPDATE sandboxes SET status = ?1, updated_at = ?2, last_error = ?3
                 WHERE sandbox_id = ?4",
                params![status, updated_at, last_error, sandbox_id],
            )
            .map_err(|e| format!("sandbox store update failed: {e}"))?;
        Ok(())
    }

    pub fn get(&self, sandbox_id: &str) -> Result<Option<SandboxRecord>, String> {
        self.conn
            .query_row(
                "SELECT sandbox_id, job_id, backend, external_id, status, spec_json, created_at, updated_at, last_error
                 FROM sandboxes WHERE sandbox_id = ?1",
                params![sandbox_id],
                Self::row_to_record,
            )
            .optional()
            .map_err(|e| format!("sandbox store get failed: {e}"))
    }

    pub fn list_by_job(&self, job_id: &str) -> Result<Vec<SandboxRecord>, String> {
        let mut stmt = self
            .conn
            .prepare(
                "SELECT sandbox_id, job_id, backend, external_id, status, spec_json, created_at, updated_at, last_error
                 FROM sandboxes WHERE job_id = ?1 ORDER BY created_at ASC",
            )
            .map_err(|e| format!("sandbox store list prepare failed: {e}"))?;
        let rows = stmt
            .query_map(params![job_id], Self::row_to_record)
            .map_err(|e| format!("sandbox store list query failed: {e}"))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("sandbox store list collect failed: {e}"))
    }

    fn row_to_record(row: &rusqlite::Row<'_>) -> rusqlite::Result<SandboxRecord> {
        let spec_json: String = row.get(5)?;
        let spec: SandboxSpecRecord = serde_json::from_str(&spec_json).map_err(|e| {
            rusqlite::Error::FromSqlConversionFailure(5, rusqlite::types::Type::Text, Box::new(e))
        })?;
        Ok(SandboxRecord {
            sandbox_id: row.get(0)?,
            job_id: row.get(1)?,
            backend: row.get(2)?,
            external_id: row.get(3)?,
            status: row.get(4)?,
            spec,
            created_at: row.get(6)?,
            updated_at: row.get(7)?,
            last_error: row.get(8)?,
        })
    }
}

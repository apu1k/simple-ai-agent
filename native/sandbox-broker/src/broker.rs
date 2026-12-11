//! Core multi-VM broker engine: bounded inbox draining, idempotent request
//! journaling, capacity/budget enforcement, verified media staging, and atomic
//! receipt publication.

use crate::config::BrokerConfig;
use crate::hyperv::{hex_lower, Lifecycle};
use crate::protocol::{
    constant_time_eq, decode_request, encode_receipt, is_hex_id, validate_iso_header, BrokerAction,
    BrokerRequest, BrokerStatusPayload, ReceiptBody, MAX_REQUEST_BYTES, WORKER_IMAGE_SHA256,
};
use crate::store::{BrokerDb, SandboxStore};
use crate::win_security::{free_disk_bytes, open_nofollow_readonly};
use sha2::{Digest, Sha256};
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use uuid::Uuid;

const MAX_PER_RUN: usize = 16;
const MAX_SCAN: usize = 4096;
const DISK_RESERVE_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const COPY_CHUNK_BYTES: usize = 1024 * 1024;

pub struct BrokerEngine<'a, L: Lifecycle> {
    root: PathBuf,
    storage_root: PathBuf,
    config: BrokerConfig,
    controller: &'a L,
    store: &'a SandboxStore,
    db: &'a BrokerDb,
}

impl<'a, L: Lifecycle> BrokerEngine<'a, L> {
    pub fn new(
        root: PathBuf,
        config: BrokerConfig,
        controller: &'a L,
        store: &'a SandboxStore,
        db: &'a BrokerDb,
    ) -> Self {
        Self::with_storage_root(root.clone(), root, config, controller, store, db)
    }

    pub fn with_storage_root(
        root: PathBuf,
        storage_root: PathBuf,
        config: BrokerConfig,
        controller: &'a L,
        store: &'a SandboxStore,
        db: &'a BrokerDb,
    ) -> Self {
        Self {
            root,
            storage_root,
            config,
            controller,
            store,
            db,
        }
    }

    fn media_path(&self, request_id: &str) -> PathBuf {
        self.storage_root
            .join("media")
            .join(format!("{request_id}.iso"))
    }

    fn close_job(&self, job_id: &str, start_id: Option<&str>) -> Result<(), String> {
        if let Some(sid) = start_id {
            let _ = fs::remove_file(self.media_path(sid));
        }
        self.db.close_job(job_id)
    }

    fn publish(&self, request_id: &str, action: &str, body: &ReceiptBody) -> Result<(), String> {
        let payload = encode_receipt(request_id, action, body).map_err(|e| e.0)?;
        let receipts_dir = self.root.join("receipts");
        let final_path = receipts_dir.join(format!("{request_id}.json"));
        let tmp_path = receipts_dir.join(format!(".{}.tmp", Uuid::new_v4().simple()));

        let write_result = (|| -> Result<(), String> {
            let mut out = OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(&tmp_path)
                .map_err(|e| format!("failed creating receipt temp file: {e}"))?;
            out.write_all(&payload)
                .map_err(|e| format!("failed writing receipt: {e}"))?;
            out.sync_all()
                .map_err(|e| format!("failed syncing receipt: {e}"))?;
            drop(out);
            fs::rename(&tmp_path, &final_path)
                .map_err(|e| format!("failed publishing receipt: {e}"))?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
        }
        write_result
    }

    fn copy_verified_iso(
        &self,
        inbox_dir: &Path,
        request_id: &str,
        expected_sha256: &str,
        target: &Path,
    ) -> Result<(), String> {
        let (mut source, size) = open_nofollow_readonly(inbox_dir, &format!("{request_id}.iso"))
            .map_err(|_| "failed opening inbox ISO".to_string())?;
        validate_iso_header(&mut source, size).map_err(|e| e.0)?;

        let media_dir = target
            .parent()
            .ok_or_else(|| "invalid media target".to_string())?;
        let avail = free_disk_bytes(media_dir)
            .map_err(|_| "failed checking free protected staging space".to_string())?;
        if avail < size.saturating_add(DISK_RESERVE_BYTES) {
            return Err("not enough free protected staging space".to_string());
        }

        let copy_res = (|| -> Result<(), String> {
            let mut out = OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(target)
                .map_err(|_| "failed creating protected media file".to_string())?;
            let mut hasher = Sha256::new();
            let mut remaining = size;
            let mut buf = vec![0u8; COPY_CHUNK_BYTES];
            while remaining > 0 {
                let to_read = (remaining as usize).min(buf.len());
                let n = source
                    .read(&mut buf[..to_read])
                    .map_err(|_| "failed reading inbox ISO".to_string())?;
                if n == 0 {
                    return Err("truncated input ISO".to_string());
                }
                out.write_all(&buf[..n])
                    .map_err(|_| "failed writing protected media".to_string())?;
                hasher.update(&buf[..n]);
                remaining -= n as u64;
            }
            let mut extra = [0u8; 1];
            if source.read(&mut extra).unwrap_or(1) != 0 {
                return Err("input ISO grew during staging".to_string());
            }
            let actual = hex_lower(&hasher.finalize());
            if !constant_time_eq(actual.as_bytes(), expected_sha256.as_bytes()) {
                return Err("input ISO failed digest verification".to_string());
            }
            out.sync_all()
                .map_err(|_| "failed syncing protected media".to_string())?;
            Ok(())
        })();

        if copy_res.is_err() {
            let _ = fs::remove_file(target);
        }
        copy_res
    }

    fn handle_start(
        &self,
        request_id: &str,
        job_id: &str,
        iso_sha256: &str,
        memory_mb: u32,
        cpus: u32,
        inbox_dir: &Path,
    ) -> Result<ReceiptBody, String> {
        if self.db.job_exists(job_id)? {
            return Ok(ReceiptBody::Error {
                error_code: "job_already_registered".to_string(),
            });
        }
        let usage = self.db.active_usage()?;
        let fits_count = usage.active_sandboxes.saturating_add(1) <= self.config.max_active_sandboxes;
        let fits_mem =
            usage.allocated_memory_mb.saturating_add(memory_mb) <= self.config.max_total_memory_mb;
        let fits_cpu = usage.allocated_cpus.saturating_add(cpus) <= self.config.max_total_cpus;
        if !(fits_count && fits_mem && fits_cpu) {
            return Ok(ReceiptBody::Error {
                error_code: "broker_busy".to_string(),
            });
        }

        // Commit open slot BEFORE staging media or invoking Hyper-V.
        self.db
            .insert_open_job(job_id, request_id, memory_mb, cpus)?;

        let media = self.media_path(request_id);
        if self
            .copy_verified_iso(inbox_dir, request_id, iso_sha256, &media)
            .is_err()
        {
            // No VM call occurred; release the slot cleanly.
            self.close_job(job_id, Some(request_id))?;
            return Ok(ReceiptBody::Error {
                error_code: "invalid_media".to_string(),
            });
        }

        let record = self
            .controller
            .create(self.store, job_id, memory_mb, cpus, &media)?;
        self.db.bind_sandbox_id(job_id, &record.sandbox_id)?;
        self.controller.start(self.store, &record)?;
        let vm_id = self.controller.vm_id(&record)?;
        Ok(ReceiptBody::StartVm {
            sandbox_id: record.sandbox_id,
            vm_id,
        })
    }

    fn handle_remove(&self, action: &BrokerAction) -> Result<ReceiptBody, String> {
        let row = match action {
            BrokerAction::DestroyVm { sandbox_id } => match self.db.get_job_by_sandbox(sandbox_id)? {
                Some(r) => r,
                None => {
                    return Ok(ReceiptBody::Error {
                        error_code: "sandbox_not_owned".to_string(),
                    });
                }
            },
            BrokerAction::Reconcile { job_id } => match self.db.get_job_by_id(job_id)? {
                Some(r) => r,
                None => {
                    // Fence unwitnessed start for this exact job_id.
                    self.db.fence_absent_job(job_id)?;
                    return Ok(ReceiptBody::Removed {
                        already_absent: true,
                    });
                }
            },
            _ => unreachable!(),
        };

        if !row.open {
            return Ok(ReceiptBody::Removed {
                already_absent: true,
            });
        }

        let record = if let Some(ref sid) = row.sandbox_id {
            match self.store.get(sid)? {
                Some(rec) if rec.job_id == row.job_id => Some(rec),
                _ => {
                    return Ok(ReceiptBody::Error {
                        error_code: "cleanup_unconfirmed".to_string(),
                    });
                }
            }
        } else {
            let list = self.store.list_by_job(&row.job_id)?;
            if list.len() > 1 {
                return Ok(ReceiptBody::Error {
                    error_code: "cleanup_unconfirmed".to_string(),
                });
            }
            list.into_iter().next()
        };

        let was_absent = record.is_none();
        if let Some(ref rec) = record {
            if rec.status != "destroyed" {
                self.controller.destroy(self.store, rec)?;
            }
        }
        self.close_job(&row.job_id, row.start_id.as_deref())?;
        Ok(ReceiptBody::Removed {
            already_absent: was_absent,
        })
    }

    fn handle_status(&self) -> Result<ReceiptBody, String> {
        let usage = self.db.active_usage()?;
        Ok(ReceiptBody::Status(BrokerStatusPayload {
            worker_image_sha256: WORKER_IMAGE_SHA256.to_string(),
            active_sandboxes: usage.active_sandboxes,
            max_active_sandboxes: self.config.max_active_sandboxes,
            allocated_memory_mb: usage.allocated_memory_mb,
            max_total_memory_mb: self.config.max_total_memory_mb,
            allocated_cpus: usage.allocated_cpus,
            max_total_cpus: self.config.max_total_cpus,
        }))
    }

    pub fn process_one(
        &self,
        inbox_dir: &Path,
        filename: &str,
        request_id: &str,
    ) -> Result<bool, String> {
        if self.root.join("receipts").join(filename).is_file() {
            return Ok(false);
        }
        if let Some(prior_action) = self.db.prior_request_action(request_id)? {
            self.publish(
                request_id,
                &prior_action,
                &ReceiptBody::Error {
                    error_code: "lifecycle_unknown".to_string(),
                },
            )?;
            return Ok(true);
        }

        let request: BrokerRequest = {
            let Ok((mut stream, _size)) = open_nofollow_readonly(inbox_dir, filename) else {
                return Ok(false);
            };
            let mut raw = Vec::new();
            if Read::by_ref(&mut stream)
                .take((MAX_REQUEST_BYTES + 1) as u64)
                .read_to_end(&mut raw)
                .is_err()
            {
                return Ok(false);
            }
            let Ok(req) = decode_request(&raw) else {
                return Ok(false);
            };
            if req.request_id != request_id {
                return Ok(false);
            }
            req
        };

        let action_str = request.action.as_str();
        self.db.record_request(request_id, action_str)?;

        let outcome = match &request.action {
            BrokerAction::StartVm {
                job_id,
                iso_sha256,
                memory_mb,
                cpus,
            } => self.handle_start(request_id, job_id, iso_sha256, *memory_mb, *cpus, inbox_dir),
            BrokerAction::DestroyVm { .. } | BrokerAction::Reconcile { .. } => {
                self.handle_remove(&request.action)
            }
            BrokerAction::Status => self.handle_status(),
        };

        let body = match outcome {
            Ok(b) => b,
            Err(_) => ReceiptBody::Error {
                error_code: "lifecycle_unknown".to_string(),
            },
        };
        self.publish(request_id, action_str, &body)?;
        Ok(true)
    }

    pub fn drain_inbox(&self) -> Result<usize, String> {
        let inbox_dir = self.root.join("requests");
        let entries = fs::read_dir(&inbox_dir).map_err(|_| "failed scanning requests dir")?;
        let mut names: Vec<String> = Vec::new();
        for entry in entries.take(MAX_SCAN) {
            let Ok(entry) = entry else { continue };
            let name = entry.file_name().to_string_lossy().into_owned();
            if let Some(stem) = name.strip_suffix(".json") {
                if is_hex_id(stem) {
                    names.push(name);
                }
            }
        }
        names.sort();

        let mut processed = 0usize;
        for name in names {
            let req_id = &name[..32];
            if self.process_one(&inbox_dir, &name, req_id)? {
                processed += 1;
                if processed >= MAX_PER_RUN {
                    break;
                }
            }
        }
        Ok(processed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::protocol::{MIN_ISO_BYTES, PVD_OFFSET, SECTOR_BYTES};
    use crate::store::{SandboxRecord, SandboxSpecRecord};
    use serde_json::Value;
    use std::cell::RefCell;
    use tempfile::TempDir;

    struct FakeController {
        started: RefCell<Vec<String>>,
        destroyed: RefCell<Vec<String>>,
    }

    impl FakeController {
        fn new() -> Self {
            Self {
                started: RefCell::new(Vec::new()),
                destroyed: RefCell::new(Vec::new()),
            }
        }
    }

    impl Lifecycle for FakeController {
        fn create(
            &self,
            store: &SandboxStore,
            job_id: &str,
            memory_mb: u32,
            cpus: u32,
            _input_iso: &Path,
        ) -> Result<SandboxRecord, String> {
            let sid = Uuid::new_v4().simple().to_string();
            let rec = SandboxRecord {
                sandbox_id: sid.clone(),
                job_id: job_id.to_owned(),
                backend: "hyperv".to_string(),
                external_id: Some(format!("night-shift-{sid}")),
                status: "created".to_string(),
                spec: SandboxSpecRecord {
                    cpu_count: cpus,
                    memory_mb,
                    disk_gb: 20,
                    network_enabled: false,
                },
                created_at: "0Z".to_string(),
                updated_at: "0Z".to_string(),
                last_error: None,
            };
            store.create(&rec)?;
            Ok(rec)
        }

        fn start(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String> {
            self.started.borrow_mut().push(record.sandbox_id.clone());
            store.update_status(&record.sandbox_id, "starting", "0Z", None)
        }

        fn vm_id(&self, _record: &SandboxRecord) -> Result<String, String> {
            Ok("11111111-2222-3333-4444-555555555555".to_string())
        }

        fn destroy(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String> {
            self.destroyed.borrow_mut().push(record.sandbox_id.clone());
            store.update_status(&record.sandbox_id, "destroyed", "0Z", None)
        }
    }

    fn make_valid_iso() -> (Vec<u8>, String) {
        let mut buf = vec![0u8; MIN_ISO_BYTES as usize];
        let pvd = &mut buf[PVD_OFFSET as usize..(PVD_OFFSET + SECTOR_BYTES) as usize];
        pvd[..7].copy_from_slice(b"\x01CD001\x01");
        pvd[40..72].fill(b' ');
        pvd[40..51].copy_from_slice(b"NSWORKSPACE");
        let term = (PVD_OFFSET + SECTOR_BYTES) as usize;
        buf[term..term + 7].copy_from_slice(b"\xffCD001\x01");
        let sha = hex_lower(&Sha256::digest(&buf));
        (buf, sha)
    }

    fn setup_root() -> TempDir {
        let dir = TempDir::new().unwrap();
        for sub in ["requests", "receipts", "media", "state", "sandboxes", "scratch"] {
            fs::create_dir_all(dir.path().join(sub)).unwrap();
        }
        dir
    }

    fn write_req(root: &Path, req_id: &str, payload: &str) {
        fs::write(root.join("requests").join(format!("{req_id}.json")), payload).unwrap();
    }

    fn read_receipt(root: &Path, req_id: &str) -> Value {
        let bytes = fs::read(root.join("receipts").join(format!("{req_id}.json"))).unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[test]
    fn multi_vm_starts_up_to_budget_then_returns_broker_busy_and_releases_on_destroy() {
        let root = setup_root();
        let db = BrokerDb::open(&root.path().join("state/broker.sqlite3")).unwrap();
        let store = SandboxStore::open(&root.path().join("state/sandboxes.sqlite3")).unwrap();
        let ctrl = FakeController::new();
        let cfg = BrokerConfig {
            max_active_sandboxes: 3,
            max_total_memory_mb: 12_288,
            max_total_cpus: 8,
            ..BrokerConfig::default()
        };
        let engine = BrokerEngine::new(root.path().to_path_buf(), cfg, &ctrl, &store, &db);
        let (iso, sha) = make_valid_iso();

        // Start 3 concurrent 4096 MB / 2 vCPU VMs -> all succeed (12288 MB, 6 vCPUs)
        let mut sids = Vec::new();
        for idx in 1..=3 {
            let req_id = format!("{idx:032x}");
            fs::write(root.path().join("requests").join(format!("{req_id}.iso")), &iso).unwrap();
            write_req(
                root.path(),
                &req_id,
                &format!(
                    r#"{{"request_id":"{req_id}","action":"start_vm","job_id":"job-{idx}","iso_sha256":"{sha}","memory_mb":4096,"cpus":2}}"#
                ),
            );
            assert_eq!(engine.drain_inbox().unwrap(), 1);
            let r = read_receipt(root.path(), &req_id);
            assert_eq!(r["ok"], true);
            sids.push(r["sandbox_id"].as_str().unwrap().to_string());
        }

        // Status reports 3 active sandboxes and exact resource allocation
        let status_id = format!("{:032x}", 10);
        write_req(
            root.path(),
            &status_id,
            &format!(r#"{{"request_id":"{status_id}","action":"status"}}"#),
        );
        assert_eq!(engine.drain_inbox().unwrap(), 1);
        let st = read_receipt(root.path(), &status_id);
        assert_eq!(st["ok"], true);
        assert_eq!(st["active_sandboxes"], 3);
        assert_eq!(st["allocated_memory_mb"], 12_288);
        assert_eq!(st["allocated_cpus"], 6);

        // 4th VM exceeds max_active_sandboxes AND max_total_memory_mb -> broker_busy
        let req4 = format!("{:032x}", 4);
        fs::write(root.path().join("requests").join(format!("{req4}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &req4,
            &format!(
                r#"{{"request_id":"{req4}","action":"start_vm","job_id":"job-4","iso_sha256":"{sha}","memory_mb":2048,"cpus":2}}"#
            ),
        );
        assert_eq!(engine.drain_inbox().unwrap(), 1);
        let r4 = read_receipt(root.path(), &req4);
        assert_eq!(r4["ok"], false);
        assert_eq!(r4["error_code"], "broker_busy");

        // Destroy VM 1 -> frees slot & RAM, allowing job-4 (with new request_id) to start!
        let del1 = format!("{:032x}", 11);
        write_req(
            root.path(),
            &del1,
            &format!(
                r#"{{"request_id":"{del1}","action":"destroy_vm","sandbox_id":"{}"}}"#,
                sids[0]
            ),
        );
        assert_eq!(engine.drain_inbox().unwrap(), 1);
        assert_eq!(read_receipt(root.path(), &del1)["ok"], true);

        let req4b = format!("{:032x}", 12);
        fs::write(root.path().join("requests").join(format!("{req4b}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &req4b,
            &format!(
                r#"{{"request_id":"{req4b}","action":"start_vm","job_id":"job-4","iso_sha256":"{sha}","memory_mb":4096,"cpus":2}}"#
            ),
        );
        assert_eq!(engine.drain_inbox().unwrap(), 1);
        assert_eq!(read_receipt(root.path(), &req4b)["ok"], true);
    }

    #[test]
    fn enforces_cpu_budget_independently_of_slot_count() {
        let root = setup_root();
        let db = BrokerDb::open(&root.path().join("state/broker.sqlite3")).unwrap();
        let store = SandboxStore::open(&root.path().join("state/sandboxes.sqlite3")).unwrap();
        let ctrl = FakeController::new();
        let cfg = BrokerConfig {
            max_active_sandboxes: 4,
            max_total_memory_mb: 16_384,
            max_total_cpus: 6,
            ..BrokerConfig::default()
        };
        let engine = BrokerEngine::new(root.path().to_path_buf(), cfg, &ctrl, &store, &db);
        let (iso, sha) = make_valid_iso();

        // Start 1 VM with 4 vCPUs
        let r1 = format!("{:032x}", 1);
        fs::write(root.path().join("requests").join(format!("{r1}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &r1,
            &format!(
                r#"{{"request_id":"{r1}","action":"start_vm","job_id":"cpu-1","iso_sha256":"{sha}","memory_mb":2048,"cpus":4}}"#
            ),
        );
        engine.drain_inbox().unwrap();
        assert_eq!(read_receipt(root.path(), &r1)["ok"], true);

        // Second VM requesting 4 vCPUs (4 + 4 = 8 > 6) -> broker_busy
        let r2 = format!("{:032x}", 2);
        fs::write(root.path().join("requests").join(format!("{r2}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &r2,
            &format!(
                r#"{{"request_id":"{r2}","action":"start_vm","job_id":"cpu-2","iso_sha256":"{sha}","memory_mb":2048,"cpus":4}}"#
            ),
        );
        engine.drain_inbox().unwrap();
        assert_eq!(read_receipt(root.path(), &r2)["error_code"], "broker_busy");
    }

    #[test]
    fn invalid_media_digest_releases_slot_and_cleans_media() {
        let root = setup_root();
        let db = BrokerDb::open(&root.path().join("state/broker.sqlite3")).unwrap();
        let store = SandboxStore::open(&root.path().join("state/sandboxes.sqlite3")).unwrap();
        let ctrl = FakeController::new();
        let engine = BrokerEngine::new(
            root.path().to_path_buf(),
            BrokerConfig::default(),
            &ctrl,
            &store,
            &db,
        );
        let (iso, _sha) = make_valid_iso();
        let req_id = format!("{:032x}", 99);
        fs::write(root.path().join("requests").join(format!("{req_id}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &req_id,
            &format!(
                r#"{{"request_id":"{req_id}","action":"start_vm","job_id":"bad-iso","iso_sha256":"{}"}}"#,
                "f".repeat(64)
            ),
        );
        engine.drain_inbox().unwrap();
        assert_eq!(read_receipt(root.path(), &req_id)["error_code"], "invalid_media");
        assert_eq!(db.active_usage().unwrap().active_sandboxes, 0);
        assert!(!root.path().join("media").join(format!("{req_id}.iso")).exists());
    }

    #[test]
    fn stages_and_cleans_media_under_separate_storage_root() {
        let root = setup_root();
        let storage = TempDir::new().unwrap();
        fs::create_dir_all(storage.path().join("media")).unwrap();
        fs::create_dir_all(storage.path().join("sandboxes")).unwrap();

        let db = BrokerDb::open(&root.path().join("state/broker.sqlite3")).unwrap();
        let store = SandboxStore::open(&root.path().join("state/sandboxes.sqlite3")).unwrap();
        let ctrl = FakeController::new();
        let engine = BrokerEngine::with_storage_root(
            root.path().to_path_buf(),
            storage.path().to_path_buf(),
            BrokerConfig::default(),
            &ctrl,
            &store,
            &db,
        );

        let (iso, sha) = make_valid_iso();
        let req_id = format!("{:032x}", 77);
        fs::write(root.path().join("requests").join(format!("{req_id}.iso")), &iso).unwrap();
        write_req(
            root.path(),
            &req_id,
            &format!(
                r#"{{"request_id":"{req_id}","action":"start_vm","job_id":"job-d","iso_sha256":"{sha}"}}"#
            ),
        );
        engine.drain_inbox().unwrap();
        let receipt = read_receipt(root.path(), &req_id);
        assert_eq!(receipt["ok"], true);
        let sandbox_id = receipt["sandbox_id"].as_str().unwrap().to_string();

        // Media is staged under storage_root, not root.
        assert!(storage.path().join("media").join(format!("{req_id}.iso")).is_file());
        assert!(!root.path().join("media").join(format!("{req_id}.iso")).exists());

        // Destroying cleans the staged ISO from storage_root.
        let destroy_id = format!("{:032x}", 78);
        write_req(
            root.path(),
            &destroy_id,
            &format!(
                r#"{{"request_id":"{destroy_id}","action":"destroy_vm","sandbox_id":"{sandbox_id}"}}"#
            ),
        );
        engine.drain_inbox().unwrap();
        assert_eq!(read_receipt(root.path(), &destroy_id)["ok"], true);
        assert!(!storage.path().join("media").join(format!("{req_id}.iso")).exists());
    }
}

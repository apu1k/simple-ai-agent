//! Trusted Hyper-V lifecycle controller invoking only fixed installed scripts
//! with structured arguments. Agent text never reaches VM names or host paths.

use crate::protocol::{constant_time_eq, is_guid, is_hex_id};
use crate::store::{SandboxRecord, SandboxSpecRecord, SandboxStore};
use crate::win_security::is_reparse_point;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};
use uuid::Uuid;

const VM_PREFIX: &str = "night-shift-";
const DEFAULT_DISK_GB: u32 = 20;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub trait Lifecycle {
    fn create(
        &self,
        store: &SandboxStore,
        job_id: &str,
        memory_mb: u32,
        cpus: u32,
        input_iso: &Path,
    ) -> Result<SandboxRecord, String>;
    fn start(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String>;
    fn vm_id(&self, record: &SandboxRecord) -> Result<String, String>;
    fn destroy(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String>;
}

pub struct HyperVConfig {
    pub base_image: PathBuf,
    pub base_image_sha256: String,
    pub workspace_root: PathBuf,
    pub scripts_dir: PathBuf,
    pub powershell_exe: PathBuf,
}

pub struct HyperVController {
    config: HyperVConfig,
}

impl HyperVController {
    pub fn new(config: HyperVConfig) -> Self {
        Self { config }
    }

    fn utc_now_iso() -> String {
        let secs = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        format!("{secs}Z")
    }

    fn vm_name(sandbox_id: &str) -> Result<String, String> {
        if !is_hex_id(sandbox_id) {
            return Err("invalid sandbox ID".to_string());
        }
        Ok(format!("{VM_PREFIX}{sandbox_id}"))
    }

    fn owner_marker(sandbox_id: &str) -> Result<String, String> {
        if !is_hex_id(sandbox_id) {
            return Err("invalid sandbox ID".to_string());
        }
        Ok(format!("night-shift-owner:{sandbox_id}"))
    }

    fn serial_pipe_path(sandbox_id: &str) -> Result<String, String> {
        if !is_hex_id(sandbox_id) {
            return Err("invalid sandbox ID".to_string());
        }
        Ok(format!(r"\\.\pipe\{VM_PREFIX}{sandbox_id}-com1"))
    }

    fn disk_path(&self, sandbox_id: &str) -> Result<PathBuf, String> {
        if !is_hex_id(sandbox_id) {
            return Err("invalid sandbox ID".to_string());
        }
        Ok(self
            .config
            .workspace_root
            .join(sandbox_id)
            .join("worker.vhdx"))
    }

    fn verify_base_image(&self) -> Result<(), String> {
        let mut file = File::open(&self.config.base_image)
            .map_err(|_| "Hyper-V base image unavailable".to_string())?;
        let mut hasher = Sha256::new();
        let mut buf = vec![0u8; 1024 * 1024];
        loop {
            let n = file
                .read(&mut buf)
                .map_err(|_| "failed reading Hyper-V base image".to_string())?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
        }
        let actual = hex_lower(&hasher.finalize());
        if !constant_time_eq(
            actual.as_bytes(),
            self.config.base_image_sha256.to_ascii_lowercase().as_bytes(),
        ) {
            return Err("Hyper-V base image SHA-256 mismatch".to_string());
        }
        Ok(())
    }

    fn run_script(&self, script_name: &str, args: &[&str]) -> Result<String, String> {
        let script = self.config.scripts_dir.join(script_name);
        if !script.is_file() {
            return Err("trusted Hyper-V script missing".to_string());
        }
        let mut cmd = Command::new(&self.config.powershell_exe);
        cmd.args([
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "RemoteSigned",
            "-File",
        ])
        .arg(&script)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        let output = cmd
            .output()
            .map_err(|_| "protected Hyper-V operation did not complete successfully".to_string())?;
        if !output.status.success() {
            return Err("protected Hyper-V operation did not complete successfully".to_string());
        }
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    }

    fn remove_empty_workspace(&self, sandbox_id: &str) -> Result<(), String> {
        let workspace = self
            .disk_path(sandbox_id)?
            .parent()
            .ok_or_else(|| "invalid workspace path".to_string())?
            .to_path_buf();
        let vm_config = workspace.join("vm-config");
        if vm_config.exists() {
            if is_reparse_point(&vm_config).unwrap_or(true) {
                return Err("refusing to remove linked vm-config".to_string());
            }
            remove_empty_dir_tree(&vm_config)?;
        }
        match fs::remove_dir(&workspace) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(_) => Err("workspace directory not empty after VM removal".to_string()),
        }
    }
}

fn remove_empty_dir_tree(dir: &Path) -> Result<(), String> {
    remove_vm_config_tree(dir, 0)
}

fn remove_vm_config_tree(dir: &Path, depth: usize) -> Result<(), String> {
    if depth > 4 {
        return Err("vm-config nesting too deep".to_string());
    }
    if is_reparse_point(dir).unwrap_or(true) {
        return Err("refusing linked directory in vm-config".to_string());
    }
    for entry in fs::read_dir(dir).map_err(|_| "failed scanning vm-config".to_string())? {
        let entry = entry.map_err(|_| "failed reading vm-config entry".to_string())?;
        let path = entry.path();
        if is_reparse_point(&path).unwrap_or(true) {
            return Err("refusing linked entry in vm-config".to_string());
        }
        if path.is_dir() {
            remove_vm_config_tree(&path, depth + 1)?;
        } else {
            // Hyper-V can leave runtime state files (.vmrs/.vmgs/.vmcx) after concurrent teardown.
            fs::remove_file(&path).map_err(|_| "failed removing leftover vm-config file".to_string())?;
        }
    }
    fs::remove_dir(dir).map_err(|_| "failed removing vm-config dir".to_string())
}

pub fn hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

impl Lifecycle for HyperVController {
    fn create(
        &self,
        store: &SandboxStore,
        job_id: &str,
        memory_mb: u32,
        cpus: u32,
        input_iso: &Path,
    ) -> Result<SandboxRecord, String> {
        self.verify_base_image()?;
        self.run_script("preflight.ps1", &[])?;

        let sandbox_id = Uuid::new_v4().simple().to_string();
        let vm_name = Self::vm_name(&sandbox_id)?;
        let owner_marker = Self::owner_marker(&sandbox_id)?;
        let disk_path = self.disk_path(&sandbox_id)?;
        let workspace = disk_path
            .parent()
            .ok_or_else(|| "invalid disk parent".to_string())?;
        let vm_config_path = workspace.join("vm-config");
        let pipe = Self::serial_pipe_path(&sandbox_id)?;

        let now = Self::utc_now_iso();
        let record = SandboxRecord {
            sandbox_id: sandbox_id.clone(),
            job_id: job_id.to_owned(),
            backend: "hyperv".to_string(),
            external_id: Some(vm_name.clone()),
            status: "creating".to_string(),
            spec: SandboxSpecRecord {
                cpu_count: cpus,
                memory_mb,
                disk_gb: DEFAULT_DISK_GB,
                network_enabled: false,
            },
            created_at: now.clone(),
            updated_at: now,
            last_error: None,
        };
        // Persist BEFORE creating VM or disk so crash recovery always sees it.
        store.create(&record)?;
        fs::create_dir(workspace).map_err(|_| "failed creating sandbox workspace".to_string())?;

        let cpu_s = cpus.to_string();
        let mem_bytes_s = (u64::from(memory_mb) * 1024 * 1024).to_string();
        let disk_bytes_s = (u64::from(DEFAULT_DISK_GB) * 1024 * 1024 * 1024).to_string();
        let base_s = self.config.base_image.to_string_lossy().to_string();
        let disk_s = disk_path.to_string_lossy().to_string();
        let cfg_s = vm_config_path.to_string_lossy().to_string();
        let iso_s = input_iso.to_string_lossy().to_string();

        let res = self.run_script(
            "create.ps1",
            &[
                "-VmName",
                &vm_name,
                "-OwnerMarker",
                &owner_marker,
                "-BaseImage",
                &base_s,
                "-DiskPath",
                &disk_s,
                "-VmConfigPath",
                &cfg_s,
                "-ComPortPipe",
                &pipe,
                "-CpuCount",
                &cpu_s,
                "-MemoryBytes",
                &mem_bytes_s,
                "-DiskSizeBytes",
                &disk_bytes_s,
                "-InputIsoPath",
                &iso_s,
            ],
        );
        if let Err(err) = res {
            let _ = fs::remove_dir(workspace);
            let _ = store.update_status(&sandbox_id, "error", &Self::utc_now_iso(), Some(&err));
            return Err(err);
        }
        store.update_status(&sandbox_id, "created", &Self::utc_now_iso(), None)?;
        Ok(record)
    }

    fn start(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String> {
        let vm_name = Self::vm_name(&record.sandbox_id)?;
        let owner_marker = Self::owner_marker(&record.sandbox_id)?;
        if let Err(err) = self.run_script(
            "start.ps1",
            &["-VmName", &vm_name, "-OwnerMarker", &owner_marker],
        ) {
            let _ = store.update_status(
                &record.sandbox_id,
                "error",
                &Self::utc_now_iso(),
                Some(&err),
            );
            return Err(err);
        }
        store.update_status(&record.sandbox_id, "starting", &Self::utc_now_iso(), None)?;
        Ok(())
    }

    fn vm_id(&self, record: &SandboxRecord) -> Result<String, String> {
        let vm_name = Self::vm_name(&record.sandbox_id)?;
        let owner_marker = Self::owner_marker(&record.sandbox_id)?;
        let guid = self.run_script(
            "vm_id.ps1",
            &["-VmName", &vm_name, "-OwnerMarker", &owner_marker],
        )?;
        if !is_guid(&guid) {
            return Err("Hyper-V returned an invalid VM GUID".to_string());
        }
        Ok(guid)
    }

    fn destroy(&self, store: &SandboxStore, record: &SandboxRecord) -> Result<(), String> {
        let vm_name = Self::vm_name(&record.sandbox_id)?;
        let owner_marker = Self::owner_marker(&record.sandbox_id)?;
        let disk_s = self
            .disk_path(&record.sandbox_id)?
            .to_string_lossy()
            .to_string();
        if let Err(err) = self
            .run_script(
                "destroy.ps1",
                &[
                    "-VmName",
                    &vm_name,
                    "-OwnerMarker",
                    &owner_marker,
                    "-DiskPath",
                    &disk_s,
                ],
            )
            .and_then(|_| self.remove_empty_workspace(&record.sandbox_id))
        {
            let _ = store.update_status(
                &record.sandbox_id,
                "error",
                &Self::utc_now_iso(),
                Some(&err),
            );
            return Err(err);
        }
        store.update_status(&record.sandbox_id, "destroyed", &Self::utc_now_iso(), None)?;
        Ok(())
    }
}

//! Protected capacity configuration for the multi-VM sandbox broker.
//!
//! Defaults are calibrated for a 16-logical-core / 32 GiB Windows host:
//! 4 concurrent VMs (3 GiB / 2 vCPUs each by default), 12 GiB total RAM,
//! and 8 total vCPUs, leaving ample headroom for Windows, desktop tools,
//! and Qdrant.

use crate::win_security::validate_storage_dir;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Component, Path, PathBuf};

pub const DEFAULT_MAX_ACTIVE_SANDBOXES: u32 = 4;
pub const DEFAULT_MAX_TOTAL_MEMORY_MB: u32 = 12_288;
pub const DEFAULT_MAX_TOTAL_CPUS: u32 = 8;

pub const HARD_MAX_ACTIVE_SANDBOXES: u32 = 8;
pub const HARD_MAX_TOTAL_MEMORY_MB: u32 = 32_768;
pub const HARD_MAX_TOTAL_CPUS: u32 = 16;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BrokerConfig {
    #[serde(default = "default_max_active")]
    pub max_active_sandboxes: u32,
    #[serde(default = "default_max_memory")]
    pub max_total_memory_mb: u32,
    #[serde(default = "default_max_cpus")]
    pub max_total_cpus: u32,
    #[serde(default)]
    pub storage_root: Option<String>,
}

fn default_max_active() -> u32 {
    DEFAULT_MAX_ACTIVE_SANDBOXES
}
fn default_max_memory() -> u32 {
    DEFAULT_MAX_TOTAL_MEMORY_MB
}
fn default_max_cpus() -> u32 {
    DEFAULT_MAX_TOTAL_CPUS
}

impl Default for BrokerConfig {
    fn default() -> Self {
        Self {
            max_active_sandboxes: DEFAULT_MAX_ACTIVE_SANDBOXES,
            max_total_memory_mb: DEFAULT_MAX_TOTAL_MEMORY_MB,
            max_total_cpus: DEFAULT_MAX_TOTAL_CPUS,
            storage_root: None,
        }
    }
}

fn validate_storage_root_syntax(raw: &str) -> Result<(), String> {
    if raw.is_empty() || raw.len() > 240 {
        return Err("storage_root must be 1..=240 characters".to_string());
    }
    if raw.chars().any(|c| c.is_control()) {
        return Err("storage_root contains control characters".to_string());
    }
    if raw.ends_with([' ', '.', '\\', '/']) {
        return Err("storage_root must not have trailing spaces, dots, or separators".to_string());
    }
    #[cfg(windows)]
    {
        let bytes = raw.as_bytes();
        if bytes.len() < 4
            || !bytes[0].is_ascii_alphabetic()
            || bytes[1] != b':'
            || bytes[2] != b'\\'
        {
            return Err("storage_root must be a canonical local drive subdirectory".to_string());
        }
        if raw.contains('/') || raw[2..].contains(':') || raw.contains("\\\\") {
            return Err("storage_root must use canonical single backslashes with no ADS".to_string());
        }
    }
    let path = Path::new(raw);
    if !path.is_absolute() {
        return Err("storage_root must be an absolute path".to_string());
    }
    let mut normal_components = 0usize;
    for comp in path.components() {
        match comp {
            Component::Prefix(_) | Component::RootDir => {}
            Component::Normal(part) => {
                let text = part.to_string_lossy();
                if text.ends_with([' ', '.']) {
                    return Err("storage_root component has trailing space or dot".to_string());
                }
                normal_components += 1;
            }
            Component::CurDir | Component::ParentDir => {
                return Err("storage_root must not contain relative segments".to_string());
            }
        }
    }
    if normal_components == 0 {
        return Err("storage_root must be a subdirectory, not a bare drive root".to_string());
    }
    Ok(())
}

impl BrokerConfig {
    /// Validate that configured limits fall inside fixed safety bounds.
    pub fn validate(&self) -> Result<(), String> {
        if !(1..=HARD_MAX_ACTIVE_SANDBOXES).contains(&self.max_active_sandboxes) {
            return Err(format!(
                "max_active_sandboxes must be in 1..={HARD_MAX_ACTIVE_SANDBOXES}"
            ));
        }
        if !(1024..=HARD_MAX_TOTAL_MEMORY_MB).contains(&self.max_total_memory_mb) {
            return Err(format!(
                "max_total_memory_mb must be in 1024..={HARD_MAX_TOTAL_MEMORY_MB}"
            ));
        }
        if !(1..=HARD_MAX_TOTAL_CPUS).contains(&self.max_total_cpus) {
            return Err(format!(
                "max_total_cpus must be in 1..={HARD_MAX_TOTAL_CPUS}"
            ));
        }
        if let Some(ref storage) = self.storage_root {
            validate_storage_root_syntax(storage)?;
        }
        Ok(())
    }

    /// Resolve and validate the VM storage root (holding `worker-v2.vhdx`, `sandboxes/`,
    /// and `media/`). Defaults to `<root>` when `storage_root` is omitted.
    pub fn resolved_storage_root(&self, root: &Path) -> Result<PathBuf, String> {
        let Some(ref configured) = self.storage_root else {
            return Ok(root.to_path_buf());
        };
        validate_storage_root_syntax(configured)?;
        let path = PathBuf::from(configured);
        validate_storage_dir(&path)
            .map_err(|e| format!("invalid storage_root directory: {e}"))?;
        validate_storage_dir(&path.join("sandboxes"))
            .map_err(|e| format!("invalid storage_root sandboxes directory: {e}"))?;
        validate_storage_dir(&path.join("media"))
            .map_err(|e| format!("invalid storage_root media directory: {e}"))?;
        Ok(path)
    }

    /// Load `<root>/state/broker_config.json` if present; otherwise return defaults.
    /// Malformed or out-of-bounds config fails closed.
    pub fn load_from_root(root: &Path) -> Result<Self, String> {
        let path = root.join("state").join("broker_config.json");
        if !path.exists() {
            return Ok(Self::default());
        }
        let raw = fs::read(&path).map_err(|_| "failed to read broker_config.json".to_string())?;
        if raw.len() > 8192 {
            return Err("broker_config.json exceeds size limit".to_string());
        }
        let cfg: Self = serde_json::from_slice(&raw)
            .map_err(|_| "invalid broker_config.json".to_string())?;
        cfg.validate()?;
        Ok(cfg)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn defaults_are_valid_and_multi_vm() {
        let cfg = BrokerConfig::default();
        assert_eq!(cfg.max_active_sandboxes, 4);
        assert_eq!(cfg.max_total_memory_mb, 12_288);
        assert_eq!(cfg.max_total_cpus, 8);
        assert!(cfg.validate().is_ok());
    }

    #[test]
    fn loads_defaults_when_file_missing() {
        let dir = TempDir::new().unwrap();
        let cfg = BrokerConfig::load_from_root(dir.path()).unwrap();
        assert_eq!(cfg, BrokerConfig::default());
    }

    #[test]
    fn loads_custom_config_and_rejects_out_of_bounds() {
        let dir = TempDir::new().unwrap();
        fs::create_dir_all(dir.path().join("state")).unwrap();
        fs::write(
            dir.path().join("state/broker_config.json"),
            r#"{"max_active_sandboxes": 2, "max_total_memory_mb": 8192, "max_total_cpus": 4}"#,
        )
        .unwrap();
        let cfg = BrokerConfig::load_from_root(dir.path()).unwrap();
        assert_eq!(cfg.max_active_sandboxes, 2);
        assert_eq!(cfg.max_total_memory_mb, 8192);
        assert_eq!(cfg.max_total_cpus, 4);

        fs::write(
            dir.path().join("state/broker_config.json"),
            r#"{"max_active_sandboxes": 99}"#,
        )
        .unwrap();
        assert!(BrokerConfig::load_from_root(dir.path()).is_err());

        fs::write(
            dir.path().join("state/broker_config.json"),
            r#"{"unknown_field": 1}"#,
        )
        .unwrap();
        assert!(BrokerConfig::load_from_root(dir.path()).is_err());
    }

    #[test]
    fn validates_and_resolves_separate_storage_root() {
        let root = TempDir::new().unwrap();
        let storage = TempDir::new().unwrap();
        fs::create_dir_all(root.path().join("state")).unwrap();
        fs::create_dir_all(storage.path().join("sandboxes")).unwrap();
        fs::create_dir_all(storage.path().join("media")).unwrap();

        let storage_str = storage.path().to_string_lossy().to_string();
        let payload = serde_json::json!({
            "max_active_sandboxes": 3,
            "max_total_memory_mb": 12288,
            "max_total_cpus": 8,
            "storage_root": storage_str,
        });
        fs::write(
            root.path().join("state/broker_config.json"),
            serde_json::to_string(&payload).unwrap(),
        )
        .unwrap();
        let cfg = BrokerConfig::load_from_root(root.path()).unwrap();
        assert_eq!(
            cfg.resolved_storage_root(root.path()).unwrap(),
            storage.path()
        );

        // Reject invalid storage_root forms fail-closed.
        for bad in [
            "",
            "relative\\dir",
            "D:\\",
            "D:\\AiAgentSandbox\\",
            "D:\\AiAgentSandbox\\..\\other",
            "D:/AiAgentSandbox",
            "D:\\AiAgentSandbox:ads",
        ] {
            let bad_cfg = BrokerConfig {
                storage_root: Some(bad.to_string()),
                ..BrokerConfig::default()
            };
            assert!(bad_cfg.validate().is_err(), "expected error for {bad:?}");
        }
    }
}

//! Protected capacity configuration for the multi-VM sandbox broker.
//!
//! Defaults are calibrated for a 16-logical-core / 32 GiB Windows host:
//! 3 concurrent VMs, 12 GiB total RAM, and 8 total vCPUs, leaving ample
//! headroom for Windows, desktop tools, and Qdrant.

use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

pub const DEFAULT_MAX_ACTIVE_SANDBOXES: u32 = 3;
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
        }
    }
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
        Ok(())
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
        assert_eq!(cfg.max_active_sandboxes, 3);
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
}

//! Fixed SYSTEM entry point for `\AiAgentSandboxBroker`.

use sandbox_broker::broker::BrokerEngine;
use sandbox_broker::config::BrokerConfig;
use sandbox_broker::hyperv::{HyperVConfig, HyperVController};
use sandbox_broker::protocol::{INSTALL_NAME, WORKER_IMAGE_FILENAME, WORKER_IMAGE_SHA256};
use sandbox_broker::store::{BrokerDb, SandboxStore};
use sandbox_broker::win_security::{
    acquire_broker_lock, is_local_system, program_files, sanitize_environment,
};
use std::process::ExitCode;

fn run() -> Result<(), i32> {
    if !cfg!(windows) || std::env::args_os().len() != 1 {
        return Err(2);
    }
    if !is_local_system() {
        return Err(2);
    }
    let root = program_files().map_err(|_| 2)?.join(INSTALL_NAME);
    let current_exe = std::env::current_exe().map_err(|_| 2)?;
    let expected_exe = root.join("bin").join("ai-agent-sandbox-broker.exe");
    if current_exe != expected_exe {
        return Err(2);
    }

    let powershell_exe = sanitize_environment(&root).map_err(|_| 1)?;
    let _lock = acquire_broker_lock(&root.join("state").join("broker.lock")).map_err(|_| 0)?;

    let config = BrokerConfig::load_from_root(&root).map_err(|_| 1)?;
    let storage_root = config.resolved_storage_root(&root).map_err(|_| 1)?;
    let db = BrokerDb::open(&root.join("state").join("broker.sqlite3")).map_err(|_| 1)?;
    let store = SandboxStore::open(&root.join("state").join("sandboxes.sqlite3")).map_err(|_| 1)?;

    let controller = HyperVController::new(HyperVConfig {
        base_image: storage_root.join(WORKER_IMAGE_FILENAME),
        base_image_sha256: WORKER_IMAGE_SHA256.to_string(),
        workspace_root: storage_root.join("sandboxes"),
        scripts_dir: root
            .join("app")
            .join("night_shifts")
            .join("backends")
            .join("hyperv_scripts"),
        powershell_exe,
    });

    let engine =
        BrokerEngine::with_storage_root(root, storage_root, config, &controller, &store, &db);
    engine.drain_inbox().map_err(|_| 1)?;
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(code) => ExitCode::from(code as u8),
    }
}

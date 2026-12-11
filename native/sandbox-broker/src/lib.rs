//! Gate D1/D2 multi-VM offline sandbox lifecycle broker.
//!
//! Security boundary:
//! - Never imports an LLM SDK, network client, or repository code.
//! - Requests never name a host path; media is referenced only by request ID,
//!   opened no-follow with deny-write/delete sharing, verified against the
//!   NSWORKSPACE ISO-9660 descriptor layout and SHA-256 digest, and copied
//!   into protected storage before Hyper-V sees it.
//! - Enforces hard multi-VM concurrency, RAM, and vCPU caps in SQLite.

pub mod broker;
pub mod config;
pub mod hyperv;
pub mod protocol;
pub mod store;
pub mod win_security;

//! Gate D1/D2 wire contract: strict JSON decoding (rejecting duplicate keys),
//! request/receipt validation, and ISO-9660 NSWORKSPACE header checks.

use crate::config::HARD_MAX_ACTIVE_SANDBOXES;
use serde::de::{self, Deserializer, MapAccess, Visitor};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::fmt;
use std::io::{Read, Seek, SeekFrom};

pub const INSTALL_NAME: &str = "AiAgentSandbox";
pub const WORKER_IMAGE_FILENAME: &str = "worker-v2.vhdx";
pub const WORKER_IMAGE_SHA256: &str =
    "b4c599b19d72aff24e79ecabd2dd9517ed50be0b06467022c62bbd4ee394a00e";

pub const MAX_REQUEST_BYTES: usize = 16_384;
pub const MAX_RECEIPT_BYTES: usize = 65_536;
pub const MIN_MEMORY_MB: u32 = 1024;
pub const MAX_MEMORY_MB: u32 = 16_384;
pub const MIN_CPUS: u32 = 1;
pub const MAX_CPUS: u32 = 8;

pub const SECTOR_BYTES: u64 = 2048;
pub const MIN_ISO_BYTES: u64 = 18 * SECTOR_BYTES;
pub const MAX_ISO_BYTES: u64 = 64 * 1024 * 1024 * 1024;
pub const PVD_OFFSET: u64 = 16 * SECTOR_BYTES;

pub const ERROR_CODES: &[&str] = &[
    "invalid_request",
    "invalid_media",
    "broker_busy",
    "lifecycle_unknown",
    "job_already_registered",
    "sandbox_not_owned",
    "cleanup_unconfirmed",
    "internal_error",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProtocolError(pub String);

impl fmt::Display for ProtocolError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ProtocolError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BrokerAction {
    StartVm {
        job_id: String,
        iso_sha256: String,
        memory_mb: u32,
        cpus: u32,
    },
    DestroyVm {
        sandbox_id: String,
    },
    Reconcile {
        job_id: String,
    },
    Status,
}

impl BrokerAction {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::StartVm { .. } => "start_vm",
            Self::DestroyVm { .. } => "destroy_vm",
            Self::Reconcile { .. } => "reconcile",
            Self::Status => "status",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrokerRequest {
    pub request_id: String,
    pub action: BrokerAction,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrokerStatusPayload {
    pub worker_image_sha256: String,
    pub active_sandboxes: u32,
    pub max_active_sandboxes: u32,
    pub allocated_memory_mb: u32,
    pub max_total_memory_mb: u32,
    pub allocated_cpus: u32,
    pub max_total_cpus: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReceiptBody {
    Error { error_code: String },
    StartVm { sandbox_id: String, vm_id: String },
    Removed { already_absent: bool },
    Status(BrokerStatusPayload),
}

pub fn is_hex_id(value: &str) -> bool {
    value.len() == 32 && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

pub fn is_sha256(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

pub fn is_job_id(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|b| b.is_ascii_alphanumeric() || *b == b'_' || *b == b'-')
}

pub fn is_guid(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    for (i, &b) in bytes.iter().enumerate() {
        if matches!(i, 8 | 13 | 18 | 23) {
            if b != b'-' {
                return false;
            }
        } else if !b.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

/// Constant-time byte slice equality for hex digests.
pub fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Wrapper enforcing unique object keys across all nested JSON objects.
struct UniqueValue(Value);

impl<'de> de::Deserialize<'de> for UniqueValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct UniqueVisitor;

        impl<'de> Visitor<'de> for UniqueVisitor {
            type Value = UniqueValue;

            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("valid JSON without duplicate keys")
            }

            fn visit_bool<E>(self, v: bool) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::Bool(v)))
            }

            fn visit_i64<E>(self, v: i64) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::Number(v.into())))
            }

            fn visit_u64<E>(self, v: u64) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::Number(v.into())))
            }

            fn visit_f64<E: de::Error>(self, v: f64) -> Result<Self::Value, E> {
                serde_json::Number::from_f64(v)
                    .map(|n| UniqueValue(Value::Number(n)))
                    .ok_or_else(|| E::custom("non-JSON float constant"))
            }

            fn visit_str<E>(self, v: &str) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::String(v.to_owned())))
            }

            fn visit_string<E>(self, v: String) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::String(v)))
            }

            fn visit_unit<E>(self) -> Result<Self::Value, E> {
                Ok(UniqueValue(Value::Null))
            }

            fn visit_seq<A: de::SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                let mut vec = Vec::new();
                while let Some(elem) = seq.next_element::<UniqueValue>()? {
                    vec.push(elem.0);
                }
                Ok(UniqueValue(Value::Array(vec)))
            }

            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut obj = Map::new();
                while let Some((key, value)) = map.next_entry::<String, UniqueValue>()? {
                    if obj.contains_key(&key) {
                        return Err(de::Error::custom("duplicate JSON field"));
                    }
                    obj.insert(key, value.0);
                }
                Ok(UniqueValue(Value::Object(obj)))
            }
        }

        deserializer.deserialize_any(UniqueVisitor)
    }
}

fn decode_json_object(raw: &[u8], max_bytes: usize) -> Result<Map<String, Value>, ProtocolError> {
    if raw.is_empty() || raw.len() > max_bytes {
        return Err(ProtocolError("broker message outside byte limit".to_string()));
    }
    let text = std::str::from_utf8(raw)
        .map_err(|_| ProtocolError("invalid broker JSON".to_string()))?;
    let mut de = serde_json::Deserializer::from_str(text);
    let parsed: UniqueValue = de::Deserialize::deserialize(&mut de)
        .map_err(|_| ProtocolError("invalid broker JSON".to_string()))?;
    de.end()
        .map_err(|_| ProtocolError("invalid broker JSON".to_string()))?;
    match parsed.0 {
        Value::Object(map) => Ok(map),
        _ => Err(ProtocolError("broker message must be an object".to_string())),
    }
}

fn require_str<'a>(map: &'a Map<String, Value>, key: &str, err: &str) -> Result<&'a str, ProtocolError> {
    map.get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| ProtocolError(err.to_string()))
}

fn optional_u32(
    map: &Map<String, Value>,
    key: &str,
    default: u32,
    min: u32,
    max: u32,
) -> Result<u32, ProtocolError> {
    match map.get(key) {
        None => Ok(default),
        Some(Value::Number(num)) => {
            if num.is_f64() {
                return Err(ProtocolError("invalid sandbox resource limits".to_string()));
            }
            let Some(val) = num.as_u64() else {
                return Err(ProtocolError("invalid sandbox resource limits".to_string()));
            };
            if val < u64::from(min) || val > u64::from(max) {
                return Err(ProtocolError("invalid sandbox resource limits".to_string()));
            }
            Ok(val as u32)
        }
        Some(_) => Err(ProtocolError("invalid sandbox resource limits".to_string())),
    }
}

fn check_allowed_keys(
    map: &Map<String, Value>,
    required: &[&str],
    optional: &[&str],
) -> Result<(), ProtocolError> {
    for &req in required {
        if !map.contains_key(req) {
            return Err(ProtocolError("invalid broker request fields".to_string()));
        }
    }
    for key in map.keys() {
        let k = key.as_str();
        if !required.contains(&k) && !optional.contains(&k) {
            return Err(ProtocolError("invalid broker request fields".to_string()));
        }
    }
    Ok(())
}

pub fn decode_request(raw: &[u8]) -> Result<BrokerRequest, ProtocolError> {
    let map = decode_json_object(raw, MAX_REQUEST_BYTES)?;
    let request_id = require_str(&map, "request_id", "invalid broker request ID")?;
    if !is_hex_id(request_id) {
        return Err(ProtocolError("invalid broker request ID".to_string()));
    }
    let action_name = require_str(&map, "action", "invalid broker action")?;
    let action = match action_name {
        "start_vm" => {
            check_allowed_keys(
                &map,
                &["request_id", "action", "job_id", "iso_sha256"],
                &["memory_mb", "cpus"],
            )?;
            let job_id = require_str(&map, "job_id", "invalid broker job ID")?;
            if !is_job_id(job_id) {
                return Err(ProtocolError("invalid broker job ID".to_string()));
            }
            let iso_sha256 = require_str(&map, "iso_sha256", "invalid input ISO digest")?;
            if !is_sha256(iso_sha256) {
                return Err(ProtocolError("invalid input ISO digest".to_string()));
            }
            let memory_mb = optional_u32(&map, "memory_mb", 4096, MIN_MEMORY_MB, MAX_MEMORY_MB)?;
            let cpus = optional_u32(&map, "cpus", 2, MIN_CPUS, MAX_CPUS)?;
            BrokerAction::StartVm {
                job_id: job_id.to_owned(),
                iso_sha256: iso_sha256.to_owned(),
                memory_mb,
                cpus,
            }
        }
        "destroy_vm" => {
            check_allowed_keys(&map, &["request_id", "action", "sandbox_id"], &[])?;
            let sandbox_id = require_str(&map, "sandbox_id", "invalid sandbox ID")?;
            if !is_hex_id(sandbox_id) {
                return Err(ProtocolError("invalid sandbox ID".to_string()));
            }
            BrokerAction::DestroyVm {
                sandbox_id: sandbox_id.to_owned(),
            }
        }
        "reconcile" => {
            check_allowed_keys(&map, &["request_id", "action", "job_id"], &[])?;
            let job_id = require_str(&map, "job_id", "invalid broker job ID")?;
            if !is_job_id(job_id) {
                return Err(ProtocolError("invalid broker job ID".to_string()));
            }
            BrokerAction::Reconcile {
                job_id: job_id.to_owned(),
            }
        }
        "status" => {
            check_allowed_keys(&map, &["request_id", "action"], &[])?;
            BrokerAction::Status
        }
        _ => return Err(ProtocolError("invalid broker action".to_string())),
    };
    Ok(BrokerRequest {
        request_id: request_id.to_owned(),
        action,
    })
}

/// Serialize a canonical ASCII JSON receipt after validating all fields.
pub fn encode_receipt(
    request_id: &str,
    action: &str,
    body: &ReceiptBody,
) -> Result<Vec<u8>, ProtocolError> {
    if !is_hex_id(request_id) {
        return Err(ProtocolError("invalid receipt request ID".to_string()));
    }
    if !matches!(action, "start_vm" | "destroy_vm" | "reconcile" | "status") {
        return Err(ProtocolError("invalid receipt action".to_string()));
    }

    let mut obj: BTreeMap<&str, Value> = BTreeMap::new();
    obj.insert("action", Value::String(action.to_owned()));
    obj.insert("request_id", Value::String(request_id.to_owned()));

    match body {
        ReceiptBody::Error { error_code } => {
            if !ERROR_CODES.contains(&error_code.as_str()) {
                return Err(ProtocolError("invalid broker error code".to_string()));
            }
            obj.insert("ok", Value::Bool(false));
            obj.insert("error_code", Value::String(error_code.clone()));
        }
        ReceiptBody::StartVm { sandbox_id, vm_id } => {
            if action != "start_vm" || !is_hex_id(sandbox_id) || !is_guid(vm_id) {
                return Err(ProtocolError("invalid start_vm receipt fields".to_string()));
            }
            obj.insert("ok", Value::Bool(true));
            obj.insert("sandbox_id", Value::String(sandbox_id.clone()));
            obj.insert("vm_id", Value::String(vm_id.clone()));
        }
        ReceiptBody::Removed { already_absent } => {
            if !matches!(action, "destroy_vm" | "reconcile") {
                return Err(ProtocolError("invalid removal receipt action".to_string()));
            }
            obj.insert("ok", Value::Bool(true));
            obj.insert("already_absent", Value::Bool(*already_absent));
        }
        ReceiptBody::Status(status) => {
            if action != "status"
                || status.worker_image_sha256 != WORKER_IMAGE_SHA256
                || status.active_sandboxes > HARD_MAX_ACTIVE_SANDBOXES
            {
                return Err(ProtocolError("invalid status receipt fields".to_string()));
            }
            obj.insert("ok", Value::Bool(true));
            obj.insert(
                "worker_image_sha256",
                Value::String(status.worker_image_sha256.clone()),
            );
            obj.insert("active_sandboxes", Value::from(status.active_sandboxes));
            obj.insert(
                "max_active_sandboxes",
                Value::from(status.max_active_sandboxes),
            );
            obj.insert(
                "allocated_memory_mb",
                Value::from(status.allocated_memory_mb),
            );
            obj.insert(
                "max_total_memory_mb",
                Value::from(status.max_total_memory_mb),
            );
            obj.insert("allocated_cpus", Value::from(status.allocated_cpus));
            obj.insert("max_total_cpus", Value::from(status.max_total_cpus));
        }
    }

    let bytes = serde_json::to_vec(&obj)
        .map_err(|_| ProtocolError("failed to serialize broker receipt".to_string()))?;
    if bytes.is_empty() || bytes.len() > MAX_RECEIPT_BYTES || !bytes.is_ascii() {
        return Err(ProtocolError("broker receipt outside limits".to_string()));
    }
    Ok(bytes)
}

/// Validate the fixed Gate B non-bootable ISO-9660 NSWORKSPACE descriptor layout.
pub fn validate_iso_header<R: Read + Seek>(stream: &mut R, size: u64) -> Result<(), ProtocolError> {
    if !(MIN_ISO_BYTES..=MAX_ISO_BYTES).contains(&size) || !size.is_multiple_of(SECTOR_BYTES) {
        return Err(ProtocolError(
            "input ISO outside byte limit or not sector aligned".to_string(),
        ));
    }
    stream
        .seek(SeekFrom::Start(PVD_OFFSET))
        .map_err(|_| ProtocolError("failed seeking ISO primary volume descriptor".to_string()))?;

    let mut pvd = [0u8; SECTOR_BYTES as usize];
    stream
        .read_exact(&mut pvd)
        .map_err(|_| ProtocolError("truncated ISO primary volume descriptor".to_string()))?;

    let mut expected_vol = [b' '; 32];
    expected_vol[..11].copy_from_slice(b"NSWORKSPACE");
    if &pvd[..7] != b"\x01CD001\x01" || pvd[40..72] != expected_vol {
        return Err(ProtocolError(
            "not an NSWORKSPACE primary volume descriptor".to_string(),
        ));
    }

    let mut term = [0u8; SECTOR_BYTES as usize];
    stream
        .read_exact(&mut term)
        .map_err(|_| ProtocolError("truncated ISO volume set terminator".to_string()))?;

    let mut expected_term = [0u8; SECTOR_BYTES as usize];
    expected_term[..7].copy_from_slice(b"\xffCD001\x01");
    if term != expected_term {
        return Err(ProtocolError(
            "workspace DVD must have the Gate B nonbootable descriptor layout".to_string(),
        ));
    }

    stream
        .seek(SeekFrom::Start(0))
        .map_err(|_| ProtocolError("failed rewinding ISO stream".to_string()))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn sample_id() -> &'static str {
        "0123456789abcdef0123456789abcdef"
    }

    fn sample_sha() -> String {
        "a".repeat(64)
    }

    #[test]
    fn decodes_valid_start_vm_with_defaults() {
        let raw = format!(
            r#"{{"request_id":"{}","action":"start_vm","job_id":"sbx-1","iso_sha256":"{}"}}"#,
            sample_id(),
            sample_sha()
        );
        let req = decode_request(raw.as_bytes()).unwrap();
        assert_eq!(req.request_id, sample_id());
        assert_eq!(
            req.action,
            BrokerAction::StartVm {
                job_id: "sbx-1".to_string(),
                iso_sha256: sample_sha(),
                memory_mb: 4096,
                cpus: 2,
            }
        );
    }

    #[test]
    fn rejects_duplicate_json_keys() {
        let raw = format!(
            r#"{{"request_id":"{}","action":"status","action":"status"}}"#,
            sample_id()
        );
        assert!(decode_request(raw.as_bytes()).is_err());
    }

    #[test]
    fn rejects_unknown_fields_and_bad_limits() {
        let raw = format!(
            r#"{{"request_id":"{}","action":"status","extra":true}}"#,
            sample_id()
        );
        assert!(decode_request(raw.as_bytes()).is_err());

        let bad_mem = format!(
            r#"{{"request_id":"{}","action":"start_vm","job_id":"j1","iso_sha256":"{}","memory_mb":512}}"#,
            sample_id(),
            sample_sha()
        );
        assert!(decode_request(bad_mem.as_bytes()).is_err());
    }

    #[test]
    fn validates_gate_b_iso_header() {
        let mut buf = vec![0u8; MIN_ISO_BYTES as usize];
        let pvd = &mut buf[PVD_OFFSET as usize..(PVD_OFFSET + SECTOR_BYTES) as usize];
        pvd[..7].copy_from_slice(b"\x01CD001\x01");
        pvd[40..72].fill(b' ');
        pvd[40..51].copy_from_slice(b"NSWORKSPACE");
        let term_start = (PVD_OFFSET + SECTOR_BYTES) as usize;
        buf[term_start..term_start + 7].copy_from_slice(b"\xffCD001\x01");

        let mut cursor = Cursor::new(buf.clone());
        assert!(validate_iso_header(&mut cursor, buf.len() as u64).is_ok());

        // Corrupt terminator (e.g., El Torito boot record) -> rejected
        buf[term_start] = 0x00;
        let mut bad_cursor = Cursor::new(buf.clone());
        assert!(validate_iso_header(&mut bad_cursor, buf.len() as u64).is_err());
    }
}

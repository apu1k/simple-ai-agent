//! Native Win32 security primitives for the SYSTEM broker:
//! - Exact WinLocalSystemSid token check
//! - No-follow + deny-write/delete handle opening (zero TOCTOU on inbox files)
//! - Exclusive non-blocking broker file lock (LockFileEx)
//! - Clean fixed Windows environment construction
//! - Disk free-space queries

use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};

/// Guard holding the exclusive broker lock file handle.
pub struct BrokerLock {
    _file: File,
}

#[cfg(windows)]
mod platform {
    use super::*;
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::os::windows::io::{AsRawHandle, FromRawHandle};
    use std::ptr;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Security::{
        GetTokenInformation, IsWellKnownSid, TokenUser, WinLocalSystemSid, TOKEN_QUERY, TOKEN_USER,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, GetDiskFreeSpaceExW, GetDriveTypeW, GetFileAttributesW,
        GetFileInformationByHandle, LockFileEx, BY_HANDLE_FILE_INFORMATION,
        FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_OPEN_REPARSE_POINT,
        FILE_GENERIC_READ, FILE_SHARE_READ, INVALID_FILE_ATTRIBUTES, LOCKFILE_EXCLUSIVE_LOCK,
        LOCKFILE_FAIL_IMMEDIATELY, OPEN_EXISTING,
    };

    const DRIVE_FIXED: u32 = 3;
    use windows_sys::Win32::System::SystemInformation::{
        ComputerNameNetBIOS, GetComputerNameExW, GetSystemWindowsDirectoryW,
    };
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    use windows_sys::Win32::System::IO::OVERLAPPED;
    use windows_sys::Win32::UI::Shell::{SHGetFolderPathW, CSIDL_PROGRAM_FILES};

    fn wide_null(value: &OsStr) -> Vec<u16> {
        value.encode_wide().chain(std::iter::once(0)).collect()
    }

    pub fn is_local_system() -> bool {
        unsafe {
            let mut token: HANDLE = ptr::null_mut();
            if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
                return false;
            }
            let mut needed: u32 = 0;
            GetTokenInformation(token, TokenUser, ptr::null_mut(), 0, &mut needed);
            if needed < std::mem::size_of::<TOKEN_USER>() as u32 || needed > 64 * 1024 {
                CloseHandle(token);
                return false;
            }
            let mut buf = vec![0u8; needed as usize];
            let ok = GetTokenInformation(
                token,
                TokenUser,
                buf.as_mut_ptr().cast(),
                needed,
                &mut needed,
            );
            CloseHandle(token);
            if ok == 0 {
                return false;
            }
            let user = &*(buf.as_ptr().cast::<TOKEN_USER>());
            !user.User.Sid.is_null() && IsWellKnownSid(user.User.Sid, WinLocalSystemSid) != 0
        }
    }

    pub fn program_files() -> io::Result<PathBuf> {
        let mut buf = [0u16; 260];
        let hr = unsafe {
            SHGetFolderPathW(
                ptr::null_mut(),
                CSIDL_PROGRAM_FILES as i32,
                ptr::null_mut(),
                0,
                buf.as_mut_ptr(),
            )
        };
        if hr != 0 {
            return Err(io::Error::other("Program Files path unavailable"));
        }
        let len = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        Ok(PathBuf::from(String::from_utf16_lossy(&buf[..len])))
    }

    pub fn windows_directory() -> io::Result<PathBuf> {
        let mut buf = [0u16; 260];
        let count = unsafe { GetSystemWindowsDirectoryW(buf.as_mut_ptr(), buf.len() as u32) };
        if count == 0 || count as usize >= buf.len() {
            return Err(io::Error::other("Windows directory unavailable"));
        }
        Ok(PathBuf::from(String::from_utf16_lossy(
            &buf[..count as usize],
        )))
    }

    pub fn computer_name() -> io::Result<String> {
        let mut buf = [0u16; 256];
        let mut len = buf.len() as u32;
        let ok = unsafe { GetComputerNameExW(ComputerNameNetBIOS, buf.as_mut_ptr(), &mut len) };
        if ok == 0 || len == 0 || len as usize >= buf.len() {
            return Err(io::Error::other("local computer name unavailable"));
        }
        Ok(String::from_utf16_lossy(&buf[..len as usize]))
    }

    pub fn is_reparse_point(path: &Path) -> io::Result<bool> {
        let wide = wide_null(path.as_os_str());
        let attrs = unsafe { GetFileAttributesW(wide.as_ptr()) };
        if attrs == INVALID_FILE_ATTRIBUTES {
            return Err(io::Error::last_os_error());
        }
        Ok((attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
    }

    /// Verify a configured storage directory exists on a local fixed drive and
    /// neither the directory nor any ancestor is a reparse point.
    pub fn validate_storage_dir(path: &Path) -> io::Result<()> {
        let wide = wide_null(path.as_os_str());
        let attrs = unsafe { GetFileAttributesW(wide.as_ptr()) };
        if attrs == INVALID_FILE_ATTRIBUTES {
            return Err(io::Error::last_os_error());
        }
        if (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 || (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "storage directory must be a real non-reparse directory",
            ));
        }
        let mut root_drive: Option<PathBuf> = None;
        for ancestor in path.ancestors() {
            if ancestor.as_os_str().is_empty() {
                continue;
            }
            if ancestor.parent().is_none() {
                root_drive = Some(ancestor.to_path_buf());
                continue;
            }
            if is_reparse_point(ancestor)? {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "refusing reparse point in storage root path",
                ));
            }
        }
        let drive = root_drive.ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "missing storage drive root")
        })?;
        let drive_wide = wide_null(drive.as_os_str());
        let drive_type = unsafe { GetDriveTypeW(drive_wide.as_ptr()) };
        if drive_type != DRIVE_FIXED {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "storage root must be on a local fixed drive",
            ));
        }
        Ok(())
    }

    /// Verify no ancestor directory is a reparse point, then open a regular file
    /// with FILE_FLAG_OPEN_REPARSE_POINT and FILE_SHARE_READ (denying write/delete).
    pub fn open_nofollow_readonly(dir: &Path, filename: &str) -> io::Result<(File, u64)> {
        if filename.contains(['\\', '/', ':']) || filename == "." || filename == ".." {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid flat inbox filename",
            ));
        }
        for ancestor in dir.ancestors() {
            if ancestor.as_os_str().is_empty() {
                continue;
            }
            // Skip bare drive root like C:\
            if ancestor.parent().is_none() {
                continue;
            }
            if is_reparse_point(ancestor)? {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "refusing to traverse reparse point",
                ));
            }
        }
        let target = dir.join(filename);
        let wide = wide_null(target.as_os_str());
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                FILE_GENERIC_READ,
                FILE_SHARE_READ, // deny concurrent write and delete
                ptr::null(),
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT,
                ptr::null_mut(),
            )
        };
        if handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        let file = unsafe { File::from_raw_handle(handle as _) };
        let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
        let ok = unsafe { GetFileInformationByHandle(file.as_raw_handle() as HANDLE, &mut info) };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        if (info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)) != 0
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "refusing directory or reparse point inbox entry",
            ));
        }
        let size = (u64::from(info.nFileSizeHigh) << 32) | u64::from(info.nFileSizeLow);
        Ok((file, size))
    }

    pub fn acquire_broker_lock(path: &Path) -> io::Result<BrokerLock> {
        let file = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path)?;
        let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
        let ok = unsafe {
            LockFileEx(
                file.as_raw_handle() as HANDLE,
                LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                0,
                1,
                0,
                &mut overlapped,
            )
        };
        if ok == 0 {
            return Err(io::Error::new(
                io::ErrorKind::WouldBlock,
                "broker lock already held",
            ));
        }
        Ok(BrokerLock { _file: file })
    }

    pub fn free_disk_bytes(dir: &Path) -> io::Result<u64> {
        let wide = wide_null(dir.as_os_str());
        let mut avail: u64 = 0;
        let ok = unsafe {
            GetDiskFreeSpaceExW(
                wide.as_ptr(),
                &mut avail,
                ptr::null_mut(),
                ptr::null_mut(),
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(avail)
    }

    /// Clear inherited environment variables and install a minimal trusted Windows env.
    /// Returns the fixed path to Windows PowerShell 5.1.
    pub fn sanitize_environment(root: &Path) -> io::Result<PathBuf> {
        let windows = windows_directory()?;
        let system = windows.join("System32");
        let ps = system.join("WindowsPowerShell").join("v1.0");
        let computer = computer_name()?;
        let scratch = root.join("scratch");

        let existing: Vec<std::ffi::OsString> = std::env::vars_os().map(|(k, _)| k).collect();
        for key in existing {
            std::env::remove_var(key);
        }
        std::env::set_var("SystemRoot", &windows);
        std::env::set_var("WINDIR", &windows);
        std::env::set_var("ComSpec", system.join("cmd.exe"));
        std::env::set_var("COMPUTERNAME", computer);
        std::env::set_var("PATHEXT", ".COM;.EXE;.BAT;.CMD");
        std::env::set_var(
            "PATH",
            format!("{};{}", system.display(), ps.display()),
        );
        std::env::set_var("PSModulePath", ps.join("Modules"));
        std::env::set_var("TEMP", &scratch);
        std::env::set_var("TMP", &scratch);

        Ok(ps.join("powershell.exe"))
    }
}

#[cfg(not(windows))]
mod platform {
    use super::*;

    pub fn is_local_system() -> bool {
        false
    }

    pub fn program_files() -> io::Result<PathBuf> {
        Err(io::Error::other("requires Windows"))
    }

    pub fn is_reparse_point(path: &Path) -> io::Result<bool> {
        Ok(std::fs::symlink_metadata(path)?.file_type().is_symlink())
    }

    pub fn validate_storage_dir(path: &Path) -> io::Result<()> {
        let meta = std::fs::symlink_metadata(path)?;
        if !meta.file_type().is_dir() || meta.file_type().is_symlink() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "storage directory must be a real non-symlink directory",
            ));
        }
        Ok(())
    }

    pub fn open_nofollow_readonly(dir: &Path, filename: &str) -> io::Result<(File, u64)> {
        if filename.contains(['\\', '/', ':']) || filename == "." || filename == ".." {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid flat inbox filename",
            ));
        }
        let target = dir.join(filename);
        let meta = std::fs::symlink_metadata(&target)?;
        if !meta.file_type().is_file() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "refusing non-regular file",
            ));
        }
        let file = File::open(&target)?;
        Ok((file, meta.len()))
    }

    pub fn acquire_broker_lock(path: &Path) -> io::Result<BrokerLock> {
        let file = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path)?;
        Ok(BrokerLock { _file: file })
    }

    pub fn free_disk_bytes(_dir: &Path) -> io::Result<u64> {
        Ok(u64::MAX)
    }

    pub fn sanitize_environment(_root: &Path) -> io::Result<PathBuf> {
        Err(io::Error::other("requires Windows"))
    }
}

pub use platform::{
    acquire_broker_lock, free_disk_bytes, is_local_system, is_reparse_point,
    open_nofollow_readonly, program_files, sanitize_environment, validate_storage_dir,
};

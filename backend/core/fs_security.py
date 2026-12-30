"""Cross-platform fail-closed file ownership, NTFS ACLs, and confined file access."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    _INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
    _TOKEN_QUERY = 0x0008
    _TokenUser = 1
    _TokenOwner = 4
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    _ACL_REVISION = 2
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _ACCESS_DENIED_ACE_TYPE = 1
    _INHERITED_ACE = 0x10
    _SE_DACL_PRESENT = 0x0004
    _SE_DACL_PROTECTED = 0x1000
    _OBJECT_INHERIT_ACE = 0x01
    _CONTAINER_INHERIT_ACE = 0x02
    _NO_PROPAGATE_INHERIT_ACE = 0x04
    _INHERIT_ONLY_ACE = 0x08
    _FILE_ALL_ACCESS = 0x001F01FF
    _WRITE_ACCESS_MASK = (
        0x00000002  # FILE_WRITE_DATA / FILE_ADD_FILE
        | 0x00000004  # FILE_APPEND_DATA / FILE_ADD_SUBDIRECTORY
        | 0x00000010  # FILE_WRITE_EA
        | 0x00000040  # FILE_DELETE_CHILD
        | 0x00000100  # FILE_WRITE_ATTRIBUTES
        | 0x00010000  # DELETE
        | 0x00040000  # WRITE_DAC
        | 0x00080000  # WRITE_OWNER
        | 0x10000000  # GENERIC_ALL
        | 0x40000000  # GENERIC_WRITE
    )
    _CREATOR_OWNER_SID = "S-1-3-0"
    _SYSTEM_SID = "S-1-5-18"
    _ADMINS_SID = "S-1-5-32-544"
    _TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    _SDDL_REVISION_1 = 1
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _CREATE_NEW = 1
    _OPEN_EXISTING = 3
    _OPEN_ALWAYS = 4
    _FILE_SHARE_READ_WRITE = 0x01 | 0x02
    _FILE_SHARE_DELETE = 0x04
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_ATTRIBUTE_DIRECTORY = 0x10
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_READ_ATTRIBUTES = 0x80
    _READ_CONTROL = 0x00020000
    _SYNCHRONIZE = 0x00100000
    _DIRECTORY_ACCESS = _SYNCHRONIZE | _FILE_READ_ATTRIBUTES | 0x20  # FILE_TRAVERSE
    _OBJ_CASE_INSENSITIVE = 0x40
    _FILE_OPEN = 1
    _FILE_OPEN_IF = 3
    _FILE_DIRECTORY_FILE = 0x01
    _FILE_NON_DIRECTORY_FILE = 0x40
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x20
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _DELETE = 0x00010000
    _WRITE_DAC = 0x00040000
    _FileDispositionInfoEx = 21
    _FileRenameInfoEx = 22
    _FILE_RENAME_REPLACE_IF_EXISTS = 0x01
    _FILE_DISPOSITION_DELETE = 0x01
    _FILE_DISPOSITION_IGNORE_READONLY_ATTRIBUTE = 0x10
    _POSIX_SEMANTICS = 0x02
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _ERROR_FILE_EXISTS = 80
    _ERROR_ALREADY_EXISTS = 183

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class _OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class _IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FILE_RENAME_INFO(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", ctypes.c_ushort),
        ]

    class _ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [
            ("Header", _ACE_HEADER),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK), ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
        wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
    ]
    _ntdll.NtCreateFile.restype = wintypes.LONG
    _ntdll.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG

    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetFileAttributesW.restype = wintypes.DWORD
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)
    ]
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_SECURITY_ATTRIBUTES)]
    _kernel32.CreateDirectoryW.restype = wintypes.BOOL

    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _advapi32.GetLengthSid.restype = wintypes.DWORD
    _advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _advapi32.InitializeAcl.restype = wintypes.BOOL
    _advapi32.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _advapi32.AddAccessAllowedAceEx.restype = wintypes.BOOL
    _advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetSecurityInfo.restype = wintypes.DWORD
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityInfo.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetAce.restype = wintypes.BOOL

    def _sid_to_string(psid: int | ctypes.c_void_p) -> str:
        ptr = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(psid, ctypes.byref(ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(ptr.value)
        finally:
            _kernel32.LocalFree(ptr)

    @lru_cache(maxsize=1)
    def _current_token_sids() -> tuple[bytes, str, str]:
        """Return (user_sid_bytes, user_sid_str, owner_sid_str) for the process token."""
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            def _read_info(info_class: int) -> ctypes.Array:
                needed = wintypes.DWORD(0)
                _advapi32.GetTokenInformation(
                    token, info_class, None, 0, ctypes.byref(needed)
                )
                buf = ctypes.create_string_buffer(needed.value)
                if not _advapi32.GetTokenInformation(
                    token, info_class, buf, needed.value, ctypes.byref(needed)
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                return buf

            user_buf = _read_info(_TokenUser)
            user_struct = ctypes.cast(user_buf, ctypes.POINTER(_SID_AND_ATTRIBUTES)).contents
            sid_len = _advapi32.GetLengthSid(user_struct.Sid)
            user_sid_bytes = ctypes.string_at(user_struct.Sid, sid_len)
            user_sid_str = _sid_to_string(user_struct.Sid)

            owner_buf = _read_info(_TokenOwner)
            owner_ptr = ctypes.cast(owner_buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
            owner_sid_str = _sid_to_string(owner_ptr) if owner_ptr else user_sid_str
            return user_sid_bytes, user_sid_str, owner_sid_str
        finally:
            _kernel32.CloseHandle(token)

    def _build_owner_only_dacl(is_dir: bool) -> ctypes.Array:
        user_sid_bytes, _, _ = _current_token_sids()
        sid_buf = ctypes.create_string_buffer(user_sid_bytes, len(user_sid_bytes))
        acl_size = 8 + ctypes.sizeof(_ACCESS_ALLOWED_ACE) - 4 + len(user_sid_bytes) + 16
        acl_buf = ctypes.create_string_buffer(acl_size)
        if not _advapi32.InitializeAcl(acl_buf, acl_size, _ACL_REVISION):
            raise ctypes.WinError(ctypes.get_last_error())
        ace_flags = (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE) if is_dir else 0
        if not _advapi32.AddAccessAllowedAceEx(
            acl_buf, _ACL_REVISION, ace_flags, _FILE_ALL_ACCESS, sid_buf
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return acl_buf

    def _inspect_windows_acl(
        path: Path | None, fd: int | None, *, secret: bool = False, data: bool = False,
        protected: bool = False, handle: int | None = None,
    ) -> tuple[str, list[tuple[str, int, int]] | None]:
        """Return (owner_sid, allow_aces) where allow_aces is None if DACL is NULL."""
        owner_ptr = ctypes.c_void_p()
        dacl_ptr = ctypes.c_void_p()
        sd_ptr = ctypes.c_void_p()
        flags = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
        if fd is not None:
            handle = msvcrt.get_osfhandle(fd)
        if handle is not None:
            rc = _advapi32.GetSecurityInfo(
                handle,
                _SE_FILE_OBJECT,
                flags,
                ctypes.byref(owner_ptr),
                None,
                ctypes.byref(dacl_ptr),
                None,
                ctypes.byref(sd_ptr),
            )
        elif path is not None:
            rc = _advapi32.GetNamedSecurityInfoW(
                str(path),
                _SE_FILE_OBJECT,
                flags,
                ctypes.byref(owner_ptr),
                None,
                ctypes.byref(dacl_ptr),
                None,
                ctypes.byref(sd_ptr),
            )
        else:
            raise ValueError("path or fd is required")
        if rc != 0:
            raise ctypes.WinError(rc)
        try:
            owner_sid = _sid_to_string(owner_ptr.value) if owner_ptr.value else ""
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            if not _advapi32.GetSecurityDescriptorControl(
                sd_ptr, ctypes.byref(control), ctypes.byref(revision)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if not control.value & _SE_DACL_PRESENT or not dacl_ptr.value:
                return owner_sid, None
            if (secret or protected) and not control.value & _SE_DACL_PROTECTED:
                raise ValueError(f"{path} has overly permissive permissions (unprotected DACL)")
            acl_info = _ACL_SIZE_INFORMATION()
            if not _advapi32.GetAclInformation(
                dacl_ptr.value,
                ctypes.byref(acl_info),
                ctypes.sizeof(acl_info),
                2,  # AclSizeInformation
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            allow_aces: list[tuple[str, int, int]] = []
            for idx in range(acl_info.AceCount):
                ace_ptr = ctypes.c_void_p()
                if not _advapi32.GetAce(dacl_ptr.value, idx, ctypes.byref(ace_ptr)):
                    raise ctypes.WinError(ctypes.get_last_error())
                header = ctypes.cast(ace_ptr.value, ctypes.POINTER(_ACE_HEADER)).contents
                if secret or data:
                    if header.AceType not in (_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_DENIED_ACE_TYPE):
                        raise ValueError(f"{path} has unsupported DACL ACE type {header.AceType}")
                    if secret and header.AceFlags & _INHERITED_ACE:
                        raise ValueError(f"{path} has overly permissive permissions (inherited ACE)")
                if header.AceType == _ACCESS_ALLOWED_ACE_TYPE:
                    ace = ctypes.cast(
                        ace_ptr.value, ctypes.POINTER(_ACCESS_ALLOWED_ACE)
                    ).contents
                    sid_addr = ace_ptr.value + _ACCESS_ALLOWED_ACE.SidStart.offset
                    allow_aces.append((_sid_to_string(sid_addr), int(ace.Mask), int(header.AceFlags)))
            return owner_sid, allow_aces
        finally:
            if sd_ptr.value:
                _kernel32.LocalFree(sd_ptr.value)

    def _final_path_for_handle(handle: int) -> Path:
        needed = _kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if needed == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_unicode_buffer(needed + 1)
        written = _kernel32.GetFinalPathNameByHandleW(handle, buf, needed + 1, 0)
        if written == 0 or written >= len(buf):
            raise ctypes.WinError(ctypes.get_last_error())
        raw = buf.value
        if raw.startswith("\\\\?\\UNC\\"):
            raw = "\\\\" + raw[8:]
        elif raw.startswith("\\\\?\\"):
            raw = raw[4:]
        return Path(raw)

    def _check_handle(handle: int, path: Path, *, directory: bool) -> None:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "Reparse point not allowed", str(path))
        if bool(info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise OSError(errno.ENOTDIR if directory else errno.EISDIR, "Wrong file type", str(path))

    def _file_descriptor(handle: int, path: Path, flags: int, *, root: Path | None = None) -> int:
        """Take ownership of a file handle, never truncating before validation."""
        try:
            _check_handle(handle, path, directory=False)
            if root is not None and not _final_path_for_handle(handle).is_relative_to(root):
                raise OSError(errno.ELOOP, "File escaped confined root", str(path))
            crt_flags = os.O_BINARY | (flags & (os.O_RDWR | os.O_WRONLY | os.O_APPEND))
            fd = msvcrt.open_osfhandle(handle, crt_flags)
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Not a regular file", str(path))
            if flags & os.O_TRUNC:
                os.ftruncate(fd, 0)
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def _private_attributes(*, is_dir=False):
        _, user_sid, _ = _current_token_sids()
        descriptor = ctypes.c_void_p()
        inheritance = "OICI" if is_dir else ""
        if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:P(A;{inheritance};FA;;;{user_sid})", _SDDL_REVISION_1, ctypes.byref(descriptor), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
            yield ctypes.byref(attributes)
        finally:
            _kernel32.LocalFree(descriptor)

    def _windows_open_file(
        path: Path, flags: int, attributes=None, *, write_dac: bool = False, share_delete: bool = True,
    ) -> int:
        access = _GENERIC_READ if not flags & os.O_WRONLY else 0
        if flags & (os.O_RDWR | os.O_WRONLY):
            access |= _GENERIC_WRITE | _FILE_READ_ATTRIBUTES
        if write_dac:
            access |= _WRITE_DAC
        disposition = _OPEN_EXISTING
        if flags & os.O_CREAT:
            disposition = _CREATE_NEW if flags & os.O_EXCL else _OPEN_ALWAYS
        share = _FILE_SHARE_READ_WRITE | (_FILE_SHARE_DELETE if share_delete else 0)
        handle = _kernel32.CreateFileW(
            str(path), access, share,
            attributes, disposition, _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        return _file_descriptor(handle, path, flags)

    def _windows_update_entry(source: Path, destination: Path | None = None) -> None:
        # MoveFileEx can still deny replacement of an open destination even
        # with FILE_SHARE_DELETE. NTFS POSIX semantics detach its name now,
        # while existing readers continue to own the old snapshot.
        handle = _kernel32.CreateFileW(
            str(source), _DELETE, _FILE_SHARE_READ_WRITE | _FILE_SHARE_DELETE,
            None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if destination is None:
                kind = _FileDispositionInfoEx
                data = wintypes.DWORD(
                    _FILE_DISPOSITION_DELETE | _POSIX_SEMANTICS | _FILE_DISPOSITION_IGNORE_READONLY_ATTRIBUTE
                )
            else:
                kind = _FileRenameInfoEx
                name = str(destination.absolute()).encode("utf-16-le")
                data = ctypes.create_string_buffer(ctypes.sizeof(_FILE_RENAME_INFO) + len(name))
                info = _FILE_RENAME_INFO.from_buffer(data)
                info.Flags = _FILE_RENAME_REPLACE_IF_EXISTS | _POSIX_SEMANTICS
                info.FileNameLength = len(name)
                ctypes.memmove(ctypes.addressof(data) + _FILE_RENAME_INFO.FileName.offset, name, len(name))
            if _kernel32.SetFileInformationByHandle(handle, kind, ctypes.byref(data), ctypes.sizeof(data)):
                return
            error = ctypes.get_last_error()
            if error not in (1, 50, 87):  # Filesystem does not implement the extended information classes.
                raise ctypes.WinError(error)
        finally:
            _kernel32.CloseHandle(handle)
        if destination is None:
            source.unlink(missing_ok=True)
        else:
            source.replace(destination)

    def _open_at(parent: int, part: str, *, directory: bool, create: bool) -> int:
        """Open one NT name relative to an already checked directory, like openat."""
        length = len(part.encode("utf-16-le"))
        if length > 65532:
            raise OSError(errno.ENAMETOOLONG, "Component too long")
        name = _UNICODE_STRING(length, length + 2, part)
        attrs = _OBJECT_ATTRIBUTES(
            ctypes.sizeof(_OBJECT_ATTRIBUTES), parent, ctypes.pointer(name), _OBJ_CASE_INSENSITIVE,
        )
        handle = wintypes.HANDLE()
        io = _IO_STATUS_BLOCK()
        options = _FILE_OPEN_REPARSE_POINT | _FILE_SYNCHRONOUS_IO_NONALERT
        share = _FILE_SHARE_READ_WRITE
        if directory:
            access = _DIRECTORY_ACCESS
            options |= _FILE_DIRECTORY_FILE
        else:
            access = _GENERIC_WRITE | _FILE_READ_ATTRIBUTES if create else _GENERIC_READ
            options |= _FILE_NON_DIRECTORY_FILE
            share |= _FILE_SHARE_DELETE
        # FILE_OPEN_IF creates only if missing, without a second path lookup.
        status = _ntdll.NtCreateFile(
            ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attrs), ctypes.byref(io), None,
            _FILE_ATTRIBUTE_NORMAL, share, _FILE_OPEN_IF if create else _FILE_OPEN,
            options, None, 0,
        )
        if status < 0:
            raise ctypes.WinError(_ntdll.RtlNtStatusToDosError(status))
        return handle.value

    def _windows_confined_fd(
        root: Path, relative: Path, *, writing: bool = False, create_parents: bool = False,
    ) -> int:
        parts = relative.parts
        if any(":" in p or p.endswith((" ", ".")) for p in parts):
            raise ValueError("Invalid relative path")
        # Pin the entire ancestry without FILE_SHARE_DELETE until validation is
        # complete. A directory must not be moved outside the root mid-creation.
        with ExitStack() as pins:
            parent = _kernel32.CreateFileW(
                str(root), _DIRECTORY_ACCESS, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None,
            )
            if parent == _INVALID_HANDLE_VALUE:
                raise ctypes.WinError(ctypes.get_last_error())
            pins.callback(_kernel32.CloseHandle, parent)
            _check_handle(parent, root, directory=True)
            root_real = _final_path_for_handle(parent)
            for part in parts[:-1]:
                parent = _open_at(parent, part, directory=True, create=writing and create_parents)
                pins.callback(_kernel32.CloseHandle, parent)
                _check_handle(parent, root / relative, directory=True)
                if not _final_path_for_handle(parent).is_relative_to(root_real):
                    raise OSError(errno.ELOOP, "Directory escaped confined root", str(relative))
            handle = _open_at(parent, parts[-1], directory=False, create=writing)
            return _file_descriptor(
                handle, root / relative, os.O_WRONLY if writing else os.O_RDONLY, root=root_real,
            )


def is_symlink_or_reparse(path: Path) -> bool:
    """Return True when `path` is a symlink or Windows NTFS reparse point/junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    if IS_WINDOWS:
        attrs = _kernel32.GetFileAttributesW(str(path))
        if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


def protect_private_path(path: Path, *, is_dir: bool = False) -> None:
    """Restrict `path` to owner-only access (0600/0700 on POSIX, protected DACL on Windows)."""
    if IS_WINDOWS:
        acl_buf = _build_owner_only_dacl(is_dir=is_dir)
        rc = _advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl_buf,
            None,
        )
        if rc != 0:
            raise ctypes.WinError(rc)
        return
    os.chmod(path, 0o700 if is_dir else 0o600)


def protect_private_fd(fd: int, path: Path | None = None, *, is_dir: bool = False) -> None:
    """Restrict an open descriptor to owner-only access."""
    if IS_WINDOWS:
        acl_buf = _build_owner_only_dacl(is_dir=is_dir)
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        rc = _advapi32.SetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl_buf,
            None,
        )
        if rc != 0:
            if path is not None:
                protect_private_path(path, is_dir=is_dir)
                return
            raise ctypes.WinError(rc)
        return
    os.fchmod(fd, 0o700 if is_dir else 0o600)


def is_owned_by_current_user(
    path: Path | None = None,
    *,
    info: os.stat_result | None = None,
    fd: int | None = None,
) -> bool:
    """Return True if the file or descriptor is owned by the current user."""
    if not IS_WINDOWS:
        if info is None:
            if fd is not None:
                info = os.fstat(fd)
            elif path is not None:
                info = path.lstat()
            else:
                return False
        return info.st_uid == os.getuid()
    try:
        owner_sid, _ = _inspect_windows_acl(path, fd)
    except OSError:
        return False
    _, user_sid, token_owner_sid = _current_token_sids()
    return owner_sid in {user_sid, token_owner_sid}


def verify_trusted_executable_path(path: Path, *, fd: int, root: Path | None = None) -> None:
    """Verify an open launcher and the directories that could replace it under its install root."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Expected a single-link regular file")
    if not IS_WINDOWS:
        verify_private_path(path, info=info, fd=fd, secret=False)
        return

    _, user_sid, token_owner_sid = _current_token_sids()
    trusted = {user_sid, token_owner_sid, _SYSTEM_SID, _ADMINS_SID, _TRUSTED_INSTALLER_SID}

    def check(owner, allow_aces, *, is_dir=False):
        if owner not in trusted or allow_aces is None:
            raise ValueError("Untrusted executable owner or permissions")
        for sid, mask, flags in allow_aces:
            # Program Files uses this template for new children, not the directory itself.
            if is_dir and sid == _CREATOR_OWNER_SID and flags & _INHERIT_ONLY_ACE:
                continue
            if sid == _CREATOR_OWNER_SID or (sid not in trusted and mask & _WRITE_ACCESS_MASK):
                raise ValueError("Untrusted executable owner or permissions")

    # Strict ACE decoding rejects object and conditional grants rather than ignoring them.
    check(*_inspect_windows_acl(path, fd, data=True))
    if _final_path_for_handle(msvcrt.get_osfhandle(fd)) != path.absolute():
        raise ValueError("Unexpected executable path")
    base = root or path.parent
    for relative in path.relative_to(base).parents:
        parent = base / relative
        handle = _kernel32.CreateFileW(
            str(parent), _DIRECTORY_ACCESS | _READ_CONTROL, _FILE_SHARE_READ_WRITE,
            None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            _check_handle(handle, parent, directory=True)
            check(*_inspect_windows_acl(parent, None, data=True, handle=handle), is_dir=True)
        finally:
            _kernel32.CloseHandle(handle)


def verify_private_path(
    path: Path,
    *,
    info: os.stat_result | None = None,
    fd: int | None = None,
    secret: bool = True,
    is_dir: bool = False,
    data: bool = False,
    protected: bool = False,
) -> None:
    """Fail-closed check that `path` is not a link, has expected type, owner, and strict permissions."""
    if is_symlink_or_reparse(path):
        raise ValueError(f"{path} must not be a symbolic link")
    if info is None:
        info = os.fstat(fd) if fd is not None else path.lstat()
    if is_dir:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"{path} must be a regular directory (not a symlink)")
    elif not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} must be a regular file (not a symlink or special file)")

    if not IS_WINDOWS:
        uid = os.getuid()
        if info.st_uid != uid:
            raise ValueError(f"{path} must be owned by the current user (uid {uid})")
        forbidden = 0o077 if secret else 0o022
        if info.st_mode & forbidden:
            target_mode = "700" if is_dir else ("600" if secret else "644")
            raise ValueError(
                f"{path} has overly permissive permissions ({oct(stat.S_IMODE(info.st_mode))}); "
                f"run `chmod {target_mode} {path}`"
            )
        return

    try:
        owner_sid, allow_aces = _inspect_windows_acl(path, fd, secret=secret, data=data, protected=protected)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if data and isinstance(exc, PermissionError):
            raise  # Allow the data-path verifier to retry a Windows sharing conflict.
        raise ValueError(f"{path} NTFS ACL could not be verified") from exc
    _, user_sid, token_owner_sid = _current_token_sids()
    allowed_owners = {user_sid, token_owner_sid}
    if data and not protected:
        # Administrators and SYSTEM can provision files for a non-admin service.
        allowed_owners |= {_SYSTEM_SID, _ADMINS_SID}
    if owner_sid not in allowed_owners:
        raise ValueError(f"{path} is not owned by the running account or a permitted administrator ({user_sid})")
    if allow_aces is None:
        raise ValueError(
            f"{path} has overly permissive permissions (NULL DACL); "
            f'run `icacls "{path}" /inheritance:r /grant:r "*{user_sid}:F"`'
        )
    if data:
        allowed_sids = {user_sid, _SYSTEM_SID, _ADMINS_SID}
        if any(mask and sid not in allowed_sids for sid, mask, _ in allow_aces):
            raise ValueError(f"{path} grants access outside the service account, SYSTEM, and Administrators")
        if is_dir:
            inherit = _OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE
            flags_mask = inherit | _NO_PROPAGATE_INHERIT_ACE | _INHERIT_ONLY_ACE
            if not any(sid == user_sid and mask & _FILE_ALL_ACCESS == _FILE_ALL_ACCESS
                       and flags & flags_mask == inherit for sid, mask, flags in allow_aces):
                raise ValueError(f"{path} needs a full-control ACE for {user_sid} inherited by files and folders")
    elif secret:
        allowed_sids = {user_sid}
        for trustee_sid, mask, _ in allow_aces:
            if mask and trustee_sid not in allowed_sids:
                raise ValueError(
                    f"{path} has overly permissive permissions (ACE for {trustee_sid}); "
                    f'run `icacls "{path}" /inheritance:r /grant:r "*{user_sid}:F"`'
                )
    else:
        privileged_sids = {user_sid, token_owner_sid, _SYSTEM_SID, _ADMINS_SID}
        for trustee_sid, mask, _ in allow_aces:
            if trustee_sid not in privileged_sids and (mask & _WRITE_ACCESS_MASK):
                raise ValueError(
                    f"{path} has overly permissive permissions (writable by {trustee_sid}); "
                    f'run `icacls "{path}" /inheritance:r /grant:r "*{user_sid}:F"`'
                )


def ensure_private_dir(path: Path) -> Path:
    """Create `path` if missing with private owner-only permissions and verify it."""
    if is_symlink_or_reparse(path):
        raise ValueError(f"{path} must not be a symbolic link")
    _make_private_dir(path)
    verify_private_path(path, secret=True, is_dir=True)
    return path


def _make_private_dir(path: Path) -> None:
    if not IS_WINDOWS:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _private_attributes(is_dir=True) as attributes:
        if not _kernel32.CreateDirectoryW(str(path), attributes):
            error = ctypes.get_last_error()
            if error != _ERROR_ALREADY_EXISTS:
                raise ctypes.WinError(error)


def ensure_private_data_root(path: Path) -> None:
    """Check the Windows service account's protected, inheritable data boundary."""
    if not IS_WINDOWS:
        return
    try:
        if is_symlink_or_reparse(path):
            raise ValueError(f"{path} must not be a symbolic link or junction")
        _make_private_dir(path)
        verify_private_path(path, secret=False, is_dir=True, data=True, protected=True)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Windows data directory is not private: {exc}. "
            "Use a new data directory under a trusted parent, or correct its NTFS ACL as the service account. "
            "Check existing data separately before migrating it."
        ) from exc


def fsync_dir(directory: Path) -> None:
    """Flush directory entry metadata; propagate real I/O failures."""
    if IS_WINDOWS:
        return
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EROFS, errno.ENOTSUP):
            raise
    finally:
        os.close(dir_fd)


def _retry_sharing(operation, *args, **kwargs):
    if IS_WINDOWS:
        for delay in (0.002, 0.005, 0.010, 0.020, 0.040):
            try:
                return operation(*args, **kwargs)
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (None, 5, 32):
                    raise
                time.sleep(delay)
    return operation(*args, **kwargs)


def unlink_force(path: Path) -> None:
    """Remove a file, surfacing persistent conflicts to the revoking caller."""
    if IS_WINDOWS:
        try:
            _retry_sharing(_windows_update_entry, path)
        except FileNotFoundError:
            pass
    else:
        path.unlink(missing_ok=True)


def open_regular_nofollow(
    path: Path,
    flags: int = os.O_RDONLY,
    mode: int = 0o600,
    *,
    write_dac: bool = False,
    share_delete: bool = True,
) -> int:
    """Open without following links; optionally request WRITE_DAC or pin the name on Windows."""
    path = Path(path)
    if not IS_WINDOWS:
        open_flags = flags
        if hasattr(os, "O_NOFOLLOW"):
            open_flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            open_flags |= os.O_NONBLOCK
        return os.open(path, open_flags, mode)

    if flags & os.O_CREAT and not mode & 0o077:
        with _private_attributes() as attributes:
            return _retry_sharing(
                _windows_open_file, path, flags, attributes, write_dac=write_dac, share_delete=share_delete,
            )
    return _retry_sharing(_windows_open_file, path, flags, write_dac=write_dac, share_delete=share_delete)


@contextmanager
def open_confined_regular(
    root: Path,
    relative: Path,
    *,
    writing: bool = False,
    create_parents: bool = False,
    mode: int = 0o600,
    single_link: bool = False,
) -> BinaryIO:
    """Open a regular file confined under `root` without following any symlink/junction."""
    root = Path(root)
    relative = Path(relative)
    if relative.anchor or not relative.parts or any(p in ("", ".", "..") or "\0" in p for p in relative.parts):
        raise ValueError("Invalid relative path")
    if not IS_WINDOWS:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        dir_fd = os.open(root, dir_flags)
        try:
            for part in relative.parts[:-1]:
                if writing and create_parents:
                    try:
                        os.mkdir(part, 0o700, dir_fd=dir_fd)
                    except FileExistsError:
                        pass
                child = os.open(part, dir_flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = child
            flags = (os.O_WRONLY | os.O_CREAT) if writing else os.O_RDONLY
            file_fd = os.open(
                relative.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=dir_fd
            )
            with os.fdopen(file_fd, "wb" if writing else "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise OSError(errno.EINVAL, "Not a regular file", str(root / relative))
                if single_link and info.st_nlink != 1:
                    raise PermissionError(errno.EACCES, "Hard-linked file", str(root / relative))
                if writing:
                    stream.truncate()
                yield stream
        finally:
            os.close(dir_fd)
        return

    fd = _windows_confined_fd(root, relative, writing=writing, create_parents=create_parents)
    with os.fdopen(fd, "wb" if writing else "rb") as stream:
        if single_link and os.fstat(stream.fileno()).st_nlink != 1:
            raise PermissionError(errno.EACCES, "Hard-linked file", str(root / relative))
        if writing:
            stream.truncate()
        yield stream


def create_private_temp_file(
    directory: Path,
    *,
    prefix: str = ".tmp-",
    suffix: str = "",
) -> tuple[int, Path]:
    """Create a new regular temporary file with owner-only ACL/mode AT creation time.

    On Windows this uses Win32 CreateFileW + SDDL protected owner-only DACL with
    share_mode=0 so no other user or process can ever open a handle before secrets
    or private data are written. On POSIX tempfile.mkstemp creates the file with 0o600.
    """
    directory = Path(directory)
    if not IS_WINDOWS:
        fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(directory))
        return fd, Path(tmp_name)

    with _private_attributes() as attributes:
        for _ in range(128):
            candidate = directory / f"{prefix}{secrets.token_hex(8)}{suffix}"
            handle = _kernel32.CreateFileW(
                str(candidate),
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                attributes,
                _CREATE_NEW,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle != _INVALID_HANDLE_VALUE:
                try:
                    fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
                except BaseException:
                    _kernel32.CloseHandle(handle)
                    unlink_force(candidate)
                    raise
                return fd, candidate
            err = ctypes.get_last_error()
            if err in (_ERROR_FILE_EXISTS, _ERROR_ALREADY_EXISTS):
                continue
            raise ctypes.WinError(err)
        raise FileExistsError(f"Could not allocate unique private temp file in {directory}")


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    private: bool = False,
    mode: int = 0o600,
) -> None:
    """Atomically write bytes to `path`, closing handle before replace for Windows compatibility."""
    path = Path(path)
    if private:
        fd, temp = create_private_temp_file(path.parent, prefix=f".{path.name}.")
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        temp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            if not IS_WINDOWS:
                effective_mode = ((mode & 0o700) or 0o600) if private else mode
                os.fchmod(handle.fileno(), effective_mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if not private and not IS_WINDOWS:
            os.chmod(temp, mode)
        if IS_WINDOWS:
            _retry_sharing(_windows_update_entry, temp, path)
        else:
            temp.replace(path)
        fsync_dir(path.parent)
    finally:
        unlink_force(temp)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    private: bool = False,
    mode: int = 0o600,
) -> None:
    """Atomically write UTF-8 text to `path`."""
    atomic_write_bytes(path, text.encode("utf-8"), private=private, mode=mode)

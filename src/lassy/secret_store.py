"""User-bound Windows DPAPI storage for the local runner credential."""

from __future__ import annotations

import ctypes
import hashlib
import ntpath
import os
import subprocess
from ctypes import wintypes
from pathlib import Path


CRYPTPROTECT_UI_FORBIDDEN = 0x1


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


class RunnerSecretStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "runner-secret.dpapi"

    def set(self, secret: str) -> str:
        if len(secret) < 32:
            raise ValueError("runner secret must be at least 32 characters")
        encrypted = _protect(secret.encode("utf-8"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_bytes(encrypted)
        try:
            _restrict_file_permissions(temp)
            temp.replace(self.path)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        return fingerprint(secret)

    def get(self) -> str:
        if not self.path.exists():
            raise FileNotFoundError("runner credential has not been initialized")
        return _unprotect(self.path.read_bytes()).decode("utf-8")

    def fingerprint(self) -> str | None:
        if not self.path.exists():
            return None
        return fingerprint(self.get())


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def _icacls_executable() -> str:
    system_root = (os.environ.get("SystemRoot") or os.environ.get("windir") or "").strip()
    if not system_root:
        raise OSError(
            "SystemRoot environment variable is required to locate icacls.exe; "
            "refusing to look it up on PATH"
        )
    return ntpath.join(system_root, "System32", "icacls.exe")


def _restrict_file_permissions(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    username = os.environ.get("USERNAME", "").strip()
    if not username:
        raise OSError("USERNAME environment variable is required to set Windows file ACLs")
    domain = os.environ.get("USERDOMAIN", "").strip()
    principal = f"{domain}\\{username}" if domain else username
    icacls = _icacls_executable()
    result = subprocess.run(
        [
            icacls,
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"{principal}:(F)",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise OSError(f"icacls failed with exit code {result.returncode}: {detail}")


def _protect(value: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI credential storage is available only on Windows")
    return _crypt_protect(value)


def _unprotect(value: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI credential storage is available only on Windows")
    return _crypt_unprotect(value)


def _blob(value: bytes) -> tuple[DataBlob, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(value)
    blob = DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    return blob, buffer


def _crypt_protect(value: bytes) -> bytes:
    source, source_buffer = _blob(value)
    destination = DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    if not crypt32.CryptProtectData(
        ctypes.byref(source),
        "LASSY runner credential",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(destination),
    ):
        raise ctypes.WinError()
    del source_buffer
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        kernel32.LocalFree(destination.pbData)


def _crypt_unprotect(value: bytes) -> bytes:
    source, source_buffer = _blob(value)
    destination = DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(destination),
    ):
        raise ctypes.WinError()
    del source_buffer
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        kernel32.LocalFree(destination.pbData)

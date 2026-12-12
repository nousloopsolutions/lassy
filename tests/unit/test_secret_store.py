from lassy.secret_store import fingerprint


def test_secret_fingerprint_is_short_and_stable() -> None:
    assert fingerprint("a" * 32) == "3ba3f5f43b92"


def test_runner_secret_set_reads_stdin(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    import lassy.secret_store as ss
    from lassy.cli import app

    got = {}
    monkeypatch.setattr(
        ss.RunnerSecretStore, "set", lambda self, s: got.setdefault("s", s) and "fp"
    )
    ok = CliRunner().invoke(
        app, ["runner-secret-set", "--data-dir", str(tmp_path), "--stdin"], input="x" * 40 + "\r\n"
    )
    assert ok.exit_code == 0 and got["s"] == "x" * 40 and "x" * 40 not in ok.output
    short = CliRunner().invoke(
        app, ["runner-secret-set", "--data-dir", str(tmp_path), "--stdin"], input="short\n"
    )
    assert short.exit_code != 0


def test_cli_runner_once_handles_secret_store_oserror(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    import lassy.secret_store as ss
    from lassy.cli import app

    monkeypatch.delenv("LASSY_RUNNER_SECRET", raising=False)
    workspaces = tmp_path / "workspaces.yaml"
    workspaces.write_text("workspaces: {}\n", encoding="utf-8")

    def fail_get(self) -> str:
        raise OSError("dpapi failure")

    monkeypatch.setattr(ss.RunnerSecretStore, "get", fail_get)
    result = CliRunner().invoke(
        app,
        [
            "runner-once",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "runner-1",
            "--workspace-config",
            str(workspaces),
            "--data-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 2
    assert not isinstance(result.exception, OSError)
    assert "failed to read runner credential" in result.output


def test_cli_runner_secret_status_handles_oserror(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    import lassy.secret_store as ss
    from lassy.cli import app

    def fail_fingerprint(self) -> str | None:
        raise OSError("dpapi failure")

    monkeypatch.setattr(ss.RunnerSecretStore, "fingerprint", fail_fingerprint)
    result = CliRunner().invoke(app, ["runner-secret-status", "--data-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert not isinstance(result.exception, OSError)
    assert "failed to read runner credential" in result.output


def test_cli_runner_secret_set_handles_oserror(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    import lassy.secret_store as ss
    from lassy.cli import app

    def fail_set(self, secret: str) -> str:
        raise OSError("dpapi failure")

    monkeypatch.setattr(ss.RunnerSecretStore, "set", fail_set)
    result = CliRunner().invoke(
        app,
        ["runner-secret-set", "--data-dir", str(tmp_path), "--stdin"],
        input="x" * 40 + "\n",
    )
    assert result.exit_code == 2
    assert not isinstance(result.exception, OSError)
    assert "failed to store runner credential" in result.output


def test_secret_store_set_restricts_acl_with_icacls_on_windows(monkeypatch, tmp_path) -> None:
    import subprocess

    import lassy.secret_store as ss

    monkeypatch.setattr(ss.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "runner_svc")
    monkeypatch.setenv("USERDOMAIN", "WORKGROUP")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(ss, "_protect", lambda value: b"dpapi:" + value)

    chmod_calls: list[tuple[object, int]] = []
    monkeypatch.setattr(ss.os, "chmod", lambda path, mode: chmod_calls.append((path, mode)))

    icacls_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        icacls_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    fp = ss.RunnerSecretStore(tmp_path).set("s" * 32)
    assert fp == ss.fingerprint("s" * 32)
    assert chmod_calls == []
    assert icacls_calls == [
        [
            "C:\\Windows\\System32\\icacls.exe",
            str(tmp_path / "runner-secret.tmp"),
            "/inheritance:r",
            "/grant:r",
            "WORKGROUP\\runner_svc:(F)",
        ]
    ]
    assert (tmp_path / "runner-secret.dpapi").read_bytes() == b"dpapi:" + b"s" * 32


def test_secret_store_set_uses_0600_on_posix(monkeypatch, tmp_path) -> None:
    import os
    import stat

    import lassy.secret_store as ss

    if os.name == "nt":
        return

    monkeypatch.setattr(ss, "_protect", lambda value: b"dpapi:" + value)
    ss.RunnerSecretStore(tmp_path).set("s" * 32)
    mode = stat.S_IMODE((tmp_path / "runner-secret.dpapi").stat().st_mode)
    assert mode == 0o600


def test_dpapi_configures_ctypes_argtypes_and_restype(monkeypatch) -> None:
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    import lassy.secret_store as ss

    buffers: list[ctypes.Array[ctypes.c_char]] = []
    freed: list[object] = []

    class FakeFn:
        def __init__(self, impl) -> None:
            self.argtypes = None
            self.restype = None
            self._impl = impl

        def __call__(self, *args):
            return self._impl(*args)

    def protect_impl(src_ref, descr, entropy, reserved, prompt, flags, dst_ref):
        src = src_ref._obj
        dst = dst_ref._obj
        raw = ctypes.string_at(src.pbData, src.cbData)
        enc = b"ENC:" + raw
        buf = ctypes.create_string_buffer(enc, len(enc))
        buffers.append(buf)
        dst.cbData = len(enc)
        dst.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        return 1

    def unprotect_impl(src_ref, descr_out, entropy, reserved, prompt, flags, dst_ref):
        src = src_ref._obj
        dst = dst_ref._obj
        raw = ctypes.string_at(src.pbData, src.cbData)
        assert raw.startswith(b"ENC:")
        plain = raw[4:]
        buf = ctypes.create_string_buffer(plain, len(plain))
        buffers.append(buf)
        dst.cbData = len(plain)
        dst.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        return 1

    def local_free_impl(ptr):
        freed.append(ptr)
        return 0

    crypt_protect = FakeFn(protect_impl)
    crypt_unprotect = FakeFn(unprotect_impl)
    local_free = FakeFn(local_free_impl)

    fake_windll = SimpleNamespace(
        crypt32=SimpleNamespace(
            CryptProtectData=crypt_protect,
            CryptUnprotectData=crypt_unprotect,
        ),
        kernel32=SimpleNamespace(LocalFree=local_free),
    )
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    ciphertext = ss._crypt_protect(b"super-secret-token")
    assert ciphertext == b"ENC:super-secret-token"
    assert crypt_protect.argtypes == [
        ctypes.POINTER(ss.DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(ss.DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ss.DataBlob),
    ]
    assert crypt_protect.restype is wintypes.BOOL
    assert local_free.argtypes == [wintypes.HLOCAL]
    assert local_free.restype is wintypes.HLOCAL

    plaintext = ss._crypt_unprotect(ciphertext)
    assert plaintext == b"super-secret-token"
    assert crypt_unprotect.argtypes == [
        ctypes.POINTER(ss.DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(ss.DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ss.DataBlob),
    ]
    assert crypt_unprotect.restype is wintypes.BOOL
    assert len(freed) == 2


def test_install_runner_task_ps1_quotes_all_dynamic_arguments() -> None:
    import re
    from pathlib import Path

    import pytest

    ps1_path = Path(__file__).resolve().parents[2] / "scripts" / "install-runner-task.ps1"
    ps1 = ps1_path.read_text(encoding="utf-8")

    assert "function Format-ScheduledTaskArgument" in ps1
    assert "if ($Value -match '[\\r\\n\\0]')" in ps1
    assert "'(\\\\*)\"'" in ps1
    assert "'(\\\\+)$'" in ps1

    for var in ("$ControlUrl", "$RunnerId", "$resolvedWorkspaceConfig", "$resolvedDataDir"):
        assert f'(\'"\' + {var} + \'"\')' not in ps1
        assert f"(Format-ScheduledTaskArgument {var})" in ps1

    def format_scheduled_task_argument(value: str) -> str:
        if re.search(r"[\r\n\0]", value):
            raise ValueError("Scheduled task argument cannot contain control characters.")
        escaped = re.sub(r'(\\*)"', r'\1\1\"', value)
        escaped = re.sub(r"(\\+)$", r"\1\1", escaped)
        return '"' + escaped + '"'

    def parse_command_line_to_argv_w(cmdline: str) -> list[str]:
        args: list[str] = []
        i = 0
        n = len(cmdline)
        while i < n:
            while i < n and cmdline[i] in (" ", "\t"):
                i += 1
            if i >= n:
                break
            cur: list[str] = []
            in_quotes = False
            while i < n:
                ch = cmdline[i]
                if not in_quotes and ch in (" ", "\t"):
                    break
                if ch == "\\":
                    bs = 0
                    while i < n and cmdline[i] == "\\":
                        bs += 1
                        i += 1
                    if i < n and cmdline[i] == '"':
                        cur.append("\\" * (bs // 2))
                        if bs % 2 == 1:
                            cur.append('"')
                            i += 1
                        else:
                            if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                                cur.append('"')
                                i += 2
                            else:
                                in_quotes = not in_quotes
                                i += 1
                    else:
                        cur.append("\\" * bs)
                elif ch == '"':
                    if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                        cur.append('"')
                        i += 2
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    cur.append(ch)
                    i += 1
            args.append("".join(cur))
        return args

    vectors = [
        "https://control.example.com",
        'https://control.example.com/path?a="b"',
        'runner" --evil "injected',
        "C:\\Users\\runner data\\",
        'C:\\dir\\"sub\\\\"',
    ]
    for vec in vectors:
        cmdline = " ".join(["runner", "--arg", format_scheduled_task_argument(vec)])
        assert parse_command_line_to_argv_w(cmdline) == ["runner", "--arg", vec]

    for bad in ("line1\nline2", "line1\rline2", "nul\x00byte"):
        with pytest.raises(ValueError, match="control characters"):
            format_scheduled_task_argument(bad)


def test_cli_runner_once_preserves_missing_secret_message(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    from lassy.cli import app

    monkeypatch.delenv("LASSY_RUNNER_SECRET", raising=False)
    workspaces = tmp_path / "workspaces.yaml"
    workspaces.write_text("workspaces: {}\n", encoding="utf-8")
    result = CliRunner().invoke(
        app,
        [
            "runner-once",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "runner-1",
            "--workspace-config",
            str(workspaces),
            "--data-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 2
    assert "runner credential is not initialized; run runner-secret-set" in result.output


def test_secret_store_set_cleans_up_temp_on_icacls_failure(monkeypatch, tmp_path) -> None:
    import subprocess

    import pytest

    import lassy.secret_store as ss

    monkeypatch.setattr(ss.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "runner_svc")
    monkeypatch.delenv("USERDOMAIN", raising=False)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(ss, "_protect", lambda value: b"dpapi:" + value)

    def fail_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="access denied")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(OSError, match="icacls failed with exit code 5"):
        ss.RunnerSecretStore(tmp_path).set("s" * 32)
    assert not (tmp_path / "runner-secret.tmp").exists()
    assert not (tmp_path / "runner-secret.dpapi").exists()

    monkeypatch.delenv("USERNAME", raising=False)
    with pytest.raises(OSError, match="USERNAME environment variable is required"):
        ss.RunnerSecretStore(tmp_path).set("s" * 32)
    assert not (tmp_path / "runner-secret.tmp").exists()


def test_dpapi_frees_buffer_on_read_error_and_raises_on_win_failure(monkeypatch) -> None:
    import ctypes
    from types import SimpleNamespace

    import pytest

    import lassy.secret_store as ss

    freed: list[object] = []
    buf = ctypes.create_string_buffer(b"ENC:data", 8)

    class FakeFn:
        def __init__(self, impl) -> None:
            self.argtypes = None
            self.restype = None
            self._impl = impl

        def __call__(self, *args):
            return self._impl(*args)

    def ok_protect(src_ref, descr, entropy, reserved, prompt, flags, dst_ref):
        dst = dst_ref._obj
        dst.cbData = 8
        dst.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        return 1

    fake_windll = SimpleNamespace(
        crypt32=SimpleNamespace(
            CryptProtectData=FakeFn(ok_protect),
            CryptUnprotectData=FakeFn(lambda *args: 0),
        ),
        kernel32=SimpleNamespace(LocalFree=FakeFn(lambda ptr: freed.append(ptr) or 0)),
    )
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda: OSError("winapi failed"), raising=False)

    with pytest.raises(OSError, match="winapi failed"):
        ss._crypt_unprotect(b"ENC:data")

    def boom_string_at(*args):
        raise RuntimeError("copy failed")

    monkeypatch.setattr(ctypes, "string_at", boom_string_at)
    with pytest.raises(RuntimeError, match="copy failed"):
        ss._crypt_protect(b"secret")
    assert len(freed) == 1


def test_secret_store_icacls_uses_absolute_system32_path(monkeypatch, tmp_path) -> None:
    import ntpath
    import subprocess

    import lassy.secret_store as ss

    monkeypatch.setattr(ss.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "runner_svc")
    monkeypatch.setenv("USERDOMAIN", "WORKGROUP")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(ss, "_protect", lambda value: b"dpapi:" + value)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ss.RunnerSecretStore(tmp_path).set("s" * 32)

    assert len(calls) == 1
    assert calls[0][0] == ntpath.join("C:\\Windows", "System32", "icacls.exe")
    assert ntpath.isabs(calls[0][0])


def test_secret_store_icacls_refuses_path_lookup_without_system_root(monkeypatch, tmp_path) -> None:
    import subprocess

    import pytest

    import lassy.secret_store as ss

    monkeypatch.setattr(ss.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "runner_svc")
    monkeypatch.delenv("USERDOMAIN", raising=False)
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.delenv("SYSTEMROOT", raising=False)
    monkeypatch.delenv("windir", raising=False)
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.setattr(ss, "_protect", lambda value: b"dpapi:" + value)

    def must_not_run(cmd, **kwargs):
        raise AssertionError(f"icacls must not be started without an absolute path: {cmd}")

    monkeypatch.setattr(subprocess, "run", must_not_run)
    with pytest.raises(OSError, match="SystemRoot"):
        ss.RunnerSecretStore(tmp_path).set("s" * 32)
    assert not (tmp_path / "runner-secret.tmp").exists()
    assert not (tmp_path / "runner-secret.dpapi").exists()

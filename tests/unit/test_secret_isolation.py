import sys
from pathlib import Path

import httpx
import pytest

from lassy.executor import JobExecutor, child_environment
from lassy.runner import Runner, validate_control_url

SECRET = "s3cret-" + "x" * 32


def test_child_environment_drops_lassy_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LASSY_RUNNER_SECRET", SECRET)
    monkeypatch.setenv("LASSY_CONTROL_URL", "https://control.example.com")
    monkeypatch.setenv("UV_CACHE_DIR", "/tmp/uv")
    monkeypatch.setenv("UNRELATED_TOKEN", "nope")
    env = child_environment()
    assert not any(k.upper().startswith("LASSY_") for k in env)
    assert "UNRELATED_TOKEN" not in env
    assert env["UV_CACHE_DIR"] == "/tmp/uv"
    assert "PATH" in env


def test_child_process_cannot_see_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LASSY_RUNNER_SECRET", SECRET)
    executor = object.__new__(JobExecutor)
    code = "import os,sys; sys.stdout.write(repr(dict(os.environ)))"
    result = executor._run([sys.executable, "-c", code], tmp_path)
    assert result.exit_code == 0
    assert SECRET not in result.output
    assert "LASSY_RUNNER_SECRET" not in result.output


@pytest.mark.parametrize(
    "url",
    [
        "https://control.example.com",
        "http://127.0.0.1:8787",
        "http://localhost:8787",
        "http://[::1]:8787",
    ],
)
def test_accepts_safe_control_urls(url: str) -> None:
    assert validate_control_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1.evil.example",
        "http://127.0.0.1@evil.example",
        "http://localhost.evil.example",
        "http://control.example.com",
        "https://user:pw@control.example.com",
        "https:///nohost",
        "ftp://127.0.0.1",
        "http://127.0.0.1:notaport",
    ],
)
def test_rejects_unsafe_control_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_control_url(url)


def test_https_host_pin() -> None:
    validate_control_url("https://a.example.com", ["A.example.com"])
    with pytest.raises(ValueError):
        validate_control_url("https://b.example.com", ["a.example.com"])


def test_runner_constructor_uses_validation(tmp_path: Path) -> None:
    workspaces = tmp_path / "w.yaml"
    workspaces.write_text("workspaces: {}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        Runner(
            control_url="http://127.0.0.1.evil.example",
            runner_id="r",
            secret=SECRET,
            workspace_config=workspaces,
            data_dir=tmp_path / "d",
            client=httpx.Client(),
        )

from pathlib import Path

import pytest
import yaml

from lassy.config import load_config


def _write_profile(repo_root: Path, name: str, data: dict) -> None:
    profile_path = repo_root / "config" / "profiles" / f"{name}.yaml"
    profile_path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://127.0.0.1:11434",
        "ws://127.0.0.1:11434",
        "file://localhost/tmp",
        "127.0.0.1:11434",
    ],
)
def test_ollama_url_rejects_non_http_schemes(repo_root: Path, bad_url: str) -> None:
    _write_profile(
        repo_root,
        "custom-ollama-url",
        {"ollama": {"url": bad_url}},
    )
    with pytest.raises(ValueError, match="http or https scheme"):
        load_config(repo_root, "custom-ollama-url", {})


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://127.0.0.1:11434",
        "ws://127.0.0.1:11434",
        "file://localhost/tmp",
        "127.0.0.1:11434",
    ],
)
def test_gateway_url_rejects_non_http_schemes_via_env(
    repo_root: Path, bad_url: str
) -> None:
    with pytest.raises(ValueError, match="http or https scheme"):
        load_config(
            repo_root,
            "windows-client",
            {"NOUS_STACK_GATEWAY_URL": bad_url},
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://127.0.0.1:11434",
        "ws://127.0.0.1:11434",
        "file://localhost/tmp",
        "127.0.0.1:11434",
    ],
)
def test_gateway_url_rejects_non_http_schemes_via_yaml(
    repo_root: Path, bad_url: str
) -> None:
    _write_profile(
        repo_root,
        "custom-gateway-url",
        {"inference": {"mode": "gateway"}, "gateway": {"url": bad_url}},
    )
    with pytest.raises(ValueError, match="http or https scheme"):
        load_config(repo_root, "custom-gateway-url", {})


def test_uppercase_http_and_https_schemes_accepted(repo_root: Path) -> None:
    _write_profile(
        repo_root,
        "uppercase-endpoints",
        {
            "inference": {"mode": "gateway"},
            "ollama": {"url": "HTTP://127.0.0.1:11434"},
            "gateway": {"url": "HTTPS://localhost:4000/v1"},
        },
    )
    config = load_config(repo_root, "uppercase-endpoints", {})
    assert config.ollama.url == "HTTP://127.0.0.1:11434"
    assert config.gateway is not None
    assert config.gateway.url == "HTTPS://localhost:4000/v1"


@pytest.mark.parametrize(
    "gateway_url",
    [
        "https://gateway.example.com/v1",
        "https://GATEWAY.Example.Com/v1",
    ],
)
def test_yaml_mixed_case_allowed_gateway_hosts_normalized_and_accepted(
    repo_root: Path, gateway_url: str
) -> None:
    defaults_path = repo_root / "config" / "defaults.yaml"
    defaults = yaml.safe_load(defaults_path.read_text(encoding="utf-8"))
    defaults["security"]["allowed_gateway_hosts"] = ["Gateway.Example.COM", "  "]
    defaults_path.write_text(yaml.safe_dump(defaults), encoding="utf-8")

    _write_profile(
        repo_root,
        "mixed-case-gateway-host",
        {
            "inference": {"mode": "gateway"},
            "gateway": {"url": gateway_url},
        },
    )
    config = load_config(repo_root, "mixed-case-gateway-host", {})
    assert config.security.allowed_gateway_hosts == ["gateway.example.com"]
    assert config.gateway is not None
    assert config.gateway.url == gateway_url

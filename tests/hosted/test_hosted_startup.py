import sys

import pytest
from cryptography.fernet import Fernet

import pdfco.mcp as entry
import pdfco.mcp.hosted.request_log as request_log
from pdfco.mcp.hosted.settings import HostedSettings

ENV = {
    "PDFCO_MCP_BASE_URL": "https://mcp.test/",
    "PDFCO_MCP_UPSTREAM_URL": "https://oauth.test",
    "PDFCO_MCP_API_URL": "https://api.test/",
    "PDFCO_MCP_UPSTREAM_CLIENT_ID": "id",
    "PDFCO_MCP_UPSTREAM_CLIENT_SECRET": "secret",
    "PDFCO_MCP_JWT_SIGNING_KEY": "signing",
    "PDFCO_MCP_DYNAMODB_TABLE": "mcp-state",
    "PDFCO_MCP_STORAGE_ENCRYPTION_KEY": Fernet.generate_key().decode(),
}
STORE_VARS = ("PDFCO_MCP_DYNAMODB_TABLE", "PDFCO_MCP_STORAGE_ENCRYPTION_KEY")


def test_settings_read_from_environment():
    settings = HostedSettings.from_env(ENV)
    assert settings.base_url == "https://mcp.test"
    assert settings.api_url == "https://api.test"
    assert "secret" not in repr(settings) and "signing" not in repr(settings)
    assert settings.dynamodb_table == "mcp-state"
    assert ENV["PDFCO_MCP_STORAGE_ENCRYPTION_KEY"] not in repr(settings)


def test_memory_store_needs_no_table_or_key():
    env = {k: v for k, v in ENV.items() if k not in STORE_VARS}
    settings = HostedSettings.from_env({**env, "PDFCO_MCP_STORE": "memory"})
    assert settings.dynamodb_table is None
    assert settings.storage_encryption_key is None


def test_malformed_encryption_key_refuses_startup():
    env = {**ENV, "PDFCO_MCP_STORAGE_ENCRYPTION_KEY": "not-a-fernet-key"}
    with pytest.raises(RuntimeError, match="Fernet") as error:
        HostedSettings.from_env(env)
    assert "not-a-fernet-key" not in str(error.value)


@pytest.mark.parametrize("name", sorted(ENV))
def test_missing_setting_fails_startup(name):
    env = {k: v for k, v in ENV.items() if k != name}
    with pytest.raises(RuntimeError, match=name):
        HostedSettings.from_env(env)


def test_server_wide_api_key_refuses_startup():
    with pytest.raises(RuntimeError, match="X_API_KEY"):
        HostedSettings.from_env({**ENV, "X_API_KEY": "k"})


def test_hosted_command_serves_on_the_given_port(monkeypatch):
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    # Keep the process-wide logging configuration out of the other tests.
    monkeypatch.setattr(request_log, "configure_logging", lambda: None)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("X_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["pdfco-mcp", "hosted", "9000"])
    entry.main()
    assert calls[0]["port"] == 9000

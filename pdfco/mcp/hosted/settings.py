import os
from dataclasses import dataclass
from typing import Mapping

from cryptography.fernet import Fernet

_REQUIRED = {
    "base_url": "PDFCO_MCP_BASE_URL",
    "upstream_url": "PDFCO_MCP_UPSTREAM_URL",
    "api_url": "PDFCO_MCP_API_URL",
    "upstream_client_id": "PDFCO_MCP_UPSTREAM_CLIENT_ID",
    "upstream_client_secret": "PDFCO_MCP_UPSTREAM_CLIENT_SECRET",
    "jwt_signing_key": "PDFCO_MCP_JWT_SIGNING_KEY",
}
# Required unless PDFCO_MCP_STORE=memory.
_STORE_REQUIRED = {
    "dynamodb_table": "PDFCO_MCP_DYNAMODB_TABLE",
    "storage_encryption_key": "PDFCO_MCP_STORAGE_ENCRYPTION_KEY",
}
MEMORY_STORE = "memory"


@dataclass(frozen=True)
class HostedSettings:
    base_url: str
    upstream_url: str
    # The PDF.co API the tools call. Required so that a Stage server never
    # falls back to api.pdf.co; services/client.py reads the same variable.
    api_url: str
    upstream_client_id: str
    upstream_client_secret: str
    jwt_signing_key: str
    # None means the in-memory store, for local development only.
    dynamodb_table: str | None = None
    storage_encryption_key: str | None = None
    # PDFCO_MCP_ALLOWED_USERS as given; parsed by activation.Activation.
    allowed_users: str | None = None
    # The token OpenAI's plugin portal asks to find at
    # /.well-known/openai-apps-challenge when it verifies the domain. Not a
    # secret: it is served to anyone who asks.
    openai_apps_challenge: str | None = None
    # PDFCO_MCP_RESULT_LINK_BUCKETS, comma-separated; None means links.DEFAULT_BUCKETS.
    result_link_buckets: tuple[str, ...] | None = None

    def __repr__(self) -> str:
        # Keep the secrets out of tracebacks and logs.
        return (
            f"HostedSettings(base_url={self.base_url!r}, "
            f"upstream_url={self.upstream_url!r}, "
            f"api_url={self.api_url!r}, "
            f"dynamodb_table={self.dynamodb_table!r})"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HostedSettings":
        env = os.environ if env is None else env
        if env.get("X_API_KEY"):
            raise RuntimeError(
                "X_API_KEY is set. Hosted mode resolves each user's key through "
                "OAuth and must not run with a server-wide key."
            )
        required = dict(_REQUIRED)
        if env.get("PDFCO_MCP_STORE") != MEMORY_STORE:
            required.update(_STORE_REQUIRED)
        missing = [name for name in required.values() if not env.get(name)]
        if missing:
            raise RuntimeError(
                "Hosted mode needs these environment variables: " + ", ".join(missing)
            )
        values = {field: env[name] for field, name in required.items()}
        values["base_url"] = values["base_url"].rstrip("/")
        values["upstream_url"] = values["upstream_url"].rstrip("/")
        values["api_url"] = values["api_url"].rstrip("/")
        key = values.get("storage_encryption_key")
        if key is not None:
            try:
                Fernet(key)
            except ValueError:
                raise RuntimeError(
                    "PDFCO_MCP_STORAGE_ENCRYPTION_KEY is not a Fernet key "
                    "(32 url-safe base64-encoded bytes)."
                ) from None
        values["allowed_users"] = env.get("PDFCO_MCP_ALLOWED_USERS")
        values["openai_apps_challenge"] = (
            env.get("PDFCO_MCP_OPENAI_APPS_CHALLENGE", "").strip() or None
        )
        buckets = env.get("PDFCO_MCP_RESULT_LINK_BUCKETS", "")
        names = tuple(name.strip() for name in buckets.split(",") if name.strip())
        values["result_link_buckets"] = names or None
        return cls(**values)

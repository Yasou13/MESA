"""Validated, fail-closed configuration for the MESA MCP process."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
MCPProfile = Literal["lite", "read", "write", "admin"]
MCP_PROFILES = ("lite", "read", "write", "admin")
LITE_TOOLS = frozenset(
    {"mesa_recall", "mesa_read_passages", "mesa_read_text", "mesa_list_documents"}
)
WRITE_TOOLS = frozenset({"mesa_remember", "mesa_improve"})
ADMIN_TOOLS = frozenset(
    {"mesa_forget", "mesa_rollback", "mesa_replay", "mesa_create_dataset"}
)
CONFIRM_TOOLS = frozenset({"mesa_forget", "mesa_rollback"})
REMOVED_MCP_ENV_VARS: tuple[str, ...] = (
    "MESA_TRANSPORT",
    "MESA_GATEWAY_URL",
    "MESA_HEARTBEAT_INTERVAL",
    "MESA_MIN_SCORE",
    "MESA_NAMESPACE",
    "MESA_PROJECT_ID",
    "MESA_SEARCH_MAX_LIMIT",
)


def warn_removed_mcp_env_vars() -> None:
    """Log one warning per removed MCP env var present and ignore it (D71)."""
    for var in REMOVED_MCP_ENV_VARS:
        if var in os.environ:
            logger.warning(
                "Environment variable '%s' has been removed and is ignored.",
                var,
            )


def tool_in_profile(name: str, profile: MCPProfile) -> bool:
    if profile == "lite":
        return name in LITE_TOOLS
    if name in ADMIN_TOOLS:
        return profile == "admin"
    return name not in WRITE_TOOLS or profile != "read"


def local_mesa_home() -> Path:
    return Path(os.environ.get("MESA_HOME", Path.home() / ".mesa")).expanduser()


def profile_credentials_path(home: Path, profile: MCPProfile) -> Path:
    return home / f"mcp-{profile}.json"


class MCPSettings(BaseSettings):
    """Settings controlled by the local MCP host, never by a tool caller."""

    # Runtime code and tests construct settings with Python field names while
    # process configuration uses the MESA_* aliases.  Accept both so explicit
    # dependency injection cannot be silently replaced by defaults.
    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    base_url: str = Field(default="http://localhost:8000", alias="MESA_BASE_URL")
    api_key: str | None = Field(default=None, alias="MESA_API_KEY", repr=False)
    profile: MCPProfile = Field(default="read", alias="MESA_MCP_PROFILE")
    output_mode: Literal["full", "compact"] = Field(
        default="full", alias="MESA_MCP_OUTPUT_MODE"
    )
    confirm_destructive: bool = Field(
        default=True, alias="MESA_MCP_CONFIRM_DESTRUCTIVE"
    )
    read_timeout_seconds: float = Field(
        default=10.0, gt=0, le=120, alias="MESA_MCP_READ_TIMEOUT_SECONDS"
    )
    llm_timeout_seconds: float = Field(
        default=120.0, gt=0, le=600, alias="MESA_MCP_LLM_TIMEOUT_SECONDS"
    )
    actor_id: str = Field(default="system", alias="MESA_ACTOR_ID")
    log_level: str = Field(default="INFO", alias="MESA_LOG_LEVEL")

    # V4 Configuration
    default_tenant_id: str = Field(default="default", alias="MESA_TENANT_ID")
    default_workspace_id: str = Field(default="default", alias="MESA_WORKSPACE_ID")
    default_dataset_id: str = Field(default="default", alias="MESA_DATASET_ID")

    # Transport / Gateway Settings
    gateway_control_db: Path = Field(
        default=Path("./storage/mesa.db"), alias="MESA_GATEWAY_CONTROL_DB"
    )
    gateway_encryption_key: str | None = Field(
        default=None, alias="MESA_GATEWAY_ENCRYPTION_KEY", repr=False
    )
    gateway_allowed_hosts: list[str] = Field(
        default_factory=lambda: [
            host for base in ("localhost", "127.0.0.1", "[::1]")
            for host in (base, f"{base}:*")
        ],
        alias="MESA_GATEWAY_ALLOWED_HOSTS",
    )
    gateway_allowed_origins: list[str] = Field(
        default_factory=list, alias="MESA_GATEWAY_ALLOWED_ORIGINS"
    )

    workspace_root: Path = Field(
        default_factory=Path.cwd, alias="MESA_WORKSPACE_ROOT"
    )
    search_default_limit: int = Field(
        default=8, ge=1, le=20, alias="MESA_SEARCH_DEFAULT_LIMIT"
    )
    context_default_token_budget: int = Field(
        default=2500, ge=1, le=8000, alias="MESA_CONTEXT_DEFAULT_TOKEN_BUDGET"
    )
    context_max_token_budget: int = Field(
        default=8000, ge=1, le=8000, alias="MESA_CONTEXT_MAX_TOKEN_BUDGET"
    )

    @field_validator("actor_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        value = value.strip()
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError(
                "must be 1-96 characters of letters, digits, '.', '_' or '-'"
            )
        return value

    @field_validator("workspace_root")
    @classmethod
    def validate_workspace_root(cls, value: Path) -> Path:
        root = value.expanduser().resolve(strict=False)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("must be an existing absolute directory")
        return root

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("must use http:// or https://")
        return value

    @model_validator(mode="after")
    def load_local_profile_credentials(self) -> "MCPSettings":
        if self.api_key is not None:
            return self
        try:
            credentials = json.loads(
                profile_credentials_path(local_mesa_home(), self.profile).read_text(
                    encoding="utf-8"
                )
            )
            local_url = credentials["base_url"]
            api_key = credentials["api_key"]
            url = urlsplit(local_url)
        except (OSError, ValueError, TypeError, KeyError):
            return self
        if (
            not isinstance(api_key, str)
            or not api_key
            or url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username is not None
            or ("base_url" in self.model_fields_set and self.base_url != local_url)
        ):
            return self
        self.api_key = api_key
        for field, key in (
            ("base_url", "base_url"),
            ("default_tenant_id", "tenant_id"),
            ("default_workspace_id", "workspace_id"),
            ("default_dataset_id", "dataset_id"),
            ("actor_id", "agent_id"),
        ):
            value = credentials.get(key)
            if isinstance(value, str) and field not in self.model_fields_set:
                setattr(self, field, value)
        return self

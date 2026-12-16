"""Settings read from environment variables and an optional `.env` file.

Every field is bound to one environment variable through `validation_alias`. To add a
setting, add a field with an alias; `Settings.load()` maps its validation errors to the
variable name automatically.
"""

from __future__ import annotations

import re
from enum import StrEnum
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

__all__ = [
    "AccessMode",
    "ConfigError",
    "LogLevel",
    "ScopeEntry",
    "Settings",
    "Toolset",
    "Transport",
    "parse_scope",
]


class ConfigError(Exception):
    """Invalid or missing configuration. The message never contains a setting's value."""


class Toolset(StrEnum):
    """Groups of tools that can be switched on with `BOOKSTACK_MCP_TOOLSETS`."""

    CORE = "core"
    STRUCTURE = "structure"
    COLLAB = "collab"
    FILES = "files"
    ADMIN = "admin"


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

AccessMode = Literal["read", "write", "delete"]
"""What a `BOOKSTACK_MCP_SCOPE` entry allows: reading only; reading and writing; or reading,
writing and deleting (sending items to BookStack's recycle bin). Each includes the ones before."""


class ScopeEntry(BaseModel, frozen=True):
    """One `BOOKSTACK_MCP_SCOPE` entry, such as `shelf:3=read`."""

    kind: Literal["shelf", "book"]
    id: int
    mode: AccessMode

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}={self.mode}"


_SCOPE_ENTRY = re.compile(r"(?P<kind>[a-z]+)\s*:\s*(?P<id>[0-9]+)\s*=\s*(?P<mode>[a-z]+)")
_SCOPE_FORM = "shelf:<id>=read|write|delete or book:<id>=read|write|delete"
_MAX_ID_DIGITS = 18


def parse_scope(value: str) -> tuple[ScopeEntry, ...]:
    """Parse `BOOKSTACK_MCP_SCOPE`, such as `shelf:3=read,book:12=write,book:14=delete`.

    Kinds and modes are case-insensitive and spaces around the separators are ignored.
    Raises `ValueError` naming every broken entry by its position, never by its value.
    """
    parts = [part.strip() for part in value.split(",")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError(
            f"must list at least one entry of the form {_SCOPE_FORM}; for no limit (everything "
            "the API token's user can reach), unset the variable instead of leaving it empty"
        )
    problems: list[str] = []
    entries: list[ScopeEntry] = []
    seen: dict[tuple[str, int], int] = {}
    for number, part in enumerate(parts, 1):
        match = _SCOPE_ENTRY.fullmatch(part.lower())
        if match is None:
            problems.append(f"entry {number} is not of the form {_SCOPE_FORM}")
            continue
        kind, digits, mode = match["kind"], match["id"].lstrip("0"), match["mode"]
        if kind not in ("shelf", "book"):
            problems.append(f"entry {number} must start with shelf or book")
            continue
        if not digits or len(digits) > _MAX_ID_DIGITS:
            problems.append(f"entry {number} needs an id that is a whole number from 1 up")
            continue
        if mode not in ("read", "write", "delete"):
            problems.append(f"entry {number} must end in =read, =write or =delete")
            continue
        key = (kind, int(digits))
        if key in seen:
            problems.append(
                f"entries {seen[key]} and {number} name the same {kind}; list each one once"
            )
            continue
        seen[key] = number
        entries.append(ScopeEntry.model_validate({"kind": kind, "id": key[1], "mode": mode}))
    if problems:
        raise ValueError("; ".join(problems))
    return tuple(entries)


_SCOPE_VAR = "BOOKSTACK_MCP_SCOPE"


class _BlankScope(PydanticBaseSettingsSource):
    """Hands on a blank `BOOKSTACK_MCP_SCOPE`, so that its validator refuses it.

    `env_ignore_empty` drops empty values, and without a scope the server reaches everything:
    `BOOKSTACK_MCP_SCOPE=${VAR}` in a Compose file with `VAR` unset would lift every limit.
    The environment is looked at first, then the `.env` file, as `Settings` reads them.
    """

    def __init__(self, settings_cls: type[BaseSettings], dotenv: PydanticBaseSettingsSource):
        super().__init__(settings_cls)
        self._sources: list[EnvSettingsSource] = [
            EnvSettingsSource(settings_cls, env_ignore_empty=False)
        ]
        if isinstance(dotenv, DotEnvSettingsSource):
            self._sources.append(
                DotEnvSettingsSource(
                    settings_cls,
                    env_file=dotenv.env_file,
                    env_file_encoding=dotenv.env_file_encoding,
                    env_ignore_empty=False,
                )
            )

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        for source in self._sources:
            value = source.env_vars.get(_SCOPE_VAR if source.case_sensitive else _SCOPE_VAR.lower())
            if value is not None:
                return {_SCOPE_VAR: value} if not value.strip() else {}
        return {}


Transport = Literal["stdio", "http"]
"""How the server speaks MCP (`BOOKSTACK_MCP_TRANSPORT`): over stdio, or over streamable HTTP."""

_SCOPE_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")
"""An OAuth scope name (RFC 6749, section 3.3)."""
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PLAIN_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
"""A host name of letters, digits, dashes and dots (an IDN in its `xn--` form), or an IPv4
address."""
_WILDCARD_HOST = re.compile(rf"\*(?:\.{_LABEL}){{2,}}")
"""`*.` and at least two labels, such as `*.internal.example`: any subdomain of one domain."""


def _is_ip(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _is_loopback(host: str) -> bool:
    """`localhost`, 127.0.0.0/8 or ::1: a host no request to leaves the machine for."""
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _allowed_host(name: str) -> bool:
    if name.startswith("[") and name.endswith("]"):
        return ":" in name and _is_ip(name[1:-1])
    return bool(_PLAIN_HOST.fullmatch(name) or _WILDCARD_HOST.fullmatch(name))


# Secrets that also accept a `<NAME>_FILE` variable holding a path (Docker secrets).
_SECRET_VARS = ("BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET")


class Settings(BaseSettings):
    """Process-wide settings. Build with `Settings.load()`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        validate_by_name=True,
    )

    url: str = Field(validation_alias="BOOKSTACK_URL")
    """Base URL of the BookStack instance, without a trailing `/` or `/api`."""

    token_id: SecretStr = Field(validation_alias="BOOKSTACK_TOKEN_ID")
    token_secret: SecretStr = Field(validation_alias="BOOKSTACK_TOKEN_SECRET")
    token_id_file: Path | None = Field(default=None, validation_alias="BOOKSTACK_TOKEN_ID_FILE")
    token_secret_file: Path | None = Field(
        default=None, validation_alias="BOOKSTACK_TOKEN_SECRET_FILE"
    )

    toolsets: Annotated[frozenset[Toolset], NoDecode] = Field(
        default=frozenset({Toolset.CORE}), validation_alias="BOOKSTACK_MCP_TOOLSETS"
    )
    read_only: bool = Field(default=False, validation_alias="BOOKSTACK_MCP_READ_ONLY")
    allow_delete: bool = Field(default=False, validation_alias="BOOKSTACK_MCP_ALLOW_DELETE")
    """Without `scope`, whether deletes are on; with one, `delete` entries decide instead."""
    requests_per_minute: int = Field(
        default=150, ge=1, le=10000, validation_alias="BOOKSTACK_MCP_REQUESTS_PER_MINUTE"
    )
    timeout_seconds: float = Field(
        default=30, ge=1, le=600, validation_alias="BOOKSTACK_MCP_TIMEOUT_SECONDS"
    )
    max_read_chars: int = Field(
        default=20000, ge=1000, le=200000, validation_alias="BOOKSTACK_MCP_MAX_READ_CHARS"
    )
    max_upload_bytes: int = Field(
        default=10_000_000,
        ge=1,
        le=1_000_000_000,
        validation_alias="BOOKSTACK_MCP_MAX_UPLOAD_BYTES",
    )
    max_binary_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1,
        le=100 * 1024 * 1024,
        validation_alias="BOOKSTACK_MCP_MAX_BINARY_BYTES",
    )
    """The largest PDF `export` returns, in bytes."""
    url_fetch: bool = Field(default=True, validation_alias="BOOKSTACK_MCP_URL_FETCH")
    """Whether the server may fetch images from public URLs (`fetch.guarded`)."""
    verify_tls: bool = Field(default=True, validation_alias="BOOKSTACK_MCP_VERIFY_TLS")
    ca_bundle: Path | None = Field(default=None, validation_alias="BOOKSTACK_MCP_CA_BUNDLE")
    log_level: LogLevel = Field(default="INFO", validation_alias="BOOKSTACK_MCP_LOG_LEVEL")
    scope: Annotated[tuple[ScopeEntry, ...] | None, NoDecode] = Field(
        default=None, validation_alias=_SCOPE_VAR
    )
    """The shelves and books the server may reach, or `None` for no limit."""

    transport: Transport = Field(default="stdio", validation_alias="BOOKSTACK_MCP_TRANSPORT")
    host: str = Field(default="127.0.0.1", min_length=1, validation_alias="BOOKSTACK_MCP_HOST")
    """The address the HTTP transport listens on."""
    port: int = Field(default=8000, ge=1, le=65535, validation_alias="BOOKSTACK_MCP_PORT")
    public_url: str | None = Field(default=None, validation_alias="BOOKSTACK_MCP_PUBLIC_URL")
    """The HTTP transport's public base URL, such as `https://mcp.example.com`."""
    oauth_issuer: str | None = Field(default=None, validation_alias="BOOKSTACK_MCP_OAUTH_ISSUER")
    """The Keycloak realm URL whose access tokens the HTTP transport accepts."""
    oauth_audience: str | None = Field(
        default=None, min_length=1, validation_alias="BOOKSTACK_MCP_OAUTH_AUDIENCE"
    )
    """The audience a token must carry; `None` for the public URL."""
    oauth_required_scopes: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), validation_alias="BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES"
    )
    allowed_hosts: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), validation_alias="BOOKSTACK_MCP_ALLOWED_HOSTS"
    )
    """Host names besides the public URL's that requests may name in their `Host` header."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """The default sources, with a blank `BOOKSTACK_MCP_SCOPE` kept (see `_BlankScope`)."""
        blank_scope = _BlankScope(settings_cls, dotenv_settings)
        return init_settings, blank_scope, env_settings, dotenv_settings, file_secret_settings

    @classmethod
    def load(cls, env_file: str | Path | None = ".env") -> Self:
        """Read the settings, or raise `ConfigError` naming each broken variable and rule.

        `env_file` is read when it exists; pass `None` to read the environment only.
        """
        try:
            return cls(_env_file=env_file)
        except ValidationError as exc:
            raise ConfigError(_describe(cls, exc)) from None

    @property
    def notices(self) -> tuple[str, ...]:
        """Messages worth logging once logging is set up (the URL had a trailing `/api`)."""
        return self._notices

    @property
    def api_url(self) -> str:
        """Base URL of the REST API."""
        return f"{self.url}/api"

    # -- validation ----------------------------------------------------------------

    _notices: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _read_secret_files(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for var in _SECRET_VARS:
            file_var = f"{var}_FILE"
            field = var.removeprefix("BOOKSTACK_").lower()
            value_key = _find_key(data, var, field)
            file_key = _find_key(data, file_var, f"{field}_file")
            if file_key is None or data[file_key] in (None, ""):
                continue
            if value_key is not None and data[value_key] not in (None, ""):
                raise ValueError(f"{var} and {file_var} are both set; set only one")
            try:
                content = Path(data[file_key]).read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError, TypeError, ValueError):
                raise ValueError(f"{file_var} must name a readable UTF-8 text file") from None
            data[var] = content
        return data

    @field_validator("url", "public_url", "oauth_issuer")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        try:
            parts = urlsplit(value)
            _ = parts.port  # raises on a malformed port
        except ValueError:
            raise ValueError("must be a valid URL") from None
        if parts.scheme not in ("http", "https"):
            raise ValueError("must start with http:// or https://")
        if not parts.hostname:
            raise ValueError("must include a host name")
        if parts.username is not None or parts.password is not None:
            raise ValueError("must not contain a user name or password")
        if parts.query or "?" in value:
            raise ValueError("must not contain a query string")
        if parts.fragment or "#" in value:
            raise ValueError("must not contain a fragment")
        return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")

    @field_validator("token_id", "token_secret")
    @classmethod
    def _check_secret(cls, value: SecretStr) -> SecretStr:
        stripped = value.get_secret_value().strip()
        if not stripped:
            raise ValueError("must not be empty")
        return SecretStr(stripped)

    @field_validator("toolsets", mode="before")
    @classmethod
    def _split_toolsets(cls, value: Any) -> Any:
        if isinstance(value, str):
            names = [name.strip().lower() for name in value.split(",")]
            value = [name for name in names if name]
        if isinstance(value, list | tuple | set | frozenset):
            if not value:
                raise ValueError("must name at least one toolset")
            known = {t.value for t in Toolset}
            for name in value:
                if str(name) not in known:
                    allowed = ", ".join(t.value for t in Toolset)
                    raise ValueError(f"only these toolsets exist: {allowed}")
        return value

    @field_validator("scope", mode="before")
    @classmethod
    def _parse_scope(cls, value: Any) -> Any:
        return parse_scope(value) if isinstance(value, str) else value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("ca_bundle")
    @classmethod
    def _check_ca_bundle(cls, value: Path | None) -> Path | None:
        if value is not None and not (value.is_file() or value.is_dir()):
            raise ValueError(
                "must be the path of an existing PEM file, or of a directory of certificates"
            )
        return value

    @field_validator("public_url", "oauth_issuer")
    @classmethod
    def _check_tls(cls, value: str | None) -> str | None:
        # Over plain http, whoever is on the path could answer the JWKS request with a key of
        # their own and sign tokens for any user; on loopback no one else is on the path.
        if value is None:
            return None
        if value.startswith("http://") and not _is_loopback(urlsplit(value).hostname or ""):
            raise ValueError(
                "must start with https:// (http:// only for localhost, 127.0.0.0/8 or ::1)"
            )
        return value

    @field_validator("public_url")
    @classmethod
    def _check_public_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.path:
            raise ValueError(
                "must be the server's base URL without a path, such as https://mcp.example.com"
            )
        host = parts.hostname or ""
        if not (_PLAIN_HOST.fullmatch(host) or _is_ip(host)):
            raise ValueError(
                "must name a plain host: letters, digits, dashes and dots (an IDN in its xn-- "
                "form), or an IP address"
            )
        return value

    @field_validator("transport", mode="before")
    @classmethod
    def _lower_transport(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("host", "oauth_audience")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty")
        return None if value is None else value.strip()

    @field_validator("oauth_required_scopes", mode="before")
    @classmethod
    def _split_scopes(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = tuple(dict.fromkeys(name for name in value.replace(",", " ").split()))
            for name in value:
                if not _SCOPE_TOKEN.fullmatch(name):
                    raise ValueError("must be OAuth scope names, separated by commas")
        return value

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, value: Any) -> Any:
        if isinstance(value, str):
            names = [name.strip().lower() for name in value.split(",")]
            value = tuple(dict.fromkeys(name for name in names if name))
            for name in value:
                if not _allowed_host(name):
                    raise ValueError(
                        "must be host names without scheme, port or path, separated by commas; "
                        "a * only as a whole first label before two more, as in "
                        "*.internal.example"
                    )
        return value

    @model_validator(mode="after")
    def _check_http_transport(self) -> Self:
        if self.transport == "http":
            missing = [
                var
                for var, value in (
                    ("BOOKSTACK_MCP_OAUTH_ISSUER", self.oauth_issuer),
                    ("BOOKSTACK_MCP_PUBLIC_URL", self.public_url),
                )
                if value is None
            ]
            if missing:
                raise ValueError(
                    f"BOOKSTACK_MCP_TRANSPORT=http needs {' and '.join(missing)}: the HTTP "
                    "transport only serves clients with an access token from the identity "
                    "provider"
                )
        return self

    @model_validator(mode="after")
    def _strip_api_suffix(self) -> Self:
        if self.url.endswith("/api"):
            self.url = self.url.removesuffix("/api").rstrip("/")
            self._notices = ("BOOKSTACK_URL ends in /api; using the instance base URL instead",)
        return self


def _find_key(data: dict[str, Any], alias: str, field: str) -> str | None:
    """Find the input key for a variable; sources may lower-case it."""
    for key in data:
        if key.lower() in (alias.lower(), field):
            return key
    return None


def _describe(cls: type[Settings], exc: ValidationError) -> str:
    """Turn a validation error into `VAR: rule` lines without any input values."""
    names: dict[str, str] = {}
    for field_name, info in cls.model_fields.items():
        alias = info.validation_alias
        if isinstance(alias, str):
            names[field_name] = alias
            names[alias.lower()] = alias
    lines = []
    for error in exc.errors(include_input=False, include_url=False, include_context=False):
        msg = error["msg"].removeprefix("Value error, ")
        if error["type"] == "missing":
            msg = "is required"
        loc = error["loc"]
        if loc:
            var = names.get(str(loc[0]), names.get(str(loc[0]).lower(), str(loc[0])))
            lines.append(f"{var}: {msg}")
        else:
            lines.append(msg)
    return "invalid configuration: " + "; ".join(lines)

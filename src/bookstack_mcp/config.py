"""Settings read from environment variables, and from an env file only when one is named.

Every field is bound to one environment variable through `validation_alias`. To add a
setting, add a field with an alias; `Settings.load()` maps its validation errors to the
variable name automatically. Only those `BOOKSTACK_…` names, in any letter case, set a setting
from the environment or an env file; a field's own name (`PORT`, `SCOPE`, `read_only`) does
not, though constructor arguments may use it.

`Settings.load()` reads a file in `.env` format only when `BOOKSTACK_MCP_ENV_FILE` names it,
never `.env` in the working directory on its own: an MCP client may start the server inside a
project whose `.env` would otherwise turn off TLS checks, allow deletes or widen the scope.
Without the variable, a `.env` there that sets a setting the environment leaves unset stops
startup instead (only its names are looked at): the server read such a file on its own before,
and dropping a grant or read-only mode kept in it without a word would widen what the server
may do. `BOOKSTACK_MCP_ENV_FILE` naming the null device (`os.devnull`) reads no file and skips
that check.
"""

from __future__ import annotations

import io
import os
import re
import stat
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from enum import StrEnum
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal, Self, cast
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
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
    "ENV_FILE_VAR",
    "LADDER",
    "AccessMode",
    "ConfigError",
    "GrantEntry",
    "GrantKind",
    "GrantVariable",
    "LogLevel",
    "Right",
    "Rights",
    "Settings",
    "Toolset",
    "Transport",
    "format_rights",
    "parse_grant",
    "parse_scope",
    "unreadable_dotenv_note",
]


class ConfigError(Exception):
    """Invalid or missing configuration. The message never contains a setting's value, only
    the path of an env file."""


class Toolset(StrEnum):
    """Groups of tools that can be switched on with `BOOKSTACK_MCP_TOOLSETS`."""

    CORE = "core"
    STRUCTURE = "structure"
    COLLAB = "collab"
    FILES = "files"
    ADMIN = "admin"


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

AccessMode = Literal["read", "write", "delete"]
"""A `BOOKSTACK_MCP_SCOPE` mode: reading only; reading and writing; or reading, writing and
deleting (sending items to BookStack's recycle bin). Each is a shorthand for rights (`LADDER`)."""

Right = Literal["r", "c", "u", "d"]
"""Read, create (inside the item), update (the item), delete (the item)."""

Rights = frozenset[Right]

RIGHT_ORDER: tuple[Right, ...] = ("r", "c", "u", "d")

LADDER: Mapping[AccessMode, Rights] = {
    "read": frozenset({"r"}),
    "write": frozenset({"r", "c", "u"}),
    "delete": frozenset({"r", "c", "u", "d"}),
}
"""What each `BOOKSTACK_MCP_SCOPE` mode grants."""

GrantKind = Literal["shelf", "book", "chapter", "page"]

GrantVariable = Literal["BOOKSTACK_MCP_GRANT", "BOOKSTACK_MCP_SCOPE"]
"""The settings a grant may come from."""


def format_rights(rights: Rights) -> str:
    """`rights` as letters in the order r, c, u, d; empty for none."""
    return "".join(right for right in RIGHT_ORDER if right in rights)


class GrantEntry(BaseModel, frozen=True):
    """One grant entry, such as `book:12=rcu` or `page:42=` (hidden)."""

    kind: GrantKind
    id: int
    rights: Rights

    @field_validator("rights", mode="after")
    @classmethod
    def _imply_read(cls, rights: Rights) -> Rights:
        return rights | {"r"} if rights else rights

    @model_validator(mode="after")
    def _no_create_in_a_page(self) -> GrantEntry:
        if self.kind == "page" and "c" in self.rights:
            raise ValueError("c is not allowed on a page: nothing is created inside a page")
        return self

    def read_only(self) -> GrantEntry:
        """This entry with only its read right left (`BOOKSTACK_MCP_READ_ONLY`)."""
        return self.model_copy(update={"rights": self.rights & {"r"}})

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}={format_rights(self.rights)}"


_SCOPE_ENTRY = re.compile(r"(?P<kind>[a-z]+)\s*:\s*(?P<id>[0-9]+)\s*=\s*(?P<mode>[a-z]+)")
_SCOPE_FORM = "shelf:<id>=read|write|delete or book:<id>=read|write|delete"
_MAX_ID_DIGITS = 18


def parse_scope(value: str) -> tuple[GrantEntry, ...]:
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
    entries: list[GrantEntry] = []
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
        entries.append(
            GrantEntry(kind=cast(GrantKind, kind), id=key[1], rights=LADDER[cast(AccessMode, mode)])
        )
    if problems:
        raise ValueError("; ".join(problems))
    return tuple(entries)


_GRANT_ENTRY = re.compile(r"(?P<kind>[a-z]+)\s*:\s*(?P<id>[0-9]+)\s*=\s*(?P<rights>[a-z]*)")
_GRANT_FORM = "<shelf|book|chapter|page>:<id>=<rights>, rights from r, c, u, d (empty hides it)"


def parse_grant(value: str) -> tuple[GrantEntry, ...]:
    """Parse `BOOKSTACK_MCP_GRANT`, such as `shelf:3=rcud,book:12=r,page:42=`.

    Kinds and rights are case-insensitive and spaces around the separators are ignored.
    Raises `ValueError` naming every broken entry by its position, never by its value.
    """
    parts = [part.strip() for part in value.split(",")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError(
            f"must list at least one entry of the form {_GRANT_FORM}; for no limit (everything "
            "the API token's user can reach), unset the variable instead of leaving it empty"
        )
    problems: list[str] = []
    entries: list[GrantEntry] = []
    seen: dict[tuple[str, int], int] = {}
    for number, part in enumerate(parts, 1):
        match = _GRANT_ENTRY.fullmatch(part.lower())
        if match is None:
            problems.append(f"entry {number} is not of the form {_GRANT_FORM}")
            continue
        kind, digits, letters = match["kind"], match["id"].lstrip("0"), match["rights"]
        if kind not in ("shelf", "book", "chapter", "page"):
            problems.append(f"entry {number} must start with shelf, book, chapter or page")
            continue
        if not digits or len(digits) > _MAX_ID_DIGITS:
            problems.append(f"entry {number} needs an id that is a whole number from 1 up")
            continue
        if set(letters) - set(RIGHT_ORDER):
            problems.append(f"entry {number} may only use the letters r, c, u and d")
            continue
        if len(set(letters)) != len(letters):
            problems.append(f"entry {number} names a right twice")
            continue
        if kind == "page" and "c" in letters:
            problems.append(
                f"entry {number}: c is not allowed on a page, as nothing is created inside one"
            )
            continue
        key = (kind, int(digits))
        if key in seen:
            problems.append(
                f"entries {seen[key]} and {number} name the same {kind}; list each one once"
            )
            continue
        seen[key] = number
        entries.append(
            GrantEntry(
                kind=cast(GrantKind, kind), id=key[1], rights=cast(Rights, frozenset(letters))
            )
        )
    if problems:
        raise ValueError("; ".join(problems))
    return tuple(entries)


_SCOPE_VAR: GrantVariable = "BOOKSTACK_MCP_SCOPE"
_GRANT_VAR: GrantVariable = "BOOKSTACK_MCP_GRANT"
_BLANK_REFUSED = (_SCOPE_VAR, _GRANT_VAR)
"""The settings whose blank value is refused rather than read as unset (see `_BlankScope`)."""

ENV_FILE_VAR = "BOOKSTACK_MCP_ENV_FILE"
"""Names the env file `Settings.load()` reads, or the null device (`os.devnull`) for none. Taken
from the environment only, in any letter case like every setting; never from a file."""

_ENV_FILE_CONTENT: ContextVar[str | None] = ContextVar("_ENV_FILE_CONTENT", default=None)
"""The content of the env file `Settings.load()` read, while it builds the settings from it."""


def _variables(settings_cls: type[BaseSettings]) -> dict[str, str]:
    """The variable of each setting (its `validation_alias`), keyed by its name in lower case."""
    return {
        info.validation_alias.lower(): info.validation_alias
        for info in settings_cls.model_fields.values()
        if isinstance(info.validation_alias, str)
    }


def _documented(
    settings_cls: type[BaseSettings], values: Mapping[str, str | None]
) -> dict[str, str | None]:
    """The `values` named by a setting's variable, in any letter case; the rest are dropped.

    `validate_by_name` lets constructor arguments use field names (`Settings(url=...)`), and
    pydantic-settings then also takes a field's bare name, in any letter case, from the
    environment and env files: a hosting platform's `PORT`, another tool's `URL` or `SCOPE`, or
    `read_only=true` in a project's `.env` would set this server's settings."""
    variables = _variables(settings_cls)
    return {name: value for name, value in values.items() if name.lower() in variables}


class _DocumentedEnv(EnvSettingsSource):
    """The environment's settings, from the variables `Settings` documents only (see
    `_documented`)."""

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return _documented(self.settings_cls, super()._load_env_vars())


class _EnvFileContent(DotEnvSettingsSource):
    """An env file's settings, parsed from its content rather than read from its path: the
    file is read once (`_read_env_text`), and a named pipe could not be read again. Only the
    variables `Settings` documents are taken from it (see `_documented`); pydantic-settings
    would pass any other line on, and a field's bare name would set that field.

    A line break inside a quoted value becomes a line feed, whether the file ends its lines with
    CRLF or CR, as when the file was read as text."""

    def __init__(
        self, settings_cls: type[BaseSettings], content: str, env_ignore_empty: bool | None = None
    ):
        self._content = content
        super().__init__(settings_cls, env_file=None, env_ignore_empty=env_ignore_empty)

    def _load_env_vars(self) -> Mapping[str, str | None]:
        values = dotenv_values(stream=io.StringIO(self._content, newline=None))
        return _documented(
            self.settings_cls,
            {
                name if self.case_sensitive else name.lower(): value
                for name, value in values.items()
                if not (self.env_ignore_empty and value == "")
            },
        )


class _BlankScope(PydanticBaseSettingsSource):
    """Hands on a blank `BOOKSTACK_MCP_SCOPE` or `BOOKSTACK_MCP_GRANT`, so that its validator
    refuses it.

    `env_ignore_empty` drops empty values, and without a grant the server reaches everything:
    `BOOKSTACK_MCP_GRANT=${VAR}` in a Compose file with `VAR` unset would lift every limit.
    The environment is looked at first, then the env file's `content` if one is read, as
    `Settings` reads them.
    """

    def __init__(self, settings_cls: type[BaseSettings], content: str | None):
        super().__init__(settings_cls)
        self._sources: list[EnvSettingsSource] = [
            EnvSettingsSource(settings_cls, env_ignore_empty=False)
        ]
        if content is not None:
            self._sources.append(_EnvFileContent(settings_cls, content, env_ignore_empty=False))

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for var in _BLANK_REFUSED:
            for source in self._sources:
                value = source.env_vars.get(var if source.case_sensitive else var.lower())
                if value is not None:
                    if not value.strip():
                        found[var] = value
                    break
        return found


class _EnvFileBehindEnvironment(PydanticBaseSettingsSource):
    """The env file's settings, less those the environment sets.

    A token value and its `_FILE` form count as one setting: when the environment sets either,
    the file's lines for both are left out, so the environment wins rather than the two clashing.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        env: PydanticBaseSettingsSource,
        dotenv: PydanticBaseSettingsSource,
    ):
        super().__init__(settings_cls)
        self._env = env
        self._dotenv = dotenv

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        values = self._dotenv()
        if not values:
            return values
        in_env = {key.lower() for key in self._env()}
        for var in _SECRET_VARS:
            pair = {var.lower(), f"{var}_FILE".lower()}
            if pair & in_env:
                values = {key: value for key, value in values.items() if key.lower() not in pair}
        return values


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
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        # Field names as constructor arguments (`Settings(url=...)`); the environment and env
        # files set a setting through its variable only (see `_documented`).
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
    """Without a grant, whether deletes are on; with one, entries with `d` decide instead."""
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
    max_json_bytes: int = Field(
        default=64 * 1024 * 1024,
        ge=1024 * 1024,
        le=1024 * 1024 * 1024,
        validation_alias="BOOKSTACK_MCP_MAX_JSON_BYTES",
    )
    """The largest JSON answer read from BookStack, in bytes (`client.http.MAX_JSON_BYTES`)."""
    url_fetch: bool = Field(default=True, validation_alias="BOOKSTACK_MCP_URL_FETCH")
    """Whether the server may fetch images from public URLs (`fetch.guarded`)."""
    verify_tls: bool = Field(default=True, validation_alias="BOOKSTACK_MCP_VERIFY_TLS")
    ca_bundle: Path | None = Field(default=None, validation_alias="BOOKSTACK_MCP_CA_BUNDLE")
    log_level: LogLevel = Field(default="INFO", validation_alias="BOOKSTACK_MCP_LOG_LEVEL")
    scope: Annotated[tuple[GrantEntry, ...] | None, NoDecode] = Field(
        default=None, validation_alias=_SCOPE_VAR
    )
    """The shelves and books the server may reach (`BOOKSTACK_MCP_SCOPE`), or `None`."""
    grant: Annotated[tuple[GrantEntry, ...] | None, NoDecode] = Field(
        default=None, validation_alias=_GRANT_VAR
    )
    """The shelves, books, chapters and pages the server may reach, with their rights
    (`BOOKSTACK_MCP_GRANT`), or `None`. At most one of `grant` and `scope` is set; read
    `access_entries` for whichever it is."""

    transport: Transport = Field(default="stdio", validation_alias="BOOKSTACK_MCP_TRANSPORT")
    host: str = Field(default="127.0.0.1", min_length=1, validation_alias="BOOKSTACK_MCP_HOST")
    """The address the HTTP transport listens on."""
    port: int = Field(default=8000, ge=1, le=65535, validation_alias="BOOKSTACK_MCP_PORT")
    public_url: str | None = Field(default=None, validation_alias="BOOKSTACK_MCP_PUBLIC_URL")
    """The HTTP transport's public base URL, such as `https://mcp.example.com`."""
    oauth_issuer: str | None = Field(default=None, validation_alias="BOOKSTACK_MCP_OAUTH_ISSUER")
    """The Keycloak realm URL whose access tokens the HTTP transport accepts; `None` for the
    built-in OAuth server (`bookstack_mcp.oauth`), which needs `db_path`."""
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
    db_path: Path | None = Field(default=None, validation_alias="BOOKSTACK_MCP_DB_PATH")
    """The SQLite file of accounts, grants and sessions; `None`: no web UI, no grant tokens."""
    ui_session_minutes: int = Field(
        default=480, ge=5, le=1440, validation_alias="BOOKSTACK_MCP_UI_SESSION_MINUTES"
    )
    """How long a web UI sign-in lasts."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """The default sources, with a blank `BOOKSTACK_MCP_SCOPE` kept (see `_BlankScope`),
        the environment read for the settings' variables only (see `_documented`), and the env
        file `load()` read instead of `dotenv_settings`, with a token and its `_FILE` form taken
        from the environment or the env file as one (see `_EnvFileBehindEnvironment`)."""
        content = _ENV_FILE_CONTENT.get()
        blank_scope = _BlankScope(settings_cls, content)
        env = _DocumentedEnv(settings_cls)
        if content is None:
            return init_settings, blank_scope, env, file_secret_settings
        env_file = _EnvFileBehindEnvironment(
            settings_cls, env, _EnvFileContent(settings_cls, content)
        )
        return init_settings, blank_scope, env, env_file, file_secret_settings

    @classmethod
    def load(cls) -> Self:
        """Read the settings, or raise `ConfigError` naming each broken variable and rule.

        Settings come from the environment, and for those it leaves unset from the env file
        `BOOKSTACK_MCP_ENV_FILE` names, if it is set; a file it names must be readable, and
        the null device reads none. The file is read once, and parsed from what was read.
        While the variable is unset, a `.env` in the working directory that sets a setting the
        environment leaves unset is refused (`_refuse_unnamed_dotenv`). Constructing
        `Settings` directly reads no env file.
        """
        named = _from_environment(cls, ENV_FILE_VAR)
        if named is None:
            _refuse_unnamed_dotenv(cls)
        env_file = None if named is None else _named_env_file(named)
        path, content = env_file if env_file is not None else (None, None)
        reading = _ENV_FILE_CONTENT.set(content)
        try:
            settings = cls()
        except ValidationError as exc:
            raise ConfigError(_describe(cls, exc)) from None
        finally:
            _ENV_FILE_CONTENT.reset(reading)
        settings._env_file_path = path
        settings._env_file_off = named is not None and path is None
        return settings

    @property
    def env_file(self) -> Path | None:
        """The env file the settings were read from, as an absolute path; `None` for none."""
        return self._env_file_path

    @property
    def env_file_off(self) -> bool:
        """Whether `BOOKSTACK_MCP_ENV_FILE` names the null device: no env file is read, and
        `.env` in the working directory is not looked at."""
        return self._env_file_off

    @property
    def notices(self) -> tuple[str, ...]:
        """Messages worth logging once logging is set up (the URL had a trailing `/api`)."""
        return self._notices

    @property
    def access_entries(self) -> tuple[GrantEntry, ...] | None:
        """The configured grant: `BOOKSTACK_MCP_GRANT`, else `BOOKSTACK_MCP_SCOPE`, else `None`
        for no limit."""
        return self.grant if self.grant is not None else self.scope

    @property
    def access_variable(self) -> GrantVariable:
        """The variable the grant comes from: `BOOKSTACK_MCP_SCOPE` when that one is set, else
        `BOOKSTACK_MCP_GRANT` (also when neither is)."""
        return _SCOPE_VAR if self.scope is not None else _GRANT_VAR

    @property
    def api_url(self) -> str:
        """Base URL of the REST API."""
        return f"{self.url}/api"

    # -- validation ----------------------------------------------------------------

    _notices: tuple[str, ...] = ()
    _env_file_path: Path | None = None
    _env_file_off: bool = False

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

    @field_validator("grant", mode="before")
    @classmethod
    def _parse_grant(cls, value: Any) -> Any:
        return parse_grant(value) if isinstance(value, str) else value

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
    def _check_tls(cls, value: str | None, info: ValidationInfo) -> str | None:
        # Over plain http, whoever is on the path could answer the JWKS request with a key of
        # their own and sign tokens for any user; on loopback no one else is on the path.
        if value is None or not value.startswith("http://"):
            return value
        host = urlsplit(value).hostname or ""
        if _is_loopback(host):
            return value
        # A name under .localhost is loopback to browsers and OAuth clients, but a container
        # network may give it to another container: fine for this server's own name in a local
        # stack, not for where the signing keys come from.
        if info.field_name == "public_url":
            if host.endswith(".localhost"):
                return value
            allowed = "localhost, *.localhost, 127.0.0.0/8 or ::1"
        else:
            allowed = "localhost, 127.0.0.0/8 or ::1"
        raise ValueError(f"must start with https:// (http:// only for {allowed})")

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

    @field_validator("db_path")
    @classmethod
    def _check_db_path(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("must be an absolute path, such as /data/bookstack-mcp.sqlite3")
        return value

    @model_validator(mode="after")
    def _check_http_transport(self) -> Self:
        if self.transport != "http":
            return self
        if self.public_url is None:
            raise ValueError(
                "BOOKSTACK_MCP_TRANSPORT=http needs BOOKSTACK_MCP_PUBLIC_URL, the server's "
                "address as clients reach it"
            )
        if self.oauth_issuer is None:
            if self.db_path is None:
                raise ValueError(
                    "BOOKSTACK_MCP_TRANSPORT=http needs BOOKSTACK_MCP_DB_PATH, for sign-in with "
                    "this server's own accounts, or BOOKSTACK_MCP_OAUTH_ISSUER, for sign-in at "
                    "Keycloak: it only serves clients with an access token"
                )
            if self.oauth_audience is not None or self.oauth_required_scopes:
                raise ValueError(
                    "BOOKSTACK_MCP_OAUTH_AUDIENCE and BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES need "
                    "BOOKSTACK_MCP_OAUTH_ISSUER: they are about Keycloak's tokens"
                )
        return self

    @model_validator(mode="after")
    def _one_grant_variable(self) -> Self:
        if self.grant is not None and self.scope is not None:
            raise ValueError(
                f"set {_GRANT_VAR} or {_SCOPE_VAR}, not both: {_SCOPE_VAR} is a shorthand for "
                f"shelf and book entries of {_GRANT_VAR}"
            )
        return self

    @model_validator(mode="after")
    def _strip_api_suffix(self) -> Self:
        if self.url.endswith("/api"):
            self.url = self.url.removesuffix("/api").rstrip("/")
            self._notices = ("BOOKSTACK_URL ends in /api; using the instance base URL instead",)
        return self


def _from_environment(settings_cls: type[BaseSettings], name: str) -> str | None:
    """A variable from the environment, in any letter case as `Settings` reads them."""
    return EnvSettingsSource(settings_cls, env_ignore_empty=False).env_vars.get(name.lower())


def _read_env_text(path: Path) -> str:
    """An env file's content, read once: a regular file, or a named pipe (some secret managers
    mount one), never a directory, device or socket. Raises `ValueError` saying what is wrong."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise ValueError("does not exist") from None
    except (OSError, ValueError):
        raise ValueError("cannot be read") from None
    if not (stat.S_ISREG(mode) or stat.S_ISFIFO(mode)):
        raise ValueError("is not a file")
    try:
        with path.open("rb") as file:
            data = file.read()
    except OSError:
        raise ValueError("cannot be read") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("is not UTF-8 text") from None


def _named_env_file(value: str) -> tuple[Path, str] | None:
    """The file `BOOKSTACK_MCP_ENV_FILE` names, with `~` expanded and made absolute against
    the working directory, and its content; `None` for the null device. Raises `ConfigError`
    when it is blank or names no readable UTF-8 text file, naming the path, never the
    content: settings the file was meant to set must not be dropped without a word."""
    rule = "must name a readable UTF-8 text file"
    if not value.strip():
        raise ConfigError(
            f"invalid configuration: {ENV_FILE_VAR}: {rule}; unset it, or set it to "
            f"{os.devnull}, to read none"
        )
    try:
        path = Path(value).expanduser()
    except RuntimeError:  # no home directory to expand `~` to
        path = Path(value)
    if path == Path(os.devnull):
        return None
    path = path.absolute()
    try:
        return path, _read_env_text(path)
    except ValueError as problem:
        raise ConfigError(
            f"invalid configuration: {ENV_FILE_VAR}: {rule}, but {path} {problem}"
        ) from None


_DOTENV = ".env"


def _used(values: Mapping[str, str | None]) -> set[str]:
    """The names among `values` (in lower case) that `Settings` takes a value from: not an
    empty one (`env_ignore_empty`), except a blank `BOOKSTACK_MCP_SCOPE` or
    `BOOKSTACK_MCP_GRANT`, which it refuses (`_BlankScope`)."""
    blank_refused = {var.lower() for var in _BLANK_REFUSED}
    return {
        name
        for name, value in values.items()
        if value or (name in blank_refused and value is not None)
    }


def _dotenv_names(settings_cls: type[BaseSettings]) -> set[str] | None:
    """The settings' variables `.env` in the working directory sets, in lower case, parsed as
    the server used to read it (see `_used`); its values are never used. Empty when there is no
    such file, or a directory, device or socket there (such as a link to the null device), which
    it never read; `None` when it cannot be read. Raises `ConfigError` when it is a named pipe:
    the server used to read one, and reading it now could block or use it up."""
    path = Path(_DOTENV).absolute()
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    if stat.S_ISFIFO(mode):
        raise ConfigError(
            f"invalid configuration: {path} is a named pipe, so it was neither read nor checked "
            f"for BookStack settings: the server reads an env file only when {ENV_FILE_VAR} names "
            f"it. Set {ENV_FILE_VAR}={path} to use it, set {ENV_FILE_VAR}={os.devnull} to read no "
            "env file, or remove it"
        )
    if not stat.S_ISREG(mode):
        return set()
    try:
        content = _read_env_text(path)
    except ValueError:
        return None
    return _used(_EnvFileContent(settings_cls, content, env_ignore_empty=False).env_vars)


def _left_to_a_file(settings_cls: type[Settings], names: Iterable[str]) -> list[str]:
    """The settings among `names` (in lower case) that an env file would set: the ones the
    server knows that the environment leaves unset or empty (see `_used`). A token and its
    `_FILE` form count as one: when the environment sets either, a file sets neither."""
    known = _variables(settings_cls)
    in_env = _used(EnvSettingsSource(settings_cls, env_ignore_empty=False).env_vars)
    for var in _SECRET_VARS:
        pair = {var.lower(), f"{var}_FILE".lower()}
        if pair & in_env:
            in_env |= pair
    return sorted(known[name] for name in set(names) if name in known and name not in in_env)


def _refuse_unnamed_dotenv(settings_cls: type[Settings]) -> None:
    """Raise `ConfigError` when `.env` in the working directory sets a setting the environment
    leaves unset, which the server used to take from it, or is a named pipe. The message names
    those settings and the file, never a value."""
    settings = _left_to_a_file(settings_cls, _dotenv_names(settings_cls) or ())
    if not settings:
        return
    path = Path(_DOTENV).absolute()
    raise ConfigError(
        f"invalid configuration: {path} sets {', '.join(settings)}, which the environment "
        f"leaves unset, but was not read: the server reads an env file only when "
        f"{ENV_FILE_VAR} names it. Set {ENV_FILE_VAR}={path} to use it, set "
        f"{ENV_FILE_VAR}={os.devnull} to read no env file, or remove those settings from it"
    )


def unreadable_dotenv_note() -> str | None:
    """For `check`: a note when `BOOKSTACK_MCP_ENV_FILE` is unset and `.env` in the working
    directory exists but cannot be read, so it could not be checked for BookStack settings."""
    if _from_environment(Settings, ENV_FILE_VAR) is not None:
        return None
    try:
        if _dotenv_names(Settings) is not None:
            return None
    except ConfigError:  # a named pipe: startup has refused it already
        return None
    return (
        f"{Path(_DOTENV).absolute()} could not be read, so it was not checked for BookStack "
        f"settings; none are taken from it (name it with {ENV_FILE_VAR} to use it)"
    )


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

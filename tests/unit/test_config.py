import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from bookstack_mcp.client.http import MAX_JSON_BYTES
from bookstack_mcp.config import ConfigError, Settings, Toolset, unreadable_dotenv_note

SECRET = "s3cr3t-value-never-shown"  # noqa: S105


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Start from an empty BookStack environment in a directory without a .env file."""
    for name in list(os.environ):
        if name.upper().startswith("BOOKSTACK_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "token-id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", SECRET)


def load_error() -> str:
    with pytest.raises(ConfigError) as info:
        Settings.load()
    return str(info.value)


@pytest.mark.usefixtures("base_env")
def test_defaults() -> None:
    settings = Settings.load()
    assert settings.url == "https://docs.example.com"
    assert settings.api_url == "https://docs.example.com/api"
    assert settings.token_id.get_secret_value() == "token-id"
    assert settings.token_secret.get_secret_value() == SECRET
    assert settings.toolsets == frozenset({Toolset.CORE})
    assert settings.read_only is False
    assert settings.allow_delete is False
    assert settings.requests_per_minute == 150
    assert settings.timeout_seconds == 30
    assert settings.max_read_chars == 20000
    assert settings.max_upload_bytes == 10_000_000
    assert settings.verify_tls is True
    assert settings.ca_bundle is None
    assert settings.log_level == "INFO"
    assert settings.notices == ()
    assert SECRET not in repr(settings)


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://docs.example.com/api/", "https://docs.example.com"),
        ("https://docs.example.com/api", "https://docs.example.com"),
        ("https://docs.example.com/", "https://docs.example.com"),
        ("http://localhost:6875/wiki/", "http://localhost:6875/wiki"),
        ("https://x.example/wiki/api", "https://x.example/wiki"),
    ],
)
def test_url_is_normalised(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", raw)
    assert Settings.load().url == expected


@pytest.mark.usefixtures("base_env")
def test_api_suffix_leaves_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com/api/")
    notices = Settings.load().notices
    assert len(notices) == 1
    assert "/api" in notices[0]


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    "raw",
    ["https://user:pw@x", "https://x?a=1", "https://x#frag", "ftp://x", "https://", "x"],
)
def test_bad_urls_are_rejected(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", raw)
    message = load_error()
    assert "BOOKSTACK_URL" in message
    assert raw not in message


@pytest.mark.usefixtures("base_env")
def test_empty_url_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", "")
    assert "BOOKSTACK_URL: is required" in load_error()


def test_missing_required_variables_are_named() -> None:
    message = load_error()
    for name in ("BOOKSTACK_URL", "BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"):
        assert name in message


@pytest.mark.usefixtures("base_env")
def test_blank_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "   ")
    assert "BOOKSTACK_TOKEN_SECRET: must not be empty" in load_error()


@pytest.mark.usefixtures("base_env")
def test_secret_file_is_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(f"  {SECRET}\n", encoding="utf-8")
    id_file = tmp_path / "id"
    id_file.write_text("id-from-file\n", encoding="utf-8")
    monkeypatch.delenv("BOOKSTACK_TOKEN_SECRET")
    monkeypatch.delenv("BOOKSTACK_TOKEN_ID")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET_FILE", str(secret_file))
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID_FILE", str(id_file))
    settings = Settings.load()
    assert settings.token_secret.get_secret_value() == SECRET
    assert settings.token_id.get_secret_value() == "id-from-file"


@pytest.mark.usefixtures("base_env")
def test_secret_and_file_both_set_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text("other-secret", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET_FILE", str(secret_file))
    message = load_error()
    assert "BOOKSTACK_TOKEN_SECRET and BOOKSTACK_TOKEN_SECRET_FILE are both set" in message
    assert SECRET not in message
    assert "other-secret" not in message


@pytest.mark.usefixtures("base_env")
def test_unreadable_secret_file_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BOOKSTACK_TOKEN_SECRET")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET_FILE", str(tmp_path / "missing"))
    assert "BOOKSTACK_TOKEN_SECRET_FILE must name a readable" in load_error()


@pytest.mark.usefixtures("base_env")
def test_empty_secret_file_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text("\n", encoding="utf-8")
    monkeypatch.delenv("BOOKSTACK_TOKEN_SECRET")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET_FILE", str(secret_file))
    assert "BOOKSTACK_TOKEN_SECRET: must not be empty" in load_error()


@pytest.mark.usefixtures("base_env")
def test_error_messages_never_contain_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_REQUESTS_PER_MINUTE", "0")
    monkeypatch.setenv("BOOKSTACK_MCP_LOG_LEVEL", SECRET)
    message = load_error()
    assert "BOOKSTACK_MCP_REQUESTS_PER_MINUTE" in message
    assert "BOOKSTACK_MCP_LOG_LEVEL" in message
    assert SECRET not in message


@pytest.mark.usefixtures("base_env")
def test_toolsets_parse_comma_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_TOOLSETS", " Core, structure,,files ")
    assert Settings.load().toolsets == {Toolset.CORE, Toolset.STRUCTURE, Toolset.FILES}


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize("raw", ["core,wiki", ",", "bookshelves"])
def test_unknown_toolsets_are_rejected(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_TOOLSETS", raw)
    assert "BOOKSTACK_MCP_TOOLSETS" in load_error()


@pytest.mark.usefixtures("base_env")
def test_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_READ_ONLY", "true")
    monkeypatch.setenv("BOOKSTACK_MCP_ALLOW_DELETE", "1")
    monkeypatch.setenv("BOOKSTACK_MCP_REQUESTS_PER_MINUTE", "10000")
    monkeypatch.setenv("BOOKSTACK_MCP_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("BOOKSTACK_MCP_MAX_READ_CHARS", "1000")
    monkeypatch.setenv("BOOKSTACK_MCP_MAX_UPLOAD_BYTES", "1")
    monkeypatch.setenv("BOOKSTACK_MCP_VERIFY_TLS", "false")
    monkeypatch.setenv("BOOKSTACK_MCP_CA_BUNDLE", str(bundle))
    monkeypatch.setenv("BOOKSTACK_MCP_LOG_LEVEL", "debug")
    settings = Settings.load()
    assert settings.read_only is True
    assert settings.allow_delete is True
    assert settings.requests_per_minute == 10000
    assert settings.timeout_seconds == 600
    assert settings.max_read_chars == 1000
    assert settings.max_upload_bytes == 1
    assert settings.verify_tls is False
    assert settings.ca_bundle == bundle
    assert settings.log_level == "DEBUG"


@pytest.mark.usefixtures("base_env")
def test_ca_bundle_may_be_a_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A directory of hashed certificates, as `openssl rehash` makes and OpenSSL's capath reads.
    monkeypatch.setenv("BOOKSTACK_MCP_CA_BUNDLE", str(tmp_path))
    assert Settings.load().ca_bundle == tmp_path


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("BOOKSTACK_MCP_REQUESTS_PER_MINUTE", "10001"),
        ("BOOKSTACK_MCP_TIMEOUT_SECONDS", "0"),
        ("BOOKSTACK_MCP_TIMEOUT_SECONDS", "601"),
        ("BOOKSTACK_MCP_MAX_READ_CHARS", "999"),
        ("BOOKSTACK_MCP_MAX_READ_CHARS", "200001"),
        ("BOOKSTACK_MCP_MAX_UPLOAD_BYTES", "0"),
        ("BOOKSTACK_MCP_MAX_UPLOAD_BYTES", "1000000001"),
        ("BOOKSTACK_MCP_READ_ONLY", "maybe"),
        ("BOOKSTACK_MCP_LOG_LEVEL", "TRACE"),
        ("BOOKSTACK_MCP_CA_BUNDLE", "/nonexistent/ca.pem"),
    ],
)
def test_out_of_range_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, raw: str
) -> None:
    monkeypatch.setenv(name, raw)
    assert f"{name}:" in load_error()


FILE_SETTINGS = (
    "BOOKSTACK_URL=https://from-file.example/\n"
    "BOOKSTACK_TOKEN_ID=id-from-file\n"
    f"BOOKSTACK_TOKEN_SECRET={SECRET}\n"
    "BOOKSTACK_MCP_TOOLSETS=core,admin\n"
    "BOOKSTACK_MCP_READ_ONLY=true\n"
    "BOOKSTACK_MCP_ALLOW_DELETE=true\n"
    "BOOKSTACK_MCP_VERIFY_TLS=false\n"
)


def unread(directory: Path, names: str) -> str:
    """The start of the refusal of a `.env` in `directory` that sets `names`."""
    return (
        f"invalid configuration: {directory / '.env'} sets {names}, which the environment "
        "leaves unset, but was not read"
    )


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    ("line", "named"),
    [
        ("BOOKSTACK_MCP_SCOPE=book:1=read", "BOOKSTACK_MCP_SCOPE"),
        ("BOOKSTACK_MCP_READ_ONLY=true", "BOOKSTACK_MCP_READ_ONLY"),
        ("bookstack_mcp_scope=book:1=read", "BOOKSTACK_MCP_SCOPE"),
        ("export BOOKSTACK_MCP_READ_ONLY=true", "BOOKSTACK_MCP_READ_ONLY"),
    ],
)
def test_unnamed_dotenv_with_bookstack_settings_stops_startup(
    tmp_path: Path, line: str, named: str
) -> None:
    # The server read ./.env on its own before; a scope or read-only mode kept there must not
    # be dropped without a word, which would widen what it may do.
    (tmp_path / ".env").write_text(f"DEBUG=1\n{line}\n", encoding="utf-8")
    message = load_error()
    assert message.startswith(unread(tmp_path, named))
    assert f"Set BOOKSTACK_MCP_ENV_FILE={tmp_path / '.env'} to use it" in message
    assert f"set BOOKSTACK_MCP_ENV_FILE={os.devnull} to read no env file" in message
    assert message.endswith("or remove those settings from it")


def test_unnamed_dotenv_refusal_shows_no_values(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        f"BOOKSTACK_TOKEN_SECRET={SECRET}\nBOOKSTACK_MCP_SCOPE=book:4242=read\n"
        "BOOKSTACK_TOKEN_SECRETleaked-into-a-name=1\nBOOKSTACK_URL=https://hidden.example\n",
        encoding="utf-8",
    )
    message = load_error()
    assert message.startswith(
        unread(tmp_path, "BOOKSTACK_MCP_SCOPE, BOOKSTACK_TOKEN_SECRET, BOOKSTACK_URL")
    )
    for value in (SECRET, "4242", "leaked", "hidden.example"):
        assert value not in message


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    "lines",
    [
        # Another tool's settings next to the ones the environment sets for the server.
        "BOOKSTACK_URL=https://other.example\nBOOKSTACK_TOKEN_ID=other\n"
        "BOOKSTACK_TOKEN_SECRET=other\nBOOKSTACK_BASE_URL=https://other.example\n",
        "bookstack_url=https://other.example\nBOOKSTACK_API_TOKEN=other\n",
        # A token and its _FILE form count as one setting.
        "BOOKSTACK_TOKEN_ID_FILE=/run/secrets/id\nBOOKSTACK_TOKEN_SECRET_FILE=/run/secrets/s\n",
        # An empty value was never used.
        "BOOKSTACK_MCP_READ_ONLY=\nBOOKSTACK_MCP_ALLOW_DELETE=\n",
    ],
)
def test_unnamed_dotenv_that_sets_nothing_the_environment_leaves_unset_is_ignored(
    tmp_path: Path, lines: str
) -> None:
    (tmp_path / ".env").write_text(lines, encoding="utf-8")
    settings = Settings.load()
    assert settings.url == "https://docs.example.com"
    assert settings.token_id.get_secret_value() == "token-id"
    assert (settings.read_only, settings.allow_delete, settings.env_file) == (False, False, None)


@pytest.mark.parametrize("var", ["BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"])
def test_unnamed_dotenv_token_is_ignored_when_the_environment_sets_its_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str
) -> None:
    token = tmp_path / "token"
    token.write_text("from-the-token-file\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "token-id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", SECRET)
    monkeypatch.delenv(var)
    monkeypatch.setenv(f"{var}_FILE", str(token))
    (tmp_path / ".env").write_text(f"{var}=other\n", encoding="utf-8")
    settings = Settings.load()
    field = settings.token_id if var == "BOOKSTACK_TOKEN_ID" else settings.token_secret
    assert field.get_secret_value() == "from-the-token-file"


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_setting_left_empty_in_the_environment_stops_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An empty variable counts as unset, so the server used to take the file's value.
    monkeypatch.setenv("BOOKSTACK_MCP_READ_ONLY", "")
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    assert load_error().startswith(unread(tmp_path, "BOOKSTACK_MCP_READ_ONLY"))


@pytest.mark.usefixtures("base_env")
def test_null_device_reads_no_env_file_and_skips_the_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_SCOPE=book:1=read\n", encoding="utf-8")
    assert load_error().startswith(unread(tmp_path, "BOOKSTACK_MCP_SCOPE"))
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", os.devnull)
    settings = Settings.load()
    assert (settings.scope, settings.env_file, settings.env_file_off) == (None, None, True)


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_without_bookstack_settings_is_ignored(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("DEBUG=1\nDATABASE_URL=postgres://x\nNOT_BOOKSTACK_URL=x\n", encoding="utf-8")
    settings = Settings.load()
    assert (settings.read_only, settings.env_file) == (False, None)
    with dotenv.open("a", encoding="utf-8") as lines:
        lines.write("BOOKSTACK_MCP_READ_ONLY=true\n")
    assert load_error().startswith(unread(tmp_path, "BOOKSTACK_MCP_READ_ONLY"))


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_is_not_refused_when_the_variable_names_another_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_SCOPE=book:1=read\n", encoding="utf-8")
    (tmp_path / "bookstack.env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    assert load_error().startswith(unread(tmp_path, "BOOKSTACK_MCP_SCOPE"))
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", str(tmp_path / "bookstack.env"))
    settings = Settings.load()
    assert (settings.read_only, settings.scope, settings.env_file_off) == (True, None, False)


@pytest.mark.usefixtures("base_env")
def test_unreadable_unnamed_dotenv_is_ignored(tmp_path: Path) -> None:
    (tmp_path / ".env").write_bytes(b"\xff\xfeBOOKSTACK_MCP_SCOPE=book:1=read\n")
    settings = Settings.load()
    assert (settings.scope, settings.env_file) == (None, None)


def test_env_file_cannot_name_another(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # BOOKSTACK_MCP_ENV_FILE comes from the environment only, never from a file.
    (tmp_path / "other.env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    (tmp_path / "bookstack.env").write_text(
        "BOOKSTACK_MCP_ENV_FILE=other.env\nBOOKSTACK_URL=https://docs.example.com\n"
        f"BOOKSTACK_TOKEN_ID=id\nBOOKSTACK_TOKEN_SECRET={SECRET}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    settings = Settings.load()
    assert settings.url == "https://docs.example.com"
    assert settings.read_only is False
    assert settings.env_file == tmp_path / "bookstack.env"


@pytest.mark.parametrize("absolute", [False, True])
def test_env_file_named_by_the_variable_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, absolute: bool
) -> None:
    (tmp_path / "conf").mkdir()
    env_file = tmp_path / "conf" / "bookstack.env"
    env_file.write_text(FILE_SETTINGS, encoding="utf-8")
    named = str(env_file) if absolute else "conf/bookstack.env"
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", named)
    settings = Settings.load()
    assert settings.url == "https://from-file.example"
    assert settings.token_secret.get_secret_value() == SECRET
    assert settings.toolsets == {Toolset.CORE, Toolset.ADMIN}
    assert (settings.read_only, settings.allow_delete, settings.verify_tls) == (True, True, False)
    assert settings.env_file == env_file


def test_environment_wins_over_the_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "bookstack.env").write_text(FILE_SETTINGS, encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    monkeypatch.setenv("BOOKSTACK_URL", "https://from-env.example")
    monkeypatch.setenv("BOOKSTACK_MCP_TOOLSETS", "core")
    monkeypatch.setenv("BOOKSTACK_MCP_READ_ONLY", "false")
    monkeypatch.setenv("BOOKSTACK_MCP_VERIFY_TLS", "true")
    settings = Settings.load()
    assert settings.url == "https://from-env.example"
    assert settings.toolsets == {Toolset.CORE}
    assert (settings.read_only, settings.verify_tls) == (False, True)
    assert settings.allow_delete is True  # left unset in the environment


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_env_file_line_breaks_in_a_quoted_value_become_newlines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, newline: str
) -> None:
    content = FILE_SETTINGS.replace(f"BOOKSTACK_TOKEN_SECRET={SECRET}\n", "")
    content += 'BOOKSTACK_TOKEN_SECRET="first line\nsecond line\nthird line"\n'
    (tmp_path / "bookstack.env").write_bytes(content.replace("\n", newline).encode())
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    settings = Settings.load()
    assert settings.token_secret.get_secret_value() == "first line\nsecond line\nthird line"
    assert settings.url == "https://from-file.example"


@pytest.mark.parametrize("var", ["BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"])
def test_token_in_the_environment_wins_over_a_token_file_in_the_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str
) -> None:
    from_file = tmp_path / "token"
    from_file.write_text("from-the-file\n", encoding="utf-8")
    (tmp_path / "bookstack.env").write_text(f"{var}_FILE={from_file}\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "id-from-env")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "secret-from-env")
    settings = Settings.load()
    assert settings.token_id.get_secret_value() == "id-from-env"
    assert settings.token_secret.get_secret_value() == "secret-from-env"


@pytest.mark.parametrize("var", ["BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"])
def test_token_file_in_the_environment_wins_over_a_token_in_the_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str
) -> None:
    from_file = tmp_path / "token"
    from_file.write_text("from-the-token-file\n", encoding="utf-8")
    (tmp_path / "bookstack.env").write_text(FILE_SETTINGS, encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    monkeypatch.setenv(f"{var}_FILE", str(from_file))
    settings = Settings.load()
    field = settings.token_id if var == "BOOKSTACK_TOKEN_ID" else settings.token_secret
    assert field.get_secret_value() == "from-the-token-file"


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("missing.env", "does not exist"),
        ("settings.d", "is not a file"),
        ("latin1.env", "is not UTF-8 text"),
    ],
)
def test_env_file_that_cannot_be_read_stops_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str, problem: str
) -> None:
    (tmp_path / "settings.d").mkdir()
    (tmp_path / "latin1.env").write_bytes("BOOKSTACK_URL=https://grüße.example\n".encode("latin-1"))
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", value)
    message = load_error()
    assert message == (
        "invalid configuration: BOOKSTACK_MCP_ENV_FILE: must name a readable UTF-8 text file, "
        f"but {(tmp_path / value).absolute()} {problem}"
    )
    assert "example" not in message


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize("value", ["", "  "])
def test_blank_env_file_variable_stops_startup(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", value)
    assert load_error() == (
        "invalid configuration: BOOKSTACK_MCP_ENV_FILE: must name a readable UTF-8 text file; "
        f"unset it, or set it to {os.devnull}, to read none"
    )


def test_env_file_variable_is_read_in_any_letter_case(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_SCOPE=book:1=read\n", encoding="utf-8")
    (tmp_path / "bookstack.env").write_text(FILE_SETTINGS, encoding="utf-8")
    monkeypatch.setenv("bookstack_mcp_env_file", "bookstack.env")
    settings = Settings.load()
    assert (settings.read_only, settings.scope) == (True, None)
    assert settings.env_file == tmp_path / "bookstack.env"


def test_env_file_path_may_start_with_the_home_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "bookstack.env").write_text(FILE_SETTINGS, encoding="utf-8")
    for variable in ("HOME", "USERPROFILE"):  # the second on Windows
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "~/bookstack.env")
    assert Settings.load().env_file == tmp_path / "bookstack.env"


@contextmanager
def named_pipe(path: Path, content: str) -> Iterator[None]:
    """A named pipe at `path` whose first reader gets `content`. A later reader gets an empty
    file instead of waiting for a writer forever, so a second read shows as missing settings
    rather than a test that hangs."""
    os.mkfifo(path)
    done = threading.Event()

    def serve() -> None:
        data = content.encode()
        while not done.is_set():
            try:
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:  # no reader waiting yet
                done.wait(0.01)
                continue
            try:
                os.set_blocking(fd, True)
                while data:
                    data = data[os.write(fd, data) :]
            finally:
                os.close(fd)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(5)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_env_file_that_is_a_named_pipe_is_read_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Some secret managers mount the file as a named pipe, which gives its content only once.
    pipe = tmp_path / "bookstack.env"
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", str(pipe))
    with named_pipe(pipe, f"{FILE_SETTINGS}BOOKSTACK_MCP_SCOPE=book:1=read\n"):
        settings = Settings.load()
    assert settings.url == "https://from-file.example"
    assert (settings.read_only, len(settings.scope or ())) == (True, 1)
    assert settings.env_file == pipe


@pytest.mark.usefixtures("base_env")
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_unnamed_dotenv_that_is_a_named_pipe_stops_startup_unread(tmp_path: Path) -> None:
    # The server used to read one; reading it now could block, or use up what it holds.
    dotenv = tmp_path / ".env"
    with named_pipe(dotenv, ""):
        message = load_error()
    assert message == (
        f"invalid configuration: {dotenv} is a named pipe, so it was neither read nor checked "
        "for BookStack settings: the server reads an env file only when BOOKSTACK_MCP_ENV_FILE "
        f"names it. Set BOOKSTACK_MCP_ENV_FILE={dotenv} to use it, set BOOKSTACK_MCP_ENV_FILE="
        f"{os.devnull} to read no env file, or remove it"
    )


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_linked_to_the_null_device_is_ignored(tmp_path: Path) -> None:
    # A common way to keep a tool from reading `.env`; the server never read a device.
    if not Path(os.devnull).is_char_device():
        pytest.skip("needs a null device file")
    (tmp_path / ".env").symlink_to(os.devnull)
    settings = Settings.load()
    assert (settings.env_file, settings.env_file_off) == (None, False)
    assert unreadable_dotenv_note() is None


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_that_is_a_directory_is_ignored(tmp_path: Path) -> None:
    (tmp_path / ".env").mkdir()
    assert Settings.load().env_file is None


FIELD_NAMES = {
    "SCOPE": "book:1=read",
    "GRANT": "book:1=r",
    "read_only": "true",
    "VERIFY_TLS": "false",
    "LOG_LEVEL": "DEBUG",
    "HOST": "host.example",
    "PORT": "3000",
}
"""Settings under their field names instead of their variables, as a hosting platform, another
tool or a project's `.env` may set them for something else."""

REQUIRED_FIELD_NAMES = {"URL": "https://other.example", "TOKEN_ID": "id", "TOKEN_SECRET": SECRET}


def lines(values: dict[str, str]) -> str:
    return "".join(f"{name}={value}\n" for name, value in values.items())


def assert_defaults(settings: Settings) -> None:
    assert settings.url == "https://docs.example.com"
    assert (settings.scope, settings.read_only, settings.verify_tls) == (None, False, True)
    assert settings.grant is None
    assert (settings.log_level, settings.host, settings.port) == ("INFO", "127.0.0.1", 8000)


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(("name", "value"), FIELD_NAMES.items())
def test_field_names_in_the_environment_set_nothing(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert_defaults(Settings.load())


@pytest.mark.usefixtures("base_env")
def test_field_names_in_the_env_file_set_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / "bookstack.env"
    env_file.write_text(lines(FIELD_NAMES), encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", str(env_file))
    settings = Settings.load()
    assert_defaults(settings)
    assert settings.env_file == env_file


@pytest.mark.parametrize("source", ["environment", "env file"])
def test_field_names_do_not_stand_in_for_required_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    if source == "environment":
        for name, value in REQUIRED_FIELD_NAMES.items():
            monkeypatch.setenv(name, value)
    else:
        (tmp_path / "bookstack.env").write_text(lines(REQUIRED_FIELD_NAMES), encoding="utf-8")
        monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    assert load_error() == (
        "invalid configuration: BOOKSTACK_URL: is required; BOOKSTACK_TOKEN_ID: is required; "
        "BOOKSTACK_TOKEN_SECRET: is required"
    )


@pytest.mark.usefixtures("base_env")
def test_unnamed_dotenv_with_field_names_only_is_ignored(tmp_path: Path) -> None:
    # Such names are common in a project's `.env`, and the server never takes them from it.
    (tmp_path / ".env").write_text(lines(FIELD_NAMES | REQUIRED_FIELD_NAMES), encoding="utf-8")
    settings = Settings.load()
    assert_defaults(settings)
    assert settings.env_file is None


@pytest.mark.usefixtures("base_env")
def test_variables_are_read_in_any_letter_case(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "bookstack.env").write_text("Bookstack_Mcp_Port=3000\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    monkeypatch.setenv("bookstack_mcp_read_only", "true")
    settings = Settings.load()
    assert (settings.port, settings.read_only) == (3000, True)


@pytest.mark.usefixtures("base_env")
def test_max_binary_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.load().max_binary_bytes == 10 * 1024 * 1024
    monkeypatch.setenv("BOOKSTACK_MCP_MAX_BINARY_BYTES", "1000")
    assert Settings.load().max_binary_bytes == 1000
    for raw in ("0", str(100 * 1024 * 1024 + 1), "ten"):
        monkeypatch.setenv("BOOKSTACK_MCP_MAX_BINARY_BYTES", raw)
        assert "BOOKSTACK_MCP_MAX_BINARY_BYTES" in load_error()


@pytest.mark.usefixtures("base_env")
def test_max_json_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.load().max_json_bytes == MAX_JSON_BYTES
    monkeypatch.setenv("BOOKSTACK_MCP_MAX_JSON_BYTES", str(256 * 1024 * 1024))
    assert Settings.load().max_json_bytes == 256 * 1024 * 1024
    for raw in (str(1024 * 1024 - 1), str(1024 * 1024 * 1024 + 1), "64MiB"):
        monkeypatch.setenv("BOOKSTACK_MCP_MAX_JSON_BYTES", raw)
        assert "BOOKSTACK_MCP_MAX_JSON_BYTES" in load_error()


@pytest.mark.usefixtures("base_env")
def test_transport_defaults_to_stdio() -> None:
    settings = Settings.load()
    assert settings.transport == "stdio"
    assert (settings.host, settings.port) == ("127.0.0.1", 8000)
    assert settings.public_url is None
    assert settings.oauth_issuer is None
    assert settings.oauth_audience is None
    assert settings.oauth_required_scopes == ()
    assert settings.allowed_hosts == ()


@pytest.fixture
def http_env(base_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_TRANSPORT", "HTTP")
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", "https://MCP.example.com/")
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_ISSUER", "https://keycloak.example.com/realms/Team/")


@pytest.mark.usefixtures("http_env")
def test_http_transport_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_HOST", " 0.0.0.0 ")
    monkeypatch.setenv("BOOKSTACK_MCP_PORT", "8080")
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_AUDIENCE", "bookstack-mcp")
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES", "bookstack, mcp:tools,bookstack")
    monkeypatch.setenv("BOOKSTACK_MCP_ALLOWED_HOSTS", "BookStack-MCP, *.internal.example, [::1],")
    settings = Settings.load()
    assert settings.transport == "http"
    assert (settings.host, settings.port) == ("0.0.0.0", 8080)  # noqa: S104
    assert settings.public_url == "https://MCP.example.com"
    assert settings.oauth_issuer == "https://keycloak.example.com/realms/Team"
    assert settings.oauth_audience == "bookstack-mcp"
    assert settings.oauth_required_scopes == ("bookstack", "mcp:tools")
    assert settings.allowed_hosts == ("bookstack-mcp", "*.internal.example", "[::1]")


@pytest.mark.usefixtures("http_env")
@pytest.mark.parametrize(
    "url",
    ["http://localhost:8080", "http://127.0.0.1:8080", "http://127.8.9.10", "http://[::1]:8080"],
)
def test_plain_http_is_allowed_on_loopback_only(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """Over http, anyone on the path could hand out the realm's keys; on loopback no one is."""
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", url)
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_ISSUER", f"{url}/realms/team")
    settings = Settings.load()
    assert settings.public_url == url
    assert settings.oauth_issuer == f"{url}/realms/team"


@pytest.mark.usefixtures("http_env")
def test_allowed_hosts_take_names_addresses_and_one_leading_wildcard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts = "bookstack-mcp, mcp.internal.example, *.internal.example, 10.0.0.5, [2001:db8::1]"
    monkeypatch.setenv("BOOKSTACK_MCP_ALLOWED_HOSTS", hosts)
    assert Settings.load().allowed_hosts == tuple(name.strip() for name in hosts.split(","))


@pytest.mark.usefixtures("base_env")
def test_http_transport_needs_a_public_url_and_a_way_to_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_TRANSPORT", "http")
    assert "needs BOOKSTACK_MCP_PUBLIC_URL" in load_error()
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", "https://mcp.example.com")
    error = load_error()
    assert "BOOKSTACK_MCP_DB_PATH" in error and "BOOKSTACK_MCP_OAUTH_ISSUER" in error
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_ISSUER", "https://keycloak.example.com/realms/team")
    assert Settings.load().transport == "http"
    monkeypatch.delenv("BOOKSTACK_MCP_OAUTH_ISSUER")
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(Path("/data/store.sqlite3").absolute()))
    assert Settings.load().oauth_issuer is None


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize(
    "var", ["BOOKSTACK_MCP_OAUTH_AUDIENCE", "BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES"]
)
def test_keycloak_settings_without_an_issuer_are_refused(
    monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    """They would do nothing, and whoever set them expects a check that is not made."""
    monkeypatch.setenv("BOOKSTACK_MCP_TRANSPORT", "http")
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", "https://mcp.example.com")
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(Path("/data/store.sqlite3").absolute()))
    monkeypatch.setenv(var, "x")
    error = load_error()
    assert var in error and "BOOKSTACK_MCP_OAUTH_ISSUER" in error


@pytest.mark.usefixtures("http_env")
def test_plain_http_on_a_localhost_subdomain_is_for_the_public_url_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Browsers and OAuth clients take `*.localhost` for loopback; a name server may not, and
    the issuer's keys must not come from whoever answers for it."""
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", "http://bookstack-mcp.localhost:8000")
    assert Settings.load().public_url == "http://bookstack-mcp.localhost:8000"
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_ISSUER", "http://keycloak.localhost/realms/team")
    assert "BOOKSTACK_MCP_OAUTH_ISSUER" in load_error()


@pytest.mark.usefixtures("http_env")
@pytest.mark.parametrize(
    ("var", "raw"),
    [
        ("BOOKSTACK_MCP_TRANSPORT", "sse"),
        ("BOOKSTACK_MCP_PORT", "0"),
        ("BOOKSTACK_MCP_PORT", "65536"),
        ("BOOKSTACK_MCP_HOST", " "),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://example.com/mcp"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "mcp.example.com"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://mcp.example.com/?a=1"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://user:pw@mcp.example.com"),
        ("BOOKSTACK_MCP_OAUTH_ISSUER", "keycloak.example.com/realms/team"),
        ("BOOKSTACK_MCP_OAUTH_ISSUER", "https://keycloak.example.com/realms/team#x"),
        ("BOOKSTACK_MCP_OAUTH_AUDIENCE", " "),
        ("BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES", 'a"b'),
        ("BOOKSTACK_MCP_PUBLIC_URL", "http://mcp.example.com"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "http://10.0.0.5:8000"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "http://localhost.example.com"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://*"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://*.example.com"),
        ("BOOKSTACK_MCP_PUBLIC_URL", "https://mcp[1].example.com"),
        ("BOOKSTACK_MCP_OAUTH_ISSUER", "http://keycloak.example.com/realms/team"),
        ("BOOKSTACK_MCP_OAUTH_ISSUER", "http://192.168.1.10:8080/realms/team"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "*"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "**"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "*.*"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "*a*"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "*.example"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "*.*.example.com"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "mcp.*.example.com"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "mcp?.example.com"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "[a-z]*.example.com"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "[evil]"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "mcp.example.com:8443"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "https://mcp.example.com"),
        ("BOOKSTACK_MCP_ALLOWED_HOSTS", "mcp.example.com/mcp"),
    ],
)
def test_bad_http_transport_settings_are_named(
    monkeypatch: pytest.MonkeyPatch, var: str, raw: str
) -> None:
    monkeypatch.setenv(var, raw)
    error = load_error()
    assert var in error
    if len(raw.strip()) > 4:  # the message never repeats the value
        assert raw.strip() not in error


@pytest.mark.usefixtures("base_env")
def test_db_path_is_unset_by_default() -> None:
    settings = Settings.load()
    assert settings.db_path is None
    assert settings.ui_session_minutes == 480


@pytest.mark.usefixtures("base_env")
def test_db_path_must_be_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", "data/store.sqlite3")
    assert "BOOKSTACK_MCP_DB_PATH" in load_error()
    assert "absolute" in load_error()


@pytest.mark.usefixtures("base_env")
def test_db_path_is_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(tmp_path / "store.sqlite3"))
    assert Settings.load().db_path == tmp_path / "store.sqlite3"


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize("minutes", ["4", "1441", "x"])
def test_ui_session_minutes_is_bounded(monkeypatch: pytest.MonkeyPatch, minutes: str) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_UI_SESSION_MINUTES", minutes)
    assert "BOOKSTACK_MCP_UI_SESSION_MINUTES" in load_error()

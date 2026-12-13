"""add_attachment's input checks: the upload size limit and links."""

from __future__ import annotations

import base64
import tracemalloc

import pytest
from fastmcp.exceptions import ToolError

from bookstack_mcp.tools.attachments import check_upload


def test_whitespace_does_not_count_towards_the_limit() -> None:
    data = bytes(range(256)) * 4  # 1024 bytes, 1368 base64 characters
    wrapped = base64.encodebytes(data).decode().replace("\n", "\r\n")  # 76-character lines
    assert check_upload(f"  {wrapped}\t", "a.bin", len(data)) == ("a.bin", data)
    with pytest.raises(ToolError, match="larger than this server's upload limit of 1023 bytes"):
        check_upload(wrapped, "a.bin", len(data) - 1)


def test_oversized_input_is_refused_without_copying_it() -> None:
    payload = "QUFB\n" * 2_000_000  # 10 MB of text for 6 MB of data
    tracemalloc.start()
    try:
        with pytest.raises(ToolError, match="upload limit of 1000000 bytes"):
            check_upload(payload, "a.bin", 1_000_000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000


def test_whitespace_is_dropped_in_one_copy() -> None:
    data = b"x" * 600_000
    encoded = base64.b64encode(data).decode()
    payload = "\n".join(encoded[i : i + 4] for i in range(0, len(encoded), 4))
    tracemalloc.start()
    try:
        assert check_upload(payload, "a.bin", len(data))[1] == data
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # The stripped text, its bytes and the decoded file; no piece per line.
    assert peak < 4 * len(payload)

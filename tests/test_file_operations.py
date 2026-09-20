# sandbox-mcp - Sandbox Environment Manager MCP server
# Copyright (C) 2024  Sandbox MCP Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from unittest.mock import MagicMock

import pytest

from sandbox_mcp.file_operations import FileOperations


@pytest.fixture
def backend():
    return MagicMock()


@pytest.fixture
def fops(backend):
    return FileOperations(backend)


def _b64(text_or_bytes) -> str:
    """Base64-encode a string (UTF-8) or raw bytes for fake backend output."""
    import base64

    if isinstance(text_or_bytes, str):
        text_or_bytes = text_or_bytes.encode("utf-8")
    return base64.b64encode(text_or_bytes).decode("ascii")


def _cat_bytes(text: str = "") -> str:
    """Build fake cat_command output: base64 of the given UTF-8 content."""
    return _b64(text)


# ---- read ----


def _combined_read_output(
    file_size: int,
    content: str,
    total_lines: int,
    head: str = "",
    bash_wire: bool = False,
) -> str:
    """Build the structured output of the combined-read command.

    Line 2 (head) and line 3 (content) are base64 of raw file bytes.

    Two wire formats coexist:
      * bash (bash_wire=True): 4 lines — size, head, SED-PAGED content,
        wc-l total_lines.
      * powershell (bash_wire=False): 3 lines — size, head, WHOLE-FILE
        content; Python counts lines and paginates.
    """
    if bash_wire:
        return f"{file_size}\n{_b64(head)}\n{_b64(content)}\n{total_lines}\n"
    return f"{file_size}\n{_b64(head)}\n{_b64(content)}\n"


def test_read_returns_line_numbered_output(fops, backend):
    content = "line1\nline2\nline3\n"
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(file_size=21, content=content, total_lines=3),
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev")
    assert result["status"] == "ok"
    assert result["path"] == "/tmp/x.txt"
    assert "1|line1" in result["output"]
    assert "3|line3" in result["output"]


def test_read_pagination_offset_and_limit(fops, backend):
    """PowerShell wire: whole-file content, Python counts + paginates."""
    content = "line1\nline2\nline3\nline4\nline5\n"
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(file_size=100, content=content, total_lines=5),
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev", offset=2, limit=2)
    assert result["offset"] == 2
    assert result["limit"] == 2
    # Absolute line numbers from the original file.
    assert "2|line2" in result["output"]
    assert "3|line3" in result["output"]
    assert "1|line1" not in result["output"]
    assert result["total_lines"] == 5
    assert result["truncated"] is True


def test_read_pagination_bash_wire(fops, backend):
    """bash wire: content is already sed-paged; wc -l gives total_lines."""
    page = "line2\nline3\n"
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(file_size=100, content=page, total_lines=5, bash_wire=True),
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev", offset=2, limit=2)
    assert result["offset"] == 2
    assert result["limit"] == 2
    assert "2|line2" in result["output"]
    assert "3|line3" in result["output"]
    assert result["total_lines"] == 5
    assert result["truncated"] is True


def test_read_returns_truncation_hint_at_eof(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(file_size=10, content="a\n", total_lines=1),
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev", offset=1, limit=500)
    assert result["truncated"] is False
    assert "End of file" in result["hint"]


def test_read_not_found_returns_suggestions(fops, backend):
    backend.exec_oneoff.side_effect = [
        {"exit_code": 2, "output": "", "stderr": ""},  # file not readable
        {"exit_code": 0, "output": "missing.bak\nother.txt\n", "stderr": ""},  # ls for suggestions
    ]
    result = fops.read("/tmp/missing.txt", machine="dev")
    assert result["status"] == "not_found"
    assert result["suggestions"] == ["/tmp/missing.bak"]


def test_read_detects_binary(fops, backend):
    import base64

    head = "binary\x00data"
    head_b64 = base64.b64encode(head.encode("utf-8", errors="surrogateescape")).decode("ascii")
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": f"1024\n{head_b64}\n\n0\n",
        "stderr": "",
    }
    result = fops.read("/tmp/blob.bin", machine="dev")
    assert result["status"] == "binary"


def test_read_image_returns_image_hint(fops, backend):
    # Image short-circuit: only the size line is needed (script skips
    # the rest because size <= max and path is detected as image before
    # parsing the head section).
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(
            file_size=4096, content="ignored", total_lines=0, head="ignored"
        ),
        "stderr": "",
    }
    result = fops.read("/tmp/pic.png", machine="dev")
    assert result["status"] == "image"


# ---- write ----


def test_write_size_gate_too_large(fops, backend, monkeypatch):
    """write() refuses content over write_max_file_size (default 100 KB)."""
    from sandbox_mcp import file_operations as fo

    monkeypatch.setattr(fo, "_files_cfg", lambda: type("Cfg", (), {"write_max_file_size": 10})())
    result = fops.write("/tmp/x.txt", "0123456789A", machine="dev")
    assert result["status"] == "too_large"
    assert result["max_file_size"] == 10
    backend.write_file.assert_not_called()


def test_write_size_gate_respects_max_size_override(fops, backend, monkeypatch):
    """write() honours an explicit max_size (used by patch with 1 MB)."""
    from sandbox_mcp import file_operations as fo

    monkeypatch.setattr(fo, "_files_cfg", lambda: type("Cfg", (), {"write_max_file_size": 10})())
    backend.write_file.return_value = {"status": "ok", "bytes_written": 11}
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _cat_bytes("0123456789A\n"),
        "stderr": "",
    }
    result = fops.write("/tmp/x.txt", "0123456789A", machine="dev", max_size=102400)
    assert result["status"] == "ok"


def test_write_fails_on_invalid_json_content(fops, backend):
    result = fops.write("/tmp/x.json", "{this is not json", machine="dev")
    assert result["status"] == "error"
    assert result["stage"] == "lint_pre_write"
    assert "Refusing" in result["error"]


def test_write_succeeds_on_valid_json(fops, backend):
    backend.write_file.return_value = {"status": "ok", "bytes_written": 8}
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _cat_bytes('{"a": 1}\n'),
        "stderr": "",
    }  # verify
    result = fops.write("/tmp/x.json", '{"a": 1}\n', machine="dev")
    assert result["status"] == "ok"
    assert result["bytes_written"] == 8


def test_write_atomic_write_calls_backend_write_file(fops, backend):
    """The write path uses backend.write_file, not exec_oneoff, for content."""
    backend.write_file.return_value = {"status": "ok", "bytes_written": 6}
    # exec_oneoff is called once: post-write verify (cat).  ``cat_command``
    # outputs base64 of raw bytes — Python decodes.
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _cat_bytes("hello\n"),
        "stderr": "",
    }  # verify
    fops.write("/tmp/x.txt", "hello\n", machine="dev")
    backend.write_file.assert_called_once()
    call_args = backend.write_file.call_args
    assert call_args.args[0] == "dev"
    assert call_args.args[1] == "/tmp/x.txt"
    assert call_args.args[2] == b"hello\n"


def test_write_normalises_to_utf8_lf_no_bom(fops, backend):
    """write() always emits UTF-8 LF, no BOM, regardless of input."""
    backend.write_file.return_value = {"status": "ok"}
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _cat_bytes("你好\n"),
        "stderr": "",
    }
    fops.write("/tmp/x.txt", "你好", machine="dev")
    write_bytes = backend.write_file.call_args.args[2]
    assert write_bytes == "你好\n".encode()  # no BOM, LF


def test_write_strips_crlf_and_trailing_newline(fops, backend):
    """write() rewrites CRLF source as LF; strips trailing newline."""
    backend.write_file.return_value = {"status": "ok"}
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _b64(b"line1\nline2\n"),
        "stderr": "",
    }
    fops.write("/tmp/x.txt", "line1\r\nline2\r\n", machine="dev")
    write_bytes = backend.write_file.call_args.args[2]
    assert write_bytes == b"line1\nline2\n"


def test_write_post_write_verify_detects_mismatch(fops, backend):
    backend.write_file.return_value = {"status": "ok", "bytes_written": 9}
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _cat_bytes("WRONG\n"),
        "stderr": "",
    }
    result = fops.write("/tmp/x.txt", "expected\n", machine="dev")
    assert result["status"] == "error"
    assert result["stage"] == "verify"


# ---- patch ----


def _patch_setup(backend, initial_file, post_file):
    """Configure a backend to return ``initial_file`` on cat, succeed on
    write_file, and return ``post_file`` on the post-write verify cat.

    ``cat_command`` outputs base64 of raw file bytes (per-provider).
    """
    backend.exec_oneoff.side_effect = [
        # initial cat
        {"exit_code": 0, "output": _cat_bytes(initial_file), "stderr": ""},
        # post-write verify cat
        {"exit_code": 0, "output": _cat_bytes(post_file), "stderr": ""},
    ]
    backend.write_file.return_value = {"status": "ok"}


def test_patch_replace_mode_replaces_unique_string(fops, backend):
    initial = "alpha\nbeta\ngamma\n"
    _patch_setup(backend, initial, "alpha\nBETA\ngamma\n")
    result = fops.patch(
        mode="replace", machine="dev", path="/tmp/x.txt", old_string="beta", new_string="BETA"
    )
    assert result["status"] == "ok"
    assert result["matches"] == 1


def test_patch_replace_mode_returns_diff(fops, backend):
    initial = "a\nb\nc\n"
    _patch_setup(backend, initial, "a\nB\nc\n")
    result = fops.patch(
        mode="replace", machine="dev", path="/tmp/x.txt", old_string="b", new_string="B"
    )
    assert "diff" in result
    assert "-b" in result["diff"]
    assert "+B" in result["diff"]


def test_patch_replace_mode_rejects_multiple_matches(fops, backend):
    initial = "x\nx\nx\n"
    _patch_setup(backend, initial, initial)
    result = fops.patch(
        mode="replace", machine="dev", path="/tmp/x.txt", old_string="x", new_string="y"
    )
    assert result["status"] == "error"
    assert "Multiple matches" in result["error"]


def test_patch_replace_mode_fuzzy_match(fops, backend):
    initial = "hello world\n"
    _patch_setup(backend, initial, initial)
    result = fops.patch(
        mode="replace",
        machine="dev",
        path="/tmp/x.txt",
        old_string="helo world",
        new_string="hello world",
        replace_all=False,
    )
    assert result["status"] == "ok"
    assert result["fuzzy"] is True


def test_patch_replace_mode_normalizes_crlf(fops, backend):
    """A patch sent with LF matches against CRLF on disk; output is
    normalised to LF no BOM (unified write() format)."""
    initial = "alpha\r\nbeta\r\ngamma\r\n"
    _patch_setup(backend, initial, "alpha\nBETA\ngamma\n")
    result = fops.patch(
        mode="replace", machine="dev", path="/tmp/x.txt", old_string="beta", new_string="BETA"
    )
    assert result["status"] == "ok"
    # Verify the bytes handed to write_file are LF-normalised.
    write_bytes = backend.write_file.call_args.args[2]
    assert b"\r\n" not in write_bytes
    assert write_bytes == b"alpha\nBETA\ngamma\n"


def test_patch_apply_mode_empty(fops, backend):
    """Empty patch text → error."""
    result = fops.patch(mode="patch", machine="dev", patch="")
    assert result["status"] == "error"
    assert "empty" in result["error"]


def test_patch_apply_mode_no_hunks(fops, backend):
    """Patch with file headers but no hunks → error."""
    result = fops.patch(mode="patch", machine="dev", patch="--- a/x\n+++ b/x\n")
    assert result["status"] == "error"
    assert any("no hunks" in f.get("error", "") for f in result.get("files", []))


def test_patch_apply_mode_applies_hunks_in_python(fops, backend):
    """Full mode='patch' round-trip with Python-side diff parser.

    No external ``patch`` binary is invoked — the Python parser
    reads the file (via the shared read pipeline), applies hunks,
    and writes back through write() as UTF-8 LF no BOM.
    """
    initial = "alpha\nbeta\ngamma\n"
    patch_text = "--- a/foo.txt\n+++ b/foo.txt\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
    _patch_setup(backend, initial, "alpha\nBETA\ngamma\n")
    result = fops.patch(mode="patch", machine="dev", patch=patch_text)
    assert result["status"] == "ok"
    # The bytes handed to write_file are the patched content, UTF-8 LF
    # no BOM (write() adds the canonical trailing newline).
    write_bytes = backend.write_file.call_args.args[2]
    assert write_bytes == b"alpha\nBETA\ngamma\n"


def test_patch_apply_mode_refuses_deletion(fops, backend):
    """Patches that delete a file are refused (sandbox-mcp never deletes)."""
    patch_text = "--- a/foo.txt\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-alpha\n-beta\n-gamma\n"
    result = fops.patch(mode="patch", machine="dev", patch=patch_text)
    assert result["status"] == "error"
    assert any("delete" in f.get("error", "") for f in result.get("files", []))


def test_patch_apply_mode_hunks_dont_match(fops, backend):
    """Hunks that don't match the on-disk content surface a clear error."""
    initial = "real content\n"
    patch_text = "--- a/foo.txt\n+++ b/foo.txt\n@@ -1 +1 @@\n-something else\n+new content\n"
    backend.exec_oneoff.side_effect = [
        {"exit_code": 0, "output": _cat_bytes(initial), "stderr": ""}
    ]
    result = fops.patch(mode="patch", machine="dev", patch=patch_text)
    assert result["status"] == "error"
    assert any("mismatch" in f.get("error", "") for f in result.get("files", []))


def test_patch_apply_mode_refuses_too_large_file(fops, backend, monkeypatch):
    """patch() refuses files over max_file_size (1 MB) instead of reading them."""
    from sandbox_mcp import file_operations as fo

    monkeypatch.setattr(fo, "_files_cfg", lambda: type("Cfg", (), {"max_file_size": 4})())
    patch_text = "--- a/foo.txt\n+++ b/foo.txt\n@@ -1 +1 @@\n-a\n+b\n"
    backend.exec_oneoff.side_effect = [
        {"exit_code": 0, "output": _b64(b"abcde\n"), "stderr": ""}  # 6 bytes > 4
    ]
    result = fops.patch(mode="patch", machine="dev", patch=patch_text)
    assert result["status"] == "error"
    assert any("max_file_size" in f.get("error", "") for f in result.get("files", []))
    backend.write_file.assert_not_called()


def test_patch_replace_mode_refuses_too_large_file(fops, backend, monkeypatch):
    """patch(mode=replace) refuses files over max_file_size (1 MB)."""
    from sandbox_mcp import file_operations as fo

    monkeypatch.setattr(fo, "_files_cfg", lambda: type("Cfg", (), {"max_file_size": 4})())
    backend.exec_oneoff.side_effect = [
        {"exit_code": 0, "output": _b64(b"abcde\n"), "stderr": ""}  # 6 bytes > 4
    ]
    result = fops.patch(
        mode="replace", machine="dev", path="/tmp/foo.txt", old_string="a", new_string="z"
    )
    assert result["status"] == "too_large"
    backend.write_file.assert_not_called()


def test_patch_apply_mode_handles_multiple_files(fops, backend):
    """One patch text with multiple file diffs applies all of them."""
    patch_text = (
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1 +1 @@\n"
        "-old-a\n"
        "+new-a\n"
        "--- a/b.txt\n"
        "+++ b/b.txt\n"
        "@@ -1 +1 @@\n"
        "-old-b\n"
        "+new-b\n"
    )
    backend.write_file.return_value = {"status": "ok"}
    # exec_oneoff is called once per file (read) plus once per write()
    # post-write verification.
    backend.exec_oneoff.side_effect = [
        {"exit_code": 0, "output": _cat_bytes("old-a\n"), "stderr": ""},
        {"exit_code": 0, "output": _cat_bytes("new-a\n"), "stderr": ""},
        {"exit_code": 0, "output": _cat_bytes("old-b\n"), "stderr": ""},
        {"exit_code": 0, "output": _cat_bytes("new-b\n"), "stderr": ""},
    ]
    result = fops.patch(mode="patch", machine="dev", patch=patch_text)
    assert result["status"] == "ok"
    assert len(result["files"]) == 2
    assert {f["path"] for f in result["files"]} == {"a.txt", "b.txt"}


# ---- search ----


def test_search_content_returns_matching_lines(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": "/tmp/x.txt:3:foo bar\n/tmp/y.txt:7:baz foo\n",
        "stderr": "",
    }
    result = fops.search("foo", machine="dev", search_type="content")
    assert result["status"] == "ok"
    assert len(result["results"]) == 2
    assert result["results"][0]["line"] == 3
    assert result["results"][0]["path"] == "/tmp/x.txt"


def test_search_files_mode_uses_rg(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": "/tmp/a.py\n/tmp/b.py\n",
        "stderr": "",
    }
    result = fops.search("*.py", machine="dev", search_type="files")
    assert result["status"] == "ok"
    assert result["results"] == ["/tmp/a.py", "/tmp/b.py"]
    # The actual command must use rg --files, not find.
    cmd = backend.exec_oneoff.call_args.args[1]
    assert "rg --files" in cmd
    assert "set -o pipefail" in cmd


def test_search_limit_truncates_results(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": "\n".join(f"/tmp/f{i}.py" for i in range(10)) + "\n",
        "stderr": "",
    }
    result = fops.search("*.py", machine="dev", search_type="files", limit=3)
    assert len(result["results"]) == 3


def test_search_content_warns_on_newline_regex(fops, backend):
    backend.exec_oneoff.return_value = {"exit_code": 0, "output": "", "stderr": ""}
    result = fops.search("foo\\nbar", machine="dev", search_type="content")
    assert result.get("warning") is not None
    assert "line-oriented" in result["warning"]


def test_search_separates_rg_diagnostics(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": "/tmp/x.txt:3:hit\nrg: permission denied reading /tmp/y.txt\n",
        "stderr": "",
    }
    result = fops.search("hit", machine="dev", search_type="content")
    assert len(result["results"]) == 1
    assert "permission denied" in (result["diagnostics"] or "")


def test_search_rejects_unknown_search_type(fops, backend):
    result = fops.search("foo", machine="dev", search_type="bogus")
    assert result["status"] == "error"


def test_search_files_returns_rg_install_hint_on_windows(fops, backend):
    """When ``rg`` is missing on Windows, surface an error_kind + install hint."""
    backend.exec_oneoff.return_value = {
        "exit_code": 9009,
        "output": (
            "rg : The term 'rg' is not recognized as the name of a cmdlet, "
            "function, script file, or operable program.\n"
        ),
        "stderr": "",
    }
    result = fops.search("*.py", machine="dev", search_type="files")
    assert result["status"] == "error"
    assert result["error_kind"] == "rg_not_installed"
    assert "ripgrep" in result["hint"]
    assert "winget" in result["hint"]
    assert result["results"] == []


def test_search_content_returns_rg_install_hint_on_windows(fops, backend):
    backend.exec_oneoff.return_value = {
        "exit_code": 9009,
        "output": "",
        "stderr": "rg : The term 'rg' is not recognized as the name of a cmdlet.",
    }
    result = fops.search("foo", machine="dev", search_type="content")
    assert result["status"] == "error"
    assert result["error_kind"] == "rg_not_installed"
    assert "ripgrep" in result["hint"]
    assert result["results"] == []


def test_search_files_returns_rg_install_hint_on_linux(fops, backend):
    """Same detection works for bash when rg is missing (exit 127)."""
    backend.exec_oneoff.return_value = {
        "exit_code": 127,
        "output": "",
        "stderr": "bash: rg: command not found",
    }
    result = fops.search("*.py", machine="dev", search_type="files")
    assert result["status"] == "error"
    assert result["error_kind"] == "rg_not_installed"
    assert "ripgrep" in result["hint"]


def test_search_does_not_treat_genuine_rg_error_as_missing(fops, backend):
    """A real rg error (no matches with non-zero exit) must not trigger the hint."""
    backend.exec_oneoff.return_value = {
        "exit_code": 1,
        "output": "",
        "stderr": "",
    }
    result = fops.search("missing", machine="dev", search_type="files")
    assert result["status"] == "ok"
    assert result["results"] == []
    assert "error_kind" not in result


def test_search_detects_rg_missing_when_pipeline_exit_code_masks_it(fops, backend):
    """PowerShell ``rg ... 2>&1 | Select-Object`` returns exit_code=0 even
    when ``rg`` is missing; the detector must rely on the error text only."""
    backend.exec_oneoff.return_value = {
        "exit_code": 0,  # masked by Select-Object
        "output": (
            "rg : The term 'rg' is not recognized as the name of a cmdlet, "
            "function, script file, or operable program.\n"
        ),
        "stderr": "",
    }
    result = fops.search("*.py", machine="dev", search_type="files")
    assert result["status"] == "error"
    assert result["error_kind"] == "rg_not_installed"


def test_search_detects_rg_missing_with_chinese_powershell_error(fops, backend):
    """Chinese Windows PowerShell emits the error in stderr via CLIXML."""
    backend.exec_oneoff.return_value = {
        "exit_code": 1,
        "output": "",
        "stderr": (
            '<# CLIXML ...><S S="Error">rg : 无法将\nrg 项识别为 cmdlet、'
            "函数、脚本文件或可运行程序的名称</S></Objs>"
        ),
    }
    result = fops.search("*.py", machine="dev", search_type="files")
    assert result["status"] == "error"
    assert result["error_kind"] == "rg_not_installed"


# ---- encoding detection ----


def test_decode_file_bytes_utf8_no_bom(fops):
    """Pure UTF-8 without BOM is detected via strict decode."""
    from sandbox_mcp.file_operations import _decode_file_bytes

    text, name = _decode_file_bytes("hello 世界\n".encode())
    assert text == "hello 世界\n"
    assert name == "utf-8"


def test_decode_file_bytes_utf8_with_bom_strips_bom(fops):
    """UTF-8 BOM is detected and stripped from the returned text."""
    from sandbox_mcp.file_operations import _decode_file_bytes

    raw = "\ufeffhello".encode("utf-8")  # writes EF BB BF + 'hello'
    assert raw.startswith(b"\xef\xbb\xbf")
    text, name = _decode_file_bytes(raw)
    assert text == "hello"
    assert name == "utf-8"


def test_decode_file_bytes_gbk_fallback(fops):
    """Chinese-Windows GBK file (no BOM, not valid UTF-8) decodes via GBK."""
    from sandbox_mcp.file_operations import _decode_file_bytes

    # "你好世界" in GBK is C4 E3 BA C3 CA C0 BD E7 — NOT valid UTF-8.
    gbk_bytes = "你好世界".encode("gbk")
    with pytest.raises(UnicodeDecodeError):
        gbk_bytes.decode("utf-8")  # sanity: invalid UTF-8
    text, name = _decode_file_bytes(gbk_bytes)
    assert text == "你好世界"
    assert name == "gbk"


def test_decode_file_bytes_utf16_le_bom(fops):
    """UTF-16 LE files with BOM are decoded as UTF-16 LE."""
    from sandbox_mcp.file_operations import _decode_file_bytes

    # Manually prepend the UTF-16 LE BOM (Python's utf-16-le codec
    # does NOT add it automatically).
    raw = b"\xff\xfe" + "hi".encode("utf-16-le")
    text, name = _decode_file_bytes(raw)
    assert text == "hi"
    assert name == "utf-16-le"


def test_decode_file_bytes_mixed_utf8_returns_utf8(fops):
    """Mixed ASCII + Chinese in UTF-8 (no BOM) is decoded as utf-8."""
    from sandbox_mcp.file_operations import _decode_file_bytes

    text, name = _decode_file_bytes(b"abc \xe4\xb8\xad def")
    assert text == "abc 中 def"
    assert name == "utf-8"


def test_read_reports_file_encoding_for_utf8(fops, backend):
    """read() includes ``file_encoding`` in the result for transparency."""
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": _combined_read_output(file_size=12, content="hello\n", total_lines=1),
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev")
    assert result["status"] == "ok"
    assert result["file_encoding"] == "utf-8"


def test_read_reports_file_encoding_for_gbk(fops, backend):
    """read() correctly decodes a GBK file and reports the encoding."""
    import base64

    gbk_bytes = "你好世界\n".encode("gbk")
    head = gbk_bytes[: min(len(gbk_bytes), 4096)]
    head_b64 = base64.b64encode(head).decode("ascii")
    content_b64 = base64.b64encode(gbk_bytes).decode("ascii")
    backend.exec_oneoff.return_value = {
        "exit_code": 0,
        "output": f"{len(gbk_bytes)}\n{head_b64}\n{content_b64}\n2\n",
        "stderr": "",
    }
    result = fops.read("/tmp/x.txt", machine="dev")
    assert result["status"] == "ok"
    assert result["file_encoding"] == "gbk"
    # The displayed text should be the original Chinese, not garbled.
    assert "你好世界" in result["output"]


# ---- unified-diff parser ----


def test_parse_unified_diff_single_file_single_hunk():
    from sandbox_mcp.file_operations import _parse_unified_diff

    patch = "--- a/foo.txt\n+++ b/foo.txt\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
    files = _parse_unified_diff(patch)
    assert len(files) == 1
    fd = files[0]
    assert fd.old_path == "foo.txt"
    assert fd.new_path == "foo.txt"
    assert fd.is_new_file is False
    assert fd.is_deleted_file is False
    assert len(fd.hunks) == 1
    hunk = fd.hunks[0]
    assert hunk.old_start == 1
    assert hunk.old_count == 3
    assert hunk.new_start == 1
    assert hunk.new_count == 3
    ops = [op for op, _ in hunk.lines]
    assert ops == [" ", "-", "+", " "]


def test_parse_unified_diff_strips_a_b_prefix():
    """git-style 'a/' / 'b/' prefixes must be stripped from the path."""
    from sandbox_mcp.file_operations import _parse_unified_diff

    files = _parse_unified_diff(
        "--- a/path/with/slashes.txt\n+++ b/path/with/slashes.txt\n@@ -1 +1 @@\n-old\n+new\n"
    )
    assert files[0].old_path == "path/with/slashes.txt"
    assert files[0].new_path == "path/with/slashes.txt"


def test_parse_unified_diff_detects_new_file():
    """``--- /dev/null`` marks the diff as a new-file creation."""
    from sandbox_mcp.file_operations import _parse_unified_diff

    files = _parse_unified_diff(
        "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+line one\n+line two\n"
    )
    assert files[0].is_new_file is True
    assert files[0].is_deleted_file is False


def test_parse_unified_diff_detects_deleted_file():
    """``+++ /dev/null`` marks the diff as a deletion."""
    from sandbox_mcp.file_operations import _parse_unified_diff

    files = _parse_unified_diff("--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n")
    assert files[0].is_deleted_file is True
    assert files[0].is_new_file is False


def test_parse_unified_diff_multiple_files():
    from sandbox_mcp.file_operations import _parse_unified_diff

    patch = (
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1 +1 @@\n"
        "-old-a\n"
        "+new-a\n"
        "--- a/b.txt\n"
        "+++ b/b.txt\n"
        "@@ -1 +1 @@\n"
        "-old-b\n"
        "+new-b\n"
    )
    files = _parse_unified_diff(patch)
    assert [f.old_path for f in files] == ["a.txt", "b.txt"]


def test_parse_unified_diff_multiple_hunks_per_file():
    from sandbox_mcp.file_operations import _parse_unified_diff

    patch = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+A\n@@ -10 +10 @@\n-j\n+J\n"
    files = _parse_unified_diff(patch)
    assert len(files) == 1
    assert len(files[0].hunks) == 2
    assert files[0].hunks[0].old_start == 1
    assert files[0].hunks[1].old_start == 10


def test_apply_hunks_replaces_match():
    from sandbox_mcp.file_operations import _apply_hunks_to_lines, _DiffHunk

    old = ["alpha", "beta", "gamma"]
    hunks = (
        _DiffHunk(
            old_start=2,
            old_count=1,
            new_start=2,
            new_count=1,
            lines=[("-", "beta"), ("+", "BETA")],
        ),
    )
    assert _apply_hunks_to_lines(old, hunks) == ["alpha", "BETA", "gamma"]


def test_apply_hunks_inserts_lines():
    from sandbox_mcp.file_operations import _apply_hunks_to_lines, _DiffHunk

    old = ["alpha", "gamma"]
    hunks = (
        _DiffHunk(
            old_start=1,
            old_count=1,
            new_start=1,
            new_count=2,
            lines=[(" ", "alpha"), ("+", "beta")],
        ),
    )
    assert _apply_hunks_to_lines(old, hunks) == ["alpha", "beta", "gamma"]


def test_apply_hunks_deletes_lines():
    from sandbox_mcp.file_operations import _apply_hunks_to_lines, _DiffHunk

    old = ["alpha", "beta", "gamma"]
    hunks = (
        _DiffHunk(
            old_start=2,
            old_count=1,
            new_start=2,
            new_count=0,
            lines=[("-", "beta")],
        ),
    )
    assert _apply_hunks_to_lines(old, hunks) == ["alpha", "gamma"]


def test_apply_hunks_context_mismatch_raises():
    from sandbox_mcp.file_operations import _apply_hunks_to_lines, _DiffHunk

    old = ["alpha", "WRONG"]
    hunks = (
        _DiffHunk(
            old_start=2,
            old_count=1,
            new_start=2,
            new_count=1,
            lines=[("-", "beta"), ("+", "BETA")],
        ),
    )
    with pytest.raises(ValueError, match="mismatch"):
        _apply_hunks_to_lines(old, hunks)

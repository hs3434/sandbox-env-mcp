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

"""File operations executed via a backend's one-off shell commands.

Design notes (see audit/permissions section of the design spec):

* All shell arguments are quoted via :func:`shlex.quote`.
* File contents ride through **stdin over a base64 pipe** rather than a
  heredoc, so arbitrary user content cannot collide with a delimiter
  marker.
* Writes are **atomic**: content is staged into a temp file in the same
  directory and then ``mv -f`` over the target. A crash between the two
  steps leaves the original file intact.
* In-process linters (Python ``ast``, ``json``, optional ``yaml``/``toml``)
  validate candidate content before any bytes touch disk for structured
  formats where "doesn't parse" always means "corrupt".
* Post-write verification re-reads the file and confirms the intended
  bytes actually landed. Catches backend-specific persistence failures
  (truncated pipe, race with another process) that would otherwise
  return success-with-unchanged-disk.
* Writes normalise on-disk format to UTF-8 LF no BOM regardless of
  what was there before, so every file written through this tool has
  a predictable canonical form. Use file_read + manual diff/patch
  (or git) if you need surgical, format-preserving edits.
* Read sizes are bounded so a 100 MB log does not blow the model's
  context window in one shot.
"""

from __future__ import annotations

import base64
import difflib
import json as _json
import os
import re
from dataclasses import dataclass

from sandbox_mcp.config import load as _load_config
from sandbox_mcp.safety import check_path_safety
from sandbox_mcp.shell_provider import ShellProvider
from sandbox_mcp.shell_providers.bash_provider import BashShellProvider

LINE_FMT = "{n}|{line}"


def _files_cfg():
    return _load_config().files


# Extensions where we have a fast in-process linter and a failed parse
# always means corruption (not a style nit). These get a fail-closed
# pre-write gate. Python is intentionally NOT here: the codebase uses
# ``*.py`` for arbitrary stand-in fixtures (see hermes-agent's
# ``_FAIL_CLOSED_INPROC_EXTS`` rationale).
_FAIL_CLOSED_INPROC_EXTS = frozenset({".json", ".yaml", ".yml", ".toml"})


def _detect_line_ending(text: str) -> str:
    """Return the dominant line ending in ``text``: ``\\r\\n`` or ``\\n``."""
    return "\r\n" if "\r\n" in text else "\n"


def _normalize_line_endings(text: str, ending: str) -> str:
    """Convert all line endings in ``text`` to ``ending``."""
    if ending == "\n":
        return text.replace("\r\n", "\n")
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _has_bom(text: str) -> bool:
    return text.startswith("\ufeff")


def _strip_bom(text: str) -> tuple[str, bool]:
    if text.startswith("\ufeff"):
        return text[1:], True
    return text, False


_ENCODING_BOMS = (
    b"\xef\xbb\xbf",  # UTF-8
    b"\xff\xfe",  # UTF-16 LE
    b"\xfe\xff",  # UTF-16 BE
)


def _has_bom_bytes(raw: bytes) -> bool:
    """Whether ``raw`` starts with any text-encoding BOM."""
    return any(raw.startswith(bom) for bom in _ENCODING_BOMS)


def _decode_file_bytes(raw: bytes) -> tuple[str, str]:
    """Decode raw file bytes, auto-detecting the encoding.

    Returns ``(text, encoding_name)``.  The decoder tries, in order:

    1. BOM-based detection (UTF-8, UTF-16 LE, UTF-16 BE).
    2. Strict UTF-8 (succeeds for pure ASCII and valid UTF-8 with no
       non-ASCII bytes that aren't well-formed UTF-8 sequences).
    3. GBK (Chinese Windows fallback — common on Chinese-locale
       Windows where files are saved in the system codepage without
       a BOM).
    4. UTF-8 with ``errors='replace'`` (last resort; never raises).

    The decoder intentionally does NOT touch UTF-16 text after BOM
    stripping.  UTF-16 is rare for files edited through sandbox-mcp,
    but tools that produce them (e.g. some Windows editors) should
    still decode correctly.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8"
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le"), "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be"), "utf-16-be"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk"), "gbk"
    except UnicodeDecodeError:
        pass
    return raw.decode("utf-8", errors="replace"), "utf-8"


_TERMINAL_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _strip_terminal_fence_leaks(text: str) -> str:
    """Strip terminal escape sequences that leak into captured stdout."""
    # Remove CSI sequences, OSC sequences, simple color codes.
    return _TERMINAL_ESCAPE_RE.sub("", text)


def _attach_safety_advisory(result: dict, advisory: dict) -> dict:
    """Mutate ``result`` in place to add a path-safety warning if present.

    Used by every successful read/write/patch response so the agent
    sees the warning without each call site having to repeat the same
    3-line ``if advisory["warning"]: ...`` block.
    """
    if advisory.get("warning"):
        result["warning"] = advisory["warning"]
        result["safety_category"] = advisory.get("category")
    return result


# ---- In-process linters ----------------------------------------------------


def _lint_python_inproc(content: str) -> tuple[bool, str]:
    import ast

    try:
        ast.parse(content)
        return True, ""
    except SyntaxError as e:
        loc = f" (line {e.lineno}, column {e.offset})" if e.lineno else ""
        return False, f"{type(e).__name__}: {e.msg}{loc}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _lint_json_inproc(content: str) -> tuple[bool, str]:
    try:
        _json.loads(content)
        return True, ""
    except _json.JSONDecodeError as e:
        return False, f"JSONDecodeError: {e.msg} (line {e.lineno}, column {e.colno})"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _lint_yaml_inproc(content: str) -> tuple[bool, str]:
    try:
        import yaml
    except ImportError:
        return True, "__SKIP__"
    try:
        for _ in yaml.parse(content):
            pass
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _lint_toml_inproc(content: str) -> tuple[bool, str]:
    try:
        import tomllib  # py3.11+
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore
        except ImportError:
            return True, "__SKIP__"
    try:
        tomllib.loads(content)
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


_LINTERS_INPROC = {
    ".py": _lint_python_inproc,
    ".json": _lint_json_inproc,
    ".yaml": _lint_yaml_inproc,
    ".yml": _lint_yaml_inproc,
    ".toml": _lint_toml_inproc,
}


# ---- Binary detection ------------------------------------------------------


def _is_binary_file(path: str, sample: bytes) -> bool:
    """Combined extension + content heuristic, matching opencode's approach."""
    ext = os.path.splitext(path)[1].lower()
    binary_exts = {
        ".zip",
        ".tar",
        ".gz",
        ".exe",
        ".dll",
        ".so",
        ".class",
        ".jar",
        ".war",
        ".7z",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".bin",
        ".dat",
        ".obj",
        ".o",
        ".a",
        ".lib",
        ".wasm",
        ".pyc",
        ".pyo",
    }
    if ext in binary_exts:
        return True
    if not sample:
        return False
    # >30% non-printable bytes (excluding common whitespace) means binary.
    non_printable = sum(1 for b in sample if b == 0 or (b < 9 or (b > 13 and b < 32)))
    return non_printable / len(sample) > 0.30


def _is_image(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}


# ---- Atomic write ---------------------------------------------------------


def _atomic_write(backend, machine: str, path: str, content: bytes) -> dict:
    """Write content to the target file via the backend's write_file hook.

    For Docker, the backend uses ``put_archive`` (no shell quoting, no
    ARG_MAX). For SSH, the backend pipes base64 over stdin. The backend
    is responsible for atomicity (staging a temp file then ``mv``-ing
    into place).
    """
    return backend.write_file(machine, path, content)


# ---- Unified diff ----------------------------------------------------------


def _unified_diff(old: str, new: str, filename: str) -> str:
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{filename}",
            tofile=f"b/{filename}",
        )
    )


@dataclass(frozen=True)
class _DiffHunk:
    """One ``@@`` block in a unified diff.

    ``old_start`` and ``new_start`` are 1-indexed (matching unified-diff
    convention); counts default to 1 when omitted in the header.
    ``lines`` is a list of ``(op, content)`` tuples where ``op`` is
    ``' '`` (context), ``'-'`` (removed), ``'+'`` (added), or ``'\\'``
    (the "no newline at end of file" marker — treated as a no-op).
    """

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[tuple[str, str]]


@dataclass(frozen=True)
class _FileDiff:
    """One file in a unified diff: paths + hunks + new/delete flags."""

    old_path: str
    new_path: str
    is_new_file: bool  # old is /dev/null
    is_deleted_file: bool  # new is /dev/null
    hunks: tuple[_DiffHunk, ...]


_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _parse_unified_diff(patch_text: str) -> list[_FileDiff]:
    """Parse a unified diff into per-file hunks.

    Handles the agent-typical case: ``--- a/path``, ``+++ b/path``,
    one or more ``@@`` hunks with `` `` / ``-`` / ``+`` lines.  File
    creation uses ``--- /dev/null``; deletion uses ``+++ /dev/null``.
    The ``a/`` and ``b/`` prefixes common to ``git diff`` output are
    stripped.

    Lines that can't be parsed are silently skipped (the worst case
    is a partial apply, which the per-file apply step will surface as
    a "hunks don't match" error).
    """
    files: list[_FileDiff] = []
    cur_file: _FileDiff | None = None
    cur_hunks: list[_DiffHunk] | None = None

    def _flush() -> None:
        nonlocal cur_file, cur_hunks
        if cur_file is not None:
            files.append(
                _FileDiff(
                    old_path=cur_file.old_path,
                    new_path=cur_file.new_path,
                    is_new_file=cur_file.is_new_file,
                    is_deleted_file=cur_file.is_deleted_file,
                    hunks=tuple(cur_hunks or ()),
                )
            )
        cur_file = None
        cur_hunks = None

    for line in patch_text.splitlines():
        if line.startswith("--- "):
            _flush()
            old_path = line[4:].split("\t", 1)[0]
            if old_path.startswith("a/"):
                old_path = old_path[2:]
            cur_file = _FileDiff(
                old_path=old_path,
                new_path="",
                is_new_file=False,
                is_deleted_file=False,
                hunks=(),
            )
            cur_hunks = []
        elif line.startswith("+++ ") and cur_file is not None:
            new_path = line[4:].split("\t", 1)[0]
            if new_path.startswith("b/"):
                new_path = new_path[2:]
            cur_file = _FileDiff(
                old_path=cur_file.old_path,
                new_path=new_path,
                is_new_file=(cur_file.old_path == "/dev/null"),
                is_deleted_file=(new_path == "/dev/null"),
                hunks=(),
            )
        elif line.startswith("@@") and cur_hunks is not None:
            m = _HUNK_HEADER_RE.match(line)
            if not m:
                continue
            cur_hunks.append(
                _DiffHunk(
                    old_start=int(m.group(1)),
                    old_count=int(m.group(2) or 1),
                    new_start=int(m.group(3)),
                    new_count=int(m.group(4) or 1),
                    lines=[],
                )
            )
        elif cur_hunks:
            # Inside a hunk body.
            if cur_hunks:
                op = line[0] if line else ""
                if op in (" ", "-", "+"):
                    cur_hunks[-1].lines.append((op, line[1:]))
                # Lines starting with "\\" are the "no newline at end
                # of file" marker; the line content itself is the
                # previous line's terminator info, which we don't need
                # (we always normalize to LF on write).

    _flush()
    return files


def _apply_hunks_to_lines(old_lines: list[str], hunks: tuple[_DiffHunk, ...]) -> list[str]:
    """Apply ``hunks`` to ``old_lines`` (split on ``\\n``).

    Returns the new line list.  Raises :class:`ValueError` if a hunk
    doesn't match the expected old content at the expected position;
    the caller surfaces that as a patch-failure error to the agent.
    """
    out: list[str] = []
    old_idx = 0  # 0-based index into old_lines
    for hunk in hunks:
        # Skip lines until we reach hunk.old_start (1-indexed).
        target = hunk.old_start - 1
        if old_idx > target:
            # Hunk overlaps previous content. Reject the patch — the
            # caller should not pass overlapping hunks.
            raise ValueError(
                f"hunk @{hunk.old_start} overlaps with prior hunk at old line {old_idx + 1}"
            )
        while old_idx < target:
            out.append(old_lines[old_idx])
            old_idx += 1
        for op, content in hunk.lines:
            if op == " ":
                if old_idx >= len(old_lines):
                    raise ValueError(f"hunk @{hunk.old_start}: missing context line")
                if old_lines[old_idx] != content:
                    raise ValueError(
                        f"hunk @{hunk.old_start}: context mismatch at line {old_idx + 1}"
                    )
                out.append(content)
                old_idx += 1
            elif op == "-":
                if old_idx >= len(old_lines):
                    raise ValueError(f"hunk @{hunk.old_start}: missing removal line")
                if old_lines[old_idx] != content:
                    raise ValueError(
                        f"hunk @{hunk.old_start}: removal mismatch at line {old_idx + 1}"
                    )
                old_idx += 1
            elif op == "+":
                out.append(content)
    out.extend(old_lines[old_idx:])
    return out


# ---- Search helpers -------------------------------------------------------

_REGEX_NEWLINE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\n")


def _pattern_has_regex_newline(pattern: str) -> bool:
    """Detect ``\\n`` in a regex pattern that won't match across lines."""
    return "\n" in pattern or bool(_REGEX_NEWLINE_RE.search(pattern))


def _split_tool_diagnostics(output: str) -> tuple[str, str]:
    """Separate ripgrep/grep stderr diagnostics from match output.

    ripgrep diagnostics look like ``rg: <path>: <message>``. They must
    not be parsed as matches and they ARE the message on a hard error
    (exit code 2).
    """
    diagnostics: list[str] = []
    payload: list[str] = []
    for line in output.splitlines():
        if line.startswith("rg:") or line.startswith("grep:"):
            diagnostics.append(line)
        else:
            payload.append(line)
    return "\n".join(diagnostics), "\n".join(payload)


_RG_NOT_FOUND_PATTERNS = (
    "is not recognized",  # PowerShell English: "rg : The term 'rg' is not recognized..."
    "未识别",  # PowerShell Chinese: "无法将\nrg 项识别为 cmdlet"
    "项识别",  # PowerShell Chinese (shorter)
    "无法将",  # PowerShell Chinese (sentence start)
    "cannot find",  # PowerShell, CMD
    "command not found",  # bash
    "not found",  # generic
)
_RG_INSTALL_HINTS = (
    "Install ripgrep on the target machine, e.g. one of:\n"
    "  Windows:   winget install BurntSushi.ripgrep  "
    "(or: choco install ripgrep, scoop install ripgrep)\n"
    "  Linux:     apt install ripgrep / dnf install ripgrep / apk add ripgrep\n"
    "  macOS:     brew install ripgrep\n"
    "Then retry the file_search call."
)


def _detect_rg_missing(result: dict, provider: ShellProvider | None) -> dict | None:
    """Return a structured error dict if ``rg`` is not installed on the target.

    Returns ``None`` when the command produced results, succeeded, or the
    failure is unrelated to ripgrep being missing (e.g. permission denied,
    bad path, etc. — those keep their existing diagnostics flow).

    Match on combined output/stderr text alone: PowerShell pipelines
    (``rg ... 2>&1 | Select-Object -First N``) mask the exit code of the
    first command, so we cannot rely on ``exit_code`` to detect missing
    binaries there.
    """
    output = result.get("output") or ""
    stderr = result.get("stderr") or ""
    combined = (output + "\n" + stderr).lower()
    if not any(pat in combined for pat in _RG_NOT_FOUND_PATTERNS):
        return None
    is_windows = bool(provider and provider.default_shell == "powershell.exe")
    return {
        "status": "error",
        "error_kind": "rg_not_installed",
        "error": (
            "ripgrep (rg) is not installed on the target machine. "
            "file_search requires rg to be on PATH."
        ),
        "hint": _RG_INSTALL_HINTS,
        "is_windows": is_windows,
    }


# ---- Main class ------------------------------------------------------------


class FileOperations:
    """Read/write/patch/search via backend.exec_oneoff."""

    def __init__(self, backend, provider: ShellProvider | None = None):
        self._backend = backend
        self._provider = provider or BashShellProvider()

    # ---- read ----

    def read(self, path: str, machine: str, offset: int = 1, limit: int | None = None) -> dict:
        advisory = check_path_safety(path)
        cfg = _files_cfg()
        offset = max(1, int(offset))
        if limit is None:
            limit = cfg.default_read_limit
        limit = max(1, min(int(limit), cfg.max_read_limit))

        end_line = offset + limit - 1
        cmd = self._provider.file_read_command(path, offset, limit, cfg.max_file_size)
        result = self._backend.exec_oneoff(machine, cmd)
        if result.get("exit_code") == 2:
            return self._suggest_similar_files(path, machine)
        if result.get("exit_code") not in (0, None):
            return self._suggest_similar_files(path, machine)

        # Parse the structured output.  rstrip the trailing newline so
        # split() doesn't produce a phantom empty element.
        out_lines = (result.get("output") or "").rstrip("\n").split("\n")
        try:
            file_size = int(out_lines[0].strip())
        except (ValueError, IndexError):
            return self._suggest_similar_files(path, machine)

        if file_size > cfg.max_file_size:
            return {
                "status": "too_large",
                "file_size": file_size,
                "max_file_size": cfg.max_file_size,
                "hint": (
                    f"File is {file_size} bytes; exceeds the configured "
                    f"max_file_size of {cfg.max_file_size}. "
                    "Use the shell tool to inspect it directly."
                ),
            }

        # Images are out of scope for the text-mode read; caller should
        # download them via the shell tool.
        if _is_image(path):
            return {"status": "image", "hint": "Image file. Use shell to inspect (e.g. `file`)."}

        if len(out_lines) < 3:
            # Head / content section missing — shouldn't happen if
            # exit code was 0 and size was within bounds, but defensive.
            return self._suggest_similar_files(path, machine)

        # Two wire formats coexist (providers are intentionally not
        # unified here):
        #   * bash:  4 lines — size, head, SED-PAGED content, wc-l
        #             (total_lines comes from wc -l; the content is
        #             already the requested page, so no slicing needed)
        #   * powershell: 3 lines — size, head, WHOLE-FILE content
        #             (Python counts lines and slices the page itself;
        #             the shell does NOT re-decode bytes to count —
        #             that was a second decode, and PowerShell's
        #             [Text.Encoding]::Latin1 is null on .NET Framework)
        try:
            sample = base64.b64decode(out_lines[1])
            content_bytes = base64.b64decode(out_lines[2])
        except (ValueError, IndexError, Exception):
            return self._suggest_similar_files(path, machine)

        bash_wire = len(out_lines) >= 4
        total_lines: int | None
        if bash_wire:
            try:
                total_lines = int(out_lines[3].strip())
            except ValueError:
                return self._suggest_similar_files(path, machine)
        else:
            total_lines = None

        if _is_binary_file(path, sample):
            return {
                "status": "binary",
                "file_size": file_size,
                "error": "Binary file cannot be displayed as text.",
            }

        # Decode raw bytes with full encoding detection (BOM →
        # strict UTF-8 → GBK fallback).  ``_decode_file_bytes`` strips
        # any BOM internally, so the returned ``text`` never starts
        # with U+FEFF.
        text, file_encoding = _decode_file_bytes(content_bytes)
        text = _strip_terminal_fence_leaks(text)

        lines = text.split("\n")
        if lines and lines[-1] == "":
            # Trailing newline produces a phantom empty line.
            lines = lines[:-1]

        if bash_wire:
            # Content is already the requested page; number it from
            # offset (line 1 of the page == file line `offset`).
            page = lines
            assert total_lines is not None  # bash wire always sets it
        else:
            # Whole-file content: compute total lines, slice the page.
            total_lines = len(lines)
            page = lines[offset - 1 : offset - 1 + limit]

        truncated = total_lines > end_line
        hint = None
        if truncated:
            hint = (
                f"Use offset={end_line + 1} to continue reading "
                f"(showing {offset}-{end_line} of {total_lines} lines)"
            )
        elif total_lines > 0 and end_line >= total_lines:
            hint = f"(End of file - total {total_lines} lines)"

        max_line_len = cfg.max_line_length
        numbered = [
            (
                LINE_FMT.format(n=offset + i, line=line[:max_line_len])
                + ("... [truncated]" if len(line) > max_line_len else "")
            )
            for i, line in enumerate(page)
        ]
        result = {
            "status": "ok",
            "path": path,
            "offset": offset,
            "limit": limit,
            "total_lines": total_lines,
            "truncated": truncated,
            "hint": hint,
            "output": "\n".join(numbered) + ("\n" if numbered else ""),
            "file_encoding": file_encoding,
        }

        _attach_safety_advisory(result, advisory)
        return result

    def _suggest_similar_files(self, path: str, machine: str) -> dict:
        """Return a not_found result with up to 5 similar files."""
        dirname = os.path.dirname(path) or "."
        basename = os.path.basename(path)
        ls_cmd = self._provider.list_dir_command(dirname)
        ls_result = self._backend.exec_oneoff(machine, ls_cmd)
        candidates: list[str] = []
        if ls_result.get("exit_code") == 0 and ls_result.get("output"):
            lower_q = basename.lower()
            for entry in (ls_result["output"] or "").splitlines():
                entry = entry.strip()
                if not entry:
                    continue
                le = entry.lower()
                if lower_q and (lower_q in le or le in lower_q or le.startswith(lower_q[:3])):
                    candidates.append(os.path.join(dirname, entry))
            candidates = candidates[:5]
        return {"status": "not_found", "path": path, "suggestions": candidates}

    # ---- write ----

    def write(
        self,
        path: str,
        content: str,
        machine: str,
        max_size: int | None = None,
    ) -> dict:
        """Overwrite ``path`` with ``content`` as UTF-8 LF, no BOM.

        This is intentionally a *raw overwrite*: no probing of the
        existing file, no preservation of its BOM, no normalisation of
        its line endings.  Every file written via this tool ends up as
        the same canonical form (``UTF-8, LF, no BOM``) regardless of
        what was there before, which keeps the on-disk format
        predictable for agents and downstream tools (git diff stays
        minimal, editors that key off BOM behave consistently, etc.).

        ``max_size`` defaults to ``[files] write_max_file_size``
        (100 KB) for direct file_write calls.  ``patch()`` passes
        ``[files] max_file_size`` (1 MB) instead: it already read the
        whole file under the larger cap, so refusing to write it back
        would be inconsistent.

        If the on-disk format matters for a given file (e.g. editing a
        CRLF PowerShell script and keeping CRLF), use ``file_patch``
        instead, which does string-replacement without rewriting the
        rest of the file.
        """
        advisory = check_path_safety(path)
        ext = os.path.splitext(path)[1].lower()

        # Size gate before any I/O.  Compute the exact bytes we'd write
        # (same canonicalisation as below) so the limit applies to what
        # actually lands on disk.
        normalised = content.replace("\r\n", "\n")
        if normalised and not normalised.endswith("\n"):
            normalised += "\n"
        write_bytes = normalised.encode("utf-8")
        limit = _files_cfg().write_max_file_size if max_size is None else max_size
        if len(write_bytes) > limit:
            return {
                "status": "too_large",
                "path": path,
                "file_size": len(write_bytes),
                "max_file_size": limit,
                "hint": (
                    f"Write is {len(write_bytes)} bytes; exceeds the "
                    f"configured limit of {limit}. File was NOT created "
                    "or modified. Use the shell tool for larger files."
                ),
            }

        # Pre-write fail-closed gate for structured formats.  Lints the
        # raw ``content`` so a malformed BOM-laden file does not produce
        # a spurious parse error from the post-write check.
        linter = _LINTERS_INPROC.get(ext) if ext in _FAIL_CLOSED_INPROC_EXTS else None
        if linter is not None:
            ok, err = linter(content)
            if not ok and err != "__SKIP__":
                return {
                    "status": "error",
                    "stage": "lint_pre_write",
                    "error": (
                        f"Refusing to write '{path}': candidate content "
                        f"fails {ext} syntax validation ({err}). "
                        "File was NOT created or modified."
                    ),
                }

        # UTF-8, LF, no BOM, exactly one trailing newline (POSIX text-file
        # convention).  ``normalised``/``write_bytes`` were already computed
        # above for the size gate; reuse them here.
        # Backend.write_file handles atomicity and transport
        # (Docker's put_archive, or base64-over-stdin for SSH).
        write_result = _atomic_write(self._backend, machine, path, write_bytes)
        if write_result.get("status") != "ok":
            return {
                "status": "error",
                "stage": "write",
                "error": (
                    write_result.get("error")
                    or write_result.get("stderr")
                    or write_result.get("output")
                    or "atomic write failed"
                ),
            }

        # Post-write verification: re-read and compare to intended.
        verify = self._backend.exec_oneoff(machine, self._provider.cat_command(path))
        if verify.get("exit_code") not in (0, None):
            return {
                "status": "error",
                "stage": "verify",
                "error": "could not re-read file after write",
            }
        # ``cat_command`` returns base64 of raw bytes; decode via the
        # same encoding pipeline so the comparison isn't tripped up by
        # GBK-vs-UTF-8 mismatch on the verify path.
        verify_raw = base64.b64decode(verify.get("output") or "")
        actual, _enc = _decode_file_bytes(verify_raw)
        # Normalise both sides: LF, no BOM, no trailing newlines.  Any
        # trailing newline the agent didn't write shouldn't fail the
        # verify round-trip.
        actual_norm = actual.replace("\r\n", "\n").rstrip("\n")
        expected_norm = content.replace("\r\n", "\n").rstrip("\n")
        if actual_norm != expected_norm:
            return {
                "status": "error",
                "stage": "verify",
                "error": ("on-disk content differs from intended write; the patch did not persist"),
            }

        # Post-write lint summary for structured formats (non-blocking).
        lint_summary = None
        if linter is not None:
            ok, err = linter(content)
            lint_summary = {"ok": ok, "error": err if err != "__SKIP__" else None}

        # bytes written (returned by backend or fall back to content length)
        bytes_written = write_result.get("bytes_written", len(write_bytes))

        result = {
            "status": "ok",
            "path": path,
            "bytes_written": bytes_written,
            "lint": lint_summary,
        }
        _attach_safety_advisory(result, advisory)
        return result

    # ---- patch ----

    def patch(
        self,
        mode: str,
        machine: str,
        path: str = "",
        old_string: str = "",
        new_string: str = "",
        replace_all: bool = False,
        patch: str = "",
    ) -> dict:
        if mode == "replace":
            return self._patch_replace(machine, path, old_string, new_string, replace_all)
        if mode == "patch":
            return self._patch_apply(machine, patch)
        return {"status": "error", "error": f"Unknown patch mode: {mode}"}

    def _read_file_text(self, machine: str, path: str) -> tuple[str, str | None]:
        """Return ``(status, text)`` for ``path``'s full decoded text.

        ``status`` is ``"ok"`` (text is the LF-normalised decoded
        content), ``"not_found"`` (unreadable / missing), or
        ``"too_large"`` (bigger than ``[files] max_file_size``).  On
        non-``"ok"`` statuses ``text`` is None.

        Uses the same raw-bytes-over-base64 + encoding-detection
        pipeline as ``read()``/``cat_command``.  Line endings are
        normalised to LF so hunks written with LF match files stored
        with CRLF (the write side always emits LF anyway).
        """
        result = self._backend.exec_oneoff(machine, self._provider.cat_command(path))
        if result.get("exit_code") not in (0, None):
            return "not_found", None
        raw = base64.b64decode(result.get("output") or "")
        if len(raw) > _files_cfg().max_file_size:
            return "too_large", None
        text, _enc = _decode_file_bytes(raw)
        return "ok", text.replace("\r\n", "\n")

    def _patch_replace(
        self, machine: str, path: str, old_string: str, new_string: str, replace_all: bool
    ) -> dict:
        """Replace ``old_string`` → ``new_string`` in ``path``; rewrite
        the whole file as UTF-8 LF, no BOM.

        Mirrors ``write()``: the on-disk format is *normalised* to
        UTF-8 LF no BOM regardless of what was there before, even if
        only one line was touched.  Use ``file_read`` + ``file_write``
        if you need surgical, format-preserving edits.
        """
        advisory = check_path_safety(path)
        status, original = self._read_file_text(machine, path)
        if status == "not_found":
            return {"status": "not_found", "path": path}
        if status == "too_large":
            return {
                "status": "too_large",
                "path": path,
                "max_file_size": _files_cfg().max_file_size,
                "hint": "File exceeds max_file_size; use the shell tool to edit it.",
            }
        assert original is not None  # status == "ok"

        count = original.count(old_string)
        fuzzy = False
        if count == 0 and "\n" not in old_string:
            match = difflib.get_close_matches(old_string, original.splitlines(), n=1, cutoff=0.6)
            if match:
                old_string = match[0]
                count = original.count(old_string)
                fuzzy = True
        if count == 0:
            return {"status": "error", "error": "old_string not found"}
        if count > 1 and not replace_all:
            return {"status": "error", "error": f"Multiple matches ({count}); set replace_all=true"}
        replaced = original.replace(old_string, new_string)
        diff = _unified_diff(original, replaced, path)

        # Reuse write(): same UTF-8 LF no BOM normalisation, atomic
        # write, post-write verification and (for structured formats)
        # lint gate as a direct file_write.  Pass max_file_size (not
        # write_max_file_size) — the file was already read under the
        # larger cap above, so the write-back uses the same limit.
        write_result = self.write(path, replaced, machine, max_size=_files_cfg().max_file_size)
        if write_result.get("status") != "ok":
            return {
                "status": "error",
                "stage": write_result.get("stage", "write"),
                "error": write_result.get("error") or "patch write failed",
            }

        result = {"status": "ok", "path": path, "matches": count, "fuzzy": fuzzy, "diff": diff}
        _attach_safety_advisory(result, advisory)
        return result

    def _patch_apply(self, machine: str, patch_text: str) -> dict:
        """Apply a unified-diff ``patch_text`` to one or more files.

        The patch is parsed and applied entirely in Python — no
        dependency on the host's ``patch`` binary (which isn't
        installed on Windows by default).  Each affected file is read
        via the shared read pipeline (``_read_file_text``) and written
        back through ``write()``, so output is always the same
        canonical UTF-8 LF, no BOM form as ``file_write`` /
        ``file_patch(mode="replace")``.
        """
        if not patch_text.strip():
            return {"status": "error", "error": "patch is empty"}
        try:
            file_diffs = _parse_unified_diff(patch_text)
        except Exception as exc:
            return {"status": "error", "error": f"could not parse patch: {exc}"}
        if not file_diffs:
            return {"status": "error", "error": "patch contained no files"}

        results: list[dict] = []
        for fd in file_diffs:
            # Deletions: refuse.  Sandbox-mcp is a content-edit tool,
            # not a VCS — silently removing files would be surprising.
            if fd.is_deleted_file:
                results.append(
                    {
                        "path": fd.old_path,
                        "status": "error",
                        "error": (
                            "patch attempts to delete a file; sandbox-mcp does not delete files"
                        ),
                    }
                )
                continue

            path = fd.new_path or fd.old_path
            if not fd.hunks:
                results.append(
                    {
                        "path": path,
                        "status": "error",
                        "error": "patch contains no hunks for this file",
                    }
                )
                continue

            if fd.is_new_file:
                # New file: content is built purely from the patch's
                # "+" (and context " ") lines.
                new_lines = [
                    content for hunk in fd.hunks for op, content in hunk.lines if op in ("+", " ")
                ]
                new_text = "\n".join(new_lines)
            else:
                status, original = self._read_file_text(machine, path)
                if status == "not_found":
                    results.append(
                        {
                            "path": path,
                            "status": "error",
                            "error": f"cannot read {path} for patch",
                        }
                    )
                    continue
                if status == "too_large":
                    results.append(
                        {
                            "path": path,
                            "status": "error",
                            "error": (
                                f"{path} exceeds max_file_size; use the shell tool to edit it"
                            ),
                        }
                    )
                    continue
                assert original is not None  # status == "ok"
                old_lines = original.split("\n")
                if original.endswith("\n"):
                    old_lines = old_lines[:-1]
                try:
                    new_lines = _apply_hunks_to_lines(old_lines, fd.hunks)
                except ValueError as exc:
                    results.append({"path": path, "status": "error", "error": f"{path}: {exc}"})
                    continue
                new_text = "\n".join(new_lines)

            # Reuse write(): canonical UTF-8 LF no BOM, atomic write,
            # post-write verification, and (for structured formats) the
            # same lint gate as a direct file_write.  Pass max_file_size
            # (not write_max_file_size) — we already read the file under
            # the larger cap, so the write-back must use the same limit.
            write_result = self.write(path, new_text, machine, max_size=_files_cfg().max_file_size)
            if write_result.get("status") != "ok":
                results.append(
                    {
                        "path": path,
                        "status": "error",
                        "error": write_result.get("error") or "write failed",
                    }
                )
                continue
            results.append({"path": path, "status": "ok"})

        # Aggregate: overall ok only if every file succeeded.
        if any(r.get("status") != "ok" for r in results):
            return {
                "status": "error",
                "error": "patch failed for one or more files",
                "files": results,
            }
        return {"status": "ok", "files": results}

    # ---- search ----

    def search(
        self,
        pattern: str,
        machine: str,
        search_type: str = "content",
        path: str = ".",
        file_glob: str = "",
        limit: int | None = None,
        offset: int = 0,
        output_mode: str = "content",
        context: int = 0,
    ) -> dict:
        if limit is None:
            limit = _files_cfg().default_search_limit
        # Validate search_type up-front; cheaper than shipping to backend.
        if search_type not in ("content", "files"):
            return {"status": "error", "error": f"Unknown search_type: {search_type}"}

        offset = max(0, int(offset))
        limit = max(1, int(limit))

        if search_type == "files":
            return self._search_files(pattern, machine, path, limit, offset)

        return self._search_content(
            pattern,
            machine,
            path,
            file_glob,
            limit,
            offset,
            output_mode,
            context,
        )

    def _search_files(self, pattern: str, machine: str, path: str, limit: int, offset: int) -> dict:
        """Glob-style file search via ripgrep --files with mtime sort."""
        fetch = limit + offset
        cmd = self._provider.search_files_command(pattern, path, fetch)
        result = self._backend.exec_oneoff(machine, cmd, timeout=60)
        missing = _detect_rg_missing(result, self._provider)
        if missing is not None:
            missing["results"] = []
            return missing
        diagnostics, payload = _split_tool_diagnostics(result.get("output") or "")
        files = [f for f in payload.splitlines() if f]
        truncated = len(files) >= fetch or bool(diagnostics)
        return {
            "status": "ok",
            "type": "files",
            "results": files[offset : offset + limit],
            "diagnostics": diagnostics or None,
            "truncated": truncated,
        }

    def _search_content(
        self,
        pattern: str,
        machine: str,
        path: str,
        file_glob: str,
        limit: int,
        offset: int,
        output_mode: str,
        context: int,
    ) -> dict:
        """ripgrep-based content search with diagnostics separation."""
        cmd = self._provider.search_content_command(
            pattern, path, file_glob, limit + offset, output_mode, context
        )
        result = self._backend.exec_oneoff(machine, cmd, timeout=60)
        missing = _detect_rg_missing(result, self._provider)
        if missing is not None:
            missing["results"] = []
            return missing
        diagnostics, payload = _split_tool_diagnostics(result.get("output") or "")
        if result.get("exit_code") == 2 and not payload.strip():
            return {
                "status": "error",
                "error": diagnostics.strip() or "search failed",
                "results": [],
            }

        if output_mode == "files_only":
            all_files = [f for f in payload.splitlines() if f]
            return {
                "status": "ok",
                "type": "files",
                "results": all_files[offset : offset + limit],
                "diagnostics": diagnostics or None,
            }
        if output_mode == "count":
            counts: dict[str, int] = {}
            for line in payload.splitlines():
                if not line.strip():
                    continue
                if ":" in line:
                    path_part, _, num = line.rpartition(":")
                    try:
                        counts[path_part] = int(num)
                    except ValueError:
                        continue
            return {
                "status": "ok",
                "type": "count",
                "results": counts,
                "diagnostics": diagnostics or None,
            }

        # content mode
        results: list[dict] = []
        for line in payload.splitlines():
            if not line:
                continue
            parts = line.split(":", 2)
            if len(parts) < 3:
                continue
            p, ln, snippet = parts[0], parts[1], parts[2]
            try:
                ln_int = int(ln)
            except ValueError:
                continue
            results.append({"path": p, "line": ln_int, "snippet": snippet})
        warning = None
        if not results and _pattern_has_regex_newline(pattern):
            warning = (
                "0 results. Content search is line-oriented and does not run "
                "ripgrep with --multiline, so `\\n` in the regex does not match "
                "line breaks. Use context=N to inspect neighbors, or escape "
                "as `\\\\n` for a literal backslash+n."
            )
        return {
            "status": "ok",
            "type": "content",
            "results": results[offset : offset + limit],
            "diagnostics": diagnostics or None,
            "warning": warning,
        }

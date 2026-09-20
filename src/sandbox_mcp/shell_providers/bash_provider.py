from __future__ import annotations

import shlex

from sandbox_mcp.shell_provider import ShellProvider


class BashShellProvider(ShellProvider):
    """Generates bash (Linux) commands — the original sandbox-mcp behaviour.

    All commands use GNU coreutils (``stat``, ``head``, ``sed``, ``base64``,
    ``wc``, ``cat``, ``ls``, ``rg``, ``patch``) via ``bash``.
    """

    # Default mktemp pattern; used by ``atomic_write_script``.
    _TMPFILE_PATTERN = ".sandbox-mcp-tmp.XXXXXX"

    @property
    def default_shell(self) -> str:
        return "bash"

    @property
    def default_shell_args(self) -> list[str]:
        return ["bash"]

    @property
    def exec_flag(self) -> str:
        return "-c"

    # ---- File read ----

    def file_read_command(self, path: str, offset: int, limit: int, max_size: int) -> str:
        q_path = shlex.quote(path)
        end_line = offset + limit - 1
        return (
            f"f={q_path}; ms={max_size}; "
            f'[[ ! -r "$f" ]] && exit 2; '
            f'sz=$(stat -c %s "$f"); echo "$sz"; '
            f"if (( sz <= ms )); then "
            f'head -c 4096 "$f" | base64 -w0; echo; '
            f'sed -n {offset},{end_line}p "$f" | base64 -w0; echo; '
            f"wc -l < \"$f\" | tr -d ' '; "
            f"fi"
        )

    # ---- File write helpers ----

    def atomic_write_script(self, path: str) -> str:
        return (
            "set -e; "
            f"t={shlex.quote(path)}; "
            f'tmp=$(mktemp -p "${{t%/*}}" {self._TMPFILE_PATTERN} 2>/dev/null || '
            f"mktemp {self._TMPFILE_PATTERN} 2>/dev/null); "
            '[ -n "$tmp" ] || { echo "atomic write: mktemp failed" >&2; exit 1; }; '
            'cat > "$tmp"; '
            'mv -f "$tmp" "$t"; '
            'rm -f "$tmp"'
        )

    def mkdir_command(self, parent_dir: str) -> str:
        return f"mkdir -p {shlex.quote(parent_dir)}"

    # ---- File utilities ----

    def cat_command(self, path: str) -> str:
        # Output base64 of raw file bytes; Python decodes with full
        # encoding detection (BOM, UTF-8 strict, GBK fallback).  This
        # keeps the wire format consistent with the PowerShell
        # provider so ``file_operations`` doesn't have to branch on
        # provider type when decoding cat output.
        p = shlex.quote(path)
        return f"if [ -s {p} ]; then base64 {p}; fi"

    def list_dir_command(self, dir_: str, limit: int = 50) -> str:
        return f"ls -1 {shlex.quote(dir_)} 2>/dev/null | head -{limit}"

    # ---- Search ----

    def search_files_command(self, pattern: str, path: str, limit: int) -> str:
        glob_pattern = (
            f"*{pattern}" if "/" not in pattern and not pattern.startswith("*") else pattern
        )
        return (
            f"set -o pipefail; "
            f"rg --files --sortr=modified -g {shlex.quote(glob_pattern)} "
            f"{shlex.quote(path)} 2>/dev/null | head -n {limit}"
        )

    def search_content_command(
        self, pattern: str, path: str, file_glob: str, limit: int, output_mode: str, context: int
    ) -> str:
        q_pattern = shlex.quote(pattern)
        q_path = shlex.quote(path)
        parts = ["set -o pipefail; rg", "--line-number", "--no-heading", "--with-filename"]
        if context > 0:
            parts += ["-C", str(context)]
        if file_glob:
            parts += ["--glob", shlex.quote(file_glob)]
        if output_mode == "files_only":
            parts.append("-l")
        elif output_mode == "count":
            parts.append("-c")
        parts += [q_pattern, q_path, "|", "head", "-n", str(limit)]
        return " ".join(parts)

    def prompt_setup_command(self, token: str) -> str:
        return f"PROMPT_COMMAND='__rc=$?' PS1='{token}:${{__rc}}|'; echo SETUP_OK"

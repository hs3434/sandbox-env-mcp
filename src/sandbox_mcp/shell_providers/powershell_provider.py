from __future__ import annotations

from sandbox_mcp.shell_provider import ShellProvider


class PowerShellProvider(ShellProvider):
    """Generates PowerShell commands for Windows containers and remote
    Windows machines over SSH.

    Uses ``-File -`` mode (stdin-as-script) for interactive shells so
    that the prompt function emits to stdout through regular pipes
    without PTY interference.  One-off execution uses ``-Command``.

    *input_encoding* / *output_encoding* are the codecs the remote
    console actually uses — they default to ``gbk`` (Chinese Windows)
    but should be set from the encoding probe.
    """

    def __init__(
        self,
        input_encoding: str = "gbk",
        output_encoding: str | None = None,
    ):
        self._input_encoding = input_encoding
        self._output_encoding = output_encoding or input_encoding

    @property
    def default_shell(self) -> str:
        return "powershell.exe"

    @property
    def default_shell_args(self) -> list[str]:
        return ["powershell.exe", "-NoLogo", "-NoProfile"]

    @property
    def exec_flag(self) -> str:
        return "-Command"

    @property
    def input_encoding(self) -> str:
        return self._input_encoding

    @property
    def output_encoding(self) -> str:
        return self._output_encoding

    @staticmethod
    def _esc(path: str) -> str:
        return path.replace("'", "''")

    def file_read_command(self, path: str, offset: int, limit: int, max_size: int) -> str:
        p = self._esc(path)
        return (
            f"$f='{p}'; "
            f"if(-not (Test-Path $f -PathType Leaf)){{exit 2}}; "
            f"$sz=(Get-Item $f).Length; Write-Output $sz; "
            f"if($sz -le {max_size}){{"
            # Output raw file bytes via base64. PowerShell's Get-Content
            # silently uses [Console]::OutputEncoding (GBK on Chinese
            # Windows) which garbles un-BOMed UTF-8 files, and its
            # -Encoding UTF8 fallback breaks GBK files.  ReadAllBytes +
            # base64 keeps the wire bytes ASCII-safe (so the backend's
            # output_encoding decode is a no-op) and lets Python do
            # the real encoding detection and line counting.
            f"  $bytes=[IO.File]::ReadAllBytes($f); "
            f"  if($bytes.Length -ge 4096){{$head=$bytes[0..4095]}}else{{$head=$bytes}}; "
            f"  Write-Output ([Convert]::ToBase64String($head)); "
            f"  Write-Output ([Convert]::ToBase64String($bytes)); "
            f"}}"
        )

    def atomic_write_script(self, path: str) -> str:
        p = self._esc(path)
        return (
            f"$t='{p}'; "
            f"$dir=Split-Path $t -Parent; "
            f"if($dir -and -not (Test-Path $dir)){{"
            f"New-Item -ItemType Directory -Path $dir -Force | Out-Null}}; "
            f'$tmp=Join-Path $dir ".sandbox_mcp_$(Get-Random)"; '
            f"$content=[Console]::In.ReadToEnd(); "
            # New-Object Text.UTF8Encoding $false — *no* BOM.  The
            # default [Text.Encoding]::UTF8 is equivalent to
            # UTF8Encoding($true) in .NET, which silently prepends an
            # EF BB BF BOM to every WriteAllText call.  That broke
            # agent-written commit-message files where a leading U+FEFF
            # became part of the actual message text.
            f"$utf8NoBom=New-Object Text.UTF8Encoding $false; "
            f"[IO.File]::WriteAllText($tmp, $content, $utf8NoBom); "
            f"Move-Item -Force $tmp $t; "
            f"Remove-Item -Force $tmp -ErrorAction SilentlyContinue; "
            f"Write-Output OK"
        )

    def mkdir_command(self, parent_dir: str) -> str:
        d = self._esc(parent_dir)
        return (
            f"New-Item -ItemType Directory -Path '{d}' -Force "
            f"-ErrorAction SilentlyContinue | Out-Null"
        )

    def cat_command(self, path: str) -> str:
        p = self._esc(path)
        # Output base64 of raw file bytes; Python decodes with full
        # encoding detection (BOM, UTF-8 strict, GBK fallback).  This
        # replaces the previous Get-Content call that silently used
        # [Console]::OutputEncoding (GBK on Chinese Windows) and
        # garbled un-BOMed UTF-8 files.
        return (
            f"try{{$b=[IO.File]::ReadAllBytes('{p}')}}"
            f"catch{{$b=$null}}; "
            f"if($b){{Write-Output ([Convert]::ToBase64String($b))}}"
        )

    def list_dir_command(self, dir_: str, limit: int = 50) -> str:
        d = self._esc(dir_)
        return (
            f"Get-ChildItem '{d}' -Name -ErrorAction SilentlyContinue "
            f"| Select-Object -First {limit}"
        )

    def search_files_command(self, pattern: str, path: str, limit: int) -> str:
        p = self._esc(path)
        q = self._esc(pattern)
        return f"rg --files --sortr=modified -g '{q}' '{p}' 2>&1 | Select-Object -First {limit}"

    def search_content_command(
        self, pattern: str, path: str, file_glob: str, limit: int, output_mode: str, context: int
    ) -> str:
        p = self._esc(path)
        q = self._esc(pattern)
        parts = ["rg", "--line-number", "--no-heading", "--with-filename"]
        if context > 0:
            parts += ["-C", str(context)]
        if file_glob:
            parts += ["--glob", f"'{self._esc(file_glob)}'"]
        if output_mode == "files_only":
            parts.append("-l")
        elif output_mode == "count":
            parts.append("-c")
        parts += [f"'{q}'", f"'{p}'"]
        parts += ["|", "Select-Object", "-First", str(limit)]
        return " ".join(parts)

    def prompt_setup_command(self, token: str) -> str:
        return (
            f"function prompt {{ $rc=$global:LASTEXITCODE; "
            f"if ($null -eq $rc) {{ $rc=0 }}; "
            f'"`n{token}:$rc|" }}; '
            "Write-Output SETUP_OK"
        )

    @property
    def uses_prompt(self) -> bool:
        return True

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

"""Sandbox MCP server configuration.

Settings are read in this priority order (highest first):

1. Environment variables (``SANDBOX_MCP_*``).
2. ``~/.sandbox-mcp/config.toml`` (path overridable via ``SANDBOX_MCP_CONFIG``).
3. Built-in defaults declared as :class:`dataclasses.dataclass` fields below.

For a commented reference of every key, copy ``config/config.example.toml``
from the repo root to ``~/.sandbox-mcp/config.toml``.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path


def _as_bool(raw: str) -> bool:
    """Parse a string env-var value as a bool (1/0/true/false/yes/no/on/off)."""
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _default_config_path() -> Path:
    raw = os.environ.get("SANDBOX_MCP_CONFIG", "")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".sandbox-mcp" / "config.toml"


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8010
    # Path to the file containing accepted bearer tokens (one per line).
    # Overridable via the [server] table in config.toml or the
    # SANDBOX_MCP_SERVER_AUTH_TOKENS_FILE env var.
    auth_tokens_file: str = "~/.sandbox-mcp/auth_tokens"
    # If true, generate an ephemeral token at startup when the file is
    # missing/empty.  Default false = fail closed (server refuses to
    # start without configured tokens).
    auto_generate_if_empty: bool = True


@dataclass(frozen=True)
class StorageConfig:
    # Root directory for per-machine persistent workspaces.  MUST be an
    # absolute HOST-side path: sandbox-mcp passes this string verbatim
    # to the Docker daemon as a bind-mount source, and the daemon may
    # run in a completely different process / container / machine than
    # sandbox-mcp (TCP, SSH, or remote-DOCKER_HOST transports — see
    # ``[docker] host``).  Neither ``~`` expansion nor ``.resolve()``
    # happens here, because both are relative to *sandbox-mcp's*
    # process context, not the daemon's.  Default: ``/var/lib/sandbox-mcp``
    # (FHS-style; daemon auto-creates ``<work_home>/<machine>/`` on
    # bind-mount).
    work_home: Path = field(default_factory=lambda: Path("/var/lib/sandbox-mcp"))
    # Sub-directory under work_home used as the inter-container shared
    # workspace.  Every container bind-mounts ``work_home/<share_subdir>/<self>/``
    # rw into ``/share/<self>/``, plus every other peer subdirectory
    # read-only — agents collaborate by reading ``/share/<peer>/...``
    # and writing to ``/share/<self>/...``.
    # Empty string disables the feature.
    share_subdir: str = "_share"

    def __post_init__(self) -> None:
        raw = str(self.work_home)
        if raw.startswith("~"):
            raise ValueError(
                f"storage.work_home must be an absolute HOST path; got {raw!r}. "
                f"The tilde '~' expands relative to sandbox-mcp's process HOME, "
                f"but the Docker daemon may run in a different process, container, "
                f"or machine (TCP/SSH transport — see [docker] host) and does not "
                f"share sandbox-mcp's HOME. Even on a single host, '~' here is "
                f"sandbox-mcp's HOME at config-load time, not the operator's "
                f"interactive shell HOME. Pass an absolute path like "
                f"'/var/lib/sandbox-mcp' instead."
            )
        if not raw.startswith("/"):
            raise ValueError(
                f"storage.work_home must be an absolute path (start with '/'); "
                f"got {raw!r}. Relative paths resolve against the daemon's CWD, "
                f"which is rarely what was intended."
            )
        object.__setattr__(self, "work_home", Path(raw))


@dataclass(frozen=True)
class AuditConfig:
    log_path: str = "~/.sandbox-mcp/audit.db"  # default SQLite path; "" = stderr


@dataclass(frozen=True)
class DockerConfig:
    default_image: str = "python:3.14-slim"
    restart_policy_name: str = "on-failure"
    restart_max_retry_count: int = 3
    write_tmp_prefix: str = "/tmp/.sandbox-mcp-write-"
    # User-defined bridge network for DNS-resolvable container-to-container
    # communication.  Created lazily on first docker_run.  Empty = no network.
    auto_network: str = "sandbox-mcp"

    # Special container name treated as the "admin" machine.  Identified
    # purely by name (no extra docker label), so legacy/manual containers
    # named this work as-is.
    #
    # This field is a **feature flag + name**, NOT a creation trigger.
    # When non-empty, ``DockerBackend.create`` detects matching names
    # and applies the god-mode mount layout (own scratch + whole
    # ``work_home`` at ``/host``).  When empty, the admin mount layout
    # is disabled entirely — no name triggers it.
    #
    # Actual container creation is driven by ``[default_machine]`` (or
    # an explicit ``docker_run name=admin``): turn the admin feature on
    # here, then provision via the existing default-machine machinery.
    # To make admin the initial default, set
    # ``[default_machine] enabled = true`` (name defaults to ``admin``).
    admin_machine: str = "admin"

    # Docker daemon connection.  Empty ``host`` falls back to ``from_env()``,
    # which reads ``$DOCKER_HOST`` / ``$DOCKER_TLS_VERIFY`` / ``$DOCKER_CERT_PATH``
    # and the docker CLI context.  Setting ``host`` here is equivalent to
    # exporting ``DOCKER_HOST`` for this process — useful when running
    # sandbox-mcp inside a container with the host socket bind-mounted at
    # a non-default path, or when pointing at a remote docker daemon
    # (TCP / TCP+TLS / SSH transport — selected by the ``host`` URL scheme).
    host: str = ""
    tls_verify: bool = False
    cert_path: str = ""


@dataclass(frozen=True)
class SSHTarget:
    """Schema for one entry under ``[ssh.targets.<name>]`` in config.toml.

    All required fields are validated at load time so misconfiguration
    surfaces immediately at startup instead of at first connection.
    """

    host: str
    user: str
    port: int = 22
    key: str | None = None
    os_type: str = "linux"  # "linux" | "windows"
    purpose: str = ""
    shell: str = ""  # empty → backend default (bash on linux, powershell.exe on windows)
    # Coarse encoding switch — sets both input and output at once when
    # probe fails on Windows.  ``input_encoding`` / ``output_encoding``
    # are auto-resolved by the backend (probe → config → default) and
    # intentionally not exposed here.
    encoding: str | None = None
    # StrictHostKeyChecking switch. Default false (auto-accept) keeps the
    # zero-config feel; flip to true once you've populated known_hosts.
    host_key_check: bool = False

    def __post_init__(self) -> None:
        errors: list[str] = []
        if not self.host or not self.host.strip():
            errors.append("host must be non-empty")
        if not self.user or not self.user.strip():
            errors.append("user must be non-empty")
        if not (1 <= int(self.port) <= 65535):
            errors.append(f"port must be in 1..65535, got {self.port!r}")
        if self.os_type not in ("linux", "windows"):
            errors.append(f"os_type must be 'linux' or 'windows', got {self.os_type!r}")
        if self.key is not None and self.key.strip():
            from os.path import expanduser, isfile

            expanded = expanduser(self.key)
            if not isfile(expanded):
                errors.append(f"key path not found: {expanded}")
        if self.encoding is not None and not self.encoding.strip():
            errors.append("encoding must be non-empty when set")
        if self.shell is not None and not isinstance(self.shell, str):
            errors.append("shell must be a string")
        if errors:
            raise ValueError(
                f"Invalid SSH target (host={self.host!r}, user={self.user!r}): " + "; ".join(errors)
            )


def _coerce_targets(raw: dict | None) -> dict[str, SSHTarget]:
    """Convert raw TOML table to ``dict[str, SSHTarget]`` with validation.

    Unknown keys inside each target table are silently dropped to match
    how ``_build_from_dict`` handles every other section — a typo like
    ``encodng = "gbk"`` should not abort startup, it should be ignored
    (the resulting target falls back to defaults for the missing field).
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("[ssh.targets] must be a table of name → target")
    valid = {f for f in SSHTarget.__dataclass_fields__}
    out: dict[str, SSHTarget] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            raise ValueError(f"ssh.targets.{name} must be a table")
        out[name] = SSHTarget(**{k: v for k, v in entry.items() if k in valid})
    return out


@dataclass(frozen=True)
class SSHMachineState:
    """Runtime state for a registered SSH machine.

    Carries the validated :class:`SSHTarget` from config plus state that
    only exists after ``SSHBackend.create()`` has run (socket paths,
    resolved encodings, codepages, start time).  All fields are required
    so callers never have to guess whether a key was populated.
    """

    target: SSHTarget
    socket: str
    socket_dir: str
    input_codepage: int | None
    output_codepage: int | None
    encoding_source: str  # "default" | "config" | "probe"
    input_encoding: str
    output_encoding: str
    started_at: float


@dataclass(frozen=True)
class SSHConfig:
    connect_timeout: int = 10
    socket_dir_prefix: str = "sandbox-mcp-ssh-"
    # Pre-defined SSH targets the agent can discover and connect to.
    # The ``[default_machine] name`` is looked up in this table when
    # the backend is "ssh".  Each value is a validated :class:`SSHTarget`.
    # TOML schema:
    #   [ssh.targets.win-build]
    #   host = "192.168.1.100"
    #   user = "builder"
    #   port = 22            # optional, default 22
    #   key = "/path/to/key" # optional
    #   os_type = "windows"  # optional, default "linux"
    #   purpose = "..."      # optional
    #   shell = "powershell.exe"  # optional
    #   encoding = "gbk"     # optional, fallback codec when probe fails
    #   host_key_check = false    # optional, default false
    targets: dict[str, SSHTarget] = field(default_factory=dict)


@dataclass(frozen=True)
class ShellConfig:
    default_max_output: int = 50000
    head_size: int = 5120
    tail_size: int = 46080


@dataclass(frozen=True)
class FilesConfig:
    # read() and patch share this cap: both read whole files into
    # Python for decoding/line-counting/patch-application.  1 MB keeps
    # the full-file-over-base64 wire payload reasonable (a 1 MB file →
    # ~1.4 MB base64), while still covering typical source/config
    # files.  Larger files return a "too_large" status with a hint to
    # use the shell tool.
    max_file_size: int = 1048576  # 1 MB
    # file_write tool only: overwrites are agent-supplied, so they're
    # capped tighter (100 KB) than reads.  patch() overrides this with
    # max_file_size when it writes (it already read the file under the
    # larger cap, so refusing to write it back would be inconsistent).
    write_max_file_size: int = 102400  # 100 KB
    max_line_length: int = 2000
    default_read_limit: int = 500
    max_read_limit: int = 2000
    default_search_limit: int = 50


@dataclass(frozen=True)
class DefaultMachineConfig:
    """Opt-in default machine provisioned at startup.

    When ``enabled`` is true, ``SandboxServer.__init__`` provisions a
    machine (via the configured backend) right after the
    ``docker_ps`` reconciliation pass, so the agent can use
    ``shell_exec`` / ``file_*`` immediately without an
    explicit ``docker_run`` / ``ssh_connect``.

    Provisioning failure is **fatal**: the operator opted in, so a
    missing default machine would surprise the agent at first use --
    the server refuses to start instead.  Disabled by default to
    preserve the historical lazy behaviour.

    This section holds only the *trigger* (whether, which backend, what
    name).  Backend-specific connection params are looked up by name:
    docker image comes from ``[docker] default_image``; the SSH target
    comes from ``[ssh.targets.{name}]``.
    """

    enabled: bool = True
    backend: str = "docker"  # "docker" or "ssh"
    # Defaults to ``admin`` so an operator who enables ``[default_machine]``
    # without picking a name gets the admin machine — the admin system
    # (see ``[docker] admin_machine``) takes over the provisioning and
    # ``_provision_default_machine`` skips the duplicate work.
    name: str = "admin"
    purpose: str = ""


@dataclass(frozen=True)
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    docker: DockerConfig = field(default_factory=DockerConfig)
    ssh: SSHConfig = field(default_factory=SSHConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)
    files: FilesConfig = field(default_factory=FilesConfig)
    default_machine: DefaultMachineConfig = field(default_factory=DefaultMachineConfig)


def _apply_env_overrides(cfg: AppConfig) -> AppConfig:
    """Layer ``SANDBOX_MCP_*`` env vars on top of an :class:`AppConfig`."""
    section_overrides: dict[str, dict[str, object]] = {
        "server": {},
        "storage": {},
        "audit": {},
        "docker": {},
        "ssh": {},
        "shell": {},
        "files": {},
        "default_machine": {},
    }

    env_map: dict[str, tuple[str, str, Callable[[str], object]]] = {
        "server_host": ("server", "host", str),
        "server_port": ("server", "port", int),
        "server_auth_tokens_file": ("server", "auth_tokens_file", str),
        "server_auto_generate_if_empty": ("server", "auto_generate_if_empty", _as_bool),
        "storage_work_home": ("storage", "work_home", str),
        "storage_share_subdir": ("storage", "share_subdir", str),
        "audit_log_path": ("audit", "log_path", str),
        "docker_default_image": ("docker", "default_image", str),
        "docker_restart_policy_name": ("docker", "restart_policy_name", str),
        "docker_restart_max_retry_count": ("docker", "restart_max_retry_count", int),
        "docker_write_tmp_prefix": ("docker", "write_tmp_prefix", str),
        "docker_auto_network": ("docker", "auto_network", str),
        "docker_admin_machine": ("docker", "admin_machine", str),
        "docker_host": ("docker", "host", str),
        "docker_tls_verify": ("docker", "tls_verify", _as_bool),
        "docker_cert_path": ("docker", "cert_path", str),
        "ssh_connect_timeout": ("ssh", "connect_timeout", int),
        "ssh_socket_dir_prefix": ("ssh", "socket_dir_prefix", str),
        "shell_default_max_output": ("shell", "default_max_output", int),
        "shell_head_size": ("shell", "head_size", int),
        "shell_tail_size": ("shell", "tail_size", int),
        "files_max_file_size": ("files", "max_file_size", int),
        "files_write_max_file_size": ("files", "write_max_file_size", int),
        "files_max_line_length": ("files", "max_line_length", int),
        "files_default_read_limit": ("files", "default_read_limit", int),
        "files_max_read_limit": ("files", "max_read_limit", int),
        "files_default_search_limit": ("files", "default_search_limit", int),
        "default_machine_enabled": ("default_machine", "enabled", _as_bool),
        "default_machine_backend": ("default_machine", "backend", str),
        "default_machine_name": ("default_machine", "name", str),
        "default_machine_purpose": ("default_machine", "purpose", str),
    }

    for env_suffix, (section, field_name, coerce) in env_map.items():
        raw = os.environ.get(f"SANDBOX_MCP_{env_suffix.upper()}")
        if raw is None:
            continue
        section_overrides[section][field_name] = coerce(raw)

    def _replace(section: str, current):
        overrides = section_overrides[section]
        if not overrides:
            return current
        return replace(current, **overrides)

    return AppConfig(
        server=_replace("server", cfg.server),
        storage=_replace("storage", cfg.storage),
        audit=_replace("audit", cfg.audit),
        docker=_replace("docker", cfg.docker),
        ssh=_replace("ssh", cfg.ssh),
        shell=_replace("shell", cfg.shell),
        files=_replace("files", cfg.files),
        default_machine=_replace("default_machine", cfg.default_machine),
    )


def _build_from_dict(data: dict) -> AppConfig:
    def section(name: str, cls):
        raw = data.get(name) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Config section [{name}] must be a table")
        # Drop unknown keys silently so future versions stay forward-compatible.
        valid = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in raw.items() if k in valid})

    ssh_raw = data.get("ssh") or {}
    if not isinstance(ssh_raw, dict):
        raise ValueError("Config section [ssh] must be a table")
    ssh_top = {k: v for k, v in ssh_raw.items() if k != "targets"}
    ssh_targets = _coerce_targets(ssh_raw.get("targets"))
    ssh = SSHConfig(
        targets=ssh_targets,
        **{k: v for k, v in ssh_top.items() if k in SSHConfig.__dataclass_fields__},
    )

    return AppConfig(
        server=section("server", ServerConfig),
        storage=section("storage", StorageConfig),
        audit=section("audit", AuditConfig),
        docker=section("docker", DockerConfig),
        ssh=ssh,
        shell=section("shell", ShellConfig),
        files=section("files", FilesConfig),
        default_machine=section("default_machine", DefaultMachineConfig),
    )


def load(path: Path | None = None) -> AppConfig:
    """Load config from ``path`` (default: :func:`_default_config_path`).

    Missing file → built-in defaults.  Env vars always layer on top.
    """
    cfg_path = path or _default_config_path()
    if cfg_path.is_file():
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
        cfg = _build_from_dict(data)
    else:
        cfg = AppConfig()
    return _apply_env_overrides(cfg)


# Backwards-compatible helpers (callers in docker_backend still use these).
def get_work_home() -> Path:
    return load().storage.work_home


def get_work_dir(name: str) -> Path:
    """Return the per-machine workspace directory path for the Docker daemon.

    The directory is NOT created here -- the Docker daemon auto-creates it
    when bind-mounting on container creation.
    """
    return get_work_home() / name

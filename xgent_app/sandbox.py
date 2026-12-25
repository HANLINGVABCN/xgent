"""Optional Linux OS-level command sandbox via bubblewrap (``bwrap``).

Replaces brittle command-blacklist-only defenses with real filesystem, PID, and
optional network namespace isolation when enabled (``sandbox_mode``: ``off`` |
``bwrap`` | ``bwrap_no_net``).
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

VALID_SANDBOX_MODES = frozenset({"off", "bwrap", "bwrap_no_net"})


def normalize_sandbox_mode(value: Optional[str]) -> str:
    mode = str(value or "off").strip().lower()
    return mode if mode in VALID_SANDBOX_MODES else "off"


def find_bwrap_binary() -> Optional[str]:
    if not sys.platform.startswith("linux"):
        return None
    return shutil.which("bwrap")


def bwrap_available() -> bool:
    return find_bwrap_binary() is not None


def build_bwrap_argv(
    command: str,
    work_dir: str | Path,
    *,
    writable_paths: Optional[Iterable[str | Path]] = None,
    allow_network: bool = True,
    shell_binary: str = "/bin/bash",
    bwrap_binary: Optional[str] = None,
) -> List[str]:
    """Build a ``bwrap`` argv array wrapping ``shell_binary -c command``.

    The host root filesystem is mounted read-only (``--ro-bind / /``), while
    ``work_dir`` and explicitly listed ``writable_paths`` are bind-mounted
    read-write.  A fresh private ``/tmp``, ``/proc``, and ``/dev`` are mounted
    inside an isolated PID namespace with ``--die-with-parent``.
    """
    bwrap = bwrap_binary or find_bwrap_binary() or "bwrap"
    wd = str(Path(work_dir).resolve())

    argv: List[str] = [
        bwrap,
        "--die-with-parent",
        "--unshare-pid",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
    ]
    if not allow_network:
        argv.append("--unshare-net")

    seen_rw: set[str] = set()
    for raw_path in [wd, *(writable_paths or ())]:
        if not raw_path:
            continue
        resolved = str(Path(raw_path).resolve())
        if resolved == "/" or resolved in seen_rw:
            continue
        if os.path.exists(resolved):
            argv.extend(["--bind", resolved, resolved])
            seen_rw.add(resolved)

    argv.extend(["--chdir", wd, "--", shell_binary, "-c", command])
    return argv


def prepare_sandboxed_command(
    command: str,
    work_dir: str | Path,
    *,
    mode: str = "off",
    writable_paths: Optional[Sequence[str | Path]] = None,
    strict: bool = False,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Return ``(argv_or_None, error_or_None)``.

    - If ``mode == 'off'``, returns ``(None, None)`` (caller runs regular shell).
    - If ``mode`` is ``bwrap`` / ``bwrap_no_net`` and ``bwrap`` is installed,
      returns ``(bwrap_argv, None)``.
    - If ``bwrap`` is unavailable: returns an error when ``strict=True``, or
      ``(None, None)`` for graceful fallback when ``strict=False``.
    """
    norm = normalize_sandbox_mode(mode)
    if norm == "off":
        return None, None
    bwrap = find_bwrap_binary()
    if not bwrap:
        if strict:
            return None, f"沙箱模式为 {norm}，但系统未安装 bubblewrap (bwrap)，已拒绝裸执行。"
        return None, None
    allow_net = norm != "bwrap_no_net"
    return (
        build_bwrap_argv(
            command,
            work_dir,
            writable_paths=writable_paths,
            allow_network=allow_net,
            bwrap_binary=bwrap,
        ),
        None,
    )


__all__ = [
    "VALID_SANDBOX_MODES",
    "build_bwrap_argv",
    "bwrap_available",
    "find_bwrap_binary",
    "normalize_sandbox_mode",
    "prepare_sandboxed_command",
]

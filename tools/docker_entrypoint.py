"""Container entrypoint for running XGent with a single persistent data volume.

Separates immutable image source code (``/opt/xgent``) from the persistent
instance directory (``/data``) while preserving XGent's single-directory
runtime contract:

* Thin top-level Python entrypoints are copied into ``/data`` on each startup
  so ``Path(__file__).resolve().parent`` resolves to ``/data`` and SQLite DB +
  WAL/SHM files stay inside the mounted volume.
* Code packages (``xgent_app``, ``tools``, ``bin``) are symlinked to the image
  source directory so image upgrades automatically update application code
  without overwriting user data.
* User-customizable directories (``prompts``, ``skill-public``) are seeded once
  when missing and never overwritten on subsequent restarts.
* Optional first-boot bootstrap via ``XGENT_WEB_PASSWORD`` and
  ``XGENT_WEB_PORT`` configures the Web UI safely via ``tools/xgent_config.py``
  before handing PID 1 over to ``xgent_server.py`` via ``os.execv``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


ENTRYPOINT_FILES = (
    "xgent_server.py",
    "xgent_cli.py",
    "xgent_conversation.py",
    "xgent_trigger.py",
    "requirements.txt",
)
CODE_LINK_DIRS = ("xgent_app", "tools", "bin")
SEED_ONCE_DIRS = ("prompts", "skill-public")


def sync_runtime_dir(source_dir: Path, runtime_dir: Path) -> None:
    """Populate/refresh ``runtime_dir`` from ``source_dir`` without touching user data."""
    source = source_dir.resolve()
    runtime = runtime_dir.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    if source == runtime:
        return

    for filename in ENTRYPOINT_FILES:
        src = source / filename
        dst = runtime / filename
        if not src.is_file():
            continue
        if dst.is_symlink():
            dst.unlink()
        shutil.copy2(src, dst)

    for dirname in CODE_LINK_DIRS:
        src = source / dirname
        dst = runtime / dirname
        if not src.exists():
            continue
        if dst.is_symlink():
            if dst.resolve() == src:
                continue
            dst.unlink()
        elif dst.exists():
            shutil.rmtree(dst)
        os.symlink(src, dst, target_is_directory=True)

    for dirname in SEED_ONCE_DIRS:
        src = source / dirname
        dst = runtime / dirname
        if src.is_dir() and not dst.exists():
            shutil.copytree(src, dst)


def _run_config_cmd(runtime_dir: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = runtime_dir / "tools" / "xgent_config.py"
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(runtime_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _parse_web_state(stdout: str) -> dict[str, str]:
    state: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            state[key.strip()] = val.strip()
    return state


def bootstrap_web_config(runtime_dir: Path, env: dict[str, str]) -> None:
    """Apply optional initial Web password / port settings without clobbering existing ones."""
    password = (env.get("XGENT_WEB_PASSWORD") or "").strip()
    port = (env.get("XGENT_WEB_PORT") or "").strip()
    force_password = (env.get("XGENT_FORCE_WEB_PASSWORD") or "").strip().lower() in {"1", "true", "yes"}
    if not password and not port:
        return

    probe = _run_config_cmd(runtime_dir, ["get-web-state"], env)
    if probe.returncode != 0:
        raise RuntimeError(f"无法读取 Web 配置状态：{probe.stderr.strip() or probe.stdout.strip()}")
    state = _parse_web_state(probe.stdout)

    if port and state.get("port") != port:
        res = _run_config_cmd(runtime_dir, ["set-port", port], env)
        if res.returncode != 0:
            raise RuntimeError(f"设置 XGENT_WEB_PORT 失败：{res.stdout.strip() or res.stderr.strip()}")

    if password and (state.get("password") != "yes" or force_password):
        res = _run_config_cmd(runtime_dir, ["set-password"], env)
        if res.returncode != 0:
            raise RuntimeError(f"初始化 Web 访问密码失败：{res.stderr.strip() or res.stdout.strip()}")
        enable_res = _run_config_cmd(runtime_dir, ["set-web-enabled", "1"], env)
        if enable_res.returncode != 0:
            raise RuntimeError(f"启用 Web 服务失败：{enable_res.stderr.strip() or enable_res.stdout.strip()}")


def main() -> int:
    source_dir = Path(os.environ.get("XGENT_SOURCE_DIR", "/opt/xgent"))
    runtime_dir = Path(os.environ.get("XGENT_RUNTIME_DIR", "/data"))
    sync_runtime_dir(source_dir, runtime_dir)

    env = dict(os.environ)
    env.setdefault("XGENT_WEB_HOST", "0.0.0.0")
    bootstrap_web_config(runtime_dir, env)

    # Clear plaintext bootstrap password before executing the long-lived server.
    env.pop("XGENT_WEB_PASSWORD", None)
    env.pop("XGENT_FORCE_WEB_PASSWORD", None)
    os.chdir(runtime_dir)
    os.execve(sys.executable, [sys.executable, str(runtime_dir / "xgent_server.py")], env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

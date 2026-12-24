"""Shared non-blocking maintenance jobs; no model calls or message delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .backup_schedule import configure as configure_backup_schedule
from .backup_schedule import read_settings as read_backup_settings
from .backup_storage import default_backup_directory
from .data_bundles import BundleError, DataBundles, protect, write_json
from .data_lock import DataLease
from .data_archives import ArchiveReader, archive_format as filename_format, normalize_format, read_archive_manifest
from .data_contents import BACKUP_GROUPS, CATEGORY_MAP, RECOMMENDED_CATEGORIES, category_catalog_specs, category_label_map, group_catalog_specs, manifest_categories, normalize_categories, selected_groups, validate_independent_selection


_PM2_INSTANCE_ENV_KEYS = frozenset(
    {
        "pm_id",
        "unique_id",
        "NODE_APP_INSTANCE",
        "pm_exec_path",
        "pm_pid_path",
        "pm_out_log_path",
        "pm_err_log_path",
        "exec_mode",
        "axm_actions",
        "axm_monitor",
        "axm_options",
        "axm_dynamic",
        "vizion_running",
        "km_link",
    }
)

_DETACHED_LAUNCHER = (
    "import subprocess, sys; "
    "subprocess.Popen("
    "sys.argv[1:], "
    "stdin=subprocess.DEVNULL, "
    "stdout=subprocess.DEVNULL, "
    "stderr=subprocess.DEVNULL, "
    "close_fds=True, "
    "start_new_session=True"
    ")"
)


def clean_detached_env():
    raw_env = getattr(os, "environ", None)
    if raw_env is None or not hasattr(raw_env, "items"):
        return None
    env = {k: v for k, v in raw_env.items() if k not in _PM2_INSTANCE_ENV_KEYS}
    pathsep = getattr(os, "pathsep", ":")
    path_parts = [p for p in env.get("PATH", "").split(pathsep) if p]
    for fallback in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        if fallback not in path_parts:
            path_parts.append(fallback)
    env["PATH"] = pathsep.join(path_parts)
    return env


def spawn_detached_command(arguments, *, cwd, unit_prefix="xgent-detached"):
    """Launch a command detached from the caller's PID tree (PM2 treekill) and systemd cgroup."""
    env = clean_detached_env()
    raw_env = getattr(os, "environ", None)
    geteuid = getattr(os, "geteuid", None)
    sub_run = getattr(subprocess, "run", None)
    is_pm2 = raw_env is not None and any(k in raw_env for k in ("PM2_HOME", "pm_id", "PM2_USAGE"))
    if (
        getattr(os, "name", "") == "posix"
        and not is_pm2
        and raw_env is not None
        and ("INVOCATION_ID" in raw_env or "JOURNAL_STREAM" in raw_env)
        and callable(geteuid)
        and geteuid() == 0
        and callable(sub_run)
        and shutil.which("systemd-run")
    ):
        unit = f"{unit_prefix}-{uuid.uuid4().hex[:8]}"
        sd_cmd = [
            "systemd-run",
            "--quiet",
            "--collect",
            "--no-block",
            f"--unit={unit}",
            f"--working-directory={cwd}",
        ]
        if env and env.get("PATH"):
            sd_cmd.append(f"--setenv=PATH={env['PATH']}")
        sd_cmd.extend(["--", *arguments])
        try:
            result = sub_run(
                sd_cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if result.returncode == 0:
                return None
        except OSError:
            pass

    launcher_cmd = [sys.executable, "-c", _DETACHED_LAUNCHER, *arguments]
    options = {
        "start_new_session": True,
        "cwd": str(cwd),
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if env is not None:
        options["env"] = env
    proc = subprocess.Popen(launcher_cmd, **options)
    wait = getattr(proc, "wait", None)
    if callable(wait):
        code = wait(timeout=15)
        if isinstance(code, int) and code != 0:
            raise OSError(f"detached launcher exited with code {code}")
    return proc


@dataclass(frozen=True)
class BackupDownload:
    path: Path


class DataOperations:
    def __init__(self, namespace):
        self.ns = namespace
        self.paths = namespace["DATA_PATHS"]
        self.bundles = DataBundles(self.paths)
        self.directory = self.paths.root / '.install-state/data-jobs'
        self.directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        protect(self.directory, True)
        self.jobs = {}
        self.tasks = set()
        self.mutex = threading.Lock()
        self.catalog_cache_path = self.directory / "catalog-cache.json"
        self.catalog_cache = self._load_catalog_cache()

    def _load_catalog_cache(self):
        try:
            if not self.catalog_cache_path.is_file():
                return {}
            raw = json.loads(self.catalog_cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _save_catalog_cache(self, cache):
        try:
            write_json(self.catalog_cache_path, cache)
        except OSError:
            pass

    def job_path(self, identifier):
        if not re.fullmatch(r"[a-f0-9]{32}", str(identifier)):
            raise BundleError("无效的数据任务 ID")
        return self.directory / (identifier + ".json")

    def status(self, identifier):
        path = self.job_path(identifier)
        with self.mutex:
            in_memory = dict(self.jobs[identifier]) if identifier in self.jobs else None
        # A detached restore coordinator becomes the writer after activation;
        # do not mask its completed/rolled-back status with the old Web cache.
        if in_memory and in_memory.get("state") != "activating":
            return in_memory
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["state"] == "running" and saved.get("pid") != os.getpid():
                saved.update(
                    state="failed",
                    error="任务所属进程已退出；活动数据未被修改，可重新操作。",
                )
            return saved
        raise BundleError("数据任务不存在")

    def update(self, identifier, **changes):
        with self.mutex:
            self.jobs[identifier].update(changes)
            saved = dict(self.jobs[identifier])
        write_json(self.job_path(identifier), saved)
        return saved

    def create(self, kind, request_id):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", str(request_id)):
            raise BundleError("缺少幂等请求 ID")
        for path in self.directory.glob("*.json"):
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("request_id") == request_id:
                if saved.get("kind") != kind:
                    raise BundleError("请求 ID 已用于另一操作")
                return saved, False
        identifier = uuid.uuid4().hex
        saved = {
            "id": identifier,
            "kind": kind,
            "request_id": request_id,
            "pid": os.getpid(),
            "state": "running",
            "phase": "pending",
            "created_at": time.time(),
        }
        with self.mutex:
            self.jobs[identifier] = saved
        self.update(identifier)
        return saved, True

    def start(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    @staticmethod
    def request_categories(data, *, for_restore=False):
        value = data.get("categories")
        if isinstance(value, str):
            value = value.split(",") if value else []
        if value is not None:
            try:
                return normalize_categories(value, for_restore=for_restore)
            except ValueError as exc:
                raise BundleError(str(exc)) from exc
        return None

    def estimate(self, data):
        return self.bundles.estimate(
            data.get("include_command_outputs") in (True, "true", "1"),
            categories=self.request_categories(data), compare_formats=True)

    async def export(self, data):
        categories = self.request_categories(data)
        selected = normalize_categories(categories, bool(data.get("include_command_outputs")))
        format = normalize_format(data.get("archive_format", "zip"))
        if categories is not None:
            validate_independent_selection(selected)
        if any(CATEGORY_MAP[key].get("sensitive") for key in selected) and data.get("confirm_secrets") is not True:
            raise BundleError("备份可能包含 .env 原文及 Bot/API 密钥，请明确确认。")
        saved, created = self.create("export", data.get("request_id"))
        if created:
            self.start(self._export(saved["id"], "command_outputs" in selected, categories, format,
                include_environment=data.get('include_environment') is not False,
                include_prompts=data.get('include_prompts') is True))
        return {"ok": True, **saved}

    def backup_settings(self):
        settings = read_backup_settings(self.paths.code)
        if not (self.paths.code / "backup-schedule.json").is_file():
            settings["categories"] = list(RECOMMENDED_CATEGORIES)
        return {
            "ok": True,
            **settings,
            "selected_groups": selected_groups(settings["categories"]),
            "recommended_categories": list(RECOMMENDED_CATEGORIES),
            "recommended_groups": selected_groups(RECOMMENDED_CATEGORIES),
            "group_specs": group_catalog_specs(),
            "category_specs": category_catalog_specs(),
            "category_labels": category_label_map(),
            "default_backup_directory": str(
                default_backup_directory(self.paths.code).resolve()
            ),
        }

    def save_backup_settings(self, data):
        categories = self.request_categories(data)
        if categories is not None:
            validate_independent_selection(categories)
        settings = configure_backup_schedule(
            self.paths.code,
            enabled=data.get("enabled") is True,
            frequency=str(data.get("frequency") or "1d"),
            mode=str(data.get("mode") or "accumulate"),
            outputs=data.get("include_command_outputs") is True,
            max_backups=int(data.get("max_backups") or 7),
            backup_directory=data.get("backup_directory"),
            categories=categories,
            archive_format=data.get("archive_format"),
        )
        return {"ok": True, **self.backup_settings(), "saved": settings}

    def _backup_file(self, name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.(?:zip|tar\.zst|tar\.gz|tar\.xz)", str(name), re.IGNORECASE):
            raise BundleError("备份文件名无效")
        directory = self.paths.backups.resolve()
        candidate = directory / str(name)
        path = candidate.resolve()
        if path.parent != directory or candidate.is_symlink() or not path.is_file():
            raise BundleError("备份文件不存在")
        return path

    @staticmethod
    def _backup_kind(name):
        if name.startswith("scheduled-latest."):
            return "scheduled_overwrite", "定时备份（覆盖）"
        if name.startswith("scheduled-"):
            return "scheduled", "定时备份（累计）"
        if name.startswith("pre-import-target-"):
            return "pre_import_target", "导入前目标备份"
        if name.startswith("pre-import-"):
            return "pre_import", "导入前自动备份"
        if name.startswith("manual-"):
            return "manual", "手动备份"
        return "legacy", "兼容备份"

    def list_backups(self):
        directory = self.paths.backups
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        protect(directory, True)
        items = []
        active_keys = set()
        cache_dirty = False
        for path in directory.iterdir():
            if not filename_format(path.name) or path.is_symlink() or not path.is_file():
                continue
            stat_result = path.stat()
            kind, label = self._backup_kind(path.name)
            item = {
                "name": path.name,
                "path": str(path.resolve()),
                "size": stat_result.st_size,
                "created_at": stat_result.st_mtime,
                "kind": kind,
                "label": label,
                "valid_manifest": False,
                "include_command_outputs": None,
                "file_count": None,
                "archive_format": filename_format(path.name),
                "categories": [],
            }
            try:
                cache_key = f"{path.resolve()}|{stat_result.st_size}|{stat_result.st_mtime_ns}"
                active_keys.add(cache_key)
                with self.mutex:
                    summary = self.catalog_cache.get(cache_key)
                if summary is None:
                    manifest = json.loads(read_archive_manifest(path))
                    selected = manifest_categories(manifest)
                    summary = {"valid_manifest": manifest.get("format") == "xgent-instance" and manifest.get("version") in (1, 2, 3),
                               "include_command_outputs": bool(manifest.get("include_command_outputs")),
                               "file_count": len(manifest.get("files") or {}),
                               "manifest_created_at": manifest.get("created_at"),
                               "categories": [{"id": group["id"], "label": group["label"]} for group in BACKUP_GROUPS
                                              if group["id"] in selected_groups(selected)],
                               "restore_mode": "categories" if manifest.get("version") == 2 else "full"}
                    with self.mutex:
                        self.catalog_cache[cache_key] = summary
                    cache_dirty = True
                item.update(summary)
            except (OSError, ValueError, KeyError, TypeError, EOFError):
                pass
            items.append(item)
        with self.mutex:
            stale = [k for k in self.catalog_cache if k not in active_keys]
            if stale:
                for k in stale:
                    self.catalog_cache.pop(k, None)
                cache_dirty = True
            snapshot = dict(self.catalog_cache) if cache_dirty else None
        if snapshot is not None:
            self._save_catalog_cache(snapshot)
        items.sort(key=lambda item: (item["created_at"], item["name"]), reverse=True)
        return {
            "ok": True,
            "directory": str(directory.resolve()),
            "items": items,
            "group_specs": group_catalog_specs(),
            "category_specs": category_catalog_specs(),
            "category_labels": category_label_map(),
            "recommended_categories": list(RECOMMENDED_CATEGORIES),
            "recommended_groups": selected_groups(RECOMMENDED_CATEGORIES),
        }

    def delete_backups(self, data):
        names = data.get("names")
        if data.get("confirm") is not True or not isinstance(names, list) or not names:
            raise BundleError("请选择备份并确认删除")
        if len(names) > 200 or len(set(map(str, names))) != len(names):
            raise BundleError("备份删除列表无效")
        paths = [self._backup_file(name) for name in names]
        deleted = []
        with DataLease(self.paths.root / "backup-export", exclusive=True):
            for path in paths:
                path.unlink()
                deleted.append(path.name)
        return {"ok": True, "deleted": deleted, **self.list_backups()}

    async def _export(self, identifier, outputs, categories=None, archive_format="zip", *,
                      include_environment=True, include_prompts=False):
        try:
            last_write = [0.0]

            def progress(**changes):
                if (
                    time.monotonic() - last_write[0] > 0.3
                    or changes.get("phase") == "completed"
                ):
                    self.update(identifier, **changes)
                    last_write[0] = time.monotonic()

            operation = asyncio.create_task(asyncio.to_thread(
                self.bundles.export, outputs=outputs, progress=progress,
                categories=categories, archive_format=archive_format,
                include_environment=include_environment, include_prompts=include_prompts))
            try:
                result = await asyncio.shield(operation)
            except asyncio.CancelledError:
                try:
                    await operation
                except Exception as exc:  # noqa: BLE001 - cancellation still wins
                    logging.getLogger(__name__).warning(
                        "停止 Web 备份任务时，后台写入失败：%s", exc
                    )
                raise
            self.update(
                identifier,
                state="completed",
                result=result,
                download_url="/api/workbench/data/download?id=" + identifier,
            )
        except Exception as exc:  # noqa: BLE001 - detached job must persist all failures
            self.update(identifier, state="failed", error=str(exc), phase="failed")

    async def upload_import(self, data):
        saved, created = self.create("import", data.get("request_id"))
        if created:
            source = Path(data["_bundle_path"])
            self.start(
                self._prepare_import(
                    saved["id"], source, data["_temporary"], source_name=data.get("_source_name") or source.name
                )
            )
        else:
            data["_temporary"].cleanup()
        return {"ok": True, **saved}

    async def import_stored(self, data):
        source = self._backup_file(data.get("name"))
        saved, created = self.create("import", data.get("request_id"))
        if created:
            self.start(
                self._prepare_import(
                    saved["id"], source, None, source_name=source.name
                )
            )
        return {"ok": True, **saved}

    async def _prepare_import(self, identifier, bundle, temporary, source_name=None):
        staging = None
        try:
            self.update(identifier, phase="verifying", source_name=source_name or Path(bundle).name)
            last_write = [0.0]
            def progress(**changes):
                if time.monotonic() - last_write[0] > 0.3:
                    self.update(identifier, **changes)
                    last_write[0] = time.monotonic()
            staging, manifest = await asyncio.to_thread(self.bundles.prepare_import, bundle, progress=progress)
            if self.status(identifier).get("cancelled"):
                await asyncio.to_thread(self.bundles.discard_staging, staging)
                return
            preview = await asyncio.to_thread(self.bundles.import_preview, staging, manifest)
            if self.status(identifier).get("cancelled"):
                await asyncio.to_thread(self.bundles.discard_staging, staging)
                return
            self.update(identifier, state="ready", phase="verified", staging=str(staging),
                        include_outputs=manifest["include_command_outputs"], file_count=len(manifest["files"]),
                        source_name=source_name or Path(bundle).name, preview=preview,
                        completed_bytes=sum(info["size"] for info in manifest["files"].values()),
                        total_bytes=sum(info["size"] for info in manifest["files"].values()), current_file=None)
        except Exception as exc:  # noqa: BLE001 - persist failures without touching active data
            if staging is not None:
                await asyncio.to_thread(self.bundles.discard_staging, staging)
            self.update(identifier, state="failed", phase="failed", error=str(exc))
        finally:
            if temporary is not None:
                temporary.cleanup()

    async def cancel_import(self, data):
        saved = self.status(data.get("id"))
        if saved["kind"] != "import" or saved["state"] not in {"running", "ready", "cancelled", "failed"}:
            raise BundleError("此任务不能取消扫描")
        with self.mutex:
            self.jobs.setdefault(saved["id"], saved)
        self.update(saved["id"], state="cancelled", phase="cancelled", cancelled=True)
        if saved.get("staging"):
            await asyncio.to_thread(self.bundles.discard_staging, saved["staging"])
        return {"ok": True, "id": saved["id"], "state": "cancelled"}

    def activate(self, data):
        saved = self.status(data.get("id"))
        if (
            data.get("confirm_replace") is not True
            or saved["kind"] != "import"
            or saved["state"] != "ready"
        ):
            raise BundleError("必须先完整校验并确认覆盖恢复。")
        installer = self.paths.code / "install.sh"
        if os.name != "posix" or not installer.is_file():
            raise BundleError(
                "此启动方式无法安全自动重启；请停止服务后使用 xgent data import 完成恢复。"
            )
        selected = self.request_categories(data, for_restore=True)
        if selected is not None:
            self.bundles.select_import(saved["staging"], selected)
        with self.mutex:
            self.jobs.setdefault(saved["id"], saved)
        self.update(saved["id"], state="activating", phase="restarting",
                    preserve_environment=data.get('preserve_environment') is True)
        try:
            spawn_detached_command(
                [sys.executable, "-m", "xgent_app.data_restore", str(self.job_path(saved["id"])),
                 str(self.paths.code), str(self.paths.root)],
                cwd=self.paths.code,
                unit_prefix="xgent-restore",
            )
        except OSError as exc:
            self.update(saved['id'], state='failed', phase='failed', error=str(exc))
            raise BundleError('恢复进程未能启动，原数据未被替换：' + str(exc)) from exc
        return {"ok": True, "id": saved["id"], "state": "activating", "reconnect": True}

    def download(self, identifier):
        saved = self.status(identifier)
        if saved["kind"] != "export" or saved["state"] != "completed":
            raise BundleError("备份尚未完成")
        path = Path(saved["result"]["path"]).resolve()
        if (
            path.parent != self.paths.backups.resolve()
            or not path.is_file()
            or path.is_symlink()
        ):
            raise BundleError("备份文件已不存在")
        return BackupDownload(path)

    def download_backup(self, name):
        return BackupDownload(self._backup_file(name))

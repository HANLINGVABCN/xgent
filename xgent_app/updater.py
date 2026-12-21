"""Self-updater, .env persistence, credential verification, and web password helpers."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from xgent_app import web_auth


def should_apply_update_file_impl(
    ns: Dict[str, Any], rel_path: str, overwrite_local_custom_files: bool = True,
) -> bool:
    rel_path = rel_path.replace("\\", "/").strip("/")
    if not rel_path or rel_path.startswith("../") or "/../" in rel_path:
        return False

    parts = [part for part in rel_path.split("/") if part]
    if not parts:
        return False
    if parts[0] == "skill-private":
        return False
    if not overwrite_local_custom_files and parts[0] in ns['UPDATE_LOCAL_CUSTOM_DIRS']:
        return False
    skip_names = ns['UPDATE_SKIP_NAMES']
    if parts[0] in skip_names:
        return False
    if any(part in skip_names for part in parts):
        return False
    if any(rel_path.endswith(suffix) for suffix in ns['UPDATE_SKIP_SUFFIXES']):
        return False
    return True


def backup_local_custom_dirs_impl(ns: Dict[str, Any]) -> Optional[str]:
    project_root = ns['PROJECT_ROOT']
    existing_dirs = [
        (dir_name, os.path.join(project_root, dir_name))
        for dir_name in ns['UPDATE_LOCAL_CUSTOM_DIRS']
        if os.path.isdir(os.path.join(project_root, dir_name))
    ]
    if not existing_dirs:
        return None

    backup_root = ns['UPDATE_BACKUP_DIR']
    os.makedirs(backup_root, exist_ok=True)
    backup_dir = os.path.join(
        backup_root,
        "custom_" + datetime.now().strftime("%Y%m%d_%H%M%S"),
    )
    if os.path.exists(backup_dir):
        backup_dir = f"{backup_dir}_{uuid.uuid4().hex[:6]}"

    os.makedirs(backup_dir, exist_ok=False)
    for dir_name, source_dir in existing_dirs:
        shutil.copytree(source_dir, os.path.join(backup_dir, dir_name))
    return ns['to_display_path'](backup_dir)


def update_env_values_impl(ns: Dict[str, Any], values: Dict[str, str]):
    env_path = str(ns['DATA_PATHS'].env)
    existing_lines: List[str] = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
            existing_lines = f.read().splitlines()

    keys = set(values)
    next_lines = []
    for line in existing_lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            next_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key not in keys:
            next_lines.append(line)

    if next_lines and next_lines[-1].strip():
        next_lines.append("")
    for key, value in values.items():
        clean_value = str(value or "").replace("\r", "").replace("\n", "").strip()
        next_lines.append(f"{key}={clean_value}")

    tmp_path = env_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(next_lines).rstrip() + "\n")
    with contextlib.suppress(Exception):
        os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, env_path)


def set_update_source_impl(ns: Dict[str, Any], update_url: str):
    update_url = str(update_url or "").replace("\r", "").replace("\n", "").strip()
    bot_config = ns['BotConfig']
    bot_config.UPDATE_ZIP_URL = update_url or bot_config.DEFAULT_UPDATE_ZIP_URL
    os.environ["UPDATE_ZIP_URL"] = bot_config.UPDATE_ZIP_URL


def is_test_update_source_impl(ns: Dict[str, Any], update_url: str) -> bool:
    return str(update_url or "").strip() == ns['BotConfig'].TEST_UPDATE_ZIP_URL


def get_update_source_label_impl(ns: Dict[str, Any], update_url: str) -> str:
    if ns['is_test_update_source'](update_url):
        return "原 XGent 测试项目"
    if str(update_url or "").strip() == ns['BotConfig'].NORMAL_UPDATE_ZIP_URL:
        return "XGent 私人项目"
    return "自定义更新源"


def persist_update_github_token_impl(ns: Dict[str, Any], token: str, update_url: Optional[str] = None):
    token = str(token or "").replace("\r", "").replace("\n", "").strip()
    if not token:
        raise ValueError("GitHub Token 不能为空")
    if update_url:
        ns['set_update_source'](update_url)
    ns['BotConfig'].UPDATE_GITHUB_TOKEN = token
    os.environ["UPDATE_GITHUB_TOKEN"] = token
    ns['update_env_values']({"UPDATE_GITHUB_TOKEN": token})


def persist_search_api_key_impl(ns: Dict[str, Any], api_key: str):
    """把 Tavily Key 写入 .env 并立即生效，无需重启。"""
    api_key = str(api_key or "").replace("\r", "").replace("\n", "").strip()
    if not api_key:
        raise ValueError("搜索 API Key 不能为空")
    ns['BotConfig'].TAVILY_API_KEY = api_key
    os.environ["TAVILY_API_KEY"] = api_key
    ns['update_env_values']({"TAVILY_API_KEY": api_key})


def clear_search_api_key_impl(ns: Dict[str, Any]):
    """清除已保存的搜索 Key，search-x 会回到未配置提示。"""
    ns['BotConfig'].TAVILY_API_KEY = ""
    os.environ.pop("TAVILY_API_KEY", None)
    ns['update_env_values']({"TAVILY_API_KEY": ""})


def mask_search_api_key(api_key: str) -> str:
    """只显示尾部 4 位，避免完整 Key 出现在聊天记录里。"""
    api_key = str(api_key or "").strip()
    if not api_key:
        return "未配置"
    if len(api_key) <= 8:
        return "*" * len(api_key)
    return f"{api_key[:6]}...{api_key[-4:]}"


def clear_update_github_token_impl(ns: Dict[str, Any]):
    """清除已保存的 GitHub Token。"""
    ns['BotConfig'].UPDATE_GITHUB_TOKEN = ""
    os.environ.pop("UPDATE_GITHUB_TOKEN", None)
    ns['update_env_values']({"UPDATE_GITHUB_TOKEN": ""})


async def persist_web_password_impl(ns: Dict[str, Any], password: str) -> str:
    """哈希后落库，返回哈希串。"""
    password = str(password or "").strip()
    if not password:
        raise ValueError("密码不能为空")
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    digest = web_auth.hash_password(password)
    await ns['UserDataManager'].save_config(ns['WEB_PASSWORD_CONFIG_KEY'], digest)
    ns['UserDataManager'].set('_web_has_password', True)
    return digest


async def read_web_password_hash_impl(ns: Dict[str, Any], fresh: bool = False) -> str:
    """按需读库。哈希不进 UserDataManager 内存快照，避免被顺手打进日志。"""
    db = await ns['BotMemoryDB'].get_instance()
    key = ns['WEB_PASSWORD_CONFIG_KEY']
    if fresh:
        return str(await db.get_config_fresh(key, '') or '')
    return str(await db.get_config(key, '') or '')


async def clear_web_password_impl(ns: Dict[str, Any]) -> None:
    await ns['UserDataManager'].save_config(ns['WEB_PASSWORD_CONFIG_KEY'], '')
    ns['UserDataManager'].set('_web_has_password', False)


def mask_web_password(password_hash: str) -> str:
    return web_auth.mask_password_hash(password_hash)


def mask_update_github_token(token: str) -> str:
    """只显示首尾，避免完整 Token 出现在聊天记录里。"""
    token = str(token or "").strip()
    if not token:
        return "未配置"
    if len(token) <= 12:
        return "*" * len(token)
    return f"{token[:10]}...{token[-4:]}"


def github_api_status(url: str, token: str) -> int:
    """对 GitHub API 发一次 GET，只返回状态码。"""
    request = urllib.request.Request(url, headers={
        "User-Agent": "xgent-telegram-updater",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return int(response.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def github_repo_api_url(update_url: str) -> str:
    """从 zipball 地址推出仓库 API 地址，用于权限校验。"""
    match = re.match(
        r"https://api\.github\.com/repos/([^/]+)/([^/]+)/zipball",
        str(update_url or "").strip(),
    )
    if not match:
        return ""
    return f"https://api.github.com/repos/{match.group(1)}/{match.group(2)}"


def verify_update_github_token_impl(ns: Dict[str, Any], token: str, update_url: str) -> Dict[str, Any]:
    """分两步验证 Token，区分「Token 本身无效」和「没授权这个仓库」。"""
    token = str(token or "").strip()
    if not token:
        return {"ok": False, "reason": "empty", "message": "Token 为空。"}

    if "\\" in token:
        return {
            "ok": False,
            "reason": "escaped",
            "message": (
                "Token 里含有反斜杠 <code>\\</code>，说明被转义过。\n"
                "请重新发送一次原始 Token。"
            ),
        }

    status_fn = ns['_github_api_status']
    try:
        user_status = status_fn("https://api.github.com/user", token)
    except Exception as e:
        return {
            "ok": False,
            "reason": "network",
            "message": f"无法连接 GitHub：{str(e)[:150]}",
        }

    if user_status == 401:
        return {
            "ok": False,
            "reason": "invalid_token",
            "message": (
                "Token 无效或已过期（GitHub 返回 401）。\n\n"
                "请到 GitHub → Settings → Developer settings → "
                "Personal access tokens 重新生成，注意复制完整、不要漏字符。"
            ),
        }
    if user_status != 200:
        return {
            "ok": False,
            "reason": "unexpected",
            "message": f"验证身份时 GitHub 返回 HTTP {user_status}。",
        }

    repo_api = ns['github_repo_api_url'](update_url)
    if not repo_api:
        return {"ok": True, "reason": "user_only", "message": "Token 有效。"}

    try:
        repo_status = status_fn(repo_api, token)
    except Exception as e:
        return {
            "ok": False,
            "reason": "network",
            "message": f"无法连接 GitHub：{str(e)[:150]}",
        }

    if repo_status == 200:
        return {"ok": True, "reason": "ok", "message": "Token 有效，且可以访问该仓库。"}

    if repo_status in (403, 404):
        return {
            "ok": False,
            "reason": "no_repo_access",
            "message": (
                "Token 本身有效，但<b>访问不到这个仓库</b>。\n\n"
                "生成 Fine-grained Token 时必须同时满足：\n"
                "1️⃣ <b>Repository access</b> → 选 <code>Only select repositories</code> "
                "→ 勾上目标仓库\n"
                "2️⃣ <b>Permissions</b> → <code>Repository permissions</code> → "
                "<code>Contents</code> → 设为 <b>Read-only</b>\n\n"
                "第 2 条默认是 No access，最容易漏掉。"
            ),
        }

    return {
        "ok": False,
        "reason": "unexpected",
        "message": f"访问仓库时 GitHub 返回 HTTP {repo_status}。",
    }


def should_send_github_update_token(update_url: str) -> bool:
    host = (urllib.parse.urlparse(update_url).hostname or "").lower()
    return host == "github.com" or host == "api.github.com" or host.endswith(".github.com")


def build_update_download_request_impl(
    ns: Dict[str, Any], update_url: Any = None, token: Any = None,
) -> urllib.request.Request:
    bot_config = ns['BotConfig']
    update_url = update_url or bot_config.UPDATE_ZIP_URL
    token = bot_config.UPDATE_GITHUB_TOKEN if token is None else token
    headers = {
        "User-Agent": "xgent-telegram-updater",
        "Accept": "application/vnd.github+json",
    }
    if token and ns['should_send_github_update_token'](update_url):
        headers["Authorization"] = f"Bearer {token}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return urllib.request.Request(update_url, headers=headers)


def format_update_download_error_impl(ns: Dict[str, Any], e: urllib.error.HTTPError) -> str:
    if e.code in {401, 403, 404}:
        auth_hint = (
            "已读取 UPDATE_GITHUB_TOKEN，但访问被拒绝。"
            "多半是 Token 没授权这个仓库：生成 Fine-grained Token 时要选 "
            "Only select repositories 勾上目标仓库，并把 Contents 设为 Read-only。"
            "可在「更多设置 → 凭据配置 → GitHub Token → 验证 Token」查看具体原因。"
            if ns['BotConfig'].UPDATE_GITHUB_TOKEN
            else "如果仓库是私有仓库，请在「更多设置 → 凭据配置 → GitHub Token」设置 Token。"
        )
        return f"更新源访问失败（HTTP {e.code}）。{auth_hint}"
    return f"下载更新包失败（HTTP {e.code}）。"


def download_and_apply_project_update_impl(
    ns: Dict[str, Any],
    overwrite_local_custom_files: bool = True,
    *,
    update_url: Any = None,
    token: Any = None,
) -> Dict[str, Any]:
    from xgent_app.conversations import ExecutionFileLock
    lock = ExecutionFileLock(os.path.join(ns['PROJECT_ROOT'], '.project-update'))
    if not lock.acquire():
        raise RuntimeError('另一个更新正在进行，请等待完成。')
    try:
        return ns['_apply_project_update'](
            overwrite_local_custom_files, update_url=update_url, token=token,
        )
    finally:
        lock.release()


def apply_project_update_impl(
    ns: Dict[str, Any],
    overwrite_local_custom_files: bool = True,
    *,
    update_url: Any = None,
    token: Any = None,
) -> Dict[str, Any]:
    """Download the configured zipball and overwrite tracked project files in-place."""
    project_root = ns['PROJECT_ROOT']
    copied_files: List[str] = []
    skipped_local_custom_files = 0
    backup_path = ns['backup_local_custom_dirs']() if overwrite_local_custom_files else None

    with tempfile.TemporaryDirectory(prefix="xgent-telegram-update-") as tmp_dir:
        zip_path = os.path.join(tmp_dir, "source.zip")
        request = ns['build_update_download_request'](update_url, token)

        max_download_bytes = 200 * 1024 * 1024
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                total_downloaded = 0
                with open(zip_path, "wb") as out_file:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total_downloaded += len(chunk)
                        if total_downloaded > max_download_bytes:
                            raise RuntimeError("更新包体积超出限制（>200MB），可能为异常文件，已中止下载。")
                        out_file.write(chunk)
        except urllib.error.HTTPError as e:
            raise RuntimeError(ns['format_update_download_error'](e)) from e

        max_decompressed_bytes = 500 * 1024 * 1024
        total_decompressed = 0

        code_revision = None
        custom_dirs = ns['UPDATE_LOCAL_CUSTOM_DIRS']
        should_apply = ns['should_apply_update_file']
        with zipfile.ZipFile(zip_path) as archive:
            comment = archive.comment.decode('ascii', 'ignore').strip()
            if re.fullmatch(r'[a-f0-9]{40}', comment):
                code_revision = comment
            roots = {member.filename.split('/')[0] for member in archive.infolist()}
            if not code_revision and len(roots) == 1:
                match = re.search(r'-([a-f0-9]{7,40})$', next(iter(roots)))
                if match:
                    code_revision = match[1]
            for member in archive.infolist():
                if member.is_dir():
                    continue
                if member.file_size > 100 * 1024 * 1024:
                    continue

                member_name = member.filename.replace("\\", "/")
                parts = [part for part in member_name.split("/") if part]
                if len(parts) < 2:
                    continue

                rel_path = "/".join(parts[1:])
                if rel_path.split("/", 1)[0] in custom_dirs and not overwrite_local_custom_files:
                    skipped_local_custom_files += 1
                    continue
                if not should_apply(rel_path, overwrite_local_custom_files=overwrite_local_custom_files):
                    continue

                target_path = os.path.abspath(os.path.join(project_root, *rel_path.split("/")))
                if not target_path.startswith(project_root + os.sep):
                    continue

                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with archive.open(member) as src, open(target_path, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_decompressed += len(chunk)
                        if total_decompressed > max_decompressed_bytes:
                            raise RuntimeError("更新包解压后体积超出限制（>500MB），可能为 zip 炸弹，已中止。")
                        dst.write(chunk)

                mode = (member.external_attr >> 16) & 0o777
                if mode:
                    with contextlib.suppress(Exception):
                        os.chmod(target_path, mode)
                elif rel_path.endswith(".sh"):
                    with contextlib.suppress(Exception):
                        os.chmod(target_path, os.stat(target_path).st_mode | 0o755)

                copied_files.append(rel_path)
        if code_revision:
            with open(os.path.join(project_root, '.xgent-version'), 'w', encoding='utf-8') as handle:
                handle.write(code_revision)

    return {
        "source": update_url or ns['BotConfig'].UPDATE_ZIP_URL,
        "count": len(copied_files),
        "files": copied_files[:30],
        "truncated": len(copied_files) > 30,
        "overwrite_local_custom_files": overwrite_local_custom_files,
        "backup_path": backup_path,
        "skipped_local_custom_files": skipped_local_custom_files,
    }

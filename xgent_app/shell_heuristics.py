"""终端控制序列清理、交互提示/长驻命令启发式判断、异步进程树终止与信号死因诊断。

从 `xgent_app/sections/shell_triggers.py` 拆出，纯函数无共享命名空间依赖。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)


def strip_terminal_control_sequences(text: str) -> str:
    cleaned = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text or '')
    cleaned = re.sub(r'\x1b\][^\x07]*(?:\x07|\x1b\\)', '', cleaned)
    return cleaned


def looks_like_interactive_prompt(text: str) -> bool:
    if not text:
        return False
    sample = strip_terminal_control_sequences(text[-3000:])
    lines = [line.rstrip() for line in sample.replace('\r', '\n').splitlines() if line.strip()]
    if not lines:
        stripped = sample.strip()
        if not stripped:
            return False
        lines = [stripped]

    recent = lines[-12:]
    tail = "\n".join(recent)
    tail_lower = tail.lower()
    prompt_patterns = (
        r'[\(\[]\s*y(?:es)?\s*/\s*n(?:o)?\s*[\)\]]',
        r'\byes\s*/\s*no\b',
        r'\bare\s+you\s+sure\b',
        r'\bdo\s+you\s+want\b',
        r'\bcontinue\?',
        r'\bconfirm(?:ation)?\b',
        r'\bpress\s+(?:any\s+)?key\b',
        r'\bpassword\s*[:：]?\s*$',
        r'\bpassphrase\s*[:：]?\s*$',
        r'\busername\s*[:：]?\s*$',
        r'\blogin\s*[:：]?\s*$',
        r'请输入',
        r'请选择',
        r'是否',
        r'确认',
        r'按任意键',
    )
    if any(re.search(pattern, tail_lower, re.IGNORECASE | re.MULTILINE) for pattern in prompt_patterns):
        return True

    menu_item_count = sum(
        1 for line in recent
        if re.match(r'^\s*(?:\d+|[a-zA-Z])[\).\、:：]\s+\S+', line)
    )
    if menu_item_count >= 2 and re.search(r'(select|choice|choose|输入|选择|选项|序号|菜单)', tail_lower):
        return True

    last = recent[-1].strip()
    lower_last = last.lower()
    if re.search(r'(^|\s)(?:[\w.-]+@[\w.-]+(?::[^\r\n]*)?|bash-[\d.]+|sh|zsh|fish|root)(?:[#>$])\s*$', last):
        return True
    repl_prompt_patterns = (
        r'^\s*(?:>>>|\.\.\.|>)\s*$',
        r'^\s*In\s+\[\d+\]:\s*$',
        r'^\s*(?:mysql|sqlite|redis|psql|node)(?:\s*\([^)]*\))?>\s*$',
    )
    if any(re.search(pattern, last, re.IGNORECASE) for pattern in repl_prompt_patterns):
        return True
    if re.search(r'(?:password|passphrase|username|login)\s*[:：]\s*$', lower_last):
        return True
    if re.search(
        r'(?:enter|input|select|choose|choice|confirm|continue|press|type|'
        r'请输入|输入|选择|选项|确认|继续|按).{0,80}(?:[?:：>]|$)\s*$',
        lower_last,
    ):
        return True
    if last.endswith('?') and len(last) <= 180:
        return True
    return False


def looks_like_long_running_command(command: str) -> bool:
    cmd = (command or '').lower()
    patterns = (
        r'(^|[\s;&|])tail\b(?=[^;&|]*?(?:\s|=)(?:-f|--follow(?:=[^\s;&|]+)?)(?:\s|=|$))',
        r'(^|[\s;&|])journalctl\b(?=[^;&|]*?(?:\s|=)(?:-f|--follow)(?:\s|=|$))',
        r'(^|[\s;&|])docker\s+logs\b(?=[^;&|]*?(?:\s|=)(?:-f|--follow)(?:\s|=|$|[a-z]))',
        r'(^|[\s;&|])kubectl\s+logs\b(?=[^;&|]*?(?:\s|=)(?:-f|--follow)(?:\s|=|$|[a-z]))',
        r'(^|[\s;&|])(pm2)\s+logs\b',
        r'(^|[\s;&|])(watch|top|htop|btop|less|more|man|vim|vi|nano|ssh|tmux|screen)(\s|$)',
        r'(^|[\s;&|])(bash|sh|zsh|fish)(\s+(-i|--login|-l))*\s*$',
        r'(^|[\s;&|])(python|python3|node|ipython)\s*$',
        r'(^|[\s;&|])(mysql|psql|sqlite3|redis-cli)(\s|$)',
        r'(^|[\s;&|])ping\b(?![^;&|]*\s-(?:c|n)\s*\d)',
        r'(^|[\s;&|])sleep\s+(?:infinity|inf)\b',
        r'(^|[\s;&|])yes\b',
        r'\bwhile\s+true\b',
        r'\bfor\s+;;\s+do\b',
        r'(^|[\s;&|])python(?:3)?\s+-m\s+http\.server\b',
        r'(^|[\s;&|])(flask|streamlit)\s+run\b',
        r'(^|[\s;&|])(celery|rq)\s+worker\b',
        r'(^|[\s;&|])(vite|next|nuxt|astro)\b.*\b(dev|start|preview)\b',
        r'(^|[\s;&|])(cmd|cmd\.exe)\b.*\s/[qdkc]*k\b',
        r'(^|[\s;&|])(powershell|powershell\.exe|pwsh|pwsh\.exe)\b.*\s-(noexit|noe)\b',
        r'(^|[\s;&|])(python|python3|node|npm|pnpm|yarn|bun|uvicorn|gunicorn)\b.*\b(serve|server|dev|start|runserver)\b',
    )
    return any(re.search(pattern, cmd) for pattern in patterns)


async def terminate_async_process(process: Any):
    if process is None or process.returncode is not None:
        return
    try:
        if os.name != 'nt':
            import signal

            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            try:
                killer = await asyncio.create_subprocess_exec(
                    'taskkill', '/PID', str(process.pid), '/T', '/F',
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.communicate()
            except Exception:
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            if os.name != 'nt':
                import signal

                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            else:
                process.kill()
            await process.wait()
    except ProcessLookupError:
        pass
    except Exception as e:
        logger.warning(f"终止命令进程失败: {e}")


_SELF_MATCH_KILL_RE = re.compile(
    r'\bpkill\b[^|;&\n]*\s-\w*f'
    r'|\bpgrep\b[^|;&\n]*\s-\w*f'
    r'|\bxargs\s+(?:-\w+\s+)*kill\b'
)


def diagnose_signal_death(command: str, return_code: int) -> str:
    """进程被 SIGTERM/SIGKILL 终止时返回死因提示，供回传给模型。

    信号本身不含凶手信息，因此只依据命令文本证据分层提示，措辞避免绝对化：
    命令里有按命令行文本匹配的 kill 模式时给高置信提示，否则给开放性提示。
    """
    if return_code not in (-15, -9):
        return ''
    sig = 'SIGTERM(-15)' if return_code == -15 else 'SIGKILL(-9)'
    if _SELF_MATCH_KILL_RE.search(command):
        return (
            f'🩺 诊断: 进程被 {sig} 终止，且命令里含按命令行文本匹配的 kill 模式'
            '（pkill -f / pgrep -f / ps|grep|xargs kill 一类）。'
            '整段脚本文本就是执行它的 shell 自己的 argv，这类模式极可能匹配到'
            '执行命令的 shell 自身，相当于命令杀死了自己。'
            '请改用 PID 文件管理后台进程: 启动 `nohup ... > xx.log 2>&1 & echo $! > xx.pid`，'
            '停止 `kill "$(cat xx.pid)"`。'
        )
    return (
        f'🩺 诊断: 进程被 {sig} 终止（非超时、非手动停止）。可能原因: 内存不足被 '
        'OOM killer 杀掉(-9 常见)、其他会话或系统管理员的 kill、命令自身逻辑。'
        "可用 `dmesg -T | grep -iE 'oom|killed process'` 查证是否 OOM。"
    )

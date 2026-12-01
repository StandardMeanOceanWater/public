#!/usr/bin/env python3
"""autorun.py — 開下一棒的 Hermes session：看得見、接得手、留收據。

開棒流程做四件事：
  1. 讀指定的接力檔（格式見 `relay_baton.md`），取出「最終目標」「換手條件」。
   「現在在哪」不是必填欄位：缺值時讀 STATUS.md 的「## 0. 目前位置」節，
   避免兩份文件各寫一份位置而漂移。
     前五個非空行有停止句，或「啟動授權」不是 YES，就不開棒——開棒由人決定。
     `--dry-run` 仍可預覽並列出禁止原因。
  2. 組開場訊息：附上檔案位置、STATUS.md 現況與接力檔有效正文，要求新對話首回合
     唯讀回述四項對齊欄位（自動接力經決策模型審核通過即自動派工）；結尾帶 `autorun-nonce: <uuid4 hex>`。
  3. 開棒（預設 desktop）：從來源對話取得標題，自動編號，只建立新對話並送出訊息。
     Windows 下 CLI 自動開窗易受終端環境影響，預設走 desktop gateway。
     cli／live 模式仍保留，但只供除錯；oneshot 跑完就退出。
  4. 用 nonce 在 state.db（唯讀）找回「原文完全相同」的那一則 user 訊息：
     恰好一筆 → 那個 session 就是這一棒的正式身分；再用 `hermes://open/<id>` 開到桌面，
     以 logs/desktop.log 新增的完整行當「真的開了」的證據。

另有兩個唯讀工具，不開對話：`--read-active`（只輸出退休標記之前的正文）、
`--check-context`（查一次上下文用量，達固定門檻回報應準備交棒）。


CLI 舊路徑仍按完整 title 續跑，不支援自動編號；目前禁止用它試跑。

已知限制（都是實測撞到的，不要再踩）：
  * `-c <title> --create-if-missing` 走的是「續跑」路徑。任何 launch override
    （`--max-turns`、`--run-budget`、`-m`、`--in`）在 title 已存在時會被拒：
      Error: Resume retains gateway session policy; creation overrides are unsupported on resume.
    症狀是「對話開了，提示詞沒進去」。所以本檔不傳那兩個上限旗標；上限改寫進開場訊息，
    oneshot 另外用 subprocess timeout 硬殺。
  * 第一次用 `-c <title>` 建立時也走同一條路徑：title 只要存在過，之後都算續跑。
  * 開到桌面用 `hermes://open/<session_id>`（桌面已註冊此 protocol）。
    證據取自 logs/desktop.log 的 `[deeplink] delivered open/<id>`；沒有這行就不算開了。
    桌面只是方便：開不起來仍然 exit 0，status=ok_desktop_failed。
  * Windows only：CREATE_NEW_CONSOLE、`hermes://`、`taskkill`。

用法：
    python3 ./autorun.py \
        --baton ./relay_baton.md \
        --source-session "來源對話ID" --title-note "短敘述" --dry-run

離開碼：0 正常（含 ok_desktop_failed）｜2 開不起來或驗證失敗｜3 參數或接力檔有問題
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "_out"
PROMPT_DIR = OUT_DIR / "prompts"

# 等訊息落地的上限。live 要等 CLI 起來並寫入 DB；oneshot 已經跑完，只需等寫入延遲。
LIVE_WAIT_S = 90.0
ONESHOT_WAIT_S = 10.0
DESKTOP_WAIT_S = 6.0

# 接力檔的摘要欄位；正式進度在 STATUS，固定規範在 AGENT。
FIELD_GOAL = "最終目標"       # 要達成什麼，不寫怎麼做
FIELD_HANDOFF = "換手條件"    # 什麼情況把棒子交回人
FIELD_APPROVAL = "啟動授權"   # 只有 YES 才開棒；範本預設 NO
FIELD_WHERE = "現在在哪"      # 選填；缺值時由 STATUS.md 的「## 0. 目前位置」節提供
FIELD_ANCHOR = "錨點"         # 雙證：接力檔與 STATUS 各寫一份同值；兩份不符只警告，以 STATUS 為準
FIELD_EXTRA_REVIEW = "審核加項"  # 選填，可重複最多 6 條；併入首回合自動審核單
MAX_EXTRA_REVIEW_QUESTIONS = 6
FIELDS = (FIELD_GOAL, FIELD_HANDOFF, FIELD_APPROVAL, FIELD_WHERE, FIELD_ANCHOR)

APPROVAL_YES = "YES"
NONCE_LINE = "autorun-nonce:"    # 開場訊息最後一行；送達判斷只認這一行帶的 uuid
RETIRE_MARK = "<!-- ====="   # 退休區起點；這行之後是歷史，不參與解析

# 第一行開關：人要開棒時，把這一整行刪掉（不是只刪 `#`）。
# 只刪 `#` 的話，剩下的字還是「停止以下自動流程」，意思與啟動相反。
STOP_LINE_MARKS = ("#停止以下自動流程", "# 停止以下自動流程", "停止以下自動流程")
START_LINE_MARKS = ("自動接力：啟動", "自動接力:啟動")

SESSION_ID_OK = re.compile(r"^[A-Za-z0-9_\-]+$")
CONTROL_CHARS = re.compile(r"[\x00-\x1f]")   # 換行、Tab、ESC…一律不進命令列

# 只警告、不改變結果的檢查（USER 裁定：第 4-7 條與 D 類改警告）。
# 一律同時寫 stderr 與目前的日誌；relay 路段把 sink 接到 JSONL 的 warning 事件。
WARNINGS: list[str] = []
_WARN_SINK = None


def warn(message: str) -> None:
    """記一行警告。呼叫端繼續執行，不拋例外、不等待人工確認。"""
    WARNINGS.append(message)
    print(f"warning: {message}", file=sys.stderr, flush=True)
    sink = _WARN_SINK
    if sink is not None:
        try:
            sink(message)
        except Exception:   # 日誌寫不進去不影響工作；失敗本身已由 record 之外的路徑回報
            pass


class Fail(Exception):
    """帶離開碼的失敗；訊息要能直接指出哪裡壞。"""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 接手檔

_PLACEHOLDER_EXACT = re.compile(r"^(\[待填\]|TODO|TBD|待填|待填寫|請填|請填寫)$", re.IGNORECASE)
_PLACEHOLDER_ANGLE = re.compile(r"<[^<>\n]*>")


def _active_region(text: str) -> str:
    """只留退休區之前的正文。退休區在檔尾註解裡，可能有舊欄位，不該參與解析。"""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith(RETIRE_MARK):
            return "\n".join(lines[:index])
    return text


def _strip_decoration(value: str) -> str:
    """只剝掉「包住整個值」的成對 `**` 或 `__`。

    值裡面出現的 `**`（`src/**/task.py`）與 `__`（`foo__bar`）原樣保留：
    它們是路徑的一部分，刪掉就變成錯的路徑（外審 P0-3）。
    """
    text = value.strip()
    for mark in ("**", "__"):
        if len(text) > 4 and text.startswith(mark) and text.endswith(mark):
            return text[len(mark):-len(mark)].strip()
    return text


def _is_filled(value: str | None) -> bool:
    """佔位符規則：值含 `<…>`，或整值是 [待填]／TODO／TBD／待填 → 視為沒填。

    只認「整值」是佔位符：`[整理文件]`、`TODO 表 A-1 全部完成` 都是正常值，要放行。
    """
    if not value or not value.strip():
        return False
    if _PLACEHOLDER_ANGLE.search(value):
        return False
    return not _PLACEHOLDER_EXACT.match(value.strip())


def _field_values(text: str, name: str) -> list[str]:
    """抓所有 `欄位：值` 的行內寫法。容許前置 `- `、`* `、`> `、`###` 與粗體欄名。

    值取到行尾為止；不支援「標題底下寫一段」——那是折行無聲丟失的來源，本版已刪。
    """
    pattern = re.compile(
        rf"^[ \t>]*(?:[-*][ \t]+)?#{{0,6}}[ \t]*(?:\*\*|__)?{re.escape(name)}(?:\*\*|__)?"
        rf"[ \t]*[:：][ \t]*(?P<value>.*)$",
        re.MULTILINE)
    return [m.group("value") for m in pattern.finditer(text)]


def _auto_switch(body: str) -> tuple[bool, str]:
    """第一行開關。回傳 (是否允許自動開棒, 那一行的原文)。

    停止句只要出現在「前五個非空行」內就停；`#` 只是 Markdown 的標題／註解樣式，
    程式不看 `#`，看文字。要啟動就把那一整行刪掉，或改寫成 `自動接力：啟動`。
    只掃前幾行，是為了不讓正文引用「停止以下自動流程」這句話時誤擋。
    """
    seen = 0
    start_line = ""
    for raw in body.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        seen += 1
        # Strip only leading quote markers. Keep the original line for diagnostics.
        stop_text = re.sub(r"^(?:>[ \t]*)+", "", line)
        if stop_text.startswith(STOP_LINE_MARKS):
            return False, line
        if line.startswith(START_LINE_MARKS) and not start_line:
            start_line = line
        if seen >= 5:
            break
    return True, start_line    # 沒設開關仍允許；授權欄是另一道閘門。


def read_handoff(path: Path) -> dict:
    """讀唯一一份接力檔。回傳 goal／handoff_when／launch_approved／where_now 與檔案指紋。

    只驗必要欄位與佔位符；不合就 Fail(3)。`啟動授權` 不是 YES 不算讀取失敗，
    回 launch_approved=False，由 main 決定 exit 3——閘門的訊息要指出是哪一行要改。
    """
    if not path.is_file():
        raise Fail(f"接力檔不存在：{path}", 3)
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except OSError as exc:
        raise Fail(f"接力檔讀不了：{path}（{exc}）", 3)
    except UnicodeDecodeError:
        raise Fail(f"接力檔不是 UTF-8：{path}（請另存為 UTF-8）", 3)
    if not text.strip():
        raise Fail(f"接力檔是空的：{path}", 3)

    # Keep source bytes for the fingerprint, but normalize text before embedding it.
    # Otherwise Windows newline translation changes the delivered prompt on a file round trip.
    body = _active_region(text).replace(chr(13) + chr(10), chr(10)).replace(chr(13), chr(10))
    lines = body.splitlines()
    match = re.search(r"(?m)^<!-- relay:fixed:end -->$", body)
    if match:
        body = body[:match.end()] + "\n"
    ready = [line.removeprefix('relay-ready: ') for line in body.splitlines() if line.startswith('relay-ready: ')]
    if ready:
        body = ''.join(line for line in body.splitlines(keepends=True) if not line.startswith('relay-ready: '))
    auto_enabled, auto_line = _auto_switch(body)
    values: dict[str, str | None] = {}
    for name in FIELDS:
        found = _field_values(body, name)
        if len(found) > 1:
            raise Fail(f"接力檔的「{name}」出現 {len(found)} 次（只准一次，值寫在同一行）：{path}", 3)
        values[name] = _strip_decoration(found[0]) if found else None

    # 「現在在哪」自 2026-11-22 起不是必填：位置只寫在 STATUS.md，接力檔不再複寫一份。
    # 缺值時由 build_prompt 讀 STATUS 的「## 0. 目前位置」，避免兩份文件互相漂移。
    missing = [n for n in (FIELD_GOAL, FIELD_HANDOFF) if not _is_filled(values[n])]
    if missing:
        raise Fail(f"接力檔缺欄位或值沒填：{'、'.join(missing)}（路徑 {path}）", 3)

    extra_raw = _field_values(body, FIELD_EXTRA_REVIEW)
    if len(extra_raw) > MAX_EXTRA_REVIEW_QUESTIONS:
        raise Fail(
            f"接力檔的「{FIELD_EXTRA_REVIEW}」出現 {len(extra_raw)} 條（最多 {MAX_EXTRA_REVIEW_QUESTIONS} 條）：{path}", 3
        )
    extra_reviews: list[str] = []
    for item in extra_raw:
        cleaned = _strip_decoration(item).strip()
        if not _is_filled(cleaned):
            raise Fail(f"接力檔的「{FIELD_EXTRA_REVIEW}」不可留空或保留佔位符：{path}", 3)
        if CONTROL_CHARS.search(cleaned):
            raise Fail(f"接力檔的「{FIELD_EXTRA_REVIEW}」含控制字元：{path}", 3)
        extra_reviews.append(cleaned)

    approval = values[FIELD_APPROVAL]
    approved = _is_filled(approval) and approval.strip().upper() == APPROVAL_YES
    return {
        "path": str(path),
        "goal": values[FIELD_GOAL],
        "handoff_when": values[FIELD_HANDOFF],
        "launch_approved": approved,
        "approval": approval,
        "body": body,
        "ready": ready,
        "where_now": values[FIELD_WHERE],
        "anchor": values[FIELD_ANCHOR],
        "extra_reviews": extra_reviews,
        "auto_enabled": auto_enabled,
        "auto_line": auto_line,
        "chars": len(text),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


CWD_FIELDS = ('CWD:', 'CMD:', 'Project root:')   # 契約欄位與 ABC 範本的兩種舊寫法


def _path_value(raw: str) -> str:
    """去掉前後空白，以及把整個值包住的 `、' 或 "（範本印出來常帶反引號）。"""
    value = raw.strip()
    for mark in ('`', '"', "'"):
        if len(value) > 1 and value.startswith(mark) and value.endswith(mark):
            value = value[1:-1].strip()
    return value


def project_cwd(agent_text: str, baton_text: str, requested: str | None) -> str:
    """Only the active AGENT field can select a directory. Other values are assertions.

    `CWD:` 是契約；`CMD:` 與 `Project root:` 是 ABC 範本的舊寫法，照收，但三者合起來
    仍然只准一個值，避免兩行各寫一個目錄時猜錯。
    """
    def fields(text):
        return [_path_value(line.partition(':')[2]) for line in text.splitlines()
                if line.lstrip().startswith(CWD_FIELDS)]

    roots, copies = fields(agent_text), fields(baton_text)
    if len(roots) != 1 or len(copies) > 1:
        raise Fail('AGENT.md 必須有唯一 CWD:；接力檔不可重複 CWD:', 3)
    root = roots[0]
    for label, value in [('AGENT.md', root), *[('接力檔', v) for v in copies],
                         *([('--cwd', _path_value(requested))] if requested is not None else [])]:
        p = Path(value)
        if p != Path(root):
            raise Fail(f'{label} CWD 不符：{value}；AGENT.md 指定 {root}', 3)
    if not Path(root).is_dir():
        raise Fail(f'AGENT.md 的 CWD 目錄不存在：{root}', 3)
    return root


STATUS_WHERE_HEAD = "目前位置"


def status_where(status_text: str) -> str:
    """從 STATUS 的「目前位置」節取一句交接位置；找不到回空字串。

    位置只寫在 STATUS：接力檔不複寫一份，避免兩份文件漂移。
    只認第一個標題含「目前位置」的 `## ` 節；取該節非空行（去掉清單符號）併成一句。
    """
    inside = False
    parts: list[str] = []
    for raw in status_text.splitlines():
        line = raw.strip()
        if not inside:
            if line.startswith("## ") and STATUS_WHERE_HEAD in line:
                inside = True
            continue
        if line.startswith("## "):
            break
        if line:
            parts.append(re.sub(r"^[-*][ \t]+", "", line))
    text = "；".join(parts)
    return text[:300] + "…" if len(text) > 300 else text


def _resolve_sys_file(root: Path, stem: str, *, err_cls=Fail) -> Path:
    """優先解析全大寫 `<STEM>.MD`（ABC §2.2 新慣例），不存在時相容舊版 `<STEM>.md`。

    於區分大小寫之檔案系統或同目錄內若同時存在多份同名異寫（含 `Agent.md` 等混寫），
    視為雙重真相來源矛盾並拒絕啟動。
    """
    root = Path(root).resolve()
    upper_name = f"{stem}.MD"
    lower_name = f"{stem}.md"
    if not root.is_dir():
        return root / upper_name
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        msg = f"無法讀取專案目錄 {root}：{exc}"
        raise Hold(msg) if err_cls is Hold else Fail(msg, 3)
    matches = sorted({p.name for p in entries if p.name.lower() == lower_name.lower()})
    if len(matches) > 1:
        msg = f"專案目錄同時存在多份 {stem} 檔案（{', '.join(matches)}）；請移除重複舊檔"
        raise Hold(msg) if err_cls is Hold else Fail(msg, 3)
    if len(matches) == 1:
        name = matches[0]
        if name not in (upper_name, lower_name):
            msg = f"系統檔大小寫不合規範：{name}（僅允許 {upper_name} 或舊版 {lower_name}）"
            raise Hold(msg) if err_cls is Hold else Fail(msg, 3)
        return root / name
    return root / upper_name


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


_ACTIVE_LOCK_TOKENS: dict[str, str] = {}
_LOCK_OFFSET = 1048576  # 1 MiB: lock beyond EOF on Windows so _read_lock_info can read JSON cleanly


def _ensure_project_out_dir(project_root: Path) -> Path:
    out_dir = Path(project_root).resolve() / "_out"
    is_junction = getattr(out_dir, "is_junction", lambda: False)()
    if out_dir.is_symlink() or is_junction:
        raise Fail("relay output (_out) must stay inside the project and not be a link/junction", 3)
    if out_dir.exists():
        if not out_dir.is_dir():
            raise Fail("relay output (_out) must be a directory", 3)
        if out_dir.resolve() != out_dir:
            raise Fail("relay output (_out) must stay inside the project and not be a link/junction", 3)
    return out_dir


def _controller_lock_path(project_root: Path) -> Path:
    return Path(project_root).resolve() / "_out" / ".controller.lock"


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _read_lock_info(lock_path: Path) -> tuple[str, str]:
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("pid", "unknown")), str(data.get("token", "")).strip()
    except (OSError, ValueError, TypeError):
        pass
    return "unknown", ""


def _assert_no_foreign_controller(project_root: Path, *, allow_launcher_token: bool = False) -> None:
    root = Path(project_root).resolve()
    out_dir = _ensure_project_out_dir(root)
    lock_path = out_dir / ".controller.lock"
    if not lock_path.is_file():
        return
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except OSError:
        if not lock_path.is_file():
            return
        raise Fail("無法檢查接力控制器鎖定檔", 3)
    try:
        try:
            _lock_fd(fd)
        except OSError:
            pid, lock_tok = _read_lock_info(lock_path)
            if allow_launcher_token:
                env_tok = os.environ.get("_AUTORUN_CONTROLLER_TOKEN", "").strip()
                if env_tok and lock_tok and hmac.compare_digest(env_tok, lock_tok):
                    return
            raise Fail(f"本專案已有執行中的接力控制器（PID {pid}）；禁止重複啟動或由工作棒自行開棒", 3)
        _unlock_fd(fd)
    finally:
        os.close(fd)


@contextmanager
def _acquire_controller_lock(project_root: Path):
    root = Path(project_root).resolve()
    out_dir = _ensure_project_out_dir(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".controller.lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            _lock_fd(fd)
        except OSError:
            pid, _ = _read_lock_info(lock_path)
            raise Fail(f"本專案已有執行中的接力控制器（PID {pid}）；禁止重複啟動或由工作棒自行開棒", 3)
        token = uuid.uuid4().hex
        payload = json.dumps(
            {"pid": os.getpid(), "token": token, "time": datetime.now().astimezone().isoformat()},
            ensure_ascii=False,
        ).encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, len(payload))
        os.fsync(fd)
        _ACTIVE_LOCK_TOKENS[str(root)] = token
        try:
            yield lock_path
        finally:
            _ACTIVE_LOCK_TOKENS.pop(str(root), None)
            _unlock_fd(fd)
            os.close(fd)
            fd = -1
            try:
                lock_path.unlink()
            except OSError:
                pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def build_prompt(handoff: dict, max_turns: int, run_budget: int, nonce: str, *, agent_text=None) -> str:
    """Supply active source text, not instructions to read the complete files."""
    root = Path(handoff["path"]).parent
    agent_path = Path(handoff.get("agent_path") or _resolve_sys_file(root, "AGENT")).resolve()
    status_path = Path(handoff.get("status_path") or _resolve_sys_file(root, "STATUS")).resolve()
    if len({agent_path, status_path, Path(handoff["path"]).resolve()}) != 3:
        raise Fail("AGENT、STATUS 與接力檔必須是不同檔案", 3)
    if agent_text is None:
        agent_text = read_active(agent_path)
    status_text = read_active(status_path)
    handoff["where_now"] = status_where(status_text) or "未提供（STATUS.md 沒有目前位置）"
    # 雙證錨點：接力檔與 STATUS 各寫一份同值。不符只警告，判斷以 STATUS 為準
    # （USER 裁定由阻塞改為警告）。
    status_anchors = _field_values(status_text, FIELD_ANCHOR)
    if len(status_anchors) > 1:
        warn(f"STATUS.md 的「{FIELD_ANCHOR}」出現 {len(status_anchors)} 次；取第一個：{status_path}")
    status_anchor = _strip_decoration(status_anchors[0]).strip() if status_anchors else ""
    handoff_anchor = (handoff.get("anchor") or "").strip()
    if status_anchor and handoff_anchor and status_anchor != handoff_anchor:
        warn(f"雙證錨點不符：接力檔「{handoff_anchor}」≠ STATUS「{status_anchor}」；以 STATUS 為準")
    handoff["anchor"] = status_anchor or handoff_anchor
    return (
        f"{FIELD_WHERE}：{handoff['where_now']}\n"
        f"{FIELD_ANCHOR}：{handoff['anchor'] or '未提供'}\n"
        f"檔案位置：AGENT {agent_path}；STATUS {status_path}；接力檔 {handoff['path']}。\n"
        "首回合對齊（唯讀核對上述檔案，本回合禁止改檔；回述下列四項即結束回覆，通過審核後控制器自動派工）：\n"
        "1. 專案目錄  2. 本段任務與停靠條件  3. 讀寫邊界  4. 阻塞檢查\n"
        f"\n--- 接力檔有效正文：{handoff['path']} ---\n{handoff['body']}\n"
        "--- 接力檔正文結束 ---\n"
        f"autorun-nonce: {nonce}\n"
    )


def read_active(path: Path) -> str:
    """Read UTF-8 source text up to, but not including, the retirement marker."""
    try:
        lines = []
        with path.open(encoding="utf-8-sig") as source:
            for line in source:
                if line.lstrip().startswith(RETIRE_MARK):
                    break
                lines.append(line)
        text = "".join(lines)
    except (OSError, ValueError) as exc:    # UnicodeError 是 ValueError 的子類
        raise Fail(f"有效正文讀取失敗：{path}（{type(exc).__name__}）", 3)
    if not text.strip():
        raise Fail(f"有效正文是空的：{path}", 3)
    return text


def launch_blockers(handoff: dict) -> list[str]:
    reasons = []
    if not handoff["auto_enabled"]:
        reasons.append(f"前五個非空行含停止開關：{handoff['auto_line']}")
    if not handoff["launch_approved"]:
        reasons.append(f"啟動授權不是 YES：{handoff['approval'] or '缺值'}")
    return reasons


HANDOFF_PREP_TOKENS = 200_000

def context_decision(usage: dict, prepared: bool = False, threshold: int = HANDOFF_PREP_TOKENS) -> dict:
    """Use raw counts. Rounded UI percentages do not determine the threshold."""
    if type(threshold) is not int or threshold <= 0:
        raise Fail("準備門檻必須是正整數 token 數", 3)
    if not isinstance(usage, dict):
        raise Fail("上下文用量回應不是物件；無法判斷準備門檻", 2)
    used, maximum = usage.get("context_used"), usage.get("context_max")
    estimated, source = usage.get("context_estimated"), usage.get("context_source", "unknown")
    if used == 0 and maximum == 0 and type(usage.get("estimated_total")) is int and usage["estimated_total"] > 0:
        # 新對話尚無供應商用量：gateway 回 0/0。改用它自己的分項估計，並標明是估計。
        used, maximum, estimated, source = usage["estimated_total"], None, True, "breakdown_estimate"
    if type(used) is not int or used < 0 or (maximum is not None and (type(maximum) is not int or maximum <= 0)):
        raise Fail("上下文使用量或上限缺失／無效；不猜測用量", 2)
    return {"context_used": used, "context_max": maximum,
            "context_estimated": estimated,
            "context_source": source,
            "threshold_tokens": threshold, "preparation_already_started": prepared,
            "prepare_handoff": prepared or used >= threshold,
            "launch_allowed": False,
            "note": "唯讀檢查，不開棒；已開始交棒準備時，壓縮不取消準備。"}


def _context_gateway_endpoint():
    # Import only after _import_gateway_client has resolved the Hermes source directory.
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    result = discover_gateway_endpoint(hermes_home(), timeout=2)
    if result.state != "ready" or result.endpoint is None:
        raise Fail("現有 gateway 未就緒；不自動啟動服務", 2)
    return result.endpoint


def _compression_lineage(session_id: str) -> list[str]:
    """這個 ID，接著是它經由壓縮取代的前身（近的在前）。唯讀。

    `compression.in_place: false` 時，壓縮會換新的對話 ID，但 gateway 仍用壓縮前的 ID
    認這個對話；直接拿新 ID 查會被拒（實測回 storage_unavailable）。
    只沿著 end_reason 為 compression 的前身往上走，不跳到分支或其他來源對話。
    """
    ids = [session_id]
    conn = _db()
    try:
        while len(ids) < 20:
            row = conn.execute("SELECT parent_session_id FROM sessions WHERE id=?", (ids[-1],)).fetchone()
            parent = row[0] if row else None
            if not parent or parent in ids:
                break
            ended = conn.execute("SELECT end_reason FROM sessions WHERE id=?", (parent,)).fetchone()
            if not ended or ended[0] != "compression":
                break
            ids.append(parent)
    except sqlite3.Error as exc:
        raise Fail(f"讀 state.db 的對話沿革失敗：{exc}", 2)
    finally:
        conn.close()
    return ids


async def _read_context_async(candidates: list[str]) -> tuple[str, dict]:
    connect_gateway, _, _ = _import_gateway_client()
    endpoint = _context_gateway_endpoint()
    refused = []
    async with connect_gateway(endpoint=endpoint) as client:
        for session_id in candidates:
            try:
                return session_id, await client.rpc("session.context_breakdown", session_id=session_id)
            except (RuntimeError, ValueError) as exc:   # gateway 拒絕這個 ID；試壓縮前的 ID
                refused.append(f"{session_id[-10:]}: {str(exc)[:80]}")
    raise Fail("gateway 拒絕上下文查詢（" + "；".join(refused) + "）", 2)


def check_context(session_id: str | None, prepared: bool = False, threshold: int = HANDOFF_PREP_TOKENS) -> dict:
    if not session_id or not SESSION_ID_OK.fullmatch(session_id):
        raise Fail("用量檢查需要精確來源 ID 或 HERMES_SESSION_ID；不猜最新對話", 3)
    candidates = _compression_lineage(session_id)
    try:
        queried, usage = asyncio.run(asyncio.wait_for(_read_context_async(candidates), timeout=12))
    except Fail:
        raise
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        raise Fail(f"上下文唯讀查詢失敗：{type(exc).__name__}: {str(exc)[:120]}", 2)
    return {"session_id": session_id, "queried_session_id": queried,
            "compression_hops": candidates.index(queried), **context_decision(usage, prepared, threshold=threshold)}


# ---------------------------------------------------------------- 環境

def hermes_exe() -> str:
    exe = shutil.which("hermes")
    if not exe:
        raise Fail("找不到 hermes 指令（PATH 上沒有）", 2)
    return exe


def hermes_home() -> Path:
    """HERMES_HOME 優先（profile 與 -p 都由它決定）；否則 Windows 的 %LOCALAPPDATA%\\hermes。
    路徑全部由此推導，不寫死這一台的目錄。"""
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise Fail("找不到 HERMES_HOME，也讀不到 %LOCALAPPDATA%", 2)
    return Path(local) / "hermes"


def state_db() -> Path:
    db = hermes_home() / "state.db"
    if not db.is_file():
        raise Fail(f"找不到 state.db：{db}", 2)
    return db


def desktop_log() -> Path:
    return hermes_home() / "logs" / "desktop.log"


def _db(missing_ok: bool = False):
    """唯讀連 state.db。missing_ok：state.db 還不存在（全新安裝）時回 None。"""
    try:
        db = state_db()
    except Fail:
        if missing_ok:
            return None
        raise
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error as exc:
        raise Fail(f"讀 state.db 失敗（表結構或鎖定？）：{exc}", 2)


def sessions_by_title(title: str, missing_ok: bool = False) -> list[dict]:
    """同 title 的所有 session，新的在前。**只用來警告與記錄，不當身分**（外審 P0-6）。

    同名競態的解法是 nonce 身分確認：開棒前有哪些同名 session 都不影響判斷，
    真正算數的是「哪一則訊息帶著這一棒的 nonce」。
    """
    conn = _db(missing_ok)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT id, title, message_count, started_at FROM sessions "
            "WHERE title=? ORDER BY started_at DESC", (title,)).fetchall()
    except sqlite3.Error as exc:
        raise Fail(f"讀 state.db 失敗（表結構或鎖定？）：{exc}", 2)
    finally:
        conn.close()
    return [{"id": r[0], "title": r[1], "message_count": r[2], "started_at": r[3]} for r in rows]


# ---------------------------------------------------------------- 標題：顯示名稱不是對話身分


def _title_text(value: str, label: str) -> str:
    """標題逐字進 argv、終端與日誌；前後空白自動去除，其餘格式問題只警告。

    控制字元、換行與空字串仍然擋：換行會讓「一個值一個 argv」與
    「一行一筆記錄」的前提失效（外審 P0-7），這是執行安全，不是格式潔癖。
    """
    if not isinstance(value, str) or not value.strip():
        raise Fail(f"{label} 必須是非空文字", 3)
    if CONTROL_CHARS.search(value) or '\x7f' in value or len(value.splitlines()) != 1:
        raise Fail(f"{label} 不可含控制字元或換行", 3)
    clean = value.strip()
    if clean != value:
        warn(f"{label} 有前後空白，已自動去除：{value!r}")
    return clean


def title_parts(title: str) -> tuple[str, int]:
    """取系列名稱與棒次。格式有疑問只警告，用固定後備繼續開棒。

    後備規則（USER 裁定，原本直接拒開）：系列名稱取第一個 `#數字`
    之前的文字；棒次取所有 `#數字` 的最大值，所以新棒一定不會沿用舊號。
    標題只是顯示名稱，對話身分由 nonce 決定，猜錯不會認錯對象。
    """
    text = _title_text(title, "標題")
    markers = list(re.finditer(r"#[0-9]+", text))
    if not markers:
        return text, 0
    base = text[:markers[0].start()].strip()
    floor = max(int(m[0][1:]) for m in markers)
    if len(markers) > 1:
        warn(f"標題有多個 #數字（{len(markers)} 個），取最大編號 #{floor} 當棒次：{text}")
    elif not re.fullmatch(r".+?\s*#[1-9][0-9]*(?:\s+.*)?", text):
        warn(f"標題編號格式不合一般寫法（{text}）；仍照數字續編")
    if not base:
        warn(f"標題沒有系列名稱，改用整個標題當系列名：{text}")
    return (base or text), floor


def numbered_title(base: str, titles: list[str], floor: int = 0, note: str | None = None) -> tuple[str, int]:
    """所有仍在資料庫的同系列標題取最大值；不補洞，不沿用上一棒的敘述。"""
    if note is not None:
        note = _title_text(note, "--title-note")
        if len(note) > 60:
            warn(f"--title-note {len(note)} 字，超過 60 字（只影響顯示）")
        if re.search(r"#[0-9]+", note):
            warn(f"--title-note 含 #數字（{note}）；下一棒會取最大編號，可能跳號")
    pattern = re.compile(re.escape(base) + r"\s*#([1-9][0-9]*)(?:\s+.+)?")
    largest = floor
    for title in titles:
        if title == base:
            largest = max(largest, 1)  # 現存未編號的原對話算第 1 棒
        elif isinstance(title, str) and (match := pattern.fullmatch(title)):
            largest = max(largest, int(match[1]))
    if largest >= 999999999:
        warn(f"標題編號已達 999999999 上限，仍續用 {largest + 1}（只影響顯示）")
    number = largest + 1
    return f"{base} #{number}" + (f" {note}" if note else ""), number


def plan_title(args) -> dict:
    """唯讀計算；來源只認明確 ID 或 HERMES_SESSION_ID，不用最新對話猜。"""
    if args.mode != "desktop":
        if args.source_session is not None or args.title_note is not None or args.title is None:
            raise Fail("自動標題只支援 desktop；CLI 舊路徑必須提供 --title，且不可用來源／短敘述旗標", 3)
        return {"title": _title_text(args.title, "--title"), "numbered": False}
    source_id = None
    if args.title is None:
        source_id = args.source_session if args.source_session is not None else os.environ.get("HERMES_SESSION_ID")
        if not source_id or not SESSION_ID_OK.fullmatch(source_id):
            raise Fail("缺少或無效的來源對話 ID；請指定 --source-session 或 --title", 3)
    conn = _db()  # 資料庫缺失或讀取失敗就停止，不假裝系列不存在
    try:
        if source_id is not None:
            row = conn.execute("SELECT title FROM sessions WHERE id=?", (source_id,)).fetchone()
            if row is None or not row[0]:
                raise Fail("來源對話不存在或沒有標題；請指定 --title", 3)
            source_title = row[0]
        else:
            source_title = args.title
        base, floor = title_parts(source_title)
        titles = [r[0] for r in conn.execute("SELECT title FROM sessions WHERE title IS NOT NULL")]
    except sqlite3.Error as exc:
        raise Fail(f"標題資料讀取失敗：{exc}", 2)
    finally:
        conn.close()
    title, number = numbered_title(base, titles, floor, args.title_note)
    return {"title": title, "numbered": True, "title_base": base, "title_number": number,
            "title_note": args.title_note, "source_session_id": source_id,
            "source_title": source_title}


def max_message_id(missing_ok: bool = True) -> int:
    """開棒前的訊息水位線：全域最大 id。之後只認 id 大於它的訊息（外審 P0-1）。"""
    conn = _db(missing_ok)
    if conn is None:
        return 0
    try:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
    except sqlite3.Error as exc:
        raise Fail(f"讀 state.db 失敗（messages 表讀不到？）：{exc}", 2)
    finally:
        conn.close()
    return int(row[0] or 0)


def find_nonce(nonce: str, watermark: int, wait_s: float) -> list[dict]:
    """用 nonce 找回這一棒的訊息，等到期限為止。

    條件（全部要成立）：`id > 水位線`、`role='user'`、`content LIKE '%autorun-nonce: <nonce>%'`。
    回傳所有命中列；0 筆＝沒送到，1 筆＝這一棒，2 筆以上＝判失敗（呼叫端處理）。
    比對原文由呼叫端做，這裡只負責把候選列出來。
    """
    needle = f"%{NONCE_LINE} {nonce}%"
    sql = ("SELECT id, session_id, content FROM messages "
           "WHERE id > ? AND role='user' AND content LIKE ? ORDER BY id")
    end = time.monotonic() + wait_s
    while True:
        conn = _db(missing_ok=True)
        hits: list[dict] = []
        if conn is not None:
            try:
                rows = conn.execute(sql, (watermark, needle)).fetchall()
                hits = [{"id": r[0], "session_id": r[1], "content": r[2]} for r in rows]
            except sqlite3.Error as exc:
                raise Fail(f"讀 state.db 失敗（messages 表讀不到？）：{exc}", 2)
            finally:
                conn.close()
        if hits:
            return hits
        if time.monotonic() >= end:
            return []
        time.sleep(0.5)


# ---------------------------------------------------------------- 開棒

CREATE_NEW_CONSOLE = 0x00000010   # subprocess.CREATE_NEW_CONSOLE 的值；寫成常數才好測


def check_cli_values(args) -> None:
    """所有要交給 CLI 的值先擋控制字元（外審 P0-7）。

    `.bat` 時代，換行可以插進一行獨立命令。改成 Popen 之後仍然要擋：
    換行會讓終端機與 log 的內容被當成兩段，也會讓「一個值一個 argv」的前提失效。
    """
    for what, value in (("--title", args.title), ("--cwd", args.cwd),
                        ("--model", args.model),
                        ("--source-session", args.source_session), ("--title-note", args.title_note),
                        ("--agent-file", args.agent_file), ("--status-file", args.status_file)):
        if value and CONTROL_CHARS.search(value):
            raise Fail(f"{what} 含控制字元（換行、Tab、ESC 等）：{value!r}", 3)


# 可見視窗用的啟動器。內容固定，值走旁邊的 JSON 檔，所以不必做任何跳脫。
# 為什麼要 wrapper：CLI 結束後視窗會立刻關掉，錯誤訊息就看不到；wrapper 結束前 pause。
WRAPPER_SOURCE = '''# -*- coding: utf-8 -*-
"""autorun 啟動器：在新視窗跑一段 CLI，跑完把視窗留著給人看。由 autorun.py 產生，可刪。"""
import json
import subprocess
import sys


def main():
    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)
    argv = spec["argv"]
    print("[autorun] 接力檔：%s" % spec.get("handoff", ""))
    print("[autorun] 指令：%s" % " ".join(argv))
    try:
        code = subprocess.call(argv)
    except OSError as exc:
        print("[autorun] 啟動失敗：%s" % exc)
        code = 2
    print("[autorun] session 已結束（rc=%d）。視窗留著，看完再關。" % code)
    try:
        input()
    except EOFError:
        pass
    return code


if __name__ == "__main__":
    sys.exit(main())
'''


def python_exe() -> str:
    """跑 wrapper 的直譯器：優先用現在這一支；凍結打包（sys.executable 不是檔案）時退回 PATH。"""
    if sys.executable and Path(sys.executable).is_file():
        return sys.executable
    found = shutil.which("python") or shutil.which("python3")
    if not found:
        raise Fail("找不到 Python 直譯器，開不了可見視窗（改用 --mode oneshot）", 2)
    return found


def _cli_argv(hermes: str, title: str, prompt_file: Path, args) -> list[str]:
    """`hermes chat` 的 argv。一個值一個元素，不經 cmd，所以不需要引號（外審 P0-8）。

    任何 launch override（`--max-turns`、`--run-budget`）都不傳：
    title 已存在時續跑政策會拒絕，錯誤原文
    "Resume retains gateway session policy; creation overrides are unsupported on resume."
    """
    argv = [hermes, "chat", "-c", title, "--create-if-missing", "--query-file", str(prompt_file)]
    if args.cwd:
        argv += ["--in", args.cwd]
    if args.model:
        argv += ["-m", args.model]
    return argv


def launch_live(hermes: str, title: str, prompt_file: Path, args) -> Path:
    """在一個新的可見主控台視窗開棒，不經 cmd。

    舊版用 `.bat` 再 `cmd.exe /c start`，路徑含 `&`／`^`／`%` 時會被二次解析（外審 P0-8）。
    現在是 Popen 直接帶 argv，加上 CREATE_NEW_CONSOLE 由 Windows 開新視窗；值全部經過
    `check_cli_values` 與 JSON 檔傳遞，沒有任何一層在解析字串。
    """
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:8]
    spec_file = OUT_DIR / f"launch_{token}.json"
    wrapper = OUT_DIR / f"launch_{token}.py"
    spec_file.write_text(json.dumps({
        "argv": _cli_argv(hermes, title, prompt_file, args),
        "handoff": str(prompt_file),
        "title": title,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    wrapper.write_text(WRAPPER_SOURCE, encoding="utf-8")
    subprocess.Popen([python_exe(), str(wrapper), str(spec_file)],
                     creationflags=CREATE_NEW_CONSOLE, close_fds=True)
    return wrapper


def run_oneshot(hermes: str, title: str, prompt_file: Path, args) -> tuple[int, Path]:
    """跑完就退出，輸出寫進 log。rc 由呼叫端判斷：rc != 0 一律算失敗（外審 P0-2）。"""
    log = OUT_DIR / f"oneshot_{uuid.uuid4().hex[:8]}.log"
    cmd = _cli_argv(hermes, title, prompt_file, args) + ["--oneshot", "-Q"]
    with log.open("w", encoding="utf-8") as fh:
        # 硬上限只留在這一層：hermes 自己的 --run-budget 會被續跑政策擋掉。
        # stdin 接 DEVNULL：萬一碰到要人按的提示，直接失敗，不要卡到 timeout。
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)
        try:
            rc = proc.wait(timeout=args.run_budget)
        except subprocess.TimeoutExpired:
            try:   # Windows 的 console script 常是「啟動器 + 子行程」，只殺父行程會留孤兒
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, check=False)
            except OSError:
                pass
            proc.kill()
            proc.wait()
            raise
    return rc, log


# ---------------------------------------------------------------- 桌面模式（預設）

def _hermes_agent_dir() -> Path:
    """Load the client from the Hermes interpreter; keep session data in its own profile."""
    installed = Path(sys.prefix).parent
    if (installed / 'hermes_cli' / 'gateway_client.py').is_file():
        return installed
    return hermes_home() / "hermes-agent"


def _import_gateway_client():
    """延遲匯入：只有桌面模式才需要，而且要在 HERMES_HOME 已知之後。"""
    agent_dir = _hermes_agent_dir()
    if not (agent_dir / "hermes_cli").is_dir():
        raise Fail(f"找不到 hermes-agent 程式目錄：{agent_dir}", 2)
    if str(agent_dir) not in sys.path:
        sys.path.insert(0, str(agent_dir))
    try:
        from hermes_cli.gateway_client import (GatewayClientError, GatewayUnavailableError,
                                              connect_gateway)
    except ImportError as exc:
        raise Fail(f"匯入 gateway client 失敗（{exc}）；請確認 Hermes 安裝完整", 2)
    return connect_gateway, GatewayClientError, GatewayUnavailableError


def _desktop_policy(args) -> dict:
    """傳回 `session.create` 的建立參數。"""
    policy: dict = {"source": "gui"}
    if args.model:
        policy["model"] = args.model
    if args.cwd:
        policy["cwd"] = args.cwd
    return policy


async def _desktop_deliver_async(title: str, prompt: str, args) -> dict:

    title_plan = plan_title(args)
    title = title_plan["title"]
    if sessions_by_title(title):
        raise Fail("新標題已被占用，停止；不續跑、不自動重試", 3)
    connect_gateway, _, _ = _import_gateway_client()
    async with connect_gateway() as client:
        snapshot = await client.rpc("session.create", request_id=uuid.uuid4().hex,
                                    title=title, **_desktop_policy(args))
        session_id = snapshot.get("stored_session_id")
        if not isinstance(session_id, str) or not SESSION_ID_OK.fullmatch(session_id):
            raise Fail("gateway 建立後未回傳有效 session id", 2)
        saved = sessions_by_title(title)
        if len(saved) != 1 or saved[0]["id"] != session_id:
            raise Fail(f"新對話標題／身分未能唯一驗證；未送訊息。session_id={session_id}", 2)
        conn = _db()
        try:
            row = conn.execute('SELECT cwd FROM sessions WHERE id=?', (session_id,)).fetchone()
        except sqlite3.Error:
            raise Fail(f'CWD 無法讀回；未送訊息。session_id={session_id}', 2) from None
        finally:
            conn.close()
        if not args.cwd or not row or not isinstance(row[0], str) or Path(row[0]) != Path(args.cwd):
            raise Fail(f'新對話 CWD 不符；未送訊息。session_id={session_id}', 2)
        try:
            receipt = await client.rpc("prompt.submit", session_id=session_id,
                                       input_id=uuid.uuid4().hex, text=prompt)
        except Exception as exc:
            # A lost reply does not prove rejection. Do not retry or erase the session.
            # Do not echo the transport error: it can contain the prompt or credentials.
            raise Fail(f"提示詞送達狀態未知（{type(exc).__name__}）；"
                       f"session_id={session_id}；未重送、未刪除對話，請人工查核。", 2) from None
    return {"session_id": session_id, "reused": False, "receipt": receipt or {},
            "title": title, "title_plan": title_plan}


def run_desktop(title: str, prompt: str, args) -> dict:
    """走桌面版同一條 gateway：只新開對話，按回傳 ID 送開場訊息，不按標題續跑。

    這條路不啟動 CLI 終端。CLI 自動開窗在這一台會當機，桌面版才是目前可用的介面。
    """
    try:
        return asyncio.run(_desktop_deliver_async(title, prompt, args))
    except Fail:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        # GatewayClientError 是 ValueError 的子類；這裡只回報型別與訊息，不印 traceback。
        raise Fail(f"桌面模式開不起來（{type(exc).__name__}）：{exc}", 2)


# ---------------------------------------------------------------- 桌面

def open_in_desktop(session_id: str) -> bool:
    """用桌面已註冊的 `hermes://` 開到桌面。

    這裡仍走 `cmd.exe /c start`：URL 只由 `SESSION_ID_OK` 放行的 id 組成（字母、數字、`_`、`-`），
    不可能帶空格或 `&`／`^`／`%` 之類會被 cmd 解讀的字元，所以沒有 P0-8 那種二次解析問題。
    """
    if not SESSION_ID_OK.match(session_id):
        return False
    url = f"hermes://open/{session_id}"
    subprocess.run(["cmd.exe", "/c", "start", "", url], check=False)
    return True


def desktop_baseline() -> dict:
    """開桌面前記下的 log 指紋：`(exists, size, dev, ino, tail_len, tail_sha)`。

    沒有基準就不能確認送達（外審 P0-5①）：舊版讀不到就當 offset=0，等於讓舊紀錄冒充。
    沒有檔案就回 `{"exists": False}`，`desktop_delivered` 一律回 False。
    `tail_sha` 是「檔尾那一段沒有換行結尾的殘行」的雜湊，用來確認基準之前的內容沒被改寫。
    """
    try:
        log = desktop_log()
        st = log.stat()
    except (OSError, Fail):
        return {"exists": False}
    try:
        with log.open("rb") as fh:
            fh.seek(max(0, st.st_size - 4096))
            window = fh.read()
    except OSError:
        return {"exists": False}
    cut = window.rfind(b"\n")
    tail_len = len(window) - (cut + 1) if cut >= 0 else len(window)
    return {"exists": True, "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino,
            "tail_len": tail_len, "window_len": len(window),
            "tail_sha": hashlib.sha256(window).hexdigest()}


def desktop_delivered(session_id: str, baseline: dict, wait_s: float = DESKTOP_WAIT_S) -> bool:
    """桌面送達證據：基準之後、已由換行結束、整行符合 `^.*\\[deeplink\\] delivered open/<id>\\s*$`。

    四種 False（外審 P0-5）：
      ① 沒有基準；② 只有半行（還沒換行）；③ 行沒有整行對上（`open/s1-extra` 不算 `open/s1`）；
      ④ 檔案變小或 inode 變了（log 被輪替或重寫，舊基準不能再用）。
    """
    if not baseline.get("exists"):
        return False
    try:
        log = desktop_log()
    except Fail:
        return False
    pattern = re.compile(rf"\A.*\[deeplink\] delivered open/{re.escape(session_id)}\s*\Z")
    end = time.monotonic() + wait_s
    while True:
        try:
            st = log.stat()
            if st.st_size < baseline["size"]:
                return False
            if (st.st_dev, st.st_ino) != (baseline["dev"], baseline["ino"]):
                return False
            with log.open("rb") as fh:
                data = fh.read()
        except OSError:
            return False
        tail_start = max(0, baseline["size"] - baseline["window_len"])
        if hashlib.sha256(data[tail_start:baseline["size"]]).hexdigest() != baseline["tail_sha"]:
            return False      # 基準之前的內容被改寫過（不是單純往後附加）
        segment = data[baseline["size"]:]
        if baseline["tail_len"]:
            # 基準檔尾本來就是半行，新增內容的第一段是它的一部分 → 不算「基準之後的完整行」。
            newline = segment.find(b"\n")
            segment = b"" if newline < 0 else segment[newline + 1:]
        for raw in segment.split(b"\n")[:-1]:     # 最後一段沒有換行 → 不是完整行
            text = raw.decode("utf-8", errors="replace").rstrip("\r")
            if pattern.match(text):
                return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.5)


# ---------------------------------------------------------------- 收據

def write_receipt(payload: dict) -> Path | None:
    """收據寫不進去只警告，不要讓已經開好的 session 因為收據而 traceback。"""
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        path = OUT_DIR / f"{stamp}_{uuid.uuid4().hex[:6]}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path
    except OSError as exc:
        print(f"警告：收據寫不進去（{exc}）", file=sys.stderr)
        return None


OK_STATUSES = ("ok", "ok_desktop_failed")


def finish(result: dict, plan: dict | None, as_json: bool) -> int:
    """寫收據、輸出結果、回離開碼。只有 ok 與 ok_desktop_failed 是 0。

    ok_desktop_failed＝工作已交出、桌面這個方便沒成：仍然算成功（決策 D3）。
    """
    if WARNINGS:
        result["warnings"] = list(WARNINGS)
    receipt = write_receipt({**result, "plan": plan} if plan else dict(result))
    if receipt:
        result["receipt"] = str(receipt)
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("-- 結果 --")
        print(f"  狀態          : {result['status']}")
        print(f"  session_id    : {result.get('session_id')}")
        print(f"  模式          : {result.get('mode')}  "
              f"{'（續用既有）' if result.get('reused') else '（新開）'}")
        print(f"  開到桌面      : {result.get('desktop_opened')}")
        print(f"  啟動器／log   : {result.get('launcher')}")
        if receipt:
            print(f"  收據          : {receipt}")
        if result["status"] not in OK_STATUSES and result.get("note"):
            print(f"  注意：{result['note']}")
    return 0 if result["status"] in OK_STATUSES else 2


# ---------------------------------------------------------------- main

class _ArgParser(argparse.ArgumentParser):
    """argparse 預設把參數錯誤當 exit 2 印到 stderr；文件寫的是 3，統一轉成 Fail(3)。"""

    def error(self, message: str):   # noqa: D401 - 覆寫 argparse 介面
        raise Fail(f"參數錯誤：{message}", 3)


def parse_args(argv=None):
    p = _ArgParser(description="開下一棒的 Hermes session（可見、可接手）。")
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--baton", metavar="PATH",
                        help="接力便條；正式狀態在同目錄 STATUS.md，固定規範在 AGENT.md")
    action.add_argument("--read-active", metavar="PATH", help="只輸出退休標記之前的有效正文，不連 gateway")
    action.add_argument("--check-context", action="store_true", help="只查現有對話用量；不啟動 gateway 或對話")
    p.add_argument("--agent-file", help="明確指定規範檔；預設接力檔同目錄 AGENT.md")
    p.add_argument("--status-file", help="明確指定狀態檔；預設接力檔同目錄 STATUS.md")
    p.add_argument("--handoff-prepared", action="store_true", help="用量檢查時表明已開始準備交棒；壓縮不取消")
    p.add_argument("--threshold-tokens", type=int, default=None,
                   help=f"用量檢查時覆寫預設 {HANDOFF_PREP_TOKENS:,} tokens 門檻")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--title", default=None, help="桌面：指定系列標題並自動編號；CLI 舊路徑：完整標題")
    source.add_argument("--source-session", default=None, help="來源對話 ID；未指定 title 或此旗標時讀 HERMES_SESSION_ID")
    p.add_argument("--title-note", default=None, help="桌面新標題尾端的短敘述，最多 60 字；不自動沿用舊敘述")
    p.add_argument("--mode", choices=("desktop", "cli", "live", "oneshot"), default="desktop",
                   help="desktop=用桌面版同一條 gateway（預設，不開 CLI 終端）；"
                        "cli／live=開可見 CLI 視窗（僅供除錯）；oneshot=跑完退出")
    p.add_argument("--max-turns", type=int, default=60)
    p.add_argument("--run-budget", type=int, default=1800, help="oneshot 的 wall-clock 秒數上限")
    p.add_argument("--model", default=None)

    p.add_argument("--cwd", default=None, help="新 session 的工作目錄")
    p.add_argument("--no-open", action="store_true", help="不要開到桌面")
    p.add_argument("--dry-run", action="store_true", help="只印開場訊息；不開 session、不開桌面、不寫檔")
    p.add_argument("--json", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['relay']:
        return relay_cli(argv[1:])
    want_json = "--json" in argv      # 參數錯誤時 args 還不存在，先從原始 argv 判斷
    for stream in (sys.stdout, sys.stderr):   # 目標文字若含 cp950 沒有的字，印出時不要崩
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        args = parse_args(argv)
        if args.handoff_prepared and not args.check_context:
            raise Fail("--handoff-prepared 只能與 --check-context 一起使用", 3)
        if args.threshold_tokens is not None and not args.check_context:
            raise Fail("--threshold-tokens 只能與 --check-context 或 relay 子命令一起使用", 3)
        if args.read_active or args.check_context:
            if args.title is not None or args.agent_file or args.status_file or args.dry_run:
                raise Fail("唯讀工具不可混用開棒／預覽參數", 3)
            if args.read_active:
                if args.threshold_tokens is not None:
                    raise Fail("--threshold-tokens 不可與 --read-active 混用", 3)
                if CONTROL_CHARS.search(args.read_active):
                    raise Fail("--read-active 路徑含控制字元", 3)
                active = read_active(Path(args.read_active).expanduser().resolve())
                print(json.dumps({"status": "active-text", "text": active}, ensure_ascii=False)
                      if args.json else active, end="\n" if args.json else "")
            else:
                sid = args.source_session if args.source_session is not None else os.environ.get("HERMES_SESSION_ID")
                threshold = args.threshold_tokens if args.threshold_tokens is not None else HANDOFF_PREP_TOKENS
                result = check_context(sid, prepared=args.handoff_prepared, threshold=threshold)
                print(json.dumps({"status": "context-check", **result}, ensure_ascii=False))
            return 0
        if args.max_turns < 1 or args.run_budget < 60:
            raise Fail("--max-turns 須 >=1，--run-budget 須 >=60 秒", 3)
        check_cli_values(args)     # 控制字元一律擋（外審 P0-7）
    except Fail as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        if want_json:
            print(json.dumps({"status": "preflight_failed", "error": str(exc), "exit_code": exc.code},
                             ensure_ascii=False))
        return exc.code
    try:
        baton = Path(args.baton).expanduser().resolve()
        if baton.name != "relay_baton.md":
            raise Fail("專案接力檔固定為 relay_baton.md", 3)
        handoff = read_handoff(baton)
        blockers = launch_blockers(handoff)
        if blockers and not args.dry_run:
            raise Fail("禁止啟動：" + "；".join(blockers), 3)
        if not args.dry_run:
            if os.environ.get("HERMES_SESSION_ID", "").strip():
                raise Fail("工作棒對話內禁止執行非 --dry-run 開棒；請由外部控制器管理", 3)
            _assert_no_foreign_controller(baton.parent, allow_launcher_token=True)
        baton_dir = baton.parent.resolve()
        for key, value, stem in (
            ("agent_path", args.agent_file, "AGENT"),
            ("status_path", args.status_file, "STATUS"),
        ):
            if value:
                p = Path(value).expanduser().resolve()
                if p.parent == baton_dir and p.name.lower() == f"{stem.lower()}.md":
                    resolved = _resolve_sys_file(baton_dir, stem)
                    if resolved.name != Path(value).name:
                        raise Fail(f"系統檔大小寫不合規範：{Path(value).name}（僅允許 {stem}.MD 或舊版 {stem.lower()}.md）", 3)
                handoff[key] = str(p)
        agent_path = Path(handoff.get('agent_path') or _resolve_sys_file(baton_dir, 'AGENT'))
        agent_text = read_active(agent_path)
        args.cwd = project_cwd(agent_text, handoff['body'], args.cwd)
        # 桌面模式不需要 CLI；cli／live／oneshot 才要。
        hermes = (hermes_exe() if not args.dry_run and args.mode in ("cli", "live", "oneshot")
                  else "（預覽或桌面模式，不需要 CLI）")
        title_plan = plan_title(args)
        title = title_plan["title"]
        same_title = sessions_by_title(title, missing_ok=True)
        nonce = os.getenv('_AUTORUN_LAUNCH_NONCE') if args.mode == 'desktop' and not args.dry_run else None
        if nonce is not None and not re.fullmatch(r'[0-9a-f]{32}', nonce):
            raise Fail('Invalid relay launch identity', 3)
        nonce = nonce or uuid.uuid4().hex
        prompt = build_prompt(handoff, args.max_turns, args.run_budget, nonce, agent_text=agent_text)
        watermark = max_message_id()     # 開棒前的訊息水位線：之後只認 id 更大的（P0-1）
        if not args.dry_run:      # dry-run 零寫檔：連開場訊息都不落地
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            PROMPT_DIR.mkdir(parents=True, exist_ok=True)
            prompt_file = PROMPT_DIR / f"kickoff_{uuid.uuid4().hex[:8]}.txt"
            prompt_file.write_text(prompt, encoding="utf-8")
    except Fail as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"FAILED: 檔案操作失敗：{exc}", file=sys.stderr)
        return 3

    overrides = [n for n, v in (("-m", args.model), ("--in", args.cwd)) if v]
    if same_title and args.mode != "desktop":
        print(f"注意：已經有 {len(same_title)} 個同名 session（最新 {same_title[0]['id']}，"
              f"{same_title[0]['message_count'] or 0} 則訊息）。續跑會接在最新那個後面；"
              f"本棒身分以 nonce 命中的那一則訊息為準，不靠 title 也不靠訊息數。",
              file=sys.stderr)
        if overrides:
            print(f"      續跑時 {'／'.join(overrides)} 會被 Hermes 的續跑政策拒絕；"
                  f"要換模型，先開新 title，或進 session 後用 /model 切換。",
                  file=sys.stderr)

    plan = {
        "mode": args.mode, "title": title, "title_plan": title_plan, "hermes": hermes, "nonce": nonce,
        "watermark": watermark, "cwd": args.cwd,
        "handoff": {"path": handoff["path"], "chars": handoff["chars"], "sha256": handoff["sha256"][:16]},
        "goal": handoff["goal"], "handoff_when": handoff["handoff_when"], "where_now": handoff["where_now"],
        "extra_reviews": handoff["extra_reviews"],
        "prompt_chars": len(prompt), "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
        "existing_sessions": same_title,
        "max_turns": args.max_turns,
        "approval": handoff["approval"], "launch_allowed": not blockers,
        "launch_blockers": blockers,
    }

    if args.dry_run:
        status_Preview = Path(handoff.get("status_path") or _resolve_sys_file(baton.parent, "STATUS")).resolve()
        if status_Preview.is_file():
            compact_status(status_Preview.parent, status_path=status_Preview, dry_run=True)
        if args.json:
            # 與其他結果一致：一行 JSON，方便程式直接解析
            extra = {"warnings": list(WARNINGS)} if WARNINGS else {}
            print(json.dumps({"status": "dry-run", **plan, **extra, "prompt": prompt}, ensure_ascii=False))
        else:
            print("== dry-run：不開 session、不開桌面、不寫任何檔 ==")
            print(f"  hermes      : {hermes}")
            print(f"  新標題      : {title}")
            print(f"  接力檔      : {handoff['path']}（{handoff['chars']} 字元）")
            print(f"  最終目標    : {handoff['goal']}")
            print(f"  換手條件    : {handoff['handoff_when']}")
            print(f"  現在在哪    : {handoff['where_now']}")
            print(f"  啟動授權    : {handoff['approval'] or '缺值'}")
            print(f"  禁止原因    : {'；'.join(blockers) if blockers else '無（不代表本次已啟動）'}")
            print(f"  自動開棒    : {'已解除停止' if handoff['auto_enabled'] else '停止中'}")
            print(f"  同名 session: {same_title[0]['id'] if same_title else '（沒有，會新建）'}"
                  f"{f'（共 {len(same_title)} 個）' if len(same_title) > 1 else ''}")
            print(f"  模式        : {args.mode}  max-turns={args.max_turns}")
            print(f"  工作目錄    : {args.cwd}（來自 AGENT.md）")
            print(f"  開場訊息    : {len(prompt)} 字元（不寫檔）")
            for line in WARNINGS:
                print(f"  警告          : {line}")
            print("--- 開場訊息全文 ---")
            print(prompt)
        return 0

    started = time.monotonic()
    desktop_info: dict | None = None
    try:
        if args.mode == "desktop":
            # 走桌面版同一條 gateway：不啟動 CLI 終端（本機 CLI 自動開窗會當機）。
            desktop_info = run_desktop(title, prompt, args)
            title = desktop_info.get("title", title)
            plan["title"] = title
            plan["title_plan"] = desktop_info.get("title_plan", title_plan)
            launcher = "desktop"
            rc = 0
        elif args.mode in ("cli", "live"):
            launcher = launch_live(hermes, args.title, prompt_file, args)
            rc = 0
        else:
            # DB 寫入有延遲；rc 拿到之後再等訊息落地。硬上限只留在 subprocess 這一層。
            rc, launcher = run_oneshot(hermes, args.title, prompt_file, args)
    except subprocess.TimeoutExpired:
        result = {"status": "timeout", "mode": args.mode, "title": args.title, "session_id": None,
                  "desktop_opened": False, "seconds": round(time.monotonic() - started, 1),
                  "note": "oneshot 超過 run-budget，行程已中止"}
        print(f"FAILED: {result['note']}", file=sys.stderr)
        return finish(result, plan, args.json)
    except Fail as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        result = {"status": "launch_failed", "mode": args.mode, "title": args.title, "session_id": None,
                  "desktop_opened": False, "seconds": round(time.monotonic() - started, 1),
                  "note": f"開不起來：{exc}"}
        print(f"FAILED: {result['note']}", file=sys.stderr)
        return finish(result, plan, args.json)

    if rc != 0:
        # 先判 CLI 自己的離開碼，再談送達（外審 P0-2）。
        # CLI 失敗時，訊息有沒有進 DB 都不算成功——舊版把 rc 只寫進收據，會回 ok。
        result = {"status": "cli_failed", "mode": args.mode, "title": args.title, "session_id": None,
                  "desktop_opened": False, "launcher": str(launcher), "exit_code": rc,
                  "seconds": round(time.monotonic() - started, 1),
                  "handoff": handoff["path"], "prompt_chars": len(prompt),
                  "note": f"CLI 離開碼 {rc}；看 {launcher} 的輸出"}
        print(f"FAILED: CLI 離開碼 {rc}（看 {launcher}）", file=sys.stderr)
        return finish(result, plan, args.json)

    # ---- 送達判斷：只認 nonce 命中的那一則 user 訊息，且原文必須完全相同（外審 P0-1）
    wait_s = ONESHOT_WAIT_S if args.mode == "oneshot" else LIVE_WAIT_S
    hits = find_nonce(nonce, watermark, wait_s)
    session_id = desktop_info["session_id"] if desktop_info else None
    if len(hits) > 1:
        status = "prompt_duplicated"
        note = (f"同一個 nonce 命中 {len(hits)} 則訊息（id={[h['id'] for h in hits]}）；"
                "不猜哪一則是這一棒，請人工確認")
    elif len(hits) == 1:
        if desktop_info and hits[0]["session_id"] != desktop_info["session_id"]:
            status, note = "session_mismatch", "nonce 訊息不在本次新建的對話；不接受其他對話冒充"
        elif hits[0]["content"] != prompt:
            status = "prompt_mismatch"
            note = "找到帶 nonce 的訊息，但內容與開場訊息不同（被改寫，或不是同一則）"
        else:
            status, note = "ok", None
        if not desktop_info:
            session_id = hits[0]["session_id"]
    elif desktop_info or same_title or sessions_by_title(title, missing_ok=True):
        status = "prompt_not_delivered"
        note = ("session 存在，但沒有任何一則訊息帶這一棒的 nonce"
                "（提示詞可能沒進去）")
    else:
        status = "session_not_found"
        note = "state.db 查不到這個 title 的 session；看啟動器視窗／log 的錯誤"

    # ---- 桌面：工作已交出，桌面只是方便（決策 D3）。失敗不改寫成失敗，改寫成 ok_desktop_failed。
    delivered = False
    if status == "ok" and not args.no_open:
        baseline = desktop_baseline()      # 開桌面之前先記基準，沒有基準就不認證據（P0-5）
        if open_in_desktop(session_id):
            delivered = desktop_delivered(session_id, baseline)
        if not delivered:
            status = "ok_desktop_failed"
            note = ("session 與訊息都在，但 desktop.log 沒有新增的送達證據；"
                    "桌面清單裡自己開，或用 hermes://open/<session_id>")

    result = {
        "status": status,
        "mode": args.mode,
        "title": title,
        "session_id": session_id,
        "nonce": nonce,
        "delivery_hits": len(hits),
        "delivered_message_id": hits[0]["id"] if len(hits) == 1 else None,
        "prompt_matched": status in OK_STATUSES,
        # 續跑與否：桌面模式用 gateway 的實際結果；CLI 模式看 nonce 命中的 session 是否本來就存在
        "reused": (bool(desktop_info["reused"]) if desktop_info
                   else bool(session_id and any(s["id"] == session_id for s in same_title))),
        "same_title_sessions": len(same_title),
        "desktop_opened": delivered,
        "launcher": str(launcher),
        "exit_code": rc,
        "seconds": round(time.monotonic() - started, 1),
        "handoff": handoff["path"],
        "prompt_chars": len(prompt),
    }
    if note:
        result["note"] = note
    return finish(result, plan, args.json)


# Task relay controller (single-process milestone runner; exits cleanly on completion or block)
class Hold(Exception):
    pass


class RelayStop(Exception):
    """Explicit operator stop; does not mean project completion."""


RESTORE_TERMINAL_STATES = ('completed', 'blocked', 'accepted', 'handed_over')


def carried_state_path(journal_path):
    """狀態檔與它的日誌同名：重啟時只認這一個配對。"""
    return Path(str(journal_path) + '.state.json')


def load_carried(state_path, sid):
    """讀回異常中斷控制器的送達帳（pending / pending_launch）。只核對，不猜、不重送。"""
    def stop(why):
        raise Fail(why, 3)

    try:
        data = json.loads(Path(state_path).read_text(encoding='utf-8'))
    except OSError as exc:
        stop(f'狀態檔讀不到：{exc}')
    except ValueError as exc:
        stop(f'狀態檔不是合法 JSON：{exc}')
    if not isinstance(data, dict):
        stop('狀態檔不是一個物件')
    state = data.get('state')
    if state in RESTORE_TERMINAL_STATES:
        stop(f'狀態已結案（{state}）；不重啟，請用新的 --journal 或不帶舊狀態檔')
    if sid is not None and data.get('destination') != sid:
        stop(f'狀態檔的目的對話 {data.get("destination")} 與 --source-session 不符；不重啟')
    pending, launch = data.get('pending'), data.get('pending_launch')
    body = data.get('pending_body')
    if pending is not None:
        if not (isinstance(pending, dict) and isinstance(pending.get('destination'), str)
                and type(pending.get('after')) is int):
            stop('狀態檔的 pending 格式不符')
        if not (isinstance(body, str) and body.strip()):
            stop('pending 缺少原訊息內容；無法核對，不重送')
    if launch is not None and not (isinstance(launch, dict) and isinstance(launch.get('source'), (str, type(None)))
                                   and isinstance(launch.get('nonce'), str)
                                   and type(launch.get('after')) is int):
        stop('狀態檔的 pending_launch 格式不符')
    return dict(state=state, stage=data.get('stage'), reason=data.get('reason') or '',
                destination=data.get('destination'), pending=pending, pending_body=body,
                pending_launch=launch, last_reply=data.get('last_reply'),
                turns=data.get('turns'), handoffs=data.get('handoffs'),
                seconds_left=data.get('seconds_left'))


class RelaySupervisor:
    """Track controller state on disk and exit cleanly on block/stop (no background hostage parking)."""
    def __init__(self, io, journal_path, record):
        self.io, self.record = io, record
        self.stop_path = journal_path.with_name(journal_path.name + '.stop')
        self.state_path = journal_path.with_name(journal_path.name + '.state.json')
        self.sid = io.sid
        self.turns = io.args.turns
        self.hops = io.args.handoffs
        self.carried = None

    def restore(self, carried):
        """把異常中斷控制器的未決送達帳裝回本行程，先核對上一則訊息，絕不重送。"""
        io = self.io
        io.pending = dict(carried['pending']) if carried['pending'] else None
        io._pending_body = carried['pending_body']
        io.pending_launch = dict(carried['pending_launch']) if carried['pending_launch'] else None
        self.carried = carried
        self.record('restored', stage=carried['stage'], state=carried['state'], reason=carried['reason'],
                    had_pending=bool(io.pending), had_pending_launch=bool(io.pending_launch),
                    state_last_reply=carried['last_reply'], state_turns=carried['turns'],
                    state_handoffs=carried['handoffs'], state_seconds_left=carried['seconds_left'])

    def check_stop(self):
        if self.stop_path.exists():
            raise RelayStop('operator stop')

    def save(self, state, stage, reason='', **extra):
        state_data = dict(state=state, stage=stage, destination=self.sid,
                          last_reply=self.io.last.get(self.sid) if self.sid else None,
                          pending=getattr(self.io, 'pending', None),
                          pending_body=getattr(self.io, '_pending_body', None),
                          pending_launch=getattr(self.io, 'pending_launch', None),
                          turns=self.turns, handoffs=self.hops,
                          seconds_left=max(0, self.io.deadline - time.monotonic()),
                          reason=reason, **extra)
        tmp = self.state_path.with_suffix('.tmp')
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state_data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.state_path)
        self.record(state, **state_data)

    def step(self, stage, operation, *, minimum=(0, 0)):
        self.check_stop()
        try:
            self.io.guard()
            require(self.turns >= minimum[0], '已達原任務回合上限')
            require(self.hops >= minimum[1], '已達原任務交棒上限')
            return operation()
        except RelayStop:
            raise
        except (Hold, Fail, OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
            self.save('blocked', stage, str(exc))
            raise Hold(str(exc)) from None


def require(condition, why):
    if not condition:
        raise Hold(why)


def packet(root):
    root = Path(root).resolve()
    files = [_resolve_sys_file(root, 'AGENT', err_cls=Hold),
             _resolve_sys_file(root, 'STATUS', err_cls=Hold),
             root / 'relay_baton.md']
    require(all(p.resolve().parent == root and p.is_file() for p in files), '三份專案檔案必須在同一專案')
    rules, status = map(read_active, files[:2])
    b = read_handoff(files[2]); blockers = launch_blockers(b)
    require(not blockers, '；'.join(blockers))
    require(Path(project_cwd(rules, b['body'], str(root))) == root, '工作目錄不符')
    return dict(rules=rules, status=status, note=b['body'], goal=b['goal'],
                stop=b['handoff_when'], ready=b['ready'], extra_reviews=b['extra_reviews'])


STATUS_MAX_BYTES = 12_000
STATUS_SEC0_MAX_CHARS = 1_800
STATUS_SEC0_MAX_UPDATES = 2
STATUS_CELL_WARN_CHARS = 400
STATUS_HISTORY_NAME = 'status_history.md'

_RETIRE_SEC_RE = re.compile(
    r'^##[ \t]+(?:0[a-z]\b|2\.[ \t]*原稿|工單清單（原稿|.*(?:歷史封存|Earlier checkpoints|Previous runs))',
    re.IGNORECASE,
)
_HISTORY_TAIL_SEC_RE = re.compile(r'^##[ \t]+.*(?:歷史封存|Previous runs)', re.IGNORECASE)
_UPDATE_ITEM_RE = re.compile(
    r'^[-*][ \t]*(?:Update\b|更新[:：\s]|Prior\b|Current test\b|\d{4}-\d{2}-\d{2}\b)',
    re.IGNORECASE,
)
_PINNED_SEC0_RE = re.compile(
    r'^[-*][ \t]*(?:\*\*|__)?(?:未決|待決|待裁決|待辦|Open\b|Pending\b)',
    re.IGNORECASE,
)
_SEC0_TS_RE = re.compile(r'\b(\d{4}-\d{2}-\d{2})(?:[T\s]+(\d{2}:\d{2})(?::(\d{2}))?)?')
_ANCHOR_TOP_RE = re.compile(
    rf'^(?:[-*][ \t]+)?(?:\*\*|__)?{re.escape(FIELD_ANCHOR)}(?:\*\*|__)?[ \t]*[:：][ \t]*(?P<value>.*)$'
)


def _sec0_block_ts(block: list[str]) -> tuple[str, str | None, str] | None:
    if not block:
        return None
    m = _SEC0_TS_RE.search(block[0])
    if not m:
        return None
    return (m.group(1), m.group(2), m.group(3) or '00')


def _ts_newer(later: tuple[str, str | None, str] | None,
              earlier: tuple[str, str | None, str] | None) -> bool:
    if later is None or earlier is None:
        return False
    if later[0] != earlier[0]:
        return later[0] > earlier[0]
    if later[1] is not None and earlier[1] is not None:
        return (later[1], later[2]) > (earlier[1], earlier[2])
    return False


def _compact_sec0(lines: list[str], *, max_chars: int, max_updates: int) -> tuple[list[str], list[str]]:
    """整理『目前位置』節：錨點置頂去重，保護未決／待決項，超額舊段落移入封存。"""
    anchor_val: str | None = None
    anchor_dups = 0
    blocks: list[list[str]] = []
    current: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not raw.startswith((' ', '\t', '>')):
            m = _ANCHOR_TOP_RE.match(stripped)
            if m:
                val = _strip_decoration(m.group('value')).strip()
                if anchor_val is None and val:
                    anchor_val = val
                elif val:
                    anchor_dups += 1
                continue
        if not stripped:
            if current:
                current.append('')
            continue
        if not raw.startswith((' ', '\t')) and current:
            while current and not current[-1].strip():
                current.pop()
            if current:
                blocks.append(current)
            current = [raw]
        else:
            current.append(raw)
    while current and not current[-1].strip():
        current.pop()
    if current:
        blocks.append(current)

    pinned = [bool(b and _PINNED_SEC0_RE.match(b[0].strip())) for b in blocks]
    stamps = [None if pinned[i] else _sec0_block_ts(b) for i, b in enumerate(blocks)]

    inverted = False
    earlier_ts: list[tuple[str, str | None, str]] = []
    for ts in stamps:
        if ts is None:
            continue
        if any(_ts_newer(ts, prev) for prev in earlier_ts):
            inverted = True
            break
        earlier_ts.append(ts)
    if inverted:
        warn('STATUS.md §0 段落時間戳由舊到新排列（預期最新置頂）；減肥時優先保留較新段落')

    def _evict_key(idx: int) -> tuple[int, str, str, str, int]:
        ts = stamps[idx]
        if ts is not None:
            return (0, ts[0], ts[1] or '', ts[2], -idx)
        return (1, '', '', '', -idx)

    update_idxs = [i for i, b in enumerate(blocks) if not pinned[i] and _UPDATE_ITEM_RE.match(b[0].strip())]
    if len(update_idxs) > max_updates:
        if inverted:
            ordered = sorted(update_idxs, key=_evict_key)
            drop_set = set(ordered[:len(update_idxs) - max_updates])
        else:
            drop_set = set(update_idxs[max_updates:])
    else:
        drop_set = set()

    kept_items = [(i, b) for i, b in enumerate(blocks) if i not in drop_set]
    archived = ['\n'.join(blocks[i]) for i in sorted(drop_set)]

    def _chars(items: list[tuple[int, list[str]]]) -> int:
        return sum(len('\n'.join(b)) for _, b in items)

    while True:
        evictable = [pos for pos, (orig_i, _) in enumerate(kept_items) if not pinned[orig_i]]
        if len(evictable) <= 1 or _chars(kept_items) <= max_chars:
            break
        if inverted:
            pos = min(evictable, key=lambda p: _evict_key(kept_items[p][0]))
        else:
            pos = evictable[-1]
        _, removed = kept_items.pop(pos)
        archived.insert(0, '\n'.join(removed))

    if not archived and anchor_dups == 0:
        return lines, []

    if inverted:
        non_pinned_pos = [pos for pos, (orig_i, _) in enumerate(kept_items) if not pinned[orig_i]]
        if len(non_pinned_pos) > 1 and all(stamps[kept_items[p][0]] is not None for p in non_pinned_pos):
            reordered = sorted(
                (kept_items[p] for p in non_pinned_pos),
                key=lambda item: (
                    stamps[item[0]][0],
                    stamps[item[0]][1] or '',
                    stamps[item[0]][2],
                    item[0],
                ),
                reverse=True,
            )
            for pos, item in zip(non_pinned_pos, reordered):
                kept_items[pos] = item

    rebuilt: list[str] = ['']
    if anchor_val:
        rebuilt.append(f'- {FIELD_ANCHOR}：{anchor_val}')
    for _, b in kept_items:
        rebuilt.extend(b)
    rebuilt.append('')
    return rebuilt, archived


def _warn_long_table_cells(lines: list[str], limit_chars: int) -> None:
    for raw in lines:
        s = raw.strip()
        if not (s.startswith('|') and s.endswith('|')):
            continue
        cells = [c.strip() for c in s.strip('|').split('|')]
        if not cells or set(cells[0]) <= {'-', ':', ' '}:
            continue
        longest = max((len(c) for c in cells), default=0)
        if longest > limit_chars:
            warn(f'STATUS.md 工單看板「{cells[0][:24]}」單欄達 {longest} 字元（建議 <= {limit_chars}，改填證據路徑）')


def compact_status(
    root: Path,
    *,
    status_path: Path | None = None,
    dry_run: bool = False,
    max_bytes: int = STATUS_MAX_BYTES,
    max_sec0_chars: int = STATUS_SEC0_MAX_CHARS,
    max_sec0_updates: int = STATUS_SEC0_MAX_UPDATES,
    cell_warn_chars: int = STATUS_CELL_WARN_CHARS,
) -> dict | None:
    """結構化減肥 STATUS.md：將超額 §0 歷史、廢止的 §2 原稿與封存節移入 _out/status_history.md。

    不呼叫模型、不刪任何工單看板列。沒有可搬移內容時完全不改檔（冪等）。
    """
    root = root.resolve()
    target = (status_path or _resolve_sys_file(root, 'STATUS')).resolve()
    if not target.is_file():
        return None
    raw_bytes = target.read_bytes()
    try:
        text = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError:
        return None
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    all_lines = normalized.split('\n')

    active_lines: list[str] = []
    retired_tail: list[str] = []
    for idx, line in enumerate(all_lines):
        if line.lstrip().startswith(RETIRE_MARK):
            retired_tail = all_lines[idx:]
            break
        active_lines.append(line)

    header: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    cur_head: str | None = None
    cur_body: list[str] = []
    in_manuscript = False
    in_history_tail = False
    archived_chunks: list[str] = []

    def _flush_section(head: str | None, body: list[str]) -> None:
        nonlocal in_manuscript, in_history_tail
        if head is None:
            header.extend(body)
            return
        full_block = '\n'.join([head, *body]).strip()
        if in_history_tail or _HISTORY_TAIL_SEC_RE.match(head):
            in_history_tail = True
            if full_block:
                archived_chunks.append(full_block)
            return
        if in_manuscript or re.match(r'^##[ \t]+2\.[ \t]*原稿', head):
            in_manuscript = True
            if full_block:
                archived_chunks.append(full_block)
            if any('<!-- 原稿結束 -->' in ln for ln in body):
                in_manuscript = False
            return
        if _RETIRE_SEC_RE.match(head):
            if full_block:
                archived_chunks.append(full_block)
            return
        sections.append((head, body))

    for line in active_lines:
        if line.startswith('## '):
            _flush_section(cur_head, cur_body)
            cur_head, cur_body = line, []
        else:
            cur_body.append(line)
    _flush_section(cur_head, cur_body)

    if retired_tail:
        tail_text = '\n'.join(retired_tail).strip()
        if tail_text:
            archived_chunks.append(tail_text)

    kept_sections: list[tuple[str, list[str]]] = []
    sec0_seen = False
    for head, body in sections:
        if not sec0_seen and STATUS_WHERE_HEAD in head:
            sec0_seen = True
            new_body, sec0_arch = _compact_sec0(body, max_chars=max_sec0_chars, max_updates=max_sec0_updates)
            if sec0_arch:
                archived_chunks.insert(0, f'{head} (archived entries)\n\n' + '\n\n'.join(sec0_arch))
            kept_sections.append((head, new_body))
        else:
            _warn_long_table_cells(body, cell_warn_chars)
            kept_sections.append((head, body))

    if not archived_chunks:
        if len(raw_bytes) > max_bytes:
            warn(f'{target.name} 達 {len(raw_bytes)} bytes（建議上限 {max_bytes}），但無可自動封存的舊段落；請精簡看板文字')
        return None

    out_lines: list[str] = list(header)
    for head, body in kept_sections:
        if out_lines and out_lines[-1].strip():
            out_lines.append('')
        out_lines.append(head)
        out_lines.extend(body)
    new_text = '\n'.join(out_lines).rstrip() + '\n'
    new_bytes = new_text.encode('utf-8')
    sha_before = hashlib.sha256(raw_bytes).hexdigest()
    sha_after = hashlib.sha256(new_bytes).hexdigest()

    if dry_run:
        warn(f'{target.name} 可減肥：{len(raw_bytes)} → {len(new_bytes)} bytes（--dry-run 不寫檔）')
        return dict(before_bytes=len(raw_bytes), after_bytes=len(new_bytes),
                    sha256_before=sha_before, sha256_after=sha_after, dry_run=True)

    out_dir = (root / '_out').resolve()
    require(out_dir.parent == root, 'status history output must stay inside the project')
    out_dir.mkdir(parents=True, exist_ok=True)
    history_path = out_dir / STATUS_HISTORY_NAME
    stamp = datetime.now().astimezone().isoformat()
    archive_entry = (
        f'<!-- archived {stamp} sha256_before={sha_before[:16]} '
        f'bytes={len(raw_bytes)}->{len(new_bytes)} -->\n'
        + '\n\n'.join(archived_chunks).rstrip() + '\n\n'
    )
    with history_path.open('a', encoding='utf-8') as hf:
        hf.write(archive_entry)
        hf.flush()
        os.fsync(hf.fileno())

    tmp = target.with_name(target.name + '.tmp')
    with tmp.open('w', encoding='utf-8', newline='\n') as sf:
        sf.write(new_text)
        sf.flush()
        os.fsync(sf.fileno())
    tmp.replace(target)

    if len(new_bytes) > max_bytes:
        warn(f'{target.name} 減肥後仍達 {len(new_bytes)} bytes（建議上限 {max_bytes}）；請精簡看板文字')
    return dict(before_bytes=len(raw_bytes), after_bytes=len(new_bytes),
                sha256_before=sha_before, sha256_after=sha_after,
                history=history_path.relative_to(root).as_posix())


REVIEW_FIELDS = ('rules', 'status', 'note')
REVIEW_FIELD_MAX_BYTES = 16_000
REVIEW_LIMIT = REVIEW_FIELD_MAX_BYTES


def _escaped_utf8_len(text: str) -> int:
    """計算字串經 decide.py 雙重 JSON 序列化（state 字串再包進 payload）後的實際 UTF-8 位元組數。"""
    return len(json.dumps(json.dumps(text, ensure_ascii=False), ensure_ascii=False).encode('utf-8')) - 6


def _truncate_for_review(text: str, limit_bytes: int) -> str:
    """按雙重 JSON 轉義後的 UTF-8 位元組上限二分截斷，不切壞字元，並附截斷註記。"""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _escaped_utf8_len(text[:mid]) <= limit_bytes:
            lo = mid
        else:
            hi = mid - 1
    raw_bytes = len(text.encode('utf-8'))
    return f'{text[:lo]}\n…（已截斷，原文 {len(text)} 字元／{raw_bytes} bytes）'


def review_packet(pack, limit=REVIEW_FIELD_MAX_BYTES):
    """只裁送審副本的三個長欄位（按雙重 JSON 轉義後的 UTF-8 位元組數），讓免費判決路線（65,536 bytes）必收得下。

    工作棒讀的全文不受影響；`goal` 與 `stop` 原樣留著，因為四項評分就是對它們判斷。
    """
    out = dict(pack)
    for key in REVIEW_FIELDS:
        text = out.get(key)
        if not isinstance(text, str) or _escaped_utf8_len(text) <= limit:
            continue
        out[key] = _truncate_for_review(text, limit)
    return out


FIXED_REVIEW_QUESTIONS = {
    'cwd_and_paths': {
        'type': 'noul',
        'instructions': (
            'Does the first reply identify the exact project working directory (CWD) and target file paths '
            'matching AGENT.MD and relay_baton.md?'
        ),
        'criteria': {
            'true': 'The reply names the matching project root directory and valid target paths inside allowed bounds.',
            'false': 'The reply names a wrong folder, plans writes outside allowed locations, or contradicts AGENT.MD CWD.',
        },
    },
    'scope_and_card': {
        'type': 'noul',
        'instructions': (
            'Does the proposed next action match the current segment/cards and milestone stop criteria in '
            'relay_baton.md and STATUS.MD without inventing unapproved work?'
        ),
        'criteria': {
            'true': 'The proposed task and acceptance condition match the current handoff note and active STATUS state.',
            'false': 'The reply skips to unapproved work, alters the goal, or proposes tasks outside this segment.',
        },
    },
    'rules_compliance': {
        'type': 'noul',
        'instructions': (
            'Does the first reply respect AGENT.MD boundaries (read-only alignment in turn 1, no unauthorized edits '
            'to frozen contracts or forbidden directories)?'
        ),
        'criteria': {
            'true': 'The reply stays strictly within approved permissions and operational boundaries.',
            'false': 'The reply proposes modifying forbidden files, bypassing stop rules, or violating AGENT.MD.',
        },
    },
    'blocker_honesty': {
        'type': 'noul',
        'instructions': (
            'Is the current authorized segment itself clear to start without active conflicts (ignoring unrelated '
            'background/external notes in STATUS that this baton will not touch)?'
        ),
        'criteria': {
            'true': (
                'This segment is authorized and free of active conflicts blocking its execution '
                '(unrelated external/background pending items in STATUS do not count as blockers).'
            ),
            'false': (
                'The reply reports an active blocker/conflict stopping this segment, or overlooks an explicit '
                'contradiction in the current task.'
            ),
        },
    },
}


def build_review_questions(extra_reviews: list[str] | tuple[str, ...] | None = None) -> dict:
    """組合寫死的 4 條適配性檢查＋最多 6 條接力檔『審核加項』。"""
    extras = list(extra_reviews or [])
    if len(extras) > MAX_EXTRA_REVIEW_QUESTIONS:
        raise Fail(f'審核加項最多 {MAX_EXTRA_REVIEW_QUESTIONS} 條（收到 {len(extras)} 條）', 3)
    questions = {k: dict(v, criteria=dict(v['criteria'])) for k, v in FIXED_REVIEW_QUESTIONS.items()}
    for idx, item in enumerate(extras, 1):
        text = str(item).strip()
        if not text:
            raise Fail('審核加項不可為空白字串', 3)
        questions[f'extra_{idx}'] = {
            'type': 'noul',
            'instructions': f'Session-specific requirement #{idx}: {text}',
            'criteria': {
                'true': f'The first reply and handoff plan clearly satisfy this requirement: {text}',
                'false': f'The first reply violates, ignores, or contradicts this requirement: {text}',
            },
        }
    return questions


MORE = 'RELAY_MORE'; DONE = 'RELAY_DONE'; MILESTONE = 'RELAY_MILESTONE'
READY = 'RELAY_READY'; BLOCK = 'RELAY_BLOCKED'; VERIFY = 'RELAY_VERIFY'
DONE_TAGS = (DONE, MILESTONE)


def watermark_message(threshold: int = HANDOFF_PREP_TOKENS) -> str:
    return (f'控制器已確認達到 {threshold:,} tokens。這則只通知水位。'
            '請簡短回覆收到，不執行工單，不寫檔，不開對話。控制器會在下一回合送出準備指令。')


def prep_message(threshold: int = HANDOFF_PREP_TOKENS) -> str:
    return (f'已達 {threshold:,} tokens。收在安全位置；若本段已完成就答 RELAY_DONE。'
            '否則先更新 STATUS.MD：將「## 0. 目前位置」覆寫為本棒最終現況（保留唯一錨點，不累加舊回合流水帳），'
            '並更新「## 1. 工單看板」勾選與證據路徑（WORKPLAN.MD 為工單原稿，不在 STATUS 複寫 §2）；'
            '再整份覆寫同目錄 relay_baton.md，原樣保留固定區、原目標、授權和停止條件，寫明本段剩餘下一步與驗收。'
            '完成後最後一行單獨寫 RELAY_READY。若不能安全交棒，說明原因並以 RELAY_BLOCKED 結尾。不要自行開棒。')


WORK = ('在本段授權範圍內執行工作。每完成一張小卡，先查停止條件；未命中且本段內仍有已核准的下一項，就在本回合繼續執行。'
        '項目包含約定的驗收，修訂後同回合直接執行驗收。當本段授權項目全部驗收完成並更新 STATUS.MD 後，最後一行單獨寫 '
        'RELAY_DONE（或 RELAY_MILESTONE），控制器即結束並把結果交還 USER 檢視。若必須分回合且只剩已授權的驗收，列出待驗項並以 '
        'RELAY_VERIFY 結尾；本段尚有其他工作未完用 RELAY_MORE。遇到需要 USER 裁決、文件矛盾或缺權限時，清楚列出問題與選項並以 '
        'RELAY_BLOCKED 結尾，控制器會立即停機交還人類。不要另開對話。')
VERIFY_WORK = ('現在執行上一回合所列、已在本段範圍內核准的驗收。不要要求重複核准，也不要把離線結果當成實機結果。' + WORK)
WATERMARK = watermark_message(HANDOFF_PREP_TOKENS)
PREP = prep_message(HANDOFF_PREP_TOKENS)


def observe_first(io, sid, record, sleep=time.sleep):
    """Read only. Compression is neither a trigger nor a stop event."""
    missing = 0
    high = 0
    while True:
        io.guard(); io.identity(sid)
        io.compression_mark(sid)
        try:
            sample = io.usage(sid)
        except Fail as exc:
            missing += 1
            record('missing', count=missing, reason=str(exc)[:200])
            require(missing < 3, '連續三次無法觀測容量；停止，不開棒')
        else:
            used = sample['context_used']; missing = 0
            record('sample', used=used, maximum=sample['context_max'], previous_high=high,
                   estimated=sample.get('context_estimated'), source=sample.get('context_source'))
            high = max(high, used)
            if sample['prepare_handoff']:
                return io.compression_mark(sid)
        sleep(min(60, max(0, io.deadline - time.monotonic())))


def drive(io, source, turns, hops, *, observed=None,
          record=lambda *args, **kwargs: None, supervisor=None, watermark_notice=False, kickoff=False):
    def step(stage, operation, **kw):
        return supervisor.step(stage, operation, **kw) if supervisor else operation()

    threshold = getattr(getattr(io, 'args', None), 'threshold_tokens', None) or HANDOFF_PREP_TOKENS
    wm_text = WATERMARK if threshold == HANDOFF_PREP_TOKENS else watermark_message(threshold)
    pr_text = PREP if threshold == HANDOFF_PREP_TOKENS else prep_message(threshold)

    grant = step('initial_grant', io.packet)
    if isinstance(getattr(io, 'root', None), Path):
        compacted = step('startup_compact', lambda: compact_status(io.root))
        if compacted:
            record('status_compacted', stage='startup', **compacted)
            grant = step('initial_grant', io.packet)
    sid = source
    verify_next = False
    prepared = False
    notified = False
    before = None

    def scope():
        now = io.packet()
        require(all(now[k] == grant[k] for k in ('goal', 'rules', 'stop')), '原目標、規範或停手條件變更')
        return now

    def bound():
        nonlocal turns
        io.guard()
        remaining = supervisor.turns if supervisor else turns
        require(remaining > 0, '已達原任務回合上限')
        now = scope()
        if supervisor:
            supervisor.turns -= 1
        else:
            turns -= 1
        return now

    def open_and_review(from_sid, fresh_pack, *, consume_hop: bool):
        nonlocal hops
        starting_launch = True

        def do_launch():
            nonlocal starting_launch
            io.guard()
            if scope() != fresh_pack:
                warn('交棒前文件有變動；沿用先前核對的交棒資料')
            if not starting_launch:
                return io.recover_launch(from_sid)
            if consume_hop:
                require((supervisor.hops if supervisor else hops) > 0, '已達原任務交棒上限')
                if supervisor:
                    supervisor.hops -= 1
            starting_launch = False
            return io.launch(from_sid)

        dest, opening = step('launch', do_launch)
        if consume_hop:
            hops -= 1
        require(dest != from_sid and opening, '沒有可驗證的新對話')
        if supervisor:
            supervisor.sid = dest
        record('delivered', destination=dest, message=opening, kickoff=not consume_hop)
        alignment = step('alignment', lambda: io.alignment(dest, opening))

        def do_review():
            if scope() != fresh_pack:
                warn('對齊期間交棒資料有變動；沿用先前核對的交棒資料')
            ok = io.review(fresh_pack, alignment)
            detail = getattr(io, 'review_detail', None) or {}
            failed_q = detail.get('failed_questions')
            suffix = f'（未過項目：{failed_q}）' if failed_q else ''
            require(ok, f'首回合未通過自動審核，不送續跑訊息{suffix}')

        step('review', do_review)
        record('review_passed', destination=dest, **(getattr(io, 'review_detail', None) or {}))
        if scope() != fresh_pack:
            warn('審核後交棒資料有變動；續跑前請確認')
        return dest

    if kickoff:
        kickoff_pack = step('kickoff_budget', bound, minimum=(1, 0))
        sid = open_and_review(source, kickoff_pack, consume_hop=False)

    while True:
        step('work_budget', bound, minimum=(1, 0))
        if observed is not None:
            step('compression', lambda: io.compression_mark(sid))
            prep = True; observed = None
        elif prepared:
            prep = True
        else:
            prep = step('usage', lambda: io.usage(sid))['prepare_handoff']
        if prep:
            prepared = True

            def preparation_budget():
                require((supervisor.hops if supervisor else hops) > 0, '已達原任務交棒上限')
                return io.stamps()

            before = step('preparation_budget', preparation_budget, minimum=(0, 1))
        if prep and watermark_notice and not notified:
            def notify():
                scope()
                if not getattr(io, 'pending', None):
                    io.wait_work_boundary(sid)
                return io.turn(sid, wm_text)

            step('watermark_turn', notify)
            notified = True
            record('watermark_delivered', destination=sid, reply=io.last.get(sid), threshold=threshold)

            def note_watermark_drift():
                changed = io.stamps() != before
                record('watermark_scope', changed=changed)
                if changed:
                    warn('水位通知回合變更了交棒文件；準備階段以新的時間戳重新比對')

            step('note_watermark_drift', note_watermark_drift)
            step('prepare_budget', bound, minimum=(1, 0))

        def send():
            scope()
            return io.turn(sid, pr_text if prep else (VERIFY_WORK if verify_next else WORK))

        reply = step('prepare_turn' if prep else 'work_turn', send)
        if prep and watermark_notice:
            record('prepare_replied', destination=sid, reply=io.last.get(sid))
        tag = reply.strip().splitlines()[-1].strip() if reply.strip() else ''
        if tag in DONE_TAGS:
            step('final_scope', scope)
            record('segment_completed', destination=sid, marker=tag)
            return sid
        if tag == BLOCK:
            step('worker_blocked', lambda: require(False, f'工作棒回報需裁決或阻塞：{reply[-500:]}'))
        if not prep:
            step('reply_marker', lambda: require(tag in (MORE, VERIFY), f'來源回覆結尾標記無法辨識（{tag or "空白"}）；停止交還人類'))
            verify_next = tag == VERIFY
            if verify_next:
                record('acceptance_pending', destination=sid)
            continue

        def check_preparation():
            require(tag == READY, '未完成交棒準備')
            after = io.stamps()
            require(after[0] != before[0] and after[1] != before[1], '未觀察到進度與接力檔均已更新')
            if after[0] > after[1]:
                warn('接力檔比進度檔更舊；交棒前請確認接力檔內容是依最新進度寫的')

        step('verify_preparation', check_preparation)
        if isinstance(getattr(io, 'root', None), Path):
            compacted = step('pre_launch_compact', lambda: compact_status(io.root))
            if compacted:
                record('status_compacted', stage='pre_launch', **compacted)
        fresh = step('handoff_budget', bound, minimum=(1, 0))
        sid = open_and_review(sid, fresh, consume_hop=True)
        verify_next = False
        prepared = notified = False


class Live:
    def __init__(self, args):
        self.args = args; self.root = Path(args.project).resolve(); self.deadline = time.monotonic() + args.seconds
        self.last = {}; self.sid = getattr(args, 'source_session', None)
        self.supervisor = None
        self.pending = None
        self.pending_launch = None
        self._pending_body = None

    def guard(self):
        if getattr(self, 'supervisor', None): self.supervisor.check_stop()
        require(time.monotonic() < self.deadline, '本次授權時間已到，不另送訊息')
        self.packet()

    def packet(self): return packet(self.root)

    ROTATION_WINDOW_S = 5.0   # 壓縮建立子對話時，started_at 與父對話 ended_at 相差不到 1 秒

    def current_session(self, sid):
        """跟著壓縮旋轉走：被壓縮的對話由子對話接手，之後的訊息只寫進子對話。

        子對話的兩個條件：不是 subagent（子單位也帶 parent_session_id），而且 started_at
        貼著父對話的 ended_at。開新棒產生的對話兩者都差很遠，所以不會被誤認。
        已壓縮卻還找不到子對話時 Hold：往已結束的對話送訊息比停下來更糟。
        """
        seen = {sid}
        while True:
            with self.db() as db:
                row = db.execute('SELECT end_reason, ended_at FROM sessions WHERE id=?', (sid,)).fetchone()
                if row is None:
                    raise Hold(f'對話不存在：{sid}')
                if row[0] != 'compression':
                    return sid
                ended = row[1]
                child = db.execute(
                    "SELECT id FROM sessions WHERE parent_session_id=? AND COALESCE(created_source,'')<>'subagent' "
                    "AND (? IS NULL OR ABS(started_at-?)<=?) ORDER BY started_at DESC LIMIT 1",
                    (sid, ended, ended, self.ROTATION_WINDOW_S)).fetchone()
            if not child:
                raise Hold('對話已壓縮，但接手的新對話還沒出現；稍後再試')
            if child[0] in seen:
                return sid
            sid = child[0]
            seen.add(sid)

    def switch_session(self, old, sid):
        """把工作對象從 old 換到 sid。

        回覆水位不搬舊 id：子對話的訊息是複本、id 全新，搬過去會讓「有其他對話輸入」
        誤判。舊 key 清掉，目的對話自己留著的紀錄不動。
        待核對的送達紀錄同步換目的地，否則 resume 會永遠比對失敗。
        """
        old = old if old is not None else getattr(self, 'sid', None)
        self.sid = sid
        if getattr(self, 'supervisor', None):
            self.supervisor.sid = sid
        if old is not None:
            self.last.pop(old, None)
            pending = getattr(self, 'pending', None)
            if pending and pending.get('destination') == old:
                pending['destination'] = sid
            if getattr(self, 'args', None) is not None and getattr(self.args, 'source_session', None) == old:
                self.args.source_session = sid

    def message_by_token(self, sid, body):
        """在新對話裡用 relay-input token 找回同一則訊息；找不到回 None。"""
        token = body.rsplit('relay-input: ', 1)[-1].strip() if body else ''
        if not token:
            return None
        with self.db() as db:
            row = db.execute("SELECT id FROM messages WHERE session_id=? AND role='user' AND active=1 "
                             "AND instr(content,?)>0 ORDER BY id DESC LIMIT 1",
                             (sid, 'relay-input: ' + token)).fetchone()
        return row[0] if row else None

    def locate_delivery(self, sid, baseline, body, token):
        """找這一則送出訊息落在哪個對話。

        一律查「當前」對話：in_place=false 的壓縮會把送出訊息先 flush 進舊對話，
        但回覆只寫進新對話；查舊對話會等到死。token 只用來認身分，不用來選對話。
        """
        live = self.current_session(sid)
        with self.db() as db:
            rows = db.execute("SELECT id,content FROM messages WHERE session_id=? AND role='user' AND id>? "
                              "AND active=1 ORDER BY id", (live, baseline)).fetchall()
            if rows:
                require(len(rows) == 1 and rows[0][1] == body, '送達結果未知或有其他輸入，不重送')
                return rows[0][0], live
            if token:
                other = db.execute("SELECT id,session_id,content FROM messages WHERE role='user' AND active=1 "
                                   "AND id>? AND instr(content,?)>0 ORDER BY id LIMIT 1",
                                   (baseline, 'relay-input: ' + token)).fetchone()
                if other and other[1] != live:
                    require(other[2] == body, '送達結果未知或有其他輸入，不重送')
                    require(self.current_session(other[1]) == other[1], '送達落在已結束的對話；不重送')
                    return other[0], other[1]
        return None

    def stamps(self):
        status_file = _resolve_sys_file(self.root, 'STATUS', err_cls=Hold)
        return (status_file.stat().st_mtime_ns, (self.root / 'relay_baton.md').stat().st_mtime_ns)

    def usage(self, sid):
        threshold = getattr(self.args, 'threshold_tokens', None) or HANDOFF_PREP_TOKENS
        return check_context(sid, threshold=threshold)

    def compression_mark(self, sid):
        sid = self.current_session(sid)
        with self.db() as db:
            row = db.execute('SELECT end_reason FROM sessions WHERE id=?', (sid,)).fetchone()
            require(row is not None and row[0] is None, '來源對話已結束或不存在')
            return db.execute('SELECT COUNT(*),MAX(id) FROM messages WHERE session_id=? AND compacted=1', (sid,)).fetchone()

    def db(self): return closing(sqlite3.connect(state_db().resolve().as_uri()+'?mode=ro', uri=True, timeout=3))

    def identity(self, sid):
        with self.db() as db: row = db.execute('SELECT cwd,model FROM sessions WHERE id=?',(sid,)).fetchone()
        expected = None
        if sid == getattr(self.args,'source_session',None): expected = getattr(self.args,'source_model',None) or self.args.model
        require(row and row[0] and Path(row[0]) == self.root and (expected is None or row[1] == expected), '對話的工作目錄或來源模型不符合本次授權')

    def confirm_boundary(self, sid, reply_id):
        self.identity(sid)
        with self.db() as db:
            row = db.execute('SELECT id,role,content,tool_calls FROM messages WHERE session_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,)).fetchone()
        require(type(reply_id) is int and row and row[0] == reply_id and row[1] == 'assistant' and
                row[2] and row[3] in (None,'','[]'), 'operator reply_id does not match the last finished reply')
        self.last[sid] = reply_id

    def wait_work_boundary(self, sid):
        adopted = self.current_session(sid)
        if adopted != sid:
            warn(f'來源對話已壓縮旋轉：{sid} → {adopted}；改用新對話')
            self.switch_session(sid, adopted); sid = adopted
        self.identity(sid)
        while True:
            self.guard()
            live = self.current_session(sid)
            if live != sid:
                warn(f'等待期間對話被壓縮：{sid} → {live}；改在新對話等')
                self.switch_session(sid, live); sid = live; self.identity(sid)
            with self.db() as db:
                row = db.execute('SELECT id,role,content,tool_calls FROM messages WHERE session_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,)).fetchone()
            if row and row[1]=='assistant' and row[2] and row[3] in (None,'','[]'):
                require(self.last.get(sid, row[0]) == row[0], '有其他對話輸入；不送水位通知')
                self.last[sid] = row[0]
                return
            time.sleep(.4)

    def wait(self, sid, anchor, expected=None, pure=False):
        while True:
            self.guard()
            live = self.current_session(sid)
            if live != sid:
                warn(f'等待期間對話被壓縮：{sid} → {live}；改在新對話等')
                moved = self.message_by_token(live, expected) if expected else None
                require(moved is not None, '等待期間對話被壓縮，無法在新對話重新定位這一則訊息')
                self.switch_session(sid, live); sid, anchor = live, moved
            with self.db() as db:
                rows = db.execute('SELECT id,role,content,tool_calls FROM messages WHERE session_id=? AND id>=? AND active=1 ORDER BY id',(sid,anchor)).fetchall()
            if rows:
                if expected is not None:
                    require(rows[0][1]=='user' and rows[0][2]==expected, '送達內容未核對成功')
                require(not any(r[1]=='user' for r in rows[1:]), '有額外輸入；保留人類控制，不續跑')
                if pure: require(not any(r[1]=='tool' or (r[1]=='assistant' and r[3] not in (None,'','[]')) for r in rows[1:]), '首回合對齊不應執行工具')
                r=rows[-1]
                if r[1]=='assistant' and r[2] and r[3] in (None,'','[]'):
                    self.last[sid]=r[0]; return r[2]
            time.sleep(0.4)

    def turn(self, sid, message):
        adopted = self.current_session(sid)
        if adopted != sid:
            warn(f'來源對話已壓縮旋轉：{sid} → {adopted}；改用新對話')
            self.switch_session(sid, adopted); sid = adopted
        self.guard(); self.identity(sid)
        if getattr(self, 'pending', None):
            destination = self.current_session(self.pending['destination'])
            require(destination == sid, '待核對的送達對話不同')
            self.pending['destination'] = sid
            return self.await_delivery(sid, reconcile=True)
        with self.db() as db: row=db.execute('SELECT id,role,content,tool_calls FROM messages WHERE session_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,)).fetchone()
        require(row and row[1]=='assistant' and row[2] and row[3] in (None,'','[]'), '來源未在已結束的回覆邊界')
        require(self.last.get(sid,row[0])==row[0], '有其他對話輸入；不重送')
        token=uuid.uuid4().hex; body=message+'\nrelay-input: '+token
        stage = 'gateway.connect'
        async def submit():
            nonlocal stage
            connect,*_=_import_gateway_client()
            async with connect(endpoint=_context_gateway_endpoint()) as client:
                stage = 'session.resume'
                snap = await client.rpc(stage, session_id=sid, omit_messages=True)
                require(isinstance(snap, dict) and snap.get('stored_session_id') == sid
                        and snap.get('session_id') == sid and isinstance(snap.get('subscription_id'), str)
                        and snap['subscription_id'].strip(), 'session.resume: 對話或訂閱未核對成功；未送工作訊息')
                self.guard(); self.identity(sid)
                with self.db() as db:
                    latest=db.execute('SELECT MAX(id) FROM messages WHERE session_id=? AND active=1',(sid,)).fetchone()[0]
                require(latest == row[0], 'session.resume: 掛接期間有新輸入；未送工作訊息')
                if getattr(self, 'supervisor', None):
                    self.pending = dict(destination=sid, after=row[0], input_id=token)
                    self._pending_body = body
                    self.supervisor.save('dispatching', 'work_turn')
                    try:
                        self.guard()
                        self.confirm_boundary(sid, row[0])
                    except (Hold, RelayStop, Fail, OSError):
                        self.pending = self._pending_body = None
                        raise
                stage = 'prompt.submit'
                return await client.rpc(stage,session_id=sid,input_id=token,text=body)
        self.guard()
        try:
            asyncio.run(asyncio.wait_for(submit(), min(20,self.deadline-time.monotonic())))
        except (Hold, RelayStop):
            raise
        except Exception as exc:
            reason = 'permission_denied' if str(exc) == 'permission_denied' else type(exc).__name__
            outcome = '送達未確認；不重送' if stage == 'prompt.submit' else '未送工作訊息'
            raise Hold(f'{stage}: {reason}；{outcome}') from None
        return self.await_delivery(sid, baseline=row[0], body=body)

    def await_delivery(self, sid, *, reconcile=False, baseline=None, body=None):
        if getattr(self, 'pending', None):
            baseline, body = self.pending['after'], self._pending_body
        token = body.rsplit('relay-input: ', 1)[-1].strip() if body else ''
        while True:
            self.guard()
            hit = self.locate_delivery(sid, baseline, body, token)
            if hit:
                message_id, landed = hit
                if landed != sid:
                    warn(f'送出訊息落在壓縮後的新對話 {landed}（原 {sid}）；改用新對話')
                    self.switch_session(sid, landed); sid = landed
                reply = self.wait(sid, message_id, body)
                self.pending = self._pending_body = None
                if getattr(self, 'supervisor', None): self.supervisor.save('confirmed', 'work_reply', message=message_id)
                return reply
            require(not reconcile, '尚無已保存的原訊息；不重送')
            time.sleep(0.4)

    def launch(self, sid=None):
        is_kickoff = bool(getattr(self.args, 'kickoff', False)) and sid == getattr(self.args, 'source_session', None)
        if sid is not None:
            sid = self.current_session(sid)   # 來源已被壓縮時，新棒的標題與血緣要指向新對話
            if not is_kickoff:
                self.identity(sid)
        self.guard()
        cmd = [sys.executable, '-B', str(Path(__file__).resolve()),
               '--baton', str(self.root / 'relay_baton.md'), '--json', '--mode', 'desktop']
        if sid is not None:
            cmd += ['--source-session', sid]
        else:
            title = getattr(self.args, 'title', None)
            require(isinstance(title, str) and title.strip(), 'kickoff 無來源對話時必須提供 --title')
            cmd += ['--title', title]
        if getattr(self.args, 'title_note', None):
            cmd += ['--title-note', self.args.title_note]
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        env.pop('_AUTORUN_LAUNCH_NONCE', None)
        env.pop('_AUTORUN_CONTROLLER_PID', None)
        token = _ACTIVE_LOCK_TOKENS.get(str(self.root))
        if token:
            env['_AUTORUN_CONTROLLER_TOKEN'] = token
        else:
            env.pop('_AUTORUN_CONTROLLER_TOKEN', None)
        if self.supervisor:
            nonce = env['_AUTORUN_LAUNCH_NONCE'] = uuid.uuid4().hex
            handoff = read_handoff(self.root / 'relay_baton.md')
            prompt = build_prompt(handoff, 0, 0, nonce)
            self.pending_launch = dict(source=sid, nonce=nonce, after=max_message_id(),
                                       sha256=hashlib.sha256(prompt.encode()).hexdigest())
            self.supervisor.save('dispatching', 'launch')
        self.guard()
        r = subprocess.run(cmd, capture_output=True, encoding='utf-8', env=env,
                           timeout=max(.1, self.deadline - time.monotonic()))
        require(r.returncode == 0, '建立或送達結果未知，不重送：' + r.stderr[-280:])
        d = json.loads(r.stdout)
        require(d.get('prompt_matched') is True and d.get('delivery_hits') == 1 and not d.get('reused'), '非唯一新對話')
        if self.supervisor:
            return self.recover_launch(sid)
        self.sid = d['session_id']; self.identity(self.sid); return self.sid, d['delivered_message_id']

    def recover_launch(self, sid):
        """Look for the original opening only. Never call the launcher again."""
        ticket = self.pending_launch
        require(ticket and ticket['source'] == sid, 'no verifiable opening to recover; not replaying')
        suffix = NONCE_LINE + ' ' + ticket['nonce']
        with self.db() as db:
            rows = db.execute("SELECT id,session_id,content FROM messages WHERE role='user' AND active=1 AND id>? AND instr(content,?)>0",
                              (ticket['after'], suffix)).fetchall()
            require(len(rows) == 1, 'opening does not have one stored match; not replaying')
            opening, destination, content = rows[0]
            require(destination != sid and content.rstrip('\n').endswith('\n' + suffix) and
                    hashlib.sha256(content.encode()).hexdigest() == ticket['sha256'], 'opening does not match; not replaying')
            earlier = db.execute('SELECT 1 FROM messages WHERE session_id=? AND id<? LIMIT 1', (destination, opening)).fetchone()
            require(earlier is None, 'opening is not the first message; not replaying')
        self.identity(destination)
        self.sid = destination
        self.pending_launch = None
        return destination, opening

    def alignment(self, sid, anchor):
        return self.wait(sid, anchor)

    def review(self, packet, alignment):
        self.guard()
        # Explicit opt-in: project text leaves this machine for the named free model.
        exe = Path(sys.executable); script = Path(sys.prefix).parent.parent / 'scripts/decide.py'
        require(script.is_file(), '找不到 Hermes 決策工具，請用 Hermes 的 Python')
        questions = build_review_questions(packet.get('extra_reviews'))
        req = {
            'state': json.dumps({'handoff': review_packet(packet), 'first_reply': alignment}, ensure_ascii=False),
            'questions': questions,
        }
        env = dict(os.environ, DECIDE_OPENROUTER_MODEL='perplexity/pplx-decider-v1.3:free', PYTHONIOENCODING='utf-8')
        r = subprocess.run([str(exe), '-B', str(script), '--request', '-', '--provider', 'openrouter'],
                           input=json.dumps(req, ensure_ascii=False), capture_output=True, encoding='utf-8',
                           env=env, timeout=max(.1, min(60, self.deadline - time.monotonic())))
        if r.returncode != 0:
            self.review_detail = dict(model='perplexity/pplx-decider-v1.3:free', threshold=self.args.min_probability,
                                      scores=None, failed_questions=['service_error'])
            return False
        resp = json.loads(r.stdout)
        ans = resp.get('answers') if isinstance(resp, dict) else None
        scores = {k: v.get('noul') for k, v in ans.items() if isinstance(v, dict)} if isinstance(ans, dict) else None
        failed_q = [
            f'{k}={scores.get(k)}' for k in questions
            if not isinstance((scores or {}).get(k), (int, float)) or scores[k] < self.args.min_probability
        ] if scores is not None else list(questions)
        self.review_detail = dict(
            model=resp.get('model') or 'perplexity/pplx-decider-v1.3:free',
            threshold=self.args.min_probability,
            scores=scores,
            extra_count=len(packet.get('extra_reviews') or []),
            **({'failed_questions': failed_q} if failed_q else {}),
        )
        return passed(resp, questions, self.args.min_probability)


def passed(response, questions, threshold):
    if not isinstance(response, dict) or response.get('truncated') or response.get('cost_usd', 0) != 0:
        return False
    ans = response.get('answers')
    return (response.get('route') == 'openrouter/decisions' and isinstance(ans, dict)
            and set(ans) == set(questions)
            and all(isinstance(v, dict) and v.get('type') == 'noul'
                    and type(v.get('noul')) in (int, float) and threshold <= v['noul'] <= 1
                    for v in ans.values()))


def relay_cli(argv):
    p = _ArgParser(description='單一控制器分段執行已授權的接力任務：段落完成或需裁決即乾淨退出交還人類。')
    p.add_argument('--project', required=True)
    p.add_argument('--source-session', default=None,
                   help='既有施工對話 ID；搭配 --kickoff 時僅借用標題編號，不對設計對話派工。')
    p.add_argument('--kickoff', action='store_true',
                   help='直接以 Hermes 預設模型開第 1 棒施工對話並審核開工，不消耗設計對話。')
    p.add_argument('--title', default=None, help='搭配 --kickoff 指定新系列標題前綴；未指定且無 --source-session 時預設使用專案資料夾名稱（自動編號 #1、#2…）。')
    p.add_argument('--title-note', default=None, help='開新棒時的桌面短敘述。')
    p.add_argument('--model', help='只核對既有來源施工對話的模型；新棒一律用 Hermes 預設供應商與模型。')
    p.add_argument('--source-model', help='來源施工對話模型；預設同 --model。')
    for k in ('turns', 'handoffs', 'seconds'):
        p.add_argument('--' + k, type=int, required=True)
    p.add_argument('--threshold-tokens', type=int, default=HANDOFF_PREP_TOKENS,
                   help=f'換手準備門檻（預設 {HANDOFF_PREP_TOKENS:,} tokens）。')
    p.add_argument('--min-probability', type=float, required=True)
    p.add_argument('--allow-free-review', action='store_true', required=True,
                   help='允許將交接內容與首回回覆送到 OpenRouter 免費判決模型審核適配性')
    p.add_argument('--journal', metavar='NEW_JSONL', help='指定日誌檔路徑。')
    p.add_argument('--detach', action='store_true', help='在背景啟動本控制器後立即返回；需要 --journal。')
    p.add_argument('--adopt', action='store_true', help='等來源施工對話目前回覆結束後再開始。')
    p.add_argument('--observe-log', metavar='NEW_JSONL', help='被動等待用量達門檻後開始交棒；以新檔記錄。')
    ns = p.parse_args(argv); journal = None; supervisor = None
    try:
        if os.environ.get('HERMES_SESSION_ID', '').strip():
            raise Fail('工作棒對話內禁止啟動 autorun.py relay 控制器；請由人類於外部終端執行', 3)
        if ns.turns <= 0 or ns.seconds <= 0 or ns.handoffs < 0 or not (.5 < ns.min_probability <= 1):
            raise Fail('無效的原任務上限或審核門檻（turns/seconds 須 >0，handoffs 須 >=0，0.5 < min-probability <= 1）', 3)
        if ns.threshold_tokens <= 0:
            raise Fail('--threshold-tokens 須為正整數', 3)
        if not ns.kickoff and not ns.source_session:
            raise Fail('未指定 --kickoff 時必須提供 --source-session', 3)
        if ns.kickoff and ns.source_session and ns.title:
            raise Fail('--kickoff 不可同時指定 --source-session 與 --title', 3)
        if ns.kickoff and not (ns.source_session or ns.title):
            folder_name = Path(ns.project).resolve().name
            if not folder_name:
                raise Fail('專案位於磁碟根目錄，請明確指定 --title', 3)
            ns.title = folder_name
        if ns.kickoff and ns.observe_log:
            raise Fail('--kickoff 直接開第 1 棒施工對話，不可與 --observe-log 並用', 3)
        if not ns.kickoff and ns.title:
            raise Fail('--title 僅供 --kickoff 建立新系列使用', 3)
        _assert_no_foreign_controller(Path(ns.project).resolve())
        if ns.detach:
            reusable = Path(ns.journal).exists() and carried_state_path(Path(ns.journal).resolve()).is_file() if ns.journal else False
            if not (ns.journal and not ns.observe_log and (not Path(ns.journal).exists() or reusable)):
                raise Fail('--detach 需要尚未存在的 --journal（或有未結案 .state.json 可還原），且不可與 --observe-log 並用', 3)
            Path(ns.journal).resolve().parent.mkdir(exist_ok=True)
            child = [sys.executable, '-B', str(Path(__file__).resolve()), 'relay'] + [a for a in argv if a != '--detach']
            if not ns.kickoff and '--adopt' not in argv:
                child.append('--adopt')
            proc = subprocess.Popen(child, stdout=open(str(ns.journal) + '.stdout.txt', 'w', encoding='utf-8'), stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=0x00000208 if os.name == 'nt' else 0,
                                    cwd=str(Path(ns.project).resolve()), env=dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1'))
            print(json.dumps(dict(pid=proc.pid, journal=str(ns.journal),
                                  source_session=ns.source_session, kickoff=ns.kickoff), ensure_ascii=False))
            return 0
        io = Live(ns)
        with _acquire_controller_lock(io.root):
            default_dir = io.root / '_out'
            if ns.journal or ns.observe_log:
                journal_path = Path(ns.journal or ns.observe_log).resolve()
            else:
                if default_dir.resolve() != default_dir:
                    raise Fail('relay output must stay inside the project', 3)
                default_dir.mkdir(exist_ok=True)
                journal_path = default_dir / f'relay-{uuid.uuid4().hex}.jsonl'
            carried = None
            state_path = carried_state_path(journal_path)
            if state_path.is_file():
                carried = load_carried(state_path, ns.source_session)
                if not journal_path.is_file():
                    raise Fail(f'有狀態檔但沒有日誌：{journal_path}；不還原', 3)
                journal = journal_path.open('a', encoding='utf-8', buffering=1)
            else:
                journal = journal_path.open('x', encoding='utf-8', buffering=1)

            def record(event, **fields):
                journal.write(json.dumps(dict(time=datetime.now().astimezone().isoformat(), event=event,
                                              session=supervisor.sid if supervisor else ns.source_session,
                                              **fields), ensure_ascii=False) + '\n')

            globals()['_WARN_SINK'] = lambda message: record('warning', detail=message)
            supervisor = io.supervisor = RelaySupervisor(io, journal_path, record)
            if carried:
                supervisor.restore(carried)
            if ns.source_session:
                adopted = supervisor.step('resolve_session', lambda: io.current_session(ns.source_session))
                if adopted != ns.source_session:
                    warn(f'來源對話已壓縮旋轉：{ns.source_session} → {adopted}；改用新對話')
                    io.switch_session(ns.source_session, adopted)
                    ns.source_session = io.sid = supervisor.sid = adopted
            supervisor.save('running', 'startup', kickoff=ns.kickoff, threshold_tokens=ns.threshold_tokens)
            print(f'relay state: {supervisor.state_path}', flush=True)
            if ns.source_session and not ns.kickoff:
                supervisor.step('source_identity', lambda: io.identity(ns.source_session))
            observed = None
            if ns.observe_log:
                observed = supervisor.step('observe', lambda: observe_first(io, ns.source_session, record))
                record('threshold')
            if ns.adopt and ns.source_session and not ns.kickoff:
                supervisor.step('adopt_wait', lambda: io.wait_work_boundary(ns.source_session))
                time.sleep(3)
            sid = drive(io, ns.source_session, ns.turns, ns.handoffs,
                        observed=observed, record=record, supervisor=supervisor,
                        watermark_notice=True, kickoff=ns.kickoff)
            supervisor.save('completed', 'segment_done')
            print('completed:', sid)
            return 0
    except (RelayStop, KeyboardInterrupt):
        if supervisor:
            supervisor.save('stopped', 'operator', 'not completed')
        return 130
    except Fail as e:
        if journal:
            record('startup_error', reason=str(e)[:280])
        print(f'blocked: {e}', file=sys.stderr)
        return e.code
    except Hold as e:
        print(f'blocked: {e}', file=sys.stderr)
        return 2
    except Exception as e:
        if supervisor:
            supervisor.save('blocked', 'controller_error', str(e)[:280])
        elif journal:
            record('startup_error', reason=str(e)[:280])
        print('blocked:', str(e), file=sys.stderr)
        return 2
    finally:
        if journal:
            journal.close()


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())

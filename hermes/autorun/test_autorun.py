"""autorun.py 的離線回歸測試。對應 2026-11-13 一檔化版（nonce 送達、Popen 開棒）。

原則：
  * 不開真的 session：`launch_live`／`run_oneshot`／`subprocess.Popen` 全部換成假的。
  * 不碰真的 state.db 與 desktop.log：一律用暫存目錄裡的合成檔。
  * 每個判準至少一個負向案例（不該算成功的情況要真的不算）。
執行：python3 -B test_autorun.py
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("autorun_under_test", BASE / "autorun.py")
a = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(a)

SCRATCH = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "hermes" / "cache" / "scratch"

SCHEMA = (
    "CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, message_count INTEGER, started_at REAL);"
    "CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
    " content TEXT, timestamp REAL);"
)

HANDOFF_OK = "最終目標：G\n換手條件：H\n啟動授權：YES\n現在在哪：W\n"


class TempCase(unittest.TestCase):
    """每個測試一個暫存目錄；結束時整個刪掉。"""

    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(prefix="autorun-test-", dir=SCRATCH)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path


# ---------------------------------------------------------------- 接力檔解析

class HandoffTests(TempCase):
    def read(self, text: str) -> dict:
        return a.read_handoff(self.write("relay_baton.md", text))

    def assert_rejected(self, text: str, why: str):
        with self.assertRaises(a.Fail, msg=why) as caught:
            self.read(text)
        self.assertEqual(caught.exception.code, 3, why)

    def test_filled_handoff_returns_all_keys(self):
        got = self.read(HANDOFF_OK)
        for key in ("path", "goal", "handoff_when", "launch_approved", "where_now", "chars", "sha256"):
            self.assertIn(key, got)
        self.assertEqual((got["goal"], got["handoff_when"], got["where_now"]), ("G", "H", "W"))
        self.assertTrue(got["launch_approved"])

    def test_missing_required_field_rejected(self):
        # 2026-11-22：位置改由 STATUS 提供，接力檔只必填目標與停手條件。
        for field in (a.FIELD_GOAL, a.FIELD_HANDOFF):
            with self.subTest(field=field):
                text = "\n".join(line for line in HANDOFF_OK.splitlines()
                                 if not line.startswith(field)) + "\n"
                self.assert_rejected(text, f"缺 {field}")

    def test_missing_where_is_allowed(self):
        """接力檔不寫「現在在哪」不再擋開棒；值留 None，由 build_prompt 從 STATUS 補。"""
        text = "\n".join(line for line in HANDOFF_OK.splitlines()
                         if not line.startswith(a.FIELD_WHERE)) + "\n"
        got = self.read(text)
        self.assertIsNone(got["where_now"])
        self.assertTrue(got["launch_approved"])

    def test_status_where_reads_section_zero(self):
        text = ("# Relay\n\n## 0. 目前位置\n\n- 已完成：W-01\n- 待裁決：W-03\n\n"
                "## 1. 看板\n\n不該被讀到\n")
        self.assertEqual(a.status_where(text), "已完成：W-01；待裁決：W-03")
        self.assertEqual(a.status_where("# 只有標題\n"), "")

    def test_missing_or_no_approval_is_not_approved(self):
        """D2：缺這行或不是 YES → launch_approved False（main 再轉成 exit 3）。"""
        variants = {
            "缺行": HANDOFF_OK.replace("啟動授權：YES\n", ""),
            "NO": HANDOFF_OK.replace("啟動授權：YES", "啟動授權：NO"),
            "佔位符": HANDOFF_OK.replace("啟動授權：YES", "啟動授權：<待確認>"),
        }
        for label, text in variants.items():
            with self.subTest(label=label):
                self.assertFalse(self.read(text)["launch_approved"])

    def test_approval_accepts_lowercase_yes(self):
        self.assertTrue(self.read(HANDOFF_OK.replace("YES", "yes"))["launch_approved"])

    def test_placeholder_rejected(self):
        """值含 <…>，或整值是 [待填]／TODO／TBD／待填 → 視為沒填。"""
        for bad in ("<填寫>", "見 <檔案>", "[待填]", "TODO", "TBD", "待填"):
            with self.subTest(value=bad):
                self.assert_rejected(HANDOFF_OK.replace("最終目標：G", f"最終目標：{bad}"), bad)

    def test_bracket_and_todo_text_accepted(self):
        """`[整理文件]`、`TODO 表 A-1 全部完成` 是正常值，不是佔位符。"""
        for good in ("[整理文件]", "TODO 表 A-1 全部完成", "[AGENTS](AGENTS.md) 執行"):
            with self.subTest(value=good):
                got = self.read(HANDOFF_OK.replace("最終目標：G", f"最終目標：{good}"))
                self.assertEqual(got["goal"], good)

    def test_duplicate_field_rejected(self):
        self.assert_rejected(HANDOFF_OK + "最終目標：第二個\n", "重複欄位")

    def test_glob_and_dunder_preserved(self):
        """P0-3：沒有 _clean，值裡所有 ** 與 __ 原樣保留。"""
        value = "Edit src/**/task.py and foo__bar, then pkg/__init__.py"
        got = self.read(HANDOFF_OK.replace("最終目標：G", f"最終目標：{value}"))
        self.assertEqual(got["goal"], value)

    def test_paired_bold_around_whole_value_stripped(self):
        got = self.read(HANDOFF_OK.replace("最終目標：G", "最終目標：**整個值**"))
        self.assertEqual(got["goal"], "整個值")

    def test_heading_style_not_parsed(self):
        """標題式寫法（標題底下寫一段）已刪：折行會無聲丟失，本版視為沒填。"""
        text = "## 最終目標\n\nG 寫在下一行\n換手條件：H\n啟動授權：YES\n現在在哪：W\n"
        self.assert_rejected(text, "標題式")

    def test_inline_prefix_variants(self):
        text = "- 最終目標：G\n> 換手條件：H\n### 啟動授權：YES\n* 現在在哪：W\n"
        got = self.read(text)
        self.assertEqual((got["goal"], got["handoff_when"], got["where_now"]), ("G", "H", "W"))
        self.assertTrue(got["launch_approved"])

    def test_retirement_area_is_not_parsed(self):
        """檔尾退休區的舊欄位不參與解析（否則歷史會造成重複欄位誤判）。"""
        text = HANDOFF_OK + "\n<!-- ===== 退休區 =====\n最終目標：舊的\n現在在哪：舊的\n===== -->\n"
        self.assertEqual(self.read(text)["goal"], "G")

    def test_empty_value_rejected(self):
        self.assert_rejected(HANDOFF_OK.replace("最終目標：G", "最終目標："), "空值")

    def test_stop_line_blocks_auto(self):
        """第一行是總開關：停止句還在 → 不自動開棒。"""
        got = self.read("#停止以下自動流程。\n" + HANDOFF_OK)
        self.assertFalse(got["auto_enabled"])
        self.assertIn("停止以下自動流程", got["auto_line"])

    def test_hash_removed_but_sentence_left_still_blocks(self):
        """只刪 `#`、文字仍是「停止以下自動流程。」→ 仍要擋（USER 的原始想法）。"""
        got = self.read("停止以下自動流程。\n" + HANDOFF_OK)
        self.assertFalse(got["auto_enabled"])

    def test_start_line_allows_auto(self):
        got = self.read("自動接力：啟動\n" + HANDOFF_OK)
        self.assertTrue(got["auto_enabled"])

    def test_no_switch_line_is_enabled(self):
        self.assertTrue(self.read(HANDOFF_OK)["auto_enabled"])

    def test_stop_line_after_title_still_blocks(self):
        """標題在停止句前面也不能繞過：掃前五個非空行。"""
        got = self.read("# 接力檔｜P\n\n#停止以下自動流程。\n" + HANDOFF_OK)
        self.assertFalse(got["auto_enabled"])


class TemplateTests(TempCase):
    """範本必須「還沒填就被擋、填完就能開」，否則使用者照抄會踩空。"""

    template = BASE / "templates" / "relay_baton.md"

    def setUp(self):
        super().setUp()
        self.write("AGENT.md", f"Fixed test rules.\nCWD: {self.root}\n")
        self.write("STATUS.md", "Current test status.\n")

    def test_template_is_single_file(self):
        self.assertTrue(self.template.is_file())
        self.assertFalse((BASE / "接手範本.md").exists())
        self.assertFalse((BASE / "TODO範本.md").exists())
        self.assertFalse((BASE / "接力範本.md").exists())

    def test_template_first_line_is_stop_switch(self):
        """範本第一行必須是停止開關；漏放會讓填完的檔「沒設開關也能開棒」。"""
        first = self.template.read_text(encoding="utf-8").splitlines()[0].strip()
        self.assertTrue(first.lstrip("#").strip().startswith("停止以下自動流程"),
                        f"範本第一行不是停止開關：{first!r}")

    def test_unfilled_template_rejected(self):
        with self.assertRaises(a.Fail) as caught:
            a.read_handoff(self.template)
        self.assertEqual(caught.exception.code, 3)

    def test_template_defaults_to_no_approval(self):
        self.assertIn(f"{a.FIELD_APPROVAL}：NO", self.template.read_text(encoding="utf-8"))

    def test_filled_template_copy_passes(self):
        text = (self.template.read_text(encoding="utf-8")
                .replace("<專案名>", "驗證專案")
                .replace("<一兩句話：要達成什麼，不寫怎麼做>", "讓測試全綠")
                .replace("<本棒停手條件：缺必要核准、邏輯矛盾、重要語意不清或其他已核准停止條件；發現即停>", "要花錢時交回人")
                .replace("<做到哪裡，一句話。不要貼進度流水帳。>", "S6 完成"))
        got = a.read_handoff(self.write("filled.md", text))
        self.assertEqual(got["goal"], "讓測試全綠")
        self.assertFalse(got["launch_approved"])   # 範本預設 NO，要人手動改

    def test_filled_template_with_switch_removed_is_enabled(self):
        """照流程填完、刪掉第一行停止開關 → 自動開棒解除。"""
        text = (self.template.read_text(encoding="utf-8").split("\n", 1)[1]
                .replace("<專案名>", "驗證專案")
                .replace("<一兩句話：要達成什麼，不寫怎麼做>", "讓測試全綠")
                .replace("<本棒停手條件：缺必要核准、邏輯矛盾、重要語意不清或其他已核准停止條件；發現即停>", "要花錢時交回人")
                .replace("<做到哪裡，一句話。不要貼進度流水帳。>", "S6 完成"))
        got = a.read_handoff(self.write("filled-switch-off.md", text))
        self.assertTrue(got["auto_enabled"])

    def test_build_prompt_has_nonce_and_names_one_file(self):
        text = (self.template.read_text(encoding="utf-8")
                .replace("<一兩句話：要達成什麼，不寫怎麼做>", "G")
                .replace("<本棒停手條件：缺必要核准、邏輯矛盾、重要語意不清或其他已核准停止條件；發現即停>", "H")
                .replace("<做到哪裡，一句話。不要貼進度流水帳。>", "W"))
        got = a.read_handoff(self.write("filled.md", text))
        prompt = a.build_prompt(got, 60, 1800, "deadbeef")
        self.assertIn(f"{a.NONCE_LINE} deadbeef", prompt)
        self.assertIn(got["path"], prompt)
        self.assertIn("STATUS.md", prompt)
        self.assertTrue(prompt.endswith("--- 接力檔正文結束 ---\nautorun-nonce: deadbeef\n"))
        self.assertNotIn("TODO 表的路徑", prompt)

    def test_prompt_passes_through_approved_rules_only(self):
        approved = "停止條件：已核准的停止條件。"
        handoff = a.read_handoff(self.write("rules.md", HANDOFF_OK + "\n" + approved + "\n"))
        prompt = a.build_prompt(handoff, 60, 1800, "rules-test")
        self.assertEqual(prompt.count(approved), 1)
        self.assertNotIn("接手界線", prompt)
        self.assertNotIn("不因付費本身停手或重複請示", prompt)

    def test_template_has_no_third_failure_or_payment_trigger(self):
        text = self.template.read_text(encoding="utf-8")
        self.assertNotIn("同一動作失敗第三次", text)
        self.assertIn("缺必要核准", text)
        self.assertIn("不因付費本身停手", text)
        self.assertIn("先更新 STATUS，再全面覆寫本檔", text)


# ---------------------------------------------------------------- 桌面證據

class DesktopTests(TempCase):
    def setUp(self):
        super().setUp()
        self.log = self.root / "desktop.log"
        patcher = patch.object(a, "desktop_log", return_value=self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def append(self, text: str):
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(text)

    def test_missing_baseline_returns_false(self):
        """基準不存在 → 不認任何證據（P0-5①）。"""
        self.assertFalse(a.desktop_baseline()["exists"])
        self.log.write_text("[deeplink] delivered open/s1\n", encoding="utf-8")
        self.assertFalse(a.desktop_delivered("s1", {"exists": False}, wait_s=0))

    def test_only_new_complete_line_counts(self):
        self.log.write_text("[deeplink] delivered open/s0\n", encoding="utf-8")
        baseline = a.desktop_baseline()
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))    # 舊紀錄
        self.append("[deeplink] delivered open/s1\n")
        self.assertTrue(a.desktop_delivered("s1", baseline, wait_s=0))

    def test_prefix_id_not_satisfied(self):
        """`open/s1-extra` 不能滿足 `open/s1`（P0-5③）。"""
        self.log.write_text("", encoding="utf-8")
        baseline = a.desktop_baseline()
        self.append("[deeplink] delivered open/s1-extra\n")
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))

    def test_partial_line_not_counted(self):
        """半行不算；補上換行才算（P0-5②）。"""
        self.log.write_text("", encoding="utf-8")
        baseline = a.desktop_baseline()
        self.append("[deeplink] delivered open/s1")
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))
        self.append("\n")
        self.assertTrue(a.desktop_delivered("s1", baseline, wait_s=0))

    def test_shrink_returns_false(self):
        """檔案變小 → 舊基準失效（P0-5④）。"""
        self.log.write_text("old line 1\nold line 2\n", encoding="utf-8")
        baseline = a.desktop_baseline()
        self.log.write_text("[deeplink] delivered open/s1\n", encoding="utf-8")
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))

    def test_inode_change_returns_false(self):
        """log 被換檔（inode 變）→ 舊基準失效（P0-5④）。"""
        self.log.write_text("old\n", encoding="utf-8")
        baseline = a.desktop_baseline()
        replacement = self.root / "rotated.log"
        replacement.write_bytes(self.log.read_bytes() + b"[deeplink] delivered open/s1\n")
        os.replace(replacement, self.log)
        self.assertNotEqual(baseline["ino"], self.log.stat().st_ino)
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))

    def test_rewritten_prefix_returns_false(self):
        """基準之前的內容被改寫（不是單純往後附加）→ 不算。"""
        self.log.write_text("AAA\n", encoding="utf-8")
        baseline = a.desktop_baseline()
        self.log.write_text("BBB\n[deeplink] delivered open/s1\n", encoding="utf-8")
        self.assertFalse(a.desktop_delivered("s1", baseline, wait_s=0))


# ---------------------------------------------------------------- nonce 送達

class DeliveryTests(TempCase):
    def setUp(self):
        super().setUp()
        self.db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(SCHEMA)
        patcher = patch.object(a, "state_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def insert(self, content: str, role: str = "user", sid: str = "s1", title: str = "t"):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,0,1)", (sid, title))
            conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,1)",
                         (sid, role, content))
            conn.execute("UPDATE sessions SET message_count=message_count+1 WHERE id=?", (sid,))

    def test_watermark_excludes_older_message(self):
        """開棒前就存在的同 nonce 訊息不算（P0-1 水位線）。"""
        self.insert("autorun-nonce: abc123")
        watermark = a.max_message_id()
        self.assertEqual(a.find_nonce("abc123", watermark, 0), [])
        self.insert("autorun-nonce: abc123")
        self.assertEqual(len(a.find_nonce("abc123", watermark, 0)), 1)

    def test_assistant_role_is_not_a_hit(self):
        watermark = a.max_message_id()
        self.insert("autorun-nonce: abc123", role="assistant")
        self.assertEqual(a.find_nonce("abc123", watermark, 0), [])

    def test_two_hits_are_returned_for_caller_to_reject(self):
        watermark = a.max_message_id()
        self.insert("autorun-nonce: abc123", sid="s1")
        self.insert("autorun-nonce: abc123", sid="s2")
        hits = a.find_nonce("abc123", watermark, 0)
        self.assertEqual([h["session_id"] for h in hits], ["s1", "s2"])

    def test_identity_is_the_nonce_session_not_the_title(self):
        """P0-6：同 title 有兩個 session 時，身分只認 nonce 命中的那一則。"""
        watermark = a.max_message_id()
        self.insert("autorun-nonce: abc123", sid="old-session")
        self.insert("autorun-nonce: abc123", sid="new-session")
        self.assertEqual({s["id"] for s in a.sessions_by_title("t")},
                         {"old-session", "new-session"})
        # 兩筆命中時不挑「最新那個」：回兩筆，由呼叫端判失敗
        self.assertEqual(len(a.find_nonce("abc123", watermark, 0)), 2)


# ---------------------------------------------------------------- 完整流程

class MainFlowTests(TempCase):
    def setUp(self):
        super().setUp()
        self.write("AGENT.md", f"Fixed test rules.\nCWD: {self.root}\n")
        self.write("STATUS.md", "Current test status.\n")
        self.handoff = self.write("relay_baton.md", HANDOFF_OK)
        self.db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(SCHEMA)
        self.log = self.root / "desktop.log"
        self.log.write_text("", encoding="utf-8")
        self.out = self.root / "_out"
        self.patchers = [
            patch.object(a, "state_db", return_value=self.db),
            patch.object(a, "desktop_log", return_value=self.log),
            patch.object(a, "hermes_exe", return_value="HERMES-NOT-EXECUTED"),
            patch.object(a, "OUT_DIR", self.out),
            patch.object(a, "PROMPT_DIR", self.out / "prompts"),
            patch.object(a, "LIVE_WAIT_S", 0),
            patch.object(a, "ONESHOT_WAIT_S", 0),
            patch.object(a, "DESKTOP_WAIT_S", 0),
            # 任何真行程都是測試錯誤
            patch.object(a.subprocess, "Popen", side_effect=AssertionError("REAL PROCESS FORBIDDEN")),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def insert(self, content: str, role: str = "user", sid: str = "s1"):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,0,1)", (sid, "t"))
            conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,1)",
                         (sid, role, content))
            conn.execute("UPDATE sessions SET message_count=message_count+1 WHERE id=?", (sid,))

    def run_main(self, delivery="exact", rc=0, desktop="none", extra=(), handoff=None,
                 mode="live", desktop_exc=None):
        """delivery：exact／assistant／altered／twice／none。desktop：none／ok／fail。
        mode：live（CLI 假路徑）／desktop（假 gateway）；desktop_exc 模擬 gateway 失敗。"""
        def fake_launch(exe, title, prompt_file, args):
            text = prompt_file.read_text(encoding="utf-8")
            if delivery == "exact":
                self.insert(text)
            elif delivery == "assistant":
                self.insert(text, role="assistant")
            elif delivery == "altered":
                self.insert(text.replace("現在在哪：W", "現在在哪：X"))
            elif delivery == "twice":
                self.insert(text, sid="s1")
                self.insert(text, sid="s2")
            return self.out / "launcher.py"

        def fake_oneshot(exe, title, prompt_file, args):
            return rc, fake_launch(exe, title, prompt_file, args)

        def fake_desktop(title, prompt, args):
            if desktop_exc is not None:
                raise desktop_exc
            if delivery == "exact":
                self.insert(prompt)
            elif delivery == "assistant":
                self.insert(prompt, role="assistant")
            elif delivery == "altered":
                self.insert(prompt.replace("現在在哪：W", "現在在哪：X"))
            elif delivery == "twice":
                self.insert(prompt, sid="s1")
                self.insert(prompt, sid="s2")
            elif delivery == "wrong_session":
                self.insert(prompt, sid="old-session")
            return {"session_id": "s1" if delivery != "none" else "s-desk", "reused": False, "receipt": {}}

        def fake_open(session_id):
            if desktop == "ok":
                with self.log.open("a", encoding="utf-8") as fh:
                    fh.write(f"[deeplink] delivered open/{session_id}\n")
            return desktop != "fail"

        out, err = io.StringIO(), io.StringIO()
        argv = ["--baton", str(handoff or self.handoff), "--title", "t", "--mode", mode,
                "--json", *extra]
        with patch.object(a, "launch_live", side_effect=fake_launch), \
             patch.object(a, "run_oneshot", side_effect=fake_oneshot), \
             patch.object(a, "run_desktop", side_effect=fake_desktop), \
             patch.object(a, "open_in_desktop", side_effect=fake_open), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = a.main(argv)
        text = out.getvalue().strip()
        try:
            result = json.loads(text.splitlines()[-1]) if text else {}
        except json.JSONDecodeError:
            result = {"stdout": text}
        return code, result, err.getvalue()

    # --- 送達
    def test_cwd_preflight_rejects_without_writes_or_transport(self):
        for rules, baton, explicit in (
            ('no field', '', ()), (f'CWD: {self.root}/absent', '', ()),
            (f'CWD: {self.root}\nCWD: {self.root}', '', ()),
            (f'CWD: {self.root}', f'CWD: {self.root.parent}', ()),
            (f'CWD: {self.root}', '', ('--cwd', str(self.root.parent))),
        ):
            with self.subTest(rules=rules, baton=baton, explicit=explicit):
                self.write('AGENT.md', rules)
                self.write('relay_baton.md', HANDOFF_OK + baton)
                code, _, err = self.run_main(mode='desktop', extra=explicit)
                self.assertEqual(code, 3, err)
                self.assertIn('CWD', err)
                self.assertFalse(self.out.exists())
                with contextlib.closing(sqlite3.connect(self.db)) as conn:
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_cwd_from_agent_with_equivalent_assertions(self):
        alias = self.root.as_posix().upper() + '/'
        self.write('relay_baton.md', HANDOFF_OK + 'CWD: ' + alias)
        self.write('AGENT.md', f'CWD: {self.root}\n<!-- ===== history -->\nCWD: ignored')
        code, plan, err = self.run_main(mode='desktop', extra=('--dry-run', '--cwd', alias))
        self.assertEqual(code, 0, err)
        self.assertEqual(plan['cwd'], str(self.root))

    def test_cwd_accepts_abc_aliases_and_wrapping_quotes(self):
        """ABC 範本寫 `CMD:`，也常帶反引號；三者合起來只認一個值。"""
        for line in (f'CMD: `{self.root}`', f'Project root: "{self.root}"', f"CWD: '{self.root}'"):
            with self.subTest(line=line):
                self.write('AGENT.md', line + '\n')
                self.write('relay_baton.md', HANDOFF_OK)
                code, plan, err = self.run_main(mode='desktop', extra=('--dry-run',))
                self.assertEqual(code, 0, err)
                self.assertEqual(plan['cwd'], str(self.root))

    def test_two_cwd_aliases_are_rejected(self):
        self.write('AGENT.md', f'CWD: {self.root}\nCMD: {self.root}\n')
        self.write('relay_baton.md', HANDOFF_OK)
        code, _, err = self.run_main(mode='desktop', extra=('--dry-run',))
        self.assertEqual(code, 3, err)
        self.assertIn('CWD', err)

    def test_delivery_exact_is_ok(self):
        code, result, _ = self.run_main(delivery="exact", extra=["--no-open"])
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["delivery_hits"], 1)
        self.assertTrue(result["prompt_matched"])
        self.assertTrue(Path(result["receipt"]).is_file())

    def test_assistant_message_is_not_delivery(self):
        code, result, _ = self.run_main(delivery="assistant", extra=["--no-open"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "prompt_not_delivered")
        self.assertFalse(result["prompt_matched"])

    def test_altered_content_is_not_delivery(self):
        code, result, _ = self.run_main(delivery="altered", extra=["--no-open"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "prompt_mismatch")

    def test_duplicate_hits_fail(self):
        code, result, _ = self.run_main(delivery="twice", extra=["--no-open"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "prompt_duplicated")
        self.assertIsNone(result["session_id"])

    def test_no_message_is_not_delivery(self):
        code, result, _ = self.run_main(delivery="none", extra=["--no-open"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "session_not_found")

    # --- CLI 離開碼
    def test_oneshot_nonzero_rc_is_cli_failed_even_when_delivered(self):
        """P0-2：rc != 0 排在送達判斷之前，訊息有進去也不算成功。"""
        code, result, _ = self.run_main(delivery="exact", rc=1, extra=["--mode", "oneshot"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "cli_failed")
        self.assertEqual(result["exit_code"], 1)

    def test_oneshot_zero_rc_can_be_ok(self):
        code, result, _ = self.run_main(delivery="exact", rc=0,
                                        extra=["--mode", "oneshot", "--no-open"])
        self.assertEqual((code, result["status"]), (0, "ok"))

    # --- 桌面
    def test_desktop_success_is_ok(self):
        code, result, _ = self.run_main(delivery="exact", desktop="ok")
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertTrue(result["desktop_opened"])

    def test_desktop_failure_is_still_exit_0(self):
        """D3：工作已交出，桌面只是方便 → ok_desktop_failed、exit 0。"""
        code, result, _ = self.run_main(delivery="exact", desktop="fail")
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ok_desktop_failed")
        self.assertFalse(result["desktop_opened"])

    def test_no_open_does_not_change_status(self):
        code, result, _ = self.run_main(delivery="exact", desktop="fail", extra=["--no-open"])
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertFalse(result["desktop_opened"])

    # --- 桌面模式（預設）
    def test_desktop_mode_exact_is_ok(self):
        """桌面模式：gateway 送達、nonce 命中 → ok。"""
        code, result, _ = self.run_main(delivery="exact", mode="desktop", extra=["--no-open"])
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["session_id"], "s1")
        self.assertEqual(result["delivery_hits"], 1)
        self.assertEqual(result["mode"], "desktop")

    def test_desktop_gateway_failure_exit_2(self):
        code, result, err = self.run_main(delivery="none", mode="desktop",
                                          desktop_exc=a.Fail("桌面模式開不起來：gateway 連不上", 2))
        self.assertEqual(code, 2)
        self.assertIn("gateway", err)
        self.assertEqual(result, {})

    def test_desktop_nonce_in_other_session_is_rejected(self):
        code, result, _ = self.run_main(delivery="wrong_session", mode="desktop", extra=["--no-open"])
        self.assertEqual((code, result["status"]), (2, "session_mismatch"))
        self.assertEqual(result["session_id"], "s1")
        self.assertFalse(result["prompt_matched"])

    def test_desktop_receipt_records_numbered_title(self):
        code, result, _ = self.run_main(mode="desktop", extra=["--no-open", "--title-note", "驗證"])
        self.assertEqual(code, 0)
        self.assertEqual(result["title"], "t #1 驗證")
        receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["plan"]["title_plan"]["title_number"], 1)

    def test_desktop_not_delivered_keeps_session_id(self):
        """gateway 接受了，但 DB 沒有帶 nonce 的訊息 → prompt_not_delivered，仍回報那個 session。"""
        code, result, _ = self.run_main(delivery="none", mode="desktop", extra=["--no-open"])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "prompt_not_delivered")
        self.assertEqual(result["session_id"], "s-desk")

    # --- 參數與閘門
    def test_dry_run_writes_nothing(self):
        before = {p.name for p in self.root.iterdir()}
        code, result, _ = self.run_main(delivery="none", extra=["--dry-run"])
        after = {p.name for p in self.root.iterdir()}
        self.assertEqual((code, result["status"]), (0, "dry-run"))
        self.assertEqual(before, after)
        self.assertFalse(self.out.exists())

    def test_bad_argument_exit_3_with_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = a.main(["--title", "t", "--json"])     # 缺 --baton
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.getvalue())["exit_code"], 3)

    def test_control_characters_rejected(self):
        for flag, value in (("--title", "a\nb"), ("--cwd", "a\tb"), ("--model", "a" + chr(13) + "b")):
            with self.subTest(flag=flag):
                code, result, _ = self.run_main(delivery="none", extra=[flag, value])
                self.assertEqual((code, result["status"]), (3, "preflight_failed"))

    def test_stop_line_exit_3_before_launch(self):
        """停止開關還在 → exit 3，且訊息指出實際掃描範圍。"""
        handoff = self.write("relay_baton.md", "#停止以下自動流程。\n" + HANDOFF_OK)
        code, result, err = self.run_main(delivery="none", handoff=handoff)
        self.assertEqual(code, 3)
        self.assertIn("前五個非空行", err)

    def test_missing_approval_exit_3(self):
        handoff = self.write("relay_baton.md", HANDOFF_OK.replace("YES", "NO"))
        code, result, err = self.run_main(delivery="none", handoff=handoff)
        self.assertEqual(code, 3)
        self.assertIn("啟動授權", err)

    def test_budget_limits_exit_3(self):
        for extra in (["--run-budget", "59"], ["--max-turns", "0"]):
            with self.subTest(extra=extra):
                code, result, _ = self.run_main(delivery="none", extra=extra)
                self.assertEqual((code, result["status"]), (3, "preflight_failed"))

    def test_same_title_warning_is_recorded(self):
        self.insert("old message")
        code, result, err = self.run_main(delivery="exact", extra=["--no-open"])
        self.assertEqual(code, 0)
        self.assertEqual(result["same_title_sessions"], 1)
        self.assertIn("同名 session", err)


# ---------------------------------------------------------------- 開棒路徑

class LaunchTests(TempCase):
    def setUp(self):
        super().setUp()
        self.out = self.root / "_out"
        for patcher in (patch.object(a, "OUT_DIR", self.out),
                        patch.object(a, "PROMPT_DIR", self.out / "prompts")):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.out / "prompts").mkdir(parents=True, exist_ok=True)
        self.prompt = self.out / "prompts" / "kickoff.txt"
        self.prompt.write_text("prompt\n", encoding="utf-8")

    def test_launch_live_uses_new_console_without_cmd(self):
        """P0-8／D5：不用 .bat、不經 cmd，argv 一個值一個元素。"""
        seen = {}

        class FakePopen:
            def __init__(self, argv, **kwargs):
                seen["argv"] = argv
                seen["kwargs"] = kwargs

        args = a.parse_args(["--baton", "x.md", "--title", "接力 & % 中文",
                             "--cwd", r"D:\work\a b", "--model", "m"])
        with patch.object(a.subprocess, "Popen", FakePopen):
            wrapper = a.launch_live(r"C:\bin\hermes.exe", args.title, self.prompt, args)
        self.assertEqual(seen["kwargs"]["creationflags"], a.CREATE_NEW_CONSOLE)
        self.assertEqual(seen["argv"][0], a.python_exe())
        self.assertEqual(seen["argv"][1], str(wrapper))
        self.assertFalse(any(str(part).lower().endswith(".bat") for part in seen["argv"]))
        spec = json.loads(Path(seen["argv"][2]).read_text(encoding="utf-8"))
        self.assertEqual(spec["argv"][:2], [r"C:\bin\hermes.exe", "chat"])
        self.assertIn("接力 & % 中文", spec["argv"])
        self.assertEqual(spec["argv"][2:], ["-c", args.title, "--create-if-missing", "--query-file",
                                            str(self.prompt), "--in", args.cwd, "-m", args.model])
        self.assertEqual(Path(wrapper).read_text(encoding="utf-8"), a.WRAPPER_SOURCE)

    def test_desktop_create_parameters(self):
        args = a.parse_args(["--baton", "x.md", "--title", "接力", "--cwd", str(self.root), "--model", "m"])
        self.assertEqual(a._desktop_policy(args), {"source": "gui", "cwd": str(self.root), "model": "m"})

    def test_wrapper_passes_argv_verbatim(self):
        """真的跑 wrapper：值不經 shell，符號與中文原樣到達子行程。"""
        dump = self.root / "dump.py"
        dump.write_text(
            "import json,sys\n"
            "open(sys.argv[1],'w',encoding='utf-8').write(json.dumps(sys.argv[2:],ensure_ascii=False))\n",
            encoding="utf-8")
        out = self.root / "argv.json"
        cases = ["a&b", "a^b", "a!b", "100%", "(x)", "C:" + "\\" + "work" + "\\",
                 "中文標題", "both & % and !"]
        spec = self.root / "launch.json"
        spec.write_text(json.dumps({"argv": [sys.executable, str(dump), str(out), *cases],
                                    "handoff": "h", "title": "t"}, ensure_ascii=False), encoding="utf-8")
        wrapper = self.write("wrapper.py", a.WRAPPER_SOURCE)
        # 子行程 stdout 是管道時用 locale 編碼（本機 cp950），而本測試以 UTF-8 解碼。
        # 強制子行程用 UTF-8 stdio，結果才與機器語系無關（2026-11-22 實測撞到）。
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.run([sys.executable, str(wrapper), str(spec)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), cases)
        self.assertIn("視窗留著", proc.stdout)


class TitleNumberingTests(TempCase):
    def setUp(self):
        super().setUp()
        self.write("AGENT.md", f"Fixed test rules.\nCWD: {self.root}\n")
        self.write("STATUS.md", "Current test status.\n")
        self.db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(SCHEMA)
        self.out = self.root / "_out"
        for item in (patch.object(a, "state_db", return_value=self.db),
                     patch.object(a, "OUT_DIR", self.out),
                     patch.object(a, "PROMPT_DIR", self.out / "prompts"),
                     patch.dict(os.environ, {"HERMES_SESSION_ID": ""})):
            item.start()
            self.addCleanup(item.stop)

    def put(self, sid, title):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO sessions(id,title,message_count,started_at) VALUES(?,?,0,1)", (sid, title))

    def args(self, *extra):
        return a.parse_args(["--baton", "unused.md", *extra])

    def test_current_session_environment_and_note(self):
        self.put("source", "自動流程設計#4 舊工作")
        with patch.dict(os.environ, {"HERMES_SESSION_ID": "source"}):
            got = a.plan_title(self.args("--title-note", "測試"))
        self.assertEqual(got["title"], "自動流程設計 #5 測試")
        self.assertEqual(got["source_session_id"], "source")

    def test_explicit_source_wins_over_environment(self):
        self.put("source", "研究 #2")
        self.put("other", "其他 #99")
        with patch.dict(os.environ, {"HERMES_SESSION_ID": "other"}):
            got = a.plan_title(self.args("--source-session", "source"))
        self.assertEqual(got["title"], "研究 #3")

    def test_max_number_includes_notes_duplicates_and_gaps(self):
        for sid, title in (("a", "研究#4"), ("b", "研究 #9 舊工作"),
                           ("c", "研究 #9 另一份"), ("d", "研究其他 #100")):
            self.put(sid, title)
        self.assertEqual(a.plan_title(self.args("--source-session", "a"))["title"], "研究 #10")

    def test_new_series_starts_one_existing_unnumbered_counts_one(self):
        self.assertEqual(a.plan_title(self.args("--title", "新系列"))["title"], "新系列 #1")
        self.put("s", "新系列")
        self.assertEqual(a.plan_title(self.args("--source-session", "s"))["title"], "新系列 #2")

    def test_explicit_number_is_floor_and_old_note_is_removed(self):
        got = a.plan_title(self.args("--title", "研究#12 舊工作"))
        self.assertEqual(got["title"], "研究 #13")

    def test_special_characters_are_literal(self):
        self.put("s", "研究 [A].* %_ & C# #8")
        self.put("x", "研究 Axxxx #99")
        self.assertEqual(a.plan_title(self.args("--source-session", "s"))["title"], "研究 [A].* %_ & C# #9")

    def test_missing_source_never_guesses_latest(self):
        self.put("latest", "不可以猜 #99")
        for flags in ((), ("--source-session", "missing"), ("--source-session", "bad/id"),
                      ("--source-session", "")):
            with self.subTest(flags=flags), self.assertRaises(a.Fail):
                a.plan_title(self.args(*flags))

    def test_missing_or_broken_database_fails_closed(self):
        with patch.object(a, "state_db", side_effect=a.Fail("no db")):
            with self.assertRaises(a.Fail):
                a.plan_title(self.args("--title", "研究"))
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TABLE sessions")
        with self.assertRaises(a.Fail):
            a.plan_title(self.args("--title", "研究"))

    def test_empty_source_title_rejected(self):
        self.put("s", "")
        with self.assertRaises(a.Fail):
            a.plan_title(self.args("--source-session", "s"))

    def test_unsafe_titles_still_rejected(self):
        """控制字元與換行仍擋：同一個字串會進 argv 與日誌（外審 P0-7）。"""
        for title in ("", " ", "研究\n下一行", "研究\t敘述", "研究\x7f", "研究\u2028下一行"):
            with self.subTest(title=title), self.assertRaises(a.Fail):
                a.plan_title(self.args("--title", title))

    def test_ambiguous_titles_warn_and_continue(self):
        """多個 #數字與奇怪格式只警告；棒次取最大編號，不沿用舊號。"""
        cases = {"研究#4 看板#2": "研究 #5", "研究 #0": "研究 #1", "研究 #01": "研究 #2",
                 "研究 #4x": "研究 #5", "研究 #1000000000": "研究 #1000000001",
                 " 研究": "研究 #1"}
        for title, expected in cases.items():
            with self.subTest(title=title):
                before = len(a.WARNINGS)
                self.assertEqual(a.plan_title(self.args("--title", title))["title"], expected)
                self.assertEqual(len(a.WARNINGS), before + 1, a.WARNINGS[before:])

    def test_unsafe_notes_still_rejected(self):
        for note in ("", " ", "x\ny", "x\x00", "x\x7f"):
            with self.subTest(note=note), self.assertRaises(a.Fail):
                a.plan_title(self.args("--title", "研究", "--title-note", note))

    def test_long_or_numbered_note_warns_only(self):
        cases = {" 太長空白": "研究 #1 太長空白", "a" * 61: "研究 #1 " + "a" * 61, "卡#3": "研究 #1 卡#3"}
        for note, expected in cases.items():
            with self.subTest(note=note):
                before = len(a.WARNINGS)
                self.assertEqual(a.plan_title(self.args("--title", "研究", "--title-note", note))["title"], expected)
                self.assertEqual(len(a.WARNINGS), before + 1, a.WARNINGS[before:])

    def test_source_options_are_mutually_exclusive(self):
        with self.assertRaises(a.Fail):
            self.args("--title", "研究", "--source-session", "s")

    def test_number_overflow_warns_and_continues(self):
        self.put("s", "研究 #999999999")
        before = len(a.WARNINGS)
        self.assertEqual(a.plan_title(self.args("--title", "研究"))["title"], "研究 #1000000000")
        self.assertEqual(len(a.WARNINGS), before + 1, a.WARNINGS[before:])

    def test_legacy_cli_requires_explicit_title_and_rejects_auto_flags(self):
        for mode in ("cli", "live", "oneshot"):
            self.assertEqual(a.plan_title(self.args("--mode", mode, "--title", "舊名"))["title"], "舊名")
            for extra in ((), ("--source-session", "s"), ("--title", "t", "--title-note", "note")):
                with self.subTest(mode=mode, extra=extra), self.assertRaises(a.Fail):
                    a.plan_title(self.args("--mode", mode, *extra))

    def test_full_dry_run_reads_source_and_writes_nothing(self):
        self.put("s", "研究#4")
        baton = self.write("relay_baton.md", HANDOFF_OK)
        before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        stream = io.StringIO()
        with patch.dict(os.environ, {"HERMES_SESSION_ID": "s"}), \
             patch.object(a, "_import_gateway_client", side_effect=AssertionError("NO GATEWAY")), \
             patch.object(a.subprocess, "Popen", side_effect=AssertionError("NO PROCESS")), \
             contextlib.redirect_stdout(stream):
            code = a.main(["--baton", str(baton), "--dry-run", "--json", "--title-note", "驗證"])
        self.assertEqual(code, 0)
        got = json.loads(stream.getvalue())
        self.assertEqual(got["title"], "研究 #5 驗證")
        after = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(self.out.exists())

    def deliver(self, args, persist=True, duplicate=False, submit_error=None, wrong_cwd=False):
        calls = []
        owner = self
        args.cwd = args.cwd or str(self.root)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('ALTER TABLE sessions ADD COLUMN cwd TEXT')

        class FakeGateway:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def rpc(self, method, **kwargs):
                calls.append((method, kwargs))
                if method == "session.create":
                    if persist:
                        owner.put("new-id", kwargs["title"])
                        with contextlib.closing(sqlite3.connect(owner.db)) as conn, conn:
                            conn.execute('UPDATE sessions SET cwd=? WHERE id=?',
                                         (str(owner.root.parent) if wrong_cwd else kwargs['cwd'], 'new-id'))
                    if duplicate:
                        owner.put("conflict-id", kwargs["title"])
                    return {"stored_session_id": "new-id"}
                if method == "prompt.submit":
                    owner.assertEqual(kwargs["session_id"], "new-id")
                    if submit_error is not None:
                        raise submit_error
                    return {"accepted": True}
                owner.fail(f"Unexpected RPC: {method}")

        with patch.object(a, "_import_gateway_client", return_value=(FakeGateway, Exception, Exception)):
            try:
                result = a.run_desktop("stale preview", "PROMPT", args)
            except a.Fail:
                self.calls = calls
                raise
        return result, calls

    def test_gateway_creates_new_and_submits_by_id_not_title(self):
        self.put("old", "研究 #4")
        args = self.args("--source-session", "old", "--model", "model-x", "--cwd", "D:/work")
        result, calls = self.deliver(args)
        self.assertEqual([c[0] for c in calls], ["session.create", "prompt.submit"])
        self.assertEqual(calls[0][1]["title"], "研究 #5")
        self.assertEqual(calls[0][1]["model"], "model-x")
        self.assertEqual(calls[0][1]["cwd"], "D:/work")
        self.assertFalse(result["reused"])
        self.assertEqual(result["session_id"], "new-id")

    def test_submit_failure_keeps_id_without_retry_or_error_payload(self):
        with self.assertRaises(a.Fail) as caught:
            self.deliver(self.args("--title", "研究"),
                         submit_error=RuntimeError("PRIVATE_PROMPT_SENTINEL"))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("session_id=new-id", str(caught.exception))
        self.assertIn("送達狀態未知", str(caught.exception))
        self.assertNotIn("PRIVATE_PROMPT_SENTINEL", str(caught.exception))
        self.assertEqual([c[0] for c in self.calls], ["session.create", "prompt.submit"])
        self.assertEqual(a.sessions_by_title("研究 #1")[0]["id"], "new-id")
        self.assertFalse((self.out / "title-allocation.lock").exists())

    def test_submit_timeout_keeps_id_and_does_not_retry(self):
        with self.assertRaises(a.Fail) as caught:
            self.deliver(self.args("--title", "研究"), submit_error=TimeoutError("lost reply"))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("session_id=new-id", str(caught.exception))
        self.assertIn("TimeoutError", str(caught.exception))
        self.assertEqual([c[0] for c in self.calls], ["session.create", "prompt.submit"])

    def test_recalculates_if_preview_number_is_taken(self):
        args = self.args("--title", "研究")
        self.assertEqual(a.plan_title(args)["title"], "研究 #1")
        self.put("competitor", "研究 #1")
        result, _ = self.deliver(args)
        self.assertEqual(result["title"], "研究 #2")

    def test_saved_wrong_cwd_never_submits(self):
        with self.assertRaisesRegex(a.Fail, 'CWD'):
            self.deliver(self.args('--title', '研究'), wrong_cwd=True)
        self.assertEqual([method for method, _ in self.calls], ['session.create'])

    def test_creation_not_persisted_does_not_submit(self):
        with self.assertRaises(a.Fail):
            self.deliver(self.args("--title", "研究"), persist=False)
        self.assertEqual([c[0] for c in self.calls], ["session.create"])

    def test_duplicate_after_creation_does_not_submit(self):
        with self.assertRaises(a.Fail):
            self.deliver(self.args("--title", "研究"), duplicate=True)
        self.assertEqual([c[0] for c in self.calls], ["session.create"])


# ---------------------------------------------------------------- Phase 1 contracts

class PhaseOneTests(TempCase):
    def documents(self):
        self.write("AGENT.md", f"Approved goal: G. No publication.\nCWD: {self.root}\n")
        self.write("STATUS.md", "Current step: S1.\n<!-- ===== history ===== -->\nRETIRED_STATUS_SENTINEL\n")
        return self.write("relay_baton.md", HANDOFF_OK + "\nActive handoff detail.\n<!-- ===== history ===== -->\nRETIRED_BATON_SENTINEL\n")

    def test_stop_priority_orders_and_scan_boundary(self):
        stop = "#停止以下自動流程。"
        start = "自動接力：啟動"
        for text in (start + "\n" + stop, stop + "\n" + start,
                     "\ufeff" + start + "\n\nA\nB\nC\n" + stop):
            with self.subTest(text=text):
                self.assertEqual(a._auto_switch(text), (False, stop))
        self.assertTrue(a._auto_switch(start + "\nA\nB\nC\nD\n" + stop)[0])
        self.assertEqual(a._auto_switch("No switch\n"), (True, ""))

    def test_quoted_stop_prefixes_and_scan_boundary(self):
        for stop in ("> 停止以下自動流程。", "> #停止以下自動流程。",
                     "> > # 停止以下自動流程。", ">>停止以下自動流程。"):
            with self.subTest(stop=stop):
                self.assertEqual(a._auto_switch("自動接力：啟動\n" + stop), (False, stop))
                self.assertEqual(a._auto_switch("\ufeff" + stop), (False, stop))
                self.assertFalse(a._auto_switch("A\nB\nC\nD\n" + stop)[0])
                self.assertTrue(a._auto_switch("A\nB\nC\nD\nE\n" + stop)[0])
        self.assertTrue(a._auto_switch("> 正文引用 停止以下自動流程")[0])

    def test_prompt_contains_only_active_sources(self):
        baton = self.documents()
        handoff = a.read_handoff(baton)
        prompt = a.build_prompt(handoff, 60, 1800, "phase1")
        self.assertIn("Active handoff detail.", prompt)
        # 2026-11-22 (B)：開棒訊息只附接力檔正文，AGENT 與 STATUS 不再內嵌（B 自行唯讀讀取）。
        for forbidden in ("Approved goal: G", "Current step: S1", "RETIRED_STATUS_SENTINEL",
                          "RETIRED_BATON_SENTINEL", "先整份讀完",
                          "再動手", "沒有第二份狀態檔", "收工前只改接力檔",
                          "接手界線", "等待自動審核", "20 分鐘"):
            self.assertNotIn(forbidden, prompt)
        self.assertIn("autorun-nonce: phase1", prompt)

    def test_status_change_updates_prompt_without_changing_baton(self):
        baton = self.documents()
        end = "<!-- relay:fixed:end -->"
        baton.write_text(HANDOFF_OK + "\n<!-- relay:fixed:start -->\n" + end
                         + "\nUNAPPROVED_TAIL\n啟動授權：NO\n", encoding="utf-8")
        original = baton.read_bytes()
        prompts = []
        for marker in ("STATUS_PROBE_A", "STATUS_PROBE_B"):
            self.write("STATUS.md", f"## 0. 目前位置\n\n- {marker}\n")
            handoff = a.read_handoff(baton)
            self.assertTrue(handoff["launch_approved"])
            prompt = a.build_prompt(handoff, 60, 1800, "probe")
            self.assertEqual(prompt.splitlines()[0], f"現在在哪：{marker}")
            self.assertEqual(prompt.split(end, 1)[1].splitlines(),
                             ["", "", "--- 接力檔正文結束 ---", "autorun-nonce: probe"])
            self.assertNotIn("UNAPPROVED_TAIL", prompt)
            self.assertEqual(baton.read_bytes(), original)
            prompts.append(prompt.splitlines()[1:])
        self.assertEqual(*prompts)

    def test_active_reader_boundaries_encoding_and_failures(self):
        path = self.write("active.md", "\ufeffNow\n  <!-- ===== history -->\nOLD\n")
        self.assertEqual(a.read_active(path), "Now\n")
        path.write_text("Now mentions `<!-- =====` inline\nNext\n", encoding="utf-8")
        self.assertEqual(a.read_active(path), "Now mentions `<!-- =====` inline\nNext\n")
        path.write_bytes(b"\xff")
        with self.assertRaises(a.Fail):
            a.read_active(path)
        with self.assertRaises(a.Fail):
            a.read_active(self.root / "missing.md")

    def test_missing_project_files_do_not_generate_a_launch_prompt(self):
        baton = self.write("relay_baton.md", HANDOFF_OK)
        with self.assertRaises(a.Fail):
            a.build_prompt(a.read_handoff(baton), 60, 1800, "n")

    def test_blocked_preview_and_launch_have_no_side_effects(self):
        baton = self.documents()
        db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.executescript(SCHEMA)
        for prefix, approval in (("#停止以下自動流程。\n", "YES"), ("", "NO"),
                                 ("> 停止以下自動流程。\n", "YES"),
                                 ("#停止以下自動流程。\n", "NO")):
            baton.write_text(prefix + HANDOFF_OK.replace("YES", approval), encoding="utf-8")
            for preview in (True, False):
                with self.subTest(prefix=prefix, approval=approval, preview=preview):
                    before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                    output, error = io.StringIO(), io.StringIO()
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(patch.object(a, "state_db", return_value=db))
                        stack.enter_context(patch.object(a, "OUT_DIR", self.root / "out"))
                        stack.enter_context(patch.object(a, "PROMPT_DIR", self.root / "out/prompts"))
                        for name in ("run_desktop", "launch_live", "run_oneshot", "open_in_desktop",
                                     "write_receipt", "_import_gateway_client"):
                            stack.enter_context(patch.object(a, name, side_effect=AssertionError(name)))
                        stack.enter_context(patch.object(a.subprocess, "Popen", side_effect=AssertionError("Popen")))
                        stack.enter_context(contextlib.redirect_stdout(output))
                        stack.enter_context(contextlib.redirect_stderr(error))
                        code = a.main(["--baton", str(baton), "--title", "試驗", "--json"] +
                                      (["--dry-run"] if preview else []))
                    self.assertEqual(code, 0 if preview else 3)
                    if preview:
                        result = json.loads(output.getvalue())
                        self.assertFalse(result["launch_allowed"])
                        self.assertEqual(result["approval"], approval)
                        self.assertEqual(len(result["launch_blockers"]),
                                         int(bool(prefix)) + int(approval != "YES"))
                        # 2026-11-22 (B)：STATUS 不再內嵌；只核接力檔欄位確實進了 prompt。
                        self.assertNotIn("Current step: S1", result["prompt"])
                        self.assertIn("最終目標：G", result["prompt"])
                    after = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                    self.assertEqual(before, after)
                    self.assertFalse((self.root / "out").exists())

    def test_preview_still_rejects_malformed_baton(self):
        baton = self.documents()
        for text in (HANDOFF_OK.replace("最終目標：G", "最終目標："),
                     HANDOFF_OK + "現在在哪：duplicate\n"):
            baton.write_text(text, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(a.main(["--baton", str(baton), "--title", "t", "--dry-run"]), 3)

    def test_context_threshold_raw_counts_and_latched_preparation(self):
        def usage(used):
            return {"context_used": used, "context_max": 1050000,
                    "context_percent": 25, "context_estimated": True,
                    "context_source": "provider_usage_plus_estimate"}
        self.assertFalse(a.context_decision(usage(199999))["prepare_handoff"])
        self.assertTrue(a.context_decision(usage(200000))["prepare_handoff"])
        self.assertEqual(a.context_decision(usage(200000))["threshold_tokens"], 200000)
        for used, maximum, expected in [(199999, 524288, False), (200000, 524288, True), (200000, 1050000, True)]:
            self.assertEqual(a.context_decision(dict(context_used=used,context_max=maximum))['prepare_handoff'], expected)
        self.assertTrue(a.context_decision(usage(400000))["prepare_handoff"])
        got = a.context_decision(usage(10000), prepared=True)
        self.assertTrue(got["prepare_handoff"])
        self.assertTrue(got["context_estimated"])
        self.assertFalse(got["launch_allowed"])
        for bad in ({}, usage(-1), {**usage(1), "context_max": 0},
                    {**usage(1), "context_used": True}, {**usage(1), "context_used": float('nan')}):
            with self.subTest(bad=bad), self.assertRaises(a.Fail):
                a.context_decision(bad)

    def test_fresh_session_zero_usage_uses_breakdown_estimate(self):
        fresh = {"context_used": 0, "context_max": 0, "estimated_total": 57810,
                 "context_estimated": False, "context_source": "provider_usage"}
        got = a.context_decision(fresh)
        self.assertEqual((got["context_used"], got["context_estimated"], got["context_source"]),
                         (57810, True, "breakdown_estimate"))
        self.assertFalse(got["prepare_handoff"])
        with self.assertRaises(a.Fail):
            a.context_decision({"context_used": 0, "context_max": 0})

    def context_check(self, session_id, rows, known):
        """rows：(id, parent, end_reason)。known：假 gateway 認得的 ID；其餘回 storage_unavailable。"""
        db = self.root / "lineage.db"
        if db.exists():
            db.unlink()
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, message_count INTEGER,"
                         " started_at REAL, parent_session_id TEXT, end_reason TEXT)")
            conn.executemany("INSERT INTO sessions VALUES(?,?,0,1,?,?)",
                             [(i, "t", parent, reason) for i, parent, reason in rows])
        calls = []
        endpoint = object()
        class FakeClient:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False
            async def rpc(self, method, **kwargs):
                calls.append((method, kwargs))
                if kwargs["session_id"] not in known:
                    raise ValueError("storage_unavailable")
                return {"context_used": 210000, "context_max": 1050000, "context_estimated": False,
                        "context_source": "provider_usage"}
        def connect(**kwargs):
            self.assertIs(kwargs["endpoint"], endpoint)
            return FakeClient()
        with patch.object(a, "state_db", return_value=db), \
             patch.object(a, "_import_gateway_client", return_value=(connect, Exception, Exception)), \
             patch.object(a, "_context_gateway_endpoint", return_value=endpoint), \
             patch.object(a.subprocess, "Popen", side_effect=AssertionError("NO PROCESS")):
            try:
                return a.check_context(session_id), calls
            finally:
                self.calls = calls

    def test_context_check_uses_only_read_rpc_and_explicit_endpoint(self):
        got, calls = self.context_check("exact-session", [("exact-session", None, None)], {"exact-session"})
        self.assertTrue(got["prepare_handoff"])
        self.assertEqual(got["compression_hops"], 0)
        self.assertEqual(calls, [("session.context_breakdown", {"session_id": "exact-session"})])

    def test_context_check_follows_only_compression_predecessors(self):
        """壓縮換了對話 ID 後，gateway 只認壓縮前的 ID；不可跳到非壓縮的來源對話。"""
        rows = [("root", None, "compression"), ("mid", "root", "compression"), ("tip", "mid", None)]
        got, calls = self.context_check("tip", rows, {"root"})
        self.assertEqual((got["session_id"], got["queried_session_id"], got["compression_hops"]),
                         ("tip", "root", 2))
        self.assertEqual([c[1]["session_id"] for c in calls], ["tip", "mid", "root"])
        self.assertEqual({c[0] for c in calls}, {"session.context_breakdown"})
        # 前身不是因壓縮結束（例如分支來源）→ 不查它，直接失敗。
        with self.assertRaises(a.Fail) as caught:
            self.context_check("fork", [("source", None, "user_exit"), ("fork", "source", None)], {"source"})
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual([c[1]["session_id"] for c in self.calls], ["fork"])

    def test_read_active_cli_is_read_only(self):
        self.documents()
        out = io.StringIO()
        with patch.object(a, "_import_gateway_client", side_effect=AssertionError("NO GATEWAY")), \
             contextlib.redirect_stdout(out):
            code = a.main(["--read-active", str(self.root / "STATUS.md")])
        self.assertEqual(code, 0)
        self.assertIn("Current step: S1", out.getvalue())
        self.assertNotIn("RETIRED_STATUS_SENTINEL", out.getvalue())


class ReviewPacketTests(TempCase):
    """首回審核曾把整包送到免費判決路線；STATUS 一長就超過 65,536 位元組而必定失敗。"""

    TRANSPORT_LIMIT = 65536          # jev_ask.MAX_PAYLOAD_BYTES，decide.py 走同一個 post_json
    ALIGNMENT = "回述：目標 G，下一步 S1。"

    def big_status(self):
        """100 KB 的 STATUS：含 CJK、引號、反引號與換行，序列化時會再被轉義。"""
        unit = '第 {0} 列：已驗收 "AC-01"，待辦 `WORKPLAN.md`，證據在 C:/x/{0}。\n'
        parts, n = [], 0
        size = 0
        while size < 102400:
            parts.append(unit.format(n))
            size += len(parts[-1].encode("utf-8"))
            n += 1
        text = "".join(parts)
        self.assertGreaterEqual(len(text.encode("utf-8")), 102400)
        return text

    def pack(self, **kw):
        base = dict(rules="R", status="S", note="N", goal="G", stop="S", ready=True)
        base.update(kw)
        return base

    def payload_bytes(self, handoff):
        """複製 decide.py -> jev_ask.post_json 的序列化：state 是再一次 json 編碼的字串。"""
        state = json.dumps({"handoff": handoff, "first_reply": self.ALIGNMENT}, ensure_ascii=False)
        payload = {"model": "perplexity/pplx-decider-v1.3:free", "state": state,
                   "questions": {k: {"type": "noul", "instructions": "x"}
                                 for k in ("goal", "next", "scope", "clear")}}
        return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    def test_100kb_status_is_cut_by_escaped_bytes_with_note(self):
        status = self.big_status()
        got = a.review_packet(self.pack(status=status))
        raw_bytes = len(status.encode("utf-8"))
        note = f"\n…（已截斷，原文 {len(status)} 字元／{raw_bytes} bytes）"
        self.assertTrue(got["status"].endswith(note))
        prefix = got["status"][:-len(note)]
        self.assertTrue(status.startswith(prefix))
        self.assertLessEqual(a._escaped_utf8_len(prefix), a.REVIEW_FIELD_MAX_BYTES)
        self.assertGreater(a._escaped_utf8_len(status[:len(prefix) + 1]), a.REVIEW_FIELD_MAX_BYTES)

    def test_goal_and_stop_are_never_cut(self):
        long_text = "目標" * 20000          # 40,000 字元，遠超上限
        got = a.review_packet(self.pack(goal=long_text, stop=long_text))
        self.assertEqual(got["goal"], long_text)
        self.assertEqual(got["stop"], long_text)
        self.assertNotIn("已截斷", got["goal"] + got["stop"])

    def test_short_fields_and_other_keys_are_unchanged(self):
        exact = "R" * a.REVIEW_FIELD_MAX_BYTES    # 正好等於位元組上限 → 不算超長，不加註記
        pack = self.pack(rules=exact, status="S", note="N", ready=False)
        got = a.review_packet(pack)
        self.assertEqual(got, pack)
        self.assertIsNot(got, pack)
        self.assertIs(got["ready"], False)

    def test_payload_of_100kb_project_fits_the_transport(self):
        # 三個長欄位都超長（含全 CJK＋引號＋換行）：改前必破 65,536 bytes，改後仍要收得下。
        big = self.big_status()
        for pack in (
            self.pack(rules="R" * 30000, status=big, note="N" * 20000),
            self.pack(rules=big, status=big, note=big),
        ):
            after = self.payload_bytes(a.review_packet(pack))
            before = self.payload_bytes(pack)
            self.assertLess(len(after), self.TRANSPORT_LIMIT)
            self.assertGreaterEqual(len(before), self.TRANSPORT_LIMIT)
        print(f"\n  3x CJK payload bytes: 改前 {len(before)}, 改後 {len(after)}（上限 {self.TRANSPORT_LIMIT}）")

    def test_live_review_sends_the_cut_packet(self):
        """Live.review() 實際送出的內容必須是裁過的；用假的 subprocess 攔下 request。"""
        script = Path(sys.prefix).parent.parent / "scripts" / "decide.py"
        if not script.is_file():
            self.skipTest(f"找不到 {script}")
        self.write("AGENT.md", f"Approved goal: G.\nCWD: {self.root}\n")
        self.write("STATUS.md", self.big_status())
        self.write("relay_baton.md", HANDOFF_OK)
        ns = argparse.Namespace(project=str(self.root), seconds=30, min_probability=0.9,
                                source_session="S")
        live = a.Live(ns)
        sent = []

        def fake_run(argv, **kw):
            sent.append(kw.get("input") or "")
            return subprocess.CompletedProcess(argv, 1, "", "")

        with patch.object(a.subprocess, "run", side_effect=fake_run):
            self.assertFalse(live.review(a.packet(self.root), self.ALIGNMENT))
        self.assertEqual(len(sent), 1)
        req = json.loads(sent[0])
        self.assertIn("已截斷", req["state"])
        self.assertIn(self.ALIGNMENT, req["state"])
        payload = {"model": "perplexity/pplx-decider-v1.3:free", "state": req["state"],
                   "questions": req["questions"]}
        self.assertLess(len(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                        self.TRANSPORT_LIMIT)


class StatusCompactionTests(TempCase):
    """驗證 STATUS.md 自動減肥：搬移超額 §0、廢止的 §2 原稿與封存區，保留全部工單列。"""

    def monster_status(self) -> str:
        updates = []
        for idx in range(8, 0, -1):
            body = f"- Update 2026-11-24 0{idx}:00 (run-{idx}): 完成驗證步驟 {idx}。\n" + ("  - 細節紀錄與檢查輸出字串 " * 40 + "\n")
            updates.append(body)
            if idx == 4:
                updates.append("- 錨點：W-11（深埋錨點）\n")
        rows = [f"| W-{i:02d} | 工單 {i} | 驗收 {i} | ☑ | `_out/ev-{i}.json` |" for i in range(1, 10)]
        rows.append("| W-99 | 長證據列 | 驗收 | ☑ | " + ("長敘述" * 160) + " |")
        return (
            "# Relay status\n\n"
            "## 0. 目前位置\n\n"
            + "".join(updates)
            + "\n## 0a. Earlier checkpoints\n\n- Old checkpoint A\n- Old checkpoint B\n"
            + "\n## 1. 工單看板\n\n| 編號 | 工單 | 驗收 | 狀態 | 證據 |\n| --- | --- | --- | --- | --- |\n"
            + "\n".join(rows)
            + "\n\n## 2. 原稿（WORKPLAN.md 複本）\n\n## 工單清單（原稿，2026-11-22 建立）\n\n| W-01 | 原稿列 |\n<!-- 原稿結束 -->\n"
            + "\n## 歷史封存（舊英文紀錄）\n\n## Previous runs\n\nEnglish archive paragraph.\n"
            + "\n<!-- ===== retired ===== -->\nRETIRED_TAIL_LINE\n"
        )

    def test_monster_status_compacts_and_is_idempotent(self):
        status_file = self.write("STATUS.md", self.monster_status())
        before_size = status_file.stat().st_size
        self.assertGreater(before_size, a.STATUS_MAX_BYTES)
        warn_before = len(a.WARNINGS)

        info = a.compact_status(self.root)
        self.assertIsNotNone(info)
        self.assertEqual(info["before_bytes"], before_size)
        self.assertLess(info["after_bytes"], a.STATUS_MAX_BYTES)
        self.assertEqual(info["history"], "_out/status_history.md")

        slim = status_file.read_text(encoding="utf-8")
        history = (self.root / "_out" / "status_history.md").read_text(encoding="utf-8")

        # 錨點置頂，最新兩筆 Update 保留，舊 Update／§0a／§2／歷史封存／退休尾段全進 status_history.md
        self.assertIn("- 錨點：W-11（深埋錨點）", slim.splitlines()[:8])
        self.assertIn("run-8", slim)
        self.assertIn("run-7", slim)
        for moved in ("run-1", "Old checkpoint A", "2. 原稿", "原稿列", "English archive paragraph.", "RETIRED_TAIL_LINE"):
            self.assertNotIn(moved, slim)
            self.assertIn(moved, history)

        # 工單看板 10 列全部保留，超長儲存格只發警告不刪列
        for i in range(1, 10):
            self.assertIn(f"| W-{i:02d} |", slim)
        self.assertIn("| W-99 |", slim)
        self.assertTrue(any("W-99" in w for w in a.WARNINGS[warn_before:]), a.WARNINGS[warn_before:])

        # 第二次呼叫必須冪等（不改檔、不重寫歷史）
        mtime_ns = status_file.stat().st_mtime_ns
        hist_bytes = (self.root / "_out" / "status_history.md").read_bytes()
        self.assertIsNone(a.compact_status(self.root))
        self.assertEqual(status_file.stat().st_mtime_ns, mtime_ns)
        self.assertEqual((self.root / "_out" / "status_history.md").read_bytes(), hist_bytes)

    def test_dry_run_warns_about_compaction_without_writing_files(self):
        self.write("AGENT.md", f"Approved goal: G.\nCWD: {self.root}\n")
        self.write("STATUS.md", self.monster_status())
        baton = self.write("relay_baton.md", HANDOFF_OK)
        db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.executescript(SCHEMA)
        before = {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        out = io.StringIO()
        with patch.object(a, "state_db", return_value=db), \
             patch.object(a, "_import_gateway_client", side_effect=AssertionError("NO GATEWAY")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = a.main(["--baton", str(baton), "--title", "研究", "--dry-run", "--json"])
        self.assertEqual(code, 0)
        got = json.loads(out.getvalue())
        self.assertTrue(any("STATUS.md 可減肥" in w for w in got.get("warnings", [])), got)
        after = {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.root / "_out").exists())

    def test_pinned_open_items_survive_tail_trimming(self):
        status_text = (
            "# Relay status\n\n"
            "## 0. 目前位置\n\n"
            "- 錨點：W-14\n"
            + "- 現況（2026-11-24 12:25）：最新快照。\n" + ("  - 最新細節內容補充說明 " * 80 + "\n")
            + "- 舊快照（2026-11-24 10:00）：舊紀錄。\n" + ("  - 舊細節內容補充說明 " * 80 + "\n")
            + "- 未決（下一棒只回報）：\n  - 外案未授權，只准 dry-run。\n"
            + "- 待決事項：\n  - 門檻待 USER 下令恢復。\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 驗收 | 狀態 | 證據 |\n| --- | --- | --- | --- | --- |\n"
            "| W-01 | 測試 | 通過 | ☑ | `ev` |\n"
        )
        self.write("STATUS.md", status_text)
        info = a.compact_status(self.root)
        self.assertIsNotNone(info)
        slim = (self.root / "STATUS.md").read_text(encoding="utf-8")
        history = (self.root / "_out" / "status_history.md").read_text(encoding="utf-8")
        self.assertIn("現況（2026-11-24 12:25）", slim)
        self.assertIn("- 未決（下一棒只回報）：", slim)
        self.assertIn("外案未授權，只准 dry-run。", slim)
        self.assertIn("- 待決事項：", slim)
        self.assertNotIn("舊快照（2026-11-24 10:00）", slim)
        self.assertIn("舊快照（2026-11-24 10:00）", history)
        self.assertIsNone(a.compact_status(self.root))

    def test_chronological_inversion_warns_and_keeps_newest_block(self):
        # 重現 12:18:50 情境：前手將較新的 0.7.8 段落與待決事項附加於較舊的 0.7.7 段落下方且超長
        status_text = (
            "# Relay status\n\n"
            "## 0. 目前位置\n\n"
            "- 錨點：W-14\n"
            + "- 現況（2026-11-24 11:45，版本 `0.7.7`）：較舊現況。\n" + ("  - 舊段落長文內容 " * 90 + "\n")
            + "- 2026-11-24 12:20（0.7.8，重啟還原送達帳）：最新記錄。\n" + ("  - 新段落長文內容 " * 90 + "\n")
            + "- 待決與待辦事項：\n  1. 外案未核准自動接棒。\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 驗收 | 狀態 | 證據 |\n| --- | --- | --- | --- | --- |\n"
            "| W-01 | 測試 | 通過 | ☑ | `ev` |\n"
        )
        self.write("STATUS.md", status_text)
        warn_before = len(a.WARNINGS)
        info = a.compact_status(self.root)
        self.assertIsNotNone(info)
        self.assertTrue(any("時間戳由舊到新" in w for w in a.WARNINGS[warn_before:]), a.WARNINGS[warn_before:])
        slim = (self.root / "STATUS.md").read_text(encoding="utf-8")
        history = (self.root / "_out" / "status_history.md").read_text(encoding="utf-8")
        self.assertIn("2026-11-24 12:20（0.7.8，重啟還原送達帳）", slim)
        self.assertIn("- 待決與待辦事項：", slim)
        self.assertNotIn("11:45，版本 `0.7.7`", slim)
        self.assertIn("11:45，版本 `0.7.7`", history)
        # 第二次呼叫冪等且不再重複警告
        warn_mid = len(a.WARNINGS)
        self.assertIsNone(a.compact_status(self.root))
        self.assertEqual(a.WARNINGS[warn_mid:], [])

    def test_chronological_bare_date_updates_keep_newest_two(self):
        status_text = (
            "# Relay status\n\n"
            "## 0. 目前位置\n\n"
            "- 錨點：W-14\n"
            "- 2026-11-24 09:00（run-1）：最早紀錄\n"
            "- 2026-11-24 10:00（run-2）：次早紀錄\n"
            "- 2026-11-24 11:00（run-3）：次新紀錄\n"
            "- 2026-11-24 12:00（run-4）：最新紀錄\n"
            "- 未決：保留此項\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 驗收 | 狀態 | 證據 |\n| --- | --- | --- | --- | --- |\n"
        )
        self.write("STATUS.md", status_text)
        warn_before = len(a.WARNINGS)
        info = a.compact_status(self.root)
        self.assertIsNotNone(info)
        self.assertTrue(any("時間戳由舊到新" in w for w in a.WARNINGS[warn_before:]), a.WARNINGS[warn_before:])
        slim = (self.root / "STATUS.md").read_text(encoding="utf-8")
        history = (self.root / "_out" / "status_history.md").read_text(encoding="utf-8")
        self.assertIn("run-4", slim)
        self.assertIn("run-3", slim)
        self.assertIn("- 未決：保留此項", slim)
        self.assertLess(slim.index("run-4"), slim.index("run-3"))
        self.assertNotIn("run-1", slim)
        self.assertNotIn("run-2", slim)
        self.assertIn("run-1", history)
        self.assertIn("run-2", history)
        warn_mid = len(a.WARNINGS)
        self.assertIsNone(a.compact_status(self.root))
        self.assertEqual(a.WARNINGS[warn_mid:], [])


class _StubIO:
    """RelaySupervisor 只用到這幾個屬性；不需要 gateway。"""

    def __init__(self, sid="S"):
        self.sid = sid
        self.last = {}
        self.pending = None
        self.pending_launch = None
        self._pending_body = None
        self.deadline = a.time.monotonic() + 60
        self.args = argparse.Namespace(turns=5, handoffs=1)


class RestoreStateTests(TempCase):
    """控制器死掉後重啟：狀態檔只還原送達帳，不能重送。"""

    SID = "local-baton-29"
    BODY = "工作回合\nrelay-input: " + "a" * 32
    PENDING = {"destination": "local-baton-29", "after": 7, "input_id": "a" * 32}

    def state_file(self, **kw):
        data = dict(state="paused", stage="work_turn", destination=self.SID, last_reply=7,
                    pending=None, pending_body=None, pending_launch=None,
                    turns=17, handoffs=1, seconds_left=1512.5, challenge="c0ffee", reason="測試")
        data.update(kw)
        return self.write("relay.jsonl.state.json", json.dumps(data, ensure_ascii=False))

    def supervisor(self, sid=None):
        io = _StubIO(sid or self.SID)
        events = []
        sup = a.RelaySupervisor(io, self.root / "relay.jsonl",
                                lambda event, **fields: events.append((event, fields)))
        return io, sup, events

    def restore(self, **kw):
        io, sup, events = self.supervisor()
        sup.restore(a.load_carried(self.state_file(**kw), self.SID))
        return io, events

    def refused(self, code=3, **kw):
        with self.assertRaises(a.Fail) as caught:
            a.load_carried(self.state_file(**kw), self.SID)
        self.assertEqual(caught.exception.code, code)
        return str(caught.exception)

    def test_pending_and_its_body_come_back(self):
        io, events = self.restore(pending=self.PENDING, pending_body=self.BODY)
        self.assertEqual(io.pending, self.PENDING)
        self.assertEqual(io._pending_body, self.BODY)
        self.assertEqual(events[0][0], "restored")
        self.assertIs(events[0][1]["had_pending"], True)
        self.assertEqual((events[0][1]["state_turns"], events[0][1]["state_last_reply"]), (17, 7))

    def test_null_pending_restores_nothing_and_does_not_fail(self):
        """w08g-29 的實際形狀：兩個 pending 都是 null，還原是空操作。"""
        io, events = self.restore()
        self.assertIsNone(io.pending)
        self.assertIsNone(io._pending_body)
        self.assertIsNone(io.pending_launch)
        self.assertIs(events[0][1]["had_pending"], False)

    def test_pending_launch_ticket_comes_back(self):
        ticket = {"source": self.SID, "nonce": "b" * 32, "after": 7, "sha256": "c" * 64}
        io, _ = self.restore(pending_launch=ticket)
        self.assertEqual(io.pending_launch, ticket)

    def test_last_reply_is_not_put_back_as_a_watermark(self):
        """跨行程搬 last_reply 會讓每次重啟都停在「有其他對話輸入」。"""
        io, _ = self.restore(pending=self.PENDING, pending_body=self.BODY, last_reply=7)
        self.assertEqual(io.last, {})

    def test_terminal_state_is_refused(self):
        for state in ("completed", "blocked", "accepted", "handed_over"):
            with self.subTest(state=state):
                self.assertIn("不重啟", self.refused(state=state))

    def test_other_destination_is_refused(self):
        self.assertIn("不符", self.refused(destination="local-other"))

    def test_pending_without_body_is_refused(self):
        """舊狀態檔沒存原訊息內容：核對不了，寧可不還原也不重送。"""
        self.assertIn("不重送", self.refused(pending=self.PENDING, pending_body=None))
        self.assertIn("不重送", self.refused(pending=self.PENDING, pending_body="   "))

    def test_broken_state_file_is_refused(self):
        path = self.write("relay.jsonl.state.json", "{not json")
        with self.assertRaises(a.Fail) as caught:
            a.load_carried(path, self.SID)
        self.assertEqual(caught.exception.code, 3)

    def test_save_persists_the_pending_body(self):
        io, sup, _ = self.supervisor()
        io.pending, io._pending_body = self.PENDING, self.BODY
        sup.save("dispatching", "work_turn")
        written = json.loads(sup.state_path.read_text(encoding="utf-8"))
        self.assertEqual(written["pending"], self.PENDING)
        self.assertEqual(written["pending_body"], self.BODY)


class ReviewQuestionsAndThresholdTests(TempCase):
    """0.9.0：寫死 4 條適配性檢查（附 criteria）＋最多 6 條審核加項＋自訂門檻。"""

    def test_fixed_four_questions_have_explicit_criteria(self):
        qs = a.build_review_questions()
        self.assertEqual(list(qs), ["cwd_and_paths", "scope_and_card", "rules_compliance", "blocker_honesty"])
        for key, q in qs.items():
            self.assertEqual(q["type"], "noul", key)
            self.assertTrue(q["instructions"].strip(), key)
            self.assertEqual(set(q["criteria"]), {"true", "false"}, key)
            self.assertTrue(q["criteria"]["true"].strip() and q["criteria"]["false"].strip(), key)

    def test_extra_review_items_up_to_six_accepted_and_seventh_rejected(self):
        six_lines = "".join(f"審核加項：專屬條件第 {i} 條\n" for i in range(1, 7))
        baton = self.write("relay_baton.md", HANDOFF_OK + six_lines)
        h = a.read_handoff(baton)
        self.assertEqual(len(h["extra_reviews"]), 6)
        qs = a.build_review_questions(h["extra_reviews"])
        self.assertEqual(len(qs), 10)
        self.assertEqual(qs["extra_6"]["type"], "noul")
        self.assertIn("專屬條件第 6 條", qs["extra_6"]["criteria"]["true"])

        # 第 7 條必須拒絕（exit 3）
        baton.write_text(HANDOFF_OK + six_lines + "審核加項：第 7 條超限\n", encoding="utf-8")
        with self.assertRaises(a.Fail) as caught:
            a.read_handoff(baton)
        self.assertEqual(caught.exception.code, 3)

        # 空白與佔位符必須拒絕（exit 3）
        for bad in ("審核加項：\n", "審核加項：[待填]\n", "審核加項：<條件>\n"):
            baton.write_text(HANDOFF_OK + bad, encoding="utf-8")
            with self.assertRaises(a.Fail) as caught:
                a.read_handoff(baton)
            self.assertEqual(caught.exception.code, 3)

    def test_live_review_sends_4_plus_extra_questions_and_reports_failed_key(self):
        fake_decide = self.write("decide.py", "# stub\n")
        self.write("AGENT.md", f"Approved goal: G.\nCWD: {self.root}\n")
        self.write("STATUS.md", "## 0. 目前位置\n\n- 錨點：A1\n- 現況：正常\n")
        self.write("relay_baton.md", HANDOFF_OK + "審核加項：不可修改 ABC.MD\n")
        ns = argparse.Namespace(project=str(self.root), seconds=30, min_probability=0.9, source_session="S")
        live = a.Live(ns)
        pack = a.packet(self.root)
        captured = {}

        def fake_run(argv, **kw):
            captured["req"] = json.loads(kw["input"])
            answers = {k: {"type": "noul", "noul": 0.96} for k in captured["req"]["questions"]}
            answers["extra_1"]["noul"] = 0.62
            resp = {"route": "openrouter/decisions", "model": "perplexity/pplx-decider-v1.3:free",
                    "cost_usd": 0, "answers": answers}
            return subprocess.CompletedProcess(argv, 0, json.dumps(resp), "")

        fake_prefix = self.root / "env" / "venv"
        fake_prefix.mkdir(parents=True)
        (self.root / "scripts").mkdir(exist_ok=True)
        (self.root / "scripts" / "decide.py").write_text("# stub\n", encoding="utf-8")
        with patch.object(a.sys, "prefix", str(fake_prefix)), \
             patch.object(a.subprocess, "run", side_effect=fake_run):
            ok = live.review(pack, "1. 專案目錄 ...")
        self.assertFalse(ok)
        self.assertEqual(set(captured["req"]["questions"]),
                         {"cwd_and_paths", "scope_and_card", "rules_compliance", "blocker_honesty", "extra_1"})
        self.assertEqual(live.review_detail["failed_questions"], ["extra_1=0.62"])

    def test_threshold_tokens_override_and_validation(self):
        u = {"context_used": 50000, "context_max": 1050000, "context_estimated": False, "context_source": "p"}
        self.assertFalse(a.context_decision(u)["prepare_handoff"])
        self.assertTrue(a.context_decision(u, threshold=50000)["prepare_handoff"])
        self.assertFalse(a.context_decision({**u, "context_used": 49999}, threshold=50000)["prepare_handoff"])
        with self.assertRaises(a.Fail) as caught:
            a.context_decision(u, threshold=0)
        self.assertEqual(caught.exception.code, 3)

    def test_uppercase_agent_and_status_dry_run_and_prompt(self):
        self.write("AGENT.MD", f"Approved goal: G.\nCWD: {self.root}\n")
        self.write("STATUS.MD", "## 0. 目前位置\n\n- 錨點：UP-1\n- 現況：大寫系統檔正常\n")
        baton = self.write("relay_baton.md", "最終目標：G\n換手條件：H\n啟動授權：YES\n錨點：UP-1\n")
        db = self.root / "state.db"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.executescript(SCHEMA)
        out = io.StringIO()
        with patch.object(a, "state_db", return_value=db), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = a.main(["--baton", str(baton), "--title", "大寫測試", "--dry-run", "--json"])
        self.assertEqual(code, 0)
        got = json.loads(out.getvalue())
        self.assertEqual(got["where_now"], "錨點：UP-1；現況：大寫系統檔正常")
        self.assertIn("AGENT.MD", got["prompt"])
        self.assertIn("STATUS.MD", got["prompt"])

    def test_uppercase_compact_status_preserves_exact_case(self):
        bloated = (
            "## 0. 目前位置\n\n- 錨點：UP-2\n- Update 1: latest\n- Update 2: mid\n- Update 3: old_entry\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 狀態 |\n| --- | --- | --- |\n| W-01 | 範例任務 | ☐ |\n"
        )
        self.write("STATUS.MD", bloated)
        res = a.compact_status(self.root)
        self.assertIsNotNone(res)
        names = {p.name for p in self.root.iterdir()}
        self.assertIn("STATUS.MD", names)
        self.assertNotIn("STATUS.MD.tmp", names)
        history = (self.root / "_out" / "status_history.md").read_text(encoding="utf-8")
        self.assertIn("old_entry", history)

    def test_both_uppercase_and_lowercase_sys_files_rejected(self):
        with patch.object(Path, "iterdir", return_value=[self.root / "AGENT.MD", self.root / "AGENT.md"]):
            with self.assertRaises(a.Fail) as caught:
                a._resolve_sys_file(self.root, "AGENT")
            self.assertEqual(caught.exception.code, 3)
            with self.assertRaises(a.Hold):
                a._resolve_sys_file(self.root, "AGENT", err_cls=a.Hold)

    def test_mixed_case_sys_file_rejected(self):
        with patch.object(Path, "iterdir", return_value=[self.root / "Agent.md"]):
            with self.assertRaises(a.Fail) as caught:
                a._resolve_sys_file(self.root, "AGENT")
            self.assertEqual(caught.exception.code, 3)

    def test_relay_cli_blocks_hermes_session_and_defaults_title_to_project_name(self):
        with patch.dict(os.environ, {"HERMES_SESSION_ID": "worker-123"}), \
             contextlib.redirect_stderr(io.StringIO()):
            code = a.relay_cli([
                "--project", str(self.root), "--kickoff",
                "--turns", "5", "--handoffs", "0", "--seconds", "60",
                "--min-probability", "0.9", "--allow-free-review",
            ])
        self.assertEqual(code, 3)

        captured = {}
        def fake_drive(io_obj, *args, **kwargs):
            captured["title"] = io_obj.args.title
            return "W1"

        self.write("AGENT.MD", f"CWD: {self.root}\n")
        self.write("STATUS.MD", "## 0. 目前位置\n\n- 錨點：T1\n")
        self.write("relay_baton.md", HANDOFF_OK)
        with patch.dict(os.environ, {"HERMES_SESSION_ID": ""}), \
             patch.object(a, "drive", side_effect=fake_drive), \
             contextlib.redirect_stdout(io.StringIO()):
            code = a.relay_cli([
                "--project", str(self.root), "--kickoff",
                "--turns", "5", "--handoffs", "0", "--seconds", "60",
                "--min-probability", "0.9", "--allow-free-review",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(captured["title"], self.root.name)
        self.assertFalse((self.root / "_out" / ".controller.lock").exists())

    def test_controller_lock_blocks_foreign_launch_and_ignores_dead_pid(self):
        lock_file = a._controller_lock_path(self.root)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        # Stale lock file with no OS lock held should be ignored.
        lock_file.write_text(json.dumps({"pid": 999999, "token": "stale"}), encoding="utf-8")
        a._assert_no_foreign_controller(self.root)

        # Real multi-process lock contention: process 1 holds lock, process 2 fails with code 3.
        holder_code = (
            "import sys, pathlib\n"
            f"sys.path.insert(0, {str(Path(a.__file__).parent)!r})\n"
            "import autorun as a\n"
            f"root = pathlib.Path({str(self.root)!r})\n"
            "with a._acquire_controller_lock(root):\n"
            "    print(a._ACTIVE_LOCK_TOKENS[str(root.resolve())], flush=True)\n"
            "    sys.stdin.read()\n"
        )
        contender_code = (
            "import sys, pathlib\n"
            f"sys.path.insert(0, {str(Path(a.__file__).parent)!r})\n"
            "import autorun as a\n"
            f"root = pathlib.Path({str(self.root)!r})\n"
            "try:\n"
            "    with a._acquire_controller_lock(root):\n"
            "        sys.exit(0)\n"
            "except a.Fail as e:\n"
            "    print(e, file=sys.stderr)\n"
            "    sys.exit(e.code)\n"
        )
        p1 = subprocess.Popen(
            [sys.executable, "-B", "-c", holder_code],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        try:
            token = p1.stdout.readline().strip()
            self.assertTrue(token)
            p2 = subprocess.run(
                [sys.executable, "-B", "-c", contender_code],
                capture_output=True, encoding="utf-8",
            )
            self.assertEqual(p2.returncode, 3, f"stdout={p2.stdout!r} stderr={p2.stderr!r}")
            self.assertIn("禁止重複啟動", p2.stderr)

            with self.assertRaises(a.Fail) as caught:
                a._assert_no_foreign_controller(self.root)
            self.assertEqual(caught.exception.code, 3)

            with patch.dict(os.environ, {"_AUTORUN_CONTROLLER_TOKEN": "wrong-token"}):
                with self.assertRaises(a.Fail) as caught2:
                    a._assert_no_foreign_controller(self.root, allow_launcher_token=True)
                self.assertEqual(caught2.exception.code, 3)

            with patch.dict(os.environ, {"_AUTORUN_CONTROLLER_TOKEN": token}):
                a._assert_no_foreign_controller(self.root, allow_launcher_token=True)
        finally:
            if p1.stdin:
                p1.stdin.close()
            if p1.stdout:
                p1.stdout.close()
            if p1.stderr:
                p1.stderr.close()
            p1.wait(timeout=5)

        p3 = subprocess.run(
            [sys.executable, "-B", "-c", contender_code],
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(p3.returncode, 0)

    def test_out_dir_rejects_junction_or_file(self):
        ext_dir = self.root.parent / f"ext_out_{uuid.uuid4().hex[:6]}"
        ext_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(ext_dir, ignore_errors=True))
        out_dir = self.root / "_out"
        linked = False
        if os.name == "nt":
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(out_dir), str(ext_dir)],
                                  capture_output=True, encoding="utf-8")
            linked = (proc.returncode == 0)
        else:
            out_dir.symlink_to(ext_dir, target_is_directory=True)
            linked = True
        if linked:
            try:
                with self.assertRaises(a.Fail) as caught:
                    a._ensure_project_out_dir(self.root)
                self.assertEqual(caught.exception.code, 3)
                with self.assertRaises(a.Fail) as caught_lock:
                    with a._acquire_controller_lock(self.root):
                        pass
                self.assertEqual(caught_lock.exception.code, 3)
            finally:
                if out_dir.is_symlink():
                    out_dir.unlink()
                elif getattr(out_dir, "is_junction", lambda: False)():
                    os.rmdir(out_dir)
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            with patch.object(Path, "is_junction", return_value=True, create=True):
                with self.assertRaises(a.Fail) as caught:
                    a._ensure_project_out_dir(self.root)
                self.assertEqual(caught.exception.code, 3)
            out_dir.rmdir()

        out_dir.write_text("not a dir", encoding="utf-8")
        with self.assertRaises(a.Fail) as caught_file:
            a._ensure_project_out_dir(self.root)
        self.assertEqual(caught_file.exception.code, 3)

    def test_main_blocks_hermes_session_and_mixed_case_agent_file(self):
        self.write("AGENT.MD", f"CWD: {self.root}\n")
        self.write("STATUS.MD", "## 0. 目前位置\n- 錨點：A1\n")
        baton = self.write("relay_baton.md", HANDOFF_OK)

        err = io.StringIO()
        with patch.dict(os.environ, {"HERMES_SESSION_ID": "sess-worker-1"}), \
             contextlib.redirect_stderr(err):
            code = a.main(["--baton", str(baton), "--title", "測試棒"])
        self.assertEqual(code, 3)
        self.assertIn("工作棒對話內禁止執行非 --dry-run 開棒", err.getvalue())

        err2 = io.StringIO()
        with patch.dict(os.environ, {"HERMES_SESSION_ID": ""}), \
             contextlib.redirect_stderr(err2):
            code2 = a.main(["--baton", str(baton), "--agent-file", str(self.root / "Agent.md"), "--title", "測試棒", "--dry-run"])
        self.assertEqual(code2, 3)
        self.assertIn("系統檔大小寫不合規範", err2.getvalue())

    def test_relay_cli_rejects_kickoff_with_both_source_session_and_title(self):
        self.write("AGENT.md", f"CWD: {self.root}\n")
        self.write("STATUS.md", "## 0. 目前位置\n- 錨點：A1\n")
        self.write("relay_baton.md", HANDOFF_OK)
        err = io.StringIO()
        with patch.dict(os.environ, {"HERMES_SESSION_ID": ""}), \
             contextlib.redirect_stderr(err):
            code = a.relay_cli([
                "--project", str(self.root), "--kickoff",
                "--source-session", "s1", "--title", "T1",
                "--turns", "5", "--handoffs", "0", "--seconds", "60",
                "--min-probability", "0.9", "--allow-free-review",
            ])
        self.assertEqual(code, 3)
        self.assertIn("--kickoff 不可同時指定 --source-session 與 --title", err.getvalue())


class InstallScriptTests(TempCase):
    def setUp(self):
        super().setUp()
        self.tmp = self.root
        self.install_py = Path(a.__file__).parent / "install.py"

    def _run_install(self, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        env.pop("PYTHONPATH", None)
        return subprocess.run(
            [sys.executable, "-B", str(self.install_py), *args],
            capture_output=True, encoding="utf-8", errors="replace", env=env,
        )

    def test_bad_args_and_incompatible_flags_return_3(self):
        r1 = self._run_install("--unknown-flag")
        self.assertEqual(r1.returncode, 3)
        self.assertIn("bad arguments", r1.stderr)
        r2 = self._run_install("--write-manifest", "--check")
        self.assertEqual(r2.returncode, 3)
        self.assertIn("--write-manifest cannot be combined", r2.stderr)

    def test_write_manifest_dry_run_does_not_write(self):
        mf = Path(a.__file__).parent / "MANIFEST.json"
        before_bytes = mf.read_bytes() if mf.is_file() else None
        r = self._run_install("--write-manifest", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry run: would write MANIFEST.json", r.stdout)
        if before_bytes is not None:
            self.assertEqual(mf.read_bytes(), before_bytes)

    def test_link_dry_run_preserves_existing_and_link_targets_dir(self):
        prefix = self.tmp / "home"
        dest = prefix / "skills" / "autonomous-ai-agents" / "autorun"
        dest.mkdir(parents=True, exist_ok=True)
        sentinel = dest / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")

        target_b = self.tmp / "target_b"
        target_b.mkdir(parents=True, exist_ok=True)

        r_dry = self._run_install("--prefix", str(prefix), "--link", str(target_b), "--force", "--dry-run")
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn(str(target_b.resolve()), r_dry.stdout)
        self.assertTrue(sentinel.is_file())

        r_link = self._run_install("--prefix", str(prefix), "--link", str(target_b), "--force")
        if r_link.returncode == 2 and "Access is denied" in r_link.stderr:
            self.skipTest("mklink /J not permitted in sandbox")
        self.assertEqual(r_link.returncode, 0, r_link.stderr)
        self.assertEqual(dest.resolve(), target_b.resolve())

    def test_copy_force_does_not_overwrite_through_external_junction(self):
        prefix = self.tmp / "home_junc"
        dest = prefix / "skills" / "autonomous-ai-agents" / "autorun"
        dest.parent.mkdir(parents=True, exist_ok=True)
        ext = self.tmp / "external_dir"
        ext.mkdir(parents=True, exist_ok=True)
        sentinel = ext / "sentinel.txt"
        sentinel.write_text("untouched", encoding="utf-8")

        if os.name == "nt":
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(dest), str(ext)],
                                  capture_output=True, encoding="utf-8")
            if proc.returncode != 0:
                self.skipTest("mklink /J not permitted in sandbox")
        else:
            dest.symlink_to(ext, target_is_directory=True)

        r_no_force = self._run_install("--prefix", str(prefix))
        self.assertEqual(r_no_force.returncode, 2)
        self.assertIn("is a link/junction", r_no_force.stderr)

        r_force = self._run_install("--prefix", str(prefix), "--force")
        self.assertEqual(r_force.returncode, 0, r_force.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        self.assertFalse(dest.is_symlink())
        self.assertFalse(getattr(dest, "is_junction", lambda: False)())
        self.assertTrue((dest / "autorun.py").is_file())

    def test_upgrade_detects_disk_changes_and_prefix_check_catches_mismatch(self):
        prefix = self.tmp / "home_upg"
        r_inst = self._run_install("--prefix", str(prefix))
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)

        dest = prefix / "skills" / "autonomous-ai-agents" / "autorun"
        # Replace installed test suites with minimal fast passing tests to avoid recursive install.py --check.
        mini_test = "import unittest\nclass FastOk(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\nif __name__ == '__main__': unittest.main()\n"
        import hashlib as _hl
        mf_path = dest / "MANIFEST.json"
        mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
        for suite_name in ("test_autorun.py", "test_relay_control.py"):
            sp = dest / suite_name
            sp.write_text(mini_test, encoding="utf-8", newline="\n")
            mf_data["files"][suite_name] = _hl.sha256(sp.read_bytes()).hexdigest()
        mf_path.write_text(json.dumps(mf_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

        r_chk_ok = self._run_install("--prefix", str(prefix), "--check")
        self.assertEqual(r_chk_ok.returncode, 0, r_chk_ok.stdout + r_chk_ok.stderr)
        self.assertIn("Ran 1 test", r_chk_ok.stdout)

        (dest / "README.md").write_text("tampered", encoding="utf-8", newline="\n")
        (dest / "VERSION").unlink()
        r_upg = self._run_install("--prefix", str(prefix), "--upgrade", "--dry-run")
        self.assertEqual(r_upg.returncode, 0, r_upg.stderr)
        self.assertIn("differs  README.md", r_upg.stdout)
        self.assertIn("missing  VERSION", r_upg.stdout)

        r_chk_bad = self._run_install("--prefix", str(prefix), "--check")
        self.assertEqual(r_chk_bad.returncode, 2)
        self.assertIn("MANIFEST.json mismatch for README.md", r_chk_bad.stderr)

        (dest / "README.md").write_text((Path(a.__file__).parent / "README.md").read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        r_chk_bad2 = self._run_install("--prefix", str(prefix), "--check")
        self.assertEqual(r_chk_bad2.returncode, 2)
        self.assertIn("missing VERSION", r_chk_bad2.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)

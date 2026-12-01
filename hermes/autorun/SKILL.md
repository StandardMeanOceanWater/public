---
name: autorun
description: "Use when running or previewing an authorized task relay."
version: 1.0.0
platforms: [windows]
---

# 專案自動接棒（1.0.0 分段單一控制器架構）

設計與施工分離：在高階模型對話中討論並定稿 `WORKPLAN.MD`（切分段落）與根目錄 `relay_baton.md`；施工階段由單一外部控制器 `autorun.py relay` 以 Hermes 預設工作模型開棒執行，**做完本段或遇到需裁決事項即乾淨退出（釋放對話控制權交還 USER）**。`templates/relay_baton.md` 僅供新專案複製。

1. **檔案分工（單一真相來源）**：
   - `AGENT.MD`（相容舊版 `AGENT.md`）：固定目的、權限邊界及唯一 `CWD:`（相容 `CMD:`／`Project root:`）。
   - `WORKPLAN.MD`（相容舊版 `WORKPLAN.md`）：工單與分段規劃唯一原稿。
   - `STATUS.MD`（相容舊版 `STATUS.md`）：僅保留 `## 0. 目前位置`（覆寫當前快照與唯一 `錨點`，保護 `未決／待決` 段落）與 `## 1. 工單看板`（中文勾選與證據路徑，不複寫 `§2` 原稿）。授權自動接力時，控制器於啟動與交棒開新棒前自動將超額舊紀錄移入 `_out/status_history.md`。
   - `relay_baton.md`：本段範圍、驗收停靠條件、啟動授權（`YES`／`NO`），以及選填 **0～6 條 `審核加項：…`**。
2. **啟動方式（不消耗高階設計對話；物理鎖防工作棒自殖）**：
   - 推薦直接帶 `--kickoff` 開第 1 棒施工對話（未傳 `--title` 且無 `--source-session` 時，預設以專案資料夾名稱自動編號 `#1`、`#2`…；不傳模型參數，自動沿用當天 Hermes 預設供應商與模型）：
     ```bash
     env -u PYTHONPATH "$LOCALAPPDATA/hermes/hermes-agent/venv/Scripts/python.exe" -B autorun.py relay --project "$PROJECT" --kickoff --turns 20 --handoffs 2 --seconds 3600 --min-probability 0.85 --allow-free-review
     ```
   - 控制器啟動時會寫入 `_out/.controller.lock` 並阻擋帶有 `HERMES_SESSION_ID` 的工作棒對話自行執行 `autorun.py relay` 或非 `--dry-run` 開棒。
   - 施工棒最低模型門檻建議為 `deepseek-v4-flash` 同級以上；免費微型模型（如 `Solar Mini 4`）僅供單回合無工具任務，不建議用於多步接力。
   - 若要沿用設計對話的標題編號（例如 `#9 -> #10`）但**不對設計對話派工**，可帶 `--kickoff --source-session "$DESIGN_SID"`。
   - 若要接手已在施工中的工作對話繼續跑，省略 `--kickoff` 並傳 `--source-session "$WORKER_SID"`。
3. **首回合結構化審核（`4` 條寫死適配性檢查 ＋ 最多 `6` 條 `審核加項`）**：
   - 新棒首回合唯讀核對檔案，按四項格式回述（①專案目錄 ②本段任務與停靠條件 ③讀寫邊界 ④阻塞檢查），禁止在首回合改檔。
   - `--allow-free-review` 將裁切後封包與首回回覆送往 `decide.py`（OpenRouter 免費 `pplx-decider-v1.3:free`），核對寫死的 4 條文件／環境適配性題目（附明確正反 `criteria`）與接力檔內最多 6 條 `審核加項`。全部達 `--min-probability` 即自動派送工作訊息，**不等待人工放行**；未通過則印出未過題目與分數並立即退出（離開碼 `2`）。
4. **分段停靠、裁決釋放與 200K 自動換棒**：
   - **本段完成**：工作棒完成本段驗收並更新 `STATUS.MD` 後，最後一行寫 `RELAY_DONE`（或 `RELAY_MILESTONE`），控制器確認範圍未變後記錄 `completed` 並**直接退出（離開碼 `0`）**，向 USER 交差。
   - **需裁決或阻塞**：遇到矛盾、缺權限或需選擇方案時，工作棒列出選項並以 `RELAY_BLOCKED` 結尾，控制器記錄 `blocked` 並**立即退出（離開碼 `2`）釋放對話**——USER 可直接在桌面點開該對話打字回覆或調整工單。
   - **同段內續跑與換棒**：本段尚有工作用 `RELAY_MORE`（只剩已授權驗收用 `RELAY_VERIFY`）。每回合前查容量，預設達 **`200,000` tokens**（可用 `--threshold-tokens` 臨時覆寫）即送水位通知 → 下一回合派準備更新 `STATUS.md` 與 `relay_baton.md` → 同一支控制器直接開下一棒 Hermes 預設模型並審核續跑（工作棒永不自行啟動控制器）。

### 唯讀預覽與輔助檢查

```bash
python3 -B autorun.py --baton relay_baton.md --title "接棒預覽" --dry-run
python3 -B autorun.py --check-context --source-session "$SID"
python3 -B autorun.py relay --help
```

- 格式類問題（多個 `#數字`、錨點雙證不符、接力檔較舊、途中輕微漂移）只記 `warning` 不停機；空值、控制字元、換行與超過 6 條 `審核加項` 仍阻擋（離開碼 `3`）。
- 控制器異常中斷重啟：指定同一支 `--journal`，若存在未結案 `.state.json` 會先核對上一則未確認送達訊息，絕不重送；已結案（`completed`／`blocked`）拒絕重用舊日誌。

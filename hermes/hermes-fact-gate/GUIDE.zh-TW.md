# fact-gate 使用指南

`fact-gate` 是 Hermes `fact_store`（事實儲存庫）的寫入閘道（write gate，指在資料寫入前進行自動檢查的關卡）。它不依賴大型語言模型（LLM）、不連網、也不開啟資料庫，完全透過確定性規則（deterministic rules）檢查每一筆準備寫入的紀錄。

## 名詞定義

- **受控語言（Controlled Language）**：限制句子長度、結構與用詞的寫作規範，確保每筆事實單一且清楚。
- **來源出處（Provenance / `origin`）**：標記這筆事實的來源類型，有效值為 `"said"`、`"confirmed"` 或 `"inferred"`。
- **預設組（Preset）**：預先打包好的規則設定，分為 `standard`（標準）與 `strict`（嚴格）。
- **觀察模式（Observe Mode）**：將 `enforce` 設為 `false`，只記錄檢查結果，不阻擋寫入。

## 設定方式（`config.yaml`）

將 `hermes-fact-gate` 複製到 `$HERMES_HOME/plugins/fact-gate/`（Windows 為 `%LOCALAPPDATA%\hermes\plugins\fact-gate\`，Linux/macOS 為 `~/.hermes/plugins/fact-gate/`），執行 `hermes plugins enable fact-gate`（會將 `fact-gate` 加入 `plugins.enabled`），並在 Hermes 設定檔中調整 `settings:`：

```yaml
plugins:
  entries:
    fact-gate:
      settings:
        enforce: true
        preset: "standard"
        inject_prompt_hint: true
```

若要微調個別門檻，可加上 `max_cjk`、`max_words`、`require_origin`、`cjk_body_policy`、`body_language`、`enforce_pointer_format` 或 `over_length_hint`。

## 獨立命令列工具（CLI）

可直接從終端機執行單筆檢查：

```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; python -B fact_gate.py --content "Python 3.12 is installed." --origin "confirmed" --json
```

## 隱私與輪替日誌（Rotating Log）

閘道會將檢查結果以 JSONL（每行一筆 JSON）寫入 `fact-gate.log`，並使用 `RotatingFileHandler` 自動輪替（單檔上限 1 MB，保留 3 份備份）。日誌**只記錄中繼資料**（時間戳、動作、裁決結果、規則代碼、雜湊前綴等），**絕不記錄 `content` 本文**。

## 19 條規則一覽表

| 規則 | 裁決 | 說明 |
|---|---|---|
| `R1` | `PASS` | 唯讀 `fact_store` 動作（`search`、`probe`、`related`、`reason`、`contradict`、`history`、`list`、`stats`、`export`、`review`、`entities`、`enrich`）略過本文檢查（`SKIP_READ`）。 |
| `R2` | `REJECT` | 非 dict 酬載或缺少／未知 `action` 時採 fail-closed 拒絕（`UNKNOWN_ACTION`）。 |
| `R3` | `REJECT` | 寫入本文的動作（`add`、`change`、`correct` 或含 `content` 的 `update`）缺少或空白 `content`，或僅改中繼資料的 `correct` 缺少 `valid_from`（`EMPTY_CONTENT`）。 |
| `R4` | `REJECT` | `content` 不是字串或超過 `1000` 字元（`CONTENT_SIZE`）。 |
| `R5` | `REJECT` | `content` 為疑問句（`?`/`？`、`請問`、句尾 `嗎`/`呢`、直接疑問詞；`NOT_A_FACT_QUESTION`、`ASK_OWNER`）。 |
| `R6` | `WARN` | `content` 含 2 個以上句末標點或換行符號（`SPLIT_SENTENCE`）。 |
| `R7` | `REJECT` / `WARN` | `content` 超過 `max_cjk`／`max_words` 或合併長度上限（新增 `add` 為 `REJECT`，`change`/`correct`/`update`/取代型 `add` 為 `WARN`；`TOO_LONG`）。 |
| `R8` | `WARN` | `content` 使用未佐證的絕對詞（`all`、`always`、`never`、`一律`、`全部`、`必然`、`永不` 等；`UNSUPPORTED_ABSOLUTE`）。 |
| `R9` | `WARN` | `origin` 為 `said`/`confirmed`，但 `content` 含推測詞（`may`、`might`、`probably`、`可能`、`應該`、`似乎` 等）且無明確不確定標記（`HEDGE_ON_ASSERTION`）。 |
| `R10` | `WARN` | `origin` 為 `inferred` 卻無明確不確定標記（`unverified`、`推測`、`待驗` 等；`MARK_INFERRED`）。 |
| `R12` | `WARN` | `content` 含相對時間詞（`today`、`yesterday`、`tomorrow`、`recently`、`今天`、`昨天`、`明天`、`最近`、`目前`、`現在`；`RELATIVE_TIME`）。 |
| `R13` | `REJECT` | `valid_from` 或 `valid_to` 非有效的 `YYYY-MM-DD` 日曆日期（`DATE_FORMAT`）。 |
| `R14` | `REJECT` | `valid_from`／`valid_to` 超出 `1900-01-01`..今日範圍，或 `valid_to < valid_from`（`DATE_RANGE`）。 |
| `R16` | `REJECT` | `keywords`（最多 12 個非空字串、各 `<= 40` 字元）或 `tags`（非空白逗號分隔字串、最多 12 項、各 `<= 40` 字元）格式錯誤或超限（`KEYWORDS_LIMIT`）。 |
| `R19` | `REJECT` / `WARN` | 缺少或無效的 `origin` — 必須為 `said`、`confirmed` 或 `inferred`（`strict`／`require_origin="reject"` 為 `REJECT`，`standard` 為 `WARN`；`ORIGIN_MISSING`）。 |
| `R24` | `WARN` | 未註明出處的傳聞用語（`reportedly`、`據說`、`聽說`、`據報導`、`據悉`；`ATTRIBUTE_SOURCE`）。 |
| `R25` | `PASS` | 僅限 ID／中繼資料的動作（`end`、`forget`、`merge`、`revert`、`remove`、`alias`、`rename`、`split`、`delete_entity`、`rebuild_entities`，或不含 `content` 的 `update`）略過本文檢查（`NOT_CONTENT_WRITE`）。 |
| `R26` | `WARN` | 當 `cjk_body_policy="warn"`／`body_language="en"` 時出現中文本文（`CHINESE_BODY`），或括號內中文註釋單一超過 24 字元／總計超過 40 字元（`GLOSS_TOO_LONG`）。 |
| `R28` | `REJECT` / `WARN` | 引號外無效的 `See: ...` 指標目標（非安全相對路徑 `<path>.md` 時 `REJECT`，`POINTER_FORMAT`），或指標寫法變體如 `see also`／小寫 `see:`（`WARN`，`POINTER_VARIANT`）。 |

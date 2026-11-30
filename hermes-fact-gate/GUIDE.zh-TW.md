# fact-gate 使用指南

`fact-gate` 是 Hermes `fact_store`（事實儲存庫）的寫入閘道（write gate，指在資料寫入前進行自動檢查的關卡）。它不依賴大型語言模型（LLM）、不連網、也不開啟資料庫，完全透過確定性規則（deterministic rules）檢查每一筆準備寫入的紀錄。

## 名詞定義

- **受控語言（Controlled Language）**：限制句子長度、結構與用詞的寫作規範，確保每筆事實單一且清楚。
- **來源出處（Provenance / `origin`）**：標記這筆事實是從哪裡來的（例如檔案路徑、會議或使用者指令）。
- **預設組（Preset）**：預先打包好的規則設定，分為 `standard`（標準）與 `strict`（嚴格）。
- **觀察模式（Observe Mode）**：將 `enforce` 設為 `false`，只記錄檢查結果，不阻擋寫入。

## 設定方式（`config.yaml`）

在 Hermes 設定檔中可調整以下選項：

```yaml
plugins:
  entries:
    fact-gate:
      enabled: true
      settings:
        enforce: true
        preset: "standard"
        inject_prompt_hint: true
```

若要微調個別門檻，可加上 `max_cjk`、`max_words`、`require_origin`、`cjk_body_policy`、`body_language`、`enforce_pointer_format` 或 `over_length_hint`。

## 獨立命令列工具（CLI）

可直接從終端機執行單筆檢查：

```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; python -B fact_gate.py --content "Python 3.12 is installed." --origin "local-env" --json
```

## 隱私與輪替日誌（Rotating Log）

閘道會將檢查結果以 JSONL（每行一筆 JSON）寫入 `fact-gate.log`，並使用 `RotatingFileHandler` 自動輪替（單檔上限 1 MB，保留 3 份備份）。日誌**只記錄中繼資料**（時間戳、動作、裁決結果、規則代碼、雜湊前綴等），**絕不記錄 `content` 本文**。

## 19 條規則一覽表

| 規則 | 裁決 | 說明 |
|---|---|---|
| `R1` | `PASS` | 唯讀動作（如 `search`、`list`）直接放行。 |
| `R2` | `REJECT` | 僅需 `id` 的動作（如 `forget`、`update`）必須提供有效的 `id`。 |
| `R3` | `REJECT` | 寫入動作（`add`、`change`、`correct`）必須提供非空的 `content`。 |
| `R4` | `REJECT` | 禁止在 `content` 中寫入金鑰、權杖（token）、密碼或私鑰。 |
| `R5` | `REJECT` | 禁止寫入 Markdown 表格、程式碼區塊（code fence）或多行長文。 |
| `R6` | `WARN` | 出現不確定或推測性字眼時發出警告。 |
| `R7` | `REJECT`, `WARN` | 缺少 `origin` 或 `source` 來源標記（`strict` 拒絕，`standard` 警告）。 |
| `R8` | `WARN` | `content` 內含原始網址時發出警告，建議改用結構化來源欄位。 |
| `R9` | `WARN` | 使用指代不明的代名詞時發出警告。 |
| `R10` | `WARN` | 當 `cjk_body_policy` 設為 `warn` 且本文含中文時發出警告。 |
| `R12` | `WARN` | 當 `body_language` 設為 `en` 且本文含非英文內容時發出警告。 |
| `R13` | `REJECT` | 禁止使用相對日期（如「今天」、「昨天」、「tomorrow」），請改用 `YYYY-MM-DD`。 |
| `R14` | `REJECT` | 禁止無效日期或超過 `today` 的未來日期。 |
| `R16` | `REJECT` | 禁止單筆紀錄塞入多項事實或複合子句。 |
| `R19` | `REJECT`, `WARN` | 本文超過 `max_cjk` 或 `max_words` 字數上限。 |
| `R24` | `WARN` | 缺少 `tags` 或 `tags` 格式非清單時發出警告。 |
| `R25` | `PASS` | 未定義的 `action` 直接放行。 |
| `R26` | `WARN` | `pointer` 格式不符合規範時發出警告。 |
| `R28` | `REJECT`, `WARN` | 指標格式檢查（啟用 `enforce_pointer_format` 時拒絕，否則警告）。 |

# 協調器怎麼呼叫 Gemini CLI

## 登入與計費

協調器透過無頭模式（非互動標準輸入）呼叫 `gemini`（Gemini CLI，已對應 `0.23.0` 的參數與設定格式），走的是你 Gemini CLI 目前的登入方式（Google 帳號 OAuth 登入，或 API 金鑰）。

注意：如果你打算使用 Google 帳號登入額度，電腦裡若設了環境變數 `GEMINI_API_KEY`（或 `GOOGLE_API_KEY`），Gemini CLI 可能會改走 API 金鑰計費。不想按 API 計費就不要設這些環境變數。

## 指令參數與系統設定檔

| 項目 | 意思 |
|---|---|
| 標準輸入（stdin） | 無頭模式：不開互動畫面，協調器把完整提示詞直接透過 stdin 傳給 `gemini`，讀完並做完就輸出結果並結束（不需使用已棄用的 `-p` 參數，也避免命令列長度限制） |
| `--output-format text` | 輸出純文字（協調器存檔後，從審查者輸出最後的 JSON 區塊讀出結論與缺陷） |
| `--approval-mode` | 開發者用 `auto_edit`（自動允許 `write_file`／`replace` 改檔）；審查者用 `default`（非互動模式下自動排除寫檔與 shell 工具） |
| `--allowed-tools <工具>` | 免詢問即可執行的工具（每個工具各傳一次 `--allowed-tools`）。shell 指令使用精確前綴語法、**不加 `*`**，例如 `run_shell_command(npm)`、`run_shell_command(node)`、`run_shell_command(git status)` |
| `--model <模型>` | 選填：指定模型。每個角色可以各自設定（見下方），沒設就用 Gemini CLI 預設 |
| `GEMINI_CLI_SYSTEM_SETTINGS_PATH` | 協調器每次呼叫前在系統暫存區建立 `flow-gemini-*.json` 並用完即刪，用來套用系統層級設定：<br>・`tools.core`：限制審查者只看得到白名單內的工具（視覺審查者只有 `["read_file"]`；程式審查者只有 `["read_file", "search_file_content", "glob", "list_directory"]`）<br>・`tools.enableHooks` ＋ `hooks.BeforeTool`：掛載 `gates/guard.py` 守門員（開發者攔截 `write_file\|replace`，視覺審查者攔截 `read_file` 防止讀出隔離資料夾）；實際規則放在環境變數 `FLOW_GUARD_RULES`<br>・開發者額外設定 `security.folderTrust.enabled: false`，避免全域開啟 folder trust 時未信任專案目錄被自動降級回 `default` |

## 審查結果的格式

審查者先用文字寫說明，最後附一段 ```json 區塊，協調器只讀這一段：

```json
{
  "verdict": "CHANGES_REQUESTED",
  "defects": [
    {"severity": "中", "target": "模型", "model": "axe", "where": "01-overview 中間", "problem": "斧頭看起來像鋤頭"}
  ]
}
```

- `verdict`：`APPROVED` 或 `CHANGES_REQUESTED`
- `defects[].severity`：高／中／低
- `defects[].target`：`遊戲` 或 `模型`（只有遊戲階段的視覺審查者要寫；是 `模型` 時要有 `model`）
- `defects[].where`、`defects[].problem`：位置、問題

格式不對時怎麼處理，見 [rules.md 的停止規則](rules.md#停止規則)。每個角色的完整輸出要求寫在 `agents/` 裡。

## 每個角色各自選模型

在 `flow.config.json` 設定：

```json
"model": null,
"models": {
  "model_dev":    "gemini-2.5-pro",
  "model_visual": "gemini-2.5-flash",
  "model_code":   null,
  "game_dev":     "gemini-2.5-pro",
  "game_visual":  "gemini-2.5-flash",
  "game_code":    "gemini-2.5-flash"
}
```

| 代號 | 角色 |
|---|---|
| `model_dev` | 模型開發者（模型工坊） |
| `model_visual` | 模型視覺審查者 |
| `model_code` | 模型程式審查者（預設關閉，見 `model_reviewers`） |
| `game_dev` | 遊戲開發者 |
| `game_visual` | 遊戲視覺審查者 |
| `game_code` | 遊戲程式審查者 |

查找順序：`models.<代號>` → 沒填（`null`）就用 `model` → 再沒填就用 Gemini CLI 預設。每次呼叫時終端機會印出該角色用的是哪個模型。

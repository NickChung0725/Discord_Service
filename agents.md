# AI Agent 專案開發與維護守則 (agent.md)

## 1. 本地開發虛擬環境設定 (Windows PowerShell)
此專案使用 `uv` 管理獨立虛擬環境，執行任何 Python 或測試指令前請先設定：
```powershell
$env:UV_PROJECT_ENVIRONMENT = "${env:USERPROFILE}\\.venvs\\Discord_Service"
$env:PYTHONIOENCODING = "utf-8"
```

### 禁止呼叫外部 API 與遠端連線（公司管理機環境限制）
當環境變數 `USERPROFILE` 為 `C:\Users\NexCore.be` 時，代表目前處於公司電腦管理機環境（外網僅允許白名單網站通行），**嚴禁執行任何會呼叫外部 API 或發出外網連線的指令與程式**：
* 禁止呼叫任何外部 API（包含但不限於 FinMind、Yahoo Finance、TWSE/TPEX、新聞爬蟲、Gemini / Vertex AI、BigQuery、Google Sheets / GCS、Discord API、GitHub API、台新證券 Nova API 等）。
* 禁止透過 `gcp-vm-ops` Skill（`gcp_vm.ps1` 非 `-DryRun` 模式）或任何 SSH／PuTTY 工具（`plink`、`pscp`、`ssh`、`scp` 等）對外連線至 GCP VM。
* 禁止執行會實際連線外部 API 的手動測試／工具腳本（例如 `scripts/test_batch_api_bigquery.py`、`scripts/test_log.py` 或任何實盤抓取／推播 CLI 指令）。
* 執行 `tests/` 單元測試時，僅允許執行完全離線（所有外部 API / HTTP 請求皆已 Mock）的測試；新增測試時亦須確保不會發起任何真實外網請求。

## 2. 文件長期同步與維護規範 (Documentation Sync Rule)
為了確保使用者隨時清楚目前個人助理具備的所有能力與近期變更，**每當 AI 助理完成以下任一修改時，必須在同一次任務結束前主動同步更新對應文件**：

1. **更新 [`README.md`](/Discord_Service/README.md)（系統現況手冊）**：
   * 新增、修改或移除任何 **自動化排程時間 / 任務**（見「⏰ 助理的一天：自動化排程時間軸」）。
   * 新增、修改或移除任何 **Discord 斜線指令 (Slash Commands)** 或 **CLI 子命令**。
   * 新增或變更 **Google Sheets 工作表 (`SHEET_SCHEMAS`)** 或 **`.env` 環境變數**。
   * 新增或刪除專案頂層 Python 模組或 `deploy/` 服務檔。
2. **更新 [`CHANGELOG.md`](/Discord_Service/CHANGELOG.md)（版本演進日誌）**：
   * 每次完成功能開發、邏輯調整或 Bug 修正後，於 `CHANGELOG.md` 最上方新增或擴充當日版本區塊（標註日期、✨ 新增功能、🔧 優化與修正、涉及之檔案連結）。
3. **更新 [`discord_service_sasd.md`](/Discord_Service/discord_service_sasd.md)（系統架構與設計文件）**：
   * 每次對 **系統架構、模組設計、資料流程或資料結構** 進行修改時，必須同步更新此文件。

## 3. Prompt 與使用者介面文案純淨規範 (No Dev/Conversation Jargon Rule)
為確保 LLM 與終端使用者閱讀的訊息專業、清晰且無內部開發對話痕跡，**所有寫入 AI Prompts、Pydantic `Field(description=...)`、Discord 推播訊息與 Web 戰情室前端 (`web/`) 的可見文案，一律嚴禁出現以下開發／對話內部術語**：
* **版本／規格／方案／路線代號**：如 `v6.5.2`、`v7.0`、`v7.1.0`、`SASD`、`方案 1/2`、`路線 A/B`、`Phase 0~3`、`階段 0/1`。
* **內部管線與開發者代名詞**：如 `4-Agent`、`Agent 1~4`、`AI #1~4`、`Stage 0/1/2`、`State A~D`、`0-Token` / `0 Token`、`ZERO_TOKEN_WATCH`（UI 與報告應改以「持股＋新星聯審」「空手觀望」「純規則觀望模式」等使用者語意呈現）。
* **系統內部排程時刻**：如 `07:30`、`19:00`、`21:30`、`22:00`、`22:45` 等 Cron 觸發時間（應改寫為「盤前」「盤後」「昨夜盤後分析」「次日盤前終審」等業務語意；**真實台股交易時間如 `09:00 開盤`、`08:00~08:45` 不在此限**）。
* **職稱與流程改以業務語言描述**：對 AI 與使用者統稱「基本面審計師」「產業研究總監」「獨立紅軍風控官」「首席投資長（CIO）」「盤前終審官」「投資委員會」。開發文件（`README.md`、`CHANGELOG.md`、`discord_service_sasd.md`）、程式註解／docstring 及內部程式識別字不受此限。

## 4. Commit Message 語言與格式規範 (Traditional Chinese Commit Message Rule)
* 每當 AI 助理為使用者撰寫或執行 `git commit` 訊息時，**必須使用繁體中文撰寫**，且**嚴禁僅以單行簡陋標題帶過**，須比照專案既有歷史紀錄採用「**標題＋空行＋模組條列說明**」格式：
  * **標題行**：可使用類型前綴（如 `feat:`、`fix:`、`refactor:`、`docs:`、`chore:`），簡潔精準點出本次異動的核心目的與主要項目。
  * **內文條列**：空一行後以 `- ` 分點列出各核心變更，每點須標明涉及的檔案或模組名稱（如 `（services/ai_service.py、tests/test_ai_service.py）`），具體交代修改內容、設計動機、關鍵參數／預設值變化，以及補齊的離線測試與同步更新之文件（`README.md`、`CHANGELOG.md`、`discord_service_sasd.md` 等）。
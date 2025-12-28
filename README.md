# sales_service_fastapi — 業務接單（UI/API）＋ Gmail 自動入庫（Pub/Sub）

本專案是「智慧工廠」團專的業務端 MVP：

* **人操作主線**：提供「業務接單介面」與 API（查訂單、確認/拒絕、改優先、產 Packing List）。
* **自動化主線**：Gmail 收到訂單信後，透過 Pub/Sub 通知觸發 ingest，**自動寫入 Google Sheet（SalesInbox）**。

---

## 1) 快速開始（本機）

### 1.1 需求

* Python 3.10+（建議使用專案既有 `.venv`）
* 已建立 Google Cloud 專案、Pub/Sub topic/subscription（pull）
* 已取得：

  * Service Account JSON（給 Sheets / PubSub ADC 用）
  * Gmail OAuth token（`token_gmail.json`）
  * Gmail OAuth client secret（`gmail_oauth_client_secret.json`）

### 1.2 專案結構（重點檔案）

* `app.py`：FastAPI Web 服務主入口（UI/API：orders、action、packinglist、health、gmail watch/push/status）
* `salein.html`：業務接單 UI（`GET /ui` 會讀取並回傳）
* `pubsub_listener.py`：Pub/Sub **pull** listener（背景常駐；收到通知就觸發 ingest 寫入 Sheet）
* `services/gmail_ingest.py`：Gmail 通知處理/解析/去重/寫入（會用到 `.gmail_ingest_state.json`）
* `services/gmail_watch.py`：建立/續約 Gmail watch（搭配 Pub/Sub topic）
* `services/gmail_oauth.py`：Gmail OAuth（建立 Gmail service）
* `sheets_db.py`：`SalesInboxDB`（讀寫 Google Sheet：SalesInbox）
* `core/config_loader.py`：統一讀取 `config.ini` + 相對路徑 resolve 成絕對路徑
* `core/gmail_client.py`：統一建立 Gmail API client（token_json → Gmail service）
* `scripts/legacy/pubsub_worker.py`：已移入 legacy（保留但非主流程）

> 備註：根目錄的 `gmail_ingest.py / gmail_watch.py / gmail_oauth.py` 是 **相容轉接檔（shim）**，讓舊 import 不會炸；新程式碼請優先改用 `services.*`。

### 1.2.1 專案檔案樹（實際，精簡）

```text
sales_service_fastapi/
  app.py
  salein.html
  pubsub_listener.py
  sheets_db.py

  core/
    __init__.py
    config_loader.py
    gmail_client.py

  services/
    __init__.py
    gmail_ingest.py
    gmail_watch.py
    gmail_oauth.py

  scripts/
    init_gmail_oauth.py
    legacy/
      pubsub_worker.py

  config.ini
  requirements.txt
  Dockerfile
  .gitignore
  .gmail_ingest_state.json
  README.md

  # （以下為環境/產出目錄，通常不進 Git）
  secrets/
  output/
  logs/
  .venv/
  .venv-py313/
```

### 1.3 設定檔與機密檔

* `config.ini`：**放根目錄**（不進 Git）
* `secrets/`：所有 json（不進 Git）

> ✅ 推薦：把 `.json` 全部放 `secrets/`，並讓 `config.ini` 用相對路徑，例如 `secrets/token_gmail.json`

---

## 2) 設定（config.ini 範例）

> 下方為範例格式，請以你實際內容為準。

```ini
[sheets]
spreadsheet_id = 你的 spreadsheet id
sheet_name = SalesInbox

[google]
service_account_json = secrets/your-service-account.json

[gmail]
user_id = me
client_secret_json = secrets/gmail_oauth_client_secret.json
token_json = secrets/token_gmail.json
label_name =
# 逗號分隔
subject_keywords = 訂單,下單,下訂單,PO,order

[pubsub]
# pull listener 用
project_id = 你的 GCP project id
subscription_name = projects/xxx/subscriptions/yyy  # 或只填 yyy
# （若你有用 watch endpoint）
topic_name = projects/xxx/topics/yyy

[packinglist]
mode = drive
drive_folder_id = 你的資料夾 id
drive_filename = PACKING LIST.xlsx
template_path = PACKING LIST.xlsx
```

---

## 3) 啟動方式

### 3.1 只看 UI（不跑自動入庫）

> 用於 demo「業務接單介面」

```bash
uvicorn app:app --reload --port 8000
```

開啟：

* UI：`http://127.0.0.1:8000/ui`
* Health：`http://127.0.0.1:8000/api/health`

### 3.2 只跑自動入庫（背景 listener）

> 用於驗證「Gmail / PubSub 通知 → 自動寫入 SalesInbox」

```bash
python pubsub_listener.py
```

### 3.3 完整 demo（推薦）

> 同時展示「新信件入庫」＋「UI 即時可見」

終端機 A：

```bash
uvicorn app:app --reload --port 8000
```

終端機 B：

```bash
python pubsub_listener.py
```

---

## 4) API 端點（實際使用）

### UI

* `GET /ui`：業務接單頁面（讀 `salein.html`）

### 基礎

* `GET /api/health`：健康檢查（含 config、sheets、gmail 狀態摘要）

### 訂單（SalesInbox）

* `GET /api/orders`：取得訂單清單
* `POST /api/action`：更新訂單（confirm / reject / set priority）

### 出貨文件（Packing List）

* `GET /api/packinglist?order_id=...`：產出 Packing List（通常要求訂單已接受）

### Gmail / PubSub（若有啟用）

* `POST /api/gmail/watch`：建立/續約 Gmail watch（需要 config.ini 的 topic_name）
* `GET /api/gmail/status`：查看 ingest/watch 相關狀態
* `POST /api/gmail/push`：Pub/Sub **push** webhook（雲端部署時可用；本機通常用 pull listener）

---

## 5) 架構圖（Mermaid）

### 5.1 全流程（UI + 自動入庫）

```mermaid
flowchart LR
  U[業務/使用者] -->|瀏覽器| UI[salein.html]
  UI -->|GET /api/orders| APP[app.py (FastAPI)]
  UI -->|POST /api/action| APP
  APP -->|讀寫| SHEET[(Google Sheet: SalesInbox)]

  subgraph Auto[Gmail 自動入庫]
    G[Gmail Inbox] -->|Watch 通知| PS[Pub/Sub Topic]
    PS -->|Pull| L[pubsub_listener.py]
    L -->|handle_notification| ING[services/gmail_ingest.py]
    ING -->|寫入| SHEET
  end

  APP -->|GET /api/packinglist| PK[產表流程]
  PK -->|drive/local template| OUT[輸出 Packing List]
```

### 5.2 本機常用啟動組合

```mermaid
flowchart TB
  A[Terminal A] -->|uvicorn app:app --port 8000| APP[FastAPI UI/API]
  B[Terminal B] -->|python pubsub_listener.py| L[Pull Listener]
  APP <--> SHEET[(SalesInbox)]
  L --> SHEET
```

---

## 6) 常見問題（Troubleshooting）

### 6.1 Pub/Sub listener 一直沒收到訊息

* 確認 Gmail watch 有成功建立/續約（可用 `/api/gmail/watch` 或你既有流程）
* 確認 subscription 正確（`projects/.../subscriptions/...`）
* 確認 `GOOGLE_APPLICATION_CREDENTIALS` 指到 service account JSON（或讓程式由 config.ini 自動設定）

### 6.2 JSON 移到 `secrets/` 後找不到

* 確認 `config.ini` 改成相對路徑：`secrets/token_gmail.json`
* `core/config_loader.py` 會以專案根目錄為 base resolve 相對路徑

### 6.3 `.gmail_ingest_state.json` 在根目錄

* 這是 ingest 的「增量狀態檔」：用來記錄上次處理到哪個 historyId（或去重狀態）。
* 通常建議保留在根目錄，並加入 `.gitignore`。

---

## 7) 安全與 Git 建議

### 7.1 必須忽略（不要 commit）

* `config.ini`
* `secrets/*.json`
* `.gmail_ingest_state.json`
* 任何 token / credential / key

### 7.2 建議做法

* `config.ini` 留在根目錄（符合習慣）
* json 統一放 `secrets/`
* 用 `core/config_loader.py` 統一解析路徑（避免工作目錄不同造成讀不到）

---



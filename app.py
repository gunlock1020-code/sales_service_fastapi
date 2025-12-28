from __future__ import annotations

import base64
import configparser
import io
import json
import os
import re
from core.gmail_client import build_gmail_service_from_token
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse

from openpyxl import load_workbook

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from sheets_db import build_sales_inbox_db
from core.config_loader import load_config as load_config_core, get_path

# 如果你專案裡有 gmail 功能（你現在是有的），保 Toggle 式載入
try:
    from services.gmail_watch import GmailWatchConfig, GmailWatchManager
    from services.gmail_ingest import GmailIngestConfig, GmailIngestService
except Exception:
    GmailWatchConfig = None
    GmailWatchManager = None
    GmailIngestConfig = None
    GmailIngestService = None

# =========================
# config.ini loader
# =========================
def load_config() -> tuple[configparser.ConfigParser, str]:
    """
    統一使用 core/config_loader.py 的規則讀取 config.ini，
    並把設定中的路徑（secrets/xxx.json）解析成絕對路徑，避免工作目錄不同造成找不到檔案。
    """
    cfg, config_path, base_dir = load_config_core()

    # 把常用路徑設定轉為絕對路徑（寫回 cfg，後面照舊用 CFG.get(...) 不用改）
    for sec, key in [
        ("google", "service_account_json"),
        ("gmail", "client_secret_json"),
        ("gmail", "token_json"),
        ("packinglist", "template_path"),
    ]:
        p = get_path(cfg, sec, key, base_dir=base_dir, required=False)
        if p:
            cfg.set(sec, key, str(p))

    return cfg, str(config_path)


CFG, CFG_PATH = load_config()

SHEET_ID = CFG.get("sheets", "spreadsheet_id", fallback="").strip()
SHEET_NAME = CFG.get("sheets", "sheet_name", fallback="SalesInbox").strip() or "SalesInbox"
SERVICE_ACCOUNT_JSON = CFG.get("google", "service_account_json", fallback="").strip()

PACKING_MODE = CFG.get("packinglist", "mode", fallback="drive").strip().lower() or "drive"
DRIVE_FOLDER_ID = CFG.get("packinglist", "drive_folder_id", fallback="").strip()
DRIVE_FILENAME = CFG.get("packinglist", "drive_filename", fallback="PACKING LIST.xlsx").strip() or "PACKING LIST.xlsx"
TEMPLATE_PATH = CFG.get("packinglist", "template_path", fallback="").strip()

# Gmail OAuth + Watch + Ingest
GMAIL_CLIENT_SECRET = CFG.get("gmail", "client_secret_json", fallback="").strip()
GMAIL_TOKEN_JSON = CFG.get("gmail", "token_json", fallback="").strip()
GMAIL_USER_ID = CFG.get("gmail", "user_id", fallback="me").strip() or "me"
GMAIL_SUBJECT_KEYWORDS = CFG.get("gmail", "subject_keywords", fallback="訂單,下單,下訂單").strip()
GMAIL_LABEL_NAME = CFG.get("gmail", "label_name", fallback="").strip()
PUBSUB_TOPIC_NAME = CFG.get("pubsub", "topic_name", fallback="").strip()


# =========================
# small helpers
# =========================
def now_tw_string() -> str:
    # demo 用：不硬做 tz database（你的環境都在台灣時區就夠）
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_int(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        if isinstance(v, (int, float)):
            return int(v)
        s = str(v).strip().replace(",", "")
        return int(s) if s else default
    except Exception:
        return default


def parse_ymd(v: Any) -> str:
    """
    把各種日期輸入轉成 YYYY-MM-DD（填到 H9 用）
    """
    if v is None:
        return datetime.now().strftime("%Y-%m-%d")
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    if not s:
        return datetime.now().strftime("%Y-%m-%d")

    # 允許 2025/12/14、2025-12-14、2025.12.14
    m = re.search(r"(\d{4})\D?(\d{1,2})\D?(\d{1,2})", s)
    if m:
        y, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mm:02d}-{dd:02d}"

    return datetime.now().strftime("%Y-%m-%d")


def parse_soid_number(v: Any) -> Optional[int]:
    """
    SoID 可能是 13、"SO013"、"13"… 轉成 int
    """
    if v is None:
        return None
    if isinstance(v, (int, float)):
        n = int(v)
        return n if n > 0 else None
    s = str(v).strip()
    if not s:
        return None
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    n = int(m.group(1))
    return n if n > 0 else None


# =========================
# Drive helper (packing template in cloud)
# =========================
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]


def build_drive_service(service_account_json: str):
    if not service_account_json:
        raise RuntimeError("Missing service_account_json for Drive")
    creds = service_account.Credentials.from_service_account_file(service_account_json, scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def drive_find_file_id(svc, folder_id: str, filename: str) -> str:
    escaped = filename.replace("'", "\\'")
    q = f"'{folder_id}' in parents and name = '{escaped}' and trashed = false"
    res = svc.files().list(q=q, fields="files(id,name)", pageSize=5).execute()
    files = res.get("files", []) or []
    if not files:
        raise FileNotFoundError(f"Drive file not found: {filename} in folder {folder_id}")
    return files[0]["id"]


def drive_download_bytes(svc, file_id: str) -> bytes:
    req = svc.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


def load_packing_template_bytes() -> bytes:
    """
    依 config.ini [packinglist] mode:
    - drive: 從 Drive folder 裡抓 PACKING LIST.xlsx
    - local: 讀本地檔
    """
    if PACKING_MODE == "drive":
        if not DRIVE_FOLDER_ID:
            raise FileNotFoundError("[packinglist] drive_folder_id missing")
        if not DRIVE_FILENAME:
            raise FileNotFoundError("[packinglist] drive_filename missing")
        if not SERVICE_ACCOUNT_JSON:
            raise FileNotFoundError("Missing service account json for Drive (config.ini [google])")

        svc = build_drive_service(SERVICE_ACCOUNT_JSON)
        file_id = drive_find_file_id(svc, DRIVE_FOLDER_ID, DRIVE_FILENAME)
        return drive_download_bytes(svc, file_id)

    # local fallback
    path = TEMPLATE_PATH or str(Path(__file__).with_name("PACKING LIST.xlsx"))
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"PackingList template not found: {p}")
    return p.read_bytes()


# =========================
# Packing list fill (對齊你的正確成品 INV-0003)
# =========================
def safe_set_cell(ws, addr: str, value: Any) -> None:
    """
    避免寫到 merged cell 的非左上角而爆：
    - 如果 addr 落在 merged range 內，會改寫該 range 左上角
    - 否則直接寫 addr
    """
    addr = addr.upper().strip()

    # 先找 addr 是否在任何 merged range
    for rng in ws.merged_cells.ranges:
        if addr in rng:
            tl = rng.coord.split(":")[0]  # top-left
            ws[tl].value = value
            return

    ws[addr].value = value


def build_invoice_and_packing_no(soid_value: Any) -> tuple[str, str, str]:
    """
    依 SoID 產出：
    - invoice_no: INV-0003
    - packing_no: P-0003
    - soid_display: SO0003（你要顯示用）
    """
    n = parse_soid_number(soid_value)
    if not n:
        # 沒 SoID 就給保底字串（避免整個 API 500）
        return "INV-0000", "P-0000", "SO0000"
    return f"INV-{n:04d}", f"P-{n:04d}", f"SO{n:04d}"


def fill_packinglist_xlsx(template_bytes: bytes, order: Dict[str, Any]) -> bytes:
    """
    ✅ 依你提供的「正確成品」對齊填入位置：
    - B9  : INV-xxxx
    - H9  : YYYY-MM-DD
    - D15 : customer_name
    - A22 : P-xxxx
    - B22 : product_name
    - C22 : quantity (number)

    ⚠️ 特別注意：
    - H9:I9 是 merged，所以只能寫 H9（safe_set_cell 會保護）
    """
    wb = load_workbook(io.BytesIO(template_bytes))
    ws = wb["空"] if "空" in wb.sheetnames else wb.active

    # 來源資料
    customer = str(order.get("customer_name") or "").strip()
    product = str(order.get("product_name") or "").strip()
    qty = parse_int(order.get("quantity"), default=0)
    delivery = parse_ymd(order.get("delivery_date"))
    soid_raw = order.get("SoID")

    invoice_no, packing_no, _ = build_invoice_and_packing_no(soid_raw)

    # 寫入（對齊你的正確版）
    safe_set_cell(ws, "B9", invoice_no)     # INVOICE NO
    safe_set_cell(ws, "H9", delivery)       # DATE
    safe_set_cell(ws, "D15", customer)      # TO 右邊的收件人（你成品是 D15）
    safe_set_cell(ws, "A22", packing_no)    # Packing No.
    safe_set_cell(ws, "B22", product)       # Description
    safe_set_cell(ws, "C22", qty)           # Quantity

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =========================
# FastAPI App
# =========================
app = FastAPI(title="Sales Service (FastAPI)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Sheet DB
def _init_sales_db():
    cfg, _config_path, base_dir = load_config_core()

    spreadsheet_id = cfg.get("sheets", "spreadsheet_id", fallback="").strip()
    sheet_name = (cfg.get("sheets", "sheet_name", fallback="SalesInbox") or "SalesInbox").strip() or "SalesInbox"

    # service account 用你現有的 get_path 解析（相對路徑 → 絕對路徑）
    service_account_json = get_path(cfg, "google", "service_account_json", base_dir=base_dir, required=True)

    return build_sales_inbox_db(
        spreadsheet_id=spreadsheet_id,
        sheet_name=sheet_name,
        service_account_json=service_account_json,
    )

db = _init_sales_db()


# Gmail services（可用則啟用）
gmail_svc = None
watch_mgr = None
ingest_svc = None

if GmailWatchManager and GmailWatchConfig and GmailIngestService and GmailIngestConfig:
    if GMAIL_CLIENT_SECRET and GMAIL_TOKEN_JSON:
        # ✅ 統一用 core/gmail_client.py 建立 Gmail service
        gmail_svc = build_gmail_service_from_token(GMAIL_TOKEN_JSON)

        watch_mgr = GmailWatchManager(
            gmail_svc,
            GmailWatchConfig(
                user_id=GMAIL_USER_ID,
                topic_name=PUBSUB_TOPIC_NAME,
                label_name=GMAIL_LABEL_NAME or None,
            ),
        )
        ingest_svc = GmailIngestService(
            gmail_svc,
            db,
            GmailIngestConfig(
                user_id=GMAIL_USER_ID,
                subject_keywords=[x.strip() for x in GMAIL_SUBJECT_KEYWORDS.split(",") if x.strip()],
                label_name=GMAIL_LABEL_NAME or None,
            ),
        )



# =========================
# APIs
# =========================
@app.get("/api/health")
def api_health():
    return {
        "ok": True,
        "now": now_tw_string(),
        "spreadsheet_id": SHEET_ID,
        "sheet_name": SHEET_NAME,
        "config_ini": CFG_PATH,
        "packinglist": {
            "mode": PACKING_MODE,
            "drive_folder_id": DRIVE_FOLDER_ID,
            "drive_filename": DRIVE_FILENAME,
            "template_path": TEMPLATE_PATH or str(Path(__file__).with_name("PACKING LIST.xlsx")),
        },
        "gmail": {
            "enabled": bool(gmail_svc and ingest_svc and watch_mgr),
            "user_id": GMAIL_USER_ID,
            "label_name": GMAIL_LABEL_NAME,
            "subject_keywords": [x.strip() for x in GMAIL_SUBJECT_KEYWORDS.split(",") if x.strip()],
            "topic_name": PUBSUB_TOPIC_NAME,
        },
    }


@app.get("/api/orders")
def api_orders():
    """
    給 UI 用：直接回 SalesInbox 全資料
    """
    try:
        data = db.get_orders()
        return {"ok": True, "count": len(data), "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/action")
async def api_action(req: Request):
    """
    UI 的三個操作：
    - confirm: 接單（寫 status=已接受, SoID=流水號）
    - reject : 拒絕（寫 status=已拒絕, reject_reason）
    - priority: 調整 priority
    """
    try:
        body = await req.json()
        op = str(body.get("op") or "").strip()
        order_id = str(body.get("order_id") or "").strip()

        if not op or not order_id:
            raise HTTPException(status_code=400, detail="Missing op/order_id")

        if op == "confirm":
            soid = db.ensure_soid(order_id)
            db.update_by_order_id(order_id, {"status": "已接受", "updated_at": now_tw_string(), "SoID": soid})
            return {"ok": True, "op": op, "order_id": order_id, "new_status": "已接受", "SoID": soid}

        if op == "reject":
            reason = str(body.get("reason") or "").strip()
            db.update_by_order_id(
                order_id,
                {"status": "已拒絕", "reject_reason": reason, "updated_at": now_tw_string()},
            )
            return {"ok": True, "op": op, "order_id": order_id, "new_status": "已拒絕"}

        if op == "priority":
            priority = str(body.get("priority") or "").strip() or "一般狀態"
            priority = priority.replace(" ", "")
            db.update_by_order_id(order_id, {"priority": priority, "updated_at": now_tw_string()})
            return {"ok": True, "op": op, "order_id": order_id, "priority": priority}

        raise HTTPException(status_code=400, detail=f"Unknown op: {op}")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/packinglist")
def api_packinglist(order_id: str = Query(..., description="SalesInbox.order_id")):
    """
    ✅ 用 Drive 的 PACKING LIST.xlsx 當範本
    ✅ 只允許「已接受」訂單匯出
    ✅ 產出的格式對齊你提供的正確成品 INV-0003
    """
    try:
        order_id = (order_id or "").strip()
        order = db.get_by_order_id(order_id)

        if str(order.get("status") or "").strip() != "已接受":
            raise HTTPException(status_code=400, detail="Order must be accepted before export packinglist")

        template_bytes = load_packing_template_bytes()
        out_bytes = fill_packinglist_xlsx(template_bytes, order)

        # 檔名用 INV-xxxx（對齊你的成品）
        invoice_no, _, _ = build_invoice_and_packing_no(order.get("SoID"))
        soid = str(order.get("SoID") or "").strip() or "NA"
        filename = f"{invoice_no}_PACKING_LIST.xlsx"
        # 清洗成 ASCII 安全檔名
        safe = re.sub(r'[^A-Za-z0-9._-]+', "_", filename)

        return StreamingResponse(
            io.BytesIO(out_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =========================
# Gmail push/watch endpoints (有開 gmail 才可用)
# =========================
@app.post("/api/gmail/push")
async def api_gmail_push(req: Request):
    """
    Pub/Sub push 會 POST：
    { "message": { "data": "base64..." }, "subscription": "..." }
    data -> {"emailAddress":"...","historyId":"..."}
    """
    if not ingest_svc:
        raise HTTPException(status_code=400, detail="Gmail ingest not enabled (check config.ini [gmail])")
    try:
        payload = await req.json()
        msg = payload.get("message") or {}
        data_b64 = msg.get("data") or ""
        if not data_b64:
            return {"ok": True, "ignored": True}

        raw = base64.b64decode(data_b64).decode("utf-8")
        j = json.loads(raw)
        history_id = str(j.get("historyId") or "").strip()
        email_addr = str(j.get("emailAddress") or "").strip()

        res = ingest_svc.handle_notification(history_id=history_id, email_address=email_addr)
        return {"ok": True, "result": res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/gmail/watch")
def api_gmail_watch():
    if not watch_mgr:
        raise HTTPException(status_code=400, detail="Gmail watch not enabled (check config.ini [gmail]/[pubsub])")
    try:
        r = watch_mgr.start_or_renew()
        return {"ok": True, "watch": r}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/gmail/status")
def api_gmail_status():
    if not ingest_svc or not watch_mgr:
        return {"ok": True, "enabled": False}
    return {"ok": True, "enabled": True, "state": ingest_svc.state_snapshot()}


# =========================
# UI
# =========================
@app.get("/ui", response_class=HTMLResponse)
def ui():
    """
    靜態 UI：salein.html 放在 app.py 同層
    """
    p = Path(__file__).with_name("salein.html")
    if not p.exists():
        return HTMLResponse("<h3>salein.html not found</h3>", status_code=404)
    return HTMLResponse(p.read_text(encoding="utf-8"))


# Legacy: keep /?api=health and /?api=orders working
@app.get("/")
def legacy_query(api: str = ""):
    if api == "health":
        return api_health()
    if api == "orders":
        return api_orders()
    raise HTTPException(status_code=404, detail="Unknown api")

# pubsub_listener.py
# ============================================================
# 核心功能
# - 以「Pub/Sub Pull」方式接收 Gmail Watch 推播通知（historyId / email）
# - 收到通知後呼叫 GmailIngestService 做增量 ingest，並寫入 Google Sheet（SalesInbox）
#
# 使用的技術
# - Google Pub/Sub（SubscriberClient.pull / acknowledge）
# - Gmail API（googleapiclient + OAuth token JSON）
# - Google Auth ADC（必要時用 service account JSON 設定 GOOGLE_APPLICATION_CREDENTIALS）
# - Google Sheets（透過 SalesInboxDB 寫入）
# - config.ini（透過 core/config_loader 統一讀取 + 相對路徑解析）
#
# 函式簡述
# - load_app_config(): 讀取 config.ini，取得必填設定並解析 secrets 路徑（token/service account）
# - ensure_adc(): 確保 ADC 可用（必要時設定 GOOGLE_APPLICATION_CREDENTIALS）
# - build_gmail_service(): 由 token_json 建立 Gmail API service（自動 refresh）
# - build_ingest_service(): 組合 DB + GmailIngestService
# - get_subscription_path(): 統一組出 subscription path（支援完整/簡寫）
# - parse_notification(): 解析 Pub/Sub message data 取得 history_id / email
# - pull_loop(): 主 pull 迴圈（失敗重試、批次 ack）
# ============================================================

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple, List

import google.auth
from google.cloud import pubsub_v1

from core.gmail_client import build_gmail_service_from_token
from core.config_loader import load_config as load_config_core, get_str, get_path
from services.gmail_ingest import GmailIngestConfig, GmailIngestService
from sheets_db import build_sales_inbox_db




GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]


@dataclass(frozen=True)
class AppConfig:
    # sheets
    spreadsheet_id: str
    sheet_name: str

    # google auth
    service_account_json: Path

    # gmail
    token_json: Path
    gmail_user_id: str
    subject_keywords: List[str]
    label_name: Optional[str]

    # pubsub
    project_id: str
    subscription_name: str

    # debug/info
    config_path: Path
    base_dir: Path


def _parse_csv_list(s: str) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def load_app_config() -> AppConfig:
    cfg, config_path, base_dir = load_config_core()

    spreadsheet_id = (get_str(cfg, "sheets", "spreadsheet_id", required=True) or "").strip()
    sheet_name = (get_str(cfg, "sheets", "sheet_name", required=False, fallback="SalesInbox") or "SalesInbox").strip()

    sa_json = get_path(cfg, "google", "service_account_json", base_dir=base_dir, required=True)
    token_json = get_path(cfg, "gmail", "token_json", base_dir=base_dir, required=True)

    gmail_user_id = (get_str(cfg, "gmail", "user_id", required=False, fallback="me") or "me").strip()
    subject_keywords_raw = get_str(cfg, "gmail", "subject_keywords", required=False, fallback="") or ""
    subject_keywords = _parse_csv_list(subject_keywords_raw)

    label_name_raw = (get_str(cfg, "gmail", "label_name", required=False, fallback="") or "").strip()
    label_name = label_name_raw or None

    project_id = (get_str(cfg, "pubsub", "project_id", required=True) or "").strip()
    subscription_name = (get_str(cfg, "pubsub", "subscription_name", required=True) or "").strip()

    return AppConfig(
        spreadsheet_id=spreadsheet_id,
        sheet_name=sheet_name,
        service_account_json=sa_json,
        token_json=token_json,
        gmail_user_id=gmail_user_id,
        subject_keywords=subject_keywords,
        label_name=label_name,
        project_id=project_id,
        subscription_name=subscription_name,
        config_path=config_path,
        base_dir=base_dir,
    )


def ensure_adc(service_account_json: Path) -> None:
    """
    若環境未設 GOOGLE_APPLICATION_CREDENTIALS，則使用 config.ini 的 service account json。
    並檢查 ADC 是否可用（google.auth.default）。
    """
    if not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") and service_account_json:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(service_account_json)

    # 檢查 ADC 是否可用（失敗會 raise）
    google.auth.default()


def build_gmail_service(token_json: Path):
    # 兼容舊介面：維持函式名不變，但實作改走共用入口
    return build_gmail_service_from_token(token_json)

def build_ingest_service(app_cfg: AppConfig) -> GmailIngestService:
    db = build_sales_inbox_db(
        spreadsheet_id=app_cfg.spreadsheet_id,
        sheet_name=app_cfg.sheet_name,
        service_account_json=app_cfg.service_account_json,
    )


    gmail_svc = build_gmail_service(app_cfg.token_json)

    return GmailIngestService(
        gmail_svc,
        db,
        GmailIngestConfig(
            user_id=app_cfg.gmail_user_id,
            subject_keywords=app_cfg.subject_keywords,
            label_name=app_cfg.label_name,
        ),
    )


def get_subscription_path(subscriber: pubsub_v1.SubscriberClient, project_id: str, subscription_name: str) -> str:
    if subscription_name.startswith("projects/"):
        return subscription_name
    return subscriber.subscription_path(project_id, subscription_name)


def parse_notification(data_bytes: bytes) -> Tuple[str, str]:
    """
    從 Pub/Sub message.data 解析出 (history_id, email)
    允許資料不完整時回傳空字串（由上層決定如何處理）
    """
    try:
        raw = data_bytes.decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {}

    history_id = str(payload.get("historyId") or payload.get("history_id") or "").strip()
    email = str(payload.get("emailAddress") or payload.get("email") or "").strip()
    return history_id, email


def pull_loop(
    subscriber: pubsub_v1.SubscriberClient,
    sub_path: str,
    ingest: GmailIngestService,
) -> None:
    print("[listener] start pull loop... (Ctrl+C to stop)")

    # 非 streaming：用 pull 迴圈，降低 gRPC/執行緒 crash 風險
    try:
        while True:
            try:
                resp = subscriber.pull(
                    request={"subscription": sub_path, "max_messages": 5},
                    timeout=20,  # Pub/Sub pull 的 timeout
                )
            except Exception:
                time.sleep(0.5)
                continue

            if not resp.received_messages:
                continue

            ack_ids: List[str] = []
            for rm in resp.received_messages:
                ack_ids.append(rm.ack_id)

                history_id, email = parse_notification(rm.message.data)
                print(f"[listener] recv historyId={history_id} email={email}")

                try:
                    out = ingest.handle_notification(history_id=history_id, email_address=email)
                except Exception as e:
                    out = {"email": email, "history_id": history_id, "ingested": [], "errors": [repr(e)]}

                print(f"[listener] ingest result: {out}")

            # 這批處理完就 ack
            try:
                subscriber.acknowledge(request={"subscription": sub_path, "ack_ids": ack_ids})
            except Exception:
                # ack 失敗就略過，Pub/Sub 會重送（我們有去重）
                pass

    except KeyboardInterrupt:
        print("\n[listener] stopped")


def main() -> None:
    app_cfg = load_app_config()
    print(f"[listener] config = {app_cfg.config_path}")

    ensure_adc(app_cfg.service_account_json)

    ingest = build_ingest_service(app_cfg)

    subscriber = pubsub_v1.SubscriberClient()
    sub_path = get_subscription_path(subscriber, app_cfg.project_id, app_cfg.subscription_name)
    print(f"[listener] subscription = {sub_path}")

    pull_loop(subscriber, sub_path, ingest)

if __name__ == "__main__":
    main()

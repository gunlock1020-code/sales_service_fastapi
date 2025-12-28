# core/gmail_client.py
# ============================================================
# 核心功能
# - 統一用「OAuth token_json」建立 Gmail API service
# - 處理 token 過期 refresh（需要 refresh_token）
#
# 使用技術
# - google.oauth2.credentials.Credentials
# - google.auth.transport.requests.Request
# - googleapiclient.discovery.build (Gmail API)
#
# 函式
# - build_gmail_service_from_token(): 由 token_json 建立 Gmail service（共用入口）
# ============================================================

from __future__ import annotations

from pathlib import Path
from typing import Union, Optional

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build


# 預設 scopes（與你原本 pubsub_listener.py 一致）
DEFAULT_GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]


TokenPath = Union[str, Path]


def build_gmail_service_from_token(
    token_json: TokenPath,
    *,
    scopes: Optional[list[str]] = None,
):
    """
    由「已授權的 token JSON」建立 Gmail API service。

    參數
    - token_json: token 檔路徑（str/Path），例如 secrets/token_gmail.json
    - scopes: 可覆蓋 scopes；若未提供則用 DEFAULT_GMAIL_SCOPES

    回傳
    - googleapiclient 的 Gmail service（build("gmail","v1",...)）
    """
    scopes = scopes or DEFAULT_GMAIL_SCOPES

    p = Path(token_json).expanduser() if token_json is not None else None
    token_path = str(p).strip() if p else ""

    if not token_path:
        raise RuntimeError("token_json path is empty")

    creds = Credentials.from_authorized_user_file(token_path, scopes=scopes)

    # token 過期就 refresh（需要 refresh_token）
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

    # build service（不開 discovery cache）
    return build("gmail", "v1", credentials=creds, cache_discovery=False)

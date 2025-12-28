# 相容轉接檔（shim）：實作已搬到 services/；新程式請改用 services.<module>。

"""
Compatibility shim.
Implementation moved to services/gmail_oauth.py
"""
from services.gmail_oauth import GmailOAuthConfig, build_gmail_service

__all__ = ["GmailOAuthConfig", "build_gmail_service"]

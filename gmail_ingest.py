# 相容轉接檔（shim）：實作已搬到 services/；新程式請改用 services.<module>。

"""
Compatibility shim.
Implementation moved to services/gmail_ingest.py
"""
from services.gmail_ingest import GmailIngestConfig, GmailIngestService

__all__ = ["GmailIngestConfig", "GmailIngestService"]

# 相容轉接檔（shim）：實作已搬到 services/；新程式請改用 services.<module>。

"""
Compatibility shim.
Implementation moved to services/gmail_watch.py
"""
from services.gmail_watch import GmailWatchConfig, GmailWatchManager

__all__ = ["GmailWatchConfig", "GmailWatchManager"]

from __future__ import annotations

import base64
import json
import os
import random
import re
import socket
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from googleapiclient.errors import HttpError


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _split_keywords(s: Any) -> List[str]:
    """
    支援 config 傳進來是 str 或 list[str] 兩種情況：
    - str: "訂單,下單,PO"
    - list: ["訂單", "下單", "PO"]
    """
    if s is None:
        return []
    if isinstance(s, (list, tuple)):
        parts = []
        for x in s:
            if x is None:
                continue
            x = str(x).strip()
            if x:
                parts.append(x)
        return parts
    # string
    s = str(s).strip()
    if not s:
        return []
    return [p.strip() for p in re.split(r"[,\s、]+", s) if p.strip()]


def _b64url_decode(data: str) -> str:
    if not data:
        return ""
    # Gmail 用 base64url
    pad = "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(data + pad)
    try:
        return raw.decode("utf-8", errors="replace")
    except Exception:
        return raw.decode(errors="replace")


def _strip_html(html: str) -> str:
    # 很簡易的去 tag（足夠做關鍵字/欄位抽取）
    html = re.sub(r"(?is)<script.*?>.*?</script>", " ", html)
    html = re.sub(r"(?is)<style.*?>.*?</style>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</p\s*>", "\n", html)
    html = re.sub(r"(?is)<.*?>", " ", html)
    html = re.sub(r"[ \t]+", " ", html)
    return html.strip()


@dataclass
class GmailIngestConfig:
    user_id: str = "me"
    subject_keywords: Any = None  # str 或 list 都可
    label_name: str = ""  # 可留空
    state_path: str = ".gmail_ingest_state.json"

    # 只吃 INBOX
    inbox_only: bool = True

    # 排除的系統 labels
    exclude_labels: Tuple[str, ...] = ("SENT", "DRAFT", "TRASH", "SPAM")

    # not_found 的 message 會先暫存，後續再嘗試抓幾次
    pending_max_retries: int = 6
    pending_retry_sleep_sec: float = 0.2


class GmailIngestService:
    def __init__(self, gmail_svc, db, cfg: GmailIngestConfig):
        self.gmail = gmail_svc
        self.db = db
        self.cfg = cfg

        # keywords 轉小寫比對
        self._keywords = [k.lower() for k in _split_keywords(cfg.subject_keywords)]

        self._label_id_cache: Dict[str, str] = {}  # name -> id

    # ----------------------------
    # state
    # ----------------------------
    def _load_state(self) -> Dict[str, Any]:
        p = self.cfg.state_path
        if not p or not os.path.exists(p):
            return {"last_history_id": "", "pending": {}}
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"last_history_id": "", "pending": {}}
            data.setdefault("last_history_id", "")
            data.setdefault("pending", {})
            return data
        except Exception:
            return {"last_history_id": "", "pending": {}}

    def _save_state(self, st: Dict[str, Any]) -> None:
        p = self.cfg.state_path
        if not p:
            return
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)

    def state_snapshot(self) -> Dict[str, Any]:
        return self._load_state()

    # ----------------------------
    # gmail helpers
    # ----------------------------
    def resolve_label_id_by_name(self, label_name: str) -> Optional[str]:
        label_name = (label_name or "").strip()
        if not label_name:
            return None
        if label_name in self._label_id_cache:
            return self._label_id_cache[label_name]

        res = (
            self.gmail.users()
            .labels()
            .list(userId=self.cfg.user_id)
            .execute()
        )
        labels = res.get("labels", []) or []
        for lb in labels:
            if lb.get("name") == label_name:
                lid = lb.get("id")
                if lid:
                    self._label_id_cache[label_name] = lid
                    return lid
        return None

    def _get_header(self, payload: Dict[str, Any], name: str) -> str:
        headers = payload.get("headers", []) or []
        for h in headers:
            if (h.get("name") or "").lower() == name.lower():
                return h.get("value", "") or ""
        return ""

    def _decode_body_text(self, payload: Dict[str, Any]) -> str:
        """
        優先 text/plain，沒有再用 text/html
        """
        def walk(part: Dict[str, Any]) -> Tuple[str, str]:
            mime = (part.get("mimeType") or "").lower()
            body = part.get("body", {}) or {}
            data = body.get("data") or ""
            if data and mime in ("text/plain", "text/html"):
                return mime, _b64url_decode(data)

            for ch in part.get("parts", []) or []:
                m, t = walk(ch)
                if t:
                    return m, t
            return "", ""

        mime, text = walk(payload)
        if not text:
            return ""
        if mime == "text/html":
            return _strip_html(text)
        return text

    def _match_subject_keywords(self, subject: str) -> bool:
        if not self._keywords:
            return True
        s = (subject or "").lower()
        return any(k in s for k in self._keywords)

    # ----------------------------
    # db helpers
    # ----------------------------
    def _db_has_message_id(self, gmail_message_id: str) -> bool:
        if hasattr(self.db, "find_row_index_by_gmail_message_id"):
            idx = self.db.find_row_index_by_gmail_message_id(gmail_message_id)
            return idx >= 0
        # fallback：掃描
        if hasattr(self.db, "get_orders"):
            for it in self.db.get_orders():
                if str(it.get("gmail_message_id", "")).strip() == gmail_message_id:
                    return True
        return False

    def _db_append_order(self, row: Dict[str, Any]) -> None:
        # 依你目前 sheets_db.py：append_order_row
        if hasattr(self.db, "append_order_row"):
            self.db.append_order_row(row)
            return
        # 其他可能名字（保底）
        for name in ("append_order", "append_row", "insert_order", "write_order"):
            if hasattr(self.db, name):
                getattr(self.db, name)(row)
                return
        raise RuntimeError(
            "SalesInboxDB 找不到可用的寫入方法（append_order_row / append_order / append_row / insert_order / write_order）。"
        )

    def _db_next_soid(self) -> int:
        """
        SoID 規則：純流水號（跟信件內容無關）
        回傳「數字流水號」，例如 11
        （顯示成 SO011 交給 Google Sheet 的自訂數字格式）
        """
        max_n = 0
        orders = self.db.get_orders() if hasattr(self.db, "get_orders") else []

        for it in orders:
            v = it.get("SoID", "")
            if v is None:
                continue

            # 1) 若本來就是數字（解法2的狀態）
            if isinstance(v, (int, float)):
                n = int(v)
            else:
                s = str(v).strip()
                if not s:
                    continue
                # 2) 若是文字（例如 SO00009 / SO 9 / 009），抓出數字部分
                m = re.search(r"(\d+)", s)
                if not m:
                    continue
                n = int(m.group(1))

            if n > max_n:
                max_n = n

        return max_n + 1

    # ----------------------------
    # parsing
    # ----------------------------
    def _parse_order_from_email(self, subject: str, body: str) -> Dict[str, Any]:
        """
        這裡只做「盡量抽」：抽不到就留空。
        你之後可以再把格式規範化（例如固定用表單/固定模板）。
        """
        text = f"{subject}\n{body}".strip()

        def pick(patterns: Sequence[str]) -> str:
            for pat in patterns:
                m = re.search(pat, text, flags=re.IGNORECASE)
                if m:
                    return (m.group(1) or "").strip()
            return ""

        customer_name = pick([r"客戶[:：]\s*([^\n\r]+)", r"customer[:：]\s*([^\n\r]+)"])
        product_name = pick([r"(?:品名|產品)[:：]\s*([^\n\r]+)", r"product[:：]\s*([^\n\r]+)"])
        quantity = pick([r"數量[:：]\s*([0-9,]+)", r"qty[:：]\s*([0-9,]+)"])
        delivery_date = pick([r"(?:交期|到貨日|交貨日)[:：]\s*([0-9/\-]+)", r"delivery[:：]\s*([0-9/\-]+)"])

        return {
            "customer_name": customer_name,
            "product_name": product_name,
            "quantity": quantity,
            "delivery_date": delivery_date,
        }

    # ----------------------------
    # gmail message fetch with retry
    # ----------------------------
    def _gmail_get_message_full(self, msg_id: str) -> Dict[str, Any]:
        last_err: Optional[Exception] = None
        for i in range(4):
            try:
                return (
                    self.gmail.users()
                    .messages()
                    .get(userId=self.cfg.user_id, id=msg_id, format="full")
                    .execute()
                )
            except HttpError as e:
                last_err = e
                # 404：直接丟出去給上層判斷 not_found
                try:
                    status = int(getattr(e, "status_code", 0) or e.resp.status)
                except Exception:
                    status = 0
                if status == 404:
                    raise
                # 429/5xx：退避
                if status in (429, 500, 502, 503, 504):
                    time.sleep(0.3 * (2**i))
                    continue
                raise
            except (TimeoutError, socket.timeout, OSError) as e:
                last_err = e
                time.sleep(0.3 * (2**i))
                continue
        if last_err:
            raise last_err
        raise RuntimeError("gmail get message failed")

    # ----------------------------
    # main entry
    # ----------------------------
    def handle_notification(self, history_id: str, email_address: str = "") -> Dict[str, Any]:
        """
        Pub/Sub 通知只會帶 historyId / emailAddress：
        我們用 last_history_id 去 users.history.list 追增量，再抓 messages.get。
        """
        history_id = str(history_id or "").strip()
        st = self._load_state()
        last_h = str(st.get("last_history_id") or "").strip()

        result: Dict[str, Any] = {
            "email": email_address or "",
            "history_id": history_id,
            "start_history_id": last_h or history_id,
            "ingested": [],
            "errors": [],
        }

        if not history_id:
            result["errors"].append("missing_history_id")
            return result

        # 第一次：只記錄，不追舊信（避免一跑就灌一堆歷史信）
        if not last_h:
            st["last_history_id"] = history_id
            self._save_state(st)
            result["start_history_id"] = history_id
            return result

        # 舊的通知就略過
        try:
            if int(history_id) <= int(last_h):
                result["ingested"].append({"skipped": True, "reason": "stale_notification", "id": ""})
                return result
        except Exception:
            pass

        # 先處理 pending（之前 not_found 的）
        pending: Dict[str, Any] = st.get("pending", {}) or {}
        if pending:
            for mid in list(pending.keys()):
                meta = pending.get(mid, {}) or {}
                tries = int(meta.get("tries", 0))
                if tries >= self.cfg.pending_max_retries:
                    pending.pop(mid, None)
                    continue
                try:
                    msg = self._gmail_get_message_full(mid)
                    # 找到了就直接走正常流程（用同一套 ingest）
                    ok = self._ingest_one_message(msg)
                    if ok is not None:
                        result["ingested"].append(ok)
                    pending.pop(mid, None)
                except HttpError as e:
                    # 還是 404：保留，tries+1
                    try:
                        status = int(getattr(e, "status_code", 0) or e.resp.status)
                    except Exception:
                        status = 0
                    if status == 404:
                        pending[mid] = {"tries": tries + 1}
                        result["ingested"].append({"skipped": True, "reason": "pending_still_not_found", "id": mid})
                        time.sleep(self.cfg.pending_retry_sleep_sec)
                        continue
                    # 其他錯誤：記錄一下
                    result["errors"].append(repr(e))
                except Exception as e:
                    result["errors"].append(repr(e))

        st["pending"] = pending

        # 拉 history 增量
        try:
            # 只看 messageAdded + labelAdded 會乾淨一些
            req = self.gmail.users().history().list(
                userId=self.cfg.user_id,
                startHistoryId=last_h,
                historyTypes=["messageAdded", "labelAdded"],
            )
            hist_res = req.execute()
        except Exception as e:
            result["errors"].append(repr(e))
            return result

        histories = hist_res.get("history", []) or []

        msg_ids: Set[str] = set()
        for h in histories:
            for key in ("messagesAdded", "labelsAdded"):
                items = h.get(key, []) or []
                for it in items:
                    m = it.get("message") or {}
                    mid = m.get("id")
                    if mid:
                        msg_ids.add(mid)

        # 逐封抓 full message
        for mid in msg_ids:
            try:
                msg = self._gmail_get_message_full(mid)
            except HttpError as e:
                # 404：加進 pending，下次再試
                try:
                    status = int(getattr(e, "status_code", 0) or e.resp.status)
                except Exception:
                    status = 0
                if status == 404:
                    pending[mid] = {"tries": int(pending.get(mid, {}).get("tries", 0)) + 1}
                    result["ingested"].append({"skipped": True, "reason": "not_found", "id": mid})
                    continue
                result["errors"].append(repr(e))
                continue
            except Exception as e:
                result["errors"].append(repr(e))
                continue

            ok = self._ingest_one_message(msg)
            if ok is not None:
                result["ingested"].append(ok)

        # 更新 last_history_id：用通知的 history_id（或回傳裡的 historyId）
        new_h = str(hist_res.get("historyId") or history_id).strip()
        try:
            st["last_history_id"] = str(max(int(last_h), int(new_h)))
        except Exception:
            st["last_history_id"] = new_h or history_id
        st["pending"] = pending
        self._save_state(st)

        # 回傳
        result["start_history_id"] = last_h
        return result

    def _ingest_one_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        mid = msg.get("id") or ""
        thread_id = msg.get("threadId") or ""
        payload = msg.get("payload") or {}
        label_ids = msg.get("labelIds") or []

        # 只吃 INBOX
        if self.cfg.inbox_only and "INBOX" not in label_ids:
            return {"skipped": True, "reason": "not_in_inbox", "id": mid}

        # 排除 SENT/DRAFT/TRASH/SPAM
        for lb in self.cfg.exclude_labels:
            if lb in label_ids:
                if lb == "SENT":
                    return {"skipped": True, "reason": "sent_copy", "id": mid}
                if lb == "DRAFT":
                    return {"skipped": True, "reason": "draft_copy", "id": mid}
                return {"skipped": True, "reason": f"excluded_{lb.lower()}", "id": mid}

        # 可選：需要特定 label_name 才吃
        label_name = (self.cfg.label_name or "").strip()
        if label_name:
            lid = self.resolve_label_id_by_name(label_name)
            if lid and lid not in label_ids:
                return {"skipped": True, "reason": "not_in_label", "id": mid}

        subject = self._get_header(payload, "Subject")
        if not self._match_subject_keywords(subject):
            return {"skipped": True, "reason": "subject_not_match", "id": mid, "subject": subject or ""}

        # 去重：gmail_message_id 已存在就不再寫
        if mid and self._db_has_message_id(mid):
            return {"skipped": True, "reason": "duplicate_in_db", "id": mid}

        from_ = self._get_header(payload, "From")
        date_ = self._get_header(payload, "Date")
        body = self._decode_body_text(payload)

        parsed = self._parse_order_from_email(subject or "", body or "")

        # 產生 order_id
        now = datetime.now()
        order_id = f"O-{now.strftime('%Y%m%d')}-{random.randrange(16**4):04x}"

        # SoID：純流水號（跟信件內容無關）
        soid = self._db_next_soid()
        print("DEBUG soid=", soid, type(soid))
        message_id = msg.get("id")  # 這個就是你要的
        thread_id = msg.get("threadId")  # 你可以留著其他地方用
        # 1) RFC822 Message-ID（信件標頭）
        rfc822_id = self._get_header(payload, "Message-ID") or self._get_header(payload, "Message-Id")
        rfc822_id = (rfc822_id or "").strip()

        # 2) 產生「精準定位」連結：用 rfc822msgid 搜尋
        if rfc822_id:
            if not rfc822_id.startswith("<"):
                rfc822_id = f"<{rfc822_id}>"
            q = f"rfc822msgid:{rfc822_id}"
            source_url = "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote(q, safe="")
        else:
            # 沒拿到 Message-ID 才退回你原本的方式
            source_url = f"https://mail.google.com/mail/u/0/#all/{mid}" if mid else "https://mail.google.com/mail/u/0/#all"

        row = {
            "order_id": order_id,
            "status": "待確認",
            "priority": "一般狀態",
            "customer_name": parsed.get("customer_name", ""),
            "product_name": parsed.get("product_name", ""),
            "quantity": parsed.get("quantity", ""),
            "delivery_date": parsed.get("delivery_date", ""),
            "source_label": (label_name or "GMAIL"),
            "source_url": source_url,
            "reject_reason": "",
            "updated_at": _now_iso(),
            "gmail_message_id": mid,
            "gmail_thread_id": thread_id,
            "received_at": date_ or _now_iso(),
            "SoID": soid,
            "packing_status": "",
            "packing_list_file_id": "",
            "packing_list_url": "",
            "packing_list_generated_at": "",
            "last_error": "",
        }
        print("DEBUG source_url=", source_url)
        try:
            self._db_append_order(row)
        except Exception as e:
            return {"skipped": True, "reason": "db_write_error", "id": mid, "error": str(e)}

        return {
            "ok": True,
            "order_id": order_id,
            "gmail_message_id": mid,
            "subject": subject or "",
            "from": from_ or "",
            "date": date_ or "",
            "SoID": soid,
        }

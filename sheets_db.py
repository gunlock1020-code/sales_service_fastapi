from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from pathlib import Path
from typing import Union
from google.oauth2 import service_account
from googleapiclient.discovery import build

# =======================
# Google Sheets DB (SalesInbox)
# =======================

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

DEFAULT_HEADERS = [
    "order_id",
    "status",
    "priority",
    "customer_name",
    "product_name",
    "quantity",
    "delivery_date",
    "source_label",
    "source_url",
    "reject_reason",
    "updated_at",
    "gmail_message_id",
    "gmail_thread_id",
    "received_at",
    "SoID",
    "packing_status",
    "packing_list_file_id",
    "packing_list_url",
    "packing_list_generated_at",
    "last_error",
]


def _col_to_a1(col_1_based: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA ..."""
    s = ""
    n = col_1_based
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _parse_soid_number(v: Any) -> Optional[int]:
    """
    SoID 可能長這樣：
    - 13 (int)
    - "SO013"（格式化後讀出來）
    - "013"
    - "SO00013"
    回傳純數字（int），解析不到回 None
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


class SalesInboxDB:
    """
    Google Sheet (SalesInbox) DB。
    假設第 1 列是 header，後面每列是一筆訂單。
    """

    def __init__(self, spreadsheet_id: str, sheet_name: str, service_account_json: str):
        spreadsheet_id = (spreadsheet_id or "").strip()
        sheet_name = (sheet_name or "").strip()
        service_account_json = (service_account_json or "").strip()

        if not spreadsheet_id:
            raise RuntimeError("Missing sheets.spreadsheet_id in config.ini [sheets]")
        if not sheet_name:
            raise RuntimeError("Missing sheets.sheet_name in config.ini [sheets]")
        if not service_account_json:
            raise RuntimeError("Missing google.service_account_json in config.ini [google]")

        self.spreadsheet_id = spreadsheet_id
        self.sheet_name = sheet_name
        self.service_account_json = service_account_json

        creds = service_account.Credentials.from_service_account_file(service_account_json, scopes=SHEETS_SCOPES)
        self.svc = build("sheets", "v4", credentials=creds, cache_discovery=False)

    # -----------------------
    # low-level helpers
    # -----------------------
    def _get_values(self, a1_range: str) -> List[List[Any]]:
        res = self.svc.spreadsheets().values().get(spreadsheetId=self.spreadsheet_id, range=a1_range).execute()
        return res.get("values", []) or []

    def _update_values(self, a1_range: str, values: List[List[Any]]) -> None:
        self.svc.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=a1_range,
            valueInputOption="USER_ENTERED",
            body={"values": values},
        ).execute()

    def _append_values(self, a1_range: str, values: List[List[Any]]) -> None:
        self.svc.spreadsheets().values().append(
            spreadsheetId=self.spreadsheet_id,
            range=a1_range,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": values},
        ).execute()

    def _ensure_header(self) -> List[str]:
        """
        讀 header；若表是空的就寫入 DEFAULT_HEADERS；
        若缺欄位就補在最後（避免你們表有自訂欄位）
        """
        values = self._get_values(f"{self.sheet_name}!1:1")
        if not values or not values[0]:
            self._update_values(f"{self.sheet_name}!A1", [DEFAULT_HEADERS])
            return list(DEFAULT_HEADERS)

        header = [str(x).strip() for x in values[0] if str(x).strip() != ""]
        if not header:
            self._update_values(f"{self.sheet_name}!A1", [DEFAULT_HEADERS])
            return list(DEFAULT_HEADERS)

        missing = [h for h in DEFAULT_HEADERS if h not in header]
        if missing:
            new_header = header + missing
            self._update_values(f"{self.sheet_name}!A1", [new_header])
            return new_header

        return header

    def _read_all(self) -> Tuple[List[str], List[List[Any]]]:
        values = self._get_values(f"{self.sheet_name}!A1:ZZ")
        if not values:
            header = self._ensure_header()
            return header, []
        header = [str(x).strip() for x in (values[0] or [])]
        rows = values[1:] if len(values) > 1 else []
        return header, rows

    # -----------------------
    # public APIs (給 app.py / gmail_ingest.py 用)
    # -----------------------
    def get_orders(self) -> List[Dict[str, Any]]:
        header, rows = self._read_all()
        out: List[Dict[str, Any]] = []

        for r in rows:
            if not r:
                continue
            item: Dict[str, Any] = {}
            for i, h in enumerate(header):
                item[h] = r[i] if i < len(r) else ""

            # 跳過完全空白列
            if any(str(v).strip() for v in item.values()):
                out.append(item)

        return out

    # aliases（避免你其他地方叫不同名字）
    list_orders = get_orders
    fetch_orders = get_orders

    def append_order_row(self, row: Dict[str, Any]) -> None:
        header = self._ensure_header()
        values = [row.get(h, "") for h in header]
        self._append_values(f"{self.sheet_name}!A1", [values])

    def find_row_index_by_order_id(self, order_id: str) -> int:
        header, rows = self._read_all()
        if "order_id" not in header:
            return -1
        idx = header.index("order_id")
        target = (order_id or "").strip()
        if not target:
            return -1
        for i, r in enumerate(rows):
            v = r[idx] if idx < len(r) else ""
            if str(v).strip() == target:
                return i  # 0-based，不含 header
        return -1

    def find_row_index_by_gmail_message_id(self, gmail_message_id: str) -> int:
        header, rows = self._read_all()
        if "gmail_message_id" not in header:
            return -1
        idx = header.index("gmail_message_id")
        target = (gmail_message_id or "").strip()
        if not target:
            return -1
        for i, r in enumerate(rows):
            v = r[idx] if idx < len(r) else ""
            if str(v).strip() == target:
                return i  # 0-based，不含 header
        return -1

    def update_order_fields(self, order_id: str, fields: Dict[str, Any]) -> None:
        """
        以 order_id 找到那一列，把 fields patch 上去（整列更新，避免多次 API call）
        """
        header, rows = self._read_all()
        ridx = self.find_row_index_by_order_id(order_id)
        if ridx < 0:
            raise RuntimeError(f"order_id not found: {order_id}")

        # sheet row number: header=1, first data row=2
        sheet_row = ridx + 2

        current = rows[ridx] if ridx < len(rows) else []
        full = [current[i] if i < len(current) else "" for i in range(len(header))]

        for k, v in (fields or {}).items():
            if k in header:
                full[header.index(k)] = v

        end_col = _col_to_a1(len(header))
        self._update_values(f"{self.sheet_name}!A{sheet_row}:{end_col}{sheet_row}", [full])

    # -----------------------
    # wrappers (讓 app.py 用直覺名字)
    # -----------------------
    def get_by_order_id(self, order_id: str) -> Dict[str, Any]:
        target = (order_id or "").strip()
        if not target:
            raise RuntimeError("order_id is empty")
        for it in self.get_orders():
            if str(it.get("order_id", "")).strip() == target:
                return it
        raise RuntimeError(f"order_id not found: {target}")

    def update_by_order_id(self, order_id: str, fields: Dict[str, Any]) -> None:
        return self.update_order_fields(order_id, fields)

    def ensure_soid(self, order_id: str) -> int:
        """
        回傳「數字 SoID」：
        - 該筆已有 SoID：回傳其數字化值
        - 沒有：回傳全表最大 SoID + 1
        注意：這裡不直接寫回表，寫回由 app.py 的 confirm 來做
        """
        order = self.get_by_order_id(order_id)
        n0 = _parse_soid_number(order.get("SoID"))
        if n0:
            return n0

        max_n = 0
        for it in self.get_orders():
            n = _parse_soid_number(it.get("SoID"))
            if n and n > max_n:
                max_n = n
        return max_n + 1

# -----------------------
# module-level helper
# -----------------------
PathLike = Union[str, Path]

def build_sales_inbox_db(
    spreadsheet_id: str,
    sheet_name: str,
    service_account_json: PathLike,
) -> "SalesInboxDB":
    """
    統一建立 SalesInboxDB（避免各入口檔重複寫初始化）。
    """
    sa = str(Path(service_account_json).expanduser())
    return SalesInboxDB(
        spreadsheet_id=spreadsheet_id,
        sheet_name=sheet_name,
        service_account_json=sa,
    )
    
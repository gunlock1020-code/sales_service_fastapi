from dataclasses import dataclass
from typing import Optional, List


@dataclass
class GmailWatchConfig:
    user_id: str
    topic_name: str
    label_name: Optional[str] = None   # 你寫 SF_ORDER_INBOX 這種名稱
    label_ids: Optional[List[str]] = None  # 也可直接給 labelId
    label_filter_action: str = "include"    # include/exclude (先保留)


class GmailWatchManager:
    def __init__(self, gmail_svc, cfg: GmailWatchConfig):
        self.gmail = gmail_svc
        self.cfg = cfg

    def resolve_label_id_by_name(self, label_name: str) -> Optional[str]:
        if not label_name:
            return None
        res = self.gmail.users().labels().list(userId=self.cfg.user_id).execute()
        for lb in res.get("labels", []):
            if lb.get("name") == label_name:
                return lb.get("id")
        return None

    def start_or_renew(self) -> dict:
        if not self.cfg.topic_name:
            raise RuntimeError("Missing pubsub topic_name (config.ini [pubsub])")

        label_ids = self.cfg.label_ids or []
        if (not label_ids) and self.cfg.label_name:
            lid = self.resolve_label_id_by_name(self.cfg.label_name)
            if lid:
                label_ids = [lid]

        body = {"topicName": self.cfg.topic_name}
        if label_ids:
            body["labelIds"] = label_ids

        resp = self.gmail.users().watch(userId=self.cfg.user_id, body=body).execute()
        # resp includes historyId + expiration
        return resp

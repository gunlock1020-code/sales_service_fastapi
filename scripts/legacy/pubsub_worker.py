# DEPRECATED (unfinished): phase-test script, not used in current flow (use pubsub_listener.py instead)

import json
import time
import configparser
from google.cloud import pubsub_v1

# 你現有的 ingest
from gmail_oauth import build_gmail_service_from_token  # 依你專案實際函式名調整
from sheets_db import SheetsDB  # 依你專案實際 DB 類別調整
from gmail_ingest import GmailIngestService, GmailIngestConfig


def main():
    cfgp = configparser.ConfigParser()
    cfgp.read("config.ini")

    topic_name = cfgp.get("pubsub", "topic_name")  # projects/<pid>/topics/<topic>
    project_id = topic_name.split("/")[1]
    topic_id = topic_name.split("/")[-1]
    sub_id = f"{topic_id}-sub"  # 你目前 subscription 就是 gmail-order-topic-sub

    subscription_path = f"projects/{project_id}/subscriptions/{sub_id}"
    print("SUB:", subscription_path)

    # Pub/Sub subscriber
    sub = pubsub_v1.SubscriberClient()

    # Gmail + DB
    token = cfgp.get("gmail", "token_json")
    user_id = cfgp.get("gmail", "user_id", fallback="me")
    subject_keywords = [s.strip() for s in cfgp.get("gmail", "subject_keywords", fallback="").split(",") if s.strip()]
    label_name = cfgp.get("gmail", "label_name", fallback="").strip() or None

    gmail = build_gmail_service_from_token(token_json=token)  # 你若函式不同我再幫你對齊
    db = SheetsDB.from_config(cfgp)  # 你若不是這樣初始化我再幫你對齊

    ingest_cfg = GmailIngestConfig(user_id=user_id, subject_keywords=subject_keywords, label_name=label_name)
    ingest = GmailIngestService(gmail, db, ingest_cfg)

    print("Worker started. Pulling messages...")

    while True:
        response = sub.pull(request={"subscription": subscription_path, "max_messages": 5}, timeout=10)
        if not response.received_messages:
            time.sleep(2)
            continue

        ack_ids = []
        for rm in response.received_messages:
            ack_ids.append(rm.ack_id)
            data = rm.message.data.decode("utf-8", errors="ignore")
            try:
                payload = json.loads(data)
            except Exception:
                payload = {"raw": data}

            print("PUSH:", payload)

            # ✅ 收到推播就做一次 ingest（簡單粗暴版）
            # 你後續可以用 historyId 做增量，但 MVP 先整批掃最近信即可
            ingest.run_once()  # 你若沒有 run_once，我再幫你補一個入口

        sub.acknowledge(request={"subscription": subscription_path, "ack_ids": ack_ids})


if __name__ == "__main__":
    main()

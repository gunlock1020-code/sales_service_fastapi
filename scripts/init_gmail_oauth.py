import argparse
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--client-secret", required=True, help="path to oauth client secret json")
    ap.add_argument("--token", required=True, help="output token json path")
    args = ap.parse_args()

    flow = InstalledAppFlow.from_client_secrets_file(args.client_secret, SCOPES)
    creds = flow.run_local_server(port=0)
    with open(args.token, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    print("OK token saved:", args.token)


# ----------------------------
# Runtime helper for app.py
# ----------------------------
from dataclasses import dataclass
from typing import List, Optional

DEFAULT_GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

@dataclass
class GmailOAuthConfig:
    client_secret_json: str
    token_json: str
    user_id: str = "me"
    scopes: Optional[List[str]] = None

def build_gmail_service(cfg: GmailOAuthConfig):
    """
    給 FastAPI runtime 用：用 token_json 直接建立 Gmail API client。
    """
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    scopes = cfg.scopes or DEFAULT_GMAIL_SCOPES
    creds = Credentials.from_authorized_user_file(cfg.token_json, scopes=scopes)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


if __name__ == "__main__":
    main()

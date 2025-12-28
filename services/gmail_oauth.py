from dataclasses import dataclass
from typing import Optional

from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials


@dataclass
class GmailOAuthConfig:
    client_secret_json: str
    token_json: str
    user_id: str = "me"


GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]


def build_gmail_service(cfg: GmailOAuthConfig):
    creds = Credentials.from_authorized_user_file(cfg.token_json, scopes=GMAIL_SCOPES)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)

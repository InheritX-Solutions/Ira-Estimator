"""Google Chat authentication, attachment transfer, and message delivery."""

import json
import re
from io import BytesIO
from urllib.parse import quote

from .config import settings

CHAT_ISSUER = "chat@system.gserviceaccount.com"
CHAT_BOT_SCOPE = "https://www.googleapis.com/auth/chat.bot"
CHAT_UPLOAD_SCOPE = "https://www.googleapis.com/auth/chat.messages.create"


class GoogleChatError(RuntimeError):
    """Google Chat or Drive credentials/API operation failed safely."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def service_credentials(scopes: list[str], *, for_upload: bool = False):
    from google.oauth2 import service_account

    try:
        if settings.google_chat_service_account_json:
            info = json.loads(settings.google_chat_service_account_json)
            credentials = service_account.Credentials.from_service_account_info(info, scopes=scopes)
        elif settings.google_application_credentials:
            credentials = service_account.Credentials.from_service_account_file(
                settings.google_application_credentials, scopes=scopes
            )
        else:
            raise GoogleChatError("Configure Google Chat service-account credentials.")
    except GoogleChatError:
        raise
    except (ValueError, OSError) as exc:
        raise GoogleChatError(
            "Could not load configured Google service-account credentials."
        ) from exc
    if for_upload:
        if not settings.google_chat_impersonated_user:
            raise GoogleChatError(
                "Google Chat file upload requires a delegated Workspace user; configure "
                "GOOGLE_CHAT_IMPERSONATED_USER and domain-wide delegation."
            )
        credentials = credentials.with_subject(settings.google_chat_impersonated_user)
    return credentials


def upload_chat_attachment(space_name: str, filename: str, content: bytes) -> dict:
    """Upload a workbook using the user-authenticated scope Chat requires for media."""
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseUpload

    credentials = service_credentials([CHAT_UPLOAD_SCOPE], for_upload=True)
    chat = build("chat", "v1", credentials=credentials, cache_discovery=False)
    media = MediaIoBaseUpload(
        BytesIO(content),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        resumable=False,
    )
    try:
        return (
            chat.media()
            .upload(parent=space_name, body={"filename": filename}, media_body=media)
            .execute()
        )
    except Exception as exc:
        raise GoogleChatError("Google Chat could not upload the completed workbook.") from exc


def send_chat_message(
    space_name: str,
    message: dict,
    *,
    request_id: str,
    thread_name: str = "",
) -> dict:
    """Create an idempotent Chat app message with ``chat.bot`` authentication."""
    from googleapiclient.discovery import build

    if not space_name.startswith("spaces/"):
        raise GoogleChatError("The Google Chat event did not include a valid space.")
    credentials = service_credentials([CHAT_BOT_SCOPE])
    chat = build("chat", "v1", credentials=credentials, cache_discovery=False)
    body = dict(message)
    if thread_name:
        body["thread"] = {"name": thread_name}
    try:
        return (
            chat.spaces()
            .messages()
            .create(parent=space_name, body=body, requestId=request_id)
            .execute(num_retries=2)
        )
    except Exception as exc:
        raise GoogleChatError("Google Chat could not deliver the completed response.") from exc


def update_chat_message_cards(message_name: str, message: dict) -> dict:
    """Patch cards on a message created by this Chat app."""
    from googleapiclient.discovery import build

    if not message_name.startswith("spaces/") or "/messages/" not in message_name:
        raise GoogleChatError("Google Chat did not return a valid message resource name.")
    credentials = service_credentials([CHAT_BOT_SCOPE])
    chat = build("chat", "v1", credentials=credentials, cache_discovery=False)
    body = {"cardsV2": message.get("cardsV2", [])}
    if not body["cardsV2"]:
        raise GoogleChatError("A replacement Google Chat card is required.")
    try:
        return (
            chat.spaces()
            .messages()
            .patch(
                name=message_name,
                updateMask="cardsV2",
                body={"name": message_name, **body},
            )
            .execute(num_retries=2)
        )
    except Exception as exc:
        status_code = getattr(getattr(exc, "resp", None), "status", None)
        raise GoogleChatError(
            "Google Chat could not update the processing card.", status_code=status_code
        ) from exc


_GREETINGS = {
    "hi",
    "hii",
    "hiii",
    "hello",
    "hey",
    "heyy",
    "howdy",
    "hola",
    "namaste",
    "greetings",
    "good morning",
    "good afternoon",
    "good evening",
}


def is_simple_greeting(event: dict) -> bool:
    """Identify greetings locally so they never reach analysis or an AI provider."""
    message = event.get("message") or {}
    if message.get("attachment"):
        return False
    text = str(message.get("argumentText") or message.get("text") or "")
    text = re.sub(r"<users/[^>]+>", " ", text, flags=re.IGNORECASE)
    words = re.sub(r"[^\w]+", " ", text.casefold()).split()
    while words and words[0] in {"estimator", "bot"}:
        words.pop(0)
    while words and words[-1] in {"estimator", "bot", "there"}:
        words.pop()
    return " ".join(words) in _GREETINGS


def send_chat_attachment_message(
    space_name: str,
    attachment_reference: dict,
    text: str,
    *,
    request_id: str,
    thread_name: str = "",
) -> dict:
    """Attach uploaded media; Chat requires user-authenticated message creation here."""
    from googleapiclient.discovery import build

    credentials = service_credentials([CHAT_UPLOAD_SCOPE], for_upload=True)
    chat = build("chat", "v1", credentials=credentials, cache_discovery=False)
    attachment = attachment_reference.get("attachmentDataRef", attachment_reference)
    body = {"text": text, "attachment": [attachment]}
    if thread_name:
        body["thread"] = {"name": thread_name}
    try:
        return (
            chat.spaces()
            .messages()
            .create(parent=space_name, body=body, requestId=request_id)
            .execute(num_retries=2)
        )
    except Exception as exc:
        raise GoogleChatError("Google Chat could not deliver the workbook attachment.") from exc


def download_chat_attachment(resource_name: str) -> bytes:
    from google.auth.transport.requests import AuthorizedSession

    credentials = service_credentials([CHAT_BOT_SCOPE])
    encoded = quote(resource_name, safe="/")
    try:
        with AuthorizedSession(credentials) as session:
            response = session.get(
                f"https://chat.googleapis.com/v1/media/{encoded}?alt=media",
                timeout=30,
                stream=True,
            )
            response.raise_for_status()
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > settings.max_upload_mb * 1024 * 1024:
                    raise ValueError("Chat attachment exceeds configured upload limit")
                chunks.append(chunk)
            return b"".join(chunks)
    except ValueError:
        raise
    except Exception as exc:
        raise GoogleChatError("Google Chat could not download the uploaded attachment.") from exc


def validate_event_token(token: str | None) -> bool:
    if not settings.google_chat_verify_jwt:
        return settings.app_env != "production"
    audience = settings.google_chat_audience or settings.google_chat_project_number
    if not token or not audience:
        return False
    try:
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token

        request = Request()
        if audience.isdigit():
            certs_url = (
                "https://www.googleapis.com/service_accounts/v1/metadata/x509/" + CHAT_ISSUER
            )
            claims = id_token.verify_token(token, request, audience, certs_url=certs_url)
            return claims.get("iss") == CHAT_ISSUER and str(claims.get("aud")) == audience
        claims = id_token.verify_oauth2_token(token, request, audience)
        return claims.get("email") == CHAT_ISSUER and claims.get("email_verified") is True
    except (ValueError, KeyError, GoogleAuthError):
        return False


def authorize_event(event: dict) -> bool:
    allowed_domains = {
        value.strip().casefold()
        for value in settings.allowed_workspace_domains.split(",")
        if value.strip()
    }
    allowed_spaces = {
        value.strip() for value in settings.allowed_chat_spaces.split(",") if value.strip()
    }
    message = event.get("message", {})
    user = event.get("user") or message.get("sender") or {}
    email = str(user.get("email", "")).casefold()
    space_name = str((event.get("space") or {}).get("name", ""))
    if allowed_domains and ("@" not in email or email.rsplit("@", 1)[1] not in allowed_domains):
        return False
    return not allowed_spaces or space_name in allowed_spaces

"""HTTP entry points: Google Chat, the protected estimate API and sheet downloads.

A Google Chat request is saved as a job before Chat gets its reply, so it
survives restarts. Background workers estimate each job once, post one
processing card, and replace it with the result. A retried job reuses the
saved estimate and card, so nothing is estimated or posted twice.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Annotated
from zipfile import BadZipFile

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from . import database, downloads
from .analyzer import AnalysisError, AnalysisInputTooLarge, InsufficientRequirements
from .chat import (
    GoogleChatError,
    authorize_event,
    download_chat_attachment,
    is_simple_greeting,
    send_chat_message,
    update_chat_message_cards,
    validate_event_token,
)
from .chat_cards import error_card, estimate_card, processing_card, space_files_card, welcome_card
from .config import settings
from .documents import extract, fetch_google_link, google_links
from .engine import Outcome, estimate_input, estimate_requirements
from .google_writers import update_google_doc_efforts, update_google_sheet
from .models import Estimate
from .preview import render_preview_html
from .space_discovery import (
    compute_requirements_hash,
    discover_space_documents,
    get_drive_version,
    is_discovery_trigger,
)

CLEANUP_INTERVAL_SECONDS = 60 * 60
IDLE_POLL_SECONDS = 5
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SUPPORTED_FILES = {".txt", ".md", ".pdf", ".docx", ".xlsx", ".csv"}
RECALCULATE = re.compile(r"\b(recalculate|overwrite existing (estimates|hours))\b", re.IGNORECASE)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(__name__)
for _name in ("uvicorn.access", "uvicorn.error", "httpx"):
    logging.getLogger(_name).addFilter(downloads.RedactDownloadTokens())

_work_available = asyncio.Event()


class InputError(ValueError):
    """The request cannot be estimated as sent; retrying would not help."""


# --------------------------------------------------------------------------- app


async def _cleanup_expired_downloads() -> None:
    """Delete expired files hourly; estimation history is not touched."""
    while True:
        try:
            removed = await asyncio.to_thread(database.delete_expired_downloads, datetime.now(UTC))
            if removed:
                log.info("Deleted expired downloads count=%d", removed)
        except (RuntimeError, SQLAlchemyError) as exc:
            log.warning("Expired download cleanup failed error_type=%s", type(exc).__name__)
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    database.initialize()
    tasks = [asyncio.create_task(_cleanup_expired_downloads())]
    if database.available():
        tasks += [asyncio.create_task(_worker(n)) for n in range(settings.job_workers)]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        database.close_database()


app = FastAPI(
    title="Ira",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.enable_api_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.enable_api_docs else None,
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


@app.get("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}


# --------------------------------------------------------------------------- estimate API


def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    """The HTTP API is off unless API_KEY is set, and then needs that key."""
    if not settings.api_key:
        raise HTTPException(404, "Not Found")
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(401, "A valid X-API-Key header is required.")


class EstimateRequest(BaseModel):
    requirements: str


def _api_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AnalysisInputTooLarge):
        return HTTPException(413, str(exc))
    if isinstance(exc, (InsufficientRequirements, ValueError, OSError, BadZipFile)):
        return HTTPException(422, str(exc) or "The file could not be read.")
    if isinstance(exc, InvalidFileException):
        return HTTPException(422, "The file is not a valid Excel workbook.")
    return HTTPException(503, str(exc))


API_ERRORS = (AnalysisError, ValueError, OSError, BadZipFile, InvalidFileException)


def _estimate_id(channel: str, key: str | None, payload: bytes) -> str:
    if not key:
        return str(uuid.uuid4())
    if len(key) > 200 or any(ord(character) < 32 for character in key):
        raise HTTPException(400, "Idempotency-Key must be at most 200 printable characters")
    digest = hashlib.sha256(payload).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{channel}:{key}:{digest}"))


async def _save(estimate: Estimate, estimate_id: str, channel: str) -> None:
    try:
        await asyncio.to_thread(
            database.persist,
            estimate_id,
            estimate.project_name,
            estimate.model_dump_json(),
            channel,
        )
    except (RuntimeError, SQLAlchemyError) as exc:
        log.error("Estimate persistence failed error_type=%s", type(exc).__name__)
        raise HTTPException(
            503, "The estimate could not be saved; no result was returned."
        ) from exc


@app.post("/estimate", dependencies=[Depends(require_api_key)])
async def estimate_text(
    request: EstimateRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    estimate_id = _estimate_id("api-text", idempotency_key, request.requirements.encode())
    if idempotency_key and database.available():
        saved = await asyncio.to_thread(database.load_estimate, estimate_id)
        if saved is not None:  # A repeated request gets the original estimate.
            return {"estimate_id": estimate_id, "estimate": Estimate.model_validate_json(saved)}
    try:
        outcome = await estimate_requirements(request.requirements)
    except API_ERRORS as exc:
        raise _api_error(exc) from exc
    await _save(outcome.estimate, estimate_id, "api")
    return {"estimate_id": estimate_id, "estimate": outcome.estimate}


@app.post("/estimate/upload", dependencies=[Depends(require_api_key)])
async def estimate_upload(
    file: Annotated[UploadFile, File()],
    recalculate: bool = False,
    refresh: bool = False,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    limit = settings.max_upload_mb * 1024 * 1024
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, "The file exceeds the configured upload limit.")
    filename = file.filename or "upload"
    if Path(filename).suffix.lower() not in SUPPORTED_FILES:
        raise HTTPException(415, "Unsupported file type.")
    try:
        if filename.lower().endswith((".xlsx", ".docx")):
            outcome = await estimate_input(
                "", (filename, content), recalculate=recalculate, refresh=refresh
            )
        else:
            outcome = await estimate_requirements(await extract(filename, content), refresh=refresh)
    except API_ERRORS as exc:
        raise _api_error(exc) from exc
    estimate = outcome.estimate
    estimate_id = _estimate_id(f"api-file:{int(recalculate)}", idempotency_key, content)
    await _save(estimate, estimate_id, "api")
    if outcome.workbook is None:
        return {"estimate_id": estimate_id, "estimate": estimate}
    return Response(
        outcome.workbook,
        media_type=downloads.media_type(outcome.filename),
        headers={
            "Content-Disposition": downloads.content_disposition(outcome.filename),
            "X-Estimate-Id": estimate_id,
            "X-Grand-Total-Hours": str(estimate.grand_total_hours),
            "X-Development-Hours": str(estimate.development_hours),
            "X-Supporting-Hours": str(sum(estimate.supporting.values())),
            "X-Sheet-Formulas": "verified" if outcome.verified else "unverified",
            "X-Analysis-Cache": outcome.cache,
        },
    )


# --------------------------------------------------------------------------- downloads


def _page(status: int, title: str, message: str) -> HTMLResponse:
    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{escape(title)}</title><body style='font-family:sans-serif;max-width:36em;"
        f"margin:4em auto;padding:0 1em'><h1 style='font-size:1.3em'>{escape(title)}</h1>"
        f"<p>{escape(message)}</p></body>"
    )
    return HTMLResponse(body, status_code=status, headers={"X-Robots-Tag": "noindex, nofollow"})


def _not_found() -> HTMLResponse:
    return _page(404, "Link unavailable", "This download link is invalid or has expired.")


@app.get("/downloads/{token}", include_in_schema=False)
async def download_workbook(token: str):
    if not downloads.TOKEN_PATTERN.fullmatch(token):
        return _not_found()
    try:
        found = await asyncio.to_thread(
            database.find_download, downloads.token_hash(token), datetime.now(UTC)
        )
    except (RuntimeError, SQLAlchemyError) as exc:
        log.error("Download lookup failed error_type=%s", type(exc).__name__)
        return _page(503, "Temporarily unavailable", "Please try again in a few minutes.")
    if found is None:
        return _not_found()
    try:
        content = await asyncio.to_thread(database.read_download, found["id"])
    except LookupError:
        return _not_found()
    return Response(
        content,
        media_type=downloads.media_type(found["filename"]),
        headers={
            "Content-Disposition": downloads.content_disposition(found["filename"]),
            "Cache-Control": "no-store, private",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@app.get("/view/{token}", include_in_schema=False)
async def view_workbook(token: str):
    if not downloads.TOKEN_PATTERN.fullmatch(token):
        return _not_found()
    try:
        found = await asyncio.to_thread(
            database.find_download, downloads.token_hash(token), datetime.now(UTC)
        )
    except (RuntimeError, SQLAlchemyError) as exc:
        log.error("Preview lookup failed error_type=%s", type(exc).__name__)
        return _page(503, "Temporarily unavailable", "Please try again in a few minutes.")
    if found is None:
        return _not_found()
    try:
        content = await asyncio.to_thread(database.read_download, found["id"])
        html = await asyncio.to_thread(
            render_preview_html,
            found["filename"],
            content,
            download_href=f"{downloads.DOWNLOAD_PATH}{token}",
        )
    except (LookupError, ValueError, BadZipFile, InvalidFileException):
        return _not_found()
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "Cache-Control": "no-store, private",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


# --------------------------------------------------------------------------- Google Chat


def _requester(event: dict) -> dict:
    return event.get("user") or (event.get("message") or {}).get("sender") or {}


def _action_info(event: dict) -> tuple[str, dict[str, str]]:
    action = event.get("action") or {}
    common = event.get("common") or {}
    fn = str(action.get("actionMethodName") or common.get("invokedFunction") or "")
    raw_params = action.get("parameters") or common.get("parameters") or []
    params: dict[str, str] = {}
    if isinstance(raw_params, list):
        for item in raw_params:
            if isinstance(item, dict) and item.get("key"):
                params[str(item["key"])] = str(item.get("value") or "")
    elif isinstance(raw_params, dict):
        for k, v in raw_params.items():
            if isinstance(v, dict) and "stringInputs" in v:
                vals = (v.get("stringInputs") or {}).get("value") or []
                params[str(k)] = str(vals[0]) if vals else ""
            else:
                params[str(k)] = str(v or "")
    return fn, params


def _safe_space_upsert(space: dict, *, is_member: bool) -> None:
    space_name = str(space.get("name") or "")
    if not space_name or not database.available():
        return
    try:
        if is_member:
            database.upsert_chat_space(
                space_name,
                display_name=str(space.get("displayName") or ""),
                space_type=str(space.get("type") or "SPACE"),
                is_member=True,
            )
        else:
            database.mark_space_removed(space_name)
    except (RuntimeError, SQLAlchemyError) as exc:
        log.warning("Space state update failed space=%s error_type=%s", space_name, type(exc).__name__)


@app.post("/chat")
async def google_chat_event(event: dict, authorization: str | None = Header(default=None)):
    token = authorization.removeprefix("Bearer ") if authorization else None
    if not await asyncio.to_thread(validate_event_token, token):
        raise HTTPException(401, "Invalid Google Chat request token")
    if not authorize_event(event):
        raise HTTPException(403, "Google Chat user or space is not authorized")
    kind = event.get("type")
    space = event.get("space") or {}
    space_name = str(space.get("name") or "")
    space_type = str(space.get("type") or "")

    if kind == "ADDED_TO_SPACE":
        await asyncio.to_thread(_safe_space_upsert, space, is_member=True)
        return welcome_card()
    if kind == "REMOVED_FROM_SPACE":
        await asyncio.to_thread(_safe_space_upsert, space, is_member=False)
        return Response(status_code=200)

    if kind == "CARD_CLICKED":
        if not settings.space_document_discovery_enabled:
            return Response(status_code=200)
        fn, params = _action_info(event)
        if not space_name or params.get("space_name") != space_name:
            return error_card(
                "This document selection does not match the current space.",
                str(uuid.uuid4()),
            )
        if not database.available() or not await asyncio.to_thread(
            database.space_discovery_allowed, space_name
        ):
            return error_card(
                "Space document discovery is currently disabled for this space.",
                str(uuid.uuid4()),
            )
        if fn == "browse_space_files":
            page = int(params.get("page") or 0) if str(params.get("page") or "").isdigit() else 0
            result = await asyncio.to_thread(
                discover_space_documents,
                space_name,
                page_token=params.get("page_token", ""),
            )
            card = space_files_card(
                result["items"],
                space_name=space_name,
                page=page,
                excluded_completed=result["excluded_completed"],
                next_page_token=result["next_page_token"],
                error=result["error"],
            )
            return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card}
        if fn == "select_space_file":
            src_kind = params.get("kind", "")
            src_ref = params.get("ref", "")
            src_name = params.get("name", "document")
            valid_ref = (
                src_kind == "attachment"
                and src_ref.startswith(f"{space_name}/messages/")
            ) or (src_kind == "drive" and bool(re.fullmatch(r"[\w-]+", src_ref)))
            if not valid_ref:
                return error_card("Invalid document selection.", str(uuid.uuid4()))
            user = _requester(event)
            thread_name = str(((event.get("message") or {}).get("thread") or {}).get("name", ""))
            click_key = f"select:{space_name}:{src_kind}:{src_ref}:{uuid.uuid4().hex[:12]}"
            reference = str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{click_key}"))
            attachment = (
                {"contentName": src_name, "attachmentDataRef": {"resourceName": src_ref}}
                if src_kind == "attachment"
                else {"contentName": src_name, "driveDataRef": {"driveFileId": src_ref}}
            )
            synthetic_event = {
                "type": "MESSAGE",
                "space": space,
                "user": user,
                "_selected_source": {
                    "space_name": space_name,
                    "kind": src_kind,
                    "ref": src_ref,
                    "name": src_name,
                },
                "message": {
                    "name": click_key,
                    "text": "",
                    "argumentText": "",
                    "thread": {"name": thread_name} if thread_name else {},
                    "attachment": [attachment],
                },
            }
            try:
                status = await asyncio.to_thread(
                    database.claim_space_document_job,
                    space_name,
                    src_kind,
                    src_ref,
                    key=click_key,
                    payload=synthetic_event,
                    requester_email=str(user.get("email", "")),
                    thread_name=thread_name,
                )
            except (RuntimeError, SQLAlchemyError) as exc:
                log.error("Space selection failed error_type=%s", type(exc).__name__)
                raise HTTPException(503, "The request could not be accepted; please retry.") from exc
            if status in {"not_found", "disabled"}:
                return error_card(
                    "This document is no longer available for selection in this space.",
                    reference,
                )
            if status == "in_progress":
                return {
                    "text": f"Ira is already estimating '{src_name}'. Please wait for it to finish."
                }
            if status == "limited":
                return error_card(
                    "The daily estimate limit has been reached. Please try again tomorrow.",
                    reference,
                )
            log.info("Space selection job %s reference=%s", status, reference)
            _work_available.set()
            return Response(status_code=200)
        return Response(status_code=200)

    if kind == "MESSAGE":
        message = event.get("message") or {}
        text = str(message.get("argumentText") or message.get("text") or "").strip()
        if (
            settings.space_document_discovery_enabled
            and space_type == "SPACE"
            and space_name
            and not message.get("attachment")
            and not google_links(text)
            and is_discovery_trigger(text)
        ):
            await asyncio.to_thread(_safe_space_upsert, space, is_member=True)
            if database.available() and await asyncio.to_thread(
                database.space_discovery_allowed, space_name
            ):
                result = await asyncio.to_thread(discover_space_documents, space_name)
                return space_files_card(
                    result["items"],
                    space_name=space_name,
                    excluded_completed=result["excluded_completed"],
                    next_page_token=result["next_page_token"],
                    error=result["error"],
                )
        if is_simple_greeting(event):
            return welcome_card()
    else:
        return Response(status_code=200)
    message = event.get("message") or {}
    key = str(message.get("name") or "")
    reference = str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{key}"))
    if not key:
        return error_card("The Chat message had no identifier; please send it again.", reference)
    if not database.available():
        return error_card("Estimation is not available: the database is not configured.", reference)
    user = _requester(event)
    try:
        status = await asyncio.to_thread(
            database.enqueue_job,
            key,
            event,
            requester_email=str(user.get("email", "")),
            space_name=str((event.get("space") or {}).get("name", "")),
            thread_name=str((message.get("thread") or {}).get("name", "")),
        )
    except (RuntimeError, SQLAlchemyError) as exc:
        log.error("Could not accept Chat job error_type=%s", type(exc).__name__)
        raise HTTPException(503, "The request could not be accepted; please retry.") from exc
    if status == "limited":
        return error_card(
            "The daily estimate limit has been reached. Please try again tomorrow.", reference
        )
    log.info("Chat job %s reference=%s", status, reference)
    _work_available.set()
    return Response(status_code=200)


async def _worker(number: int) -> None:
    while True:
        try:
            job = await asyncio.to_thread(database.claim_job, settings.job_lease_seconds)
        except (RuntimeError, SQLAlchemyError) as exc:
            log.warning("Job claim failed worker=%d error_type=%s", number, type(exc).__name__)
            job = None
        if job is None:
            _work_available.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(_work_available.wait(), IDLE_POLL_SECONDS)
            continue
        await _run_job(job)


async def _keep_lease(job_id: str) -> None:
    while True:
        await asyncio.sleep(settings.job_lease_seconds / 3)
        with suppress(RuntimeError, SQLAlchemyError):
            await asyncio.to_thread(database.renew_lease, job_id, settings.job_lease_seconds)


async def _run_job(job: dict) -> None:
    heartbeat = asyncio.create_task(_keep_lease(job["id"]))
    try:
        await _process(job)
    except asyncio.CancelledError:
        raise  # Shutdown: the lease expires and another worker resumes the job.
    except Exception:
        log.exception("Unexpected job failure job=%s", job["id"])
        with suppress(Exception):
            await asyncio.to_thread(database.finish_job, job["id"], "queued", "unexpected error")
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


def _chat_request_id(key: str, stage: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{key}:{stage}"))


async def _show(job: dict, card: dict, stage: str) -> None:
    """Replace the processing card; post a new message only if Chat refuses the update."""
    if job["status_message"]:
        try:
            await asyncio.to_thread(update_chat_message_cards, job["status_message"], card)
            return
        except GoogleChatError as exc:
            if exc.status_code != 403:
                raise
    await asyncio.to_thread(
        send_chat_message,
        job["space_name"],
        card,
        request_id=_chat_request_id(job["key"], stage),
        thread_name=job["thread_name"],
    )


async def _report_failure(job: dict, message: str, reference: str) -> None:
    """Show an error card; if the card cannot be updated, post it as a new message."""
    card = error_card(message, reference)
    try:
        await _show(job, card, "error")
    except GoogleChatError:
        with suppress(GoogleChatError):
            await asyncio.to_thread(
                send_chat_message,
                job["space_name"],
                card,
                request_id=_chat_request_id(job["key"], "error-message"),
                thread_name=job["thread_name"],
            )


async def _mark_selected_failed(job: dict) -> None:
    selected = (job.get("payload") or {}).get("_selected_source")
    if not selected or not database.available():
        return
    try:
        await asyncio.to_thread(
            database.update_space_document_result,
            selected["space_name"],
            selected["kind"],
            selected["ref"],
            filename=selected.get("name", ""),
            status="failed",
        )
    except (RuntimeError, SQLAlchemyError) as db_exc:
        log.warning("Space document failure tracking error=%s", type(db_exc).__name__)


async def _process(job: dict) -> None:
    reference = str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{job['key']}"))
    if job["attempts"] > job["max_attempts"]:
        await _report_failure(
            job, "The estimate could not be completed. Please send the request again.", reference
        )
        await asyncio.to_thread(database.finish_job, job["id"], "failed", "attempts exhausted")
        await _mark_selected_failed(job)
        return
    try:
        if not job["status_message"]:
            # The fixed request id makes Chat return the same message on a retry.
            posted = await asyncio.to_thread(
                send_chat_message,
                job["space_name"],
                processing_card(reference),
                request_id=_chat_request_id(job["key"], "processing"),
                thread_name=job["thread_name"],
            )
            job["status_message"] = str(posted.get("name", ""))
            await asyncio.to_thread(database.set_status_message, job["id"], job["status_message"])
        estimate, download_url, expires, filename = await _estimate_for(job)
        view_url = estimate.view_url or downloads.view_url_for(download_url)
        card = estimate_card(
            estimate,
            download_url=download_url,
            download_expiry=downloads.format_expiry(expires) if expires else "",
            filename=filename,
            view_url=view_url,
        )
        await _show(job, card, "result")
        await asyncio.to_thread(database.set_delivery_status, job["estimate_id"], "completed")
        await asyncio.to_thread(database.finish_job, job["id"], "completed")
        log.info(
            "Chat estimate delivered reference=%s total=%s seconds=%s",
            reference,
            estimate.grand_total_hours,
            estimate.elapsed_seconds,
        )
    except (AnalysisError, ValueError, BadZipFile, InvalidFileException) as exc:
        # The request itself cannot be estimated (or the AI failed after its own retry):
        # report it instead of spending more on automatic retries.
        message = str(exc) or "The request could not be estimated."
        await _report_failure(job, message, reference)
        await asyncio.to_thread(database.finish_job, job["id"], "failed", message)
        await _mark_selected_failed(job)
    except (GoogleChatError, RuntimeError, SQLAlchemyError, OSError) as exc:
        log.warning(
            "Chat job will be retried reference=%s attempt=%d error_type=%s",
            reference,
            job["attempts"],
            type(exc).__name__,
        )
        await asyncio.to_thread(database.finish_job, job["id"], "queued", type(exc).__name__)


async def _estimate_for(job: dict) -> tuple[Estimate, str, datetime | None, str]:
    """The job's estimate: reused when already saved, otherwise estimated once and saved."""
    if job["estimate_id"]:
        saved = await asyncio.to_thread(database.load_estimate, job["estimate_id"])
        if saved is not None:
            estimate = Estimate.model_validate_json(saved)
            link = await asyncio.to_thread(downloads.relink, job["estimate_id"])
            if link is None:
                return estimate, "", None, ""
            return estimate, *link
    text, workbook, primary_source = await _chat_inputs_with_source(job["payload"])
    primary_drive_id = primary_source[1] if primary_source and primary_source[0] == "drive" else ""
    if workbook is not None and not downloads.links_available():
        needs_link = not workbook[0].lower().endswith(".docx")
        if not needs_link:
            from .ballpark_layout import BallparkLayoutError, parse_ballpark

            try:
                await asyncio.to_thread(parse_ballpark, workbook[1])
                needs_link = True
            except BallparkLayoutError:
                needs_link = False
        if needs_link:
            kind = "documents" if workbook[0].lower().endswith(".docx") else "sheets"
            raise InputError(
                f"Completed {kind} cannot be delivered yet: "
                + downloads.unavailable_reason()
                + ". No AI estimate was started."
            )
    if not text and workbook is None:
        raise InputError("Describe the project, or attach requirements or an estimate sheet.")

    recalculate = bool(RECALCULATE.search(text))
    req_hash = ""
    if primary_source is not None and workbook is not None:
        try:
            req_hash = await asyncio.to_thread(
                compute_requirements_hash, workbook[0], workbook[1]
            )
        except (ValueError, BadZipFile, InvalidFileException, OSError):
            req_hash = ""

    # If a selected Drive document had formatting/hour-only edits (same requirements_hash),
    # refresh its Drive version and reuse the previous estimate without redundant AI calls.
    selected = (job.get("payload") or {}).get("_selected_source")
    if selected and req_hash and not recalculate and database.available():
        prev_doc = await asyncio.to_thread(
            database.get_space_document,
            selected["space_name"],
            selected["kind"],
            selected["ref"],
        )
        if (
            prev_doc
            and prev_doc.get("estimate_id")
            and prev_doc.get("requirements_hash") == req_hash
        ):
            saved = await asyncio.to_thread(database.load_estimate, prev_doc["estimate_id"])
            link = await asyncio.to_thread(downloads.relink, prev_doc["estimate_id"])
            if saved is not None and (workbook is None or link is not None):
                prev_est = Estimate.model_validate_json(saved)
                prev_est.notes.append(
                    "Requirements were unchanged (formatting-only edit); reused previous estimate."
                )
                new_ver = (
                    await asyncio.to_thread(get_drive_version, primary_drive_id)
                    if primary_drive_id
                    else ""
                )
                try:
                    await asyncio.to_thread(
                        database.update_space_document_result,
                        selected["space_name"],
                        selected["kind"],
                        selected["ref"],
                        filename=prev_doc["filename"],
                        status="completed",
                        estimate_id=prev_doc["estimate_id"],
                        drive_version=new_ver,
                        requirements_hash=req_hash,
                    )
                except (RuntimeError, SQLAlchemyError):
                    pass
                if link is None:
                    return prev_est, "", None, ""
                return prev_est, *link

    outcome: Outcome = await estimate_input(text, workbook, recalculate=recalculate)
    estimate_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"estimator:{job['key']}:estimate"))
    url, expires, row = "", None, None
    if outcome.workbook is not None:
        url, expires, row = downloads.new_download(
            outcome.filename, outcome.workbook, job["requester_email"]
        )
        if primary_drive_id:
            if outcome.filename.lower().endswith(".xlsx"):
                ok, warning = await asyncio.to_thread(
                    update_google_sheet, primary_drive_id, outcome.cell_writes
                )
                if ok:
                    outcome.estimate.view_url = (
                        f"https://docs.google.com/spreadsheets/d/{primary_drive_id}/edit"
                    )
                elif warning:
                    outcome.estimate.notes.append(warning)
            elif outcome.filename.lower().endswith(".docx"):
                ok, warning = await asyncio.to_thread(
                    update_google_doc_efforts, primary_drive_id, outcome.doc_slots
                )
                if ok:
                    outcome.estimate.view_url = (
                        f"https://docs.google.com/document/d/{primary_drive_id}/edit"
                    )
                elif warning:
                    outcome.estimate.notes.append(warning)
    channel_source = (
        "google_chat_doc"
        if outcome.workbook is not None and outcome.filename.lower().endswith(".docx")
        else "google_chat_sheet"
        if outcome.workbook is not None
        else "google_chat"
    )
    await asyncio.to_thread(
        database.save_job_result,
        job["id"],
        estimate_id,
        outcome.estimate.project_name,
        outcome.estimate.model_dump_json(),
        channel_source,
        row,
    )
    job["estimate_id"] = estimate_id

    # Non-blocking space document tracking for both direct and selected estimations.
    space_name = str(job.get("space_name") or "")
    if (
        settings.space_document_discovery_enabled
        and space_name
        and primary_source is not None
        and database.available()
    ):
        try:
            post_version = (
                await asyncio.to_thread(get_drive_version, primary_drive_id)
                if primary_drive_id
                else ""
            )
            await asyncio.to_thread(
                database.update_space_document_result,
                space_name,
                primary_source[0],
                primary_source[1],
                filename=primary_source[2],
                status="completed",
                estimate_id=estimate_id,
                drive_version=post_version,
                requirements_hash=req_hash,
            )
        except (RuntimeError, SQLAlchemyError) as exc:
            log.warning("Space document tracking failed error_type=%s", type(exc).__name__)

    return outcome.estimate, url, expires, outcome.filename


async def _chat_inputs(event: dict) -> tuple[str, tuple[str, bytes] | None]:
    """Message text, attached files and linked Google files of one Chat message."""
    text, primary, _ = await _chat_inputs_with_source(event)
    return text, primary


async def _chat_inputs_with_source(
    event: dict,
) -> tuple[str, tuple[str, bytes] | None, tuple[str, str, str] | None]:
    """Message text, primary fillable file, and primary source (kind, ref, name)."""
    message = event.get("message") or {}
    attachments = message.get("attachment") or []
    if len(attachments) > 5:
        raise InputError("Send no more than five files per request.")
    text = str(message.get("argumentText") or message.get("text") or "").strip()
    files: list[tuple[str, bytes]] = []
    source_by_item: dict[int, tuple[str, str, str]] = {}
    seen_drive_ids: dict[str, str] = {}
    limit = settings.max_upload_mb * 1024 * 1024
    for attachment in attachments:
        name = attachment.get("contentName") or attachment.get("name") or "attachment"
        data_ref = attachment.get("attachmentDataRef") or {}
        drive_ref = attachment.get("driveDataRef") or {}
        if Path(name).suffix.lower() not in SUPPORTED_FILES and not drive_ref:
            raise InputError(f"Unsupported file type: {Path(name).suffix or name}")
        attached_source: tuple[str, str, str] | None = None
        if data_ref.get("resourceName"):
            res_name = str(data_ref["resourceName"])
            data = await asyncio.to_thread(download_chat_attachment, res_name)
            attached_source = ("attachment", res_name, str(name))
        elif drive_ref.get("driveFileId"):
            drive_id = str(drive_ref["driveFileId"])
            name, data, is_sheet = await asyncio.to_thread(fetch_google_link, drive_id)
            name = (
                name
                if is_sheet or name.lower().endswith((".docx", ".txt"))
                else name + ".txt"
            )
            seen_drive_ids[drive_id] = name
            attached_source = ("drive", drive_id, str(name))
        else:
            raise InputError(f"Could not read the attached file '{name}'.")
        if len(data) > limit:
            raise InputError(f"'{name}' exceeds the {settings.max_upload_mb} MB limit.")
        item = (name, data)
        files.append(item)
        if attached_source is not None:
            source_by_item[id(item)] = attached_source
    try:
        for url, file_id in google_links(text):
            if file_id in seen_drive_ids:
                text = text.replace(url, f"[Linked document: {seen_drive_ids[file_id]}]")
                continue
            name, data, is_sheet = await asyncio.to_thread(fetch_google_link, file_id)
            kept_name = (
                name
                if is_sheet or name.lower().endswith((".docx", ".txt"))
                else name + ".txt"
            )
            seen_drive_ids[file_id] = kept_name
            text = text.replace(url, f"[Linked document: {kept_name}]")
            item = (kept_name, data)
            files.append(item)
            source_by_item[id(item)] = ("drive", file_id, str(kept_name))
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    workbooks = [item for item in files if item[0].lower().endswith(".xlsx")]
    if len(workbooks) > 1:
        raise InputError("Send one Excel estimate sheet per request.")
    docx_files = [item for item in files if item[0].lower().endswith(".docx")]
    primary = workbooks[0] if workbooks else (docx_files[0] if docx_files else None)
    primary_source = source_by_item.get(id(primary)) if primary is not None else None
    if primary_source is None and len(files) == 1:
        primary_source = source_by_item.get(id(files[0]))
    parts = [text]
    for name, data in files:
        if primary is not None and (name, data) == primary:
            continue
        if not name.lower().endswith(".xlsx"):
            try:
                parts.append(f"[{name}]\n{await extract(name, data)}")
            except ValueError as exc:
                raise InputError(f"'{name}' could not be read: {exc}") from exc
    return "\n\n".join(part for part in parts if part), primary, primary_source

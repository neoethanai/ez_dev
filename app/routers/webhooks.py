import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.services import whatsapp_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhooks"])


@router.get("/webhooks/whatsapp")
def verify_whatsapp_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
) -> Response:
    if hub_mode != "subscribe" or hub_verify_token != settings.WHATSAPP_VERIFY_TOKEN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    try:
        challenge = int(hub_challenge) if hub_challenge is not None else None
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden") from exc
    if challenge is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    return PlainTextResponse(content=str(challenge), status_code=status.HTTP_200_OK)


@router.post("/webhooks/whatsapp")
async def receive_whatsapp_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    try:
        payload: Any = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")

    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes", []):
            if not isinstance(change, dict):
                continue
            value = change.get("value", {})
            if not isinstance(value, dict):
                continue
            field = change.get("field")
            messages = [m for m in value.get("messages", []) if isinstance(m, dict)]
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            # Coexistence echoes are messages the business sent from the WhatsApp app; never reply to them.
            logger.info(
                "WhatsApp webhook field=%s phone_number_id=%s messages=%d statuses=%d",
                field,
                metadata.get("phone_number_id"),
                len(messages),
                len(value.get("statuses") or []),
            )
            if field == "smb_message_echoes":
                continue
            for message in messages:
                sender = message.get("from")
                text = message.get("text", {})
                body = text.get("body") if isinstance(text, dict) else None
                button_id: str | None = None
                interactive_title: str | None = None
                interactive = message.get("interactive")
                if isinstance(interactive, dict):
                    for reply_key in ("button_reply", "list_reply"):
                        reply = interactive.get(reply_key)
                        if not isinstance(reply, dict):
                            continue
                        if interactive_title is None and isinstance(reply.get("title"), str):
                            interactive_title = reply["title"]
                        if button_id is None and isinstance(reply.get("id"), str):
                            button_id = reply["id"]
                # Template quick replies arrive as {"type": "button", "button": {"payload": ...}}.
                button = message.get("button")
                if button_id is None and isinstance(button, dict) and isinstance(button.get("payload"), str):
                    button_id = button["payload"]
                if not isinstance(sender, str):
                    continue
                if isinstance(body, str) or button_id:
                    whatsapp_service.handle_incoming_whatsapp_message(
                        db=db,
                        sender_phone=sender,
                        message_text=body or interactive_title or "",
                        button_id=button_id,
                        interactive_title=interactive_title,
                    )
                    continue
                # Never drop a real inbound message silently: media/sticker/location get a reply.
                logger.warning(
                    "WhatsApp inbound type=%s from=%s has no text; sending guidance",
                    message.get("type"),
                    sender,
                )
                whatsapp_service.handle_unsupported_whatsapp_message(
                    db=db, sender_phone=sender
                )
    return {"status": "ok"}

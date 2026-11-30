from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.services import whatsapp_service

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
            for message in value.get("messages", []):
                if not isinstance(message, dict):
                    continue
                sender = message.get("from")
                text = message.get("text", {})
                body = text.get("body") if isinstance(text, dict) else None
                button_id: str | None = None
                interactive = message.get("interactive")
                if isinstance(interactive, dict):
                    for reply_key in ("button_reply", "list_reply"):
                        reply = interactive.get(reply_key)
                        if isinstance(reply, dict) and isinstance(reply.get("id"), str):
                            button_id = reply["id"]
                            break
                if isinstance(sender, str) and (isinstance(body, str) or button_id):
                    whatsapp_service.handle_incoming_whatsapp_message(
                        db=db,
                        sender_phone=sender,
                        message_text=body or "",
                        button_id=button_id,
                    )
    return {"status": "ok"}

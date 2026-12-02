"""Картинки из документов: приём от парсера и отдача в браузер.

Два эндпоинта с разной моделью доверия:

* ``POST /internal/media`` — вызывает компонент парсера внутри Langflow.
  Пользовательской сессии там нет, поэтому авторизация по общему токену
  (``PROGRESS_TOKEN``, тот же, что у приёма прогресса ингеста).
* ``GET /media/{sha}`` — отдаёт картинку браузеру. Только для вошедших
  пользователей: в схемах бывают внутренние обозначения, и отдавать их
  анонимно нельзя. Отсутствие сессии даёт 403, а не редирект на логин —
  иначе в ``<img>`` прилетел бы HTML страницы входа.
"""

from __future__ import annotations

import base64
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

import config
import media
from database import get_db
from models import MediaObject
from session import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter()


class MediaUpload(BaseModel):
    """Картинка от парсера. ``data`` — base64: JSON проще, чем multipart."""

    data: str
    mime: str | None = None
    caption: str | None = None
    filename: str | None = None
    page: int | None = None
    width: int | None = None
    height: int | None = None


@router.post("/internal/media")
async def upload_media(
    payload: MediaUpload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Приём картинки от компонента-парсера (авторизация по токену)."""
    token = (request.headers.get("x-progress-token") or "").strip()
    if not config.PROGRESS_TOKEN or token != config.PROGRESS_TOKEN:
        raise HTTPException(status_code=401, detail="Неверный токен")

    try:
        raw = base64.b64decode(payload.data, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="data не является base64")

    stored = await media.store_image(
        db,
        raw,
        mime=payload.mime,
        caption=payload.caption,
        filename=payload.filename,
        page=payload.page,
        width=payload.width,
        height=payload.height,
    )
    if stored is None:
        # Не ошибка парсера: слишком большая картинка или неизвестный формат.
        # Отвечаем 200 с ``stored: false``, чтобы ингест не падал целиком.
        return {"stored": False, "reason": "image rejected"}

    await db.commit()
    return {"stored": True, **stored}


@router.get("/media/{sha}")
async def get_media(
    sha: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Отдаёт картинку вошедшему пользователю."""
    if not get_current_user(request):
        raise HTTPException(status_code=403, detail="Требуется вход")

    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise HTTPException(status_code=404, detail="Не найдено")

    row = await db.get(MediaObject, sha)
    if row is None:
        raise HTTPException(status_code=404, detail="Не найдено")

    return Response(
        content=row.data,
        media_type=row.mime or "application/octet-stream",
        headers={
            # Содержимое адресуется хэшем: одна и та же ссылка всегда отдаёт
            # одни и те же байты, поэтому кэш можно держать долго.
            "Cache-Control": "private, max-age=31536000, immutable",
            "Content-Length": str(len(row.data)),
            "X-Content-Type-Options": "nosniff",
        },
    )

"""Картинки из документов: хранение в PostgreSQL и отдача по HTTP.

Зачем отдельный модуль. Qdrant — векторная база: payload там индексируется и
сериализуется целиком, поэтому бинарник в payload раздувает коллекцию и не
отдаётся браузеру. Поэтому картинка лежит в PG (таблица ``media_objects``), а
в payload чанка уходит только короткая ссылка ``/media/<sha256>``.

Дедупликация по sha256 содержимого, а не по имени файла: при переингесте
того же документа байты совпадают, и вторая копия не создаётся. Заодно это
склеивает одинаковые схемы из разных редакций ГОСТа.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import MediaObject

logger = logging.getLogger(__name__)

# Что принимаем от парсера. SVG отдаём как есть, растровые — как есть тоже:
# пережимать на стороне приложения незачем, парсер уже уменьшил картинку.
ALLOWED_MIME = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/svg+xml",
}

# Верхняя граница на одну картинку. Схема ГОСТа после уменьшения до 1600 px
# занимает десятки-сотни килобайт; 8 МБ — это уже повод не хранить файл, а
# сообщить об ошибке, чтобы не забить БД случайным сканом на 300 dpi.
MAX_IMAGE_BYTES = 8 * 1024 * 1024


def sha256_hex(data: bytes) -> str:
    """Ключ дедупликации картинки."""
    return hashlib.sha256(data).hexdigest()


def image_url(sha: str) -> str:
    """Публичный путь картинки (закрыт авторизацией на уровне роутера)."""
    return f"/media/{sha}"


def _sniff_mime(data: bytes, declared: str | None) -> str:
    """Определяет тип по сигнатуре файла, а не по словам клиента.

    Парсер может прислать ``application/octet-stream``; кроме того, доверять
    заголовку от внешнего процесса не стоит — от этого зависит, что браузер
    будет делать с байтами.
    """
    head = data[:12]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    stripped = data[:200].lstrip()
    if stripped.startswith(b"<svg") or stripped.startswith(b"<?xml"):
        return "image/svg+xml"

    declared = (declared or "").strip().lower()
    return declared if declared in ALLOWED_MIME else ""


async def store_image(
    db: AsyncSession,
    data: bytes,
    *,
    mime: str | None = None,
    caption: str | None = None,
    filename: str | None = None,
    page: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict | None:
    """Сохраняет картинку и возвращает её описание для payload чанка.

    ``None`` — картинку не приняли (пустая, слишком большая, неизвестный
    формат). Парсер в этом случае просто не добавляет ссылку в чанк: терять
    из-за одной схемы весь документ нельзя.

    Повторная вставка того же содержимого ничего не меняет — это и есть
    дедупликация при переингесте.
    """
    if not data:
        return None
    if len(data) > MAX_IMAGE_BYTES:
        logger.warning(
            "Картинка пропущена: %d байт больше лимита %d (%s)",
            len(data), MAX_IMAGE_BYTES, filename,
        )
        return None

    resolved = _sniff_mime(data, mime)
    if not resolved:
        logger.warning("Картинка пропущена: неизвестный формат (%s)", filename)
        return None

    sha = sha256_hex(data)

    stmt = (
        pg_insert(MediaObject)
        .values(
            sha=sha,
            mime=resolved,
            size=len(data),
            width=width,
            height=height,
            caption=(caption or None),
            filename=filename,
            page=page,
            data=data,
        )
        .on_conflict_do_nothing(index_elements=["sha"])
    )
    await db.execute(stmt)

    existing = await db.execute(
        select(MediaObject.sha, MediaObject.width, MediaObject.height).where(
            MediaObject.sha == sha
        )
    )
    row = existing.first()
    if row is None:
        return None

    return {
        "sha": row.sha,
        "url": image_url(row.sha),
        "width": row.width,
        "height": row.height,
        "caption": caption or "",
    }

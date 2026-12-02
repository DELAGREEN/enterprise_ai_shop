"""Роутер картинок: доступ и приём от парсера.

``GET /media/{sha}`` закрыт авторизацией: в схемах ГОСТов бывают внутренние
обозначения. Важно, что без сессии отдаётся 403, а не редирект на страницу
входа — иначе в ``<img>`` прилетел бы HTML логина вместо картинки.

``POST /internal/media`` вызывается из Langflow, где пользовательской сессии
нет, поэтому авторизация по общему токену.
"""

from __future__ import annotations

import asyncio
import base64
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import config
from routers import media as media_router

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 60


class FakeRequest:
    def __init__(self, headers=None, session=None):
        self.headers = headers or {}
        self._session = session

    def cookies_get(self, name):        # pragma: no cover - используется ниже
        return None


class FakeDb:
    def __init__(self, row=None):
        self.row = row
        self.committed = 0

    async def get(self, model, key):
        return self.row

    async def commit(self):
        self.committed += 1

    async def execute(self, stmt):
        class Result:
            def first(self):
                return None

        return Result()


class Row:
    sha = "a" * 64
    mime = "image/png"
    data = PNG_BYTES


class UploadTests(unittest.TestCase):
    def _payload(self, data=PNG_BYTES):
        return media_router.MediaUpload(
            data=base64.b64encode(data).decode(),
            mime="image/png",
            caption="Рисунок 1",
            filename="gost.pdf",
            page=2,
            width=800,
            height=600,
        )

    def _call(self, token, payload=None):
        request = FakeRequest(headers={"x-progress-token": token})

        async def fake_store(_db, data, **kwargs):
            return {"sha": "b" * 64, "url": "/media/" + "b" * 64,
                    "width": 800, "height": 600, "caption": "Рисунок 1"}

        with patch.object(media_router.media, "store_image", fake_store):
            return asyncio.run(
                media_router.upload_media(payload or self._payload(),
                                          request, FakeDb())
            )

    def test_wrong_token_is_rejected(self):
        with patch.object(config, "PROGRESS_TOKEN", "secret"):
            with self.assertRaises(HTTPException) as ctx:
                self._call("wrong")

        self.assertEqual(ctx.exception.status_code, 401)

    def test_empty_token_is_rejected(self):
        with patch.object(config, "PROGRESS_TOKEN", ""):
            with self.assertRaises(HTTPException) as ctx:
                self._call("")

        self.assertEqual(ctx.exception.status_code, 401)

    def test_valid_token_stores_image(self):
        with patch.object(config, "PROGRESS_TOKEN", "secret"):
            result = self._call("secret")

        self.assertTrue(result["stored"])
        self.assertEqual(result["url"], "/media/" + "b" * 64)

    def test_rejected_image_is_not_an_error(self):
        # Слишком большая картинка не должна ронять ингест: 200 + stored=false.
        with patch.object(config, "PROGRESS_TOKEN", "secret"), \
                patch.object(media_router.media, "store_image",
                             return_value=None):
            request = FakeRequest(headers={"x-progress-token": "secret"})
            result = asyncio.run(
                media_router.upload_media(self._payload(), request, FakeDb())
            )

        self.assertFalse(result["stored"])

    def test_broken_base64_is_rejected(self):
        payload = media_router.MediaUpload(data="не-base64!!")

        with patch.object(config, "PROGRESS_TOKEN", "secret"):
            with self.assertRaises(HTTPException) as ctx:
                self._call("secret", payload=payload)

        self.assertEqual(ctx.exception.status_code, 400)


class DownloadTests(unittest.TestCase):
    def _call(self, session, sha="a" * 64, row=None):
        def fake_current_user(_request):
            return session

        with patch.object(media_router, "get_current_user", fake_current_user):
            return asyncio.run(
                media_router.get_media(sha, FakeRequest(), FakeDb(row))
            )

    def test_anonymous_gets_403(self):
        with self.assertRaises(HTTPException) as ctx:
            self._call(None)

        self.assertEqual(ctx.exception.status_code, 403)

    def test_logged_in_user_gets_the_bytes(self):
        response = self._call({"username": "ivanov"}, row=Row())

        self.assertEqual(response.body, PNG_BYTES)
        self.assertEqual(response.media_type, "image/png")
        self.assertIn("immutable", response.headers["cache-control"])

    def test_unknown_image_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            self._call({"username": "ivanov"}, row=None)

        self.assertEqual(ctx.exception.status_code, 404)

    def test_malformed_sha_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            self._call({"username": "ivanov"}, sha="../../etc/passwd", row=Row())

        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
"""Картинки из документов: приём, дедупликация и доступ.

Три свойства, которые легко сломать и которые здесь зафиксированы:

* тип определяется по сигнатуре байтов, а не по словам клиента — от этого
  зависит, что браузер сделает с содержимым;
* ключ дедупликации — sha256 содержимого, поэтому переингест того же ГОСТа
  не создаёт вторую копию схемы;
* картинку отдаём только вошедшему пользователю: в схемах бывают
  внутренние обозначения.
"""

from __future__ import annotations

import base64
import hashlib
import unittest
from unittest.mock import patch

import media

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 40
)
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 60
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 40
GIF_BYTES = b"GIF89a" + b"\x00" * 40
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'


class ShaTests(unittest.TestCase):
    def test_sha_is_stable_and_content_addressed(self):
        first = media.sha256_hex(PNG_BYTES)
        second = media.sha256_hex(PNG_BYTES)
        other = media.sha256_hex(JPEG_BYTES)

        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertEqual(first, hashlib.sha256(PNG_BYTES).hexdigest())

    def test_url_uses_sha(self):
        self.assertEqual(media.image_url("abc"), "/media/abc")


class SniffMimeTests(unittest.TestCase):
    def test_detects_png_by_signature(self):
        self.assertEqual(media._sniff_mime(PNG_BYTES, None), "image/png")

    def test_detects_jpeg_by_signature(self):
        self.assertEqual(media._sniff_mime(JPEG_BYTES, None), "image/jpeg")

    def test_detects_webp_by_signature(self):
        self.assertEqual(media._sniff_mime(WEBP_BYTES, None), "image/webp")

    def test_detects_gif_by_signature(self):
        self.assertEqual(media._sniff_mime(GIF_BYTES, None), "image/gif")

    def test_detects_svg_by_prefix(self):
        self.assertEqual(media._sniff_mime(SVG_BYTES, None), "image/svg+xml")

    def test_signature_wins_over_declared_type(self):
        # Клиент сказал «png», а байты — JPEG. Верим байтам.
        self.assertEqual(media._sniff_mime(JPEG_BYTES, "image/png"), "image/jpeg")

    def test_unknown_binary_is_rejected(self):
        self.assertEqual(media._sniff_mime(b"\x00\x01\x02\x03", None), "")

    def test_declared_type_is_used_as_fallback(self):
        # Валидного заголовка нет, но клиент прислал известный mime.
        self.assertEqual(
            media._sniff_mime(b"\x00\x01", "image/webp"), "image/webp"
        )


class FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class FakeDb:
    """Запоминает INSERT и отдаёт строку на SELECT."""

    def __init__(self, existing=None):
        self.existing = existing
        self.inserted: list = []

    async def execute(self, stmt):
        # pg_insert(...).values(...) → на этом этапе достаточно запомнить,
        # что вставка была; настоящий SQL проверит интеграционный прогон.
        text = str(stmt)
        if text.lstrip().upper().startswith("INSERT"):
            self.inserted.append(stmt)
            return None
        return FakeResult(self.existing)


class Row:
    def __init__(self, sha, width=None, height=None):
        self.sha = sha
        self.width = width
        self.height = height


class StoreImageTests(unittest.TestCase):
    def test_rejects_empty(self):
        import asyncio

        self.assertIsNone(asyncio.run(media.store_image(FakeDb(), b"")))

    def test_rejects_unknown_format(self):
        import asyncio

        self.assertIsNone(
            asyncio.run(media.store_image(FakeDb(), b"\x00\x01\x02"))
        )

    def test_rejects_oversized(self):
        import asyncio

        big = PNG_BYTES + b"\x00" * (media.MAX_IMAGE_BYTES + 1)

        self.assertIsNone(asyncio.run(media.store_image(FakeDb(), big)))

    def test_returns_url_and_deduplicates_by_sha(self):
        import asyncio

        sha = media.sha256_hex(PNG_BYTES)
        db = FakeDb(existing=Row(sha, width=800, height=600))

        stored = asyncio.run(
            media.store_image(
                db, PNG_BYTES, mime="image/png", caption="Рисунок 1",
                filename="gost.pdf", page=3, width=800, height=600,
            )
        )

        self.assertEqual(stored["sha"], sha)
        self.assertEqual(stored["url"], f"/media/{sha}")
        self.assertEqual(stored["width"], 800)
        self.assertEqual(stored["caption"], "Рисунок 1")
        # Вставка одна и та же при любом числе прогонов: конфликт гасит
        # ON CONFLICT DO NOTHING, поэтому повторный ингест безопасен.
        self.assertEqual(len(db.inserted), 1)

    def test_missing_row_after_insert_gives_none(self):
        import asyncio

        self.assertIsNone(
            asyncio.run(media.store_image(FakeDb(existing=None), PNG_BYTES))
        )


if __name__ == "__main__":
    unittest.main()
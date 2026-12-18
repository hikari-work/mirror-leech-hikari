"""Tests for fit_telegram_photo: keep a high-res photo sendable as a photo.

Telegram refuses send_photo above 10 MiB, width+height > 10000 or an aspect
ratio outside 1:20..20:1, and the uploader then sends the file as a document.
The helper returns a downscaled JPEG copy for those, and the original for
everything it cannot fix (animated, extreme ratio, unreadable).
"""

from __future__ import annotations

import importlib
import logging
import random
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image


def _stub(name, **attrs):
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _pkg(name, path=None):
    mod = ModuleType(name)
    mod.__path__ = [] if path is None else [path]
    return mod


async def _inline(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.fixture
def media_utils(monkeypatch):
    """Import media_utils with only its module-level dependencies stubbed."""
    root = Path(__file__).resolve().parent.parent

    aiofiles_os = _stub(
        "aiofiles.os",
        remove=AsyncMock(),
        makedirs=AsyncMock(),
        stat=AsyncMock(),
        path=SimpleNamespace(exists=AsyncMock(return_value=True)),
    )

    modules = {
        "aiofiles": _pkg("aiofiles"),
        "aiofiles.os": aiofiles_os,
        "bot": _stub(
            "bot",
            LOGGER=logging.getLogger("test"),
            DOWNLOAD_DIR="/tmp/dl/",
            threads=1,
            cores="0",
        ),
        "bot.helper": _pkg("bot.helper"),
        "bot.helper.util": _pkg(
            "bot.helper.util", str(root / "bot" / "helper" / "util")
        ),
        "bot.helper.util.bot_utils": _stub(
            "bot.helper.util.bot_utils",
            cmd_exec=AsyncMock(),
            sync_to_async=_inline,
        ),
        "bot.helper.util.files_utils": _stub(
            "bot.helper.util.files_utils",
            get_mime_type=lambda _p: "image/jpeg",
            is_archive=lambda _p: False,
            is_archive_split=lambda _p: False,
        ),
        "bot.helper.util.shutil_helper": _stub(
            "bot.helper.util.shutil_helper", rmtree=AsyncMock()
        ),
        "bot.helper.util.status_utils": _stub(
            "bot.helper.util.status_utils", time_to_seconds=lambda _v: 0
        ),
    }
    modules["bot"].__path__ = []
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    target = "bot.helper.util.media_utils"
    sys.modules.pop(target, None)
    module = importlib.import_module(target)
    yield module
    sys.modules.pop(target, None)


@pytest.mark.asyncio
async def test_oversized_dimensions_get_a_downscaled_jpeg_copy(media_utils, tmp_path):
    original = str(tmp_path / "big.jpg")
    Image.new("RGB", (6000, 4500), (10, 20, 30)).save(original, "JPEG")

    sent, temp = await media_utils.fit_telegram_photo(original)

    assert sent == temp == f"{original}.telegram.jpg"
    assert temp != original
    assert Path(temp).is_file()
    assert Path(original).is_file()
    with Image.open(temp) as out:
        assert out.format == "JPEG"
        assert out.width + out.height <= 10000


@pytest.mark.asyncio
async def test_a_photo_within_limits_is_sent_untouched(media_utils, tmp_path):
    original = str(tmp_path / "small.jpg")
    Image.new("RGB", (100, 100), (1, 2, 3)).save(original, "JPEG")

    assert await media_utils.fit_telegram_photo(original) == (original, None)


@pytest.mark.asyncio
async def test_an_extreme_aspect_ratio_is_left_to_the_document_fallback(
    media_utils, tmp_path
):
    original = str(tmp_path / "wide.png")
    Image.new("RGB", (2500, 100), (1, 2, 3)).save(original, "PNG")

    assert await media_utils.fit_telegram_photo(original) == (original, None)


@pytest.mark.asyncio
async def test_an_animated_gif_is_sent_untouched(media_utils, tmp_path):
    original = str(tmp_path / "anim.gif")
    frame1 = Image.new("RGB", (100, 100), (255, 0, 0))
    frame2 = Image.new("RGB", (100, 100), (0, 0, 255))
    frame1.save(original, "GIF", save_all=True, append_images=[frame2])

    assert await media_utils.fit_telegram_photo(original) == (original, None)


@pytest.mark.asyncio
async def test_an_oversized_file_is_recompressed_under_the_byte_limit(
    media_utils, tmp_path, monkeypatch
):
    original = str(tmp_path / "noise.bmp")
    rng = random.Random(0)
    pixels = bytes(rng.randrange(256) for _ in range(500 * 500 * 3))
    Image.frombytes("RGB", (500, 500), pixels).save(original, "BMP")
    assert Path(original).stat().st_size > 700_000
    monkeypatch.setattr(media_utils, "TELEGRAM_PHOTO_MAX_BYTES", 700_000)

    sent, temp = await media_utils.fit_telegram_photo(original)

    assert sent == temp == f"{original}.telegram.jpg"
    assert Path(temp).stat().st_size <= 700_000


@pytest.mark.asyncio
async def test_a_non_image_file_is_returned_unchanged(media_utils, tmp_path):
    original = str(tmp_path / "broken.jpg")
    Path(original).write_bytes(b"not an image")

    assert await media_utils.fit_telegram_photo(original) == (original, None)

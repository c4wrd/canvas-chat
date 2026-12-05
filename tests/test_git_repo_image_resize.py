"""Tests for git_repo_handler._resize_image (Pillow)."""

from io import BytesIO

import pytest
from PIL import Image

from canvas_chat.plugins.git_repo_handler import _resize_image


@pytest.mark.parametrize(
    ("mode", "fmt"),
    [("RGB", "PNG"), ("RGBA", "PNG"), ("P", "PNG"), ("L", "PNG"), ("CMYK", "JPEG")],
)
def test_resizes_to_max_dimension_as_png(mode, fmt):
    src = BytesIO()
    Image.new(mode, (4000, 2000)).save(src, format=fmt)

    out = _resize_image(src.getvalue(), max_dimension=1920)

    assert out is not None
    img = Image.open(BytesIO(out))
    assert img.format == "PNG"
    assert img.size == (1920, 960)


def test_invalid_bytes_return_none():
    assert _resize_image(b"not an image") is None

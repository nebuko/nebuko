"""Tests for the deterministic blob codec (issue #1560)."""

from __future__ import annotations

import base64
import gzip

import pytest

from nebuko.engine.lib.blob_codec import PREFIX, BlobDecodeError, decode_blob, encode_blob

TEXT = "héllo wörld — " * 50


def test_round_trip_encoded_and_plain():
    encoded = encode_blob(TEXT, threshold=10)
    assert encoded.startswith(PREFIX)
    assert decode_blob(encoded) == TEXT


def test_deterministic_with_fixed_gzip_header():
    first = encode_blob(TEXT, threshold=10)
    assert first == encode_blob(TEXT, threshold=10)
    gz = base64.b64decode(first[len(PREFIX) :])
    assert gz[:2] == b"\x1f\x8b"
    assert gz[4:8] == b"\x00\x00\x00\x00"
    assert gzip.decompress(gz).decode("utf-8") == TEXT


def test_below_threshold_is_plain_passthrough():
    short = "short"
    assert encode_blob(short, threshold=100) == short


def test_threshold_boundary_encodes_at_exact_size():
    text = "x" * 10
    assert encode_blob(text, threshold=10).startswith(PREFIX)
    assert encode_blob(text, threshold=11) == text


def test_threshold_measured_in_utf8_bytes():
    text = "é" * 5  # 5 characters, 10 bytes
    assert encode_blob(text, threshold=10).startswith(PREFIX)
    assert encode_blob(text, threshold=11) == text


def test_decode_plain_text_is_unchanged():
    assert decode_blob("just plain text") == "just plain text"


def _invalid_deflate_block() -> bytes:
    # Byte 10 is the first deflate header byte; 0x07 sets the reserved block type 3.
    raw = bytearray(gzip.compress(b"x" * 200, mtime=0))
    raw[10] = 0x07
    return bytes(raw)


@pytest.mark.parametrize(
    "blob",
    [
        PREFIX + "!!!not base64!!!",
        PREFIX + base64.b64encode(b"not gzip at all").decode("ascii"),
        PREFIX + base64.b64encode(gzip.compress(TEXT.encode())[:-8]).decode("ascii"),
        PREFIX + base64.b64encode(_invalid_deflate_block()).decode("ascii"),
    ],
    ids=["bad-base64", "valid-base64-not-gzip", "truncated-gzip", "invalid-deflate-block"],
)
def test_corrupt_input_raises_blob_decode_error(blob):
    with pytest.raises(BlobDecodeError, match="corrupt"):
        decode_blob(blob)


def test_blob_decode_error_is_value_error_with_cause():
    with pytest.raises(ValueError) as info:
        decode_blob(PREFIX + "!!!")
    assert isinstance(info.value, BlobDecodeError)
    assert info.value.__cause__ is not None

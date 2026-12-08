"""Deterministic gzip + base64 blob codec with a recognisable prefix (issue #1560).

Text at or above a UTF-8 byte threshold is encoded as ``PREFIX`` followed by the
base64 of a gzip stream written with ``mtime=0``, so the same input always yields
the same bytes. Shorter text passes through unchanged. A plain text that itself
starts with ``PREFIX`` is ambiguous and decodes as if it were encoded.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import zlib

PREFIX = "nbk-gz1:"


class BlobDecodeError(ValueError):
    """The payload after ``PREFIX`` is not valid base64 gzip UTF-8."""


def encode_blob(text: str, threshold: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) < threshold:
        return text
    compressed = gzip.compress(raw, compresslevel=9, mtime=0)
    return PREFIX + base64.b64encode(compressed).decode("ascii")


def decode_blob(blob: str) -> str:
    if not blob.startswith(PREFIX):
        return blob
    payload = blob[len(PREFIX) :]
    try:
        compressed = base64.b64decode(payload, validate=True)
        return gzip.decompress(compressed).decode("utf-8")
    except (binascii.Error, OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        raise BlobDecodeError(f"blob payload after {PREFIX!r} is corrupt: {exc}") from exc

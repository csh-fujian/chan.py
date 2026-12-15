# -*- coding: utf-8 -*-
"""chan_snapshot pickle 压缩格式测试（含旧库未压缩快照兼容）。"""

from __future__ import annotations

from WebAPI.incremental_engine import SNAPSHOT_MAGIC, _decode_snapshot, _encode_snapshot


def test_compressed_snapshot_roundtrip():
    raw = b"\x80\x05" + b"chan-state" * 10000
    encoded = _encode_snapshot(raw)

    assert encoded.startswith(SNAPSHOT_MAGIC)
    assert len(encoded) < len(raw)
    assert _decode_snapshot(encoded) == raw


def test_legacy_uncompressed_snapshot_still_loads():
    raw = b"\x80\x04legacy-pickle-bytes"
    assert _decode_snapshot(raw) == raw

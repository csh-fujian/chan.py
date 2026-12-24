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


class _FakeCtime:
    def __init__(self, ts):
        self.year, self.month, self.day = (int(x) for x in ts.split(" ")[0].split("-"))
        self.hour, self.minute, self.second = (int(x) for x in ts.split(" ")[1].split(":"))


class _FakeKlu:
    def __init__(self, ts):
        self.time = _FakeCtime(ts)


class _FakeGen:
    def __init__(self, items):
        self._items = items

    def __getitem__(self, idx):
        return self._items[idx]


class _FakeChan:
    """只模拟 chan[kl_type][-1][-1].time 这条取值链（CKLine_List → CKLine → CKLine_Unit）。"""

    def __init__(self, last_ts):
        self._klc = _FakeGen([_FakeKlu(last_ts)])
        self._kl_list = _FakeGen([self._klc])

    def __getitem__(self, key):
        return self._kl_list


def _patch_incremental(monkeypatch, chan, klus):
    from WebAPI import incremental_engine as ie

    monkeypatch.setattr(ie, "_load_pickle_chan", lambda data: chan)
    monkeypatch.setattr(ie, "_load_klus", lambda *a, **k: klus)
    sent = []

    class _Trigger:
        def trigger_load(self, inp):
            sent.append(inp)

    monkeypatch.setattr(chan, "trigger_load", lambda inp: sent.append(inp), raising=False)
    return sent


def test_incremental_cursor_lagging_behind_snapshot_is_raised(monkeypatch):
    """游标落后于快照最后一根 K 线时，续算起点抬到快照之后（不再把已有 K 线重复喂入）。"""
    from WebAPI import incremental_engine as ie

    chan = _FakeChan("2026-12-22 15:00:00")
    new_klu = _FakeKlu("2026-12-22 15:15:00")
    old_klu = _FakeKlu("2026-12-22 15:00:00")
    sent = _patch_incremental(monkeypatch, chan, [old_klu, new_klu])

    out = ie._compute_incremental("sh.600006", object(), "NONE", "2026-12-21 15:00:00", b"snap")

    assert out is chan
    assert len(sent) == 1
    assert [k.time.hour * 60 + k.time.minute for k in sent[0][list(sent[0])[0]]] == [15 * 60 + 15]


def test_incremental_snapshot_older_than_cursor_raises_for_full_fallback(monkeypatch):
    """快照落后于游标（会漏算中间 K 线）→ 抛错，由调用方回退全量。"""
    from WebAPI import incremental_engine as ie

    chan = _FakeChan("2026-12-20 15:00:00")
    _patch_incremental(monkeypatch, chan, [])

    try:
        ie._compute_incremental("sh.600006", object(), "NONE", "2026-12-22 15:00:00", b"snap")
    except RuntimeError as exc:
        assert "快照落后于游标" in str(exc)
    else:
        raise AssertionError("快照落后于游标时应抛出 RuntimeError")

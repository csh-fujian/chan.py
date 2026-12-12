"""证书读取与前缀剥离的单测（不触网、不依赖真实证书）。"""

from __future__ import annotations

import pytest

from tests.integration import licence_util
from tests.integration.licence_util import normalize_licence, read_licence


@pytest.mark.parametrize(
    "raw",
    [
        "mairui：XXX",
        "biyingapi:XXX",
        "XXX",
        "  mairui： XXX  ",
    ],
)
def test_normalize_licence_strips_vendor_prefix(raw):
    """厂商前缀（全角/半角冒号）与首尾空白都必须剥离。"""
    assert normalize_licence(raw) == "XXX"


def test_normalize_licence_handles_empty():
    assert normalize_licence(None) == ""
    assert normalize_licence("") == ""
    assert normalize_licence("   ") == ""


def test_read_licence_normalizes_env(monkeypatch):
    monkeypatch.setenv("MAIRUI_LICENCE", "mairui：ABC")
    assert read_licence() == "ABC"


def test_read_licence_falls_back_to_file(monkeypatch, tmp_path):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    path = tmp_path / "lisence.md"
    path.write_text("biyingapi:DEF\n", encoding="utf-8")
    monkeypatch.setattr(licence_util, "DEFAULT_LICENCE_PATHS", (path,))
    assert read_licence() == "DEF"


def test_read_licence_returns_empty_when_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    monkeypatch.setattr(
        licence_util, "DEFAULT_LICENCE_PATHS", (tmp_path / "missing.md",)
    )
    assert read_licence() == ""

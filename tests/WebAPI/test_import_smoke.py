# tests/WebAPI/test_import_smoke.py
import importlib

MODULES = [
    "WebAPI.app", "WebAPI.bsp_store", "WebAPI.pattern_store", "WebAPI.strategy_store",
    "WebAPI.monitor_store", "WebAPI.system_store", "WebAPI.wecom.push_store",
]

def test_key_modules_import():
    for name in MODULES:
        assert importlib.import_module(name) is not None

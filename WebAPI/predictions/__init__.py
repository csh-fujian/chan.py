# ruff: noqa: N999
"""预测底座（Phase 3）：可落账、可评估、可追溯的状态判定。

与 ``WebAPI/signals/`` 平行而非复用其表：``signal_outcome.signal_event_id``
是裸 INTEGER 无外键，两表 SERIAL id 会撞空间。本包只做「判定结果 → 台账」，
不改任何计算内核（``CChan`` 等）。
"""

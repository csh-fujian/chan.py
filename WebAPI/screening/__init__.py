# ruff: noqa: N999
"""选股：运行记录存储、因子与五个内置策略。

策略只读内存上下文（``StrategyContext``），不查询/写入任何 store；
DuckDB 仅批量读取日线。运行器（Task 4）负责取数、硬过滤与落库。
"""

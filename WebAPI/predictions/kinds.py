"""预测 kind 的单一注册表（Phase 3 Task 3.1）。

后续 Phase 4/5/6 只往 ``PREDICTION_KINDS`` 加行，不改结构（P1-2）。
``notify_event_type`` 本任务**只登记**，不写 ``route_store.DEFAULT_ROUTES``
——未实现的 kind 提前登记路由会让 ``routers/notify.py`` 产生空推送，统一
在 Phase 4 Task 4.5 接入。
"""

from __future__ import annotations

from typing import TypedDict


class PredictionKind(TypedDict):
    """一个预测类别的元数据（``PREDICTION_KINDS`` 的值类型）。"""

    label: str
    target_type: str  # stock / sector / market
    evaluable: bool  # 能否做个股 T+N 胜率评估（市场级/板块级一律 False）
    notify_event_type: str | None


PREDICTION_KINDS: dict[str, PredictionKind] = {
    "market_sentiment": {
        "label": "市场情绪周期",
        "target_type": "market",
        "evaluable": False,
        "notify_event_type": "prediction.market_sentiment",
    },
    "sector_flow": {
        "label": "板块资金方向",
        "target_type": "sector",
        "evaluable": False,
        "notify_event_type": "prediction.sector_flow",
    },
    "sector_mainline": {
        "label": "主线板块",
        "target_type": "sector",
        "evaluable": False,
        "notify_event_type": "prediction.sector_mainline",
    },
    "sector_ebb": {
        "label": "主线退潮",
        "target_type": "sector",
        "evaluable": False,
        "notify_event_type": "prediction.sector_ebb",
    },
    "sector_divergence": {
        "label": "分歧/转一致",
        "target_type": "sector",
        "evaluable": False,
        "notify_event_type": "prediction.sector_divergence",
    },
    "stock_pick": {
        "label": "选股候选",
        "target_type": "stock",
        "evaluable": True,
        "notify_event_type": "prediction.stock_pick",
    },
    "bsp_boost": {
        "label": "买卖点证据增强",
        "target_type": "stock",
        "evaluable": True,
        "notify_event_type": None,
    },
    "market_style": {
        "label": "市场风格",
        "target_type": "market",
        "evaluable": False,
        "notify_event_type": "prediction.market_style",
    },
    "institution_proxy": {
        "label": "机构行为代理",
        "target_type": "stock",
        # 只把「净买入突增」写入台账（无异常/样本不足只记任务统计），
        # target_key 是合法个股代码 → 可按 T+N 评估（计划 6.2 的验证口径）。
        "evaluable": True,
        "notify_event_type": None,
    },
}

#: 各 kind 的 verdict 枚举（Phase 4 起集中登记；Phase 3 的 verdict 仍在模块内
#: 定义）。模块常量从这里解包，避免「注册表与实现各写一套」漂移。
VERDICTS: dict[str, tuple[str, ...]] = {
    # Phase 3：情绪六态（判定在 ``sentiment.py``；该模块依赖 store，不能反向
    # import 本文件，故这里重列，测试断言两边一致防漂移）。
    "market_sentiment": ("升温", "高潮", "退潮", "冰点", "不明确", "样本不足"),
    # Phase 3：板块资金方向（判定在 ``sector_flow.py``）。
    "sector_flow": ("流入", "流出", "不明确"),
    "sector_mainline": ("主线", "潜伏", "拉高出货", "非主线"),
    "sector_ebb": ("退潮预警", "上涨中继", "无退潮信号"),
    "sector_divergence": ("一致", "进入分歧", "分歧转一致", "分歧转退潮"),
    # Phase 6.1：四维得分达标且拉开差距才算「明确」，否则「混合」；
    # 全缺失、全部低于阈值或只有单一维度 → 「不明确」。题材/避险恒为推断维度。
    "market_style": ("炒作情绪", "题材", "避险", "业绩", "混合", "不明确"),
    # Phase 6.2：只落「突增」；另两态只进任务统计（台账枚举仍完整登记）。
    "institution_proxy": ("机构席位净买入突增", "无异常", "样本不足"),
}

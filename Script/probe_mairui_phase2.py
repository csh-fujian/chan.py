# -*- coding: utf-8 -*-
"""Phase 2 麦蕊接口一次性实测脚本（**只读探针，不进入生产链路**）。

对应 ``调研与需求分析/plans/2026-12-12-phase2-新数据落库与直连Provider.md``
的 Task 2.0 Step 1：用 ``MairuiClient`` **单线程**逐端点打一次（保持默认
``min_interval``），把「HTTP 状态 / 返回类型 / 前 2 条记录（licence 脱敏）/
记录数 / 耗时」写进 JSON。任一端点异常只记录、不中断。

安全约定：
- 证书只从环境变量 ``MAIRUI_LICENCE`` 读取，**不写死、不落盘**；
  缺失时打印提示并以退出码 0 结束（不产生输出文件）。
- 输出中的字符串统一经 ``MairuiClient._sanitize`` / 本脚本的递归脱敏，
  licence 一律替换为 ``***``；端点字段只记录含 ``{licence}`` 占位符的模板。
- 单线程串行；``/hsrl/ssjy/all/`` 只打一次（文档限 1 次/分钟）。

用法（需要证书，本任务不执行）：

    MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/probe_mairui_phase2.py --out 调研与需求分析/_raw/phase2_probe.json

可选参数：``--date YYYY-MM-DD``（探针基准日，默认今天）、
``--code 000001``（个股类端点样例代码）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta

import requests

from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

LICENCE_ENV = "MAIRUI_LICENCE"

# 探针只做一次性只读测量；与 MairuiClient 内部超时保持一致（5s）。
_POST_TIMEOUT_SECONDS = 5.0


class _ProbeClient(MairuiClient):
    """在 MairuiClient 上补两点探针能力（不改生产客户端）。

    1. 记录最近一次响应的真实 HTTP 状态码（``last_status``）；
    2. 提供 ``post_json``——MairuiClient 目前只有 GET，而 ``/factor/batch``
       与 ``/factor/screen`` 是 POST。POST 复用本客户端的串行锁、限速、
       响应解析与 licence 脱敏；**不做退避重试**（探针每个端点只打一次，
       失败即记录，便于观察真实错误码）。
    """

    def __init__(self, licence: str, **kwargs):
        super().__init__(licence, **kwargs)
        self.last_status: int | None = None

    def _parse_response(self, response, safe_path: str):
        self.last_status = response.status_code
        return super()._parse_response(response, safe_path)

    def post_json(self, path: str, payload: dict, *, pro: bool = False):
        base_url = self._pro_base_url if pro else self._base_url
        url = f"{base_url}/{path.lstrip('/')}"
        safe_path = self._sanitize(path)
        with self._lock:
            self._throttle()
            try:
                response = self._session.post(
                    url,
                    json=payload,
                    timeout=_POST_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise MairuiError(
                    f"麦蕊请求网络异常：path={safe_path} "
                    f"({type(exc).__name__})",
                    code=None,
                    retryable=False,
                ) from exc
            return self._parse_response(response, safe_path)


def _sanitize_value(value, licence: str):
    """递归脱敏：任何字符串都替换掉 licence（输出前再兜一层）。"""
    if isinstance(value, str):
        return value.replace(licence, "***") if licence else value
    if isinstance(value, list):
        return [_sanitize_value(item, licence) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item, licence) for item in value)
    if isinstance(value, dict):
        return {
            _sanitize_value(key, licence): _sanitize_value(item, licence)
            for key, item in value.items()
        }
    return value


def _summarize(payload, licence: str) -> dict:
    """抽取「返回类型 / 记录数 / 前 2 条记录」。

    - 数组：直接取前 2 条；
    - ``{"code","msg","data":[...]}``：取 data 前 2 条；
    - 其他对象：记录顶层键，样例保留完整对象（通常很小）。
    """
    if isinstance(payload, list):
        return {
            "result_type": "list",
            "count": len(payload),
            "sample": _sanitize_value(payload[:2], licence),
        }
    if isinstance(payload, dict):
        data = payload.get("data")
        summary = {
            "result_type": "dict",
            "keys": sorted(str(key) for key in payload.keys()),
            "count": len(data) if isinstance(data, list) else 1,
        }
        summary["sample"] = _sanitize_value(
            data[:2] if isinstance(data, list) else payload, licence
        )
        return summary
    return {
        "result_type": type(payload).__name__,
        "count": 1,
        "sample": _sanitize_value(payload, licence),
    }


def _endpoint(group, name, method, path, *, params=None, body=None, note=""):
    """端点描述；``path`` 中的 ``{licence}`` 在真正请求时才代入。"""
    return {
        "group": group,
        "name": name,
        "method": method,
        "path": path,
        "params": params or {},
        "body": body,
        "note": note,
    }


def build_endpoints(probe_date: date, code: str) -> list[dict]:
    """计划 Task 2.0 表格里的全部端点（按组排列，逐端点只打一次）。"""
    day = probe_date.isoformat()
    factor_day = probe_date.strftime("%Y%m%d")
    window_start = (probe_date - timedelta(days=30)).strftime("%Y%m%d")
    window_end = probe_date.strftime("%Y%m%d")
    # lup/limit 与 lup/auction 的 st/et 为可选参数（YYYYMMDD）。
    lup_params = {"st": window_start, "et": window_end}
    transaction_params = {"st": window_start, "et": window_end}

    return [
        # ---------------------------------------------------------- 股池（5）
        _endpoint(
            "股池", "涨停股池", "GET",
            f"/hslt/ztgc/{day}/{{licence}}",
            note="字段名 lbc/zbc/zj/cje/hy/tj；hy 是否重复 6 次；回溯深度需另测",
        ),
        _endpoint(
            "股池", "跌停股池", "GET",
            f"/hslt/dtgc/{day}/{{licence}}",
            note="字段名是否与文档一致；回溯深度",
        ),
        _endpoint(
            "股池", "炸板股池", "GET",
            f"/hslt/zbgc/{day}/{{licence}}",
            note="字段名是否与文档一致；回溯深度",
        ),
        _endpoint(
            "股池", "强势股池", "GET",
            f"/hslt/qsgc/{day}/{{licence}}",
            note="字段名是否与文档一致；回溯深度",
        ),
        _endpoint(
            "股池", "次新股池", "GET",
            f"/hslt/cxgc/{day}/{{licence}}",
            note="字段名是否与文档一致；回溯深度",
        ),
        # ------------------------------------------------- 涨跌停 / 集合竞价
        _endpoint(
            "涨跌停表现", "个股涨跌停表现", "GET",
            f"/hsstock/lup/limit/{code}/{{licence}}",
            params=lup_params,
            note="vr 封成比 / fr 封流比 / bu 炸板次数 / sc 几板 / dy 几天 的实际字段与量纲",
        ),
        _endpoint(
            "集合竞价", "个股集合竞价", "GET",
            f"/hsstock/lup/auction/{code}/{{licence}}",
            params=lup_params,
            note="bp 竞昨比等字段是否存在",
        ),
        # ---------------------------------------------------------- 板块资金
        _endpoint(
            "板块资金", "概念板块资金", "GET",
            "/hibk/gnbk/{licence}",
            note="🔴 dm 实际是 gn_* 还是 BK*；记录数；t 格式；ac3/net3/... 是否齐全",
        ),
        _endpoint(
            "板块资金", "证监会行业资金", "GET",
            "/hibk/zjhhy/{licence}",
            note="dm 实际取值（文档 hangye_ZC39）；记录数；字段齐全性",
        ),
        _endpoint(
            "板块资金", "板块资金排名", "GET",
            "/hizj/bk/{licence}",
            note="t 是否同一快照；ac3/net3/ra3/... 是否齐全",
        ),
        _endpoint(
            "板块资金", "证监会行业资金排名", "GET",
            "/hizj/zjh/{licence}",
            note="t 是否同一快照；字段齐全性",
        ),
        # ---------------------------------------------------------- 个股资金
        _endpoint(
            "个股资金", "净流入排名", "GET",
            "/higg/jlr/{licence}",
            note="排名是否含全市场；字段名",
        ),
        _endpoint(
            "个股资金", "净流入率排名", "GET",
            "/higg/jlrl/{licence}",
            note="字段名与量纲",
        ),
        _endpoint(
            "个股资金", "主力净流入排名", "GET",
            "/higg/zljlr/{licence}",
            note="zljlr 字段名与量纲",
        ),
        _endpoint(
            "个股资金", "主力净流入率排名", "GET",
            "/higg/zljlrl/{licence}",
            note="zljlrl 字段名与量纲",
        ),
        _endpoint(
            "个股资金", "散户净流入排名", "GET",
            "/higg/shzlr/{licence}",
            note="shjlr/shzlr 字段名与量纲",
        ),
        _endpoint(
            "个股资金", "散户净流入率排名", "GET",
            "/higg/shjlrl/{licence}",
            note="字段名与量纲",
        ),
        _endpoint(
            "个股资金", "连续净流入", "GET",
            "/hizj/lxlr/{licence}",
            note="ts 是否可用（文档演示 URL 为空）",
        ),
        _endpoint(
            "个股资金", "个股阶段净流入 3 日", "GET",
            "/hizj/ggjd/3/{licence}",
            note="路径参数是否真为 3/5/10/20",
        ),
        _endpoint(
            "个股资金", "个股阶段净流入 5 日", "GET",
            "/hizj/ggjd/5/{licence}",
            note="路径参数是否真为 3/5/10/20",
        ),
        _endpoint(
            "个股资金", "个股阶段净流入 10 日", "GET",
            "/hizj/ggjd/10/{licence}",
            note="路径参数是否真为 3/5/10/20",
        ),
        _endpoint(
            "个股资金", "个股阶段净流入 20 日", "GET",
            "/hizj/ggjd/20/{licence}",
            note="路径参数是否真为 3/5/10/20",
        ),
        _endpoint(
            "个股资金", "个股资金总览", "GET",
            "/hizj/ggzl/{licence}",
            note="字段名与量纲",
        ),
        # ---------------------------------------------------------- 资金历史
        _endpoint(
            "资金历史", "个股历史成交", "GET",
            f"/hsstock/history/transaction/{code}/{{licence}}",
            params=transaction_params,
            note="73 字段实际名称；单侧 st/et 是否 422；主力净流入口径能否手算",
        ),
        # ---------------------------------------------------------- 板块归属
        _endpoint(
            "板块归属", "板块树", "GET",
            "/hszg/list/{licence}",
            note="树节点数与 gn_* 计数；isleaf 语义",
        ),
        _endpoint(
            "板块归属", "板块成分股", "GET",
            "/hszg/gg/sw_sysh/{licence}",
            note="返回是数组还是含 stocks 的对象；leaf_code 取值",
        ),
        _endpoint(
            "板块归属", "个股所属板块", "GET",
            f"/hszg/zg/{code}/{{licence}}",
            note="返回结构；代码格式（000001 或 000001.SZ）",
        ),
        _endpoint(
            "板块归属", "板块清单", "GET",
            "/hslt/sectorslist/{licence}",
            note="一级/二级结构；gn_* 计数",
        ),
        _endpoint(
            "板块归属", "一级板块清单", "GET",
            "/hslt/primarylist/{licence}",
            note="一级市场板块名称列表",
        ),
        _endpoint(
            "板块归属", "板块成分（按名称）", "GET",
            "/hslt/sectors/1000SW1交通运输/{licence}",
            note="参数是否必须是「一级市场板块名称」；返回结构",
        ),
        # ---------------------------------------------------------- 因子
        _endpoint(
            "因子", "因子列表", "GET",
            "/factor/list/{licence}",
            note="实际因子数与 tier 分布（不硬编码）",
        ),
        _endpoint(
            "因子", "因子分类", "GET",
            "/factor/categories/{licence}",
            note="分类清单",
        ),
        _endpoint(
            "因子", "批量因子查询", "POST",
            "/factor/batch/{licence}",
            body={
                "codes": ["600519", code],
                "factor_ids": ["pe_ttm"],
                "trade_date": factor_day,
            },
            note="50 股 × 20 因子上限；trade_date 历史截面是否可用；计 10 次",
        ),
        _endpoint(
            "因子", "多因子筛选", "POST",
            "/factor/screen/{licence}",
            body={
                "conditions": [
                    {"factor_id": "pe_ttm", "operator": "between", "value": [5, 30]}
                ],
                "order_by": "pe_ttm",
                "order": "desc",
                "page": 1,
                "page_size": 5,
            },
            note="POST /factor/screen；未加购返回 403；计 10 次",
        ),
        _endpoint(
            "因子", "因子历史", "GET",
            "/factor/history/pe_ttm/600519/{licence}",
            note="单股单因子 ≤365 点；计 5 次",
        ),
        _endpoint(
            "因子", "因子分位", "GET",
            "/factor/percentile/pe_ttm/600519/{licence}",
            note="字段与历史区间",
        ),
        # ---------------------------------------------------------- 全市场
        _endpoint(
            "全市场", "全市场实时快照", "GET",
            "/hsrl/ssjy/all/{licence}",
            note="文档限 1 次/分钟（只打一次）；响应体积；pc/cje 字段名",
        ),
    ]


def _error_payload(exc: Exception, client: _ProbeClient) -> dict:
    """异常统一成可 JSON 序列化的错误信息（message 已脱敏）。"""
    return {
        "type": type(exc).__name__,
        "code": getattr(exc, "code", None),
        "retryable": getattr(exc, "retryable", None),
        "message": client._sanitize(str(exc)),
    }


def run_endpoint(client: _ProbeClient, endpoint: dict, licence: str) -> dict:
    """执行单个端点：成功记录样本摘要，失败只记录错误，不抛出。"""
    path = endpoint["path"].format(licence=licence)
    started = time.monotonic()
    client.last_status = None
    row = {
        "group": endpoint["group"],
        "name": endpoint["name"],
        "method": endpoint["method"],
        "endpoint": endpoint["path"],  # 保留 {licence} 占位符，不落真实证书
        "params": _sanitize_value(endpoint["params"], licence),
        "note": endpoint["note"],
    }
    try:
        if endpoint["method"] == "POST":
            payload = client.post_json(path, endpoint["body"] or {})
        else:
            payload = client.get(path, params=endpoint["params"] or None)
    except MairuiError as exc:
        row.update(
            status=client.last_status,
            result_type=None,
            count=0,
            sample=[],
            error=_error_payload(exc, client),
        )
    except Exception as exc:  # noqa: BLE001 - 探针必须逐端点失败开放
        row.update(
            status=client.last_status,
            result_type=None,
            count=0,
            sample=[],
            error=_error_payload(exc, client),
        )
    else:
        row.update(status=client.last_status)
        row.update(_summarize(payload, licence))
        row["error"] = None
    row["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    return row


def _parse_probe_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--date 需要 YYYY-MM-DD，收到：{text!r}"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Phase 2 麦蕊接口一次性实测（只读、串行、licence 脱敏）",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="结果 JSON 输出路径（如 调研与需求分析/_raw/phase2_probe.json）",
    )
    parser.add_argument(
        "--date",
        type=_parse_probe_date,
        default=date.today(),
        help="探针基准日 YYYY-MM-DD（默认今天）",
    )
    parser.add_argument(
        "--code",
        default="000001",
        help="个股类端点样例代码（默认 000001）",
    )
    args = parser.parse_args(argv)

    licence = (os.environ.get(LICENCE_ENV) or "").strip()
    if not licence:
        print(
            f"未设置环境变量 {LICENCE_ENV}，跳过实测（不产生输出文件）。\n"
            f"用法：{LICENCE_ENV}=<证书> PYTHONPATH=. "
            f".venv/Scripts/python.exe Script/probe_mairui_phase2.py "
            f"--out <结果.json>",
            file=sys.stderr,
        )
        return 0

    client = _ProbeClient(licence)
    results = [
        run_endpoint(client, endpoint, licence)
        for endpoint in build_endpoints(args.date, args.code)
    ]

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "probe_date": args.date.isoformat(),
        "sample_code": args.code,
        "endpoint_count": len(results),
        "ok_count": sum(1 for row in results if row["error"] is None),
        "error_count": sum(1 for row in results if row["error"] is not None),
        "results": results,
    }

    out_path = os.path.abspath(args.out)
    out_dir = os.path.dirname(out_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
        fh.write("\n")

    print(
        f"实测完成：{payload['ok_count']}/{payload['endpoint_count']} 成功，"
        f"结果写入 {out_path}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

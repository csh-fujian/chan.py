# -*- coding: utf-8 -*-
"""Phase 6 Task 6.2 Step A-1：麦蕊龙虎榜（LHB）接口一次性实测探针。

对应 ``调研与需求分析/plans/2026-12-12-phase6-风格机构代理与LLM综合分析.md``
Task 6.2 Step A：用 ``MairuiClient`` **单线程**逐端点打一次（沿用其默认
``min_interval``），把「HTTP 状态 / 返回类型 / 记录数 / 前 2 条样例（licence
脱敏）/ 错误码 / 耗时」写进 JSON。任一端点异常只记录、不中断。

覆盖 5 个龙虎榜端点（来源：``调研与需求分析/01-麦蕊接口能力全景.md``
§2.3.2 / §3.4.10）：

1. 每日详情 ``/hilh/mrxq/{licence}``；
2. 个股上榜统计 ``/hilh/ggsb/{n}/{licence}``；
3. 营业部上榜统计 ``/hilh/yybsb/{n}/{licence}``；
4. 机构席位追踪 ``/hilh/jgxw/{n}/{licence}``；
5. 机构席位成交明细 ``/hilh/xwmx/{licence}``。

每个端点探测两类形态：

- **文档路径（确定）**：路径与参数来自接口文档；
- **待确认路径（结果里 ``path_unconfirmed=true``）**：用于回答 Task 6.2 A-2
  的「历史深度 / 按日期或按代码取数」问题。文档没有给出这些形态，**路径是
  待验证候选而非既定事实**，脚本内以 ``TODO`` 标注；实测若 404 / 非 JSON
  即可否定，不要把它们当成已确认端点。

安全约定：
- 证书只从环境变量 ``MAIRUI_LICENCE`` 读取，**不写死、不落盘**；缺失时打印
  提示并以退出码 0 结束（不产生输出文件）。
- 输出中的字符串统一经递归脱敏，licence 一律替换为 ``***``；端点只记录含
  ``{licence}`` 占位符的模板，不记录真实 URL。
- 单线程串行，沿用 ``MairuiClient`` 的 ``min_interval`` 限速与重试逻辑。

用法（需要证书；本 Step 只写脚本，不执行网络实测）：

    MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/probe_mairui_lhb.py --out 调研与需求分析/_raw/lhb_probe.json

可选参数：
- ``--date YYYY-MM-DD``：探针基准日，默认最近工作日；周末无龙虎榜数据。
- ``--code 000001``：个股类候选路径的样例代码。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta

# 允许直接 `python Script/probe_mairui_lhb.py` 运行（sys.path[0] 是 Script/，
# 不含仓库根），从而无需额外设置 PYTHONPATH。
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError  # noqa: E402

LICENCE_ENV = "MAIRUI_LICENCE"

#: 统计类接口（ggsb / yybsb / jgxw）的 n 参数；文档取值为 5/10/30/60。
DEFAULT_WINDOW_N = 5


class _ProbeClient(MairuiClient):
    """在 ``MairuiClient`` 上补一个探针能力（不改生产客户端）。

    记录最近一次响应的真实 HTTP 状态码 ``last_status``；请求、限速、响应解析
    与 licence 脱敏全部复用父类实现。
    """

    def __init__(self, licence: str, **kwargs):
        super().__init__(licence, **kwargs)
        self.last_status: int | None = None

    def _parse_response(self, response, safe_path: str):
        self.last_status = response.status_code
        return super()._parse_response(response, safe_path)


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
    - ``{"data": [...]}``：取 data 前 2 条；
    - 每日详情这类「顶层若干榜单数组」：记录各榜单长度，样例取第一个非空榜单。
    """
    if isinstance(payload, list):
        return {
            "result_type": "list",
            "count": len(payload),
            "sample": _sanitize_value(payload[:2], licence),
        }

    if isinstance(payload, dict):
        summary = {
            "result_type": "dict",
            "keys": sorted(str(key) for key in payload.keys()),
        }
        data = payload.get("data")
        if isinstance(data, list):
            summary["count"] = len(data)
            summary["sample"] = _sanitize_value(data[:2], licence)
            return summary

        list_lengths = {
            str(key): (len(item) if isinstance(item, list) else None)
            for key, item in payload.items()
        }
        summary["count"] = sum(
            length for length in list_lengths.values() if isinstance(length, int)
        )
        summary["list_lengths"] = list_lengths
        first_list = next(
            (item for item in payload.values() if isinstance(item, list) and item),
            None,
        )
        summary["sample"] = _sanitize_value(
            first_list[:2] if first_list else payload,
            licence,
        )
        return summary

    return {
        "result_type": type(payload).__name__,
        "count": 1,
        "sample": _sanitize_value(payload, licence),
    }


def _endpoint(
    group: str,
    name: str,
    path: str,
    *,
    params: dict | None = None,
    note: str = "",
    path_unconfirmed: bool = False,
) -> dict:
    """端点描述；``path`` 中的 ``{licence}`` 在真正请求时才代入。"""
    return {
        "group": group,
        "name": name,
        "method": "GET",
        "path": path,
        "params": params or {},
        "note": note,
        "path_unconfirmed": path_unconfirmed,
    }


def build_endpoints(probe_date: date, code: str) -> list[dict]:
    """5 个龙虎榜端点的「文档路径 + 待确认路径」清单。"""
    day = probe_date.isoformat()
    n = DEFAULT_WINDOW_N

    return [
        # ------------------------------------------------ 1. 每日详情
        _endpoint(
            "每日详情",
            "每日详情（当日快照，文档路径）",
            "/hilh/mrxq/{licence}",
            note="文档：无参数；每日 20:00；返回 12 类榜单数组（dpl7/z20/...）",
        ),
        # TODO(待确认)：文档未给出「按日期」取历史每日详情的路径与日期格式。
        _endpoint(
            "每日详情",
            "每日详情（按日期，待确认）",
            f"/hilh/mrxq/{day}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：按日期形态与日期格式均未在文档中给出",
        ),
        # TODO(待确认)：文档未给出「按代码」过滤每日详情的路径。
        _endpoint(
            "每日详情",
            "每日详情（按代码，待确认）",
            f"/hilh/mrxq/{code}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：按代码形态未在文档中给出",
        ),
        # ------------------------------------------------ 2. 个股上榜统计
        _endpoint(
            "个股上榜统计",
            "个股上榜统计（文档路径）",
            f"/hilh/ggsb/{n}/{{licence}}",
            note="文档：n=5/10/30/60；字段 count/totalb/totals/netp/xb/xs",
        ),
        # TODO(待确认)：统计接口能否按日期回补历史尚未知。
        _endpoint(
            "个股上榜统计",
            "个股上榜统计（按日期，待确认）",
            f"/hilh/ggsb/{n}/{day}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：历史回补形态与日期格式未在文档中给出",
        ),
        # ------------------------------------------------ 3. 营业部上榜统计
        _endpoint(
            "营业部上榜统计",
            "营业部上榜统计（文档路径）",
            f"/hilh/yybsb/{n}/{{licence}}",
            note="文档：n=5/10/30/60；字段 yybmc/count/totalb/bcount/totals/scount/top3",
        ),
        # TODO(待确认)：同上，历史回补形态未知。
        _endpoint(
            "营业部上榜统计",
            "营业部上榜统计（按日期，待确认）",
            f"/hilh/yybsb/{n}/{day}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：历史回补形态与日期格式未在文档中给出",
        ),
        # ------------------------------------------------ 4. 机构席位追踪
        _endpoint(
            "机构席位追踪",
            "机构席位追踪（文档路径）",
            f"/hilh/jgxw/{n}/{{licence}}",
            note="文档：n=5/10/30/60；字段 dm/mc/be/bcount/se/scount/ende",
        ),
        # TODO(待确认)：机构席位追踪能否按日期回补历史尚未知。
        _endpoint(
            "机构席位追踪",
            "机构席位追踪（按日期，待确认）",
            f"/hilh/jgxw/{n}/{day}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：历史回补形态与日期格式未在文档中给出",
        ),
        # ------------------------------------------------ 5. 机构席位成交明细
        _endpoint(
            "机构席位成交明细",
            "机构席位成交明细（文档路径）",
            "/hilh/xwmx/{licence}",
            note="文档：无参数；仅近 5 个交易日、按日期倒序；字段 dm/mc/t/buy/sell/type",
        ),
        # TODO(待确认)：文档只说明「近五个交易日」，更早历史如何取未知。
        _endpoint(
            "机构席位成交明细",
            "机构席位成交明细（按日期，待确认）",
            f"/hilh/xwmx/{day}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：历史回补形态与日期格式未在文档中给出",
        ),
        # TODO(待确认)：文档未给出按代码过滤形态。
        _endpoint(
            "机构席位成交明细",
            "机构席位成交明细（按代码，待确认）",
            f"/hilh/xwmx/{code}/{{licence}}",
            path_unconfirmed=True,
            note="TODO 待实测：按代码过滤形态未在文档中给出",
        ),
    ]


def _error_payload(exc: Exception, licence: str) -> dict:
    """异常统一成可 JSON 序列化的错误信息（message 已脱敏）。"""
    return {
        "type": type(exc).__name__,
        "code": getattr(exc, "code", None),
        "retryable": getattr(exc, "retryable", None),
        "message": _sanitize_value(str(exc), licence),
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
        # 只记录 {licence} 占位模板，绝不落真实证书。
        "path_template": endpoint["path"],
        "path_unconfirmed": endpoint["path_unconfirmed"],
        "params": _sanitize_value(endpoint["params"], licence),
        "note": endpoint["note"],
    }
    try:
        payload = client.get(path, params=endpoint["params"] or None)
    except MairuiError as exc:
        row.update(
            http_status=client.last_status,
            result_type=None,
            count=0,
            sample=[],
            error_code=exc.code,
            error=_error_payload(exc, licence),
        )
    except Exception as exc:  # noqa: BLE001 - 探针必须逐端点失败开放
        row.update(
            http_status=client.last_status,
            result_type=None,
            count=0,
            sample=[],
            error_code=None,
            error=_error_payload(exc, licence),
        )
    else:
        row["http_status"] = client.last_status
        row.update(_summarize(payload, licence))
        row["error_code"] = None
        row["error"] = None
    row["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    return row


def _last_workday(today: date) -> date:
    """回退到最近的工作日（周一至周五）；不识别法定节假日。"""
    probe = today
    while probe.weekday() >= 5:
        probe -= timedelta(days=1)
    return probe


def _parse_probe_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--date 需要 YYYY-MM-DD，收到：{text!r}"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="麦蕊龙虎榜端点一次性实测（只读、串行、licence 脱敏）",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="结果 JSON 输出路径（如 调研与需求分析/_raw/lhb_probe.json）",
    )
    parser.add_argument(
        "--date",
        type=_parse_probe_date,
        default=None,
        help="探针基准日 YYYY-MM-DD（默认最近工作日；周末无龙虎榜数据）",
    )
    parser.add_argument(
        "--code",
        default="000001",
        help="个股类候选路径的样例代码（默认 000001）",
    )
    args = parser.parse_args(argv)

    licence = (os.environ.get(LICENCE_ENV) or "").strip()
    if not licence:
        print(
            f"未设置环境变量 {LICENCE_ENV}，跳过实测（不产生输出文件）。\n"
            f"用法：{LICENCE_ENV}=<证书> PYTHONPATH=. "
            f".venv/Scripts/python.exe Script/probe_mairui_lhb.py "
            f"--out <结果.json>",
            file=sys.stderr,
        )
        return 0

    today = date.today()
    if args.date is None:
        probe_date = _last_workday(today)
        if probe_date != today:
            print(
                f"注意：今天 {today.isoformat()} 是周末，龙虎榜无数据，"
                f"已回退到最近工作日 {probe_date.isoformat()}；"
                f"如遇法定节假日请用 --date 指定。",
                file=sys.stderr,
            )
    else:
        probe_date = args.date
        if probe_date.weekday() >= 5:
            print(
                f"注意：{probe_date.isoformat()} 是周末，龙虎榜通常无数据，"
                f"接口可能返回空。",
                file=sys.stderr,
            )

    client = _ProbeClient(licence)
    results = [
        run_endpoint(client, endpoint, licence)
        for endpoint in build_endpoints(probe_date, args.code)
    ]

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "probe_date": probe_date.isoformat(),
        "sample_code": args.code,
        "window_n": DEFAULT_WINDOW_N,
        "endpoint_count": len(results),
        "confirmed_path_count": sum(
            1 for row in results if not row["path_unconfirmed"]
        ),
        "unconfirmed_path_count": sum(
            1 for row in results if row["path_unconfirmed"]
        ),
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
        f"实测完成：{payload['ok_count']}/{payload['endpoint_count']} 成功"
        f"（确定路径 {payload['confirmed_path_count']}，"
        f"待确认 {payload['unconfirmed_path_count']}），"
        f"结果写入 {out_path}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

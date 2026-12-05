# -*- coding: utf-8 -*-
"""形态预测端到端验证（离线 DuckDB）：序列化 / 落库行两条链路都要带预测三态。

运行：.venv/bin/python Debug/test_pattern_predict_e2e.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                                    # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE                  # noqa: E402
from WebAPI.pattern_detector import hit_to_row, run_detection, _klus  # noqa: E402
from WebAPI.serializer import _predict_payload                        # noqa: E402

_pass = 0
_fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1
        print(f"  [PASS] {name}")
    else:
        _fail += 1
        print(f"  [FAIL] {name}")


def main():
    code = "sz.000001"
    chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                 lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
    kl = chan[KL_TYPE.K_DAY]
    candles = _klus(kl)
    hits = [h for h in run_detection(kl.bi_list, kl) if h.direction == "buy"]
    pred_hits = [h for h in hits if h.pre_idx is not None]
    print(f"K 线 {len(candles)} 根，买向信号 {len(hits)} 个，其中 {len(pred_hits)} 个有预测点")
    check("存在预测点", len(pred_hits) > 0)
    if not pred_hits:
        return summarize()

    h = pred_hits[0]

    # 1) 序列化 payload（K 线页降级路径）
    p = _predict_payload(h, candles, len(candles))
    check("序列化含 pre_idx", p and p["pre_idx"] == h.pre_idx)
    check("序列化含三态", p and p["outcome"] in ("pending", "confirmed", "failed"))
    check("序列化含证据", p and isinstance(p.get("evidence"), dict))
    check("序列化 pre_time 非空", bool(p.get("pre_time")))
    # JSON 可序列化（detail 要落 JSONB）
    check("payload 可 JSON 序列化", json.dumps(p, ensure_ascii=False) is not None)

    # 2) 落库行 detail
    row = hit_to_row(h, code, "K_DAY", "QFQ", candles)
    detail = json.loads(row[10])
    check("落库 detail 含 predict", "predict" in detail)
    if "predict" in detail:
        d = detail["predict"]
        check("落库三态一致", d["outcome"] == h.pre_outcome)
        check("落库预点一致", d["pre_idx"] == h.pre_idx)
        check("落库含证据", isinstance(d.get("evidence"), dict))

    # 3) 预测点不得晚于确认点（全局不变量）。
    # 允许 pre_idx == confirm_idx：杯柄的口径是「放量底分型形成即预测点」，
    # 而课本级杯柄的底分型右根往往就是突破根本身（sh.600007 2019-07-10），
    # 语义是「当根即为启动点」，不是事后预测。pre_idx > confirm_idx 仍是错误。
    bad = [x for x in pred_hits
           if x.breakout.confirm_idx is not None and x.pre_idx > x.breakout.confirm_idx]
    check("全部预测点不晚于确认点", not bad)
    if bad:
        for x in bad[:5]:
            print(f"    {x.pattern_type} pre={x.pre_idx} confirm={x.breakout.confirm_idx}")

    # 4) 无预测点时 detail 不含 predict（存量行语义保持）
    none_hits = [h for h in hits if h.pre_idx is None]
    if none_hits:
        row2 = hit_to_row(none_hits[0], code, "K_DAY", "QFQ", candles)
        check("无预测点时不落 predict 键", "predict" not in json.loads(row2[10]))

    return summarize()


def summarize():
    print(f"\n结果: PASS={_pass} FAIL={_fail}")
    sys.exit(1 if _fail else 0)


if __name__ == "__main__":
    main()
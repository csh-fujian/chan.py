# 卖向十二形态 + 预测点 最终校验（补 pre_ref_price 落库后）
#
# 校验四件事：
#   1. 14 种卖向 pattern_type 全部有落库行
#   2. 带 predict 的卖向行中 pre_ref_price 非空（本次重算的目的）
#   3. 结构类 pre_date < confirm_time_key；蜡烛类 pre_date > pattern_date（三态不变量）
#   4. pre_outcome 只取 pending / confirmed / failed
import sys
import json

sys.path.insert(0, '.')

import psycopg2

SELL_TYPES = [
    # 原 5 种
    'dark_cloud_cover', 'high_engulfing', 'high_engulfing_gap',
    'shooting_star', 'hanging_man',
    # 十二种逃顶新增 9 种
    'double_top', 'triple_top', 'head_shoulders_top', 'rounding_top',
    'box_top', 'bearish_harami', 'deluge', 'counter_attack', 'evening_star',
]
# 蜡烛类：确认点即形态日，pre_idx 在其之后
CANDLE_TYPES = {
    'dark_cloud_cover', 'high_engulfing', 'high_engulfing_gap',
    'shooting_star', 'hanging_man', 'bearish_harami', 'deluge',
    'counter_attack', 'evening_star',
}

DSN = ("host=127.0.0.1 port=5432 dbname=chan "
       "user=postgres password=postgres")


def main() -> int:
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    fails: list[str] = []

    # 1) 每种卖向类型的落库行数与带预测行数
    print('=== 1. 各卖向类型落库统计 ===')
    print(f"{'pattern_type':<22}{'rows':>8}{'with_predict':>14}{'pre_ref_ok':>12}")
    for t in SELL_TYPES:
        cur.execute(
            "SELECT count(*), "
            "count(*) FILTER (WHERE detail->'predict' IS NOT NULL) "
            "FROM pattern_signal WHERE pattern_type=%s AND direction='sell'", (t,))
        rows, wpred = cur.fetchone()
        if rows == 0:
            fails.append(f'{t}: 落库 0 行')
        cur.execute(
            "SELECT count(*) FROM pattern_signal "
            "WHERE pattern_type=%s AND direction='sell' "
            "AND detail->'predict'->>'pre_ref_price' IS NOT NULL", (t,))
        ok = cur.fetchone()[0]
        print(f'{t:<22}{rows:>8}{wpred:>14}{ok:>12}')
        if wpred and ok < wpred:
            fails.append(f'{t}: 带预测 {wpred} 行，其中 {wpred - ok} 行缺 pre_ref_price')

    # 汇总
    cur.execute(
        "SELECT count(*), count(*) FILTER (WHERE detail->'predict' IS NOT NULL), "
        "count(*) FILTER (WHERE detail->'predict'->>'pre_ref_price' IS NOT NULL) "
        "FROM pattern_signal WHERE direction='sell'")
    total, wpred, ok = cur.fetchone()
    print(f'\n卖向合计: {total} 行 / 带预测 {wpred} / pre_ref_price 非空 {ok}')
    if wpred and ok < wpred:
        fails.append(f'卖向汇总: 带预测 {wpred}，缺 pre_ref_price {wpred - ok}')

    # 2) 三态分布
    print('\n=== 2. 预测三态分布（卖向） ===')
    cur.execute(
        "SELECT detail->'predict'->>'outcome' AS oc, count(*) "
        "FROM pattern_signal WHERE direction='sell' "
        "AND detail->'predict' IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")
    for oc, n in cur.fetchall():
        print(f'  {oc or "(null)"}: {n}')
        if oc not in ('pending', 'confirmed', 'failed'):
            fails.append(f'非法 outcome: {oc} ({n} 行)')

    # 3) 位置不变量：结构类 pre_date < confirm；蜡烛类 pre_date > pattern_date
    #
    # 只校验 confirmed=true 的行：未确认行（detail.confirmed=false）没有确认点，
    # hit_to_row 把整行锚定在**预测 K 线**上，confirm_time_key == pre_date 是
    # 设计使然（现行语义：预测行的语义事件就是预测点本身），不是违规。
    print('\n=== 3. 预测点在时间轴上的位置 ===')
    struct_types = [t for t in SELL_TYPES if t not in CANDLE_TYPES]
    cur.execute(
        "SELECT count(*) FROM pattern_signal WHERE direction='sell' "
        "AND pattern_type = ANY(%s) AND detail->'predict' IS NOT NULL "
        "AND detail->>'confirmed' = 'true' "
        "AND (detail->'predict'->>'pre_date')::timestamp >= confirm_time_key::timestamp",
        (struct_types,))
    n_struct_bad = cur.fetchone()[0]
    cur.execute(
        "SELECT count(*) FROM pattern_signal WHERE direction='sell' "
        "AND pattern_type = ANY(%s) AND detail->'predict' IS NOT NULL "
        "AND (detail->'predict'->>'pre_date')::timestamp <= pattern_date::timestamp",
        (list(CANDLE_TYPES),))
    n_candle_bad = cur.fetchone()[0]
    print(f'  结构类 pre_date >= confirm_time_key 违规: {n_struct_bad}')
    print(f'  蜡烛类 pre_date <= pattern_date     违规: {n_candle_bad}')
    if n_struct_bad:
        fails.append(f'结构类预测点位置违规 {n_struct_bad} 行')
    if n_candle_bad:
        fails.append(f'蜡烛类预测点位置违规 {n_candle_bad} 行')

    # 4) 抽样
    print('\n=== 4. 抽样（each type 最近 1 条） ===')
    for t in SELL_TYPES:
        cur.execute(
            "SELECT code, pattern_date, "
            "detail->'predict'->>'pre_date', "
            "detail->'predict'->>'pre_price', "
            "detail->'predict'->>'pre_ref_price', "
            "detail->'predict'->>'outcome' "
            "FROM pattern_signal WHERE pattern_type=%s AND direction='sell' "
            "AND detail->'predict' IS NOT NULL "
            "ORDER BY pattern_date DESC LIMIT 1", (t,))
        row = cur.fetchone()
        if row:
            print(f'  {t:<20} {row[0]} 形态日 {row[1]} '
                  f'预点 {row[2]} @{row[3]} 参考线 {row[4]} [{row[5]}]')

    cur.close()
    conn.close()

    print('\n' + ('=' * 50))
    if fails:
        print(f'FAIL（{len(fails)} 项）:')
        for f in fails:
            print('  -', f)
        return 1
    print('PASS：全部校验通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())

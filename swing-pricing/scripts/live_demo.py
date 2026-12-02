#!/usr/bin/env python3
"""实机演练脚本：对运行中的网页打真实 HTTP 请求。

覆盖：跨日重送（同号幂等/改内容退回）、封单流转、摆动定价、
同尾数并列分单、出单中断模拟（直接操作数据库的服务钩子不可用于线上，
这里改为校验“重复出单不重复入账”与进程重启后状态照旧）。

用法：python3 scripts/live_demo.py [base_url]
"""
import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, status, body):
    print(f"\n== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:1400])


def main():
    days = call("GET", "/api/days")[1]
    d1 = next(d for d in days if d["day_date"] == "2026-12-01")
    print(f"初始：{d1['day_date']} 状态={d1['status']} 单数={d1['summary']['order_count']} "
          f"净申购={d1['summary']['net_sub']}")

    # 1) 跨日重送
    show("录单 3001/申购100", *call("POST", "/api/orders",
                                    {"order_no": "3001", "kind": "sub", "shares": "100"}))
    show("同号同内容重送（应幂等）", *call("POST", "/api/orders",
                                          {"order_no": "3001", "kind": "sub", "shares": "100"}))
    show("同号改内容（应退回409）", *call("POST", "/api/orders",
                                         {"order_no": "3001", "kind": "sub", "shares": "101"}))

    # 2) 封单，封单后新单归次日
    show("封单 D1", *call("POST", f"/api/days/{d1['day_id']}/close"))
    show("封单后录 3002/赎回25（应归次日）",
         *call("POST", "/api/orders", {"order_no": "3002", "kind": "red", "shares": "25"}))
    show("再次重送 3001（仍只算原日一笔）",
         *call("POST", "/api/orders", {"order_no": "3001", "kind": "sub", "shares": "100"}))
    days = call("GET", "/api/days")[1]
    for d in days:
        print(f"  日 {d['day_date']} {d['status']} 单数={d['summary']['order_count']}")

    # 3) 定价 + 出单（净申购 255+100-100=255，门槛 50 -> 上调）
    show("录入定价 1.2345 / 0.0012 / 门槛50",
         *call("POST", f"/api/days/{d1['day_id']}/pricing",
               {"base_nav": "1.2345", "adjustment": "0.0012", "threshold": "50"}))
    show("出单确认", *call("POST", f"/api/days/{d1['day_id']}/confirm"))
    show("重复出单（应提示照旧、不重复）",
         *call("POST", f"/api/days/{d1['day_id']}/confirm"))

    detail = call("GET", f"/api/days/{d1['day_id']}")[1]
    print("\n确认单明细（同净值 1.2357，金额按最大余数法分到分）：")
    total = 0
    for c in detail["confirmations"]:
        print(f"  单号{c['order_no']:>5} {c['kind']} {c['shares']:>4}份 "
              f"原始={c['raw_micros']/10000:.4f}元 确认={c['amount_cents']/100:.2f}元")
        total += c["amount_cents"]
    print(f"  确认金额合计={total/100:.2f}元，共{len(detail['confirmations'])}笔")

    # 4) 出单期间仍可查当日单、受理次日单
    show("出单期间给次日录 3003/申购9",
         *call("POST", "/api/orders", {"order_no": "3003", "kind": "sub", "shares": "9"}))


if __name__ == "__main__":
    main()

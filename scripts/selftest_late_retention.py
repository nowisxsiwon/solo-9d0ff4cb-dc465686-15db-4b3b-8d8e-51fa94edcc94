#!/usr/bin/env python3
"""针对“滚动保留抓取记录时丢失迟到结果”的时序回归自测。

复现并验证的时序：
  A. 先让一笔抓取延迟（在途），连续切换实例并完成超过历史上限 HISTORY_LIMIT
     的抓取：旧轮在途记录在整个滚动淘汰过程中必须一直保留，已结束记录始终
     不超过上限；延迟回包成功结束（以服务端日志为落账证据），且不改动当前轮
     基线与全局告警。回包落账后它作为最旧的已结束记录按上限正常淘汰。
  B. 同样的延迟 + 少量（远不到上限）切换：回包结束后记录留在页面可见窗口内，
     标记为 stale“已丢弃（迟到回包）”，同样不改基线/告警。
  C. 无在途钉住时，历史记录严格按 HISTORY_LIMIT 淘汰。

用法：
  # 服务端需放宽抓取超时，保证 8s 延迟回包不会先触发客户端超时：
  SCRAPE_TIMEOUT=20 python app.py
  python3 -I scripts/selftest_late_retention.py [base_url]
"""
import json
import sys
import time
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000"
PASS, FAIL = 0, 0
# 与服务端 SCRAPE_TIMEOUT=20 配套：8s 足够 31 轮快速切换跑完，又短于抓取超时
DELAY_SECONDS = 8


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def state():
    return call("GET", "/api/state")[1]


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def find_scrape(st, scrape_id):
    for s in st["scrapes"]:
        if s["scrape_id"] == scrape_id:
            return s
    return None


def wait_complete(scrape_id, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = find_scrape(state(), scrape_id)
        if s is not None and s["status"] != "in_flight":
            return s
        time.sleep(0.2)
    raise AssertionError(f"抓取 #{scrape_id} 超时未完成")


def churn_rounds(n, pin_id):
    """连续切换 n 轮并各完成一笔抓取；每轮断言钉住记录仍在途。返回最终状态。"""
    for i in range(n):
        status, sw = call("POST", "/api/switch", {})
        assert status == 200, (status, sw)
        call("POST", "/api/incr", {"instance": sw["active_instance"],
                                   "requests": 100, "failures": 1})
        status, sc = call("POST", "/api/scrape")
        assert status == 200, (status, sc)
        wait_complete(sc["scrape_id"])
        pinned = find_scrape(state(), pin_id)
        assert pinned is not None and pinned["status"] == "in_flight", (
            f"第 {i + 1} 轮后钉住记录异常：{pinned}")
    return state()


def setup_alarm():
    """制造并确认一个全局告警，作为迟到回包不得改动的对照。"""
    call("POST", "/api/reset")
    call("POST", "/api/clear-faults")
    call("POST", "/api/incr", {"instance": "A", "requests": 100, "failures": 0})
    status, data = call("POST", "/api/scrape")
    wait_complete(data["scrape_id"])  # 基线
    call("POST", "/api/incr", {"instance": "A", "requests": 100, "failures": 30})
    status, data = call("POST", "/api/scrape")
    wait_complete(data["scrape_id"])  # 30/100 = 30% -> 告警
    assert state()["alarm_active"] is True


def main():
    print(f"目标：{BASE}")

    # ===================================================================
    # 阶段 A：延迟在途 + 超上限滚动（核心回归）
    # ===================================================================
    print("== 阶段A：旧轮在途记录穿越 31 轮超上限滚动 ==")
    setup_alarm()
    call("POST", "/api/delay", {"seconds": DELAY_SECONDS})
    status, data = call("POST", "/api/scrape")
    check("延迟抓取发起成功", status == 200, str((status, data)))
    late_id, late_round = data["scrape_id"], data["round_id"]
    s = find_scrape(state(), late_id)
    check("在途记录已入表且尚未 stale",
          s is not None and s["status"] == "in_flight" and s["stale"] is False)

    st = churn_rounds(31, late_id)
    check("连续 31 轮超上限滚动后，旧轮在途记录始终保留且仍在途", True)

    pinned = find_scrape(st, late_id)
    in_flight_records = [x for x in st["scrapes"] if x["status"] == "in_flight"]
    finished_records = [x for x in st["scrapes"] if x["status"] != "in_flight"]
    print(f"  当前表内 {len(st['scrapes'])} 条：在途 {len(in_flight_records)} 条，"
          f"已结束 {len(finished_records)} 条（上限 30）")
    check("在途期间仅 1 条钉住记录", len(in_flight_records) == 1
          and in_flight_records[0]["scrape_id"] == late_id)
    check("已结束记录始终不超过历史上限(30)", len(finished_records) <= 30)
    check("表内总数 = 30 条已结束 + 1 条钉住在途", len(st["scrapes"]) == 31)
    check("钉住记录属于旧轮次", pinned["round_id"] == late_round
          and pinned["round_id"] != st["current_round_id"])

    baseline_before = (st["round"]["baseline"] or {}).get("scrape_id")
    alarm_before = st["alarm_active"]
    check("对照：当前轮基线存在且不来自迟到抓取",
          baseline_before is not None and baseline_before != late_id)
    check("对照：全局告警置位（迟到回包尚未到达）", alarm_before is True)

    # 等回包结束。落账后它是最旧的已结束记录，会被上限立刻淘汰，
    # 因此以“记录离开在途 + 服务端日志”作为成功落账为 stale 的证据。
    deadline = time.monotonic() + DELAY_SECONDS + 15
    while time.monotonic() < deadline:
        pinned = find_scrape(state(), late_id)
        if pinned is None or pinned["status"] != "in_flight":
            break
        time.sleep(0.2)
    check("延迟回包已结束（记录离开在途或按上限淘汰）",
        pinned is None or pinned["status"] != "in_flight", str(pinned))

    st = state()
    check("迟到回包不改全局告警", st["alarm_active"] == alarm_before and alarm_before is True,
          f"before={alarm_before}, after={st['alarm_active']}")
    check("迟到回包不改当前轮基线",
          (st["round"]["baseline"] or {}).get("scrape_id") == baseline_before)
    check("回包结束后无在途记录",
          all(x["status"] != "in_flight" for x in st["scrapes"]))
    check("回包结束后表内总数严格不超过历史上限(30)", len(st["scrapes"]) <= 30)
    log_text = " ".join(l["message"] for l in st["logs"])
    check("日志留有“迟到回包整体丢弃”痕迹",
          f"#{late_id}" in log_text and "迟到" in log_text and "丢弃" in log_text,
          log_text[:200])

    # ===================================================================
    # 阶段 B：不超限，已丢弃标记必须留在页面可见窗口
    # ===================================================================
    print("== 阶段B：少量切换后，迟到回包在页面标为已丢弃且可见 ==")
    setup_alarm()
    call("POST", "/api/delay", {"seconds": DELAY_SECONDS})
    status, data = call("POST", "/api/scrape")
    late2, round2 = data["scrape_id"], data["round_id"]
    st = churn_rounds(5, late2)  # 5 轮，远不到上限
    check("5 轮滚动中钉住记录保持在途",
          find_scrape(st, late2)["status"] == "in_flight")
    s2 = wait_complete(late2, timeout=DELAY_SECONDS + 15)
    st = state()
    visible = find_scrape(st, late2)
    check("迟到回包成功结束并标记 stale 已丢弃（迟到回包）",
          s2["stale"] is True and s2["status"] == "success", str(s2))
    check("已丢弃记录留在页面可见窗口",
          visible is not None and visible["stale"] is True
          and visible["round_id"] == round2)
    check("已丢弃记录不改全局告警", st["alarm_active"] is True)
    check("已丢弃记录不改当前轮基线",
          (st["round"]["baseline"] or {}).get("scrape_id") != late2)
    check("可见窗口内记录数不超过上限", len(st["scrapes"]) <= 30)

    # ===================================================================
    # 阶段 C：无在途钉住时，历史严格按上限淘汰
    # ===================================================================
    print("== 阶段C：普通抓取的历史上限淘汰 ==")
    call("POST", "/api/reset")
    call("POST", "/api/incr", {"instance": "A", "requests": 10, "failures": 0})
    for _ in range(33):
        status, sc = call("POST", "/api/scrape")
        wait_complete(sc["scrape_id"])
    st = state()
    check("33 笔普通抓取后仅保留 30 条", len(st["scrapes"]) == 30)
    ids = sorted(x["scrape_id"] for x in st["scrapes"])
    check("保留的是最新 30 条（最旧 3 条被淘汰）", ids[0] == 4 and ids[-1] == 33,
          str((ids[0], ids[-1])))
    check("全部为已结束记录", all(x["status"] != "in_flight" for x in st["scrapes"]))

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""批量触发「内容分析创作（force=1）」并等待完成。

用法：
    python3 regen_all_drafts.py --dry        # 只列出会处理哪些任务
    python3 regen_all_drafts.py              # 逐批跑（默认并发 3）
    python3 regen_all_drafts.py --workers 2
"""
import argparse
import json
import sqlite3
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
DB = BASE + "/data/content.db"
API = "http://127.0.0.1:8002"


def post(path, payload):
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def get(path):
    with urllib.request.urlopen(API + path, timeout=30) as r:
        return json.loads(r.read().decode())


def run_one(t):
    tid, cid, name = t["id"], t["content_id"], t["name"]
    try:
        job = post("/api/tasks/%d/analyze" % tid, {"force": 1})["job_id"]
    except Exception as e:
        return {"id": tid, "ok": False, "err": "触发失败：%s" % e}
    t0 = time.time()
    while time.time() - t0 < 600:
        time.sleep(6)
        try:
            st = get("/api/analyze/%s" % job)
        except Exception:
            continue
        if st.get("status") in ("done", "error"):
            return {"id": tid, "content_id": cid, "name": name, "ok": st["status"] == "done",
                    "secs": round(time.time() - t0), "sections": st.get("sections"),
                    "candidates": st.get("candidates"), "message": st.get("message")}
    return {"id": tid, "ok": False, "err": "超时"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--all", action="store_true", help="包含已发布任务")
    ap.add_argument("--task", type=int, nargs="*")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    q = "SELECT id, content_id, name, status FROM tasks"
    if args.task:
        q += " WHERE id IN (%s)" % ",".join(str(int(x)) for x in args.task)
    elif not args.all:
        q += " WHERE status <> 'published'"
    rows = conn.execute(q + " ORDER BY id DESC").fetchall()
    rows = [r for r in rows if conn.execute(
        "SELECT 1 FROM materials WHERE task_id=? AND note='原始品饮文案'", (r["id"],)).fetchone()]
    conn.close()

    print("待处理 %d 个任务（并发 %d）：" % (len(rows), args.workers))
    for r in rows:
        print("   task %-3d %-16s %s" % (r["id"], r["content_id"], r["name"]))
    if args.dry or not rows:
        return

    print("\n开始生成…", flush=True)
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for res in ex.map(run_one, rows):
            results.append(res)
            if res.get("ok"):
                print("  ✅ task %-3d %-16s %2ds  段数=%s 候选=%s"
                      % (res["id"], res["content_id"], res["secs"], res["sections"], res["candidates"]), flush=True)
            else:
                print("  ❌ task %-3d %s" % (res["id"], res.get("err") or res.get("message")), flush=True)

    ok = sum(1 for r in results if r.get("ok"))
    print("\n完成：%d/%d 成功" % (ok, len(results)))
    return results


if __name__ == "__main__":
    main()

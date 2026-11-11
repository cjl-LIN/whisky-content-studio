#!/usr/bin/env python3
"""把存量任务的「小字文案」按 SMALL-TEXT-RULES.md 回填归一化（幂等）。

用法：
  python3 backfill_small_text.py            # 只打印将要发生的改动（dry-run）
  python3 backfill_small_text.py --apply    # 写库 + 同步工作区 brief.json

规则见 app.py: normalize_small_text。归一化后变成空串的（例如原来只是一句酒厂标签文字、
不含任何参数）不会被清空，只列出提示，由人工决定是否改写。
"""
import sys

import app as A


def main(apply=False):
    import sqlite3
    conn = sqlite3.connect(A.DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""SELECT t.id tid, t.content_id cid, t.name, t.distillery, b.sub_title, b.small_text
                           FROM tasks t JOIN briefs b ON b.task_id = t.id
                           WHERE COALESCE(b.small_text,'') <> ''
                           ORDER BY t.content_id""").fetchall()

    changed = kept = clean = 0
    for r in rows:
        new = A.normalize_small_text(r["small_text"], r["name"] or "", r["sub_title"] or "", r["distillery"] or "")
        if new == r["small_text"]:
            clean += 1
            continue
        if not new:
            kept += 1
            print(f"[跳过] {r['cid']} 归一化后为空（不含任何参数），保留原值待人工确认：\n        {r['small_text']}")
            continue
        changed += 1
        print(f"[更新] {r['cid']}\n        - {r['small_text']}\n        + {new}")
        if apply:
            conn.execute("UPDATE briefs SET small_text=?, updated_at=datetime('now','localtime') WHERE task_id=?",
                         (new, r["tid"]))
            conn.commit()
            t = conn.execute("SELECT * FROM tasks WHERE id=?", (r["tid"],)).fetchone()
            A.brief_to_json_file(t, A.get_brief(conn, r["tid"]))

    print(f"\n合计 {len(rows)} 条：{'已更新' if apply else '待更新'} {changed} · 已合规 {clean} · 跳过 {kept}"
          + ("" if apply else "（dry-run，加 --apply 才写库）"))
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))

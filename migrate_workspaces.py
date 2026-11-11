#!/usr/bin/env python3
"""
一次性/可重复执行的迁移：把存量任务纳入硬约束体系。

做三件事（幂等，可反复运行）：
  1. C1 给没有内容ID的任务分配唯一 ID：WC-<YYYYMMDD>-<NNN>
  2. C2 为每个内容ID创建/复用工作区目录 workspaces/<content_id>/{assets,renders}
  3. C4 把仍指向工作区外的图片**复制**进 <workspace>/assets/legacy/ 并改写 image_path
     （原文件保留不删除；随后自动扫描工作区登记图片）

用法：
    python3 migrate_workspaces.py           # 迁移 + 打印明细
    python3 migrate_workspaces.py --dry     # 只看会做什么，不写库/不复制
"""
import os
import sys
import shutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as studio  # noqa: E402  (import 时已 init_db，会先补列/建表)


def main():
    dry = "--dry" in sys.argv
    with studio.app.app_context():
        _run(dry)


def _run(dry):
    db = studio.get_db()
    tasks = db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    print(f"共 {len(tasks)} 个任务\n")

    outside_total = 0
    for t in tasks:
        tid = t["id"]
        cid = (t["content_id"] or "").strip()
        ws = t["workspace"] or ""
        rows = db.execute("SELECT id, image_path FROM materials WHERE task_id=? AND kind='image'",
                          (tid,)).fetchall()
        outside = [r for r in rows if r["image_path"] and not studio.inside(ws, r["image_path"])] if ws else rows
        if not dry:
            outside = [r for r in rows
                       if r["image_path"] and (not ws or not studio.inside(ws, r["image_path"]))
                       and os.path.exists(r["image_path"])]
        outside_total += len(outside)
        print(f"task {tid:<3} id={cid or '(未分配)':<16} 图片 {len(rows):>2} 张，其中待入库 {len(outside):>2} 张")
        if ws:
            print(f"         工作区 {ws}")

    if dry:
        print(f"\n[dry-run] 待处理图片 {outside_total} 张，未做任何修改")
        return

    print("\n开始迁移…")
    studio.backfill_content_ids(db, copy_images=True, verbose=True)

    print("\n迁移结果：")
    for t in db.execute("SELECT * FROM tasks ORDER BY id").fetchall():
        ws = t["workspace"] or ""
        n_ws = len(studio.workspace_image_files(t))
        n_db = db.execute("SELECT COUNT(*) c FROM materials WHERE task_id=? AND kind='image'",
                          (t["id"],)).fetchone()["c"]
        inside_n = sum(1 for r in db.execute("SELECT image_path FROM materials WHERE task_id=? AND kind='image'",
                                             (t["id"],)).fetchall()
                       if studio.inside(ws, r["image_path"]))
        flag = "OK" if n_db and inside_n == n_db else ("OK(无图)" if not n_db else "⚠ 有图片在工作区外")
        print(f"  [{t['content_id']}] task {t['id']:<3} 工作区图片 {n_ws:>2} 张 · 登记 {n_db:>2} 张 · 区内 {inside_n:>2} 张  {flag}")
    print("\n完成。")


if __name__ == "__main__":
    main()

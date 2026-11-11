#!/usr/bin/env python3
"""从 Obsidian 品饮笔记抽取「原始品饮文案」，写回内容后台的任务。

为什么需要它：后台的 `_task_source_text()` 在任务没有 `note='原始品饮文案'` 时，
会退化成把旧的整篇文章、甚至**把 24 条分段候选拼起来**当原文（实测 4000~5000 字），
或者只剩几十个字。这种输入跑「内容分析创作」出来的候选质量很差。

本脚本按 **WB_ID** 把任务和 `品饮笔记/*.md` 配对（比按酒款名匹配可靠），
只抽「支撑资料」类的章节，**跳过所有已产出的候选与定稿**，拼成一段干净的原文。

用法：
    python3 build_source_from_vault.py --dry          # 只打印，不写库
    python3 build_source_from_vault.py                # 写入所有待发布任务
    python3 build_source_from_vault.py --task 30 26   # 只处理指定任务
    python3 build_source_from_vault.py --run          # 写完顺便触发「内容分析创作（force=1）」
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "data", "content.db")
VAULT = os.path.expanduser("~/Documents/Obsidian Vault/whisky/品饮笔记")
API = "http://127.0.0.1:8002"

# 只抽这些章节；其余（分段落候选 / 定稿 / 引用库 / 相关笔记）一律跳过
WANT = [
    ("一句话定位", "【一句话定位】"),
    ("基本信息", "【本瓶参数】"),
    ("本瓶参数", "【本瓶参数】"),
    ("基本参数", "【本瓶参数】"),
    ("口述", "【用户第一手口述】"),
    ("风味提炼", "【风味提炼】"),
    ("交叉验证", "【交叉验证 / 外部佐证】"),
    ("官方", "【交叉验证 / 外部佐证】"),
    ("社区佐证", "【交叉验证 / 外部佐证】"),
    ("事实与出处对照表", "【酒厂 / 装瓶商硬事实】"),
    ("支撑资料", "【酒厂 / 装瓶商硬事实】"),
    ("待确认", "【存疑项（正文里不要写成确定事实）】"),
]
SKIP_HEAD = re.compile(r"分段落候选|候选|定稿|引用库|相关笔记|^(title|story|distillery|params|flavor|summary)")


def parse_frontmatter(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    return m.group(1) if m else ""


def note_wb_id(text):
    fm = parse_frontmatter(text)
    m = (re.search(r"(?im)^\s*WB_ID\s*[:：]\s*(\d{3,8})", fm)
         or re.search(r"(?im)^\s*WB\s*[:：]\s*[\"']?(\d{3,8})", fm))
    return m.group(1) if m else ""


NOISE = re.compile(r"商品码|快团团|库存|售价|上架|SKU|链接|http")


def strip_source_columns(block):
    """markdown 表格：删掉「出处 / 来源 / 链接」这类列，剩下的转条目式（正文里不留出处）。"""
    lines = [l for l in block.split("\n") if l.strip()]
    if len(lines) < 2 or "|" not in lines[0]:
        return block
    header = [c.strip() for c in lines[0].strip().strip("|").split("|")]
    drop = [i for i, c in enumerate(header)
            if re.search(r"出处|来源|链接|url|URI|依据|source", c, re.I)]
    if not drop:
        return block
    keep = [i for i in range(len(header)) if i not in drop]
    out = []
    for n, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if n == 1 and set("".join(cells)) <= set("-: "):        # 分隔行
            continue
        if n == 0:                                              # 表头：保留列名做小标题
            out.append("（" + " / ".join(cells[i] for i in keep if i < len(cells)) + "）")
            continue
        vals = [cells[i] for i in keep if i < len(cells) and cells[i]]
        if len(vals) == 1 and len(vals[0]) <= 8 and not re.search(r"\d", vals[0]):
            continue                                            # 只剩「WB 条目」这类空标签的行，丢掉
        if vals:
            out.append("- " + " —— ".join(vals))
    return "\n".join(out)


def split_sections(text):
    """→ [(level, heading, body)]，按 markdown 标题切块。"""
    out, cur = [], None
    for line in text.split("\n"):
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            if cur:
                out.append(cur)
            cur = [len(m.group(1)), m.group(2).strip(), []]
            continue
        if cur:
            cur[2].append(line)
    if cur:
        out.append(cur)
    return [(lv, h, "\n".join(b).strip()) for lv, h, b in out]


def extract_source(note_text):
    """从笔记抽出干净的原文（跳过候选 / 定稿）。"""
    buckets = {}
    for _lv, head, body in split_sections(note_text):
        if not body or SKIP_HEAD.search(head):
            continue
        label = None
        for kw, lab in WANT:
            if kw in head:
                label = lab
                break
        if not label:
            continue
        b = strip_source_columns(body)
        b = "\n".join(l for l in b.split("\n") if not NOISE.search(l))   # 滤掉商品码 / 库存这类噪音
        b = re.sub(r"\n{3,}", "\n\n", b).strip()
        if not b:
            continue
        buckets.setdefault(label, [])
        if b not in buckets[label]:                 # 同标题多块（如「口述」+「官方佐证」）
            buckets[label].append(b)
    order = ["【一句话定位】", "【本瓶参数】", "【用户第一手口述】", "【风味提炼】",
             "【交叉验证 / 外部佐证】", "【酒厂 / 装瓶商硬事实】", "【存疑项（正文里不要写成确定事实）】"]
    parts = []
    for lab in order:
        if buckets.get(lab):
            parts.append(lab + "\n" + "\n\n".join(buckets[lab]))
    return "\n\n".join(parts)


def api_post(path, payload):
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印，不写库")
    ap.add_argument("--run", action="store_true", help="写库后顺便触发内容分析创作（force=1）")
    ap.add_argument("--task", type=int, nargs="*", help="只处理指定 task id")
    ap.add_argument("--all", action="store_true", help="包含已发布任务（默认只做待发布）")
    args = ap.parse_args()

    notes = {}
    for fn in os.listdir(VAULT):
        if not fn.endswith(".md"):
            continue
        wb = note_wb_id(open(os.path.join(VAULT, fn), encoding="utf-8").read())
        if wb and wb not in notes:
            notes[wb] = fn

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    q = "SELECT id, content_id, name, wb_id, status FROM tasks"
    if not args.all:
        q += " WHERE status <> 'published'"
    if args.task:
        q = "SELECT id, content_id, name, wb_id, status FROM tasks WHERE id IN (%s)" % \
            ",".join(str(int(x)) for x in args.task)
    tasks = conn.execute(q + " ORDER BY id DESC").fetchall()

    todo = []
    for t in tasks:
        wb = (t["wb_id"] or "").strip()
        fn = notes.get(wb)
        if not fn:
            print("⚠️  task %-3d %-16s WB %-8s 找不到对应笔记，跳过" % (t["id"], t["content_id"], wb or "—"))
            continue
        src = extract_source(open(os.path.join(VAULT, fn), encoding="utf-8").read())
        if len(src) < 200:
            print("⚠️  task %-3d %-16s 抽出的原文只有 %d 字，跳过" % (t["id"], t["content_id"], len(src)))
            continue
        todo.append((t, fn, src))
        print("✅ task %-3d %-16s WB %-8s ← %s（原文 %d 字）"
              % (t["id"], t["content_id"], wb, fn, len(src)))

    if args.dry:
        for t, fn, src in todo[:1]:
            print("\n" + "=" * 60 + "\n样本：task %d ← %s\n" % (t["id"], fn) + "=" * 60)
            print(src[:1800])
        print("\n（--dry：以上 %d 个任务未写库）" % len(todo))
        return

    for t, fn, src in todo:
        # 覆盖旧的 原始品饮文案，避免重复积累
        conn.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note='原始品饮文案'", (t["id"],))
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) VALUES(?,?,?,?,?,?,?)",
                     (t["id"], "copy", "原文（来自 Obsidian 品饮笔记）", src, "", "原始品饮文案", 0))
        conn.commit()
        print("  写入 task %d 的原始品饮文案" % t["id"])

    if args.run:
        for t, fn, src in todo:
            r = api_post("/api/tasks/%d/analyze" % t["id"], {"force": 1})
            print("  触发 task %d 内容分析创作：job %s" % (t["id"], r.get("job_id")))
    print("\n完成：%d 个任务" % len(todo))


if __name__ == "__main__":
    main()

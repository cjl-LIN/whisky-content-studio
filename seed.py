#!/usr/bin/env python3
"""Seed the content-studio DB from the Obsidian vault (Glen Garioch 40yo NSpS).
- copies: parse 文案A..D from the note (title + body)
- images: index cover images in the vault 生图 folder
- saved: keep ONE saved version (first copy + the archived final cover)

硬约束：走 app.py 的统一入口建任务，因此自动获得唯一内容ID + 工作区目录；
vault 里的图片会**复制**进工作区 assets/legacy/ 后再登记（满足「生成/使用的图片都在工作区内」）。
Run: python3 seed.py   (safe to re-run: removes an existing same-name task first)
"""
import os
import re
import shutil
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import app as studio  # noqa: E402

VAULT = os.environ.get("WHISKY_VAULT", os.path.expanduser("~/Documents/Obsidian Vault/whisky"))
NOTE = os.path.join(VAULT, "品饮笔记", "Glen Garioch 40yo 1986 NSpS.md")
IMG_DIR = os.path.join(VAULT, "生图")

TASK = {"title": "Glen Garioch 40yo/1986 NSpS",
        "name": "Glen Garioch 40yo/1986 NSpS",
        "distillery": "Glen Garioch 格兰盖瑞",
        "wb_id": "301224",
        "saved_image_hint": "Glen Garioch 40yo 1986 NSpS 封面.png"}


def parse_copies(path):
    if not os.path.exists(path):
        return []
    text = open(path, encoding="utf-8").read().splitlines()
    copies, cur_title, cur_body, in_copy = [], None, [], False
    for ln in text:
        if ln.startswith("## 文案"):
            if in_copy and cur_title:
                copies.append((cur_title, "\n".join(cur_body).strip()))
            in_copy, cur_title, cur_body = True, None, []
            continue
        if in_copy:
            if ln.startswith("# 二、") or (ln.startswith("## ") and not ln.startswith("## 文案")):
                if cur_title:
                    copies.append((cur_title, "\n".join(cur_body).strip()))
                in_copy = False
                continue
            m = re.match(r"^\*\*标题\*\*[：:]\s*(.+)$", ln)
            if m:
                cur_title = m.group(1).strip()
            else:
                cur_body.append(ln)
    if in_copy and cur_title:
        copies.append((cur_title, "\n".join(cur_body).strip()))
    return copies


def list_images():
    if not os.path.isdir(IMG_DIR):
        return []
    return [os.path.join(IMG_DIR, f) for f in sorted(os.listdir(IMG_DIR))
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]


def main():
    with studio.app.app_context():
        db = studio.get_db()

        prev = db.execute("SELECT id FROM tasks WHERE name=?", (TASK["name"],)).fetchone()
        if prev:
            db.execute("DELETE FROM tasks WHERE id=?", (prev["id"],))
            db.commit()

        # C1: 唯一内容ID
        content_id = studio.next_content_id(db)
        cur = db.execute(
            "INSERT INTO tasks(content_id, slug, title, name, distillery, wb_id) VALUES(?,?,?,?,?,?)",
            (content_id, studio.slugify(TASK["name"]), TASK["title"], TASK["name"],
             TASK["distillery"], TASK["wb_id"]))
        db.commit()
        tid = cur.lastrowid

        # C2: 工作区
        ws = studio.ensure_workspace(content_id, tid, TASK["name"], studio.slugify(TASK["name"]))
        db.execute("UPDATE tasks SET workspace=? WHERE id=?", (ws, tid))
        db.commit()
        print(f"[{content_id}] task {tid} workspace={ws}")

        copies = parse_copies(NOTE)
        print(f"copies parsed: {len(copies)}")
        copy_ids = []
        for i, (title, body) in enumerate(copies):
            c = db.execute("INSERT INTO materials(task_id, kind, title, body, note, sort) VALUES(?,?,?,?,?,?)",
                           (tid, "copy", title, body, f"文案 {i+1}", i + 1))
            copy_ids.append(c.lastrowid)

        # C3/C4: 图片复制进工作区后再登记
        src = [p for p in list_images()
               if TASK["saved_image_hint"].split()[0] in os.path.basename(p)
               or "glen" in os.path.basename(p).lower()]
        legacy = os.path.join(ws, "assets", "legacy")
        os.makedirs(legacy, exist_ok=True)
        images = []
        for p in src:
            dest = os.path.join(legacy, os.path.basename(p))
            if not os.path.exists(dest):
                shutil.copy2(p, dest)
            images.append(dest)
        print(f"images indexed: {len(images)} (copied into {legacy})")

        img_ids = {}
        for i, p in enumerate(images):
            c = db.execute("INSERT INTO materials(task_id, kind, image_path, note, sort) VALUES(?,?,?,?,?)",
                           (tid, "image", p, os.path.basename(p), i + 1))
            img_ids[os.path.basename(p)] = c.lastrowid

        # single saved version: best copy (文案A) + archived final cover
        saved_img_id = img_ids.get(TASK["saved_image_hint"]) or (next(iter(img_ids.values())) if img_ids else 0)
        db.execute("UPDATE tasks SET copy_material_id=?, image_material_id=? WHERE id=?",
                   (copy_ids[0] if copy_ids else 0, saved_img_id, tid))
        db.commit()
        studio.save_brief(db, tid, {})
        studio.brief_to_json_file(studio.get_task(db, tid), studio.get_brief(db, tid))

        n_copy = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='copy'", (tid,)).fetchone()["n"]
        n_img = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='image'", (tid,)).fetchone()["n"]
        print(f"[OK] task {tid} {TASK['title']}: {n_copy} copies, {n_img} images, "
              f"saved set (copy {copy_ids[0] if copy_ids else 0}, image {saved_img_id})")


if __name__ == "__main__":
    main()

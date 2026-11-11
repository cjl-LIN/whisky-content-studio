#!/usr/bin/env python3
"""自检：商品库 ↔ 内容任务的三个接口契约。

1) 校对参考 —— 关联商品后，参数会进「语音转写」的校对 prompt；
2) 商品图   —— 主图 / Whiskybase 截图能按 WB 号认出来，同一张不重复；
3) 生图参考 —— 接口能把商品库主图复制进工作区并绑成「酒主体图」（C3：参考图必须在工作区内）。

跑法：cd ~/Documents/whisky-content-studio && python3 scripts/check_product_bind.py
每个检查各建一条临时任务、跑完自己删掉，不动别的数据。
"""
import os
import shutil
import sys
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402


@contextmanager
def temp_task(name="（自检）"):
    """建一条临时任务，退出时连物料、封面物料、工作区一起删干净。"""
    db = app.new_conn()
    tid, content_id, ws = app.alloc_task(db, name=name, title=name)
    try:
        yield db, tid, ws
    finally:
        db.execute("DELETE FROM materials WHERE task_id=?", (tid,))
        db.execute("DELETE FROM briefs WHERE task_id=?", (tid,))
        db.execute("DELETE FROM tasks WHERE id=?", (tid,))
        db.commit()
        db.close()
        shutil.rmtree(ws, ignore_errors=True)
        print(f"[cleanup] 临时任务 {content_id} 已删")


def _products():
    con = app.product_conn()
    if not con:
        return []
    try:
        return [dict(r) for r in con.execute("SELECT * FROM whiskies")]
    finally:
        con.close()


def check_proof_reference():
    """关联商品 → 商品参数进校对 prompt；解除关联 → 不再进。"""
    pid = next((p["id"] for p in _products() if (p.get("abv") or "").strip()), None)
    if not pid:
        print("SKIP：商品库里没有带酒精度的商品")
        return
    with temp_task() as (db, tid, _):
        assert app.task_product_facts(db, tid) == "", "没关联时不该有参数"
        row, facts = app.link_product(db, tid, pid)
        assert row and facts, f"关联商品 #{pid} 失败"
        t = app.get_task(db, tid)
        assert t["product_id"] == pid, "tasks.product_id 没写进去"

        prompt = app._TIDY_PROMPT.replace(
            "{facts}", app._FACTS_HINT.replace("{facts}", app.task_product_facts(db, tid, t)))
        assert "【商品库参数" in prompt, "校对 prompt 里没带商品库参数块"
        assert row["name"] in prompt, "校对 prompt 里没有商品名"
        abv = next(l for l in facts.splitlines() if l.startswith("- 酒精度"))
        assert abv in prompt, "校对 prompt 里没有酒精度参数"

        db.execute("UPDATE tasks SET product_id=0 WHERE id=?", (tid,))
        db.commit()
        assert app.task_product_facts(db, tid) == "", "解除关联后还在喂参数"
        print(f"OK 校对参考：商品 #{pid} 的 {facts.count(chr(10)) + 1} 条参数会进校对 prompt")


def check_images():
    """商品图：主图 + Whiskybase 截图认得出来、文件真在、同一张不重复。"""
    idx = app.product_image_index()
    if not idx:
        print("SKIP：商品图片目录读不到", app.PRODUCT_IMAGE_DIR)
        return
    rows = [p for p in _products() if str(p.get("whiskybase_id") or "").strip()]

    def kinds(p):
        return idx.get(str(p["whiskybase_id"]), {})

    both = next((r for r in rows if any(k in ("front", "main", "full") for k in kinds(r))
                 and "whiskybase" in kinds(r)), None)
    assert both, "商品库里没有「既有瓶身图又有页面截图」的商品可测"
    imgs = app.product_images(both)
    assert imgs[0]["key"] == "main" and imgs[0]["kind"] != "whiskybase", f"主图没挑到瓶身图：{imgs}"
    assert any(i["kind"] == "whiskybase" for i in imgs), f"没认出 Whiskybase 截图：{imgs}"
    assert all(os.path.exists(i["path"]) for i in imgs), "图文件在磁盘上不存在"
    assert imgs[0]["url"] == f"/api/product-image/{both['id']}/main"
    print(f"OK 商品图：商品 #{both['id']} → {[(i['key'], i['kind']) for i in imgs]}")

    only = next((r for r in rows if set(kinds(r)) == {"whiskybase"}), None)
    if only:
        shots = app.product_images(only)
        assert len(shots) == 1 and shots[0]["label"].startswith("主图"), shots
        print(f"OK 商品图：只有页面截图的商品 #{only['id']} 只出一张 → {shots[0]['label']}")


def check_bottle_binding():
    """接口级：商品库主图 → 复制进工作区 + 绑成生图参考图。"""
    idx = app.product_image_index()
    row = next((p for p in _products()
                if any(k in ("front", "main") for k in idx.get(str(p.get("whiskybase_id") or ""), {}))), None)
    if not row:
        print("SKIP：商品库里没有带瓶身图的商品")
        return
    with temp_task() as (db, tid, ws):
        assert app.link_product(db, tid, row["id"]), "关联商品失败"
        c = app.app.test_client()
        # scope 非 main：只借「复制进工作区」这一步，物料由调用方自己存 → 不该动主物料
        alt = c.post(f"/api/tasks/{tid}/bottle-from-product", json={"key": "main", "scope": "alt"})
        assert alt.status_code == 201, alt.get_data(as_text=True)
        assert app.inside(ws, alt.get_json()["bottle_image"]), "scope=alt 没把图复制进工作区"
        assert not (app.get_brief(db, tid).get("bottle_image") or ""), "scope=alt 不该改「封面创作」的物料"

        res = c.post(f"/api/tasks/{tid}/bottle-from-product", json={"key": "main"})
        assert res.status_code == 201, res.get_data(as_text=True)
        path = res.get_json()["bottle_image"]
        assert app.inside(ws, path) and os.path.exists(path), "参考图没落进工作区（C3）"
        assert app.get_brief(db, tid)["bottle_image"] == path, "brief 没指到这张图"
        print(f"OK 生图参考：商品 #{row['id']} 主图 → {os.path.basename(path)}（已落工作区并绑上）")


if __name__ == "__main__":
    check_images()
    check_proof_reference()
    check_bottle_binding()

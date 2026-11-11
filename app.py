#!/usr/bin/env python3
"""
Whisky Content Studio — local dashboard: manage a whisky task's copy/image materials,
each task has ONE saved version (copy_material_id + image_material_id).
Flask + SQLite; serves static/ and JSON APIs + image streaming.

硬约束（本文件在服务端强制，不依赖调用方自觉）：
  C1 唯一内容ID：每个内容任务 = 唯一 content_id，格式 WC-<YYYYMMDD>-<NNN>，DB 唯一索引兜底。
  C2 内容ID ↔ 工作区：workspaces/<content_id>/，含 assets/（物料）与 renders/（生成图）。
  C3 生图只在工作区内执行：输出路径由服务端拼装且必须落在该工作区 renders/ 内，越界直接拒绝。
  C4 工作区内图片一律在 Studio 展示：每次读取任务自动扫描工作区并登记缺失图片。
  C5 生图输入来自「物料」：酒主体图 / 主标题 / 副标题 / 小字文案。
  C10 正文统一风格卡：六段「文体锁定、角度放开」；拼接期由 normalize_house_style() 做确定性
      格式归一，规则见 HOUSE-STYLE-RULES.md（与 C6 的封面出图风格互不影响）。
"""
import os
import random
import re
import json
import shutil
import sqlite3
import mimetypes
import struct
import concurrent.futures
import difflib
import hashlib
import html
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime

from flask import Flask, g, jsonify, request, send_file, send_from_directory, abort

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "data", "content.db")
STATIC = os.path.join(BASE, "static")
WORKSPACES = os.path.join(BASE, "workspaces")          # C2: 工作区根目录
GEN_SCRIPT = os.path.expanduser(os.environ.get(
    "WHISKY_GEN_SCRIPT",
    "~/.agents/skills/space-image-studio/scripts/generate_image.py"))
# 封面风格模板来自 whisky-cover-image skill 的 references/（占位符填充，不自己另写配方）
SKILL_COVER = os.path.expanduser(os.environ.get(
    "WHISKY_COVER_SKILL",
    "~/.agents/skills/whisky-cover-image"))
STYLE_TEMPLATES = {
    "zine": ("Zine × 纸感留白（签名默认）", "references/whisky-cover-zine-abstract.md"),
}
DEFAULT_STYLE = "zine"
COVER_ASPECT = "96:127"          # 小红书真实封面比例（skill 约定）

# 工作区内「浏览器能直接显示」的图片扩展名（上传时会统一转成这些格式）
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif")
CONTENT_ID_RE = re.compile(r"^WC-(\d{8})-(\d{3,})$")

app = Flask(__name__, static_folder=STATIC, static_url_path="/")
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024         # 单次上传上限 128MB（新建任务可一次传多张图）
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0                 # 本地工具：禁用静态资源缓存，改完即生效


@app.before_request
def _trace_intake():
    """建任务类请求到达就打一行日志（排查「点了没反应」：能看到到底有没有打到服务）。"""
    if request.method == "POST" and request.path in ("/api/intake", "/api/intake/note",
                                                     "/api/intake/note/prepare"):
        try:
            size = request.content_length or 0
        except Exception:                     # noqa: BLE001
            size = -1
        print(f"[intake] {request.path} 到达 · {size} 字节 · "
              f"form字段={sorted(request.form.keys())[:6] if request.form else '（非表单/未解析）'}",
              file=sys.stderr, flush=True)          # stderr + flush：重定向到文件也能立刻看到


@app.after_request
def _no_cache_static(resp):
    """静态资源强制不缓存。

    Flask 的 SEND_FILE_MAX_AGE_DEFAULT=0 在本项目（static_url_path="/"）下并不会带上
    Cache-Control 头，浏览器于是按启发式缓存 app.js / style.css —— 改完前端刷不出来。
    这里显式补头，保证「改完刷新即生效」。
    """
    if request.path == "/" or request.path.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


# --------------------------------------------------------------------------
# DB
# --------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        os.makedirs(os.path.dirname(DB), exist_ok=True)
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


def product_conn():
    """只读打开商品库（whisky-share-manager）。读不到就返回 None，不阻塞主流程。"""
    if not os.path.exists(PRODUCT_DB):
        return None
    try:
        con = sqlite3.connect(f"file:{PRODUCT_DB}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def product_row(pid):
    con = product_conn()
    if not con:
        return None
    try:
        row = con.execute("SELECT * FROM whiskies WHERE id=?", (pid,)).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None
    finally:
        con.close()


def product_facts(row):
    """把商品库记录整理成一段「参数事实」，给材料、界面和出稿 prompt 共用。"""
    if not row:
        return ""
    lines = []
    label = {"name": "酒款名", "distillery": "酒厂", "bottler": "装瓶商", "vintage": "年份/蒸馏",
             "abv": "酒精度", "cask_type": "桶型", "whiskybase_id": "Whiskybase ID",
             "product_code": "商品编码", "default_capacity_ml": "容量(ml)"}
    for k in PRODUCT_FIELDS:
        v = row.get(k)
        if v not in (None, ""):
            lines.append(f"- {label.get(k, k)}：{v}")
    return "\n".join(lines)


# 商品库的图都在这个目录里，文件名按 Whiskybase 号命名（与 whisky-share-manager 同一口径）
PRODUCT_IMAGE_KINDS = ("front", "main", "full")     # 主图候选：瓶身正面 → 主图 → 整页图
PRODUCT_SHOT_LABELS = {"whiskybase": "Whiskybase 截图", "reviews": "Whiskybase 评价截图"}
MAIN_LABELS = {"front": "主图 · 瓶身正面", "main": "主图", "full": "主图 · 整页图",
               "whiskybase": "主图 · 只有页面截图"}
_PRODUCT_IMAGE_RE = re.compile(r"^WB(\d+)_(front|main|full|whiskybase|reviews)[\w-]*\.(?:png|jpe?g|webp)$", re.I)


def product_image_index():
    """扫一遍商品图片目录：WB 号 → {类型: [文件名…]}。一次请求扫一次，别每个商品扫一遍。"""
    idx = {}
    try:
        names = os.listdir(PRODUCT_IMAGE_DIR)
    except OSError:
        return idx
    for n in names:
        m = _PRODUCT_IMAGE_RE.match(n)
        if m:
            idx.setdefault(m.group(1), {}).setdefault(m.group(2).lower(), []).append(n)
    return idx


def product_images(row, index=None):
    """商品关联的本地图片：主图 + Whiskybase 截图 / 评价截图，返回 [{key,kind,label,file,path,url}]。

    主图先认商品库绑定的 image_file（那就是商品库认的主图），没绑才按 正面→主图→整页 现找，
    最后兜底用页面截图。同一张图只出一次（不然「主图 = 页面截图」的商品会显示两遍）。"""
    if not row or not row.get("id"):
        return []
    pid = row["id"]
    wb = re.sub(r"^WB", "", str(row.get("whiskybase_id") or "").strip(), flags=re.I)
    mine = (index or product_image_index()).get(wb, {}) if wb.isdigit() else {}
    out, seen = [], set()

    def add(key, label, file):
        if not file or file in seen:
            return
        seen.add(file)
        m = _PRODUCT_IMAGE_RE.match(file)
        out.append({"key": key, "kind": m.group(2).lower() if m else "", "label": label,
                    "file": file, "path": os.path.join(PRODUCT_IMAGE_DIR, file),
                    "url": f"/api/product-image/{pid}/{key}"})

    bound = (row.get("image_file") or "").strip()
    main = bound if bound and os.path.exists(os.path.join(PRODUCT_IMAGE_DIR, bound)) else ""
    if not main:
        main = next((sorted(mine[k])[0] for k in PRODUCT_IMAGE_KINDS
                     if mine.get(k)), sorted(mine.get("whiskybase") or [""])[0])
    m = _PRODUCT_IMAGE_RE.match(main)
    add("main", MAIN_LABELS.get(m.group(2).lower(), "主图") if m else "主图", main)
    for kind, label in PRODUCT_SHOT_LABELS.items():
        if mine.get(kind):
            add(kind, label, sorted(mine[kind])[0])
    return out


def ensure_task_columns():
    """老库补一列 product_id（SQLite 支持 ADD COLUMN，重复执行要能容错）。"""
    db = new_conn()
    try:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
        if "product_id" not in cols:
            db.execute("ALTER TABLE tasks ADD COLUMN product_id INTEGER DEFAULT 0")
            db.commit()
            print("[migrate] tasks 增加 product_id")
    except sqlite3.Error as e:
        print(f"[migrate] 加列失败：{e}")
    finally:
        db.close()


def new_conn():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@app.teardown_appcontext
def close_db(e=None):
    db = g.pop("db", None)
    if db:
        db.close()


def _columns(db, table):
    return {r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_column(db, table, col, decl):
    if col not in _columns(db, table):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def init_db():
    db = get_db()
    db.executescript("""
    CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT DEFAULT '',
        name TEXT DEFAULT '',
        distillery TEXT DEFAULT '',
        wb_id TEXT DEFAULT '',
        copy_material_id INTEGER DEFAULT 0,
        image_material_id INTEGER DEFAULT 0,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    CREATE TABLE IF NOT EXISTS materials(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,             -- 'copy' | 'image'
        title TEXT DEFAULT '',
        body TEXT DEFAULT '',
        image_path TEXT DEFAULT '',
        note TEXT DEFAULT '',
        sort INTEGER DEFAULT 0,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """)

    # C1 / C2: 内容ID + 工作区字段
    _ensure_column(db, "tasks", "content_id", "TEXT DEFAULT ''")
    _ensure_column(db, "tasks", "workspace", "TEXT DEFAULT ''")
    _ensure_column(db, "tasks", "slug", "TEXT DEFAULT ''")
    # 发布流转：draft（待发布）→ published（已发布，可撤回）
    _ensure_column(db, "tasks", "status", "TEXT DEFAULT 'draft'")
    _ensure_column(db, "tasks", "published_at", "TEXT DEFAULT ''")
    # 发布设置（预填时自动带上）
    _ensure_column(db, "tasks", "scheduled_at", "TEXT DEFAULT ''")        # "YYYY-MM-DD HH:MM"，空＝不定时
    _ensure_column(db, "tasks", "xhs_collection", "TEXT DEFAULT '威士忌评鉴笔记'")   # 合集名，空＝不加入
    _ensure_column(db, "tasks", "xhs_original", "INTEGER DEFAULT 0")     # 是否声明原创（默认关，按篇决定）
    _ensure_column(db, "tasks", "xhs_content_type", "TEXT DEFAULT '笔记含AI合成内容'")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_content_id "
               "ON tasks(content_id) WHERE content_id IS NOT NULL AND content_id <> ''")
    db.execute("CREATE INDEX IF NOT EXISTS idx_materials_imgpath ON materials(task_id, image_path)")
    # 封面素材分「草稿版 / 正式版」：draft | final | asset（上传的物料图）/ ''（未分类）
    _ensure_column(db, "materials", "variant", "TEXT DEFAULT ''")
    # 进「历史」的时间：多版历史常常标题一样，靠它才能在界面上按「最近归档」排序
    _ensure_column(db, "materials", "archived_at", "TEXT DEFAULT ''")

    # C5: 生图物料输入（一个任务一份）
    db.executescript("""
    CREATE TABLE IF NOT EXISTS briefs(
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        icon_desc TEXT DEFAULT '',       -- 历史遗留列：图标语义描述已下线，仅保留旧数据
        bottle_image TEXT DEFAULT '',    -- 酒主体图（绝对路径，必须在工作区内）
        main_title TEXT DEFAULT '',      -- 主标题（模板里的 {大标题}）
        sub_title TEXT DEFAULT '',       -- 副标题
        small_text TEXT DEFAULT '',      -- 小字文案（模板里的信息小字）
        flavor_words TEXT DEFAULT '',    -- 4 个风味词（模板里的 {4个风味词}）
        updated_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """)
    _ensure_column(db, "briefs", "flavor_words", "TEXT DEFAULT ''")

    # C6: 文案提示词中心 —— 只存「被改过的版本」，没有记录 = 用代码里的默认提示词
    db.executescript("""
    CREATE TABLE IF NOT EXISTS prompts(
        key TEXT PRIMARY KEY,            -- PROMPT_LIBRARY 里的 key
        body TEXT DEFAULT '',            -- 改后的提示词全文；空 = 等同没改
        updated_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """)
    db.commit()

    backfill_content_ids(db)
    # C6b: settings + 文案风格预设默认迁移（最推荐骨架）
    try:
        _ensure_settings_table(db)
        db.commit()
    except sqlite3.Error as e:
        print(f"[migrate] settings 表：{e}")
    return db


# --------------------------------------------------------------------------
# C6 · 文案提示词中心
#   · PROMPT_LIBRARY 是「文案链路上每一段提示词」的登记处：产出什么文案 / 用在哪一步 / 有哪些占位符；
#   · 提示词正文的**默认值就是代码里的常量本身**（default 用 lambda 延迟取名，常量在后面才定义），
#     不另抄一份，避免两处口径漂移；
#   · 界面上改过的版本存进 prompts 表覆盖默认；「还原默认」= 删掉那行覆盖；
#   · 调用模型前一律走 resolve_prompt(key)，所以改完立刻生效，不用重启进程。
# --------------------------------------------------------------------------
PROMPT_LIBRARY = [
    {
        "key": "house_style",
        "label": "统一风格卡（当前激活预设）",
        "step": "文案创作 · 全链路公共",
        "outputs": "不是单独一次调用，而是被注进「六段候选」「单段重写」「正文定稿」三段提示词里的风格规则",
        "note": "页面顶部可选「文案风格预设」；最推荐是「不知今天要喝啥 · 固定骨架」。"
                "改这里等于一次性改掉全部文案的口径。「单段重写」会按行头从这张卡里抓各板块规则，"
                "所以那六行必须保留 `- title / - story / - distillery / - params / - flavor / - summary` 的开头格式；"
                "开头改掉或整行删掉，单段重写就抓不到规则了。",
        "placeholders": [],
        "default": lambda: HOUSE_STYLE_BRIEF,
    },
    {
        "key": "tidy",
        "label": "语音转写整理",
        "step": "🎙 语音转写 → 整理初步评鉴笔记",
        "outputs": "「语音转写 · 初步整理」稿（含创作方向）+ 校对改动清单 + 待确认清单",
        "note": "输出靠 ===CORRECTED=== / ===CHANGES=== / ===PENDING=== / ===TIDY=== 四个标记切分，"
                "标记行必须原样保留，否则整理结果解析不出来（会只留一段乱文）。",
        "placeholders": ["{source}", "{facts}", "{glossary}"],
        "default": lambda: _TIDY_PROMPT,
    },
    {
        "key": "analyze",
        "label": "六段候选创作",
        "step": "📝 文案创作 → 分析并生成六段候选",
        "outputs": "标题 / 相关故事 / 酒厂故事 / 参数信息 / 风味描述 / 总结 六段候选文案",
        "note": "每段候选靠 `【候选:title】` 这类小标题切分，「单段重写」也照抄这里的模板，"
                "所以六行 `【候选:xxx】` 必须保留，且 xxx 固定为 title / story / distillery / params / flavor / summary。",
        "placeholders": ["{house_style}", "{name}", "{distillery}", "{wb_id}", "{tidy}",
                         "{product}", "{answers}", "{research}", "{source}"],
        "default": lambda: _ANALYZE_PROMPT,
    },
    {
        "key": "section_regen",
        "label": "单段重写",
        "step": "📝 文案创作 → 某一段点「重新生成」",
        "outputs": "该板块的新候选文案（其余板块不动）",
        "note": "输出靠 <<<CAND>>> … <<<END>>> 分组成对解析，这两个标记必须保留。"
                "{rules} 与 {template} 由后台从风格卡、六段候选提示词里自动抽出来，不用在这里自己写。",
        "placeholders": ["{house_style}", "{name}", "{distillery}", "{product}", "{source}",
                         "{rules}", "{template}", "{hint}", "{shape}", "{count}"],
        "default": lambda: _SECTION_REGEN_PROMPT,
    },
    {
        "key": "finalize",
        "label": "正文整合润色",
        "step": "📦 成品 → 拼接整合选中的候选",
        "outputs": "最终标题 + 正文定稿",
        "note": "输出靠 【标题】/【正文】/【END】 三个标记解析，必须保留；"
                "[FRAGMENTS] 是你勾选的那些候选素材，删掉模型就没料可写。",
        "placeholders": ["{house_style}", "[FRAGMENTS]"],
        "default": lambda: _PROMPT,
    },
    {
        "key": "review",
        "label": "发布前审稿",
        "step": "📦 成品 → 发布前审稿",
        "outputs": "审稿意见：能不能发 / 风险点在哪 / 怎么改",
        "note": "这一段调的是 yuwen-publish-precheck skill，改它等于改审稿口径。",
        "placeholders": ["{title}", "{body}"],
        "default": lambda: _REVIEW_PROMPT,
    },
]
PROMPT_KEYS = {s["key"]: s for s in PROMPT_LIBRARY}


def prompt_default(key):
    """这一段提示词的代码默认（也就是常量本身）。"""
    spec = PROMPT_KEYS.get(key)
    return spec["default"]() if spec else ""


def prompt_overrides():
    """prompts 表里的覆盖：key → {body, updated_at}。表还没建 / 读不动时当作没有覆盖。"""
    conn = new_conn()
    try:
        return {r["key"]: {"body": r["body"] or "", "updated_at": r["updated_at"] or ""}
                for r in conn.execute("SELECT key, body, updated_at FROM prompts").fetchall()}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def resolve_prompt(key):
    """取这一段提示词当前生效的正文：有覆盖用覆盖，没有就用代码默认。"""
    ov = (prompt_overrides().get(key) or {}).get("body") or ""
    return ov if ov.strip() else prompt_default(key)


def save_prompt(key, body):
    conn = new_conn()
    try:
        conn.execute("INSERT INTO prompts(key, body, updated_at) "
                     "VALUES(?,?,datetime('now','localtime')) "
                     "ON CONFLICT(key) DO UPDATE SET body=excluded.body, updated_at=excluded.updated_at",
                     (key, body))
        conn.commit()
    finally:
        conn.close()


def reset_prompt(key):
    conn = new_conn()
    try:
        conn.execute("DELETE FROM prompts WHERE key=?", (key,))
        conn.commit()
    finally:
        conn.close()


def missing_placeholders(key, body):
    """改完后弄丢了哪些占位符——丢了会静默缺料，界面上要红字提醒（只提醒，不拦保存）。"""
    spec = PROMPT_KEYS.get(key) or {}
    return [p for p in spec.get("placeholders", []) if p not in (body or "")]


# --------------------------------------------------------------------------
# 工作区（C1 / C2）
# --------------------------------------------------------------------------
def slugify(s, fallback="content"):
    s = (s or "").strip().lower()
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:60] or fallback


def next_content_id(db, day=None):
    """C1: 生成唯一内容ID WC-<YYYYMMDD>-<NNN>（当日递增，DB 唯一索引兜底）。"""
    day = day or datetime.now().strftime("%Y%m%d")
    prefix = f"WC-{day}-"
    top = 0
    for r in db.execute("SELECT content_id FROM tasks WHERE content_id LIKE ?", (prefix + "%",)).fetchall():
        m = CONTENT_ID_RE.match(r["content_id"] or "")
        if m:
            top = max(top, int(m.group(2)))
    return f"{prefix}{top + 1:03d}"


def ensure_workspace(content_id, task_id=None, name="", slug=""):
    """C2: 为内容ID建立/复用工作区目录，返回绝对路径。"""
    ws = os.path.join(WORKSPACES, content_id)
    for sub in ("assets", "renders"):
        os.makedirs(os.path.join(ws, sub), exist_ok=True)
    meta = os.path.join(ws, ".workspace.json")
    payload = {"content_id": content_id, "task_id": task_id, "name": name, "slug": slug,
               "updated_at": datetime.now().isoformat(timespec="seconds")}
    with open(meta, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return ws


def inside(base, path):
    """路径包含校验：path 必须落在 base 内（解析符号链接后比较）。"""
    if not base or not path:
        return False
    base_r = os.path.realpath(base)
    path_r = os.path.realpath(path)
    return path_r == base_r or path_r.startswith(base_r + os.sep)


MAGIC_EXT = [(b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"),
             (b"GIF87a", ".gif"), (b"GIF89a", ".gif"),
             (b"II*\x00", ".tif"), (b"MM\x00*", ".tif"),          # TIFF（小端/大端）
             (b"\x00\x00\x00\x0cjP  ", ".jp2"), (b"\xffO\xffQ", ".jp2"),   # JPEG 2000
             (b"\x00\x00\x01\x00", ".ico"),
             (b"BM", ".bmp")]
# ISO-BMFF 容器（HEIC/HEIF/AVIF/JP2）：第 4-8 字节为 "ftyp"，品牌名在第 8-12 字节
_BMFF_BRANDS = {".heic": (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"),
                ".avif": (b"avif", b"avis"),
                ".jp2": (b"jp2 ", b"jpx ", b"jpm ")}
# 浏览器能直接显示、且生图脚本（_data_uri）也认的格式：直接落盘
WEB_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")
# 常见「能选到但不是 web 安全」的相机 / 系统格式：入库时自动转码
CONVERT_IMAGE_EXT = (".gif", ".heic", ".heif", ".tif", ".tiff", ".bmp", ".avif",
                     ".jp2", ".j2k", ".ico", ".jfif", ".dng")


def sniff_image_ext(path):
    """按魔数识别真实图片格式（不看扩展名、允许没有扩展名）；识别不到返回 None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return None
    if len(head) < 12:
        return None
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        for ext, brands in _BMFF_BRANDS.items():
            if brand in brands:
                return ext
    for magic, ext in MAGIC_EXT:
        if head.startswith(magic):
            return ext
    return None


def _sips_has_alpha(path):
    try:
        out = subprocess.run(["sips", "-g", "hasAlpha", path],
                             capture_output=True, text=True, timeout=60).stdout
        return "hasAlpha: yes" in out
    except Exception:
        return False


def _convert_image(path, fmt):
    """转码为 jpeg / png（macOS sips 优先，失败退 Pillow）。成功返回新路径，失败返回 None。"""
    ext = ".jpg" if fmt == "jpeg" else ".png"
    base = os.path.splitext(path)[0]
    out, n = base + ext, 2
    while os.path.exists(out):
        out, n = f"{base}-{n}{ext}", n + 1
    args = ["sips", "-s", "format", fmt]
    if fmt == "jpeg":
        args += ["-s", "formatOptions", "92"]
    args += [path, "--out", out]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=180)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            return out
    except Exception:
        pass
    try:                                          # 兜底：Pillow（不认 HEIC/AVIF）
        from PIL import Image
        with Image.open(path) as im:
            if fmt == "jpeg":
                if im.mode in ("RGBA", "LA", "P"):
                    im = im.convert("RGBA")
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    bg.paste(im, mask=im.split()[-1])
                    im = bg
                else:
                    im = im.convert("RGB")
                im.save(out, "JPEG", quality=92)
            else:
                im.save(out, "PNG")
        return out
    except Exception:
        return None


def to_web_image(path, src_ext):
    """把非 web 安全的图片格式转成 JPEG / PNG。返回 (新路径, 源格式)；失败返回 (None, 原因)。"""
    if src_ext in WEB_IMAGE_EXT:
        return path, None
    fmt = "png" if src_ext in (".tif", ".tiff", ".ico") and _sips_has_alpha(path) else "jpeg"
    new = _convert_image(path, fmt)
    if not new:
        return None, f"无法转换该图片格式（{src_ext.lstrip('.')}）"
    try:
        os.remove(path)
    except OSError:
        pass
    return new, src_ext


def fix_image_ext(path):
    """按文件魔数校正扩展名：部分生图 provider 不按扩展名返回格式（如 Seedream 恒返回 JPEG）。"""
    ext = sniff_image_ext(path)
    if not ext or path.lower().endswith(ext) or (ext == ".jpg" and path.lower().endswith(".jpeg")):
        return path
    new = os.path.splitext(path)[0] + ext
    n = 2
    while os.path.exists(new):
        new = os.path.splitext(path)[0] + f"-{n}{ext}"
        n += 1
    os.replace(path, new)
    return new


def ws_dirs(t):
    ws = t["workspace"] or ""
    return ws, os.path.join(ws, "assets"), os.path.join(ws, "renders")


def workspace_image_files(t):
    """工作区内所有图片（绝对路径），按相对路径排序。"""
    ws = t["workspace"] or ""
    out = []
    if not ws or not os.path.isdir(ws):
        return out
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in sorted(files):
            if fn.lower().endswith(IMG_EXT):
                out.append(os.path.join(root, fn))
    return sorted(out)


def is_generated(path):
    """是否为本流程生成的图（落在工作区 renders/ 下）。"""
    return (os.sep + "renders" + os.sep) in (path or "")


def order_images(rows):
    """封面素材排序：**最近生成的排最前**（renders/ 按新→旧），其余保持原有顺序。"""
    gen = [r for r in rows if is_generated(r["image_path"])]
    other = [r for r in rows if not is_generated(r["image_path"])]
    gen.sort(key=lambda r: r["id"], reverse=True)
    other.sort(key=lambda r: (r["sort"], r["id"]))
    return gen + other


def scan_workspace(db, t, register=True):
    """C4: 把工作区里未登记的图片登记为 image material，返回新增数量。"""
    ws = t["workspace"] or ""
    if not ws:
        return 0
    known = {os.path.realpath(r["image_path"]) for r in
             db.execute("SELECT image_path FROM materials WHERE task_id=? AND kind='image'", (t["id"],)).fetchall()
             if r["image_path"]}
    sort0 = db.execute("SELECT COALESCE(MAX(sort),0) m FROM materials WHERE task_id=? AND kind='image'",
                       (t["id"],)).fetchone()["m"]
    added = 0
    for p in workspace_image_files(t):
        if os.path.realpath(p) in known:
            continue
        rel = os.path.relpath(p, ws)
        note = rel if rel.startswith("assets" + os.sep) or rel.startswith("renders" + os.sep) else os.path.basename(p)
        if register:
            sort0 += 1
            db.execute("INSERT INTO materials(task_id,kind,image_path,note,sort) VALUES(?,?,?,?,?)",
                       (t["id"], "image", p, note, sort0))
        added += 1
    if register and added:
        db.commit()
    return added


def get_task(db, tid):
    return db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()


# --------------------------------------------------------------------------
# 物料（C5）
# --------------------------------------------------------------------------
BRIEF_FIELDS = ("bottle_image", "main_title", "sub_title", "small_text", "flavor_words")


# --------------------------------------------------------------------------
# 小字文案（封面第 3 层「信息小字」）规则 —— 完整说明见 SMALL-TEXT-RULES.md
#   小字文案 = 酒款的可核对参数：单行、固定顺序、只用「｜」分隔。
#   它不是风味词（左下印章那层）、不是酒款名（副标题那层）、不是卖点（主标题那层）。
#   三条写入路径都过这里，服务端为准：
#     PUT /api/tasks/<id>/brief · POST /api/small-text（前端「从文案带入」）· build_cover_prompt
# --------------------------------------------------------------------------
SMALL_MAX = 58                     # 长度上限（字符）；超长整字段丢弃，绝不出现「…」
                                   # 58 是为「完整桶型」留的（例：1st Fill Bourbon, Amontillado Hogsheads）
SMALL_SEP = "｜"
SMALL_ORDER = ("distill", "bottled", "age", "cask", "bottles", "abv", "mark")
# 超长丢弃顺序：标记 → 酒龄 → 蒸馏年 → 瓶数 → 装瓶年 → 桶型（桶型最后让位）；酒精度始终保底
SMALL_DROP_ORDER = ("mark", "age", "distill", "bottles", "bottled", "cask")

# 桶型归一（复数、异体 → 规范单数）；长的写前面优先命中
_CASK_CANON = [("sherry hogshead", "Sherry Hogshead"), ("sherry butt", "Sherry Butt"),
               ("bourbon barrel", "Bourbon Barrel"), ("madeira butt", "Madeira Butt"),
               ("oloroso butt", "Oloroso Butt"), ("px butt", "PX Butt"),
               ("hogshead", "Hogshead"), ("puncheon", "Puncheon"), ("octave", "Octave"),
               ("firkin", "Firkin"), ("butt", "Butt"), ("barrel", "Barrel")]
# 泛称桶型必须紧跟桶号才算（否则会把装瓶商名里的「Red Cask Co.」误当桶型）
_CASK_NEEDS_NUM = [("sherry cask", "Sherry Cask"), ("bourbon cask", "Bourbon Cask"),
                   ("refill cask", "Refill Cask"), ("cask", "Cask")]
# 强度 / 装瓶商标记
_SMALL_MARK = [(r"(?:natural\s+)?cask\s+strength", "Cask Strength"), (r"(?<![A-Za-z])NCF(?![A-Za-z])", "NCF"),
               (r"(?<![A-Za-z])OB(?![A-Za-z])", "OB"), (r"(?<![A-Za-z])IB(?![A-Za-z])", "IB")]
# 禁写项（价格 / 评分 / WB 号 / 库存 / 链接）：命中即整段丢弃
_SMALL_BAN = re.compile(r"价格|售价|均价|评分|均分|库存|链接|http|whiskybase|(?<![A-Za-z])WB\s*\d|£|\$|￥|¥", re.I)


def _small_baseline(text):
    """原始文本 → 单行候选池：去代码围栏 / 列表符 / 【】版式标签 / （）括注，换行转分隔符。"""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"```[a-zA-Z]*", " ", s)
    s = re.sub(r"^\s*(?:[-–—•*]+\s*|\d{1,2}\s*[.)]\s+|\d{1,2}\s*、\s*)", "", s, flags=re.M)  # 列表符（别误吃「56.5%vol」的小数点）
    s = re.sub(r"【[^】]*】", " ", s)                                          # 「【基础】」这类版式标签
    s = re.sub(r"[（(][^（()）]*[）)]", " ", s)                                # 括注（含中英混排）
    s = re.sub(r"[（(][^（()）]*$", " ", s)                                    # 未闭合括注吃到行尾
    s = re.sub(r"\n+", SMALL_SEP, s)
    return re.sub(r"[ \t\u3000]+", " ", s).strip()


def _f_distill(s):
    m = (re.search(r"蒸馏\s*(?:[A-Za-z.]+\s*)?[:：]?\s*(\d{4})", s)
         or re.search(r"(\d{4})\s*年?\s*蒸馏", s)
         or re.search(r"(?:Vintage|Distilled)\s*[:：]?\s*(\d{4})", s, re.I)
         or re.search(r"(?<!装瓶)年份\s*[:：]?\s*(\d{4})", s))        # 「年份：2014」＝蒸馏年份
    return "蒸馏 " + m.group(1) if m else ""


def _f_bottled(s):
    m = (re.search(r"装瓶\s*(?:[A-Za-z.]+\s*)?[:：]?\s*(\d{4})", s)
         or re.search(r"装瓶年份\s*[:：]?\s*(\d{4})", s)
         or re.search(r"(\d{4})\s*年?\s*装瓶", s)
         or re.search(r"Bottled\s*[:：]?\s*(\d{4})", s, re.I))
    return "装瓶 " + m.group(1) if m else ""


def _f_age(s):
    m = (re.search(r"(?<![\d])(\d{1,2})\s*年(?!\s*前)", s)
         or re.search(r"(?<![\d])(\d{1,2})\s*(?:yo|y\.o\.|years?\s*old)(?![A-Za-z])", s, re.I))
    return m.group(1) + " 年" if m else ""


# 判断一段文本像不像「桶型描述」（用来整段原样保留完整写法）
_CASK_HINT = re.compile(r"(?i)(cask|butt|hogshead|barrel|puncheon|octave|firkin|finish|oloroso|"
                        r"\bpx\b|amontillado|madeira|port|sherry|bourbon|rum|wine|oak|virgin|"
                        r"refill|1st\s*fill|first\s*fill|ex[- ])")
_CASK_ANTI = re.compile(r"(瓶|%\s*(?:vol|alc)|蒸馏|装瓶|酒龄|评分|均价|售价|价格|\bWB\s*\d)", re.I)


def _clean_cask_phrase(seg):
    """整段桶型文本的轻清洗：去字段标签 / 中文括注 / 两端杂符；保留原有 , + & / 与 1st Fill 等修饰。"""
    t = str(seg or "").strip()
    t = re.sub(r"^\s*(?:桶型|木桶|桶|Cask\s*Type|Cask)\s*[:：]\s*", "", t, flags=re.I)
    t = re.sub(r"[（(][^（()）]*[）)]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"^[｜|·、,，;；:：]+|[｜|·、,，;；:：]+$", "", t).strip()


def _full_cask_phrase(s):
    """在整段文本里找「完整桶型写法」（按 ｜ 分段，取最像桶型的那段）。找不到返回空串。"""
    for seg in re.split(r"[｜|；;]", str(s or "")):
        seg = _clean_cask_phrase(seg)
        if not seg or len(seg) > 60:
            continue
        if _CASK_HINT.search(seg) and not _CASK_ANTI.search(seg):
            return seg
    return ""


def _f_cask(s):
    m = re.search(r"#\s*(\d{1,6})", s)          # 桶号一律带 #；「单桶 1780 瓶」是瓶数，不算桶号
    num = " #" + m.group(1) if m else ""
    # 1) 优先保留完整写法（例：1st Fill Bourbon, Amontillado Hogsheads / Sherry Casks & Port Finish）
    full = _full_cask_phrase(s)
    if full:
        if num and "#" not in full:
            full += num
        return full.strip()

    # 2) 认不出整段（只有裸词）→ 退回规范单数
    name = ""
    for pat, canon in _CASK_CANON:
        if re.search(r"(?<![A-Za-z])" + pat.replace(" ", r"\s+") + r"s?(?![A-Za-z])", s, re.I):
            name = canon
            break
    if not name:
        for pat, canon in _CASK_NEEDS_NUM:
            if re.search(r"(?<![A-Za-z])" + pat.replace(" ", r"\s+") + r"s?\s*#\s*\d", s, re.I):
                name = canon
                break
    if not name and num:
        name = "单桶"
    return (name + num).strip()


def _f_bottles(s):
    m = (re.search(r"(?<![\d.,])(\d[\d,]{1,6})\s*(?:瓶|bottles?)(?![A-Za-z])", s, re.I)
         or re.search(r"(?:瓶数|数量|限量|共|Total)\s*[:：]?\s*(\d[\d,]{0,6})", s, re.I)
         or re.search(r"(?:共|计|限量)\s*(\d[\d,]{0,6})\s*瓶", s))
    return m.group(1).replace(",", "") + " 瓶" if m else ""


def _f_abv(s):
    m = re.search(r"(?<![\d.])(\d{1,3}(?:\.\d{1,2})?)\s*%\s*(?:vol\.?|alc\.?/vol\.?)?", s, re.I)
    return m.group(1) + "%vol" if m else ""


def _f_mark(s):
    return " ".join(dict.fromkeys(c for pat, c in _SMALL_MARK if re.search(pat, s, re.I)))


def _small_fields(s):
    """在整段文本上抽取参数（关键词锚定，不受标签/换行影响）。"""
    cask_src = re.sub(r"(?:natural\s+)?cask\s+strength", " ", s, flags=re.I)   # 别把 Cask Strength 当成桶型
    return {"distill": _f_distill(s), "bottled": _f_bottled(s), "age": _f_age(s),
            "cask": _f_cask(cask_src), "bottles": _f_bottles(s), "abv": _f_abv(s),
            "mark": _f_mark(s)}


def _small_join(f):
    return SMALL_SEP.join(f[k] for k in SMALL_ORDER if f.get(k))


def _small_cap(s, max_len=SMALL_MAX):
    """兜底截断：砍在「｜」边界，绝不加「…」。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    s = s.replace("…", " ").replace("...", " ")
    s = re.sub(r"\s+", " ", s).strip().strip("｜|·、,，;；:：.。 ")
    if len(s) <= max_len:
        return s
    head = s[:max_len]
    at = head.rfind(SMALL_SEP)
    cut = head[:at] if at >= max_len * 0.5 else head
    return cut.strip().strip("｜|·、,，;；:：.。 ")


def _named_like(seg, *names):
    """整段只是酒厂名 / 酒款名本身（副标题已承担，小字里不重复）。"""
    low = seg.lower()
    for n in names:
        for tok in re.findall(r"[A-Za-z][A-Za-z'\-]{2,}", n or ""):
            if re.match(r"^" + re.escape(tok.lower()) + r"\b", low):
                return True
    return False


SMALL_MAX_LINES = 6          # 小字最多几行（渲染模板 typo-lock.json 的 type.small.max_lines 同值）


def normalize_small_text(text, name="", sub_title="", distillery=""):
    """按 SMALL-TEXT-RULES.md 归一化小字文案。

    用户在输入框里按回车分了行 → 逐行归一化后按原行结构拼回（换行交给渲染层排）；
    没有回车 → 走原来的单行逻辑（含按字段顺序重建）。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    rows = [x for x in raw.split("\n")] if "\n" in raw else []
    if len([x for x in rows if x.strip()]) > 1:
        out = [_normalize_small_line(x, name, sub_title, distillery) for x in rows]
        out = [x for x in out if x][:SMALL_MAX_LINES]
        return "\n".join(out)
    return _normalize_small_line(raw, name, sub_title, distillery)


def _normalize_small_line(text, name="", sub_title="", distillery=""):
    """单行归一化：识别到参数就走「固定顺序重建」，否则退化为去标签单行。"""
    s = _small_baseline(text)
    if not s:
        return ""
    f = {k: v for k, v in _small_fields(s).items() if v}
    if f:
        # 酒龄能由「装瓶 − 蒸馏」算出就不写（省字数）
        try:
            if f.get("age") and f.get("distill") and f.get("bottled"):
                if int(f["bottled"].split()[1]) - int(f["distill"].split()[1]) == int(f["age"].split()[0]):
                    f.pop("age")
        except (ValueError, IndexError):
            pass
        for drop in (None,) + SMALL_DROP_ORDER:          # 超长就按丢弃顺序整字段丢，不做半句截断
            if drop:
                f.pop(drop, None)
            if f:
                line = _small_join(f)
                if len(line) <= SMALL_MAX:
                    return line
        return _small_cap(_small_join(f))

    # 没有可识别参数：去字段标签 / 去酒厂酒款名 / 去禁写项后重排单行
    segs = []
    for seg in re.split(r"[｜|；;，,、]|\s+/\s+", s):
        seg = seg.strip().strip("｜|·、,，;；:：.。 ")
        if not seg or _SMALL_BAN.search(seg):
            continue
        if "：" in seg or ":" in seg:                     # 只看冒号右边（小字里不需要字段标签）
            head, tail = re.split(r"[:：]", seg, 1)
            seg = tail.strip() or head.strip()
        if not seg or _SMALL_BAN.search(seg) or _named_like(seg, name, sub_title, distillery):
            continue
        segs.append(seg)
    return _small_cap(SMALL_SEP.join(dict.fromkeys(segs)))


def pick_small_text(cands, name="", sub_title="", distillery=""):
    """从多条「参数信息」候选里挑一条最合适的小字文案：参数项最多、同等则最短。"""
    results = []
    for raw in list(cands or [])[:24]:
        raw = str(raw or "")
        if not raw.strip():
            continue
        f = {k: v for k, v in _small_fields(_small_baseline(raw)).items() if v}
        results.append({"raw": raw, "small_text": normalize_small_text(raw, name, sub_title, distillery),
                        "fields": len(f)})
    ok = [r for r in results if r["small_text"] and len(r["small_text"]) <= SMALL_MAX]
    if ok:
        best = max(ok, key=lambda r: (r["fields"], -len(r["small_text"])))
    else:
        best = next((r for r in results if r["small_text"]), {"raw": "", "small_text": "", "fields": 0})
    return best["small_text"], best["raw"], results


# --------------------------------------------------------------------------
# 正文统一风格卡（六段）—— 完整说明见 HOUSE-STYLE-RULES.md
#   文体锁定、角度放开：六个段落、所有候选共用同一套写法（段标 / 长度 / 人称 /
#   术语 / 标点 / 必含元素），候选之间的差异只允许出现在「讲哪个切口、详略、论据」，
#   不允许换文体。
#   拼接期由 normalize_house_style() 做确定性格式归一（不改句子内容）——
#   与 normalize_small_text() 一个路子，服务端为准，不依赖写提示词的人自觉。
# --------------------------------------------------------------------------
HOUSE_STYLE_DOC = os.path.join(BASE, "HOUSE-STYLE-RULES.md")
HOUSE_SEP = "｜"
HOUSE_BODY_MIN, HOUSE_BODY_MAX = 300, 600                 # 独立版路径（story + distillery 分段）
HOUSE_BODY_MERGE_MIN, HOUSE_BODY_MERGE_MAX = 500, 800     # 合并版路径（story 并入 distillery，天然更长）
HOUSE_TITLE_MAX = 20
HOUSE_TAG_BASE = ("#威士忌品酒笔记", "#威士忌分享瓶", "#威士忌", "#好酒推荐")
HOUSE_TAGS_MAX = 9
HOUSE_MERGE_MARK = "合并"        # distillery 候选小标签以「合并」起头 = 与 story 合并成一段

# 正文里唯一允许的行首 emoji 段标
_HS_MARK_WORDS = ((("闻香", "香气", "闻"), "闻香👃"),
                  (("口感", "口味", "入口", "饮"), "口感🥃"),
                  (("尾韵", "余韵", "尾"), "尾韵🙆"))
_HS_MARK_CANON = tuple(m for _, m in _HS_MARK_WORDS)
_HS_MARK_RE = re.compile("(%s)" % "|".join(re.escape(m) for m in _HS_MARK_CANON))
# 标记词后允许带 1~2 个修饰字再跟冒号（「尾韵 & 整体：」「口感上更好：」）
_HS_MARK_TAIL = re.compile(r"^[^：:\n]{0,8}[：:]")

_HS_EMOJI = re.compile("[\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d\U0001F000-\U0001FAFF]")
_HS_LEAD_JUNK = re.compile(r"^(?:[-–—•*·>]+\s*)+")
_HS_LABEL_ONLY = re.compile(r"^(?:写在前面|品鉴记录|关键词|基本信息|酒款信息|一句话总结|"
                            r"整体|总结|评分标准|备注|小提醒|其他|色泽)$")
_HS_FIELD_LABEL = re.compile(r"^[^：:]{1,14}[：:]")
_HS_PARAM_HINT = re.compile(r"蒸馏|装瓶|%vol|ml|毫升|桶型|瓶数|酒龄|酒精度|ABV|单桶|原桶强度", re.I)
_HS_SIZE = re.compile(r"(?<![\d.])(\d{3,4})\s*(?:ml|ML|毫升)")
_HS_SIZE_CL = re.compile(r"(?<![\d.])(\d{2,3})\s*(?:cl|CL|厘升)")     # 老瓶常用 75cl，单位原样保留
_HS_WB_ID = re.compile(r"(?<![A-Za-z])WB\s*(?:ID\s*[:：]?\s*)?(\d{4,8})", re.I)
# 出处 / 来源 / 考证类括注（正文里一律不写）
_HS_CITE = re.compile(
    r"[（(](?:据[^）)]{0,40}|出处[：:][^）)]{0,60}|来源[：:][^）)]{0,60}"
    r"|[^）)]{0,24}(?:whiskybase|(?<![A-Za-z])WB(?![A-Za-z]))[^）)]{0,40})[）)]", re.I)
_HS_CITE2 = re.compile(r"据\s*[A-Za-z0-9\u4e00-\u9fff]{2,14}(?=[，,。；;、\s])")
_HS_MARKS = ((r"natural\s+colou?r", "Natural Colour"),
             (r"non[\s\-]?chill[\s\-]?filter|(?<![A-Za-z])NCF(?![A-Za-z])", "Non Chill-Filtered"),
             (r"无焦糖色", "无焦糖色"),
             (r"(?:natural\s+)?cask\s+strength|原桶强度", "Cask Strength"),
             (r"(?<![A-Za-z])OB(?![A-Za-z])", "OB"),
             (r"(?<![A-Za-z])IB(?![A-Za-z])", "IB"))

# 生成层用的紧凑规格（注入 六段候选 / 单段重写 / 正文整合 三段提示词）
# ★ 经典六段统一风格卡（备选预设 classic_six）：改版前原文原样保留
HOUSE_STYLE_BRIEF_CLASSIC = """【统一风格卡 · 必须逐条遵守，完整说明见 HOUSE-STYLE-RULES.md】
文体锁定、角度放开：同一段的多条候选**只准在「讲哪个切口 / 详略 / 论据」上互补，不准换文体**。
正文全篇只允许 闻香👃 / 口感🥃 / 尾韵🙆 这三个 emoji 段标，其余行首 emoji 一律不写。
- title 标题：3 条，各 ≤20 字，不带书名号、不带句号，**只抛钩子不揭结论**；
  三种角度各一条：选择型（是 X 还是 Y？）/ 反差型 / 悬念型。
- story 相关故事：3~4 条，**每条 60~80 字，硬上限 80 字，写成一段（1~2 句）**，只留「身份 + 一个反常事实」
  （谁装的 / 哪年蒸馏 / 桶型或批次的反常点）；不要展开成叙事，不要讲“我怎么遇见这瓶酒”。
  **结尾必须是陈述句**，**不要用疑问句 / 反问当钩子**；不写酒厂史。超过 80 字即不合格。
- distillery 酒厂故事：3~4 条，**只写酒厂硬事实**（建厂关厂重开年份 / 蒸馏器配置 / 归属收购 / 断档稀缺），
  不评价风味、不带出处标注；小标签必须以「独立」或「合并」起头：
  前 2~3 条写「独立·编年」这类**独立版**（每条 ≤120 字）；最后 1 条写「合并·来路+硬事实」这种
  **合并版**——把 story 的来路与酒厂硬事实合成一段（180~280 字，选中它时 story 段会被跳过）。
- params 参数信息：只出 1 条，**一行式**，用全角「｜」分隔，字段顺序写死：
  酒款名（产区）｜装瓶商｜蒸馏 YYYY / 装瓶 YYYY｜N 年｜**完整桶型** #桶号｜N 瓶｜NN.N%vol｜WB 123456
  （**桶型要写完整**：带上 `1st Fill` / 多桶混调 / `Finish` 等修饰，例 `1st Fill Bourbon, Amontillado Hogsheads`、
   `Sherry Casks & Port Finish`；**不要折叠成单个桶名**（不要只写 `Hogshead`），也不要加中文括注）
  （**评分不进这一行**，分数放到 summary 段做对照；不要「酒厂 Distillery：」这类字段标签）
   **数值原样照抄原文**：原文写 `40% vol` 就写 `40%vol`，不要改写成 `40.0%vol`。**年份只写真年份**：原文只说「1980 年代末」就整项省略，
   **不要写成「装瓶 1980」或「装瓶 1980s末」**（宁可缺，不可伪）。
- flavor 风味描述：出 2 条，**都只准写成 闻香👃 / 口感🥃 / 尾韵🙆 三行**，段标紧贴词尾无空格；
  第 1 条详版（每段 1~3 句），第 2 条简版（每段 1 句）；两条必须**同一口径**——详版先讲什么，简版就先讲什么，只压字数。
- summary 总结：3~4 条，每条 150~250 字，必含四件且顺序固定：
  ① WB 分对照（如 Whiskybase 89.2 分 / 50 人评分）② 个人判断（可以跟社区分相反）
  ③ 明说短板（度数撑不起酒体 / 尾韵偏短 / 主体偏薄）
  ④ 收尾**三种模式各出一条**，小标签就写「反问收尾」「分边收尾」「定性收尾」：
     · **反问收尾**——最后一句用一句刺透的反问收住（全篇只此一个问句），逼读者自己下判断；
     · **分边收尾**——先给肯定判断，再把读者分流（谁该买 / 谁别来 / 二选一取舍），语气要硬不要软；
     · **定性收尾**——纯陈述，直接说清「它是一支什么样的酒」，句式 `它就是一支……：特征A，特征B`。
     三条共用的前面部分（WB 分对照 + 个人判断 + 短板）保持一致，**只换最后一句的写法**，不要换文体。
  小标签写**角度词**（性价比 / 劝退面 / 舒适区 / 悬念收尾…），不要写「XX 式」这种文体词。
  summary 若原文没有 WB 号也没有社区分，就**照实说明没有可对照的分**，不要编造分数。
- tags：**正文里一个 #标签都不要写**（固定四件套和提取词都由后台在存定稿时统一生成：
  `#威士忌品酒笔记 #威士忌分享瓶 #威士忌 #好酒推荐` 置前，加后台从这篇文章识别出的
  酒厂 / 桶型 / 产区 / 类型词，去重后 ≤9）。你写了反而会多出畸形标签（如把两个桶型连成一个）。
正文总量 300~600 字（含 tags；**选了合并版 distillery 时，story 会被跳过，总量放宽到 500~800 字**）。
风味词用大路词，桶型用英文规范单数。
**正文一律不得出现出处 / 来源 / 考证类标注**（据 X、（据 X）、出处：X、（Whiskybase…）、（WB…）等）。
**不得编造原文没有的内容**，尤其是：① 用户的个人经历（在哪买的、跟谁喝的、什么时候开的、花了多少钱）；
② 年份 / 桶号 / 瓶数 / 评分 / 价格 / 酒厂史实。原文只有口述风味时，就只写口述风味。"""

# ★ 这是「统一风格卡」的**代码默认值**（= 最推荐 · 不知今天要喝啥固定骨架）；
#   界面上（🧩 文案提示词）可以改，改完的版本存 prompts 表覆盖它。
#   取值一律走 resolve_prompt("house_style")，不要直接引用这个常量。
#   切换文案风格预设见 COPY_STYLE_PRESETS / active_copy_style。
HOUSE_STYLE_BRIEF = """【⭐ 最推荐 · 不知今天要喝啥 · 固定骨架 · 必须逐条遵守】
完整说明见 HOUSE-STYLE-RULES.md 文首「最推荐」节。经典六段规则仍作备选。
自动化输出期望（不自动点发布）：3 标题备选 + 正文 + 话题标签 + 一句封面文案。
语气：口语第一人称；具体生活化比喻（正露丸、咸苏打、川贝枇杷露…）；敢下判断；同系列对照。
避免空安利与堆砌香气词。允许负面结论。
正文全篇只允许 闻香👃 / 口感🥃 / 尾韵🙆 三个 emoji 段标，其余行首 emoji 一律不写。
骨架映射（六段管道保留，写法按此约束）：
- title 标题：3 条备选，各 ≤20 字，不带书名号、不带句号；优先 酒款+反差 / 疑问 / 比喻 / 二选一。
  **反差型允许揭一点结论**（例：「60度的Ardmore，泥煤味基本不见」）；不要一次揭完全部判断。
  三种角度各一条：选择型 / 反差型 / 悬念型。
- story 相关故事（= 开场钩子）：出 2~3 条，**每条 1–3 句**，装瓶方/桶型/度数或玩法 + 一句反差或判断；
  可带个人立场与同系列对照；不要灌水式酒厂编年；结尾可用陈述句。
  小标签写角度词（装瓶商来路 / 桶型反差 / 度数诚意…）。
- distillery 酒厂故事：**可选、默认不勾**。仍出 2~3 条独立/合并候选，但角度服务开场，
  不要灌水文厂编年；合并版小标签以「合并」起头，独立版以「独立」起头。近稿路径通常跳过本段。
- params 参数信息：只出 1 条，**一行式**，全角「｜」分隔；字段缺则跳过，不补占位：
  酒名（产区）｜蒸馏/年份｜陈年｜桶型｜度数｜WB
  （有装瓶商/瓶数也可写入，但不要为凑字段硬编；桶型写完整英文；数值原样照抄；年份只写真年份）
- flavor 风味描述：出 2 条，都只准写成 闻香👃 / 口感🥃 / 尾韵🙆 三行；段标紧贴词尾无空格；
  每行 **1–2 个主调 + 质感**。第 1 条详版、第 2 条简版（同一口径只压字数）；**近稿默认用简版**。
- summary 总结（= 个人结论）：出 2~3 条，每条一段口语结论（约 80~180 字）：适不适合谁、和同类对照、性价比/门槛；
  **允许负面**。有 WB 社区分再写对照；**没有就跳过，不要编造、不要硬凑对照**。
  收尾优先「定性收尾」，其次「分边收尾」；「反问收尾」作备选。小标签写角度词，不要写「XX 式」。
  不要强制旧的「反问/分边/定性」三件套硬模板凑齐，但三条角度可以互补。
- tags：**正文里一个 #标签都不要写**；后台存定稿时统一生成：
  `#威士忌品酒笔记 #威士忌分享瓶 #威士忌 #好酒推荐` 置前，再补酒厂/桶型/产区/类型词，去重后 ≤9。
正文总量以近稿为准偏短（约 180~320 字亦可；含 tags 时独立路径仍可落在 300 上下）。
风味词用大路词 + 具体生活化锚点。桶型用英文规范单数。
**正文一律不得出现出处 / 来源 / 考证类标注**。
**不得编造原文没有的内容**（个人经历、年份、桶号、瓶数、评分、价格、酒厂史实）。"""

# --------------------------------------------------------------------------
# 文案风格预设（内容创作链路）
#   · 最推荐排第一，DEFAULT_COPY_STYLE 指向它；切换后写入 prompts.house_style + settings
#   · resolve_prompt("house_style") 仍尊重用户在编辑器里手改的覆盖
# --------------------------------------------------------------------------
DEFAULT_COPY_STYLE = "buzhi_skeleton"
COPY_STYLE_PRESETS = [
    {
        "id": "buzhi_skeleton",
        "label": "不知今天要喝啥 · 固定骨架",
        "recommended": True,
        "summary": "开场钩子 → 短参数行 → 闻香/口感/尾韵 → 口语结论；反差标题可揭一点；默认不勾酒厂段、风味简版、定性收尾。",
        "body": HOUSE_STYLE_BRIEF,
    },
    {
        "id": "classic_six",
        "label": "经典六段统一风格卡",
        "recommended": False,
        "summary": "文体锁定、角度放开：story 60~80 字硬顶、完整参数行、summary 强制 WB 对照 + 反问/分边/定性三件套。",
        "body": HOUSE_STYLE_BRIEF_CLASSIC,
    },
]
COPY_STYLE_BY_ID = {p["id"]: p for p in COPY_STYLE_PRESETS}


def _ensure_settings_table(conn=None):
    own = conn is None
    if own:
        conn = new_conn()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS settings("
            "key TEXT PRIMARY KEY, value TEXT DEFAULT '', "
            "updated_at TEXT DEFAULT (datetime('now','localtime')))"
        )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def get_setting(key, default=""):
    _ensure_settings_table()
    conn = new_conn()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        val = row["value"]
        return default if val is None else val
    except sqlite3.Error:
        return default
    finally:
        conn.close()


def set_setting(key, value):
    _ensure_settings_table()
    conn = new_conn()
    try:
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) "
            "VALUES(?,?,datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, "" if value is None else str(value)),
        )
        conn.commit()
    finally:
        conn.close()


def get_active_copy_style():
    """当前激活的文案风格预设 id；无效或空时回落到最推荐。"""
    cur = (get_setting("active_copy_style", "") or "").strip()
    if cur in COPY_STYLE_BY_ID:
        return cur
    return DEFAULT_COPY_STYLE


def copy_style_preview(body, n=120):
    text = re.sub(r"\s+", " ", str(body or "").strip())
    return text[:n] + ("…" if len(text) > n else "")


def activate_copy_style(style_id, *, force_write=True):
    """切换文案风格预设：持久化 active_copy_style，并把 body 写入 prompts.house_style。"""
    preset = COPY_STYLE_BY_ID.get(style_id)
    if not preset:
        raise KeyError(style_id)
    set_setting("active_copy_style", style_id)
    if force_write:
        save_prompt("house_style", preset["body"])
    return preset


def list_copy_styles():
    active = get_active_copy_style()
    ov = (prompt_overrides().get("house_style") or {}).get("body") or ""
    cur_body = ov.strip() or prompt_default("house_style")
    out = []
    for p in COPY_STYLE_PRESETS:
        out.append({
            "id": p["id"],
            "label": p["label"],
            "recommended": bool(p.get("recommended")),
            "active": p["id"] == active,
            "summary": p.get("summary") or "",
            "preview": copy_style_preview(p["body"]),
            "chars": len(p["body"]),
            "matches_current": cur_body.strip() == (p["body"] or "").strip(),
        })
    return {"active": active, "styles": out, "current_preview": copy_style_preview(cur_body)}


def migrate_default_copy_style():
    """启动时：默认激活最推荐；若 prompts.house_style 仍是经典/旧覆盖，换成推荐正文。"""
    _ensure_settings_table()
    active = (get_setting("active_copy_style", "") or "").strip()
    if not active:
        set_setting("active_copy_style", DEFAULT_COPY_STYLE)
        active = DEFAULT_COPY_STYLE
    if active not in COPY_STYLE_BY_ID:
        set_setting("active_copy_style", DEFAULT_COPY_STYLE)
        active = DEFAULT_COPY_STYLE
    preset = COPY_STYLE_BY_ID[active]
    ov = (prompt_overrides().get("house_style") or {}).get("body") or ""
    classic = HOUSE_STYLE_BRIEF_CLASSIC.strip()
    recommended = HOUSE_STYLE_BRIEF.strip()
    ov_s = ov.strip()
    # 无覆盖 → 写入当前激活预设正文
    if not ov_s:
        save_prompt("house_style", preset["body"])
        return active
    # 已是当前激活预设正文
    if ov_s == (preset["body"] or "").strip():
        return active
    # 走最推荐时：经典版/旧「统一风格卡」头锁死默认 → 强制换成推荐正文
    if active == DEFAULT_COPY_STYLE:
        looks_classic = (
            ov_s == classic
            or ov_s.startswith("【统一风格卡")
            or "文体锁定、角度放开" in ov_s[:80]
        )
        looks_recommended = ov_s.startswith("【⭐ 最推荐") or "不知今天要喝啥" in ov_s[:80]
        if looks_classic or not looks_recommended:
            save_prompt("house_style", recommended)
            return active
    # 其它手改（用户在编辑器里改过且不像经典）：尊重覆盖
    return active





def _hs_marker_of(line):
    """这一行是否为风味段标？返回 (规范段标, 剩余正文) 或 None。

    判定门槛：剥掉行首符号后以 闻香/香气/闻 · 口感/口味/入口/饮 · 尾韵/余韵/尾 开头，
    且 **原本带行首 emoji 或 词后紧跟冒号** 至少一个成立 ——
    否则「闻起来像香水，喝起来像糖水」这类正文会被误判成段标。
    """
    s = re.sub(r"^[\s\u3000]+", "", str(line or ""))
    s = _HS_LEAD_JUNK.sub("", s)
    had = bool(_HS_EMOJI.match(s))
    if had:
        s = re.sub(r"^[\s\u3000]+", "", _HS_EMOJI.sub("", s))
    for words, canon in _HS_MARK_WORDS:
        for w in words:
            if not s.startswith(w):
                continue
            rest = s[len(w):]
            rest_emoji = had or bool(_HS_EMOJI.match(rest))
            rest = re.sub(r"^[\s\u3000]+", "", _HS_EMOJI.sub("", rest))
            # 「尾韵 & 整体：」这类标记词后带 1~2 个修饰字再跟冒号的写法，一并吃掉
            m2 = _HS_MARK_TAIL.match(rest)
            if m2:
                colon = True
                rest = rest[m2.end():].strip()
            else:
                colon = rest[:1] in (":", "：")
                rest = re.sub(r"^[:：]\s*", "", rest).strip()
            return (canon, rest) if (rest_emoji or colon) and rest else None
    return None


def _hs_peel(line):
    """去行首空白 / 列表符 / emoji，返回 (剩余文本, 原本是否带行首 emoji)。"""
    s = str(line or "")
    had = False
    for _ in range(4):
        s = re.sub(r"^[\s\u3000]+", "", s)
        s = _HS_LEAD_JUNK.sub("", s)
        if not _HS_EMOJI.match(s):
            break
        had = True
        s = _HS_EMOJI.sub("", s)
    return re.sub(r"^[\s\u3000]+", "", s).strip(), had


def _hs_strip_cites(line):
    s = line
    s2 = _HS_CITE.sub("", s)
    s2 = _HS_CITE2.sub("", s2)
    s2 = re.sub(r"[（(]\s*[）)]", "", s2)
    return re.sub(r"[ \t]{2,}", " ", s2).strip(" \t，,、；;")


def _hs_norm_punct(line):
    """正文标点归一（**不碰百分号**，避免把散文里的 58.9% 改成 58.9%vol）。"""
    s = str(line or "")
    s = re.sub(r"(?<!—)—(?!—)", "——", s)
    # 房规：断句一律用句号，不用分号（作者口味：分号看着像没断干净）
    s = re.sub(r"[；;]\s*", "。", s)
    s = re.sub(r"\s+([，。；：、！？）」』】])", r"\1", s)
    s = re.sub(r"([（「『【])\s+", r"\1", s)
    s = re.sub(r"(\d)\s{2,}(年|瓶)", r"\1 \2", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


_HS_BOTTLER_LABEL = re.compile(r"装瓶商|装瓶方|Bottler", re.I)
# 年代表达式（不是具体年份）：抽取前抹掉，避免「1980 年代末」被读成 1980
_HS_DECADE = re.compile(r"\d{2,4}\s*(?:年\s*(?:代|初|末|中|前半|后半)|[sS](?:\s*(?:末|初|中))?|'s|’s)")
# 参数字段行的标签（这些标签左边的词是字段名，不是酒款名）
_HS_PARAM_LABEL = re.compile(r"酒厂|蒸馏厂|Distillery|类型|产区|Region|桶型|Cask|Type|"
                             r"酒龄|Age|酒精度|ABV|容量|Size|瓶数|桶号|蒸馏|装瓶", re.I)
# 「蒸馏 / 装瓶：2009 / 2021」这类并写形式，抽取前先拆成可识别的两段
_HS_YEARS_PAIR = re.compile(r"蒸馏\s*[/／]\s*装瓶\s*[:：]?\s*(\d{4})\s*[/／]\s*(\d{4})")


def _hs_head(raw, name="", fallback=""):
    """参数行第 1 格：酒款名（产区）。识别不到就用任务里的酒款名。"""
    first, _ = _hs_peel((str(raw or "").splitlines() or [""])[0])
    first = first.strip()
    head = ""
    is_bottler_row = bool(_HS_BOTTLER_LABEL.match(first))
    m = re.match(r"^([^｜|:：]{2,40})[：:]\s*(.*)$", first)
    if m and not is_bottler_row:
        label, val = m.group(1).strip(), m.group(2).strip()
        if _HS_LABEL_ONLY.match(label):
            cand = re.split(r"[｜|]", val)[0].strip()     # 「基本信息：Glen Garioch 40yo…」取冒号右边第一格
            if 2 <= len(cand) <= 40 and not _HS_PARAM_HINT.search(cand):
                head = cand
        elif _HS_PARAM_LABEL.search(label):
            head = ""                                    # 「蒸馏年份 Vintage：2009」这类是参数字段行，不是酒款名
        else:
            head = label
    if not head and not m and not is_bottler_row:
        seg = re.split(r"[｜|]", first)[0].strip()
        seg = _HS_FIELD_LABEL.sub("", seg).strip()
        if 2 <= len(seg) <= 40 and "：" not in seg and ":" not in seg \
                and not _HS_PARAM_HINT.search(seg) and not _HS_LABEL_ONLY.match(seg):
            head = seg
    head = head.strip(" ·｜|,，。")
    if not head or _HS_PARAM_HINT.search(head) or _HS_LABEL_ONLY.match(head):
        head = (name or fallback or "").strip()
    return head


_HS_BOTTLER_HEAD = re.compile(r"^(?:装瓶商|装瓶方|Bottler)\s*[:：]?\s*", re.I)
_HS_CASK_LOOSE = re.compile(
    r"((?:Refill\s+|Fresh\s+|First\s+Fill\s+|Second\s+Fill\s+|1st\s+Fill\s+)?"
    r"(?:Bourbon|Sherry|Oloroso|PX|Pedro\s+Ximenez|Madeira|Port|Rum|Wine|Virgin\s+Oak|Mizunara)"
    r"(?:\s+(?:Butt|Hogshead|Barrel|Cask|Puncheon|Octave|Firkin|Pipe|Quarter))?)", re.I)


def _hs_bottler(raw):
    s = str(raw or "")
    m = re.search(r"(?:装瓶商|装瓶方|Bottler)\s*[:：]?\s*([^\n｜|]{2,50})", s, re.I)
    if m:
        v = _HS_BOTTLER_HEAD.sub("", m.group(1).strip()).strip()   # 别把「Bottler：」再带进值里
        v = re.sub(r"^(?:装瓶商|装瓶方)\s*", "", v).strip()
        if v:
            return v.strip(" ·,，。")
    m = re.search(r"([A-Za-z][^\n｜|，,]{1,44}?)\s*装瓶", s)
    if m:
        return m.group(1).strip().strip(" ·,，。") + " 装瓶"
    # 兜底：某一段是明显的公司名（Ltd / Limited / & Co），且不是第一格（第一格是酒款名）
    for i, seg in enumerate(re.split(r"[｜|]", s)):
        seg = seg.strip().strip(" ·,，。")
        if i == 0 or len(seg) > 64:
            continue
        if re.search(r"\b(?:Ltd|Limited|Co\.|& ?Co|Whisky Co|Distillers|Bottlers)\b", seg, re.I):
            return seg
    return ""


def _hs_marks(raw):
    s = str(raw or "")
    out = []
    for pat, canon in _HS_MARKS:
        if re.search(pat, s, re.I) and canon not in out:
            out.append(canon)
    m = re.search(r"warehouse\s*(\d+)", s, re.I)
    if m:
        out.append("Warehouse " + m.group(1))
    return out


def _hs_rebuild_params(text, name="", fallback_head=""):
    """任意形式的参数文本 → HOUSE-STYLE-RULES.md 4.2 的一行式。缺参数则返回 ""。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    # 「1980 年代末 / 1980s / 80 年代」不是年份，抽取前先抹掉，免得被 `_f_bottled` 读成 1980
    cleaned = _HS_DECADE.sub(" ", _HS_YEARS_PAIR.sub(r"蒸馏 \1｜装瓶 \2", raw))
    flat = _small_baseline(cleaned)
    f = {k: v for k, v in _small_fields(flat).items() if v}
    try:                                                    # 酒龄能由「装瓶−蒸馏」算出就不写
        if f.get("age") and f.get("distill") and f.get("bottled"):
            if int(f["bottled"].split()[1]) - int(f["distill"].split()[1]) == int(f["age"].split()[0]):
                f.pop("age")
    except (ValueError, IndexError):
        pass
    size = _HS_SIZE.search(raw) or _HS_SIZE_CL.search(raw)
    wb = _HS_WB_ID.search(raw)
    marks = _hs_marks(raw)
    cask = f.get("cask") or ""
    if not cask:                                            # 兜底：Fresh Bourbon / Oloroso 这类没带容器名的写法
        lm = _HS_CASK_LOOSE.search(_HS_YEARS_PAIR.sub(" ", raw))
        if lm:
            cask = re.sub(r"\s{2,}", " ", lm.group(1)).strip()
    if not (f or size or wb or marks or cask):
        return ""
    segs = []
    head = _hs_head(raw, name, fallback_head)
    if head:
        segs.append(head)
    bot = _hs_bottler(raw)
    if bot:
        segs.append(bot)
    years = " / ".join(x for x in (f.get("distill"), f.get("bottled")) if x)
    if years:
        segs.append(years)
    for k in ("age", "cask", "bottles", "abv"):
        if k == "cask":
            if cask:
                cnum = re.search(r"#\s*(\d{1,6})", raw)
                if cnum and not re.search(r"#\s*\d", cask):
                    cask = "%s #%s" % (cask, cnum.group(1))
                segs.append(cask)
        elif f.get(k):
            segs.append(f[k])
    # 容量（700ml / 75cl）与 OB / IB 标记不进参数行（2026-11-04 起）：模型偶发写出来也在这里抹掉
    marks = [m for m in marks if m not in ("OB", "IB")]
    if marks:
        segs.append(" · ".join(marks))
    if wb:
        segs.append("WB " + wb.group(1))
    return HOUSE_SEP.join(segs)


def _hs_is_param_row(line):
    s = str(line or "").strip()
    if len(s) < 6 or not _HS_PARAM_HINT.search(s):
        return False
    if not (_HS_FIELD_LABEL.match(s) or HOUSE_SEP in s or "|" in s):
        return False
    return bool({k: v for k, v in _small_fields(_small_baseline(s)).items() if v})


def _hs_run_member(line):
    s = str(line or "").strip()
    return bool(_hs_is_param_row(s) or (_HS_FIELD_LABEL.match(s) and len(s) <= 90))


def _hs_fold_param_rows(lines, rep):
    """把连续的「逐行式 / 一行式」参数行折叠成单块，再重建成一行式。"""
    out, i, n = [], 0, len(lines)
    while i < n:
        s = lines[i]
        if s.strip() and _hs_run_member(s):
            j = i
            while j < n and lines[j].strip() and _hs_run_member(lines[j]):
                j += 1
            run = lines[i:j]
            if any(_hs_is_param_row(x) for x in run) and (len(run) >= 2 or HOUSE_SEP in s or "|" in s):
                line = _hs_rebuild_params("\n".join(run))
                if line:
                    rep["params_rebuilt"] = rep.get("params_rebuilt", 0) + 1
                    if len(run) > 1:
                        rep["param_rows_folded"] = rep.get("param_rows_folded", 0) + len(run)
                    out.append(line)
                    i = j
                    continue
        out.append(s)
        i += 1
    return out


def _hs_collapse(lines):
    out = []
    for ln in lines:
        s = ln.rstrip()
        if not s.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(s)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def _hs_order_tags(found):
    """固定四件套置前 + 其余按原顺序去重追加 + 截到 HOUSE_TAGS_MAX；空输入返回 ""。"""
    found = [str(t).strip() for t in (found or []) if str(t or "").strip()]
    if not found:
        return ""
    seen, ordered = set(), []
    for t in list(HOUSE_TAG_BASE) + found:
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    return " ".join(ordered[:HOUSE_TAGS_MAX])


def _hs_split_tags(body, rep):
    """抽出 #tags（只认段尾连续标签串与纯标签行，**避免误吃桶号 #13**）。"""
    src = str(body or "")
    found = []

    def _take(m):
        found.extend(re.findall(r"#[^\s#]+", m.group(0)))
        return ""

    src = re.sub(r"((?:[\s\u3000]*#[^\s#]+){3,})[\s\u3000]*$", _take, src)
    keep = []
    for ln in src.split("\n"):
        if re.match(r"^[\s\u3000]*(?:#[^\s#]+[\s\u3000]*){3,}$", ln):
            found.extend(re.findall(r"#[^\s#]+", ln))
            continue
        keep.append(ln)
    src = "\n".join(keep)
    if not found:
        return src, ""                              # 这一段本来没有 tags，不要凭空补四件套
    ordered = _hs_order_tags(found)
    if ordered.split() != found:
        rep["tags_normalized"] = rep.get("tags_normalized", 0) + 1
    return src, ordered


_HS_INLINE_MARK = re.compile(r"\s*(?=(?:口感|口味|尾韵|余韵)[^：:\n]{0,6}\s*[:：])")


def _hs_split_inline_marks(text):
    """老候选常把三件套挤在一行（`闻香：…口感：…尾韵：…`）→ 拆成三行再归一。"""
    out = []
    for ln in str(text or "").split("\n"):
        if re.match(r"^\s*[^\u4e00-\u9fff]*\s*(?:闻香|香气)\s*[:：👃]", ln):
            parts = [p for p in _HS_INLINE_MARK.split(ln) if p.strip()]
            out.extend(parts if len(parts) > 1 else [ln])
        else:
            out.append(ln)
    return "\n".join(out)


def _hs_clean_lines(text, rep, do_params=False):
    lines = _hs_split_inline_marks(text).split("\n")
    if do_params:
        lines = _hs_fold_param_rows(lines, rep)
    out = []
    for ln in lines:
        if not ln.strip():
            out.append("")
            continue
        mk = _hs_marker_of(ln)
        if mk:
            body_txt = _hs_norm_punct(_hs_strip_cites(mk[1]))       # 段标行也要去出处 / 归标点
            if not body_txt:
                rep["label_line_dropped"] = rep.get("label_line_dropped", 0) + 1
                continue
            line = mk[0] + " " + body_txt
            if ln.strip() != line:
                rep["marker_normalized"] = rep.get("marker_normalized", 0) + 1
            out.append(line)
            continue
        core, had = _hs_peel(ln)
        if had:
            rep["stray_emoji_removed"] = rep.get("stray_emoji_removed", 0) + 1
        if not core or _HS_LABEL_ONLY.match(core):
            rep["label_line_dropped"] = rep.get("label_line_dropped", 0) + 1
            continue
        core = _hs_norm_punct(_hs_strip_cites(core))
        if not core:
            rep["label_line_dropped"] = rep.get("label_line_dropped", 0) + 1
            continue
        out.append(core)
    return _hs_collapse(out)


def normalize_house_style(title, body, sections=None, name="", fallback_head="",
                           ensure_tags=False, distillery=""):
    """按 HOUSE-STYLE-RULES.md 归一化正文（**不改句子内容**）。

    sections 给定时按段落处理（能精确重建 params 段）；否则整篇按行处理并自动折叠参数块。
    返回 {"title","body","report"}；report 记录每一类改动的命中次数，便于前端展示。
    """
    rep = {}
    secs = {k: str(v or "").strip() for k, v in (sections or {}).items() if str(v or "").strip()}
    body = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    body, tagstr = _hs_split_tags(body, rep)        # 先摘 tags，免得标签行的「#」被当列表符剥掉
    collected = re.findall(r"#[^\s#]+", tagstr)

    if secs:
        for k in secs:                              # 段落里也可能带 tags
            secs[k], more = _hs_split_tags(secs[k], rep)
            collected.extend(re.findall(r"#[^\s#]+", more))
        parts = []
        for k in SEC_ORDER:
            if k not in secs:
                continue
            if k == "params":
                line = _hs_rebuild_params(secs[k], name, fallback_head)
                if line:
                    rep["params_rebuilt"] = rep.get("params_rebuilt", 0) + 1
                    parts.append(line)
                else:
                    parts.append(_hs_clean_lines(secs[k], rep))
            else:
                parts.append(_hs_clean_lines(secs[k], rep))
        body = _hs_collapse("\n\n".join(p for p in parts if p.strip()).split("\n"))
    else:
        body = _hs_clean_lines(body, rep, do_params=True)

    # 标签 = 固定四件套（代码常量，永远置前）+ 已有标签 + 从文章提取的词，去重后 ≤9。
    # 定稿路径 ensure_tags=True：正文原本没标签也补齐；其他调用保持「不凭空补」（HOUSE-STYLE-RULES.md §7）。
    if collected or ensure_tags:
        built = build_tags(body, name, [t.lstrip("#") for t in collected], distillery)
        if built:
            rep["tags_built"] = len(built)
            body = _hs_collapse(body.split("\n"))
            body = (body + "\n\n" + " ".join("#" + t for t in built)).strip()

    title = re.sub(r"[。．\.\s]+$", "", str(title or "").strip())
    title = re.sub(r"^[《【\s]+|[》】\s]+$", "", title)
    if len(title) > HOUSE_TITLE_MAX:
        rep["title_too_long"] = len(title)
    return {"title": title, "body": body, "report": rep}


# 参数语境里的中文数字（度/瓶/年/桶/毫升 等）：命中才算违规；
# 「十年过去」「第一支」「两杯」这类修辞不算 —— 所以只在紧跟参数单位时匹配。
_CN_PARAM_RE = re.compile(
    r"[一二三四五六七八九十百千万两零]{1,8}(?:点[一二三四五六七八九]{1,3})?\s*"
    r"(?:度|%\s*vol|%|瓶|桶|毫升|ml|年陈|年份)")
_CN_DAY_RE = re.compile(r"[一二三四五六七八九十]{1,3}\s*年(?!\s*(?:前|后|过去|来|代|头|初|底|底子))")


def _cn_numeral_hits(text):
    """正文里把「参数数字」写成中文的地方（返回原片段，供体检提示）。"""
    out = []
    for m in _CN_PARAM_RE.finditer(str(text or "")):
        out.append(m.group(0).strip())
    if not out:
        for m in _CN_DAY_RE.finditer(str(text or "")):        # 只说「十二年」这种酒龄写法
            seg = m.group(0).strip()
            if re.search(r"酒龄|陈年|熟成|桶陈", str(text or "")):
                out.append(seg)
    seen, uniq = set(), []
    for h in out:
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    return uniq


def house_style_check(title, body, sections=None):
    """风格体检（**只报不改**）：返回 [{level, code, msg}]。"""
    issues = []
    text = str(body or "")

    def add(code, msg, level="warn"):
        issues.append({"level": level, "code": code, "msg": msg})

    # 1 params 行
    if sections and str(sections.get("params") or "").strip():
        raw, want = str(sections["params"]).strip(), _hs_rebuild_params(sections["params"])
        if want and raw.strip() != want:
            add("params_not_canonical", "params 段不是规范一行式，格式归一可修复")
        lost = _hs_lost_tokens(str(sections["params"]), want)
        if lost:
            add("params_field_lost", "参数行重建后丢了这些片段：%s —— 请手改或确认是否该丢" % "、".join(lost[:4]))
    # 2 段标
    found = set(_HS_MARK_RE.findall(text))
    for canon in _HS_MARK_CANON:
        if canon not in found:
            add("marker_missing", "缺段标 %s" % canon)
    bare = text
    for canon in _HS_MARK_CANON:                      # 规范段标本身带 emoji，先摘掉再查野 emoji
        bare = bare.replace(canon, "")
    extra = re.findall(r"[\u2600-\u27BF\u2B00-\u2BFF\U0001F000-\U0001FAFF]", bare)
    if extra:
        add("stray_emoji", "正文还有 %d 个非规范 emoji（%s）" % (len(extra), " ".join(sorted(set(extra))[:6])))
    # 3' summary 无 WB 分：最推荐路径允许跳过对照，只给 info，不报硬错
    sum_txt = ""
    if sections and str(sections.get("summary") or "").strip():
        sum_txt = str(sections["summary"])
    if sum_txt and not re.search(r"Whiskybase|WB\s*社区|社区分|\d+(?:\.\d+)?\s*分", sum_txt, re.I):
        add("summary_wb_skipped", "summary 未写 WB 分对照（最推荐路径允许跳过；有分再写）", level="info")
    # 3 summary 问句
    tail = text
    if sections and str(sections.get("summary") or "").strip():
        tail = str(sections["summary"])
    else:
        lines = [l for l in text.split("\n") if l.strip()]
        tail = "\n".join(lines[-3:]) if lines else ""
    q = len(re.findall(r"[？?]", tail))
    if q > 1:
        add("summary_multi_question", "summary 段有 %d 个问句；反问收尾只留一个问句" % q)
    mode = summary_mode(tail)
    if q and any(re.search(pat, tail) for pat in _SUMMARY_BRANCH_PATS):
        add("summary_mode_mixed", "summary 段同时出现反问与分边表达；房规要求三种收尾模式段内不混用")
    # 4 tags（只数段尾那一串）
    m = re.search(r"((?:#[^\s#]+[\s\u3000]*){2,})$", text)
    n = len(re.findall(r"#[^\s#]+", m.group(1))) if m else 0
    if n and not (6 <= n <= HOUSE_TAGS_MAX):
        add("tags_count", "tags %d 个，规范是 6~%d 个" % (n, HOUSE_TAGS_MAX))
    # 5 字数（经典规范 300~600；最推荐近稿常 180~320，短于经典下限只给 info，不报硬错）
    nchar = len(re.sub(r"\s", "", text))
    if nchar:
        lo, hi, tip = HOUSE_BODY_MIN, HOUSE_BODY_MAX, "300~600 字"
        if sections and "story" not in sections and str(sections.get("distillery") or "").strip():
            lo, hi, tip = HOUSE_BODY_MERGE_MIN, HOUSE_BODY_MERGE_MAX, "500~800 字（合并版路径）"
        soft_lo = 150 if lo == HOUSE_BODY_MIN else max(300, lo - 150)
        if nchar > hi + 100 or nchar < soft_lo:
            add("body_length", "正文 %d 字，规范 %s" % (nchar, tip))
        elif nchar < lo - 50:
            add("body_length", "正文 %d 字，偏短于经典 %s（最推荐近稿可接受）" % (nchar, tip), level="info")
    # 6' 参数数字必须是阿拉伯数字（只报不改：修辞性说法如「十年过去」「第一支」不算）
    hits = _cn_numeral_hits(text)
    if hits:
        add("params_cn_numeral", "参数数字写成了中文：%s —— 应改成阿拉伯数字（如「五十六点二度」→「56.2 度」）"
            % "、".join("「%s」" % h for h in hits[:5]))

    # 6 禁写
    if _HS_CITE.search(text) or _HS_CITE2.search(text):
        add("citation_present", "正文含出处 / 来源 / 考证类标注")
    if re.search(r"^\s*[-•*]\s", text, re.M):
        add("list_bullet", "正文含列表符（- • *）")
    legacy = [x for x in ("写在前面", "基本信息", "关键词", "品鉴记录", "色泽", "一句话总结") if x in text]
    if legacy:
        add("legacy_label", "正文还有旧模板残留标签：%s（可手动删或由生成层不再产出）" % "、".join(legacy), level="info")
    # 7 同段候选文体一致（生成层验收项）—— 用客观结构判定，不看标签里有没有「式」字
    if sections:
        st_keys = [k for k, v in (sections or {}).items() if isinstance(v, list) and len(v) > 1]
        for k in st_keys:
            items = [str(x) for x in sections[k]]
            bad = _hs_section_style_outliers(k, items)
            if bad:
                add("section_style_mixed",
                    "段落 %s 的候选文体不一致（%s）—— 重跑内容分析创作即可换成统一文体"
                    % (SEC_LABEL.get(k, k), "；".join(bad[:3])))
    return issues


def _hs_lost_tokens(raw, built):
    """参数段里出现、但重建后消失的片段（只挑带数字的，避免噪音）。"""
    if not built:
        return []
    flat = re.sub(r"[\s\u3000（）()·,，。]", "", built)
    out = []
    for seg in re.split(r"[｜|\n；;]|(?<=瓶)|(?<=年)|(?<=度)", str(raw or "")):
        s = seg.strip().strip(" ·-–—,，。:")
        if len(s) < 2 or not re.search(r"\d", s):
            continue
        core = re.sub(r"[\s\u3000（）()·,，。]", "", s)
        if core and core in flat:
            continue
        if HOUSE_SEP.join(re.findall(r"\d{2,}", s)) and all(n in built for n in re.findall(r"\d{2,}", s)):
            continue
        out.append(s)
    return out[:6]


def story_len(text):
    """story 的字数口径：中文字按 1 字计，连续的英文字母/数字（如 Cairdeas、quarter cask、1984）
    每个词各算 1 字，标点与空格不计。"""
    t = text or ""
    cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
    ascii_tokens = len(re.findall(r"[A-Za-z0-9][A-Za-z0-9.%]*", t))
    return cjk + ascii_tokens


# ---------------- 总结段的三种收尾模式（用户三选一，段内不许混） ----------------
SUMMARY_MODES = ("反问", "分边", "定性")
SUMMARY_MODE_LABEL = {"反问": "反问收尾", "分边": "分边收尾", "定性": "定性收尾"}
_SUMMARY_BRANCH_PATS = (r"就别[犹豫碰看买来上]", r"别碰", r"别来", r"别买", r"别上",
                        r"只买", r"只能留", r"只留一", r"不适合当", r"如果你(?:想|要|是)",
                        r"你(?:要|想)的是", r"谁该买", r"二选一", r"选哪一?个", r"要么.{0,12}要么",
                        r"的人(?:上|买|冲|去|别)", r"的直接冲", r"的就上", r"(?:你|大家)为.{0,10}买单", r"劝退")


def summary_mode(text):
    """判定一条总结的收尾模式：以问句收=反问；有分流/条件表达=分边；否则=定性。"""
    t = (text or "").strip()
    if not t:
        return ""
    if re.search(r"[？?]\s*$", t):
        return "反问"
    if any(re.search(p, t) for p in _SUMMARY_BRANCH_PATS):
        return "分边"
    return "定性"


def summary_mode_report(labels, bodies):
    """给定一组 summary 候选的（标签, 正文），报告每条的模式、标签一致性、三种模式覆盖情况。"""
    rows, seen = [], set()
    for i, (lab, body) in enumerate(zip(labels, bodies)):
        mode = summary_mode(body)
        seen.add(mode)
        label_ok = None
        for m in SUMMARY_MODES:
            if SUMMARY_MODE_LABEL[m] in (lab or "") or (lab or "").strip() == m:
                label_ok = (m == mode)
        rows.append({"index": i + 1, "label": (lab or "").strip(), "mode": mode,
                     "mode_label": SUMMARY_MODE_LABEL.get(mode, ""), "label_matches": label_ok})
    missing = [SUMMARY_MODE_LABEL[m] for m in SUMMARY_MODES if m not in seen]
    return {"rows": rows, "modes": [SUMMARY_MODE_LABEL.get(x, x) for x in sorted(seen) if x],
            "missing": missing}


def _hs_section_style_outliers(key, items):
    """同段多条候选里，文体与主流不一致的那几条（客观结构判定）。"""
    bad = []
    if key == "flavor":            # 都必须带齐三个段标
        bad = [f"第 {i+1} 条缺段标" for i, t in enumerate(items)
               if sum(1 for c in _HS_MARK_CANON if c in t) < 3]
    elif key == "params":          # 必须都是单行一行式
        bad = [f"第 {i+1} 条非一行式" for i, t in enumerate(items)
               if "\n" in t.strip() or HOUSE_SEP not in t]
    elif key == "distillery":      # 小标签必须以 独立 / 合并 起头（在调用处已切成标签+正文）
        pass
    elif key == "story":          # story 压到一行：硬上限 40 字（中文按字，英文词/数字各算 1）
        bad = ["第 %d 条 %d 字（房规硬上限 80 字）" % (i + 1, story_len(t))
               for i, t in enumerate(items) if story_len(t) > 80]
    elif key == "summary":        # 三种收尾模式都合法，只查「一条里问句过多」
        bad = [f"第 {i+1} 条有 {len(re.findall(r'[？?]', t))} 个问句（反问收尾只留一个）"
               for i, t in enumerate(items) if len(re.findall(r"[？?]", t)) > 1]
    elif key == "story":          # story 不要用疑问钩子收尾：以陈述句收，可以带一句态度
        bad = [f"第 {i+1} 条不该用问句收尾" for i, t in enumerate(items)
               if re.search(r"[？?]\s*$", t.strip())]
    return bad


def _hs_label_outliers(items):
    """distillery 候选的小标签是否都以「独立」或「合并」起头（旧数据会不合规）。"""
    return [l for l in items if l and not re.match(r"^(独立|合并)", l)]


def get_brief(db, tid):
    r = db.execute("SELECT * FROM briefs WHERE task_id=?", (tid,)).fetchone()
    if not r:
        return {"task_id": tid, "bottle_image": "", "main_title": "",
                "sub_title": "", "small_text": "", "flavor_words": "", "updated_at": ""}
    b = dict(r)
    b.pop("icon_desc", None)          # 已下线的旧列：保留在库里，但不往外暴露
    return b


def save_brief(db, tid, fields):
    cur = get_brief(db, tid)
    cur.update({k: fields.get(k, cur.get(k, "")) for k in BRIEF_FIELDS})
    db.execute("""INSERT INTO briefs(task_id,bottle_image,main_title,sub_title,small_text,flavor_words,updated_at)
                  VALUES(?,?,?,?,?,?,datetime('now','localtime'))
                  ON CONFLICT(task_id) DO UPDATE SET
                    bottle_image=excluded.bottle_image,
                    main_title=excluded.main_title, sub_title=excluded.sub_title,
                    small_text=excluded.small_text, flavor_words=excluded.flavor_words,
                    updated_at=excluded.updated_at""",
               (tid, cur["bottle_image"], cur["main_title"],
                cur["sub_title"], cur["small_text"], cur["flavor_words"]))
    db.commit()
    return get_brief(db, tid)


def sync_brief_title_from_version(db, tid, title):
    """把「正式版本」文案的标题同步进封面物料的主标题。

    封面生成读的就是 brief.main_title（封面创作 / 实拍场景都从这里取），所以确认正式版本时
    必须把它一起切过来，否则封面还在用旧标题。只写 main_title，不动副标题/小字/风味词；
    标题为空则不动，避免把已有标题清掉。返回是否真的改动了。
    """
    title = (title or "").strip()
    if not title:
        return False
    try:
        cur = get_brief(db, tid) or {}
        if (cur.get("main_title") or "").strip() == title:
            return False
        brief = save_brief(db, tid, {"main_title": title})
    except Exception:
        return False                       # 数据库没写成 → 如实返回未同步
    try:                                   # 落工作区 brief.json 失败不影响数据库结果
        t = get_task(db, tid)
        if t:
            brief_to_json_file(t, brief)
    except Exception:
        pass
    return True


def brief_to_json_file(t, brief):
    """把物料镜像到工作区 brief.json —— 供 DSH 侧 skill / 任意外部流程读取同一份输入。"""
    ws = t["workspace"] or ""
    if not ws:
        return None
    def rel(p):
        return os.path.relpath(p, ws) if p and inside(ws, p) else (p or "")
    payload = {
        "content_id": t["content_id"], "task_id": t["id"],
        "name": t["name"], "distillery": t["distillery"], "wb_id": t["wb_id"],
        "workspace": ws,
        "bottle_image": rel(brief.get("bottle_image", "")),
        "main_title": brief.get("main_title", ""),
        "sub_title": brief.get("sub_title", ""),
        "small_text": brief.get("small_text", ""),
        "flavor_words": brief.get("flavor_words", ""),
        "style": DEFAULT_STYLE, "aspect": COVER_ASPECT,
        "style_template": STYLE_TEMPLATES[DEFAULT_STYLE][1],
        "assets_dir": "assets/", "renders_dir": "renders/",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    path = os.path.join(ws, "brief.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return path


def load_style_template(style=None):
    """读取 whisky-cover-image skill 的提示词模板（取文件中第一个 ``` 围栏块）。
    返回 (prompt_text, 风格名)；读不到时返回 (None, 风格名)。"""
    key = style if style in STYLE_TEMPLATES else DEFAULT_STYLE
    name, rel = STYLE_TEMPLATES[key]
    path = os.path.join(SKILL_COVER, rel)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None, name
    m = re.search(r"```[a-zA-Z]*\s*\n(.*?)\n```", text, re.S)
    return (m.group(1).strip() if m else text.strip()), name


def style_info(style=None):
    key = style if style in STYLE_TEMPLATES else DEFAULT_STYLE
    name, rel = STYLE_TEMPLATES[key]
    path = os.path.join(SKILL_COVER, rel)
    return {"key": key, "name": name, "skill_file": path,
            "available": os.path.exists(path), "aspect": COVER_ASPECT}


def build_cover_prompt(t, brief, style=None):
    """C5: 用物料填充 skill 模板的占位符，生成生图提示词。

    占位符映射：
      {大标题}                              ← brief.main_title（缺省用酒款名）
      {作品名 · 类型 · 年份 · 酒精度 · 瓶数 · 桶型} ← brief.sub_title + small_text（逐行写死）
      {4个风味词}                            ← brief.flavor_words
    """
    tmpl, style_name = load_style_template(style)
    main_title = (brief.get("main_title") or "").strip() or (t["name"] or "").strip()
    sub_title = (brief.get("sub_title") or "").strip()
    # 小字文案＝酒款参数（SMALL-TEXT-RULES.md）：拼提示词前再归一化一次，挡住存量脏数据
    small = normalize_small_text(brief.get("small_text"), t["name"] or "", sub_title, t["distillery"] or "")
    flavors = (brief.get("flavor_words") or "").strip()

    if not tmpl:      # skill 模板读不到时的兜底，避免整条链路挂掉
        tmpl = ("竖版威士忌品饮笔记封面。以参考图中的酒瓶为主体，锐利清晰、保留酒标细节，四周留边。"
                "纸感留白、安静档案感。\n\n【文字】三层字号递减、颜色分层：\n"
                "- 主标题（最大·深墨色）：{大标题}\n"
                "- 副标题（约主标题 1/2 字号·酒标强调色·字重较重）：{副标题}\n"
                "- 信息小字（最小·最淡，可分 1-2 行）：\n{作品名 · 类型 · 年份 · 酒精度 · 瓶数 · 桶型}\n"
                "- 风味词：{4个风味词}\n画面不出现其它任何文字、字母、数字、Logo、水印。")

    # 副标题独立成层（模板里为 {副标题}），不再混进信息小字
    info_lines = [x for x in (small,) if x]
    out = tmpl.replace("{大标题}", main_title or "（按文案定稿取标题）")
    out = out.replace("{副标题}", sub_title or "（本款不出副标题，该层留空）")
    out = out.replace("{作品名 · 类型 · 年份 · 酒精度 · 瓶数 · 桶型}",
                      "\n".join("  " + l for l in info_lines) if info_lines
                      else "（本款不出信息小字，该层留空）")
    out = out.replace("{4个风味词}", flavors or "（按酒款风味自行取 4 个）")

    # 去掉模板里给示例用的两行占位数据与说明
    kept = []
    for ln in out.split("\n"):
        s = ln.strip()
        if s.startswith("THOMPSON BROS") or s.startswith("2009 蒸馏 / 2021 装瓶"):
            continue
        kept.append(ln.replace("   ← 逐行写死，例：", "").replace("← 逐行写死，例：", ""))
    out = "\n".join(kept).rstrip()
    return out


# --------------------------------------------------------------------------
# 封面素材变体：草稿版 / 正式版（materials.variant）
#   draft = 草稿预览（1K，512 宽）· final = 正式出图（2K，1024 宽）· asset = 上传的物料图
#   新生成时直接按 mode 打标；存量与外部丢进工作区的图按像素宽度兜底判定（≥1000 → final）。
# --------------------------------------------------------------------------
VARIANT_LABEL = {"draft": "草稿版", "final": "正式版", "asset": "物料图", "": "未分类"}


def image_pixel_size(path):
    """读 PNG / JPEG / WEBP 的像素尺寸，不依赖第三方库。读不到返回 None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                w, h = struct.unpack(">II", head[16:24])
                return (w, h)
            if head[:2] == b"\xff\xd8":                       # JPEG：扫 SOF 段
                f.seek(2)
                while True:
                    b = f.read(1)
                    while b and b != b"\xff":
                        b = f.read(1)
                    if not b:
                        return None
                    while b == b"\xff":
                        b = f.read(1)
                    if not b:
                        return None
                    if b[0] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
                        f.read(3)
                        h, w = struct.unpack(">HH", f.read(4))
                        return (w, h)
                    seg = f.read(2)
                    if len(seg) < 2:
                        return None
                    f.seek(struct.unpack(">H", seg)[0] - 2, 1)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                fmt = head[12:16]
                if fmt == b"VP8X":
                    w = int.from_bytes(head[24:27], "little") + 1
                    h = int.from_bytes(head[27:30], "little") + 1
                    return (w, h)
                if fmt == b"VP8 ":
                    w = struct.unpack("<H", head[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", head[28:30])[0] & 0x3FFF
                    return (w, h)
                if fmt == b"VP8L":
                    bits = int.from_bytes(head[21:25], "little")
                    return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    except (OSError, struct.error, IndexError):
        return None
    return None


# 上传物料图的命名：<slot>-<HHMMSS>[-n].ext，slot ∈ bottle / icon / asset
_UPLOAD_NAME = re.compile(r"^(?:bottle|icon|asset)-\d{4,8}", re.I)


def guess_variant(path, note="", mode=""):
    """判定一张封面素材属于草稿版还是正式版。

    判序：生成时的 mode → 上传物料图命名 → **像素宽度**（1K 草稿 / 2K 正式）→ note 关键词。
    注意：不能只看路径里的 assets/ —— 历史封面被 migrate_workspaces.py 搬进了 assets/legacy/，
    只按路径判会把整批封面误判成物料图。
    """
    if mode in ("draft", "final"):
        return mode
    p, n = str(path or ""), str(note or "")
    if _UPLOAD_NAME.match(os.path.basename(p)) or n.startswith(("bottle ·", "icon ·", "asset ·")):
        return "asset"
    sz = image_pixel_size(p)
    if sz:
        return "final" if sz[0] >= 1000 else "draft"
    if re.search(r"草稿|draft|预览", n, re.I):
        return "draft"
    if re.search(r"终版|定稿|正式|final", n, re.I):
        return "final"
    return "draft"


def ensure_image_variants(db, tid):
    """把该任务里 variant 还是空的图片补上分类（每张只算一次，之后直接读库）。返回补的条数。"""
    rows = db.execute("SELECT id,image_path,note FROM materials "
                      "WHERE task_id=? AND kind='image' AND COALESCE(variant,'')=''", (tid,)).fetchall()
    n = 0
    for r in rows:
        v = guess_variant(r["image_path"], r["note"])
        db.execute("UPDATE materials SET variant=? WHERE id=?", (v, r["id"]))
        n += 1
    if n:
        db.commit()
    return n


def task_final_images(db, t, limit=10):
    """任务列表用：这个任务的终版（final）封面图，最多 limit 张，最新的排前面。"""
    rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='image' "
                      "AND variant='final' ORDER BY sort,id", (t["id"],)).fetchall()
    rows = list(rows)[-limit:]                                # 只留最新的 limit 张
    out = []
    for r in rows:
        d = mat_row_to_dict(r, t["workspace"])
        out.append({"id": d["id"], "image_url": d["image_url"], "note": d.get("note") or "",
                    "rel_path": d.get("rel_path") or ""})
    return out


# --------------------------------------------------------------------------
# 序列化
# --------------------------------------------------------------------------
def mat_row_to_dict(r, ws=""):
    keys = r.keys()
    d = {
        "id": r["id"], "task_id": r["task_id"], "kind": r["kind"],
        "title": r["title"], "body": r["body"], "image_path": r["image_path"],
        "note": r["note"], "sort": r["sort"], "created_at": r["created_at"],
        "archived_at": (r["archived_at"] if "archived_at" in keys else "") or "",
    }
    if r["kind"] == "image":
        d["variant"] = (r["variant"] if "variant" in keys else "") or ""
        d["image_url"] = f"/api/image/{r['id']}"
        d["in_workspace"] = bool(ws and inside(ws, r["image_path"]))
        d["rel_path"] = os.path.relpath(r["image_path"], ws) if d["in_workspace"] else ""
    return d


def task_saved(db, t):
    cid, iid = t["copy_material_id"], t["image_material_id"]
    if not cid or not iid:
        return None
    copy = db.execute("SELECT * FROM materials WHERE id=?", (cid,)).fetchone()
    img = db.execute("SELECT * FROM materials WHERE id=?", (iid,)).fetchone()
    if not copy or not img:
        return None
    return {"copy": mat_row_to_dict(copy, t["workspace"]), "image": mat_row_to_dict(img, t["workspace"])}


def task_brief_status(db, t):
    b = get_brief(db, t["id"])
    return {
        "has_bottle": bool((b.get("bottle_image") or "").strip()),
        "has_titles": bool((b.get("main_title") or "").strip()),
        "complete": bool((b.get("bottle_image") or "").strip() and (b.get("main_title") or "").strip()),
    }


# --------------------------------------------------------------------------
# 任务 API
# --------------------------------------------------------------------------
JOB_ACTIVITY_LABEL = {"note": "转写中", "analyze": "分析创作中", "gen": "生图中",
                      "review": "审稿中", "tidy": "整理中"}


def _task_activity(tid):
    """这个任务当前在跑什么（供任务列表/详情页显示"进行中"）。

    纯内存计算：各 job 注册表就是真源，跑完自然消失，不需要往库里写状态、也不会留下脏数据。
    返回 {kind, label, stage, elapsed} 或 None。
    """
    now = time.time()

    def _mk(kind, job):
        started = job.get("started") or now
        ahead = int(job.get("queue_ahead") or 0)
        queued = (job.get("status") == "queued")
        return {"kind": kind,
                "label": "排队中" if queued else JOB_ACTIVITY_LABEL.get(kind, "处理中"),
                "stage": job.get("stage") or (f"前面还有 {ahead} 条" if ahead else ""),
                "queue_ahead": ahead,
                "elapsed": int(max(0, now - started))}

    for job in NOTE_JOBS.values():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return _mk("note", job)
    for job in TIDY_JOBS.values():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return _mk("tidy", job)
    for job in ANALYZE_JOBS.values():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return _mk("analyze", job)
    for job in GEN_JOBS.values():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return _mk("gen", job)
    for job in REVIEW_JOBS.values():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return _mk("review", job)
    return None


@app.route("/api/serial")
def api_serial():
    """看一眼重活闸门：谁在跑、后面排了几个。"""
    return jsonify(SERIAL.snapshot())


@app.route("/api/tasks")
def api_tasks():
    db = get_db()
    # 待发布的排前面（新建任务在最上），已发布的沉到下面
    tasks = db.execute("""SELECT * FROM tasks
                          ORDER BY CASE WHEN COALESCE(status,'draft')='published' THEN 1 ELSE 0 END,
                                   id DESC""").fetchall()
    # 便签来源 + 同名任务计数：三支酒同名时，列表里能靠「便签短码」和「同名 N 条」区分开
    src_map = {r["task_id"]: (r["body"] or "").strip() for r in
               db.execute("SELECT task_id, body FROM materials WHERE note='转写来源'").fetchall()}
    # 已经有转写原文的任务（判断「待转写」用：绑了酒款改了名也不会认错）
    with_text_ids = {r["task_id"] for r in
                     db.execute("SELECT DISTINCT task_id FROM materials "
                                "WHERE note='原始品饮文案'").fetchall()}
    # 有没有分段候选（列表上的「🧠 内容分析创作」要知道是新建还是重做）
    cand_ids = {r["task_id"] for r in
                db.execute("SELECT DISTINCT task_id FROM materials "
                           "WHERE kind='copy' AND note LIKE 'section=%'").fetchall()}
    # 酒标图缩略图：列表卡片上直接看图认酒款（「只取料」阶段就有的那张 bottle 图优先）
    bottle_rows = db.execute("SELECT id, task_id, note FROM materials WHERE kind='image' "
                             "ORDER BY CASE WHEN note LIKE 'bottle%' THEN 0 ELSE 1 END, id").fetchall()
    thumb_map = {}
    for r in bottle_rows:
        thumb_map.setdefault(r["task_id"], f"/api/image/{r['id']}")
    name_counts = {}
    for t in tasks:
        nm = (t["name"] or "").strip()
        if nm and not _is_placeholder_name(nm):
            name_counts[nm] = name_counts.get(nm, 0) + 1
    out = []
    for t in tasks:
        tid = t["id"]
        ensure_image_variants(db, tid)          # 外部脚本直接写库时也自愈分类（已分类的不会重算）
        copies = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='copy'", (tid,)).fetchone()["n"]
        imgs = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='image'", (tid,)).fetchone()["n"]
        counts = {r["variant"]: r["n"] for r in db.execute(
            "SELECT COALESCE(variant,'') variant, COUNT(*) n FROM materials "
            "WHERE task_id=? AND kind='image' GROUP BY COALESCE(variant,'')", (tid,)).fetchall()}
        ws_imgs = len(workspace_image_files(t))
        nm = (t["name"] or "").strip()
        out.append({
            "id": tid, "content_id": t["content_id"], "workspace": t["workspace"],
            "workspace_images": ws_imgs,
            "title": t["title"], "name": t["name"],
            "distillery": t["distillery"], "wb_id": t["wb_id"],
            "copy_count": copies, "image_count": imgs,
            "draft_count": counts.get("draft", 0), "final_count": counts.get("final", 0),
            "asset_count": counts.get("asset", 0),
            "finals": task_final_images(db, t, limit=10),      # 任务列表每行展示的终版图（≤10 张）
            "status": t["status"] or "draft", "published_at": t["published_at"] or "",
            "scheduled_at": t["scheduled_at"] or "",
            "xhs_collection": t["xhs_collection"] or "",
            "brief": task_brief_status(db, t),
            "saved": task_saved(db, t),
            "activity": _task_activity(tid),
            "product_id": t["product_id"] or 0,
            "note_url": src_map.get(tid, ""),                  # 便签链接（没有就是空）
            "intake_state": _intake_state(nm, tid in with_text_ids, src_map.get(tid, "")),
            "name_dup": name_counts.get(nm, 0) if not _is_placeholder_name(nm) else 0,
            "bottle_thumb": thumb_map.get(tid, ""),            # 酒标图（列表卡片认酒款用）
            "has_source": copies > 0,                          # 有料才能做内容分析创作（原文/正文）
            "has_candidates": tid in cand_ids,                  # 已有分段候选（点按钮＝重做）
            "prefetch": _read_prefetch(t),                     # 取料结果：标题/时长/图片数（没有就 {}）
        })
    return jsonify(out)


PUBLISH_STATES = ("draft", "published")


@app.route("/api/tasks/<int:tid>/publish", methods=["POST"])
def api_task_publish(tid):
    """任务发布流转：{"status":"published"} 标记已发布（记时间戳）/ {"status":"draft"} 撤回。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    want = (data.get("status") or "").strip().lower()
    if want not in PUBLISH_STATES:                       # 不传就按当前状态取反
        want = "draft" if (t["status"] or "draft") == "published" else "published"
    if want == "published":
        db.execute("UPDATE tasks SET status='published', published_at=datetime('now','localtime') WHERE id=?", (tid,))
    else:
        db.execute("UPDATE tasks SET status='draft', published_at='' WHERE id=?", (tid,))
    db.commit()
    t = get_task(db, tid)
    return jsonify({"id": tid, "status": t["status"], "published_at": t["published_at"]})


@app.route("/api/tasks/<int:tid>")
def api_task(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    scan_workspace(db, t)                      # C4: 每次读取都把工作区新图登记进来
    ensure_image_variants(db, t["id"])         # 新登记的图补「草稿版 / 正式版」分类
    copies = [mat_row_to_dict(r, t["workspace"]) for r in
              db.execute("SELECT * FROM materials WHERE task_id=? AND kind='copy' ORDER BY sort,id", (tid,)).fetchall()]
    rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='image' ORDER BY sort,id", (tid,)).fetchall()
    images = [mat_row_to_dict(r, t["workspace"]) for r in order_images(rows)]
    brief = get_brief(db, tid)
    prod = product_row(t["product_id"]) if (t["product_id"] or 0) else None
    if prod:
        prod["facts"] = product_facts(prod)
        prod["images"] = product_images(prod)
    return jsonify({
        "task": {"id": t["id"], "content_id": t["content_id"], "workspace": t["workspace"],
                 "slug": t["slug"], "title": t["title"], "name": t["name"],
                 "distillery": t["distillery"], "wb_id": t["wb_id"]},
        "copies": copies, "images": images, "saved": task_saved(db, t),
        "variant_labels": VARIANT_LABEL,
        "brief": brief, "brief_status": task_brief_status(db, t),
        "locked_source": _read_scene_source(t),           # 封面锁定的来源图（成品 tab 标题上方展示）
        "scene_covers": _scene_cover_list(db, t),         # 实拍场景成品记录（成品 tab 里可直接换封面）
        "final_check": _final_check_view(db, t),          # 成品真实性校验结果（未校验/已校验/待确认）
        "source_pick": _read_source_pick(t),              # 原文取自录音稿还是便签正文（按完整度）
        "prompt_preview": build_cover_prompt(t, brief),
        "gen_script_ok": os.path.exists(GEN_SCRIPT),
        "style": style_info(),
        "product": prod,
        "gen_job": active_gen_job(tid),
        "tidy_job": active_tidy_job(tid),
        "activity": _task_activity(tid),
    })


def alloc_task(db, name="", title="", distillery="", wb_id="", slug=""):
    """C1 + C2: 建任务 = 分配唯一内容ID（唯一索引冲突则重取号）→ 插行 → 建工作区 → 初始化物料。
    返回 (tid, content_id, workspace)。新建任务的唯一入口，两条路（API / 新建任务入口）共用。"""
    name = (name or "").strip()
    title = (title or "").strip()
    slug = slugify(slug or name or title or "content")

    last_err = None
    for _ in range(5):                          # 并发兜底：唯一索引冲突则重新取号
        content_id = next_content_id(db)
        try:
            cur = db.execute(
                "INSERT INTO tasks(content_id, slug, title, name, distillery, wb_id) VALUES(?,?,?,?,?,?)",
                (content_id, slug, title or name, name, distillery or "", wb_id or ""))
            db.commit()
            break
        except sqlite3.IntegrityError as e:
            last_err = e
            db.rollback()
    else:
        raise RuntimeError(f"无法分配唯一内容ID: {last_err}")

    tid = cur.lastrowid
    ws = ensure_workspace(content_id, tid, name, slug)      # C2: 建工作区
    db.execute("UPDATE tasks SET workspace=? WHERE id=?", (ws, tid))
    db.commit()
    save_brief(db, tid, {})
    brief_to_json_file(get_task(db, tid), get_brief(db, tid))
    return tid, content_id, ws


@app.route("/api/tasks", methods=["POST"])
def api_add_task():
    db = get_db()
    data = request.get_json(force=True, silent=True) or {}
    name = data.get("name", "") or data.get("title", "")
    try:
        tid, content_id, ws = alloc_task(db, name=name, title=data.get("title", ""),
                                         distillery=data.get("distillery", ""),
                                         wb_id=data.get("wb_id", ""), slug=data.get("slug", ""))
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"id": tid, "content_id": content_id, "workspace": ws}), 201


@app.route("/api/tasks/<int:tid>/save", methods=["POST"])
def api_save(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    cid, iid = data.get("copy_id"), data.get("image_id")
    if not cid or not iid:
        return jsonify({"error": "copy_id and image_id required"}), 400
    for mid in (cid, iid):
        if not db.execute("SELECT 1 FROM materials WHERE id=? AND task_id=?", (mid, tid)).fetchone():
            return jsonify({"error": "material not in this task"}), 400
    db.execute("UPDATE tasks SET copy_material_id=?, image_material_id=? WHERE id=?", (cid, iid, tid))
    db.commit()
    return jsonify(task_saved(db, get_task(db, tid)))


@app.route("/api/tasks/<int:tid>", methods=["DELETE"])
def api_delete_task(tid):
    """删任务：连同物料、封面物料、工作区目录一起删（C2：目录名就是内容ID）。

    正在跑的任务不给删——转写/分析还在往里写东西，删了只会留下半截状态和报错。
    要删就先等它跑完，或者干脆等它失败后再删。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    act = _task_activity(tid)
    if act:
        return jsonify({"error": f"这个任务正在{act['label']}（{act['elapsed']}s），"
                                 f"等它跑完再删；急的话等它出错也行"}), 409
    cid, ws = t["content_id"], t["workspace"]
    n_copy = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='copy'",
                        (tid,)).fetchone()["n"]
    n_img = db.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='image'",
                       (tid,)).fetchone()["n"]
    db.execute("DELETE FROM materials WHERE task_id=?", (tid,))
    db.execute("DELETE FROM briefs WHERE task_id=?", (tid,))
    db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    db.commit()
    try:
        shutil.rmtree(ws, ignore_errors=True)          # 工作区（含 assets/ audio/ renders/ research/）
    except OSError as e:
        print(f"[delete] 工作区删除失败 {ws}: {e}")
    return jsonify({"ok": True, "deleted": {"task_id": tid, "content_id": cid,
                                            "copies": n_copy, "images": n_img,
                                            "workspace": ws}})


@app.route("/api/tasks/<int:tid>/save", methods=["DELETE"])
def api_clear_save(tid):
    db = get_db()
    db.execute("UPDATE tasks SET copy_material_id=0, image_material_id=0 WHERE id=?", (tid,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# 小红书发布：成品 → 发布包 → 预填创作服务平台（停在发布前）
#   平台硬约束来自 xhs-note-publish skill：图 ≤32MB / png·jpg·jpeg·webp（不支持 gif）/
#   比例 3:4~2:1 / 短边 ≥720；标题 ≤20 字；正文 ≤1000 字；图 1~18 张。
#   预填走 node scripts/xhs-prefill.mjs（playwright + CDP 接管 Chrome），**不自动提交**。
# --------------------------------------------------------------------------
XHS_TITLE_MAX = 20
XHS_BODY_MAX = 1000
XHS_IMAGE_MAX = 18
XHS_IMAGE_MB = 32
XHS_FORMATS = (".png", ".jpg", ".jpeg", ".webp")
XHS_RATIO_MIN, XHS_RATIO_MAX = 0.75, 2.0     # 3:4 ~ 2:1
XHS_MIN_EDGE = 720                            # 短边下限
XHS_NODE = os.path.expanduser("~/.local/bin/node")
XHS_SCRIPT = os.path.join(BASE, "scripts", "xhs-prefill.mjs")
XHS_PORT = 9225                               # 与快团团上架的 9224 错开


def _image_size(path):
    """(宽, 高)，读不到返回 (0, 0)。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        try:
            with open(path, "rb") as f:
                head = f.read(24)
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        except OSError:
            pass
    return 0, 0


def xhs_check_image(path):
    """按平台规格校验一张图。返回 (ok, 问题列表, 摘要文案)。"""
    name = os.path.basename(path or "")
    if not path or not os.path.exists(path):
        return False, [f"{name or '（空）'}：文件不存在"], name
    ext = os.path.splitext(path)[1].lower()
    size_mb = os.path.getsize(path) / 1024 / 1024
    w, h = _image_size(path)
    problems = []
    if ext not in XHS_FORMATS:
        problems.append(f"格式 {ext or '未知'} 不支持（平台只收 png/jpg/jpeg/webp，gif 不收）")
    if size_mb > XHS_IMAGE_MB:
        problems.append(f"{size_mb:.1f}MB 超过 {XHS_IMAGE_MB}MB 上限")
    if w and h:
        ratio = w / h
        if not (XHS_RATIO_MIN <= ratio <= XHS_RATIO_MAX):
            problems.append(f"比例 {ratio:.2f} 超出平台推荐 3:4~2:1")
        if min(w, h) < XHS_MIN_EDGE:
            problems.append(f"分辨率 {w}×{h} 低于平台下限（短边 ≥{XHS_MIN_EDGE}）")
    summary = f"{name} · {w}×{h} · {size_mb:.1f}MB" if w else f"{name} · {size_mb:.1f}MB"
    return not problems, problems, summary


def xhs_split_tags(body):
    """把正文拆成 (纯正文, 话题列表)。与前端 splitTags() 同口径：
    末尾连续 ≥2 个 #标签、或末行本身就是一个 #标签，都算标签行。返回的话题**不带 #**。"""
    s = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    m = re.search(r"[\s\u3000]*(?:(?:#[^\s#]+)[\s\u3000]*){2,}$", s)
    if m:
        return s[:m.start()].strip(), [t.lstrip("#") for t in re.findall(r"#[^\s#]+", m.group(0))]
    lines = s.split("\n")
    last = (lines[-1] or "").strip() if lines else ""
    if re.fullmatch(r"#[^\s#]+", last):
        return "\n".join(lines[:-1]).strip(), [last.lstrip("#")]
    return s.strip(), []


def _xhs_material(db, mid, ws, kind=None):
    if not mid:
        return None
    row = db.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()
    if not row or (kind and row["kind"] != kind):
        return None
    return mat_row_to_dict(row, ws)


def xhs_package(db, t):
    """组装小红书发布包：成品标题 / 正文 / 话题 / 成品图 + 规格校验。不写盘。

    成品文案取「官方保存的正式版本」（copy_material_id），没保存过就退到「定稿」物料；
    成品图必须显式保存过版本（image_material_id）——封面不替用户猜。
    """
    copy = _xhs_material(db, t["copy_material_id"], t["workspace"], "copy")
    copy_from = "正式版本"
    if not copy:
        row = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='copy' AND note='定稿' "
                         "ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
        if row:
            copy = mat_row_to_dict(row, t["workspace"])
            copy_from = "定稿"
    image = _xhs_material(db, t["image_material_id"], t["workspace"], "image")
    title = (copy.get("title") or "").strip() if copy else ""
    body = (copy.get("body") or "").strip() if copy else ""
    body_text, tags = xhs_split_tags(body)      # 正文与话题分开：话题要逐个做成平台「真标签」
    checks, problems = [], []
    if image and image.get("image_path"):
        ok, probs, summary = xhs_check_image(image["image_path"])
        checks.append({"label": summary, "ok": ok, "problems": probs})
        problems += probs
    blocks = []
    if not copy:
        blocks.append("还没有成品文案：去「📝 文案创作」勾选后保存正式版本，或先出一份定稿")
    if not image:
        blocks.append("还没有成品封面图：去「🎨 封面创作」选一张，点「📌 用此封面 + 勾选文案设为正式版本」")
    if title and len(title) > XHS_TITLE_MAX:
        blocks.append(f"标题 {len(title)} 字超过平台上限 {XHS_TITLE_MAX} 字，请先改短")
    if body and len(body) > XHS_BODY_MAX:
        blocks.append(f"正文 {len(body)} 字超过平台上限 {XHS_BODY_MAX} 字，请先删减")
    if image and not checks[0]["ok"]:
        blocks.append("成品图不符合平台规格")
    return {
        "ready": not blocks,
        "blockers": blocks,
        "copy_from": copy_from if copy else "",
        "title": title, "title_len": len(title), "title_max": XHS_TITLE_MAX,
        "body": body, "body_len": len(body), "body_max": XHS_BODY_MAX,
        "body_text": body_text, "body_text_len": len(body_text),
        "tags": tags, "tag_count": len(tags),
        "image_paths": [image["image_path"]] if image and image.get("image_path") else [],
        "image_url": image.get("image_url") if image else "",
        "checks": checks,
        "scheduled_at": (t["scheduled_at"] or "") if "scheduled_at" in t.keys() else "",
        "collection": (t["xhs_collection"] or "") if "xhs_collection" in t.keys() else "",
        "original": bool(t["xhs_original"]) if "xhs_original" in t.keys() else False,
        "content_type": (t["xhs_content_type"] or "") if "xhs_content_type" in t.keys() else "",
        "publish_url": "https://creator.xiaohongshu.com/publish/publish?source=official&from=menu&target=image",
    }


@app.route("/api/tasks/<int:tid>/xhs-package")
def api_publish_package(tid):
    """发布包预览（不写盘）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    pack = xhs_package(db, t)
    pack["status"] = xhs_read_status(t)
    pack["script_ok"] = os.path.exists(XHS_SCRIPT) and os.path.exists(XHS_NODE)
    return jsonify(pack)


def xhs_publish_dir(t):
    return os.path.join(t["workspace"] or BASE, "publish")


def xhs_payload(t, pack, pub_dir, inspect=False, schedule=""):
    """预填脚本的输入（也落盘成 publish/xhs-payload.json，方便单跑脚本 / dry-run 自检）。"""
    return {
        "task_id": t["id"], "content_id": t["content_id"], "workspace": t["workspace"],
        "title": pack["title"], "body": pack["body"], "body_text": pack["body_text"],
        "tags": pack["tags"],
        "images": pack["image_paths"],
        "schedule": (schedule or "").strip(),          # "YYYY-MM-DD HH:MM"，空＝立即发布模式
        "collection": (pack.get("collection") or "").strip(),
        "original": bool(pack.get("original")),
        "content_type": (pack.get("content_type") or "").strip(),
        "topic_keywords": xhs_topic_keywords(t, pack),
        "profile_dir": os.path.join(BASE, "data", "xhs-sync-profile"),
        "debug_port": XHS_PORT,
        "status_file": os.path.join(pub_dir, "xhs-status.json"),
        "login_wait_ms": 300_000,
        "inspect": bool(inspect),
    }


def xhs_write_package(t, pack, inspect=False, schedule=""):
    """把发布包落到工作区 publish/（标题 / 正文 / 话题 / 图片路径 + 脚本入参）。"""
    pub_dir = os.path.join(t["workspace"] or BASE, "publish")
    os.makedirs(pub_dir, exist_ok=True)

    def w(name, text):
        with open(os.path.join(pub_dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    w("title.txt", pack["title"] + "\n")
    w("body.txt", pack["body"] + "\n")
    w("tags.txt", " ".join(pack["tags"]) + "\n")
    w("note.md", (f"# {t['content_id']} 小红书发布包\n\n"
                  f"- 内容ID：{t['content_id']}\n- 酒款：{t['name']}\n"
                  f"- 标题（{pack['title_len']}/{XHS_TITLE_MAX} 字）：{pack['title']}\n\n"
                  f"## 标题\n\n{pack['title']}\n\n## 正文\n\n{pack['body']}\n\n"
                  f"## 话题（{pack['tag_count']} 个）\n\n{' '.join(pack['tags'])}\n\n"
                  f"## 图片（按顺序上传）\n\n" + "\n".join(f"- {p}" for p in pack["image_paths"]) + "\n"))
    payload = xhs_payload(t, pack, pub_dir, inspect, schedule)
    with open(os.path.join(pub_dir, "xhs-payload.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return pub_dir, payload


def xhs_read_status(t):
    """读预填脚本写的状态文件；进程已退出就标 running=False。"""
    path = os.path.join(xhs_publish_dir(t), "xhs-status.json")
    if not os.path.exists(path):
        return {"running": False, "stage": "idle", "message": "还没预填过"}
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return {"running": False, "stage": "idle", "message": "状态文件读不到"}
    pid = int(st.get("pid") or 0)
    alive = False
    if pid:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    st["running"] = alive
    return st


@app.route("/api/tasks/<int:tid>/xhs-prefill", methods=["POST"])
def api_publish_prefill(tid):
    """一键预填：写发布包 → 拉起 xhs-prefill.mjs → 浏览器里填好停在发布前。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    if not os.path.exists(XHS_SCRIPT):
        return jsonify({"error": "预填脚本缺失：scripts/xhs-prefill.mjs"}), 500
    if not os.path.exists(XHS_NODE):
        return jsonify({"error": f"未找到 node：{XHS_NODE}"}), 500
    pack = xhs_package(db, t)
    body = request.get_json(force=True, silent=True) or {}
    inspect = bool(body.get("inspect"))
    schedule = (body.get("schedule") if "schedule" in body else (t["scheduled_at"] or "") or "")
    schedule = (schedule or "").strip().replace("T", " ")
    if schedule and not re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}", schedule):
        return jsonify({"error": f"定时发布时间格式不对：{schedule}（应为 YYYY-MM-DD HH:MM）"}), 400
    pub_dir, payload = xhs_write_package(t, pack, inspect, schedule)
    if not pack["image_paths"] or not pack["title"]:
        return jsonify({"error": "；".join(pack["blockers"]) or "发布包不完整", "package": pack}), 400

    payload_path = os.path.join(pub_dir, "xhs-payload.json")
    args = [XHS_NODE, XHS_SCRIPT, "--payload", payload_path]
    if inspect:
        args.append("--inspect")
    with open(os.path.join(pub_dir, "xhs-prefill.log"), "a", encoding="utf-8") as log:
        log.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} 启动预填 ===\n")
        subprocess.Popen(args, cwd=BASE, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)
    return jsonify({"started": True, "package_dir": pub_dir, "payload": payload_path,
                    "inspect": inspect, "warnings": pack["blockers"]})


@app.route("/api/tasks/<int:tid>/xhs-export", methods=["POST"])
def api_publish_export(tid):
    """导出发布包到 <workspace>/publish/ 并在访达里打开（浏览器预填失败时人工粘贴用）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    pack = xhs_package(db, t)
    pub_dir, _ = xhs_write_package(t, pack)
    subprocess.Popen(["open", pub_dir])
    return jsonify({"ok": True, "package_dir": pub_dir, "package": pack})


def xhs_topic_keywords(t, pack):
    """给「拉取小红书标签」用的种子词：酒厂/酒款名 + 现有标签里的酒厂桶型词 + 通用词。"""
    words, seen = [], set()

    def add(w):
        w = (w or "").strip()
        if w and w not in seen and len(w) <= 12:
            seen.add(w)
            words.append(w)

    for tok in re.findall(r"[A-Za-z][A-Za-z'\-]{2,}", (t["name"] or "")):
        add(tok)
    for w in ("威士忌", "单一麦芽", "苏格兰威士忌"):
        add(w)
    for tg in (pack.get("tags") or []):
        if re.fullmatch(r"[A-Za-z0-9]{3,}", tg) or tg.endswith(("桶", "芽")):
            add(tg)
    return words[:6]


@app.route("/api/tasks/<int:tid>/xhs-topics")
def api_xhs_topics(tid):
    """读上一次预填时从平台拉回来的真实话题（带浏览量）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    path = os.path.join(xhs_publish_dir(t), "xhs-topics.json")
    if not os.path.exists(path):
        return jsonify({"topics": [], "message": "还没有拉取过：先点一次「🚀 预填到小红书」，脚本会顺手把真实话题抓回来"})
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return jsonify({"topics": [], "message": "话题文件读不到"}), 500
    data["current_tags"] = (xhs_package(db, t).get("tags") or [])
    return jsonify(data)


# 标签提取词表：按「酒厂 > 桶型 > 产区 > 类型词」优先级命中（见 HOUSE-STYLE-RULES.md §5.6）
HOUSE_TAG_CASK = (("oloroso", "Oloroso"), ("pedro xim", "PX雪莉"), ("px", "PX雪莉"),
                  ("sherry", "雪莉桶"), ("雪莉", "雪莉桶"), ("hogshead", "Hogshead"),
                  ("puncheon", "Puncheon"), ("barrel", "Barrel"), ("butt", "Butt"))
HOUSE_TAG_REGION = (("speyside", "Speyside"), ("斯佩塞", "斯佩塞"),
                    ("islay", "艾雷岛"), ("艾雷", "艾雷岛"),
                    ("campbeltown", "坎贝尔镇"), ("highland", "高地"), ("高地", "高地"),
                    ("lowland", "低地"), ("岛屿", "岛屿区"), ("岛区", "岛屿区"))
HOUSE_TAG_KIND = (("single malt", "单一麦芽"), ("单一麦芽", "单一麦芽"),
                  ("cask strength", "原桶强度"), ("原桶强度", "原桶强度"),
                  ("single cask", "单桶"), ("单桶", "单桶"),
                  ("independent bottler", "独立装瓶"), ("独立装瓶", "独立装瓶"))


def _derive_tags(text, name="", distillery=""):
    """从文章内容提取标签词，按 酒厂 > 桶型 > 产区 > 类型词 的优先级返回（**不含固定四件套**）。

    酒厂名优先用后台登记的酒厂字段，其次酒款名里的英文首词；桶型/产区各只取一个
    （「Oloroso Hogshead」只出 Oloroso，别把两个都塞进去）；类型词最多两个。
    """
    low = ((text or "") + " " + (distillery or "")).lower()
    raw = (text or "") + " " + (distillery or "")
    out = []

    def add(w):
        w = str(w or "").strip().lstrip("#")
        if w and len(w) <= 12 and w not in out:
            out.append(w)

    for src in (distillery or "", name or ""):          # 1) 酒厂
        hit = re.findall(r"[A-Za-z][A-Za-z'\-]{2,}", src)
        if hit:
            add(hit[0])
            break
    for key, tag in HOUSE_TAG_CASK:                      # 2) 桶型（只取一个）
        if key in low:
            add(tag)
            break
    for key, tag in HOUSE_TAG_REGION:                    # 3) 产区（只取一个）
        if key in low or key in raw:
            add(tag)
            break
    kinds = 0                                            # 4) 类型词（最多两个）
    for key, tag in HOUSE_TAG_KIND:
        if kinds >= 2:
            break
        if key in low or key in raw:
            before = len(out)
            add(tag)
            kinds += len(out) - before
    return out


def build_tags(text, name="", kept=None, distillery=""):
    """合成一篇的标签：**固定四件套（代码常量）+ 已有标签 + 从文章提取的词**，去重后 ≤9。

    固定部分由 HOUSE_TAG_BASE 决定、永远置前；提取部分来自 _derive_tags()。
    返回不带 # 的列表。
    """
    merged = []
    for w in list(kept or []) + _derive_tags(text, name, distillery):
        w = str(w or "").strip().lstrip("#")
        if w and w not in merged:
            merged.append(w)
    return [w.lstrip("#") for w in _hs_order_tags(["#" + w for w in merged]).split()]


@app.route("/api/tasks/<int:tid>/tags/pull", methods=["POST"])
def api_tags_pull(tid):
    """拉取标签：把这篇的标签按 HOUSE-STYLE 规则补齐（固定四件套置前 + 酒厂/桶型/产区词，去重后 ≤9）。

    只重写段尾标签串，正文一个字不改；**已有标签全部保留**（只增不删）。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    m = None
    if t["copy_material_id"]:
        m = db.execute("SELECT * FROM materials WHERE id=? AND task_id=?",
                       (t["copy_material_id"], tid)).fetchone()
    if not m:
        m = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='copy' AND note='定稿' "
                       "ORDER BY id LIMIT 1", (tid,)).fetchone()
    if not m:
        return jsonify({"error": "还没有成品文案：先去「文案创作」保存正式版本"}), 400

    text, kept = xhs_split_tags(m["body"] or "")
    ordered = build_tags(text, t["name"] or "", kept, t["distillery"] or "")
    body = (text.rstrip() + "\n\n" + " ".join("#" + x for x in ordered)) if ordered else text
    db.execute("UPDATE materials SET body=? WHERE id=?", (body, m["id"]))
    db.commit()
    return jsonify({"material_id": m["id"], "tags": ordered,
                    "added": [x for x in ordered if x not in kept],
                    "kept": kept, "max": HOUSE_TAGS_MAX})


@app.route("/api/tasks/<int:tid>/xhs-status")
def api_publish_status(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    return jsonify(xhs_read_status(t))


@app.route("/api/tasks/<int:tid>/xhs-settings", methods=["POST"])
def api_xhs_settings(tid):
    """发布设置（存在任务上，预填时自动带上）：预定时间 / 合集 / 原创声明 / 内容类型声明。

    只更新请求里显式携带的字段，便于前端改一项存一项。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    sets, vals, out = [], [], {}
    if "schedule" in data:
        when = (data.get("schedule") or "").strip().replace("T", " ")
        if when and not re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2} \d{1,2}:\d{2}", when):
            return jsonify({"error": f"时间格式不对：{when}（应为 YYYY-MM-DD HH:MM）"}), 400
        sets.append("scheduled_at=?"); vals.append(when); out["scheduled_at"] = when
    if "collection" in data:
        coll = (data.get("collection") or "").strip()
        sets.append("xhs_collection=?"); vals.append(coll); out["collection"] = coll
    if "original" in data:
        orig = 1 if data.get("original") else 0
        sets.append("xhs_original=?"); vals.append(orig); out["original"] = bool(orig)
    if "content_type" in data:
        ct = (data.get("content_type") or "").strip()
        sets.append("xhs_content_type=?"); vals.append(ct); out["content_type"] = ct
    if not sets:
        return jsonify({"error": "没有要更新的设置"}), 400
    db.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", (*vals, tid))
    db.commit()
    out["id"] = tid
    return jsonify(out)


@app.route("/api/materials/<int:mid>", methods=["PUT"])
def api_update_material(mid):
    db = get_db()
    m = db.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()
    if not m:
        abort(404)
    t = get_task(db, m["task_id"])
    data = request.get_json(force=True, silent=True) or {}
    title = data.get("title", m["title"])
    body = data.get("body", m["body"])
    note = data.get("note", m["note"])
    sort = m["sort"] if "sort" not in data else int(data.get("sort"))
    db.execute("UPDATE materials SET title=?, body=?, note=?, sort=? WHERE id=?", (title, body, note, sort, mid))
    db.commit()
    r = db.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()
    return jsonify(mat_row_to_dict(r, t["workspace"]))


@app.route("/api/tasks/<int:tid>/materials", methods=["POST"])
def api_add_material(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    kind = data.get("kind", "copy")
    image_path = data.get("image_path", "")
    if kind == "image" and image_path:
        # C3: 图片只允许登记工作区内的文件
        if not inside(t["workspace"], image_path):
            return jsonify({"error": "图片必须位于该内容ID的工作区内",
                            "workspace": t["workspace"], "given": image_path}), 400
    cur = db.execute(
        "INSERT INTO materials(task_id, kind, title, body, image_path, note, sort) VALUES(?,?,?,?,?,?,?)",
        (tid, kind, data.get("title", ""), data.get("body", ""),
         image_path, data.get("note", ""), int(data.get("sort", 0))))
    db.commit()
    r = db.execute("SELECT * FROM materials WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(mat_row_to_dict(r, t["workspace"])), 201


@app.route("/api/image/<int:mid>")
def api_image(mid):
    db = get_db()
    r = db.execute("SELECT * FROM materials WHERE id=? AND kind='image'", (mid,)).fetchone()
    if not r or not r["image_path"] or not os.path.exists(r["image_path"]):
        abort(404)
    mime, _ = mimetypes.guess_type(r["image_path"])
    return send_file(r["image_path"], mimetype=mime or "image/png")


# --------------------------------------------------------------------------
# 物料 API（C5）
# --------------------------------------------------------------------------
@app.route("/api/tasks/<int:tid>/brief", methods=["GET"])
def api_get_brief(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    brief = get_brief(db, tid)
    return jsonify({"brief": brief, "status": task_brief_status(db, t),
                    "prompt_preview": build_cover_prompt(t, brief)})


@app.route("/api/tasks/<int:tid>/brief", methods=["PUT"])
def api_put_brief(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    # 只更新本次请求显式携带的字段：酒主体图由上传接口写入，表单保存不应把它清空
    fields = {}
    for k in ("main_title", "sub_title", "small_text", "flavor_words"):
        if k in data:
            fields[k] = (data.get(k) or "").strip()
    if "bottle_image" in data:
        bottle = (data.get("bottle_image") or "").strip()
        if bottle and not inside(t["workspace"], bottle):
            return jsonify({"error": "酒主体图必须位于该内容ID的工作区内",
                            "workspace": t["workspace"], "given": bottle}), 400
        fields["bottle_image"] = bottle
    brief = get_brief(db, tid)
    warns = []
    if "small_text" in fields:                      # 小字文案：入库前按 SMALL-TEXT-RULES.md 归一化
        raw_small = fields["small_text"]
        fields["small_text"] = normalize_small_text(
            raw_small, t["name"] or "",
            fields.get("sub_title") or brief.get("sub_title") or "", t["distillery"] or "")
        if raw_small and not fields["small_text"]:
            warns.append("小字文案里没有任何酒款参数，已清空。请按「蒸馏 YYYY｜装瓶 YYYY｜NN 年｜"
                         "桶型 #N｜N 瓶｜NN.N%vol」改写（规则见 SMALL-TEXT-RULES.md）")
    brief = save_brief(db, tid, fields)
    brief_to_json_file(t, brief)
    return jsonify({"brief": brief, "status": task_brief_status(db, t), "warnings": warns,
                    "prompt_preview": build_cover_prompt(t, brief)})


@app.route("/api/small-text", methods=["POST"])
def api_small_text():
    """小字文案归一化 / 择优（前端「从文案带入」用）。传 candidates 列表则自动挑最好的一条。"""
    data = request.get_json(force=True, silent=True) or {}
    ctx = (data.get("name") or "", data.get("sub_title") or "", data.get("distillery") or "")
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands:
        cands = [data.get("text") or ""]
    best, picked, results = pick_small_text(cands, *ctx)
    return jsonify({"small_text": best, "picked": picked,
                    "max": SMALL_MAX, "rules": "SMALL-TEXT-RULES.md",
                    "results": results[:8]})


def store_image(db, t, f, slot="asset", idx=0):
    """收一张物料图 → 固定落 <workspace>/assets/ 并登记为图片素材。返回 (info, err)。

    **接受任意图片格式**：不看扩展名，按魔数识别真实格式；
    非 web 安全的相机/系统格式（HEIC/HEIF/TIFF/BMP/AVIF/JP2…）自动转成 JPEG（带透明通道则 PNG），
    保证浏览器显示得出来、生图脚本也能当参考图用。
    单张上传与「新建任务」批量收图共用同一条落盘逻辑（C3 自检也在这里）。"""
    src_ext = os.path.splitext(f.filename or "")[1].lower() or ".img"

    _, assets_dir, _ = ws_dirs(t)
    os.makedirs(assets_dir, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    suffix = "" if not idx else f"-{idx}"
    out = os.path.join(assets_dir, f"{slot}-{stamp}{suffix}{src_ext}")
    n = 2
    while os.path.exists(out):
        out = os.path.join(assets_dir, f"{slot}-{stamp}{suffix}-{n}{src_ext}")
        n += 1
    f.save(out)

    real = sniff_image_ext(out)           # 真实格式以文件内容为准，不看扩展名
    if not real:
        try:
            os.remove(out)
        except OSError:
            pass
        return None, ("不是可识别的图片文件；支持 PNG / JPEG / WEBP / GIF / HEIC / HEIF / "
                      "TIFF / BMP / AVIF / JPEG2000 等常见格式")

    out, converted = to_web_image(out, real)
    if not out:
        return None, converted             # 转码失败时 converted 是原因文案
    out = fix_image_ext(out)               # 无扩展名 / 扩展名不符（如 .img 实为 PNG）按魔数纠正

    # C3 自检：落盘位置必须在工作区内
    if not inside(t["workspace"], out):
        try:
            os.remove(out)
        except OSError:
            pass
        return None, "上传目标越出工作区，已拒绝"

    note = f"{slot} · {os.path.basename(out)}"
    cur = db.execute("INSERT INTO materials(task_id,kind,image_path,note,sort,variant) VALUES(?,?,?,?,?,?)",
                     (t["id"], "image", out, note,
                      db.execute("SELECT COALESCE(MAX(sort),0)+1 m FROM materials WHERE task_id=? AND kind='image'",
                                 (t["id"],)).fetchone()["m"], "asset"))
    db.commit()
    return {"id": cur.lastrowid, "path": out, "note": note, "converted_from": converted,
            "rel_path": os.path.relpath(out, t["workspace"])}, None


@app.route("/api/tasks/<int:tid>/upload", methods=["POST"])
def api_upload(tid):
    """上传物料图（酒主体图 / 图标参考图）→ 固定落 <workspace>/assets/，并登记为图片素材。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "缺少上传文件"}), 400
    slot = (request.form.get("slot") or "asset").strip() or "asset"

    info, err = store_image(db, t, f, slot)
    if err:
        return jsonify({"error": err}), 400
    if slot == "bottle":
        brief = save_brief(db, tid, {"bottle_image": info["path"]})
        brief_to_json_file(t, brief)
    r = db.execute("SELECT * FROM materials WHERE id=?", (info["id"],)).fetchone()
    return jsonify({"material": mat_row_to_dict(r, t["workspace"]),
                    "rel_path": info["rel_path"], "converted_from": info.get("converted_from")}), 201


@app.route("/api/tasks/<int:tid>/bottle-from-product", methods=["POST"])
def api_bottle_from_product(tid):
    """拿商品库的图当酒主体图：先复制进该任务工作区 assets/，再绑到封面物料。

    生图参考图必须落在工作区内（C3），所以不能把商品库的路径直接塞给 brief。
    JSON 字段：key = main（主图，默认）/ whiskybase / reviews；不传 product_id 就用任务已关联的那支；
    scope = main（默认，写进「封面创作」的物料）/ 别的值（只复制不写物料）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    key = (data.get("key") or "main").strip() or "main"
    row = product_row(int(data.get("product_id") or t["product_id"] or 0))
    hit = next((i for i in product_images(row or {}) if i["key"] == key), None)
    if not hit:
        return jsonify({"error": "商品库里没有这张图（任务没关联商品，或该商品没有这张图）"}), 400

    info, err = store_image(db, t, _PathFile(hit["path"]), "bottle")
    if err:
        return jsonify({"error": err}), 400
    if (data.get("scope") or "main").strip() == "main":     # scope=alt 之类只借这一步复制
        brief_to_json_file(t, save_brief(db, tid, {"bottle_image": info["path"]}))
    r = db.execute("SELECT * FROM materials WHERE id=?", (info["id"],)).fetchone()
    return jsonify({"ok": True, "bottle_image": info["path"],
                    "source": {"product_id": row["id"], "key": hit["key"], "file": hit["file"]},
                    "material": mat_row_to_dict(r, t["workspace"])}), 201


@app.route("/api/tasks/<int:tid>/scan", methods=["POST"])
def api_scan(tid):
    """C4: 手动触发工作区扫描（外部流程生成图后无需重启即可展示）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    added = scan_workspace(db, t)
    return jsonify({"added": added, "workspace_images": len(workspace_image_files(t))})


@app.route("/api/tasks/<int:tid>/reveal", methods=["POST"])
def api_reveal(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t or not t["workspace"]:
        abort(404)
    subprocess.Popen(["open", t["workspace"]])
    return jsonify({"ok": True, "workspace": t["workspace"]})


# --------------------------------------------------------------------------
# C9 · 新建任务入口（收品饮文案 + 图片 → 自动建任务 → 内容分析创作）
# --------------------------------------------------------------------------
class SerialGate:
    """重活的单槽闸门：转写 / 风味调研 / 内容分析 / 审稿同一时刻只放一个进来，其余按提交顺序排队。

    为什么串行：这些都吃同一个外部资源——转写打同一个 ASR 端点、调研驱动同一个调研小号的
    浏览器会话、分析各起一个 headless 智能体进程。实测并发 5 条时渲染从 20s 拖到 80s，
    还出现过 ASR 连续 SSL 断连直接失败。串行的代价是排队等待，换来的是成功率。
    """

    def __init__(self):
        self._cv = threading.Condition()
        self._queue = []                 # 等待中的 job_id（FIFO）
        self._busy = False
        self._owner = None

    def acquire(self, job_id, on_wait=None):
        """拿到槽位才返回；排队期间每 2 秒回调一次 on_wait(前面还有几个)。"""
        with self._cv:
            self._queue.append(job_id)
            while self._busy or self._queue[0] != job_id:
                # 正在跑的那条也算「前面」——否则排队中的任务会显示「前面还有 0 条」
                ahead = (self._queue.index(job_id) if job_id in self._queue else 0) + (1 if self._busy else 0)
                if on_wait:
                    try:
                        on_wait(ahead)
                    except Exception:        # noqa: BLE001 - 回调出错不能把闸门卡死
                        pass
                self._cv.wait(timeout=2)
            self._busy = True
            self._owner = job_id
            if self._queue and self._queue[0] == job_id:
                self._queue.pop(0)

    def release(self, job_id=None):
        with self._cv:
            if job_id is not None and self._owner != job_id:
                return                       # 不是持有者，别把别人的槽放了
            self._busy = False
            self._owner = None
            self._cv.notify_all()

    def snapshot(self):
        with self._cv:
            return {"busy": self._busy, "owner": self._owner, "queue": list(self._queue)}


SERIAL = SerialGate()                        # 全局唯一：重活都从这一个槽位过


ANALYZE_JOBS = {}
ANALYZE_TIMEOUT = 600              # 内容分析创作（分段候选 + 封面物料）比审稿长，给足 10 分钟
ANALYZE_MIN_SECTIONS = 2           # 至少解析出 2 个段落才算成功（防半截输出）
RESEARCH_SCRIPT = os.path.expanduser(os.environ.get(
    "WHISKY_RESEARCH_SCRIPT",
    "~/.agents/skills/whisky-tasting-note/scripts/flavor_research.py"))
# 商品库（whisky-share-manager）：酒款参数的真源，只读连
PRODUCT_DB = os.path.expanduser(os.environ.get(
    "WHISKY_PRODUCT_DB",
    "~/Documents/whisky-share-manager/data/whisky-share.sqlite"))
PRODUCT_IMAGE_DIR = os.path.expanduser(os.environ.get(
    "WHISKY_PRODUCT_IMAGE_DIR",
    "~/Documents/whisky-share-manager/data/pending-products"))
PRODUCT_NOTE = "商品库参数"          # 关联后把参数快照存成材料（供审阅与出稿引用）
PRODUCT_FIELDS = ("name", "distillery", "bottler", "vintage", "abv", "cask_type",
                  "whiskybase_id", "product_code", "default_capacity_ml")
RESEARCH_TIMEOUT = 600             # 风味调研：小红书按 2–3s 间隔跑多次搜索

# 分段候选 key 与 UI 的 section=<key>:<n> 约定完全一致（SEC_ORDER 定义在下方，运行时取用）
# ★ 「六段候选创作」的**代码默认值**；界面上（🧩 文案提示词）可改，改完存 prompts 表覆盖它。
#   取值一律走 resolve_prompt("analyze")。注意「单段重写」按 【候选:xxx】 从这里抽模板，六行必须保留。
_ANALYZE_PROMPT = """你在为「威士忌内容创作后台」做一次内容分析 + 分段候选创作。
下面是一款酒的品饮文案（可能是口述整理稿、零散笔记或已成文的笔记）。请先分析，再产出可直接用于小红书图文笔记的分段候选。

硬性要求：
1. 这是纯文本任务：不要联网、不要调用任何工具、不要查资料、不要输出寒暄或解释。
2. 忠于原文：原文里出现的年份 / 酒龄 / 桶型 / 酒精度 / 瓶数 / 价格 / 风味观察 / 酒厂信息必须保留。
   **不要编造原文没有的年份、桶号、瓶数、评分、价格与酒厂史实**；原文没写的，宁可不写。
3. 口语归一到规范风味词（大路词），桶型用英文（Sherry Butt / Hogshead / Barrel / Cask…）。
4. 段落与候选条数按下面的统一风格卡执行（**这是本任务最重要的一条**）：

{house_style}

5. 正文总量（不含候选重复部分）约 300~600 字。
6. 封面物料（给封面模板用的占位符）：
   - 主标题：≤22 字，钩子式，不带书名号
   - 副标题：酒款全名（酒厂 + 年份/酒龄 + 装瓶商），≤28 字
   - 小字文案：**这款酒的可核对参数**，单行，≤52 字，只用「｜」分隔，字段按此顺序有几项写几项：
     蒸馏 YYYY｜装瓶 YYYY｜NN 年｜桶型 #N｜N 瓶｜NN.N%vol（例：蒸馏 2009｜装瓶 2021｜Sherry Butt #13｜618 瓶｜56.5%vol）
     硬约束：不写酒厂名 / 酒款名 / 品牌名（副标题已承担，不要重复）；不写价格 / 评分 / WB 号 / 库存；
     不写风味词与主观评价（那是「风味词」那一层）；不加「酒厂 Distillery：」这类字段标签；不用「-」「•」「1.」开头；
     结尾不加标点、**不写「…」**；酒龄能被「装瓶−蒸馏」算出时省略；桶型用英文规范单数。
     格式细节与超长丢弃顺序见项目根目录 SMALL-TEXT-RULES.md。
   - 风味词：4 个词、顿号分隔、每个 2~4 字
   - **参数数字一律用阿拉伯数字**：酒精度 `51.4%vol`（或 `51.4 度`）、瓶数 `28254 瓶`、年份 `2014 年`、
     酒龄 `12 年`、桶号 `#13`。**不要写成「五十六点二度」「两万八千瓶」**；
     也不要拿约数糊过去（口述里的「两万八」要落成 `28254`，查不到确切值就整项省略，不写「约两万八千瓶」）。
     例外：**非参数的修辞说法保持自然**（`十年过去`、`第一支`、`一支酒`、`两杯` 不必改成阿拉伯数字）。

**输出格式必须严格如下**（不要代码围栏、不要多余说明；每条候选以「序号) 」开头，序号后跟一个空格）：

【酒款信息】
名称: 简短酒款名（例：Linkwood 10yo/2014 Red Cask Co.）
酒厂: 酒厂中文名（英文）/ 装瓶商
WB: Whiskybase ID，没有就留空
【封面物料】
主标题: …
副标题: …
小字文案: …
风味词: …
【分析】
（3~6 行：原文里可用的素材、明显缺口、本次创作取舍）
【候选:title】
（标题段**不写小标签**：序号后直接跟真正的标题本身；三种钩子类型各一条）
1) <选择型标题，≤20 字>
2) <反差型标题>
3) <悬念型标题>
【候选:story】
1) <角度标签，4~12 字，如「装瓶商来路」>
<候选正文，60~80 字一段，身份 + 一个反常事实，陈述句收尾>
2) <另一个角度标签>
<候选正文>
【候选:distillery】
1) 独立·编年
<候选正文，≤120 字，只写酒厂硬事实>
2) 独立·工艺
<候选正文，≤120 字>
3) 合并·来路+硬事实
<候选正文，180~280 字：把 story 的来路与酒厂硬事实合成一段；选中它时 story 段会被跳过>
【候选:params】
1) 一行式
<酒款名>（<产区>）｜<装瓶商>｜蒸馏 YYYY / 装瓶 YYYY｜N 年｜<桶型> #<桶号>｜N 瓶｜NN.N%vol｜WB <ID>
【候选:flavor】
1) 详版
闻香👃 …
口感🥃 …
尾韵🙆 …
2) 简版
闻香👃 …
口感🥃 …
尾韵🙆 …
【候选:summary】
1) <角度标签，如「性价比」「劝退面」「舒适区」「悬念收尾」——只写角度词，不要写「XX 式」>
<候选正文，150~250 字，含 WB 分对照 + 个人判断 + 短板 + 对应模式的收尾（反问 / 分边 / 定性）>
2) <角度标签>
候选正文
【END】

已知信息（可能为空，为空时请从文案里判断）：
- 用户填写的酒款名：{name}
- 后台已有酒厂 / WB：{distillery} / {wb_id}

【用户审核后的语音转写与初步整理】（可能为空。**这是人工审核过的第一手材料，优先级最高**）
{tidy}
> 若里面「我的创作方向」写了角度 / 调性 / 要强调或要避免的东西，**必须遵守**。

【商品库参数】（**这些是商品库里存的权威参数**：参数行、酒厂、装瓶商、桶型、酒精度、年份一律以它为准，不要自己推算）
{product}

【创作者对疑点的答复】（**这是本人拍板的口径**；与上面的转写/整理稿冲突时，一律以这里为准）
{answers}

【外部调研材料】（Whiskybase 事实与评论 + 小红书检索；可能为空。为空就按「没有外部资料」处理）
{research}
> 用法：参数行以调研里的事实为准（尤其装瓶年 / 瓶数，不要自己推算）；summary 段可以用
> Whiskybase 评分做对照；flavor 段以口述为主线，社区高频词只做同向佐证。**正文里不得出现任何来源标注。**

【品饮文案】
{source}"""

_SEC_MARK = re.compile(r"^【候选[:：]\s*([a-z]+)\s*】\s*$", re.M)
_CAND_LINE = re.compile(r"^\s{0,4}(\d{1,2})\s*(?:[)、]\s*|[.)]\s+)(.*)$")
_META_KEYS = {"名称": "name", "酒款名": "name", "酒名": "name",
              "酒厂": "distillery", "装瓶商": "distillery", "酒厂/装瓶商": "distillery",
              "wb": "wb_id", "wb号": "wb_id", "whiskybase": "wb_id", "whiskybaseid": "wb_id"}
_BRIEF_KEYS = {"主标题": "main_title", "副标题": "sub_title",
               "小字文案": "small_text", "小字": "small_text",
               "风味词": "flavor_words", "4个风味词": "flavor_words", "风味词4个": "flavor_words"}


def _kv_block(text, tag, table):
    """取【tag】块里的「键: 值」行，按 table 映射成列名。"""
    out = {}
    m = re.search(r"【%s】\s*(.*?)(?=\n\s*【|$)" % re.escape(tag), text, re.S)
    if not m:
        return out
    for line in m.group(1).splitlines():
        line = line.strip().lstrip("-·•* ").strip()
        if not line or ("：" not in line and ":" not in line):
            continue
        k, v = re.split(r"[:：]", line, 1)
        col = table.get(k.strip().lower().replace(" ", "").replace("　", ""))
        v = v.strip().strip("`").strip()
        if col and v and v not in ("（无）", "(无)", "无", "空", "（留空）"):
            out[col] = v
    return out


def _cands_in_block(block):
    """把一段候选文本按「序号) 」切分：[{label, lines}]。无序号时退化为按空行分段。"""
    block = re.split(r"【END】", block)[0]
    cands, cur = [], None
    for line in block.splitlines():
        cm = _CAND_LINE.match(line)
        if cm:
            cur = {"label": cm.group(2).strip(), "lines": []}
            cands.append(cur)
            continue
        if cur is None:
            if line.strip():
                cur = {"label": "", "lines": [line.strip()]}
                cands.append(cur)
            continue
        cur["lines"].append(line.strip())
    if not cands:                                   # 兜底：按空行分段（模型没写序号时）
        for p in [x.strip() for x in re.split(r"\n\s*\n", block) if x.strip()]:
            lines = [x.strip() for x in p.splitlines() if x.strip()]
            cands.append({"label": lines[0] if lines else "", "lines": lines[1:]})
    return cands


def _clean_sec_label(label):
    """段落候选的小标签：去掉尾部括注与「★」这类标记（模型爱照着 prompt 里的说明抄）。"""
    s = str(label or "").strip()
    s = re.sub(r"[（(][^）)]*[）)]\s*$", "", s)
    s = re.sub(r"[★☆✔✓·\s]+$", "", s)
    return s.strip()


def _parse_analysis(out):
    """解析模型输出 → {meta, brief, notes, sections:{key:[{title,body}]}}。"""
    text = re.sub(r"^\s*```[a-zA-Z]*\s*\n|```\s*$", "", (out or "").strip()).strip()
    res = {"meta": _kv_block(text, "酒款信息", _META_KEYS),
           "brief": _kv_block(text, "封面物料", _BRIEF_KEYS), "notes": "", "sections": {}}

    m = re.search(r"【分析】\s*(.*?)(?=\n\s*【候选|\n\s*【END】|$)", text, re.S)
    if m:
        res["notes"] = m.group(1).strip()

    marks = list(_SEC_MARK.finditer(text))
    for i, mk in enumerate(marks):
        key = mk.group(1).lower()
        if key not in SEC_ORDER:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        items = []
        for c in _cands_in_block(text[mk.end():end]):
            label = (c["label"] or "").strip()
            body = "\n".join(c["lines"]).strip()
            if key == "title":
                line = label or (body.splitlines()[0].strip() if body else "")
                if line:
                    items.append({"title": line, "body": line})   # 标题段：title 与 body 同文（与既有数据一致）
            else:
                if not body and label:
                    body, label = label, ""                       # 只有一行时当正文
                if body:
                    items.append({"title": _clean_sec_label(label)[:40], "body": body})
        if items:
            res["sections"][key] = items[:4]                      # 每段最多 4 条，与 UI 一致
    return res


def _task_source_text(db, tid):
    """取该任务用于分析的原始文案：优先「原始品饮文案」→ 无分段的整篇 copy → 任意 copy。"""
    rows = db.execute("SELECT title,body,note FROM materials WHERE task_id=? AND kind='copy' ORDER BY sort,id",
                      (tid,)).fetchall()

    def collect(pred):
        return [((r["body"] or "").strip()) for r in rows if pred(r) and (r["body"] or "").strip()]

    parts = collect(lambda r: (r["note"] or "").strip() == "原始品饮文案")
    if not parts:
        parts = collect(lambda r: not _sect_key(r["note"]) and (r["note"] or "").strip() != "定稿")
    if not parts:
        parts = collect(lambda r: True)
    return "\n\n".join(parts)


def _write_analysis_report(t, raw, parsed):
    """分析报告留在内容ID工作区内（analysis/），与 reviews/ 一个口径。返回相对路径。"""
    ws = t["workspace"] or ""
    if not ws:
        return None
    try:
        d = os.path.join(ws, "analysis")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, datetime.now().strftime("%Y%m%d-%H%M%S") + "-analysis.md")
        head = [f"# 内容分析创作报告 · {t['content_id']}", "",
                f"- 时间：{datetime.now().isoformat(timespec='seconds')}",
                f"- 酒款：{t['name'] or '（未填）'}",
                "- 段落候选：" + "、".join(f"{k} {len(v)}" for k, v in parsed["sections"].items()), "",
                "---", "", "## 分析", "", parsed["notes"] or "（无）", "",
                "## 模型原始输出", "", "```", (raw or "").strip(), "```", ""]
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(head))
        return os.path.relpath(p, ws)
    except OSError:
        return None


def _persist_analysis(db, tid, parsed, force):
    """落库：分段候选 → materials(section=<key>:<n>)；封面物料 / 任务元信息只补空白。返回统计。"""
    t = get_task(db, tid)
    if force:
        db.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note LIKE 'section=%'", (tid,))
        db.commit()

    added, sec_counts = 0, {}
    for key in SEC_ORDER:
        for i, c in enumerate(parsed["sections"].get(key, []), start=1):
            db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) VALUES(?,?,?,?,?,?,?)",
                       (tid, "copy", c["title"], c["body"], "", f"section={key}:{i}", i))
            added += 1
        if parsed["sections"].get(key):
            sec_counts[key] = len(parsed["sections"][key])
    db.commit()

    # 任务元信息：酒款名 / 酒厂 / WB —— 只补空白（用户手填的优先）
    cols, vals = [], []
    for col in ("name", "distillery", "wb_id"):
        val = (parsed["meta"].get(col) or "").strip()
        if val and not (t[col] or "").strip():
            cols.append(col)
            vals.append(val)
    if cols:
        db.execute(f"UPDATE tasks SET {', '.join(c + '=?' for c in cols)} WHERE id=?", (*vals, tid))
        # 名字是模型补的：占位 slug（空 / content）顺手换成真名字，外部流程按 slug 找任务更顺
        if "name" in cols and (t["slug"] or "").strip() in ("", "content"):
            db.execute("UPDATE tasks SET slug=? WHERE id=?", (slugify(parsed["meta"]["name"]), tid))
        db.commit()

    # 封面物料：只补空白，不覆盖已填（与「带入封面物料」同一约定）
    brief = get_brief(db, tid)
    fields = {k: v for k, v in parsed["brief"].items()
              if (v or "").strip() and not (brief.get(k) or "").strip()}
    if fields:
        save_brief(db, tid, fields)
    brief_to_json_file(get_task(db, tid), get_brief(db, tid))
    return {"candidates": added, "sections": sec_counts, "meta_filled": cols,
            "brief_filled": sorted(fields.keys())}


_GLOSSARY_HINT = """【术语参考（校对时优先往这些词上靠，但只在该处确实像的时候改）】
{glossary}
"""

# 关联了商品库商品时才拼进校对 prompt：以商品库记载的参数纠正口述里的错读
_FACTS_HINT = """【商品库参数（**权威参考**：这是这款酒在商品库里记载的事实）】
{facts}

口述里如果把这些参数（酒厂 / 装瓶商 / 年份 / 度数 / 桶型 / 桶号 / 瓶数）说错了，**以这里为准改**，
并在改动清单里注明「按商品库纠正」；这里没写的参数一律别凭空补。
"""


def _proof_glossary():
    """校对用的术语表：酒厂中文别名 + 桶型/风味词 + 常见同音误识。
    来源优先级：创作者自己的 `酒厂档案/<English> <中文>.md` 文件名 → 术语库 → 内置兜底表。"""
    pairs, lines = [], []
    try:                                     # 1) 酒厂档案文件名本身就是「英文 中文」对照，会自动增长
        d = os.path.expanduser("~/Documents/Obsidian Vault/whisky/酒厂档案")
        for f in sorted(os.listdir(d)):
            stem = os.path.splitext(f)[0]
            if stem.endswith(".md"):
                stem = stem[:-3]
            m = re.match(r"^([A-Za-z0-9'&.\- ]+?)\s+([\u4e00-\u9fff].*)$", stem)   # 英文名 + 中文名
            if m:
                pairs.append(f"- {m.group(1).strip()}：{m.group(2).strip()}")
    except OSError:
        pass
    try:                                     # 2) 术语库里的酒厂别名与桶/风味词
        with open(os.path.expanduser("~/Documents/Obsidian Vault/whisky/Whisky 专用术语库.md"),
                  encoding="utf-8") as fh:
            grab = False
            for line in fh.read().splitlines():
                if line.startswith("## "):
                    grab = any(k in line for k in ("酒厂名称与常见中文别名", "桶", "风味"))
                if grab and line.strip().startswith("- "):
                    lines.append(line.strip())
    except OSError:
        pass
    builtin = [
        "- Bunnahabhain：布纳哈本", "- Caol Ila：卡尔里拉", "- Laphroaig：拉弗格",
        "- Lagavulin：乐加维林", "- Ardbeg：阿贝", "- Bowmore：波摩", "- Springbank：云顶",
        "- Bruichladdich：布赫拉迪", "- Clynelish：克莱力士", "- Edradour：埃德拉多尔",
        "- Macallan：麦卡伦", "- Glenfiddich：格兰菲迪", "- Glenlivet：格兰利威",
        "- Talisker：泰斯卡", "- Highland Park：高原骑士", "- Ben Nevis：本尼维斯",
        "- Inchgower：因奇高尔", "- Linkwood：林克伍德", "- Miltonduff：米尔顿达夫",
        "- Glen Grant：格兰冠", "- Glen Garioch：格兰盖瑞", "- Glen Keith：格兰凯斯",
        "- Craigellachie：克莱嘉赫", "- Mortlach：慕赫",
        "- Oloroso：奥罗罗索雪莉 / 雪莉桶；PX：佩德罗-希梅内斯；Amontillado：阿蒙提亚多",
        "- butt：猪头桶（雪莉桶常见规格）；hogshead：猪头桶；barrel：波本桶；cask：桶",
        "- Fèis Ìle：艾雷岛节（也写作 岛节 / Feis Ile）；peated：泥煤；unpeated：无泥煤",
        "- 常见同音误识：蚊香→闻香、学历/雪梨→雪莉、朋友→黄油、黑巧→黑巧克力、"
        "太别糖→特别甜、桶强→原桶强度、导节→岛节、驻点→蒸馏",
    ]
    seen, out = set(), []
    for line in pairs + builtin + lines:
        key = line.split("：")[0].strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
    return "\n".join(out)[:2400]


# ★ 「语音转写整理」的**代码默认值**；界面上（🧩 文案提示词）可改。取值走 resolve_prompt("tidy")。
#   四个 ===XXX=== 标记是解析用的，必须保留。
_TIDY_PROMPT = """你在帮一位威士忌创作者处理「他本人的口述语音转写」。这次要做两件事：**校对错别字** + **整理成初步评鉴笔记**。

输入是语音识别（ASR）出来的转写稿，**里面一定有不少同音错字**（人名/酒厂名/桶型/风味词最容易错，
例如「布拿本」应为「布纳哈本」、「蚊香」应为「闻香」、「学历」应为「雪莉」）。

请严格按下面三个标记输出，**标记行必须原样保留**，不要加别的说明文字：

===CORRECTED===
<这里是校对后的**完整全文**：只改错别字/同音字/明显听错的专有名词，**并把参数数字统一成阿拉伯数字**
 （`五十六点二度` → `56.2 度`、`两万八千瓶` → `28254 瓶`、`二零一四年` → `2014 年`；非参数的修辞说法保持原样，
 如「十年过去」「第一支」不要动），保持他原本的口语顺序、语气和句子结构，
不要润色成书面语、不要删句、不要总结、不要合并段落。拿不准的地方保持原样，并在改动清单里标注「存疑」。>
===CHANGES===
<逐条列出改了哪些，一行一条，格式：原词 → 改成（原因，如「同音误识」「酒厂名」）；没有改动就写「无」>
===PENDING===
<需要创作者本人拍板的疑点，一行一条，以「- 」开头，写成**具体的问句**（例如「『嘴有点性感的感觉』是哪个词？听起来像涩感/辛感」）。
最多 8 条；没有就写「无」。不要写「见上」「同上」这种指代。>
===TIDY===
## 一、初步评鉴笔记
- **参数**：酒款 / 年份 / 度数 / 桶型 / 桶号 / 瓶数 —— 原文里有的才写，没有的写「原文未提」
- **闻香**：用规范的大路风味词重述（保留他的真实观察，别替换成你的判断）
- **口感**：
- **尾韵**：
- **亮点 / 短板**：
- **待确认**：识别可疑处、自相矛盾处、需要他拍板的点（逐条列出，像「『布纳哈本』处识别为乱码」）

## 二、我的创作方向
把口述里出现的**创作意图 / 角度 / 想强调的点 / 想避免的东西 / 目标读者 / 篇幅或调性要求**原样提取成条目（例如「这次想讲桶」「想对比上一支」「别提价格」）。
原文里没提就写「未提」。

规则：不要写任何出处/来源标注；不要写成小红书正文，这只是给创作者本人看的整理稿。

{glossary}

{facts}
【语音转写（ASR 原稿，可能有错字）】
{source}
"""


def build_tidy_prompt(text, facts_block):
    """拼「语音转写整理」的完整提示词。调用点与提示词中心的预览共用这一个函数，
    所以界面上「试填充」看到的就是真正发给模型的那一份。"""
    return (resolve_prompt("tidy")
            .replace("{source}", text)
            .replace("{facts}", facts_block)
            .replace("{glossary}", _GLOSSARY_HINT.replace("{glossary}", _proof_glossary())))


def _run_tidy(job_id, tid, source):
    """把语音转写整理成「初步评鉴笔记 + 创作方向」，存成材料供人审核。"""
    conn = None
    acquired = False
    started = time.time()
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            TIDY_JOBS[job_id] = {"status": "error", "message": "任务不存在", "task_id": tid}
            return
        text = (source or "").strip() or _task_source_text(conn, tid)
        if not text:
            TIDY_JOBS[job_id] = {"status": "error", "task_id": tid, "message": "没有可整理的转写文字"}
            return

        def _waiting(ahead):
            TIDY_JOBS[job_id] = {"status": "queued", "task_id": tid, "started": started,
                                 "queue_ahead": ahead, "stage": f"排队中（前面还有 {ahead} 条）"}

        SERIAL.acquire(job_id, _waiting)
        acquired = True
        TIDY_JOBS[job_id] = {"status": "running", "task_id": tid, "started": started,
                             "stage": "正在整理初步评鉴笔记…"}
        # 关联了商品库就把商品参数喂给校对：口述里的酒厂/年份/度数/桶型读错时以商品库为准
        facts = task_product_facts(conn, tid, t)
        facts_block = _FACTS_HINT.replace("{facts}", facts) if facts else ""
        prompt = build_tidy_prompt(text, facts_block)
        cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
        cmd += ["--profile", "headless", prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=ANALYZE_TIMEOUT, cwd=BASE)
        out = (proc.stdout or "").strip()
        if not out:
            TIDY_JOBS[job_id] = {"status": "error", "task_id": tid,
                                 "message": "整理没产出内容", "stderr": (proc.stderr or "")[-400:]}
            return
        sections = _split_proof_sections(out)
        corrected, changes, tidy_md = sections["corrected"], sections["changes"], sections["tidy"]
        rel = _write_tidy_report(t, out)

        def _upsert(note, title, body, sort):
            row = conn.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note=?",
                               (tid, note)).fetchone()
            if row:
                conn.execute("UPDATE materials SET body=? WHERE id=?", (body, row["id"]))
            else:
                conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                             "VALUES(?,?,?,?,?,?,?)", (tid, "copy", title, body, "", note, sort))

        applied = False
        if corrected and len(corrected) >= len(text) * 0.5:      # 校对版太短就当解析失败，绝不覆盖原文
            applied = _replace_source_text(conn, tid, corrected, keep_raw=True)
        if changes:
            _upsert(PROOF_NOTE, "校对改动清单", changes, 1)
        if sections["pending"]:
            _upsert(PENDING_NOTE, "待确认项", sections["pending"], 2)
        if tidy_md:
            _upsert(TIDY_NOTE, "初步评鉴笔记整理", tidy_md, 2)
        conn.commit()
        TIDY_JOBS[job_id] = {"status": "done", "task_id": tid, "chars": len(out),
                             "corrected_applied": applied, "corrections": len(
                                 [l for l in (changes or "").splitlines() if l.strip() and l.strip() != "无"]),
                             "elapsed": int(time.time() - started), "rel_path": rel}
    except subprocess.TimeoutExpired:
        TIDY_JOBS[job_id] = {"status": "error", "task_id": tid, "message": f"整理超时（{ANALYZE_TIMEOUT}s）"}
    except Exception as e:                        # noqa: BLE001
        TIDY_JOBS[job_id] = {"status": "error", "task_id": tid, "message": f"{type(e).__name__}: {e}"}
    finally:
        if acquired:
            SERIAL.release(job_id)
        if conn:
            conn.close()


_PROOF_MARKS = ("===CORRECTED===", "===CHANGES===", "===TIDY===")


def _split_proof_sections(out):
    """从模型输出里切出四段。标记缺失时降级：整块当整理稿，校对段为空（不覆盖原文）。"""
    txt = out or ""
    parts = {"corrected": "", "changes": "", "tidy": "", "pending": ""}
    if all(m in txt for m in _PROOF_MARKS):
        try:
            corrected, rest = txt.split("===CORRECTED===", 1)[1].split("===CHANGES===", 1)
            changes, rest = rest.split("===PENDING===", 1) if "===PENDING===" in rest \
                else (rest.split("===TIDY===", 1)[0], "===TIDY===" + rest.split("===TIDY===", 1)[1])
            if "===PENDING===" in txt:
                pending, tidy = rest.split("===TIDY===", 1)
                parts["pending"] = _clean_pending(pending)
            else:
                tidy = rest
            parts["corrected"] = corrected.strip()
            parts["changes"] = changes.strip()
            parts["tidy"] = tidy.strip()
            return parts
        except (ValueError, IndexError):
            pass
    parts["tidy"] = txt.strip()
    return parts


def _clean_pending(block):
    """把待确认段规整成「一行一条」的清单（去掉标记、序号、加粗）。"""
    lines = []
    for raw in (block or "").splitlines():
        t = raw.strip().lstrip("-•*").strip().replace("**", "")
        if not t or t in ("无", "没有", "None"):
            continue
        lines.append(t)
    return "\n".join(f"- {l}" for l in lines[:8])


def _replace_source_text(conn, tid, new_text, keep_raw=True):
    """把「原始品饮文案」换成新文本；首次替换前把旧的存成「语音转写 · 原始识别」留档。"""
    row = conn.execute("SELECT id, body FROM materials WHERE task_id=? AND kind='copy' "
                       "AND note='原始品饮文案' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    if not row:
        return False
    old = (row["body"] or "").strip()
    if not old or old == new_text.strip():
        return False
    if keep_raw:
        has_raw = conn.execute("SELECT 1 FROM materials WHERE task_id=? AND note=?",
                               (tid, RAW_NOTE)).fetchone()
        if not has_raw:
            conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (tid, "copy", "原始识别留档", old, "", RAW_NOTE, 0))
    conn.execute("UPDATE materials SET body=? WHERE id=?", (new_text, row["id"]))
    conn.commit()
    return True


def _write_tidy_report(t, text):
    try:
        d = os.path.join(t["workspace"], "transcript")
        os.makedirs(d, exist_ok=True)
        rel = os.path.join("transcript", f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-tidy.md")
        with open(os.path.join(t["workspace"], rel), "w", encoding="utf-8") as fh:
            fh.write(f"# 初步评鉴笔记整理 · {t['content_id']}\n\n{text}\n")
        return rel
    except OSError:
        return ""


def active_tidy_job(tid):
    """这个任务当前在跑/排队的整理 job（切 tab、刷新页面后用来接回进度）。"""
    for jid, job in TIDY_JOBS.items():
        if job.get("task_id") == tid and job.get("status") in ("queued", "running"):
            return {"job_id": jid, "status": job.get("status"), "stage": job.get("stage") or ""}
    return None


def _section_rules(key):
    """抠出该板块的规则与候选模板：规则来自风格卡，模板来自六段候选提示词。
    两处都走 resolve_prompt —— 界面上改过就按改后的抽；仍是原有单一真相来源，
    避免这里再抄一份导致口径漂移。"""
    m = re.search(rf"^- {re.escape(key)} [^\n]*(?:\n(?![\-【])[^\n]*)*",
                  resolve_prompt("house_style"), re.M)
    rules = m.group(0).strip() if m else ""
    t = re.search(rf"【候选:{re.escape(key)}】\n(.*?)(?=\n【|\Z)", resolve_prompt("analyze"), re.S)
    return rules, (t.group(1).strip() if t else "")


_SECTION_SHAPE = {
    "title": "一个候选 = **一个标题**（一行，≤20 字，不带序号、不带书名号、不带句号）。",
    "params": "一个候选 = **一行式参数行**（全角「｜」分隔）。",
    "flavor": "一个候选 = **闻香👃 / 口感🥃 / 尾韵🙆 三行**（段标紧贴词尾）。",
    "story": "一个候选 = 一段完整正文（60~80 字，硬上限 80 字；身份 + 一个反常事实，陈述句收尾）。",
    "distillery": "一个候选 = 一段完整正文；若写「合并版」，LABEL 必须以「合并」起头。",
    "summary": "一个候选 = 一段完整正文（150~250 字，含 WB 分对照 / 个人判断 / 明说短板 / 收尾）；三条分别用反问收尾、分边收尾、定性收尾。",
}

# ★ 「单段重写」的**代码默认值**；界面上（🧩 文案提示词）可改。取值走 resolve_prompt("section_regen")。
#   <<<CAND>>> / <<<END>>> 是解析用的，必须保留。
_SECTION_REGEN_PROMPT = """你在给一位威士忌创作者**只重写一个板块**的内容（其余板块不动）。
{house_style}

【酒款】
名称：{name}
酒厂：{distillery}
{product}

【创作者的转写与整理（素材；事实以此为准，不要编造）】
{source}

【本板块的规则（必须遵守）】
{rules}

【候选参考模板（格式照它来）】
{template}

【本次偏向（创作者本人的要求，优先级最高，必须体现在每一条里）】
{hint}

【每组只放一条候选】
{shape}
模板里的 1) 2) 3) 只是**几种角度的示意**，请把其中一条写进一个 BODY，**不要在一个候选里列多条**。

【输出格式（严格遵守；除下列内容外不要输出任何解释、前言或代码块）】
每条候选一组，共 {count} 组：
<<<CAND>>>
LABEL: <小标签，4~12 字；没有就写 ->
BODY:
<该板块正文，可多行>
<<<END>>>
"""


def build_section_regen_prompt(t, key, hint, count, context, prod):
    """拼「单段重写」的完整提示词。调用点与提示词中心的预览共用这一个函数，
    所以界面上「试填充」看到的就是真正发给模型的那一份。"""
    rules, template = _section_rules(key)
    return (resolve_prompt("section_regen")
            .replace("{house_style}", resolve_prompt("house_style"))
            .replace("{name}", t["name"] or "")
            .replace("{distillery}", t["distillery"] or "")
            .replace("{product}", ("【商品库参数（权威）】\n" + prod) if prod else "")
            .replace("{source}", context or "（没有可用的转写素材，按酒款常识与调研材料写）")
            .replace("{rules}", rules)
            .replace("{template}", template or "（按本板块规则的格式）")
            .replace("{hint}", (hint or "").strip() or "（本次没有额外偏向，按规则与素材正常写）")
            .replace("{shape}", _SECTION_SHAPE.get(key, "一个候选 = 一段完整正文。"))
            .replace("{count}", str(count)))


def _regen_context(conn, tid, t):
    """给板块重生成用的素材：审核过的转写 + 整理 + 答复 + 商品库参数 + 调研摘要。"""
    parts = []
    src_row = conn.execute("SELECT body FROM materials WHERE task_id=? AND kind='copy' "
                           "AND note='原始品饮文案' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    if src_row and (src_row["body"] or "").strip():
        parts.append("【审核后的品饮原文】\n" + src_row["body"].strip()[:2500])
    tidy = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=?", (tid, TIDY_NOTE)).fetchone()
    if tidy and (tidy["body"] or "").strip():
        parts.append("【初步整理（含创作方向）】\n" + tidy["body"].strip()[:2000])
    ans = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=?", (tid, ANSWERS_NOTE)).fetchone()
    if ans and (ans["body"] or "").strip():
        parts.append("【创作者对疑点的答复（以此为准）】\n" + ans["body"].strip()[:1200])
    res = conn.execute("SELECT body FROM materials WHERE task_id=? AND note LIKE '支撑资料%' "
                       "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    if res and (res["body"] or "").strip():
        parts.append("【外部调研材料】\n" + res["body"].strip()[:1600])
    return "\n\n".join(parts)


def start_section_regen(tid, key, hint="", count=None):
    job_id = uuid.uuid4().hex[:12]
    REGEN_JOBS[job_id] = {"status": "running", "task_id": tid, "section": key, "hint": hint,
                          "started": time.time()}
    threading.Thread(target=_run_section_regen,
                     args=(job_id, tid, key, hint, count or REGEN_COUNTS.get(key, 3)),
                     daemon=True).start()
    return job_id


def _run_section_regen(job_id, tid, key, hint, count):
    conn = None
    acquired = False
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            REGEN_JOBS[job_id] = {"status": "error", "message": "任务不存在"}
            return
        rules, template = _section_rules(key)
        if not rules:
            REGEN_JOBS[job_id] = {"status": "error", "message": f"不认识的板块：{key}"}
            return
        context = _regen_context(conn, tid, t)
        prod = product_facts(product_row(t["product_id"])) if (t["product_id"] or 0) else ""
        prompt = build_section_regen_prompt(t, key, hint, count, context, prod)

        def _waiting(ahead):
            REGEN_JOBS[job_id] = {"status": "queued", "task_id": tid, "section": key, "hint": hint,
                                  "started": REGEN_JOBS[job_id].get("started", time.time()),
                                  "queue_ahead": ahead, "stage": f"排队中（前面还有 {ahead} 条）"}

        SERIAL.acquire(job_id, _waiting)
        acquired = True
        REGEN_JOBS[job_id] = {"status": "running", "task_id": tid, "section": key, "hint": hint,
                              "started": REGEN_JOBS[job_id].get("started", time.time()),
                              "stage": f"正在重写「{REGEN_LABEL.get(key, key)}」…{(' 偏向：' + hint) if hint else ''}"}
        cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
        cmd += ["--profile", "headless", prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=ANALYZE_TIMEOUT, cwd=BASE)
        out = (proc.stdout or "").strip()
        if not out:
            time.sleep(3)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=ANALYZE_TIMEOUT, cwd=BASE)
            out = (proc.stdout or "").strip()
        cands = _parse_regen_candidates(out, key)
        if not cands:
            REGEN_JOBS[job_id] = {"status": "error", "task_id": tid, "section": key,
                                  "message": "没能从模型输出里解析出候选（旧候选未改动）",
                                  "raw": out[:400], "stderr": (proc.stderr or "")[:400]}
            return
        rel = _write_regen_report(t, key, hint, out, cands)
        old = conn.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND note LIKE ?",
                           (tid, f"section={key}:%")).fetchone()["n"]
        conn.execute("DELETE FROM materials WHERE task_id=? AND note LIKE ?", (tid, f"section={key}:%"))
        base_sort = conn.execute("SELECT COALESCE(MAX(sort),0) s FROM materials WHERE task_id=?", (tid,)).fetchone()["s"]
        for i, c in enumerate(cands, start=1):
            conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (tid, "copy", c["label"] or "", c["body"], "", f"section={key}:{i}", base_sort + i))
        conn.commit()
        REGEN_JOBS[job_id] = {"status": "done", "task_id": tid, "section": key, "hint": hint,
                              "count": len(cands), "replaced": old, "rel_path": rel,
                              "labels": [c["label"] for c in cands]}
    except Exception as e:                                  # noqa: BLE001
        REGEN_JOBS[job_id] = {"status": "error", "task_id": tid, "section": key, "message": str(e)}
    finally:
        if conn:
            conn.close()
        if acquired:
            SERIAL.release(job_id)


def _parse_regen_candidates(out, key):
    """解析 <<<CAND>>> … <<<END>>> 分组。整段没有标记时，退化成「整块当 1 条」。"""
    text = out or ""
    blocks = re.findall(r"<<<CAND>>>\s*(.*?)\s*<<<END>>>", text, re.S)
    if not blocks and text.strip():
        blocks = [text.strip()]
    cands = []
    for b in blocks:
        label = ""
        m = re.search(r"^\s*LABEL:\s*(.*)$", b, re.M)
        if m:
            label = m.group(1).strip().strip("<>")
            if label in ("-", "—", "无", "None"):
                label = ""
        m2 = re.search(r"BODY:\s*(.*)$", b, re.S)
        body = (m2.group(1) if m2 else re.sub(r"^\s*LABEL:.*$", "", b, flags=re.M)).strip()
        body = re.sub(r"^```[a-zA-Z]*\n|```\s*$", "", body).strip()
        if not body:
            continue
        if key == "title":
            # 只认「1) / 2） / 3、」这种明确序号，免得把「51.4 度」的 51. 也切掉
            lines = [re.sub(r"^\s*\(?\d{1,2}\s*[)）、]\s*", "", ln).strip() for ln in body.splitlines()]
            lines = [ln for ln in lines if ln]
            if len(lines) > 1:                      # 模型把多条标题写进了一个候选 → 拆开
                for ln in lines:
                    cands.append({"label": "", "body": ln})
                continue
            body = lines[0] if lines else body
        cands.append({"label": label[:24], "body": body})
    return cands


def _write_regen_report(t, key, hint, raw, cands):
    """旧候选会被替换，但完整内容（含模型原始输出）留一份在 workspace/analysis 下，可随时找回。"""
    try:
        rel_dir = os.path.join("analysis")
        d = os.path.join(t["workspace"], rel_dir)
        os.makedirs(d, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        rel = os.path.join(rel_dir, f"{ts}-regen-{key}.md")
        parts = [f"# 板块重生成 · {REGEN_LABEL.get(key, key)} · {t['content_id']}",
                 f"\n- 时间：{ts}", f"- 本次偏向：{hint or '（无）'}", f"- 结果：{len(cands)} 条\n"]
        for i, c in enumerate(cands, start=1):
            parts.append(f"\n## 候选 {i}{(' · ' + c['label']) if c['label'] else ''}\n\n{c['body']}\n")
        parts.append(f"\n---\n\n<details><summary>模型原始输出</summary>\n\n```\n{raw[:4000]}\n```\n</details>\n")
        with open(os.path.join(t["workspace"], rel), "w", encoding="utf-8") as fh:
            fh.write("\n".join(parts))
        return rel
    except OSError:
        return ""


def start_tidy(tid, source=""):
    job_id = uuid.uuid4().hex
    TIDY_JOBS[job_id] = {"status": "queued", "task_id": tid, "started": time.time()}
    threading.Thread(target=_run_tidy, args=(job_id, tid, source), daemon=True).start()
    return job_id


def _run_flavor_research(t):
    """跑风味调研（Whiskybase 本地抓取产物 + 小红书调研小号），返回 (digest, note)。

    Whiskybase 站点在本机过不了 Cloudflare，脚本只读本地抓取产物；小红书一律走
    `opencli --profile research`，脚本内有身份哨兵，拿到的不是小号会直接拒绝。
    """
    if not os.path.exists(RESEARCH_SCRIPT):
        return "", f"找不到调研脚本：{RESEARCH_SCRIPT}"
    cmd = [sys.executable, "-u", RESEARCH_SCRIPT,
           "--name", (t["name"] or "").strip() or (t["title"] or ""),
           "--distillery", (t["distillery"] or "").strip(),
           "--wb-id", (t["wb_id"] or "").strip(),
           "--out", t["workspace"]]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=RESEARCH_TIMEOUT, cwd=BASE)
    except subprocess.TimeoutExpired:
        return "", f"调研超时（{RESEARCH_TIMEOUT}s）"
    digest = (proc.stdout or "").strip()
    if proc.returncode != 0 or not digest:
        tail = ((proc.stderr or "").strip().splitlines() or ["（无输出）"])[-3:]
        return "", "调研失败：" + " ／ ".join(tail)
    return digest, ""


def _store_research_material(db, tid, digest):
    """调研稿落库：已有同名支撑资料就覆盖，免得重跑堆一堆。"""
    row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note=?",
                     (tid, "支撑资料 · 风味调研")).fetchone()
    if row:
        db.execute("UPDATE materials SET body=?, title=? WHERE id=?",
                   (digest, "风味调研（Whiskybase + 小红书）", row["id"]))
    else:
        db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (tid, "copy", "风味调研（Whiskybase + 小红书）", digest, "",
                    "支撑资料 · 风味调研", 90))
    db.commit()


def build_analyze_prompt(t, tidy_text, prod_text, answers_text, digest, text):
    """拼「六段候选创作」的完整提示词。调用点与提示词中心的预览共用这一个函数，
    所以界面上「试填充」看到的就是真正发给模型的那一份。"""
    return (resolve_prompt("analyze")
            .replace("{house_style}", resolve_prompt("house_style"))
            .replace("{name}", (t["name"] or "").strip() or "（未填）")
            .replace("{distillery}", (t["distillery"] or "").strip() or "（无）")
            .replace("{wb_id}", (t["wb_id"] or "").strip() or "（无）")
            .replace("{tidy}", tidy_text or "（本次没有人工审核过的整理稿）")
            .replace("{product}", prod_text or "（本次没有关联商品库商品）")
            .replace("{answers}", answers_text or "（本次没有待确认答复）")
            .replace("{research}", digest or "（本次没有外部调研材料）")
            .replace("{source}", text))


def _run_analyze(job_id, tid, source, force=False, research=False):
    conn = None
    acquired = False
    started = time.time()
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            ANALYZE_JOBS[job_id] = {"status": "error", "message": "任务不存在"}
            return
        existing = conn.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='copy' "
                                "AND note LIKE 'section=%'", (tid,)).fetchone()["n"]
        if existing and not force:
            ANALYZE_JOBS[job_id] = {"status": "error", "existing": existing,
                                    "message": f"该任务已有 {existing} 条分段候选，未覆盖（重做请勾选「强制重做」）"}
            return
        text = (source or "").strip() or _task_source_text(conn, tid)
        if not text:
            ANALYZE_JOBS[job_id] = {"status": "error", "message": "没有可分析的品饮文案"}
            return

        def _waiting(ahead):
            ANALYZE_JOBS[job_id] = {"status": "queued", "task_id": tid, "content_id": t["content_id"],
                                    "started": started, "force": bool(force), "chars": len(text),
                                    "queue_ahead": ahead, "stage": f"排队中（前面还有 {ahead} 条）"}

        SERIAL.acquire(job_id, _waiting)          # 串行：调研 + 分析同时只跑一个
        acquired = True
        ANALYZE_JOBS[job_id] = {"status": "running", "task_id": tid, "content_id": t["content_id"],
                                "started": started, "force": bool(force), "chars": len(text),
                                "stage": "正在做风味调研（Whiskybase + 小红书）…" if research else ""}
        tidy_row = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=?",
                                (tid, TIDY_NOTE)).fetchone()
        tidy_text = ((tidy_row["body"] if tidy_row else "") or "").strip()
        ans_row = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=?",
                               (tid, ANSWERS_NOTE)).fetchone()
        answers_text = ((ans_row["body"] if ans_row else "") or "").strip()
        prod_text = product_facts(product_row(t["product_id"])) if (t["product_id"] or 0) else ""
        digest, research_note = "", ""
        if research:
            digest, research_note = _run_flavor_research(t)
            if digest:
                try:
                    _store_research_material(conn, tid, digest)
                except sqlite3.Error as e:
                    research_note = f"调研稿入库失败：{e}"
            ANALYZE_JOBS[job_id]["stage"] = "正在写六段候选…"
            ANALYZE_JOBS[job_id]["research"] = bool(digest)
        prompt = build_analyze_prompt(t, tidy_text, prod_text, answers_text, digest, text)
        cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
        cmd += ["--profile", "headless", prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=ANALYZE_TIMEOUT, cwd=BASE)

        raw = proc.stdout or ""
        parsed = _parse_analysis(raw)
        if len(parsed["sections"]) < ANALYZE_MIN_SECTIONS:
            ANALYZE_JOBS[job_id] = {
                "status": "error", "message": f"只解析出 {len(parsed['sections'])} 个段落，未达下限",
                "raw": raw.strip()[:1500], "stderr": (proc.stderr or "")[-600:]}
            return

        stat = _persist_analysis(conn, tid, parsed, force)
        rel = _write_analysis_report(get_task(conn, tid), raw, parsed)
        ANALYZE_JOBS[job_id] = {
            "status": "done", "task_id": tid, "content_id": t["content_id"],
            "elapsed": int(time.time() - started), "rel_path": rel,
            "notes": parsed["notes"], "raw": raw.strip()[:4000],
            "meta": parsed["meta"], "brief": parsed["brief"], "raw_chars": len(raw),
            "research": bool(digest), "research_note": research_note, "stage": "", **stat}
    except subprocess.TimeoutExpired:
        ANALYZE_JOBS[job_id] = {"status": "error", "message": f"内容分析超时（{ANALYZE_TIMEOUT}s）"}
    except Exception as e:
        ANALYZE_JOBS[job_id] = {"status": "error", "message": str(e)}
    finally:
        if acquired:
            SERIAL.release(job_id)                # 放开重活槽位（成功失败都要放）
        if conn:
            conn.close()


def _prune_analyze_jobs(keep=50):
    if len(ANALYZE_JOBS) <= keep:
        return
    finished = [(k, v.get("started", 0)) for k, v in ANALYZE_JOBS.items()
                if v.get("status") in ("done", "error")]
    finished.sort(key=lambda kv: kv[1])
    for k, _ in finished[:len(ANALYZE_JOBS) - keep]:
        ANALYZE_JOBS.pop(k, None)


def start_analyze(tid, source="", force=False, research=False):
    job_id = uuid.uuid4().hex
    _prune_analyze_jobs()
    ANALYZE_JOBS[job_id] = {"status": "queued", "task_id": tid, "force": bool(force),
                            "research": bool(research)}
    threading.Thread(target=_run_analyze, args=(job_id, tid, source, force, research),
                     daemon=True).start()
    return job_id


# ==========================================================================
# C11 · 便签链接入口：贴一条分享链接 → 自动取录音转写 → 建任务
#   复用 whisky-note-voice-intake skill（无头浏览器取音频 → 百炼 ASR 两遍交叉 →
#   匹配本地酒款库）。转写完成后由本模块建任务、收图、存原文，再决定要不要跑分析。
# ==========================================================================
TIDY_JOBS = {}
NOTE_JOBS = {}
INTAKE_TIMEOUT = 1500                    # 一条 2~3 分钟的录音要渲染 + 多遍 ASR，留足 25 分钟
INTAKE_SCRIPT = os.path.expanduser(os.environ.get(
    "WHISKY_INTAKE_SCRIPT",
    "~/.agents/skills/whisky-note-voice-intake/scripts/run_intake.py"))
INTAKE_NAME_MIN_SCORE = 10.0             # 匹配分到这线才敢把候选酒款写进任务名/酒厂/WB号

_INTAKE_STAGE_RULES = [
    ("[1/3] 渲染分享页", "正在打开便签分享页…"),
    ("[3/3] 下载资源", "正在取录音与酒标图…"),
    ("[1/4] 音频", "正在准备音频…"),
    ("[2/4]", "正在转写（两遍识别，最慢的一步）…"),
    ("[3/4]", "正在复核存疑句…"),
    ("[4/4]", "正在整理转写稿…"),
]


class _PathFile:
    """把磁盘上的文件伪装成 FileStorage，好复用 store_image() 那套落盘/自检逻辑。"""

    def __init__(self, path):
        self.filename = os.path.basename(path)
        self._path = path

    def save(self, dest):
        shutil.copyfile(self._path, dest)


def _intake_stage(line):
    for key, text in _INTAKE_STAGE_RULES:
        if key in line:
            return text
    return None


def _intake_workdir(stage_dir):
    """转写脚本会在 <workdir>/<YYYYMMDD>-<token>/ 下产出，取最新的那个目录。"""
    if not os.path.isdir(stage_dir):
        return None
    subs = [os.path.join(stage_dir, d) for d in os.listdir(stage_dir)]
    subs = [d for d in subs if os.path.isdir(d)]
    subs.sort(key=lambda d: os.path.getmtime(d), reverse=True)
    return subs[0] if subs else None


REGEN_JOBS = {}                      # 板块级「重新生成」任务
REGEN_COUNTS = {"title": 3, "story": 3, "distillery": 3, "params": 1, "flavor": 2, "summary": 3}
REGEN_LABEL = {"title": "标题（钩子）", "story": "相关故事", "distillery": "酒厂故事",
               "params": "参数信息", "flavor": "风味描述", "summary": "总结"}

TIDY_NOTE = "语音转写 · 初步整理"        # 初步评鉴笔记整理（含「我的创作方向」）
PROOF_NOTE = "语音转写 · 校对改动"        # 校对改了哪些字（供人逐条核对）
PENDING_NOTE = "语音转写 · 待确认"          # 需要创作者拍板的疑点（逐条）
ANSWERS_NOTE = "语音转写 · 待确认答复"      # 创作者对这些疑点的答复（出稿以此为准）
RAW_NOTE = "语音转写 · 原始识别"          # 人工改过之后的原始 ASR 留档
INTAKE_PLACEHOLDER = "（转写中）"
INTAKE_INTERRUPTED = "（转写中断）"
INTAKE_FAILED = "（转写失败）"
INTAKE_DRAFT = "（待转写）"          # 批量导入时先建壳、不转写，等逐条绑定酒款后再开始


def _is_placeholder_name(n):
    """占位名（待转写/转写中/中断/失败）不是用户取的名字，不能被当成"用户已填"而挡住真实酒名。"""
    n = (n or "").strip()
    return (not n) or any(n.startswith(x) for x in
                          (INTAKE_DRAFT, INTAKE_PLACEHOLDER, INTAKE_INTERRUPTED, INTAKE_FAILED))


def _remember_intake_source(conn, tid, url):
    """把便签链接记成一条材料：重启/崩溃后能看出这条任务是转谁来的，还能一键续跑。"""
    row = conn.execute("SELECT id FROM materials WHERE task_id=? AND note='转写来源'", (tid,)).fetchone()
    if row:
        conn.execute("UPDATE materials SET body=? WHERE id=?", (url, row["id"]))
    else:
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (tid, "copy", "转写来源", url, "", "转写来源", 0))
    conn.commit()


NOTE_SOURCE = "转写来源"


def _note_source_url(conn, tid):
    """这条任务是转哪条便签来的（没有就返回空串）。"""
    row = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=?",
                       (tid, NOTE_SOURCE)).fetchone()
    return ((row["body"] if row else "") or "").strip()


def _find_task_by_note_url(conn, url):
    """同一条便签链接已经建过任务了吗？返回那一行（没有就 None）。
    用处：重复贴同一条链接时不再刷出第二条一模一样的任务。"""
    url = (url or "").strip()
    if not url:
        return None
    return conn.execute(
        "SELECT t.id, t.content_id, t.name FROM tasks t JOIN materials m ON m.task_id=t.id "
        "WHERE m.note=? AND TRIM(m.body)=? ORDER BY t.id DESC LIMIT 1",
        (NOTE_SOURCE, url)).fetchone()


def _intake_state(name, has_transcript=True, note_url=""):
    """任务处在转写的哪个阶段：pending（待转写）/ running / interrupted / failed / done。

    pending 不能只看名字：绑了酒款后任务名会变成酒款名，所以最终用「有没有转写原文」判断
    （便签来源的任务，没原文 = 还没转写）。"""
    name = (name or "").strip()
    if name.startswith(INTAKE_PLACEHOLDER):
        return "running"
    if name.startswith(INTAKE_INTERRUPTED):
        return "interrupted"
    if name.startswith(INTAKE_FAILED):
        return "failed"
    if note_url and not has_transcript:
        return "pending"
    return "done"


def sweep_interrupted_intakes():
    """启动时清扫：上一进程被打断（重启/崩溃）留下的「转写中」占位任务改名标明，
    让用户一眼看出「这条没跑完、可以续跑」，而不是对着一个永远卡住的任务发呆。"""
    db = new_conn()
    try:
        rows = db.execute("SELECT * FROM tasks WHERE name=?", (INTAKE_PLACEHOLDER,)).fetchall()
        for t in rows:
            db.execute("UPDATE tasks SET name=?, title=? WHERE id=?",
                       (f"{INTAKE_INTERRUPTED}{t['content_id']}",
                        f"{INTAKE_INTERRUPTED}{t['content_id']}", t["id"]))
            src = db.execute("SELECT body FROM materials WHERE task_id=? AND note='转写来源'",
                             (t["id"],)).fetchone()
            db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (t["id"], "copy", "转写中断",
                        "这次转写被服务重启打断了（不是你的操作问题）。"
                        + (f"\n\n便签链接：{src['body']}" if src else "")
                        + "\n\n处理办法：在详情页点「↻ 续跑这条便签」，或重新贴一次链接。",
                        "", "转写中断", 0))
            db.commit()
            print(f"[sweep] 标记中断任务 {t['content_id']}（id={t['id']}）")
    except sqlite3.Error as e:
        print(f"[sweep] 清扫失败：{e}")
    finally:
        db.close()


def _mark_note_failed(conn, t, url, reason):
    """转写失败时别把任务留成一张空白卡：改名标明失败 + 把原因写成一条材料。"""
    try:
        conn.execute("UPDATE tasks SET name=?, title=? WHERE id=?",
                     (f"（转写失败）{t['content_id']}", f"（转写失败）{t['content_id']}", t["id"]))
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (t["id"], "copy", "转写失败原因",
                      f"便签链接：{url}\n\n{reason}\n\n处理办法：确认链接是便签 App 分享出来的"
                      f"（realme 便签形如 https://notes.realme.com/s/xxxxxxxx ），或直接在本文案框里粘贴原文后"
                      f"点「内容分析创作」。", "", "转写失败", 0))
        conn.commit()
    except sqlite3.Error:
        pass


def _note_body_text(note):
    """便签页自带的正文（文字部分）。分享页只带一小段音频时，完整口述往往就在这里。

    realme 便签的 title 就是正文第一句，页面正文又会整段重来一遍 → 先剥掉重复的标题与页面 chrome
    （「realme Notes」「Recording 00:04」「Tap (More)…」这些都不是用户的话）。"""
    title = (note.get("title") or "").strip()
    raw = (note.get("page_text") or note.get("description") or "").strip()
    if not raw:
        return ""
    keep = []
    for line in raw.split("\n"):
        ln = line.strip()
        if not ln or ln == "realme Notes":
            continue
        if ln == "Recording":                       # 音频区开始，后面的都不是正文
            break
        if re.fullmatch(r"\d{1,2}:\d{2}", ln):        # 时长刻度
            continue
        if ln.startswith(("Tap (More)", "Choose (Open in Browser)", "服务异常", "Loading")):
            continue
        if ln in ("Got it", "Try again"):
            continue
        keep.append(ln)
    body = "\n".join(keep).strip()
    if title and body.startswith(title):
        body = body[len(title):].strip()
    return body


def _note_sentences(text):
    """按句号/问号/感叹号/分号/换行切句（保留句子本身），给「音频 vs 便签正文」逐句去重用。"""
    parts = re.split(r"(?<=[。！？；!?;])\s*|\n+", str(text or ""))
    return [p.strip() for p in parts if p.strip()]


def _note_core(text):
    return re.sub(r"[\s\W_]+", "", text or "")


def _note_overlap(a, b):
    """a 有多大比例能在 b 里按顺序对上（0~1）。用来判断「音频这句其实就是正文的那句」。"""
    a_core, b_core = _note_core(a), _note_core(b)
    if not a_core or not b_core:
        return 0.0
    m = difflib.SequenceMatcher(None, a_core, b_core).find_longest_match(
        0, len(a_core), 0, len(b_core))
    return m.size / len(a_core)


def _note_bigrams(text):
    core = _note_core(text)
    return {core[i:i + 2] for i in range(len(core) - 1)}


def merge_note_body(asr_text, body_text, sentence_ratio=0.72, coverage=0.62):
    """把便签正文并进转写稿：**逐句去重**，只补音频里没有的内容。

    - 纯文案便签（没有音频）：直接用正文。
    - 音频只转出一句碎片（<40 字）且这句基本被正文覆盖：用正文，别把同一句念两遍。
    - 其它：音频稿打底，正文里跟音频重复的句子丢掉，正文独有的句子（补的参数/额外观察）追加在后面。

    返回 (合并后的文本, 追加句数, 丢弃的重复句数, 来源说明)。
    """
    asr = (asr_text or "").strip()
    body = (body_text or "").strip()
    if not body or len(body) < 20:
        return asr, 0, 0, ""
    if not asr:
        return body, len(_note_sentences(body)), 0, "纯文案便签：正文即原文"
    if len(_note_core(asr)) < 40 and len(body) >= 80 and _note_overlap(asr, body) >= 0.6:
        return body, len(_note_sentences(body)), 0, "音频只有一小段（已被正文覆盖）：以正文为准"
    asr_core = _note_core(asr)
    asr_bigrams = _note_bigrams(asr)
    asr_sents = [_note_core(x) for x in _note_sentences(asr)]
    asr_sents = [x for x in asr_sents if x]
    keep, dup = [], 0
    for sent in _note_sentences(body):
        core = _note_core(sent)
        if not core:
            continue
        # ① 逐句相似（同一句话的另一种转写）
        hit = any(core in a or a in core
                  or difflib.SequenceMatcher(None, core, a).ratio() >= sentence_ratio
                  for a in asr_sents)
        if not hit and core in asr_core:
            hit = True
        # ② 字面覆盖：这句的大多数字都被音频稿覆盖了 → 也是「同一段话的粗转写」，别再念一遍
        #    （实测：便签正文往往就是手机端对同一段录音的识别，错字更多、更碎）
        if not hit:
            if len(asr_bigrams):
                grams = _note_bigrams(sent)
                if grams and len(grams & asr_bigrams) / len(grams) >= coverage:
                    hit = True
        if hit:
            dup += 1
            continue
        if len(core) < 4:                        # 太短的碎片（「嗯」「对」）不要
            continue
        keep.append(sent)
    if not keep:
        return asr, 0, dup, "正文内容音频里都有，没追加"
    return (asr + "\n\n" + "\n".join(keep)).strip(), len(keep), dup, \
        f"正文补了 {len(keep)} 句（跳掉 {dup} 句重复）"


def _text_completeness(text):
    """文本「完整度」打分：有效字数 + 参数信号（%vol / 年 / 瓶 / 桶…）+ 句子数。

    用来比较「录音转写稿」和「便签正文」谁更完整——两边都是同一支酒的口述，
    字数多的那个才是没被截断的那份。参数信号额外加权：一句「52.6%vol / 2003 / 210 瓶」
    的信息量顶得上十几句「嗯、然后」。
    """
    raw = str(text or "")
    core = re.sub(r"[\s\W_]+", "", raw)
    params = re.findall(r"\d+(?:\.\d+)?\s*(?:%|度|年|瓶|ml|cl|桶|vol|yo)", raw, re.I)
    sents = len([x for x in _note_sentences(raw) if _note_core(x)])
    return len(core) + 6 * len(params) + 2 * min(sents, 30)


def _pick_note_source(asr_text, body_text, margin=1.15):
    """比较录音转写稿和便签正文，选更完整的那份当原文。

    规则（按用户口径）：
      · 一方明显更完整（≥ 另一方 ×1.15）→ 用完整的那份；
      · 两边差不多 → **优先用录音**（我们自己的两遍交叉识别，字面通常更准）。
    返回 (采用文本, "audio"|"note", 说明)。"""
    asr = (asr_text or "").strip()
    body = (body_text or "").strip()
    sa, sb = _text_completeness(asr), _text_completeness(body)
    if not body:
        return asr, "audio", f"没有便签正文；录音稿 {sa} 分"
    if not asr:
        return body, "note", f"没有录音稿；正文 {sb} 分"
    if sb >= sa * margin:
        return body, "note", f"正文更完整（正文 {len(body)} 字/{sb} 分 vs 录音 {len(asr)} 字/{sa} 分）"
    if sa >= sb * margin:
        return asr, "audio", f"录音更完整（录音 {len(asr)} 字/{sa} 分 vs 正文 {len(body)} 字/{sb} 分）"
    return asr, "audio", f"两者相当（录音 {len(asr)} 字/{sa} 分 vs 正文 {len(body)} 字/{sb} 分）→ 按规则优先录音"


def _save_note_body_material(conn, tid, body_text, asr_chars=0, note_name="便签正文"):
    """把便签正文另存一条材料（不自动并进原文）。already 有就更新，不重复堆。"""
    shown_name = note_name
    row = conn.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note=?",
                       (tid, note_name)).fetchone()
    body = f"（{shown_name}，{len(body_text)} 字"
    body += f"；本次音频转写 {asr_chars} 字）\n\n{body_text}" if asr_chars else "）\n\n" + body_text
    if row:
        conn.execute("UPDATE materials SET body=? WHERE id=?", (body, row["id"]))
    else:
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (tid, "copy", shown_name, body, "", note_name, 1))
    conn.commit()


def _note_fallback_text(work):
    """便签**没有录音**（纯文字便签）时的兜底：用页面正文当原文。
    这类便签在转写脚本里会直接报错退出，但 note.json 已经落盘了，正文就在里面。"""
    if not work:
        return ""
    try:
        with open(os.path.join(work, "note.json"), encoding="utf-8") as fh:
            note = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return ""
    body = _note_body_text(note)
    if len(body) >= 40:                            # 太短的当噪声丢掉
        return body
    for key in ("page_text", "description"):       # 兜底：结构不认识时退回整段页面文字
        text = (note.get(key) or "").strip()
        if len(text) >= 40:
            return text
    return ""


def _load_transcripts(work):
    """读转写结果。**多录音便签的 transcript.json 在 transcript-01/、transcript-02/ 子目录里**，
    只看根目录会误判成「没有转出文案」——这是踩过的坑。"""
    items = []
    root = os.path.join(work, "transcript.json")
    if os.path.exists(root):
        try:
            with open(root, encoding="utf-8") as fh:
                items.append(json.load(fh))
        except (OSError, json.JSONDecodeError):
            pass
    for name in sorted(os.listdir(work)):
        sub = os.path.join(work, name, "transcript.json")
        if name.startswith("transcript-") and os.path.exists(sub):
            try:
                with open(sub, encoding="utf-8") as fh:
                    items.append(json.load(fh))
            except (OSError, json.JSONDecodeError):
                pass
    if not items:
        return {}
    if len(items) == 1:
        return items[0]
    merged = dict(items[0])
    merged["text"] = "\n\n".join((i.get("text") or "").strip() for i in items if (i.get("text") or "").strip())
    merged["duration_sec"] = round(sum(float(i.get("duration_sec") or 0) for i in items), 1)
    params = {}
    for i in items:
        params.update(i.get("params") or {})
    merged["params"] = params
    merged["uncertain"] = [u for i in items for u in (i.get("uncertain") or [])]
    return merged


PREFETCH_JOBS = {}
PREFETCH_GATE = threading.Semaphore(2)       # 渲染分享页挺吃 CPU，最多 2 条同时取
PREFETCH_TIMEOUT = 600
PREFETCH_NOTE = "待转写 · 已取料"             # 只取图不转写时，把便签标题/时长/图片记一条


def _prefetch_marker_path(t):
    return os.path.join(t["workspace"] or "", "_prefetch.json")


def _read_prefetch(t):
    """读这条任务的预取结果（只取料那次跑的目录 / 标题 / 时长）。"""
    try:
        with open(_prefetch_marker_path(t), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _wav_duration(path):
    """录音时长（秒）。便签页的 note.json 不带时长，用 wav 头算，别显示 0。"""
    try:
        import wave
        with wave.open(path, "rb") as fh:
            rate = fh.getframerate() or 0
            return round(fh.getnframes() / rate, 1) if rate else 0.0
    except Exception:                              # noqa: BLE001 - mp3/异常都退到用字节数估
        try:
            return round(os.path.getsize(path) / 32000, 1)      # 16kHz/16bit/mono ≈ 32KB/s
        except OSError:
            return 0.0


def _note_duration(note):
    total = 0.0
    for rec in note.get("recordings") or []:
        if rec.get("duration_sec"):
            total += float(rec["duration_sec"])
        elif rec.get("local_path"):
            total += _wav_duration(rec["local_path"])
    return round(total, 1)


def _meaningful_title(title):
    """便签页标题经常是「Attachment」这类没信息量的词，别往界面上摆。"""
    t = (title or "").strip()
    return "" if t.lower() in ("", "attachment", "untitled", "无标题", "image") else t


def _import_note_images(conn, t, work):
    """把便签里的图登记成任务图片（第一张当生图主体图）。已经登记过就跳过，别重复堆图。"""
    have = conn.execute("SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='image'",
                        (t["id"],)).fetchone()["n"]
    if have:
        return [], []
    img_dir = os.path.join(work, "images")
    files = sorted(os.listdir(img_dir)) if os.path.isdir(img_dir) else []
    saved, errors = [], []
    for i, fn in enumerate(files):
        slot = "bottle" if i == 0 else "asset"
        info, err = store_image(conn, t, _PathFile(os.path.join(img_dir, fn)), slot, idx=i + 1)
        if info:
            saved.append(info)
        else:
            errors.append(f"{fn}：{err}")
    bottle = next((s for s in saved if s["note"].startswith("bottle ·")), None)
    if bottle:
        brief_to_json_file(t, save_brief(conn, t["id"], {"bottle_image": bottle["path"]}))
    return saved, errors


def _run_note_prefetch(job_id, tid, url):
    """**只取料、不转写**：渲染便签分享页 → 下载录音与酒标图 → 把图挂到任务上。

    批量贴链接时先跑这一步：任务列表里每一条都能看到酒标图，人就认得出「这条链接是哪支酒」，
    手工绑好酒款再点「▶ 开始转写」（转写会复用这里取好的料，不重新下载）。"""
    started = time.time()
    stage_dir = os.path.join(WORKSPACES, "_intake", f"prefetch-{job_id}")
    conn = None
    acquired = False
    try:
        os.makedirs(stage_dir, exist_ok=True)
        PREFETCH_JOBS[job_id] = {"status": "queued", "url": url, "task_id": tid,
                                 "stage": "排队取料…", "started": started}
        if not os.path.exists(INTAKE_SCRIPT):
            PREFETCH_JOBS[job_id] = {"status": "error", "task_id": tid,
                                     "message": f"找不到取料脚本：{INTAKE_SCRIPT}"}
            return
        PREFETCH_GATE.acquire()
        acquired = True
        PREFETCH_JOBS[job_id].update(status="running", stage="正在打开便签分享页…")
        cmd = [sys.executable, "-u", INTAKE_SCRIPT, url, "--workdir", stage_dir,
               "--no-studio", "--note-only"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, cwd=BASE)
        tail, deadline = [], time.time() + PREFETCH_TIMEOUT
        for line in proc.stdout:
            tail.append(line.rstrip())
            tail[:] = tail[-40:]
            if "[3/3]" in line or "下载资源" in line:
                PREFETCH_JOBS[job_id]["stage"] = "正在下载录音与酒标图…"
            elif "[1/3]" in line:
                PREFETCH_JOBS[job_id]["stage"] = "正在打开便签分享页…"
            elif "[2/3]" in line:
                PREFETCH_JOBS[job_id]["stage"] = "正在解析页面…"
            if time.time() > deadline:
                proc.kill()
                PREFETCH_JOBS[job_id] = {"status": "error", "task_id": tid,
                                         "message": f"取料超时（{PREFETCH_TIMEOUT}s）"}
                return
        proc.wait(timeout=60)
        work = _intake_workdir(stage_dir)
        if proc.returncode != 0 or not work or not os.path.exists(os.path.join(work, "note.json")):
            PREFETCH_JOBS[job_id] = {
                "status": "error", "task_id": tid, "elapsed": int(time.time() - started),
                "message": "取料失败：" + (" ／ ".join(tail[-5:]) or f"退出码 {proc.returncode}")}
            return

        with open(os.path.join(work, "note.json"), encoding="utf-8") as fh:
            note = json.load(fh)
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:                                     # 任务被删了
            PREFETCH_JOBS[job_id] = {"status": "error", "task_id": tid, "message": "任务已被删除"}
            return
        PREFETCH_JOBS[job_id].update(stage="正在把酒标图挂到任务上…")
        saved, errors = _import_note_images(conn, t, work)
        t = get_task(conn, tid)
        recs = note.get("recordings") or []
        duration = _note_duration(note)
        title = _meaningful_title(note.get("title"))
        marker = {"url": url, "stage": work, "title": title, "duration_sec": duration,
                  "recordings": len(recs), "images": len(saved),
                  "taken_at": datetime.now().isoformat(timespec="seconds")}
        try:
            with open(_prefetch_marker_path(t), "w", encoding="utf-8") as fh:
                json.dump(marker, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass
        # 记一条材料：列表/详情里能看出「这条链接取到了什么」，也方便人工核对
        body = (f"- 便签标题：{title or '（空）'}\n"
                f"- 录音：{len(recs)} 段 · 约 {duration:.0f}s\n"
                f"- 酒标/图片：{len(saved)} 张\n"
                f"- 状态：**只取了料，还没转写**。绑好酒款后点「▶ 开始转写」。")
        old = conn.execute("SELECT id FROM materials WHERE task_id=? AND note=?",
                           (tid, PREFETCH_NOTE)).fetchone()
        if old:
            conn.execute("UPDATE materials SET body=? WHERE id=?", (body, old["id"]))
        else:
            conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (tid, "copy", PREFETCH_NOTE, body, "", PREFETCH_NOTE, 5))
        conn.commit()
        PREFETCH_JOBS[job_id] = {"status": "done", "task_id": tid, "url": url,
                                 "elapsed": int(time.time() - started),
                                 "title": title, "duration_sec": duration,
                                 "recordings": len(recs), "images": len(saved),
                                 "image_errors": errors, "stage": "取料完成"}
    except Exception as e:                       # noqa: BLE001 - 后台任务，错误回传界面
        PREFETCH_JOBS[job_id] = {"status": "error", "task_id": tid,
                                 "elapsed": int(time.time() - started),
                                 "message": f"{type(e).__name__}: {e}"}
    finally:
        if acquired:
            PREFETCH_GATE.release()
        if conn:
            conn.close()


def start_note_prefetch(tid, url):
    """起一个「只取料」job（同一条任务已经在取就复用，别重复渲染页面）。"""
    for jid, job in PREFETCH_JOBS.items():
        if job.get("status") in ("queued", "running") and job.get("task_id") == tid:
            return jid, True
    job_id = uuid.uuid4().hex
    PREFETCH_JOBS[job_id] = {"status": "queued", "url": url, "task_id": tid,
                             "stage": "排队取料…"}
    threading.Thread(target=_run_note_prefetch, args=(job_id, tid, url), daemon=True).start()
    return job_id, False


def _run_note_intake(job_id, url, name_hint, extra_text, auto, research=False, task_id=None,
                     product_id=0):
    started = time.time()
    stage_dir = os.path.join(WORKSPACES, "_intake", job_id)
    conn = None
    acquired = False
    try:
        os.makedirs(stage_dir, exist_ok=True)
        NOTE_JOBS[job_id] = {"status": "running", "url": url, "started": started,
                             "stage": "启动转写…"}

        if not os.path.exists(INTAKE_SCRIPT):
            NOTE_JOBS[job_id] = {"status": "error",
                                 "message": f"找不到转写脚本：{INTAKE_SCRIPT}"}
            return

        # 先把任务建出来：转写要 1–2 分钟，先建出来用户才能在任务列表里看到「转写中」
        conn = new_conn()
        if task_id:                                  # 续跑/开跑：复用已建好的那个任务（如「待转写」空壳），不新建
            t = get_task(conn, task_id)
            tid, content_id, ws = t["id"], t["content_id"], t["workspace"]
            if name_hint:                            # 有认定酒名才改名；否则留内容ID，别把三条任务洗成一个名字
                conn.execute("UPDATE tasks SET name=?, title=? WHERE id=?",
                             (name_hint, name_hint, tid))
            elif _is_placeholder_name(t["name"]):
                shown = f"{INTAKE_PLACEHOLDER}{content_id}"
                conn.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (shown, shown, tid))
            conn.commit()
            t = get_task(conn, tid)
        else:
            shown0 = name_hint or INTAKE_PLACEHOLDER
            tid, content_id, ws = alloc_task(conn, name=shown0, title=shown0)
            if not name_hint:                        # 转写中 + 内容ID：列表里几条同名酒款也分得清
                shown = f"{INTAKE_PLACEHOLDER}{content_id}"
                conn.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (shown, shown, tid))
                conn.commit()
            t = get_task(conn, tid)
        if product_id and link_product(conn, tid, product_id):   # 新建时就绑好商品（转写/校对都要用）
            t = get_task(conn, tid)
        NOTE_JOBS[job_id]["task_id"] = tid
        NOTE_JOBS[job_id]["content_id"] = content_id
        _remember_intake_source(conn, tid, url)          # 万一被重启打断，任务自己带着链接

        def _waiting(ahead):                      # 排队时把位置显示出来（任务卡片已经在列表里了）
            NOTE_JOBS[job_id].update(status="queued", queue_ahead=ahead,
                                     stage=f"排队中（前面还有 {ahead} 条）")

        SERIAL.acquire(job_id, _waiting)          # 串行：同一时刻只转写一条便签
        acquired = True
        NOTE_JOBS[job_id].update(status="running", queue_ahead=0, stage="启动转写…")

        # -u：子进程不缓冲，界面上的阶段提示才能实时刷新（管道里默认 8KB 才吐一次）
        cmd = [sys.executable, "-u", INTAKE_SCRIPT, url, "--workdir", stage_dir, "--no-studio"]
        pre = _read_prefetch(t)                        # 批量导入时已经取过料 → 直接复用，不重新渲染下载
        reuse_stage = None
        if pre.get("stage") and os.path.exists(os.path.join(pre["stage"], "note.json")):
            reuse_stage = pre["stage"]
            cmd += ["--reuse-note", reuse_stage]
            NOTE_JOBS[job_id]["prefetched"] = True
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, cwd=BASE)
        tail, deadline = [], time.time() + INTAKE_TIMEOUT
        for line in proc.stdout:
            tail.append(line.rstrip())
            tail[:] = tail[-40:]
            st = _intake_stage(line)
            if st:
                NOTE_JOBS[job_id]["stage"] = st
            if time.time() > deadline:
                proc.kill()
                NOTE_JOBS[job_id] = {"status": "error",
                                     "message": f"转写超时（{INTAKE_TIMEOUT}s），录音可能过长"}
                return
        proc.wait(timeout=60)
        work = _intake_workdir(stage_dir) or reuse_stage
        tr, is_text_note, reason = {}, False, ""
        if proc.returncode == 0 and work:
            tr = _load_transcripts(work)
        elif proc.returncode != 0:
            reason = " ／ ".join(tail[-6:]) or f"退出码 {proc.returncode}"

        text = (tr.get("text") or "").strip()
        if not text:
            fallback = _note_fallback_text(work)          # 纯文字便签（没录音）
            if fallback:
                text, is_text_note = fallback, True
                tr = {"text": fallback, "duration_sec": 0, "params": {},
                      "uncertain": [], "page_transcript": ""}
            else:
                _mark_note_failed(conn, t, url, reason or "转写脚本没产出任务目录")
                NOTE_JOBS[job_id] = {"status": "error", "task_id": tid, "content_id": content_id,
                                     "elapsed": int(time.time() - started),
                                     "message": "转写失败：" + (reason or "没产出任务目录")}
                return
        if is_text_note:
            print(f"[note] {content_id} 没有录音，用便签正文当原文（{len(text)} 字）")

        def _load(name, default):
            path = os.path.join(work, name)
            if not os.path.exists(path):
                return default
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)

        note = _load("note.json", {})
        tr = _load_transcripts(work)
        matched = _load("match.json", {})
        # 原文取哪份：**比完整度**——录音转写稿 vs 便签正文，谁完整用谁；差不多就优先录音。
        # （分享页的音频有时被截成几秒，录音稿就只剩一句；而完整口述其实在便签正文里）
        body_text = _note_body_text(note)
        asr_only = (tr.get("text") or "").strip()
        body_note = ""
        pick = "audio"
        if body_text:
            text, pick, body_note = _pick_note_source(asr_only, body_text)
            NOTE_JOBS[job_id]["source_pick"] = pick
            NOTE_JOBS[job_id]["source_note"] = body_note
            print(f"[note] {content_id} 原文取自 {('录音稿' if pick == 'audio' else '便签正文')}：{body_note}")
            _write_source_pick(t, {"pick": pick, "note": body_note,
                                   "asr_chars": len(asr_only), "body_chars": len(body_text),
                                   "at": datetime.now().isoformat(timespec="seconds")})
            if pick == "note":
                # 录音稿没采用：留一条材料备查（人工想改回录音稿时能拿回原文）
                if asr_only and len(asr_only) >= 10 and asr_only not in text:
                    _save_note_body_material(conn, tid, asr_only, len(text),
                                             note_name="语音稿（较短，未采用）")
            elif len(body_text) >= 40:
                # 用的是录音稿：便签正文另存材料，供「➕ 并进原文」时取用
                _save_note_body_material(conn, tid, body_text, len(asr_only))
        body_joined = pick == "note"
        if extra_text:
            text = text + "\n\n---\n\n" + extra_text.strip()

        cands = matched.get("candidates") or []
        top = cands[0] if cands else {}
        # 酒款是否「认定」：匹配分够高，**或者**任务上已有的酒名（你填的 / 上次认定过的）
        # 本身就是匹配出来的候选之一 —— 后者等于人已经确认过，不该再拦着不让出候选。
        hint = (name_hint or "").strip() or (((t["name"] or "").strip())
                                             if not _is_placeholder_name(t["name"]) else "")
        def _same_bottle(a, b):
            a, b = (a or "").strip().lower(), (b or "").strip().lower()
            return bool(a) and bool(b) and (a == b or a in b or b in a)
        conf = (float(top.get("score") or 0) >= INTAKE_NAME_MIN_SCORE
                or any(_same_bottle(hint, c.get("name")) for c in cands))
        name = ((name_hint if not _is_placeholder_name(name_hint) else "")
                or (top.get("name") if conf else "")
                or (note.get("title") or "").strip()
                or (t["name"] if not _is_placeholder_name(t["name"]) else "")).strip()
        if t["product_id"]:                      # 新建时已绑商品 = 人已经认过酒款，别让本地匹配再改口径
            conf, name = True, (t["name"] or "").strip()
        NOTE_JOBS[job_id]["stage"] = "正在建任务…"

        # 名字/酒厂/WB 号：转写完了才敢写（占位名或用户手填的名字不覆盖）
        if name and name != (t["name"] or ""):
            conn.execute("UPDATE tasks SET name=?, title=? WHERE id=?",
                         (name, name, tid))
        if conf:
            conn.execute("UPDATE tasks SET distillery=COALESCE(NULLIF(distillery,''),?), "
                         "wb_id=COALESCE(NULLIF(wb_id,''),?) WHERE id=?",
                         (top.get("distillery") or "", str(top.get("whiskybase_id") or ""), tid))
        conn.commit()
        t = get_task(conn, tid)

        # 酒标图进 assets/（第一张当生图主体图）；只取料那次已经挂过图就不会再堆一份
        saved, errors = _import_note_images(conn, t, work)

        audio_dir = os.path.join(work, "audio")
        if os.path.isdir(audio_dir):
            dest_dir = os.path.join(t["workspace"], "audio")
            os.makedirs(dest_dir, exist_ok=True)
            for fn in os.listdir(audio_dir):
                try:
                    shutil.copyfile(os.path.join(audio_dir, fn), os.path.join(dest_dir, fn))
                except OSError:
                    pass

        # 原文：与 C9 同口径（note='原始品饮文案'），分析时会被 _task_source_text 优先取用
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (tid, "copy", "原始品饮文案", text, "", "原始品饮文案", 0))
        # 续跑：只留最新那份原文，旧的删掉（否则分析会把同一段文案读两遍）
        conn.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note='原始品饮文案' "
                     "AND id <> (SELECT MAX(id) FROM materials WHERE task_id=? AND kind='copy' "
                     "AND note='原始品饮文案')", (tid, tid))
        conn.commit()
        try:
            with open(os.path.join(ws, "source.md"), "w", encoding="utf-8") as fh:
                fh.write(f"# 原始品饮文案 · {content_id}\n\n"
                         f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
                         f"- 来源：便签分享链接 {url}\n"
                         f"- 录音：{tr.get('duration_sec', '?')}s，转写字符 {len(text)}\n"
                         + (f"- 原文取自：{'录音稿' if (locals().get('pick') or 'audio') == 'audio' else '便签正文'}"
                            f"（{body_note}）\n" if locals().get("body_note") else "")
                         + f"- 转写工作目录：{work}\n\n---\n\n{text}\n")
        except OSError:
            pass
        scan_workspace(conn, t)

        # 转写落地后自动做一次「初步评鉴笔记整理」（含创作方向），供人在语音转写 tab 里审核；
        # 注意：这只是整理，不出稿 —— 出稿仍由人点了「内容分析创作」才跑
        tidy_job = start_tidy(tid, text)

        # 匹配可信才自动分析；匹配不可信就先让用户确认酒款，免得按错的酒生候选
        analyze_job, skipped = None, ""
        existing_cands = conn.execute(
            "SELECT COUNT(*) n FROM materials WHERE task_id=? AND kind='copy' AND note LIKE 'section=%'",
            (tid,)).fetchone()["n"]
        if auto and conf and existing_cands:
            skipped = (f"该任务已有 {existing_cands} 条分段候选，没有自动重跑分析"
                       f"（要重做请在详情页点「🧠 内容分析创作（重做）」）")
        elif auto and conf:
            analyze_job = start_analyze(tid, text, force=False, research=research)
        elif auto:
            skipped = "没匹配到高置信度酒款，先确认酒款再点「内容分析创作」"
        else:
            skipped = "转写已完成。按你的设置没有自动出稿——确认酒款后，在详情页点「🧠 内容分析创作」"

        NOTE_JOBS[job_id] = {
            "status": "done", "task_id": tid, "content_id": content_id,
            "elapsed": int(time.time() - started), "chars": len(text),
            "duration_sec": tr.get("duration_sec"), "source_url": url,
            "matched": {"name": top.get("name", ""), "score": top.get("score", 0),
                        "distillery": top.get("distillery", ""),
                        "whiskybase_id": top.get("whiskybase_id", ""),
                        "cask_type": top.get("cask_type", ""), "abv": top.get("abv", "")},
            "confident": conf, "candidates": cands[:5], "workdir": work,
            "text_note": is_text_note,
            "body_joined": bool(locals().get("body_joined")),
            "source_pick": locals().get("pick") or "audio",
            "source_note": locals().get("body_note") or "",
            "images": saved, "image_errors": errors,
            "analyze_job_id": analyze_job, "analyze_skipped": skipped, "tidy_job_id": tidy_job,
            "uncertain": tr.get("uncertain") or [],
        }
    except Exception as e:                       # noqa: BLE001 - 后台任务，错误回传界面
        NOTE_JOBS[job_id] = {"status": "error", "elapsed": int(time.time() - started),
                             "task_id": locals().get("tid"), "content_id": locals().get("content_id"),
                             "message": f"{type(e).__name__}: {e}"}
    finally:
        if acquired:
            SERIAL.release(job_id)                # 放开重活槽位
        if conn:
            conn.close()


def _prune_note_jobs(keep=30):
    if len(NOTE_JOBS) <= keep:
        return
    finished = [(k, v.get("started", 0)) for k, v in NOTE_JOBS.items()
                if v.get("status") in ("done", "error")]
    finished.sort(key=lambda kv: kv[1])
    for k, _ in finished[:len(NOTE_JOBS) - keep]:
        NOTE_JOBS.pop(k, None)


def start_note_intake(url, name_hint="", extra_text="", auto=False, research=False, task_id=None,
                      product_id=0):
    """起一个 note 转写 job。**同一条链接已经在跑就直接复用**——
    连点「创建任务」不该刷出一串重复任务（一次转写要 1–2 分钟，用户等不及很容易连点）。"""
    for jid, job in NOTE_JOBS.items():
        if job.get("status") not in ("queued", "running"):
            continue
        if time.time() - (job.get("started") or 0) > 3600:
            continue
        # 同一条链接（新任务路径）或同一个任务（续跑路径）已经在跑 → 复用，别重复起 job
        if (task_id is not None and job.get("task_id") == task_id) or \
           (task_id is None and job.get("url") == url):
            return jid, True
    job_id = uuid.uuid4().hex
    _prune_note_jobs()
    NOTE_JOBS[job_id] = {"status": "queued", "url": url}
    threading.Thread(target=_run_note_intake,
                     args=(job_id, url, name_hint, extra_text, auto, research, task_id, product_id),
                     daemon=True).start()
    return job_id, False


@app.route("/api/intake", methods=["POST"])
def api_intake():
    """C9 新建任务入口：一次请求完成「建任务 → 关联商品 → 存原文 → 收图 → 启动内容分析创作」。
    multipart 字段：name(可空) / copy_text / auto_analyze(1|0，默认 0) / bottle_index /
    product_id(可空，商品库商品) / files[]。"""
    db = get_db()
    name = (request.form.get("name") or "").strip()
    copy_text = (request.form.get("copy_text") or "").strip()
    auto = (request.form.get("auto_analyze", "0") or "").strip().lower() not in ("0", "false", "no", "")
    try:
        bottle_index = int(request.form.get("bottle_index", "0") or 0)
    except ValueError:
        bottle_index = 0
    try:
        product_id = int(request.form.get("product_id", "0") or 0)
    except ValueError:
        product_id = 0
    files = [f for f in request.files.getlist("files") if f and f.filename]

    if not copy_text and not files:
        return jsonify({"error": "品饮文案和图片至少要有一样"}), 400
    if auto and not copy_text:
        return jsonify({"error": "自动内容分析需要品饮文案；只收图请取消勾选「自动内容分析创作」"}), 400

    try:
        tid, content_id, ws = alloc_task(db, name=name, title=name)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    t = get_task(db, tid)
    if product_id and link_product(db, tid, product_id):   # 新建时就绑好商品：参数即权威、校对也拿它当参考
        t = get_task(db, tid)

    saved, errors = [], []
    for i, f in enumerate(files):
        slot = "bottle" if i == bottle_index else "asset"
        info, err = store_image(db, t, f, slot, idx=i + 1)
        if info:
            saved.append(info)
        else:
            errors.append(f"{f.filename}：{err}")
    bottle = next((s for s in saved if s["note"].startswith("bottle ·")), None)
    if bottle:                                    # 选中的那张自动成为生图主体图（C5）
        brief_to_json_file(t, save_brief(db, tid, {"bottle_image": bottle["path"]}))

    if copy_text:
        db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) VALUES(?,?,?,?,?,?,?)",
                   (tid, "copy", "原始品饮文案", copy_text, "", "原始品饮文案", 0))
        db.commit()
        try:                                      # 原文与图片一样留在内容ID工作区内
            with open(os.path.join(ws, "source.md"), "w", encoding="utf-8") as fh:
                fh.write(f"# 原始品饮文案 · {content_id}\n\n"
                         f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
                         f"- 来源：内容后台「新建任务」入口\n\n---\n\n{copy_text}\n")
        except OSError:
            pass
    scan_workspace(db, t)

    research = (request.form.get("research", "1") or "").strip().lower() not in ("0", "false", "no", "")
    job_id = start_analyze(tid, copy_text, force=False, research=research) if auto else None
    return jsonify({"task_id": tid, "content_id": content_id, "workspace": ws,
                    "images": saved, "image_errors": errors,
                    "analyze_job_id": job_id}), 201


@app.route("/api/intake/note/prepare", methods=["POST"])
def api_intake_note_prepare():
    """批量便签入口第 1 步：**只建任务壳 + 取料（酒标图），不转写**。
    批量贴进来的几条链接，光看链接认不出是哪支酒，酒款要逐条人工绑定（自动匹配容易把几条
    都认成同一支酒）。所以这里先把任务摆到列表里，并立刻起一个「只取料」job：渲染分享页、
    下载录音与酒标图挂到任务上（列表卡片就能看到酒标图）；绑好酒款再点「▶ 开始转写」
    （POST /api/tasks/<tid>/resume-intake，转写会复用已取好的料）。

    JSON：urls（列表或一条字符串）/ name / product_id（仅单条时生效）/ prefetch（默认 1，置 0 不取料）。
    返回 items：[{url, task_id, content_id, existing, prefetch_job_id}]
    ——同一条链接已经建过任务就 existing=true，不重复建。"""
    data = request.get_json(silent=True) or request.form
    raw = data.get("urls")
    if raw is None:
        raw = data.get("note_url")
    if isinstance(raw, str):
        raw = re.split(r"[\r\n,，;；\s]+", raw)
    if not isinstance(raw, (list, tuple)):
        raw = []
    name = (data.get("name") or "").strip()
    try:
        product_id = int(str(data.get("product_id") or "0").strip() or 0)
    except ValueError:
        product_id = 0
    want_prefetch = str(data.get("prefetch", "1")).strip().lower() not in ("0", "false", "no")

    urls, seen = [], set()
    for u in raw:
        u = (u or "").strip() if isinstance(u, str) else ""
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    if not urls:
        return jsonify({"error": "请填便签分享链接"}), 400

    db = get_db()
    items = []
    created = skipped = 0
    for url in urls:
        if not re.match(r"^https?://", url, re.I):
            items.append({"url": url, "error": "便签链接要以 http(s):// 开头"})
            continue
        old = _find_task_by_note_url(db, url)      # 同一条链接建过任务了 → 不再建第二条
        if old:
            skipped += 1
            items.append({"url": url, "task_id": old["id"], "content_id": old["content_id"],
                          "name": old["name"], "existing": True})
            continue
        try:
            tid, content_id, _ws = alloc_task(db, name=INTAKE_DRAFT, title=INTAKE_DRAFT)
        except RuntimeError as e:
            items.append({"url": url, "error": str(e)})
            continue
        shown = f"{INTAKE_DRAFT}{content_id}"        # 名字带内容ID：三条同名酒款也能一眼分清
        db.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (shown, shown, tid))
        db.commit()
        _remember_intake_source(db, tid, url)        # 链接记进材料：列表里显示、点了就能开转
        # 单条时把弹窗里填的酒款名 / 商品库商品直接接到这条任务上（多条时逐条自己绑，别一键绑错）
        if len(urls) == 1:
            if product_id and link_product(db, tid, product_id):
                pass
            elif name:
                db.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (name, name, tid))
                db.commit()
        created += 1
        t2 = get_task(db, tid)
        prefetch_job = None
        if want_prefetch:                          # 先把酒标图取回来，人才知道这条链接是哪支酒
            try:
                prefetch_job, _reused = start_note_prefetch(tid, url)
            except Exception:                      # noqa: BLE001 - 取料起不来不影响建壳
                prefetch_job = None
        items.append({"url": url, "task_id": tid, "content_id": content_id,
                      "name": t2["name"], "existing": False,
                      "prefetch_job_id": prefetch_job})
    return jsonify({"items": items, "created": created, "skipped": skipped}), 201


@app.route("/api/intake/note", methods=["POST"])
def api_intake_note():
    """C11 便签链接入口：贴一条分享链接 → 后台取录音转写 → 建任务（可选接着跑内容分析）。

    JSON/表单字段：note_url（必填）/ name（选填）/ copy_text（选填，会追加在转写稿后面）/
    product_id（选填，商品库商品：参数当权威、转写稿的校对也拿它当参考）/
    auto_analyze（1|0，默认 0）。立即返回 job_id，进度查 GET /api/intake/note/<job_id>。"""
    data = request.get_json(silent=True) or request.form
    url = (data.get("note_url") or "").strip()
    name_hint = (data.get("name") or "").strip()
    extra_text = (data.get("copy_text") or "").strip()
    auto = str(data.get("auto_analyze", "0")).strip().lower() not in ("0", "false", "no", "")
    try:
        product_id = int(str(data.get("product_id") or "0").strip() or 0)
    except ValueError:
        product_id = 0
    if not url:
        return jsonify({"error": "请填便签分享链接"}), 400
    if not re.match(r"^https?://", url, re.I):
        return jsonify({"error": "便签链接要以 http(s):// 开头"}), 400
    research = str(data.get("research", "1")).strip().lower() not in ("0", "false", "no", "")
    job_id, reused = start_note_intake(url, name_hint, extra_text, auto, research,
                                       product_id=product_id)
    return jsonify({"job_id": job_id, "reused": reused,
                    "note": ("这条链接已经在转写中，已接上现有进度（不会重复建任务）" if reused else "")}), 202


@app.route("/api/tasks/<int:tid>/merge-note-body", methods=["POST"])
def api_merge_note_body(tid):
    """把「便签正文」并进原文（逐句去重）：音频转写正常时，正文默认只当参考，要不要合由人点。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    row = db.execute("SELECT body FROM materials WHERE task_id=? AND kind='copy' AND note='便签正文'",
                     (tid,)).fetchone()
    if not row or not (row["body"] or "").strip():
        return jsonify({"error": "这条任务没有便签正文可并"}), 400
    body = (row["body"] or "").strip()
    body = re.sub(r"^（便签页自带的文字[^\n]*\n+", "", body)        # 去掉我们加的小注
    src = db.execute("SELECT id, body FROM materials WHERE task_id=? AND kind='copy' "
                     "AND note='原始品饮文案' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    asr = ((src["body"] if src else "") or "").strip()
    merged, added, dup, why = merge_note_body(asr, body)
    if not added:
        return jsonify({"ok": True, "added": 0, "chars": len(merged),
                        "message": why or "正文内容原文里都有，没并入"})
    if src:
        db.execute("UPDATE materials SET body=? WHERE id=?", (merged, src["id"]))
    else:
        db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (tid, "copy", "原始品饮文案", merged, "", "原始品饮文案", 0))
    db.commit()
    try:
        with open(os.path.join(t["workspace"] or "", "source.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# 原始品饮文案 · {t['content_id']}\n\n"
                     f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
                     f"- 来源：便签分享链接 {_note_source_url(db, tid)}\n"
                     f"- 便签正文已并入：{why}（正文 {len(body)} 字）\n\n---\n\n{merged}\n")
    except OSError:
        pass
    return jsonify({"ok": True, "added": added, "dup": dup, "chars": len(merged), "message": why})


@app.route("/api/tasks/<int:tid>/resume-intake", methods=["POST"])
def api_resume_intake(tid):
    """开始/续跑便签转写：复用原任务（不新建），链接从「转写来源」材料里取。
    批量导入先建的是「（待转写）」空壳，绑好酒款后点「▶ 开始转写」走的就是这里。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(silent=True) or request.form
    url = (data.get("note_url") or "").strip()
    if not url:
        row = db.execute("SELECT body FROM materials WHERE task_id=? AND note='转写来源'",
                         (tid,)).fetchone()
        url = ((row["body"] if row else "") or "").strip()
    if not url:
        return jsonify({"error": "这条任务没有记录便签链接，请重新贴一次"}), 400
    auto = str(data.get("auto_analyze", "0")).lower() not in ("0", "false", "no", "")
    research = str(data.get("research", "1")).lower() not in ("0", "false", "no", "")
    try:
        product_id = int(str(data.get("product_id") or "0").strip() or 0)
    except ValueError:
        product_id = 0
    if product_id and not (t["product_id"] or 0):     # 边绑边开：还没绑商品的，这次就带上
        if link_product(db, tid, product_id):
            t = get_task(db, tid)
    hint = "" if _is_placeholder_name(t["name"]) else (t["name"] or "")
    job_id, reused = start_note_intake(url, hint, "", auto, research, task_id=tid,
                                       product_id=product_id or (t["product_id"] or 0))
    return jsonify({"job_id": job_id, "reused": reused, "note_url": url,
                    "task_id": tid, "content_id": t["content_id"]}), 202


@app.route("/api/tasks/<int:tid>/transcript", methods=["PUT"])
def api_save_transcript(tid):
    """保存人工审核/修订后的语音转写（出稿就用这份）。首次修订会把原始 ASR 留档。"""
    db = get_db()
    if not get_task(db, tid):
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "转写内容不能为空"}), 400
    row = db.execute("SELECT id, body FROM materials WHERE task_id=? AND kind='copy' "
                     "AND note='原始品饮文案' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    if not row:
        return jsonify({"error": "这条任务没有「原始品饮文案」，不能保存转写"}), 400
    had_raw = db.execute("SELECT 1 FROM materials WHERE task_id=? AND note=?", (tid, RAW_NOTE)).fetchone()
    archived = _replace_source_text(db, tid, text, keep_raw=True) and not had_raw
    return jsonify({"ok": True, "chars": len(text), "archived_raw": archived})


@app.route("/api/products")
def api_products():
    """搜商品库（按酒款名/酒厂/编码/WB 号），给「关联商品库商品」用。"""
    q = (request.args.get("q") or "").strip()
    limit = max(1, min(int(request.args.get("limit", 20) or 20), 50))
    con = product_conn()
    if not con:
        return jsonify({"error": f"读不到商品库：{PRODUCT_DB}", "items": []}), 200
    try:
        if q:
            like = f"%{q}%"
            rows = con.execute(
                "SELECT * FROM whiskies WHERE name LIKE ? OR distillery LIKE ? OR bottler LIKE ? "
                "OR cask_type LIKE ? OR product_code = ? OR whiskybase_id = ? "
                "ORDER BY CASE WHEN name LIKE ? THEN 0 ELSE 1 END, id LIMIT ?",
                (like, like, like, like, q, q, f"{q}%", limit)).fetchall()
        else:
            rows = con.execute("SELECT * FROM whiskies ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        items = []
        idx = product_image_index()
        for r in rows:
            d = {k: r[k] for k in r.keys()}
            d["facts"] = product_facts(d)
            d["images"] = product_images(d, idx)
            items.append(d)
        return jsonify({"items": items, "db": PRODUCT_DB})
    except sqlite3.Error as e:
        return jsonify({"error": f"查询失败：{e}", "items": []}), 200
    finally:
        con.close()


@app.route("/api/product-image/<int:pid>/<key>")
def api_product_image(pid, key):
    """商品库商品的图：key = main（主图）/ whiskybase（页面截图）/ reviews（评价截图）。"""
    row = product_row(pid)
    if not row:
        abort(404)
    hit = next((i for i in product_images(row) if i["key"] == key), None)
    if not hit:
        abort(404)
    return send_file(hit["path"])


def link_product(db, tid, pid):
    """关联商品库商品：任务参数以商品库为准 + 留一份参数快照材料。返回 (商品行, 参数事实)。
    商品不存在返回 None。**关联的唯一实现** —— 任务详情页与「新建任务」两个入口都走这里。"""
    row = product_row(pid) if pid else None
    if not row:
        return None
    t = get_task(db, tid)
    pid = int(pid)
    facts = product_facts(row)
    name = (row.get("name") or "").strip() or ((t["name"] if t else "") or "")
    db.execute("UPDATE tasks SET product_id=?, name=?, title=?, distillery=?, wb_id=? WHERE id=?",
               (pid, name, name, (row.get("distillery") or "").strip(),
                str(row.get("whiskybase_id") or "").strip(), tid))
    body = f"**已关联商品库商品 #{pid}**\n\n{facts}"
    old = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note=?",
                     (tid, PRODUCT_NOTE)).fetchone()
    if old:
        db.execute("UPDATE materials SET body=? WHERE id=?", (body, old["id"]))
    else:
        db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                   "VALUES(?,?,?,?,?,?,?)", (tid, "copy", "商品库参数快照", body, "", PRODUCT_NOTE, 4))
    db.commit()
    return row, facts


def task_product_facts(db, tid, t=None):
    """任务已关联商品库 → 返回参数事实文本；没关联（或商品已删）返回 ""。"""
    t = t if t is not None else get_task(db, tid)
    pid = (t["product_id"] or 0) if t else 0
    return product_facts(product_row(pid)) if pid else ""


@app.route("/api/tasks/<int:tid>/product", methods=["POST", "DELETE"])
def api_task_product(tid):
    """关联/解除关联商品库商品。关联后用商品库的参数覆盖任务的酒款信息，并留一份参数快照材料。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    if request.method == "DELETE":
        db.execute("UPDATE tasks SET product_id=0 WHERE id=?", (tid,))
        db.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note=?", (tid, PRODUCT_NOTE))
        # 还没转写的空壳：解绑后名字退回「（待转写）内容ID」，别让没转写的任务冒充已认定的酒款
        has_text = db.execute("SELECT 1 FROM materials WHERE task_id=? AND note='原始品饮文案' LIMIT 1",
                              (tid,)).fetchone()
        if not has_text:
            shown = f"{INTAKE_DRAFT}{t['content_id']}"
            db.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (shown, shown, tid))
        db.commit()
        return jsonify({"ok": True, "linked": False})

    data = request.get_json(force=True, silent=True) or {}
    linked = link_product(db, tid, int(data.get("product_id") or 0))
    if not linked:
        return jsonify({"error": "商品不存在（或商品库读不到）"}), 400
    row, facts = linked
    return jsonify({"ok": True, "linked": True, "product": row, "facts": facts,
                    "task": {"name": row.get("name") or "", "distillery": row.get("distillery") or "",
                             "wb_id": str(row.get("whiskybase_id") or "")}})


@app.route("/api/tasks/<int:tid>/answers", methods=["PUT"])
def api_save_answers(tid):
    """保存创作者对「待确认项」的答复。出稿时以此为准（优先级高于整理稿的推测）。"""
    db = get_db()
    if not get_task(db, tid):
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    items = data.get("answers") or []
    body_lines = []
    for it in items:
        q = (it.get("q") or "").strip()
        a = (it.get("a") or "").strip()
        if q and a:
            body_lines.append(f"- 问：{q}\n  答：{a}")
    body = "\n".join(body_lines)
    if not body:
        db.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note=?", (tid, ANSWERS_NOTE))
        db.commit()
        return jsonify({"ok": True, "answered": 0, "body": ""})
    row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note=?",
                     (tid, ANSWERS_NOTE)).fetchone()
    if row:
        db.execute("UPDATE materials SET body=? WHERE id=?", (body, row["id"]))
    else:
        db.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                   "VALUES(?,?,?,?,?,?,?)", (tid, "copy", "待确认答复", body, "", ANSWERS_NOTE, 3))
    db.commit()
    return jsonify({"ok": True, "answered": len(body_lines), "body": body})


@app.route("/api/tasks/<int:tid>/tidy", methods=["POST"])
def api_tidy(tid):
    """重新做一次「初步评鉴笔记整理 + 创作方向」（同一时刻只有一个，走串行槽位）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(silent=True) or {}
    src = (data.get("source") or "").strip() or _task_source_text(db, tid)
    if not src:
        return jsonify({"error": "没有可整理的转写文字"}), 400
    return jsonify({"job_id": start_tidy(tid, src), "task_id": tid, "chars": len(src)}), 202


@app.route("/api/tasks/<int:tid>/section/<key>/regen", methods=["POST"])
def api_section_regen(tid, key):
    """只重写某一个板块的候选（可带「偏向」输入）。旧候选会被替换，旧内容留在 workspace 报告里。"""
    if key not in REGEN_COUNTS:
        return jsonify({"error": f"不认识的板块：{key}"}), 400
    db = get_db()
    if not get_task(db, tid):
        abort(404)
    data = request.get_json(silent=True) or {}
    hint = (data.get("hint") or "").strip()[:300]
    count = data.get("count")
    try:
        count = int(count) if count else None
    except (TypeError, ValueError):
        count = None
    if count:
        count = max(1, min(count, 6))
    return jsonify({"job_id": start_section_regen(tid, key, hint, count), "task_id": tid,
                    "section": key, "hint": hint}), 202


@app.route("/api/regen/<job_id>")
def api_regen_status(job_id):
    j = REGEN_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


@app.route("/api/tidy/<job_id>")
def api_tidy_status(job_id):
    j = TIDY_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


@app.route("/api/intake/note/<job_id>")
def api_intake_note_status(job_id):
    j = NOTE_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


@app.route("/api/intake/prefetch/<job_id>")
def api_intake_prefetch_status(job_id):
    """「只取料」job 的进度（批量导入后取酒标图那一步）。"""
    j = PREFETCH_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


@app.route("/api/intake/prefetch", methods=["POST"])
def api_intake_prefetch_start():
    """给某条任务补一次取料：{"task_id": 1}（批量导入时没取成功、或想重新取图时用）。"""
    data = request.get_json(silent=True) or request.form
    try:
        tid = int(data.get("task_id") or 0)
    except ValueError:
        tid = 0
    db = get_db()
    t = get_task(db, tid) if tid else None
    if not t:
        abort(404)
    url = _note_source_url(db, tid)
    if not url:
        return jsonify({"error": "这条任务没有便签链接"}), 400
    job_id, reused = start_note_prefetch(tid, url)
    return jsonify({"job_id": job_id, "reused": reused, "note_url": url}), 202



# --------------------------------------------------------------------------
# SCENE_COVER_BLOCK —— 「封面创作（实拍场景）」：实拍场景底 + 锁定排版叠字
#   引擎（whisky-poster-typeset skill）在 poster-skills-lab，本段只做编排与登记
# --------------------------------------------------------------------------
SCENE_BASE = os.environ.get("WHISKY_POSTER_LAB", "")
SCENE_SCRIPTS = {k: os.path.join(SCENE_BASE, v) for k, v in {
    "scene": "make_scene.py", "palette": "derive_palette.py", "render": "render_poster.py"}.items()}
SCENE_JOBS = {}
SCENE_CAMERAS = [("front", "平视正机位（标签最清楚）"),
                 ("wallL", "侧靠墙（L 型空间、投影最自然）"),
                 ("top45", "45° 微俯（有桌面纵深）")]
SCENE_PRESETS = ["studio-white", "studio-warm-grey", "studio-deep-green",
                 "studio-wine-red", "studio-near-black", "studio-glass-panel"]
SCENE_KINDS = [("cream-stone", "乳白石材台面 + 白墙（含酒瓶，推荐）"),
               ("cream-stone-unified", "酒瓶＋风味物质一次生成（真实光影 · 新）"),
               ("cream-stone-empty", "空场景（自己贴原厂照抠图）")]


def _scene_split_title(title):
    """把主标题拆成 2 行：优先在 ｜ / · / ，/ 空格 处断，其次按字数对半。"""
    s = (title or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ["（未填主标题）", ""]
    if "\n" in s:                                   # 用户用回车显式分行：照排，最多 3 行
        rows = [x.strip() for x in s.split("\n") if x.strip()][:3]
        if rows:
            return rows
    for sep in ("｜", "|", "·", "，", ",", " "):
        if sep in s:
            a, _, b = s.partition(sep)
            if a.strip() and b.strip():
                return [a.strip() + ("，" if sep in ("，", ",") else ""), b.strip()]
    n = len(s)
    cut = (n + 1) // 2
    for shift in (0, 1, -1, 2, -2):
        k = cut + shift
        if 2 <= k <= n - 2 and s[k - 1] not in "，。、；：！？":
            return [s[:k], s[k:]]
    return [s, ""]


def _scene_content_payload(t, brief):
    """把平台的任务物料翻译成 poster-skills-lab 的 content JSON。"""
    title_lines = _scene_split_title(brief.get("main_title") or (t["name"] or ""))
    sub_raw = (brief.get("sub_title") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    subs = []
    if "\n" in sub_raw:                              # 用户用回车显式分行：照排，最多 3 行
        subs = [x.strip() for x in sub_raw.split("\n") if x.strip()][:3]
    for sep in ("｜", "|"):
        if subs:
            break
        if sep in sub_raw:
            subs = [x.strip() for x in sub_raw.split(sep) if x.strip()]
            break
    if not subs:
        subs = [sub_raw] if sub_raw else [(t["name"] or "")]
    # 小字：不再按字数硬截（那会把「Bourbon Cask, Ruby Port /n & Wine Cask｜52.0%vol」
    # 砍成「& Wine Cask｜52.0%vol」，还违反 SMALL-TEXT-RULES 的"绝不截半句"）。
    # 换行与折行交给渲染引擎：用户在文案里写 /n 即显式换行，没写而超宽才自动折行。
    small_raw = (brief.get("small_text") or "").strip()
    # 副标题：超过 18 字就拆两行（优先在"官方装瓶 / · / 空格"处断）
    if len(subs) == 1 and subs and len(subs[0]) > 18:   # 只有单行（用户没显式分行）时才自动拆
        one = subs[0]
        for kw in ("官方装瓶", "官方", " · ", " "):
            i = one.find(kw)
            if 4 <= i <= len(one) - 4:
                subs = [one[:i].strip(), one[i:].strip()]
                break
    flav_raw = (brief.get("flavor_words") or "").strip()
    flavs = [x.strip() for x in re.split(r"[、,，/｜|]", flav_raw) if x.strip()][:5]
    if not flavs:
        flavs = ["风味 1", "风味 2", "风味 3", "风味 4", "风味 5"]
    bottle = (brief.get("bottle_image") or "").strip()
    return {
        "content_id": t["content_id"], "name": (t["name"] or ""),
        "title_lines": [x for x in title_lines if x],
        "subtitle": subs[:2],
        "small": small_raw,
        "flavors": flavs,
        "bottle": bottle,
    }


SCENE_FIELDS = ("main_title", "sub_title", "small_text", "flavor_words")


def _scene_save_fields(db, t, data):
    """把「实拍场景」面板里改过的字段写回 brief（只写显式带来的字段）。"""
    fields = {}
    src = data.get("fields") if isinstance(data.get("fields"), dict) else data
    for k in SCENE_FIELDS:
        if k in src and isinstance(src.get(k), str):
            fields[k] = src[k].strip()
    if not fields:
        return None
    brief = get_brief(db, t["id"])
    if "small_text" in fields:                       # 与「封面创作」同一条归一化规则
        raw_small = fields["small_text"]
        fields["small_text"] = normalize_small_text(
            raw_small, t["name"] or "",
            fields.get("sub_title") or brief.get("sub_title") or "", t["distillery"] or "")
    try:
        brief = save_brief(db, t["id"], fields)
        brief_to_json_file(t, brief)
    except Exception as e:
        return str(e)
    return None


def _scene_tones(kind="cream-stone-unified"):
    """主色调选项：真源在 scenes/<kind>.json 的 tones 字典，界面选项跟着模板走。"""
    try:
        with open(os.path.join(SCENE_BASE, "scenes", f"{kind}.json"), encoding="utf-8") as f:
            j = json.load(f)
        tones = j.get("tones") or {}
        out = [{"key": k, "name": (v or {}).get("name") or k} for k, v in tones.items()]
        return (out or [{"key": "white", "name": "白色 · 明亮通透"}]), (j.get("default_tone") or "white")
    except Exception:
        return ([{"key": "white", "name": "白色 · 明亮通透"}], "white")


def _ensure_default_bottle(db, t):
    """封面默认用「商品库主图」：任务的酒主体图为空时，自动把商品库主图复制进工作区当参考图。

    · 只补空、不覆盖（用户自己传过 / 选过的图不动）
    · 任务没关联商品、或商品没有主图 → 原样返回，界面照旧提示上传
    · 补完顺手把来源锁上（成品 tab 顶部会显示这张图的文件名）
    返回最新的 brief。"""
    brief = get_brief(db, t["id"])
    bottle = (brief.get("bottle_image") or "").strip()
    if bottle and os.path.exists(bottle):
        return brief
    pid = t["product_id"] or 0
    if not pid:
        return brief
    row = product_row(pid)
    hit = next((i for i in product_images(row or {}) if i["key"] == "main"), None)
    if not hit:
        return brief
    info, err = store_image(db, t, _PathFile(hit["path"]), "bottle")
    if err or not info:
        return brief
    brief = save_brief(db, t["id"], {"bottle_image": info["path"]})
    try:
        brief_to_json_file(t, brief)
    except Exception:                                  # noqa: BLE001 - 纯冗余落盘，失败不影响出图
        pass
    if not _read_scene_source(t):
        _write_scene_source(t, {"kind": "product", "name": hit["file"], "path": info["path"],
                                "in_workspace": True,
                                "at": datetime.now().isoformat(timespec="seconds")})
    print(f"[scene] {t['content_id']} 酒主体图为空 → 默认用商品库主图 {hit['file']}")
    return brief


def _scene_options(db, t):
    brief = _ensure_default_bottle(db, t)          # 默认用商品库主图（只补空）
    bottle = (brief.get("bottle_image") or "").strip()
    payload = _scene_content_payload(t, brief)
    exists = bool(bottle and os.path.exists(bottle))
    # 酒款主图 = 提交给 ImgAPI 的那张参考图：这里把它当参数展示出来（缩略图 + 文件名 + 大小）
    bottle_url, bottle_size = "", 0
    if exists:
        try:
            bottle_size = os.path.getsize(bottle)
        except OSError:
            bottle_size = 0
        row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='image' AND image_path=?",
                         (t["id"], bottle)).fetchone()
        if row:
            bottle_url = f"/api/image/{row['id']}"
    return {
        "kinds": [{"key": k, "label": v} for k, v in SCENE_KINDS],
        "cameras": [{"key": k, "label": v} for k, v in SCENE_CAMERAS],
        "presets": SCENE_PRESETS,
        "tones": _scene_tones()[0],
        "default_tone": _scene_tones()[1],
        "has_bottle": exists,
        "bottle": os.path.relpath(bottle, t["workspace"]) if bottle else "",
        "bottle_name": os.path.basename(bottle) if bottle else "",
        "bottle_url": bottle_url,
        "bottle_size": bottle_size,
        # 本模式固定只送 1 张参考图；gpt-image-2.5-flare 的参考图上限
        "ref_max": 12,
        "content": payload,
    }


def _scene_run(cmd, cwd=None, timeout=900):
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out


def _scene_paid_per_attempt(kind):
    """该场景模板是否「每次尝试都真实扣费」（ImgAPI 通道）。

    Qwen 通道失败重跑只是本地耗时；ImgAPI 每次 submit 都是一次真实付费调用，
    而且重跑会产生第二个任务 ID，违反「一个任务只提交一次」。所以对这类模板
    必须禁用一切自动重试。
    """
    try:
        with open(os.path.join(SCENE_BASE, "scenes", f"{kind}.json"), encoding="utf-8") as f:
            return (json.load(f).get("provider") or "qwen").strip() == "imgapi"
    except Exception:
        return False


def _scene_register(conn, t, paths, variant="final", note="实拍场景封面"):
    """把产物登记成 materials（和普通出图一样，之后可在「封面创作」里设为正式版本）。"""
    added = scan_workspace(conn, get_task(conn, t["id"]))
    conn.executemany("UPDATE materials SET variant=? WHERE task_id=? AND kind='image' AND image_path=?",
                     [(variant, t["id"], p) for p in paths])
    conn.commit()
    results = []
    for p in paths:
        row = conn.execute("SELECT * FROM materials WHERE task_id=? AND image_path=? AND kind='image'",
                           (t["id"], p)).fetchone()
        results.append({"path": p, "rel_path": os.path.relpath(p, t["workspace"]),
                        "material_id": row["id"] if row else None,
                        "image_url": f"/api/image/{row['id']}" if row else None})
    return results, added


def _run_scene_cover(job_id, tid, opts):
    conn = None
    job = SCENE_JOBS.setdefault(job_id, {})
    try:
        conn = new_conn()
        t = dict(get_task(conn, tid))
        brief = _ensure_default_bottle(conn, get_task(conn, tid))   # 默认用商品库主图（只补空）
        bottle = (brief.get("bottle_image") or "").strip()
        if not bottle or not os.path.exists(bottle):
            job.update({"status": "error", "message": "物料为空：请先在「封面创作」里上传酒主体图，或先给任务关联商品库商品（会用它的主图）"})
            return
        content = _scene_content_payload(t, brief)
        if not content["title_lines"]:
            job.update({"status": "error", "message": "物料为空：请先填主标题"})
            return

        _, _, renders = ws_dirs(t)
        os.makedirs(renders, exist_ok=True)
        stamp = datetime.now().strftime("%H%M%S")
        work = os.path.join(t["workspace"], ".scenecover")
        os.makedirs(work, exist_ok=True)
        cpath = os.path.join(work, "content.json")
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(content, f, ensure_ascii=False, indent=2)

        kind = opts.get("kind") or "cream-stone"
        camera = opts.get("camera") or "wallL"
        mode = "final" if opts.get("mode") == "final" else "draft"
        preset = opts.get("preset") if opts.get("preset") in SCENE_PRESETS else "studio-white"
        accent = opts.get("accent", "label")
        try:
            zoom = float(opts.get("zoom") or 1.14)
        except (TypeError, ValueError):
            zoom = 1.14
        zoom = max(1.0, min(zoom, 1.35))
        seed = opts.get("seed")
        # 勾选「跳过文字生成」时只出底图：不取色、不叠字、不导出图层
        skip_text = str(opts.get("skip_text", "")).lower() in ("1", "true", "yes", "on")
        tone = (opts.get("tone") or "").strip()          # 主色调：white | grey | wood | greyblack

        scene_png = os.path.join(renders, f"{t['content_id']}-scene-{stamp}.png")
        cover_png = os.path.join(renders, f"{t['content_id']}-scenecover-{stamp}.png")
        colors_json = os.path.join(work, "colors.json")
        py = os.environ.get("PYTHON", "python3")

        job.update({"status": "running", "stage": "scene", "message": "① 生成实拍场景底图（I2I 绑瓶）…",
                    "content": content, "started": time.time()})

        auto_fit = str(opts.get("auto_fit", "1")).lower() not in ("0", "false", "no", "")
        # final 单张要 5–8 分钟，重试次数砍到 2，避免一次生成拖到 20 分钟
        max_tries = (2 if mode == "final" else 3) if auto_fit else 1
        # ImgAPI 通道每次尝试都是一次真实付费提交、且会产生新任务 ID：一律只跑一次
        paid_per_attempt = _scene_paid_per_attempt(kind)
        inner_tries = GEN_MAX_ATTEMPTS
        if paid_per_attempt:
            max_tries = 1
            inner_tries = 1
            job.update({"message": "① 生成实拍场景底图（ImgAPI 单次提交：失败只按任务 ID 查询，不自动重跑）…"})
        best = None          # {"scene":..., "probe":..., "zoom":..., "focus":..., "score":...}
        last_err = ""
        for attempt in range(1, max_tries + 1):
            scene_png = os.path.join(renders, f"{t['content_id']}-scene-{stamp}-{attempt}.png")
            cmd = [py, SCENE_SCRIPTS["scene"], "--content", cpath, "--scene", kind,
                   "--camera", camera, "--mode", mode, "--out", scene_png]
            if tone:
                cmd += ["--tone", tone]
            if str(seed or "").strip().isdigit():
                cmd += ["--seed", str(int(seed) + attempt - 1)]
            else:
                cmd += ["--seed", str(random.randint(100000, 999999) + attempt)]
            err = ""
            for inner in range(1, inner_tries + 1):
                rc, err = _scene_run(cmd, cwd=SCENE_BASE)
                if os.path.exists(scene_png):
                    break
                if inner < inner_tries and _transient(err):
                    time.sleep(GEN_RETRY_DELAY * inner)
                    continue
                break
            if not os.path.exists(scene_png):
                last_err = err or "场景图生成失败"
                continue
            scene_png = fix_image_ext(scene_png)

            # 量一遍：文字区会不会被主体闯进来 + 主体有没有被裁到边上
            probe = None
            if auto_fit:
                rc, pout = _scene_run([py, SCENE_SCRIPTS["render"], "--content", cpath,
                                       "--preset", preset, "--scene", scene_png, "--probe-scene"],
                                      cwd=SCENE_BASE, timeout=600)
                try:
                    probe = json.loads(pout[pout.index("{"):pout.rindex("}") + 1])
                except Exception:
                    probe = None
            b = (probe or {}).get("best") or {}
            score = round(float(b.get("busy", 0)) + float(b.get("edge", 0)), 4)
            cand = {"scene": scene_png, "probe": probe, "zoom": b.get("zoom", zoom),
                    "focus": b.get("focus", [0.5, 0.52]), "score": score, "attempt": attempt}
            if best is None or cand["score"] < best["score"]:
                best = cand
            job.update({"stage": "scene", "attempt": attempt,
                        "message": f"① 场景 {attempt}/{max_tries}：文字区侵入 {b.get('busy', '—')}、"
                                   f"边缘裁切 {b.get('edge', '—')}"})
            if auto_fit and score <= 0.02:
                break

        if not best:
            job.update({"status": "error", "stage": "scene", "message": last_err or "场景图生成失败",
                        "stderr": (last_err or "")[-1200:]})
            return
        scene_png, probe = best["scene"], best["probe"]
        zoom_used, focus_used = best["zoom"], best["focus"]
        job.update({"scene": scene_png, "scene_attempts": best["attempt"],
                    "auto_fit": {"zoom": zoom_used, "focus": focus_used, "score": best["score"],
                                 "probe_best": (probe or {}).get("best")}})

        # ①b 跳过文字生成：只产出底图，直接登记并结束（不取色、不叠字、不导出图层）
        if skip_text:
            results, added = _scene_register(conn, t, [scene_png])
            row = results[0]
            job.update({"status": "done", "stage": "done", "skip_text": True,
                        "message": "已跳过文字生成：只产出底图（酒款＋风味物质）",
                        "scene": scene_png, "cover": "", "output": scene_png,
                        "rel_path": row["rel_path"], "material_id": row["material_id"],
                        "image_url": row["image_url"], "images": results, "registered": added,
                        "content": content, "auto_fit": job.get("auto_fit"),
                        "elapsed": round(time.time() - job.get("started", time.time()), 1)})
            return

        # ② 从酒标取修饰条颜色
        job.update({"stage": "palette", "message": "② 从酒标提取修饰条颜色…"})
        cmd = [py, SCENE_SCRIPTS["palette"], "--bottle", bottle, "--content", cpath,
               "--out", colors_json]
        rc, perr = _scene_run(cmd, cwd=SCENE_BASE, timeout=300)
        palette_note = ""
        if os.path.exists(colors_json):
            try:
                cj = json.load(open(colors_json, encoding="utf-8"))
                palette_note = (f"accent={cj.get('accent')}（白底对比度 {cj.get('accent_contrast_on_white')}:1）")
            except Exception:
                pass

        # ③ 叠字排版
        job.update({"stage": "compose", "message": "③ 套锁定排版叠字…", "palette": palette_note})
        cmd = [py, SCENE_SCRIPTS["render"], "--content", cpath, "--preset", preset,
               "--out", cover_png]
        if os.path.exists(colors_json):
            cmd += ["--colors", colors_json]
        if accent == "label":
            cmd += ["--accent-from-label"]
        # 右下角 CTA 箭头、文字层风味词列表：一律不出现（模板默认关闭，页面也不再给开关）
        if kind != "cream-stone-empty":
            cmd += ["--scene", scene_png,
                    "--scene-zoom", str(zoom_used if auto_fit else zoom),
                    "--scene-focus", f"{focus_used[0]},{focus_used[1]}"]
        else:
            cmd += ["--bottle-on-scene"]
        rc, rerr = _scene_run(cmd, cwd=SCENE_BASE)
        if not os.path.exists(cover_png):
            job.update({"status": "error", "stage": "compose", "message": "叠字失败",
                        "scene": scene_png, "stderr": (rerr or "")[-1200:]})
            return
        cover_png = fix_image_ext(cover_png)

        # ③b 导出图层：底图(超大冗余) + 文字(透明) + 参考线 + layer.json，供"整景平移"微调
        layers = None
        try:
            layers_dir = os.path.join(renders, f"{os.path.splitext(os.path.basename(cover_png))[0]}.layers")
            cmd = [py, SCENE_SCRIPTS["render"], "--content", cpath, "--preset", preset,
                   "--scene", scene_png, "--layers-out", layers_dir,
                   "--layer-meta", json.dumps({"kind": kind, "camera": camera, "accent": accent, "tone": tone},
                                               ensure_ascii=False)]
            if os.path.exists(colors_json):
                cmd += ["--colors", colors_json]
            if accent == "label":
                cmd += ["--accent-from-label"]
            rc, lerr = _scene_run(cmd, cwd=SCENE_BASE)
            layers = _layers_payload(t, layers_dir)
        except Exception as e:
            layers = {"error": str(e)}

        report = None
        rp = os.path.splitext(cover_png)[0] + ".report.json"
        if os.path.exists(rp):
            try:
                report = json.load(open(rp, encoding="utf-8"))
            except Exception:
                report = None

        results, added = _scene_register(conn, t, [scene_png, cover_png])
        cover_row = [r for r in results if r["rel_path"].endswith(cover_png.split("/")[-1])]
        cover_row = cover_row[0] if cover_row else results[-1]
        job.update({"status": "done", "stage": "done", "message": "完成",
                    "scene": scene_png, "cover": cover_png,
                    "output": cover_png, "rel_path": cover_row["rel_path"],
                    "material_id": cover_row["material_id"], "image_url": cover_row["image_url"],
                    "images": results, "registered": added, "report": report,
                    "layers": layers,
                    "content": content, "elapsed": round(time.time() - job.get("started", time.time()), 1)})
    except subprocess.TimeoutExpired:
        job.update({"status": "error", "message": "超时（>900s）"})
    except Exception as e:
        job.update({"status": "error", "message": str(e)})
    finally:
        if conn:
            conn.close()


@app.route("/api/tasks/<int:tid>/scene/options")
def api_scene_options(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    return jsonify({**_scene_options(db, t), "locked_source": _read_scene_source(t)})


def _layers_payload(t, layers_dir):
    """把一个 .layers 目录转成前端要用的信息（空/无效返回 None）。"""
    lj = os.path.join(layers_dir, "layer.json")
    if not os.path.exists(lj):
        return None
    try:
        meta = json.load(open(lj, encoding="utf-8"))
    except Exception:
        return None
    base = os.path.basename(layers_dir)
    return {"dir": layers_dir, "rel_dir": os.path.relpath(layers_dir, t["workspace"]),
            "canvas": meta.get("canvas", {"width": 1080, "height": 1428}),
            "slack": meta.get("slack", {}), "defaults": meta.get("defaults", {}),
            "zoom": meta.get("zoom", {"min": 0.6, "max": 1.4}), "bg_blur": meta.get("bg_blur", 12),
            "text_bbox": meta.get("text_bbox", {}),
            "flavor": meta.get("flavor", {}),
            "flavor_url": (f"/layers/{t['id']}/{base}/flavor.png"
                           if os.path.exists(os.path.join(layers_dir, "flavor.png")) else ""),
            "text_zoom": meta.get("text_zoom", {"min": 0.5, "max": 1.8}),
            "text_shift_pct": meta.get("text_shift_pct", 25),
            "text_defaults": meta.get("text_defaults", {"dx": 0, "dy": 0, "zoom": 1.0}),
            "plate_size": (meta.get("plate") or {}).get("size", []),
            "plate": f"/layers/{t['id']}/{base}/plate.png",
            "text": f"/layers/{t['id']}/{base}/text.png",
            "guide": f"/layers/{t['id']}/{base}/guide.png",
            "final": f"/layers/{t['id']}/{base}/final.png",
            "mtime": os.path.getmtime(lj)}


def _newest_layers(t):
    """找该任务最新的图层包（供刷新后恢复微调面板）。"""
    _, _, renders = ws_dirs(t)
    best = None
    try:
        for name in os.listdir(renders):
            if not name.endswith(".layers"):
                continue
            p = os.path.join(renders, name)
            pay = _layers_payload(t, p)
            if pay and (best is None or pay["mtime"] > best["mtime"]):
                best = pay
    except OSError:
        return None
    return best


def _layer_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _derive_package(t, pkg, tag):
    """复制一个图层包（各图层文件保留原 mtime）→ 新包；只在新包里改要重出的那一层。

    这样「重出」不会覆盖历史：该层在列表里多出一条，而没被改的层因为 mtime/大小相同会被去重掉。
    """
    _, _, renders = ws_dirs(t)
    base = os.path.basename(pkg)
    stem = base[:-7] if base.endswith(".layers") else base
    stamp = datetime.now().strftime("%H%M%S")
    new = os.path.join(renders, f"{stem}-{tag}-{stamp}.layers")
    shutil.copytree(pkg, new, copy_function=shutil.copy2)     # copy2 = 保留 mtime
    try:
        lj = os.path.join(new, "layer.json")
        m = json.load(open(lj, encoding="utf-8"))
        m["derivedFrom"] = base
        m["derivedTag"] = tag
        json.dump(m, open(lj, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception:
        pass
    return new


def _drop_package_flavor(pkg, kind=None):
    """把派生包切成「统一模式」：记录新 kind，并移除遗留的独立风味层。

    统一模式（cream-stone-unified）的底图里已经包含风味物质；若该包还带着旧的
    flavor.png，前端 scLoadLayers 在包内有风味层时会自动把它叠上来（selFlavor），
    合成后风味会出现两份。返回被删掉的文件名列表。
    """
    dropped = []
    lj = os.path.join(pkg, "layer.json")
    try:
        m = json.load(open(lj, encoding="utf-8"))
        if kind:
            m["kind"] = kind
        if m.pop("flavor", None):
            dropped.append("flavor(meta)")
        json.dump(m, open(lj, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception:
        pass
    for name in ("flavor.png", "flavor.prompt.txt"):
        p = os.path.join(pkg, name)
        if os.path.exists(p):
            try:
                os.remove(p)
                dropped.append(name)
            except OSError:
                pass
    return dropped


def _scene_library(t):
    """扫工作区里的 *.layers，返回可选的"底图"和"文字层"列表（新的在前）。"""
    _, _, renders = ws_dirs(t)
    plates, texts, flavors = [], [], []
    try:
        names = [n for n in os.listdir(renders) if n.endswith(".layers")]
    except OSError:
        names = []
    for name in names:
        d = os.path.join(renders, name)
        pay = _layers_payload(t, d)
        if not pay:
            continue
        lj = json.load(open(os.path.join(d, "layer.json"), encoding="utf-8"))
        common = {"rel_dir": pay["rel_dir"], "createdAt": lj.get("createdAt", ""),
                  "derivedTag": lj.get("derivedTag", ""), "derivedFrom": lj.get("derivedFrom", ""),
                  "preset": lj.get("preset", ""), "kind": lj.get("kind", ""),
                  "camera": lj.get("camera", ""), "accent": lj.get("accent", ""),
                  "canvas": pay["canvas"], "slack": pay["slack"],
                  "zoom": pay.get("zoom"), "bg_blur": pay.get("bg_blur"),
                  "text_bbox": pay.get("text_bbox", {}),
                  "flavor": pay.get("flavor", {}), "flavor_url": pay.get("flavor_url", ""),
                  "text_zoom": pay.get("text_zoom"), "text_shift_pct": pay.get("text_shift_pct", 25),
                  "text_defaults": pay.get("text_defaults", {"dx": 0, "dy": 0, "zoom": 1.0}),
                  "plate_size": pay.get("plate_size", []), "mtime": pay["mtime"]}
        def mt(name):
            return _layer_mtime(os.path.join(d, name))

        plates.append(dict(common, url=pay["plate"], mtime=mt("plate.png"),
                           layer_size=os.path.getsize(os.path.join(d, "plate.png"))
                           if os.path.exists(os.path.join(d, "plate.png")) else 0))
        texts.append(dict(common, url=pay["text"], mtime=mt("text.png"),
                          layer_size=os.path.getsize(os.path.join(d, "text.png"))
                          if os.path.exists(os.path.join(d, "text.png")) else 0))
        if pay.get("flavor_url"):
            flavors.append(dict(common, url=pay["flavor_url"], mtime=mt("flavor.png"),
                                layer_size=os.path.getsize(os.path.join(d, "flavor.png"))))
    def dedupe(rows):
        """同一张图（mtime+大小都一样，如复制出来的包）只留最新那一条。"""
        seen, out = set(), []
        for r in sorted(rows, key=lambda x: x["mtime"], reverse=True):
            key = (round(r["mtime"], 3), r.get("layer_size", 0))
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    plates, texts, flavors = dedupe(plates), dedupe(texts), dedupe(flavors)
    return {"plates": plates, "texts": texts, "flavors": flavors,
            "total": len(plates)}


@app.route("/layers/<int:tid>/<path:subpath>")
def api_layers_file(tid, subpath):
    """服务工作区里的图层文件（plate.png / text.png / guide.png / final.png），带路径越界保护。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    _, _, renders = ws_dirs(t)
    target = os.path.abspath(os.path.join(renders, subpath))
    if not inside(renders, target) or not os.path.isfile(target):
        abort(404)
    resp = send_file(target)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/tasks/<int:tid>/scene/apply", methods=["POST"])
def api_scene_apply(tid):
    """按"整景平移"参数重新合成封面：底图平移/缩放 + 文字层叠加。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    if not rel_dir:
        return jsonify({"error": "缺少图层目录"}), 400
    _, _, renders = ws_dirs(t)
    # rel_dir 是相对"工作区"的路径（如 renders/xxx.layers）
    layers_dir = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    if not inside(renders, layers_dir) or not os.path.exists(os.path.join(layers_dir, "layer.json")):
        return jsonify({"error": "图层目录不存在或不是图层包"}), 400
    try:
        dx = float(data.get("dx", 0))
        dy = float(data.get("dy", 0))
        zoom = float(data.get("zoom", 1.0))
    except (TypeError, ValueError):
        return jsonify({"error": "参数不是数字"}), 400
    stamp = datetime.now().strftime("%H%M%S")
    out_png = os.path.join(renders, f"{t['content_id']}-scenecover-{stamp}.png")
    try:
        tdx = float(data.get("text_dx", 0)); tdy = float(data.get("text_dy", 0))
        tzoom = float(data.get("text_zoom", 1.0))
    except (TypeError, ValueError):
        tdx = tdy = 0.0; tzoom = 1.0
    cmd = [os.environ.get("PYTHON", "python3"), SCENE_SCRIPTS["render"],
           "--from-layers", layers_dir, "--plate-dx", str(dx), "--plate-dy", str(dy),
           "--plate-zoom", str(zoom), "--text-dx", str(tdx), "--text-dy", str(tdy),
           "--text-zoom", str(tzoom), "--out", out_png]
    rc, out = _scene_run(cmd, cwd=SCENE_BASE)
    if not os.path.exists(out_png):
        return jsonify({"error": "合成失败", "stderr": (out or "")[-800:]}), 500
    out_png = fix_image_ext(out_png)
    results, added = _scene_register(db, t, [out_png])
    first = results[0]
    return jsonify({"ok": True, "output": out_png, "rel_path": first["rel_path"],
                    "material_id": first["material_id"], "image_url": first["image_url"],
                    "transform": {"dx": dx, "dy": dy, "zoom": zoom}, "stdout": (out or "")[-200:]})


def _layers_dir_size(d):
    total = 0
    for root, _dirs, files in os.walk(d):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _delete_layers_package(db, t, rel_dir):
    """删掉一个图层包目录：同时清掉指向它的素材行；若正式封面在里面就一并清空。"""
    _, _, renders = ws_dirs(t)
    d = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    if not inside(renders, d) or not os.path.isdir(d) or not os.path.basename(d).endswith(".layers"):
        return None, "只能删除工作区 renders/ 下的 *.layers 目录"
    size = _layers_dir_size(d)
    prefix = d + os.sep
    rows = db.execute("SELECT id, image_path FROM materials WHERE task_id=? AND kind='image'",
                      (t["id"],)).fetchall()
    hit_ids = [r["id"] for r in rows if os.path.abspath(r["image_path"] or "").startswith(prefix)]
    cover_cleared = False
    if hit_ids:
        if t["image_material_id"] in hit_ids:
            db.execute("UPDATE tasks SET image_material_id=0 WHERE id=?", (t["id"],))
            cover_cleared = True
        db.executemany("DELETE FROM materials WHERE id=?", [(i,) for i in hit_ids])
        db.commit()
    shutil.rmtree(d, ignore_errors=True)
    return {"deleted": os.path.basename(d), "freed_bytes": size,
            "materials_removed": len(hit_ids), "cover_cleared": cover_cleared}, None


@app.route("/api/tasks/<int:tid>/scene/layers/delete", methods=["POST"])
def api_scene_layers_delete(tid):
    """删除一个图层包（底图 + 文字层 + 参考线 + final 一起删）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    if not rel_dir:
        return jsonify({"error": "缺少图层目录"}), 400
    info, err = _delete_layers_package(db, t, rel_dir)
    if err:
        return jsonify({"error": err}), 400
    info["ok"] = True
    info["library"] = _scene_library(t)
    return jsonify(info)


@app.route("/api/tasks/<int:tid>/scene/layers/prune", methods=["POST"])
def api_scene_layers_prune(tid):
    """清理旧图层包：保留最近 keep 个 + 含正式封面的那个。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    try:
        keep = max(1, min(int(data.get("keep", 3)), 50))
    except (TypeError, ValueError):
        keep = 3
    lib = _scene_library(t)
    plates = lib["plates"]
    _, _, renders = ws_dirs(t)
    cover_dir = ""
    if t["image_material_id"]:
        row = db.execute("SELECT image_path FROM materials WHERE id=? AND task_id=?",
                         (t["image_material_id"], t["id"])).fetchone()
        if row and row["image_path"]:
            cover_dir = os.path.dirname(os.path.abspath(row["image_path"])) + os.sep
    removed, freed = [], 0
    for idx, item in enumerate(plates):
        d = os.path.abspath(os.path.join(t["workspace"], item["rel_dir"]))
        if idx < keep or (cover_dir and d + os.sep == cover_dir):
            continue
        info, err = _delete_layers_package(db, t, item["rel_dir"])
        if info:
            removed.append(info["deleted"])
            freed += info["freed_bytes"]
    return jsonify({"ok": True, "keep": keep, "removed": removed, "freed_bytes": freed,
                    "library": _scene_library(t)})


@app.route("/api/tasks/<int:tid>/scene/flavor", methods=["POST"])
def api_scene_flavor(tid):
    """给某个图层包生成"风味表达层"：浅色小碟 + 本款风味物，抠白底后放进画布尺寸的透明层。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    if not rel_dir:
        return jsonify({"error": "缺少图层目录"}), 400
    _, _, renders = ws_dirs(t)
    pkg = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    if not inside(renders, pkg) or not os.path.exists(os.path.join(pkg, "layer.json")):
        return jsonify({"error": "图层包不存在"}), 400

    err = _scene_save_fields(db, t, data)         # 面板上改过的风味词先落库，再用它生成
    if err:
        return jsonify({"error": f"字段保存失败：{err}"}), 400
    brief = get_brief(db, tid)
    content = _scene_content_payload(t, brief)
    if not content.get("flavors"):
        return jsonify({"error": "物料里没有风味词，先补 flavor_words"}), 400
    work = os.path.join(t["workspace"], ".scenecover")
    os.makedirs(work, exist_ok=True)
    cpath = os.path.join(work, "content.json")
    with open(cpath, "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False, indent=2)

    mode = "final" if data.get("mode") == "final" else "draft"
    py = os.environ.get("PYTHON", "python3")
    script = os.path.join(SCENE_BASE, "make_flavor.py")
    if not os.path.exists(script):
        return jsonify({"error": f"缺少脚本：{script}"}), 500
    style = (data.get("style") or "cluster").strip()
    if style not in ("cluster", "dish"):
        style = "cluster"
    pkg = _derive_package(t, pkg, "flavor")        # 新包：每次生成都留一版
    cmd = [py, script, "--content", cpath, "--package", pkg, "--mode", mode, "--style", style]
    if str(data.get("seed") or "").strip().isdigit():
        cmd += ["--seed", str(int(data["seed"]))]
    rc, out = _scene_run(cmd, cwd=SCENE_BASE, timeout=900)
    if not os.path.exists(os.path.join(pkg, "flavor.png")):
        return jsonify({"error": "风味层生成失败", "stderr": (out or "")[-800:]}), 500
    try:
        meta = json.load(open(os.path.join(pkg, "layer.json"), encoding="utf-8"))
    except Exception as e:
        return jsonify({"error": f"读取 layer.json 失败：{e}"}), 500
    base = os.path.basename(pkg)
    return jsonify({"ok": True, "dir": os.path.relpath(pkg, t["workspace"]),
                    "flavor": meta.get("flavor", {}),
                    "url": f"/layers/{tid}/{base}/flavor.png",
                    "stdout": (out or "")[-300:]})



@app.route("/api/tasks/<int:tid>/scene/relayer", methods=["POST"])
def api_scene_relayer(tid):
    """只重出某一个图层：文字层（改了标题/副标题/小字/风味词开关）或底图层（酒款场景重拍）。

    其它图层（另一层 + 风味层）与图层包里的状态全部保留。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    layer = (data.get("layer") or "text").strip()
    if layer not in ("text", "plate"):
        return jsonify({"error": "layer 只能是 text / plate"}), 400
    if not rel_dir:
        return jsonify({"error": "缺图层包目录"}), 400
    _, _, renders = ws_dirs(t)
    pkg = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    if not inside(renders, pkg) or not os.path.exists(os.path.join(pkg, "layer.json")):
        return jsonify({"error": "图层包不存在"}), 400
    try:
        meta = json.load(open(os.path.join(pkg, "layer.json"), encoding="utf-8"))
    except Exception as e:
        return jsonify({"error": f"读取 layer.json 失败：{e}"}), 400

    # 文字层：改过的字段先落库，再用最新字段重排
    if layer == "text":
        err = _scene_save_fields(db, t, data)
        if err:
            return jsonify({"error": f"字段保存失败：{err}"}), 400
        brief = get_brief(db, tid)
        content = _scene_content_payload(t, brief)
        if not content["title_lines"]:
            return jsonify({"error": "物料为空：请先填主标题"}), 400
        work = os.path.join(t["workspace"], ".scenecover")
        os.makedirs(work, exist_ok=True)
        cpath = os.path.join(work, "content.json")
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(content, f, ensure_ascii=False, indent=2)
        preset = meta.get("preset") or "studio-white"
        pkg = _derive_package(t, pkg, "text")      # 新包：历史保留
        cmd = [os.environ.get("PYTHON", "python3"), SCENE_SCRIPTS["render"],
               "--refresh-text", pkg, "--content", cpath, "--preset", preset]
        colors_json = os.path.join(work, "colors.json")
        if os.path.exists(colors_json):
            cmd += ["--colors", colors_json]
        if (meta.get("accent") or "label") == "label":
            cmd += ["--accent-from-label"]
        rc, out = _scene_run(cmd, cwd=SCENE_BASE, timeout=600)
        if rc != 0 and "文字层已重出" not in (out or ""):
            return jsonify({"error": "文字层重出失败", "stderr": (out or "")[-800:]}), 500
        return jsonify({"ok": True, "layer": "text", "dir": rel_dir,
                        "new_dir": os.path.relpath(pkg, t["workspace"]),
                        "text": f"/layers/{tid}/{os.path.basename(pkg)}/text.png?v={int(time.time())}",
                        "layers": _layers_payload(t, pkg), "stdout": (out or "")[-300:]})

    # 底图层：按图层包记录的 kind/camera 重拍一张场景，再重出 plate.png
    err = _scene_save_fields(db, t, data)
    if err:
        return jsonify({"error": f"字段保存失败：{err}"}), 400
    brief = _ensure_default_bottle(db, t)              # 默认用商品库主图（只补空）
    bottle = (brief.get("bottle_image") or "").strip()
    if not bottle or not os.path.exists(bottle):
        return jsonify({"error": "物料为空：请先在「封面创作」上传酒主体图，或先给任务关联商品库商品（会用它的主图）"}), 400
    work = os.path.join(t["workspace"], ".scenecover")
    os.makedirs(work, exist_ok=True)
    cpath = os.path.join(work, "content.json")
    with open(cpath, "w", encoding="utf-8") as f:
        json.dump(_scene_content_payload(t, brief), f, ensure_ascii=False, indent=2)
    # 显式传入的 kind 优先（新按钮固定用统一模式）；没传时沿用该包记录的类型，
    # 以保持「重新生成底图」对历史图层包的原有行为不变。
    kind = (data.get("kind") or "").strip() or meta.get("kind") or "cream-stone"
    camera = data.get("camera") or meta.get("camera") or "wallL"
    tone = (data.get("tone") or "").strip() or (meta.get("tone") or "")
    mode = "final" if data.get("mode") == "final" else "draft"
    seed = str(data.get("seed") or "").strip()
    stamp = datetime.now().strftime("%H%M%S")
    scene_png = os.path.join(renders, f"{t['content_id']}-scene-{stamp}-1.png")
    py = os.environ.get("PYTHON", "python3")
    cmd = [py, SCENE_SCRIPTS["scene"], "--content", cpath, "--scene", kind,
           "--camera", camera, "--mode", mode, "--out", scene_png,
           "--seed", seed if seed.isdigit() else str(random.randint(100000, 999999))]
    if tone:
        cmd += ["--tone", tone]
    rc, out = _scene_run(cmd, cwd=SCENE_BASE, timeout=900)
    if not os.path.exists(scene_png):
        return jsonify({"error": "场景重拍失败", "stderr": (out or "")[-800:]}), 500
    scene_png = fix_image_ext(scene_png)
    pkg = _derive_package(t, pkg, "plate")         # 新包：历史保留
    if tone:                                        # 让新包记住这次用的色调，下次重拍沿用
        try:
            _lj = os.path.join(pkg, "layer.json")
            _m = json.load(open(_lj, encoding="utf-8"))
            _m["tone"] = tone
            json.dump(_m, open(_lj, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        except Exception:
            pass
    dropped = []
    if str(data.get("drop_flavor", "")).lower() in ("1", "true", "yes", "on"):
        # 统一模式的底图里已含风味物质：必须丢掉该包遗留的独立风味层，
        # 否则前端 scLoadLayers 会自动把它叠上来，风味出现两份。
        dropped = _drop_package_flavor(pkg, kind)
    cmd = [py, SCENE_SCRIPTS["render"], "--refresh-plate", pkg, "--scene", scene_png]
    rc2, out2 = _scene_run(cmd, cwd=SCENE_BASE, timeout=600)
    if rc2 != 0 and "底图已重出" not in (out2 or ""):
        return jsonify({"error": "底图重出失败", "stderr": (out2 or "")[-800:]}), 500
    _scene_register(db, t, [scene_png])
    return jsonify({"ok": True, "layer": "plate", "dir": rel_dir, "scene": scene_png,
                    "kind": kind, "dropped_flavor": dropped,
                    "new_dir": os.path.relpath(pkg, t["workspace"]),
                    "layers": _layers_payload(t, pkg), "stdout": (out2 or "")[-300:]})


@app.route("/api/tasks/<int:tid>/scene/library")
def api_scene_library(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    return jsonify(_scene_library(t))


@app.route("/api/tasks/<int:tid>/scene/plate-upload", methods=["POST"])
def api_scene_plate_upload(tid):
    """上传自己的图当底图（入库）。

    和「生成实拍场景封面」的区别：底图由你提供（照片 / 截图 / 别处生成的场景图都行），
    这里只负责把它变成一个完整的图层包：plate.png（画布 1.34× 冗余）+ 文字层 + 参考线 + layer.json，
    落进本任务的 renders/，之后就能在「图层选择」里选中、平移缩放、叠字合成。
    表单字段：file（必填）；preset / accent / tone 可选（默认跟界面当前一致）。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "缺少上传文件"}), 400
    brief = get_brief(db, tid)
    content = _scene_content_payload(t, brief)
    if not content.get("title_lines"):
        return jsonify({"error": "物料为空：请先填主标题（文字层要按它排）"}), 400

    _, _, renders = ws_dirs(t)
    os.makedirs(renders, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    src_png = os.path.join(renders, f"{t['content_id']}-plateupload-{stamp}.png")
    try:
        from PIL import Image as _PILImage, ImageOps as _PILImageOps
        img = _PILImageOps.exif_transpose(_PILImage.open(f.stream)).convert("RGB")
        if max(img.size) > 4000:          # 手机原图可能 8000px，先缩一下，省内存也避免超长边崩
            img.thumbnail((4000, 4000), _PILImage.LANCZOS)
        img.save(src_png, "PNG")
    except Exception as e:
        return jsonify({"error": f"图片读取失败：{e}"}), 400

    preset = (request.form.get("preset") or "").strip() or "studio-white"
    if preset not in SCENE_PRESETS:
        preset = "studio-white"
    accent = (request.form.get("accent") or "label").strip() or "label"
    tone = (request.form.get("tone") or "").strip()

    py = os.environ.get("PYTHON", "python3")
    work = os.path.join(t["workspace"], ".scenecover")
    os.makedirs(work, exist_ok=True)
    cpath = os.path.join(work, "content.json")
    with open(cpath, "w", encoding="utf-8") as fh:
        json.dump(content, fh, ensure_ascii=False, indent=2)

    layers_dir = os.path.join(renders, f"{t['content_id']}-plateupload-{stamp}.layers")
    cmd = [py, SCENE_SCRIPTS["render"], "--content", cpath, "--preset", preset,
           "--scene", src_png, "--layers-out", layers_dir,
           "--layer-meta", json.dumps({"kind": "upload", "camera": "", "accent": accent, "tone": tone},
                                      ensure_ascii=False)]
    colors_json = os.path.join(work, "colors.json")
    if os.path.exists(colors_json):
        cmd += ["--colors", colors_json]
    if accent == "label":
        cmd += ["--accent-from-label"]
    rc, out = _scene_run(cmd, cwd=SCENE_BASE)
    layers = _layers_payload(t, layers_dir)
    if not layers:
        return jsonify({"error": "图层包生成失败：" + (out or "")[-400:]}), 500
    return jsonify({"ok": True,
                    "scene": os.path.relpath(src_png, t["workspace"]),
                    "layers": layers,
                    "library": _scene_library(t),
                    "preset": preset, "accent": accent,
                    "log": (out or "")[-400:]}), 201


@app.route("/api/tasks/<int:tid>/scene/anchor", methods=["POST"])
def api_scene_anchor(tid):
    """一键定位：把文字块的左上角对到「参考线红框（安全区）」的内侧左上角。

    坐标全部从 guide.png / text.png 现算（红框位置靠像素匹配，文字块靠 alpha bbox），
    所以换缩放、换图层包、重新生成文字层之后，点一次就重新对齐，不用手调滑杆。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    if not rel_dir:
        return jsonify({"error": "缺少图层目录"}), 400
    try:
        tzoom = float(data.get("text_zoom") or 1.0)
    except (TypeError, ValueError):
        tzoom = 1.0
    tzoom = max(0.3, min(tzoom, 3.0))
    _, _, renders = ws_dirs(t)
    layers_dir = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    gpath = os.path.join(layers_dir, "guide.png")
    tpath = os.path.join(layers_dir, "text.png")
    if not inside(renders, layers_dir) or not os.path.isdir(layers_dir):
        return jsonify({"error": "图层目录不存在"}), 400
    if not (os.path.isfile(gpath) and os.path.isfile(tpath)):
        return jsonify({"error": "这个图层包缺 guide.png 或 text.png"}), 400
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return jsonify({"error": "服务端缺 Pillow，无法量红框"}), 500

    guide = Image.open(gpath).convert("RGBA")
    W, H = guide.size
    r, g, b, a = guide.split()
    red = ImageChops.multiply(                                   # 只留红框的像素（安全区 200,40,40）
        ImageChops.multiply(r.point(lambda v: 255 if v > 150 else 0),
                            g.point(lambda v: 255 if v < 100 else 0)),
        ImageChops.multiply(b.point(lambda v: 255 if v < 100 else 0),
                            a.point(lambda v: 255 if v > 40 else 0)))
    gbox = red.getbbox()
    if not gbox:
        return jsonify({"error": "参考线里没找到红框（guide.png 不是这套模板生成的？）"}), 400
    gx0, gy0, gx1, gy1 = gbox
    step_x = max(1, (gx1 - gx0) // 240)
    step_y = max(1, (gy1 - gy0) // 240)

    def row_cov(y):
        return sum(1 for x in range(gx0, gx1, step_x) if red.getpixel((x, y)) > 128) / max(1, (gx1 - gx0) // step_x)

    def col_cov(x):
        return sum(1 for y in range(gy0, gy1, step_y) if red.getpixel((x, y)) > 128) / max(1, (gy1 - gy0) // step_y)

    sy = 1
    while sy < 40 and row_cov(gy0 + sy) > 0.3:                    # 上边框几行
        sy += 1
    sx = 1
    while sx < 40 and col_cov(gx0 + sx) > 0.3:                    # 左边框几列
        sx += 1
    tgt_x, tgt_y = gx0 + sx, gy0 + sy                             # 红框内侧左上角

    text = Image.open(tpath).convert("RGBA")
    if text.size != (W, H):
        text = text.resize((W, H), Image.LANCZOS)
    tbox = text.split()[3].point(lambda v: 255 if v > 8 else 0).getbbox()
    if not tbox:
        return jsonify({"error": "文字层全透明，找不到内容"}), 400
    fcx = (tbox[0] + tbox[2]) / 2.0 / W
    fcy = (tbox[1] + tbox[3]) / 2.0 / H
    tx0 = round(fcx * W - fcx * W * tzoom)                        # 与 render_poster 同一套公式
    ty0 = round(fcy * H - fcy * H * tzoom)
    dx = (tgt_x - tbox[0] * tzoom - tx0) / W * 100.0
    dy = (tgt_y - tbox[1] * tzoom - ty0) / H * 100.0
    LIM = 25
    return jsonify({
        "ok": True, "canvas": [W, H], "text_zoom": tzoom,
        "frame": {"outer": [gx0, gy0, gx1, gy1], "stroke": [sx, sy], "inner_tl": [tgt_x, tgt_y]},
        "text_bbox": {"left": tbox[0], "top": tbox[1], "w": tbox[2] - tbox[0],
                      "h": tbox[3] - tbox[1], "cx": round(fcx, 4), "cy": round(fcy, 4)},
        "text_dx": round(max(-LIM, min(dx, LIM)), 1),
        "text_dy": round(max(-LIM, min(dy, LIM)), 1),
        "raw": {"dx": round(dx, 2), "dy": round(dy, 2)},
        "clamped": abs(dx) > LIM or abs(dy) > LIM,
    })


@app.route("/api/tasks/<int:tid>/scene/anchor-plate", methods=["POST"])
def api_scene_anchor_plate(tid):
    """一键定位：把酒瓶主体的右下角对到「参考线红框（安全区）」的内侧右下角。

    在当前底图缩放不变的前提下，只算整景平移 dx/dy（范围 ±100）。
    主体框用 detect_subject 现算，红框从 guide.png 像素匹配，换底图或改缩放后点一次即可。
    """
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_dir = (data.get("dir") or "").strip()
    if not rel_dir:
        return jsonify({"error": "缺少图层目录"}), 400
    try:
        zoom = float(data.get("zoom") or 1.0)
    except (TypeError, ValueError):
        zoom = 1.0
    zoom = max(0.6, min(zoom, 1.4))
    _, _, renders = ws_dirs(t)
    layers_dir = os.path.abspath(os.path.join(t["workspace"], rel_dir))
    gpath = os.path.join(layers_dir, "guide.png")
    ppath = os.path.join(layers_dir, "plate.png")
    if os.path.isfile(os.path.join(layers_dir, "layer.json")):
        try:
            meta = json.load(open(os.path.join(layers_dir, "layer.json"), encoding="utf-8"))
            pfile = ((meta.get("plate") or {}).get("file") or "plate.png")
            cand = os.path.join(layers_dir, pfile)
            if os.path.isfile(cand):
                ppath = cand
        except Exception:
            pass
    if not inside(renders, layers_dir) or not os.path.isdir(layers_dir):
        return jsonify({"error": "图层目录不存在"}), 400
    if not (os.path.isfile(gpath) and os.path.isfile(ppath)):
        return jsonify({"error": "这个图层包缺 guide.png 或 plate.png"}), 400
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return jsonify({"error": "服务端缺 Pillow，无法量红框"}), 500

    guide = Image.open(gpath).convert("RGBA")
    W, H = guide.size
    r, g, b, a = guide.split()
    red = ImageChops.multiply(
        ImageChops.multiply(r.point(lambda v: 255 if v > 150 else 0),
                            g.point(lambda v: 255 if v < 100 else 0)),
        ImageChops.multiply(b.point(lambda v: 255 if v < 100 else 0),
                            a.point(lambda v: 255 if v > 40 else 0)))
    gbox = red.getbbox()
    if not gbox:
        return jsonify({"error": "参考线里没找到红框（guide.png 不是这套模板生成的？）"}), 400
    gx0, gy0, gx1, gy1 = gbox
    step_x = max(1, (gx1 - gx0) // 240)
    step_y = max(1, (gy1 - gy0) // 240)

    def row_cov(y):
        return sum(1 for x in range(gx0, gx1, step_x) if red.getpixel((x, y)) > 128) / max(1, (gx1 - gx0) // step_x)

    def col_cov(x):
        return sum(1 for y in range(gy0, gy1, step_y) if red.getpixel((x, y)) > 128) / max(1, (gy1 - gy0) // step_y)

    sy = 1
    while sy < 40 and row_cov(gy0 + sy) > 0.3:
        sy += 1
    sx = 1
    while sx < 40 and col_cov(gx0 + sx) > 0.3:
        sx += 1
    sb = 1
    while sb < 40 and row_cov(gy1 - 1 - sb) > 0.3:
        sb += 1
    sr = 1
    while sr < 40 and col_cov(gx1 - 1 - sr) > 0.3:
        sr += 1
    tgt_x, tgt_y = gx1 - sr, gy1 - sb                          # 红框内侧右下角（与 getbbox 一样右/下为开区间）

    import importlib.util
    ds_path = os.path.join(SCENE_BASE, "detect_subject.py")
    if not os.path.isfile(ds_path):
        return jsonify({"error": "找不到主体检测脚本 detect_subject.py"}), 500
    spec = importlib.util.spec_from_file_location("detect_subject", ds_path)
    det = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(det)
    sub = det.detect(ppath)
    if not sub:
        return jsonify({"error": "没检测到酒瓶主体（背景太花或瓶子无色）"}), 400

    plate = Image.open(ppath)
    Pw, Ph = plate.size
    z = zoom
    pw, ph = round(Pw * z), round(Ph * z)
    br_x = (float(sub["cx"]) + float(sub["w"]) / 2.0) * Pw
    br_y = (float(sub["cy"]) + float(sub["h"]) / 2.0) * Ph
    zoom_x = pw / Pw if Pw else z
    zoom_y = ph / Ph if Ph else z

    def _solve(needed, canvas, pasted):
        denom = (canvas - pasted) / 2.0
        if abs(denom) < 0.5:
            return 0.0, True
        return 100.0 * (needed / denom - 1.0), False

    dx, frozen_x = _solve(tgt_x - br_x * zoom_x, W, pw)
    dy, frozen_y = _solve(tgt_y - br_y * zoom_y, H, ph)
    LIM = 100
    return jsonify({
        "ok": True, "canvas": [W, H], "zoom": z,
        "frame": {"outer": [gx0, gy0, gx1, gy1], "stroke": [sx, sy, sr, sb],
                  "inner_tl": [gx0 + sx, gy0 + sy], "inner_br": [tgt_x, tgt_y]},
        "subject": {"cx": sub.get("cx"), "cy": sub.get("cy"),
                    "w": sub.get("w"), "h": sub.get("h"),
                    "br": [round(br_x, 1), round(br_y, 1)],
                    "size": [Pw, Ph]},
        "dx": round(max(-LIM, min(dx, LIM)), 1),
        "dy": round(max(-LIM, min(dy, LIM)), 1),
        "raw": {"dx": round(dx, 2), "dy": round(dy, 2)},
        "clamped": abs(dx) > LIM or abs(dy) > LIM or frozen_x or frozen_y,
    })




@app.route("/api/tasks/<int:tid>/scene/compose", methods=["POST"])
def api_scene_compose(tid):
    """交叉组合：底图取 A、文字层取 B，按位移/缩放拼成最终图（每次出一张新成品）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    rel_plate = (data.get("plate") or "").strip()
    rel_text = (data.get("text") or "").strip()
    if not rel_plate or not rel_text:
        return jsonify({"error": "需要同时选底图和文字层"}), 400
    _, _, renders = ws_dirs(t)
    pdir = os.path.abspath(os.path.join(t["workspace"], rel_plate))
    tdir = os.path.abspath(os.path.join(t["workspace"], rel_text))
    for d in (pdir, tdir):
        if not inside(renders, d) or not os.path.exists(os.path.join(d, "layer.json")):
            return jsonify({"error": f"图层包不存在：{os.path.basename(d)}"}), 400
    rel_flavor = (data.get("flavor") or "").strip()   # 可空：不选则用底图包自带的风味层
    fdir = None
    if rel_flavor:
        fdir = os.path.abspath(os.path.join(t["workspace"], rel_flavor))
        if not inside(renders, fdir) or not os.path.exists(os.path.join(fdir, "flavor.png")):
            return jsonify({"error": f"风味层不存在：{os.path.basename(fdir)}"}), 400
    try:
        mp = json.load(open(os.path.join(pdir, "layer.json"), encoding="utf-8"))
        mt = json.load(open(os.path.join(tdir, "layer.json"), encoding="utf-8"))
    except Exception as e:
        return jsonify({"error": f"读取 layer.json 失败：{e}"}), 400
    if mp.get("canvas") != mt.get("canvas"):
        return jsonify({"error": f"画布尺寸不一致（{mp.get('canvas')} vs {mt.get('canvas')}），不能拼接"}), 400
    try:
        dx = float(data.get("dx", 0))
        dy = float(data.get("dy", 0))
        zoom = float(data.get("zoom", 1.0))
        tdx = float(data.get("text_dx", 0))
        tdy = float(data.get("text_dy", 0))
        tzoom = float(data.get("text_zoom", 1.0))
        fdx = float(data.get("flavor_dx", 0))
        fdy = float(data.get("flavor_dy", 0))
        fzoom = float(data.get("flavor_zoom", 1.0))
        fsquash = float(data.get("flavor_squash", 1.0))
    except (TypeError, ValueError):
        return jsonify({"error": "位移/缩放参数不是数字"}), 400

    stamp = datetime.now().strftime("%H%M%S")
    out_png = os.path.join(renders, f"{t['content_id']}-scenecover-{stamp}.png")
    cmd = [os.environ.get("PYTHON", "python3"), SCENE_SCRIPTS["render"],
           "--from-layers", pdir, "--text-from", tdir,
           "--plate-dx", str(dx), "--plate-dy", str(dy), "--plate-zoom", str(zoom),
           "--text-dx", str(tdx), "--text-dy", str(tdy), "--text-zoom", str(tzoom),
           "--flavor-dx", str(fdx), "--flavor-dy", str(fdy), "--flavor-zoom", str(fzoom),
           "--flavor-squash", str(fsquash)]
    if fdir:
        cmd += ["--flavor-from", fdir]
    cmd += ["--out", out_png]
    rc, out = _scene_run(cmd, cwd=SCENE_BASE)
    if not os.path.exists(out_png):
        return jsonify({"error": "拼接失败", "stderr": (out or "")[-800:]}), 500
    out_png = fix_image_ext(out_png)
    results, added = _scene_register(db, t, [out_png])
    first = results[0]
    transform = {"dx": dx, "dy": dy, "zoom": zoom,
                 "text_dx": tdx, "text_dy": tdy, "text_zoom": tzoom,
                 "flavor_dx": fdx, "flavor_dy": fdy, "flavor_zoom": fzoom,
                 "flavor_squash": fsquash,
                 "flavor_dir": os.path.basename(fdir) if fdir else "",
                 "plate": rel_plate, "text": rel_text}
    try:
        with open(_transform_sidecar_path(out_png), "w", encoding="utf-8") as fh:
            json.dump(transform, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass
    _write_scene_adjust(t, {
        "adj": _adj_map_from_transform(dx, dy, zoom, tdx, tdy, tzoom, fdx, fdy, fzoom, fsquash),
        "selPlate": rel_plate, "selText": rel_text, "selFlavor": rel_flavor,
        "at": int(time.time() * 1000), "transform": transform,
    })
    return jsonify({"ok": True, "output": out_png, "rel_path": first["rel_path"],
                    "material_id": first["material_id"], "image_url": first["image_url"],
                    "plate": os.path.basename(pdir), "text": os.path.basename(tdir),
                    "transform": transform,
                    "stdout": (out or "")[-300:]})


SCENE_ADJUST_FILE = "scene-adjust.json"


def _scene_adjust_path(t):
    _, _, renders = ws_dirs(t)
    return os.path.join(renders, SCENE_ADJUST_FILE)


def _read_scene_adjust(t):
    try:
        with open(_scene_adjust_path(t), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError, TypeError, KeyError):
        return None


def _write_scene_adjust(t, info):
    path = _scene_adjust_path(t)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _transform_sidecar_path(img_path):
    root, _ = os.path.splitext(img_path or "")
    return (root + ".transform.json") if root else ""


def _read_transform_sidecar(img_path):
    p = _transform_sidecar_path(img_path)
    if not p:
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _adj_map_from_transform(dx, dy, zoom, tdx, tdy, tzoom, fdx, fdy, fzoom, fsquash):
    def num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return str(v)
        if abs(f - round(f)) < 1e-9:
            return str(int(round(f)))
        return str(v)
    return {
        "#sc-dx": num(dx), "#sc-dy": num(dy),
        "#sc-plate-zoom": str(int(round(float(zoom) * 100))),
        "#sc-tdx": num(tdx), "#sc-tdy": num(tdy),
        "#sc-tzoom": str(int(round(float(tzoom) * 100))),
        "#sc-fdx": num(fdx), "#sc-fdy": num(fdy),
        "#sc-fzoom": str(int(round(float(fzoom) * 100))),
        "#sc-fsquash": str(int(round(float(fsquash) * 100))),
    }


@app.route("/api/tasks/<int:tid>/scene/adjust", methods=["GET", "PUT"])
def api_scene_adjust(tid):
    """记住封面微调参数：滑杆一改就写入工作区，刷新或下次进来还能还原。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    if request.method == "GET":
        return jsonify(_read_scene_adjust(t) or {})
    data = request.get_json(force=True, silent=True) or {}
    adj = data.get("adj")
    if adj is not None and not isinstance(adj, dict):
        return jsonify({"error": "adj 格式不对"}), 400
    payload = {
        "adj": adj or {},
        "guide": data.get("guide"),
        "selPlate": data.get("selPlate") or "",
        "selText": data.get("selText") or "",
        "selFlavor": data.get("selFlavor") or "",
        "at": data.get("at") or int(time.time() * 1000),
    }
    _write_scene_adjust(t, payload)
    return jsonify({"ok": True})


def _scene_cover_list(db, t, limit=12):
    """本任务「实拍场景」拼出来的成品封面（最新的在前，最多 limit 张）。"""
    rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='image' ORDER BY id DESC",
                      (t["id"],)).fetchall()
    out = []
    for r in rows:
        path = r["image_path"] or ""
        if "-scenecover-" not in os.path.basename(path):
            continue
        out.append({"id": r["id"], "note": r["note"] or os.path.basename(path),
                    "image_url": f"/api/image/{r['id']}",
                    "rel_path": os.path.relpath(path, t["workspace"]),
                    "is_current": (t["image_material_id"] or 0) == r["id"]})
        if len(out) >= limit:
            break
    return out


@app.route("/api/tasks/<int:tid>/scene/history")
def api_scene_history(tid):
    """本任务"实拍场景"流程生成过的图（底图 + 成品封面），按时间倒序。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='image' ORDER BY id DESC",
                      (tid,)).fetchall()
    scene, cover = [], []
    for r in rows:
        name = os.path.basename(r["image_path"] or "")
        if "-scenecover-" in name:
            kind = "cover"
        elif "-scene-" in name:
            kind = "scene"
        else:
            continue
        item = {"id": r["id"], "kind": kind, "note": r["note"] or name,
                "image_url": f"/api/image/{r['id']}",
                "rel_path": os.path.relpath(r["image_path"], t["workspace"]),
                "variant": r["variant"] or "", "mtime": os.path.getmtime(r["image_path"])
                if os.path.exists(r["image_path"]) else 0}
        if kind == "cover":
            tf = _read_transform_sidecar(r["image_path"])
            if tf:
                item["transform"] = tf
        (cover if kind == "cover" else scene).append(item)
    return jsonify({"scene": scene, "cover": cover, "total": len(scene) + len(cover),
                    "layers": _newest_layers(t),
                    "last_adjust": _read_scene_adjust(t)})


@app.route("/api/tasks/<int:tid>/scene/generate", methods=["POST"])
def api_scene_generate(tid):
    """实拍场景封面：① 生场景底 → ② 酒标取色 → ③ 锁定排版叠字（产物落工作区 renders/）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    for k, path in SCENE_SCRIPTS.items():
        if not os.path.exists(path):
            return jsonify({"error": f"未找到引擎脚本（{k}）：{path}"}), 500
    opts = request.get_json(force=True, silent=True) or {}
    err = _scene_save_fields(db, t, opts)          # 面板上改过的字段先落库
    if err:
        return jsonify({"error": f"字段保存失败：{err}"}), 400
    job_id = uuid.uuid4().hex
    SCENE_JOBS[job_id] = {"status": "queued", "task_id": tid, "task": t["id"],
                          "content_id": t["content_id"], "started": time.time()}
    threading.Thread(target=_run_scene_cover, args=(job_id, tid, opts), daemon=True).start()
    return jsonify({"job_id": job_id, "task_id": tid})


@app.route("/api/scene/job/<job_id>")
def api_scene_job(job_id):
    j = SCENE_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


SOURCE_PICK_FILE = "source-pick.json"


def _write_source_pick(t, info):
    try:
        ws = t["workspace"] or ""
    except (KeyError, IndexError, TypeError):
        return
    if not ws:
        return
    try:
        with open(os.path.join(ws, SOURCE_PICK_FILE), "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _read_source_pick(t):
    try:
        with open(os.path.join(t["workspace"] or "", SOURCE_PICK_FILE), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


SCENE_SOURCE_FILE = "scene-source.json"


def _scene_source_path(t):
    return os.path.join(t["workspace"] or "", SCENE_SOURCE_FILE)


def _read_scene_source(t):
    """这条封面锁定的来源图（商品库产品记录 / 物料图）。没有就返回 None。"""
    try:
        with open(_scene_source_path(t), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) and d.get("path") else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_scene_source(t, src):
    p = _scene_source_path(t)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if src is None:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(src, fh, ensure_ascii=False, indent=2)


@app.route("/api/tasks/<int:tid>/scene/lock-source", methods=["POST", "DELETE"])
def api_scene_lock_source(tid):
    """锁定这张封面用的「来源图」（商品库产品记录 / 物料图）——
    记下它的**文件路径**（落工作区 scene-source.json），成品 tab 的标题上方会显示，方便一键复制。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    if request.method == "DELETE":
        _write_scene_source(t, None)
        return jsonify({"ok": True, "locked_source": None})
    data = request.get_json(force=True, silent=True) or {}
    path = (data.get("path") or "").strip()
    kind = (data.get("kind") or "asset").strip()
    name = (data.get("name") or "").strip()
    if not path or not os.path.exists(path):
        return jsonify({"error": "来源图路径不存在（先把它复制进工作区）", "given": path}), 400
    src = {"kind": kind, "name": name or os.path.basename(path), "path": path,
           "in_workspace": bool(inside(t["workspace"] or "", path)),
           "at": datetime.now().isoformat(timespec="seconds")}
    _write_scene_source(t, src)
    return jsonify({"ok": True, "locked_source": src})


@app.route("/api/tasks/<int:tid>/scene/use/<int:mid>", methods=["POST"])
def api_scene_use(tid, mid):
    """把这张实拍场景封面设为正式封面（保留当前文案版本）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    row = db.execute("SELECT * FROM materials WHERE id=? AND task_id=? AND kind='image'",
                     (mid, tid)).fetchone()
    if not row:
        return jsonify({"error": "找不到该图片素材"}), 404
    db.execute("UPDATE tasks SET image_material_id=? WHERE id=?", (mid, tid))
    db.commit()
    return jsonify({"ok": True, "image_material_id": mid,
                    "rel_path": os.path.relpath(row["image_path"], t["workspace"])})


@app.route("/api/tasks/<int:tid>/analyze", methods=["POST"])
def api_analyze(tid):
    """对该任务重跑内容分析创作（默认不覆盖已有分段候选，force=1 才重做）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    source = (data.get("source") or "").strip() or _task_source_text(db, tid)
    if not source:
        return jsonify({"error": "没有可分析的品饮文案（先在「新建任务」里录入原文）"}), 400
    research = str(data.get("research", "1")).lower() not in ("0", "false", "no", "")
    job_id = start_analyze(tid, source, force=bool(data.get("force")), research=research)
    return jsonify({"job_id": job_id, "task_id": tid, "chars": len(source)})


@app.route("/api/analyze/<job_id>")
def api_analyze_status(job_id):
    j = ANALYZE_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


# --------------------------------------------------------------------------
# 生图（C3：产物只落工作区 renders/）
# --------------------------------------------------------------------------
GEN_JOBS = {}
GEN_PROVIDER = "qwen"          # 生图只用 qwen（不做 provider 回退）
GEN_MAX_ATTEMPTS = 4           # 瞬时错误退避重试次数
GEN_RETRY_DELAY = 5            # 秒；第 n 次重试等 n*delay
GEN_MAX_COUNT = 8              # 一次最多抽几张封面
GEN_CONCURRENCY = 4            # 并行 worker 上限（避免同时打太多请求触发限流）
GEN_LOCK = threading.Lock()    # 多 worker 更新同一个 job 时保护计数
# 业务空间端点的瞬时抖动特征（实测同一 key/端点/参数下会随机出现，重试即好）
TRANSIENT_HINTS = ("accessdenied.unpurchased", "access denied", "unpurchased",
                   "throttling", "serviceunavailable", "internalerror",
                   "requesttimeout", "timed out", "timeout")


def _transient(err_text):
    t = (err_text or "").lower()
    return any(h in t for h in TRANSIENT_HINTS)


def _gen_one_image(t, tid, prompt, mode, resolution, renders, stamp, count, idx, seed):
    """跑一张图（含瞬时错误退避重试）。返回 (idx, 成品路径 或 None, 报错文本)。"""
    suffix = "" if count == 1 else f"-{idx}"
    out = os.path.join(renders, f"{t['content_id']}-cover-{stamp}{suffix}.png")

    # C3 硬校验：输出必须在该任务工作区内
    if not inside(t["workspace"], out) or not inside(renders, out):
        return idx, None, "输出路径越出工作区，已拒绝"

    cmd = [os.environ.get("PYTHON", "python3"), GEN_SCRIPT,
           "--provider", GEN_PROVIDER, "--aspect-ratio", COVER_ASPECT,
           "--resolution", resolution, "--mode", mode,
           "--output", out, "--prompt", prompt]
    # 参考图 = 酒瓶图。generate_image.py 的 --reference 是 action="append"，可给多张，顺序即优先级。
    refs = [(t.get("bottle") or "").strip()]
    for ref in [r for r in refs if r and os.path.exists(r)]:
        cmd += ["--reference", ref]
    if seed is not None:
        cmd += ["--seed", str(seed + idx - 1)]     # 多张时逐张换种子，避免出一样的图

    # 业务空间端点会偶发 403 AccessDenied.Unpurchased / 超时（实测约 2/13），
    # 属瞬时抖动而非权限问题，因此按可重试错误退避重试。
    err = ""
    for attempt in range(1, GEN_MAX_ATTEMPTS + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=t["workspace"])
        if os.path.exists(out):
            return idx, out, ""
        err = (proc.stderr or "") + (proc.stdout or "")
        if attempt < GEN_MAX_ATTEMPTS and _transient(err):
            time.sleep(GEN_RETRY_DELAY * attempt)
            continue
        break
    return idx, None, err


def _run_generate(job_id, tid, mode, extra, seed, resolution, style=DEFAULT_STYLE, count=1):
    conn = None
    job = GEN_JOBS.setdefault(job_id, {})
    try:
        conn = new_conn()
        t = dict(get_task(conn, tid))
        brief = get_brief(conn, tid)
        if not (brief.get("main_title") or brief.get("bottle_image")):
            job.update({"status": "error", "message": "物料为空：请先填写主标题并上传酒主体图"})
            return
        _, _, renders = ws_dirs(t)
        os.makedirs(renders, exist_ok=True)
        stamp = datetime.now().strftime("%H%M%S")

        prompt = build_cover_prompt(t, brief, style)
        if (extra or "").strip():
            prompt += "\n\n【本次额外要求】\n" + extra.strip()
        t["bottle"] = (brief.get("bottle_image") or "").strip()

        # 分发并行任务：一张一个 worker，最多 GEN_CONCURRENCY 个同时跑
        made, errors = [], []
        workers = max(1, min(count, GEN_CONCURRENCY))
        job.update({"status": "running", "prompt": prompt, "content_id": t["content_id"],
                    "total": count, "done_count": 0, "index": 0, "attempt": 1,
                    "message": f"{count} 张并行生成中（并发 {workers}）"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_gen_one_image, t, tid, prompt, mode, resolution,
                              renders, stamp, count, i, seed) for i in range(1, count + 1)]
            for fut in concurrent.futures.as_completed(futs):
                idx, out, err = fut.result()
                if out:
                    made.append(fix_image_ext(out))   # provider 可能返回非 PNG 字节，先纠正扩展名
                    with GEN_LOCK:
                        job.update({"done_count": len(made), "output": made[-1]})
                else:
                    errors.append((idx, err))

        if not made:
            job.update({"status": "error",
                        "message": f"{count} 张全部失败",
                        "stderr": (errors[0][1] if errors else "")[-1200:], "prompt": prompt})
            return

        added = scan_workspace(conn, get_task(conn, tid))
        conn.executemany("UPDATE materials SET variant=? WHERE task_id=? AND kind='image' AND image_path=?",
                         [(mode, tid, p) for p in made])       # 本次出图按 mode 打标（draft / final）
        conn.commit()
        results = []
        for p in sorted(made):
            row = conn.execute("SELECT * FROM materials WHERE task_id=? AND image_path=? AND kind='image'",
                               (tid, p)).fetchone()
            results.append({"path": p, "rel_path": os.path.relpath(p, t["workspace"]),
                            "material_id": row["id"] if row else None,
                            "image_url": f"/api/image/{row['id']}" if row else None})
        last = results[-1]
        payload = {"output": last.get("path"), "prompt": prompt,
                   "rel_path": last.get("rel_path"), "material_id": last.get("material_id"),
                   "image_url": last.get("image_url"), "images": results,
                   "total": count, "done_count": len(results), "registered": added}
        if errors:
            # 失败的照实报，成功的照常登记，不因为部分失败丢弃已出的图
            payload.update({"status": "done", "partial": True,
                            "message": f"成功 {len(made)} 张，失败 {len(errors)} 张"
                                       f"（第 {'、'.join(str(i) for i, _ in errors)} 张）",
                            "stderr": (errors[0][1] or "")[-800:]})
        else:
            payload.update({"status": "done"})
        job.update(payload)
    except subprocess.TimeoutExpired:
        job.update({"status": "error", "message": "生图超时（600s）"})
    except Exception as e:
        job.update({"status": "error", "message": str(e)})
    finally:
        if conn:
            conn.close()


@app.route("/api/tasks/<int:tid>/generate", methods=["POST"])
def api_generate(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    if not os.path.exists(GEN_SCRIPT):
        return jsonify({"error": f"未找到生图脚本：{GEN_SCRIPT}"}), 500
    data = request.get_json(force=True, silent=True) or {}
    mode = data.get("mode", "draft")
    if mode not in ("draft", "final"):
        mode = "draft"
    resolution = data.get("resolution") or ("2K" if mode == "final" else "1K")
    style = data.get("style") if data.get("style") in STYLE_TEMPLATES else DEFAULT_STYLE
    try:
        count = int(data.get("count", 1))
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(count, GEN_MAX_COUNT))          # 默认 1 张，上限 8 张
    seed = data.get("seed")
    seed = int(seed) if str(seed or "").strip().isdigit() else None

    # C5: 物料是唯一输入源，落 brief.json 供外部流程复用
    brief = get_brief(db, tid)
    brief_to_json_file(t, brief)

    job_id = uuid.uuid4().hex
    prune_gen_jobs()
    GEN_JOBS[job_id] = {"status": "queued", "task_id": tid, "mode": mode, "style": style,
                        "provider": GEN_PROVIDER, "started": time.time(),
                        "total": count, "done_count": 0}
    threading.Thread(target=_run_generate,
                     args=(job_id, tid, mode, data.get("extra", ""), seed, resolution, style, count),
                     daemon=True).start()
    return jsonify({"job_id": job_id, "mode": mode, "provider": GEN_PROVIDER,
                    "style": style, "aspect": COVER_ASPECT, "count": count,
                    "renders_dir": os.path.join(t["workspace"], "renders")})


def active_gen_job(tid):
    """该任务当前是否还有在跑的生图任务（供封面素材区显示占位符）。"""
    for jid, j in GEN_JOBS.items():
        if j.get("task_id") == tid and j.get("status") in ("queued", "running"):
            return {"job_id": jid, "status": j["status"], "mode": j.get("mode", "draft"),
                    "style": j.get("style", DEFAULT_STYLE), "attempt": j.get("attempt", 1),
                    "note": j.get("message", ""),
                    "total": j.get("total", 1), "done_count": j.get("done_count", 0),
                    "index": j.get("index", 1),
                    "provider": j.get("provider", GEN_PROVIDER),
                    "elapsed": int(time.time() - j.get("started", time.time()))}
    return None


def prune_gen_jobs(keep=50):
    """任务记录只在内存里，已完成的老记录按时间淘汰，避免无限增长。"""
    if len(GEN_JOBS) <= keep:
        return
    finished = [(jid, j.get("started", 0)) for jid, j in GEN_JOBS.items()
                if j.get("status") in ("done", "error")]
    finished.sort(key=lambda kv: kv[1])
    for jid, _ in finished[:len(GEN_JOBS) - keep]:
        GEN_JOBS.pop(jid, None)


@app.route("/api/generate/<job_id>")
def api_generate_status(job_id):
    j = GEN_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


# --------------------------------------------------------------------------
# 语义拼接出稿（headless agent · 异步轮询）
# --------------------------------------------------------------------------
SEC_ORDER = ["title", "story", "distillery", "params", "flavor", "summary"]
SEC_LABEL = {"title": "标题（钩子）", "story": "相关故事", "distillery": "酒厂故事",
             "params": "参数信息", "flavor": "风味描述", "summary": "总结"}
FINALIZE_JOBS = {}
REVIEW_JOBS = {}
DSH_CMD = shutil.which("dsh") or ["node", os.path.expanduser("~/.local/lib/node_modules/@deepseek-ai/dsh/lib/bin.js")]


def _sect_key(note):
    m = re.match(r"^section=([a-z]+):\d+$", note or "")
    return m.group(1) if m else None


def _merge_marks(items):
    """选中的 distillery 候选里有没有「合并版」（小标签以「合并」起头）？"""
    return any((m.get("title") or "").strip().startswith(HOUSE_MERGE_MARK) for m in items)


def _sec_block_text(key, items):
    """把某段的选中候选拼成一段文本，并按统一风格卡补好段标。"""
    chunks = []
    for m in items:
        t = (m.get("title") or "").strip()
        b = (m.get("body") or "").strip()
        if not b:
            continue
        if key == "title":
            chunks.append(b)
            continue
        if key == "flavor":
            b = _hs_clean_lines(b, {})          # 段标归一：闻香👃 / 口感🥃 / 尾韵🙆
        chunks.append(b)
    return "\n\n".join(chunks)


def _build_fragments(checked):
    """checked: list of material dicts -> 按段落分组的文本（合并版 distillery 自动跳过 story）。"""
    by_sec = {}
    for m in checked:
        k = _sect_key(m.get("note"))
        if k:
            by_sec.setdefault(k, []).append(m)
    skip_story = _merge_marks(by_sec.get("distillery", []))
    parts = []
    for k in SEC_ORDER:
        items = by_sec.get(k)
        if not items:
            continue
        if k == "story" and skip_story:
            continue                                  # distillery 选了合并版：story 已在里面
        label = SEC_LABEL[k] + ("（选中了合并版，Story 段已跳过）" if k == "distillery" and skip_story else "")
        parts.append("== %s ==" % label)
        parts.append(_sec_block_text(k, items))
    return "\n\n".join(p for p in parts if p.strip())


# ★ 「正文整合润色」的**代码默认值**；界面上（🧩 文案提示词）可改。取值走 resolve_prompt("finalize")。
#   【标题】/【正文】/【END】 是解析用的，[FRAGMENTS] 是勾选的候选素材，都必须保留。
_PROMPT = """你在为一款威士忌品饮笔记做「多段拼接整合润色」。下面按段落给出已选定的文案片段，请把它们整合成一篇**可直接发布**、读起来像一整体的文章。

要求（务必遵守）：
1. 【文体锁定】**绝对不要改变各段已经定好的文体**——段标、段落顺序、长度区间、人称、术语全都保持原样。
   你只做四件事：① 在各段之间补自然的过渡句；② 统一人称 / 术语 / 口吻；③ 复检标题与正文呼应；
   ④ 把段落之间重复的论据合并掉。**不要重写段落内容，不要把某段改成另一种写法。**
2. 每篇保留一个钩子；总结段的收尾**沿用被选中的那一版**（反问 / 分边 / 定性三种模式之一），不要混用两种。
3. 【重要】正文**不得出现任何出处/来源/考证类标注**（如「据X」「（据X）」「出处：X」「（X官方页）」「（用户口述+X佐证）」「Whiskybase…」「（WB…）」）——一律不写。
4. 用大路风味词；桶型用英文；正文 300~600 字。
5. **正文里不要写任何 #标签**（正文末尾也不要出现 #）：标签由后台在存定稿时统一生成——
   固定四件套置前 + 从这篇文章识别出的酒厂/桶型/产区/类型词，去重后 ≤9。
6. 这是纯文本润色任务：直接给出结果，**不要联网、不要调用任何工具、不要查资料、不要额外说明**。
7. 输出前逐条自检，不通过就改到通过再输出：
   ① 参数行是不是**一行**、用全角「｜」、字段顺序为 酒款名（产区）｜装瓶商｜蒸馏 YYYY / 装瓶 YYYY｜N 年｜桶型 #桶号｜N 瓶｜NN.N%vol｜WB NNNN？
   ② 风味段是不是恰好 `闻香👃` / `口感🥃` / `尾韵🙆` 三行，且正文里没有别的 emoji？
   ③ 总结段结尾是哪一种模式（反问 / 分边 / 定性）、有没有把两种混在一起？
   ④ 正文里是不是一个 #标签都没有（正文末尾不能有 #）？
   ⑤ 有没有出处标注？⑥ 字数是不是 300~600？
8. 只输出下面这段格式（不要代码围栏）：
【标题】你拟的标题
【正文】
（正文…含 #tags，总结段收尾保持选定模式）
【END】

{house_style}

以下是要整合的片段：

[FRAGMENTS]"""


def _carry_over_tags(old_body, new_body):
    """重拼定稿时把标签带过来：新正文段尾没有 #标签、旧定稿有 → 沿用旧标签。

    标签属于「这篇笔记」，不属于任何一段候选。后台按勾选重拼正文时只拼段落，
    不该把用户手工维护的标签一起丢掉（实测：「用此封面 + 勾选文案设为正式版本」会丢标签）。
    """
    _, new_tags = xhs_split_tags(new_body)
    if new_tags:
        return new_body, []                          # 新正文自带标签，尊重它
    _, old_tags = xhs_split_tags(old_body or "")
    if not old_tags:
        return new_body, []
    return new_body.rstrip() + "\n\n" + " ".join("#" + t for t in old_tags), old_tags


def archive_and_save_finalize(conn, task_id, title, body):
    """把上一版定稿归档为「历史」，再写入新的定稿。内容完全相同则原样返回，不产生空历史。
    返回 (fid, archived)。"""
    old = conn.execute("SELECT id,title,body FROM materials WHERE task_id=? AND note='定稿' ORDER BY id LIMIT 1",
                       (task_id,)).fetchone()
    if old and (old["title"] or "").strip() == (title or "").strip() \
             and (old["body"] or "").strip() == (body or "").strip():
        return old["id"], False, old["body"], []      # 内容没变，不折腾历史
    body, carried = _carry_over_tags(old["body"] if old else "", body)
    archived = False
    if old:
        # 记归档时间：多版历史常常标题一模一样，靠它才能在界面上按「最近归档」排前面
        conn.execute("UPDATE materials SET note='历史', archived_at=datetime('now','localtime') WHERE id=?",
                     (old["id"],))
        archived = True
    cur = conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) VALUES(?,?,?,?,?,?,?)",
                       (task_id, 'copy', title, body, '', '定稿', 99))
    conn.commit()
    if carried:
        print(f"[tags] task {task_id} 重拼定稿沿用旧标签 {len(carried)} 个：{' '.join('#' + t for t in carried)}",
              flush=True)
    return cur.lastrowid, archived, body, carried


def pick_cover_image(db, task_id):
    """自动挑封面：优先「正式版」封面（variant=final，取最新一张），没有再退到任意图。

    不能只按 id 取最小 —— 那会挑中最早登记的**酒瓶照**（物料图），当成品的封面。"""
    row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='image' AND variant='final' "
                     "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if not row:
        row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='image' AND variant<>'asset' "
                         "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if not row:
        row = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='image' ORDER BY id LIMIT 1",
                         (task_id,)).fetchone()
    return row["id"] if row else None


def _persist_finalize(task_id, title, body):
    """语义出稿落库：把上一版定稿归档为「历史」，再写入新的定稿。返回 (fid, has_img, archived)."""
    conn = new_conn()
    fid, archived, body, _carried = archive_and_save_finalize(conn, task_id, title, body)
    img_id = pick_cover_image(conn, task_id)
    if img_id:
        conn.execute("UPDATE tasks SET copy_material_id=?, image_material_id=? WHERE id=?", (fid, img_id, task_id))
        sync_brief_title_from_version(conn, task_id, title)
    conn.commit()
    conn.close()
    return fid, bool(img_id), archived


def build_finalize_prompt(fragments):
    """拼「正文整合润色」的完整提示词。调用点与提示词中心的预览共用这一个函数。"""
    return (resolve_prompt("finalize")
            .replace("{house_style}", resolve_prompt("house_style"))
            .replace("[FRAGMENTS]", fragments))


def _run_finalize(job_id, task_id, checked_ids):
    try:
        conn = new_conn()
        checked = []
        for mid in checked_ids:
            r = conn.execute("SELECT * FROM materials WHERE id=? AND task_id=?", (mid, task_id)).fetchone()
            if r:
                checked.append(dict(r))
        conn.close()
        if not checked:
            FINALIZE_JOBS[job_id] = {"status": "error", "message": "未找到候选素材"}
            return
        fragments = _build_fragments(checked)
        prompt = build_finalize_prompt(fragments)

        def _run_model():
            cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
            cmd += ["--profile", "headless", prompt]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=BASE)
            return (proc.stdout or ""), (proc.stderr or "")

        # 模型偶尔会「啥也没吐」（端点抖动/会话忙），所以空返回时重试一次再兜底
        out, err = _run_model()
        fallback_reason = ""
        if not (out or "").strip():
            time.sleep(3)
            out, err2 = _run_model()
            err = err2 or err
        mtitle = re.search(r"【标题】\s*(.*?)\s*【正文】", out, re.S)
        mbody = re.search(r"【正文】\s*(.*?)\s*【END】", out, re.S)
        if mtitle and mbody:
            title = mtitle.group(1).strip()
            body = mbody.group(1).strip()
        else:
            title = ""
            body = re.sub(r"^```[a-zA-Z]*\n|```\s*$", "", out).strip()
        if not body:
            # 兜底：用「机械拼接」把勾选的段落拼成可编辑的初稿，别让用户白跑一趟
            fallback_reason = ("语义拼接这次没拿到模型输出（多半是端点抖动或会话忙），"
                               "已用「机械拼接」生成初稿，可先编辑，稍后点重试。")
            if err:
                fallback_reason += f"\n底层报错：{err.strip()[:200]}"
            title = ""              # 标题留空，后面的格式归一会按酒款名兜底
            body = fragments
            if not body.strip():
                FINALIZE_JOBS[job_id] = {"status": "error", "message": "未能解析出稿结果（且没有可兜底的候选素材）",
                                         "raw": out[:500], "stderr": err[:500]}
                return
        c2 = new_conn()
        t2 = get_task(c2, task_id)
        nm = (t2["name"] or "") if t2 else ""
        c2.close()
        dist = (t2["distillery"] or "") if t2 else ""
        norm = normalize_house_style(title, body, name=nm, fallback_head=nm,
                                     ensure_tags=True, distillery=dist)
        title, body = norm["title"], norm["body"]      # 确定性格式归一，不靠模型自觉
        checks = house_style_check(title, body)
        fid, has_img, archived = _persist_finalize(task_id, title, body)
        FINALIZE_JOBS[job_id] = {"status": "done", "title": title, "body": body, "material_id": fid,
                                 "set_version": has_img, "archived_previous": archived,
                                 "normalized": norm["report"], "style_issues": checks,
                                 "fallback": bool(fallback_reason), "fallback_reason": fallback_reason}
    except Exception as e:
        FINALIZE_JOBS[job_id] = {"status": "error", "message": str(e)}


@app.route("/api/tasks/<int:tid>/finalize/save", methods=["POST"])
def api_save_finalize(tid):
    """手动「保存/更新定稿」：与语义出稿同样先归档旧定稿，再写新的（不再原地覆盖丢历史）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "正文为空，无法保存定稿"}), 400
    if data.get("normalize", True):                    # 存定稿默认过一遍统一风格卡（纯代码，不改句子）
        nm = normalize_house_style(title, body, name=(t["name"] or ""), fallback_head=(t["name"] or ""),
                                   ensure_tags=True, distillery=(t["distillery"] or ""))
        title, body = nm["title"], nm["body"]
    fid, archived, body, carried = archive_and_save_finalize(db, tid, title, body)
    version_set = False
    img_id = data.get("image_id")
    if img_id and db.execute("SELECT 1 FROM materials WHERE id=? AND task_id=?", (img_id, tid)).fetchone():
        db.execute("UPDATE tasks SET copy_material_id=?, image_material_id=? WHERE id=?", (fid, img_id, tid))
        db.commit()
        version_set = True
        # 正式版本成立 → 主标题一起切过来（封面生成读的是 brief.main_title）
        title_synced = sync_brief_title_from_version(db, tid, title)
    return jsonify({"material_id": fid, "title": title, "body": body,
                    "tags_carried": carried, "archived_previous": archived, "version_set": version_set,
                    "title_synced": title_synced if version_set else False,
                    "style_issues": house_style_check(title, body)})


@app.route("/api/normalize", methods=["POST"])
def api_normalize():
    """统一风格卡 · 确定性格式归一（纯代码、不调模型、秒回）。body 里给 title/body 或 sections。"""
    data = request.get_json(force=True, silent=True) or {}
    title = data.get("title") or ""
    body = (data.get("body") or "").strip()
    sections = data.get("sections") or None
    tid = data.get("task_id")
    name = data.get("name") or ""
    if tid:
        db = get_db()
        t = get_task(db, tid)
        if not t:
            abort(404)
        name = name or (t["name"] or "")
    if not body and not sections:
        return jsonify({"error": "body 与 sections 至少要给一个"}), 400
    if sections and data.get("merged") and "distillery" in sections:
        sections = {k: v for k, v in sections.items() if k != "story"}   # 合并版：story 已在 distillery 里
    out = normalize_house_style(title, body, sections=sections, name=name, fallback_head=name)
    out["style_issues"] = house_style_check(out["title"], out["body"], sections)
    out["doc"] = os.path.basename(HOUSE_STYLE_DOC)
    return jsonify(out)


@app.route("/api/tasks/<int:tid>/normalize", methods=["POST"])
def api_task_normalize(tid):
    """把某任务当前定稿按统一风格卡归一，并存成一版新定稿（旧版自动进「历史」）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    material_id = data.get("material_id")
    row = None
    if material_id:
        row = db.execute("SELECT * FROM materials WHERE id=? AND task_id=? AND kind='copy'", (material_id, tid)).fetchone()
    else:
        row = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='copy' AND note='定稿' ORDER BY id LIMIT 1",
                         (tid,)).fetchone()
    if not row:
        return jsonify({"error": "找不到要归一的文案（没有定稿，也没给 material_id）"}), 404
    out = normalize_house_style(row["title"] or "", row["body"] or "",
                                name=(t["name"] or ""), fallback_head=(t["name"] or ""),
                                ensure_tags=True, distillery=(t["distillery"] or ""))
    issues = house_style_check(out["title"], out["body"])
    if not data.get("dry"):
        fid, archived, _b, _c = archive_and_save_finalize(db, tid, out["title"], out["body"])
        out["material_id"] = fid
        out["archived_previous"] = archived
    out["style_issues"] = issues
    out["changed"] = ((row["title"] or "") != out["title"]) or ((row["body"] or "") != out["body"])
    return jsonify(out)


@app.route("/api/tasks/<int:tid>/style-check", methods=["GET"])
def api_task_style_check(tid):
    """风格体检（只报不改）：定稿 + 每段候选文体是否一致。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='copy' ORDER BY sort,id", (tid,)).fetchall()
    # 归档过的旧候选不参与体检，否则老版本会被当成不合规候选反复报
    rows = [r for r in rows if not (r["archived_at"] or "").strip()]
    finals = [dict(r) for r in rows if (r["note"] or "") == "定稿"]
    by_sec = {}
    for r in rows:
        k = _sect_key(r["note"])
        if k:
            by_sec.setdefault(k, []).append(r)
    final = finals[0] if finals else None
    # 没有定稿时不做正文体检（空正文会误报「缺段标」），只做候选侧的文体一致性检查
    issues = house_style_check(final["title"], final["body"]) if final else \
        [{"level": "info", "code": "no_final", "msg": "还没有定稿，只体检候选文体；定稿后会自动检查 6 项硬指标"}]
    # 生成层验收项：同段候选的文体是否一致（客观结构判定，不看标签里有没有「式」字）
    sec_report, sec_bodies = {}, {}
    for k, items in by_sec.items():
        sec_report[k] = [(m["title"] or "").strip() for m in items]
        sec_bodies[k] = [(m["body"] or "").strip() for m in items]
    for k, bodies in sec_bodies.items():
        if len(bodies) < 2:
            continue
        bad = list(_hs_section_style_outliers(k, bodies))
        if k == "distillery":
            off = _hs_label_outliers(sec_report.get(k, []))
            if off:
                bad.append("小标签合规（独立/合并）缺失：%s" % "、".join(off[:4]))
        if bad:
            issues.append({"level": "info", "code": "section_style_mixed",
                           "msg": "段落 %s 的候选文体不一致（%s）—— 重跑内容分析创作即可换成统一文体"
                                  % (SEC_LABEL.get(k, k), "；".join(bad[:3]))})
    mode_report = None
    if sec_bodies.get("summary"):
        mode_report = summary_mode_report(sec_report.get("summary", []), sec_bodies["summary"])
        mism = [r for r in mode_report["rows"] if r["label_matches"] is False]
        if mism:
            issues.append({"level": "info", "code": "summary_mode_label",
                           "msg": "总结候选标签与收尾模式不符：%s" % "、".join(
                               "第%d条标注%s实际%s" % (r["index"], r["label"], r["mode"]) for r in mism[:3])})
        if mode_report["missing"]:
            issues.append({"level": "info", "code": "summary_mode_missing",
                           "msg": "总结候选没覆盖这几种收尾：%s（房规要求反问/分边/定性各一条）"
                                  % "、".join(mode_report["missing"])})
    return jsonify({"task_id": tid, "content_id": t["content_id"], "doc": os.path.basename(HOUSE_STYLE_DOC),
                    "style_spec": resolve_prompt("house_style"), "sections": sec_report,
                    "summary_modes": mode_report, "issues": issues})


@app.route("/api/tasks/<int:tid>/finalize/use", methods=["POST"])
def api_use_finalize(tid):
    """把某条历史文案「选为正式版本」：它变成当前定稿，原定稿退回「历史」（互换，不新增记录）。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    mid = data.get("material_id")
    m = db.execute("SELECT * FROM materials WHERE id=? AND task_id=? AND kind='copy'", (mid, tid)).fetchone()
    if not m:
        return jsonify({"error": "找不到这一版文案"}), 404
    if (m["note"] or "").startswith("section="):
        return jsonify({"error": "分段候选素材不能直接选为正式版本"}), 400
    if (m["note"] or "") == "定稿":
        iid0 = t["image_material_id"]
        ok0 = bool(iid0) and bool(db.execute("SELECT 1 FROM materials WHERE id=? AND task_id=? AND kind='image'",
                                             (iid0, tid)).fetchone())
        return jsonify({"material_id": mid, "title": m["title"], "swapped": False, "already": True,
                        "version_set": bool(t["copy_material_id"] == mid and ok0)})
    old = db.execute("SELECT id FROM materials WHERE task_id=? AND kind='copy' AND note='定稿' AND id<>? ORDER BY id LIMIT 1",
                     (tid, mid)).fetchone()
    if old:
        db.execute("UPDATE materials SET note='历史', archived_at=datetime('now','localtime') WHERE id=?", (old["id"],))
    db.execute("UPDATE materials SET note='定稿', archived_at='' WHERE id=?", (mid,))

    def _img_ok(iid):
        return bool(iid) and bool(db.execute("SELECT 1 FROM materials WHERE id=? AND task_id=? AND kind='image'",
                                             (iid, tid)).fetchone())

    iid = t["image_material_id"]
    if not _img_ok(iid):                                  # 还没配对封面就用调用方给的 / 自动挑一张，否则版本不成立
        cand = data.get("image_id")
        if _img_ok(cand):
            iid = cand
        else:
            iid = pick_cover_image(db, tid) or 0
    db.execute("UPDATE tasks SET copy_material_id=?, image_material_id=? WHERE id=?", (mid, iid or 0, tid))
    db.commit()
    title_synced = sync_brief_title_from_version(db, tid, m["title"])
    return jsonify({"material_id": mid, "title": m["title"], "previous_final": old["id"] if old else None,
                    "swapped": bool(old), "already": False, "version_set": bool(iid),
                    "title_synced": title_synced})


@app.route("/api/finalize", methods=["POST"])
def api_finalize():
    data = request.get_json(force=True, silent=True) or {}
    task_id = data.get("task_id")
    checked_ids = data.get("checked_ids") or []
    if not task_id or not checked_ids:
        return jsonify({"error": "task_id and checked_ids required"}), 400
    db = get_db()
    if not db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        abort(404)
    job_id = uuid.uuid4().hex
    FINALIZE_JOBS[job_id] = {"status": "running"}
    threading.Thread(target=_run_finalize, args=(job_id, task_id, checked_ids), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/finalize/<job_id>")
def api_finalize_status(job_id):
    j = FINALIZE_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


# --------------------------------------------------------------------------
# 文案检测（调 yuwen-publish-precheck skill · headless · 异步轮询）
# --------------------------------------------------------------------------
# ★ 「发布前审稿」的**代码默认值**；界面上（🧩 文案提示词）可改。取值走 resolve_prompt("review")。
_REVIEW_PROMPT = """请使用 yuwen-publish-precheck skill 对下面这份小红书图文笔记文案做发布前审稿。

要求：
1. 先读该 skill 的 data/profile.md；若缺失，按「威士忌品饮笔记 · 个人向分享」判断，并走该 skill 的主流程。
2. 只审这份稿子，不要改写全文。必须给出：① 结论（可发 / 改后可发 / 不建议发）② 问题清单（引用原文片段 + 规则编号或依据 + 可直接替换的改法）③ 发布前检查单。
3. 稿子干净就直接说干净，禁止为了显得有用而编造风险；也禁止提供谐音/错字/拆字/emoji 替换等绕审写法。
4. 不要联网查资料。不要写该 skill 的 data/ 存档——报告由本系统另存。
5. 只输出审稿报告正文：不要代码围栏、不要寒暄、不要复述这些要求。

【待审文案】
标题：{title}

{body}"""


# ==========================================================================
# C17 · 飞书妙记录音 → 内容任务
#   妙记自带转写，所以这条路**不跑我们自己的 ASR**：直接取妙记转写当原文，
#   再走已有的校对 + 初步整理 + 待确认（和便签链接入口同一套下游）。
#   列表/详情/取音频都通过本机已登录的 lark-cli（用户身份）拿，不需要另配 Key。
# ==========================================================================
LARK_CLI = os.path.expanduser(
    "~/.workbuddy/binaries/node/cli-connector-packages/lib/node_modules/@larksuite/cli/bin/lark-cli")
FEISHU_MINUTES_JOBS = {}


def _lark_run(args, timeout=180):
    """跑 lark-cli，返回 (ok, 解析后的 JSON / 错误文本)。"""
    if not os.path.exists(LARK_CLI):
        return False, f"找不到 lark-cli：{LARK_CLI}"
    cmd = [LARK_CLI] + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=BASE)
    except subprocess.TimeoutExpired:
        return False, "lark-cli 超时"
    out = (proc.stdout or "").strip()
    start = out.find("{")
    if start < 0:
        return False, (out or proc.stderr or "lark-cli 没有输出")[:400]
    try:
        data = json.loads(out[start:])
    except json.JSONDecodeError:
        return False, out[:400]
    if data.get("ok") is False:
        err = (data.get("error") or {})
        return False, err.get("message") or json.dumps(err, ensure_ascii=False)[:300]
    return True, data.get("data") or {}


def _parse_minute_desc(desc):
    """从妙记的 description 里抠出开始时间 / 时长：「所有者: X 开始时间: 2026.11.07 22:15:13 时长: 5 秒」"""
    text = str(desc or "")
    started, duration = "", 0
    m = re.search(r"开始时间[:：]\s*([\d.]{8,10}\s+[\d:]{5,8})", text)
    if m:
        started = m.group(1).replace(".", "-")
    m = re.search(r"时长[:：]\s*(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分)?\s*(?:(\d+)\s*秒)?", text)
    if m and any(m.groups()):
        duration = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)
    return started, duration


@app.route("/api/feishu/minutes")
def api_feishu_minutes():
    """列我自己的飞书妙记（录音）。query 可选：关键词；limit 1–30。"""
    limit = max(1, min(int(request.args.get("limit", 20) or 20), 30))
    query = (request.args.get("q") or "").strip()
    args = ["minutes", "+search", "--as", "user", "--owner-ids", "me",
            "--page-size", str(limit), "--format", "json"]
    if query:
        args += ["--query", query]
    ok, data = _lark_run(args, timeout=90)
    if not ok:
        return jsonify({"error": f"读取飞书妙记失败：{data}", "items": [],
                        "hint": "确认本机 lark-cli 已登录（lark-cli auth login）、且该账号能看到这些妙记"}), 200
    items = []
    for it in (data.get("items") or []):
        token = it.get("token") or ""
        if not token:
            continue
        started, duration = _parse_minute_desc((it.get("meta_data") or {}).get("description"))
        title = ""
        m = re.match(r"(.+?)\n", str(it.get("display_info") or ""))
        if m:
            title = html.unescape(re.sub(r"</?b>", "", m.group(1))).strip()
        items.append({"token": token, "title": title or "（无标题录音）",
                      "started_at": started, "duration_sec": duration,
                      "link": (it.get("meta_data") or {}).get("app_link") or ""})
    return jsonify({"items": items, "count": len(items), "has_more": bool(data.get("has_more"))})


def _feishu_transcript_text(path):
    """妙记转写文件 → 干净正文：去掉表头、关键词、`Speaker 1 00:00:00.360` 这类行。"""
    try:
        raw = open(path, encoding="utf-8").read()
    except OSError:
        return ""
    lines = []
    for line in raw.split("\n"):
        ln = line.rstrip()
        if not ln.strip():
            continue
        if re.match(r"^\d{4}-\d{2}-\d{2} .*\|", ln):          # 首行时间|时长
            continue
        if ln.strip().lower().startswith("keywords"):
            continue
        if re.match(r"^speaker\s*\d+", ln.strip(), re.I):        # 说话人 + 时间码
            continue
        lines.append(ln.strip())
    return "\n".join(lines).strip()


def _run_feishu_intake(job_id, tid, token, minute_title):
    """把一条妙记录音做成内容任务：取转写 → 建原文 → 校对 + 初步整理（不跑 ASR）。"""
    conn = None
    acquired = False
    started = time.time()
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            FEISHU_MINUTES_JOBS[job_id] = {"status": "error", "message": "任务不存在", "task_id": tid}
            return
        ws, stage = t["workspace"], os.path.join(WORKSPACES, "_intake", f"feishu-{job_id}")
        os.makedirs(stage, exist_ok=True)
        FEISHU_MINUTES_JOBS[job_id].update(status="running", stage="正在取妙记转写…", task_id=tid)

        ok, data = _lark_run(["minutes", "+detail", "--minute-tokens", token, "--as", "user",
                              "--transcript", "--format", "json", "--output-dir", stage,
                              "--overwrite"], timeout=240)
        if not ok:
            FEISHU_MINUTES_JOBS[job_id] = {"status": "error", "task_id": tid,
                                           "message": f"取妙记转写失败：{data}"}
            return
        mine = next((m for m in (data.get("minutes") or []) if m.get("minute_token") == token), None)
        transcript_file = ((mine or {}).get("artifacts") or {}).get("transcript_file") or ""
        text = _feishu_transcript_text(transcript_file)
        if not text:
            FEISHU_MINUTES_JOBS[job_id] = {"status": "error", "task_id": tid,
                                           "message": "妙记里没有可用的转写文本（录音可能还没转写完）"}
            return

        title = minute_title or ((mine or {}).get("title") or "").strip()
        link = f"https://www.feishu.cn/minutes/{token}"
        conn.execute("INSERT INTO materials(task_id,kind,title,body,image_path,note,sort) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (tid, "copy", "原始品饮文案", text, "", "原始品饮文案", 0))
        conn.execute("DELETE FROM materials WHERE task_id=? AND kind='copy' AND note='原始品饮文案' "
                     "AND id <> (SELECT MAX(id) FROM materials WHERE task_id=? AND kind='copy' "
                     "AND note='原始品饮文案')", (tid, tid))
        _remember_intake_source(conn, tid, link)          # 详情页「转写来源」显示飞书链接
        conn.commit()
        t = get_task(conn, tid)
        try:
            with open(os.path.join(ws, "source.md"), "w", encoding="utf-8") as fh:
                fh.write(f"# 原始品饮文案 · {t['content_id']}\n\n"
                         f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
                         f"- 来源：飞书妙记《{title}》 {link}\n"
                         f"- 转写：妙记自带转写（未跑本地 ASR），{len(text)} 字\n"
                         f"- 妙记转写原文件：{transcript_file}\n\n---\n\n{text}\n")
        except OSError:
            pass

        # 妙记里有音频也顺手归档进工作区（方便回听原音）
        FEISHU_MINUTES_JOBS[job_id].update(stage="正在归档妙记音频…")
        audio_dir = os.path.join(stage, "audio")
        ok_dl, dl = _lark_run(["minutes", "+download", "--minute-tokens", token, "--as", "user",
                               "--output-dir", audio_dir, "--overwrite", "--format", "json"], timeout=300)
        if ok_dl:
            dest = os.path.join(ws, "audio")
            os.makedirs(dest, exist_ok=True)
            for fn in (os.listdir(audio_dir) if os.path.isdir(audio_dir) else []):
                try:
                    shutil.copyfile(os.path.join(audio_dir, fn), os.path.join(dest, fn))
                except OSError:
                    pass

        FEISHU_MINUTES_JOBS[job_id].update(stage="正在校对 + 初步整理…")
        SERIAL.acquire(job_id, lambda ahead: FEISHU_MINUTES_JOBS[job_id].update(
            status="queued", stage=f"排队中（前面还有 {ahead} 条）"))
        acquired = True
        tidy_job = start_tidy(tid, text)
        FEISHU_MINUTES_JOBS[job_id] = {"status": "done", "task_id": tid, "chars": len(text),
                                       "title": title, "tidy_job_id": tidy_job,
                                       "audio": ok_dl, "minute_token": token,
                                       "source_url": link, "elapsed": int(time.time() - started),
                                       "stage": "转写已入库（妙记转写）"}
    except Exception as e:                        # noqa: BLE001
        FEISHU_MINUTES_JOBS[job_id] = {"status": "error", "task_id": tid,
                                       "message": f"{type(e).__name__}: {e}"}
    finally:
        if acquired:
            SERIAL.release(job_id)
        if conn:
            conn.close()


@app.route("/api/intake/feishu", methods=["POST"])
def api_intake_feishu():
    """飞书妙记录音 → 建内容任务（用妙记自己的转写当原文）。JSON：minute_token / title。"""
    data = request.get_json(silent=True) or request.form
    token = (data.get("minute_token") or "").strip()
    if not token:
        return jsonify({"error": "请选择一条飞书录音"}), 400
    title = (data.get("title") or "").strip()
    db = get_db()
    try:
        tid, content_id, _ws = alloc_task(db, name=INTAKE_PLACEHOLDER, title=INTAKE_PLACEHOLDER)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    shown = f"{INTAKE_PLACEHOLDER}{content_id}"
    db.execute("UPDATE tasks SET name=?, title=? WHERE id=?", (shown, shown, tid))
    db.commit()
    job_id = uuid.uuid4().hex
    FEISHU_MINUTES_JOBS[job_id] = {"status": "queued", "task_id": tid, "content_id": content_id,
                                   "stage": "排队取妙记转写…"}
    threading.Thread(target=_run_feishu_intake, args=(job_id, tid, token, title), daemon=True).start()
    return jsonify({"job_id": job_id, "task_id": tid, "content_id": content_id}), 202


@app.route("/api/intake/feishu/<job_id>")
def api_intake_feishu_status(job_id):
    j = FEISHU_MINUTES_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


# ==========================================================================
# 成品真实性校验（C16）
#   成品 tab 点「校验文章真实性」→ 把「文中所有需要数据支撑的说法」抽出来，
#   先跟本地权威参数（商品库 / 风味调研资料）对一遍，再让模型逐条判定：
#     · 对得上 → 通过项（写明依据）
#     · 对不上 / 没有依据 → 疑问点（写清「文中怎么说 / 为什么存疑 / 去哪核」）
#   结果落工作区 final-check.json；成品标题旁显示 已校验 / 待确认 / 未校验 标签。
# ==========================================================================
FINAL_CHECK_FILE = "final-check.json"
FINAL_CHECK_JOBS = {}

_FINAL_CLAIM_PATTERNS = [
    ("酒龄", r"(\d{1,2})\s*年(?:陈|桶陈)?"),
    ("酒精度", r"(\d{1,2}(?:\.\d)?)\s*(?:%\s*vol|%vol|度)"),
    ("年份", r"(?:19|20)\d{2}"),
    ("瓶数", r"(\d{1,6})\s*瓶"),
    ("桶号", r"#\s*\d{1,6}"),
    ("容量", r"(\d{2,4})\s*(?:ml|ML|毫升)"),
]


def _final_signature(t, copy_row):
    """成品当前的指纹：定稿 id + 正文（改过文案就得重新校验）。"""
    body = ((copy_row["body"] if copy_row else "") or "").strip()
    return hashlib.sha1(f"{t['id']}|{copy_row['id'] if copy_row else 0}|{body}".encode("utf-8")).hexdigest()


def _final_check_path(t):
    return os.path.join(t["workspace"] or "", FINAL_CHECK_FILE)


def _read_final_check(t):
    try:
        with open(_final_check_path(t), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _write_final_check(t, payload):
    try:
        path = _final_check_path(t)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return True
    except OSError:
        return False


def _final_check_view(db, t):
    """成品校验状态：unverified（没校验过 / 文案改过了）· verified（通过）· doubts（有疑问点）。"""
    raw = _read_final_check(t)
    saved = task_saved(db, t)
    if not raw:
        return {"state": "unverified", "at": "", "checks": [], "doubts": [],
                "stale": False, "has_saved": bool(saved and saved.get("copy"))}
    signature = _final_signature(t, saved.get("copy") if saved else None)
    stale = bool(raw.get("signature")) and raw.get("signature") != signature
    return {"state": "unverified" if stale else (raw.get("verdict") or "unverified"),
            "at": raw.get("at") or "", "checks": raw.get("checks") or [],
            "doubts": raw.get("doubts") or [], "truth": raw.get("truth") or {},
            "facts_used": bool(raw.get("facts_used")), "research_used": bool(raw.get("research_used")),
            "stale": stale, "has_saved": bool(saved and saved.get("copy"))}


def _truth_from_name(name):
    """商品名里编码的权威参数：`Craigellachie 20yo/2026 Be Water` → 酒龄 20 / 年份 2026。

    商品库的 abv / stated_age / vintage 字段经常是空的，但**酒款名**一定写着，
    所以名字也算权威来源 —— 「20 年写成 22 年」这类错，靠名字就能一票否决。"""
    text = str(name or "")
    truth = {}
    m = re.search(r"(\d{1,2})\s*(?:yo|y\.o\.|年)", text, re.I)
    if m:
        truth["酒龄"] = m.group(1)
    m = re.search(r"(?<![\d.])((?:19|20)\d{2})(?![\d.])", text)
    if m:
        truth["年份"] = m.group(1)
    m = re.search(r"(\d{1,2}(?:\.\d)?)\s*%", text)
    if m:
        truth["酒精度"] = m.group(1)
    return truth


def _local_claim_checks(body, facts_text, name=""):
    """不走模型的那一遍：把正文里的数字型说法从商品库参数里对一遍。

    这一步专门治「20 年写成 22 年」这类硬错误 —— 商品库参数是权威，
    正文里的酒龄/度数/年份/瓶数只要和它对不上，就是铁打的疑问点。"""
    text = body or ""
    facts = facts_text or ""
    checks, doubts = [], []
    # 商品库里的权威值
    abv_match = re.search(r"酒精度[:：]\s*(\d{1,2}(?:\.\d)?)\s*%", facts)
    age_match = re.search(r"酒龄[:：]\s*(\d{1,2})\s*年", facts) or re.search(r"陈年[:：]\s*(\d{1,2})", facts)
    vintage_match = re.search(r"蒸馏年份[:：]\s*((?:19|20)\d{2})", facts) or re.search(r"年份[:：]\s*((?:19|20)\d{2})", facts)
    bottle_match = re.search(r"瓶数[:：]\s*(\d{1,6})", facts)
    cask_match = re.search(r"桶型[:：]\s*([^\n]+)", facts)
    truth = {
        "酒精度": abv_match.group(1) if abv_match else "",
        "酒龄": age_match.group(1) if age_match else "",
        "蒸馏年份": vintage_match.group(1) if vintage_match else "",
        "瓶数": bottle_match.group(1) if bottle_match else "",
        "桶型": (cask_match.group(1).strip() if cask_match else ""),
        "来源": "商品库参数",
    }
    from_name = _truth_from_name(name)
    if not truth["酒龄"] and from_name.get("酒龄"):
        truth["酒龄"] = from_name["酒龄"]
        truth["来源"] = "酒款名"
    if not truth["酒精度"] and from_name.get("酒精度"):
        truth["酒精度"] = from_name["酒精度"]
        truth["来源"] = "酒款名"
    if not truth["蒸馏年份"] and from_name.get("年份"):
        truth["蒸馏年份"] = from_name["年份"]
        truth["来源"] = "酒款名"

    def add(field, claim, expected, ok, where=""):
        item = {"field": field, "claim": claim, "expected": expected,
                "source": truth.get("来源", "商品库参数") if expected else "", "where": where}
        if ok:
            checks.append({**item, "status": "ok"})
        else:
            doubts.append({**item, "status": "doubt",
                           "why": (f"{truth.get('来源', '商品库')}记的是「{expected}」，文中写的是「{claim}」" if expected
                                   else "本地（商品库 / 酒款名）没有这项权威数据，无法从本地核对"),
                           "how_to_check": ("以本地权威参数为准改文；若本地本身错了，先在商品库改"
                                            if expected else "去 Whiskybase / 装瓶商官方页核对，核完在「疑问点」里补结论")})

    claimed_age = set(re.findall(r"(?<![\d.])(\d{1,2})\s*年(?:陈)?(?![代前后])", text))
    if truth["酒龄"]:
        for m in claimed_age:
            add("酒龄", f"{m} 年", truth["酒龄"], m == truth["酒龄"])
    elif claimed_age:
        for m in claimed_age:
            add("酒龄", f"{m} 年", "", False)

    claimed_abv = set(re.findall(r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*(?:%\s*vol|%vol|度)", text))
    if truth["酒精度"]:
        for m in claimed_abv:
            add("酒精度", f"{m}%vol", truth["酒精度"], abs(float(m) - float(truth["酒精度"])) < 0.05)
    elif claimed_abv:
        for m in claimed_abv:
            add("酒精度", f"{m}%vol", "", False)

    if truth["瓶数"]:
        for m in set(re.findall(r"(\d{1,6})\s*瓶", text)):
            if m == truth["瓶数"]:
                add("瓶数", f"{m} 瓶", truth["瓶数"], True)
            else:
                add("瓶数", f"{m} 瓶", truth["瓶数"], False)

    if truth["蒸馏年份"]:
        for y in set(re.findall(r"(?:19|20)\d{2}", text)):
            if y == truth["蒸馏年份"]:
                add("蒸馏年份", y, truth["蒸馏年份"], True)

    if truth["桶型"]:
        cask_core = re.sub(r"\s*(桶|Cask|Butt|Barrel|Hogshead)\s*$", "", truth["桶型"]).strip()
        for m in set(re.findall(r"([A-Z][A-Za-z0-9'\- ]{3,30}?)\s*(?:Cask|Butt|Barrel|Hogshead|Finish)", text)):
            hit = m.strip().lower() in truth["桶型"].lower() or (cask_core and cask_core.lower() in m.lower())
            add("桶型", m.strip(), truth["桶型"], bool(hit))
        # 中文桶型（雪莉桶 / 波本桶 / 处女桶…）只在商品库也是中文时才比
        for m in set(re.findall(r"([\u4e00-\u9fa5]{2,6}桶)", text)):
            if re.search(r"[\u4e00-\u9fa5]", truth["桶型"]):
                add("桶型", m, truth["桶型"], m in truth["桶型"] or truth["桶型"] in m)

    return checks, doubts, truth


def build_final_check_prompt(title, body, facts_text, research_text, local_checks, local_doubts):
    """拼「文章真实性校验」提示词。"""
    local_block = "\n".join(
        [f"- ✅ {c['field']}：文中「{c['claim']}」＝商品库「{c['expected']}」" for c in local_checks]
        + [f"- ⚠️ {d['field']}：文中「{d['claim']}」 vs 商品库「{d['expected'] or '无'}」" for d in local_doubts]
    ) or "（本地没有可对参数）"
    return f"""你是威士忌文案的**事实核查员**。请核对下面这篇成品文案里所有「需要数据支撑」的说法，不要润色、不要改稿。

【要核的字段】年份（蒸馏年 / 装瓶年 / 酒龄）、酒精度、桶型 / 桶号、瓶数、容量、装瓶商 / OB·IB、酒厂、产区、WB 评分与评分人数、价格。凡是用数字或专有名词撑起来的地方都算。

【本地已有材料】
- 商品库参数（权威，优先级最高）：
{facts_text or '（这篇任务还没关联商品库商品，参数没有权威来源）'}
- 外部调研资料（可能有，可能为空）：
{research_text or '（这次没有调研资料）'}
- 本地脚本已经比对过的结果：
{local_block}

【成品文案】
标题：{title or '（无标题）'}
正文：
{body}

【怎么做】
1. 逐条把这些说法抽出来，写成 `field / claim / 结论`。
2. 判定只能用三种结论之一：
   - `ok`：材料里能直接对上（写出依据来源与原文片段）
   - `conflict`：材料里对不上（写清「文中怎么说 / 材料怎么说 / 以谁为准」）
   - `unknown`：材料里查不到，**必须进疑问点**，不许猜、不许写成"应该是"
3. 只有 `ok` 才算通过；`conflict` 和 `unknown` 全部进疑问点，并为每条写清楚：
   - 文中原话（尽量短，能定位）
   - 为什么存疑
   - 去哪里能核（Whiskybase ID/装瓶商官方页/商品库/问本人），越具体越好
4. 不要编造任何参数；不要把"我觉得"当证据；没有材料支撑就老实写 unknown。

【写多长】宁可短：checks 最多 10 条、doubts 最多 8 条；`why` ≤ 25 字，`how_to_check` ≤ 30 字，
`evidence` ≤ 40 字。不要重复同一处说法，不要写客套话。

【输出格式】只输出一个 JSON（不要代码围栏、不要解释文字）：
{{"checks":[{{"field":"酒龄","claim":"22 年","status":"ok","evidence":"商品库：酒龄 20 年","source":"商品库参数"}}],
  "doubts":[{{"field":"桶型","claim":"Sherry Butt","status":"conflict","why":"商品库是 Oloroso Hogshead","how_to_check":"按商品库改成 Oloroso 后重新校验"}}]}}
"""


def _run_final_check(job_id, tid):
    conn = None
    acquired = False
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            FINAL_CHECK_JOBS[job_id] = {"status": "error", "task_id": tid, "message": "任务不存在"}
            return
        saved = task_saved(conn, t)
        if not saved or not saved.get("copy"):
            FINAL_CHECK_JOBS[job_id] = {"status": "error", "task_id": tid,
                                        "message": "还没有成品（先在「文案创作」里设为正式版本，再来校验）"}
            return
        copy_row = saved["copy"]
        title = (copy_row["title"] or "").strip()
        body = (copy_row["body"] or "").strip()
        facts_text = task_product_facts(conn, tid, t)
        research = conn.execute("SELECT body FROM materials WHERE task_id=? AND note=? ORDER BY id DESC LIMIT 1",
                                (tid, "支撑资料 · 风味调研")).fetchone()
        research_text = (((research["body"] if research else "") or "")[:1200]).strip()   # 只喂要点，长材料拖慢生成

        local_checks, local_doubts, truth = _local_claim_checks(body, facts_text, t["name"] or "")
        # 本地硬核对是本地算的、几毫秒就完事：先落盘一份（partial），成品 tab 立刻能看到结论，
        # 不用干等模型那一步（模型复核完再覆盖成完整版）。
        early = {"at": datetime.now().isoformat(timespec="seconds"),
                 "signature": _final_signature(t, copy_row), "copy_id": copy_row["id"],
                 "verdict": "verified" if not local_doubts else "doubts",
                 "checks": local_checks, "doubts": local_doubts, "truth": truth,
                 "facts_used": bool(facts_text), "research_used": bool(research_text),
                 "partial": True, "model_raw": ""}
        _write_final_check(t, early)
        FINAL_CHECK_JOBS[job_id].update(stage=f"本地已核对 {len(local_checks) + len(local_doubts)} 项，正在让模型复核…",
                                        partial=early)

        def _waiting(ahead):
            FINAL_CHECK_JOBS[job_id].update(status="queued", queue_ahead=ahead,
                                            stage=f"排队中（前面还有 {ahead} 条）")

        SERIAL.acquire(job_id, _waiting)
        acquired = True
        FINAL_CHECK_JOBS[job_id].update(status="running", queue_ahead=0, stage="正在核对外部资料与说法…")
        prompt = build_final_check_prompt(title, body, facts_text, research_text, local_checks, local_doubts)
        cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
        cmd += ["--profile", "headless", prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=420, cwd=BASE)
        raw = re.sub(r"^```[a-zA-Z]*\n|```\s*$", "", (proc.stdout or "")).strip()
        model_checks, model_doubts = [], []
        if raw:
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                parsed = json.loads(m.group(0) if m else raw)
                model_checks = [c for c in (parsed.get("checks") or []) if isinstance(c, dict)]
                model_doubts = [d for d in (parsed.get("doubts") or []) if isinstance(d, dict)]
            except (json.JSONDecodeError, AttributeError):
                model_doubts = [{"field": "整体", "claim": "（模型输出解析失败，已保底记为待确认）",
                                 "status": "unknown", "why": (raw[:200] or "没有输出"),
                                 "how_to_check": "重新点一次「校验文章真实性」"}]
        # 合并：本地硬冲突优先（权威参数一票否决），模型结论补细节；同一处说法不重复记
        checks = local_checks + [c for c in model_checks if (c.get("status") or "ok") == "ok"]
        doubts = local_doubts + [d for d in model_doubts if (d.get("status") or "unknown") in ("conflict", "unknown")]

        def _key(item):
            return (str(item.get("field") or "").strip(), str(item.get("claim") or "").strip()[:30])

        seen, deduped = set(), []
        for item in doubts:
            k = _key(item)
            if k in seen:
                continue
            seen.add(k)
            deduped.append(item)
        doubts = deduped
        payload = {"at": datetime.now().isoformat(timespec="seconds"),
                   "signature": _final_signature(t, copy_row), "copy_id": copy_row["id"],
                   "verdict": "verified" if not doubts else "doubts",
                   "checks": checks, "doubts": doubts, "truth": truth,
                   "facts_used": bool(facts_text), "research_used": bool(research_text),
                   "partial": False, "model_raw": raw[:4000]}
        _write_final_check(t, payload)
        FINAL_CHECK_JOBS[job_id] = {"status": "done", "task_id": tid, "result": payload,
                                    "verdict": payload["verdict"],
                                    "passed": len(checks), "doubts": len(doubts),
                                    "stage": "校验完成"}
    except subprocess.TimeoutExpired:
        # 模型超时不算全失败：本地核对那部分已经落盘了，保留可用结论
        FINAL_CHECK_JOBS[job_id] = {"status": "error", "task_id": tid,
                                    "message": "模型复核超时（420s）；本地核对结果已保留（成品 tab 里能看到）"}
    except Exception as e:                     # noqa: BLE001
        FINAL_CHECK_JOBS[job_id] = {"status": "error", "task_id": tid, "message": f"{type(e).__name__}: {e}"}
    finally:
        if acquired:
            SERIAL.release(job_id)
        if conn:
            conn.close()


@app.route("/api/tasks/<int:tid>/verify-final", methods=["POST"])
def api_verify_final(tid):
    """成品真实性校验：抽文中数据 → 对本地权威参数 + 调研资料 → 列出疑问点。"""
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    saved = task_saved(db, t)
    if not saved or not saved.get("copy"):
        return jsonify({"error": "还没有成品（先在「文案创作」里设为正式版本）"}), 400
    job_id = uuid.uuid4().hex
    FINAL_CHECK_JOBS[job_id] = {"status": "queued", "task_id": tid, "started": time.time()}
    threading.Thread(target=_run_final_check, args=(job_id, tid), daemon=True).start()
    return jsonify({"job_id": job_id, "task_id": tid}), 202


@app.route("/api/verify-final/<job_id>")
def api_verify_final_status(job_id):
    j = FINAL_CHECK_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


def build_review_prompt(title, body):
    """拼「发布前审稿」的完整提示词。调用点与提示词中心的预览共用这一个函数。"""
    return (resolve_prompt("review")
            .replace("{title}", title or "（无标题）")
            .replace("{body}", body or ""))


def _run_review(job_id, tid, title, body):
    conn = None
    acquired = False
    try:
        conn = new_conn()
        t = get_task(conn, tid)
        if not t:
            REVIEW_JOBS[job_id] = {"status": "error", "message": "任务不存在", "task_id": tid}
            return
        prompt = build_review_prompt(title, body)
        def _waiting(ahead):
            REVIEW_JOBS[job_id] = {"status": "queued", "skill": "yuwen-publish-precheck",
                                   "task_id": tid, "queue_ahead": ahead,
                                   "stage": f"排队中（前面还有 {ahead} 条）"}

        SERIAL.acquire(job_id, _waiting)          # 串行：审稿也走同一个槽位
        acquired = True
        REVIEW_JOBS[job_id] = {"status": "running", "skill": "yuwen-publish-precheck",
                               "task_id": tid, "started": time.time()}
        cmd = list(DSH_CMD) if isinstance(DSH_CMD, list) else [DSH_CMD]
        cmd += ["--profile", "headless", prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=420, cwd=BASE)
        out = re.sub(r"^```[a-zA-Z]*\n|```\s*$", "", (proc.stdout or "")).strip()
        if not out:
            REVIEW_JOBS[job_id] = {"status": "error", "task_id": tid, "message": "未拿到审稿结果",
                                   "stderr": (proc.stderr or "")[-600:]}
            return
        # 报告存进任务工作区 reviews/（和图片一样，都留在内容ID工作区内）
        saved = None
        try:
            rdir = os.path.join(t["workspace"], "reviews")
            os.makedirs(rdir, exist_ok=True)
            p = os.path.join(rdir, datetime.now().strftime("%Y%m%d-%H%M%S") + "-review.md")
            with open(p, "w", encoding="utf-8") as f:
                f.write(f"# 文案检测报告（小红书 · 发布前审）\n\n"
                        f"- 内容ID：{t['content_id']}\n"
                        f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
                        f"- 标题：{title or '（无标题）'}\n"
                        f"- skill：yuwen-publish-precheck\n\n---\n\n{out}\n")
            saved = os.path.relpath(p, t["workspace"])
        except OSError:
            pass
        REVIEW_JOBS[job_id] = {"status": "done", "report": out, "saved": saved,
                               "rel_path": saved, "task_id": tid}
    except subprocess.TimeoutExpired:
        REVIEW_JOBS[job_id] = {"status": "error", "task_id": tid, "message": "审稿超时（420s）"}
    except Exception as e:
        REVIEW_JOBS[job_id] = {"status": "error", "task_id": tid, "message": str(e)}
    finally:
        if acquired:
            SERIAL.release(job_id)
        if conn:
            conn.close()


@app.route("/api/tasks/<int:tid>/review", methods=["POST"])
def api_review(tid):
    db = get_db()
    t = get_task(db, tid)
    if not t:
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "待审文案为空"}), 400
    job_id = uuid.uuid4().hex
    REVIEW_JOBS[job_id] = {"status": "queued", "task_id": tid, "started": time.time()}
    threading.Thread(target=_run_review, args=(job_id, tid, title, body), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/review/<job_id>")
def api_review_status(job_id):
    j = REVIEW_JOBS.get(job_id)
    if not j:
        abort(404)
    return jsonify(j)


# --------------------------------------------------------------------------
# 迁移：给存量任务补内容ID + 工作区，并把图片复制进工作区（C1/C2/C4）
# --------------------------------------------------------------------------
def backfill_content_ids(db, copy_images=True, verbose=False):
    tasks = db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    for t in tasks:
        tid = t["id"]
        changed = False
        cid = (t["content_id"] or "").strip() if "content_id" in t.keys() else ""
        if not cid:
            day = None
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t["created_at"] or "")
            if m:
                day = "".join(m.groups())
            for _ in range(5):
                cid = next_content_id(db, day)
                try:
                    db.execute("UPDATE tasks SET content_id=? WHERE id=?", (cid, tid))
                    db.commit()
                    break
                except sqlite3.IntegrityError:
                    db.rollback()
            changed = True

        slug = (t["slug"] or "").strip()
        if not slug:
            slug = slugify(t["name"] or t["title"])
            db.execute("UPDATE tasks SET slug=? WHERE id=?", (slug, tid))
            changed = True

        ws = ensure_workspace(cid, tid, t["name"], slug)
        if (t["workspace"] or "") != ws:
            db.execute("UPDATE tasks SET workspace=? WHERE id=?", (ws, tid))
            changed = True
        if changed:
            db.commit()

        if copy_images:
            rows = db.execute("SELECT * FROM materials WHERE task_id=? AND kind='image'", (tid,)).fetchall()
            legacy = os.path.join(ws, "assets", "legacy")
            for r in rows:
                p = r["image_path"] or ""
                if not p or inside(ws, p):
                    continue
                if not os.path.exists(p):
                    # 历史失效路径回捞：源目录里找同后缀（文件名被改过的旧记录）
                    d, b = os.path.dirname(p), os.path.basename(p)
                    hit = None
                    if os.path.isdir(d):
                        for fn in sorted(os.listdir(d)):
                            if fn.endswith(b) and fn.lower().endswith(IMG_EXT):
                                hit = os.path.join(d, fn)
                                break
                    if not hit:
                        if verbose:
                            print(f"  ! 源文件缺失，跳过 material {r['id']}: {p}")
                        continue
                    if verbose:
                        print(f"  ~ 回捞 {p} -> {hit}")
                    p = hit
                os.makedirs(legacy, exist_ok=True)
                base, ext = os.path.splitext(os.path.basename(p))
                dest = os.path.join(legacy, base + ext)
                n = 2
                while os.path.exists(dest) and os.path.getsize(dest) != os.path.getsize(p):
                    dest = os.path.join(legacy, f"{base}-{n}{ext}")
                    n += 1
                if not os.path.exists(dest):
                    shutil.copy2(p, dest)
                    if verbose:
                        print(f"  copy {p} -> {dest}")
                db.execute("UPDATE materials SET image_path=? WHERE id=?", (dest, r["id"]))
                db.commit()
        scan_workspace(db, get_task(db, tid))
        if verbose:
            print(f"[{cid}] task {tid} workspace={ws}")
    return True


@app.after_request
def _no_cache_static(resp):
    """本地单机工具，静态资源一律不缓存：改了 app.js/style.css 刷新即生效。
    （之前带缓存，改完前端用户看到的还是旧版，会误以为"点了没反应"而反复点。)"""
    if not request.path.startswith("/api/"):          # 页面与所有前端资源都别缓存
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/")
def index():
    return send_from_directory(STATIC, "index.html")


# --------------------------------------------------------------------------
# C6 · 文案提示词中心（界面入口）
#   看：列出文案链路上每一段提示词（默认值 + 当前生效值 + 产出什么文案 + 占位符）
#   改：直接编辑正文存成覆盖；「试填充」用某条任务的真实素材拼一遍，看到的就是真正发出去的那份
#   还原：删掉覆盖行，回到代码默认
# --------------------------------------------------------------------------
@app.route("/api/copy-styles")
def api_copy_styles():
    """文案风格预设列表：id / label / recommended / active / preview。"""
    try:
        migrate_default_copy_style()
    except Exception as e:
        print(f"[copy-styles] migrate: {e}")
    return jsonify(list_copy_styles())


@app.route("/api/copy-styles/active", methods=["POST"])
def api_copy_styles_active():
    """切换当前文案风格预设，并把该预设正文写入 prompts.house_style。"""
    data = request.get_json(force=True, silent=True) or {}
    style_id = (data.get("id") or data.get("style_id") or "").strip()
    if style_id not in COPY_STYLE_BY_ID:
        return jsonify({"error": f"不认识的风格：{style_id}",
                        "known": list(COPY_STYLE_BY_ID)}), 404
    preset = activate_copy_style(style_id, force_write=True)
    return jsonify({
        "ok": True,
        "active": style_id,
        "label": preset["label"],
        "recommended": bool(preset.get("recommended")),
        "text": resolve_prompt("house_style"),
        "styles": list_copy_styles()["styles"],
    })


@app.route("/api/prompts")
def api_prompts():
    """文案链路上每一段提示词：默认值 / 当前生效值 / 是否被改过 / 占位符体检。"""
    ov = prompt_overrides()
    out = []
    for s in PROMPT_LIBRARY:
        default = s["default"]()
        o = ov.get(s["key"]) or {}
        body = (o.get("body") or "").strip()
        cur = body or default
        out.append({
            "key": s["key"], "label": s["label"], "step": s["step"],
            "outputs": s["outputs"], "note": s.get("note", ""),
            "placeholders": s["placeholders"],
            "text": cur, "default_text": default,
            "edited": bool(body),
            "chars": len(cur), "lines": cur.count("\n") + 1,
            "updated_at": o.get("updated_at", ""),
            "missing": missing_placeholders(s["key"], cur),
        })
    return jsonify({"prompts": out})


@app.route("/api/prompts/<key>", methods=["PUT"])
def api_prompt_save(key):
    """保存这一段提示词（存成覆盖）。body 传空、或跟默认一模一样 → 不留覆盖行。"""
    if key not in PROMPT_KEYS:
        return jsonify({"error": f"不认识的提示词：{key}"}), 404
    data = request.get_json(force=True, silent=True) or {}
    body = data.get("body") or ""
    default = prompt_default(key)
    if not body.strip() or body.strip() == default.strip():
        reset_prompt(key)
        saved = False
    else:
        save_prompt(key, body)
        saved = True
    cur = resolve_prompt(key)
    return jsonify({"ok": True, "saved": saved, "text": cur, "chars": len(cur),
                    "updated_at": (prompt_overrides().get(key) or {}).get("updated_at", ""),
                    "missing": missing_placeholders(key, cur)})


@app.route("/api/prompts/<key>", methods=["DELETE"])
def api_prompt_reset(key):
    """还原成代码里的默认提示词。"""
    if key not in PROMPT_KEYS:
        return jsonify({"error": f"不认识的提示词：{key}"}), 404
    reset_prompt(key)
    return jsonify({"ok": True, "text": prompt_default(key)})


def _preview_source_parts(db, tid, t):
    """试填充要用的真实素材（缺哪块就在 notes 里说明，不假装有）。"""
    def one(sql, args):
        r = db.execute(sql, args).fetchone()
        return ((r["body"] if r else "") or "").strip()

    return {
        "source": _task_source_text(db, tid) or "",
        "tidy": one("SELECT body FROM materials WHERE task_id=? AND note=?", (tid, TIDY_NOTE)),
        "answers": one("SELECT body FROM materials WHERE task_id=? AND note=?", (tid, ANSWERS_NOTE)),
        "research": one("SELECT body FROM materials WHERE task_id=? AND kind='copy' "
                        "AND note LIKE '支撑资料%' ORDER BY id DESC LIMIT 1", (tid,)),
        "fragments": [dict(r) for r in db.execute(
            "SELECT * FROM materials WHERE task_id=? AND kind='copy' AND note LIKE 'section=%' "
            "ORDER BY sort, id", (tid,)).fetchall()],
        "product": product_facts(product_row(t["product_id"])) if (t["product_id"] or 0) else "",
    }


@app.route("/api/prompts/<key>/preview")
def api_prompt_preview(key):
    """用某条任务的真实素材把这段提示词填一遍 —— 看到的就是真正发给模型的那一份。"""
    if key not in PROMPT_KEYS:
        return jsonify({"error": f"不认识的提示词：{key}"}), 404
    db = get_db()
    notes = []
    tid = request.args.get("task_id", type=int)
    t = get_task(db, tid) if tid else None
    if not t:
        row = db.execute("SELECT id FROM tasks ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return jsonify({"error": "还没有任何任务，试填充先用不了；提示词正文照样可以看和改。"}), 400
        t = get_task(db, row["id"])
        tid = t["id"]
        notes.append(f"没指定任务，用了最近一条（{t['content_id']}）")

    parts = _preview_source_parts(db, tid, t)
    for label, val in (("品饮原文", parts["source"]), ("初步整理稿", parts["tidy"])):
        if not val:
            notes.append(f"这条任务还没有{label}，对应位置填了占位说明")

    if key == "house_style":
        text = resolve_prompt("house_style")
    elif key == "tidy":
        facts = task_product_facts(db, tid, t)
        if not facts:
            notes.append("这条任务没关联商品库商品，{facts} 整块为空")
        text = build_tidy_prompt(parts["source"] or "（这条任务还没有品饮原文）",
                                 _FACTS_HINT.replace("{facts}", facts) if facts else "")
    elif key == "analyze":
        text = build_analyze_prompt(t, parts["tidy"], parts["product"], parts["answers"],
                                    parts["research"], parts["source"] or "（这条任务还没有品饮原文）")
        for slot, label, has in (("{tidy}", "初步整理稿", parts["tidy"]),
                                 ("{product}", "商品库参数", parts["product"]),
                                 ("{answers}", "待确认答复", parts["answers"]),
                                 ("{research}", "外部调研材料", parts["research"])):
            if not has:
                notes.append(f"这条任务缺「{label}」，{slot} 处填了占位说明")
    elif key == "section_regen":
        skey = (request.args.get("section") or "title").strip()
        if skey not in SEC_ORDER:
            skey = "title"
        hint = (request.args.get("hint") or "").strip()
        count = REGEN_COUNTS.get(skey, 3)
        text = build_section_regen_prompt(t, skey, hint, count,
                                          _regen_context(db, tid, t), parts["product"])
        notes.append(f"按「{SEC_LABEL.get(skey, skey)}」这一段填的（共 {count} 条候选）")
    elif key == "finalize":
        if not parts["fragments"]:
            notes.append("这条任务还没有分段候选，[FRAGMENTS] 处是空的——实跑时你得先在文案创作里勾几段")
        text = build_finalize_prompt(_build_fragments(parts["fragments"]) or
                                     "（这条任务还没有选中的候选文案）")
        notes.append(f"用了这条任务现有的 {len(parts['fragments'])} 条分段候选当素材")
    else:                                       # review
        title, body = "", ""
        fin = db.execute("SELECT title, body FROM materials WHERE task_id=? AND kind='copy' "
                         "AND note='定稿' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        if fin:
            title, body = (fin["title"] or ""), (fin["body"] or "")
        else:
            notes.append("这条任务还没有定稿，标题/正文用了现有候选拼的示意内容")
            body = _build_fragments(parts["fragments"])
            tt = next((m for m in parts["fragments"] if _sect_key(m.get("note")) == "title"), None)
            title = (tt or {}).get("body", "")
        text = build_review_prompt(title, body)

    return jsonify({"key": key, "task_id": tid, "content_id": t["content_id"],
                    "name": t["name"] or "", "text": text, "chars": len(text), "notes": notes})


# --------------------------------------------------------------------------
# C12 · 小红书数据复盘（本地导入器；导出手动，入库全自动）
#   数据源：~/xhs-data/inbox 里手动导出的 csv/xlsx。全部本地解析，不接触平台。
#   解析与入库逻辑在 ~/xhs-data/import_xhs.py（同一份代码，launchd 与这里共用）
# --------------------------------------------------------------------------
XHS_HOME = os.path.expanduser("~/xhs-data")
XHS_INBOX = os.path.join(XHS_HOME, "inbox")
XHS_ARCHIVE = os.path.join(XHS_HOME, "imported")
XHS_METRICS = os.path.join(XHS_HOME, "xhs-metrics.sqlite")
_XHS_ALLOWED = (".csv", ".xlsx", ".xls", ".txt")


def _xhs_importer():
    """按路径加载 ~/xhs-data/import_xhs.py，避免两处维护同一份解析逻辑"""
    import importlib.util
    path = os.path.join(XHS_HOME, "import_xhs.py")
    spec = importlib.util.spec_from_file_location("import_xhs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _xhs_import_all():
    """扫 inbox 全部文件并入库，返回每个文件的结果"""
    mod = _xhs_importer()
    for d in (XHS_INBOX, XHS_ARCHIVE):
        os.makedirs(d, exist_ok=True)
    db, _ = mod.open_db(XHS_METRICS)
    results = []
    try:
        for p in mod.iter_files(XHS_INBOX):
            try:
                res = mod.import_file(db, p, XHS_ARCHIVE)
            except Exception as e:
                res = {"file": os.path.basename(p), "status": "error",
                       "reason": "%s: %s" % (type(e).__name__, e)}
            if isinstance(res.get("file"), str):
                res["file"] = os.path.basename(res["file"])
            if res.get("archived_to"):
                res["archived_to"] = os.path.basename(res["archived_to"])
            results.append(res)
    finally:
        db.close()
    return results


def _xhs_status():
    for d in (XHS_INBOX, XHS_ARCHIVE):
        os.makedirs(d, exist_ok=True)
    out = {"snapshots": 0, "records": 0, "notes": 0, "last_imported_at": "",
           "last_snapshot": None, "latest": [], "inbox": [], "imported": [],
           "tasks_matched": 0, "db": XHS_METRICS, "inbox_dir": XHS_INBOX}

    for name in sorted(os.listdir(XHS_INBOX)):
        p = os.path.join(XHS_INBOX, name)
        if os.path.isfile(p) and not name.startswith("."):
            st = os.stat(p)
            out["inbox"].append({"name": name, "size": st.st_size,
                                 "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")})

    if os.path.exists(XHS_METRICS):
        db = sqlite3.connect(XHS_METRICS)
        db.row_factory = sqlite3.Row
        try:
            out["snapshots"] = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            out["records"] = db.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
            out["notes"] = db.execute("SELECT COUNT(DISTINCT note_key) FROM metrics").fetchone()[0]
            snap = db.execute("SELECT file_name,data_date,imported_at,row_count FROM snapshots"
                              " ORDER BY id DESC LIMIT 1").fetchone()
            if snap:
                out["last_snapshot"] = dict(snap)
                out["last_imported_at"] = (snap["imported_at"] or "")[5:16]
            rows = db.execute(
                "SELECT id AS mid, note_key,title,publish_date,data_date,exposures,views,cover_ctr,"
                "likes,collects,comments,shares,followers,duration FROM latest_note").fetchall()
            latest = [dict(r) for r in rows]
            # 对齐键是「定稿标题」（发布标题），不是 tasks.title（酒款工程名）
            mod = _xhs_importer()
            tasks = mod.load_tasks(DB)
            notes = [{"id": d["mid"], "title": d["title"], "publish_date": d["publish_date"]} for d in latest]
            align = mod.align_to_tasks(notes, tasks) if tasks else {}
            for d in latest:
                hit = align.get(d["mid"]) or {}
                d["cid"] = hit.get("content_id") or ""
                d["task_id"] = hit.get("task_id") or 0
                d["match"] = hit.get("match") or ""
                d["score"] = hit.get("score") or 0
            out["latest"] = latest
            out["tasks_matched"] = sum(1 for d in latest if d["cid"])
            pub = [t for t in tasks if t["status"] == "published"]
            got = {h["task_id"] for h in align.values()}
            miss = sorted(
                [{"task_id": t["task_id"], "content_id": t["content_id"],
                  "title": t["fin_title"] or t["task_title"] or "",
                  "published_at": (t["published_at"] or "")[:10]}
                 for t in pub if t["task_id"] not in got],
                key=lambda x: x["published_at"])
            out["coverage"] = {"published": len(pub), "covered": len(got), "missing": miss}
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
        finally:
            db.close()

    imp = []
    for name in os.listdir(XHS_ARCHIVE):
        p = os.path.join(XHS_ARCHIVE, name)
        if os.path.isfile(p):
            imp.append((os.stat(p).st_mtime, name))
    imp.sort(reverse=True)
    out["imported"] = [{"name": n, "mtime": datetime.fromtimestamp(t).strftime("%m-%d %H:%M")}
                       for t, n in imp[:6]]
    return out


@app.route("/xhs-data")
def xhs_data_page():
    return send_from_directory(STATIC, "xhs-data.html")


@app.route("/api/xhs-data/status")
def api_xhs_status():
    return jsonify(_xhs_status())


@app.route("/api/xhs-data/import", methods=["POST"])
def api_xhs_import():
    try:
        results = _xhs_import_all()
    except Exception as e:
        return jsonify({"error": "%s: %s" % (type(e).__name__, e), "results": [],
                        "status": _xhs_status()})
    return jsonify({"results": results, "status": _xhs_status()})


@app.route("/api/xhs-data/upload", methods=["POST"])
def api_xhs_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "没有收到文件"})
    name = os.path.basename(f.filename).replace("/", "_")
    if not name.lower().endswith(_XHS_ALLOWED):
        return jsonify({"error": "只接受 csv / xlsx（收到 %s）" % (os.path.splitext(name)[1] or "未知")})
    os.makedirs(XHS_INBOX, exist_ok=True)
    stem, ext = os.path.splitext(name)
    dest = os.path.join(XHS_INBOX, name)
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(XHS_INBOX, "%s-%d%s" % (stem, n, ext))
    f.save(dest)
    try:
        results = _xhs_import_all()
    except Exception as e:
        return jsonify({"error": "%s: %s" % (type(e).__name__, e), "status": _xhs_status()})
    return jsonify({"results": results, "status": _xhs_status()})


with app.app_context():
    init_db()
    try:
        migrate_default_copy_style()
    except Exception as _e:
        print(f"[migrate] copy_style: {_e}")

    ensure_task_columns()
    sweep_interrupted_intakes()          # 上次进程被打断留下的占位任务，改名标明并保留链接

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("WHISKY_STUDIO_PORT", "8002")), debug=False)

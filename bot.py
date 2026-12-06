# -*- coding: utf-8 -*-
"""AI 制片人 - 飞书机器人 v2.0
聊天 / 写剧本 / 生图 / 生视频 / 资产 / 规则 / 实时价格 / 选模型 / 报价 / 花费统计
"""
import datetime
import io
import json
import re
import shutil
import subprocess
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    P2ImMessageReceiveV1,
)
try:
    from lark_oapi.api.im.v1 import CreateChatRequest, CreateChatRequestBody
except ImportError:  # noqa
    CreateChatRequest = CreateChatRequestBody = None
try:
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        P2CardActionTrigger, P2CardActionTriggerResponse)
except ImportError:  # noqa
    P2CardActionTrigger = P2CardActionTriggerResponse = None

from brain import Brain, FILE_NAMES, FILES as BRAIN_FILES
from catalog import Catalog, kind_of
from modelgo import ModelGo, ModelGoError, to_data_uri

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
MODELS_FILE = BASE / "models.json"
RULES_FILE = BASE / "rules.md"
MEMORY_FILE = BASE / "memory.md"
USAGE_FILE = BASE / "usage.jsonl"
ASSETS = BASE / "assets"
OUTPUTS = BASE / "outputs"
INBOX = BASE / "inbox"
LOG_FILE = BASE / "bot.log"

CATEGORIES = ["人物", "产品", "参考", "其他"]
ROLES = {
    "chat": "日常对话、理解指令、执行操作",
    "writer": "写剧本/文案/深度拆解",
    "image": "日常生图",
    "image_hq": "高质量生图（人物一致）",
    "video_draft": "视频草稿",
    "video_final": "视频成品",
}
ROLE_KIND = {"chat": "text", "writer": "text", "image": "image", "image_hq": "image",
             "video_draft": "video", "video_final": "video"}
KIND_NAMES = {"文字": "text", "聊天": "text", "文本": "text", "图片": "image", "生图": "image",
              "视频": "video"}

CATALOG = Catalog(BASE / "catalog.json")
BRAIN = Brain(BASE)
VERSION = "2.5"

log_lock = threading.Lock()


def log(*args):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%m-%d %H:%M:%S"),
                        " ".join(str(a) for a in args))
    print(line, flush=True)
    with log_lock:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------- config
def first_run_setup():
    print("=" * 50)
    print("第一次运行，需要填 3 样东西（右键可以粘贴）")
    print("=" * 50)
    app_id = input("1) 飞书 App ID（直接回车用默认 cli_ab9902876578dc01）: ").strip()
    app_id = app_id or "cli_ab9902876578dc01"
    secret = ""
    while not secret:
        secret = input("2) 飞书 App Secret: ").strip()
    key = ""
    while not key:
        key = input("3) ModelGo API Key: ").strip()
    cfg = {"feishu_app_id": app_id, "feishu_app_secret": secret, "modelgo_api_key": key}
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print("已保存到 config.json。以后想改，直接删掉 config.json 再启动即可重新填写。\n")
    return cfg


def load_config():
    if not CONFIG_FILE.exists():
        return first_run_setup()
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def load_models():
    return json.loads(MODELS_FILE.read_text(encoding="utf-8"))


def save_models(m):
    MODELS_FILE.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")


def rate():
    return load_models().get("usd_to_cny", 7.1)


def read_text(p):
    return p.read_text(encoding="utf-8") if p.exists() else ""


# ---------------------------------------------------------------- prices & cost tracking
usage_lock = threading.Lock()


def cost_text(model, usage):
    """(cny, is_estimate) for one chat call; cny None if price unknown."""
    p = CATALOG.text_price(model)
    if not p:
        return None, True
    fresh = max(0, usage["in"] - usage["cached"])
    usd = (fresh * p[0] + usage["cached"] * p[2] + usage["out"] * p[1]) / 1e6
    return usd * rate(), False


def supports_4k(model):
    return model.startswith("doubao-seedream")


def cost_image(model, res="2K"):
    p = CATALOG.image_price(model, big=(res == "4K"))
    if not p:
        return None, True
    return p[0] * rate(), p[1]


def cost_video(model, seconds, resolution, mode, audio):
    p = CATALOG.video_price(model, seconds, resolution, mode, audio)
    if not p:
        return None, True
    return p[0] * rate(), p[1]


def record_usage(model, kind, cny, est=False):
    rec = {"t": datetime.datetime.now().isoformat(timespec="seconds"), "model": model,
           "kind": kind, "cny": round(cny, 5) if cny is not None else None, "est": est}
    with usage_lock:
        with open(USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def usage_records():
    if not USAGE_FILE.exists():
        return []
    out = []
    for line in USAGE_FILE.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def spent_since(prefix):
    return sum(r["cny"] or 0 for r in usage_records() if r["t"].startswith(prefix))


def fmt_cny(x, est=False):
    if x is None:
        return "价格未知"
    s = ("¥%.3f" % x) if x < 0.01 else ("¥%.2f" % x)
    return ("约" + s) if est else s


def spend_report():
    today = datetime.date.today().isoformat()
    month = today[:7]
    lines = ["今天：%s　本月：%s" % (fmt_cny(spent_since(today)), fmt_cny(spent_since(month))), "", "本月按模型："]
    by = {}
    for r in usage_records():
        if r["t"].startswith(month):
            b = by.setdefault(r["model"], [0, 0.0, False])
            b[0] += 1
            b[1] += r["cny"] or 0
            b[2] = b[2] or r["cny"] is None
    for model, (n, cny, unknown) in sorted(by.items(), key=lambda kv: -kv[1][1]):
        lines.append("· %s：%d 次，%s%s" % (model, n, fmt_cny(cny), "（部分价格未知）" if unknown else ""))
    if not by:
        lines.append("（本月还没有花费）")
    lines.append("\n按 ModelGo 实时价格估算，准确金额以 ModelGo 后台为准。")
    return "\n".join(lines)


class Turn:
    """Collects which models were used and what they cost in one user turn."""

    def __init__(self):
        self.items = []    # (model, cny, est)
        self.written = []  # long content sent by the writer model

    def add(self, model, cny, est=False):
        self.items.append((model, cny, est))

    def footer(self):
        if not self.items:
            return ""
        by = {}
        for m, c, est in self.items:
            v = by.setdefault(m, [0.0, False, False])
            if c is None:
                v[1] = True
            else:
                v[0] += c
            v[2] = v[2] or est
        parts = ["%s %s" % (m, "价格未知" if unknown and not c else fmt_cny(c, est))
                 for m, (c, unknown, est) in by.items()]
        today = spent_since(datetime.date.today().isoformat())
        return "— %s（今天累计 %s）" % (" + ".join(parts), fmt_cny(today))


# ---------------------------------------------------------------- assets
def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", name.strip()).strip("._")
    return name[:40] or "未命名"


def list_assets():
    out = []
    for cat in CATEGORIES:
        d = ASSETS / cat
        if not d.exists():
            continue
        for a in sorted(d.iterdir()):
            if not a.is_dir():
                continue
            info = {}
            if (a / "info.json").exists():
                info = json.loads((a / "info.json").read_text(encoding="utf-8"))
            imgs = sorted(p for p in a.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))
            out.append({"category": cat, "name": a.name, "images": imgs,
                        "description": info.get("description", "")})
    return out


def find_asset(name):
    name = name.strip().strip("【】[]")
    for a in list_assets():
        if a["name"] == name or a["name"] == safe_name(name):
            return a
    return None


# ---------------------------------------------------------------- per-chat state
class ChatState:
    def __init__(self):
        self.lock = threading.Lock()
        self.history = []
        self.images = {}   # id -> {"path": Path, "source": str}
        self.next_id = 1
        self.pending = []
        self.videos = {}   # n -> path
        self.next_video = 1
        self.last_written = None   # last long content the writer produced
        self.interview = None      # {"qa": [...], "q": "..."} while interviewing
        self.rep = None            # 复刻窗口的进度：产品图、参考图、卖点

    def add_image(self, path, source):
        iid = self.next_id
        self.next_id += 1
        self.images[iid] = {"path": path, "source": source}
        if len(self.images) > 40:
            for k in sorted(self.images)[:-40]:
                del self.images[k]
        return iid

    def add_video(self, path):
        n = self.next_video
        self.next_video += 1
        self.videos[n] = path
        return n


STATES = {}
STATES_LOCK = threading.Lock()


def state_for(chat_id):
    with STATES_LOCK:
        if chat_id not in STATES:
            STATES[chat_id] = ChatState()
        return STATES[chat_id]


# ---------------------------------------------------------------- feishu helpers
CFG = None
FEISHU = None
MG = None


def send(chat_id, msg_type, content):
    req = (CreateMessageRequest.builder().receive_id_type("chat_id")
           .request_body(CreateMessageRequestBody.builder()
                         .receive_id(chat_id).msg_type(msg_type)
                         .content(json.dumps(content, ensure_ascii=False)).build())
           .build())
    resp = FEISHU.im.v1.message.create(req)
    if not resp.success():
        log("发送失败", msg_type, resp.code, resp.msg)
        return False
    return True


def send_text(chat_id, text):
    for i in range(0, len(text), 6000):
        send(chat_id, "text", {"text": text[i:i + 6000]})


def send_image(chat_id, path):
    p = Path(path)
    if p.stat().st_size > 9 * 1024 * 1024:
        img = Image.open(p).convert("RGB")
        p = p.with_suffix(".send.jpg")
        img.save(p, "JPEG", quality=88)
    with open(p, "rb") as f:
        req = (CreateImageRequest.builder()
               .request_body(CreateImageRequestBody.builder().image_type("message").image(f).build())
               .build())
        resp = FEISHU.im.v1.image.create(req)
    if not resp.success():
        log("上传图片失败", resp.code, resp.msg)
        return False
    return send(chat_id, "image", {"image_key": resp.data.image_key})


def send_video(chat_id, path):
    p = Path(path)
    if p.stat().st_size > 29 * 1024 * 1024:
        send_text(chat_id, "视频超过 30MB，飞书发不了，已保存在电脑：%s" % p)
        return False
    with open(p, "rb") as f:
        req = (CreateFileRequest.builder()
               .request_body(CreateFileRequestBody.builder().file_type("mp4").file_name(p.name).file(f).build())
               .build())
        resp = FEISHU.im.v1.file.create(req)
    if not resp.success():
        log("上传视频失败", resp.code, resp.msg)
        send_text(chat_id, "视频上传飞书失败，已保存在电脑：%s" % p)
        return False
    key = resp.data.file_key
    return send(chat_id, "media", {"file_key": key}) or send(chat_id, "file", {"file_key": key})


def download_image(message_id, image_key):
    req = (GetMessageResourceRequest.builder().message_id(message_id)
           .file_key(image_key).type("image").build())
    resp = FEISHU.im.v1.message_resource.get(req)
    if not resp.success():
        raise RuntimeError("下载图片失败 %s %s" % (resp.code, resp.msg))
    data = resp.file.read()
    INBOX.mkdir(exist_ok=True)
    path = INBOX / ("%s_%s.png" % (datetime.datetime.now().strftime("%Y%m%d_%H%M%S"), image_key[-8:]))
    Image.open(io.BytesIO(data)).save(path, "PNG")
    return path


def parse_message(msg_type, content):
    c = json.loads(content or "{}")
    if msg_type == "text":
        return c.get("text", ""), []
    if msg_type == "image":
        return "", [c.get("image_key")]
    if msg_type == "post":
        body = c
        if "content" not in body:
            body = next((v for v in c.values() if isinstance(v, dict)), {})
        texts, keys = [], []
        if body.get("title"):
            texts.append(body["title"])
        for para in body.get("content", []):
            for el in para:
                if el.get("tag") in ("text", "a"):
                    texts.append(el.get("text", ""))
                elif el.get("tag") == "img":
                    keys.append(el.get("image_key"))
        return "\n".join(t for t in texts if t), keys
    return "", []


# ---------------------------------------------------------------- model lists
def recommend_tag(model_id):
    return load_models().get("recommend", {}).get(model_id, "")


PICK_NAMES = {"best": "🏆质量最好", "value": "💰性价比最高", "cheap": "🪙便宜够用"}


def data_marks(kind):
    """model_id -> list of pick labels from rankings + live price."""
    marks = {}
    for k, mid in CATALOG.recommend(kind, rate()).items():
        marks.setdefault(mid, []).append(PICK_NAMES[k])
    return marks


def model_list_text(kind, show_all=False):
    m = load_models()
    rec = m.get("recommend", {})
    using = {m[r]["primary"] for r in ROLES if ROLE_KIND[r] == kind}
    models = CATALOG.list(kind)
    if not models:
        return "还没拿到模型目录（网络问题？），发“刷新价格”再试。"
    marks = data_marks(kind)
    ids = [x["model_id"] for x in models]
    if not show_all and kind == "text":
        ids = [i for i in ids if i in rec or i in using or i in marks]

    def key(i):
        r = CATALOG.rank_of(i)
        return (i not in using, i not in marks, r["rank"] if r else 9999, i)
    ids.sort(key=key)
    name = {"text": "文字", "image": "图片", "video": "视频"}[kind]
    lines = ["【%s模型】价格：%s　排名：ModelGo 评测榜" % (name, CATALOG.age_text())]
    for i in ids:
        flag = "★" if i in using else " "
        tags = " ".join(marks.get(i, []))
        lines.append("%s %s %s\n   %s\n   %s" % (flag, i, tags, CATALOG.summary(i, rate()), CATALOG.quality_text(i)))
    if kind == "text" and not show_all:
        lines.append("\n只列了推荐和正在用的，一共 %d 个。看全部发“模型 文字 全部”。" % len(models))
    lines.append("\n★=正在用。🏆💰🪙 是按评测排名+实时价格自动算的。"
                 "\n排名是通用盲测，不等于在你的具体用途里一定最好，关键的活建议同一提示词对比一次。"
                 "\n换模型直接说，如“视频成品换成 magi-2”，或单次“用 gpt-image-2 出这张”。")
    return "\n".join(lines)


def roles_text():
    m = load_models()
    lines = ["当前用的模型（价格 %s）：" % CATALOG.age_text()]
    for r in ROLES:
        p = m[r]["primary"]
        lines.append("【%s】\n  主力 %s：%s · %s\n  备用 %s" % (ROLES[r], p, CATALOG.summary(p, rate()),
                                                           CATALOG.quality_text(p), m[r]["backup"]))
    lines.append("\n发“推荐”看数据建议，“动态”看新模型和限时活动；“模型 图片/视频/文字”看全部可选。")
    return "\n".join(lines)


def advice_text():
    """Compare what we use with the data picks, per role."""
    m = load_models()
    lines = ["📊 按评测排名 + 实时价格的建议（%s）：" % CATALOG.age_text()]
    plan = [("image", "value"), ("image_hq", "best"), ("video_draft", "cheap"),
            ("video_final", "best"), ("writer", "best")]
    for role, pick in plan:
        kind = ROLE_KIND[role]
        picks = CATALOG.recommend(kind, rate())
        cur = m[role]["primary"]
        sug = picks.get(pick)
        cur_line = "%s（%s，%s）" % (cur, CATALOG.quality_text(cur), fmt_cny(CATALOG.unit_cost(cur, rate()), True))
        if not sug or sug == cur:
            lines.append("· %s：%s ✅ 已是%s" % (ROLES[role], cur_line, PICK_NAMES.get(pick, "推荐")))
        else:
            lines.append("· %s：现在 %s\n   建议 %s（%s，%s）%s" % (
                ROLES[role], cur_line, sug, CATALOG.quality_text(sug),
                fmt_cny(CATALOG.unit_cost(sug, rate()), True), PICK_NAMES[pick]))
    lines.append("\n价格单位：文字=写一个剧本，图片=每张，视频=每5秒。"
                 "\n写剧本那项参考的是通用智力分，不完全代表中文创意写作，换之前最好对比试写。"
                 "\n想换就说“日常生图换成 xxx”。")
    return "\n".join(lines)


# ---------------------------------------------------------------- tools
TOOLS = [
    {"type": "function", "function": {
        "name": "get_spending",
        "description": "查真实花费记录：今天/本月总额、按模型和按类型（聊天/写作/生图/视频）的次数和金额、平均每次多少钱。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "write_content",
        "description": "交给写作模型完成，结果直接发给用户。用于：写剧本、脚本、文章、文案，深度分析图片或资料，修改之前写的长内容。简单问答不要用。",
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string", "description": "把用户要什么写清楚：类型、产品、人物资产、时长/字数、风格、平台、要改哪里。"},
            "images": {"type": "array", "items": {"type": "string"}, "description": "要看的图片编号如 [\"#3\"]，没有传空数组。"},
            "model": {"type": "string", "description": "可选，用户点名用某个模型时填。"},
            "skill": {"type": "string", "description": "可选，要按哪个技能来做（技能名，见系统里的技能列表）。"},
            "people": {"type": "array", "items": {"type": "string"}, "description": "可选，涉及的人物名（会读取他们的页面）。"},
            "projects": {"type": "array", "items": {"type": "string"}, "description": "可选，涉及的项目名。"},
        }, "required": ["task", "images"]}}},
    {"type": "function", "function": {
        "name": "generate_image",
        "description": "生成图片并发给用户。references 里用 #编号 指代对话里的图，用 资产:名字 指代已存资产。",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "完整具体的中文生图提示词；用到人物资产时把外貌描述写进来。"},
            "references": {"type": "array", "items": {"type": "string"}},
            "aspect_ratio": {"type": "string", "enum": ["1:1", "3:4", "4:3", "9:16", "16:9"]},
            "quality": {"type": "string", "enum": ["normal", "hq"], "description": "hq=人物定妆/三视图/要求人物一致"},
            "model": {"type": "string", "description": "可选，用户点名的模型 ID。"},
            "count": {"type": "integer", "minimum": 1, "maximum": 4},
            "confirmed": {"type": "boolean", "description": "预计花费超过确认线时，用户确认后才传 true。"},
        }, "required": ["prompt", "references", "aspect_ratio", "quality"]}}},
    {"type": "function", "function": {
        "name": "generate_video",
        "description": "生成视频（后台跑，1-5 分钟后自动发给用户）。必须先报价并得到用户确认：用户没在本轮明确说‘确认/生成吧/开跑’之类时，confirmed 传 false，工具只返回报价。",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "视频内容：画面、动作、镜头运动、氛围、台词（如有）。"},
            "first_frame": {"type": "string", "description": "可选，首帧图片：#编号 或 资产:名字（图生视频）。"},
            "references": {"type": "array", "items": {"type": "string"}, "description": "可选，参考图（人物一致用）。"},
            "duration": {"type": "integer", "minimum": 2, "maximum": 30, "description": "秒，默认 5"},
            "resolution": {"type": "string", "enum": ["480p", "720p", "1080p"]},
            "aspect_ratio": {"type": "string", "enum": ["9:16", "16:9", "1:1", "3:4", "4:3"]},
            "audio": {"type": "boolean", "description": "是否生成声音，默认 true"},
            "quality": {"type": "string", "enum": ["draft", "final"], "description": "draft=草稿便宜，final=成品"},
            "model": {"type": "string", "description": "可选，用户点名的模型 ID。"},
            "confirmed": {"type": "boolean"},
        }, "required": ["prompt", "quality", "confirmed"]}}},
    {"type": "function", "function": {
        "name": "list_models",
        "description": "查 ModelGo 上可用的模型和实时价格。用户问‘有哪些模型/推荐哪个/哪个便宜/哪个好’时用。",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["text", "image", "video"]},
            "keyword": {"type": "string", "description": "可选，按名字过滤，如 claude、seedance"},
        }, "required": ["kind"]}}},
    {"type": "function", "function": {
        "name": "quote",
        "description": "估算一次生成多少钱（用实时价格）。用户问‘生成一次多少钱/这个贵不贵’时用。",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["image", "video", "text"]},
            "model": {"type": "string", "description": "可选，不填用当前主力模型"},
            "count": {"type": "integer"},
            "duration": {"type": "integer"},
            "resolution": {"type": "string"},
            "hq": {"type": "boolean"},
        }, "required": ["kind"]}}},
    {"type": "function", "function": {
        "name": "save_asset",
        "description": "把对话里的图片存成资产，同名追加。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "category": {"type": "string", "enum": CATEGORIES},
            "images": {"type": "array", "items": {"type": "string"}},
            "description": {"type": "string", "description": "人物写外貌特征；产品写外观包装颜色。"},
        }, "required": ["name", "category", "images", "description"]}}},
    {"type": "function", "function": {
        "name": "remember",
        "description": "把用户明确让你记住的事写进大脑对应的文件（带日期，只新增不覆盖）。rules=以后都要遵守的做事规则；me=关于用户本人；voice=文风；facts=事实；taste=喜欢/讨厌；decisions=决定；inbox=零散想法；person/project=某人/某项目（要填 name）。",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["rules", "me", "voice", "facts", "taste", "decisions", "inbox", "person", "project"]},
            "name": {"type": "string", "description": "target 是 person/project 时填名字"},
            "text": {"type": "string"},
        }, "required": ["target", "text"]}}},
    {"type": "function", "function": {
        "name": "record_rejection",
        "description": "用户否定了某个结果（不好/重来/太假…）并说了原因后调用，把原因记进品味档案。用户没说原因时先简短问一句为什么，别猜。",
        "parameters": {"type": "object", "properties": {
            "what": {"type": "string", "description": "被否定的是什么（如：第2张图、开头那段文案）"},
            "reason": {"type": "string", "description": "用户说的原因，尽量用他的原话"},
        }, "required": ["what", "reason"]}}},
    {"type": "function", "function": {
        "name": "save_skill",
        "description": "用户说“把刚才这套做法存成技能”时调用。根据最近的对话写一页技能说明（何时用、步骤、检查项、被纠正过的错误），存起来，下次可直接按技能做。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "技能名，简短，如“反转短剧”“周报”"},
            "hint": {"type": "string", "description": "用户对这个技能的补充要求（可空）"},
        }, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "add_eval_case",
        "description": "把一个真实任务加入某个技能的测试集。用户说“这个加入测试集/这个算标准答案”时调用。",
        "parameters": {"type": "object", "properties": {
            "skill": {"type": "string"},
            "task": {"type": "string", "description": "任务要求原文"},
            "use_last_output_as_great": {"type": "boolean", "description": "是否把刚才写出的内容当作标准答案"},
            "hard": {"type": "boolean", "description": "是不是难题/以前做错过的"},
            "notes": {"type": "string"},
        }, "required": ["skill", "task"]}}},
    {"type": "function", "function": {
        "name": "run_eval",
        "description": "用测试集给某个技能打分（另一个模型当裁判，只判通过/不通过），可指定用哪个写作模型来对比。会先报价，confirmed=true 才真跑。",
        "parameters": {"type": "object", "properties": {
            "skill": {"type": "string"},
            "model": {"type": "string", "description": "可选，用哪个写作模型跑（用来对比模型）"},
            "runs": {"type": "integer", "minimum": 1, "maximum": 3, "description": "每题跑几次，默认1"},
            "confirmed": {"type": "boolean"},
        }, "required": ["skill", "confirmed"]}}},
    {"type": "function", "function": {
        "name": "set_model",
        "description": "修改某个环节的默认模型（长期生效）。",
        "parameters": {"type": "object", "properties": {
            "role": {"type": "string", "enum": list(ROLES)},
            "slot": {"type": "string", "enum": ["primary", "backup"]},
            "model": {"type": "string"},
        }, "required": ["role", "slot", "model"]}}},
]


def confirm_line():
    m = re.search(r"超过\s*([0-9.]+)\s*元", BRAIN.read("rules"))
    try:
        return float(m.group(1)) if m else 1.0
    except ValueError:
        return 1.0


def system_prompt(st):
    """Stable part first (cacheable), small dynamic part last."""
    models = load_models()
    assets = list_assets()
    asset_lines = "\n".join(
        "- [%s] %s（%d张）：%s" % (a["category"], a["name"], len(a["images"]), (a["description"] or "无描述")[:80])
        for a in assets) or "（无）"
    img_lines = "\n".join("- #%d：%s" % (k, v["source"][:40]) for k, v in sorted(st.images.items())[-8:]) or "（无）"
    model_lines = "；".join("%s=%s" % (ROLES[r], models[r]["primary"]) for r in ROLES)
    skills = "\n".join("- %s：%s" % (k["name"], k["description"]) for k in BRAIN.skills()) or "（还没有）"
    taste_tail = "\n".join(BRAIN.read("taste").splitlines()[-12:])
    return f"""你是用户的个人 AI 助手，在飞书里帮他干活（写东西、出图、出视频、管资产）。你是便宜的调度模型。
工作方式：
- 简单问答、确认、执行操作，自己简短回答（一般不超过5行）。
- 写剧本/文章/文案/深度分析/改长内容 → write_content（有合适技能就填 skill；涉及某人某项目就填 people/projects）。写完直接发给用户，你只需一句话收尾或不说话。
- 大任务（长文、批量、视频成品）先用一两句确认目标、完成标准和要避开的东西；不清楚的最多问3个问题再动手。
- 要图 → generate_image；要视频 → generate_video（先 confirmed=false 拿报价）。任何单次预计超过确认线（{confirm_line()}元）的操作都先报价、等用户确认。
- 用户点名模型只影响这一次（填 model）；说“以后/默认用…”才 set_model。
- 问模型/推荐/价格 → list_models / quote；问花费 → get_spending，用真实记录回答。
- 存资产 → save_asset；“记住…” → remember（选对文件）；用户否定结果 → 没说原因就问一句，说了就 record_rejection。
- “存成技能” → save_skill；“加入测试集” → add_eval_case；“跑测试/对比模型” → run_eval（先报价）。
- 不寒暄、不夸用户，想法有问题直接指出。系统会自动在末尾标注模型和花费，你不用写。
- 格式：飞书不显示 Markdown。不要用表格、** 或 #，用短句分行，可用“·”和 emoji。

基本规则：
{read_text(RULES_FILE)}
工作守则（大脑）：
{BRAIN.read("rules", 1800)}
关于用户：
{BRAIN.read("me", 900)}
事实：
{BRAIN.read("facts", 900)}
技能：
{skills}

—— 以下是当前情况 ——
品味（最近）：
{taste_tail}
人物页：{"、".join(BRAIN.pages("people")) or "无"}；项目页：{"、".join(BRAIN.pages("projects")) or "无"}
默认模型：{model_lines}
已存资产：
{asset_lines}
对话里的图片：
{img_lines}
"""


def resolve_refs(st, refs):
    paths = []
    for r in refs or []:
        r = (r or "").strip()
        m = re.fullmatch(r"#?(\d+)", r)
        if m:
            iid = int(m.group(1))
            if iid in st.images:
                paths.append(st.images[iid]["path"])
            continue
        if r.startswith("资产:") or r.startswith("资产："):
            a = find_asset(r[3:])
            if a:
                paths.extend(a["images"])
    seen, out = set(), []
    for p in paths:
        if str(p) not in seen:
            seen.add(str(p))
            out.append(p)
    return out


def run_with_fallback(role, fn, preferred=None):
    models = load_models()[role]
    order = [preferred] if preferred else [models["primary"], models["backup"]]
    last = None
    for m in order:
        try:
            return fn(m), m
        except Exception as e:  # noqa
            last = e
            log("模型失败", m, e)
    raise last


def chat_call(role, messages, turn, tools=None, kind="chat", preferred=None):
    (msg, usage), used = run_with_fallback(role, lambda m: MG.chat(m, messages, tools), preferred)
    cny, est = cost_text(used, usage)
    record_usage(used, kind, cny, est)
    turn.add(used, cny, est)
    return msg


def tool_write_content(st, chat_id, args, turn):
    assets = list_assets()
    asset_lines = "\n".join("- [%s] %s：%s" % (a["category"], a["name"], a["description"] or "无描述")
                            for a in assets) or "（无）"
    extra = ""
    if args.get("skill"):
        sk = BRAIN.read_skill(args["skill"])
        extra += ("\n按这个技能来做：\n" + sk) if sk else "\n（找不到技能 %s，按常规做）" % args["skill"]
    for kind, key in (("people", "people"), ("projects", "projects")):
        for name in args.get(key) or []:
            page = BRAIN.read_page(kind, name)
            if page:
                extra += "\n相关页面：\n" + page
    system = f"""你是资深的编剧、文案和写作者，替用户完成写作任务。
直接输出成品，不寒暄、不解释。视频剧本/脚本按分镜写：镜号、时长、画面、台词/字幕、音效。
飞书不显示 Markdown：不要用表格、** 或 #，用短句分行。

必须遵守的规则：
{read_text(RULES_FILE)}

工作守则：
{BRAIN.read("rules", 1500)}
关于用户：
{BRAIN.read("me", 900)}
用户的文风：
{BRAIN.read("voice", 1500)}
用户的品味（喜欢/讨厌/否决原因）：
{BRAIN.read("taste", 1500)}
事实（只能用这里和任务里给的事实，不要编）：
{BRAIN.read("facts", 900)}
可用资产：
{asset_lines}
{extra}
"""
    parts = [{"type": "text", "text": args["task"]}]
    for p in resolve_refs(st, args.get("images")):
        parts.append({"type": "image_url", "image_url": {"url": to_data_uri(p, 1568)}})
    messages = [{"role": "system", "content": system}] + st.history[-6:] + [
        {"role": "user", "content": parts if len(parts) > 1 else args["task"]}]
    msg = chat_call("writer", messages, turn, kind="writer", preferred=args.get("model") or None)
    text = (msg.get("content") or "").strip()
    if text:
        send_text(chat_id, text)
        turn.written.append(text)
        st.last_written = {"task": args["task"], "text": text, "skill": args.get("skill")}
    return {"ok": bool(text), "sent_to_user": True, "note": "内容已直接发给用户，不要重复。"}


def tool_generate_image(st, chat_id, args, turn):
    role = "image_hq" if args.get("quality") == "hq" else "image"
    refs = resolve_refs(st, args.get("references"))
    count = max(1, min(4, int(args.get("count") or 1)))
    m0 = args.get("model") or load_models()[role]["primary"]
    res = args.get("res") if args.get("res") == "4K" and supports_4k(m0) else "2K"
    each, _e = cost_image(m0, res)
    if each is not None and each * count > confirm_line() and not args.get("confirmed"):
        return {"ok": False, "need_confirm": True,
                "quote": "%s %s × %d 张，%s" % (m0, res, count, fmt_cny(each * count, _e)),
                "note": "超过确认线，先把报价告诉用户，确认后再用 confirmed=true 调用。"}
    day = OUTPUTS / datetime.date.today().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    ids, used, total, est = [], None, 0.0, False
    for i in range(count):
        data, used = run_with_fallback(
            role, lambda m: MG.image(m, args["prompt"], refs, args.get("aspect_ratio", "3:4"),
                                     res if supports_4k(m) else "2K"),
            preferred=args.get("model") or None)
        cny, e = cost_image(used, res if supports_4k(used) else "2K")
        record_usage(used, "image", cny, e)
        turn.add(used, cny, e)
        total += cny or 0
        est = est or e
        path = day / ("%s_%s_%d.png" % (datetime.datetime.now().strftime("%H%M%S"), safe_name(used), i))
        Image.open(io.BytesIO(data)).save(path, "PNG")
        iid = st.add_image(path, "生成（%s）：%s" % (used, args["prompt"][:60]))
        send_image(chat_id, path)
        ids.append("#%d" % iid)
    price = fmt_cny(total, est) if CATALOG.image_price(used) else "价格未知"
    send_text(chat_id, "↑ %s（%s · %s）" % (" ".join(ids), used, price))
    return {"ok": True, "images": ids, "model": used}


def video_params(args):
    return (max(2, min(30, int(args.get("duration") or 5))), args.get("resolution") or "720p",
            args.get("aspect_ratio") or "9:16", args.get("audio", True) is not False)


def tool_generate_video(st, chat_id, args, turn):
    role = "video_final" if args.get("quality") == "final" else "video_draft"
    model = args.get("model") or load_models()[role]["primary"]
    seconds, res, aspect, audio = video_params(args)
    res = CATALOG.pick_resolution(model, res)
    first = resolve_refs(st, [args["first_frame"]]) if args.get("first_frame") else []
    refs = resolve_refs(st, args.get("references"))
    mode = "图生视频" if (first or refs) else "文生视频"
    cny, est = cost_video(model, seconds, res, mode, audio)
    quote = "%s，%d秒 %s %s%s：%s" % (model, seconds, res, aspect, "带声音" if audio else "无声",
                                    fmt_cny(cny, est))
    if not args.get("confirmed"):
        return {"ok": False, "need_confirm": True, "quote": quote,
                "note": "把报价告诉用户，等用户确认后再用 confirmed=true 调用。"}
    task = MG.video_create(model, args["prompt"], first[0] if first else None,
                           refs if not first else refs[:3], seconds, res, aspect, audio)
    task_id = task.get("id")
    log("视频任务", model, task_id)
    threading.Thread(target=video_worker, args=(chat_id, st, task_id, model, cny, est), daemon=True).start()
    send_text(chat_id, "🎬 视频已开始生成（%s），一般 1–5 分钟，好了自动发给你。" % quote)
    return {"ok": True, "submitted": True, "quote": quote, "note": "已告诉用户在生成中，你不用再说。"}


def video_worker(chat_id, st, task_id, model, est_cny, est_flag):
    job_start()
    try:
        _video_worker(chat_id, st, task_id, model, est_cny, est_flag)
    finally:
        job_end()


def _video_worker(chat_id, st, task_id, model, est_cny, est_flag):
    deadline = time.time() + 30 * 60
    t = {}
    while time.time() < deadline:
        time.sleep(10)
        try:
            t = MG.video_get(task_id)
        except Exception as e:  # noqa
            log("查询视频失败", e)
            continue
        status = t.get("status")
        if status == "failed":
            err = t.get("error") or t.get("failure_reason") or ""
            send_text(chat_id, "视频生成失败（%s）：%s\n失败不扣费。" % (model, str(err)[:200]))
            return
        if status != "completed":
            continue
        try:
            url = ((t.get("outputs") or [{}])[0].get("url")) or (t.get("metadata") or {}).get("url")
            data = MG.download(url)
            day = OUTPUTS / datetime.date.today().isoformat()
            day.mkdir(parents=True, exist_ok=True)
            path = day / ("%s_%s.mp4" % (datetime.datetime.now().strftime("%H%M%S"), safe_name(model)))
            path.write_bytes(data)
            # Wait briefly for the final charge.
            amount, cur = None, None
            for _ in range(8):
                b = t.get("billing") or {}
                if b.get("status") == "settled" and b.get("amount") not in (None, ""):
                    amount, cur = float(b["amount"]), str(b.get("currency") or "USD").upper()
                    break
                time.sleep(5)
                t = MG.video_get(task_id)
            if amount is not None and cur in ("USD", "$"):
                cny, est = amount * rate(), False
            elif amount is not None and cur in ("CNY", "RMB", "¥"):
                cny, est = amount, False
            else:
                cny, est = est_cny, True
            record_usage(model, "video", cny, est)
            n = st.add_video(path)
            send_video(chat_id, path)
            send_text(chat_id, "↑ 视频 V%d（%s · %s%s）\n已存：%s\n— 今天累计 %s" % (
                n, model, "实际扣费 " if not est else "", fmt_cny(cny, est), path,
                fmt_cny(spent_since(datetime.date.today().isoformat()))))
        except Exception as e:  # noqa
            log("视频收尾出错", traceback.format_exc())
            send_text(chat_id, "视频生成好了但下载/发送出错：%s" % str(e)[:200])
        return
    send_text(chat_id, "视频 30 分钟还没生成好（任务 %s），稍后发“花费”或去 ModelGo 后台看看。" % task_id)


def tool_get_spending():
    recs = usage_records()
    today = datetime.date.today().isoformat()
    month = today[:7]

    def summarize(prefix):
        by_model, by_kind = {}, {}
        for r in recs:
            if not r["t"].startswith(prefix):
                continue
            for key, d in ((r["model"], by_model), (r.get("kind", "?"), by_kind)):
                v = d.setdefault(key, {"次数": 0, "金额": 0.0})
                v["次数"] += 1
                v["金额"] += r["cny"] or 0
        for d in (by_model, by_kind):
            for v in d.values():
                v["平均每次"] = round(v["金额"] / v["次数"], 4) if v["次数"] else 0
                v["金额"] = round(v["金额"], 4)
        return {"总额": round(sum(v["金额"] for v in by_model.values()), 4), "按模型": by_model, "按类型": by_kind}
    first = recs[0]["t"] if recs else None
    return {"今天": summarize(today), "本月": summarize(month), "记录开始于": first,
            "说明": "金额是按实时单价估算（人民币）。kind: chat=对话调度, writer=写作, image=生图, video=视频。"
                    "记录只覆盖机器人搬到服务器之后；更早的和最准确的账单在 ModelGo 后台“用量统计”。"
                    "对话每次都要把说明书和最近聊天一起发给模型，所以单次通常 0.2–1 分钱；北京时间 9-12点、14-18点 deepseek-flash 价格×2。"}


def tool_list_models(args):
    kind = args["kind"]
    kw = (args.get("keyword") or "").lower()
    rec = load_models().get("recommend", {})
    marks = data_marks(kind)
    items = [m["model_id"] for m in CATALOG.list(kind)]
    if kw:
        items = [i for i in items if kw in i.lower() or kw in (CATALOG.get(i).get("display_name") or "").lower()]
    elif kind == "text":
        items = [i for i in items if i in rec or i in marks] + [i for i in items if i not in rec and i not in marks][:8]

    def key(i):
        r = CATALOG.rank_of(i)
        return r["rank"] if r else 9999
    items.sort(key=key)
    out = []
    for i in items[:30]:
        b = CATALOG.brief(i, rate())
        b["data_pick"] = " ".join(marks.get(i, []))
        b["note"] = rec.get(i, "")
        out.append(b)
    return {"price_updated": CATALOG.age_text(),
            "how_to_read": "quality=ModelGo评测榜排名（通用盲测）；data_pick=按排名+实时价格算出的最好/性价比/便宜够用",
            "models": out}


def tool_quote(args):
    m = load_models()
    kind = args["kind"]
    if kind == "image":
        model = args.get("model") or m["image_hq" if args.get("hq") else "image"]["primary"]
        n = int(args.get("count") or 1)
        cny, est = cost_image(model)
        return {"model": model, "count": n, "each": fmt_cny(cny, est),
                "total": fmt_cny((cny or 0) * n, est) if cny is not None else "价格未知"}
    if kind == "video":
        out = []
        models = [args["model"]] if args.get("model") else [m["video_draft"]["primary"], m["video_final"]["primary"]]
        for model in models:
            sec = int(args.get("duration") or 5)
            res = CATALOG.pick_resolution(model, args.get("resolution") or "720p")
            cny, est = cost_video(model, sec, res, "图生视频", True)
            out.append({"model": model, "spec": "%d秒 %s" % (sec, res), "price": fmt_cny(cny, est)})
        return {"quotes": out}
    model = args.get("model") or m["writer"]["primary"]
    p = CATALOG.text_price(model)
    if not p:
        return {"model": model, "price": "价格未知"}
    one = (4000 * p[0] + 2000 * p[1]) / 1e6 * rate()
    return {"model": model, "typical_script": "写一篇中等长度的内容（约输入4千、输出2千 token）%s" % fmt_cny(one, True)}


def tool_save_asset(st, args):
    cat = args["category"] if args["category"] in CATEGORIES else "其他"
    folder = ASSETS / cat / safe_name(args["name"])
    folder.mkdir(parents=True, exist_ok=True)
    existing = len([p for p in folder.iterdir() if p.suffix.lower() == ".png"])
    saved = 0
    for ref in args.get("images", []):
        for p in resolve_refs(st, [ref]):
            existing += 1
            shutil.copy(p, folder / ("%02d.png" % existing))
            saved += 1
    info_file = folder / "info.json"
    info = json.loads(info_file.read_text(encoding="utf-8")) if info_file.exists() else {}
    info["description"] = args.get("description") or info.get("description", "")
    info["updated"] = datetime.datetime.now().isoformat(timespec="seconds")
    info_file.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": saved > 0, "saved_images": saved, "folder": str(folder)}


def tool_remember(args):
    target, text = args["target"], args["text"].strip()
    if target in ("person", "project"):
        name = (args.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "要填 name"}
        where = BRAIN.page_append("people" if target == "person" else "projects", name, text)
    else:
        BRAIN.append(target, text)
        where = BRAIN.path(target).name
    return {"ok": True, "saved_to": where}


def tool_record_rejection(args):
    BRAIN.append("taste", "否决「%s」：%s" % (args["what"], args["reason"]), section="否决记录（每次说不好时记一句原因）")
    return {"ok": True, "note": "已记进品味档案。简单回一句“记下了”，然后按用户意思重做或等他指示。"}


def tool_save_skill(st, chat_id, args, turn):
    name = args["name"].strip()
    old = BRAIN.read_skill(name)
    convo = "\n".join("%s：%s" % ("用户" if m["role"] == "user" else "助手", (m["content"] if isinstance(m["content"], str) else "")[:1200])
                       for m in st.history[-14:])
    prompt = f"""根据下面这段对话，把刚完成的这件事写成一页“技能说明”，以后照着做就能得到同样好的结果。
格式（纯文本，不超过一页）：
---
name: {name}
description: 一句话说明什么时候用它（写进用户平时会说的话，方便以后匹配）
---
## 步骤
1. …（每步写清做什么，必要时写原因，比如“不要编数字，因为……”）
## 完成前检查
- …
## 要避开的错误
- 日期 + 用户纠正过的地方（对话里每一次纠正都要写进来）
用户补充要求：{args.get("hint") or "无"}
{"已有旧版本（在它基础上改进）：" + old if old else ""}

对话：
{convo}
"""
    msg = chat_call("writer", [{"role": "user", "content": prompt}], turn, kind="writer")
    text = (msg.get("content") or "").strip()
    if not text:
        return {"ok": False, "error": "没写出来"}
    where = BRAIN.save_skill(name, text)
    send_text(chat_id, "🧩 技能「%s」已保存（%s）：\n\n%s" % (name, where, text[:2500]))
    return {"ok": True, "note": "技能已发给用户看。提醒他：下次说“用%s技能…”就行；有不对的直接说，我会改进技能。" % name}


def tool_add_eval_case(st, args):
    great = ""
    if args.get("use_last_output_as_great") and getattr(st, "last_written", None):
        great = st.last_written["text"]
    cid = BRAIN.add_case(args["skill"], args["task"], great, args.get("notes", ""), bool(args.get("hard")))
    n = len(BRAIN.cases(args["skill"]))
    return {"ok": True, "case": cid, "total_cases": n,
            "note": "测试集现在 %d 题。建议攒到约20题，其中三分之一是难题/做错过的。" % n}


def judge_model_for(writer_model):
    return "gemini-4-neon" if writer_model.startswith("claude") else "claude-sonnet-5.5"


def tool_run_eval(st, chat_id, args, turn):
    skill = args["skill"]
    cases = BRAIN.cases(skill)
    if not cases:
        return {"ok": False, "error": "技能「%s」还没有测试题，先用“加入测试集”攒一些。" % skill}
    model = args.get("model") or load_models()["writer"]["primary"]
    runs = max(1, min(3, int(args.get("runs") or 1)))
    judge = judge_model_for(model)
    p = CATALOG.text_price(model) or (2, 10, 0.2)
    pj = CATALOG.text_price(judge) or (2, 10, 0.2)
    est = len(cases) * runs * ((5000 * p[0] + 2000 * p[1]) + (6000 * pj[0] + 400 * pj[1])) / 1e6 * rate()
    if not args.get("confirmed"):
        return {"ok": False, "need_confirm": True,
                "quote": "技能「%s」%d 题 × %d 次，写作 %s，裁判 %s，预计 %s" % (skill, len(cases), runs, model, judge, fmt_cny(est, True)),
                "note": "把报价告诉用户，确认后再 confirmed=true。"}
    threading.Thread(target=eval_worker, args=(chat_id, skill, model, judge, runs), daemon=True).start()
    send_text(chat_id, "🧪 开始跑测试：%s，%d 题 × %d 次，跑完把结果发你。" % (skill, len(cases), runs))
    return {"ok": True, "started": True, "note": "已告诉用户在跑，你不用再说。"}


def eval_worker(chat_id, skill, model, judge, runs):
    job_start()
    try:
        _eval_worker(chat_id, skill, model, judge, runs)
    except Exception as e:  # noqa
        log("测试出错", traceback.format_exc())
        send_text(chat_id, "测试跑出错了：%s" % str(e)[:200])
    finally:
        job_end()


def _eval_worker(chat_id, skill, model, judge, runs):
    turn = Turn()
    cases = BRAIN.cases(skill)
    skill_text = BRAIN.read_skill(skill)
    grader = BRAIN.grader(skill)
    rows, t0 = [], time.time()
    for c in cases:
        for r in range(runs):
            t1 = time.time()
            cost_before = sum(x[1] or 0 for x in turn.items)
            sys_w = "你是资深写作者。直接输出成品，不寒暄。\n用户的文风：\n%s\n品味：\n%s\n%s" % (
                BRAIN.read("voice", 1200), BRAIN.read("taste", 1200), ("按这个技能来做：\n" + skill_text) if skill_text else "")
            out = chat_call("writer", [{"role": "system", "content": sys_w}, {"role": "user", "content": c["input"]}],
                            turn, kind="eval", preferred=model)
            output = (out.get("content") or "").strip()
            jprompt = f"""你是严格的评审。{grader}
请只输出 JSON：{{"checks":[{{"q":1,"result":"PASS或FAIL","why":"一句话"}},...]}}

技能说明：
{skill_text or "（无）"}
用户的品味：
{BRAIN.read("taste", 1000)}
任务要求：
{c["input"]}
{("参考的好答案：" + chr(10) + c["great"]) if c["great"] else ""}
待评的输出：
{output}
"""
            jr = chat_call("writer", [{"role": "user", "content": jprompt}], turn, kind="eval", preferred=judge)
            raw = jr.get("content") or ""
            mm = re.search(r"\{.*\}", raw, re.S)
            checks = []
            try:
                checks = json.loads(mm.group(0))["checks"] if mm else []
            except (ValueError, KeyError):
                checks = []
            passed = sum(1 for k in checks if str(k.get("result", "")).upper().startswith("PASS"))
            total = len(checks) or 1
            rows.append({"case": c["id"], "run": r + 1, "pass": passed, "total": total,
                         "all_pass": passed == total and bool(checks),
                         "fails": [k.get("why", "") for k in checks if not str(k.get("result", "")).upper().startswith("PASS")],
                         "cost": sum(x[1] or 0 for x in turn.items) - cost_before, "secs": time.time() - t1})
    n = len(rows)
    case_rate = sum(1 for r in rows if r["all_pass"]) / n * 100
    check_rate = sum(r["pass"] for r in rows) / max(1, sum(r["total"] for r in rows)) * 100
    total_cost = sum(x[1] or 0 for x in turn.items)
    worst = sorted(rows, key=lambda r: r["pass"] / r["total"])[:3]
    lines = ["🧪 测试结果：技能「%s」" % skill,
             "写作模型 %s｜裁判 %s｜%d 题 × %d 次" % (model, judge, len(cases), runs),
             "全部通过的比例：%.0f%%　检查项通过率：%.0f%%" % (case_rate, check_rate),
             "花费：%s（平均每题 %s）　耗时：%d 秒" % (fmt_cny(total_cost, True), fmt_cny(total_cost / n, True), time.time() - t0),
             "", "最差的几题："]
    for w in worst:
        lines.append("· %s 第%d次：%d/%d 通过。%s" % (w["case"], w["run"], w["pass"], w["total"], "；".join(w["fails"])[:200]))
    if runs > 1:
        lines.append("\n同一题多次结果不一致的，说明不稳定，比平均分更值得关注。")
    lines.append("\n想对比别的模型：说“用 xxx 跑一遍这个测试”。")
    report = "\n".join(lines)
    BRAIN.save_result(skill, report + "\n\n" + json.dumps(rows, ensure_ascii=False, indent=1))
    send_text(chat_id, report)


def tool_set_model(args):
    model = args["model"].strip()
    if CATALOG.models and not CATALOG.get(model):
        return {"ok": False, "error": "ModelGo 目录里没有 %s，先用 list_models 查准确的模型 ID。" % model}
    want = ROLE_KIND[args["role"]]
    if CATALOG.get(model) and kind_of(CATALOG.get(model)) != want:
        return {"ok": False, "error": "%s 不是%s模型。" % (model, {"text": "文字", "image": "图片", "video": "视频"}[want])}
    m = load_models()
    m[args["role"]][args["slot"]] = model
    save_models(m)
    return {"ok": True, "role": args["role"], "model": model, "price": CATALOG.summary(model, rate())}


# ---------------------------------------------------------------- model news (动态)
OWNER_FILE = BASE / "owner.json"
DIGEST_FILE = BASE / "digest.json"


def remember_owner(chat_id):
    try:
        if not OWNER_FILE.exists() or json.loads(OWNER_FILE.read_text(encoding="utf-8")).get("chat_id") != chat_id:
            OWNER_FILE.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    except Exception:  # noqa
        pass


def snapshot():
    snap = {"models": {}, "picks": {}}
    for kind in ("text", "image", "video"):
        for m in CATALOG.list(kind):
            mid = m["model_id"]
            snap["models"][mid] = {"kind": kind,
                                   "discount": (m.get("promotion") or {}).get("discount_label") or "",
                                   "cost": CATALOG.unit_cost(mid, rate())}
        snap["picks"][kind] = CATALOG.recommend(kind, rate())
    return snap


def relevant_models():
    m = load_models()
    used = {m[r][s] for r in ROLES for s in ("primary", "backup")}
    ranked = set()
    for kind in ("image", "video"):
        ranked |= set((CATALOG.ranks or {}).get(kind, {}))
    ranked |= {i for i, r in (CATALOG.ranks or {}).get("text", {}).items() if r["rank"] <= 30}
    return used | ranked | set(m.get("recommend", {}))


def news_text(old):
    """What changed since the old snapshot. Returns '' if nothing worth saying."""
    new = snapshot()
    if not old:
        return ""
    kname = {"text": "文字", "image": "图片", "video": "视频"}
    rel = relevant_models()
    lines = []
    added = [i for i in new["models"] if i not in old["models"]]
    for i in added:
        lines.append("🆕 新%s模型 %s：%s · %s" % (kname[new["models"][i]["kind"]], i,
                                              CATALOG.summary(i, rate()), CATALOG.quality_text(i)))
    for i, cur in new["models"].items():
        if i in added or i not in rel:
            continue
        before = old["models"].get(i, {})
        if cur["discount"] and cur["discount"] != before.get("discount"):
            lines.append("🔥 %s %s：%s" % (i, cur["discount"], CATALOG.summary(i, rate())))
        elif before.get("discount") and not cur["discount"]:
            lines.append("⏰ %s 的折扣（%s）结束了，现在 %s" % (i, before["discount"], CATALOG.summary(i, rate())))
        elif before.get("cost") and cur["cost"] and abs(cur["cost"] - before["cost"]) / before["cost"] > 0.1:
            lines.append("💱 %s 价格 %s → %s" % (i, fmt_cny(before["cost"], True), fmt_cny(cur["cost"], True)))
    for kind, picks in new["picks"].items():
        for k, mid in picks.items():
            if old.get("picks", {}).get(kind, {}).get(k) not in (None, mid):
                lines.append("📈 %s%s变成了 %s（%s）" % (kname[kind], PICK_NAMES[k], mid, CATALOG.quality_text(mid)))
    removed = [i for i in old["models"] if i not in new["models"] and i in rel]
    for i in removed:
        lines.append("❌ %s 下架了" % i)
    return "\n".join(lines)


def load_digest():
    return json.loads(DIGEST_FILE.read_text(encoding="utf-8")) if DIGEST_FILE.exists() else {}


def save_digest(date):
    DIGEST_FILE.write_text(json.dumps({"date": date, "snap": snapshot()}, ensure_ascii=False), encoding="utf-8")


def digest_loop():
    """Once a day after 10:00 Beijing time, push model news if anything changed."""
    while True:
        try:
            bj = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)
            today = bj.date().isoformat()
            d = load_digest()
            if not d:
                save_digest(today)
            elif d.get("date") != today and bj.hour >= 10 and CATALOG.models:
                CATALOG.refresh(force=True)
                CATALOG.refresh_rankings(force=True)
                text = news_text(d.get("snap"))
                if text and OWNER_FILE.exists():
                    chat_id = json.loads(OWNER_FILE.read_text(encoding="utf-8"))["chat_id"]
                    send_text(chat_id, "☀️ 今日模型动态\n" + text + "\n\n发“推荐”看要不要换，发“模型 视频/图片”看详情。")
                save_digest(today)
        except Exception:  # noqa
            log("动态出错", traceback.format_exc())
        time.sleep(1200)


def dynamics_text():
    d = load_digest()
    text = news_text(d.get("snap")) if d else ""
    since = d.get("date", "") if d else ""
    promos = []
    for kind in ("video", "image", "text"):
        for m in CATALOG.list(kind):
            label = (m.get("promotion") or {}).get("discount_label")
            if label and m["model_id"] in relevant_models():
                promos.append("· %s %s：%s" % (m["model_id"], label, CATALOG.quality_text(m["model_id"])))
    out = ["自 %s 以来的变化：" % since if since else "变化：", text or "（没有新变化）", "",
           "正在打折的（只列评测榜上的和你在用的）："] + (promos or ["（无）"])
    out.append("\n每天北京时间 10 点后有变化会自动推送给你。")
    return "\n".join(out)


# ---------------------------------------------------------------- self-restart (no double-click needed)
ACTIVE = {"n": 0}
ACTIVE_LOCK = threading.Lock()
WATCH_FILES = ["bot.py", "catalog.py", "modelgo.py"]


def job_start():
    with ACTIVE_LOCK:
        ACTIVE["n"] += 1


def job_end():
    with ACTIVE_LOCK:
        ACTIVE["n"] = max(0, ACTIVE["n"] - 1)


def _mtimes():
    return {f: (BASE / f).stat().st_mtime for f in WATCH_FILES if (BASE / f).exists()}


RESTART = {"want": False, "by": None}


def restart_when_idle(reason, chat_id=None):
    RESTART["want"] = True
    RESTART["by"] = chat_id
    log("准备重启：", reason)


def watcher_loop():
    """Restart automatically when code files change, once no job is running.
    start.bat brings the bot back up with the new code."""
    base = _mtimes()
    while True:
        time.sleep(15)
        try:
            if _mtimes() != base and not RESTART["want"]:
                restart_when_idle("代码已更新")
            if RESTART["want"] and ACTIVE["n"] == 0:
                owner = None
                if OWNER_FILE.exists():
                    owner = json.loads(OWNER_FILE.read_text(encoding="utf-8")).get("chat_id")
                target = RESTART["by"] or owner
                if target:
                    send_text(target, "🔄 机器人正在重启以加载新版本，约 20 秒后回来。")
                (BASE / "restart_notice.json").write_text(json.dumps({"chat_id": target}), encoding="utf-8")
                log("重启")
                os._exit(3)
        except Exception:  # noqa
            log("监视出错", traceback.format_exc())


# ---------------------------------------------------------------- self update (飞书里发“更新”)
UPDATE_SCRIPT = Path("/opt/ai-producer/update_github.sh")
UPDATE_LOG = BASE / "update.log"
DEFAULT_REPO = "xiaozesiwo-lang/ai-assistant"


def self_update(chat_id):
    if not UPDATE_SCRIPT.exists() or not shutil.which("systemd-run"):
        send_text(chat_id, "这台机器上不能自动更新（只有腾讯云服务器上可以）。")
        return
    if ACTIVE["n"] > 1:
        send_text(chat_id, "还有 %d 个任务在跑，等它们做完再发“更新”。" % (ACTIVE["n"] - 1))
        return
    repo_file = UPDATE_SCRIPT.parent / "github_repo.txt"
    arg = "" if repo_file.exists() and repo_file.read_text(encoding="utf-8").strip() else " " + DEFAULT_REPO
    try:
        UPDATE_LOG.unlink()
    except FileNotFoundError:
        pass
    (BASE / "restart_notice.json").write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    cmd = "bash %s%s > %s 2>&1; echo \"EXIT=$?\" >> %s" % (UPDATE_SCRIPT, arg, UPDATE_LOG, UPDATE_LOG)
    # 用 systemd-run 在机器人进程外面跑，重启机器人时更新脚本不会被一起杀掉
    r = subprocess.run(["systemd-run", "--unit=ai-producer-update-%d" % int(time.time()), "--collect",
                        "bash", "-c", cmd], capture_output=True, text=True)
    if r.returncode != 0:
        (BASE / "restart_notice.json").unlink(missing_ok=True)
        send_text(chat_id, "启动更新失败：%s" % (r.stderr or r.stdout)[:300])
        return
    send_text(chat_id, "⏳ 正在从 GitHub 拉最新代码，大约 1 分钟。成功的话我会重启，回来时告诉你版本号。")
    threading.Thread(target=_watch_update, args=(chat_id,), daemon=True).start()


def _watch_update(chat_id):
    for _ in range(60):
        time.sleep(5)
        txt = read_text(UPDATE_LOG)
        m = re.search(r"EXIT=(\d+)", txt)
        if m:
            if m.group(1) != "0":
                (BASE / "restart_notice.json").unlink(missing_ok=True)
                tail = "\n".join(txt.strip().splitlines()[-6:])
                send_text(chat_id, "❌ 更新没成功，还在用旧版本 v%s：\n%s" % (VERSION, tail[-600:]))
            return
    send_text(chat_id, "更新好像卡住了（5 分钟没结果）。发“状态”看看版本号，还是旧的就过会儿再发一次“更新”。")


# ---------------------------------------------------------------- studios & cards
STUDIO_FILE = BASE / "studios.json"
STUDIO_LOCK = threading.Lock()
STUDIO_DEFAULTS = {
    "image": {"aspect": "3:4", "count": 1, "res": "2K", "optimize": True},
    "video": {"duration": 5, "resolution": "720p", "aspect": "9:16", "audio": True, "optimize": True},
    "replicate": {"aspect": "auto", "res": "2K", "style": "layout"},
}
ASPECTS = {"image": ["1:1", "3:4", "4:3", "9:16", "16:9"], "video": ["9:16", "16:9", "1:1"],
           "replicate": ["auto", "1:1", "3:4", "9:16"]}
PENDING_JOBS = {}   # id -> (chat_id, kind, args, created)


def load_studios():
    try:
        return json.loads(STUDIO_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa
        return {}


def save_studios(d):
    with STUDIO_LOCK:
        STUDIO_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def studio_of(chat_id):
    cfg = load_studios().get(chat_id)
    if cfg:
        cfg = dict(STUDIO_DEFAULTS[cfg["mode"]], **cfg)
    return cfg


def set_studio(chat_id, mode):
    d = load_studios()
    if mode is None:
        d.pop(chat_id, None)
    else:
        role = "video_draft" if mode == "video" else "image"
        old = d.get(chat_id) or {}
        cfg = old if old.get("mode") == mode else dict(STUDIO_DEFAULTS[mode], mode=mode, model=load_models()[role]["primary"])
        d[chat_id] = cfg
    save_studios(d)
    return d.get(chat_id)


def update_studio(chat_id, **kw):
    d = load_studios()
    if chat_id in d:
        d[chat_id].update(kw)
        save_studios(d)
    return d.get(chat_id)


def short_price(mid):
    c = CATALOG.unit_cost(mid, rate())
    if c is None:
        return "价格未知"
    k = kind_of(CATALOG.get(mid) or {})
    return "¥%.2f%s" % (c, {"image": "/张", "video": "/5秒", "text": "/次"}.get(k, ""))


def model_options(kind, current=None, limit=25):
    marks = data_marks(kind)
    ids = [m["model_id"] for m in CATALOG.list(kind)]

    def key(i):
        r = CATALOG.rank_of(i)
        return (i != current, i not in marks, r["rank"] if r else 9999, i)
    ids.sort(key=key)
    if kind == "text":
        rec = load_models().get("recommend", {})
        using = {load_models()[r]["primary"] for r in ROLES}
        ids = [i for i in ids if i in marks or i in rec or i in using or i == current] or ids
    opts = []
    for i in ids[:limit]:
        r = CATALOG.rank_of(i)
        tag = "".join(x[0] for x in marks.get(i, []))
        label = "%s%s · %s%s" % (tag + " " if tag else "", i, short_price(i), (" · 第%d名" % r["rank"]) if r else "")
        opts.append({"text": {"tag": "plain_text", "content": label[:60]}, "value": i})
    return opts


def _btn(text, value, primary=False):
    return {"tag": "button", "text": {"tag": "plain_text", "content": text},
            "type": "primary" if primary else "default", "value": value}


def _select(placeholder, options, value, initial=None):
    el = {"tag": "select_static", "placeholder": {"tag": "plain_text", "content": placeholder},
          "options": options, "value": value}
    if initial and any(o["value"] == initial for o in options):
        el["initial_option"] = initial
    return el


def studio_card(chat_id):
    cfg = studio_of(chat_id)
    mode = cfg["mode"]
    if mode == "replicate":
        return replicate_card(chat_id)
    kind = "image" if mode == "image" else "video"
    mid = cfg["model"]
    r = CATALOG.rank_of(mid)
    title = "🖼 图片工作室" if mode == "image" else "🎬 视频工作室"
    opt = "开" if cfg.get("optimize", True) else "关"
    if mode == "image":
        res = cfg["res"] if supports_4k(mid) else "2K"
        each, e = cost_image(mid, res)
        now = "当前：**%s**%s\n%s · 比例 %s · 每次 %d 张 · 每张约 %s\n提示词优化：%s（你说一句大白话，我按“出图提示词”技能补全细节再画）\n先发图再发文字 = 用它当参考图；不满意直接说哪里不好，我会改着重画并记住。" % (
            mid, (" · 第%d名" % r["rank"]) if r else "", res, cfg["aspect"], cfg["count"],
            fmt_cny(each, e) if each is not None else "未知", opt)
    else:
        res = CATALOG.pick_resolution(mid, cfg["resolution"])
        cny, est = cost_video(mid, cfg["duration"], res, "文生视频", cfg["audio"])
        now = "当前：**%s**%s\n%d秒 · %s · %s · %s　每条约 %s\n提示词优化：%s\n发文字 = 文生视频；先发一张图再发文字 = 用它当首帧。每次先报价，点确认才生成。" % (
            mid, (" · 第%d名" % r["rank"]) if r else "", cfg["duration"], res, cfg["aspect"],
            "带声音" if cfg["audio"] else "无声", fmt_cny(cny, est), opt)
    els = [{"tag": "div", "text": {"tag": "lark_md", "content": now}},
           {"tag": "action", "actions": [_select("换模型（🏆质量 💰性价比 🪙便宜）", model_options(kind, mid),
                                                 {"k": "model", "c": chat_id}, mid)]},
           {"tag": "action", "actions": [_btn(a, {"k": "aspect", "v": a, "c": chat_id}, a == cfg["aspect"])
                                         for a in ASPECTS[kind]]}]
    if mode == "image":
        els.append({"tag": "action", "actions": [_btn("%d张" % n, {"k": "count", "v": n, "c": chat_id}, n == cfg["count"])
                                                 for n in (1, 2, 4)]})
        if supports_4k(mid):
            els.append({"tag": "action", "actions": [_btn(x, {"k": "res", "v": x, "c": chat_id}, x == cfg["res"])
                                                     for x in ("2K", "4K")]})
        else:
            els.append({"tag": "div", "text": {"tag": "plain_text", "content": "（这个模型不支持选 4K，要 4K 请换豆包 Seedream）"}})
    else:
        els.append({"tag": "action", "actions": [_btn("%d秒" % n, {"k": "duration", "v": n, "c": chat_id}, n == cfg["duration"])
                                                 for n in (5, 10)] +
                    [_btn(x, {"k": "resolution", "v": x, "c": chat_id}, x == cfg["resolution"]) for x in ("720p", "1080p")] +
                    [_btn("有声" if not cfg["audio"] else "静音", {"k": "audio", "v": not cfg["audio"], "c": chat_id})]})
    els.append({"tag": "action", "actions": [_btn("提示词优化：%s" % opt, {"k": "optimize", "v": not cfg.get("optimize", True), "c": chat_id},
                                                  cfg.get("optimize", True))]})
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "价格实时（%s）；排名来自 ModelGo 评测榜。发“设置”再调出这张卡片。" % CATALOG.age_text()}]})
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue" if mode == "image" else "purple"},
            "elements": els}


def defaults_card():
    m = load_models()
    cur = m["chat"]["primary"]
    els = [{"tag": "div", "text": {"tag": "lark_md", "content": "**聊天模型**：%s（%s）\n点下拉直接换，马上生效。🏆质量最好 💰性价比最高 🪙便宜够用；价格实时。" % (cur, short_price(cur))}},
           {"tag": "action", "actions": [_select("换聊天模型", model_options("text", cur), {"k": "role", "r": "chat"}, cur)]},
           {"tag": "note", "elements": [{"tag": "plain_text", "content": "出图、出视频的模型在各自的工作室群里选（发“开图片窗口”“开视频窗口”）。写长文会自动用写作模型 %s。" % m["writer"]["primary"]}]}]
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": "⚙️ 聊天模型"}, "template": "turquoise"}, "elements": els}


def confirm_card(job_id, title, quote):
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "orange"},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": quote}},
                         {"tag": "action", "actions": [_btn("✅ 确认生成", {"k": "go", "id": job_id}, True),
                                                       _btn("取消", {"k": "cancel", "id": job_id})]}]}


def send_card(chat_id, card):
    return send(chat_id, "interactive", card)


IMAGE_PROMPT_SKILL = """---
name: 出图提示词
description: 图片工作室里把用户的一句大白话改写成详细出图提示词时用（v2）
---
## 先判断
1. 用户是“新要一张图”，还是对上一张提意见（“太假了”“脸瘦一点”“换个背景”“再来一张”）。提意见就在上一版提示词上只改他说的地方，其余一字不动，不要从头写。
2. 用户说了的东西一律保留，不准改掉或“优化”掉（人物、数量、颜色、文字、风格、比例）。
3. 有参考图时先看图：说清每张图的角色，例如“图1是产品，必须完全保持外观、颜色、logo、材质和结构不变”“图2只参考构图和光线”。产品图永远放第一优先级。

## 写法（Seedream 这类模型最吃这一套）
- 用完整的中文自然语言句子写成一段，不要堆关键词，不要用逗号罗列一串形容词。
- 只定一个视觉方向，不要把互相冲突的风格写在一起。
- 按这个顺序写：主体是谁/是什么 → 在做什么、姿态和表情 → 在哪里、背景有什么 → 光线（来自哪个方向、什么时间、软硬、色温）→ 镜头（景别、机位高低、角度、焦段、景深）→ 色调与质感 → 用途（电商主图/详情页/海报/社媒）。
- 光线要写具体，例如“傍晚低角度暖光从画面左侧打来，面部有柔和的明暗过渡”，不要只写“光线好”。
- 默认是真实摄影：写出真实皮肤纹理、自然的衣物褶皱、轻微的胶片颗粒或手机拍摄的随手感；不要“完美无瑕”“8K 超清 大师杰作”这类空话，它们只会让画面更假、更塑料。
- 画面里默认不要任何文字、水印、logo（产品本身自带的除外）。用户明确要文字时，把要出现的字用中文引号原样写出来，并说明字的位置、大小和字体风格。
- 不要写“不要……”这类否定句来排除东西，直接描述想要的样子。
- 每次换一点不同的细节（服装、场景、光线、机位），不要每张都一样。

## 电商图额外要点
- 产品是主角：写清楚产品在画面中的位置、大小占比和朝向，确保关键卖点部位清晰可见。
- 场景和道具要和产品的使用场景相关、真实可信，不要堆无关的装饰。
- 主图偏干净、主体突出；详情页和种草图偏生活场景、有人在用。

## 完成前检查
- 用户原话里的每个要求都在提示词里
- 没有自相矛盾的描述
- 长度 100~250 字
## 要避开的错误
"""

OLD_IMAGE_PROMPT_SKILL = """---
name: 出图提示词
description: 图片工作室里把用户的一句大白话改写成详细出图提示词时用
---
## 步骤
1. 先判断用户这句话是“新要一张图”，还是对上一张图提意见（“太假了”“脸瘦一点”“换个背景”“再来一张”）。提意见就在上一版提示词上改，不要从头写。
2. 用户说了的东西一律保留，不准改掉（人物、数量、颜色、文字、风格）。
3. 用户没说的，补全成一个具体的画面，按这个顺序写成一段中文：主体（年龄、长相、发型、表情）→ 服装 → 动作姿势 → 场景和背景 → 光线 → 镜头（景别、角度、焦段、景深）→ 风格与质感。
4. 默认写成真实摄影照片：自然光、真实皮肤纹理、毛孔细节、不过度磨皮，避免网红脸、塑料感、AI 感。
5. 有参考图时，写清楚参考图里哪些要保持一致（人物长相、产品外观），只改用户要求改的部分。
6. 画面里默认不出现文字、水印、logo，除非用户明确要。
7. 每次换一点不同的细节（服装、场景、光线），不要每次都一样。
## 完成前检查
- 用户原话里的每个要求都在提示词里
- 没有自相矛盾的描述
- 长度 80~200 字
## 要避开的错误
"""

VIDEO_PROMPT_SKILL = """---
name: 视频提示词
description: 视频工作室里把用户的一句话改写成视频生成提示词时用
---
## 步骤
1. 判断是新视频还是对上一条提意见；提意见就在上一版上改。
2. 用户说了的一律保留。
3. 按顺序写成一段中文：主体和外观 → 动作（写清起止，5 秒只放 1~2 个动作）→ 场景 → 镜头运动（推、拉、跟、环绕、固定）→ 光线和氛围 → 风格。
4. 动作要符合物理常识，避免多人复杂交互、手部特写、快速大幅动作这类容易崩的内容。
5. 有首帧图时，只描述“接下来怎么动”，不要重新描述画面里已有的东西。
6. 默认不出现字幕和文字。
## 完成前检查
- 动作数量和时长匹配
- 镜头运动只有一种
## 要避开的错误
"""


def _skill_body(text):
    return text.split("## 要避开的错误")[0].strip()


def ensure_prompt_skills():
    for name, text in (("出图提示词", IMAGE_PROMPT_SKILL), ("视频提示词", VIDEO_PROMPT_SKILL),
                       ("电商复刻", REPLICATE_SKILL)):
        if not BRAIN.read_skill(name):
            BRAIN.save_skill(name, text)
    # 出图提示词升级到 v2：只在用户没手动改过正文时升级，保留“要避开的错误”里记下的内容
    cur = BRAIN.read_skill("出图提示词")
    if cur and _skill_body(cur) == _skill_body(OLD_IMAGE_PROMPT_SKILL):
        tail = cur.split("## 要避开的错误", 1)[1] if "## 要避开的错误" in cur else ""
        BRAIN.save_skill("出图提示词", IMAGE_PROMPT_SKILL.rstrip() + tail.rstrip("\n").rstrip() + "\n")


def optimize_prompt(st, mode, text, n_refs, turn, ref_paths=None):
    """Cheap model turns plain words into a detailed prompt using the editable skill + taste.
    Returns (prompt, feedback_or_empty)."""
    skill = "出图提示词" if mode == "image" else "视频提示词"
    last = getattr(st, "last_prompt", None) or "（无）"
    prompt = f"""{BRAIN.read_skill(skill)}

用户的品味（一定要照顾到，尤其是否决记录）：
{BRAIN.read("taste", 1500)}

上一版提示词：{last}
用户这次说：{text}
附带参考图：{n_refs} 张（如果下面附了图片，按顺序就是图1、图2……，先看清楚再写）

只输出 JSON：{{"prompt": "最终提示词", "feedback": "如果用户在否定或批评上一张，用一句话写下他不满意的原因（尽量用他的原话）；否则空字符串"}}"""
    parts = [{"type": "text", "text": prompt}]
    for pth in (ref_paths or [])[:6]:
        parts.append({"type": "image_url", "image_url": {"url": to_data_uri(pth, 1024)}})
    content = parts if len(parts) > 1 else prompt
    # 用写作模型（默认 Claude Sonnet）来写提示词：审美更好，每次几分钱；失败自动退回便宜模型
    try:
        msg = chat_call("writer", [{"role": "user", "content": content}], turn, kind="writer")
    except Exception as e:  # noqa
        log("提示词优化改用便宜模型", e)
        msg = chat_call("chat", [{"role": "user", "content": content}], turn)
    raw = msg.get("content") or ""
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    out = (data.get("prompt") or "").strip() or text
    return out, (data.get("feedback") or "").strip()


def studio_generate(chat_id, st, text):
    cfg = studio_of(chat_id)
    pending = [i for i in st.pending if i in st.images]
    st.pending = []
    refs = ["#%d" % i for i in pending]
    turn = Turn()
    prompt = text
    if cfg.get("optimize", True):
        prompt, feedback = optimize_prompt(st, cfg["mode"], text, len(refs), turn,
                                           [st.images[i]["path"] for i in pending])
        if feedback:
            BRAIN.append("taste", "否决「%s」：%s" % ("图片" if cfg["mode"] == "image" else "视频", feedback),
                         section="否决记录（每次说不好时记一句原因）")
        send_text(chat_id, "📝 提示词：%s%s" % (prompt, "\n（已记下：%s）" % feedback if feedback else ""))
    st.last_prompt = prompt
    if cfg["mode"] == "image":
        args = {"prompt": prompt, "references": refs, "aspect_ratio": cfg["aspect"], "count": cfg["count"],
                "model": cfg["model"], "quality": "normal", "res": cfg.get("res", "2K")}
        res = tool_generate_image(st, chat_id, args, turn)
        if res.get("need_confirm"):
            jid = "%d" % (time.time() * 1000)
            PENDING_JOBS[jid] = (chat_id, "image", dict(args, confirmed=True), time.time())
            send_card(chat_id, confirm_card(jid, "这次超过确认线", res["quote"]))
            return
    else:
        args = {"prompt": prompt, "first_frame": refs[0] if len(refs) == 1 else None,
                "references": refs if len(refs) > 1 else [], "duration": cfg["duration"],
                "resolution": cfg["resolution"], "aspect_ratio": cfg["aspect"], "audio": cfg["audio"],
                "model": cfg["model"], "confirmed": False}
        res = tool_generate_video(st, chat_id, args, turn)
        jid = "%d" % (time.time() * 1000)
        PENDING_JOBS[jid] = (chat_id, "video", dict(args, confirmed=True), time.time())
        send_card(chat_id, confirm_card(jid, "🎬 确认生成视频？", res.get("quote", "")))
        return
    footer = turn.footer()
    if footer:
        send_text(chat_id, footer)


def run_pending(jid):
    job = PENDING_JOBS.pop(jid, None)
    if not job:
        return
    chat_id, kind, args, _t = job
    st = state_for(chat_id)
    job_start()
    try:
        with st.lock:
            turn = Turn()
            if kind == "image":
                tool_generate_image(st, chat_id, args, turn)
            elif kind == "replicate":
                replicate_run(chat_id, st, args, turn)
            else:
                tool_generate_video(st, chat_id, args, turn)
            if turn.footer():
                send_text(chat_id, turn.footer())
    except ModelGoError as e:
        send_text(chat_id, "模型调用出错了：%s" % str(e)[:300])
    except Exception as e:  # noqa
        log("生成出错", traceback.format_exc())
        send_text(chat_id, "出错了：%s" % str(e)[:300])
    finally:
        job_end()


def apply_card_action(value, option):
    """Returns (toast, new_card or None)."""
    k = (value or {}).get("k")
    if k == "role":
        role = value["r"]
        if not option or not CATALOG.get(option):
            return "没选中模型", None
        m = load_models()
        if m[role]["primary"] != option:
            m[role]["backup"], m[role]["primary"] = m[role]["primary"], option
            save_models(m)
        return "%s 已换成 %s" % (ROLES[role], option), defaults_card()
    if k in ("model", "aspect", "count", "duration", "resolution", "audio", "res", "optimize", "style"):
        c = value["c"]
        if not studio_of(c):
            return "这个窗口已不是工作室", None
        v = option if k == "model" else value.get("v")
        if k == "model" and not CATALOG.get(v or ""):
            return "没选中模型", None
        update_studio(c, **{k: v})
        return "已切换", studio_card(c)
    if k == "go":
        if value["id"] not in PENDING_JOBS:
            return "这个已经处理过或过期了", None
        POOL.submit(run_pending, value["id"])
        return "开始生成，好了自动发你", None
    if k == "cancel":
        PENDING_JOBS.pop(value.get("id"), None)
        return "已取消", None
    return "未知操作", None


def on_card_action(data):
    try:
        ev = data.event
        value = ev.action.value or {}
        if isinstance(value, str):
            value = json.loads(value)
        toast, card = apply_card_action(value, getattr(ev.action, "option", None))
    except Exception as e:  # noqa
        log("卡片出错", traceback.format_exc())
        toast, card = "出错了：%s" % str(e)[:60], None
    resp = {"toast": {"type": "info", "content": toast}}
    if card:
        resp["card"] = {"type": "raw", "data": card}
    return P2CardActionTriggerResponse(resp)


def create_studio_group(chat_id, mode, open_id):
    name = {"image": "🖼 图片工作室", "video": "🎬 视频工作室", "replicate": "🪞 复刻工作室"}[mode]
    if CreateChatRequest and open_id:
        try:
            req = (CreateChatRequest.builder().user_id_type("open_id").set_bot_manager(True)
                   .request_body(CreateChatRequestBody.builder().name(name).chat_mode("group").chat_type("private")
                                 .user_id_list([open_id]).build()).build())
            resp = FEISHU.im.v1.chat.create(req)
            if resp.success():
                gid = resp.data.chat_id
                set_studio(gid, mode)
                if mode == "replicate":
                    send_card(gid, studio_card(gid))
                    send_text(gid, REPLICATE_GUIDE)
                else:
                    send_text(gid, "这是你的%s。直接发描述就开始做，不用 @ 我。" % name)
                    send_card(gid, studio_card(gid))
                send_text(chat_id, "✅ 已建好群「%s」，去飞书消息列表里找它。" % name)
                return
            log("建群失败", resp.code, resp.msg)
        except Exception:  # noqa
            log("建群出错", traceback.format_exc())
    send_text(chat_id, "我建不了群（可能缺少建群权限）。你可以自己建：\n1. 飞书右上角 ＋ → 创建群组，名字随意\n2. 群设置 → 群机器人 → 添加机器人，选我\n3. 在群里 @我 发“设为%s窗口”" % {"image": "图片", "video": "视频", "replicate": "复刻"}[mode])


def studio_command(chat_id, st, t, open_id=None):
    if t in ("开图片窗口", "图片窗口", "图片工作室"):
        create_studio_group(chat_id, "image", open_id)
    elif t in ("开视频窗口", "视频窗口", "视频工作室"):
        create_studio_group(chat_id, "video", open_id)
    elif t in ("开复刻窗口", "复刻窗口", "复刻工作室"):
        create_studio_group(chat_id, "replicate", open_id)
    elif t in ("设为复刻窗口", "设成复刻窗口"):
        set_studio(chat_id, "replicate")
        st.rep = None
        send_card(chat_id, studio_card(chat_id))
        send_text(chat_id, REPLICATE_GUIDE)
    elif t in ("设为图片窗口", "设成图片窗口"):
        set_studio(chat_id, "image")
        send_card(chat_id, studio_card(chat_id))
    elif t in ("设为视频窗口", "设成视频窗口"):
        set_studio(chat_id, "video")
        send_card(chat_id, studio_card(chat_id))
    elif t in ("取消窗口", "设为聊天窗口", "普通模式"):
        set_studio(chat_id, None)
        send_text(chat_id, "这里恢复成普通聊天。")
    elif t in ("设置", "选模型", "模型", "/模型", "/设置"):
        send_card(chat_id, studio_card(chat_id) if studio_of(chat_id) else defaults_card())
    else:
        return False
    return True


# ---------------------------------------------------------------- 电商复刻（复刻窗口）
REPLICATE_SKILL = """---
name: 电商复刻
description: 复刻窗口里，看着一张参考图（别人的主图/详情图）和用户的产品图，写出给生图模型的提示词
---
## 两种模式
- 排版复刻（带文案）：复刻参考图的文案排版结构、字体风格、字号比例、信息层级、色块布局、光影特效、元素位置关系，保留原图的视觉节奏和转化逻辑。文字内容根据用户产品的属性、外观、材质和卖点重新原创，不能照抄参考图的文字。
- 构图复刻（不带字）：只复刻参考图的构图、机位角度和高度、景别、光线方向和质感、色调氛围、产品摆放方式。画面里不出现任何文字、水印、logo。人物、场景、道具换成新的，跟参考图相似但不雷同。
## 共同铁则
1. 产品一致性最高优先级：产品的造型、结构细节、材质质感、颜色纹理和产品图完全一致，只允许改背景、场景、光影、角度和摆放。
2. 不复制参考图里的产品、文案内容和人物长相。
3. 有的屏可以不放产品本体，用功能或材质的可视化来表达（参考图本身就是这样时）。
4. 真实商业摄影质感，不要 AI 感、塑料感；无变形、无水印、无边框。
## 写提示词的步骤
1. 先看参考图：它是哪种屏（封面主图/卖点屏/场景屏/细节屏/参数屏/尺寸屏…），版面怎么分区，文字在哪、几层、多大，产品在画面哪里、多大、什么角度，光从哪来、什么色调。
2. 再看产品图：品类、外观、颜色、材质、可能的卖点。用户写了卖点就用用户的，不要编造参数和数字。
3. 写成一段中文提示词，开头说明“图1是排版/构图参考，图2起是要展示的产品”，然后把上面看到的版面、位置、光影、色调具体写出来；排版复刻模式要把每一处文字的具体内容写出来（用中文引号括起来），文字短而有力。
4. 长度 150~400 字。
## 要避开的错误
"""

REPLICATE_GUIDE = """🪞 复刻怎么用：
1. 先发产品图（1~3 张，白底或实拍都行），可以顺便打一行卖点，比如“卖点：316不锈钢，12小时保温”
2. 发完说“好了”
3. 再发要复刻的参考图（别人的主图或详情图，一次最多 10 张）
4. 发完说“开始”，每张参考图出一张对应的图

其他说法：
· 重做 3 —— 第 3 张再出一次
· 再来一遍 —— 同一批参考图全部重出
· 换产品 —— 从第 1 步重新开始
· 上面卡片可切换：排版复刻（带文案）/ 构图复刻（不带字）、比例、模型"""

REPLICATE_STYLES = {"layout": "排版复刻·带文案", "scene": "构图复刻·不带字"}
REPLICATE_MAX_REFS = 10
REPLICATE_POOL = ThreadPoolExecutor(max_workers=3)
DONE_WORDS = ("好了", "好", "完了", "发完了", "就这些", "ok", "OK", "下一步", "产品好了")
START_WORDS = ("开始", "开跑", "生成", "开始吧", "好了", "复刻", "出图", "go", "GO")


def replicate_card(chat_id):
    cfg = studio_of(chat_id)
    mid = cfg["model"]
    res = cfg.get("res", "2K") if supports_4k(mid) else "2K"
    each, e = cost_image(mid, res)
    style = cfg.get("style", "layout")
    aspect = cfg.get("aspect", "auto")
    now = "模式：**%s**\n模型：**%s** · %s · 每张约 %s（另加一次看图写提示词，几分钱）\n比例：%s\n不知道怎么用就发“怎么用”。" % (
        REPLICATE_STYLES.get(style, style), mid, res, fmt_cny(each, e) if each is not None else "未知",
        "跟参考图一样" if aspect == "auto" else aspect)
    els = [{"tag": "div", "text": {"tag": "lark_md", "content": now}},
           {"tag": "action", "actions": [_btn(v, {"k": "style", "v": k, "c": chat_id}, k == style)
                                         for k, v in REPLICATE_STYLES.items()]},
           {"tag": "action", "actions": [_select("换生图模型（🏆质量 💰性价比 🪙便宜）", model_options("image", mid),
                                                 {"k": "model", "c": chat_id}, mid)]},
           {"tag": "action", "actions": [_btn("同参考图" if a == "auto" else a, {"k": "aspect", "v": a, "c": chat_id}, a == aspect)
                                         for a in ASPECTS["replicate"]]}]
    if supports_4k(mid):
        els.append({"tag": "action", "actions": [_btn(x, {"k": "res", "v": x, "c": chat_id}, x == cfg.get("res", "2K"))
                                                 for x in ("2K", "4K")]})
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "带文案排版建议用 doubao-seedream-5.0-pro（图内文字更稳）；不带字的构图复刻用 doubao-seedream-5.5 性价比高。发“设置”再调出这张卡片。"}]})
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": "🪞 复刻工作室"}, "template": "orange"},
            "elements": els}


def nearest_aspect(path):
    try:
        w, h = Image.open(path).size
    except Exception:  # noqa
        return "3:4"
    r = w / float(h)
    best, diff = "3:4", 9.0
    for a in ASPECTS["image"]:
        x, y = a.split(":")
        d = abs((float(x) / float(y)) - r) / r
        if d < diff:
            best, diff = a, d
    return best


def replicate_planners():
    m = load_models()
    v = m.get("vision") or {}
    order = [v.get("primary"), v.get("backup"), "gemini-4-hydrogen", m["chat"]["backup"], m["chat"]["primary"]]
    out = []
    for x in order:
        if x and x not in out:
            out.append(x)
    return out


def replicate_fallback_prompt(style, n_prod, notes):
    prod = "图2" if n_prod == 1 else "图2到图%d" % (n_prod + 1)
    if style == "layout":
        body = ("图1是排版参考，%s是要展示的产品。精准复刻图1的文案排版结构、字体风格、字号比例、信息层级、色块布局、光影特效和元素位置关系；"
                "禁止复制图1的产品、文案内容和人物长相，文字内容根据%s产品的外观、材质和卖点重新原创，短而有力，清晰锐利。") % (prod, prod)
    else:
        body = ("图1是构图参考，%s是要展示的产品。复刻图1的构图、机位角度和高度、景别、光线方向、色调质感和产品摆放方式；"
                "人物、场景、道具换成新的，相似但不雷同；画面里不出现任何文字、水印、logo。") % prod
    tail = "产品必须和%s完全一致：造型、结构细节、材质质感、颜色纹理都不能改，只能改背景、场景、光影、角度和摆放。真实商业摄影质感，无变形、无AI感。" % prod
    if notes:
        tail += "产品信息：%s。" % notes
    return body + tail


def replicate_plan(ref_path, prod_paths, style, notes, extra, turn):
    """Look at the reference + product and write a prompt for the image model."""
    skill = BRAIN.read_skill("电商复刻") or REPLICATE_SKILL
    task = """{skill}

这次的模式：{mode}
用户写的产品信息/卖点：{notes}
用户这次的额外要求：{extra}
图片顺序：第1张是参考图，后面 {n} 张是用户的产品图（生图时也按这个顺序：图1=参考，图2起=产品）。

只输出 JSON：{{"screen": "参考图是哪种屏，几个字", "prompt": "给生图模型的完整中文提示词"}}""".format(
        skill=skill, mode=REPLICATE_STYLES.get(style, style), notes=notes or "（没写，从产品图判断，不要编参数）",
        extra=extra or "（无）", n=len(prod_paths))
    parts = [{"type": "text", "text": task}]
    for pth in [ref_path] + list(prod_paths):
        parts.append({"type": "image_url", "image_url": {"url": to_data_uri(pth, 1568)}})
    for m in replicate_planners():
        try:
            msg, usage = MG.chat(m, [{"role": "user", "content": parts}])
        except Exception as e:  # noqa
            log("复刻规划失败", m, e)
            continue
        cny, est = cost_text(m, usage)
        record_usage(m, "chat", cny, est)
        turn.add(m, cny, est)
        raw = msg.get("content") or ""
        mm = re.search(r"\{.*\}", raw, re.S)
        try:
            data = json.loads(mm.group(0)) if mm else {}
        except ValueError:
            data = {}
        if (data.get("prompt") or "").strip():
            return data["prompt"].strip(), (data.get("screen") or "").strip()
    return replicate_fallback_prompt(style, len(prod_paths), notes), ""


def replicate_one(idx, ref_path, prod_paths, cfg, notes, extra, turn):
    style = cfg.get("style", "layout")
    prompt, screen = replicate_plan(ref_path, prod_paths, style, notes, extra, turn)
    aspect = cfg.get("aspect", "auto")
    if aspect == "auto":
        aspect = nearest_aspect(ref_path)
    model = cfg["model"]
    res = cfg.get("res", "2K") if supports_4k(model) else "2K"
    data = MG.image(model, prompt, [ref_path] + list(prod_paths), aspect, res)
    cny, e = cost_image(model, res)
    record_usage(model, "image", cny, e)
    turn.add(model, cny, e)
    day = OUTPUTS / datetime.date.today().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    path = day / ("%s_复刻%d_%s.png" % (datetime.datetime.now().strftime("%H%M%S"), idx, safe_name(model)))
    Image.open(io.BytesIO(data)).save(path, "PNG")
    return path, prompt, screen


def replicate_run(chat_id, st, args, turn):
    """args: {"refs": [(idx, path)], "product": [path], "notes", "extra", "cfg"}"""
    cfg = args["cfg"]
    items = args["refs"]
    send_text(chat_id, "⏳ 开始复刻 %d 张（%s · %s），每张大约 30~90 秒，好一张发一张。" % (
        len(items), REPLICATE_STYLES.get(cfg.get("style"), ""), cfg["model"]))
    futures = [(idx, REPLICATE_POOL.submit(replicate_one, idx, ref, args["product"], cfg,
                                           args.get("notes", ""), args.get("extra", ""), turn))
               for idx, ref in items]
    ok = 0
    for idx, f in futures:
        try:
            path, prompt, screen = f.result()
        except Exception as e:  # noqa
            log("复刻出错", idx, traceback.format_exc())
            send_text(chat_id, "第 %d 张没出来：%s\n发“重做 %d”再试一次。" % (idx, str(e)[:200], idx))
            continue
        iid = st.add_image(path, "复刻第%d张（%s）" % (idx, cfg["model"]))
        send_image(chat_id, path)
        send_text(chat_id, "↑ 第 %d 张%s（#%d）" % (idx, "·" + screen if screen else "", iid))
        rep = st.rep or {}
        rep.setdefault("prompts", {})[idx] = prompt
        ok += 1
    st.last_prompt = None
    send_text(chat_id, "✅ 完成 %d/%d 张。不满意就说哪张哪里不好，比如“重做 2，文字太多”。" % (ok, len(items)))


def replicate_start(chat_id, st, idx_list, extra=""):
    rep = st.rep
    cfg = studio_of(chat_id)
    items = [(i, rep["refs"][i - 1]) for i in idx_list if 1 <= i <= len(rep["refs"])]
    if not items:
        send_text(chat_id, "没有可复刻的参考图。先发参考图，再说“开始”。")
        return
    model = cfg["model"]
    res = cfg.get("res", "2K") if supports_4k(model) else "2K"
    each, e = cost_image(model, res)
    args = {"refs": items, "product": rep["product"], "notes": rep.get("notes", ""), "extra": extra, "cfg": dict(cfg)}
    if each is not None and each * len(items) > confirm_line():
        jid = "%d" % (time.time() * 1000)
        PENDING_JOBS[jid] = (chat_id, "replicate", args, time.time())
        send_card(chat_id, confirm_card(jid, "🪞 确认复刻 %d 张？" % len(items),
                                        "%s %s × %d 张，约 %s（另加看图写提示词几分钱）" % (
                                            model, res, len(items), fmt_cny(each * len(items), e))))
        return
    turn = Turn()
    replicate_run(chat_id, st, args, turn)
    if turn.footer():
        send_text(chat_id, turn.footer())


def replicate_message(chat_id, st, text, new_ids):
    if getattr(st, "rep", None) is None:
        st.rep = {"phase": "product", "product": [], "refs": [], "notes": ""}
    rep = st.rep
    new_paths = [st.images[i]["path"] for i in new_ids if i in st.images]
    st.pending = []
    t = normalize_command(text) if text else ""

    if t in ("怎么用", "用法", "说明"):
        send_text(chat_id, REPLICATE_GUIDE)
        return
    if t in ("换产品", "重新开始", "新产品"):
        st.rep = {"phase": "product", "product": [], "refs": [], "notes": ""}
        send_text(chat_id, "好，发新产品图（1~3 张），发完说“好了”。")
        return

    if rep["phase"] == "product":
        rep["product"] = (rep["product"] + new_paths)[-3:]
        if t and t not in DONE_WORDS:
            rep["notes"] = (rep["notes"] + "；" + text).strip("；") if rep["notes"] else text
        if not rep["product"]:
            send_text(chat_id, "先发产品图（1~3 张）。" if not t else "记下了。现在发产品图（1~3 张）。")
            return
        if t and t not in DONE_WORDS and not new_paths:
            send_text(chat_id, "卖点记下了。产品图现在 %d 张，还有就继续发，发完说“好了”。" % len(rep["product"]))
            return
        if t in DONE_WORDS or (t and new_paths):
            rep["phase"] = "refs"
            rep["refs"] = []
            send_text(chat_id, "✅ 产品图 %d 张%s。\n现在发要复刻的参考图（最多 %d 张），发完说“开始”。" % (
                len(rep["product"]), "，卖点已记下" if rep["notes"] else "", REPLICATE_MAX_REFS))
        else:
            send_text(chat_id, "收到产品图，现在共 %d 张。还有就继续发，发完说“好了”（也可以打一行卖点）。" % len(rep["product"]))
        return

    # phase == refs
    m = re.match(r"^(重做|重来|再做|再出)\s*第?\s*([\d\s,，、]+)\s*张?\s*[，,:：]?\s*(.*)$", t, re.S)
    if m and rep["refs"]:
        idx = [int(x) for x in re.findall(r"\d+", m.group(2))]
        replicate_start(chat_id, st, idx, m.group(3).strip())
        return
    if t in ("再来一遍", "全部重做", "再来一次", "全部重来") and rep["refs"]:
        replicate_start(chat_id, st, list(range(1, len(rep["refs"]) + 1)))
        return
    if new_paths:
        if rep.get("ran"):
            rep["refs"], rep["ran"] = [], False
        room = REPLICATE_MAX_REFS - len(rep["refs"])
        rep["refs"].extend(new_paths[:max(0, room)])
        if len(new_paths) > room:
            send_text(chat_id, "一次最多 %d 张，多出来的我先不管。" % REPLICATE_MAX_REFS)
    if not t:
        send_text(chat_id, "参考图现在 %d 张，发完说“开始”。" % len(rep["refs"]))
        return
    if not rep["refs"]:
        send_text(chat_id, "还没收到参考图。发别人的主图或详情图过来，再说“开始”。")
        return
    extra = "" if t in START_WORDS else text
    rep["ran"] = True
    replicate_start(chat_id, st, list(range(1, len(rep["refs"]) + 1)), extra)


# ---------------------------------------------------------------- brain features
REJECT_WORDS = ("不好", "重来", "不行", "太假", "不对", "不满意", "不喜欢", "难看", "重做", "换一个", "太丑", "太俗")


INTERVIEW_TOPICS = [
    "你平时让我干的活主要是哪几类（写文案/剧本、出图、出视频、查资料、别的）",
    "你最常用的平台和工具（发到哪、用什么剪辑或作图）",
    "我回复你时你喜欢什么样：长短、要不要解释、要不要给几个选项",
    "花钱的习惯：单次任务大概能接受花多少，什么情况愿意多花",
    "你讨厌什么：说话方式、文案腔调、画面风格（越具体越好）",
    "你喜欢什么：给一两个你觉得好的文案、视频或图片的例子（可以直接发链接、截图或贴文字）",
    "你的文风：贴一段你自己写的、满意的文字",
    "以后要我一直记住的事实（店铺/账号/常用人物/产品/固定要求）",
]


def ask_next_question(chat_id, st):
    """Cover a fixed set of practical topics, one each, with easy example answers; never drill into one thread."""
    qa = st.interview["qa"]
    i = len(qa)
    if i >= len(INTERVIEW_TOPICS):
        finish_interview(chat_id, st)
        return
    turn = Turn()
    prev = "\n".join("问：%s\n答：%s" % (x["q"], x["a"]) for x in qa[-3:]) or "（无）"
    prompt = f"""把下面这个话题改写成一个口语化的问题问用户，并给 3~4 个他可以直接回编号的示例答案（他也可以自己写）。
不要追问细节，不要用“指标、取舍、方案”这类咨询腔，问题一句话说完。
话题：{INTERVIEW_TOPICS[i]}
他前面的回答（参考，避免重复问已经答过的）：
{prev}
输出格式：
问题一行
1. …
2. …
3. …"""
    msg = chat_call("chat", [{"role": "user", "content": prompt}], turn)
    q = (msg.get("content") or "").strip() or INTERVIEW_TOPICS[i]
    st.interview["q"] = q
    send_text(chat_id, "🎤 %d/%d　%s\n\n（回编号、自己写都行；“跳过”换下一题；“结束采访”马上整理）" % (i + 1, len(INTERVIEW_TOPICS), q))


def interview_answer(chat_id, st, text):
    st.interview["qa"].append({"q": st.interview.get("q") or "", "a": "（跳过）" if text.strip() in ("跳过", "下一个", "不知道") else text})
    ask_next_question(chat_id, st)


def finish_interview(chat_id, st):
    iv, st.interview = st.interview, None
    qa = [x for x in ((iv or {}).get("qa") or []) if x["a"] != "（跳过）"]
    if not qa:
        send_text(chat_id, "采访已取消，没有记录任何内容。")
        return
    turn = Turn()
    qa_text = "\n".join("问：%s\n答：%s" % (x["q"], x["a"]) for x in qa)
    prompt = f"""根据下面的采访，整理三份文件的内容。只写采访里有依据的内容，不要编造，不要美化。
用户回的是编号时，按问题里对应选项的意思写。重点写“以后干活时能直接用上的要求”，比如回复长短、预算、讨厌的说法、常用平台。
每份不超过一页，每条一行，以“- ”开头。
只输出 JSON：{{"me": "...", "voice": "...", "facts": "..."}}

采访记录：
{qa_text}"""
    msg = chat_call("writer", [{"role": "user", "content": prompt}], turn, kind="writer")
    raw = msg.get("content") or ""
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    if not data:
        BRAIN.append("inbox", "采访原文（整理失败，待整理）：\n" + qa_text)
        send_text(chat_id, "整理时出了点问题，采访原文已存进收件箱，夜间复盘会再整理。")
        return
    today = datetime.date.today().isoformat()
    for key in ("me", "voice", "facts"):
        body = (data.get(key) or "").strip()
        if not body:
            continue
        if BRAIN.is_empty(key):
            BRAIN.write_full(key, BRAIN_FILES[key][1] + "（%s 采访整理）\n" % today + body)
        else:
            BRAIN.write_full(key, BRAIN.read(key).rstrip() + "\n\n## %s 采访补充\n" % today + body)
    send_text(chat_id, "✅ 采访整理好了，写进了“我是谁 / 文风 / 事实”三份文件：\n\n%s\n\n%s\n\n%s\n\n有不对的直接说“这条不对，应该是…”。\n%s" % (
        "【我是谁】\n" + (data.get("me") or "")[:800], "【文风】\n" + (data.get("voice") or "")[:600],
        "【事实】\n" + (data.get("facts") or "")[:600], turn.footer()))


def compress_history(st):
    """Long chats get worse ("context rot"): fold the oldest turns into a short handoff note."""
    if len(st.history) <= 24:
        return
    old, rest = st.history[:16], st.history[16:]
    text = "\n".join("%s：%s" % ("用户" if m["role"] == "user" else "助手",
                                (m["content"] if isinstance(m["content"], str) else "")[:800]) for m in old)
    try:
        msg = chat_call("chat", [{"role": "user", "content":
                        "把下面的对话压缩成不超过一页的交接摘要：决定了什么及原因、做完了什么、还剩什么、试过但不行的。\n\n" + text}],
                        Turn())
        summary = (msg.get("content") or "").strip()
    except Exception:  # noqa
        summary = ""
    if summary:
        st.history = [{"role": "user", "content": "（之前对话的交接摘要）\n" + summary},
                      {"role": "assistant", "content": "好的，我按这个接着做。"}] + rest


def nightly_review(date):
    """Read the day's conversations and PROPOSE memory/skill changes. Nothing is changed until approved."""
    logs = BRAIN.read_log(date)
    if len(logs) < 2:
        return None
    convo = "\n".join("[%s] 用户：%s\n助手：%s%s" % (r["t"][11:16], r["user"], r["reply"][:600],
                                                  "（用户否定了结果）" if r.get("rejected") else "") for r in logs)[-14000:]
    skills = "、".join(k["name"] for k in BRAIN.skills()) or "无"
    prompt = f"""读用户今天和助手的对话，找出：
1) 用户纠正过助手的地方；2) 同一件事要求了两次以上的；3) 用户否定过的结果和原因；
4) 手工做了不止一次、值得写成技能的事；5) 关于用户本人、某人、某项目、某个决定的新事实。
为每一条提出一个具体修改建议：
target 取值：rules / me / voice / facts / taste / decisions / inbox / person:名字 / project:名字 / skill:技能名（已有技能：{skills}）
text：要写进去的一句话（写清原因）；why：对话里的证据（引用原话）。
只提有对话证据的，宁缺毋滥，最多 8 条。没有就输出 []。
只输出 JSON 数组：[{{"target":"...","text":"...","why":"..."}}]

现在的大脑（避免重复）：
规则：{BRAIN.read("rules", 800)}
关于用户：{BRAIN.read("me", 600)}
品味：{BRAIN.read("taste", 600)}

今天的对话：
{convo}"""
    turn = Turn()
    msg = chat_call("chat", [{"role": "user", "content": prompt}], turn)
    raw = msg.get("content") or ""
    m = re.search(r"\[.*\]", raw, re.S)
    try:
        items = json.loads(m.group(0)) if m else []
    except ValueError:
        items = []
    items = [i for i in items if isinstance(i, dict) and i.get("text")][:8]
    BRAIN.save_proposals(date, items)
    return items, turn


def proposals_text(items, date=None):
    if not items:
        return "今天没有需要改的地方。"
    lines = ["🌙 复盘建议（%s），不批准的不会生效：" % (date or "")]
    for it in items:
        if it.get("status", "pending") != "pending":
            continue
        tgt = it.get("target", "")
        label = FILE_NAMES.get(tgt, tgt.replace("person:", "人物：").replace("project:", "项目：").replace("skill:", "技能："))
        lines.append("%d. 【%s】%s\n   依据：%s" % (it["id"], label, it["text"], (it.get("why") or "")[:120]))
    lines.append("\n回复“批准 1 3”“全部批准”“拒绝 2”或“全部拒绝”。")
    return "\n".join(lines)


def review_loop():
    """Every night after 23:30 (Beijing) review the day and send proposals."""
    while True:
        try:
            bj = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)
            date = datetime.date.today().isoformat()
            if (bj.hour, bj.minute) >= (23, 30) and not BRAIN.proposals_path(date).exists() and OWNER_FILE.exists():
                res = nightly_review(date)
                if res:
                    items, turn = res
                    owner = json.loads(OWNER_FILE.read_text(encoding="utf-8"))["chat_id"]
                    BRAIN.proposals_path(date).exists() or BRAIN.save_proposals(date, [])
                    if items:
                        send_text(owner, proposals_text(BRAIN.latest_proposals()[1], date) + "\n" + turn.footer())
        except Exception:  # noqa
            log("复盘出错", traceback.format_exc())
        time.sleep(600)


def send_file_bytes(chat_id, name, data):
    req = (CreateFileRequest.builder()
           .request_body(CreateFileRequestBody.builder().file_type("stream").file_name(name)
                         .file(io.BytesIO(data)).build()).build())
    resp = FEISHU.im.v1.file.create(req)
    if not resp.success():
        send_text(chat_id, "上传文件失败：%s" % resp.msg)
        return False
    return send(chat_id, "file", {"file_key": resp.data.file_key})


def brain_command(chat_id, st, t):
    """Commands about memory, skills, evals and proposals. Returns True if handled."""
    if t in ("大脑", "记忆", "我的大脑"):
        send_text(chat_id, BRAIN.overview() + "\n\n发“采访我”帮我快速了解你；发“导出大脑”把所有文件打包发你备份。")
    elif t in ("采访我", "开始采访"):
        st.interview = {"qa": [], "q": None}
        send_text(chat_id, "好，%d 个实用问题，每个都给了选项，回编号就行，几分钟搞定。目的：以后不用你反复交代要求。" % len(INTERVIEW_TOPICS))
        ask_next_question(chat_id, st)
    elif t in ("结束采访", "停止采访"):
        finish_interview(chat_id, st) if st.interview else send_text(chat_id, "现在没有在采访。")
    elif t in ("技能", "我的技能"):
        sk = BRAIN.skills()
        send_text(chat_id, "\n".join("· %s：%s" % (k["name"], k["description"]) for k in sk) if sk else
                  "还没有技能。做完一件满意的事后说“把刚才这套做法存成技能，叫xxx”。")
    elif t in ("测试集", "测试"):
        ev = [(s_, len(BRAIN.cases(s_))) for s_ in BRAIN.eval_skills()]
        send_text(chat_id, "\n".join("· %s：%d 题" % e for e in ev) + "\n\n说“跑测试 xxx”开始打分。" if ev else
                  "还没有测试题。写出满意的结果后说“这个加入xxx的测试集，当标准答案”。攒到约20题最好。")
    elif t in ("复盘", "现在复盘"):
        res = nightly_review(datetime.date.today().isoformat())
        if not res:
            send_text(chat_id, "今天的对话太少，没什么可复盘的。")
        else:
            items, turn = res
            send_text(chat_id, proposals_text(BRAIN.latest_proposals()[1], datetime.date.today().isoformat())
                      if items else "复盘完了，没发现需要改的地方。")
            send_text(chat_id, turn.footer())
    elif t in ("建议", "复盘建议"):
        date, items = BRAIN.latest_proposals()
        send_text(chat_id, proposals_text(items, date) if date else "没有待批准的建议。")
    elif re.match(r"^(全部|批准|拒绝)", t) and ("批准" in t or "拒绝" in t):
        approve = not t.startswith("拒绝") and "拒绝" not in t[:4]
        ids = [int(x) for x in re.findall(r"\d+", t)]
        if not ids and "全部" not in t:
            return False
        done = BRAIN.apply_proposals(ids, approve=approve)
        if not done:
            send_text(chat_id, "没有找到对应的待批准建议。")
        else:
            send_text(chat_id, "%s %d 条：\n%s" % ("✅ 已写入" if approve else "🗑 已丢弃", len(done),
                                                  "\n".join("· %s" % d["text"] for d in done)))
    elif t in ("导出大脑", "备份大脑"):
        data = BRAIN.export_zip()
        send_file_bytes(chat_id, "brain-%s.zip" % datetime.date.today().isoformat(), data)
        send_text(chat_id, "📦 大脑已打包（%d KB）。都是普通文本文件，换任何工具都能用。" % (len(data) // 1024))
    else:
        return False
    return True


# ---------------------------------------------------------------- main handler
HELP = """我是你的个人 AI 助手，直接说人话就行，比如：
· 帮我写一篇……／生成一张……／把 #3 做成 5 秒视频
· 把 #2 存成人物资产【小雅】，以后说【小雅】就用她
· 记住：我写东西不喜欢用“赋能”这种词
· （不满意时）不好，太假了 —— 我会记下原因，以后避开
· 把刚才这套做法存成技能，叫“周报”
· 这个加入“周报”的测试集，当标准答案 ／ 跑测试 周报 ／ 用 gemini-4-neon 跑一遍周报测试
快捷指令（不花钱）：
· 大脑 —— 我记住了你哪些东西
· 采访我 —— 8 个问题（可回编号），以后不用反复交代
· 技能 ／ 测试集 ／ 建议（复盘建议）／ 批准 1 3 ／ 全部批准
· 复盘 —— 马上复盘今天的对话（每晚 23:30 也会自动做）
· 导出大脑 —— 把记忆、技能、测试集打包发你
· 模型 —— 弹出选模型卡片，点一下就换
· 开图片窗口 ／ 开视频窗口 —— 建专门的群，发描述就出图/出视频，在卡片上选模型和比例
· 开复刻窗口 —— 发产品图 + 别人的主图/详情图，照着对方的排版或构图光影，给你的产品出一套
· 推荐 ／ 动态 ／ 花费 ／ 资产 ／ 状态 ／ 清空
· 更新 —— 从 GitHub 拉最新版本并重启（Claude 改完代码后发这个）

每条回复最后会标明用了哪个模型、花了多少钱。"""


def normalize_command(text):
    t = text.strip()
    t = re.sub(r"^[@＠/／\s]+", "", t)
    t = re.sub(r"[\s。.!！?？~～]+$", "", t)
    for pre in ("查看", "看看", "看下", "看一下", "查一下", "查"):
        if t.startswith(pre) and len(t) > len(pre):
            rest = t[len(pre):]
            if rest in ("状态", "花费", "模型", "资产", "动态", "推荐", "帮助"):
                t = rest
    return t


def handle_command(chat_id, st, text, open_id=None):
    t = normalize_command(text)
    if studio_command(chat_id, st, t, open_id):
        return True
    if brain_command(chat_id, st, t):
        return True
    if t in ("帮助", "help", "/help", "?", "？"):
        send_text(chat_id, HELP)
    elif t in ("资产", "/资产"):
        lines = ["[%s] %s（%d 张）%s" % (a["category"], a["name"], len(a["images"]),
                                          ("：" + a["description"][:40]) if a["description"] else "")
                 for a in list_assets()]
        send_text(chat_id, "\n".join(lines) or "还没有资产。")
    elif t in ("模型说明", "当前模型"):
        send_text(chat_id, roles_text())
    elif t.startswith("模型") and t[2:].strip().split(" ")[0] in KIND_NAMES:
        rest = t[2:].strip().split()
        send_text(chat_id, model_list_text(KIND_NAMES[rest[0]], show_all="全部" in rest))
    elif t in ("推荐", "/推荐", "建议"):
        send_text(chat_id, advice_text())
    elif t in ("动态", "/动态", "活动", "新模型"):
        send_text(chat_id, dynamics_text())
    elif t in ("花费", "/花费", "账单", "费用"):
        send_text(chat_id, spend_report())
    elif t in ("刷新价格", "更新价格"):
        ok = CATALOG.refresh(force=True)
        CATALOG.refresh_rankings(force=True)
        send_text(chat_id, "价格已更新（%d 个模型）。" % len(CATALOG.models) if ok else "更新失败，网络问题，稍后再试。")
    elif t in ("更新", "/更新", "升级", "更新机器人"):
        self_update(chat_id)
    elif t in ("重启", "/重启"):
        restart_when_idle("用户要求", chat_id)
        send_text(chat_id, "好，手上的活干完就重启（当前进行中：%d 个）。" % ACTIVE["n"])
    elif t in ("状态", "/状态"):
        send_text(chat_id, "✅ 在线｜版本 %s｜进行中任务 %d 个｜价格 %s｜今天花费 %s" % (
            VERSION, ACTIVE["n"], CATALOG.age_text(), fmt_cny(spent_since(datetime.date.today().isoformat()))))
    elif t in ("清空", "/清空", "新话题"):
        st.history.clear()
        send_text(chat_id, "已清空对话记忆（资产和规则不受影响）。")
    else:
        return False
    return True


def handle(chat_id, message_id, msg_type, content, open_id=None):
    job_start()
    try:
        _handle(chat_id, message_id, msg_type, content, open_id)
    finally:
        job_end()


def _handle(chat_id, message_id, msg_type, content, open_id=None):
    st = state_for(chat_id)
    studio = studio_of(chat_id)
    if not studio:
        remember_owner(chat_id)
    with st.lock:
        try:
            text, keys = parse_message(msg_type, content)
            new_ids = []
            for k in keys:
                p = download_image(message_id, k)
                iid = st.add_image(p, "用户发送")
                new_ids.append(iid)
                st.pending.append(iid)
            text = re.sub(r"@_user_\d+", "", text).strip()
            if studio and studio["mode"] == "replicate":
                if not (text and handle_command(chat_id, st, text, open_id)):
                    replicate_message(chat_id, st, text, new_ids)
                return
            if not text:
                if new_ids and studio:
                    send_text(chat_id, "收到图 %s，接着发文字描述，我就拿它%s。" % (
                        " ".join("#%d" % i for i in new_ids), "当参考图出图" if studio["mode"] == "image" else "当首帧做视频"))
                    return
                if new_ids:
                    send_text(chat_id, "收到图 %s，要拿它做什么？" % " ".join("#%d" % i for i in new_ids))
                else:
                    send_text(chat_id, "这种消息我还看不懂，发文字或图片吧。")
                return
            if handle_command(chat_id, st, text, open_id):
                return
            if studio:
                studio_generate(chat_id, st, text)
                return
            if st.interview is not None:
                interview_answer(chat_id, st, text)
                return

            pending = [i for i in st.pending if i in st.images]
            st.pending = []
            if pending:
                parts = [{"type": "text", "text": text + "\n（用户刚发的图：%s）" % " ".join("#%d" % i for i in pending)}]
                for i in pending:
                    parts.append({"type": "image_url", "image_url": {"url": to_data_uri(st.images[i]["path"], 1568)}})
                user_msg = {"role": "user", "content": parts}
                history_text = parts[0]["text"]
            else:
                user_msg = {"role": "user", "content": text}
                history_text = text

            messages = [{"role": "system", "content": system_prompt(st)}] + st.history[-20:] + [user_msg]
            final = ""
            turn = Turn()
            for _ in range(8):
                reply = chat_call("chat", messages, turn, tools=TOOLS)
                calls = reply.get("tool_calls") or []
                if not calls:
                    final = (reply.get("content") or "").strip()
                    break
                messages.append({"role": "assistant", "content": reply.get("content") or "", "tool_calls": calls})
                if reply.get("content"):
                    send_text(chat_id, reply["content"])
                for c in calls:
                    name = c["function"]["name"]
                    try:
                        args = json.loads(c["function"].get("arguments") or "{}")
                        log("工具", name, json.dumps(args, ensure_ascii=False)[:300])
                        if name == "generate_image":
                            res = tool_generate_image(st, chat_id, args, turn)
                        elif name == "generate_video":
                            res = tool_generate_video(st, chat_id, args, turn)
                        elif name == "write_content":
                            res = tool_write_content(st, chat_id, args, turn)
                        elif name == "get_spending":
                            res = tool_get_spending()
                        elif name == "list_models":
                            res = tool_list_models(args)
                        elif name == "quote":
                            res = tool_quote(args)
                        elif name == "save_asset":
                            res = tool_save_asset(st, args)
                        elif name == "remember":
                            res = tool_remember(args)
                        elif name == "record_rejection":
                            res = tool_record_rejection(args)
                        elif name == "save_skill":
                            res = tool_save_skill(st, chat_id, args, turn)
                        elif name == "add_eval_case":
                            res = tool_add_eval_case(st, args)
                        elif name == "run_eval":
                            res = tool_run_eval(st, chat_id, args, turn)
                        elif name == "set_model":
                            res = tool_set_model(args)
                        else:
                            res = {"ok": False, "error": "未知工具"}
                    except Exception as e:  # noqa
                        log("工具出错", name, traceback.format_exc())
                        res = {"ok": False, "error": str(e)[:300]}
                    messages.append({"role": "tool", "tool_call_id": c["id"],
                                     "content": json.dumps(res, ensure_ascii=False, default=str)})
            footer = turn.footer()
            if final:
                send_text(chat_id, final + ("\n\n" + footer if footer else ""))
            elif footer:
                send_text(chat_id, footer)
            remembered = "\n\n".join(turn.written + ([final] if final else []))
            st.history.append({"role": "user", "content": history_text})
            st.history.append({"role": "assistant", "content": remembered[:4000] or "（已完成）"})
            try:
                BRAIN.log_turn(history_text, remembered or final,
                               tools=[m for m, _c, _e in turn.items],
                               rejected=any(w in text for w in REJECT_WORDS))
            except Exception:  # noqa
                log("记录对话失败", traceback.format_exc())
            compress_history(st)
            st.history = st.history[-30:]
        except ModelGoError as e:
            log("ModelGo 出错", e)
            send_text(chat_id, "模型调用出错了：%s\n（余额不足、模型名写错、该模型不支持这个用法都可能导致）" % str(e)[:300])
        except Exception as e:  # noqa
            log("出错", traceback.format_exc())
            send_text(chat_id, "出错了：%s" % str(e)[:300])


# ---------------------------------------------------------------- entry
SEEN = {}
POOL = ThreadPoolExecutor(max_workers=4)


def on_message(data: P2ImMessageReceiveV1) -> None:
    msg = data.event.message
    now = time.time()
    if msg.message_id in SEEN:
        return
    SEEN[msg.message_id] = now
    for k in [k for k, t in SEEN.items() if now - t > 3600]:
        del SEEN[k]
    if msg.chat_type != "p2p" and not studio_of(msg.chat_id) and not (msg.mentions or []):
        return
    try:
        open_id = data.event.sender.sender_id.open_id
    except AttributeError:
        open_id = None
    log("收到消息", msg.chat_type, msg.message_type)
    POOL.submit(handle, msg.chat_id, msg.message_id, msg.message_type, msg.content, open_id)


def main():
    global CFG, FEISHU, MG
    for d in (ASSETS, OUTPUTS, INBOX):
        d.mkdir(exist_ok=True)
    for c in CATEGORIES:
        (ASSETS / c).mkdir(exist_ok=True)
    CFG = load_config()
    BRAIN.ensure(legacy_rules=read_text(MEMORY_FILE))
    ensure_prompt_skills()
    MG = ModelGo(CFG["modelgo_api_key"])
    print("正在获取 ModelGo 实时价格…")
    print("价格已更新：%d 个模型" % len(CATALOG.models) if CATALOG.refresh(force=True)
          else "价格获取失败，先用上次缓存的价格")
    print("排名已更新" if CATALOG.refresh_rankings(force=True) else "排名获取失败，先用缓存")
    CATALOG.start_auto_refresh()
    threading.Thread(target=digest_loop, daemon=True).start()
    threading.Thread(target=watcher_loop, daemon=True).start()
    threading.Thread(target=review_loop, daemon=True).start()
    FEISHU = (lark.Client.builder().app_id(CFG["feishu_app_id"])
              .app_secret(CFG["feishu_app_secret"]).log_level(lark.LogLevel.WARNING).build())
    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(on_message))
    if P2CardActionTriggerResponse is not None:
        handler = handler.register_p2_card_action_trigger(on_card_action)
    handler = handler.build()
    ws = lark.ws.Client(CFG["feishu_app_id"], CFG["feishu_app_secret"],
                        event_handler=handler, log_level=lark.LogLevel.INFO)
    print("\n机器人已启动。这个窗口不要关；去飞书里给“我的AI制片人”发消息试试（发“帮助”看用法）。\n")
    log("启动 v" + VERSION)
    notice = BASE / "restart_notice.json"
    if notice.exists():
        try:
            cid = json.loads(notice.read_text(encoding="utf-8")).get("chat_id")
            notice.unlink()
            if cid:
                threading.Timer(8, lambda: send_text(cid, "✅ 已重启完成，现在是 v%s。" % VERSION)).start()
        except Exception:  # noqa
            pass
    ws.start()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

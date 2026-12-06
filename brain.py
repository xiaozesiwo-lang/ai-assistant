# -*- coding: utf-8 -*-
"""The agent's "brain": plain text files it reads before working and grows over time.

brain/
  AGENTS.md      rules: what it may do alone, what needs the user, how to use the brain
  me.md          who the user is, how they decide, what they care about
  voice.md       how the user writes (examples liked / disliked)
  facts.md       true things the agent may rely on
  taste.md       likes / dislikes / always / never + rejection log
  decisions.md   what was decided, when, why
  inbox.md       loose thoughts, sorted later
  people/        one page per person
  projects/      one page per project
  skills/<name>/SKILL.md
  evals/<skill>/cases/<id>/{input.md,great.md,notes.md}, grader.md, results/
  logs/YYYY-MM-DD.jsonl   every conversation turn (for the nightly review)
  proposed/YYYY-MM-DD.json proposed memory changes waiting for approval
Everything is plain text so it outlives any tool or model.
"""
import datetime
import io
import json
import re
import zipfile
from pathlib import Path

FILES = {
    "me": ("me.md", "# 我是谁\n关于用户本人：身份、在做的事、怎么做决定、在乎什么。\n"),
    "voice": ("voice.md", "# 我的文风\n用户写东西的风格。喜欢的例子 / 讨厌的例子。\n"),
    "facts": ("facts.md", "# 事实\n关于用户和他的事情、可以放心使用的事实。\n"),
    "taste": ("taste.md", "# 品味\n## 喜欢\n## 讨厌\n## 总是要\n## 绝不要\n## 否决记录（每次说不好时记一句原因）\n"),
    "decisions": ("decisions.md", "# 决策记录\n做过的决定、时间和原因。\n"),
    "inbox": ("inbox.md", "# 收件箱\n随手记下的想法，夜间整理时分到对应文件。\n"),
}
FILE_NAMES = {"me": "我是谁", "voice": "文风", "facts": "事实", "taste": "品味",
              "decisions": "决策", "inbox": "收件箱", "rules": "规则"}

AGENTS_DEFAULT = """# 工作守则（AI 每次干活前都要读）

## 怎么用这个“大脑”
- 每次任务前先看：我是谁(me)、事实(facts)；写东西时再看文风(voice)和品味(taste)。
- 任务涉及某个人或某个项目，就看 people/ 或 projects/ 里对应那页。
- 永远不删除这里的内容，新增内容都带上日期。两份文件说法冲突时，问用户哪个对。
- 不确定的事问用户，不要猜。

## 可以自己做（能撤销、花钱少）
- 聊天、回答问题、写东西、查价格、查花费。
- 生图：单次预计花费不超过确认线。
- 往大脑里新增一条记录（用户明确说“记住”时）。

## 必须先问用户
- 单次预计花费超过确认线（视频一律先报价）。
- 修改或覆盖大脑里已有的内容（夜间整理只写“建议”，用户批准后才改）。
- 任何对外发送、删除文件、动用别的账号的操作。

## 花钱确认线
- 单次操作预计超过 1 元先报价确认。
"""


def _today():
    return datetime.date.today().isoformat()


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def slug(name):
    s = re.sub(r'[\\/:*?"<>|\s]+', "-", (name or "").strip()).strip("-.")
    return s[:40] or "untitled"


class Brain:
    def __init__(self, base):
        self.dir = Path(base) / "brain"

    # ---------------------------------------------------------------- setup
    def ensure(self, legacy_rules=None):
        d = self.dir
        for sub in ("people", "projects", "skills", "evals", "logs", "proposed"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        if not (d / "AGENTS.md").exists():
            text = AGENTS_DEFAULT
            if legacy_rules and legacy_rules.strip():
                text += "\n## 用户让我记住的规则（从旧版迁移）\n" + legacy_rules.strip() + "\n"
            (d / "AGENTS.md").write_text(text, encoding="utf-8")
        for key, (fname, header) in FILES.items():
            if not (d / fname).exists():
                (d / fname).write_text(header, encoding="utf-8")

    # ---------------------------------------------------------------- read / write
    def path(self, key):
        if key == "rules":
            return self.dir / "AGENTS.md"
        return self.dir / FILES[key][0]

    def read(self, key, limit=None):
        p = self.path(key)
        t = p.read_text(encoding="utf-8") if p.exists() else ""
        if limit and len(t) > limit:
            t = t[:limit] + "\n…（太长被截断，建议整理）"
        return t

    def is_empty(self, key):
        return self.read(key).strip() == FILES[key][1].strip() if key in FILES else False

    def append(self, key, text, section=None):
        """Add a dated line. For taste, an optional section header to put it under."""
        line = "- %s %s" % (_today(), text.strip())
        p = self.path(key)
        content = p.read_text(encoding="utf-8") if p.exists() else ""
        if section and ("## " + section) in content:
            head, _, rest = content.partition("## " + section)
            nl = rest.find("\n## ")
            if nl == -1:
                rest = rest.rstrip("\n") + "\n" + line + "\n"
            else:
                rest = rest[:nl].rstrip("\n") + "\n" + line + "\n" + rest[nl:]
            content = head + "## " + section + rest
        else:
            content = content.rstrip("\n") + "\n" + line + "\n"
        p.write_text(content, encoding="utf-8")
        return line

    def write_full(self, key, text):
        self.path(key).write_text(text.strip() + "\n", encoding="utf-8")

    # ---------------------------------------------------------------- people / projects
    def page_path(self, kind, name):
        return self.dir / kind / (slug(name) + ".md")

    def page_append(self, kind, name, text):
        p = self.page_path(kind, name)
        if not p.exists():
            p.write_text("# %s\n" % name.strip(), encoding="utf-8")
        with open(p, "a", encoding="utf-8") as f:
            f.write("- %s %s\n" % (_today(), text.strip()))
        return str(p.relative_to(self.dir))

    def pages(self, kind):
        d = self.dir / kind
        return sorted(p.stem for p in d.glob("*.md")) if d.exists() else []

    def read_page(self, kind, name, limit=1500):
        p = self.page_path(kind, name)
        if not p.exists():
            return ""
        t = p.read_text(encoding="utf-8")
        return t[:limit]

    # ---------------------------------------------------------------- skills
    def skills(self):
        out = []
        for p in sorted((self.dir / "skills").glob("*/SKILL.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"^description:\s*(.+)$", text, re.M)
            out.append({"name": p.parent.name, "description": m.group(1).strip() if m else ""})
        return out

    def skill_path(self, name):
        return self.dir / "skills" / slug(name) / "SKILL.md"

    def read_skill(self, name):
        p = self.skill_path(name)
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def save_skill(self, name, text):
        p = self.skill_path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():  # keep the old version next to it
            p.with_name("SKILL.%s.bak.md" % datetime.datetime.now().strftime("%Y%m%d%H%M%S")).write_text(
                p.read_text(encoding="utf-8"), encoding="utf-8")
        p.write_text(text.strip() + "\n", encoding="utf-8")
        return str(p.relative_to(self.dir))

    def skill_add_mistake(self, name, text):
        p = self.skill_path(name)
        if not p.exists():
            return False
        content = p.read_text(encoding="utf-8")
        line = "- %s %s" % (_today(), text.strip())
        if "要避开的错误" in content:
            content = content.rstrip("\n") + "\n" + line + "\n"
        else:
            content = content.rstrip("\n") + "\n\n## 要避开的错误\n" + line + "\n"
        p.write_text(content, encoding="utf-8")
        return True

    # ---------------------------------------------------------------- evals
    def eval_dir(self, skill):
        return self.dir / "evals" / slug(skill)

    def add_case(self, skill, task, great="", notes="", hard=False):
        d = self.eval_dir(skill) / "cases"
        d.mkdir(parents=True, exist_ok=True)
        base = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        cid, n = base, 1
        while (d / cid).exists():
            n += 1
            cid = "%s-%d" % (base, n)
        c = d / cid
        c.mkdir()
        (c / "input.md").write_text(task.strip() + "\n", encoding="utf-8")
        if great.strip():
            (c / "great.md").write_text(great.strip() + "\n", encoding="utf-8")
        (c / "notes.md").write_text(("难题\n" if hard else "") + notes.strip() + "\n", encoding="utf-8")
        return cid

    def cases(self, skill):
        d = self.eval_dir(skill) / "cases"
        out = []
        for c in sorted(d.iterdir()) if d.exists() else []:
            if not (c / "input.md").exists():
                continue
            out.append({"id": c.name,
                        "input": (c / "input.md").read_text(encoding="utf-8"),
                        "great": (c / "great.md").read_text(encoding="utf-8") if (c / "great.md").exists() else "",
                        "notes": (c / "notes.md").read_text(encoding="utf-8") if (c / "notes.md").exists() else ""})
        return out

    def eval_skills(self):
        d = self.dir / "evals"
        return sorted(p.name for p in d.iterdir() if (p / "cases").exists()) if d.exists() else []

    def grader(self, skill):
        p = self.eval_dir(skill) / "grader.md"
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                "每题只回答 PASS 或 FAIL，并用一句话说明理由。拿不准就判 FAIL。\n"
                "1. 是否完成了任务要求里的所有内容？\n"
                "2. 是否遵守了技能里的步骤和检查项？\n"
                "3. 是否避开了技能里列出的错误，以及品味里的“绝不要”？\n"
                "4. 用户能不能不改一个字直接拿去用？\n", encoding="utf-8")
        return p.read_text(encoding="utf-8")

    def save_result(self, skill, text):
        d = self.eval_dir(skill) / "results"
        d.mkdir(parents=True, exist_ok=True)
        p = d / (datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S") + ".md")
        p.write_text(text, encoding="utf-8")
        return str(p.relative_to(self.dir))

    # ---------------------------------------------------------------- logs (for the nightly review)
    def log_turn(self, user, reply, tools=None, rejected=False):
        p = self.dir / "logs" / (_today() + ".jsonl")
        rec = {"t": _now(), "user": user[:1500], "reply": (reply or "")[:1500],
               "tools": tools or [], "rejected": rejected}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def read_log(self, date):
        p = self.dir / "logs" / (date + ".jsonl")
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    # ---------------------------------------------------------------- proposals (approve before applying)
    def proposals_path(self, date):
        return self.dir / "proposed" / (date + ".json")

    def save_proposals(self, date, items):
        for i, it in enumerate(items, 1):
            it["id"] = i
            it["status"] = "pending"
        self.proposals_path(date).write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def latest_proposals(self):
        files = sorted((self.dir / "proposed").glob("*.json"))
        for p in reversed(files):
            items = json.loads(p.read_text(encoding="utf-8"))
            if any(i["status"] == "pending" for i in items):
                return p.stem, items
        return None, []

    def apply_proposals(self, ids, approve=True):
        date, items = self.latest_proposals()
        if not date:
            return []
        done = []
        for it in items:
            if it["status"] != "pending" or (ids and it["id"] not in ids):
                continue
            if approve:
                self.apply_one(it)
                it["status"] = "approved"
            else:
                it["status"] = "rejected"
            done.append(it)
        self.proposals_path(date).write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        return done

    def apply_one(self, it):
        target, text = it.get("target", "inbox"), it.get("text", "")
        if target.startswith("skill:"):
            self.skill_add_mistake(target[6:], text)
        elif target.startswith("person:"):
            self.page_append("people", target[7:], text)
        elif target.startswith("project:"):
            self.page_append("projects", target[8:], text)
        elif target in FILES or target == "rules":
            self.append(target, text, section="否决记录" if target == "taste" and it.get("kind") == "rejection" else None)
        else:
            self.append("inbox", text)

    # ---------------------------------------------------------------- export
    def export_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p in self.dir.rglob("*"):
                if p.is_file() and "logs" not in p.parts:
                    z.write(p, str(p.relative_to(self.dir.parent)))
        return buf.getvalue()

    def overview(self):
        lines = ["🧠 大脑里现在有："]
        for key in ("me", "voice", "facts", "taste", "decisions", "inbox"):
            t = self.read(key)
            n = len([l for l in t.splitlines() if l.startswith("- ")])
            lines.append("· %s：%s" % (FILE_NAMES[key], ("%d 条" % n) if n else ("空" if self.is_empty(key) else "有内容")))
        lines.append("· 人物：%s" % ("、".join(self.pages("people")) or "无"))
        lines.append("· 项目：%s" % ("、".join(self.pages("projects")) or "无"))
        sk = self.skills()
        lines.append("· 技能：%s" % ("、".join(s["name"] for s in sk) or "无"))
        ev = [(s, len(self.cases(s))) for s in self.eval_skills()]
        lines.append("· 测试集：%s" % ("、".join("%s(%d题)" % e for e in ev) or "无"))
        return "\n".join(lines)

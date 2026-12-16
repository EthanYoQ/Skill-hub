#!/usr/bin/env python3
"""把 org.md 合并、核对，并生成可交互的组织架构图 HTML。只用标准库。

用法：python build.py <org.md> --out <输出.html> [--photos <照片目录>] [--template <自定义模板.html>]
退出码：0 已生成；1 格式错误，未生成（按提示的行号改 org.md）。
"""
import argparse
import html
import json
import re
import sys
from functools import lru_cache
from pathlib import Path

from photo import photos_in

sys.stdout.reconfigure(encoding="utf-8")
ASSETS = Path(__file__).resolve().parent.parent / "assets"
SLOTS = {"上方": "above", "下方": "below"}
FIELDS = ("team", "name", "title", "location", "reports", "note")
CJK = r"[\u3400-\u9fff]"


class FormatError(Exception):
    pass


# ---------- 读取 org.md ----------
def tidy(text):
    return re.sub(r"\s+", " ", text.replace("...", "…").replace("..", "…")).strip()


def tidy_name(text):
    text = tidy(text)
    if re.fullmatch(r"(?i)vacant|空缺|待招", text):
        return "Vacant"
    text = re.sub(r"\s*[(（]\s*", "（", text)
    text = re.sub(r"\s*[)）]", "）", text)
    text = re.sub(r"…\s*）$", "…", text)
    if "（" in text and "）" not in text and not text.endswith("…"):
        text += "）"
    return text


def make_card(line_no, body, src, photo):
    cells = [c.strip() for c in body.split("|")]
    if len(cells) > 6:
        raise FormatError(f"第 {line_no} 行：有 {len(cells)} 格，最多 6 格（团队 | 姓名 | 职位 | 地点 | 人数 | 备注）")
    if len(cells) < 2:
        raise FormatError(f"第 {line_no} 行：至少要有「团队 | 姓名」两格，没有团队就写成「- | 姓名」")
    card = dict(zip(FIELDS, cells + [""] * (6 - len(cells))))
    for key in ("title", "location", "note"):
        card[key] = tidy(card[key])
    card["name"] = tidy_name(card["name"])
    if not card["name"]:
        raise FormatError(f"第 {line_no} 行：姓名是空的。空岗写 Vacant；看不清就写能看清的部分并在备注说明")
    if card["reports"] and not re.fullmatch(r"\d+", card["reports"]):
        raise FormatError(f"第 {line_no} 行：第 5 格「人数」只能是数字或留空，现在是「{card['reports']}」")
    # Workday 团队名后面会带负责人，例如「East Region (Ming Li …」，只保留团队名
    card["team"] = re.sub(r"\s*[(（].*$", "", tidy(card["team"]))
    card.update(src=src, photo=photo, line=line_no, children=[])
    return card


# ---------- 架构图上方、下方的自由内容 ----------
def inline(text):
    text = html.escape(text, quote=True)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    return re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)


def markdown(lines):
    """支持段落、### 小标题、- 列表、1. 列表、表格、**加粗**、[文字](网址)。"""
    out, kind = [], ""
    for line in lines + [""]:
        s = line.strip()
        if m := re.match(r"[-*]\s+(.*)", s):
            now, item = "ul", f"<li>{inline(m[1])}</li>"
        elif m := re.match(r"\d+[.、]\s*(.*)", s):
            now, item = "ol", f"<li>{inline(m[1])}</li>"
        elif s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(re.fullmatch(r":?-+:?", c) for c in cells):
                out[-1] = out[-1].replace("<td>", "<th>").replace("</td>", "</th>")
                continue
            now, item = "table", "<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells) + "</tr>"
        else:
            now = ""
            item = f"<h3>{inline(s.lstrip('# '))}</h3>" if s.startswith("#") else f"<p>{inline(s)}</p>" if s else ""
        if now != kind:
            out += [f"</{kind}>"] * bool(kind) + [f"<{now}>"] * bool(now)
            kind = now
        out.append(item)
    return "".join(out)


def make_blocks(at, title, lines):
    """一节内容拆成若干块：普通文字，以及 ```html 围栏里的自定义内容。"""
    blocks, buffer, fenced = [], [], False

    def flush(kind):
        body = "\n".join(buffer).strip()
        if body:
            blocks.append({"at": at, "kind": kind, "title": "" if blocks else title, "body": body if kind == "html" else markdown(buffer)})
        buffer.clear()
    for line in lines:
        if line.strip() == ("```" if fenced else "```html"):
            flush("html" if fenced else "text")
            fenced = not fenced
        else:
            buffer.append(line)
    if fenced:
        raise FormatError(f"「{title or at}」里的 ```html 没有用 ``` 结束")
    flush("text")
    return blocks


def parse(path):
    title, sections, stack, src, photo = "", [], [], "", ""
    blocks, free, fenced = [], None, False
    for no, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.replace("\t", "  ").rstrip()
        if free is not None and (fenced or not line.startswith("## ")):
            if line.strip().startswith("```"):
                fenced = not fenced
            free[2].append(line)
            continue
        if line.startswith("## ") and line[3:].split("|")[0].strip() in SLOTS:
            at, _, name = line[3:].partition("|")
            free = (SLOTS[at.strip()], name.strip(), [])
            blocks.append(free)
            continue
        free = None
        if not line.strip() or line.strip().startswith(("<!--", "```", ">")):
            continue
        if line.startswith("## "):
            parts = [p.strip() for p in line[3:].split("|")]
            photo, src = parts[0], parts[1] if len(parts) > 1 else ""
            if not re.fullmatch(r"P\d+", photo) or not src:
                raise FormatError(f"第 {no} 行：二级标题只能是「## P1 | Workday」这样的照片标题，或「## 上方 | 小标题」「## 下方 | 小标题」")
            stack = []
        elif line.startswith("# "):
            title = line[2:].strip()
        elif m := re.match(r"^( *)[-*]\s*(.*)$", line):
            if not photo:
                raise FormatError(f"第 {no} 行：卡片前面缺少照片标题，例如「## P1 | Workday」")
            indent = len(m[1])
            if indent % 2:
                raise FormatError(f"第 {no} 行：缩进是 {indent} 个空格，每深一级固定缩进 2 个空格")
            depth = indent // 2
            if depth > len(stack):
                raise FormatError(f"第 {no} 行：缩进跳级了，它的上级应当在前面并且少 2 个空格")
            card = make_card(no, m[2], src, photo)
            del stack[depth:]
            if depth:
                stack[-1]["children"].append(card)
            else:
                sections.append(card)
            stack.append(card)
        else:
            raise FormatError(f"第 {no} 行看不懂：「{line.strip()[:40]}」。卡片行要以「- 」开头")
    if not title:
        raise FormatError("缺少第一行标题，例如「# 某公司肿瘤事业部组织架构图」")
    if not sections:
        raise FormatError("没有任何卡片")
    return title, sections, [b for free in blocks for b in make_blocks(*free)]


# ---------- 合并 ----------
def walk(card, path=()):
    yield card, path
    for child in card["children"]:
        yield from walk(child, path + (card,))


def zh(name):
    return "".join(re.findall(CJK, name))


def words(name):
    return set(re.findall(r"[a-z0-9-]+", re.sub(r"（.*", "", name).lower()))


def same_person(a, b):
    if "Vacant" in (a, b):
        return False
    za, zb = zh(a), zh(b)
    if za and zb:
        return za == zb or ("…" in a and zb.startswith(za)) or ("…" in b and za.startswith(zb))
    wa, wb = words(a), words(b)
    return bool(wa and wb) and (wa <= wb or wb <= wa)


def norm(text):
    return re.sub(r"[\s\-_.]", "", text).lower()


def same_seat(a, b):
    return same_person(a["name"], b["name"]) and (not a["team"] or not b["team"] or norm(a["team"]) == norm(b["team"]))


def fill(old, new, log):
    """同一张卡出现在两处：先出现的为准，只补空白和被截断的内容。"""
    if not zh(old["name"]) and zh(new["name"]):
        full = re.sub(r"（.*", "", old["name"]).strip() + f"（{zh(new['name'])}）"
        if "（" in old["name"]:
            log.append(f"{full}：第 {old['line']} 行姓名是「{old['name']}」，中文名取自第 {new['line']} 行（{new['src']}），以{new['src']}为准")
        old["name"] = full
    elif "…" in old["name"] and "…" not in new["name"] and len(zh(new["name"])) > len(zh(old["name"])):
        old["name"] = re.sub(r"（.*", "", old["name"]).strip() + f"（{zh(new['name'])}）"
    for key in ("team", "title", "location", "reports", "note"):
        a, b = old[key], new[key]
        if not b or a == b:
            continue
        if not a or (a.endswith("…") and not b.endswith("…") and norm(b).startswith(norm(a[:-1]))):
            old[key] = b
        elif key != "note" and (old["src"] != new["src"] or "…" not in a + b):
            label = {"team": "团队", "title": "职位", "location": "地点", "reports": "人数"}[key]
            kind = "同一来源抄得不一样，请看图改正" if old["src"] == new["src"] else f"以{old['src']}为准"
            log.append(f"{old['name']}：{label} 第 {old['line']} 行「{a}」，第 {new['line']} 行「{b}」——{kind}")


def add_note(card, text):
    card["note"] = "；".join(filter(None, [card["note"], text]))


def one_char_off(a, b):
    """同一上级下面，两份材料各有一个人，姓相同、字数相同、只差一个字：当作同一人的中文名抄错了。"""
    za, zb = zh(a["name"]), zh(b["name"])
    return len(za) == len(zb) > 1 and za[0] == zb[0] and sum(x != y for x, y in zip(za, zb)) == 1


def graft(target, incoming, log):
    fill(target, incoming, log)
    existing = list(target["children"])
    for child in incoming["children"]:
        hits = [c for c in existing if same_seat(c, child)]
        if len(hits) > 1:
            # 同一人带多个团队：选下级能对上的那张卡
            deep = [c for c in hits if any(same_person(x["name"], y["name"]) for x in c["children"] for y in child["children"])]
            if len(deep) != 1:
                teams = "、".join(h["team"] or h["name"] for h in hits)
                (deep or hits)[0]["note"] = (deep or hits)[0]["note"] or f"本人带多个团队（{teams}），下级归属待确认"
            hits = deep or hits
        if not hits:
            near = [c for c in existing if c["src"] != child["src"] and one_char_off(c, child)
                    and not any(same_seat(c, k) for k in incoming["children"])]
            if len(near) == 1:
                add_note(near[0], f"中文名两份材料不同：{zh(near[0]['name'])}（{near[0]['src']}）、{zh(child['name'])}（{child['src']}），按同一人处理，待核对")
                hits = near
        if hits:
            graft(hits[0], child, log)
        else:
            peers = [c for c in existing if c["src"] != child["src"] and c["name"] != "Vacant"]
            if peers and child["name"] != "Vacant":
                kin = [c for c in peers if zh(c["name"])[:1] == zh(child["name"])[:1] != ""]
                hint = f"，很可能就是第 {kin[0]['line']} 行的「{kin[0]['name']}」，其中一处中文名抄错了" if kin else "，确认是不是中文名抄错"
                log.append(f"第 {child['line']} 行「{child['name']}」（{child['src']}）没能和 {target['name']} 下面已有的人对上，被当成了新的人{hint}")
            target["children"].append(child)


def merge(sections, log):
    root = sections[0]
    for sec in sections[1:]:
        hits = [c for c, _ in walk(root) if same_seat(c, sec)]
        if not hits:
            raise FormatError(f"第 {sec['line']} 行：前面的照片里找不到「{sec['team']} {sec['name']}」，接不上。"
                              "检查姓名和团队是否跟上一层照片抄得一致；并把能看到其上级的照片排在前面")
        exact = [c for c in hits if c["team"] and norm(c["team"]) == norm(sec["team"])]
        graft((exact or hits)[0], sec, log)
    return root


# ---------- 自动备注 ----------
def add_notes(root):
    for card, path in walk(root):
        if not card["reports"]:
            continue
        said, kids = int(card["reports"]), card["children"]
        if kids:
            people = []
            for k in kids:
                if k["name"] != "Vacant" and not same_person(k["name"], card["name"]) and not any(same_person(k["name"], p) for p in people):
                    people.append(k["name"])
            own = any(same_person(k["name"], card["name"]) for k in kids)  # 本人兼任下级团队，算不算进人数都有可能
            if said not in (len(people), len(people) + own):
                empty = sum(k["name"] == "Vacant" for k in kids)
                auto = f"{card['src']} 显示 {said} 名直属下属，图中有 {len(people)} 名" + (f"和 {empty} 个空岗" if empty else "") + "，待核对"
                add_note(card, auto)
        elif said and len(path) <= 1:
            add_note(card, "下级架构没有照片，待补")


# ---------- 查错 ----------
@lru_cache(None)
def pinyin_table():
    rows = [r.split() for r in (ASSETS / "pinyin.txt").read_text(encoding="utf-8").splitlines() if not r.startswith("#")]
    sounds = {}
    for syllable, chars in rows:
        for c in chars:
            sounds.setdefault(c, set()).add(syllable)
    return sounds, {r[0] for r in rows}


def pinyin_doubt(name):
    """英文名多半就是拼音，用它反查中文有没有抄错。"""
    table, syllables = pinyin_table()
    z, en = zh(name), re.sub(r"（.*", "", name)
    parts = [p for p in (re.sub(r"[^a-z]", "", w) for w in en.lower().split()) if p]
    if len(z) < 2 or len(parts) < 2:
        return ""

    def read(chars):
        sounds = {""}
        for c in chars:
            sounds = {s + o for s in sounds for o in table.get(c, {"?"})}
        return sounds | {s.replace("v", "u") for s in sounds}
    first, last = "".join(parts[:-1]), parts[-1]
    size = next((n for n in (1, 2) if last in read(z[:n])), 0)
    if not size:
        return f"拼音对不上：英文姓 {last.title()}，抄的是「{z[0]}」({'/'.join(sorted(read(z[0])))})"
    given = z[size:]
    if "…" in name or not given or first in read(given):
        return ""

    def splits(s, n):
        return s == "" if n == 0 else any(s[:i] in syllables and splits(s[i:], n - 1) for i in range(1, min(6, len(s)) + 1))
    if splits(first, len(given)):
        return f"拼音对不上：英文名 {first.title()}，抄的是「{given}」({'/'.join(sorted(read(given))[:2])})；若英文名不是拼音可忽略"
    return ""


def given_is_pinyin(name):
    """Sean、Lexi 这类英文名也能拆成拼音，不能据此标黄；单音节的名，或至少一个字读音对得上，才算拼音。"""
    table, syllables = pinyin_table()
    given = "".join(re.sub(r"[^a-z ]", "", re.sub(r"（.*", "", name).lower()).split()[:-1])
    return given in syllables or any(s in given for c in zh(name)[1:] for s in table.get(c, ()) if len(s) > 1)


def flatten(sections, log):
    """Workday 一张截图只有两层，抄成第三层的都是换行排到第二排的同级，直接归位。"""
    for sec in sections:
        if sec["src"].lower().startswith("workday"):
            for kid in list(sec["children"]):
                deeper = [c for c, _ in walk(kid)][1:]
                for c in deeper:
                    log.append(f"第 {c['line']} 行「{c['name']}」：Workday 截图只有两层，已改为「{sec['name']}」的直属下级，以截图规则为准")
                    c["children"] = []
                kid["children"] = []
                sec["children"] += deeper


def check(sections, photos):
    todo = []
    for n, f in enumerate(photos_in(Path(photos)) if photos else [], 1):
        if not any(sec["photo"] == f"P{n}" for sec in sections):
            todo.append(f"P{n}（{f.name}）没有抄写")
    for sec in sections:
        for card, _ in walk(sec):
            where = f"第 {card['line']} 行 {card['photo']}「{card['name']}」"
            if card["name"] != "Vacant" and (odd := pinyin_doubt(card["name"])):
                todo.append(f"{where}：{odd}")
                if "待核对" not in card["note"] and given_is_pinyin(card["name"]):
                    add_note(card, "中文名和英文名读音不一致，待核对")
            if card["children"] and re.fullmatch(r"S?BM(/S?BM)?", card["title"]):
                todo.append(f"{where}（{card['title']}）下面还有人：竖排的卡片通常是平级，确认不是逐级汇报")
    return todo


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("org"); ap.add_argument("--out", required=True)
    ap.add_argument("--photos")
    ap.add_argument("--template", default=ASSETS / "template.html")
    a = ap.parse_args()
    log = []
    try:
        title, sections, blocks = parse(Path(a.org))
        flatten(sections, log)
        todo = check(sections, a.photos)
        root = merge(sections, log)
    except FormatError as e:
        print(f"未生成。{e}")
        return 1
    add_notes(root)

    cards = list(walk(root))
    for n, (card, _) in enumerate(cards, 1):
        card["id"] = f"n{n}"

    def clean(c):
        return {k: c[k] for k in ("id", "team", "name", "title", "location", "reports", "src", "note")} | {"children": [clean(x) for x in c["children"]]}
    data = json.dumps({"title": title, "blocks": blocks, "root": clean(root)}, ensure_ascii=False, indent=1).replace("<", "\\u003c")
    page = Path(a.template).read_text(encoding="utf-8")
    page = page.replace("{{TITLE}}", html.escape(title), 1).replace("{{DATA}}", data, 1)
    Path(a.out).write_text(page, encoding="utf-8", newline="\n")

    print(f"已生成 {a.out}：共 {len(cards)} 张卡片，其中空岗 {sum(c['name'] == 'Vacant' for c, _ in cards)} 个" + (f"；另有 {len(blocks)} 段自由内容" if blocks else "") + "\n")
    fyi = [x for x in log if x.endswith("为准")]
    log = [x for x in log if x not in fyi]
    print(f"【一】需要回看照片的 {len(todo) + len(log)} 处（以你放大后看到的为准；错了就改 org.md 再运行一次）")
    for x in todo + log:
        print(f"  - {x}")
    print("\n【二】卡片上的黄色备注（要告诉用户）")
    for c, _ in cards:
        if c["note"]:
            print(f"  - {c['team'] or '（无团队）'} {c['name']}：{c['note']}")
    cut = [c["name"] for c, _ in cards if "…" in c["name"]]
    blank = [c["name"] for c, _ in cards if not c["title"]]
    print(f"\n【三】姓名被截断：{'、'.join(cut) or '无'}\n【四】职位没有显示：{'、'.join(blank) or '无'}")
    print("【五】脚本已自动处理，不用改：" + ("" if fyi else "无"))
    for x in fyi:
        print(f"  - {x}")
    print("【六】中文名和人数是看图抄的。同音字（如 琳/淋）和小角标抄错时脚本查不出来，请用户对照原照片再看一遍。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

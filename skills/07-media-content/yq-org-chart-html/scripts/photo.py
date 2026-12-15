#!/usr/bin/env python3
"""照片预处理：切出放大图，并在本机识别文字和蓝色人数角标（不联网）。

用法：
  python photo.py scan <照片目录或文件...> --out <工作目录>
  python photo.py zoom <照片> <左,上,右,下 百分比> --out <输出.png>
依赖：Pillow；文字识别另需 rapidocr-onnxruntime，没有时只切图
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def load(path):
    from PIL import Image, ImageOps
    return ImageOps.exif_transpose(Image.open(path)).convert("RGB")


def enlarge(im, factor):
    from PIL import Image
    return im.resize((round(im.width * factor), round(im.height * factor)), Image.LANCZOS)


def read_texts(ocr, im):
    import numpy as np
    factor = 2 if im.width < 1900 else 1
    big = enlarge(im, factor)
    result, _ = ocr(np.array(big)[:, :, ::-1], box_thresh=0.4, text_score=0.5)
    rows = []
    for box, text, _score in result or []:
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        rows.append({
            "x": round((min(xs) + max(xs)) / 2 / big.width * 100, 1),
            "y": round((min(ys) + max(ys)) / 2 / big.height * 100, 1),
            "h": round((max(ys) - min(ys)) / big.height * 100, 2),
            "text": text.strip(),
        })
    return rows


def read_badges(ocr, im):
    """Workday 卡片上的蓝底白字圆角标 = 直属下属人数。读不准的返回 ?，由看图的人补。"""
    import cv2
    import numpy as np
    bgr = np.array(im)[:, :, ::-1].copy()
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (98, 140, 60), (120, 255, 215))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    badges = []
    for x, y, w, h, area in stats[1:count]:
        if not (im.width * .009 <= h <= im.width * .035 and .8 <= w / h <= 1.9 and area / (w * h) > .45):
            continue
        # 取红色通道：蓝底变黑、白字变亮；反相成白底黑字，圆外涂白
        red = cv2.resize(bgr[y:y + h, x:x + w, 2], None, fx=64 / h, fy=64 / h, interpolation=cv2.INTER_CUBIC)
        ink = 255 - cv2.normalize(red, None, 0, 255, cv2.NORM_MINMAX)
        inside = np.zeros_like(ink)
        cv2.ellipse(inside, (ink.shape[1] // 2, 32), (max(1, ink.shape[1] // 2 - 8), 24), 0, 0, 360, 255, -1)
        ink = np.where(inside > 0, ink, 255).astype(np.uint8)
        badges.append({"x": round((x + w / 2) / im.width * 100, 1), "y": round((y + h / 2) / im.height * 100, 1),
                       "n": "?", "ink": ink[6:58, 8:-8], "digits": 2 if w / h > 1.25 else 1})
    # 单个数字太窄、识别不稳，所以每个角标重复 5 遍拼成一行，取多数
    for b in badges:
        line = cv2.copyMakeBorder(np.hstack([b["ink"]] * 5), 6, 6, 16, 16, cv2.BORDER_CONSTANT, value=255)
        out, _ = ocr(cv2.cvtColor(line, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False)
        text = re.sub(r"\D", "", (out[0][0] if out else "").translate(str.maketrans("OoQDBSlI", "00008511"))) 
        k = b.pop("digits")
        b.pop("ink")
        parts = [text[i:i + k] for i in range(0, len(text) - k + 1, k)]
        if parts:
            best = max(set(parts), key=parts.count)
            if parts.count(best) >= 3 and parts.count(best) / len(parts) > .6:
                b["n"] = best
    return badges


def chart_band(texts):
    """有效文字所在的上下范围，用来裁掉键盘、桌面等无关部分。"""
    url = [t["y"] for t in texts if re.search(r"\.com|\.htm|https?:", t["text"])]
    top = min(url) + 4 if url else 0
    bar = [t["y"] for t in texts if "搜" in t["text"] and t["y"] > top + 20]
    keys = [t["y"] for t in texts if t["text"].lower() in ("insert", "home", "end")]
    bottom = min(bar + keys) - 1 if bar + keys else 100
    texts = [t for t in texts if top <= t["y"] <= bottom]
    ys = [t["y"] for t in texts if len(t["text"]) >= 4 or re.search(r"[\u4e00-\u9fff]{2}", t["text"])]
    return (max(top, min(ys) - 3), min(bottom, max(ys) + 4)) if ys else (0, 100)


def columns(texts, badges):
    """按横向位置归列，方便不看图也能判断哪些字属于同一张卡。"""
    items = sorted(texts + [{**b, "text": f"[角标 {b['n']}]"} for b in badges], key=lambda t: t["y"])
    cols = []
    for it in items:
        near = [c for c in cols if abs(c["x"] - it["x"]) < 5 and it["y"] - c["items"][-1]["y"] < 8]
        if near:
            col = min(near, key=lambda c: abs(c["x"] - it["x"]))
            col["items"].append(it)
        else:
            cols.append({"x": it["x"], "items": [it]})
    return sorted(cols, key=lambda c: (round(c["items"][0]["y"] / 6), c["x"]))


def scan(args):
    files = []
    for p in map(Path, args.photos):
        files += sorted(f for f in p.iterdir() if f.suffix.lower() in EXTS) if p.is_dir() else [p]
    if not files:
        sys.exit("没有找到照片")
    out = Path(args.out)
    (out / "crops").mkdir(parents=True, exist_ok=True)
    try:
        from rapidocr_onnxruntime import RapidOCR
        ocr = RapidOCR()
    except ImportError:
        ocr = None
        print("提示：未安装 rapidocr-onnxruntime，只切图、不做文字识别。能联网就运行 pip install rapidocr-onnxruntime；不能就直接看放大图抄写")
    data, md = {}, ["# 识别结果（机器识别，有错字，仅供定位和核对）", "", "坐标是百分比：x 从左到右，y 从上到下。"]
    for i, f in enumerate(files, 1):
        key, im = f"P{i}", load(f)
        texts = read_texts(ocr, im) if ocr else []
        badges = read_badges(ocr, im) if ocr else []
        top, bottom = chart_band(texts)
        texts = [t for t in texts if top <= t["y"] <= bottom]
        badges = [b for b in badges if top <= b["y"] <= bottom]
        data[key] = {"file": f.name, "texts": texts, "badges": badges}
        band = im.crop((0, round(im.height * top / 100), im.width, round(im.height * bottom / 100)))
        n = min(4, max(2, round(band.width / 620)))
        step = band.width / n
        # 没有文字识别就裁不掉无关区域，整张竖图要再分几排，否则放大不了
        rows = 1 if texts else max(1, round(band.height / step))
        tall = band.height / rows
        names = []
        for r in range(rows):
            for c in range(n):
                part = band.crop((max(0, round((c - .12) * step)), max(0, round((r - .12) * tall)),
                                  min(band.width, round((c + 1.12) * step)), min(band.height, round((r + 1.12) * tall))))
                part = enlarge(part, min(3, 1500 / max(part.size)))
                name = f"{key}-{len(names) + 1}.png"
                part.save(out / "crops" / name)
                names.append(name)
        md += ["", f"## {key} = {f.name}", f"放大图（从左到右、从上到下）：{', '.join('crops/' + n for n in names)}", ""]
        md += [f"- x≈{c['x']:.0f}：" + " ／ ".join(f"{t['text']}(y{t['y']:.0f})" for t in c["items"]) for c in columns(texts, badges)]
        print(f"{key} = {f.name}：{len(names)} 张放大图，{len(texts)} 段文字，角标 {' '.join(b['n'] for b in badges) or '无'}")
    (out / "scan.txt").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (out / "scan.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"已写入 {out / 'scan.md'} 和 {out / 'crops'}")


def zoom(args):
    im = load(args.photo)
    l, t, r, b = (float(v) for v in args.box.split(","))
    part = im.crop((round(im.width * l / 100), round(im.height * t / 100), round(im.width * r / 100), round(im.height * b / 100)))
    enlarge(part, min(10, 1200 / max(part.size))).save(args.out)
    print(f"已写入 {args.out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    s = sub.add_parser("scan"); s.add_argument("photos", nargs="+"); s.add_argument("--out", required=True); s.set_defaults(run=scan)
    z = sub.add_parser("zoom"); z.add_argument("photo"); z.add_argument("box"); z.add_argument("--out", required=True); z.set_defaults(run=zoom)
    a = ap.parse_args()
    a.run(a)

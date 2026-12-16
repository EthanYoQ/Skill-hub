#!/usr/bin/env python3
"""照片预处理：切出放大图，方便看清小字。只需要 Pillow，不联网。

用法：
  python photo.py crop <照片目录或文件...> --out <工作目录>
  python photo.py zoom <照片> <左,上,右,下 百分比> --out <输出.png>
"""
import argparse
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def photos_in(folder):
    return sorted(f for f in folder.iterdir() if f.suffix.lower() in EXTS)


def load(path):
    from PIL import Image, ImageOps
    return ImageOps.exif_transpose(Image.open(path)).convert("RGB")


def enlarge(im, factor):
    from PIL import Image
    return im.resize((round(im.width * factor), round(im.height * factor)), Image.LANCZOS)


def bright_band(im):
    """按亮度找屏幕所在的上下范围，裁掉黑边和桌面。"""
    small = im.convert("L").resize((60, 200))
    level = sorted(small.tobytes())[-120] * .6  # 以照片里最亮的部分为准，适应偏暗的照片
    rows = [y for y in range(200) if sum(v > level for v in small.crop((0, y, 60, y + 1)).tobytes()) > 12]
    if not rows or len(rows) < 40:
        return 0, 100
    return max(0, rows[0] / 2 - 2), min(100, rows[-1] / 2 + 2)


def crop(args):
    files = []
    for p in map(Path, args.photos):
        files += photos_in(p) if p.is_dir() else [p]
    if not files:
        sys.exit("没有找到照片")
    out = Path(args.out)
    (out / "crops").mkdir(parents=True, exist_ok=True)
    md = ["# 照片编号和放大图", "", "每张放大图后面是它在原照片上的位置：左,上,右,下，百分比。"]
    for i, f in enumerate(files, 1):
        key, im = f"P{i}", load(f)
        top, bottom = (round(im.height * v / 100) for v in bright_band(im))
        cols = min(4, max(2, round(im.width / 620)))
        wide = im.width / cols
        rows = max(1, round((bottom - top) / wide))
        tall = (bottom - top) / rows
        md += ["", f"## {key} = {f.name}", ""]
        for n in range(rows * cols):
            r, c = divmod(n, cols)
            box = (max(0, round((c - .12) * wide)), max(top, round(top + (r - .12) * tall)),
                   min(im.width, round((c + 1.12) * wide)), min(bottom, round(top + (r + 1.12) * tall)))
            part = im.crop(box)
            enlarge(part, min(3, 1500 / max(part.size))).save(out / "crops" / f"{key}-{n + 1}.png")
            area = ",".join(f"{v * 100 / (im.height if j % 2 else im.width):.0f}" for j, v in enumerate(box))
            md.append(f"- crops/{key}-{n + 1}.png：{area}")
        print(f"{key} = {f.name}：{rows * cols} 张放大图")
    (out / "photos.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"已写入 {out / 'photos.md'} 和 {out / 'crops'}")


def zoom(args):
    im = load(args.photo)
    l, t, r, b = (float(v) for v in args.box.split(","))
    part = im.crop((round(im.width * l / 100), round(im.height * t / 100), round(im.width * r / 100), round(im.height * b / 100)))
    enlarge(part, min(10, 1200 / max(part.size))).save(args.out)
    print(f"已写入 {args.out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    s = sub.add_parser("crop"); s.add_argument("photos", nargs="+"); s.add_argument("--out", required=True); s.set_defaults(run=crop)
    z = sub.add_parser("zoom"); z.add_argument("photo"); z.add_argument("box"); z.add_argument("--out", required=True); z.set_defaults(run=zoom)
    a = ap.parse_args()
    a.run(a)

"""把 record_build.py 拍的帧合成带中文字幕的 mp4（在 Mac 上跑，需 Pillow + ffmpeg）。

用法：make_video.py <帧目录> <rec_前缀.json> <输出.mp4>
建造帧每张停 STEP_S 秒；运行帧按视角分组成延时片段，每张 RUN_S 秒。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

FONT = "/System/Library/Fonts/STHeiti Medium.ttc"
SIZE = (1280, 720)
STEP_S = 2.2
RUN_S = 0.45
VIEW_NAME = {"refinery": "炼油块", "product": "目标产线", "all": "全部新建区域"}
KIND_NAME = {"mining": "采矿", "fluid": "管线", "refinery": "炼油", "fluidmod": "流体模块"}


def _require_pil() -> tuple[Any, Any, Any]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ModuleNotFoundError as ex:
        raise RuntimeError("合成视频需要可选依赖 Pillow，请先运行 `pip install pillow`") from ex
    return Image, ImageDraw, ImageFont


def caption(img: Image.Image, top: str, bottom: str, bad: bool) -> Image.Image:
    Image, ImageDraw, ImageFont = _require_pil()
    img = img.convert("RGB").resize(SIZE, Image.LANCZOS)
    d = ImageDraw.Draw(img)
    f1, f2 = ImageFont.truetype(FONT, 30), ImageFont.truetype(FONT, 22)
    d.rectangle((0, 0, SIZE[0], 56), fill=(20, 24, 28))
    d.text((18, 10), top, font=f1, fill=(255, 120, 110) if bad else (240, 240, 240))
    if bottom:
        d.rectangle((0, SIZE[1] - 40, SIZE[0], SIZE[1]), fill=(20, 24, 28))
        d.text((18, SIZE[1] - 34), bottom, font=f2, fill=(190, 200, 210))
    return img


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    if len(sys.argv) < 4:
        raise SystemExit((__doc__ or "").strip())
    Image, _, _ = _require_pil()
    src, meta_p, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    frames = meta["frames"]
    build = [f for f in frames if f["kind"] != "run"]
    runs = [f for f in frames if f["kind"] == "run"]
    order: list[tuple[dict, str, str, float]] = []
    total = len(build)
    for i, f in enumerate(build, 1):
        tag = "" if f["ok"] else "  ✗ 失败"
        order.append((f, f"第 {i}/{total} 步  {f['title']}{tag}",
                      f"{meta['product']} {meta['rate']}/s · 步骤 {f['step']}", STEP_S))
    for view in ("refinery", "product", "all"):
        seq = [f for f in runs if f.get("view") == view]
        for k, f in enumerate(seq):
            order.append((f, f"建成后运行 · {VIEW_NAME[view]}",
                          f"延时：约 {k * 40} 游戏秒（4 倍速，每 10 秒一张）", RUN_S))
    if meta.get("left"):
        print("未完成步骤:", meta["left"])
    with tempfile.TemporaryDirectory() as tmp:
        lines = []
        for n, (f, top, bottom, dur) in enumerate(order):
            p = src / Path(f["file"]).name
            if not p.exists():
                p = p.with_suffix(".jpg")      # Windows 上先压成了 jpg
            if not p.exists():
                print("缺帧", p)
                continue
            q = Path(tmp) / f"{n:04d}.png"
            caption(Image.open(p), top, bottom, not f["ok"]).save(q)
            lines += [f"file '{q}'", f"duration {dur}"]
        if not lines:
            raise RuntimeError(f"在 {src} 中未找到任何可用帧图片")
        lines.append(lines[-2])  # concat 要求最后一张再列一次
        lst = Path(tmp) / "list.txt"
        lst.write_text("\n".join(lines), encoding="utf-8")
        subprocess.run(["/opt/homebrew/bin/ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
                        "-safe", "0", "-i", str(lst), "-vf", "fps=30,format=yuv420p", "-c:v", "libx264",
                        "-crf", "22", "-preset", "medium", "-movflags", "+faststart", str(out)], check=True)
    print("ok", out, len(order), "帧")


if __name__ == "__main__":
    main()

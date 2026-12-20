"""用同一立绘的头像裁片估计取景位置，所有坐标只作用于展示层。"""

from __future__ import annotations

from pathlib import Path


def portrait_focus(stand_path: Path, avatar_path: Path) -> dict[str, float]:
    """在低分辨率缩略图中寻找头像，独立绘制的头像或模糊匹配不调整构图。"""
    from PIL import Image, ImageStat

    with Image.open(avatar_path) as avatar, Image.open(stand_path) as stand:
        if min(*avatar.size, *stand.size) < 32 or not 0.32 <= stand.width / stand.height <= 2.2:
            return {}
        # 略去头像边缘的圆角、透明底及少量装饰。只匹配色块，不需要人脸模型。
        ref = avatar.convert("RGBA").resize((10, 10), Image.Resampling.BILINEAR)
        if max(ImageStat.Stat(ref.convert("RGB")).stddev) < 22:
            return {}
        samples = [(x, y, *ref.getpixel((x, y))[:3]) for y in (2, 4, 6, 8) for x in (2, 4, 6, 8)
                   if ref.getpixel((x, y))[3] >= 190]
        if len(samples) < 12:
            return {}
        stand.thumbnail((144, 216), Image.Resampling.LANCZOS)
        subject = stand.convert("RGBA")

    # 重复出现的相似色块不应让画面偏向其中任意一处。
    limit = 27 * 3 * len(samples)
    tolerance = 3 * 3 * len(samples)
    best = limit
    matches = []
    for width in (18, 21, 23, 25, 27, 30, 33, 35, 38, 41, 48, 56, 66, 78, 92, 108, 126, 144):
        height = round(subject.height * width / subject.width)
        # 最高渲染 900px 时不足 60px 的头像块易误中服饰纹理，不能据此裁掉上半身。
        if not 10 <= height <= 150:
            continue
        thumb = subject.resize((width, height), Image.Resampling.BILINEAR)
        pixels = thumb.load()
        for top in range(min(height - 9, height // 2)):
            for left in range(width - 9):
                if pixels[left + 5, top + 5][3] < 190:
                    continue
                error = 0
                for x, y, r, g, b in samples:
                    rr, gg, bb, alpha = pixels[left + x, top + y]
                    error += abs(rr - r) + abs(gg - g) + abs(bb - b) + (255 - alpha)
                    if error > min(limit, best + tolerance):
                        break
                else:
                    best = min(error, best)
                    matches.append((error, (left + 5) / width, (top + 5) / height, height / 10))
    if not matches:
        return {}
    _, cx, cy, factor = min(matches, key=lambda hit: hit[0])
    if any(score <= best + tolerance and max(abs(x - cx), abs(y - cy)) > 0.15
           for score, x, y, _ in matches):
        return {}
    if not (0.2 <= cx <= 0.8 and 0.04 <= cy <= 0.5):
        return {}
    return {
        "x": round(cx * 100, 2),
        "below": round((1 - cy) * 100, 2),
        "height": round(min(900, factor * 140)),
    }

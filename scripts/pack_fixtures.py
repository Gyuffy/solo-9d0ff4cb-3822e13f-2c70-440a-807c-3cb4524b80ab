#!/usr/bin/env python3
"""联版样包的权威夹具（被 make_samples / pack_selftest / pack_rss_stress 共用）。

所有坐标都使用整数，因此二进制包自动走 i32 坐标模式（每坐标 4 字节），
同时格式本身对任意 IEEE double 逐位往返（见 tests/test_pack.py）。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES_DIR = os.path.join(REPO_ROOT, "samples")

# 性能条款：5000 笔底版 + 50 份异位子稿（每份至多 5 笔附笔）
BIG_BASE_STROKES = 5000
BIG_VARIANT_COUNT = 50
BIG_MAX_ATTACHED = 5
PACK_SIZE_LIMIT_KIB = 192


def small_spec() -> Dict[str, Any]:
    """本地联版样例：一块带边框/折线的底版 + 4 份平移子稿。

    * v01/v02/v03：引用底版平移（dx/dy），各附 2~4 条裁切线（坐标已是
      子稿落纸坐标，不再叠加平移）；
    * v04：``direct=true``，直接上传一份完整的小稿（验证"直传"形态）。
    """
    base_strokes: List[List[int]] = [
        [0, 0, 200, 0],      # 外框
        [200, 0, 200, 120],
        [200, 120, 0, 120],
        [0, 120, 0, 0],
        [20, 20, 180, 20],   # 内版心
        [180, 20, 180, 100],
        [180, 100, 20, 100],
        [20, 100, 20, 20],
        [40, 60, 160, 60],   # 底版上的一条主折线
        [160, 60, 160, 80],
        [160, 80, 60, 80],
        [60, 80, 60, 40],
    ]
    variants = [
        {
            "artwork_id": "lianban-v01", "name": "联版子稿-左上",
            "dx": 240, "dy": 0,
            "strokes": [  # 裁切线（子稿最终坐标）
                [236, -6, 246, -6], [236, 126, 246, 126],
                [236, -6, 236, 6], [236, 114, 236, 126],
            ],
        },
        {
            "artwork_id": "lianban-v02", "name": "联版子稿-右上",
            "dx": 500, "dy": 0,
            "strokes": [
                [496, -6, 506, -6], [696, -6, 706, -6],
                [496, 126, 506, 126], [696, 126, 706, 126],
            ],
        },
        {
            "artwork_id": "lianban-v03", "name": "联版子稿-下排",
            "dx": 240, "dy": 170,
            "strokes": [
                [236, 164, 246, 164], [436, 164, 446, 164],
                [236, 296, 246, 296],
            ],
        },
        {
            "artwork_id": "lianban-v04-direct", "name": "直传子稿-独立稿",
            "direct": True,
            "strokes": [
                [0, 0, 40, 0], [40, 0, 40, 40], [40, 40, 0, 40], [0, 40, 0, 0],
                [10, 10, 30, 30], [30, 10, 10, 30],
            ],
        },
    ]
    return {
        "title": "本地联版样包：底版 + 4 份平移/直传子稿（含裁切线附笔）",
        "format": "plotter-imposition/1",
        "base": {"artwork_id": "lianban-base", "name": "联版底版",
                 "strokes": base_strokes},
        "variants": variants,
    }


def big_spec() -> Dict[str, Any]:
    """5000 笔底版 + 50 份异位子稿（每份 ≤5 笔附笔）的性能规格。

    底版笔画是确定性的整数网格锯齿（5000 笔、坐标不重复利用无妨）；
    50 个子稿按 10×5 网格平移到不同位置，每份附 5 笔裁切线。
    """
    base_strokes: List[List[int]] = []
    for i in range(BIG_BASE_STROKES):
        x = i % 500
        y = i // 500          # 0..9
        base_strokes.append([x, y, x + 1, y + (1 if i % 2 else 0)])

    variants: List[Dict[str, Any]] = []
    for i in range(BIG_VARIANT_COUNT):
        col = i % 10
        row = i // 10
        dx = 600 + col * 520
        dy = 200 + row * 260
        attached: List[List[int]] = [
            [dx - 8, dy - 8, dx + 12, dy - 8],
            [dx + 488, dy - 8, dx + 508, dy - 8],
            [dx - 8, dy + 108, dx + 12, dy + 108],
            [dx + 488, dy + 108, dx + 508, dy + 108],
            [dx + 240 + (i % 5) * 4, dy + 40, dx + 250 + (i % 5) * 4, dy + 50],
        ][:BIG_MAX_ATTACHED]
        variants.append({
            "artwork_id": f"big-sub-{i:02d}",
            "name": f"5000底版派生异位子稿{i:02d}",
            "dx": dx, "dy": dy,
            "strokes": attached,
        })
    return {
        "title": "性能样包：5000 笔底版派生 50 份异位子稿（各附至多 5 笔）",
        "base": {"artwork_id": "big-base-5000", "name": "5000笔底版",
                 "strokes": base_strokes},
        "variants": variants,
    }


def ensure_sys_path() -> None:
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)


if __name__ == "__main__":
    ensure_sys_path()
    import json
    from app.packfmt import spec_to_document, build_package

    for name, spec in (("small", small_spec()), ("big", big_spec())):
        doc = spec_to_document(spec)
        blob = build_package(doc)
        counts = doc.expanded_counts()
        print(f"{name}: sheets={len(doc.sheets)} bytes={len(blob)} "
              f"KiB={len(blob)/1024:.1f} expanded={sum(counts)}")

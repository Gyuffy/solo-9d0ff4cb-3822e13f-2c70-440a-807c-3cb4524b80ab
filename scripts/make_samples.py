#!/usr/bin/env python3
"""生成 ``samples/`` 下的本地联版样包与损坏/膨胀样包（仅用标准库 + app.packfmt）。

产物：
  lianban_spec.json              小联版的人类可读 JSON 规格
  lianban.pack                    本地联版合法包（底版 + 4 平移/直传子稿）
  lianban_big_5000x50.pack       5000 笔底版 + 50 异位子稿（≤192 KiB）
  lianban_big.meta.json           大样包的规模/校验元数据
  corrupt_bad_magic.pack         魔数被改
  corrupt_truncated.pack         尾部截断
  corrupt_checksum.pack          载荷翻转但 CRC 未更新
  corrupt_out_of_bounds.pack     长度字段越界
  corrupt_version.pack           不支持的版本号（CRC 合法）
  corrupt_empty_draft.pack        空稿（0 笔）
  corrupt_nonfinite.pack         NaN 坐标
  corrupt_duplicate_id.pack      同 artwork_id 异笔
  bloat_expansion.pack            小文件、引用展开炸弹（超展开限）

用法：python3 scripts/make_samples.py [--check]
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.packfmt import (  # noqa: E402
    CRC_SIZE,
    HEADER_SIZE,
    HEADER_STRUCT,
    MAGIC,
    FORMAT_VERSION,
    PackError,
    PackDocument,
    PackSheet,
    PackStroke,
    ROLE_VARIANT,
    build_package,
    parse_package,
    spec_to_document,
)
from pack_fixtures import (  # noqa: E402
    BIG_BASE_STROKES,
    BIG_MAX_ATTACHED,
    BIG_VARIANT_COUNT,
    PACK_SIZE_LIMIT_KIB,
    SAMPLES_DIR,
    big_spec,
    small_spec,
)


def write_file(name: str, data: bytes) -> str:
    path = os.path.join(SAMPLES_DIR, name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def pack_raw(sheet_records: bytes, *, sheet_count: int,
             body_len: int | None = None, expanded: int = 0,
             version: int = FORMAT_VERSION, flags: int = 0,
             magic: bytes = MAGIC, crc: int | None = None) -> bytes:
    """按 PLT-PACK/1 帧格式手工组装（用于构造畸形样包）。"""
    if body_len is None:
        body_len = len(sheet_records)
    header = HEADER_STRUCT.pack(
        magic, version, flags, sheet_count, body_len, expanded, 0)
    head_body = header + sheet_records
    if crc is None:
        crc = zlib.crc32(head_body) & 0xFFFFFFFF
    return head_body + struct.pack("<I", crc)


def sheet_record(content: bytes) -> bytes:
    return struct.pack("<I", len(content)) + content


def simple_sheet_content(aid: str, *, mode: int = 0, role: int = 0,
                         strokes: list[tuple[float, float, float, float]] | None = None,
                         ref: int | None = None, dx: float = 0.0, dy: float = 0.0,
                         name: str | None = None,
                         id_len_override: int | None = None) -> bytes:
    """手工构造一个 sheet 记录体（允许故意写坏长度）。"""
    strokes = strokes or []
    flags = 0x01 if ref is not None else 0
    out = bytearray(struct.pack("<BB", flags, mode))
    id_raw = aid.encode("utf-8")
    name_raw = (name or aid).encode("utf-8")
    out += struct.pack("<H", id_len_override if id_len_override is not None
                       else len(id_raw))
    out += id_raw
    out += struct.pack("<H", len(name_raw)) + name_raw
    out += struct.pack("<B", role)
    if ref is not None:
        out += struct.pack("<H", ref)
        out += struct.pack("<dd", dx, dy)
    out += struct.pack("<I", len(strokes))
    for st in strokes:
        if mode == 1:
            out += struct.pack("<iiii", *[int(v) for v in st])
        else:
            out += struct.pack("<dddd", *st)
    return bytes(out)


def mutate(data: bytes, offset: int, value: int) -> bytes:
    buf = bytearray(data)
    buf[offset] = value
    return bytes(buf)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true",
                        help="生成后立即用 parse_package 校验合法包、确认坏包被拒")
    args = parser.parse_args()

    os.makedirs(SAMPLES_DIR, exist_ok=True)
    print(f"[make-samples] 输出目录 {SAMPLES_DIR}")

    # 1) 小联版规格 JSON + 合法包 ------------------------------------------------
    spec = small_spec()
    spec_path = write_file("lianban_spec.json",
                           json.dumps(spec, ensure_ascii=False, indent=2).encode("utf-8"))
    small_doc = spec_to_document(spec)
    small_pack = build_package(small_doc)
    small_path = write_file("lianban.pack", small_pack)
    info = {
        "file": "lianban.pack",
        "bytes": len(small_pack),
        "sheet_count": len(small_doc.sheets),
        "expanded_strokes": sum(small_doc.expanded_counts()),
        "spec": "lianban_spec.json",
    }
    print(f"  lianban.pack            {len(small_pack):6d} B  "
          f"sheets={info['sheet_count']} expanded={info['expanded_strokes']}")

    # 2) 大性能样包 --------------------------------------------------------------
    bspec = big_spec()
    big_doc = spec_to_document(bspec)
    big_pack = build_package(big_doc)
    big_path = write_file("lianban_big_5000x50.pack", big_pack)
    big_kib = len(big_pack) / 1024
    meta = {
        "file": "lianban_big_5000x50.pack",
        "base_strokes": BIG_BASE_STROKES,
        "variant_count": BIG_VARIANT_COUNT,
        "max_attached_per_variant": BIG_MAX_ATTACHED,
        "bytes": len(big_pack),
        "kib": round(big_kib, 2),
        "limit_kib": PACK_SIZE_LIMIT_KIB,
        "within_limit": len(big_pack) <= PACK_SIZE_LIMIT_KIB * 1024,
        "inline_strokes": sum(len(s.strokes) for s in big_doc.sheets),
        "expanded_strokes": sum(big_doc.expanded_counts()),
        "encoding": "PLT-PACK/1; integer coordinates use i32 mode",
    }
    write_file("lianban_big.meta.json",
               json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    print(f"  lianban_big_5000x50.pack {len(big_pack):6d} B  = {big_kib:6.1f} KiB "
          f"(limit {PACK_SIZE_LIMIT_KIB} KiB, within={meta['within_limit']})")
    if not meta["within_limit"]:
        print("  [ERROR] 大样包超过 192 KiB！", file=sys.stderr)
        return 1

    # 3) 损坏样包 ----------------------------------------------------------------
    write_file("corrupt_bad_magic.pack", mutate(small_pack, 0, small_pack[0] ^ 0xFF))
    write_file("corrupt_truncated.pack", small_pack[:-64])
    write_file("corrupt_checksum.pack", mutate(small_pack, 40, small_pack[40] ^ 0xFF))

    # 越界：id 长度字段谎称 400，但记录体里只有少量字节（且超过 MAX_ID_LEN=128）
    oob_content = simple_sheet_content(
        "x", id_len_override=400) + b"yyyyyyyy"
    oob_body = sheet_record(oob_content)
    write_file("corrupt_out_of_bounds.pack",
               pack_raw(oob_body, sheet_count=1, expanded=1))

    # 版本号错误（CRC 按错误头重新计算，因此先撞到版本校验）
    write_file("corrupt_version.pack",
               pack_raw(sheet_record(simple_sheet_content("v", strokes=[(0, 0, 1, 1)])),
                        sheet_count=1, expanded=1, version=99))

    # 空稿：合法帧 + 合法 CRC，但 0 笔
    empty_body = sheet_record(simple_sheet_content("empty-draft", strokes=[]))
    write_file("corrupt_empty_draft.pack",
               pack_raw(empty_body, sheet_count=1, expanded=0))

    # 非有限坐标：f64 NaN
    nan_bits = struct.pack("<d", float("nan"))
    nan_content = bytearray(simple_sheet_content("nan-draft", mode=0,
                                                  strokes=[(0.0, 0.0, 1.0, 1.0)]))
    # 直接在末尾把最后一个坐标（y2）替换成 NaN
    nan_content[-8:] = nan_bits
    nan_body = sheet_record(bytes(nan_content))
    write_file("corrupt_nonfinite.pack",
               pack_raw(nan_body, sheet_count=1, expanded=1))

    # 同 artwork_id 异笔（CRC 合法，语义冲突）
    dup_body = b"".join([
        sheet_record(simple_sheet_content("DUP", strokes=[(0, 0, 1, 1)])),
        sheet_record(simple_sheet_content("DUP", strokes=[(9, 9, 8, 8)])),
    ])
    write_file("corrupt_duplicate_id.pack",
               pack_raw(dup_body, sheet_count=2, expanded=2))

    # 膨胀包：1 个 1200 笔底版 + 600 个 ref 引用稿 -> 展开 721,200 笔 > 500k 上限
    base_strokes = [(float(i), float(i), float(i + 1), float(i + 1))
                    for i in range(1200)]
    bomb_body = sheet_record(simple_sheet_content(
        "bloat-base", role=0, mode=1, strokes=base_strokes))
    for i in range(600):
        bomb_body += sheet_record(simple_sheet_content(
            f"bloat-v{i:03d}", role=ROLE_VARIANT, ref=0,
            dx=float(i), dy=0.0, strokes=[]))
    write_file("bloat_expansion.pack",
               pack_raw(bomb_body, sheet_count=601, expanded=721200))

    print("  损坏/膨胀样包：bad_magic / truncated / checksum / out_of_bounds / "
          "version / empty_draft / nonfinite / duplicate_id / bloat_expansion")

    # 4) 可选自检：合法包必须可解析；坏包必须抛 PackError 且错误码符合预期 --------
    if args.check:
        for name in ("lianban.pack", "lianban_big_5000x50.pack"):
            with open(os.path.join(SAMPLES_DIR, name), "rb") as fh:
                doc = parse_package(fh.read())
            print(f"  [check] {name} 解析通过：{len(doc.sheets)} sheets")
        expectations = {
            "corrupt_bad_magic.pack": "pack_bad_magic",
            "corrupt_truncated.pack": "pack_truncated",
            "corrupt_checksum.pack": "pack_checksum_mismatch",
            "corrupt_out_of_bounds.pack": "pack_out_of_bounds",
            "corrupt_version.pack": "pack_unsupported_version",
            "corrupt_empty_draft.pack": "pack_empty_draft",
            "corrupt_nonfinite.pack": "pack_non_finite_coordinate",
            "corrupt_duplicate_id.pack": "pack_duplicate_artwork_conflict",
            "bloat_expansion.pack": "pack_expansion_limit",
        }
        failed = 0
        for name, code in expectations.items():
            with open(os.path.join(SAMPLES_DIR, name), "rb") as fh:
                blob = fh.read()
            try:
                parse_package(blob)
                print(f"  [check][FAIL] {name} 应当被拒绝（期望 {code}）")
                failed += 1
            except PackError as exc:
                ok = exc.code == code
                print(f"  [check][{'PASS' if ok else 'FAIL'}] {name} -> {exc.code}"
                      f"（期望 {code}）")
                if not ok:
                    failed += 1
        if failed:
            print(f"[make-samples] {failed} 个样包校验失败", file=sys.stderr)
            return 2
        print("[make-samples] 全部样包自检通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

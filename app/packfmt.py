"""联版二进制包格式 ``PLT-PACK/1`` 与严格解包/校验。

背景
----
联版（imposition）把一份**底版**平移成多份**异位子稿**，并常补裁切线等附笔。
JSON 只能收单稿、无法收发紧凑二进制包，因此定义本格式：

* 一个包 = 24 字节文件头 + 若干 sheet 记录 + 4 字节 CRC32 尾；
* sheet 记录用 ``u32 rec_len + content`` 成帧，所有长度字段都做边界检查；
* 坐标默认按 ``f64`` 小端存储（IEEE 双精度，编解码逐位往返）；当一稿全部坐标
  都是 ``int32`` 范围内的整数时，编码器自动改用 ``i32`` 模式以压缩体积；
* 平移子稿用 **ref + (dx,dy)** 引用底版，线上只存一份底版笔画与每份子稿的
  少量附笔（裁切线），展开后才得到完整异位稿 —— 5000 笔底版 + 50 份各附至多
  5 笔的子稿，整包可控制在 192 KiB 内；
* 解包是纯函数、先全量校验（魔数/版本/截断/越界/CRC/空稿/非有限坐标/展开限/
  同号异笔），全部通过后调用方才允许入队，保证坏包零入队。

错误一律抛 :class:`PackError`，带稳定的机器可读 ``code`` 与建议 HTTP 状态。
"""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# 常量与限制
# --------------------------------------------------------------------------- #

MAGIC = b"PLT-PACK"          # 8 字节魔数
FORMAT_VERSION = 1

HEADER_STRUCT = struct.Struct("<8sBBHIII")
HEADER_SIZE = HEADER_STRUCT.size          # 24
CRC_SIZE = 4

COORD_F64 = 0               # 每坐标 8 字节 IEEE double
COORD_I32 = 1               # 每坐标 4 字节有符号整数（值必须落在 int32）

FLAG_HAS_REF = 0x01        # sheet_flags 位 0：本稿是平移引用稿

ROLE_PLAIN = 0             # 普通直传稿
ROLE_BASE = 1              # 底版
ROLE_VARIANT = 2           # 平移子稿

MAX_SHEETS = 1024
MAX_ID_LEN = 128
MAX_NAME_LEN = 256
MAX_INLINE_STROKES_PER_SHEET = 200_000
MAX_TOTAL_INLINE_STROKES = 1_000_000
# 展开（ref 平移复制）后允许的总笔画数；合法的 5000x50 联版约 25.5 万
MAX_EXPANDED_STROKES = 500_000
# 解析器自身的输入硬上限（HTTP 层另有更紧的请求体限制）
MAX_PACK_BYTES = 16 * 1024 * 1024

I32_MIN = -(1 << 31)
I32_MAX = (1 << 31) - 1


class PackError(ValueError):
    """包格式/校验错误。``code`` 为稳定错误码，``status`` 为建议 HTTP 状态。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #

@dataclass
class PackStroke:
    x1: float
    y1: float
    x2: float
    y2: float

    def coords(self) -> Tuple[float, float, float, float]:
        return (self.x1, self.y1, self.x2, self.y2)

    def as_dict(self) -> Dict[str, float]:
        return {"x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2}


@dataclass
class PackSheet:
    artwork_id: str
    name: str = ""
    role: int = ROLE_PLAIN
    # 平移引用：ref_index 指向包内更早的 sheet；dx/dy 为平移量
    ref_index: Optional[int] = None
    dx: float = 0.0
    dy: float = 0.0
    # 本稿显式携带的笔画：底版/直传稿即完整笔序；引用稿则是附加笔（裁切线等）
    strokes: List[PackStroke] = field(default_factory=list)
    coord_mode: int = COORD_F64


@dataclass
class PackDocument:
    sheets: List[PackSheet]
    title: str = ""

    # ------------------------------------------------------------------ #
    # 展开
    # ------------------------------------------------------------------ #

    def expanded_counts(self) -> List[int]:
        """每个 sheet 展开后的笔画数（只计数，不物化坐标）。"""
        cache: Dict[int, int] = {}

        def count(i: int, stack: frozenset) -> int:
            if i in cache:
                return cache[i]
            s = self.sheets[i]
            n = len(s.strokes)
            if s.ref_index is not None:
                r = s.ref_index
                if r in stack or r >= i:
                    raise PackError("pack_bad_ref",
                                    f"sheet {i} 的引用 {r} 非法（必须指向更早的稿）")
                n += count(r, stack | {i})
            cache[i] = n
            return n

        return [count(i, frozenset()) for i in range(len(self.sheets))]

    def expanded_sheets(self) -> List[List[PackStroke]]:
        """把所有平移引用展开为完整笔序。

        顺序约定：引用稿 = 被引用底版按原笔序平移后的全部笔画，
        其后拼接本稿自带的附笔（裁切线等）。
        """
        cache: Dict[int, List[PackStroke]] = {}

        def expand(i: int, stack: frozenset) -> List[PackStroke]:
            if i in cache:
                # 复用不可变语义：返回副本，避免调用方改到缓存
                return [PackStroke(*st.coords()) for st in cache[i]]
            s = self.sheets[i]
            if s.ref_index is None:
                out = [PackStroke(*st.coords()) for st in s.strokes]
            else:
                r = s.ref_index
                if r in stack or r >= i:
                    raise PackError("pack_bad_ref",
                                    f"sheet {i} 的引用 {r} 非法（必须指向更早的稿）")
                src = expand(r, stack | {i})
                out = [
                    PackStroke(st.x1 + s.dx, st.y1 + s.dy,
                               st.x2 + s.dx, st.y2 + s.dy)
                    for st in src
                ]
                out.extend(PackStroke(*st.coords()) for st in s.strokes)
            cache[i] = out
            return [PackStroke(*st.coords()) for st in out]

        return [expand(i, frozenset()) for i in range(len(self.sheets))]

    def expanded_submissions(self) -> List[Dict[str, Any]]:
        """转成引擎 ``submit`` 可直接消费的 JSON 形态（坐标为 float）。"""
        expanded = self.expanded_sheets()
        result: List[Dict[str, Any]] = []
        for s, strokes in zip(self.sheets, expanded):
            result.append({
                "artwork_id": s.artwork_id,
                "name": s.name or s.artwork_id,
                "role": s.role,
                "strokes": [st.as_dict() for st in strokes],
            })
        return result


# --------------------------------------------------------------------------- #
# 边界安全的读取器
# --------------------------------------------------------------------------- #

class _Reader:
    def __init__(self, buf: bytes, what: str):
        self.buf = buf
        self.pos = 0
        self.what = what

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.buf):
            raise PackError(
                "pack_truncated",
                f"{self.what} 数据截断：需要 {n} 字节，"
                f"偏移 {self.pos}，剩余 {max(0, len(self.buf) - self.pos)} 字节")
        chunk = self.buf[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack("<H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def f64(self) -> float:
        return struct.unpack("<d", self.take(8))[0]

    def utf8(self, max_len: int, field: str) -> str:
        n = self.u16()
        if n > max_len:
            raise PackError(
                "pack_out_of_bounds",
                f"{self.what} 的 {field} 长度 {n} 超过上限 {max_len}")
        raw = self.take(n)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PackError("pack_bad_field",
                            f"{self.what} 的 {field} 不是合法 UTF-8：{exc}") from exc

    def require_end(self) -> None:
        if self.pos != len(self.buf):
            raise PackError(
                "pack_trailing_bytes",
                f"{self.what} 记录体末尾有 {len(self.buf) - self.pos} 个未解析字节")


def _finite_or_raise(value: float, where: str) -> float:
    if not math.isfinite(value):
        raise PackError("pack_non_finite_coordinate",
                        f"{where} 出现非有限坐标 {value!r}（NaN/Inf 禁止入包）")
    return value


# --------------------------------------------------------------------------- #
# 语义校验
# --------------------------------------------------------------------------- #

def validate_document(doc: PackDocument, *, from_wire: bool = False) -> None:
    """对已解析/已构造的文档做全部跨稿校验。"""
    sheets = doc.sheets
    if not sheets:
        raise PackError("pack_empty_package", "包内没有任何稿（sheet 数为 0）")
    if len(sheets) > MAX_SHEETS:
        raise PackError("pack_sheet_limit",
                        f"稿数 {len(sheets)} 超过展开/包上限 {MAX_SHEETS}")

    total_inline = 0
    for i, s in enumerate(sheets):
        if not isinstance(s.artwork_id, str) or not s.artwork_id.strip():
            raise PackError("pack_bad_field", f"第 {i} 稿缺少非空 artwork_id")
        if len(s.artwork_id.encode("utf-8")) > MAX_ID_LEN:
            raise PackError("pack_bad_field",
                            f"artwork_id {s.artwork_id!r} 超过 {MAX_ID_LEN} 字节")
        if len(s.name.encode("utf-8")) > MAX_NAME_LEN:
            raise PackError("pack_bad_field", f"第 {i} 稿 name 超过 {MAX_NAME_LEN} 字节")
        if s.role not in (ROLE_PLAIN, ROLE_BASE, ROLE_VARIANT):
            raise PackError("pack_bad_field", f"第 {i} 稿 role={s.role} 非法")
        if not math.isfinite(s.dx) or not math.isfinite(s.dy):
            raise PackError("pack_non_finite_coordinate",
                            f"稿 {s.artwork_id!r} 平移量 dx/dy 非有限")
        n_inline = len(s.strokes)
        if n_inline > MAX_INLINE_STROKES_PER_SHEET:
            raise PackError("pack_stroke_limit",
                            f"稿 {s.artwork_id!r} 显式笔画 {n_inline} 超过单稿上限")
        total_inline += n_inline
        if total_inline > MAX_TOTAL_INLINE_STROKES:
            raise PackError("pack_stroke_limit",
                            f"包内显式笔画总数超过 {MAX_TOTAL_INLINE_STROKES}")
        for j, st in enumerate(s.strokes):
            for v in st.coords():
                if not math.isfinite(v):
                    raise PackError(
                        "pack_non_finite_coordinate",
                        f"稿 {s.artwork_id!r} 第 {j} 笔含非有限坐标")
        if s.ref_index is not None:
            if not (0 <= s.ref_index < i):
                raise PackError(
                    "pack_bad_ref",
                    f"稿 {s.artwork_id!r} 的 ref_index={s.ref_index} 必须指向更早的稿")
            if s.ref_index >= len(sheets):
                raise PackError("pack_out_of_bounds", "ref_index 超出稿表范围")

    counts = doc.expanded_counts()
    total_expanded = sum(counts)
    if total_expanded > MAX_EXPANDED_STROKES:
        raise PackError(
            "pack_expansion_limit",
            f"展开后总笔画 {total_expanded} 超过上限 {MAX_EXPANDED_STROKES}；"
            "疑似膨胀包（引用展开炸弹），整包拒绝")

    # 空稿：展开后一笔都没有 -> 拒绝
    for i, (s, n) in enumerate(zip(sheets, counts)):
        if n == 0:
            raise PackError(
                "pack_empty_draft",
                f"稿 {s.artwork_id!r}（第 {i} 份）展开后为空稿，空稿禁止入包")

    # 同 artwork_id 必须同笔（坐标序列逐位一致）；同号同笔允许复用
    signatures: Dict[str, Tuple[Tuple[float, float, float, float], ...]] = {}
    expanded = doc.expanded_sheets()
    for s, strokes in zip(sheets, expanded):
        sig = tuple(st.coords() for st in strokes)
        prev = signatures.get(s.artwork_id)
        if prev is None:
            signatures[s.artwork_id] = sig
        elif prev != sig:
            raise PackError(
                "pack_duplicate_artwork_conflict",
                f"同一 artwork_id {s.artwork_id!r} 在包内出现不同笔序/坐标"
                "（同号异笔），整包拒绝")


# --------------------------------------------------------------------------- #
# 编码
# --------------------------------------------------------------------------- #

def _coords_fit_i32(strokes: List[PackStroke]) -> bool:
    for st in strokes:
        for v in st.coords():
            if not math.isfinite(v) or not float(v).is_integer():
                return False
            iv = int(v)
            if not (I32_MIN <= iv <= I32_MAX):
                return False
    return True


def _encode_sheet_content(s: PackSheet) -> bytes:
    if s.coord_mode == COORD_I32:
        if not _coords_fit_i32(s.strokes):
            raise PackError("pack_bad_field",
                             f"稿 {s.artwork_id!r} 标记 i32 但坐标不都是 int32 整数")
        mode = COORD_I32
    else:
        mode = COORD_F64
    flags = FLAG_HAS_REF if s.ref_index is not None else 0
    out = bytearray()
    out += struct.pack("<BB", flags, mode)
    id_raw = s.artwork_id.encode("utf-8")
    name_raw = (s.name or s.artwork_id).encode("utf-8")
    if len(id_raw) > MAX_ID_LEN or len(name_raw) > MAX_NAME_LEN:
        raise PackError("pack_bad_field", f"稿 {s.artwork_id!r} 的 id/name 超长")
    out += struct.pack("<H", len(id_raw)) + id_raw
    out += struct.pack("<H", len(name_raw)) + name_raw
    out += struct.pack("<B", s.role)
    if s.ref_index is not None:
        # ref 范围（必须指向更早的稿）已由 build_package -> validate_document 保证
        out += struct.pack("<H", s.ref_index)
        out += struct.pack("<dd", s.dx, s.dy)
    out += struct.pack("<I", len(s.strokes))
    for st in s.strokes:
        if mode == COORD_I32:
            out += struct.pack("<iiii", *[int(v) for v in st.coords()])
        else:
            out += struct.pack("<dddd", *st.coords())
    return bytes(out)


def build_package(doc: PackDocument) -> bytes:
    """把文档编码为完整二进制包（含头与 CRC 尾）。"""
    validate_document(doc)

    body = bytearray()
    for i, s in enumerate(doc.sheets):
        # 编码器自动选择紧凑坐标模式（仅对本稿显式笔画）
        if s.coord_mode == COORD_F64 and _coords_fit_i32(s.strokes):
            s.coord_mode = COORD_I32
        content = _encode_sheet_content(s)
        if len(content) > 0xFFFFFFFF:
            raise PackError("pack_out_of_bounds", "单稿记录过大")
        body += struct.pack("<I", len(content))
        body += content

    expanded_total = sum(doc.expanded_counts())
    header = HEADER_STRUCT.pack(
        MAGIC, FORMAT_VERSION, 0, len(doc.sheets),
        len(body), expanded_total, 0)
    head_body = header + bytes(body)
    crc = zlib.crc32(head_body) & 0xFFFFFFFF
    return head_body + struct.pack("<I", crc)


# --------------------------------------------------------------------------- #
# 解码（严格、有界）
# --------------------------------------------------------------------------- #

def _parse_sheet_record(rec: bytes, index: int) -> PackSheet:
    r = _Reader(rec, f"sheet[{index}]")
    flags = r.u8()
    mode = r.u8()
    if flags & ~FLAG_HAS_REF:
        raise PackError("pack_bad_header", f"sheet[{index}] flags 含保留位")
    if mode not in (COORD_F64, COORD_I32):
        raise PackError("pack_bad_header", f"sheet[{index}] coord_mode={mode} 未知")
    artwork_id = r.utf8(MAX_ID_LEN, "artwork_id")
    name = r.utf8(MAX_NAME_LEN, "name")
    role = r.u8()
    ref_index: Optional[int] = None
    dx = dy = 0.0
    if flags & FLAG_HAS_REF:
        ref_index = r.u16()
        dx = _finite_or_raise(r.f64(), f"sheet[{index}] dx")
        dy = _finite_or_raise(r.f64(), f"sheet[{index}] dy")
    count = r.u32()
    if count > MAX_INLINE_STROKES_PER_SHEET:
        raise PackError("pack_stroke_limit",
                        f"sheet[{index}]（{artwork_id!r}）声明 {count} 笔超过单稿上限")
    strokes: List[PackStroke] = []
    for j in range(count):
        if mode == COORD_I32:
            x1, y1, x2, y2 = (float(v) for v in struct.unpack("<iiii", r.take(16)))
        else:
            x1, y1, x2, y2 = struct.unpack("<dddd", r.take(32))
            for v, nm in ((x1, "x1"), (y1, "y1"), (x2, "x2"), (y2, "y2")):
                _finite_or_raise(v, f"sheet[{index}] stroke[{j}].{nm}")
        strokes.append(PackStroke(x1, y1, x2, y2))
    r.require_end()
    return PackSheet(
        artwork_id=artwork_id, name=name, role=role,
        ref_index=ref_index, dx=dx, dy=dy,
        strokes=strokes, coord_mode=mode)


def parse_package(data: bytes) -> PackDocument:
    """解析并**全量校验**一个包；任何不合规都抛 :class:`PackError`。

    成功返回的文档已通过展开限/空稿/同号异笔等跨稿校验，可直接原子入队。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise PackError("pack_bad_request", "包体必须是二进制字节")
    data = bytes(data)
    if len(data) > MAX_PACK_BYTES:
        raise PackError("pack_too_large",
                        f"包体 {len(data)} 字节超过解析上限 {MAX_PACK_BYTES}", 413)
    if len(data) < len(MAGIC):
        raise PackError("pack_truncated",
                        f"包只有 {len(data)} 字节，不足 {len(MAGIC)} 字节魔数")
    if data[:len(MAGIC)] != MAGIC:
        raise PackError("pack_bad_magic",
                        f"坏魔数：期望 {MAGIC!r}，实际 {data[:len(MAGIC)]!r}")
    if len(data) < HEADER_SIZE + CRC_SIZE:
        raise PackError("pack_truncated",
                        f"包长度 {len(data)} 不足文件头+CRC 尾 "
                        f"{HEADER_SIZE + CRC_SIZE} 字节")

    magic, version, flags, sheet_count, body_len, _expanded_decl, _reserved = \
        HEADER_STRUCT.unpack_from(data, 0)
    if magic != MAGIC:  # 理论上前面已挡，双保险
        raise PackError("pack_bad_magic", "文件头魔数不匹配")
    if version != FORMAT_VERSION:
        raise PackError("pack_unsupported_version",
                        f"包版本 {version} 不受支持（本服务支持 {FORMAT_VERSION}）")
    if flags != 0:
        raise PackError("pack_bad_header", f"文件头 flags={flags} 含未知位")
    if not (1 <= sheet_count <= MAX_SHEETS):
        raise PackError("pack_sheet_limit",
                        f"文件头 sheet_count={sheet_count} 超出 1..{MAX_SHEETS}")

    expected_len = HEADER_SIZE + body_len + CRC_SIZE
    if len(data) < expected_len:
        raise PackError(
            "pack_truncated",
            f"包被截断：声明总长 {expected_len}（头 {HEADER_SIZE}+体 {body_len}"
            f"+CRC {CRC_SIZE}），实际 {len(data)}，缺 {expected_len - len(data)} 字节")
    if len(data) > expected_len:
        raise PackError(
            "pack_trailing_bytes",
            f"包尾部有 {len(data) - expected_len} 个多余字节")

    crc_offset = HEADER_SIZE + body_len
    crc_expected = struct.unpack_from("<I", data, crc_offset)[0]
    crc_actual = zlib.crc32(data[:crc_offset]) & 0xFFFFFFFF
    if crc_actual != crc_expected:
        raise PackError(
            "pack_checksum_mismatch",
            f"CRC32 校验失败：包内 {crc_expected:08x}，计算 {crc_actual:08x}"
            "（字节损坏或被篡改）")

    body = data[HEADER_SIZE:crc_offset]
    sheets: List[PackSheet] = []
    pos = 0
    total_inline = 0
    for i in range(sheet_count):
        if pos + 4 > len(body):
            raise PackError("pack_truncated",
                            f"sheet[{i}] 的记录长度字段缺失（body 偏移 {pos}）")
        (rec_len,) = struct.unpack_from("<I", body, pos)
        pos += 4
        if rec_len > len(body) - pos:
            raise PackError(
                "pack_out_of_bounds",
                f"sheet[{i}] 记录长度 {rec_len} 超出 body 剩余 "
                f"{len(body) - pos} 字节（长度字段越界）")
        rec = body[pos:pos + rec_len]
        pos += rec_len
        sheet = _parse_sheet_record(rec, i)
        total_inline += len(sheet.strokes)
        if total_inline > MAX_TOTAL_INLINE_STROKES:
            raise PackError("pack_stroke_limit",
                            f"包内显式笔画总数超过 {MAX_TOTAL_INLINE_STROKES}")
        sheets.append(sheet)

    if pos != len(body):
        raise PackError("pack_trailing_bytes",
                        f"sheet 记录解析完后 body 还剩 {len(body) - pos} 字节")

    doc = PackDocument(sheets=sheets)
    validate_document(doc, from_wire=True)
    return doc


# --------------------------------------------------------------------------- #
# JSON 联版规格 -> 文档（POST /api/pack 的请求体）
# --------------------------------------------------------------------------- #

def _coerce_strokes(raw: Any, where: str) -> List[PackStroke]:
    # 复用引擎的三种笔画写法归一（对象 x1.. / start-end / 四元数组）
    from .engine import normalize_stroke  # 局部导入避免循环依赖
    if not isinstance(raw, list) or not raw:
        raise PackError("pack_empty_draft", f"{where} 的 strokes 必须是非空数组")
    out: List[PackStroke] = []
    for i, item in enumerate(raw):
        try:
            c = normalize_stroke(item, i)
        except ValueError as exc:
            raise PackError("pack_bad_stroke", f"{where} 第 {i} 笔无法解析：{exc}") from exc
        st = PackStroke(c["x1"], c["y1"], c["x2"], c["y2"])
        for v in st.coords():
            _finite_or_raise(v, f"{where} 第 {i} 笔")
        out.append(st)
    return out


def _shift_value(raw: Dict[str, Any], *keys: str, default: float = 0.0) -> float:
    for k in keys:
        if k in raw and raw[k] is not None:
            v = raw[k]
            if isinstance(v, bool):
                raise PackError("pack_bad_field", f"平移量 {k} 必须是数字")
            try:
                fv = float(v)
            except (TypeError, ValueError) as exc:
                raise PackError("pack_bad_field", f"平移量 {k} 必须是数字：{v!r}") from exc
            if not math.isfinite(fv):
                raise PackError("pack_non_finite_coordinate",
                                f"平移量 {k} 非有限：{v!r}")
            return fv
    return default


def _extract_shift(raw: Dict[str, Any]) -> Tuple[float, float]:
    """从多种常见写法提取 (dx, dy)：dx/dy 标量，或 translate/offset/shift
    为 ``[x,y]`` / ``{"x":..,"y":..}`` / ``{"dx":..,"dy":..}``。"""
    dx = _shift_value(raw, "dx", "offset_x", "shift_x", "tx", "x")
    dy = _shift_value(raw, "dy", "offset_y", "shift_y", "ty", "y")
    for key in ("translate", "translation", "offset", "shift", "delta"):
        v = raw.get(key)
        if v is None:
            continue
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            cx, cy = v[0], v[1]
        elif isinstance(v, dict):
            cx = v.get("x", v.get("dx", v.get("ox")))
            cy = v.get("y", v.get("dy", v.get("oy")))
        else:
            raise PackError("pack_bad_field",
                            f"{key} 平移量必须是 [dx,dy] 或 {{x,y}} 对象：{v!r}")
        if cx is None or cy is None:
            continue
        try:
            dx, dy = float(cx), float(cy)
        except (TypeError, ValueError) as exc:
            raise PackError("pack_bad_field",
                            f"{key} 平移量含非数字：{v!r}") from exc
        if not (math.isfinite(dx) and math.isfinite(dy)):
            raise PackError("pack_non_finite_coordinate",
                            f"{key} 平移量非有限：{v!r}")
        break
    return dx, dy


def _resolve_ref(raw_ref: Any, base_index: int,
                 id_to_index: Dict[str, int], current_index: int) -> Optional[int]:
    if raw_ref is None:
        return None
    if isinstance(raw_ref, bool):
        raise PackError("pack_bad_ref", "ref 不能是布尔值")
    if isinstance(raw_ref, int):
        idx = raw_ref
    elif isinstance(raw_ref, str):
        if raw_ref in id_to_index:
            idx = id_to_index[raw_ref]
        elif raw_ref.strip().isdigit():
            idx = int(raw_ref)
        else:
            raise PackError("pack_bad_ref", f"ref {raw_ref!r} 既不是稿序号也不是已知 artwork_id")
    else:
        raise PackError("pack_bad_ref", f"ref 类型非法：{raw_ref!r}")
    if not (0 <= idx < current_index):
        raise PackError("pack_bad_ref",
                        f"ref={idx} 必须指向当前稿（{current_index}）之前的底版/子稿")
    return idx


def spec_to_document(payload: Dict[str, Any]) -> PackDocument:
    """把 ``POST /api/pack`` 的 JSON 联版规格归一为 :class:`PackDocument`。

    支持三种形态（可混用）：

    * ``{"base": {artwork_id,name,strokes}, "variants": [...]}``：
      底版 + 平移子稿；variant 默认引用 base（index 0），带 ``dx/dy`` 平移与
      可选 ``strokes`` 附笔（裁切线）；``"direct": true`` 时其 strokes 即完整直传稿；
    * ``{"sheets": [{...}]}``：完全通用的稿列表，每稿可用 ``ref`` 引用更早的稿；
    * 顶层本身就是一个 sheet（含 ``strokes``）时也接受（单稿打包）。
    """
    if not isinstance(payload, dict):
        raise PackError("pack_bad_request", "pack 规格必须是 JSON 对象")

    raw_sheets: List[Tuple[Dict[str, Any], str]] = []  # (spec, kind)
    title = str(payload.get("title") or payload.get("name") or "")

    base = payload.get("base")
    variants = payload.get("variants")
    if base is not None:
        if not isinstance(base, dict):
            raise PackError("pack_bad_request", "base 必须是稿对象")
        raw_sheets.append((base, "base"))
        if variants is not None:
            if not isinstance(variants, list):
                raise PackError("pack_bad_request", "variants 必须是数组")
            for v in variants:
                if not isinstance(v, dict):
                    raise PackError("pack_bad_request", "variants 每项必须是稿对象")
                raw_sheets.append((v, "variant"))

    generic = payload.get("sheets")
    if generic is not None:
        if not isinstance(generic, list):
            raise PackError("pack_bad_request", "sheets 必须是数组")
        for s in generic:
            if not isinstance(s, dict):
                raise PackError("pack_bad_request", "sheets 每项必须是稿对象")
            raw_sheets.append((s, "sheet"))

    if not raw_sheets and isinstance(payload.get("strokes"), list):
        raw_sheets.append((payload, "sheet"))

    if not raw_sheets:
        raise PackError(
            "pack_empty_package",
            "规格中没有任何稿：需要 base+variants、sheets，或顶层 strokes")

    # 先分配 id -> index（仅用于字符串 ref 解析；ref 仍要求指向更早的稿）
    provisional_ids: List[str] = []
    for i, (raw, _kind) in enumerate(raw_sheets):
        aid = str(raw.get("artwork_id") or raw.get("id") or f"sheet-{i + 1:03d}")
        provisional_ids.append(aid)
    id_to_index = {aid: i for i, aid in enumerate(provisional_ids)}

    sheets: List[PackSheet] = []
    for i, (raw, kind) in enumerate(raw_sheets):
        aid = str(raw.get("artwork_id") or raw.get("id") or f"sheet-{i + 1:03d}")
        name = str(raw.get("name") or raw.get("artwork_name") or aid)
        direct = bool(raw.get("direct", False))
        role_raw = raw.get("role")
        if role_raw is not None:
            try:
                role = int(role_raw)
            except (TypeError, ValueError):
                raise PackError("pack_bad_field", f"role 非法：{role_raw!r}")
            if role not in (ROLE_PLAIN, ROLE_BASE, ROLE_VARIANT):
                raise PackError("pack_bad_field", f"role={role} 非法")
        elif kind == "base":
            role = ROLE_BASE
        elif kind == "variant":
            role = ROLE_VARIANT
        else:
            role = ROLE_PLAIN

        inline_raw = raw.get("strokes")
        inline = _coerce_strokes(inline_raw if inline_raw is not None else [],
                                 f"稿 {aid!r}") if inline_raw is not None else []

        ref_index: Optional[int] = None
        shift_keys = ("dx", "dy", "offset_x", "offset_y", "shift_x", "shift_y",
                      "tx", "ty", "translate", "translation", "offset",
                      "shift", "delta")
        has_shift_keys = any(k in raw and raw[k] is not None for k in shift_keys)
        dx = dy = 0.0
        if not direct:
            dx, dy = _extract_shift(raw)
            if raw.get("ref") is not None:
                ref_index = _resolve_ref(raw.get("ref"), 0, id_to_index, i)
            elif kind == "variant" or has_shift_keys or raw.get("derive_base"):
                # variant 默认引用第一个底版（index 0）
                if i == 0:
                    raise PackError("pack_bad_ref", "第一份稿不能是平移引用稿")
                ref_index = 0 if kind == "variant" else None
                if kind != "variant" and ref_index is None and has_shift_keys:
                    # 通用 sheet 给了平移量但没给 ref：默认引用 index 0
                    ref_index = 0

        sheets.append(PackSheet(
            artwork_id=aid, name=name, role=role,
            ref_index=ref_index, dx=dx, dy=dy, strokes=inline))

    doc = PackDocument(sheets=sheets, title=title)
    validate_document(doc)
    return doc


def package_info(data: bytes) -> Dict[str, Any]:
    """不解码全部笔画也能给出包摘要（供响应头/诊断使用）；会做完整校验。"""
    doc = parse_package(data)
    counts = doc.expanded_counts()
    return {
        "format": "PLT-PACK/1",
        "sheet_count": len(doc.sheets),
        "inline_stroke_count": sum(len(s.strokes) for s in doc.sheets),
        "expanded_stroke_count": sum(counts),
        "sheets": [
            {"artwork_id": s.artwork_id, "name": s.name or s.artwork_id,
             "role": s.role, "ref_index": s.ref_index,
             "dx": s.dx, "dy": s.dy,
             "inline_strokes": len(s.strokes),
             "expanded_strokes": n}
            for s, n in zip(doc.sheets, counts)
        ],
    }


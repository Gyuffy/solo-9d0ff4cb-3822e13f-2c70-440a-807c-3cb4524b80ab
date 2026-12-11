# 联版二进制包样包（PLT-PACK/1）

本目录由 `python3 scripts/make_samples.py --check` 确定性生成（纯标准库，
格式实现见 `app/packfmt.py`）。所有 `.pack` 文件都是任务书要求的
**本地联版样包**与**损坏 / 膨胀样包**，可直接用
`curl -X POST --data-binary @samples/<file>.pack http://localhost:8080/api/queues/jia/import`
投递，或被 `scripts/pack_selftest.py` / `scripts/pack_rss_stress.py` 自动使用。

## 合法联版样包

| 文件 | 说明 |
| --- | --- |
| `lianban_spec.json` | 小联版的人类可读 JSON 规格（底版 12 笔 + 3 份平移子稿，各带裁切线附笔 + 1 份 `direct` 直传稿） |
| `lianban.pack` | 由 `lianban_spec.json` 编成的合法包，775 B，5 份稿，展开 65 笔 |
| `lianban_big_5000x50.pack` | **性能条款样包**：5000 笔底版派生 50 份异位子稿，每份附至多 5 笔；87 719 B ≈ **85.7 KiB ≤ 192 KiB**；展开总笔画 255 250 |
| `lianban_big.meta.json` | 大样包的规模、字节数、展开笔数与达标元数据 |

重新生成 / 校验：

```bash
python3 scripts/make_samples.py --check
```

## 损坏与膨胀样包（投递导入均应得到 4xx 且零入队）

| 文件 | 构造手法 | 服务错误码 |
| --- | --- | --- |
| `corrupt_bad_magic.pack` | 首字节魔数翻转 | `pack_bad_magic` |
| `corrupt_truncated.pack` | 合法包尾部砍掉 64 字节 | `pack_truncated` |
| `corrupt_checksum.pack` | 载荷翻转 1 字节、CRC 尾不改 | `pack_checksum_mismatch` |
| `corrupt_out_of_bounds.pack` | artwork_id 长度字段谎称 400（越界） | `pack_out_of_bounds` |
| `corrupt_version.pack` | 版本号=99（CRC 合法） | `pack_unsupported_version` |
| `corrupt_empty_draft.pack` | 单稿 0 笔 | `pack_empty_draft` |
| `corrupt_nonfinite.pack` | 坐标位模式为 NaN | `pack_non_finite_coordinate` |
| `corrupt_duplicate_id.pack` | 两个 sheet 同为 `DUP` 但笔序不同 | `pack_duplicate_artwork_conflict` |
| `bloat_expansion.pack` | 1200 笔底版 + 600 个 ref 引用稿，文件约 51 KiB，展开 721 200 笔超过 50 万展开限 | `pack_expansion_limit` |

## 二进制格式速览（PLT-PACK/1，小端）

```
文件 = Header(24B) || SheetRecords(body) || CRC32(4B, LE)
Header struct <8sBBHIII>:
  magic="PLT-PACK"  version=1  flags=0
  sheet_count u16   body_len u32   expanded_strokes u32(声明)   reserved u32=0
SheetRecord = u32 rec_len || content[rec_len]
content = flags u8(bit0=有 ref) || coord_mode u8(0=f64,1=i32)
        || id_len u16 || id utf-8
        || name_len u16 || name utf-8
        || role u8(0 普通 / 1 底版 / 2 子稿)
        [|| ref_index u16 || dx f64 || dy f64]      # 仅 flags bit0
        || stroke_count u32
        || 每笔 4 个坐标：f64 模式 32B/笔；i32 模式 16B/笔
CRC32 覆盖 Header+Body，末尾 4 字节小端存储
```

语义规则：

* 平移子稿展开顺序 = 被引用底版按原笔序 `(x+dx, y+dy)` 平移后的全部笔画，
  其后拼接本稿自带附笔（裁切线，坐标已是子稿落纸坐标）；
* 坐标对任意 IEEE double 逐位往返；整数且在 int32 范围内的稿自动用 i32 压缩；
* 限制：≤1024 稿、单稿显式 ≤20 万笔、包内显式 ≤100 万笔、**展开 ≤50 万笔**；
* 同一 `artwork_id` 可重复出现，但展开笔序坐标必须逐位一致（同号同笔复用），
  否则整包拒绝。

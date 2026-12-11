"""联版二进制包（PLT-PACK/1）与导入/导出的单元测试。

运行：``python3 -m unittest discover -s tests -v``
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import Engine  # noqa: E402
from app.packfmt import (  # noqa: E402
    MAX_EXPANDED_STROKES,
    PackError,
    PackDocument,
    PackSheet,
    PackStroke,
    ROLE_VARIANT,
    build_package,
    parse_package,
    spec_to_document,
)
from scripts.pack_fixtures import big_spec, small_spec  # noqa: E402

SAMPLES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "samples")


def wait_until(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class PackFormatTests(unittest.TestCase):
    def test_f64_coordinates_round_trip_bit_exact(self):
        coords = (0.1, -0.2, 3.141592653589793, 2.718281828459045)
        doc = PackDocument(sheets=[PackSheet("f", strokes=[PackStroke(*coords)])])
        blob = build_package(doc)
        sheet = parse_package(blob).sheets[0]
        self.assertEqual(sheet.coord_mode, 0)  # 非整数 -> f64
        self.assertEqual(sheet.strokes[0].coords(), coords)

    def test_integer_coordinates_use_i32_mode_and_round_trip(self):
        doc = PackDocument(sheets=[PackSheet("i", strokes=[PackStroke(0, 0, 100, 60)])])
        blob = build_package(doc)
        sheet = parse_package(blob).sheets[0]
        self.assertEqual(sheet.coord_mode, 1)
        self.assertEqual(sheet.strokes[0].coords(), (0.0, 0.0, 100.0, 60.0))

    def test_shift_reference_expansion_order_and_coordinates(self):
        spec = {
            "base": {"artwork_id": "B", "strokes": [[0, 0, 10, 0], [10, 0, 10, 10]]},
            "variants": [
                {"artwork_id": "V1", "dx": 100, "dy": 200,
                 "strokes": [[5, 5, 6, 5]]},
            ],
        }
        doc = spec_to_document(spec)
        blob = build_package(doc)
        expanded = parse_package(blob).expanded_submissions()
        v1 = expanded[1]["strokes"]
        # 先平移复制底版全部笔序，再追加附笔（附笔坐标即最终坐标）
        self.assertEqual(v1[0], {"x1": 100.0, "y1": 200.0, "x2": 110.0, "y2": 200.0})
        self.assertEqual(v1[1], {"x1": 110.0, "y1": 200.0, "x2": 110.0, "y2": 210.0})
        self.assertEqual(v1[2], {"x1": 5.0, "y1": 5.0, "x2": 6.0, "y2": 5.0})

    def test_direct_variant_is_full_inline_draft(self):
        spec = {"base": {"artwork_id": "B", "strokes": [[0, 0, 1, 1]]},
                "variants": [{"artwork_id": "D", "direct": True,
                              "strokes": [[7, 7, 8, 8]]}]}
        doc = spec_to_document(spec)
        self.assertIsNone(doc.sheets[1].ref_index)
        blob = build_package(doc)
        expanded = parse_package(blob).expanded_submissions()
        self.assertEqual(expanded[1]["strokes"],
                         [{"x1": 7.0, "y1": 7.0, "x2": 8.0, "y2": 8.0}])

    def test_big_imposition_package_within_192kib(self):
        blob = build_package(spec_to_document(big_spec()))
        self.assertLessEqual(len(blob), 192 * 1024)
        doc = parse_package(blob)
        self.assertEqual(len(doc.sheets), 51)
        counts = doc.expanded_counts()
        self.assertEqual(counts[0], 5000)
        self.assertEqual(counts[1], 5005)  # 5000 平移 + 5 附笔
        self.assertEqual(sum(counts), 255250)

    def test_all_corruption_classes_raise_stable_codes(self):
        good = build_package(spec_to_document(small_spec()))

        def code(blob):
            with self.assertRaises(PackError) as ctx:
                parse_package(blob)
            return ctx.exception.code

        self.assertEqual(code(b"NOPE" + good[4:]), "pack_bad_magic")
        self.assertEqual(code(good[:-16]), "pack_truncated")
        bad = bytearray(good)
        bad[40] ^= 0xFF
        self.assertEqual(code(bytes(bad)), "pack_checksum_mismatch")
        self.assertEqual(code(good + b"\x00"), "pack_trailing_bytes")
        self.assertEqual(code(b"\x00" * 3), "pack_truncated")

        with self.assertRaises(PackError) as c:
            build_package(PackDocument(sheets=[
                PackSheet("nan", strokes=[PackStroke(0, 0, float("inf"), 1)])]))
        self.assertEqual(c.exception.code, "pack_non_finite_coordinate")

        with self.assertRaises(PackError) as c:
            build_package(PackDocument(sheets=[PackSheet("empty")]))
        self.assertEqual(c.exception.code, "pack_empty_draft")

        with self.assertRaises(PackError) as c:
            build_package(PackDocument(sheets=[
                PackSheet("A", strokes=[PackStroke(0, 0, 1, 1)]),
                PackSheet("A", strokes=[PackStroke(9, 9, 8, 8)])]))
        self.assertEqual(c.exception.code, "pack_duplicate_artwork_conflict")

        bomb = PackDocument(sheets=[
            PackSheet("base", strokes=[PackStroke(i, i, i + 1, i + 1)
                                        for i in range(1200)])] + [
            PackSheet(f"v{i}", role=ROLE_VARIANT, ref_index=0)
            for i in range(600)])
        with self.assertRaises(PackError) as c:
            build_package(bomb)
        self.assertEqual(c.exception.code, "pack_expansion_limit")
        self.assertGreater(1200 + 600 * 1200, MAX_EXPANDED_STROKES)

    def test_shipped_sample_files_match_expected_rejections(self):
        if not os.path.isdir(SAMPLES_DIR):
            self.skipTest("samples/ 未生成；先运行 python3 scripts/make_samples.py")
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
        for fname, expected in expectations.items():
            path = os.path.join(SAMPLES_DIR, fname)
            self.assertTrue(os.path.exists(path), f"缺少样包 {fname}")
            with open(path, "rb") as fh:
                with self.assertRaises(PackError) as ctx:
                    parse_package(fh.read())
            self.assertEqual(ctx.exception.code, expected, fname)
        # 合法样包
        with open(os.path.join(SAMPLES_DIR, "lianban.pack"), "rb") as fh:
            self.assertEqual(len(parse_package(fh.read()).sheets), 5)
        big_path = os.path.join(SAMPLES_DIR, "lianban_big_5000x50.pack")
        self.assertLessEqual(os.path.getsize(big_path), 192 * 1024)


class EngineImportExportTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(stroke_delay=0.0)

    def tearDown(self):
        self.engine.stop()

    def _import_small(self, queue="jia", pause_after=None):
        doc = spec_to_document(small_spec())
        return self.engine.import_package(doc, queue, pause_after=pause_after)

    def test_import_enqueues_in_order_and_round_trip_coordinates(self):
        result = self._import_small()
        self.assertEqual(result["sheet_count"], 5)
        job_ids = [j["job_id"] for j in result["imported"]]
        self.assertEqual(len(set(job_ids)), 5)
        # 顺序与包内 sheet 顺序一致（job 序号递增）
        seq_nums = [int(jid.split("-")[1]) for jid in job_ids]
        self.assertEqual(seq_nums, sorted(seq_nums))

        # 等全部作业画完（修复隔离模式外的默认 original：同机共享纸会串稿，
        # 但坐标台账仍逐笔保留；这里只校验每作业自身笔画）
        for jid in job_ids:
            self.assertTrue(wait_until(
                lambda jid=jid: self.engine.get_job(jid)["state"] == "done"),
                f"job {jid} 未完成")

        doc = spec_to_document(small_spec())
        expected = doc.expanded_submissions()
        for imp, exp in zip(result["imported"], expected):
            detail = self.engine.get_job(imp["job_id"])
            got = [{"x1": s["x1"], "y1": s["y1"], "x2": s["x2"], "y2": s["y2"]}
                   for s in detail["strokes"]]
            self.assertEqual(got, exp["strokes"], imp["artwork_id"])
            records = self.engine.list_records(job_id=imp["job_id"])
            self.assertEqual([r["stroke_index"] for r in records],
                             list(range(len(exp["strokes"]))))

    def test_import_pause_after_pauses_each_job_after_first_stroke(self):
        result = self._import_small(pause_after=0)
        first_id = result["imported"][0]["job_id"]
        self.assertTrue(wait_until(
            lambda: self.engine.get_job(first_id)["state"] == "paused"))
        detail = self.engine.get_job(first_id)
        self.assertEqual(detail["drawn_count"], 1)
        self.assertEqual(detail["next_stroke_index"], 1)
        # 其余作业同样在首笔后暂停（统一 pause_after 语义）
        for imp in result["imported"][1:]:
            self.assertTrue(wait_until(
                lambda jid=imp["job_id"]:
                self.engine.get_job(jid)["state"] == "paused", timeout=3.0),
                imp["job_id"])

    def test_bad_package_is_atomic_zero_enqueue(self):
        before_jobs = len(self.engine.jobs)
        before_records = len(self.engine.records)

        # 所有损坏/膨胀样包：parse 阶段即拒，或 parse 成功但 import 预检拒绝，
        # 无论哪条路径都不得创建作业或落笔。
        for fname in ("corrupt_bad_magic.pack", "corrupt_truncated.pack",
                      "corrupt_checksum.pack", "corrupt_out_of_bounds.pack",
                      "corrupt_version.pack", "corrupt_empty_draft.pack",
                      "corrupt_nonfinite.pack", "corrupt_duplicate_id.pack",
                      "bloat_expansion.pack"):
            path = os.path.join(SAMPLES_DIR, fname)
            if not os.path.exists(path):
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            try:
                parsed = parse_package(raw)
            except PackError:
                continue  # 解析期拒绝：天然零入队
            with self.assertRaises(PackError, msg=fname):
                self.engine.import_package(parsed, "jia")

        self.assertEqual(len(self.engine.jobs), before_jobs)
        self.assertEqual(len(self.engine.records), before_records)

        # 队列不存在 -> KeyError（API 404），同样零入队
        good = spec_to_document(small_spec())
        with self.assertRaises(KeyError):
            self.engine.import_package(good, "no-such-queue")
        self.assertEqual(len(self.engine.jobs), before_jobs)

    def test_conflict_with_existing_artwork_rejects_whole_pack(self):
        job = self.engine.submit("jia", {
            "artwork_id": "EXIST", "strokes": [[0, 0, 1, 1]]})
        self.assertTrue(wait_until(
            lambda: self.engine.get_job(job.id)["state"] == "done"))
        # 同号异笔包
        doc = PackDocument(sheets=[PackSheet("EXIST", strokes=[
            PackStroke(9, 9, 8, 8)])])
        with self.assertRaises(PackError) as ctx:
            self.engine.import_package(doc, "jia")
        self.assertEqual(ctx.exception.code,
                         "pack_duplicate_artwork_conflict")
        # 原作业/图稿笔序未变
        art = self.engine.artworks["EXIST"]
        self.assertEqual([(s.x1, s.y1, s.x2, s.y2) for s in art.strokes],
                         [(0.0, 0.0, 1.0, 1.0)])
        self.assertEqual(len(self.engine.jobs), 1)

        # 同号同笔 -> 复用图稿，正常入队新作业
        doc2 = PackDocument(sheets=[PackSheet("EXIST", strokes=[
            PackStroke(0, 0, 1, 1)])])
        result = self.engine.import_package(doc2, "jia")
        self.assertEqual(result["reused_artwork_ids"], ["EXIST"])
        self.assertEqual(len(self.engine.jobs), 2)

    def test_paper_pack_export_eligibility_and_round_trip(self):
        self.engine.set_mode("repaired")
        result = self._import_small(queue="jia")
        for j in result["imported"]:
            self.assertTrue(wait_until(
                lambda jid=j["job_id"]:
                self.engine.get_job(jid)["state"] == "done"))
        # 每张作业纸都干净、完结、非空 -> 可导出，且导包只含该稿落笔
        for j in result["imported"]:
            doc, meta = self.engine.paper_pack_document(j["paper_id"])
            self.assertEqual(doc.sheets[0].artwork_id, j["artwork_id"])
            self.assertEqual(meta["record_count"], j["total_strokes"])
            blob = build_package(doc)
            reparsed = parse_package(blob)
            got = reparsed.expanded_submissions()[0]["strokes"]
            detail = self.engine.get_job(j["job_id"])
            want = [{"x1": s["x1"], "y1": s["y1"], "x2": s["x2"], "y2": s["y2"]}
                    for s in detail["strokes"]]
            self.assertEqual(got, want)

        # 不存在的纸 -> KeyError（API 映射 404）
        with self.assertRaises(KeyError):
            self.engine.paper_pack_document("P-M1-9999")

        # 初始空共享纸 -> paper_empty (409)
        self.engine.reset()
        empty_paper = self.engine.machines["M1"].shared_paper_id
        with self.assertRaises(PackError) as ctx:
            self.engine.paper_pack_document(empty_paper)
        self.assertEqual(ctx.exception.code, "paper_empty")
        self.assertEqual(ctx.exception.status, 409)

    def test_cross_and_scrapped_and_unfinished_paper_not_exportable(self):
        e = self.engine
        # 原模式制造串稿纸
        a = e.submit("jia", {"artwork_id": "PA", "pause_after": 0,
                             "strokes": [[0, 0, 10, 0], [10, 0, 10, 10]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(a.id)["state"] == "paused"))
        b = e.submit("yi", {"artwork_id": "PB", "pause_after": 0,
                            "strokes": [[1, 1, 2, 2]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(b.id)["state"] == "paused"))
        pid = a.paper_id
        with self.assertRaises(PackError) as ctx:
            e.paper_pack_document(pid)
        self.assertEqual(ctx.exception.code, "paper_cross_draft")

        # 修复 -> 串稿纸标废
        e.enable_repair(wait_timeout=5)
        with self.assertRaises(PackError) as ctx:
            e.paper_pack_document(pid)
        self.assertEqual(ctx.exception.code, "paper_scrapped")

        # 修复模式下新稿暂停在途 -> 作业未完结
        j = e.submit("jia", {"artwork_id": "PC", "pause_after": 0,
                             "strokes": [[0, 0, 1, 0], [1, 0, 1, 1]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(j.id)["state"] == "paused"))
        with self.assertRaises(PackError) as ctx:
            e.paper_pack_document(j.paper_id)
        self.assertEqual(ctx.exception.code, "paper_jobs_not_finished")


if __name__ == "__main__":
    unittest.main(verbosity=2)

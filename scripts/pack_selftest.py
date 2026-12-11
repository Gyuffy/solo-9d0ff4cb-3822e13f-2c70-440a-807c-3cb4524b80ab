#!/usr/bin/env python3
"""联版二进制包 HTTP 端到端自检（仅标准库）。

对运行中的绘图服务验证任务书的包条款：

  1. POST /api/pack 把 JSON 联版规格编成 PLT-PACK/1 二进制（与 samples 样包逐字节一致；
     ?encoding=base64 通道；5000x50 大规格响应 ≤ 192 KiB）
  2. POST /api/queues/{name}/import 解包按序入队；轮询完成后逐笔比对笔序坐标
  3. GET /api/papers/{id}/pack 把干净完结非空纸导成同格式包，并再导入往返
  4. 不符纸张（空/串稿/标废/作业未完结/不存在）全部 4xx 且错误码稳定
  5. 9 个损坏/膨胀样包 + 随机变异字节全部 4xx，作业/落笔计数零增长（原子）
  6. 同 artwork_id 异笔与服务现态冲突 -> 整包 4xx 零入队；同号同笔 -> 复用
  7. 导入的联版包可被 /api/diagnosis 诊断、/api/repair/enable 修复、/api/reset 重置

用法：
    python3 scripts/pack_selftest.py --base-url http://127.0.0.1:8080
退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import argparse
import base64 as b64mod
import json
import os
import random
import sys
import time
import http.client
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, HERE)

from app.packfmt import PackError, parse_package  # noqa: E402
from pack_fixtures import (  # noqa: E402
    SAMPLES_DIR,
    big_spec,
    small_spec,
)


class Client:
    def __init__(self, base_url: str, timeout: float = 30.0):
        u = urlsplit(base_url.rstrip("/"))
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.timeout = timeout

    def request(self, method: str, path: str,
                body: Any = None,
                headers: Optional[Dict[str, str]] = None,
                timeout: Optional[float] = None
                ) -> Tuple[int, Dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port,
                                          timeout=timeout or self.timeout)
        hdrs = {"Accept": "application/json"}
        data: Optional[bytes] = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                data = bytes(body)
                hdrs["Content-Type"] = "application/octet-stream"
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            hdrs.update(headers)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            out_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, out_headers, raw
        finally:
            conn.close()

    def json_call(self, method: str, path: str, body: Any = None,
                  timeout: Optional[float] = None) -> Tuple[int, Dict[str, Any]]:
        status, _h, raw = self.request(method, path, body, timeout=timeout)
        try:
            return status, json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            return status, {"_raw": raw.decode("utf-8", "replace")}

    def raw_call(self, method: str, path: str, body: bytes,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: Optional[float] = None
                 ) -> Tuple[int, Dict[str, str], bytes]:
        return self.request(method, path, body=body, headers=headers,
                            timeout=timeout)

    def wait_health(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                st, data = self.json_call("GET", "/health", timeout=3)
                if st == 200 and data.get("status") == "healthy":
                    return
                last = data
            except OSError as exc:
                last = str(exc)
            time.sleep(0.25)
        raise RuntimeError(f"服务健康检查失败：{last}")

    def wait_job(self, job_id: str, states: Tuple[str, ...],
                 timeout: float = 25.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            st, data = self.json_call("GET", f"/api/jobs/{job_id}")
            if st == 200:
                last = data["job"]
                if last.get("state") in states:
                    return last
            time.sleep(0.03)
        raise AssertionError(f"作业 {job_id} 未进入 {states}，最后 {last}")


class Report:
    def __init__(self) -> None:
        self.failures: List[str] = []
        self.checks = 0

    def check(self, ok: bool, label: str, detail: Any = None) -> None:
        self.checks += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
              + ("" if ok else f" -- {detail!r}"))
        if not ok:
            self.failures.append(label)

    def eq(self, actual: Any, expected: Any, label: str,
           detail: Any = None) -> None:
        ok = actual == expected
        self.check(ok, f"{label} (期望 {expected!r}，实际 {actual!r})",
                   None if ok else (detail if detail is not None else
                                    {"expected": expected, "actual": actual}))


def load_sample(name: str) -> bytes:
    with open(os.path.join(SAMPLES_DIR, name), "rb") as fh:
        return fh.read()


def coords_of(job_detail: Dict[str, Any]) -> List[Dict[str, float]]:
    return [{"x1": s["x1"], "y1": s["y1"], "x2": s["x2"], "y2": s["y2"]}
            for s in job_detail["strokes"]]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url",
                        default=os.environ.get("BASE_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--random-mutations", type=int, default=24)
    args = parser.parse_args()

    c = Client(args.base_url)
    rpt = Report()
    print(f"== 联版包 HTTP 自检，目标 {args.base_url} ==")
    c.wait_health()
    st, health = c.json_call("GET", "/health")
    rpt.eq(st, 200, "GET /health 200")
    rpt.check("rss_kb" in health and "rss_hwm_kb" in health,
              f"/health 携带 RSS 指标（rss_kb={health.get('rss_kb')}）")

    st, _ = c.json_call("POST", "/api/reset", {})
    rpt.eq(st, 200, "POST /api/reset 重置初始拓扑")

    # ------------------------------------------------------------------ #
    # 1. GET 空种子纸导出 -> paper_empty
    # ------------------------------------------------------------------ #
    print("[1] 纸张导出资格：空纸 / 不存在")
    st, data = c.json_call("GET", "/api/papers/P-M1-0001/pack")
    rpt.eq(st, 409, "初始空共享纸导出返回 409")
    rpt.eq(data.get("error", {}).get("code"), "paper_empty", "错误码 paper_empty")
    st, data = c.json_call("GET", "/api/papers/P-M1-9999/pack")
    rpt.eq(st, 404, "不存在的纸导出返回 404")

    # ------------------------------------------------------------------ #
    # 2. POST /api/pack 二进制编码（与样包逐字节一致）
    # ------------------------------------------------------------------ #
    print("[2] POST /api/pack 编码二进制包")
    spec = small_spec()
    st, hdrs, raw = c.request("POST", "/api/pack", body=spec)
    rpt.eq(st, 200, "POST /api/pack 返回 200")
    rpt.check("octet-stream" in hdrs.get("content-type", ""),
              f"Content-Type 为二进制：{hdrs.get('content-type')}")
    rpt.check(raw[:8] == b"PLT-PACK", "响应体魔数 PLT-PACK")
    sample_small = load_sample("lianban.pack")
    rpt.check(raw == sample_small,
              "HTTP 编码结果与 samples/lianban.pack 逐字节一致",
              {"http": len(raw), "sample": len(sample_small)})
    info = parse_package(raw)
    rpt.eq(len(info.sheets), 5, "小联版包含 5 份稿（底版+3 平移+1 直传）")

    st, data = c.json_call("POST", "/api/pack?encoding=base64", body=spec)
    rpt.eq(st, 200, "base64 通道 200")
    rpt.check(b64mod.b64decode(data.get("package_b64", "")) == sample_small,
              "?encoding=base64 解码后与二进制通道一致")

    big = big_spec()
    st, _h, big_raw = c.request("POST", "/api/pack", body=big)
    rpt.eq(st, 200, "5000x50 大规格 POST /api/pack 200")
    rpt.check(len(big_raw) <= 192 * 1024,
              f"大规格包 {len(big_raw)} B ≤ 192 KiB ({len(big_raw)/1024:.1f} KiB)")
    sample_big = load_sample("lianban_big_5000x50.pack")
    rpt.check(big_raw == sample_big,
              "HTTP 大规格包与 samples/lianban_big_5000x50.pack 逐字节一致")
    big_doc = parse_package(big_raw)
    rpt.eq(sum(big_doc.expanded_counts()), 255250,
           "大包包展开总笔画 255250（5000 + 50×5005）")

    # ------------------------------------------------------------------ #
    # 3. 修复模式下导入合法联版包，按序入队、笔序坐标一致
    # ------------------------------------------------------------------ #
    print("[3] 导入合法联版包并逐笔比对往返坐标")
    st, data = c.json_call("POST", "/api/mode", {"mode": "repaired"})
    rpt.eq(st, 200, "切换修复模式")
    st, data = c.json_call("POST", "/api/queues",
                           {"name": "lianban", "machine_id": "M1",
                            "label": "联版包导入队列"})
    rpt.check(st in (201, 400), "创建队列 lianban（201 或已存在 400）", (st, data))

    st, _h, imp_raw = c.raw_call(
        "POST", "/api/queues/lianban/import", sample_small,
        headers={"Content-Type": "application/x-plotter-pack"})
    rpt.eq(st, 201, "POST /api/queues/lianban/import 返回 201", imp_raw[:200])
    imp_json = json.loads(imp_raw.decode("utf-8")) if st == 201 else {}
    imported = imp_json.get("import", {}).get("imported", [])
    rpt.eq(len(imported), 5, "按序入队 5 个作业")
    job_ids = [j["job_id"] for j in imported]
    rpt.check(job_ids == sorted(job_ids, key=lambda x: int(x.split("-")[1])),
              "作业号按包内 sheet 顺序递增")

    expected_subs = parse_package(sample_small).expanded_submissions()
    for imp, exp in zip(imported, expected_subs):
        job = c.wait_job(imp["job_id"], ("done",), timeout=30)
        rpt.eq(job["state"], "done", f"作业 {imp['job_id']}（{imp['artwork_id']}）完成")
        rpt.eq(coords_of(job), exp["strokes"],
               f"往返笔序坐标一致：{exp['artwork_id']}（{len(exp['strokes'])} 笔）")
        recs_st, recs = c.json_call(
            "GET", f"/api/records?job_id={imp['job_id']}&limit=100000")
        idx = [r["stroke_index"] for r in recs.get("records", [])]
        rpt.eq(idx, list(range(len(exp["strokes"]))),
               f"落笔台账 stroke_index 连续有序：{exp['artwork_id']}")

    # ------------------------------------------------------------------ #
    # 4. 纸张导出同格式包，并再导入另一队列完成二次往返
    # ------------------------------------------------------------------ #
    print("[4] GET /api/papers/{id}/pack 导出并二次往返")
    first_export: Optional[bytes] = None
    first_paper = None
    for imp, exp in zip(imported, expected_subs):
        pid = imp["paper_id"]
        st, hdr, pack_bytes = c.request("GET", f"/api/papers/{pid}/pack")
        rpt.eq(st, 200, f"干净完结纸 {pid} 导出包 200")
        rpt.check(pack_bytes[:8] == b"PLT-PACK", f"{pid} 导出包魔数正确")
        doc = parse_package(pack_bytes)
        rpt.eq(len(doc.sheets), 1, f"{pid} 导出包仅含该纸一个图稿")
        rpt.eq(doc.expanded_submissions()[0]["strokes"], exp["strokes"],
               f"{pid} 导出包坐标与落笔台账一致")
        rpt.check(f'filename="{pid}.pack"' in hdr.get("content-disposition", ""),
                  "Content-Disposition 携带纸号文件名", hdr.get("content-disposition"))
        if first_export is None:
            first_export, first_paper = pack_bytes, pid

    st, _d = c.json_call("POST", "/api/queues",
                         {"name": "lianban2", "machine_id": "M2"})
    st, _h, reimp_raw = c.raw_call(
        "POST", "/api/queues/lianban2/import", first_export or b"")
    rpt.eq(st, 201, "把纸导出包再导入 lianban2（M2）返回 201", reimp_raw[:200])
    reimp = json.loads(reimp_raw.decode("utf-8")).get("import", {}).get("imported", [])
    rpt.eq(len(reimp), 1, "二次导入产生 1 个作业")
    job2 = c.wait_job(reimp[0]["job_id"], ("done",), timeout=30)
    src_doc = parse_package(first_export or b"")
    rpt.eq(coords_of(job2), src_doc.expanded_submissions()[0]["strokes"],
           "纸包 -> 导入 -> 落笔 二次往返坐标一致（M2 照常出图）")

    # ------------------------------------------------------------------ #
    # 5. 不符纸张：串稿 / 标废 / 作业未完结
    # ------------------------------------------------------------------ #
    print("[5] 纸张导出资格负面场景")
    st, _ = c.json_call("POST", "/api/mode", {"mode": "original"})
    st, pa = c.json_call("POST", "/api/queues/jia/submit", {
        "artwork_id": "PACK-CROSS-A", "pause_after": 0,
        "strokes": [[0, 0, 10, 0], [10, 0, 10, 10]]})
    rpt.eq(st, 201, "串稿场景 A 提交")
    a_job = pa["job"]["job_id"]
    c.wait_job(a_job, ("paused",))
    st, pb = c.json_call("POST", "/api/queues/yi/submit", {
        "artwork_id": "PACK-CROSS-B", "pause_after": 0,
        "strokes": [[1, 1, 2, 2]]})
    b_job = pb["job"]["job_id"]
    c.wait_job(b_job, ("paused",))
    cross_pid = pa["job"]["paper_id"]
    rpt.eq(pb["job"]["paper_id"], cross_pid, "A/B 共用 M1 共享纸")

    st, data = c.json_call("GET", f"/api/papers/{cross_pid}/pack")
    rpt.eq(st, 409, "串稿纸导出返回 409")
    rpt.eq(data.get("error", {}).get("code"), "paper_cross_draft",
           "错误码 paper_cross_draft")

    st, repair = c.json_call("POST", "/api/repair/enable")
    rpt.eq(st, 200, "在线修复启用（串稿纸标废+重画）")
    rpt.check(any(p["paper_id"] == cross_pid and p["status"] == "scrapped"
                  for p in repair.get("scrapped_papers", [])),
              f"串稿纸 {cross_pid} 已标废")
    st, data = c.json_call("GET", f"/api/papers/{cross_pid}/pack")
    rpt.eq(st, 409, "标废纸导出返回 409")
    rpt.eq(data.get("error", {}).get("code"), "paper_scrapped",
           "错误码 paper_scrapped")

    st, pc = c.json_call("POST", "/api/queues/jia/submit", {
        "artwork_id": "PACK-UNFINISHED", "pause_after": 0,
        "strokes": [[0, 0, 1, 0], [1, 0, 1, 1]]})
    pc_id = pc["job"]["job_id"]
    pc_pid = pc["job"]["paper_id"]
    c.wait_job(pc_id, ("paused",))
    st, data = c.json_call("GET", f"/api/papers/{pc_pid}/pack")
    rpt.eq(st, 409, "作业暂停在途的纸导出返回 409")
    rpt.eq(data.get("error", {}).get("code"), "paper_jobs_not_finished",
           "错误码 paper_jobs_not_finished")
    st, _ = c.json_call("POST", f"/api/jobs/{pc_id}/resume")
    c.wait_job(pc_id, ("done",))

    # ------------------------------------------------------------------ #
    # 6. 坏包风暴：全部 4xx、零入队、现态不变
    # ------------------------------------------------------------------ #
    print("[6] 损坏/膨胀样包 + 随机变异：整包 4xx 零入队")
    st, health0 = c.json_call("GET", "/health")
    st, jobs_before = c.json_call("GET", "/api/jobs")
    job_count_before = len(jobs_before.get("jobs", []))
    records_before = health0.get("records")

    sample_cases = {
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
    for fname, expected_code in sample_cases.items():
        blob = load_sample(fname)
        status, _h, body = c.raw_call(
            "POST", "/api/queues/lianban/import", blob)
        payload = json.loads(body.decode("utf-8")) if body else {}
        code = payload.get("error", {}).get("code")
        rpt.check(400 <= status < 500, f"{fname} -> HTTP {status}（4xx）",
                  body[:160])
        rpt.eq(code, expected_code, f"{fname} 错误码")

    rng = random.Random(20261211)
    valid_blob = sample_small
    for i in range(args.random_mutations):
        kind = i % 4
        if kind == 0:  # 随机翻转 1~3 字节
            buf = bytearray(valid_blob)
            for _ in range(rng.randint(1, 3)):
                off = rng.randrange(len(buf))
                buf[off] ^= rng.randrange(1, 256)
            blob = bytes(buf)
        elif kind == 1:  # 截断
            blob = valid_blob[:rng.randrange(1, len(valid_blob) - 1)]
        elif kind == 2:  # 追加垃圾
            blob = valid_blob + bytes(rng.randrange(256) for _ in range(rng.randint(1, 40)))
        else:  # 纯随机字节
            blob = bytes(rng.randrange(256) for _ in range(rng.randint(0, 400)))
        status, _h, body = c.raw_call(
            "POST", "/api/queues/lianban/import", blob)
        rpt.check(400 <= status < 500, f"随机坏包 #{i} -> HTTP {status}",
                  body[:120])

    # 空体
    status, _h, body = c.raw_call(
        "POST", "/api/queues/lianban/import", b"")
    rpt.check(400 <= status < 500, f"空包体 -> HTTP {status}", body[:120])

    st, health1 = c.json_call("GET", "/health")
    st, jobs_after = c.json_call("GET", "/api/jobs")
    rpt.eq(len(jobs_after.get("jobs", [])), job_count_before,
           "坏包风暴后作业总数不变（零入队）")
    rpt.eq(health1.get("records"), records_before,
           "坏包风暴后落笔记录数不变（在途运笔与现态不变）")
    rpt.eq(health1.get("status"), "healthy", "服务进程存活且健康")

    # ------------------------------------------------------------------ #
    # 7. 同号异笔（与现态冲突）整包拒绝；同号同笔复用
    # ------------------------------------------------------------------ #
    print("[7] 同 artwork_id 异笔拒绝 / 同号同笔复用")
    st, conflict_sub = c.json_call("POST", "/api/queues/jia/submit", {
        "artwork_id": "PK-CONFLICT",
        "strokes": [[0, 0, 1, 1]],
    })
    cf_id = conflict_sub["job"]["job_id"]
    c.wait_job(cf_id, ("done",))
    st, _h, conflict_pack = c.request("POST", "/api/pack", body={
        "sheets": [{"artwork_id": "PK-CONFLICT",
                    "strokes": [[9, 9, 8, 8]]}]})
    rpt.eq(st, 200, "冲突规格仍可编成包（编码是无状态的）")
    st, jobs_before2 = c.json_call("GET", "/api/jobs")
    n_jobs_before_conflict = len(jobs_before2.get("jobs", []))
    status, _h, body = c.raw_call(
        "POST", "/api/queues/lianban/import", conflict_pack)
    payload = json.loads(body.decode("utf-8"))
    rpt.eq(status, 400, "同号异笔导入返回 400")
    rpt.eq(payload.get("error", {}).get("code"),
           "pack_duplicate_artwork_conflict", "冲突错误码")
    st, jobs_after2 = c.json_call("GET", "/api/jobs")
    rpt.eq(len(jobs_after2.get("jobs", [])), n_jobs_before_conflict,
           "冲突包零入队")
    art_st, art_data = c.json_call("GET", "/api/artworks")
    conflict_art = next(a for a in art_data["artworks"]
                        if a["artwork_id"] == "PK-CONFLICT")
    rpt.eq([[s["x1"], s["y1"], s["x2"], s["y2"]] for s in conflict_art["strokes"]],
           [[0.0, 0.0, 1.0, 1.0]], "既有同号图稿笔序未被坏包改动")

    st, _h, same_pack = c.request("POST", "/api/pack", body={
        "sheets": [{"artwork_id": "PK-CONFLICT",
                    "strokes": [[0, 0, 1, 1]]}]})
    status, _h, body = c.raw_call(
        "POST", "/api/queues/lianban/import", same_pack)
    payload = json.loads(body.decode("utf-8"))
    rpt.eq(status, 201, "同号同笔包导入 201（复用图稿）", body[:200])
    rpt.check("PK-CONFLICT" in payload.get("import", {}).get("reused_artwork_ids", []),
              "reused_artwork_ids 含 PK-CONFLICT（同号同笔复用）")
    reuse_job = payload["import"]["imported"][0]["job_id"]
    c.wait_job(reuse_job, ("done",))
    rpt.eq(coords_of(c.json_call("GET", f"/api/jobs/{reuse_job}")[1]["job"]),
           [{"x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0}],
           "复用作业坐标正确")

    # ------------------------------------------------------------------ #
    # 8. 导入的联版包 -> 诊断 -> 修复 -> 重置 全互通
    # ------------------------------------------------------------------ #
    print("[8] 联版包与诊断/修复/重置互通")
    c.json_call("POST", "/api/reset", {})
    c.json_call("POST", "/api/mode", {"mode": "original"})
    # 把 5 份联版稿全部导入绑定 M1 的 lianban 队列（原模式 -> 共用 M1 共享纸）
    status, _h, body = c.raw_call(
        "POST", "/api/queues/lianban/import", sample_small)
    # reset 后 lianban 队列不存在了（重置回种子拓扑）-> 先建队列
    if status == 404:
        c.json_call("POST", "/api/queues",
                    {"name": "lianban", "machine_id": "M1"})
        status, _h, body = c.raw_call(
            "POST", "/api/queues/lianban/import", sample_small)
    rpt.eq(status, 201, "重置后重建队列并导入联版包 201", body[:200])
    imp8 = json.loads(body)["import"]["imported"]
    for j in imp8:
        c.wait_job(j["job_id"], ("done",), timeout=40)

    st, diag = c.json_call("GET", "/api/diagnosis")
    rpt.eq(st, 200, "诊断接口 200")
    involved = set(diag.get("latest", {}).get("involved_artwork_ids", []))
    rpt.check({"lianban-base", "lianban-v01", "lianban-v02",
               "lianban-v03", "lianban-v04-direct"} <= involved,
              f"诊断识别出导入联版包的全部 5 个图稿共用串稿纸：{sorted(involved)}")

    st, repaired = c.json_call("POST", "/api/repair/enable")
    rpt.eq(st, 200, "对联版串稿执行在线修复 200")
    redraw = repaired.get("redraw_jobs", [])
    rpt.eq(len(redraw), 5, "5 个联版图稿各生成新纸完整重画")
    rpt.check(all(j["state"] == "done" and j["drawn_count"] == j["total_strokes"]
                  for j in redraw), "5 个重画作业全部 done 且笔数完整")

    st, reset_data = c.json_call("POST", "/api/reset", {})
    rpt.eq(st, 200, "POST /api/reset 200")
    st, health_end = c.json_call("GET", "/health")
    rpt.eq(health_end.get("records"), 0, "重置后落笔台账清空")
    rpt.eq(health_end.get("mode"), "original", "重置后回到 original 模式")
    st, queues = c.json_call("GET", "/api/queues")
    rpt.eq(set(q["queue_name"] for q in queues.get("queues", [])),
           {"jia", "yi", "bing"}, "重置后恢复种子三队列")

    # ------------------------------------------------------------------ #
    print("=" * 72)
    if rpt.failures:
        print(f"PACK SELFTEST FAILED：{rpt.checks - len(rpt.failures)}/{rpt.checks} 通过，"
              f"{len(rpt.failures)} 项失败：")
        for f in rpt.failures:
            print(f"  - {f}")
        return 1
    print(f"PACK SELFTEST PASSED：联版打包/导出/导入往返、九类坏包零入队、"
          f"同号同笔复用、诊断/修复/重置互通，共 {rpt.checks} 项断言全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

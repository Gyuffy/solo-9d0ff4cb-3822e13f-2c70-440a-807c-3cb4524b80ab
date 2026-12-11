#!/usr/bin/env python3
"""联版包坏包风暴的 RSS 压力验证（仅标准库）。

复现任务书的压力条款：

  * 服务先进入修复模式；
  * 导入本地联版小包并带 ``pause_after=0`` —— 每个作业画完首笔即暂停，
    形成"在途运笔 + 现态"锚点；
  * 随后用多线程**连续狂传**损坏/膨胀/随机变异包（九类样包 + 随机字节），
    所有坏包必须整包 4xx、零入队；
  * 采样服务进程 VmRSS / VmHWM，断言峰值 RSS 相对空闲基线最多增长 32 MiB；
  * 风暴后锚点作业仍停在首笔暂停、落笔数不变，且一次合法导入仍可正常完成。

默认自己拉起一个干净服务（端口自动选择、运笔延时 0）；也可用
``--base-url http://...`` 挂载到已运行的服务（注意会调用 /api/reset）。

用法：
    python3 scripts/pack_rss_stress.py [--rounds 300] [--workers 6]
退出码 0 = RSS 与正确性全部达标。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, HERE)

from pack_selftest import Client, Report  # noqa: E402
from pack_fixtures import SAMPLES_DIR  # noqa: E402

RSS_LIMIT_KB = 32 * 1024  # 32 MiB


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def read_sample(name: str) -> bytes:
    with open(os.path.join(SAMPLES_DIR, name), "rb") as fh:
        return fh.read()


class RssSampler(threading.Thread):
    def __init__(self, client: Client, interval: float = 0.02):
        super().__init__(daemon=True)
        self.client = client
        self.interval = interval
        self._stop_event = threading.Event()
        self.samples: List[Tuple[float, int, Optional[int]]] = []

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                st, data = self.client.json_call("GET", "/health", timeout=3)
                if st == 200:
                    self.samples.append((time.monotonic(),
                                         data.get("rss_kb") or 0,
                                         data.get("rss_hwm_kb")))
            except OSError:
                pass
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=3)

    def peak_rss(self) -> int:
        return max((s[1] for s in self.samples), default=0)

    def latest_hwm(self) -> Optional[int]:
        for _t, _rss, hwm in reversed(self.samples):
            if hwm:
                return hwm
        return None


def spawn_server(port: int) -> Tuple[subprocess.Popen, str]:
    log_path = os.path.join("/tmp", f"pack-rss-server-{port}.log")
    log_fh = open(log_path, "wb")  # noqa: SIM115 - 进程生命周期内保持
    env = dict(os.environ)
    env.update({
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PLOTTER_STROKE_DELAY_MS": "0",
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": REPO_ROOT + os.pathsep + env.get("PYTHONPATH", ""),
    })
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "app.server"],
        cwd=REPO_ROOT, env=env, stdout=log_fh, stderr=subprocess.STDOUT,
        start_new_session=True)
    return proc, log_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None,
                        help="挂载已运行服务；缺省则自起干净服务")
    parser.add_argument("--rounds", type=int, default=300,
                        help="坏包请求总数（默认 300）")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    report = Report()
    proc: Optional[subprocess.Popen] = None
    log_path: Optional[str] = None
    base_url = args.base_url

    if base_url is None:
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        proc, log_path = spawn_server(port)
        print(f"[rss-stress] 自起服务 {base_url}（日志 {log_path}，pid={proc.pid}）")

    c = Client(base_url, timeout=15)
    try:
        c.wait_health(timeout=30)
        time.sleep(0.8)  # 等调度线程/初始化稳定

        st, idle_health = c.json_call("GET", "/health")
        idle_rss = idle_health.get("rss_kb") or 0
        idle_hwm = idle_health.get("rss_hwm_kb") or 0
        print(f"[rss-stress] 空闲基线 RSS={idle_rss} KiB HWM={idle_hwm} KiB")

        # ---- 修复模式 + 队列 + 首笔暂停的联版小包（在途锚点） --------------
        c.json_call("POST", "/api/reset", {})
        st, data = c.json_call("POST", "/api/mode", {"mode": "repaired"})
        report.eq(st, 200, "进入修复模式")
        st, data = c.json_call("POST", "/api/queues",
                               {"name": "rssq", "machine_id": "M1"})
        report.check(st in (201, 400), "创建 rssq 队列", (st, data))

        small = read_sample("lianban.pack")
        st, _h, body = c.raw_call(
            "POST", "/api/queues/rssq/import?pause_after=0", small,
            headers={"Content-Type": "application/x-plotter-pack"})
        report.eq(st, 201, "首笔暂停联版包导入 201", body[:160])
        imp = json.loads(body)["import"]["imported"]
        anchor_id = imp[0]["job_id"]
        anchor = c.wait_job(anchor_id, ("paused",), timeout=15)
        report.eq(anchor["drawn_count"], 1, f"锚点作业 {anchor_id} 画完首笔即暂停")
        st, h_after_pause = c.json_call("GET", "/health")
        records_anchor = h_after_pause.get("records")
        print(f"[rss-stress] 锚点 {anchor_id} paused drawn=1；"
              f"当前累计落笔 {records_anchor}；"
              f"暂停导入后 RSS={h_after_pause.get('rss_kb')} KiB")

        # ---- 构造坏包载荷池 -------------------------------------------------
        corrupt_names = [
            "corrupt_bad_magic.pack", "corrupt_truncated.pack",
            "corrupt_checksum.pack", "corrupt_out_of_bounds.pack",
            "corrupt_version.pack", "corrupt_empty_draft.pack",
            "corrupt_nonfinite.pack", "corrupt_duplicate_id.pack",
            "bloat_expansion.pack",
        ]
        pool: List[bytes] = [read_sample(n) for n in corrupt_names]
        rng = random.Random(99)
        for _ in range(40):
            kind = rng.randrange(4)
            if kind == 0:
                buf = bytearray(small)
                for _ in range(rng.randint(1, 3)):
                    off = rng.randrange(len(buf))
                    buf[off] ^= rng.randrange(1, 256)
                pool.append(bytes(buf))
            elif kind == 1:
                pool.append(small[:rng.randrange(1, len(small) - 1)])
            elif kind == 2:
                pool.append(small + bytes(rng.randrange(256)
                                          for _ in range(rng.randint(1, 48))))
            else:
                pool.append(bytes(rng.randrange(256) for _
                                  in range(rng.randint(0, 500))))

        # ---- 采样 + 多线程连传坏包 ------------------------------------------
        sampler = RssSampler(c, interval=0.02)
        sampler.start()
        stats = {"ok4xx": 0, "bad_status": 0, "server_error": 0}
        stats_lock = threading.Lock()

        def one_request(i: int) -> None:
            blob = pool[i % len(pool)]
            try:
                status, _h, _body = c.raw_call(
                    "POST", "/api/queues/rssq/import", blob, timeout=20)
            except OSError as exc:
                with stats_lock:
                    stats["bad_status"] += 1
                print(f"[rss-stress] 请求 #{i} 连接异常：{exc!r}", flush=True)
                return
            with stats_lock:
                if 400 <= status < 500:
                    stats["ok4xx"] += 1
                elif status >= 500:
                    stats["server_error"] += 1
                    print(f"[rss-stress] 请求 #{i} 触发 {status} 5xx", flush=True)
                else:
                    stats["bad_status"] += 1
                    print(f"[rss-stress] 请求 #{i} 意外状态 {status}", flush=True)

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            list(ex.map(one_request, range(args.rounds)))
        elapsed = time.monotonic() - t0
        sampler.stop()

        peak_rss = sampler.peak_rss()
        final_hwm = sampler.latest_hwm() or 0
        st, health_end = c.json_call("GET", "/health")
        final_rss = health_end.get("rss_kb") or 0
        final_hwm_now = health_end.get("rss_hwm_kb") or final_hwm
        print(f"[rss-stress] {args.rounds} 个坏包 / {args.workers} 线程 "
              f"用时 {elapsed:.1f}s；4xx={stats['ok4xx']} "
              f"异常状态={stats['bad_status']} 5xx={stats['server_error']}")
        print(f"[rss-stress] RSS 空闲={idle_rss} 采样峰值={peak_rss} "
              f"终态={final_rss}；HWM 空闲={idle_hwm} 终态={final_hwm_now} KiB")
        delta_peak = peak_rss - idle_rss
        delta_hwm = final_hwm_now - idle_hwm
        print(f"[rss-stress] 峰值 RSS 增量={delta_peak} KiB "
              f"({delta_peak/1024:.2f} MiB)；HWM 增量={delta_hwm} KiB "
              f"({delta_hwm/1024:.2f} MiB)；上限 {RSS_LIMIT_KB} KiB (32 MiB)")

        report.eq(st, 200, "风暴后服务健康 200")
        report.eq(stats["server_error"], 0, "坏包风暴无 5xx（解析异常全部受控）")
        report.eq(stats["bad_status"], 0, "所有坏包均返回 4xx（无连接失败/意外状态）")
        report.check(delta_peak <= RSS_LIMIT_KB,
                     f"采样峰值 RSS 增量 {delta_peak/1024:.2f} MiB ≤ 32 MiB")
        report.check(delta_hwm <= RSS_LIMIT_KB,
                     f"VmHWM 增量 {delta_hwm/1024:.2f} MiB ≤ 32 MiB")

        # ---- 在途锚点与现态不变 ---------------------------------------------
        anchor_after = c.wait_job(anchor_id, ("paused", "done", "cancelled",
                                              "superseded"), timeout=3)
        report.eq(anchor_after["state"], "paused",
                  "锚点作业风暴后仍为 paused（在途运笔未被坏包影响）")
        report.eq(anchor_after["drawn_count"], 1,
                  "锚点作业仍只落了首笔（drawn_count=1）")
        st, h_rec = c.json_call("GET", "/health")
        report.eq(h_rec.get("records"), records_anchor,
                  f"风暴前后落笔记录数不变（{records_anchor}）")
        st, jobs = c.json_call("GET", "/api/jobs")
        anchor_jobs = [j for j in jobs.get("jobs", [])
                       if j.get("artwork_id", "").startswith("lianban")]
        report.eq(len(anchor_jobs), 5,
                  "首笔暂停导入的 5 个作业仍在（坏包零入队也零破坏）")

        # ---- 风暴后合法导入仍可完整往返（进程存活、接单正常） --------------
        st, _h, body = c.raw_call(
            "POST", "/api/queues/rssq/import", small,
            headers={"Content-Type": "application/x-plotter-pack"})
        report.eq(st, 201, "风暴后合法包导入仍返回 201", body[:160])
        good_imp = json.loads(body)["import"]["imported"]
        for j in good_imp:
            c.wait_job(j["job_id"], ("done",), timeout=30)
        report.check(all(c.json_call("GET", f"/api/jobs/{j['job_id']}")[1]
                         ["job"]["state"] == "done" for j in good_imp),
                     "风暴后导入的 5 个作业全部画完")

        ok = not report.failures
        print("=" * 72)
        if ok:
            print(f"RSS STRESS PASSED：{report.checks} 项断言通过；"
                  f"坏包风暴下峰值 RSS 增量 {delta_peak/1024:.2f} MiB、"
                  f"HWM 增量 {delta_hwm/1024:.2f} MiB（≤32 MiB），"
                  "锚点在途状态不变，服务持续接单。")
            return 0
        print(f"RSS STRESS FAILED：{len(report.failures)} 项失败：")
        for f in report.failures:
            print(f"  - {f}")
        return 1
    finally:
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), 9)
                except ProcessLookupError:
                    proc.kill()
            if log_path:
                print(f"[rss-stress] 服务日志：{log_path}")


if __name__ == "__main__":
    raise SystemExit(main())

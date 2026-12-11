#!/usr/bin/env bash
# 本地一键验证：生成样包 + 单元测试 + 起服务 + 故事线自检 + 联版包自检 + RSS 坏包风暴。
# 用法：bash scripts/verify.sh [PORT]
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${1:-${PORT:-8080}}"
BASE_URL="http://127.0.0.1:${PORT}"
STRESS_ROUNDS="${PACK_STRESS_ROUNDS:-300}"

echo "== 1/5 生成并自检本地联版 / 损坏 / 膨胀样包 =="
python3 scripts/make_samples.py --check

echo "== 2/5 全部单元测试（引擎 6 项 + 联版包 13 项） =="
python3 -m unittest discover -s tests

echo "== 3/5 启动 API（端口 ${PORT}） =="
PORT="${PORT}" PLOTTER_STROKE_DELAY_MS="${PLOTTER_STROKE_DELAY_MS:-20}" \
  python3 -u -m app.server >/tmp/plotter-verify-server.log 2>&1 &
SRV_PID=$!
cleanup() { kill "${SRV_PID}" 2>/dev/null || true; wait "${SRV_PID}" 2>/dev/null || true; }
trap cleanup EXIT

for _ in $(seq 1 60); do
  if curl -sf "${BASE_URL}/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done
curl -sf "${BASE_URL}/health" >/dev/null || {
  echo "服务未能启动，日志末尾：" >&2; tail -50 /tmp/plotter-verify-server.log >&2
  exit 1;
}

echo "== 3a/5 端到端故事线自检（串稿 -> 诊断 -> 修复 -> 重置） =="
python3 scripts/selftest.py --base-url "${BASE_URL}"

echo "== 3b/5 联版二进制包 HTTP 自检（打包/导出/往返/九类坏包/复用/互通） =="
python3 scripts/pack_selftest.py --base-url "${BASE_URL}"

echo "== 4/5 坏包风暴 RSS 压力（自起干净服务，${STRESS_ROUNDS} 个坏包） =="
python3 scripts/pack_rss_stress.py --rounds "${STRESS_ROUNDS}" --workers 6

echo "== 5/5 全部验证通过。 =="

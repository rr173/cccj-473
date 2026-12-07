#!/usr/bin/env bash
# 运行场地管理端到端可跑例子（每次重建 demo_output/venue_demo.db）。
# 用法：./run_venue_demo.sh [--db /path/to/db]
set -euo pipefail
cd "$(dirname "$0")"
exec python3 examples/run_venue_demo.py "$@"

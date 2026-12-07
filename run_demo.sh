#!/usr/bin/env bash
# 运行校际辩论联赛端到端可跑例子（每次重建 demo_output/debate_league_demo.db）。
# 用法：./run_demo.sh [--db /path/to/db]
set -euo pipefail
cd "$(dirname "$0")"
exec python3 examples/run_demo.py "$@"

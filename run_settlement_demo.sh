#!/usr/bin/env bash
# 运行劳务费结算端到端可跑例子（每次重建 demo_output/settlement_demo.db）。
# 用法：./run_settlement_demo.sh [--db /path/to/db]
set -euo pipefail
cd "$(dirname "$0")"
exec python3 examples/run_settlement_demo.py "$@"

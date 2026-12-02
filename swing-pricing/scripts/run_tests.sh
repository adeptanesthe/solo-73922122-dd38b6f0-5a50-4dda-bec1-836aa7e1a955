#!/usr/bin/env bash
# 一键跑全部测试（标准库 unittest，无需联网）
# 若系统 Python 未装 Flask，可用 SWING_PYLIBS 指定依赖目录
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="${SWING_PYLIBS:-}${PYTHONPATH:+:$PYTHONPATH}"
python3 tests/test_service.py
python3 tests/test_web.py
echo "ALL TESTS PASSED"

#!/usr/bin/env bash
# 完工核对：测试套件 + 尾数三级并列专项 + 进程级中断重办 + 不同单量内存对比。
# 用法：bash scripts/run_verification.sh
# 依赖：Python 3.11+ 标准库；tests/test_web.py 需要 Flask（见 requirements.txt，
#       Docker 镜像或 .venv 中已装时直接运行即可）。
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="${SWING_PYLIBS:-}${PYTHONPATH:+:$PYTHONPATH}"
PY="${PYTHON:-python3}"

echo "################ 1/4 单元 + HTTP 测试（含新增三级并列/流式引擎/结果页） ################"
bash scripts/run_tests.sh

echo "################ 2/4 尾数并列三级排序 + 提交前异常回滚重办 ################"
"$PY" scripts/verify_scenarios.py

echo "################ 3/4 进程硬终止（os._exit/SIGKILL 等价）+ 新进程重启重办 ################"
"$PY" scripts/interrupt_redo_demo.py 20

echo "################ 4/4 不同单量内存对比（core 在线路径 vs legacy 全量对照） ################"
"$PY" scripts/memory_bench.py \
  --ns 1000,10000,100000,300000 \
  --modes core,legacy \
  --workdir "${SWING_MEM_WORKDIR:-/tmp/swing-verify-mem}"

echo "################ ALL VERIFICATION STEPS COMPLETED ################"

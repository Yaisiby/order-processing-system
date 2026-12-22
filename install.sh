#!/usr/bin/env bash
# 安装依赖并初始化演示数据。用法：./install.sh
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"

echo "[1/3] 检查依赖"
MISSING=$("$PY" - <<'EOF'
import importlib.util
need = {"flask": "flask>=3.0", "PIL": "pillow>=10.0", "sqlcipher3": "sqlcipher3-wheels>=0.5"}
print(" ".join(v for k, v in need.items() if importlib.util.find_spec(k) is None))
EOF
)
if [ -n "$MISSING" ]; then
  echo "缺少依赖：$MISSING"
  echo "请执行：$PY -m pip install -r requirements.txt"
  exit 1
fi

echo "[2/3] 初始化演示数据"
"$PY" tools/init_demo.py

echo "[3/3] 启动"
echo "执行：PORT=8101 $PY app.py  →  http://127.0.0.1:8101/"

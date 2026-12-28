"""
frontend_server.py — 前端服务开机自启入口 (供 Windows 计划任务调用)

以静默方式启动 frontend/serve.py (不自动打开浏览器),
日志输出到 logs/frontend_server.log。
"""
import os
import runpy
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 静默模式: 不自动打开浏览器
os.environ["AI_STOCK_NO_BROWSER"] = "1"

# pythonw.exe 无控制台, 将输出重定向到日志文件便于排查
_log_file = open(LOG_DIR / "frontend_server.log", "a", encoding="utf-8", buffering=1)
sys.stdout = _log_file
sys.stderr = _log_file

serve_path = BASE_DIR / "frontend" / "serve.py"
sys.argv = [str(serve_path)]
runpy.run_path(str(serve_path), run_name="__main__")

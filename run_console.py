#!/usr/bin/env python3
from __future__ import annotations

import os

import uvicorn

from src.config import load_environment


if __name__ == "__main__":
    load_environment()
    # 控制台窗口默认只显示中文操作日志（src/console/activity_log.py）：
    # 关掉 uvicorn 的网址式访问日志和颜色代码（Windows PowerShell 会显示成方框）。
    # CONSOLE_ACCESS_LOG=raw 可恢复原始访问日志，用于排查问题。
    raw_access_log = os.environ.get("CONSOLE_ACCESS_LOG", "").strip().lower() == "raw"
    uvicorn.run(
        "src.console.app:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        access_log=raw_access_log,
        use_colors=False,
    )

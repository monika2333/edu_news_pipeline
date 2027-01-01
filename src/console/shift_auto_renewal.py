from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import AsyncIterator

from fastapi import FastAPI

from src.console.shifts_service import ensure_upcoming_shifts

logger = logging.getLogger(__name__)

RENEWAL_INTERVAL_SECONDS = 60 * 60
RETRY_INTERVAL_SECONDS = 60


def renew_shifts_once() -> bool:
    """补齐一次未来班次，返回是否成功；失败只记日志，由循环稍后重试。"""
    try:
        result = ensure_upcoming_shifts()
    except Exception:  # 后台循环不能因一次数据库故障退出，否则排班会再次断档
        logger.exception("自动续排班失败，稍后重试")
        return False
    if result["inserted"]:
        logger.warning("自动续排班：新增 %s 个班次", result["inserted"])
        if result["unassigned_weekdays"]:
            logger.warning(
                "轮值表有星期没有有效值班编辑，已跳过（0=周一）：%s",
                result["unassigned_weekdays"],
            )
    return True


async def _renewal_loop() -> None:
    while True:
        succeeded = await asyncio.to_thread(renew_shifts_once)
        await asyncio.sleep(
            RENEWAL_INTERVAL_SECONDS if succeeded else RETRY_INTERVAL_SECONDS
        )


@asynccontextmanager
async def shift_renewal_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """控制台运行期间定时续排班，不依赖管理员打开页面。

    挂在控制台而不是流水线上：值班编辑只有控制台在跑时才看得到内容，
    两者同生共死，也不用另外注册计划任务。
    """
    del app
    task = asyncio.create_task(_renewal_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


__all__ = ["renew_shifts_once", "shift_renewal_lifespan"]

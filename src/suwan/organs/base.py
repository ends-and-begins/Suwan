"""器官(Organ)抽象：有状态子系统，只经事件总线通信。

约定：
- 器官构造时只接收 依赖(bus/clock) + params（不接收业务魔法对象）；
- 器官在 start() 中订阅事件/启动自己的循环协程；stop() 逆序清理；
- 器官之间的耦合只发生在总线上（发布/订阅事件）；
- 器官的状态通过 state() 暴露，供 StateStore 快照与前端只读展示；
- 时间一律经 self.clock（可注入 ManualClock 做确定性测试）。
"""
from __future__ import annotations

import asyncio
import logging
from abc import ABC
from typing import Any, ClassVar

from suwan.bus import EventBus, Subscription
from suwan.clock import Clock


class Organ(ABC):
    """器官基类。子类覆写 _on_start/_on_stop 与 state()。"""

    name: ClassVar[str] = "organ"

    def __init__(self, bus: EventBus, clock: Clock, *, logger_name: str | None = None) -> None:
        self.bus = bus
        self.clock = clock
        self._log = logging.getLogger(logger_name or f"suwan.organs.{self.name}")
        self._subs: list[Subscription] = []
        self._tasks: list[asyncio.Task] = []
        self._started = False
        self._lifecycle_lock = asyncio.Lock()

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        """启动器官：订阅 + 启动内部协程。幂等。"""
        async with self._lifecycle_lock:
            if self._started:
                return
            try:
                await self._on_start()
            except BaseException:
                await self._release_resources()
                raise
            self._started = True

    async def abort_start(self) -> None:
        """撤销启动时注册的订阅和任务，供装配器回滚未完成的启动。"""
        async with self._lifecycle_lock:
            self._started = False
            await self._release_resources()

    async def stop(self) -> None:
        """停止器官：注销订阅、取消内部协程。幂等。"""
        async with self._lifecycle_lock:
            if not self._started:
                return
            self._started = False
            try:
                await self._release_resources()
            finally:
                await self._on_stop()

    async def _release_resources(self) -> None:
        # Revoke all admissions before waiting for handlers. A blocked publisher
        # wakes immediately, even when another handler is taking time to exit.
        current = asyncio.current_task()
        workers = []
        for sub in self._subs:
            sub.unsubscribe()
            if sub.task is not None and sub.task is not current:
                workers.append(sub.task)
        self._subs.clear()
        for task in self._tasks:
            if task is not current:
                task.cancel()
                workers.append(task)
        self._tasks.clear()
        if workers:
            joined = asyncio.gather(*workers, return_exceptions=True)
            cancelled = False
            while not joined.done():
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

    async def _on_start(self) -> None:  # noqa: B027 (有意为空)
        """子类：订阅事件 / 启动循环。"""

    async def _on_stop(self) -> None:  # noqa: B027
        """子类：可选清理。"""

    # ---------- 工具 ----------
    def _subscribe(self, pattern: str, handler: Any, *, priority: int = 0) -> Subscription:
        sub = self.bus.subscribe(pattern, handler, priority=priority)
        self._subs.append(sub)
        return sub

    def _spawn(self, coro: Any) -> asyncio.Task:
        """启动器官内部长驻协程（stop 时会取消）。"""
        task = asyncio.create_task(coro, name=f"organ:{self.name}")
        self._tasks.append(task)
        return task

    def state(self) -> dict[str, Any]:
        """状态快照（供 StateStore/前端只读展示）。"""
        return {}

    @property
    def started(self) -> bool:
        return self._started

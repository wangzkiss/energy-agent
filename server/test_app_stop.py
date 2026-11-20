"""断连取消失效会空烧模型和 Archery，这里锁住 _stop_task 的行为。"""
from __future__ import annotations

import asyncio
import unittest

import app


class StopTaskTest(unittest.TestCase):
    def test_cancels_running_task(self) -> None:
        async def main() -> tuple[asyncio.Task, list[str]]:
            started = asyncio.Event()
            events: list[str] = []

            async def slow() -> None:
                started.set()
                try:
                    await asyncio.sleep(10)
                    events.append("finished")
                except asyncio.CancelledError:
                    events.append("cancelled")
                    raise

            task = asyncio.create_task(slow())
            await started.wait()
            await app._stop_task(task)
            return task, events

        task, events = asyncio.run(main())
        self.assertEqual(events, ["cancelled"])
        self.assertTrue(task.done())

    def test_none_and_finished_task_are_noop(self) -> None:
        async def main() -> None:
            await app._stop_task(None)

            async def quick() -> int:
                return 1

            task = asyncio.create_task(quick())
            await task
            await app._stop_task(task)

        asyncio.run(main())


if __name__ == "__main__":
    unittest.main()

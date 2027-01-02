"""Stream review milestones without blocking the HTTP event loop."""
import asyncio
import json

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from core.review_events import capture


def stream_review(run):
    async def lines():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        disconnected = False

        def publish(item):
            if not disconnected:
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def work():
            try:
                with capture(publish) as events:
                    result = run(events)
                publish({"kind": "result", "result": result})
            except HTTPException as exc:
                publish({"kind": "error", "message": f"派审请求失败（{exc.status_code}），请刷新列表核对。"})
            except Exception:
                publish({"kind": "error", "message": "派审中断，请先刷新核对已保存的审核和预警。"})

        worker = asyncio.create_task(run_in_threadpool(work))
        try:
            while True:
                item = await queue.get()
                yield json.dumps(item, ensure_ascii=False, default=str) + "\n"
                if item["kind"] in ("result", "error"):
                    break
        finally:
            # A tab closing should not start a retry or undo a pending alert.
            disconnected = True
            await asyncio.shield(worker)

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

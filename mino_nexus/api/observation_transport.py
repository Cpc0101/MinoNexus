"""Disconnect handling for read-only HTTP requests that await Scout evidence."""
from __future__ import annotations

import asyncio

from fastapi import Response
from starlette.responses import StreamingResponse


class ObservationDisconnected(Exception):
    pass


async def until_disconnected(receive, operation):
    async def wait_for_disconnect():
        while (await receive())["type"] != "http.disconnect":
            pass

    work = asyncio.create_task(operation)
    watcher = asyncio.create_task(wait_for_disconnect())
    try:
        done, _ = await asyncio.wait((work, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            watcher.result()
            raise ObservationDisconnected
        return work.result()
    finally:
        for task in (work, watcher):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, watcher, return_exceptions=True)


async def observation_response(request, operation):
    try:
        return await until_disconnected(request.receive, operation)
    except ObservationDisconnected:
        return Response(status_code=499)


class ObservationStreamResponse(StreamingResponse):
    def __init__(self, first, chunks, **options):
        self._chunks = chunks

        async def body():
            yield first
            async for chunk in chunks:
                yield chunk

        super().__init__(body(), **options)

    async def __call__(self, scope, receive, send):
        # Starlette's ASGI 2.4 path notices write failures only when not waiting on Scout.
        async def send_to_client(message):
            try:
                await send(message)
            except OSError as exc:
                raise ObservationDisconnected from exc

        try:
            await until_disconnected(receive, self.stream_response(send_to_client))
        except ObservationDisconnected:
            pass
        finally:
            try:
                await self.body_iterator.aclose()
            finally:
                await self._chunks.aclose()
        if self.background is not None:
            await self.background()

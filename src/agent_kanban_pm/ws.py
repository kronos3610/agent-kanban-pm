import asyncio
import contextlib
import logging

from fastapi import WebSocket

from agent_kanban_pm.runtime.concurrency import stats

logger = logging.getLogger(__name__)


class ConnectionManager:
    """Manages WebSocket connections for real-time updates."""

    def __init__(self):
        self.queues = {}
        self.closing = set()
        self.writers = {}
        # Store connections by project_id
        self.active_connections: dict[int, set[WebSocket]] = {}
        # Store all connections
        self.all_connections: set[WebSocket] = set()

    async def connect(self, websocket: WebSocket, project_id: int | None = None):
        """Accept a new WebSocket connection."""
        await websocket.accept()
        self.all_connections.add(websocket)
        self.queues[websocket] = asyncio.Queue(maxsize=64)

        if project_id:
            if project_id not in self.active_connections:
                self.active_connections[project_id] = set()
            self.active_connections[project_id].add(websocket)

    def disconnect(self, websocket: WebSocket, project_id: int | None = None):
        """Remove a WebSocket connection."""
        self.queues.pop(websocket, None)
        writer = self.writers.pop(websocket, None)
        if writer and writer is not asyncio.current_task():
            writer.cancel()
        self.all_connections.discard(websocket)

        if project_id and project_id in self.active_connections:
            self.active_connections[project_id].discard(websocket)
            # Clean up empty project rooms
            if not self.active_connections[project_id]:
                del self.active_connections[project_id]
        elif project_id is None:
            for pid in list(self.active_connections):
                self.active_connections[pid].discard(websocket)
                if not self.active_connections[pid]:
                    del self.active_connections[pid]

    async def _drain(self, socket, queue):
        try:
            while not queue.empty():
                async with asyncio.timeout(5):
                    await socket.send_json(queue.get_nowait())
        except Exception:
            stats["ws_send_failures"] += 1
            self.disconnect(socket)
            await self._close(socket)
        finally:
            if self.writers.get(socket) is asyncio.current_task():
                self.writers.pop(socket, None)

    async def _close(self, socket):
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1):
                await socket.close(code=1013, reason="Reconnect to refresh state")

    def _enqueue(self, socket, message):
        queue = self.queues.get(socket)
        if queue is None:
            return
        if queue.full():
            stats["ws_overflows"] += 1
            self.disconnect(socket)
            task = asyncio.create_task(self._close(socket))
            self.closing.add(task)
            task.add_done_callback(self.closing.discard)
            return
        queue.put_nowait(message)
        stats["ws_peak_queue"] = max(stats["ws_peak_queue"], queue.qsize())
        if socket not in self.writers:
            self.writers[socket] = asyncio.create_task(self._drain(socket, queue))

    async def send_personal_message(self, message: dict, websocket: WebSocket):
        self._enqueue(websocket, message)
        await asyncio.sleep(0)

    async def broadcast_to_project(self, message: dict, project_id: int):
        scoped = set().union(*self.active_connections.values())
        recipients = self.active_connections.get(project_id, set()) | (self.all_connections - scoped)
        for socket in recipients:
            self._enqueue(socket, message)
        await asyncio.sleep(0)

    async def broadcast_to_all(self, message: dict):
        for socket in tuple(self.all_connections):
            self._enqueue(socket, message)
        await asyncio.sleep(0)


# Global instance
manager = ConnectionManager()

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import logging
from urllib.parse import urlparse
from agent_kanban_pm.ws import manager

logger = logging.getLogger(__name__)
router = APIRouter(tags=["websockets"])


def _origin_matches_host(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    if not origin or not host:
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return parsed.netloc.lower() == host.lower()


def verify_ws_token(websocket: WebSocket) -> bool:
    import os
    if os.getenv("KANBAN_TESTING") == "1":
        return True

    from agent_kanban_pm.runtime.instance import (
        get_auth_token,
        get_browser_cookie_token,
        tokens_match,
    )
    expected_token = get_auth_token()

    header_token = websocket.headers.get("x-kanban-token")
    if not header_token:
        auth_header = websocket.headers.get("authorization")
        if auth_header:
            if auth_header.lower().startswith("bearer "):
                token_candidate = auth_header[7:]
            else:
                token_candidate = auth_header
            header_token = token_candidate

    if header_token:
        return tokens_match(header_token, expected_token)

    cookie_token = websocket.cookies.get("kanban-token")
    if not cookie_token:
        return False
    if not _origin_matches_host(websocket):
        return False
    return (
        tokens_match(cookie_token, get_browser_cookie_token())
        or tokens_match(cookie_token, expected_token)
    )


@router.websocket("/ws/projects/{project_id}")
async def websocket_project_updates(websocket: WebSocket, project_id: int):
    """WebSocket endpoint for real-time project updates"""
    if not verify_ws_token(websocket):
        await websocket.close(code=1008, reason="Unauthorized")
        return
    await manager.connect(websocket, project_id)
    try:
        await manager.send_personal_message(
            {"type": "connection", "message": f"Connected to project {project_id}"},
            websocket
        )
        
        while True:
            data = await websocket.receive_text()
            await manager.send_personal_message(
                {"type": "echo", "message": data},
                websocket
            )
    except WebSocketDisconnect:
        manager.disconnect(websocket, project_id)
    except Exception as e:
        logger.warning("WebSocket error: %s", e)
        manager.disconnect(websocket, project_id)


@router.websocket("/ws")
async def websocket_global_updates(websocket: WebSocket):
    """WebSocket endpoint for global updates"""
    if not verify_ws_token(websocket):
        await websocket.close(code=1008, reason="Unauthorized")
        return
    await manager.connect(websocket)
    try:
        await manager.send_personal_message(
            {"type": "connection", "message": "Connected to global updates"},
            websocket
        )
        
        while True:
            data = await websocket.receive_text()
            await manager.send_personal_message(
                {"type": "echo", "message": data},
                websocket
            )
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        logger.warning("WebSocket error: %s", e)
        manager.disconnect(websocket)


# -*- coding: utf-8 -*-
import sys
sys.path.append('/opt/friday')

import asyncio
import logging
from app.websocket_server.server import start_ws_server
from app.services.ai_service import ai_instance
from app.services.ai.key_health import run_startup_key_check_async

logging.getLogger("websockets").setLevel(logging.CRITICAL)
logging.getLogger("websockets.server").setLevel(logging.CRITICAL)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("WS_Server")

async def main():
    logger.info("Запуск Friday WebSocket Server (RAM-режим сессий)...")
    # До приёма соединений выясняем, какие ключи Gemini живы, а какие забанены.
    await run_startup_key_check_async(ai_instance.api_keys, ai_instance.key_pool)
    await start_ws_server()

if __name__ == '__main__':
    asyncio.run(main())

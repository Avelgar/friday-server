import sys
sys.path.append('/opt/friday')

import threading
import logging
from app.http_server.server_core import ThreadingHTTPServer, HTTPRequestHandler
from app.http_server.tasks import clean_expired_tokens
from app.services.ai_service import ai_instance
from app.services.ai.key_health import run_startup_key_check

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("HTTP_Server")

def run():
    # До приёма запросов выясняем, какие ключи Gemini живы, а какие забанены.
    run_startup_key_check(ai_instance.api_keys, ai_instance.key_pool)
    threading.Thread(target=clean_expired_tokens, daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', 25550), HTTPRequestHandler)
    logger.info("HTTPS сервер запущен на порту 25550 (Многопоточный, Рефакторинг)")
    server.serve_forever()

if __name__ == '__main__':
    run()
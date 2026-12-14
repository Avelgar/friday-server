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
    # Проверяем каждый независимый пул ключей до приёма запросов.
    for pool_name, api_keys, key_pool in ai_instance.key_pools:
        logger.info("🔑 [Key Check] Проверка пула %s", pool_name)
        run_startup_key_check(api_keys, key_pool)
    threading.Thread(target=clean_expired_tokens, daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', 25550), HTTPRequestHandler)
    logger.info("HTTPS сервер запущен на порту 25550 (Многопоточный, Рефакторинг)")
    server.serve_forever()

if __name__ == '__main__':
    run()
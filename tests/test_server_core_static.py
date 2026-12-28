"""Регрессионные тесты на HTTPRequestHandler.serve_file из server_core.

serve_file делегирует в send_static_file из routes_get; если импорт потерян,
каждый запрос статики падает с NameError ('send_static_file' is not defined)
уже в проде — именно так и было после PR #12. Прежние тесты эту ветку не
покрывали: они дергали routes_get напрямую с фейковым хэндлером.
"""
import io
import sys
import types
import unittest

# Тяжёлые зависимости соседних модулей для этого теста не нужны — ставим заглушки,
# только если настоящие модули в окружении недоступны (как в test_robot_route).
try:
    import jwt  # noqa: F401
except ImportError:
    sys.modules.setdefault('jwt', types.ModuleType('jwt'))

try:
    import app.database.connection  # noqa: F401
except Exception:
    _fake_connection = types.ModuleType('app.database.connection')

    def _no_db():
        raise RuntimeError('БД недоступна в тесте serve_file')

    _fake_connection.get_db_connection = _no_db
    sys.modules['app.database.connection'] = _fake_connection

try:
    import app.http_server.routes_post  # noqa: F401
except Exception:
    _fake_post = types.ModuleType('app.http_server.routes_post')
    _fake_post.do_POST = lambda self: self.send_error(501)
    sys.modules['app.http_server.routes_post'] = _fake_post

from app.http_server.server_core import HTTPRequestHandler  # noqa: E402


class ServeFileTests(unittest.TestCase):
    def test_send_static_file_imported_into_server_core(self):
        # Прямая регрессия на NameError из продакшн-логов.
        self.assertIn('send_static_file', HTTPRequestHandler.serve_file.__globals__)

    def test_serve_file_missing_file_returns_404_without_exception(self):
        handler = object.__new__(HTTPRequestHandler)
        handler.wfile = io.BytesIO()
        handler.headers = {}
        handler.request_version = 'HTTP/1.1'
        handler.command = 'GET'
        handler.path = '/no-such-file.html'
        handler.close_connection = False
        handler.client_address = ('127.0.0.1', 0)
        handler.log_error = lambda *args, **kwargs: None
        handler.log_message = lambda *args, **kwargs: None
        handler.requestline = 'GET /no-such-file.html HTTP/1.1'

        # Не должно бросать NameError (как в проде) — только ответ 404.
        handler.serve_file('no-such-file.html', 'text/html; charset=utf-8')
        self.assertIn(b'404', handler.wfile.getvalue())


if __name__ == '__main__':
    unittest.main()

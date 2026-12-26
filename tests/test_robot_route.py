"""Tests for serving the robot page (robot/dist) under /robot/ by routes_get."""
import glob
import gzip
import io
import os
import sys
import types
import unittest

# routes_get тянет jwt и соединение с БД только ради других роутов;
# для проверки /robot/ они не нужны, поэтому подменяем отсутствующие модули.
try:
    import jwt  # noqa: F401
except ImportError:
    sys.modules.setdefault('jwt', types.ModuleType('jwt'))

try:
    import app.database.connection  # noqa: F401
except Exception:
    _fake_connection = types.ModuleType('app.database.connection')

    def _no_db():
        raise RuntimeError('БД недоступна в тесте роута /robot/')

    _fake_connection.get_db_connection = _no_db
    sys.modules['app.database.connection'] = _fake_connection

from app.http_server.routes_get import ROBOT_DIST_DIR, do_GET  # noqa: E402


class _FakeHandler:
    """Минимальный двойник HTTPRequestHandler: записывает ответ, ничего не шлёт в сокет."""

    def __init__(self, path, headers=None):
        self.path = path
        self.headers = headers or {}
        self.status = None
        self.response_headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, name, value):
        self.response_headers[name.lower()] = value

    def end_headers(self):
        pass

    def send_error(self, code, message=None):
        self.status = code

    def serve_file(self, *args, **kwargs):
        self.send_error(404)

    def redirect(self, url):
        self.send_response(302)
        self.send_header('Location', url)

    def send_json(self, status_code, data):
        self.send_response(status_code)


def _get(path, headers=None):
    handler = _FakeHandler(path, headers)
    do_GET(handler)
    return handler


@unittest.skipUnless(
    os.path.isfile(os.path.join(ROBOT_DIST_DIR, 'index.html')),
    'robot/dist не собран — выполните `npm run build` в robot/',
)
class RobotRouteTests(unittest.TestCase):
    def test_robot_root_serves_index(self):
        for path in ('/robot', '/robot/'):
            with self.subTest(path=path):
                handler = _get(path)
                self.assertEqual(handler.status, 200)
                self.assertIn('text/html', handler.response_headers['content-type'])
                body = handler.wfile.getvalue()
                self.assertIn(b'id="root"', body)
                # Ассеты сборки должны вести под префикс /robot/ (vite base).
                self.assertIn(b'/robot/assets/', body)

    def test_robot_model_served(self):
        handler = _get('/robot/models/coxa.stl')
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response_headers['content-type'], 'model/stl')
        self.assertGreater(len(handler.wfile.getvalue()), 1000)

    def test_robot_built_asset_served(self):
        assets = glob.glob(os.path.join(ROBOT_DIST_DIR, 'assets', '*.js'))
        self.assertTrue(assets, 'в robot/dist нет собранного JS')
        name = os.path.basename(assets[0])
        handler = _get(f'/robot/assets/{name}')
        self.assertEqual(handler.status, 200)
        self.assertIn('javascript', handler.response_headers['content-type'])
        self.assertGreater(len(handler.wfile.getvalue()), 1000)

    def test_robot_missing_asset_is_404(self):
        handler = _get('/robot/assets/no-such-file.png')
        self.assertEqual(handler.status, 404)

    def test_robot_stale_hashed_asset_redirects_to_current(self):
        # Телефон с устаревшим index.html из кеша запрашивает хэш предыдущей
        # сборки, которого в dist/ больше нет: вместо 404 (чёрный экран без
        # JS) редиректим на актуальный ассет из текущего index.html.
        handler = _get('/robot/assets/index-oldhash0.js')
        self.assertEqual(handler.status, 302)
        self.assertTrue(handler.response_headers['location'].endswith('.js'))
        self.assertIn('/robot/assets/', handler.response_headers['location'])

    def test_robot_extensionless_path_falls_back_to_index(self):
        handler = _get('/robot/some/deep/page')
        self.assertEqual(handler.status, 200)
        self.assertIn('text/html', handler.response_headers['content-type'])

    def test_robot_gzip_when_accepted(self):
        # Без gzip JS робота — 851 КБ, модели — мегабайты: на айфоне это и есть
        # «бесконечная загрузка». С gzip браузер должен получить сжатое тело.
        handler = _get('/robot/models/coxa.stl', {'Accept-Encoding': 'gzip'})
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response_headers['content-encoding'], 'gzip')
        raw_size = os.path.getsize(os.path.join(ROBOT_DIST_DIR, 'models', 'coxa.stl'))
        self.assertEqual(len(gzip.decompress(handler.wfile.getvalue())), raw_size)
        self.assertLess(len(handler.wfile.getvalue()), raw_size)

    def test_robot_etag_conditional_request(self):
        first = _get('/robot/')
        etag = first.response_headers['etag']

        second = _get('/robot/', {'If-None-Match': etag})
        self.assertEqual(second.status, 304)
        self.assertEqual(second.wfile.getvalue(), b'')

    def test_robot_cache_control_policy(self):
        # index.html должен переспрашиваться (иначе старая сборка висит в кеше
        # телефона после обновления), хэшированные ассеты — кешироваться надолго.
        index = _get('/robot/')
        self.assertEqual(index.response_headers['cache-control'], 'no-cache')

        assets = glob.glob(os.path.join(ROBOT_DIST_DIR, 'assets', '*.js'))
        self.assertTrue(assets)
        asset = _get(f"/robot/assets/{os.path.basename(assets[0])}")
        self.assertIn('immutable', asset.response_headers['cache-control'])

    def test_robot_path_traversal_blocked(self):
        for path in ('/robot/../app.js', '/robot/%2e%2e/app.js', '/robot/../../etc/passwd'):
            with self.subTest(path=path):
                handler = _get(path)
                self.assertEqual(handler.status, 404)


if __name__ == '__main__':
    unittest.main()

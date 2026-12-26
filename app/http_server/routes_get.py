import os
import re
import gzip
import email.utils
import urllib.parse
import jwt
from app.config.settings import JWT_SECRET
from app.database.connection import get_db_connection

# --- Страница робота (/robot/) ---------------------------------------------
# Фронт симулятора гексапода живёт в robot/ (исходники + собранный dist/),
# HTTP-сервер отдаёт его под префиксом /robot/. Путь к dist/ считаем от этого
# файла (repo_root/robot/dist), а не от CWD/хардкода /opt/friday: так роут
# работает и в любом другом месте деплоя, и в локальной проверке из репозитория.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROBOT_DIST_DIR = os.path.join(_REPO_ROOT, 'robot', 'dist')

_ROBOT_CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.stl': 'model/stl',
    '.json': 'application/json; charset=utf-8',
    '.map': 'application/json; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.wasm': 'application/wasm',
    '.ico': 'image/x-icon',
}

# Расширения, которые выгодно отдавать gzip'ом (JS робота без сжатия — 851 КБ,
# STL-модели — до 4,4 МБ; gzip режет их примерно в 3,7 и 2 раза соответственно).
_COMPRESSIBLE_EXTS = {'.html', '.css', '.js', '.mjs', '.json', '.map', '.svg', '.txt', '.md', '.stl', '.xml'}
_GZIP_CACHE = {}

def _gzip_bytes(file_path, st):
    key = (file_path, st.st_mtime_ns, st.st_size)
    cached = _GZIP_CACHE.get(key)
    if cached is None:
        with open(file_path, 'rb') as f:
            cached = gzip.compress(f.read(), compresslevel=6, mtime=0)
        _GZIP_CACHE[key] = cached
    return cached

def send_static_file(handler, file_path, content_type, cache_control='no-cache', download_name=None):
    """Отдать файл с gzip по Accept-Encoding, ETag/Last-Modified и условными
    запросами (304). По умолчанию 'no-cache': браузер при каждом заходе
    переспрашивает, но неизменённый файл стоит лишь заголовки без тела —
    так обновления (пересборка фронта, правки файлов) видны сразу, а не
    после истечения эвристического кеша. Для хэшированных ассетов вызывающий
    код передаёт длинный Cache-Control."""
    try:
        st = os.stat(file_path)
    except OSError:
        handler.send_error(404, "File Not Found")
        return

    etag = '"%x-%x"' % (st.st_size, st.st_mtime_ns)
    headers = getattr(handler, 'headers', None) or {}
    if_none_match = headers.get('If-None-Match')
    if_modified_since = headers.get('If-Modified-Since')

    not_modified = bool(if_none_match and if_none_match.strip() == etag)
    if not not_modified and if_modified_since and not if_none_match:
        try:
            ims_ts = email.utils.parsedate_to_datetime(if_modified_since).timestamp()
            not_modified = int(st.st_mtime) <= int(ims_ts)
        except Exception:
            pass

    def _send_validators():
        handler.send_header('ETag', etag)
        handler.send_header('Last-Modified', email.utils.formatdate(st.st_mtime, usegmt=True))
        if cache_control:
            handler.send_header('Cache-Control', cache_control)

    if not_modified:
        handler.send_response(304)
        _send_validators()
        handler.end_headers()
        return

    ext = os.path.splitext(file_path)[1].lower()
    use_gzip = ext in _COMPRESSIBLE_EXTS and 'gzip' in (headers.get('Accept-Encoding') or '')
    try:
        body = _gzip_bytes(file_path, st) if use_gzip else None
        if body is None:
            with open(file_path, 'rb') as f:
                body = f.read()
    except OSError:
        handler.send_error(404, "File Not Found")
        return

    handler.send_response(200)
    handler.send_header('Content-Type', content_type)
    if ext in _COMPRESSIBLE_EXTS:
        handler.send_header('Vary', 'Accept-Encoding')
    if use_gzip:
        handler.send_header('Content-Encoding', 'gzip')
    _send_validators()
    handler.send_header('Content-Length', str(len(body)))
    if download_name:
        handler.send_header('Content-Disposition', f'attachment; filename="{download_name}"')
    handler.end_headers()
    handler.wfile.write(body)

def _current_asset_url(dist_root, ext):
    """URL актуального ассета сборки (по index.html в dist/) с расширением ext, или None."""
    try:
        with open(os.path.join(dist_root, 'index.html'), encoding='utf-8') as f:
            html = f.read()
    except OSError:
        return None
    match = re.search(r'/robot/assets/[^"\']+' + re.escape(ext), html)
    return match.group(0) if match else None

def _serve_robot(self, path):
    """Отдать собранный фронт из robot/dist/ для URL под /robot/."""
    dist_root = os.path.abspath(ROBOT_DIST_DIR)
    if not os.path.isdir(dist_root):
        body = ('Страница робота не собрана: выполните `npm install && npm run build` '
                'в папке robot/ (рядом с сервером).').encode('utf-8')
        self.send_response(503)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return

    rel_path = urllib.parse.unquote(path[len('/robot'):]).strip('/')
    target = os.path.abspath(os.path.join(dist_root, rel_path)) if rel_path else dist_root

    # Защита от выхода за dist/ (../ и т.п.), как в /uploads/ ниже.
    if target != dist_root and not target.startswith(dist_root + os.sep):
        self.send_error(404, "File Not Found")
        return
    if os.path.isdir(target):
        target = os.path.join(target, 'index.html')
    if not os.path.isfile(target):
        # Расширение в запросе есть — это отсутствующий ассет. Особый случай:
        # устаревший index.html из кеша телефона ссылается на хэш предыдущей
        # сборки, которого в dist/ уже нет после пересборки. Без помощи
        # страница на телефоне — чёрный экран (JS не загрузился): редиректим
        # на актуальный ассет из текущего index.html. Без расширения —
        # SPA-роут/главная страница, отдаём index.html.
        if rel_path and '.' in os.path.basename(rel_path):
            ext = os.path.splitext(rel_path)[1].lower()
            if rel_path.startswith('assets/') and ext in ('.js', '.css'):
                location = _current_asset_url(dist_root, ext)
                if location:
                    self.send_response(302)
                    self.send_header('Location', location)
                    self.send_header('Cache-Control', 'no-cache')
                    # Без Content-Length клиент на HTTP/1.1 будет ждать тело
                    # до закрытия соединения (keep-alive) — фактически зависнет.
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
            self.send_error(404, "File Not Found")
            return
        target = os.path.join(dist_root, 'index.html')
        if not os.path.isfile(target):
            self.send_error(404, "File Not Found")
            return

    content_type = _ROBOT_CONTENT_TYPES.get(os.path.splitext(target)[1].lower(), 'application/octet-stream')

    # Хэшированные ассеты сборки не меняются под тем же именем — их можно
    # кешировать навсегда. index.html и модели живут под стабильными именами:
    # 'no-cache' + ETag означает мгновенное подхватывание новой сборки
    # (пересборка меняет хэши ассетов и mtime index.html), а неизменённые
    # файлы при этом отдаются кодом 304 без тела.
    rel_to_dist = os.path.relpath(target, dist_root)
    if rel_to_dist.startswith('assets' + os.sep):
        cache_control = 'public, max-age=31536000, immutable'
    else:
        cache_control = 'no-cache'
    send_static_file(self, target, content_type, cache_control)

def do_GET(self):
    parsed_path = urllib.parse.urlparse(self.path)
    path = parsed_path.path
    query_params = urllib.parse.parse_qs(parsed_path.query)

    if path == '/': self.serve_file('index.html', 'text/html; charset=utf-8')
    elif path == '/style.css': self.serve_file('style.css', 'text/css; charset=utf-8')
    elif path == '/favicon.ico': self.serve_file('favicon.ico', 'image/x-icon')
    elif path == '/logo.svg' : self.serve_file('logo.svg', 'image/svg+xml')
    elif path == '/landing.css': self.serve_file('landing.css', 'text/css; charset=utf-8')
    elif path == '/landing': self.serve_file('landing.html', 'text/html; charset=utf-8')
    elif path == '/legal.css': self.serve_file('legal.css', 'text/css; charset=utf-8')
    elif path == '/legal.js': self.serve_file('legal.js', 'application/javascript; charset=utf-8')
    elif path in ['/documents/privacy-policy', '/documents/personal-data-consent', '/documents/cookie-policy', '/documents/user-agreement']:
        self.serve_file('legal.html', 'text/html; charset=utf-8')
    elif path == '/legal-content/privacy-policy': self.serve_file('assets/documents/1_Политика_обработки_персональных_данных_Friday_Assistant.md', 'text/plain; charset=utf-8')
    elif path == '/legal-content/personal-data-consent': self.serve_file('assets/documents/2_Согласие_на_обработку_персональных_данных_Friday_Assistant.md', 'text/plain; charset=utf-8')
    elif path == '/legal-content/cookie-policy': self.serve_file('assets/documents/3_Политика_использования_Cookies_Friday_Assistant.md', 'text/plain; charset=utf-8')
    elif path == '/legal-content/user-agreement': self.serve_file('assets/documents/4_Пользовательское_соглашение_Friday_Assistant.md', 'text/plain; charset=utf-8')
    elif path == '/yandex_c41dc5a59f033293.html': self.serve_file('yandex_c41dc5a59f033293.html', 'text/html; charset=utf-8')
    elif path == '/robot' or path.startswith('/robot/'):
        _serve_robot(self, path)
    elif path == '/app.js': self.serve_file('app.js', 'application/javascript; charset=utf-8')
    elif path == '/ui.js': self.serve_file('ui.js', 'application/javascript; charset=utf-8') 
    elif path == '/media.js': self.serve_file('media.js', 'application/javascript; charset=utf-8') 
    elif path == '/images/f.png': self.serve_file('images/f.png', 'image/png')
    elif path == '/admin/models':
        from app.services.ai.model_config import render_admin_models_html
        body = render_admin_models_html().encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return
    elif path == '/download-windows':
        self.send_response(302); self.send_header('Location', 'https://disk.yandex.ru/d/ye8Rn1WFa1C-Lg'); self.end_headers()
    elif path == '/download-android':
        self.serve_file('friday.apk', 'application/vnd.android.package-archive', 'friday.apk')
    elif self.path == '/yandex_f01241a1225bebed.html':
        try:
            content = b"<html><head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=UTF-8\"></head><body>Verification: f01241a1225bebed</body></html>"
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=UTF-8')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        except: self.send_error(500); return
    elif path.startswith('/uploads/'):
        rel_path = urllib.parse.unquote(path[len('/uploads/'):])
        uploads_root = os.path.abspath('/opt/friday/storage/uploads')
        safe_path = os.path.abspath(os.path.normpath(os.path.join(uploads_root, rel_path)))

        # Сравниваем с разделителем: иначе '/uploads/../uploads_private/x' проходит проверку префикса.
        if (safe_path == uploads_root or safe_path.startswith(uploads_root + os.sep)) and os.path.isfile(safe_path):
            import mimetypes
            content_type, _ = mimetypes.guess_type(safe_path)
            content_type = content_type or 'application/octet-stream'

            try:
                with open(safe_path, 'rb') as f:
                    content = f.read()
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except Exception as e:
                self.send_error(500, f"Read error: {e}")
                return
        else:
            self.send_error(404, "File Not Found")
            return
    elif path.startswith('/recovery'):
        token = query_params.get('token', [None])[0]
        if not token: return self.redirect('/?message=recovery_no_token')
        conn = get_db_connection()
        try:
            cursor = conn.cursor(dictionary=True, buffered=True)
            cursor.execute("SELECT email FROM users WHERE RecoveryToken = %s AND RecoveryTokenDelTime > NOW()", (token,))
            if not cursor.fetchone(): return self.redirect('/?message=recovery_invalid_token')
            self.serve_file('recovery.html', 'text/html; charset=utf-8')
        finally: conn.close()
    elif path == '/verify':
        token = query_params.get('token', [None])[0]
        if token:
            conn = get_db_connection()
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM users WHERE SingUpToken = %s AND SingUpTokenDelTime > NOW()", (token,))
                user = cursor.fetchone()
                if user:
                    cursor.execute("UPDATE users SET SingUpToken = NULL, SingUpTokenDelTime = NULL WHERE id = %s", (user[0],))
                    conn.commit()
                    self.redirect('/?message=email_verified')
                else: self.redirect('/?message=invalid_token')
            finally: conn.close()
        else: self.redirect('/?message=no_token')
    elif path.startswith('/verify_token'):
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            token = auth_header[7:].strip()
        else:
            token = query_params.get('token', [None])[0]
        if not token:
            return self.send_json(401, {"status": "error", "message": "Токен не предоставлен"})
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=['HS256'])
            conn = get_db_connection()
            cursor = conn.cursor(dictionary=True, buffered=True)
            cursor.execute("SELECT login FROM users WHERE id = %s", (payload['user_id'],))
            user = cursor.fetchone()
            conn.close()
            if user: self.send_json(200, {"status": "success", "message": "Токен действителен", "user_login": user['login']})
            else: self.send_json(401, {"status": "error", "message": "Пользователь не найден"})
        except: self.send_json(401, {"status": "error", "message": "Неверный токен"})
    else: self.send_error(404)

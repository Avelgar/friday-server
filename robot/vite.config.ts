import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import {defineConfig} from 'vite';

// Страница публикуется HTTP-сервером Friday под префиксом /robot/
// (см. app/http_server/routes_get.py), поэтому все ассеты сборки
// (JS/CSS/модели из public/) должны отдаваться относительно этого префикса:
// base -> /robot/assets/..., STL-модели код загружает через import.meta.env.BASE_URL.
export default defineConfig({
  base: '/robot/',
  build: {
    // Цель сборки — Safari 15+ (iOS 15): дефолт Vite 8 ('baseline-widely-available')
    // может выдавать синтаксис, который старый Safari не парсит, — тогда на айфоне
    // страница остаётся просто чёрной (JS не выполняется, React не монтируется).
    target: 'safari15',
  },
  plugins: [react(), tailwindcss()],
  resolve: {
    dedupe: ['react', 'react-dom'],
  },
  server: {
    host: '0.0.0.0',
    port: 3000,
  },
});

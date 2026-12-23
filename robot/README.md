# Friday Robot — страница симулятора гексапода

Веб-страница 3D-симулятора робота-гексапода FridayRaspberry (походка,
инверсная кинематика, крутящий момент сервоприводов). Исходно — репозиторий
[Avelgar/rasp-test](https://github.com/Avelgar/rasp-test), перенесён сюда
как есть (React + Vite + TypeScript + Tailwind + Three.js).

## Как публикуется на сайте

HTTP-сервер (`app/http_server/`) отдаёт собранный фронт под префиксом
**`/robot/`** — https://friday-assistant.ru/robot:

| URL | Файл |
|---|---|
| `/robot`, `/robot/` | `robot/dist/index.html` |
| `/robot/assets/<...>`, `/robot/models/<...>` | соответствующие файлы из `robot/dist/` |

В Vite задан `base: '/robot/'`, а STL-модели загружаются через
`import.meta.env.BASE_URL`, поэтому сборка корректно работает не в корне
домена. Сервер для `/robot/` ищет файлы относительно `robot/dist/` рядом
с кодом сервера (не зависит от рабочего каталога процесса).

## Сборка

```bash
cd robot
npm install
npm run build    # результат — в robot/dist/
npm run dev      # локальная разработка: http://localhost:3000/robot/
```

Папка `robot/dist/` **коммитится в репозиторий** (в отличие от типичного
Vite-проекта) — тогда на сервере не нужен Node.js: достаточно сделать
`git pull`, и страница сразу заработает. После изменения исходников в
`src/` пересоберите фронт (`npm run build`) и закоммитьте обновлённый
`dist/` вместе с исходниками.

> Если `dist/` отсутствует, `/robot/` вернёт 503 с подсказкой собрать фронт.

## Состав

- `src/` — исходный код приложения (`App.tsx`, компоненты вьюпорта и панели
  управления, физика походки в `src/simulation/`)
- `public/models/` — STL-модели деталей робота (при сборке копируются в
  `dist/models/`)
- `package.json`, `vite.config.ts`, `tsconfig.json`, `index.html` — конфиги
  сборки (зависимости оставлены только те, что реально нужны фронту)

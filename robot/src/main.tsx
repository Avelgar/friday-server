import {createRoot} from 'react-dom/client';
import App from './App.tsx';
import './index.css';

createRoot(document.getElementById('root')!).render(<App />);

// Приложение поднялось — отменяем сторожевой таймер в index.html, который
// иначе покажет фолбэк «Страница не загрузилась» при мёртвом JS-бандле.
const bootWindow = window as unknown as {
  __robotBooted?: boolean;
  __robotBootTimer?: ReturnType<typeof setTimeout>;
};
bootWindow.__robotBooted = true;
if (bootWindow.__robotBootTimer) clearTimeout(bootWindow.__robotBootTimer);

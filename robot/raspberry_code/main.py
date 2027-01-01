# -*- coding: utf-8 -*-
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
os.environ.setdefault("JACK_NO_START_SERVER", "1")

import asyncio
import websockets
import json
import base64
import threading
import time
import ssl

from config import URI, PING_INTERVAL, DEVICE_NAME, DEVICE_TYPE, MUSIC_FOLDER
from auth import get_token, load_account
from peripherals import RobotController, MusicPlayer, CameraManager, JoystickController
from voice_service import VoiceService
from command_handler import process_message


async def websocket_handler(ws_queue, voice_service, token):
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    while True:
        try:
            print(f"🌐 Подключение к {URI}...")
            async with websockets.connect(URI, ssl=ssl_ctx) as ws:
                print("✅ WebSocket ПОДКЛЮЧЕН!")

                if token:
                    auth_data = {
                        "type": "auth",
                        "token": token,
                        "device_name": DEVICE_NAME,
                        "device_type": DEVICE_TYPE
                    }
                    await ws.send(base64.b64encode(json.dumps(auth_data, ensure_ascii=False).encode()).decode())
                    print(f"🔑 Запрос авторизации отправлен ('{DEVICE_NAME}' / {DEVICE_TYPE})...")
                else:
                    print("⚠️ Токен отсутствует. Запустите 'python auth.py' для авторизации робота.")

                async def send_loop():
                    while True:
                        data = await ws_queue.get()
                        payload = base64.b64encode(json.dumps(data, ensure_ascii=False).encode()).decode()
                        await ws.send(payload)

                async def ping_loop():
                    while True:
                        await asyncio.sleep(PING_INTERVAL)
                        voice_service.put_ws({"type": "ping", "timestamp": time.time()})

                async def recv_loop():
                    while True:
                        msg = await ws.recv()
                        decoded = base64.b64decode(msg).decode()
                        process_message(decoded, voice_service)

                await asyncio.gather(send_loop(), ping_loop(), recv_loop())
        except Exception as e:
            print(f"⚠️ Разрыв связи / нет Wi-Fi. Реконнект через 5с... ({e})")
            await asyncio.sleep(5)


def main():
    print("=" * 50)
    print("🤖 ПЯТНИЦА PiBot ЗАПУСКАЕТСЯ (ВЫРАВНИВАНИЕ 18 СЕРВ + XBOX)...")
    print("=" * 50)

    token = get_token()
    acc = load_account()
    if acc and acc.get("login"):
        print(f"👤 Аккаунт: {acc.get('login')}")
    elif token:
        print("🔑 Токен загружен.")
    else:
        print("⚠️ Токен не найден. Настройте аккаунт через 'python auth.py' или скопируйте account.json.")

    loop = asyncio.new_event_loop()
    ws_queue = asyncio.Queue()

    music_player = MusicPlayer(MUSIC_FOLDER)
    robot = RobotController()
    camera = CameraManager()

    joystick = JoystickController(robot)
    joystick.start()

    voice_service = VoiceService(
        ws_queue=ws_queue,
        loop=loop,
        music_player=music_player,
        robot=robot,
        camera=camera,
        device_name=DEVICE_NAME,
        token=token
    )

    voice_service.start_listening()

    t_ws = threading.Thread(
        target=lambda: loop.run_until_complete(websocket_handler(ws_queue, voice_service, token)),
        daemon=True
    )
    t_ws.start()

    print("💤 Пятница активна. Доступно управление голосом и джойстиком!")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nОстановка служб...")
        joystick.stop()
        robot.stop(release=True)
        camera.stop()
        print("Выход завершен.")


if __name__ == "__main__":
    main()

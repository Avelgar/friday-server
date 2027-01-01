#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Автономный скрипт для безопасного управления 3 сервоприводами одной ноги (плата 0x60)
с помощью Xbox джойстика. Работает без Wi-Fi и сервера.
"""
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
os.environ.setdefault("JACK_NO_START_SERVER", "1")

from peripherals import RobotController, JoystickController


def main():
    print("=" * 60)
    print("🎮 УПРАВЛЕНИЕ ВСЕМИ 6 COXA (0x40 и 0x60: ch 0, 4, 12) С XBOX")
    print("Режим: 100% Offline (с защитой 15°..75°)")
    print("=" * 60)

    robot = RobotController()
    if not robot.available:
        print("⚠️ Предупреждение: Платы PCA9685 (0x40 / 0x60) не ответили. Проверьте I2C.")

    joystick = JoystickController(robot)
    joystick.start()

    print("\nДля выхода нажмите Ctrl+C\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nОстановка...")
        joystick.stop()
        robot.stop(release=True)
        print("Завершено.")


if __name__ == "__main__":
    main()

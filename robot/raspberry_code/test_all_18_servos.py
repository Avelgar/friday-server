# -*- coding: utf-8 -*-
"""
Безопасный поочерёдный тест всех 18 сервоприводов гексапода (MG90S + 2x PCA9685).

Распиновка (0-based каналы ServoKit, одинаковая на обеих платах 0x40 и 0x60):
  - Каналы  0,  4, 12 -> coxa  (нейтраль 45°, лимиты 15°..75°)
  - Каналы  1,  5, 13 -> femur (нейтраль 90°, лимиты 45°..135°)
  - Каналы  2,  6, 14 -> foot  (нейтраль 90°, лимиты 45°..135°)

Особенности безопасности:
  1. В каждый момент времени активен ТОЛЬКО 1 сервопривод — остальные сняты с ШИМ,
     чтобы не просаживать DC-DC и не греть катушки.
  2. Все перемещения идут плавно (шаг 2°, задержка 15 мс) в безопасном коридоре.
  3. По завершении (или по Ctrl+C) ШИМ снимается со всех 18 каналов.

Примеры запуска на Raspberry Pi (в venv от websocket_client.service):
  $PY test_all_18_servos.py                  # прогнать по очереди все 18 серв
  $PY test_all_18_servos.py --step           # ждать Enter перед каждым сервом (s=пропуск)
  $PY test_all_18_servos.py --joint coxa     # проверить только 6 coxa
  $PY test_all_18_servos.py --board 0x40 --ch 4   # проверить 1 конкретный канал
  $PY test_all_18_servos.py --zero           # поставить все сервы в нейтраль (45°/90°) и держать 8с (для надевания качалок)
"""

import argparse
import sys
import time

try:
    from adafruit_servokit import ServoKit
except ImportError:
    print("❌ Не найдена библиотека adafruit_servokit. Запускайте скрипт через Python из venv сервиса:")
    print("   PY=$(systemctl cat websocket_client.service | grep -oE '/[^ ]+/bin/python[0-9.]*' | head -n1)")
    print("   $PY test_all_18_servos.py")
    sys.exit(1)


BOARD_LAYOUT = [
    (0x40, "группа A", [(0, "coxa"), (1, "femur"), (2, "foot")]),
    (0x40, "группа B", [(4, "coxa"), (5, "femur"), (6, "foot")]),
    (0x40, "группа C", [(12, "coxa"), (13, "femur"), (14, "foot")]),
    (0x60, "группа D", [(0, "coxa"), (1, "femur"), (2, "foot")]),
    (0x60, "группа E", [(4, "coxa"), (5, "femur"), (6, "foot")]),
    (0x60, "группа F", [(12, "coxa"), (13, "femur"), (14, "foot")]),
]

JOINT_PROFILE = {
    "coxa": {"neutral": 45, "limits": (15, 75), "amp": 15},
    "femur": {"neutral": 90, "limits": (45, 135), "amp": 15},
    "foot": {"neutral": 90, "limits": (45, 135), "amp": 15},
}

ALL_CHANNELS = [0, 1, 2, 4, 5, 6, 12, 13, 14]
SMOOTH_STEP_DEG = 2
SMOOTH_DELAY_SEC = 0.015


def clamp_angle(joint_name, angle):
    lo, hi = JOINT_PROFILE[joint_name]["limits"]
    return max(lo, min(hi, int(round(angle))))


def release_board_channels(kits):
    for kit in kits.values():
        if kit is None:
            continue
        for ch in ALL_CHANNELS:
            try:
                kit.servo[ch].angle = None
            except Exception:
                pass


def smooth_sweep(kit, ch, start_deg, end_deg, step=SMOOTH_STEP_DEG, delay=SMOOTH_DELAY_SEC):
    start_deg = int(round(start_deg))
    end_deg = int(round(end_deg))
    if start_deg == end_deg:
        kit.servo[ch].angle = end_deg
        time.sleep(delay)
        return
    delta = abs(end_deg - start_deg)
    steps = max(1, (delta + step - 1) // step)
    for i in range(1, steps + 1):
        ang = start_deg + (end_deg - start_deg) * (i / float(steps))
        kit.servo[ch].angle = int(round(ang))
        time.sleep(delay)


def parse_args():
    parser = argparse.ArgumentParser(description="Безопасный тест 18 сервоприводов (0x40 и 0x60).")
    parser.add_argument(
        "--step",
        action="store_true",
        help="Пошаговый режим: ждать Enter перед каждым сервоприводом (s + Enter = пропустить).",
    )
    parser.add_argument(
        "--joint",
        choices=["all", "coxa", "femur", "foot"],
        default="all",
        help="Фильтр по типу сустава (по умолчанию all).",
    )
    parser.add_argument(
        "--board",
        choices=["0x40", "0x60", "all"],
        default="all",
        help="Фильтр по адресу PCA9685 (по умолчанию all).",
    )
    parser.add_argument(
        "--ch",
        type=int,
        default=None,
        help="Проверить только один номер канала (например, 5).",
    )
    parser.add_argument(
        "--amp",
        type=int,
        default=None,
        help="Амплитуда качания в градусах (по умолчанию 15° вокруг нейтрали).",
    )
    parser.add_argument(
        "--zero",
        action="store_true",
        help="Выставить выбранные сервы в нейтраль (coxa=45°, femur/foot=90°) для сборки.",
    )
    parser.add_argument(
        "--hold",
        type=float,
        default=8.0,
        help="Сколько секунд удерживать нейтраль в режиме --zero перед снятием ШИМ (по умолч. 8с).",
    )
    return parser.parse_args()


def build_targets(args):
    targets = []
    for addr, group_name, joints in BOARD_LAYOUT:
        if args.board != "all" and hex(addr) != args.board:
            continue
        for ch, joint_name in joints:
            if args.joint != "all" and joint_name != args.joint:
                continue
            if args.ch is not None and ch != args.ch:
                continue
            targets.append((addr, group_name, ch, joint_name))
    return targets


def main():
    args = parse_args()
    targets = build_targets(args)
    if not targets:
        print("⚠️ Под выбранный фильтр не попало ни одного сервопривода.")
        return

    needed_addrs = sorted(set(t[0] for t in targets))
    kits = {}
    for addr in needed_addrs:
        try:
            kit = ServoKit(channels=16, address=addr)
            for ch in ALL_CHANNELS:
                kit.servo[ch].set_pulse_width_range(500, 2500)
            kits[addr] = kit
            print(f"✅ Плата {hex(addr)} инициализирована.")
        except Exception as exc:
            print(f"❌ Ошибка инициализации платы {hex(addr)}: {exc}")
            kits[addr] = None

    active_kits = {k: v for k, v in kits.items() if v is not None}
    if not active_kits:
        print("❌ Ни одна из выбранных плат PCA9685 не отвечает.")
        sys.exit(1)

    release_board_channels(active_kits)

    try:
        if args.zero:
            print(
                f"\n🔧 Выставляю {len(targets)} серв(ов) в сборочную нейтраль "
                "(coxa=45°, femur=90°, foot=90°)..."
            )
            for idx, (addr, group_name, ch, joint_name) in enumerate(targets, 1):
                kit = kits.get(addr)
                if kit is None:
                    continue
                neutral = JOINT_PROFILE[joint_name]["neutral"]
                print(f"  [{idx:2d}/{len(targets)}] {hex(addr)} ch={ch:2d} ({joint_name:5s}) -> {neutral}°")
                kit.servo[ch].angle = neutral
                time.sleep(0.08)
            print(f"⏳ Удерживаю {args.hold:.1f} сек (можно накидывать качалки). Ctrl+C для выхода.")
            time.sleep(max(0.5, args.hold))
            return

        print(f"\n🚀 Начинаю поочерёдную проверку {len(targets)} сервоприводов (1 серв за раз).")
        print("   Coxa: центр 45° | Femur/Foot: центр 90°. Для экстренной остановки: Ctrl+C.\n")

        for idx, (addr, group_name, ch, joint_name) in enumerate(targets, 1):
            kit = kits.get(addr)
            if kit is None:
                print(f"  [{idx:2d}/{len(targets)}] {hex(addr)} ch={ch:2d} ({joint_name}) — пропуск (плата недоступна)")
                continue

            prof = JOINT_PROFILE[joint_name]
            neutral = prof["neutral"]
            amp = prof["amp"] if args.amp is None else max(3, min(25, args.amp))
            a_plus = clamp_angle(joint_name, neutral + amp)
            a_minus = clamp_angle(joint_name, neutral - amp)

            label = f"[{idx:2d}/{len(targets)}] {hex(addr)} ch={ch:2d} | {joint_name:5s} ({group_name})"
            if args.step:
                cmd = input(f"▶ Следующий: {label} — [Enter]=пуск, [s]=пропуск, [q]=выход: ").strip().lower()
                if cmd == "q":
                    print("🛑 Выход по команде пользователя.")
                    break
                if cmd == "s":
                    print(f"   ⏭️ Пропущен {hex(addr)} ch={ch}")
                    continue

            print(f"{label} : {neutral}° -> {a_plus}° -> {a_minus}° -> {neutral}°", flush=True)
            kit.servo[ch].angle = neutral
            time.sleep(0.18)
            smooth_sweep(kit, ch, neutral, a_plus)
            time.sleep(0.12)
            smooth_sweep(kit, ch, a_plus, a_minus)
            time.sleep(0.12)
            smooth_sweep(kit, ch, a_minus, neutral)
            time.sleep(0.12)

            # Сразу снимаем ШИМ с проверенного сервопривода, чтобы не грелся и не тянул ток
            kit.servo[ch].angle = None
            time.sleep(0.30)

        print("\n✅ Проверка завершена.")
    except KeyboardInterrupt:
        print("\n🛑 Остановлено пользователем (Ctrl+C).")
    finally:
        release_board_channels(active_kits)
        print("🔌 ШИМ снят со всех 18 каналов на платах 0x40 и 0x60.")


if __name__ == "__main__":
    main()

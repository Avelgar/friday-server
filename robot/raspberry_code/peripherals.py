# -*- coding: utf-8 -*-
import os
import time
import subprocess
import threading
import base64
import io

os.environ['PYGAME_HIDE_SUPPORT_PROMPT'] = "1"
os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
os.environ.setdefault('SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS', '1')
os.environ.setdefault('JACK_NO_START_SERVER', '1')
import pygame

try:
    from adafruit_servokit import ServoKit
except ImportError:
    ServoKit = None


# =========================================================================
# ПОЛНАЯ КАРТА 18 СЕРВОПРИВОДОВ ГЕКСАПОДА (2x PCA9685: 0x40 и 0x60)
# =========================================================================
# Каналы 0, 4, 12 -> coxa  | Каналы 1, 5, 13 -> femur | Каналы 2, 6, 14 -> foot
HEXAPOD_SERVO_MAP = {
    0x40: {
        "group_1": {"coxa": 0, "femur": 1, "foot": 2},
        "group_2": {"coxa": 4, "femur": 5, "foot": 6},
        "group_3": {"coxa": 12, "femur": 13, "foot": 14},
    },
    0x60: {
        "group_4": {"coxa": 0, "femur": 1, "foot": 2},
        "group_5": {"coxa": 4, "femur": 5, "foot": 6},
        "group_6": {"coxa": 12, "femur": 13, "foot": 14},
    },
}


# =========================================================================
# КОНФИГУРАЦИЯ БЕЗОПАСНОГО ТЕСТА ОДНОЙ ЛАПЫ (PCA9685)
# =========================================================================
# На выбранной плате PCA9685 подключены 3 сервопривода одной ноги:
#   индекс 0 (ch 0) -> coxa  (поворот в корпусе)
#   индекс 1 (ch 1) -> femur (бедро / подъем)
#   индекс 2 (ch 2) -> tibia (голень / стопа)
LEG_PCA_ADDRESS = 0x40
LEG_CHANNELS = (0, 1, 2)

# Стартовые углы при включении Raspberry Pi:
#   Серв 0 (coxa) встаёт в 45°.
#   Серв 1 (femur) и Серв 2 (tibia) — в безопасную середину 90° (подберите точные углы
#   стиками Xbox и нажмите X на геймпаде, затем впишите сюда).
LEG_INIT_ANGLES = [45, 90, 90]

# Насколько отклоняется нога при одном цикле "согнуть и разогнуть" (от LEG_INIT_ANGLES)
# Если сгибается в другую сторону — поменяйте знак (+ / -) у нужного сустава.
LEG_FLEX_DELTAS = [0, 22, -25]

# Жёсткие программные ограничения углов (защита от удара в упоры и сгорания MG90S)
LEG_ANGLE_LIMITS = [
    (15, 75),   # ch 0: coxa (центр 45° ± 30°)
    (40, 140),  # ch 1: femur
    (40, 140),  # ch 2: tibia / foot
]

# Скорость плавного хода серв (быстрый отклик без рывков; MG90S ~0.10с / 60°)
SMOOTH_STEP_DEG = 4
SMOOTH_DELAY_SEC = 0.008


# =========================================================================
# КОНТРОЛЛЕР ВСЕХ 18 СЕРВОПРИВОДОВ (2x PCA9685: 0x40 и 0x60)
# =========================================================================
class RobotController:
    def __init__(self):
        self.available = False
        self.lock = threading.Lock()
        self._motion_lock = threading.Lock()
        self.pca1 = None      # 0x40
        self.pca2 = None      # 0x60
        self.boards = {}      # {0x40: ServoKit, 0x60: ServoKit}
        self.all_legs = []    # [[(kit, coxa_ch), (kit, femur_ch), (kit, foot_ch)], ...] для 6 ног
        self.leg_servos = []  # [(kit, channel), ...] первая нога (0x40 ch 0,1,2) для ручного теста
        self.servos = []      # Все 18 (kit, channel)
        self.leg_angles = []  # [[45, 90, 90], ...] текущие углы каждой ноги
        self.leg_float_angles = []
        self.current_angles = list(LEG_INIT_ANGLES)
        self._float_angles = [float(a) for a in LEG_INIT_ANGLES]
        self._stop_motion_flag = False

        if ServoKit is None:
            print("⚠️ Библиотека adafruit_servokit не установлена. Моторы отключены.")
            return

        print("🤖 Инициализация 2x PCA9685 (выравнивание всех 18 сервоприводов при старте)...")

        for addr in (0x40, 0x60):
            try:
                kit = ServoKit(channels=16, address=addr)
                self.boards[addr] = kit
                if addr == 0x40:
                    self.pca1 = kit
                else:
                    self.pca2 = kit

                for group_name, mapping in HEXAPOD_SERVO_MAP[addr].items():
                    channels = (mapping["coxa"], mapping["femur"], mapping["foot"])
                    leg_triplet = []
                    for ch in channels:
                        kit.servo[ch].set_pulse_width_range(500, 2500)
                        leg_triplet.append((kit, ch))
                        self.servos.append((kit, ch))
                    self.all_legs.append(leg_triplet)
                    self.leg_angles.append(list(LEG_INIT_ANGLES))
                    self.leg_float_angles.append([float(a) for a in LEG_INIT_ANGLES])

                print(f"✅ Плата {hex(addr)} подключена (9 каналов: 0,1,2 | 4,5,6 | 12,13,14).")
            except Exception as e:
                print(f"❌ Ошибка подключения платы PCA9685 ({hex(addr)}): {e}")

        if self.all_legs:
            self.leg_servos = self.all_legs[0]
            self.available = True
            self._init_safe_startup_pose()
        else:
            print("❌ Платы PCA9685 не обнаружены. Проверьте I2C и питание.")

    @staticmethod
    def clamp_joint(joint_idx, angle):
        """Ограничивает угол безопасными механическими пределами конкретного сустава"""
        lo, hi = LEG_ANGLE_LIMITS[joint_idx]
        return max(lo, min(hi, int(round(angle))))

    def _write_leg_joint(self, leg_idx, joint_idx, angle, update_float=True):
        if not self.available or leg_idx < 0 or leg_idx >= len(self.all_legs):
            return
        if joint_idx < 0 or joint_idx >= 3:
            return
        safe_ang = self.clamp_joint(joint_idx, angle)
        kit, ch = self.all_legs[leg_idx][joint_idx]
        try:
            kit.servo[ch].angle = safe_ang
            self.leg_angles[leg_idx][joint_idx] = safe_ang
            if update_float and leg_idx < len(self.leg_float_angles):
                self.leg_float_angles[leg_idx][joint_idx] = float(safe_ang)
            if leg_idx == 0:
                self.current_angles[joint_idx] = safe_ang
                if update_float:
                    self._float_angles[joint_idx] = float(safe_ang)
        except Exception as e:
            print(f"⚠️ Ошибка записи на ногу #{leg_idx}, сустав #{joint_idx} (ch={ch}): {e}")

    def _write_joint(self, joint_idx, angle, update_float=True):
        self._write_leg_joint(0, joint_idx, angle, update_float=update_float)

    def _init_safe_startup_pose(self):
        """Плавное поочерёдное выравнивание всех 18 серв при включении Raspberry Pi"""
        with self.lock:
            for leg_idx in range(len(self.all_legs)):
                for joint_idx, init_ang in enumerate(LEG_INIT_ANGLES):
                    self._write_leg_joint(leg_idx, joint_idx, init_ang)
                    time.sleep(0.06)  # Разносим пусковые токи, чтобы не проседал DC-DC
        print(
            f"🦾 Все {len(self.servos)} серв выровнены при старте: "
            f"coxa={LEG_INIT_ANGLES[0]}°, femur={LEG_INIT_ANGLES[1]}°, foot={LEG_INIT_ANGLES[2]}° "
            "(удерживаются, можно крепить пластик; [Y] на геймпаде снимет ШИМ)."
        )

    def stop(self, release=True):
        """Экстренная остановка движения; при release=True снимает ШИМ со всех 18 серв"""
        self._stop_motion_flag = True
        if release:
            self.release_servos()
        print("🛑 Экстренный СТОП движения.")

    def release_servos(self):
        """Снимает удерживающий ШИМ-сигнал со всех 18 серв (убирает жужжание и нагрев)"""
        if not self.available:
            return
        with self.lock:
            for kit, ch in self.servos:
                try:
                    kit.servo[ch].angle = None
                except Exception:
                    pass
        print(f"🔌 ШИМ снят со всех {len(self.servos)} серв: моторы расслаблены и не греются.")

    def set_servo_angle(self, index, angle):
        """Безопасная установка угла для конкретного сустава 1-й ноги (0=coxa, 1=femur, 2=foot)"""
        if not self.available or index < 0 or index >= 3:
            return
        with self.lock:
            self._write_joint(index, angle)

    def nudge_joint(self, index, delta):
        """Плавное смещение одного сустава 1-й ноги от текущего угла на delta градусов"""
        if not self.available or index < 0 or index >= 3:
            return self.current_angles[0] if self.current_angles else 90
        with self.lock:
            lo, hi = LEG_ANGLE_LIMITS[index]
            next_val = max(float(lo), min(float(hi), self._float_angles[index] + float(delta)))
            self._float_angles[index] = next_val
            self._write_joint(index, next_val, update_float=False)
            return self.current_angles[index]

    def nudge_joint_group(self, joint_idx, delta, leg_idx=None):
        """Быстрое плавное смещение сустава (0=coxa, 1=femur, 2=foot) для всех 6 ног или 1 выбранной"""
        if not self.available or joint_idx < 0 or joint_idx >= 3:
            return []
        lo, hi = LEG_ANGLE_LIMITS[joint_idx]
        indices = range(len(self.all_legs)) if leg_idx is None else [leg_idx]
        with self.lock:
            for idx in indices:
                if 0 <= idx < len(self.all_legs):
                    cur_f = self.leg_float_angles[idx][joint_idx]
                    next_f = max(float(lo), min(float(hi), cur_f + float(delta)))
                    self.leg_float_angles[idx][joint_idx] = next_f
                    self._write_leg_joint(idx, joint_idx, next_f, update_float=False)
            return [leg[joint_idx] for leg in self.leg_angles]

    def nudge_coxa(self, delta, leg_idx=None):
        return self.nudge_joint_group(0, delta, leg_idx=leg_idx)

    def nudge_femur(self, delta, leg_idx=None):
        return self.nudge_joint_group(1, delta, leg_idx=leg_idx)

    def get_coxa_angles(self):
        return [leg[0] for leg in self.leg_angles]

    def get_femur_angles(self):
        return [leg[1] for leg in self.leg_angles]

    def set_leg_angles(self, coxa_deg, femur_deg, tibia_deg, leg_idx=0):
        """Мгновенная установка безопасных углов всех 3 серв указанной ноги"""
        if not self.available:
            return
        with self.lock:
            self._write_leg_joint(leg_idx, 0, coxa_deg)
            self._write_leg_joint(leg_idx, 1, femur_deg)
            self._write_leg_joint(leg_idx, 2, tibia_deg)

    def smooth_move_leg(self, target_angles, step=SMOOTH_STEP_DEG, delay=SMOOTH_DELAY_SEC, leg_idx=0):
        """Плавная синхронная интерполяция 3 суставов указанной ноги до целевых углов"""
        if not self.available or leg_idx < 0 or leg_idx >= len(self.all_legs):
            return
        targets = [self.clamp_joint(i, target_angles[i]) for i in range(3)]
        starts = list(self.leg_angles[leg_idx][:3])
        max_delta = max(abs(targets[i] - starts[i]) for i in range(3))
        if max_delta == 0:
            return

        steps_count = max(1, int((max_delta + step - 1) // step))
        for s in range(1, steps_count + 1):
            if self._stop_motion_flag:
                return
            t = s / float(steps_count)
            with self.lock:
                for i in range(3):
                    ang = starts[i] + (targets[i] - starts[i]) * t
                    self._write_leg_joint(leg_idx, i, ang)
            time.sleep(delay)

    def center_all(self):
        """Быстрый синхронный возврат всех 18 серв в исходную стартовую позу [45, 90, 90]"""
        if not self.available or not self.all_legs:
            return
        if not self._motion_lock.acquire(blocking=False):
            return
        try:
            self._stop_motion_flag = False
            print(f"⚙️ Быстрое выравнивание всех {len(self.servos)} серв в {LEG_INIT_ANGLES}...")
            targets = [self.clamp_joint(j, LEG_INIT_ANGLES[j]) for j in range(3)]
            starts = [list(leg[:3]) for leg in self.leg_angles]
            max_delta = max(
                abs(targets[j] - starts[i][j])
                for i in range(len(self.all_legs))
                for j in range(3)
            )
            if max_delta == 0:
                return
            steps_count = max(1, int((max_delta + SMOOTH_STEP_DEG - 1) // SMOOTH_STEP_DEG))
            for s in range(1, steps_count + 1):
                if self._stop_motion_flag:
                    return
                t = s / float(steps_count)
                with self.lock:
                    for i in range(len(self.all_legs)):
                        for j in range(3):
                            ang = starts[i][j] + (targets[j] - starts[i][j]) * t
                            self._write_leg_joint(i, j, ang)
                time.sleep(SMOOTH_DELAY_SEC)
        finally:
            self._motion_lock.release()

    def set_all_angles(self, angle):
        """Совместимость: безопасно сдвигает femur+foot 1-й ноги в пределах лимитов"""
        if not self.available:
            return
        self.set_leg_angles(LEG_INIT_ANGLES[0], angle, angle)

    def flex_and_extend_once(self):
        """Один плавный и безопасный цикл: согнуть 1-ю ногу и разогнуть обратно в исходную позу"""
        if not self.available:
            return
        if not self._motion_lock.acquire(blocking=False):
            print("⏳ Нога уже выполняет движение, команда пропущена.")
            return
        try:
            self._stop_motion_flag = False
            flex_pose = [
                self.clamp_joint(i, LEG_INIT_ANGLES[i] + LEG_FLEX_DELTAS[i])
                for i in range(3)
            ]
            print(f"🦾 Сгибаю ногу -> {flex_pose} и разгибаю -> {LEG_INIT_ANGLES}...")
            self.smooth_move_leg(flex_pose, step=2, delay=0.015)
            if self._stop_motion_flag:
                return
            time.sleep(0.18)
            if self._stop_motion_flag:
                return
            self.smooth_move_leg(LEG_INIT_ANGLES, step=2, delay=0.015)
            print("✅ Цикл сгибания/разгибания завершён.")
        except Exception as e:
            print(f"❌ Ошибка при сгибании ноги: {e}")
        finally:
            self._motion_lock.release()

    def pull_step_once(self):
        """Один гребковый шаг 1-й ногой: поднять -> вынести вперёд -> опустить -> подтянуть корпус"""
        if not self.available:
            return
        if not self._motion_lock.acquire(blocking=False):
            return
        try:
            self._stop_motion_flag = False
            c0, f0, t0 = LEG_INIT_ANGLES
            lift_pose = [c0, f0 + 20, t0 - 20]
            reach_pose = [c0 + 22, f0 + 20, t0 - 20]
            plant_pose = [c0 + 22, f0, t0]
            pull_pose = [c0 - 15, f0, t0]

            print("🦾 Выполняю 1 гребковый цикл подтягивания...")
            for pose in (lift_pose, reach_pose, plant_pose, pull_pose, LEG_INIT_ANGLES):
                if self._stop_motion_flag:
                    break
                self.smooth_move_leg(pose, step=2, delay=0.014)
                time.sleep(0.08)
        finally:
            self._motion_lock.release()

    def swing_coxa_once(self, amplitude=15, leg_idx=None):
        """Плавное горизонтальное качание всех 6 coxa (или выбранной ноги) туда-сюда вокруг 45°"""
        if not self.available:
            return
        if not self._motion_lock.acquire(blocking=False):
            return
        try:
            self._stop_motion_flag = False
            c0 = LEG_INIT_ANGLES[0]
            indices = list(range(len(self.all_legs))) if leg_idx is None else [leg_idx]
            waypoints = (
                self.clamp_joint(0, c0 - amplitude),
                self.clamp_joint(0, c0 + amplitude),
                c0,
            )
            for target_c in waypoints:
                if self._stop_motion_flag:
                    break
                starts = [self.leg_angles[i][0] for i in indices]
                max_delta = max(abs(target_c - s) for s in starts) if starts else 0
                if max_delta == 0:
                    continue
                steps_count = max(1, int((max_delta + SMOOTH_STEP_DEG - 1) // SMOOTH_STEP_DEG))
                for s in range(1, steps_count + 1):
                    if self._stop_motion_flag:
                        return
                    t = s / float(steps_count)
                    with self.lock:
                        for pos, i in enumerate(indices):
                            ang = starts[pos] + (target_c - starts[pos]) * t
                            self._write_leg_joint(i, 0, ang)
                    time.sleep(SMOOTH_DELAY_SEC)
                time.sleep(0.12)
        finally:
            self._motion_lock.release()

    # Все команды движения от ИИ / джойстика вызывают безопасный цикл сгибания/разгибания
    def move_forward(self, steps=1):
        self.flex_and_extend_once()

    def move_backward(self, steps=1):
        self.flex_and_extend_once()

    def turn_left(self, steps=1):
        self.flex_and_extend_once()

    def turn_right(self, steps=1):
        self.flex_and_extend_once()

    def dance(self, cycles=1):
        self.flex_and_extend_once()


# =========================================================================
# КОНТРОЛЛЕР XBOX ДЖОЙСТИКА (УПРАВЛЕНИЕ ВСЕМИ 6 COXA)
# =========================================================================
class JoystickController:
    """
    Автономный контроллер Xbox геймпада для плавного управления всеми 6 coxa (или одной по выбору).
    """
    def __init__(self, robot_controller):
        self.robot = robot_controller
        self.running = False
        self.thread = None
        self.joystick = None
        self.last_action_time = 0
        self.last_analog_time = 0
        self.deadzone = 0.25
        self.selected_leg = None  # None = все 6 coxa сразу, 0..5 = конкретная нога

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False

    def _selected_label(self):
        if self.selected_leg is None:
            return "ВСЕ 6 COXA"
        return f"Нога #{self.selected_leg + 1}"

    def _worker(self):
        os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
        os.environ.setdefault('SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS', '1')
        try:
            pygame.display.init()
            pygame.display.set_mode((1, 1))
            pygame.joystick.init()
        except Exception as e:
            print(f"❌ Ошибка инициализации подсистемы джойстика Pygame: {e}")
            return

        print("🎮 Служба Xbox джойстика активна (управление всеми 6 coxa).")
        print("🎮 Ожидание подключения USB-приемника / включения геймпада...")
        last_wait_log = 0

        while self.running:
            try:
                pygame.event.pump()
                count = pygame.joystick.get_count()

                if count == 0:
                    if self.joystick is not None:
                        print("⚠️ Xbox геймпад отключен или перешел в спящий режим.")
                        try:
                            self.joystick.quit()
                        except Exception:
                            pass
                        self.joystick = None
                    now_wait = time.time()
                    if now_wait - last_wait_log > 15:
                        last_wait_log = now_wait
                        has_js0 = os.path.exists('/dev/input/js0')
                        if has_js0:
                            print("⚠️ /dev/input/js0 найден, но Pygame вернул count=0 (переинициализация joystick)...")
                            try:
                                pygame.joystick.quit()
                                pygame.joystick.init()
                            except Exception as je:
                                print(f"⚠️ Ошибка переинициализации joystick: {je}")
                        else:
                            print("⏳ Жду геймпад: /dev/input/js0 отсутствует (геймпад не спарен со свистком или не загружен xpad).")
                    time.sleep(1.0)
                    continue

                if self.joystick is None:
                    try:
                        self.joystick = pygame.joystick.Joystick(0)
                        self.joystick.init()
                        name = self.joystick.get_name()
                        print("\n" + "=" * 56)
                        print(f"🎮 XBOX ДЖОЙСТИК ПОДКЛЮЧЕН: {name}")
                        print("🎮 Управление всеми 6 ногами (0x40 и 0x60: ch 0..2, 4..6, 12..14):")
                        print("   🕹️ Левый стик (влево/вправо): Поворот всех 6 coxa (15°..75°)")
                        print("   🕹️ Правый стик (вверх/вниз):  Подъём/опускание всех 6 femur (40°..140°)")
                        print("   ➕ D-Pad Влево / Вправо:     Шаг coxa (-15° / +15°)")
                        print("   ➕ D-Pad Вверх / Вниз:       Быстро покачать coxa (30° ↔ 60°)")
                        print("   🔘 LB / RB:                  Выбрать ВСЕ 6 или Ногу #1..#6")
                        print("   🟢 A: Быстро вернуть все 18 серв в [45, 90, 90]")
                        print("   🔴 B: Быстро покачать coxa (30° ↔ 60°)")
                        print("   🔵 X: Показать текущие углы coxa и femur")
                        print("   🟡 Y: Снять ШИМ со всех 18 серв (расслабить)")
                        print("   🛑 Back / Start: Экстренный СТОП + отключение ШИМ")
                        print("=" * 56 + "\n")
                    except Exception as e:
                        print(f"⚠️ Ошибка захвата геймпада: {e}")
                        self.joystick = None
                        time.sleep(1.0)
                        continue

                now = time.time()
                num_legs = len(self.robot.all_legs)

                # Обработка кнопок и крестовины (D-Pad)
                for event in pygame.event.get():
                    if event.type == pygame.JOYBUTTONDOWN:
                        btn = event.button
                        if btn == 0:  # A
                            print("🎮 [A] -> Возврат всех 18 серв в исходную позу [45, 90, 90]")
                            threading.Thread(target=self.robot.center_all, daemon=True).start()
                        elif btn == 1:  # B
                            print(f"🎮 [B] -> Плавное качание coxa ({self._selected_label()})")
                            threading.Thread(
                                target=lambda idx=self.selected_leg: self.robot.swing_coxa_once(15, leg_idx=idx),
                                daemon=True,
                            ).start()
                        elif btn == 2:  # X
                            coxa_angs = self.robot.get_coxa_angles()
                            femur_angs = self.robot.get_femur_angles()
                            print(f"📐 [КАЛИБРОВКА] ({self._selected_label()}) coxa={coxa_angs} | femur={femur_angs}")
                        elif btn == 3:  # Y
                            print("🎮 [Y] -> Расслабить все 18 серв (снять ШИМ)")
                            self.robot.release_servos()
                        elif btn == 4:  # LB
                            if num_legs > 0:
                                if self.selected_leg is None:
                                    self.selected_leg = num_legs - 1
                                elif self.selected_leg == 0:
                                    self.selected_leg = None
                                else:
                                    self.selected_leg -= 1
                            print(f"🎯 [LB] Активный выбор: {self._selected_label()}")
                        elif btn == 5:  # RB
                            if num_legs > 0:
                                if self.selected_leg is None:
                                    self.selected_leg = 0
                                elif self.selected_leg >= num_legs - 1:
                                    self.selected_leg = None
                                else:
                                    self.selected_leg += 1
                            print(f"🎯 [RB] Активный выбор: {self._selected_label()}")
                        elif btn in [6, 7]:  # Back / Start
                            print("🎮 [Back/Start] -> Экстренный СТОП и снятие ШИМ")
                            self.robot.stop(release=True)

                    elif event.type == pygame.JOYHATMOTION:
                        hat_x, hat_y = event.value
                        if hat_y != 0 and (now - self.last_action_time > 0.25):
                            self.last_action_time = now
                            print(f"🎮 [D-Pad] -> Плавное качание coxa ({self._selected_label()})")
                            threading.Thread(
                                target=lambda idx=self.selected_leg: self.robot.swing_coxa_once(15, leg_idx=idx),
                                daemon=True,
                            ).start()
                        elif hat_x != 0:
                            angs = self.robot.nudge_coxa(hat_x * 15, leg_idx=self.selected_leg)
                            print(f"🎮 [D-Pad] coxa ({self._selected_label()}) -> {angs}")

                # Быстрое инкрементальное управление стиками: левый (влево/вправо)=coxa, правый (вверх/вниз)=femur
                num_axes = self.joystick.get_numaxes()
                if now - self.last_analog_time > 0.025:
                    self.last_analog_time = now
                    moved_parts = []
                    if num_axes >= 1:
                        lx = self.joystick.get_axis(0)
                        if abs(lx) > self.deadzone:
                            c_angs = self.robot.nudge_coxa(lx * 5.5, leg_idx=self.selected_leg)
                            moved_parts.append(f"coxa={c_angs}")
                    ry_axis = 4 if num_axes >= 5 else (3 if num_axes >= 4 else None)
                    if ry_axis is not None:
                        ry = self.joystick.get_axis(ry_axis)
                        if abs(ry) > self.deadzone:
                            f_angs = self.robot.nudge_femur(-ry * 6.0, leg_idx=self.selected_leg)
                            moved_parts.append(f"femur={f_angs}")
                    if moved_parts:
                        print(f"🕹️ ({self._selected_label()}) " + " | ".join(moved_parts))

                time.sleep(0.012)

            except Exception as e:
                print(f"⚠️ Ошибка в потоке Xbox джойстика: {e}")
                time.sleep(1.0)


# =========================================================================
# МУЗЫКАЛЬНЫЙ ПЛЕЕР
# =========================================================================
class MusicPlayer:
    def __init__(self, folder):
        self.folder = folder
        self.files = []
        self.current_index = 0
        self.is_playing = False
        self.volume = 1.0
        try:
            pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=4096)
            print("🎵 Музыкальный плеер инициализирован")
        except Exception:
            pass
        self.update_playlist()

    def update_playlist(self):
        if not os.path.exists(self.folder):
            try:
                os.makedirs(self.folder)
            except Exception:
                pass
        self.files = [f for f in os.listdir(self.folder) if f.lower().endswith('.mp3')]
        self.files.sort()

    def play(self, index=None):
        if not self.files:
            return
        if index is not None:
            self.current_index = index
        if self.current_index >= len(self.files):
            self.current_index = 0
        if self.current_index < 0:
            self.current_index = len(self.files) - 1

        attempts = 0
        total = len(self.files)
        while attempts < total:
            track_path = os.path.join(self.folder, self.files[self.current_index])
            try:
                pygame.mixer.music.load(track_path)
                pygame.mixer.music.set_volume(self.volume)
                pygame.mixer.music.play()
                self.is_playing = True
                print(f"▶️ Играет: {self.files[self.current_index]}")
                return
            except Exception:
                self.current_index = (self.current_index + 1) % total
                attempts += 1
        self.is_playing = False

    def stop(self):
        try:
            pygame.mixer.music.stop()
        except Exception:
            pass
        self.is_playing = False

    def next_track(self):
        self.current_index += 1
        self.play()

    def prev_track(self):
        self.current_index -= 1
        self.play()

    def set_volume(self, val):
        self.volume = max(0.0, min(1.0, float(val)))
        if self.is_playing:
            try:
                pygame.mixer.music.set_volume(self.volume)
            except Exception:
                pass

    def set_volume_low(self):
        if self.is_playing:
            try:
                pygame.mixer.music.set_volume(max(0.0, self.volume * 0.2))
            except Exception:
                pass

    def set_volume_high(self):
        if self.is_playing:
            try:
                pygame.mixer.music.set_volume(self.volume)
            except Exception:
                pass


# =========================================================================
# МЕНЕДЖЕР КАМЕРЫ НА PICAMERA2 (ОФИЦИАЛЬНЫЙ СТАНДАРТ RASPBERRY PI)
# =========================================================================
class CameraManager:
    def __init__(self):
        self.picam2 = None
        self.lock = threading.Lock()
        self._init_camera()

    def _init_camera(self):
        print("📷 Инициализация камеры через Picamera2 (Unicam)...")
        try:
            from picamera2 import Picamera2
            self.picam2 = Picamera2()
            config = self.picam2.create_preview_configuration(main={"size": (640, 480)})
            self.picam2.configure(config)
            self.picam2.start()
            time.sleep(0.5)
            print("✅ Камера (Picamera2) успешно запущена и готова к съемке!")
        except Exception as e:
            print(f"❌ Ошибка инициализации Picamera2: {e}")
            self.picam2 = None

    def capture_base64(self):
        """Мгновенно захватывает 1 кадр в формате JPEG через GPU"""
        if not self.picam2:
            return None
        with self.lock:
            try:
                stream = io.BytesIO()
                self.picam2.capture_file(stream, format="jpeg")
                return base64.b64encode(stream.getvalue()).decode('utf-8')
            except Exception as ex:
                print(f"❌ Ошибка захвата кадра: {ex}")
                return None

    def stop(self):
        if self.picam2:
            try:
                self.picam2.stop()
                self.picam2.close()
            except Exception:
                pass
            self.picam2 = None

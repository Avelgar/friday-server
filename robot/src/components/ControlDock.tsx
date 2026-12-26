import React, { useState } from 'react';
import {
  ChevronDown,
  ChevronUp,
  Layers,
  Pause,
  Play,
  SkipForward,
} from 'lucide-react';
import {
  FramePhysicsSummary,
  GaitType,
  LEG_CONFIGS,
  LegId,
  MoveDirection,
  SimulationParams,
} from '../simulation/hexapodPhysics';

export type DockTab = 'gait' | 'physics' | 'assembly';

interface ControlDockProps {
  params: SimulationParams;
  onChangeParams: (patch: Partial<SimulationParams>) => void;
  physics: FramePhysicsSummary | null;
  selectedLeg: LegId;
  onSelectLeg: (leg: LegId) => void;
  onStepFrame: () => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
}

const GAIT_OPTIONS: { id: GaitType; label: string; hint: string }[] = [
  { id: 'tripod', label: 'Tripod', hint: '3 в опоре' },
  { id: 'ripple', label: 'Ripple', hint: '4 в опоре' },
  { id: 'wave', label: 'Wave', hint: '5 в опоре' },
  { id: 'static', label: 'Статика', hint: '6 в опоре' },
];

const DIR_OPTIONS: { id: MoveDirection; label: string }[] = [
  { id: 'forward', label: 'Вперёд' },
  { id: 'backward', label: 'Назад' },
  { id: 'turnLeft', label: 'Влево' },
  { id: 'turnRight', label: 'Вправо' },
  { id: 'idle', label: 'Стоп' },
];

export const ControlDock: React.FC<ControlDockProps> = ({
  params,
  onChangeParams,
  physics,
  selectedLeg,
  onSelectLeg,
  onStepFrame,
  collapsed,
  onToggleCollapse,
}) => {
  const [activeTab, setActiveTab] = useState<DockTab>('gait');

  const selState = physics?.legs[selectedLeg];
  const workingLimit = physics?.workingLimitKgCm ?? (params.servoVoltage === 6 ? 1.4 : 1.1);
  const stallLimit = physics?.stallLimitKgCm ?? (params.servoVoltage === 6 ? 2.1 : 1.8);
  const maxTorque = physics?.maxFemurTorqueKgCm ?? 0;

  const overallStatus =
    maxTorque > stallLimit
      ? 'Критическая перегрузка (срыв сервы)'
      : maxTorque > workingLimit
        ? 'Выше рабочего предела (греется)'
        : 'Уверенная работа с запасом';

  const overallColorClass =
    maxTorque > stallLimit
      ? 'text-red-400'
      : maxTorque > workingLimit
        ? 'text-amber-400'
        : 'text-emerald-400';

  return (
    <div
      className={`fixed bottom-4 left-1/2 -translate-x-1/2 z-20 w-[min(980px,95vw)] transition-transform duration-200 ease-out ${
        collapsed ? 'translate-y-[calc(100%-36px)]' : 'translate-y-0'
      }`}
    >
      {/* Top Collapse Toggle Strip */}
      <div className="flex items-center justify-center">
        <button
          type="button"
          onClick={onToggleCollapse}
          className="flex items-center gap-2 px-4 py-1.5 text-xs font-medium text-slate-300 bg-[#111927] hover:bg-[#182336] border border-b-0 border-slate-700/80 rounded-t-lg transition-colors whitespace-nowrap shrink-0 cursor-pointer"
        >
          {collapsed ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
          <span>{collapsed ? 'Показать панель (H)' : 'Скрыть панель (H)'}</span>
        </button>
      </div>

      {/* Main Dock Container */}
      <div className="bg-[#101826]/95 border border-slate-700/80 rounded-xl shadow-2xl overflow-hidden">
        {/* Header Row inside Dock: Tabs + Live Peak Summary */}
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 border-b border-slate-800/90">
          <div className="flex items-center gap-1 bg-[#0b1018] p-1 rounded-lg border border-slate-800">
            <button
              type="button"
              onClick={() => setActiveTab('gait')}
              className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                activeTab === 'gait'
                  ? 'bg-amber-500 text-slate-950'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              Походка и стойка
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('physics')}
              className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                activeTab === 'physics'
                  ? 'bg-amber-500 text-slate-950'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              Физика и момент (6 лап)
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('assembly')}
              className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                activeTab === 'assembly'
                  ? 'bg-amber-500 text-slate-950'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              Сборка и векторы
            </button>
          </div>

          {/* Unboxed Typographic Telemetry Strip */}
          <div className="flex items-center gap-3 text-xs text-slate-300">
            <span>
              Пик femur:{' '}
              <strong className={`font-mono-num ${overallColorClass}`}>
                {maxTorque.toFixed(2)} кг·см
              </strong>
            </span>
            <span className="text-slate-600" aria-hidden="true">
              ·
            </span>
            <span>
              Плечо L_гор:{' '}
              <strong className="font-mono-num text-cyan-300">
                {(physics?.avgLeverCm ?? params.stanceReachMm / 10).toFixed(2)} см
              </strong>
            </span>
            <span className="hidden sm:inline text-slate-600" aria-hidden="true">
              ·
            </span>
            <span className={`hidden sm:inline font-medium ${overallColorClass}`}>
              {overallStatus}
            </span>
          </div>
        </div>

        {/* Tab Body */}
        <div className="p-4">
          {activeTab === 'gait' && (
            <div className="grid grid-cols-1 md:grid-cols-12 gap-4 items-start">
              {/* Gait Selector & Playback */}
              <div className="md:col-span-6 space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-slate-400">Режим походки</span>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => onChangeParams({ playing: !params.playing })}
                      className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-slate-800 hover:bg-slate-700 text-slate-100 border border-slate-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      {params.playing ? (
                        <>
                          <Pause className="w-3.5 h-3.5 text-amber-400" />
                          <span>Пауза</span>
                        </>
                      ) : (
                        <>
                          <Play className="w-3.5 h-3.5 text-emerald-400" />
                          <span>Старт</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        if (params.playing) onChangeParams({ playing: false });
                        onStepFrame();
                      }}
                      title="Сдвинуть походку на 1/12 цикла"
                      className="flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium rounded-md bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      <SkipForward className="w-3.5 h-3.5" />
                      <span>Шаг</span>
                    </button>
                  </div>
                </div>

                <div className="grid grid-cols-4 gap-1.5">
                  {GAIT_OPTIONS.map((g) => {
                    const active = params.gait === g.id;
                    return (
                      <button
                        key={g.id}
                        type="button"
                        onClick={() => onChangeParams({ gait: g.id })}
                        className={`flex flex-col items-start px-2.5 py-2 rounded-lg border text-left transition-colors cursor-pointer ${
                          active
                            ? 'bg-amber-500/15 border-amber-500/70 text-amber-200'
                            : 'bg-[#0b1018] border-slate-800 text-slate-300 hover:border-slate-700'
                        }`}
                      >
                        <span className="text-xs font-semibold whitespace-nowrap">{g.label}</span>
                        <span className="text-[11px] text-slate-400 whitespace-nowrap">
                          {g.hint}
                        </span>
                      </button>
                    );
                  })}
                </div>

                <div className="flex items-center gap-1.5 flex-wrap">
                  {DIR_OPTIONS.map((d) => {
                    const active = params.direction === d.id;
                    return (
                      <button
                        key={d.id}
                        type="button"
                        onClick={() => onChangeParams({ direction: d.id })}
                        className={`px-3 py-1.5 text-xs font-medium rounded-md border transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                          active
                            ? 'bg-slate-200 text-slate-950 border-slate-200'
                            : 'bg-[#0b1018] text-slate-300 border-slate-800 hover:border-slate-700'
                        }`}
                      >
                        {d.label}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Stance Geometry Sliders */}
              <div className="md:col-span-6 grid grid-cols-1 sm:grid-cols-2 gap-x-5 gap-y-3">
                <div className="sm:col-span-2">
                  <div className="flex items-center justify-between text-xs mb-1.5">
                    <span className="text-slate-300 font-medium">
                      Вылет лапы L_гор (ось femur → носок)
                    </span>
                    <span className="font-mono-num text-cyan-300 font-semibold">
                      {params.stanceReachMm} мм ({(params.stanceReachMm / 10).toFixed(1)} см)
                    </span>
                  </div>
                  <input
                    type="range"
                    min={26}
                    max={76}
                    step={1}
                    value={params.stanceReachMm}
                    onChange={(e) => onChangeParams({ stanceReachMm: Number(e.target.value) })}
                    className="lab-slider w-full"
                  />
                  <div className="flex justify-between text-[11px] text-slate-500 mt-1">
                    <button
                      type="button"
                      onClick={() => onChangeParams({ stanceReachMm: 32 })}
                      className="hover:text-slate-300 cursor-pointer"
                    >
                      Супер-комп (32 мм)
                    </button>
                    <button
                      type="button"
                      onClick={() => onChangeParams({ stanceReachMm: 43 })}
                      className="hover:text-slate-300 cursor-pointer"
                    >
                      Компакт (43 мм)
                    </button>
                    <button
                      type="button"
                      onClick={() => onChangeParams({ stanceReachMm: 62 })}
                      className="hover:text-slate-300 cursor-pointer"
                    >
                      Размашистая (62 мм)
                    </button>
                  </div>
                </div>

                <div>
                  <div className="flex items-center justify-between text-xs mb-1">
                    <span className="text-slate-400">Высота корпуса</span>
                    <span className="font-mono-num text-slate-200">{params.bodyHeightMm} мм</span>
                  </div>
                  <input
                    type="range"
                    min={24}
                    max={58}
                    step={1}
                    value={params.bodyHeightMm}
                    onChange={(e) => onChangeParams({ bodyHeightMm: Number(e.target.value) })}
                    className="lab-slider w-full"
                  />
                </div>

                <div>
                  <div className="flex items-center justify-between text-xs mb-1">
                    <span className="text-slate-400">Скорость шага</span>
                    <span className="font-mono-num text-slate-200">
                      {params.speedHz.toFixed(2)} Гц
                    </span>
                  </div>
                  <input
                    type="range"
                    min={0.2}
                    max={1.8}
                    step={0.05}
                    value={params.speedHz}
                    onChange={(e) => onChangeParams({ speedHz: Number(e.target.value) })}
                    className="lab-slider w-full"
                  />
                </div>
              </div>
            </div>
          )}

          {activeTab === 'physics' && (
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
              {/* 6-Leg Torque Table */}
              <div className="lg:col-span-7 space-y-1.5">
                <div className="flex items-center justify-between text-[11px] text-slate-400 px-2">
                  <span>Лапа (клик в 3D или тут)</span>
                  <div className="flex items-center gap-5 font-mono-num">
                    <span className="w-12 text-right">Опора</span>
                    <span className="w-14 text-right">L_гор</span>
                    <span className="w-24 text-right">τ femur</span>
                  </div>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
                  {LEG_CONFIGS.map((cfg) => {
                    const st = physics?.legs[cfg.id];
                    const isSel = cfg.id === selectedLeg;
                    const torque = st?.femurTorqueKgCm ?? 0;
                    const pct = Math.min(100, (torque / stallLimit) * 100);
                    const barColor =
                      st?.status === 'overload'
                        ? 'bg-red-500'
                        : st?.status === 'caution'
                          ? 'bg-amber-400'
                          : 'bg-emerald-400';

                    return (
                      <button
                        key={cfg.id}
                        type="button"
                        onClick={() => onSelectLeg(cfg.id)}
                        className={`flex flex-col gap-1 px-2.5 py-1.5 rounded-lg border text-left transition-colors cursor-pointer ${
                          isSel
                            ? 'bg-amber-500/10 border-amber-500/70'
                            : 'bg-[#0b1018] border-slate-800 hover:border-slate-700'
                        }`}
                      >
                        <div className="flex items-center justify-between text-xs w-full">
                          <span className="font-medium text-slate-200 whitespace-nowrap">
                            {cfg.id}{' '}
                            <span className="text-[11px] text-slate-400 font-normal">
                              {st?.inStance ? 'опора' : 'перенос'}
                            </span>
                          </span>
                          <div className="flex items-center gap-2.5 font-mono-num text-[11px]">
                            <span className="text-slate-400">
                              {st ? `${Math.round(st.groundReactionGrams)} г` : '—'}
                            </span>
                            <span className="text-cyan-300">
                              {st ? `${st.leverArmCm.toFixed(1)} см` : '—'}
                            </span>
                            <span
                              className={`font-semibold ${
                                st?.status === 'overload'
                                  ? 'text-red-400'
                                  : st?.status === 'caution'
                                    ? 'text-amber-300'
                                    : 'text-emerald-300'
                              }`}
                            >
                              {torque.toFixed(2)}
                            </span>
                          </div>
                        </div>
                        <div className="relative w-full h-1 bg-slate-800 rounded-full overflow-hidden">
                          <div
                            className={`h-full ${barColor} transition-all duration-75`}
                            style={{ width: `${pct}%` }}
                          />
                          {/* Marker for continuous safe working limit */}
                          <div
                            className="absolute top-0 bottom-0 w-px bg-white/70"
                            style={{ left: `${(workingLimit / stallLimit) * 100}%` }}
                          />
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Mass, CoM, Voltage & Live Formula */}
              <div className="lg:col-span-5 space-y-3">
                <div className="grid grid-cols-3 gap-2.5">
                  <div>
                    <div className="flex items-center justify-between text-xs mb-1">
                      <span className="text-slate-400">Масса</span>
                      <span className="font-mono-num text-slate-200">{params.massGrams} г</span>
                    </div>
                    <input
                      type="range"
                      min={750}
                      max={1400}
                      step={10}
                      value={params.massGrams}
                      onChange={(e) => onChangeParams({ massGrams: Number(e.target.value) })}
                      className="lab-slider w-full"
                    />
                  </div>

                  <div>
                    <div className="flex items-center justify-between text-xs mb-1">
                      <span className="text-slate-400">ЦТ X (вдоль)</span>
                      <span className="font-mono-num text-slate-200">
                        {params.comOffsetXMm > 0 ? `+${params.comOffsetXMm}` : params.comOffsetXMm} мм
                      </span>
                    </div>
                    <input
                      type="range"
                      min={-35}
                      max={35}
                      step={1}
                      value={params.comOffsetXMm}
                      onChange={(e) => onChangeParams({ comOffsetXMm: Number(e.target.value) })}
                      className="lab-slider w-full"
                    />
                  </div>

                  <div>
                    <div className="flex items-center justify-between text-xs mb-1">
                      <span className="text-slate-400">ЦТ Z (паз АКБ)</span>
                      <span className="font-mono-num text-cyan-300">
                        {params.comOffsetZMm > 0 ? `+${params.comOffsetZMm.toFixed(1)}` : params.comOffsetZMm.toFixed(1)} мм
                      </span>
                    </div>
                    <input
                      type="range"
                      min={-15}
                      max={15}
                      step={0.5}
                      value={params.comOffsetZMm}
                      onChange={(e) => onChangeParams({ comOffsetZMm: Number(e.target.value) })}
                      className="lab-slider w-full"
                    />
                  </div>
                </div>

                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs text-slate-400">Питание серв MG90S</span>
                  <div className="flex items-center gap-1 bg-[#0b1018] p-0.5 rounded-md border border-slate-800">
                    <button
                      type="button"
                      onClick={() => onChangeParams({ servoVoltage: 5 })}
                      className={`px-2.5 py-1 text-xs font-mono-num rounded transition-colors cursor-pointer ${
                        params.servoVoltage === 5
                          ? 'bg-slate-200 text-slate-950 font-semibold'
                          : 'text-slate-400 hover:text-white'
                      }`}
                    >
                      5.0 В (раб. 1.1)
                    </button>
                    <button
                      type="button"
                      onClick={() => onChangeParams({ servoVoltage: 6 })}
                      className={`px-2.5 py-1 text-xs font-mono-num rounded transition-colors cursor-pointer ${
                        params.servoVoltage === 6
                          ? 'bg-amber-500 text-slate-950 font-semibold'
                          : 'text-slate-400 hover:text-white'
                      }`}
                    >
                      6.0 В (раб. 1.4)
                    </button>
                  </div>
                </div>

                {selState && (
                  <div className="px-3 py-2 rounded-lg bg-[#0b1018] border border-slate-800 text-xs space-y-1">
                    <div className="flex items-center justify-between text-slate-300">
                      <span className="font-medium">
                        {selState.id} · {selState.label}
                      </span>
                      <span className="font-mono-num text-slate-400">{selState.boardLabel}</span>
                    </div>
                    <div className="font-mono-num text-[11px] text-cyan-300">
                      {selState.inStance
                        ? `τ_femur = ${(selState.groundReactionGrams / 1000).toFixed(3)} кг × ${selState.leverArmCm.toFixed(2)} см = ${selState.femurTorqueKgCm.toFixed(2)} кг·см`
                        : `Перенос: держит ногу (~54 г) · τ = ${selState.femurTorqueKgCm.toFixed(2)} кг·см`}
                    </div>
                    <div className="text-[11px] text-slate-400">
                      Диагональ корпуса (24.8 см) не входит в плечо: вес уходит в подшипник coxa, а
                      рычаг считается от оси femur до носка.
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          {activeTab === 'assembly' && (
            <div className="grid grid-cols-1 md:grid-cols-12 gap-4 items-center">
              <div className="md:col-span-5 space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <span className="flex items-center gap-1.5 text-slate-200 font-medium">
                    <Layers className="w-3.5 h-3.5 text-amber-400" />
                    Разборка корпуса v3 (Exploded View)
                  </span>
                  <span className="font-mono-num text-amber-400">
                    {Math.round(params.exploded * 100)}%
                  </span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={1}
                  step={0.01}
                  value={params.exploded}
                  onChange={(e) => onChangeParams({ exploded: Number(e.target.value) })}
                  className="lab-slider w-full"
                />
                <div className="text-[11px] text-slate-400">
                  Показывает 4 арки <span className="font-mono-num text-slate-300">body_pillar</span>,
                  зазор <span className="font-mono-num text-slate-300">37.6 мм</span> для{' '}
                  <span className="font-mono-num text-slate-300">coxa</span>, втулки{' '}
                  <span className="font-mono-num text-slate-300">spacer_7mm</span> /{' '}
                  <span className="font-mono-num text-slate-300">spacer_6mm</span> и электронику.
                </div>
              </div>

              <div className="md:col-span-7 grid grid-cols-2 sm:grid-cols-4 gap-2">
                <button
                  type="button"
                  onClick={() => onChangeParams({ showForceVectors: !params.showForceVectors })}
                  className={`px-3 py-2 text-xs font-medium rounded-lg border text-left transition-colors cursor-pointer ${
                    params.showForceVectors
                      ? 'bg-emerald-500/15 border-emerald-500/60 text-emerald-200'
                      : 'bg-[#0b1018] border-slate-800 text-slate-400'
                  }`}
                >
                  Векторы F_z
                </button>
                <button
                  type="button"
                  onClick={() => onChangeParams({ showLeverArms: !params.showLeverArms })}
                  className={`px-3 py-2 text-xs font-medium rounded-lg border text-left transition-colors cursor-pointer ${
                    params.showLeverArms
                      ? 'bg-cyan-500/15 border-cyan-500/60 text-cyan-200'
                      : 'bg-[#0b1018] border-slate-800 text-slate-400'
                  }`}
                >
                  Плечо L_гор
                </button>
                <button
                  type="button"
                  onClick={() => onChangeParams({ showSupportPolygon: !params.showSupportPolygon })}
                  className={`px-3 py-2 text-xs font-medium rounded-lg border text-left transition-colors cursor-pointer ${
                    params.showSupportPolygon
                      ? 'bg-sky-500/15 border-sky-500/60 text-sky-200'
                      : 'bg-[#0b1018] border-slate-800 text-slate-400'
                  }`}
                >
                  Полигон и ЦТ
                </button>
                <button
                  type="button"
                  onClick={() => onChangeParams({ showTorqueColors: !params.showTorqueColors })}
                  className={`px-3 py-2 text-xs font-medium rounded-lg border text-left transition-colors cursor-pointer ${
                    params.showTorqueColors
                      ? 'bg-amber-500/15 border-amber-500/60 text-amber-200'
                      : 'bg-[#0b1018] border-slate-800 text-slate-400'
                  }`}
                >
                  Цвет нагрузки
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

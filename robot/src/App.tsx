import { useCallback, useEffect, useState } from 'react';
import { RotateCcw } from 'lucide-react';
import { CameraPreset, HexapodViewport } from './components/HexapodViewport';
import { ControlDock } from './components/ControlDock';
import {
  FramePhysicsSummary,
  LegId,
  SimulationParams,
} from './simulation/hexapodPhysics';

const DEFAULT_PARAMS: SimulationParams = {
  gait: 'tripod',
  direction: 'forward',
  playing: true,
  speedHz: 0.65,
  stanceReachMm: 43, // Compact stance (~4.3cm lever arm L_gor)
  bodyHeightMm: 40,
  strideLengthMm: 34,
  stepLiftMm: 18,
  massGrams: 1030, // 550g body + 480g (6x80g legs)
  comOffsetXMm: 0,
  comOffsetZMm: -3.1, // аккум ~170г в пазу (-25мм) против DC-DC ~50г (+22мм)
  servoVoltage: 6,
  exploded: 0,
  showForceVectors: true,
  showLeverArms: true,
  showSupportPolygon: true,
  showTorqueColors: true,
};

const CAMERA_PRESETS: { id: CameraPreset; label: string }[] = [
  { id: 'iso', label: 'Изометрия' },
  { id: 'side', label: 'Сбоку' },
  { id: 'top', label: 'Сверху' },
  { id: 'leg', label: 'Крупно: лапа' },
];

export default function App() {
  const [params, setParams] = useState<SimulationParams>(DEFAULT_PARAMS);
  const [selectedLeg, setSelectedLeg] = useState<LegId>('MR');
  const [physics, setPhysics] = useState<FramePhysicsSummary | null>(null);
  const [cameraPreset, setCameraPreset] = useState<CameraPreset>('iso');
  const [cameraPresetTrigger, setCameraPresetTrigger] = useState(0);
  const [stepTrigger, setStepTrigger] = useState(0);
  const [dockCollapsed, setDockCollapsed] = useState(false);

  const handlePatchParams = useCallback((patch: Partial<SimulationParams>) => {
    setParams((prev) => ({ ...prev, ...patch }));
  }, []);

  const handleSelectCamera = useCallback((preset: CameraPreset) => {
    setCameraPreset(preset);
    setCameraPresetTrigger((c) => c + 1);
  }, []);

  const handleReset = useCallback(() => {
    setParams(DEFAULT_PARAMS);
    setCameraPreset('iso');
    setCameraPresetTrigger((c) => c + 1);
  }, []);

  // Keyboard shortcuts: H toggles dock, Space toggles play/pause
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) {
        return;
      }
      if (e.key === 'h' || e.key === 'H' || e.key === 'р' || e.key === 'Р') {
        setDockCollapsed((v) => !v);
      } else if (e.code === 'Space') {
        e.preventDefault();
        setParams((prev) => ({ ...prev, playing: !prev.playing }));
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  return (
    <div className="relative w-full h-full overflow-hidden bg-[#0b1018] select-none">
      {/* Top Bar (3-zone contract: wordmark — camera views — 1 primary action) */}
      <header className="fixed top-0 left-0 right-0 z-20 flex items-center justify-between gap-8 px-6 py-3.5 bg-[#0b1018]/90 border-b border-slate-800/80">
        <span className="font-display text-lg font-semibold tracking-tight text-slate-100 whitespace-nowrap shrink-0">
          Friday Hexapod Lab
        </span>

        <nav className="hidden md:flex items-center gap-6 text-sm font-medium text-slate-400">
          {CAMERA_PRESETS.map((preset) => {
            const active = cameraPreset === preset.id && cameraPresetTrigger > 0;
            return (
              <button
                key={preset.id}
                type="button"
                onClick={() => handleSelectCamera(preset.id)}
                className={`transition-colors whitespace-nowrap shrink-0 cursor-pointer hover:text-slate-100 ${
                  active ? 'text-amber-400 underline underline-offset-4' : ''
                }`}
              >
                {preset.label}
              </button>
            );
          })}
        </nav>

        <div className="flex items-center shrink-0">
          <button
            type="button"
            onClick={handleReset}
            className="flex items-center gap-1.5 px-4 py-2 text-xs font-medium text-slate-950 bg-amber-500 hover:bg-amber-400 rounded-lg transition-colors whitespace-nowrap shrink-0 cursor-pointer"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>Сбросить стенд</span>
          </button>
        </div>
      </header>

      {/* Unobstructed 100% Full-Viewport 3D Scene */}
      <main className="w-full h-full pt-[57px]">
        <HexapodViewport
          params={params}
          selectedLeg={selectedLeg}
          onSelectLeg={setSelectedLeg}
          cameraPreset={cameraPreset}
          cameraPresetTrigger={cameraPresetTrigger}
          stepTrigger={stepTrigger}
          onPhysicsUpdate={setPhysics}
        />
      </main>

      {/* Collapsible Bottom Engineering Dock */}
      <ControlDock
        params={params}
        onChangeParams={handlePatchParams}
        physics={physics}
        selectedLeg={selectedLeg}
        onSelectLeg={setSelectedLeg}
        onStepFrame={() => setStepTrigger((n) => n + 1)}
        collapsed={dockCollapsed}
        onToggleCollapse={() => setDockCollapsed((v) => !v)}
      />
    </div>
  );
}

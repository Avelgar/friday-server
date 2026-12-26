export type GaitType = 'tripod' | 'ripple' | 'wave' | 'static';
export type MoveDirection = 'forward' | 'backward' | 'turnLeft' | 'turnRight' | 'idle';

export type LegId = 'FL' | 'ML' | 'RL' | 'FR' | 'MR' | 'RR';

export interface LegConfig {
  id: LegId;
  label: string;
  boardLabel: string;
  /** Mount coordinates in Three.js space (mm): X=forward, Y=up, Z=right (left is -Z) */
  mountX: number;
  mountZ: number;
  /** Neutral radial yaw angle in radians (0 = +X forward, +PI/2 = -Z left, -PI/2 = +Z right) */
  baseYaw: number;
  side: 'left' | 'right';
}

export interface SimulationParams {
  gait: GaitType;
  direction: MoveDirection;
  playing: boolean;
  speedHz: number; // cycles per second
  /** Radial reach from femur axis to foot tip (L_gor, mm), default ~43mm compact */
  stanceReachMm: number;
  /** Ground clearance of body_bottom underside (mm) */
  bodyHeightMm: number;
  /** Step stride length (mm) */
  strideLengthMm: number;
  /** Step lift height (mm) */
  stepLiftMm: number;
  /** Total robot mass (grams), default 1030g */
  massGrams: number;
  /** Center of mass longitudinal offset (mm, +forward / -rear) */
  comOffsetXMm: number;
  /** Center of mass lateral offset (mm, -left / +right; -3.1mm with battery in top groove at Z=-25mm vs DC-DC at Z=+22mm) */
  comOffsetZMm: number;
  /** Servo supply voltage (5.0V vs 6.0V) */
  servoVoltage: 5 | 6;
  /** Exploded view separation 0..1 */
  exploded: number;
  /** Visual overlays */
  showForceVectors: boolean;
  showLeverArms: boolean;
  showSupportPolygon: boolean;
  showTorqueColors: boolean;
}

export interface LegSimulationState {
  id: LegId;
  label: string;
  boardLabel: string;
  phase: number; // 0..1 within gait cycle
  inStance: boolean;
  swingProgress: number; // 0..1 during swing
  /** Joint angles in radians for 3D rig */
  coxaAngle: number;
  femurAngle: number;
  tibiaAngle: number;
  /** World positions (mm) for 3D physics overlays */
  femurAxisWorld: [number, number, number];
  kneeAxisWorld: [number, number, number];
  footTipWorld: [number, number, number];
  /** Physics & torque metrics */
  leverArmCm: number; // Horizontal distance L_gor from femur axis to foot tip (cm)
  tibiaLeverCm: number; // Horizontal offset of foot tip from knee axis (cm)
  groundReactionGrams: number; // Vertical reaction force Fz (g)
  femurTorqueKgCm: number; // Torque on femur servo (kg*cm)
  tibiaTorqueKgCm: number; // Torque on tibia servo (kg*cm)
  servoLoadPct: number; // % of continuous working torque limit
  status: 'safe' | 'caution' | 'overload';
}

export interface FramePhysicsSummary {
  legs: Record<LegId, LegSimulationState>;
  stanceCount: number;
  maxFemurTorqueKgCm: number;
  avgFemurTorqueKgCm: number;
  avgLeverCm: number;
  workingLimitKgCm: number;
  stallLimitKgCm: number;
  comWorld: [number, number, number];
  supportPolygon: [number, number][]; // (x, z) sorted hull points on floor
  isStaticallyStable: boolean;
  stabilityMarginMm: number;
  bodyPitchRad: number;
  bodyRollRad: number;
  bodyBobMm: number;
}

// Exact geometric constants extracted from Avelgar/FridayRaspberry STL meshes (in mm)
export const ROBOT_GEOMETRY = {
  // Body deck vertical positions (body_bottom bottom = 0)
  bodyBottomThicknessMm: 3.4,
  bodyBottomBossTopMm: 5.5,
  pillarHeightMm: 39.7,
  bodyTopBaseY: 43.1, // 3.4 + 39.7
  coxaMidY: 24.3, // (5.5 + 43.1) / 2 -> exact center of 37.60mm gap!

  // Leg link lengths extracted from coxa.stl, femur_v2.stl, foot.stl
  // coxa.stl mounts with servo_box inside body plates (screw center -> shaft at X=-23.91) and arch outward (hinge at X=+33.0)
  coxaLengthMm: 56.91, // 33.0 - (-23.91) = 56.91mm from coxa vertical servo shaft to femur pitch axis
  coxaFemurOffsetY: 0, // femur pitch axis centered at coxa mid-height (24.3mm)
  femurLengthMm: 33.675, // (-9.535, 9.77) to (-40.06, -4.45) true MG90S shaft axes in femur_v2.stl
  tibiaLengthMm: 64.9, // (-33.0, 11.25) to (-10.16, 72.0) in foot.stl
  footRestOffsetRad: Math.atan2(22.84, 60.75), // ~0.3596 rad (20.6 deg)

  // Mass breakdown from user's measurement
  distalLegMassGrams: 54, // 2 servos + femur + foot held during swing
};

// Exact leg mount coordinates from body_bottom.stl bearing bosses
export const LEG_CONFIGS: LegConfig[] = [
  {
    id: 'FL',
    label: 'Передняя левая',
    boardLabel: 'PCA 0x40 · ch 0–2',
    mountX: 76,
    mountZ: -58,
    baseYaw: Math.atan2(58, 76), // +37.35 deg
    side: 'left',
  },
  {
    id: 'ML',
    label: 'Средняя левая',
    boardLabel: 'PCA 0x40 · ch 3–5',
    mountX: 0,
    mountZ: -74,
    baseYaw: Math.PI / 2, // +90 deg
    side: 'left',
  },
  {
    id: 'RL',
    label: 'Задняя левая',
    boardLabel: 'PCA 0x40 · ch 6–8',
    mountX: -76,
    mountZ: -58,
    baseYaw: Math.PI - Math.atan2(58, 76), // +142.65 deg
    side: 'left',
  },
  {
    id: 'FR',
    label: 'Передняя правая',
    boardLabel: 'PCA 0x60 · ch 0–2',
    mountX: 76,
    mountZ: 58,
    baseYaw: -Math.atan2(58, 76), // -37.35 deg
    side: 'right',
  },
  {
    id: 'MR',
    label: 'Средняя правая',
    boardLabel: 'PCA 0x60 · ch 3–5',
    mountX: 0,
    mountZ: 74,
    baseYaw: -Math.PI / 2, // -90 deg
    side: 'right',
  },
  {
    id: 'RR',
    label: 'Задняя правая',
    boardLabel: 'PCA 0x60 · ch 6–8',
    mountX: -76,
    mountZ: 58,
    baseYaw: -(Math.PI - Math.atan2(58, 76)), // -142.65 deg
    side: 'right',
  },
];

// Gait timing tables: phase offset [0..1) and duty factor (fraction of cycle spent on ground)
const GAIT_PROFILES: Record<
  Exclude<GaitType, 'static'>,
  { duty: number; offsets: Record<LegId, number> }
> = {
  // Tripod: A=[FL, RL, MR] (0.0), B=[FR, ML, RR] (0.5) -> 3 legs on ground at any instant
  tripod: {
    duty: 0.5,
    offsets: {
      FL: 0.0,
      MR: 0.0,
      RL: 0.0,
      FR: 0.5,
      ML: 0.5,
      RR: 0.5,
    },
  },
  // Ripple: 4 legs on ground, 2 legs in staggered swing (duty 2/3)
  ripple: {
    duty: 0.667,
    offsets: {
      FL: 0.0,
      RR: 0.167,
      ML: 0.333,
      FR: 0.5,
      RL: 0.667,
      MR: 0.833,
    },
  },
  // Wave: 5 legs on ground, 1 leg lifts at a time (duty 5/6)
  wave: {
    duty: 0.833,
    offsets: {
      FL: 0.0,
      MR: 0.167,
      RL: 0.333,
      FR: 0.5,
      ML: 0.667,
      RR: 0.833,
    },
  },
};

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function wrapPi(a: number): number {
  let x = a;
  while (x > Math.PI) x -= 2 * Math.PI;
  while (x < -Math.PI) x += 2 * Math.PI;
  return x;
}

/**
 * Compute convex hull in XZ plane using monotone chain (for support polygon visualization)
 */
function convexHullXZ(points: [number, number][]): [number, number][] {
  if (points.length <= 2) return points;
  const sorted = [...points].sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
  const cross = (o: [number, number], a: [number, number], b: [number, number]) =>
    (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);

  const lower: [number, number][] = [];
  for (const p of sorted) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) {
      lower.pop();
    }
    lower.push(p);
  }
  const upper: [number, number][] = [];
  for (let i = sorted.length - 1; i >= 0; i--) {
    const p = sorted[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) {
      upper.pop();
    }
    upper.push(p);
  }
  lower.pop();
  upper.pop();
  return lower.concat(upper);
}

/**
 * Signed distance from 2D point p to convex polygon (positive = inside, negative = outside)
 */
function polygonStabilityMargin(p: [number, number], hull: [number, number][]): number {
  if (hull.length < 3) return -999;
  let minDist = Infinity;
  for (let i = 0; i < hull.length; i++) {
    const a = hull[i];
    const b = hull[(i + 1) % hull.length];
    const ex = b[0] - a[0];
    const ez = b[1] - a[1];
    const len = Math.hypot(ex, ez);
    if (len < 1e-6) continue;
    // CCW hull in (x, z): interior is to the left of edge a->b
    const signedDist = (ex * (p[1] - a[1]) - ez * (p[0] - a[0])) / len;
    if (signedDist < minDist) minDist = signedDist;
  }
  return minDist;
}

/**
 * Solve quasi-static ground reaction forces across stance feet using minimum-norm
 * static equilibrium (sum F_i = W, sum F_i * x_i = W * x_com, sum F_i * z_i = W * z_com),
 * projected onto F_i >= 0 so overloaded corners naturally absorb more weight when CoM shifts.
 */
function solveGroundReactions(
  stanceFeet: { id: LegId; x: number; z: number }[],
  totalWeightGrams: number,
  comX: number,
  comZ: number
): Record<LegId, number> {
  const forces: Record<LegId, number> = { FL: 0, ML: 0, RL: 0, FR: 0, MR: 0, RR: 0 };
  const n = stanceFeet.length;
  if (n === 0) return forces;
  if (n === 1) {
    forces[stanceFeet[0].id] = totalWeightGrams;
    return forces;
  }
  if (n === 2) {
    const a = stanceFeet[0];
    const b = stanceFeet[1];
    const dx = b.x - a.x;
    const dz = b.z - a.z;
    const lenSq = dx * dx + dz * dz || 1;
    const t = clamp(((comX - a.x) * dx + (comZ - a.z) * dz) / lenSq, 0, 1);
    forces[a.id] = totalWeightGrams * (1 - t);
    forces[b.id] = totalWeightGrams * t;
    return forces;
  }

  // Minimum-norm distribution: F_i = W/n + a*(x_i - x_bar) + b*(z_i - z_bar)
  // Solve 2x2 covariance system so moment around CoM balances out
  let meanX = 0;
  let meanZ = 0;
  for (const f of stanceFeet) {
    meanX += f.x;
    meanZ += f.z;
  }
  meanX /= n;
  meanZ /= n;

  let sxx = 0;
  let szz = 0;
  let sxz = 0;
  for (const f of stanceFeet) {
    const rx = f.x - meanX;
    const rz = f.z - meanZ;
    sxx += rx * rx;
    szz += rz * rz;
    sxz += rx * rz;
  }

  const targetMx = totalWeightGrams * (comX - meanX);
  const targetMz = totalWeightGrams * (comZ - meanZ);
  const det = sxx * szz - sxz * sxz;

  let coeffA = 0;
  let coeffB = 0;
  if (Math.abs(det) > 1e-4) {
    coeffA = (szz * targetMx - sxz * targetMz) / det;
    coeffB = (-sxz * targetMx + sxx * targetMz) / det;
  }

  let sumPos = 0;
  const raw = stanceFeet.map((f) => {
    const val = Math.max(0, totalWeightGrams / n + coeffA * (f.x - meanX) + coeffB * (f.z - meanZ));
    sumPos += val;
    return { id: f.id, val };
  });

  const norm = sumPos > 1e-3 ? totalWeightGrams / sumPos : 0;
  for (const item of raw) {
    forces[item.id] = item.val * norm;
  }
  return forces;
}

export function stepHexapodSimulation(
  cycleTime: number,
  params: SimulationParams
): FramePhysicsSummary {
  const {
    gait,
    direction,
    stanceReachMm,
    bodyHeightMm,
    strideLengthMm,
    stepLiftMm,
    massGrams,
    comOffsetXMm,
    comOffsetZMm,
    servoVoltage,
  } = params;

  // MG90S real-world specs:
  // 6.0V: ~2.1 kg*cm peak stall, ~1.40 kg*cm continuous safe working limit
  // 5.0V: ~1.8 kg*cm peak stall, ~1.10 kg*cm continuous safe working limit
  const workingLimitKgCm = servoVoltage === 6 ? 1.4 : 1.1;
  const stallLimitKgCm = servoVoltage === 6 ? 2.1 : 1.8;

  const isMoving = gait !== 'static' && direction !== 'idle';
  const profile = gait === 'static' ? null : GAIT_PROFILES[gait];

  // Subtle realistic body bob/sway in tripod/ripple
  const bodyBobMm = isMoving ? Math.sin(cycleTime * Math.PI * 4) * 0.9 : 0;
  const bodyY = bodyHeightMm + bodyBobMm;

  const legStatesPartial: Record<
    LegId,
    {
      phase: number;
      inStance: boolean;
      swingProgress: number;
      coxaAngle: number;
      femurAngle: number;
      tibiaAngle: number;
      femurAxisWorld: [number, number, number];
      kneeAxisWorld: [number, number, number];
      footTipWorld: [number, number, number];
      leverArmCm: number;
      tibiaLeverCm: number;
    }
  > = {} as never;

  const stanceFeet: { id: LegId; x: number; z: number }[] = [];

  for (const cfg of LEG_CONFIGS) {
    let phase = 0;
    let inStance = true;
    let swingProgress = 0;
    let stanceProgress = 0.5;

    if (profile && isMoving) {
      phase = (cycleTime + profile.offsets[cfg.id]) % 1;
      if (phase < 0) phase += 1;
      if (phase < profile.duty) {
        inStance = true;
        stanceProgress = phase / profile.duty; // 0 -> 1 during push-back
      } else {
        inStance = false;
        swingProgress = (phase - profile.duty) / (1 - profile.duty); // 0 -> 1 during swing forward
      }
    }

    // Neutral foot position in world XZ (radial distance = coxaLength + stanceReachMm)
    const neutralRadius = ROBOT_GEOMETRY.coxaLengthMm + stanceReachMm;
    const neutralX = cfg.mountX + Math.cos(cfg.baseYaw) * neutralRadius;
    const neutralZ = cfg.mountZ - Math.sin(cfg.baseYaw) * neutralRadius;

    // Step displacement in world XZ
    const halfStride = strideLengthMm * 0.5;
    // Normalized signed travel along stride: +1 at front of stride, -1 at rear of stride
    const strideScalar = inStance
      ? 1 - 2 * stanceProgress // pushing body forward: foot moves +half -> -half relative to body
      : -1 + 2 * swingProgress; // swinging forward: foot moves -half -> +half

    let stepDx = 0;
    let stepDz = 0;
    if (isMoving) {
      if (direction === 'forward') {
        stepDx = strideScalar * halfStride;
      } else if (direction === 'backward') {
        stepDx = -strideScalar * halfStride;
      } else if (direction === 'turnLeft' || direction === 'turnRight') {
        // Tangent around body center (0, 0)
        const rCenter = Math.hypot(neutralX, neutralZ) || 1;
        // CCW around +Y is (+Z, -X) in (X, Z) -> left turn moves right side forward (+X), left side backward (-X)
        const turnSign = direction === 'turnLeft' ? 1 : -1;
        const tx = (neutralZ / rCenter) * turnSign;
        const tz = (-neutralX / rCenter) * turnSign;
        stepDx = strideScalar * halfStride * tx;
        stepDz = strideScalar * halfStride * tz;
      }
    }

    // Vertical foot height: 0 on ground during stance, smooth cycloid arc during swing
    const footY = inStance ? 0 : Math.sin(swingProgress * Math.PI) * stepLiftMm;
    const targetX = neutralX + stepDx;
    const targetZ = neutralZ + stepDz;

    // Inverse Kinematics
    const dx = targetX - cfg.mountX;
    const dz = targetZ - cfg.mountZ;
    const totalRadial = Math.hypot(dx, dz);
    const worldYaw = Math.atan2(-dz, dx);
    const coxaAngle = wrapPi(worldYaw - cfg.baseYaw);

    // Femur joint world position
    const coxaPivotY = bodyY + ROBOT_GEOMETRY.coxaMidY;
    const femurJointY = coxaPivotY + ROBOT_GEOMETRY.coxaFemurOffsetY;
    const femurJointX = cfg.mountX + Math.cos(worldYaw) * ROBOT_GEOMETRY.coxaLengthMm;
    const femurJointZ = cfg.mountZ - Math.sin(worldYaw) * ROBOT_GEOMETRY.coxaLengthMm;

    // 2D planar IK in radial-vertical plane from femur axis to foot tip
    const rPlanar = totalRadial - ROBOT_GEOMETRY.coxaLengthMm;
    const yPlanar = footY - femurJointY;

    const L1 = ROBOT_GEOMETRY.femurLengthMm;
    const L2 = ROBOT_GEOMETRY.tibiaLengthMm;
    const minDist = Math.abs(L1 - L2) + 1.0;
    const maxDist = L1 + L2 - 0.5;
    const d = clamp(Math.hypot(rPlanar, yPlanar), minDist, maxDist);

    const alpha = Math.atan2(yPlanar, rPlanar);
    const cosBeta = clamp((L1 * L1 + d * d - L2 * L2) / (2 * L1 * d), -1, 1);
    const beta = Math.acos(cosBeta);

    const cosKnee = clamp((L1 * L1 + L2 * L2 - d * d) / (2 * L1 * L2), -1, 1);
    const interiorKnee = Math.acos(cosKnee);

    // Knee-up solution
    const femurAngle = alpha + beta;
    const tibiaAngle = interiorKnee - Math.PI / 2 - ROBOT_GEOMETRY.footRestOffsetRad;

    // Forward kinematics check for exact 3D joint positions
    const kneeR = L1 * Math.cos(femurAngle);
    const kneeY = femurJointY + L1 * Math.sin(femurAngle);
    const kneeWorldX = femurJointX + Math.cos(worldYaw) * kneeR;
    const kneeWorldZ = femurJointZ - Math.sin(worldYaw) * kneeR;

    const tibiaWorldAngle = femurAngle + (-Math.PI / 2 + ROBOT_GEOMETRY.footRestOffsetRad + tibiaAngle);
    const actualFootR = kneeR + L2 * Math.cos(tibiaWorldAngle);
    const actualFootY = Math.max(0, kneeY + L2 * Math.sin(tibiaWorldAngle));
    const actualFootX = femurJointX + Math.cos(worldYaw) * actualFootR;
    const actualFootZ = femurJointZ - Math.sin(worldYaw) * actualFootR;

    // Exact horizontal lever arm L_gor from femur servo axis to foot contact point!
    const leverArmCm = Math.hypot(actualFootX - femurJointX, actualFootZ - femurJointZ) / 10.0;
    const tibiaLeverCm = Math.hypot(actualFootX - kneeWorldX, actualFootZ - kneeWorldZ) / 10.0;

    if (inStance) {
      stanceFeet.push({ id: cfg.id, x: actualFootX, z: actualFootZ });
    }

    legStatesPartial[cfg.id] = {
      phase,
      inStance,
      swingProgress,
      coxaAngle,
      femurAngle,
      tibiaAngle,
      femurAxisWorld: [femurJointX, femurJointY, femurJointZ],
      kneeAxisWorld: [kneeWorldX, kneeY, kneeWorldZ],
      footTipWorld: [actualFootX, actualFootY, actualFootZ],
      leverArmCm,
      tibiaLeverCm,
    };
  }

  // Solve ground reaction distribution across stance feet
  const forces = solveGroundReactions(stanceFeet, massGrams, comOffsetXMm, comOffsetZMm);

  const legs = {} as Record<LegId, LegSimulationState>;
  let maxFemurTorqueKgCm = 0;
  let stanceTorqueSum = 0;
  let stanceLeverSum = 0;

  for (const cfg of LEG_CONFIGS) {
    const p = legStatesPartial[cfg.id];
    const fz = forces[cfg.id];

    // During stance: servo opposes ground reaction force Fz acting at horizontal lever arm L_gor.
    // During swing: servo only lifts distal leg mass (~54g) + dynamic lift factor (~1.25x).
    const femurTorqueKgCm = p.inStance
      ? (fz / 1000) * p.leverArmCm
      : ((ROBOT_GEOMETRY.distalLegMassGrams * 1.25) / 1000) * (p.leverArmCm * 0.65);

    const tibiaTorqueKgCm = p.inStance
      ? (fz / 1000) * p.tibiaLeverCm
      : ((28 * 1.2) / 1000) * (p.tibiaLeverCm * 0.5);

    const servoLoadPct = (femurTorqueKgCm / workingLimitKgCm) * 100;
    const status: 'safe' | 'caution' | 'overload' =
      femurTorqueKgCm > workingLimitKgCm
        ? 'overload'
        : femurTorqueKgCm > workingLimitKgCm * 0.78
          ? 'caution'
          : 'safe';

    if (femurTorqueKgCm > maxFemurTorqueKgCm) {
      maxFemurTorqueKgCm = femurTorqueKgCm;
    }
    if (p.inStance) {
      stanceTorqueSum += femurTorqueKgCm;
      stanceLeverSum += p.leverArmCm;
    }

    legs[cfg.id] = {
      id: cfg.id,
      label: cfg.label,
      boardLabel: cfg.boardLabel,
      ...p,
      groundReactionGrams: fz,
      femurTorqueKgCm,
      tibiaTorqueKgCm,
      servoLoadPct,
      status,
    };
  }

  const stanceCount = stanceFeet.length;
  const avgFemurTorqueKgCm = stanceCount > 0 ? stanceTorqueSum / stanceCount : 0;
  const avgLeverCm = stanceCount > 0 ? stanceLeverSum / stanceCount : 0;

  // Support polygon & static stability check
  const hull = convexHullXZ(stanceFeet.map((f) => [f.x, f.z]));
  const stabilityMarginMm = polygonStabilityMargin([comOffsetXMm, comOffsetZMm], hull);
  const isStaticallyStable = stabilityMarginMm > 0;

  // Subtle dynamic tilt when CoM is outside support polygon or overloaded
  const bodyPitchRad = !isStaticallyStable ? clamp(-comOffsetXMm * 0.0008, -0.06, 0.06) : 0;
  const bodyRollRad = !isStaticallyStable ? clamp(comOffsetZMm * 0.0008, -0.06, 0.06) : 0;

  return {
    legs,
    stanceCount,
    maxFemurTorqueKgCm,
    avgFemurTorqueKgCm,
    avgLeverCm,
    workingLimitKgCm,
    stallLimitKgCm,
    comWorld: [comOffsetXMm, bodyY + 32, comOffsetZMm],
    supportPolygon: hull,
    isStaticallyStable,
    stabilityMarginMm,
    bodyPitchRad,
    bodyRollRad,
    bodyBobMm,
  };
}

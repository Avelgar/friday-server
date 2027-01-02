import React, { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { STLLoader } from 'three/addons/loaders/STLLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import {
  FramePhysicsSummary,
  LEG_CONFIGS,
  LegId,
  ROBOT_GEOMETRY,
  SimulationParams,
  stepHexapodSimulation,
} from '../simulation/hexapodPhysics';

export type CameraPreset = 'iso' | 'side' | 'top' | 'leg';

interface HexapodViewportProps {
  params: SimulationParams;
  selectedLeg: LegId;
  onSelectLeg: (leg: LegId) => void;
  cameraPreset: CameraPreset;
  cameraPresetTrigger: number;
  stepTrigger: number;
  onPhysicsUpdate: (summary: FramePhysicsSummary) => void;
}

// Pre-allocated math helpers (Zero-GC in animation loop)
const _vA = new THREE.Vector3();
const _vB = new THREE.Vector3();
const _vDir = new THREE.Vector3();
const _quat = new THREE.Quaternion();
const _up = new THREE.Vector3(0, 1, 0);
const _camTargetPos = new THREE.Vector3();
const _camTargetLook = new THREE.Vector3();
const _colorSafe = new THREE.Color(0x10b981);
const _colorCaution = new THREE.Color(0xf59e0b);
const _colorOverload = new THREE.Color(0xef4444);
const _colorSwing = new THREE.Color(0x38bdf8);

function createMetricGridTexture(maxAniso: number): THREE.CanvasTexture {
  const size = 1024;
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d')!;

  ctx.fillStyle = '#0e1522';
  ctx.fillRect(0, 0, size, size);

  // Tile represents 100mm x 100mm (10cm x 10cm)
  // Minor 10mm grid
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.08)';
  ctx.lineWidth = 1.5;
  const step10 = size / 10;
  for (let i = 0; i <= 10; i++) {
    const p = i * step10;
    ctx.beginPath();
    ctx.moveTo(p, 0);
    ctx.lineTo(p, size);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(0, p);
    ctx.lineTo(size, p);
    ctx.stroke();
  }

  // Mid 50mm lines
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.16)';
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(size / 2, 0);
  ctx.lineTo(size / 2, size);
  ctx.moveTo(0, size / 2);
  ctx.lineTo(size, size / 2);
  ctx.stroke();

  // Major 100mm border
  ctx.strokeStyle = 'rgba(245, 158, 11, 0.24)';
  ctx.lineWidth = 3;
  ctx.strokeRect(0, 0, size, size);

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.RepeatWrapping;
  tex.repeat.set(24, 24); // 2400mm x 2400mm floor
  tex.anisotropy = maxAniso;
  return tex;
}

function createContactShadowTexture(): THREE.CanvasTexture {
  const size = 256;
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d')!;
  const grad = ctx.createRadialGradient(size / 2, size / 2, 12, size / 2, size / 2, size / 2);
  grad.addColorStop(0, 'rgba(2, 6, 14, 0.72)');
  grad.addColorStop(0.55, 'rgba(2, 6, 14, 0.35)');
  grad.addColorStop(1, 'rgba(2, 6, 14, 0.0)');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, size, size);
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

function createWagoBlock(
  ports: 3 | 5,
  leverColor: number,
  housingMat: THREE.Material,
  leverMat: THREE.Material,
  busMat: THREE.Material
): THREE.Group {
  const wago = new THREE.Group();
  const width = ports === 5 ? 29.9 : 18.7; // real WAGO 221-415 / 221-413 widths (mm)
  const height = 8.4;
  const depth = 18.6;

  const body = new THREE.Mesh(new THREE.BoxGeometry(width, height, depth), housingMat);
  wago.add(body);

  // Internal copper bus bar strip visible through translucent polycarbonate
  const bus = new THREE.Mesh(new THREE.BoxGeometry(width - 2.6, 1.4, 5.5), busMat);
  bus.position.set(0, -1.2, -1.5);
  wago.add(bus);

  // Individual orange/colored locking levers for each port
  const pitch = (width - 4.0) / ports;
  const leverGeo = new THREE.BoxGeometry(pitch * 0.72, 2.2, 10.5);
  for (let i = 0; i < ports; i++) {
    const lever = new THREE.Mesh(leverGeo, leverMat);
    const lx = -((ports - 1) * pitch) / 2 + i * pitch;
    lever.position.set(lx, height / 2 + 0.9, -1.2);
    wago.add(lever);
  }
  void leverColor;
  return wago;
}

function addWireTube(
  parent: THREE.Group,
  points: [number, number, number][],
  radius: number,
  material: THREE.Material,
  geometries: THREE.BufferGeometry[]
): THREE.Mesh {
  const vecs = points.map(([x, y, z]) => new THREE.Vector3(x, y, z));
  const curve = new THREE.CatmullRomCurve3(vecs, false, 'catmullrom', 0.35);
  const tubularSegs = Math.max(18, points.length * 10);
  const geo = new THREE.TubeGeometry(curve, tubularSegs, radius, 8, false);
  geometries.push(geo);
  const mesh = new THREE.Mesh(geo, material);
  parent.add(mesh);
  return mesh;
}

function createElectronicsGroup(): {
  group: THREE.Group;
  batteryMesh: THREE.Group;
  topDeckWiring: THREE.Group;
  interDeckWires: THREE.Group;
  extraGeometries: THREE.BufferGeometry[];
  extraMaterials: THREE.Material[];
} {
  const group = new THREE.Group();
  const topDeckWiring = new THREE.Group();
  const interDeckWires = new THREE.Group();
  const extraGeometries: THREE.BufferGeometry[] = [];
  const extraMaterials: THREE.Material[] = [];

  // Raspberry Pi 3B+ (85 x 56 mm) on 4mm standoffs (Y=7.4mm bottom -> 8.2mm center),
  // mounting holes at X=[-20.44, +37.50] => USB/Ethernet face rear (-X = -44mm)
  const rpiMat = new THREE.MeshStandardMaterial({ color: 0x156c3b, roughness: 0.45, metalness: 0.15 });
  const metalMat = new THREE.MeshStandardMaterial({ color: 0xcbd5e1, roughness: 0.25, metalness: 0.85 });
  const darkMat = new THREE.MeshStandardMaterial({ color: 0x1e293b, roughness: 0.6, metalness: 0.2 });
  const pcaMat = new THREE.MeshStandardMaterial({ color: 0x1d4ed8, roughness: 0.42, metalness: 0.18 });
  const pinMat = new THREE.MeshStandardMaterial({ color: 0xfacc15, roughness: 0.4, metalness: 0.3 });
  const padCopperMat = new THREE.MeshStandardMaterial({ color: 0xd97706, roughness: 0.3, metalness: 0.85 });
  const wagoBodyMat = new THREE.MeshStandardMaterial({
    color: 0xe2e8f0,
    roughness: 0.22,
    metalness: 0.05,
    transparent: true,
    opacity: 0.68,
  });
  const wagoRedLeverMat = new THREE.MeshStandardMaterial({ color: 0xea580c, roughness: 0.42, metalness: 0.08 });
  const wagoDarkLeverMat = new THREE.MeshStandardMaterial({ color: 0x475569, roughness: 0.42, metalness: 0.12 });
  const wireRedMat = new THREE.MeshStandardMaterial({ color: 0xef4444, roughness: 0.48, metalness: 0.06 });
  const wireBlackMat = new THREE.MeshStandardMaterial({ color: 0x0f172a, roughness: 0.55, metalness: 0.08 });
  const wireOrangeMat = new THREE.MeshStandardMaterial({ color: 0xf59e0b, roughness: 0.48, metalness: 0.05 });
  const wireBlueMat = new THREE.MeshStandardMaterial({ color: 0x38bdf8, roughness: 0.48, metalness: 0.05 });
  const wireGreenMat = new THREE.MeshStandardMaterial({ color: 0x22c55e, roughness: 0.48, metalness: 0.05 });
  extraMaterials.push(
    rpiMat,
    metalMat,
    darkMat,
    pcaMat,
    pinMat,
    padCopperMat,
    wagoBodyMat,
    wagoRedLeverMat,
    wagoDarkLeverMat,
    wireRedMat,
    wireBlackMat,
    wireOrangeMat,
    wireBlueMat,
    wireGreenMat
  );

  // Raspberry Pi 3B+ (85 x 56 mm) on 4mm standoffs (Y=7.4mm bottom -> 8.2mm center),
  // matching user's real photo: USB/Ethernet at rear (-X = -44mm), Ethernet on -Z edge,
  // HDMI/microUSB/audio along -Z edge (facing PCA #1), 40-pin GPIO along +Z edge (facing PCA #2)!
  const rpiBoard = new THREE.Mesh(new THREE.BoxGeometry(85, 1.6, 56), rpiMat);
  rpiBoard.position.set(-1.5, 8.2, 0);
  group.add(rpiBoard);

  // Rear Ethernet (-Z) + 2x USB stacked ports (center & +Z) at -X
  const eth = new THREE.Mesh(new THREE.BoxGeometry(21, 13.5, 16), metalMat);
  eth.position.set(-33.5, 15.8, -18);
  const usb2 = new THREE.Mesh(new THREE.BoxGeometry(17, 15, 13), metalMat);
  usb2.position.set(-35.5, 16.5, -1);
  const usb1 = new THREE.Mesh(new THREE.BoxGeometry(17, 15, 13), metalMat);
  usb1.position.set(-35.5, 16.5, 16);
  // microUSB, HDMI, and 3.5mm audio along -Z edge (matches image_bd8deb44.png)
  const microUsb = new THREE.Mesh(new THREE.BoxGeometry(7.5, 3.0, 5.5), metalMat);
  microUsb.position.set(31, 10.5, -25.5);
  const hdmi = new THREE.Mesh(new THREE.BoxGeometry(15, 6.2, 11.5), metalMat);
  hdmi.position.set(10, 12.1, -23.0);
  const audioJack = new THREE.Mesh(new THREE.BoxGeometry(7, 6.0, 14), darkMat);
  audioJack.position.set(-11, 12.0, -21.5);
  const cpu = new THREE.Mesh(new THREE.BoxGeometry(14, 4, 14), darkMat);
  cpu.position.set(2, 11.0, 0);
  // 2x20 GPIO pin header along +Z edge (opposite HDMI/audio, facing PCA #2!)
  const gpioHeader = new THREE.Mesh(new THREE.BoxGeometry(51, 3.0, 5.1), darkMat);
  gpioHeader.position.set(6, 10.5, 24.5);
  const gpioPins = new THREE.Mesh(new THREE.BoxGeometry(49, 4.5, 3.6), pinMat);
  gpioPins.position.set(6, 12.2, 24.5);
  // Printable slip-on guard cap covering unused pins 11..40 (public/models/rpi_gpio_guard_11_40.stl)
  // Pins 1..10 sit at the +X end (X = +18.8..+31.5) and stay exposed for 3.3V, 5V, SDA, SCL, GND
  const gpioGuardMat = new THREE.MeshStandardMaterial({ color: 0xf59e0b, roughness: 0.5, metalness: 0.08 });
  extraMaterials.push(gpioGuardMat);
  const gpioGuard = new THREE.Mesh(new THREE.BoxGeometry(41.2, 10.8, 8.8), gpioGuardMat);
  gpioGuard.position.set(-2.2, 14.4, 24.5);
  group.add(eth, usb2, usb1, microUsb, hdmi, audioJack, cpu, gpioHeader, gpioPins, gpioGuard);

  // 2x PCA9685 boards (62.5 x 25.4 mm) raised on 9mm standoffs (Y=12.4mm bottom -> 13.2mm center)
  // Green screw terminals REMOVED — replaced with direct-solder V+/GND copper pads at X=0, inner edge
  for (const side of [-1, 1]) {
    const pca = new THREE.Mesh(new THREE.BoxGeometry(62.5, 1.6, 25.4), pcaMat);
    pca.position.set(0, 13.2, side * 44);
    // Servo channel pin rows along outer long edge
    const pins = new THREE.Mesh(new THREE.BoxGeometry(44, 7, 7), pinMat);
    pins.position.set(3, 17.5, side * (44 + 7.2));
    // Direct-solder V+ and GND pads where screw terminals were desoldered
    const padVplus = new THREE.Mesh(new THREE.CylinderGeometry(1.7, 1.7, 0.8, 14), padCopperMat);
    padVplus.position.set(-2.6, 14.3, side * (44 - 8.6));
    const padGnd = new THREE.Mesh(new THREE.CylinderGeometry(1.7, 1.7, 0.8, 14), padCopperMat);
    padGnd.position.set(2.6, 14.3, side * (44 - 8.6));
    // Short-edge 6-pin logic headers (GND, OE, SCL, SDA, VCC, V+) at X = -29.2 and +29.2
    const logicRear = new THREE.Mesh(new THREE.BoxGeometry(2.6, 4.5, 14.8), darkMat);
    logicRear.position.set(-29.2, 16.0, side * 44);
    const logicFront = new THREE.Mesh(new THREE.BoxGeometry(2.6, 4.5, 14.8), darkMat);
    logicFront.position.set(29.2, 16.0, side * 44);
    group.add(pca, pins, padVplus, padGnd, logicRear, logicFront);
  }

  // Camera OV5647 mounted upside-down on front bracket (X = 84.5mm), ribbon exiting from top
  const camPcb = new THREE.Mesh(new THREE.BoxGeometry(2, 24, 25), rpiMat);
  camPcb.position.set(84.2, 20.0, 0);
  const camLens = new THREE.Mesh(new THREE.CylinderGeometry(4.2, 4.2, 5, 16), darkMat);
  camLens.rotation.z = Math.PI / 2;
  camLens.position.set(86.8, 17.5, 0);
  const camRibbon = new THREE.Mesh(
    new THREE.BoxGeometry(18, 1.2, 16),
    new THREE.MeshStandardMaterial({ color: 0xe2e8f0, roughness: 0.55, metalness: 0.05 })
  );
  camRibbon.position.set(75, 32.2, 0);
  extraMaterials.push(camRibbon.material as THREE.Material);
  group.add(camPcb, camLens, camRibbon);

  // Battery in body_top groove (Z_three = -25mm, 36.8mm wide channel)
  const batteryMesh = new THREE.Group();
  const batBody = new THREE.Mesh(
    new THREE.BoxGeometry(92, 20, 34),
    new THREE.MeshStandardMaterial({ color: 0x1f2937, roughness: 0.45, metalness: 0.12 })
  );
  const batStrap = new THREE.Mesh(
    new THREE.BoxGeometry(14, 21, 35.5),
    new THREE.MeshStandardMaterial({ color: 0xf59e0b, roughness: 0.55, metalness: 0.05 })
  );
  const xt60 = new THREE.Mesh(
    new THREE.BoxGeometry(14, 8, 15),
    new THREE.MeshStandardMaterial({ color: 0xeab308, roughness: 0.4, metalness: 0.1 })
  );
  xt60.position.set(-53, 0, 0);
  extraMaterials.push(
    batBody.material as THREE.Material,
    batStrap.material as THREE.Material,
    xt60.material as THREE.Material
  );
  batteryMesh.add(batBody, batStrap, xt60);

  // === TOP DECK WAGO-5 BLOCKS (placed cleanly between rear pillars, zero screw overlap!) ===
  // Pillars sit at X=-55.6, Z=±34.4 (spanning Z=±26.4..±42.4).
  // Placing WAGO-5 along X at X=-67, Z=±11 keeps them Z=[-20.3..-1.7] and [+1.7..+20.3]: >6mm clear of pillars!
  const wago5Pos = createWagoBlock(5, 0xea580c, wagoBodyMat, wagoRedLeverMat, padCopperMat);
  wago5Pos.position.set(-67, 7.6, -11);
  const wago5Neg = createWagoBlock(5, 0x475569, wagoBodyMat, wagoDarkLeverMat, padCopperMat);
  wago5Neg.position.set(-67, 7.6, 11);
  topDeckWiring.add(wago5Pos, wago5Neg);

  // DC-DC 4-terminal block ALL ON THE SAME REAR (-X = -35) SIDE (IN+, IN-, OUT+, OUT-)
  const dcdcTermMat = new THREE.MeshStandardMaterial({ color: 0x059669, roughness: 0.48, metalness: 0.12 });
  extraMaterials.push(dcdcTermMat);
  const dcdcTermPositionsZ = [11.5, 18.5, 25.5, 32.5]; // IN+, IN-, OUT+, OUT-
  for (const tz of dcdcTermPositionsZ) {
    const tb = new THREE.Mesh(new THREE.BoxGeometry(6.5, 8.2, 5.8), dcdcTermMat);
    tb.position.set(-37.2, 13.8, tz);
    topDeckWiring.add(tb);
  }

  // 1) Battery XT60 (-50.5, 13.4, -25) -> WAGO-5 (+ at Z=-11, - at Z=+11) on top deck
  addWireTube(
    topDeckWiring,
    [
      [-57, 14.5, -26.5],
      [-75, 14.0, -24.5],
      [-77, 11.5, -18.5],
      [-75, 8.0, -14.0],
    ],
    1.1,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    topDeckWiring,
    [
      [-57, 12.2, -23.5],
      [-83, 12.0, -19.0],
      [-83, 9.8, 4.0],
      [-76, 8.0, 7.5],
    ],
    1.1,
    wireBlackMat,
    extraGeometries
  );

  // 2) WAGO-5 (+ and -) -> DC-DC IN+ (Z=11.5) and IN- (Z=18.5) on SAME rear (-X) face
  addWireTube(
    topDeckWiring,
    [
      [-58, 8.0, -3.5],
      [-48, 12.0, -2.5],
      [-44, 14.0, 6.0],
      [-39.5, 14.0, 11.5],
    ],
    1.0,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    topDeckWiring,
    [
      [-58, 8.0, 5.5],
      [-49, 11.5, 12.5],
      [-44, 13.6, 17.5],
      [-39.5, 14.0, 18.5],
    ],
    1.0,
    wireBlackMat,
    extraGeometries
  );

  // === LOWER DECK WAGO-3 BLOCKS (mounted cleanly on flat front deck ahead of RPi, zero screw overlap!) ===
  // Front pillars are at X=+55.6, Z=±34.4 (spanning Z=±26.4..±42.4).
  // WAGO-3 at X=+60, Z=±12 spans X=[+50.6..+69.4], Z=[±2.7..±21.3]: >5mm clear of pillars, >9mm clear of RPi!
  const wago3Pos = createWagoBlock(3, 0xea580c, wagoBodyMat, wagoRedLeverMat, padCopperMat);
  wago3Pos.position.set(60, 7.6, -12);
  wago3Pos.rotation.y = Math.PI / 2;
  const wago3Neg = createWagoBlock(3, 0x475569, wagoBodyMat, wagoDarkLeverMat, padCopperMat);
  wago3Neg.position.set(60, 7.6, 12);
  wago3Neg.rotation.y = Math.PI / 2;
  group.add(wago3Pos, wago3Neg);

  // 3) DC-DC OUT+ (Z=25.5) & OUT- (Z=32.5) on rear (-X) face -> wrap OUTSIDE open rear edge (X<-89) ->
  // run cleanly in the 39.7mm open bay between body_bottom & body_top -> WAGO-3 (+ / -)
  addWireTube(
    interDeckWires,
    [
      [-39.5, 57.1, 25.5],
      [-51, 59.5, 22.0],
      [-86, 56.5, 19.0],
      [-93.5, 42.0, 15.0],
      [-93.5, 24.0, 5.0],
      [-74, 23.0, -3.0],
      [44, 23.0, -6.0],
      [52, 13.0, -10.0],
      [52, 8.6, -12.0],
    ],
    1.05,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    interDeckWires,
    [
      [-39.5, 57.1, 32.5],
      [-53, 59.5, 31.0],
      [-87, 56.0, 25.0],
      [-96.0, 41.0, 20.0],
      [-96.0, 21.0, 12.0],
      [-74, 21.0, 6.0],
      [44, 21.0, 8.0],
      [52, 13.0, 10.0],
      [52, 8.6, 12.0],
    ],
    1.05,
    wireBlackMat,
    extraGeometries
  );

  // 4) WAGO-5 (+ and -) -> inline slim 5V UBEC (hanging cleanly in rear inter-deck cable bay) -> RPi 5V (pin 2) & GND (pin 6)
  const ubecGroup = new THREE.Group();
  ubecGroup.position.set(-68, 26.0, 26.5);
  const ubecMat = new THREE.MeshStandardMaterial({ color: 0x0f172a, roughness: 0.42, metalness: 0.12 });
  const ubecLabelMat = new THREE.MeshStandardMaterial({ color: 0xf59e0b, roughness: 0.45, metalness: 0.08 });
  const ubecGeo = new THREE.BoxGeometry(26, 5.8, 12.5);
  const ubecLabelGeo = new THREE.BoxGeometry(16, 6.1, 6.5);
  extraMaterials.push(ubecMat, ubecLabelMat);
  extraGeometries.push(ubecGeo, ubecLabelGeo);
  ubecGroup.add(new THREE.Mesh(ubecGeo, ubecMat), new THREE.Mesh(ubecLabelGeo, ubecLabelMat));
  interDeckWires.add(ubecGroup);

  // 4a) WAGO-5 (+ and -) -> UBEC IN (rear side X=-81)
  addWireTube(
    interDeckWires,
    [
      [-79, 51.0, -10.0],
      [-91.5, 46.0, -10.0],
      [-91.5, 27.5, 16.0],
      [-86.0, 27.2, 23.5],
      [-80.5, 27.0, 24.5],
    ],
    0.85,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    interDeckWires,
    [
      [-79, 51.0, 15.0],
      [-91.5, 44.0, 18.0],
      [-91.5, 25.0, 25.0],
      [-86.0, 25.0, 28.0],
      [-80.5, 25.0, 28.5],
    ],
    0.85,
    wireBlackMat,
    extraGeometries
  );

  // 4b) UBEC OUT (front side X=-55, regulated 5V / GND) -> RPi 5V (pin 2) & GND (pin 6) on +Z GPIO edge
  addWireTube(
    interDeckWires,
    [
      [-55.5, 27.0, 24.5],
      [-42.0, 25.5, 26.5],
      [18.0, 22.0, 27.0],
      [28.0, 13.6, 25.2],
    ],
    0.82,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    interDeckWires,
    [
      [-55.5, 25.0, 28.5],
      [-42.0, 24.0, 29.0],
      [16.0, 20.5, 29.0],
      [23.0, 13.6, 25.2],
    ],
    0.82,
    wireBlackMat,
    extraGeometries
  );

  // 5) WAGO-3 (+ and -) -> direct solder pads on BOTH PCA9685 boards (V+ / GND, above deck Y>=14.5)
  // PCA #1 (left, Z=-44 -> pads at Z=-35.4)
  addWireTube(
    group,
    [
      [52, 8.4, -17.0],
      [44, 14.0, -25.0],
      [22, 16.0, -32.5],
      [-2.6, 14.8, -35.4],
    ],
    0.95,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    group,
    [
      [52, 8.4, 7.0],
      [46, 18.5, 0.0],
      [44, 18.0, -24.0],
      [24, 17.5, -34.0],
      [2.6, 14.8, -35.4],
    ],
    0.95,
    wireBlackMat,
    extraGeometries
  );
  // PCA #2 (right, Z=+44 -> pads at Z=+35.4)
  addWireTube(
    group,
    [
      [52, 8.4, -7.0],
      [47, 19.5, 2.0],
      [44, 17.5, 25.0],
      [22, 16.0, 32.5],
      [-2.6, 14.8, 35.4],
    ],
    0.95,
    wireRedMat,
    extraGeometries
  );
  addWireTube(
    group,
    [
      [52, 8.4, 17.0],
      [44, 14.0, 26.0],
      [22, 16.0, 33.0],
      [2.6, 14.8, 35.4],
    ],
    0.95,
    wireBlackMat,
    extraGeometries
  );

  // 6) Raspberry Pi GPIO (+Z edge: pins 1=3.3V, 3=SDA, 5=SCL, 9=GND) -> 4 wires -> PCA #2 (-X USB-side logic header)
  const rpiToPca2: [number, THREE.Material, number][] = [
    [29.0, wireOrangeMat, 39.5], // 3.3V -> VCC
    [26.5, wireBlueMat, 42.0],   // SDA1 -> SDA
    [24.0, wireGreenMat, 44.5],  // SCL1 -> SCL
    [19.0, wireBlackMat, 49.5],  // GND  -> GND
  ];
  for (let i = 0; i < rpiToPca2.length; i++) {
    const [gx, mat, tz] = rpiToPca2[i];
    const spread = i * 1.3;
    addWireTube(
      group,
      [
        [gx, 13.8, 23.6],
        [gx - 2, 19.5 + spread * 0.35, 30.0],
        [-10, 20.5 + spread * 0.45, 32.0 + spread * 0.45],
        [-37, 18.0, tz],
        [-29.2, 16.8, tz],
      ],
      0.52,
      mat,
      extraGeometries
    );
  }

  // 7) PCA #2 (-X USB-side logic header) -> 4 daisy-chain wires RIGHT BEHIND USB/ETH -> PCA #1 (-X logic header)
  const pca2ToPca1: [number, THREE.Material][] = [
    [0, wireOrangeMat], // VCC (3.3V)
    [2.5, wireBlueMat], // SDA
    [5.0, wireGreenMat], // SCL
    [10.0, wireBlackMat], // GND
  ];
  for (let i = 0; i < pca2ToPca1.length; i++) {
    const [offset, mat] = pca2ToPca1[i];
    const z2 = 39.5 + offset;
    const z1 = -39.5 - offset;
    const xArc = -50.5 - i * 1.8; // neatly clears USB/ETH jacks (-44) while staying well inside body rear
    const yArc = 14.0 + i * 1.2;
    addWireTube(
      group,
      [
        [-29.2, 16.8, z2],
        [-40.0, 17.5, z2],
        [xArc, yArc, 22],
        [xArc, yArc, -22],
        [-40.0, 17.5, z1],
        [-29.2, 16.8, z1],
      ],
      0.52,
      mat,
      extraGeometries
    );
  }

  group.add(interDeckWires);
  return { group, batteryMesh, topDeckWiring, interDeckWires, extraGeometries, extraMaterials };
}

function createMG90SServo(sharedMats: {
  caseMat: THREE.Material;
  capMat: THREE.Material;
  metalMat: THREE.Material;
  brassMat: THREE.Material;
  hornMat: THREE.Material;
  wireBrown: THREE.Material;
  wireRed: THREE.Material;
  wireOrange: THREE.Material;
}): THREE.Group {
  // Local MG90S coordinates:
  // - Origin (0, 0, 0) = center of 22.8 x 12.2mm main casing, bottom at Y = -11.0, mounting ears at Y = +6.5..+8.9
  // - +Y = output shaft direction (top of servo)
  // - +X = shaft end (+5.5mm offset from center), -X = wire exit end
  const servo = new THREE.Group();

  // Lower main body (22.6 x 17.5 x 12.0 mm)
  const lowerBody = new THREE.Mesh(
    new THREE.BoxGeometry(22.6, 17.5, 12.0),
    sharedMats.caseMat
  );
  lowerBody.position.set(0, -2.25, 0);
  servo.add(lowerBody);

  // Mounting ears flange (32.4 x 2.4 x 12.0 mm) resting on housing lip
  const ears = new THREE.Mesh(
    new THREE.BoxGeometry(32.4, 2.4, 12.0),
    sharedMats.caseMat
  );
  ears.position.set(0, 7.7, 0);
  servo.add(ears);

  // Two M2 silver mounting screws on ears (27.8mm spacing matching STL holes)
  const screwGeo = new THREE.CylinderGeometry(1.05, 1.05, 3.0, 10);
  for (const sx of [-13.95, 13.95]) {
    const screw = new THREE.Mesh(screwGeo, sharedMats.metalMat);
    screw.position.set(sx, 8.1, 0);
    servo.add(screw);
  }

  // Upper gearbox housing (22.6 x 4.2 x 12.0 mm)
  const upperCap = new THREE.Mesh(
    new THREE.BoxGeometry(22.6, 4.2, 12.0),
    sharedMats.capMat
  );
  upperCap.position.set(0, 11.0, 0);
  servo.add(upperCap);

  // Primary gear dome (Ø11.6 x 3.8 mm) + secondary pinion bump (Ø5.6 x 3.4 mm)
  const gearDome = new THREE.Mesh(
    new THREE.CylinderGeometry(5.8, 5.8, 3.8, 20),
    sharedMats.capMat
  );
  gearDome.position.set(5.5, 14.8, 0);
  const pinionBump = new THREE.Mesh(
    new THREE.CylinderGeometry(2.8, 2.8, 3.4, 14),
    sharedMats.capMat
  );
  pinionBump.position.set(0.2, 14.5, 0);
  servo.add(gearDome, pinionBump);

  // Brass spline shaft (Ø4.8 x 4.6 mm -> reaches Y=+20.7 into mating horn hub)
  const shaft = new THREE.Mesh(
    new THREE.CylinderGeometry(2.4, 2.4, 4.6, 16),
    sharedMats.brassMat
  );
  shaft.position.set(5.5, 18.4, 0);
  servo.add(shaft);

  // 3-wire ribbon stub exiting bottom wire notch (-X end)
  const wireGeo = new THREE.BoxGeometry(5.0, 1.1, 1.1);
  const w1 = new THREE.Mesh(wireGeo, sharedMats.wireBrown);
  w1.position.set(-12.5, -8.5, -1.2);
  const w2 = new THREE.Mesh(wireGeo, sharedMats.wireRed);
  w2.position.set(-12.5, -8.5, 0);
  const w3 = new THREE.Mesh(wireGeo, sharedMats.wireOrange);
  w3.position.set(-12.5, -8.5, 1.2);
  servo.add(w1, w2, w3);

  return servo;
}

function createMG90SHorn(sharedMats: {
  metalMat: THREE.Material;
  hornMat: THREE.Material;
}): THREE.Group {
  // Horn centered on spline hub (0, 0, 0), arm pointing toward +X, normal along +Y
  const horn = new THREE.Group();

  const hornHub = new THREE.Mesh(
    new THREE.CylinderGeometry(3.7, 3.7, 1.8, 16),
    sharedMats.hornMat
  );
  // Tapered-look single-arm horn extending +X (from hub center to +14.5mm)
  const hornArm = new THREE.Mesh(
    new THREE.BoxGeometry(14.5, 1.5, 4.0),
    sharedMats.hornMat
  );
  hornArm.position.set(7.25, 0, 0);

  const hornTip = new THREE.Mesh(
    new THREE.CylinderGeometry(2.0, 2.0, 1.5, 12),
    sharedMats.hornMat
  );
  hornTip.position.set(14.5, 0, 0);

  const hornScrew = new THREE.Mesh(
    new THREE.CylinderGeometry(1.1, 1.1, 0.9, 10),
    sharedMats.metalMat
  );
  hornScrew.position.set(0, 1.0, 0);

  horn.add(hornHub, hornArm, hornTip, hornScrew);
  return horn;
}

interface LegRig {
  id: LegId;
  coxaRoot: THREE.Group;
  femurRoot: THREE.Group;
  footRoot: THREE.Group;
  femurTorqueRing: THREE.Mesh;
  footContactRing: THREE.Mesh;
  leverLine: THREE.Line;
  dropLine: THREE.Line;
  forceArrow: THREE.Group;
  forceShaft: THREE.Mesh;
  forceCone: THREE.Mesh;
  coxaMat: THREE.MeshStandardMaterial;
  femurMat: THREE.MeshStandardMaterial;
  footMat: THREE.MeshStandardMaterial;
}

export const HexapodViewport: React.FC<HexapodViewportProps> = ({
  params,
  selectedLeg,
  onSelectLeg,
  cameraPreset,
  cameraPresetTrigger,
  stepTrigger,
  onPhysicsUpdate,
}) => {
  const mountRef = useRef<HTMLDivElement | null>(null);
  const paramsRef = useRef(params);
  paramsRef.current = params;

  const selectedLegRef = useRef(selectedLeg);
  selectedLegRef.current = selectedLeg;

  const onSelectLegRef = useRef(onSelectLeg);
  onSelectLegRef.current = onSelectLeg;

  const onPhysicsUpdateRef = useRef(onPhysicsUpdate);
  onPhysicsUpdateRef.current = onPhysicsUpdate;

  const cameraActionRef = useRef<{ preset: CameraPreset; active: boolean }>({
    preset: 'iso',
    active: false,
  });

  const cycleTimeRef = useRef(0);
  const [loadProgress, setLoadProgress] = useState(0);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [contextLost, setContextLost] = useState(false);

  // Trigger smooth camera transition when preset button pressed
  useEffect(() => {
    if (cameraPresetTrigger > 0) {
      cameraActionRef.current = { preset: cameraPreset, active: true };
    }
  }, [cameraPreset, cameraPresetTrigger]);

  // Step-by-step advance when paused
  useEffect(() => {
    if (stepTrigger > 0) {
      cycleTimeRef.current = (cycleTimeRef.current + 1 / 12) % 1;
    }
  }, [stepTrigger]);

  useEffect(() => {
    const container = mountRef.current;
    if (!container) return;

    // 1. Software WebGL detection + WebGL2 availability.
    // Three.js требует WebGL2: на старых iOS/Safari его нет, и раньше
    // создание рендерера просто падало исключением ДО загрузки моделей —
    // страница навсегда оставалась на экране «Загрузка 3D-моделей… 0%».
    // Теперь показываем понятную ошибку вместо бесконечной загрузки.
    const webglProbe = (() => {
      const probe = document.createElement('canvas').getContext('webgl2');
      if (!probe) return {supported: false, isSoftware: true};
      const ext = probe.getExtension('WEBGL_debug_renderer_info');
      const param = ext ? ext.UNMASKED_RENDERER_WEBGL : probe.RENDERER;
      const gpu = String(probe.getParameter(param));
      probe.getExtension('WEBGL_lose_context')?.loseContext();
      return {
        supported: true,
        isSoftware: /SwiftShader|llvmpipe|softpipe|Software|Basic Render/i.test(gpu),
      };
    })();
    if (!webglProbe.supported) {
      setLoadError('Этот браузер не поддерживает WebGL2, поэтому 3D-страница не может запуститься. Обновите iOS/Safari до актуальной версии и попробуйте снова.');
      return;
    }
    const isSoftwareGl = webglProbe.isSoftware;
    // Маленькие экраны (айфоны): ограничиваем разрешение рендера и отключаем
    // тени — мобильным GPU полный retina-canvas с PCFSoft-тенями даётся
    // тяжело (низкий FPS, троттлинг), а картинка почти не страдает.
    const isSmallScreen = window.matchMedia?.('(max-width: 640px)').matches ?? false;

    // 2. Scene, Camera, Renderer
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x0b1018);
    scene.fog = new THREE.FogExp2(0x0b1018, 0.00055);

    const width = container.clientWidth || window.innerWidth;
    const height = container.clientHeight || window.innerHeight;

    const camera = new THREE.PerspectiveCamera(42, width / height, 2, 4500);
    camera.position.set(275, 205, 275);

    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({
        antialias: !isSoftwareGl,
        powerPreference: 'high-performance',
      });
    } catch {
      setLoadError('Не удалось создать WebGL-контекст. Попробуйте обновить браузер или отключить экономию энергии/батареи для этой страницы.');
      return;
    }
    renderer.setSize(width, height);
    const maxPixelRatio = isSmallScreen ? 1.5 : 2;
    renderer.setPixelRatio(isSoftwareGl ? 1 : Math.min(window.devicePixelRatio, maxPixelRatio));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.12;
    renderer.shadowMap.enabled = !isSoftwareGl && !isSmallScreen;
    renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    container.appendChild(renderer.domElement);

    const handleContextLost = (e: Event) => {
      e.preventDefault();
      setContextLost(true);
    };
    const handleContextRestored = () => {
      setContextLost(false);
    };
    renderer.domElement.addEventListener('webglcontextlost', handleContextLost);
    renderer.domElement.addEventListener('webglcontextrestored', handleContextRestored);

    // 3. Studio Environment & Three-Point Lighting
    const pmrem = new THREE.PMREMGenerator(renderer);
    scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    pmrem.dispose();

    const hemi = new THREE.HemisphereLight(0x93c5fd, 0x1e293b, 0.65);
    scene.add(hemi);

    const keyLight = new THREE.DirectionalLight(0xfff3dc, 1.85);
    keyLight.position.set(240, 420, 220);
    keyLight.castShadow = !isSoftwareGl;
    keyLight.shadow.mapSize.width = 2048;
    keyLight.shadow.mapSize.height = 2048;
    keyLight.shadow.camera.near = 50;
    keyLight.shadow.camera.far = 1100;
    const d = 260;
    keyLight.shadow.camera.left = -d;
    keyLight.shadow.camera.right = d;
    keyLight.shadow.camera.top = d;
    keyLight.shadow.camera.bottom = -d;
    keyLight.shadow.bias = -0.0005;
    keyLight.shadow.normalBias = 0.02;
    scene.add(keyLight);

    const rimLight = new THREE.DirectionalLight(0x60a5fa, 0.85);
    rimLight.position.set(-280, 180, -240);
    scene.add(rimLight);

    // 4. Calibrated Metric Floor & Contact Shadow
    const maxAniso = renderer.capabilities.getMaxAnisotropy();
    const floorTex = createMetricGridTexture(maxAniso);
    const floorGeo = new THREE.PlaneGeometry(2400, 2400);
    const floorMat = new THREE.MeshStandardMaterial({
      map: floorTex,
      roughness: 0.82,
      metalness: 0.08,
    });
    const floor = new THREE.Mesh(floorGeo, floorMat);
    floor.rotation.x = -Math.PI / 2;
    floor.receiveShadow = !isSoftwareGl;
    scene.add(floor);

    const shadowTex = createContactShadowTexture();
    const contactShadow = new THREE.Mesh(
      new THREE.PlaneGeometry(340, 340),
      new THREE.MeshBasicMaterial({
        map: shadowTex,
        transparent: true,
        depthWrite: false,
        opacity: 0.65,
      })
    );
    contactShadow.rotation.x = -Math.PI / 2;
    contactShadow.position.y = 0.25;
    scene.add(contactShadow);

    // 5. OrbitControls
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.target.set(0, 52, 0);
    controls.enableDamping = !isSoftwareGl;
    controls.dampingFactor = 0.07;
    controls.minDistance = 110;
    controls.maxDistance = 950;
    controls.maxPolarAngle = Math.PI / 2 - 0.02;
    controls.update();

    const cancelAutoCam = () => {
      cameraActionRef.current.active = false;
    };
    controls.addEventListener('start', cancelAutoCam);

    // 6. Robot Hierarchy + Physics Overlays
    const robotRoot = new THREE.Group();
    scene.add(robotRoot);

    const bodyGroup = new THREE.Group();
    robotRoot.add(bodyGroup);

    const topDeckGroup = new THREE.Group();
    bodyGroup.add(topDeckGroup);

    const pillarsGroup = new THREE.Group();
    bodyGroup.add(pillarsGroup);

    const {
      group: electronicsGroup,
      batteryMesh,
      topDeckWiring,
      interDeckWires,
      extraGeometries,
      extraMaterials,
    } = createElectronicsGroup();
    bodyGroup.add(electronicsGroup);
    topDeckGroup.add(batteryMesh, topDeckWiring);

    // DC-DC board on body_top 5mm standoffs (holes at X=[-32.5, +26.5], Y_cad=[-35.25, -8.75] => X=-3, Z_three=+22)
    const dcdcMesh = new THREE.Mesh(
      new THREE.BoxGeometry(64, 10, 30),
      new THREE.MeshStandardMaterial({ color: 0x0f766e, roughness: 0.45, metalness: 0.2 })
    );
    dcdcMesh.position.set(-3, 13.4, 22);
    topDeckGroup.add(dcdcMesh);

    // Physics Overlay Group (world space)
    const overlayGroup = new THREE.Group();
    scene.add(overlayGroup);

    // Support polygon mesh + outline
    const supportPolyLineGeo = new THREE.BufferGeometry();
    const supportPolyPositions = new Float32Array(7 * 3);
    supportPolyLineGeo.setAttribute('position', new THREE.BufferAttribute(supportPolyPositions, 3));
    const supportPolyLine = new THREE.Line(
      supportPolyLineGeo,
      new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.85 })
    );
    supportPolyLine.frustumCulled = false;
    overlayGroup.add(supportPolyLine);

    const supportFillGeo = new THREE.BufferGeometry();
    const supportFillPositions = new Float32Array(6 * 3 * 3); // up to 6 triangles fan
    supportFillGeo.setAttribute('position', new THREE.BufferAttribute(supportFillPositions, 3));
    const supportFillMat = new THREE.MeshBasicMaterial({
      color: 0x38bdf8,
      transparent: true,
      opacity: 0.14,
      side: THREE.DoubleSide,
      depthWrite: false,
    });
    const supportFillMesh = new THREE.Mesh(supportFillGeo, supportFillMat);
    supportFillMesh.frustumCulled = false;
    overlayGroup.add(supportFillMesh);

    // CoM marker & plumb line
    const comSphere = new THREE.Mesh(
      new THREE.SphereGeometry(5.5, 18, 18),
      new THREE.MeshStandardMaterial({
        color: 0xf59e0b,
        emissive: 0xd97706,
        emissiveIntensity: 0.6,
        roughness: 0.3,
      })
    );
    const comFloorDisc = new THREE.Mesh(
      new THREE.RingGeometry(4.5, 8.5, 24),
      new THREE.MeshBasicMaterial({ color: 0xf59e0b, side: THREE.DoubleSide })
    );
    comFloorDisc.rotation.x = -Math.PI / 2;
    comFloorDisc.position.y = 0.8;

    const comPlumbPositions = new Float32Array(6);
    const comPlumbGeo = new THREE.BufferGeometry();
    comPlumbGeo.setAttribute('position', new THREE.BufferAttribute(comPlumbPositions, 3));
    const comPlumbLine = new THREE.Line(
      comPlumbGeo,
      new THREE.LineBasicMaterial({ color: 0xf59e0b, transparent: true, opacity: 0.75 })
    );
    overlayGroup.add(comSphere, comFloorDisc, comPlumbLine);

    // Build shared realistic MG90S materials
    const servoSharedMats = {
      caseMat: new THREE.MeshStandardMaterial({
        color: 0x1d4ed8,
        roughness: 0.38,
        metalness: 0.14,
      }),
      capMat: new THREE.MeshStandardMaterial({
        color: 0x1e40af,
        roughness: 0.34,
        metalness: 0.18,
      }),
      metalMat: new THREE.MeshStandardMaterial({
        color: 0xd1d5db,
        roughness: 0.22,
        metalness: 0.88,
      }),
      brassMat: new THREE.MeshStandardMaterial({
        color: 0xd97706,
        roughness: 0.28,
        metalness: 0.85,
      }),
      hornMat: new THREE.MeshStandardMaterial({
        color: 0xf1f5f9,
        roughness: 0.45,
        metalness: 0.05,
      }),
      wireBrown: new THREE.MeshStandardMaterial({ color: 0x78350f, roughness: 0.7 }),
      wireRed: new THREE.MeshStandardMaterial({ color: 0xdc2626, roughness: 0.7 }),
      wireOrange: new THREE.MeshStandardMaterial({ color: 0xf97316, roughness: 0.7 }),
    };

    // Build per-leg rigs
    const legRigs: Record<LegId, LegRig> = {} as never;
    const interactiveMeshes: THREE.Object3D[] = [];
    // Exact femur alignment between proximal shaft (-9.535, +9.77) and distal shaft (-40.06, -4.45)
    const femurAngleAlign = Math.PI - Math.atan2(14.22, 30.525);
    const ca = Math.cos(femurAngleAlign);
    const sa = Math.sin(femurAngleAlign);

    for (const cfg of LEG_CONFIGS) {
      const coxaRoot = new THREE.Group();
      coxaRoot.position.set(cfg.mountX, ROBOT_GEOMETRY.coxaMidY, cfg.mountZ);
      coxaRoot.rotation.y = cfg.baseYaw;
      bodyGroup.add(coxaRoot);

      const femurRoot = new THREE.Group();
      femurRoot.position.set(ROBOT_GEOMETRY.coxaLengthMm, ROBOT_GEOMETRY.coxaFemurOffsetY, 0);
      coxaRoot.add(femurRoot);

      const footRoot = new THREE.Group();
      footRoot.position.set(ROBOT_GEOMETRY.femurLengthMm, 0, 0);
      femurRoot.add(footRoot);

      // 1) Coxa MG90S servo seated on coxa screw holes (X_raw=-18.41 center, shaft at X_raw=-23.91 -> (0,0) in coxaRoot)
      // Y=+4.1 seats ears on +11.26 coxa rim and inserts brass spline into body_top horn pocket (Y=46.5..49.0 world)
      const coxaServo = createMG90SServo(servoSharedMats);
      coxaServo.position.set(5.5, 4.1, 0);
      coxaServo.rotation.y = Math.PI;
      coxaRoot.add(coxaServo);

      // White horn seated inside body_top's radial inward horn slot (moves with topDeckGroup in exploded view)
      const coxaHorn = createMG90SHorn(servoSharedMats);
      coxaHorn.position.set(cfg.mountX, 4.65, cfg.mountZ);
      coxaHorn.rotation.y = cfg.baseYaw + Math.PI;
      topDeckGroup.add(coxaHorn);

      // 2) Femur Proximal MG90S: shaft at (0, 0, -Z) matching mirrored coxa.stl horn slot on -Z
      const femurServo1 = createMG90SServo(servoSharedMats);
      femurServo1.position.set(-5.5 * ca, 5.5 * sa, -3.6);
      femurServo1.rotation.order = 'ZYX';
      femurServo1.rotation.x = -Math.PI / 2;
      femurServo1.rotation.z = -femurAngleAlign;
      femurRoot.add(femurServo1);

      // Femur-1 white horn seated inside mirrored coxa.stl -Z arch slot (arm points -X toward body)
      const femur1Horn = createMG90SHorn(servoSharedMats);
      femur1Horn.position.set(ROBOT_GEOMETRY.coxaLengthMm, 0, -23.2);
      femur1Horn.rotation.order = 'ZYX';
      femur1Horn.rotation.x = -Math.PI / 2;
      femur1Horn.rotation.z = Math.PI;
      coxaRoot.add(femur1Horn);

      // 3) Femur Distal MG90S: shaft at (femurLengthMm, 0, -Z) matching unmirrored foot.stl horn slot on -Z
      const femurServo2 = createMG90SServo(servoSharedMats);
      femurServo2.position.set(ROBOT_GEOMETRY.femurLengthMm + 5.5 * ca, -5.5 * sa, -3.6);
      femurServo2.rotation.order = 'ZYX';
      femurServo2.rotation.x = -Math.PI / 2;
      femurServo2.rotation.z = -(femurAngleAlign + Math.PI);
      femurRoot.add(femurServo2);

      // Femur-2 white horn seated inside unmirrored foot.stl -Z arch slot (arm points +X toward foot tip)
      const femur2Horn = createMG90SHorn(servoSharedMats);
      femur2Horn.position.set(0, 0, -23.2);
      femur2Horn.rotation.order = 'ZYX';
      femur2Horn.rotation.x = -Math.PI / 2;
      femur2Horn.rotation.z = 0;
      footRoot.add(femur2Horn);

      // Torque indicator ring just outside coxa arch around femur servo axis
      const torqueRingGeo = new THREE.TorusGeometry(10.5, 1.5, 10, 24);
      const torqueRingMat = new THREE.MeshBasicMaterial({ color: 0x10b981 });
      const femurTorqueRing = new THREE.Mesh(torqueRingGeo, torqueRingMat);
      femurTorqueRing.position.set(0, 0, -26.5);
      femurRoot.add(femurTorqueRing);

      // Floor contact pad ring under foot
      const footContactRing = new THREE.Mesh(
        new THREE.RingGeometry(4.5, 7.5, 24),
        new THREE.MeshBasicMaterial({
          color: 0x10b981,
          side: THREE.DoubleSide,
          transparent: true,
          opacity: 0.85,
        })
      );
      footContactRing.rotation.x = -Math.PI / 2;
      footContactRing.position.y = 0.6;
      overlayGroup.add(footContactRing);

      // Horizontal lever arm L_gor line on floor + vertical drop line from femur joint
      const leverGeo = new THREE.BufferGeometry();
      leverGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(6), 3));
      const leverLine = new THREE.Line(
        leverGeo,
        new THREE.LineBasicMaterial({ color: 0x22d3ee })
      );
      leverLine.frustumCulled = false;

      const dropGeo = new THREE.BufferGeometry();
      dropGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(6), 3));
      const dropLine = new THREE.Line(
        dropGeo,
        new THREE.LineBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.45 })
      );
      dropLine.frustumCulled = false;
      overlayGroup.add(leverLine, dropLine);

      // Ground reaction force vector arrow (upward)
      const forceArrow = new THREE.Group();
      const forceShaft = new THREE.Mesh(
        new THREE.CylinderGeometry(1.4, 1.4, 1, 10),
        new THREE.MeshBasicMaterial({ color: 0x10b981 })
      );
      forceShaft.position.y = 0.5;
      const forceCone = new THREE.Mesh(
        new THREE.ConeGeometry(3.6, 8, 12),
        new THREE.MeshBasicMaterial({ color: 0x10b981 })
      );
      forceArrow.add(forceShaft, forceCone);
      overlayGroup.add(forceArrow);

      const coxaMat = new THREE.MeshStandardMaterial({
        color: 0x334155,
        roughness: 0.5,
        metalness: 0.16,
      });
      const femurMat = new THREE.MeshStandardMaterial({
        color: 0x475569,
        roughness: 0.46,
        metalness: 0.18,
      });
      const footMat = new THREE.MeshStandardMaterial({
        color: 0x1e293b,
        roughness: 0.55,
        metalness: 0.14,
      });

      legRigs[cfg.id] = {
        id: cfg.id,
        coxaRoot,
        femurRoot,
        footRoot,
        femurTorqueRing,
        footContactRing,
        leverLine,
        dropLine,
        forceArrow,
        forceShaft,
        forceCone,
        coxaMat,
        femurMat,
        footMat,
      };
    }

    // 7. Load Real STL Models from <BASE_URL>models/*.stl
    // BASE_URL = '/robot/' в проде (vite.config.ts), модели лежат в public/models/.
    const manager = new THREE.LoadingManager();
    manager.onProgress = (_url, loaded, total) => {
      setLoadProgress(Math.round((loaded / Math.max(total, 1)) * 100));
    };
    manager.onError = (url) => {
      setLoadError(`Ошибка загрузки 3D-модели: ${url}`);
    };

    const stlLoader = new STLLoader(manager);
    const loadSTL = (path: string) =>
      new Promise<THREE.BufferGeometry>((resolve, reject) => {
        stlLoader.load(path, resolve, undefined, reject);
      });

    const disposableGeometries: THREE.BufferGeometry[] = [...extraGeometries];
    const disposableMaterials: THREE.Material[] = [...extraMaterials];

    const bodyBottomMat = new THREE.MeshStandardMaterial({
      color: 0x1e293b,
      roughness: 0.58,
      metalness: 0.14,
    });
    const bodyTopMat = new THREE.MeshStandardMaterial({
      color: 0x263244,
      roughness: 0.52,
      metalness: 0.16,
    });
    const pillarMat = new THREE.MeshStandardMaterial({
      color: 0xd97706,
      roughness: 0.36,
      metalness: 0.42,
    });
    const spacerMat = new THREE.MeshStandardMaterial({
      color: 0x94a3b8,
      roughness: 0.3,
      metalness: 0.65,
    });
    disposableMaterials.push(bodyBottomMat, bodyTopMat, pillarMat, spacerMat);

    let disposed = false;

    const modelUrl = (name: string) => `${import.meta.env.BASE_URL}models/${name}`;
    const loadAllModels = Promise.all([
      loadSTL(modelUrl('body_bottom.stl')),
      loadSTL(modelUrl('body_top.stl')),
      loadSTL(modelUrl('body_pillar.stl')),
      loadSTL(modelUrl('coxa.stl')),
      loadSTL(modelUrl('femur_v2.stl')),
      loadSTL(modelUrl('foot.stl')),
      loadSTL(modelUrl('spacer_6mm.stl')),
      loadSTL(modelUrl('spacer_7mm.stl')),
    ]);
    // Без таймаута зависшая загрузка на мобильной сети выглядела как вечная
    // страница загрузки — показываем ошибку вместо бесконечного лоадера.
    const loadTimeout = new Promise<never>((_resolve, reject) => {
      setTimeout(() => reject(new Error('MODEL_LOAD_TIMEOUT')), 60_000);
    });

    Promise.race([loadAllModels, loadTimeout])
      .then(([bbGeo, btGeo, pillarGeo, coxaGeo, femurGeo, footGeo, spacerGeo, spacer7Geo]) => {
        if (disposed) return;

        // Body bottom: rotate CAD Z-up -> Three.js Y-up
        bbGeo.rotateX(-Math.PI / 2);
        bbGeo.computeVertexNormals();
        const bbMesh = new THREE.Mesh(bbGeo, bodyBottomMat);
        bbMesh.castShadow = !isSoftwareGl;
        bbMesh.receiveShadow = !isSoftwareGl;
        bodyGroup.add(bbMesh);

        // Body top: rotate CAD Z-up -> Three.js Y-up
        btGeo.rotateX(-Math.PI / 2);
        btGeo.computeVertexNormals();
        const btMesh = new THREE.Mesh(btGeo, bodyTopMat);
        btMesh.castShadow = !isSoftwareGl;
        btMesh.receiveShadow = !isSoftwareGl;
        topDeckGroup.add(btMesh);

        // Body pillar: stand upright (local X [0..39.7] -> +Y)
        pillarGeo.rotateZ(Math.PI / 2);
        pillarGeo.translate(0, 0, -8); // center Z=16mm -> [-8..8]
        pillarGeo.computeVertexNormals();
        const pillarCoords: [number, number, number][] = [
          [55.6, -34.4, 0],
          [55.6, 34.4, Math.PI],
          [-55.6, -34.4, 0],
          [-55.6, 34.4, Math.PI],
        ];
        for (const [px, pz, rotY] of pillarCoords) {
          const pMesh = new THREE.Mesh(pillarGeo, pillarMat);
          pMesh.position.set(px, ROBOT_GEOMETRY.bodyBottomThicknessMm, pz);
          pMesh.rotation.y = rotY;
          pMesh.castShadow = !isSoftwareGl;
          pillarsGroup.add(pMesh);
        }

        // Coxa: Z-up CAD -> Y-up Three.js!
        // Put true MG90S vertical shaft (-23.91, 0.0, 11.26) at (0,0,0) so servo_box sits centered under bearing
        // and the outer arch (X=33 -> +56.91mm) straddles femur_v2!
        coxaGeo.translate(23.91, 0, -11.26);
        coxaGeo.rotateX(-Math.PI / 2);
        coxaGeo.computeVertexNormals();

        // Femur_v2: align true proximal shaft (-9.535, +9.77, 11.28) -> (0,0,0), distal -> (+33.675, 0, 0),
        // then rotate 180 deg around X so servo shafts face -Z (matching mirrored coxa.stl & unmirrored foot.stl)
        femurGeo.translate(9.535, -9.77, -11.28);
        femurGeo.rotateZ(femurAngleAlign);
        femurGeo.rotateX(Math.PI);
        femurGeo.computeVertexNormals();

        // Foot: center arch pivot (-33, 0, 11.25) -> (0,0,0), rotateX(+PI/2) so tip points -Y and horn slot faces -Z
        footGeo.translate(33.0, 0, -11.25);
        footGeo.rotateX(Math.PI / 2);
        footGeo.computeVertexNormals();

        // Spacer 6mm: cylinder axis is already Z=[0..6mm], matching transverse joint axis Z
        spacerGeo.computeVertexNormals();

        // Spacer 7mm: rotate vertical so Z=[0..7mm] -> Y=[0..7mm] under each coxa servo box
        spacer7Geo.rotateX(-Math.PI / 2);
        spacer7Geo.computeVertexNormals();

        disposableGeometries.push(
          bbGeo,
          btGeo,
          pillarGeo,
          coxaGeo,
          femurGeo,
          footGeo,
          spacerGeo,
          spacer7Geo
        );

        disposableMaterials.push(...Object.values(servoSharedMats));
        for (const cfg of LEG_CONFIGS) {
          const rig = legRigs[cfg.id];
          disposableMaterials.push(rig.coxaMat, rig.femurMat, rig.footMat);

          // Vertical 7mm spacer between body_bottom boss (Y=5.5mm) and coxa bottom (Y=13.04mm)
          const coxaBottomSpacer = new THREE.Mesh(spacer7Geo, spacerMat);
          coxaBottomSpacer.position.set(
            cfg.mountX,
            ROBOT_GEOMETRY.bodyBottomBossTopMm + 0.25,
            cfg.mountZ
          );
          coxaBottomSpacer.castShadow = !isSoftwareGl;
          bodyGroup.add(coxaBottomSpacer);

          const cMesh = new THREE.Mesh(coxaGeo, rig.coxaMat);
          cMesh.castShadow = !isSoftwareGl;
          cMesh.receiveShadow = !isSoftwareGl;
          cMesh.userData.legId = cfg.id;
          rig.coxaRoot.add(cMesh);
          interactiveMeshes.push(cMesh);

          const fMesh = new THREE.Mesh(femurGeo, rig.femurMat);
          fMesh.castShadow = !isSoftwareGl;
          fMesh.receiveShadow = !isSoftwareGl;
          fMesh.userData.legId = cfg.id;
          rig.femurRoot.add(fMesh);
          interactiveMeshes.push(fMesh);

          const tMesh = new THREE.Mesh(footGeo, rig.footMat);
          tMesh.castShadow = !isSoftwareGl;
          tMesh.receiveShadow = !isSoftwareGl;
          tMesh.userData.legId = cfg.id;
          rig.footRoot.add(tMesh);
          interactiveMeshes.push(tMesh);

          // 6mm spacers on the +Z bearing sides (femur inside foot arch & inside coxa arch)
          const s2 = new THREE.Mesh(spacerGeo, spacerMat);
          s2.position.set(0, 0, 11.3);
          rig.footRoot.add(s2);

          const cs2 = new THREE.Mesh(spacerGeo, spacerMat);
          cs2.position.set(0, 0, 11.3);
          rig.femurRoot.add(cs2);
        }

        if (!isSoftwareGl) {
          renderer.compile(scene, camera);
        }
      })
      .catch((err) => {
        console.error('Failed to load STL models:', err);
        if (err instanceof Error && err.message === 'MODEL_LOAD_TIMEOUT') {
          setLoadError('Загрузка 3D-моделей заняла больше 60 секунд — проверьте соединение и обновите страницу.');
        } else {
          setLoadError('Не удалось загрузить STL-модели робота.');
        }
      });

    // 8. Click Raycasting to select any leg directly in 3D
    const raycaster = new THREE.Raycaster();
    const pointer = new THREE.Vector2();
    let pointerDownPos = { x: 0, y: 0 };

    const onPointerDown = (e: PointerEvent) => {
      pointerDownPos = { x: e.clientX, y: e.clientY };
    };

    const onPointerUp = (e: PointerEvent) => {
      const dist = Math.hypot(e.clientX - pointerDownPos.x, e.clientY - pointerDownPos.y);
      if (dist > 6) return; // Ignore orbit drags
      const rect = renderer.domElement.getBoundingClientRect();
      pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(interactiveMeshes, false);
      if (hits.length > 0) {
        const hitLeg = hits[0].object.userData.legId as LegId | undefined;
        if (hitLeg) {
          onSelectLegRef.current(hitLeg);
        }
      }
    };

    renderer.domElement.addEventListener('pointerdown', onPointerDown);
    renderer.domElement.addEventListener('pointerup', onPointerUp);

    // 9. Resize handling
    const handleResize = () => {
      if (!container) return;
      const w = container.clientWidth || window.innerWidth;
      const h = container.clientHeight || window.innerHeight;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h);
    };
    window.addEventListener('resize', handleResize);

    // 10. Animation Loop with software WebGL pacing
    let frameId = 0;
    let lastTime = performance.now();
    let lastHudEmit = 0;

    function afterDraw(cb: () => void) {
      const gl = renderer.getContext() as WebGL2RenderingContext;
      const sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
      gl.flush();
      const poll = () => {
        if (disposed) return;
        const state = sync && gl.getSyncParameter(sync, gl.SYNC_STATUS);
        if (state === gl.UNSIGNALED) {
          frameId = window.setTimeout(poll, 5);
        } else {
          if (sync) gl.deleteSync(sync);
          frameId = window.setTimeout(cb, 80);
        }
      };
      frameId = window.setTimeout(poll, 5);
    }

    const tick = (now: number) => {
      if (disposed) return;
      const dt = Math.min((now - lastTime) / 1000, 0.1);
      lastTime = now;

      const curParams = paramsRef.current;

      if (curParams.playing && curParams.gait !== 'static' && curParams.direction !== 'idle') {
        cycleTimeRef.current = (cycleTimeRef.current + dt * curParams.speedHz) % 1;
      }

      // Compute physics & kinematics frame
      const summary = stepHexapodSimulation(cycleTimeRef.current, curParams);

      // Smoothly position body & exploded view
      const explodeOffset = curParams.exploded * 56;
      bodyGroup.position.set(0, curParams.bodyHeightMm + summary.bodyBobMm, 0);
      bodyGroup.rotation.set(summary.bodyRollRad, 0, summary.bodyPitchRad);

      topDeckGroup.position.y = ROBOT_GEOMETRY.bodyTopBaseY + explodeOffset;
      pillarsGroup.position.y = explodeOffset * 0.45;
      batteryMesh.position.set(2.5 + curParams.comOffsetXMm * 0.8, 13.4, -25);
      interDeckWires.visible = curParams.exploded < 0.25;

      // Update CoM visual
      comSphere.position.set(summary.comWorld[0], summary.comWorld[1], summary.comWorld[2]);
      comFloorDisc.position.set(summary.comWorld[0], 0.8, summary.comWorld[2]);
      (comSphere.material as THREE.MeshStandardMaterial).color.setHex(
        summary.isStaticallyStable ? 0xf59e0b : 0xef4444
      );
      (comFloorDisc.material as THREE.MeshBasicMaterial).color.setHex(
        summary.isStaticallyStable ? 0xf59e0b : 0xef4444
      );

      const cpArr = comPlumbGeo.attributes.position.array as Float32Array;
      cpArr[0] = summary.comWorld[0];
      cpArr[1] = summary.comWorld[1];
      cpArr[2] = summary.comWorld[2];
      cpArr[3] = summary.comWorld[0];
      cpArr[4] = 0.8;
      cpArr[5] = summary.comWorld[2];
      comPlumbGeo.attributes.position.needsUpdate = true;
      comSphere.visible = curParams.showSupportPolygon;
      comFloorDisc.visible = curParams.showSupportPolygon;
      comPlumbLine.visible = curParams.showSupportPolygon;

      // Update Support Polygon
      const hull = summary.supportPolygon;
      const showPoly = curParams.showSupportPolygon && hull.length >= 3;
      supportPolyLine.visible = showPoly;
      supportFillMesh.visible = showPoly;
      if (showPoly) {
        const lineArr = supportPolyLineGeo.attributes.position.array as Float32Array;
        const count = Math.min(hull.length, 6);
        for (let i = 0; i < count; i++) {
          lineArr[i * 3] = hull[i][0];
          lineArr[i * 3 + 1] = 0.9;
          lineArr[i * 3 + 2] = hull[i][1];
        }
        lineArr[count * 3] = hull[0][0];
        lineArr[count * 3 + 1] = 0.9;
        lineArr[count * 3 + 2] = hull[0][1];
        supportPolyLineGeo.setDrawRange(0, count + 1);
        supportPolyLineGeo.attributes.position.needsUpdate = true;

        const fillArr = supportFillGeo.attributes.position.array as Float32Array;
        let triIdx = 0;
        for (let i = 1; i < count - 1; i++) {
          fillArr[triIdx++] = hull[0][0];
          fillArr[triIdx++] = 0.7;
          fillArr[triIdx++] = hull[0][1];

          fillArr[triIdx++] = hull[i][0];
          fillArr[triIdx++] = 0.7;
          fillArr[triIdx++] = hull[i][1];

          fillArr[triIdx++] = hull[i + 1][0];
          fillArr[triIdx++] = 0.7;
          fillArr[triIdx++] = hull[i + 1][1];
        }
        supportFillGeo.setDrawRange(0, (count - 2) * 3);
        supportFillGeo.attributes.position.needsUpdate = true;
        supportFillMat.color.setHex(summary.isStaticallyStable ? 0x38bdf8 : 0xef4444);
        (supportPolyLine.material as THREE.LineBasicMaterial).color.setHex(
          summary.isStaticallyStable ? 0x38bdf8 : 0xef4444
        );
      }

      // Update each of the 6 legs + physics vectors
      const curSelected = selectedLegRef.current;
      for (const cfg of LEG_CONFIGS) {
        const legState = summary.legs[cfg.id];
        const rig = legRigs[cfg.id];

        rig.coxaRoot.rotation.y = cfg.baseYaw + legState.coxaAngle;
        rig.femurRoot.rotation.z = legState.femurAngle;
        rig.footRoot.rotation.z = legState.tibiaAngle;

        // Slight exploded separation along leg radial axis
        rig.femurRoot.position.x = ROBOT_GEOMETRY.coxaLengthMm + curParams.exploded * 24;
        rig.footRoot.position.x = ROBOT_GEOMETRY.femurLengthMm + curParams.exploded * 24;

        // Color feedback for torque / selection
        const targetColor =
          legState.status === 'overload'
            ? _colorOverload
            : legState.status === 'caution'
              ? _colorCaution
              : _colorSafe;

        (rig.femurTorqueRing.material as THREE.MeshBasicMaterial).color.copy(targetColor);
        rig.femurTorqueRing.visible = curParams.showTorqueColors;

        const isSel = cfg.id === curSelected;
        if (curParams.showTorqueColors) {
          rig.femurMat.emissive.copy(targetColor);
          rig.femurMat.emissiveIntensity = legState.status === 'overload' ? 0.35 : isSel ? 0.22 : 0.1;
          rig.coxaMat.emissive.setHex(isSel ? 0xf59e0b : 0x000000);
          rig.coxaMat.emissiveIntensity = isSel ? 0.25 : 0;
        } else {
          rig.femurMat.emissive.setHex(isSel ? 0xf59e0b : 0x000000);
          rig.femurMat.emissiveIntensity = isSel ? 0.25 : 0;
          rig.coxaMat.emissive.setHex(isSel ? 0xf59e0b : 0x000000);
          rig.coxaMat.emissiveIntensity = isSel ? 0.2 : 0;
        }

        // Contact ring on floor
        rig.footContactRing.visible = legState.inStance && curParams.exploded < 0.05;
        rig.footContactRing.position.set(
          legState.footTipWorld[0],
          0.6,
          legState.footTipWorld[2]
        );
        (rig.footContactRing.material as THREE.MeshBasicMaterial).color.copy(
          legState.inStance ? targetColor : _colorSwing
        );

        // Ground Reaction Force Arrow
        const showForce =
          curParams.showForceVectors && legState.inStance && legState.groundReactionGrams > 10 && curParams.exploded < 0.05;
        rig.forceArrow.visible = showForce;
        if (showForce) {
          const arrowLen = Math.max(12, Math.min(85, legState.groundReactionGrams * 0.14));
          rig.forceArrow.position.set(legState.footTipWorld[0], 0.8, legState.footTipWorld[2]);
          rig.forceShaft.scale.set(1, arrowLen, 1);
          rig.forceShaft.position.y = arrowLen * 0.5;
          rig.forceCone.position.y = arrowLen + 3.5;
          (rig.forceShaft.material as THREE.MeshBasicMaterial).color.copy(targetColor);
          (rig.forceCone.material as THREE.MeshBasicMaterial).color.copy(targetColor);
        }

        // Horizontal Lever Arm L_gor visualization (femur axis projection -> foot tip)
        const showLever = curParams.showLeverArms && curParams.exploded < 0.05;
        rig.leverLine.visible = showLever;
        rig.dropLine.visible = showLever;
        if (showLever) {
          const fx = legState.femurAxisWorld[0];
          const fy = legState.femurAxisWorld[1] + curParams.bodyHeightMm * 0; // already world Y
          const fz = legState.femurAxisWorld[2];
          const tx = legState.footTipWorld[0];
          const tz = legState.footTipWorld[2];

          const lArr = rig.leverLine.geometry.attributes.position.array as Float32Array;
          lArr[0] = fx;
          lArr[1] = 1.6;
          lArr[2] = fz;
          lArr[3] = tx;
          lArr[4] = 1.6;
          lArr[5] = tz;
          rig.leverLine.geometry.attributes.position.needsUpdate = true;
          (rig.leverLine.material as THREE.LineBasicMaterial).color.setHex(
            isSel ? 0xf59e0b : 0x22d3ee
          );

          const dArr = rig.dropLine.geometry.attributes.position.array as Float32Array;
          dArr[0] = fx;
          dArr[1] = fy;
          dArr[2] = fz;
          dArr[3] = fx;
          dArr[4] = 1.6;
          dArr[5] = fz;
          rig.dropLine.geometry.attributes.position.needsUpdate = true;
        }
      }

      // Smooth damped camera preset transitions
      if (cameraActionRef.current.active) {
        const p = cameraActionRef.current.preset;
        if (p === 'iso') {
          _camTargetPos.set(275, 205, 275);
          _camTargetLook.set(0, 52, 0);
        } else if (p === 'side') {
          _camTargetPos.set(0, 92, 340);
          _camTargetLook.set(0, 48, 0);
        } else if (p === 'top') {
          _camTargetPos.set(0, 430, 12);
          _camTargetLook.set(0, 30, 0);
        } else if (p === 'leg') {
          const selCfg = LEG_CONFIGS.find((c) => c.id === curSelected) ?? LEG_CONFIGS[4];
          const signZ = selCfg.mountZ >= 0 ? 1 : -1;
          _camTargetPos.set(selCfg.mountX + 125, 115, selCfg.mountZ + signZ * 165);
          _camTargetLook.set(selCfg.mountX + 20, 42, selCfg.mountZ + signZ * 35);
        }

        const k = 6;
        const alpha = 1 - Math.exp(-k * dt);
        camera.position.lerp(_camTargetPos, alpha);
        controls.target.lerp(_camTargetLook, alpha);
        if (
          camera.position.distanceTo(_camTargetPos) < 1.2 &&
          controls.target.distanceTo(_camTargetLook) < 0.8
        ) {
          cameraActionRef.current.active = false;
        }
      }

      controls.update();
      renderer.render(scene, camera);

      // Throttle React telemetry callbacks (~15 Hz) so UI stays silky smooth
      if (now - lastHudEmit > 66) {
        lastHudEmit = now;
        onPhysicsUpdateRef.current(summary);
      }

      if (isSoftwareGl) {
        afterDraw(() => tick(performance.now()));
      } else {
        frameId = requestAnimationFrame(tick);
      }
    };

    if (isSoftwareGl) {
      frameId = window.setTimeout(() => tick(performance.now()), 16);
    } else {
      frameId = requestAnimationFrame(tick);
    }

    return () => {
      disposed = true;
      cancelAnimationFrame(frameId);
      clearTimeout(frameId);
      window.removeEventListener('resize', handleResize);
      controls.removeEventListener('start', cancelAutoCam);
      renderer.domElement.removeEventListener('pointerdown', onPointerDown);
      renderer.domElement.removeEventListener('pointerup', onPointerUp);
      renderer.domElement.removeEventListener('webglcontextlost', handleContextLost);
      renderer.domElement.removeEventListener('webglcontextrestored', handleContextRestored);

      controls.dispose();
      floorTex.dispose();
      shadowTex.dispose();
      floorGeo.dispose();
      floorMat.dispose();
      supportPolyLineGeo.dispose();
      supportFillGeo.dispose();
      supportFillMat.dispose();
      comPlumbGeo.dispose();
      disposableGeometries.forEach((g) => g.dispose());
      disposableMaterials.forEach((m) => m.dispose());
      renderer.dispose();
      if (renderer.domElement.parentNode === container) {
        container.removeChild(renderer.domElement);
      }
    };
  }, []);

  return (
    <div className="relative w-full h-full bg-[#0b1018]">
      <div ref={mountRef} className="w-full h-full cursor-grab active:cursor-grabbing" />

      {loadProgress < 100 && !loadError && (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-[#0b1018]/90 z-20">
          <div className="flex flex-col items-center gap-3 px-6 py-4 rounded-xl bg-[#111927] border border-slate-800">
            <div className="text-sm font-medium text-slate-200">
              Загрузка 3D-моделей FridayRaspberry
            </div>
            <div className="w-56 h-1.5 bg-slate-800 rounded-full overflow-hidden">
              <div
                className="h-full bg-amber-500 transition-all duration-150"
                style={{ width: `${loadProgress}%` }}
              />
            </div>
            <div className="text-xs font-mono-num text-slate-400">{loadProgress}%</div>
          </div>
        </div>
      )}

      {(loadError || contextLost) && (
        <div className="absolute inset-0 flex items-center justify-center bg-[#0b1018]/95 z-30 p-6">
          <div className="max-w-md px-5 py-4 rounded-xl bg-[#111927] border border-red-900/60 text-sm text-red-200">
            {loadError || 'Контекст WebGL был потерян. Попробуйте обновить страницу.'}
          </div>
        </div>
      )}
    </div>
  );
};

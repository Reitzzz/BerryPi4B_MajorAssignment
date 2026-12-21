import T from './vendor/three.js';
import { $, colors, icon } from './ui.js';

export function createModel({ onLost } = {}) {
const {
  Scene, Group, Mesh, BoxGeometry, Vector3, OrthographicCamera, WebGLRenderer,
  MeshStandardMaterial, MeshBasicMaterial, DirectionalLight, HemisphereLight,
  CanvasTexture, SRGBColorSpace, PlaneGeometry, CylinderGeometry, RingGeometry, DoubleSide
} = T;

const _tempNormal = new Vector3();

function getUv(faceDirVector, normal, uvAxis, projectionAxis, radius, sideLength) {
  const totArcLength = 2 * Math.PI * radius / 4;
  const centerLength = Math.max(sideLength - 2 * radius, 0);
  const halfArc = Math.PI / 4;
  _tempNormal.copy(normal);
  _tempNormal[projectionAxis] = 0;
  _tempNormal.normalize();
  const arcUvRatio = 0.5 * totArcLength / (totArcLength + centerLength);
  const arcAngleRatio = 1.0 - (_tempNormal.angleTo(faceDirVector) / halfArc);
  if (Math.sign(_tempNormal[uvAxis]) === 1) {
    return arcAngleRatio * arcUvRatio;
  }
  const lenUv = centerLength / (totArcLength + centerLength);
  return lenUv + arcUvRatio + arcUvRatio * (1.0 - arcAngleRatio);
}

class RoundedBoxGeometry extends BoxGeometry {
  constructor(width = 1, height = 1, depth = 1, segments = 2, radius = 0.1) {
    segments = segments * 2 + 1;
    radius = Math.min(width / 2, height / 2, depth / 2, radius);
    super(1, 1, 1, segments, segments, segments);
    if (segments === 1) return;
    const geometry2 = this.toNonIndexed();
    this.index = null;
    this.attributes.position = geometry2.attributes.position;
    this.attributes.normal = geometry2.attributes.normal;
    this.attributes.uv = geometry2.attributes.uv;
    const position = new Vector3();
    const normal = new Vector3();
    const box = new Vector3(width, height, depth).divideScalar(2).subScalar(radius);
    const positions = this.attributes.position.array;
    const normals = this.attributes.normal.array;
    const uvs = this.attributes.uv.array;
    const faceTris = positions.length / 6;
    const faceDirVector = new Vector3();
    const halfSegmentSize = 0.5 / segments;
    for (let i = 0, j = 0; i < positions.length; i += 3, j += 2) {
      position.fromArray(positions, i);
      normal.copy(position);
      normal.x -= Math.sign(normal.x) * halfSegmentSize;
      normal.y -= Math.sign(normal.y) * halfSegmentSize;
      normal.z -= Math.sign(normal.z) * halfSegmentSize;
      normal.normalize();
      positions[i + 0] = box.x * Math.sign(position.x) + normal.x * radius;
      positions[i + 1] = box.y * Math.sign(position.y) + normal.y * radius;
      positions[i + 2] = box.z * Math.sign(position.z) + normal.z * radius;
      normals[i + 0] = normal.x;
      normals[i + 1] = normal.y;
      normals[i + 2] = normal.z;
      const side = Math.floor(i / faceTris);
      switch (side) {
        case 0:
          faceDirVector.set(1, 0, 0);
          uvs[j + 0] = getUv(faceDirVector, normal, 'z', 'y', radius, depth);
          uvs[j + 1] = 1.0 - getUv(faceDirVector, normal, 'y', 'z', radius, height);
          break;
        case 1:
          faceDirVector.set(-1, 0, 0);
          uvs[j + 0] = 1.0 - getUv(faceDirVector, normal, 'z', 'y', radius, depth);
          uvs[j + 1] = 1.0 - getUv(faceDirVector, normal, 'y', 'z', radius, height);
          break;
        case 2:
          faceDirVector.set(0, 1, 0);
          uvs[j + 0] = 1.0 - getUv(faceDirVector, normal, 'x', 'z', radius, width);
          uvs[j + 1] = getUv(faceDirVector, normal, 'z', 'x', radius, depth);
          break;
        case 3:
          faceDirVector.set(0, -1, 0);
          uvs[j + 0] = 1.0 - getUv(faceDirVector, normal, 'x', 'z', radius, width);
          uvs[j + 1] = 1.0 - getUv(faceDirVector, normal, 'z', 'x', radius, depth);
          break;
        case 4:
          faceDirVector.set(0, 0, 1);
          uvs[j + 0] = 1.0 - getUv(faceDirVector, normal, 'x', 'y', radius, width);
          uvs[j + 1] = 1.0 - getUv(faceDirVector, normal, 'y', 'x', radius, height);
          break;
        case 5:
          faceDirVector.set(0, 0, -1);
          uvs[j + 0] = getUv(faceDirVector, normal, 'x', 'y', radius, width);
          uvs[j + 1] = 1.0 - getUv(faceDirVector, normal, 'y', 'x', radius, height);
          break;
      }
    }
  }
}

const EDGE_X = -2.68;
const FLOOR_Y = -1.08;
const HINGE_Y = 0.425;
const HINGE_Z = -1.64;
const SHOCK_DURATION = 0.28;

const canvas = $('scene'), view = $('viewport');
const world = new Scene(), cam = new OrthographicCamera(-4, 4, 3, -3, 0.1, 100);
const renderer = new WebGLRenderer({ canvas, antialias: true, alpha: true, preserveDrawingBuffer: true });

let lowPerf = false;
const reducedQuery = matchMedia('(prefers-reduced-motion: reduce)');
const isReduced = () => reducedQuery.matches;
const applyPixelRatio = () => renderer.setPixelRatio(lowPerf ? 1 : Math.min(2, window.devicePixelRatio || 1));
applyPixelRatio();

const group = (p, x = 0, y = 0, z = 0) => { const m = new Group(); m.position.set(x, y, z); p.add(m); return m; };

// 倾倒围绕底面左接触边旋转；冲击微振仅作用于显示层，不修改采样值。
const shakeGroup = group(world);
const tiltPivot = group(shakeGroup, EDGE_X, FLOOR_Y, 0);
const pivot = group(tiltPivot, -EDGE_X, -FLOOR_Y, 0);
const body = group(pivot);
const lid = group(pivot, 0, HINGE_Y, HINGE_Z);
const cover = group(lid, 0, -HINGE_Y, -HINGE_Z);
const inner = group(pivot);

const mat = (color, metalness = 0.14, roughness = 0.62) => new MeshStandardMaterial({ color, metalness, roughness });
const shell = mat(0x36393e), rubber = mat(0x141619), seam = mat(0x08090c), edge = mat(0x44484e);
const metal = mat(0x85898b, 0.54, 0.3), iron = mat(0x595d63, 0.46, 0.39), orange = mat(0xff570d, 0.07, 0.4);
const bright = mat(0xff742a), ink = mat(0x202328), foam = mat(0x232629), pcb = mat(0x208367), copper = mat(0xf4aa35);
const geometries = new Map();

function mesh(p, geo, m, x, y, z) {
  const ob = new Mesh(geo, m);
  ob.position.set(x, y, z);
  p.add(ob);
  return ob;
}
function box(p, m, x, y, z, w, h, d, r = 0.025) {
  const key = [w, h, d, r].join('/');
  if (!geometries.has(key)) geometries.set(key, r ? new RoundedBoxGeometry(w, h, d, 2, r) : new BoxGeometry(w, h, d));
  return mesh(p, geometries.get(key), m, x, y, z);
}
function pin(p, m, x, y, z, r, d, axis = 'z') {
  const o = mesh(p, new CylinderGeometry(r, r, d, 24), m, x, y, z);
  if (axis === 'z') o.rotation.x = Math.PI / 2;
  if (axis === 'x') o.rotation.z = Math.PI / 2;
  return o;
}
function decal(p, x, y, z, w, h, face, drawFn) {
  const c = document.createElement('canvas');
  c.width = 1024;
  c.height = Math.round(1024 * h / w);
  const ctx = c.getContext('2d');
  drawFn(ctx, c.width, c.height);
  const tex = new CanvasTexture(c);
  tex.colorSpace = SRGBColorSpace;
  tex.anisotropy = 8;
  const o = mesh(p, new PlaneGeometry(w, h), new MeshBasicMaterial({ map: tex, transparent: true, depthWrite: false }), x, y, z);
  if (face === 'top') o.rotation.x = -Math.PI / 2;
  if (face === 'side') o.rotation.y = Math.PI / 2;
  return o;
}

// 模压箱体外壳（中空箱腔四壁 + 密封沿，开盖可直接看到内部组件）
box(body, shell, 0, -0.78, 0, 5.25, 0.47, 3.18, 0.14);
box(body, shell, 0, -0.22, 1.47, 5.25, 1.24, 0.24, 0.08);
box(body, shell, 0, -0.22, -1.47, 5.25, 1.24, 0.24, 0.08);
box(body, shell, 2.505, -0.22, 0, 0.24, 1.24, 3.18, 0.08);
box(body, shell, -2.505, -0.22, 0, 0.24, 1.24, 3.18, 0.08);
box(body, ink, 0, -0.96, 0, 5.21, 0.18, 3.15, 0.09);
for (const z of [-1.525, 1.525]) {
  box(body, ink, 0, 0.32, z, 5.39, 0.16, 0.24, 0.06);
  box(body, seam, 0, 0.421, z, 5.37, 0.085, 0.22, 0.035);
}
for (const x of [-2.575, 2.575]) {
  box(body, ink, x, 0.32, 0, 0.24, 0.16, 3.29, 0.06);
  box(body, seam, x, 0.421, 0, 0.22, 0.085, 3.27, 0.035);
}
box(cover, shell, 0, 0.742, 0, 5.28, 0.567, 3.2, 0.16);
box(cover, edge, 0, 0.51, 0, 5.39, 0.112, 3.28, 0.056);
box(cover, foam, 0, 0.451, 0, 4.78, 0.045, 2.7);
box(cover, rubber, 0, 1.017, 0, 3.09, 0.05, 2.27, 0.02);
box(cover, ink, 0, 1.045, 0, 3.025, 0.048, 2.205, 0.023);
box(cover, shell, 0, 1.067, 0, 2.96, 0.024, 2.145, 0.01);
for (const s of [-1, 1]) {
  for (const j of [-1, 1]) {
    const x = 2.36 * s, z = j * 1.32;
    box(body, ink, x, -0.285, z, 0.65, 1.51, 0.65, 0.13);
    box(cover, ink, x, 0.77, z, 0.65, 0.623, 0.65, 0.12);
    box(body, rubber, x, -0.919, z, 0.69, 0.32, 0.71, 0.10);
    box(cover, rubber, x, 1.008, z, 0.66, 0.19, 0.69, 0.09);
    box(cover, orange, x, 0.848, z, 0.683, 0.193, 0.692, 0.06);
    box(body, orange, x, -0.76, z, 0.686, 0.125, 0.697, 0.042);
    for (const y of [-0.53, -0.34, -0.15, 0.04]) box(body, shell, x, y, 1.65 * j, 0.4, 0.055, 0.052, 0.02);
    for (const y of [-0.48, -0.23, 0.02]) box(body, shell, 2.693 * s, y, z, 0.046, 0.062, 0.39);
    box(cover, rubber, s * 2.17, 1.034, j * 0.95, 0.35, 0.147, 0.31, 0.065);
    pin(cover, metal, s * 2.17, 1.11, j * 0.95, 0.077, 0.016, 'y');
    pin(cover, rubber, s * 2.17, 1.123, j * 0.95, 0.033, 0.015, 'y');
  }
  for (const x of [1.69, 1.93, 2.46]) {
    box(cover, edge, x * s, 1.006, 0, 0.111, 0.15, x === 2.46 ? 2.05 : 2.85, 0.053);
  }
  for (const z of [-0.83, 0.83]) {
    box(body, ink, 2.613 * s, -0.27, z, 0.133, 1.25, 0.155, 0.06);
    box(cover, ink, 2.618 * s, 0.765, z, 0.127, 0.493, 0.155, 0.053);
  }
  for (const z of [-1.18, 1.18]) box(cover, shell, 0, 1.025, z, 3.11, 0.085, 0.11, 0.04);
  // 铰链、卡扣与把手
  const x = 1.49 * s;
  box(body, rubber, x, -0.142, 1.597, 0.72, 1.22, 0.128, 0.062);
  box(body, ink, x, 0.095, 1.68, 0.623, 0.76, 0.13, 0.048);
  box(cover, rubber, x, 0.672, 1.622, 0.718, 0.395, 0.161, 0.06);
  box(cover, iron, x, 0.684, 1.712, 0.516, 0.17, 0.073);
  pin(cover, metal, x, 0.689, 1.747, 0.043, 0.469, 'x');
  box(body, iron, x, 0.231, 1.761, 0.472, 0.396, 0.082, 0.04);
  box(body, rubber, x, 0.026, 1.822, 0.539, 0.554, 0.155, 0.068);
  box(body, shell, x, 0.058, 1.896, 0.432, 0.397, 0.058);
  box(body, orange, x, 0.053, 1.929, 0.365, 0.215, 0.065);
  for (const k of [-1, 0, 1]) box(body, bright, x + k * 0.081, 0.05, 1.966, 0.027, 0.135, 0.014);
  pin(body, metal, x, -0.239, 1.822, 0.045, 0.529, 'x');
  for (const k of [-1, 1]) pin(body, metal, x + 0.18 * k, -0.466, 1.682, 0.05, 0.05);
  box(body, ink, 0.777 * s, -0.24, 1.65, 0.348, 0.702, 0.215, 0.06);
  box(body, iron, 0.777 * s, -0.183, 1.803, 0.226, 0.331, 0.234, 0.05);
  pin(body, metal, 0.777 * s, -0.178, 1.925, 0.074, 0.035);
  box(body, rubber, 0.777 * s, -0.41, 1.904, 0.206, 0.541, 0.227, 0.072);
  pin(body, rubber, s * 1.54, HINGE_Y, HINGE_Z, 0.13, 0.81, 'x');
  pin(body, iron, s * 1.54, HINGE_Y, HINGE_Z, 0.052, 0.836, 'x');
  box(body, ink, s * 2.644, -0.209, 0, 0.058, 0.847, 1.34);
}
box(body, rubber, 0, -0.685, 1.908, 1.76, 0.243, 0.252, 0.088);
box(body, ink, 0, -0.682, 1.925, 1.144, 0.25, 0.265, 0.085);
for (let j = -5; j <= 5; j++) box(body, rubber, j * 0.09, -0.684, 1.944, 0.043, 0.225, 0.248);

// 正面状态面板：底座随外壳透明，声光与按钮引脚挂在 pivot 下确保透视模式也实时同步
box(body, ink, 0, 0.067, 1.627, 1.063, 0.384, 0.098, 0.043);
for (let j = -1; j <= 1; j++) pin(body, iron, j * 0.277, 0.063, 1.69, 0.078, 0.046);
const ledMat = new MeshBasicMaterial({ color: 0x333333 });
const btnMat = new MeshStandardMaterial({ color: 0x85898b, metalness: 0.54, roughness: 0.3 });
const buzzMat = new MeshBasicMaterial({ color: 0x141619 });
const ledPin = pin(pivot, ledMat, -0.277, 0.063, 1.719, 0.054, 0.02);
const btnPin = pin(pivot, btnMat, 0, 0.063, 1.719, 0.047, 0.018);
const buzzPin = pin(pivot, buzzMat, 0.277, 0.063, 1.719, 0.054, 0.02);
void ledPin;
void buzzPin;

const glowCanvas = document.createElement('canvas');
glowCanvas.width = glowCanvas.height = 128;
const gctx = glowCanvas.getContext('2d');
const ggrad = gctx.createRadialGradient(64, 64, 6, 64, 64, 64);
ggrad.addColorStop(0, '#ffffffee');
ggrad.addColorStop(0.45, '#ffffff66');
ggrad.addColorStop(1, '#ffffff00');
gctx.fillStyle = ggrad;
gctx.fillRect(0, 0, 128, 128);
const ledHaloMat = new MeshBasicMaterial({
  map: new CanvasTexture(glowCanvas), color: 0x46ffaa, transparent: true, opacity: 0.72, depthWrite: false
});
const ledHalo = mesh(pivot, new PlaneGeometry(0.44, 0.44), ledHaloMat, -0.277, 0.063, 1.735);
ledHalo.visible = false;

const buzzRingMat = new MeshBasicMaterial({
  color: 0xff742a, transparent: true, opacity: 0.85, side: DoubleSide, depthWrite: false
});
const buzzRing = mesh(pivot, new RingGeometry(0.08, 0.115, 28), buzzRingMat, 0.277, 0.063, 1.738);
buzzRing.visible = false;

decal(cover, 0, 1.082, 0, 2.85, 1.84, 'top', (c) => {
  c.fillStyle = '#ff6426';
  for (let i = 0; i < 3; i++) { c.save(); c.transform(1, 0, -0.33, 1, 92 + i * 65, 119); c.fillRect(0, 0, 47, 126); c.restore(); }
  c.fillStyle = '#eef0ea'; c.font = 'bold 157px Arial'; c.fillText('BX-01', 315, 240);
  c.fillStyle = '#ff672c'; c.fillRect(61, 295, 900, 8);
  c.fillStyle = '#ddded9'; c.font = 'bold 52px Arial'; c.fillText('TRANSPORT RECORDER', 65, 396);
  c.fillStyle = '#a6a9ac'; c.font = '34px Consolas'; c.fillText('S/N   EF8E-3B2A     /     01', 67, 524);
  for (let i = 0; i < 36; i++) c.fillRect(695 + i * 7, 478, i % 3 ? 3 : 6, 66);
});
decal(body, 2.677, -0.209, 0, 1.2, 0.72, 'side', (c) => {
  c.fillStyle = '#e3e6e2'; c.font = 'bold 310px Arial'; c.fillText('↑↑', 48, 288); c.font = 'bold 82px Arial'; c.fillText('THIS SIDE UP', 42, 486);
  c.fillStyle = '#ff692d'; c.fillRect(700, 65, 251, 470); c.fillStyle = '#202124'; c.font = 'bold 333px Arial'; c.fillText('!', 766, 420);
});
decal(body, -2.63, -0.21, 0, 1.1, 0.58, 'side', (c) => {
  c.fillStyle = '#ff6827'; c.fillRect(35, 22, 914, 18); c.fillStyle = 'white'; c.font = 'bold 250px Arial'; c.fillText('BX-01', 32, 368);
}).rotation.y *= -1;

// 概念装配内部结构（树莓派 4B + MPU6500 + DS18B20 + KY-032）
const insert = box(body, foam, 0, 0.372, 0, 4.93, 0.106, 2.917, 0.05);
box(inner, ink, 0, -0.56, 0, 4.87, 0.14, 2.91);
box(inner, iron, 0.54, -0.147, -0.35, 2.45, 0.72, 1.5, 0.1);
box(inner, ink, 0.54, 0.214, -0.35, 2.09, 0.046, 1.22);
for (let i = -3; i <= 3; i++) box(inner, shell, 0.53 + i * 0.243, 0.276, -0.35, 0.125, 0.131, 1.012);
box(inner, pcb, -1.37, 0.18, -0.26, 1.42, 0.08, 1.96);
for (let i = 0; i < 18; i++) pin(inner, copper, -1.987, 0.276, -1 + i * 0.09, 0.026, 0.13, 'y');
box(inner, metal, -1.37, 0.253, -0.56, 0.59, 0.11, 0.6);
box(inner, ink, -1.323, 0.26, 0.09, 0.43, 0.09, 0.374);
for (const x of [-1.8, -1.27]) box(inner, metal, x, 0.314, 0.595, 0.397, 0.27, 0.46);
box(inner, pcb, -1.16, 0.17, 1.056, 0.679, 0.09, 0.46);
box(inner, seam, -1.16, 0.254, 1.056, 0.235, 0.08, 0.224);
box(inner, orange, 2.096, 0.2, -0.95, 0.24, 0.254, 0.596);
pin(inner, metal, 2.096, 0.212, -0.381, 0.095, 0.799);
box(inner, copper, 1.11, 0.326, 1.247, 0.763, 0.05, 0.272);
box(inner, ink, 1.11, 0.428, 1.247, 0.52, 0.157, 0.234);

const anchors = [[-1.16, 0.33, 1.056], [2.096, 0.212, 0], [1.11, 0.5, 1.247]];
$('sensors').innerHTML = ['MPU6500', 'DS18B20', 'KY-032'].map((v, i) =>
  `<button class="mark" style="--c:${colors[[0, 2, 3][i]]}" data-channel="${[0, 2, 3][i]}" aria-label="查看 ${v} 通道详情">${v}</button>`
).join('');
const labels = Array.from(document.querySelectorAll('.mark'));

const addLight = (color, power, x, y, z) => { const l = new DirectionalLight(color, power); l.position.set(x, y, z); world.add(l); };
world.add(new HemisphereLight(0xe7f1ff, 0x888899, 1.68));
addLight(0xfff4e9, 2.35, -4, 7, 5);
addLight(0xd3e4ff, 2.45, 4, 3, -5);
addLight(0xffedde, 0.8, 3, 1, 5);

// 贴地接触阴影（主投影 + 倾倒接触边压线影）与地面冲击示意环
const sh = document.createElement('canvas');
sh.width = sh.height = 256;
const sctx = sh.getContext('2d');
const sgrad = sctx.createRadialGradient(128, 128, 22, 128, 128, 128);
sgrad.addColorStop(0, '#000e');
sgrad.addColorStop(0.55, '#0008');
sgrad.addColorStop(1, '#0000');
sctx.fillStyle = sgrad;
sctx.fillRect(0, 0, 256, 256);
const shadowMat = new MeshBasicMaterial({ map: new CanvasTexture(sh), transparent: true, opacity: 0.85, depthWrite: false });
const shadow = mesh(world, new PlaneGeometry(8.2, 5.1), shadowMat, 0, FLOOR_Y - 0.015, 0);
shadow.rotation.x = -Math.PI / 2;

const edgeShadowMat = new MeshBasicMaterial({ map: new CanvasTexture(sh), transparent: true, opacity: 0.16, depthWrite: false });
const edgeShadow = mesh(world, new PlaneGeometry(1.4, 3.8), edgeShadowMat, EDGE_X + 0.1, FLOOR_Y - 0.01, 0);
edgeShadow.rotation.x = -Math.PI / 2;

const shockRingMat = new MeshBasicMaterial({ color: 0xff642a, transparent: true, opacity: 0.72, side: DoubleSide, depthWrite: false });
const shockRing = mesh(world, new RingGeometry(3.15, 3.36, 48), shockRingMat, 0, FLOOR_Y - 0.005, 0);
shockRing.rotation.x = -Math.PI / 2;
shockRing.visible = false;

let yaw = 0.58, pitch = 0.46, zoom = 1, xray = false;
let yawVel = 0, pitchVel = 0;
let width = 0, height = 0;
let rot = 0, rTarget = 0, rotVel = 0;
let open = 0, oTarget = 0, openVel = 0;
let shockAmp = 0, shockElapsed = 0, lastShockMs = null;
let lastFrame = null, lastOpts = {};
let anim = 0, prev = 0;
let lost = false;

const activePointers = new Map();
let singleDrag = null, pinchStart = null;

function focusFor(r, o) {
  const c = Math.cos(r), s = Math.sin(r);
  const cx = EDGE_X + (-EDGE_X) * c - (-FLOOR_Y) * s;
  const cy = FLOOR_Y + (-EDGE_X) * s + (-FLOOR_Y) * c;
  return [cx * 0.92, Math.max(0.05, cy * 0.98) + o * 1.25, -o * 0.45];
}

function draw() {
  if (lost || !height || !width) return;
  const ratio = width / height;
  // 固定主要镜头尺度：仅由视口宽高比与手动缩放决定，不随倾角、开盖或透视缩放。
  const baseH = width < 550 ? 7.65 : 7.45;
  const baseW = width < 360 ? 9.5 : width < 550 ? 8.95 : 8.5;
  const span = Math.max(baseH, baseW / ratio) / zoom;
  const [fx, fy, fz] = focusFor(rot, open);
  cam.top = span / 2;
  cam.bottom = -span / 2;
  cam.left = -span * ratio / 2;
  cam.right = -cam.left;
  cam.position.set(
    fx + 17 * Math.sin(yaw) * Math.cos(pitch),
    fy + 17 * Math.sin(pitch),
    fz + 17 * Math.cos(yaw) * Math.cos(pitch)
  );
  cam.lookAt(fx, fy, fz);
  cam.updateProjectionMatrix();

  tiltPivot.rotation.z = rot;
  lid.rotation.x = -open * 1.38;
  inner.visible = xray || open > 0.01;
  insert.visible = open < 0.03 && !xray;

  // 接触阴影随底面投影贴地收窄，不悬空不穿模
  const c = Math.cos(Math.abs(rot)), s = Math.sin(Math.abs(rot));
  shadow.scale.set(0.30 + 0.70 * c, 1 + open * 0.14, 1);
  shadow.position.set(EDGE_X * (1 - c) * 0.65, FLOOR_Y - 0.015, -open * 0.34);
  shadowMat.opacity = (lowPerf ? 0.5 : 0.85) * (0.42 + 0.58 * c);
  edgeShadow.visible = !lowPerf;
  edgeShadowMat.opacity = 0.14 + 0.76 * s;

  if (shockAmp > 0 && !lowPerf && !isReduced()) {
    const decay = Math.max(0, 1 - shockElapsed / SHOCK_DURATION);
    const jitter = shockAmp * decay * decay * 0.055;
    shakeGroup.position.set(Math.sin(shockElapsed * 36) * jitter, Math.abs(Math.cos(shockElapsed * 30)) * jitter * 0.55, 0);
  } else {
    shakeGroup.position.set(0, 0, 0);
  }

  world.updateMatrixWorld(true);
  renderer.render(world, cam);

  const a = $('axes').getContext('2d');
  a.clearRect(0, 0, 164, 152);
  [[1, 0, 0, 'X', '#ff865d'], [0, 1, 0, 'Z', '#65c9ff'], [0, 0, 1, 'Y', '#5ce0b3']].forEach(([x, y, z, k, col]) => {
    const v = new Vector3(x, y, z).applyQuaternion(tiltPivot.quaternion).transformDirection(cam.matrixWorldInverse);
    a.strokeStyle = a.fillStyle = col;
    a.lineWidth = 3;
    a.beginPath();
    a.moveTo(79, 82);
    a.lineTo(79 + v.x * 48, 82 - v.y * 48);
    a.stroke();
    a.beginPath();
    a.arc(79 + v.x * 48, 82 - v.y * 48, 4, 0, 7);
    a.fill();
    a.font = 'bold 20px Consolas';
    a.textAlign = 'center';
    a.fillText(k, 79 + v.x * 68, 89 - v.y * 68);
  });

  if (xray) {
    const leaders = $('leaders');
    const dpr = lowPerf ? 1 : Math.min(2, window.devicePixelRatio || 1);
    const targetW = Math.round(width * dpr), targetH = Math.round(height * dpr);
    if (leaders.width !== targetW || leaders.height !== targetH) {
      leaders.width = targetW;
      leaders.height = targetH;
    }
    const ctx = leaders.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const narrow = width < 520;
    const presetX = narrow ? [0.22, 0.72, 0.62] : [0.17, 0.76, 0.68];
    const presetY = narrow ? [0.36, 0.28, 0.74] : [0.42, 0.28, 0.75];
    anchors.forEach((pt, i) => {
      const v = new Vector3(...pt).applyMatrix4(pivot.matrixWorld).project(cam);
      const x = (1 + v.x) * width / 2, y = (1 - v.y) * height / 2;
      const el = labels[i];
      const hw = (el.offsetWidth || 68) / 2, hh = (el.offsetHeight || 26) / 2;
      const lx = Math.max(hw + 10, Math.min(width - hw - 52, presetX[i] * width));
      const ly = Math.max(hh + 62, Math.min(height - hh - 46, presetY[i] * height));
      el.style.left = lx + 'px';
      el.style.top = ly + 'px';
      ctx.strokeStyle = ctx.fillStyle = colors[[0, 2, 3][i]];
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.lineTo(lx, ly);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(x, y, 3.5, 0, 7);
      ctx.fill();
    });
  }
}

function stopLoop() {
  if (anim) { cancelAnimationFrame(anim); anim = 0; }
}

function settleMotion() {
  stopLoop();
  rot = rTarget;
  open = oTarget;
  rotVel = 0;
  openVel = 0;
  yawVel = 0;
  pitchVel = 0;
  shockAmp = 0;
  shockElapsed = 0;
}

function startLoop() {
  if (anim || lost) return;
  prev = performance.now();
  anim = requestAnimationFrame(animate);
}

function animate(now) {
  anim = 0;
  const dt = Math.min(0.05, Math.max(0.001, (now - prev) / 1000));
  prev = now;
  let moving = false;

  if (!isReduced() && !lowPerf) {
    const spring = 135, damp = 21;
    rotVel += ((rTarget - rot) * spring - rotVel * damp) * dt;
    rot += rotVel * dt;
    if (Math.abs(rTarget - rot) + Math.abs(rotVel) * 0.04 < 0.003) {
      rot = rTarget; rotVel = 0;
    } else moving = true;

    openVel += ((oTarget - open) * spring - openVel * damp) * dt;
    open = Math.max(0, Math.min(1.06, open + openVel * dt));
    if (Math.abs(oTarget - open) + Math.abs(openVel) * 0.04 < 0.003) {
      open = oTarget; openVel = 0;
    } else moving = true;

    if (Math.abs(yawVel) + Math.abs(pitchVel) > 0.0006) {
      const dragDecay = Math.exp(-8.5 * dt);
      yaw += yawVel * dt * 60;
      pitch = Math.max(-1.35, Math.min(1.48, pitch + pitchVel * dt * 60));
      yawVel *= dragDecay;
      pitchVel *= dragDecay;
      if (Math.abs(yawVel) + Math.abs(pitchVel) <= 0.0006) { yawVel = 0; pitchVel = 0; }
      else moving = true;
    }

    if (shockAmp > 0) {
      shockElapsed += dt;
      if (shockElapsed >= SHOCK_DURATION) {
        shockAmp = 0; shockElapsed = 0;
      } else moving = true;
    }
  } else {
    settleMotion();
  }

  draw();
  if (moving) anim = requestAnimationFrame(animate);
}

const LED_HEX = { BLUE: 0x49b5ff, GREEN: 0x46ffaa, YELLOW: 0xffbd3c, RED_FLASH: 0xff4938, OFF: 0x333333 };

function applyIndicators(f, instant, cfg) {
  const reduced = isReduced();
  const flashOn = f.led !== 'RED_FLASH' || reduced || (Math.floor((f.t_ms || 0) / 250) % 2 === 0);
  const ledHex = (f.led === 'RED_FLASH' && !flashOn) ? 0x4a1916 : (LED_HEX[f.led] ?? 0x333333);
  const ledChanged = ledHex !== ledMat.color.getHex();
  ledMat.color.setHex(ledHex);

  const haloVisible = !lowPerf && f.led !== 'OFF' && flashOn;
  const haloChanged = ledHalo.visible !== haloVisible || ledHaloMat.color.getHex() !== ledHex;
  ledHalo.visible = haloVisible;
  ledHaloMat.color.setHex(ledHex);

  const buzzOn = Boolean(f.buzzer);
  const buzzHex = buzzOn ? 0xff742a : 0x141619;
  const buzzChanged = buzzHex !== buzzMat.color.getHex() || buzzRing.visible !== buzzOn;
  buzzMat.color.setHex(buzzHex);
  buzzRing.visible = buzzOn;
  if (buzzOn) {
    const phase = (instant || reduced || lowPerf) ? 0.45 : ((f.t_ms || 0) % 500) / 500;
    const scale = 0.85 + phase * 1.45;
    buzzRing.scale.set(scale, scale, 1);
    buzzRingMat.opacity = 0.85 * (1 - phase * 0.65);
  }

  const btnPressed = Boolean(f.button_pressed);
  const btnZ = btnPressed ? 1.702 : 1.719;
  const btnChanged = btnPin.position.z !== btnZ;
  btnPin.position.z = btnZ;
  btnMat.color.setHex(btnPressed ? 0xff742a : 0x85898b);

  const shockOn = f.total_g != null && cfg != null && f.total_g >= cfg.shock_g;
  const shockChanged = shockRing.visible !== shockOn;
  shockRing.visible = shockOn;
  if (shockOn) {
    const ringScale = 1 + Math.min(0.28, (f.total_g - cfg.shock_g) * 0.18);
    shockRing.scale.set(ringScale, ringScale, 1);
  }
  return { shockOn, visualChanged: ledChanged || haloChanged || buzzChanged || btnChanged || shockChanged || buzzOn };
}

function reapplyLastFrame() {
  if (lastFrame) {
    applyIndicators(lastFrame, true, lastOpts.cfg);
  }
  draw();
}

function toggle(v) {
  xray = v;
  yawVel = 0; pitchVel = 0;
  $('xray').classList.toggle('on', v);
  $('solid').classList.toggle('on', !v);
  $('xray').setAttribute('aria-pressed', String(v));
  $('solid').setAttribute('aria-pressed', String(!v));
  inner.visible = v || open > 0.01;
  $('sensors').hidden = $('leaders').hidden = !v;
  if (v) { pitch = 0.88; yaw = 0.43; zoom = 1; }
  else { pitch = 0.46; yaw = 0.58; }
  for (const grp of [body, cover]) grp.traverse(o => {
    if (!o.isMesh) return;
    if (!o.userData.original) o.userData.original = o.material;
    if (v && !o.userData.ghost) {
      const ghost = o.material.clone();
      ghost.transparent = true;
      ghost.opacity = o.geometry.type === 'PlaneGeometry' ? 0 : 0.085;
      ghost.depthWrite = false;
      o.userData.ghost = ghost;
    }
    o.material = v ? o.userData.ghost : o.userData.original;
  });
  draw();
}

function setLowPerf(enabled) {
  lowPerf = Boolean(enabled);
  document.body.classList.toggle('low-perf', lowPerf);
  const btn = $('perf');
  if (btn) {
    btn.classList.toggle('on', lowPerf);
    btn.setAttribute('aria-pressed', String(lowPerf));
  }
  applyPixelRatio();
  if (lowPerf) settleMotion();
  reapplyLastFrame();
}

reducedQuery.addEventListener?.('change', () => {
  if (isReduced()) settleMotion();
  reapplyLastFrame();
});

$('solid').onclick = () => toggle(false);
$('xray').onclick = () => toggle(true);
const changeZoom = d => { zoom = Math.max(0.65, Math.min(2.2, zoom * d)); draw(); };
$('plus').onclick = () => changeZoom(1.14);
$('minus').onclick = () => changeZoom(1 / 1.14);
$('reset').onclick = () => { zoom = 1; yawVel = 0; pitchVel = 0; toggle(xray); };
if ($('perf')) $('perf').onclick = () => setLowPerf(!lowPerf);
$('expand').onclick = () => {
  const large = document.body.classList.toggle('expanded');
  $('expand').innerHTML = icon(large ? 'Minimize' : 'Maximize');
  $('expand').ariaLabel = large ? '收起视图' : '展开视图';
};

function pinchDistance() {
  const pts = [...activePointers.values()];
  return Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
}

canvas.onpointerdown = e => {
  yawVel = 0; pitchVel = 0;
  activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  try { canvas.setPointerCapture?.(e.pointerId); } catch {}
  if (activePointers.size === 1) {
    singleDrag = { id: e.pointerId, x: e.clientX, y: e.clientY, lastX: e.clientX, lastY: e.clientY, lastT: performance.now(), yaw, pitch };
    pinchStart = null;
  } else if (activePointers.size >= 2) {
    singleDrag = null;
    pinchStart = { dist: Math.max(1, pinchDistance()), zoom };
  }
};
canvas.onpointermove = e => {
  if (!activePointers.has(e.pointerId)) return;
  activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (pinchStart && activePointers.size >= 2) {
    const ratio = pinchDistance() / pinchStart.dist;
    zoom = Math.max(0.65, Math.min(2.2, pinchStart.zoom * ratio));
    draw();
    return;
  }
  if (singleDrag && singleDrag.id === e.pointerId) {
    const now = performance.now();
    const dx = e.clientX - singleDrag.lastX, dy = e.clientY - singleDrag.lastY;
    const dt = Math.max(8, now - singleDrag.lastT);
    yaw = singleDrag.yaw - (e.clientX - singleDrag.x) * 0.01;
    pitch = Math.max(-1.35, Math.min(1.48, singleDrag.pitch + (e.clientY - singleDrag.y) * 0.009));
    yawVel = (-dx * 0.01) * (16 / dt) * 0.35;
    pitchVel = (dy * 0.009) * (16 / dt) * 0.35;
    singleDrag.lastX = e.clientX;
    singleDrag.lastY = e.clientY;
    singleDrag.lastT = now;
    draw();
  }
};
function endPointer(e) {
  if (!activePointers.has(e.pointerId)) return;
  activePointers.delete(e.pointerId);
  if (singleDrag && singleDrag.id === e.pointerId) {
    const recent = performance.now() - singleDrag.lastT <= 80;
    singleDrag = null;
    if (recent && !isReduced() && !lowPerf && Math.abs(yawVel) + Math.abs(pitchVel) > 0.002) startLoop();
    else { yawVel = 0; pitchVel = 0; }
  }
  if (activePointers.size >= 2) {
    pinchStart = { dist: Math.max(1, pinchDistance()), zoom };
  } else {
    pinchStart = null;
  }
}
canvas.onpointerup = endPointer;
canvas.onpointercancel = endPointer;
canvas.onlostpointercapture = endPointer;

canvas.onkeydown = e => {
  if (e.key.startsWith('Arrow')) {
    e.preventDefault(); e.stopPropagation();
    yawVel = 0; pitchVel = 0;
    yaw += e.key === 'ArrowLeft' ? -0.12 : e.key === 'ArrowRight' ? 0.12 : 0;
    pitch = Math.max(-1.35, Math.min(1.48, pitch + (e.key === 'ArrowUp' ? 0.1 : e.key === 'ArrowDown' ? -0.1 : 0)));
    draw();
  } else if (e.key === '+' || e.key === '=') {
    e.preventDefault(); e.stopPropagation(); changeZoom(1.14);
  } else if (e.key === '-' || e.key === '_') {
    e.preventDefault(); e.stopPropagation(); changeZoom(1 / 1.14);
  } else if (e.key === '0' || e.key === 'r' || e.key === 'R') {
    e.preventDefault(); e.stopPropagation(); $('reset').click();
  }
};
canvas.ondblclick = () => $('reset').click();
canvas.addEventListener('webglcontextlost', e => {
  e.preventDefault();
  lost = true;
  settleMotion();
  onLost?.();
});

toggle(false);
new ResizeObserver(() => {
  if (lost) return;
  width = view.clientWidth;
  height = view.clientHeight;
  renderer.setSize(width, height, false);
  draw();
}).observe(view);

const update = (f, instant = true, opts = {}) => {
  if (lost || !f) return;
  lastFrame = f;
  lastOpts = opts;
  const { cfg, lastTilt = 0 } = opts;
  const tiltDeg = f.tilt_deg != null ? f.tilt_deg : (instant ? lastTilt : rot * 180 / Math.PI);
  const r = Math.max(-1.45, Math.min(1.45, (tiltDeg || 0) * Math.PI / 180));
  const o = +(typeof f.phase === 'string' && f.phase.startsWith('OPEN'));

  const { shockOn, visualChanged } = applyIndicators(f, instant, cfg);
  rTarget = r;
  oTarget = o;

  if (instant || isReduced() || lowPerf) {
    settleMotion();
    lastShockMs = shockOn ? f.t_ms : null;
    draw();
    return;
  }

  if (shockOn && f.t_ms !== lastShockMs) {
    lastShockMs = f.t_ms;
    shockAmp = Math.min(1, (f.total_g - cfg.shock_g) / 1.5 + 0.45);
    shockElapsed = 0;
  } else if (!shockOn) {
    lastShockMs = null;
  }

  const motionPending = Math.abs(rTarget - rot) + Math.abs(oTarget - open) > 0.002 || shockAmp > 0;
  if (motionPending) {
    startLoop();
  } else if (visualChanged) {
    draw();
  }
};

update.state = () => ({
  lowPerf, reducedMotion: isReduced(), xray, rot, open, yaw, pitch, zoom, lost,
  animating: anim !== 0,
  yawVel, pitchVel,
  pixelRatio: renderer.getPixelRatio(),
  ledHex: ledMat.color.getHex(),
  ledHaloVisible: ledHalo.visible,
  buzzOn: buzzRing.visible,
  btnPressed: btnPin.position.z < 1.71,
  shockRingVisible: shockRing.visible
});
return update;
}

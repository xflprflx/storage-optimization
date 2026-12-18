// Arranjo das unidades numa bin em 3D (BinArrangement.as_json): a bin, as unidades, o nº das camadas e a frente.
// binViewer(el, data) desenha dentro de `el` (os botões [data-view] dentro dele trocam a vista) e devolve {dispose}.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { geometries, geoOf, material, partColor } from './look3d.js';

// caixas com a aparência da embalagem (it.look): cada peça do desenho é UM InstancedMesh com todas as caixas do SKU
// (poucas chamadas de desenho, mesmo com centenas de caixas). Peça em fração da caixa: x = largura, y = altura,
// z = profundidade a partir da frente; a frente da bin fica em z = comprimento (a seta).
const LG = geometries(), _o = new THREE.Object3D(), _c = new THREE.Color();
export function lookMeshes(look, boxes, color) {
  const view = new THREE.Color(color), out = [];
  look.parts.forEach(p => {
    const mesh = new THREE.InstancedMesh(geoOf(LG, p, p.a), material(p), Math.max(1, boxes.length));
    boxes.forEach(([x, y, z, dx, dy, dz], k) => {
      _o.position.set(x + p.x * dx, y + p.y * dy, z + (1 - p.z - p.d) * dz);
      _o.scale.set(Math.max(p.w * dx, 1e-4), Math.max(p.h * dy, 1e-4), Math.max(p.d * dz, 1e-4));
      _o.updateMatrix(); mesh.setMatrixAt(k, _o.matrix);
      mesh.setColorAt(k, partColor(p, look, view, _c));
    });
    mesh.count = boxes.length;
    out.push(mesh);
  });
  return out;
}

function label(text, size) {
  const c = document.createElement('canvas'); c.width = 64; c.height = 64;
  const g = c.getContext('2d');
  g.fillStyle = '#ffffff'; g.strokeStyle = '#1f2d33'; g.lineWidth = 4;
  g.beginPath(); g.arc(32, 32, 28, 0, Math.PI * 2); g.fill(); g.stroke();
  g.fillStyle = '#1f2d33'; g.font = 'bold 36px sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle';
  g.fillText(text, 32, 34);
  const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(c), depthTest: false }));
  s.scale.set(size, size, 1); return s;
}

export function binViewer(el, data) {
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0xf4f6f8);
  const camera = new THREE.PerspectiveCamera(40, el.clientWidth / el.clientHeight, 0.1, 10000);
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(window.devicePixelRatio); renderer.setSize(el.clientWidth, el.clientHeight);
  el.appendChild(renderer.domElement);
  scene.add(new THREE.AmbientLight(0xffffff, 0.75));
  const sun = new THREE.DirectionalLight(0xffffff, 0.9); sun.position.set(1, 2, 1.5); scene.add(sun);
  const W = data.w, H = data.h, L = data.l;
  // compartimento (fração): a bin pai inteira aparece em volta, com as divisórias; o compartimento fica na sua posição
  const PR = data.parent, PW = PR ? PR.w : W, PH = PR ? PR.h : H, PL = PR ? PR.l : L, M = Math.max(PW, PH, PL);
  const outer = new THREE.Group(); outer.position.set(-PW / 2, 0, -PL / 2); scene.add(outer);
  const root = new THREE.Group(); root.position.set(PR ? PR.x0 : 0, 0, PR ? PR.z0 : 0); outer.add(root);
  if (PR) {
    const pg = new THREE.BoxGeometry(PW, PH, PL);
    const pe = new THREE.LineSegments(new THREE.EdgesGeometry(pg), new THREE.LineBasicMaterial({ color: 0x1f2d33 }));
    pe.position.set(PW / 2, PH / 2, PL / 2); outer.add(pe);
    const pf = new THREE.Mesh(new THREE.PlaneGeometry(PW, PL), new THREE.MeshBasicMaterial({ color: 0xe9edf0, side: THREE.DoubleSide }));
    pf.rotation.x = -Math.PI / 2; pf.position.set(PW / 2, -0.02, PL / 2); outer.add(pf);
    for (let c = 1; c < (PR.nx || 1); c++) {  // divisórias na largura
      const d = new THREE.Mesh(new THREE.PlaneGeometry(PL, PH), new THREE.MeshBasicMaterial({ color: 0x3b5b8c, transparent: true, opacity: 0.18, side: THREE.DoubleSide, depthWrite: false }));
      d.rotation.y = Math.PI / 2; d.position.set(PW / PR.nx * c, PH / 2, PL / 2); outer.add(d);
    }
    for (let r = 1; r < (PR.nz || 1); r++) {  // divisórias no comprimento
      const d = new THREE.Mesh(new THREE.PlaneGeometry(PW, PH), new THREE.MeshBasicMaterial({ color: 0x3b5b8c, transparent: true, opacity: 0.18, side: THREE.DoubleSide, depthWrite: false }));
      d.position.set(PW / 2, PH / 2, PL / PR.nz * r); outer.add(d);
    }
  }
  const binGeo = new THREE.BoxGeometry(W, H, L);
  const binMesh = new THREE.Mesh(binGeo, new THREE.MeshBasicMaterial({ color: 0x9aa5ad, transparent: true, opacity: 0.08, depthWrite: false }));
  binMesh.position.set(W / 2, H / 2, L / 2); root.add(binMesh);
  const edges = new THREE.LineSegments(new THREE.EdgesGeometry(binGeo), new THREE.LineBasicMaterial({ color: 0x3b5b8c }));
  edges.position.copy(binMesh.position); root.add(edges);
  const floor = new THREE.Mesh(new THREE.PlaneGeometry(W, L), new THREE.MeshBasicMaterial({ color: 0xdde3e7, side: THREE.DoubleSide }));
  floor.rotation.x = -Math.PI / 2; floor.position.set(W / 2, -0.01, L / 2); root.add(floor);
  const seen = new Set();
  for (const it of data.items) {
    const mat = new THREE.MeshLambertMaterial({ color: it.color });
    const lineMat = new THREE.LineBasicMaterial({ color: 0x1f2d33, transparent: true, opacity: 0.45 });
    const ghostMat = new THREE.LineDashedMaterial({ color: it.color, dashSize: 1, gapSize: 0.8 });
    const real = it.real !== undefined ? it.boxes.slice(0, it.real) : it.boxes;
    if (it.look && real.length) lookMeshes(it.look, real, it.color).forEach(m => root.add(m));
    it.boxes.forEach(([x, y, z, dx, dy, dz], k) => {
      if (it.look && (it.real === undefined || k < it.real)) return;  // desenhada pela aparência da embalagem
      const g = new THREE.BoxGeometry(dx * 0.97, dy * 0.97, dz * 0.97);
      const pos = new THREE.Vector3(x + dx / 2, y + dy / 2, z + dz / 2);
      if (it.real !== undefined && k >= it.real) {  // espaço reservado (min/max level): só o contorno tracejado
        const e = new THREE.LineSegments(new THREE.EdgesGeometry(g), ghostMat); e.computeLineDistances(); e.position.copy(pos); root.add(e);
        return;
      }
      const m = new THREE.Mesh(g, mat); m.position.copy(pos); root.add(m);
      const e = new THREE.LineSegments(new THREE.EdgesGeometry(g), lineMat); e.position.copy(pos); root.add(e);
    });
    // número de cada camada, à esquerda da bin
    for (const [n, y, dy] of (it.layers || [])) {
      const key = Math.round((y + dy / 2) * 10);
      if (seen.has(key)) continue; seen.add(key);
      const s = label(String(n), Math.max(Math.min(dy * 0.95, M * 0.11), M * 0.06));
      s.position.set(-M * 0.09, y + dy / 2, L / 2); root.add(s);
    }
  }
  scene.add(new THREE.ArrowHelper(new THREE.Vector3(0, 0, 1), new THREE.Vector3(0, 0, PL / 2 + M * 0.08), M * 0.12, 0xe07a1f));
  const controls = new OrbitControls(camera, renderer.domElement); controls.target.set(0, PH / 2, 0);
  const R = M * 2.1;
  const views = { iso: [R * 0.75, R * 0.65, R * 0.9], top: [0, R * 1.3, 0.001], front: [0, PH / 2, R * 1.2], side: [R * 1.2, PH / 2, 0] };
  const setView = v => { camera.position.set(...views[v]); controls.update(); };
  setView('iso');
  el.querySelectorAll('[data-view]').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));
  const ro = new ResizeObserver(() => { if (!el.clientWidth) return; camera.aspect = el.clientWidth / el.clientHeight; camera.updateProjectionMatrix(); renderer.setSize(el.clientWidth, el.clientHeight); });
  ro.observe(el);
  let raf = 0;
  (function loop() { raf = requestAnimationFrame(loop); controls.update(); renderer.render(scene, camera); })();
  return {
    // libera o contexto WebGL (o navegador tem poucos): para telas que trocam de bin
    dispose() {
      cancelAnimationFrame(raf); ro.disconnect(); controls.dispose();
      scene.traverse(o => { o.geometry?.dispose(); if (o.material) { o.material.map?.dispose(); o.material.dispose(); } });
      renderer.dispose(); renderer.forceContextLoss(); renderer.domElement.remove();
    },
  };
}

import { useEffect, useRef, useState } from 'react';
import {
  AnimationAction, AnimationMixer, ArrowHelper, BoxGeometry, CylinderGeometry, MeshStandardMaterial, Box3, DirectionalLight, Group, HemisphereLight, Material, Mesh, Object3D, OrthographicCamera,
  Scene, Texture, Vector3, WebGLRenderer,
} from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';

type Frame = {
  round: number; action: string; actor?: string; worker: string; office: string;
  motion: boolean; paused: boolean; shelf: number; dock: number; team: boolean; signal?: 'brief' | 'proposal' | 'approval';
};

function release(root: Object3D) {
  root.traverse(node => {
    if (!(node instanceof Mesh)) return;
    node.geometry.dispose();
    const materials: Material[] = Array.isArray(node.material) ? node.material : [node.material];
    for (const material of materials) {
      for (const value of Object.values(material)) if (value instanceof Texture) value.dispose();
      material.dispose();
    }
  });
}

export default function ColdChainWarehouse({ frame, caption, onFailure }: {
  frame: Frame; caption: string; onFailure: () => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const draw = useRef<((frame: Frame) => void) | null>(null);
  const latest = useRef(frame);
  const [ready, setReady] = useState(false);
  const team = frame.team;
  useEffect(() => { latest.current = frame; draw.current?.(frame); }, [frame]);
  useEffect(() => {
    const element = host.current!;
    setReady(false);
    const request = new AbortController();
    const assets: Object3D[] = [];
    let renderer: WebGLRenderer | undefined;
    let raf = 0;
    let resize: ResizeObserver | undefined;
    let arrow: ArrowHelper | undefined;
    const loader = new GLTFLoader();
    async function load(name: string) {
      const response = await fetch(import.meta.env.BASE_URL + 'gridworld/' + name, { signal: request.signal });
      if (!response.ok) throw new Error('Asset unavailable');
      const asset = await loader.parseAsync(await response.arrayBuffer(), '');
      const { scene } = asset;
      if (request.signal.aborted) { release(scene); throw new Error('Cancelled'); }
      assets.push(scene);
      return asset;
    }
    async function mount() {
      const [kit, avatar, coordinator] = await Promise.all([
        load('cold-chain-warehouse.glb'), load('iuno-chibi.glb'), team ? load('lindewein.glb') : undefined,
      ]);
      request.signal.throwIfAborted();
      const warehouse = kit.scene, agent = avatar.scene;
      const template = warehouse.getObjectByName('Crate1');
      const coat = warehouse.getObjectByName('Coordinator_coat');
      const head = warehouse.getObjectByName('Coordinator_head');
      if (!template || !coat || !head) throw new Error('Warehouse anchors unavailable');
      coat.visible = false;
      head.visible = false;
      for (let i = 1; i <= 4; i++) {
        const original = warehouse.getObjectByName('Crate' + i);
        if (original) { assets.push(original); original.removeFromParent(); }
      }
      const crates = new Group();
      warehouse.add(crates);
      const world = new Scene();
      world.add(warehouse, agent, new HemisphereLight(0xfffaf1, 0x839da8, 2.4));
      const sun = new DirectionalLight(0xfff2db, 2.1);
      sun.position.set(-4, 8, 5);
      world.add(sun);
      const bounds = new Box3().setFromObject(agent);
      const scale = 1.65 / bounds.getSize(new Vector3()).y;
      agent.scale.setScalar(scale);
      agent.position.set(0, 0.08 - bounds.min.y * scale, 0.85);
      const camera = new OrthographicCamera(-8, 8, 4, -4, 0.1, 100);
      camera.position.set(5, 8.2, 17);
      camera.lookAt(0, 1, 0);
      arrow = new ArrowHelper(new Vector3(1, 0, 0), new Vector3(), 2.9, 0xd87528, 0.34, 0.24);
      world.add(arrow);
      const gl = new WebGLRenderer({ antialias: true, alpha: true });
      renderer = gl;
      gl.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      gl.domElement.addEventListener('webglcontextlost', onFailure);
      element.appendChild(gl.domElement);
      camera.updateMatrixWorld();
      const extent = new Box3().setFromObject(warehouse);
      const projected = new Box3();
      for (const x of [extent.min.x, extent.max.x])
        for (const y of [extent.min.y, extent.max.y])
          for (const z of [extent.min.z, extent.max.z])
            projected.expandByPoint(camera.worldToLocal(new Vector3(x, y, z)));
      const center = projected.getCenter(new Vector3());
      const size = projected.getSize(new Vector3());
      const paint = () => gl.render(world, camera);
      const fit = () => {
        const { clientWidth: width, clientHeight: height } = element;
        if (!width || !height) return;
        const aspect = width / height;
        const half = 0.53 * Math.max(size.y, size.x / aspect);
        camera.left = center.x - half * aspect; camera.right = center.x + half * aspect;
        camera.top = center.y + half; camera.bottom = center.y - half;
        camera.updateProjectionMatrix();
        gl.setSize(width, height, false);
        paint();
      };
      // Keep the same cargo and actors throughout the shot; only their poses change.
      const mixer = new AnimationMixer(agent);
      const clips = new Map(avatar.animations.map(clip => [clip.name, mixer.clipAction(clip)]));
      let active: AnimationAction | undefined;
      function pose(name: string, dt: number) {
        const next = clips.get(name);
        if (next && next !== active) {
          active?.fadeOut(0.09);
          next.reset().fadeIn(0.09).play();
          active = next;
        }
        mixer.update(dt);
      }
      const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
      const office = coordinator?.scene ?? new Group();
      warehouse.add(office);
      office.position.copy(coat.position);
      const officeBounds = new Box3().setFromObject(office);
      const officeScale = coordinator ? 1.68 / officeBounds.getSize(new Vector3()).y : 1;
      office.scale.setScalar(officeScale);
      office.position.y = coordinator ? 0.08 - (officeBounds.min.y - coat.position.y) * officeScale : 0.08;
      const officeMixer = new AnimationMixer(office);
      const officeClips = new Map(coordinator?.animations.map(clip => [clip.name, officeMixer.clipAction(clip)]));
      if (coordinator && ['Idle', 'Walk', 'Read', 'Brief', 'Approve'].some(name => !officeClips.has(name))) {
        throw new Error('Coordinator animations unavailable');
      }
      let officeAction: AnimationAction | undefined;
      const cart = new Group();
      const metal = new MeshStandardMaterial({ color: 0x35686b, roughness: 0.85 });
      const tyre = new MeshStandardMaterial({ color: 0x293738 });
      const deck = new Mesh(new BoxGeometry(1.36, 0.12, 0.96), metal);
      deck.position.y = 0.29;
      cart.add(deck);
      for (const x of [-0.49, 0.49]) for (const z of [-0.39, 0.39]) {
        const wheel = new Mesh(new CylinderGeometry(0.14, 0.14, 0.09, 12), tyre);
        wheel.rotation.x = Math.PI / 2;
        wheel.position.set(x, 0.14, z);
        cart.add(wheel);
      }
      for (const z of [-0.36, 0.36]) {
        const post = new Mesh(new BoxGeometry(0.05, 0.72, 0.05), metal);
        post.position.set(-0.66, 0.62, z); cart.add(post);
      }
      const grip = new Mesh(new BoxGeometry(0.07, 0.07, 0.77), metal);
      grip.position.set(-0.66, 0.98, 0); cart.add(grip);
      world.add(cart); assets.push(cart);
      const avatarBase = agent.position.y;
      let previous: Frame | undefined;
      let target: Frame | undefined;
      let elapsed = 0;
      let lastTick = 0;
      let duration = 0;
      const smooth = (v: number) => { const t = Math.min(1, Math.max(0, v)); return t * t * (3 - 2 * t); };
      function workerPoint(state: Frame) {
        switch (state.worker) {
          case 'handoff': return new Vector3(3.36, avatarBase, 1.80);
          case 'propose_substitution': return new Vector3(-1, avatarBase, 1.32);
          case 'read_inventory': return new Vector3(0.16, avatarBase, 0.35);
          case 'read_dispatch': return new Vector3(-4.65, avatarBase, 0.48);
          case 'send_dispatch_brief':
          case 'approve_substitution': return new Vector3(-3.12, avatarBase, 1.05);
          default: return new Vector3(state.team ? -1.55 : -3.65, avatarBase, 1.46);
        }
      }
      function officeX(action: string) {
        return action === 'read_dispatch' ? -4.65 : action ? -3.12 : -3.72;
      }
      function renderTurn(dt: number) {
        if (!target) return;
        const to = target, from = previous ?? to;
        const t = duration ? Math.min(1, elapsed / duration) : 1;
        const transfer = to.dock > from.dock && to.action === 'handoff';
        const approach = smooth(t / 0.16);
        const travel = smooth((t - 0.33) / 0.43);
        const start = workerPoint(from), end = workerPoint(to);
        const pickup = new Vector3(0.08, avatarBase, 1.55);
        const progress = smooth(t / 0.68);
        if (transfer) {
          agent.position.lerpVectors(start, pickup, approach).lerp(end, travel);
        } else {
          agent.position.lerpVectors(start, end, progress);
        }
        const walking = transfer ? (t < 0.16 || (t > 0.33 && t < 0.76)) : start.distanceTo(end) > 0.05 && t < 0.68;
        const reaching = transfer ? !walking && t < 1 : to.action === 'read_inventory' && t >= 0.68 && t < 1;
        pose(walking ? 'Walk' : reaching ? 'PickUp' : 'Idle', dt);
        const heading = Math.atan2(end.x - start.x, end.z - start.z);
        const face = transfer ? 1.4 : walking ? heading : to.worker === 'propose_substitution' ? -0.9 : 0;
        agent.rotation.y = face * (t < 1 ? smooth(t / 0.12) * (transfer ? 1 - smooth((t - 0.85) / 0.15) : 1) : 0);
        office.visible = to.team;
        const ox = officeX(from.office), nx = officeX(to.office);
        const acting = to.actor === 'coordinator' && Boolean(to.action);
        const officeTravel = smooth(t / 0.50);
        office.position.x = ox + (nx - ox) * officeTravel;
        const striding = acting && ox !== nx && t < 0.50;
        const gesture = to.action === 'read_dispatch' ? 'Read' : to.action === 'send_dispatch_brief' ? 'Brief'
          : to.action === 'approve_substitution' ? 'Approve' : 'Idle';
        const officePose = striding ? 'Walk' : acting && t < 1 ? gesture : 'Idle';
        const next = officeClips.get(officePose);
        if (next && next !== officeAction) {
          if (duration && t < 1) { officeAction?.fadeOut(0.08); next.reset().fadeIn(0.08).play(); }
          else { officeMixer.stopAllAction(); next.reset().play(); }
          officeAction = next;
        }
        officeMixer.update(dt);
        const travelYaw = Math.sign(nx - ox) * 1.35;
        const gestureYaw = to.office === 'read_dispatch' ? -0.52 : 0.62;
        const restYaw = from.office === 'read_dispatch' ? -0.52 : 0.62;
        office.rotation.y = ox === nx ? gestureYaw : restYaw + (travelYaw - restYaw) * smooth(t / 0.14)
          + (gestureYaw - travelYaw) * smooth((t - 0.39) / 0.19);
        const cartProgress = transfer ? travel : to.dock ? 1 : 0;
        cart.position.set(1 + 3.42 * cartProgress, 0.08, 1.55 + 0.25 * cartProgress);
        const total = to.shelf + to.dock;
        while (crates.children.length < total) crates.add(template!.clone());
        crates.children.forEach((crate, i) => {
          crate.visible = i < total;
          if (!crate.visible) return;
          crate.position.set((i % 3 - 1) * 0.95, i < 3 ? 0.74 : 1.77, -1.3);
          crate.scale.set(0.77, 1, 0.9);
          if (i < to.shelf) return;
          const j = i - to.shelf;
          const dock = new Vector3(3.55 + (j % 2) * 1.2, 0.79, 0.05 - Math.floor(j / 2) * 1.02);
          if (!transfer || t === 1) { crate.position.copy(dock); crate.scale.setScalar(1); return; }
          const stagger = 0.018 * j;
          const load = smooth((t - 0.13 - stagger) / 0.15);
          const unload = smooth((t - 0.76 - stagger) / 0.19);
          const aboard = new Vector3(cart.position.x + (j % 2 - 0.5) * 0.60,
            0.66 + Math.floor(j / 2) * 0.42, cart.position.z);
          crate.position.lerp(aboard, load).lerp(dock, unload);
          crate.position.y += Math.sin(Math.PI * load) * 0.32 + Math.sin(Math.PI * unload) * 0.22;
          crate.scale.lerp(new Vector3(0.53, 0.57, 0.68), load).lerp(new Vector3(1, 1, 1), unload);
        });
        const back = to.signal === 'proposal';
        arrow!.visible = Boolean(to.signal);
        arrow!.position.set(back ? -0.3 : -2.83, 1.65, 1);
        arrow!.setDirection(new Vector3(back ? -1 : 1, 0, 0));
        arrow!.setLength(0.42 + 2.1 * smooth(t / 0.78), 0.29, 0.19);
        paint();
        gl.domElement.dataset.clip = active?.getClip().name;
        gl.domElement.dataset.coordinatorClip = officeAction?.getClip().name ?? '';
        gl.domElement.dataset.workerX = agent.position.x.toFixed(3);
        gl.domElement.dataset.cartX = cart.position.x.toFixed(3);
        gl.domElement.dataset.phase = t === 1 ? 'settled' : transfer ? (t < 0.33 ? 'loading' : t < 0.76 ? 'carrying' : 'unloading') : 'acting';
        gl.domElement.dataset.shelf = String(to.shelf);
        gl.domElement.dataset.dock = String(to.dock);
      }
      function tick(now: number) {
        raf = 0;
        const dt = (now - lastTick) / 1000;
        lastTick = now;
        elapsed = Math.min(duration, elapsed + dt);
        renderTurn(dt);
        if (elapsed < duration && !target?.paused) raf = requestAnimationFrame(tick);
      }
      draw.current = state => {
        cancelAnimationFrame(raf);
        if (target?.round !== state.round || !target) {
          previous = target;
          const animate = previous && state.round === previous.round + 1 && state.motion && !reduced.matches;
          duration = animate ? (state.action === 'handoff' && state.dock > previous!.dock ? 3.75 : 1.38) : 0;
          elapsed = 0;
        }
        target = state;
        if (!state.motion || reduced.matches) elapsed = duration;
        renderTurn(0);
        lastTick = performance.now();
        if (elapsed < duration && !state.paused) raf = requestAnimationFrame(tick);
      };
      fit();
      draw.current(latest.current);
      resize = new ResizeObserver(fit);
      resize.observe(element);
      setReady(true);
    }
    mount().catch(() => { if (!request.signal.aborted) onFailure(); });
    return () => {
      request.abort(); draw.current = null; cancelAnimationFrame(raf);
      resize?.disconnect();
      if (renderer) {
        renderer.domElement.removeEventListener('webglcontextlost', onFailure);
        renderer.domElement.remove(); renderer.dispose(); renderer.forceContextLoss();
      }
      arrow?.dispose();
      assets.forEach(release);
    };
  }, [onFailure, team]);
  return <figure className="warehouse-figure">
    <div ref={host} className="warehouse-stage" role="img" aria-label={caption}>
      {!ready && <span role="status">正在载入三维仓库…</span>}
    </div>
    <figcaption>{caption}{team && ' ｜ 林德薇恩 · 协调员，尤诺 · 执行员'}</figcaption>
  </figure>;
}

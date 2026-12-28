import * as THREE from 'three';
import {GLTFLoader} from 'three/addons/loaders/GLTFLoader.js';
import {OrbitControls} from 'three/addons/controls/OrbitControls.js';

export async function createWorld(host, replay, updateBubble) {
  const load = new GLTFLoader().setPath('./harbor3d/');
  const [harbor, ...figures] = await Promise.all(
    ['fog-harbor.glb','iuno-chibi.glb','lindewein.glb','elda.glb?v=3'].map(name=>load.loadAsync(name))
  );
  const renderer = new THREE.WebGLRenderer({antialias:true,alpha:false});
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0xe7efe9);
  renderer.setPixelRatio(Math.min(devicePixelRatio,1.6));
  renderer.shadowMap.enabled=true;
  renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  renderer.domElement.setAttribute('aria-label','雾港三维回放，可拖动旋转、滚轮缩放');
  host.append(renderer.domElement);
  const camera=new THREE.OrthographicCamera(-12,12,7,-7,.1,100);
  const orbit=new OrbitControls(camera,renderer.domElement);
  orbit.enablePan=false;orbit.minZoom=.82;orbit.maxZoom=2.5;
  orbit.minPolarAngle=.38;orbit.maxPolarAngle=1.18;
  camera.position.set(4,16,25);orbit.target.set(0,1,0);orbit.update();orbit.saveState();
  const sky=new THREE.HemisphereLight(0xfff5de,0xa2bbbd,2.0);
  const sun=new THREE.DirectionalLight(0xffe7bc,2.2);
  sun.position.set(-7,14,9);sun.castShadow=true;sun.shadow.mapSize.set(2048,2048);
  Object.assign(sun.shadow.camera,{left:-13,right:13,top:12,bottom:-12,near:.2,far:45});
  sun.shadow.bias=-.00055;sun.shadow.normalBias=.012;
  scene.add(harbor.scene,sky,sun);
  harbor.scene.traverse(o=>{if(o.isMesh){o.castShadow=true;o.receiveShadow=true}});
  const boat=harbor.scene.getObjectByName('Coaster');
  const docked=boat.position.clone();
  const cargo=[0,1,2].map(i=>harbor.scene.getObjectByName('Freight'+i));
  const lamps=[1,2].map(i=>harbor.scene.getObjectByName('WatchLamp'+i));
  lamps.forEach(l=>{l.material=l.material.clone()});
  const actors=figures.map((g,i)=>{
    const mover=new THREE.Group(), figure=g.scene;
    const box=new THREE.Box3().setFromObject(figure), height=box.max.y-box.min.y;
    const center=box.getCenter(new THREE.Vector3()), scale=1.58/height;
    figure.scale.multiplyScalar(scale);
    figure.position.set(-center.x*scale,-box.min.y*scale,-center.z*scale);
    mover.add(figure);scene.add(mover);
    figure.traverse(o=>{if(o.isMesh)o.castShadow=true});
    const mixer=new THREE.AnimationMixer(figure);
    const clips=Object.fromEntries(g.animations.map(c=>[c.name,mixer.clipAction(c)]));
    const boots=[];if(i===2)figure.traverse(o=>{if(/^Boot[_ ]-?1$/.test(o.name))boots.push([o,o.position.clone()])});
    const tag=document.createElement('span');tag.className='harbor-name';tag.textContent=['尤诺','林德薇恩','艾尔妲'][i];host.append(tag);
    return {mover,figure,mixer,clips,boots,tag,active:null,base:figure.position.clone(),path:[]}
  });
  const homes=[-6.6,-2.3,2];
  function station(s,i){
    const move=replay.shifts[Math.min(s,replay.shifts.length)-1]?.[i].move;
    if(move==='值守')return new THREE.Vector3(5.37+i*1.62,.52,3.91+i%2*.26);
    if(move==='交私单'||move==='交补给')return new THREE.Vector3(-6.03+i*1.49,.49,1.52+i%2*.35);
    if(move==='短驳')return new THREE.Vector3(-7.9+i*6,.495,-.84);
    return new THREE.Vector3(homes[i],.495,-1.8);
  }
  // Each station joins the same dry quay. Both pier and causeway have separate entrances.
  function approach(p,i){
    const lane=-1.04-i*.21;
    if(p.z>0&&p.x>0){const x=6.20+i*.40;return [new THREE.Vector3(x,.52,3.91+i%2*.26),new THREE.Vector3(x,.49,lane)]}
    return [new THREE.Vector3(p.x,.49,lane)]
  }
  let stage=0,began=0,duration=0,oldBoat=docked.clone(),nextBoat=docked.clone(),last=0,visible=true;
  function change(s,animate){
    stage=s;began=performance.now();duration=animate&&!matchMedia('(prefers-reduced-motion: reduce)').matches?2200:0;
    actors.forEach((a,i)=>{
      const p=a.mover.position.clone(), dest=station(s,i);
      const way=duration&&p.distanceTo(dest)>.06?[p,...approach(p,i),...approach(dest,i).reverse(),dest]:[dest];
      a.path=way.filter((v,j)=>!j||v.distanceTo(way[j-1])>.005);
      a.lengths=a.path.slice(1).map((v,j)=>v.distanceTo(a.path[j]));
      a.distance=a.lengths.reduce((sum,x)=>sum+x,0);if(!duration)a.mover.position.copy(dest);
    });
    const idx=Math.min(s,replay.shifts.length)-1,frame=replay.frames[idx];
    const night=s>0&&s<=9&&s%3===0;
    sky.intensity=night?1.22:2.0;sun.intensity=night?1.05:2.2;
    scene.background.set(night?0x758d9b:0xe7efe9);
    cargo.forEach((o,i)=>o.visible=!!frame?.cargo.includes(['粮食','药品','机件'][i]));
    oldBoat.copy(boat.position);nextBoat.copy(docked);
    if(!(frame?.route&&s>=4)){nextBoat.x+=4.35;nextBoat.z+=.93}
    if(!duration)boat.position.copy(nextBoat);
  }
  function resize(){
    const w=host.clientWidth,h=host.clientHeight;if(!w||!h)return;
    const half=Math.max(6.5,11.45*h/w);
    camera.left=-half*w/h;camera.right=half*w/h;camera.top=half;camera.bottom=-half;
    camera.updateProjectionMatrix();renderer.setSize(w,h,false)
  }
  new ResizeObserver(resize).observe(host);
  const head=new THREE.Vector3();
  function anchor(i,height){
    head.copy(actors[i].mover.position);head.y+=height;head.project(camera);
    return [(head.x+1)/2,(1-head.y)/2]
  }
  function tick(now){
    requestAnimationFrame(tick);
    if(!visible||document.hidden){last=0;return}
    const dt=last?Math.min((now-last)/1000,.08):0;last=now;
    let t=duration?Math.min(1,(now-began)/duration):1;t=t*t*(3-2*t);
    actors.forEach((a,i)=>{
      const walking=t<1&&a.distance>.06;
      if(walking){
        let d=a.distance*t,j=0;
        while(j<a.lengths.length-1&&d>a.lengths[j]){d-=a.lengths[j];j++}
        const p=a.path[j],q=a.path[j+1];a.mover.position.lerpVectors(p,q,d/a.lengths[j]);
        a.mover.rotation.y=Math.atan2(q.x-p.x,q.z-p.z);
      }else{a.mover.position.copy(a.path.at(-1));a.mover.rotation.y=.12}
      const next=a.clips[walking?'Walk':'Idle']??null;
      if(next!==a.active){a.active?.fadeOut(.13);next?.reset().fadeIn(.13).play();a.active=next}
      a.mixer.update(dt);
      if(i===2){
        const stride=walking?Math.sin((now-began)*.016):0;
        a.figure.position.y=a.base.y+Math.abs(stride)*.047;
        a.figure.rotation.z=stride*.043;
        a.boots.forEach(([o,p],j)=>{o.position.z=p.z+stride*(j?1:-1)*.13});
      }
      const [x,y]=anchor(i,-.02);a.tag.style.left=(x*100)+'%';a.tag.style.top=(y*100)+'%';
    });
    const guards=(t===1&&(stage===3||stage===6))?replay.shifts[stage-1].filter(e=>e.move==='值守').length:0;
    lamps.forEach((o,i)=>{o.material.emissive.setHex(i<guards?0xffb239:0x000000);o.material.emissiveIntensity=1.6});
    boat.position.lerpVectors(oldBoat,nextBoat,t);renderer.render(scene,camera);updateBubble()
  }
  change(0,false);resize();requestAnimationFrame(tick);
  return {change,anchor:i=>anchor(i,1.67),setVisible(v){visible=v;if(v)resize()},reset(){orbit.reset()}}
}

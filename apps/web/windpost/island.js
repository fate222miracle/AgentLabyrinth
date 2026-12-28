import * as T from 'three'
import {OrbitControls} from 'three/examples/jsm/controls/OrbitControls.js'
import {GLTFLoader} from 'three/examples/jsm/loaders/GLTFLoader.js'
import model from './04_Polar_Relay.glb?url'
const w=document.querySelector('#world'),loading=document.querySelector('#loading')
const presets=[
 ['全岛',[0,2.38,0],[4.95,24.6,32],54.6,42.17],
 ['冷链港',[-13,2.4,6.45],[5,9,15],11.9,10.65],
 ['杉木谷',[-3.6,3.71,-7.1],[5.2,10.7,16],12.31,10.72],
 ['观星台',[12.14,6.37,-8.132],[-3.6,13.98,16],12.91,11.15],
 ['海滨镇',[9.37,2.35,6.72],[7,10.78,19],24.71,18.2],
 ['俯瞰',[0,1.1,0],[0,36,.01],51.03,42.43],
 ['山背邮站',[-.48,1.74,-13.954],[-4,9,-17],13.35,10.05],
 ['风车坡',[-13.84,4.841,-4.55],[-4,8,15],14.56,11.17],["灯塔",[17,3.53,11.3],[-10,7,12],11.2,10.74]]
const scene=new T.Scene(),cam=new T.OrthographicCamera(-20,20,20,-20,.1,250)
const canvas=document.createElement('canvas')
if(!canvas.getContext('webgl2',{alpha:true,antialias:true,powerPreference:'high-performance'})){
 loading.textContent='请在浏览器中启用硬件加速和 WebGL 2，再刷新页面。'
 document.querySelectorAll('aside,footer,#light').forEach(el=>el.remove())
 throw new Error('WebGL 2 unavailable')
}
const expand=document.querySelector('#expand')
expand.hidden=!document.fullscreenEnabled
expand.onclick=async()=>{
 try{
  if(document.fullscreenElement)await document.exitFullscreen()
  else await document.documentElement.requestFullscreen()
 }catch{expand.hidden=true}
}
document.addEventListener('fullscreenchange',()=>{
 const full=Boolean(document.fullscreenElement)
 expand.setAttribute('aria-pressed',String(full))
 expand.title=full?'退出全屏':'全屏'
 expand.setAttribute('aria-label',expand.title)
})
const engine=new T.WebGLRenderer({canvas,antialias:true,alpha:true,powerPreference:'high-performance'})
engine.setPixelRatio(Math.min(devicePixelRatio,1.5))
engine.shadowMap.enabled=true;engine.shadowMap.type=T.PCFSoftShadowMap
engine.toneMapping=T.ACESFilmicToneMapping;engine.toneMappingExposure=.926
w.append(engine.domElement)
const ctl=new OrbitControls(cam,engine.domElement)
ctl.maxPolarAngle=Math.PI*.496;ctl.minPolarAngle=.0001;ctl.minZoom=.45;ctl.maxZoom=12;ctl.zoomToCursor=true
const key=new T.DirectionalLight(0xffe4be,2.08)
key.position.set(-30,39,25.5);key.castShadow=true;key.shadow.mapSize.setScalar(2048)
Object.assign(key.shadow.camera,{left:-30,right:30,top:30,bottom:-30,near:.2,far:93});key.shadow.camera.updateProjectionMatrix()
key.shadow.normalBias=.028;key.shadow.bias=-.00039;key.shadow.radius=2.6;key.shadow.intensity=.85
const rim=new T.DirectionalLight(0xffedd2,.82)
rim.position.set(4,7,-13);scene.add(new T.HemisphereLight(0xdceeff,0xe1d4c1,1.47),key,rim)
const slots=[],buttons=[]
const cove=new T.PointLight(0xffc584,1.21,4.2);cove.position.set(-.65,2.72,-16.214)
const brook=new T.PointLight(0xc9edff,3.16,5.2);brook.position.set(-3.845,4.421,-3.34)
scene.add(cove,brook)
const seals=[[-12.073,1.237,12.287],[4.029,1.237,13.26],[-6.796,4.527,-5.56]].map(p=>new T.Vector3(...p))
let down=null
function seal(e){
 if(cam.position.z<=ctl.target.z+.01)return false
 return seals.some(p=>{
  const v=p.clone().project(cam)
  return Math.hypot((v.x+1)*innerWidth/2-e.clientX,(1-v.y)*innerHeight/2-e.clientY)<Math.max(11,innerWidth*.013*cam.zoom)
 })
}
canvas.addEventListener('pointerdown',e=>{down=e.button===0?[e.clientX,e.clientY]:null})
canvas.addEventListener('pointermove',e=>{const over=seal(e);canvas.style.cursor=over?'pointer':'grab';canvas.title=over?'跟着邮封去山背':''})
canvas.addEventListener('pointerup',e=>{
 if(down&&Math.hypot(e.clientX-down[0],e.clientY-down[1])<5&&seal(e))go(6)
 down=null
})
// Light pools are rasterized once in island space. No change to the original scene graph.
const sky=scene.children.find(o=>o.isHemisphereLight)
const night={value:1}, life={value:0}, lights=new Map(),glints=[]
const lit=[[...[-7.62,-6.02,1.25]],[-.75,-7.92,1.248],[3.13,-10.23,1.249],[10.07,-7.23,1.248],[13.89,-7.59,1.248],[-9.21,-2.79,1.252],[-11.11,4.46,3.406],[1.03,-.32,1.248],[2.89,3.75,3.405],[7.61,7.14,4.943],[-13.68,-9.97,1.252]]
const pools=lit.map(([x,y,z])=>[x,-y,z+1.334,1.42,1.06])
pools.push([7.3,5.33,2.18,1.5,1.04],[10.22,4.97,2.313,1.54,1],[13.33,6.95,2.14,1.38,.88],[-10.44,-6.81,4.3,1.4,.89],[-14.59,-3.52,4.36,1.17,.92],[16.16,10.96,2.16,1,.86],[2.49,5.57,2.2,1.66,.61],[-.52,-15.39,2.73,1.37,.65],[17.4,11.44,6.155,1.51,1.14],[-13,7.33,3,2.78,.45,1],[-3.6,-6.16,4.59,2.8,.37],[12.14,-6.33,6.46,2.88,.46,1])
const shape=512,field=new Uint8Array(shape*shape*4)
for(const [x,z,y,r,p,c] of pools){
 const xc=(x+24)*shape/48,zc=(z+24)*shape/48,R=r*shape/48
 for(let j=Math.max(0,Math.floor(zc-3*R));j<Math.min(shape,zc+3*R);j++)
 for(let i=Math.max(0,Math.floor(xc-3*R));i<Math.min(shape,xc+3*R);i++){
  const v=p*Math.exp(-((j-zc)**2+(i-xc)**2)/R**2)*205
  const k=(j*shape+i)*4
  if(v<.5)continue
  const a=field[k],weight=v*v/(a*a+v*v)
  field[k+1]=Math.round(field[k+1]*(1-weight)+y*25.5*weight)
  field[k+2]=Math.round(field[k+2]*(1-weight)+(c?255:0)*weight)
  field[k]=Math.min(255,Math.round(Math.hypot(a,v)))
  field[k+3]=255
 }
}
const lightmap=new T.DataTexture(field,shape,shape)
lightmap.minFilter=lightmap.magFilter=T.LinearFilter;lightmap.needsUpdate=true
function lightMaterial(m){
 if(lights.has(m))return
 lights.set(m,m.emissiveIntensity)
 m.onBeforeCompile=s=>{
  s.uniforms.evening=night;s.uniforms.bay=life;s.uniforms.lantern= {value:lightmap}
  s.vertexShader='varying vec3 at;\n'+s.vertexShader.replace('#include <project_vertex>','#include <project_vertex>\nat=(modelMatrix*vec4(transformed,1.)).xyz;')
  s.fragmentShader='varying vec3 at;uniform sampler2D lantern;uniform float evening,bay;\n'+s.fragmentShader.replace('#include <opaque_fragment>',`
    vec3 pool=texture2D(lantern,at.xz/48.+.5).rgb;
    float dh=pool.g*10.-at.y;
    float b=pool.r*exp(-.54*abs(dh))*evening;
    outgoingLight+=b*diffuseColor.rgb*mix(vec3(2.64,1.24,.41),vec3(.72,1.83,2.56),pool.b);
    ${m.name==='TidalShelf'?`
    float warp=sin(at.x*2.1+at.z*3.4+bay*2.)+.53*cos(at.x*4.7-at.z*3.2-bay*3.);
    float wave=sin(at.z*15.+warp+bay*5.)+.56*cos(at.z*23.+at.x*1.9+bay*4.);
    float breaker=.5+.5*sin(at.x*8.2-at.z*4.8+warp-bay*2.);
    float streak=smoothstep(.53,1.4,wave)*(.25+.75*breaker)*(1.-smoothstep(.001,.025,abs(at.y-.0075)));
    outgoingLight+=vec3(.007,.017,.018)*streak;
    float reflection=exp(-1.34*pow(abs((at.x-17.4)+.16*warp),2.)-.55*abs(at.z-13.56));
    outgoingLight+=evening*vec3(.41,.21,.076)*reflection*streak;
    `:''}
    #include <opaque_fragment>
  `)
 }
 m.customProgramCacheKey=()=>m.name==='TidalShelf'?'sea':'hills'
}
const halo=document.createElement('canvas');halo.width=halo.height=128
const pen=halo.getContext('2d'),fall=pen.createRadialGradient(64,64,0,64,64,64)
for(const [d,a] of [[0,1],[.15,.55],[.38,.19],[.7,.045],[1,0]])fall.addColorStop(d,'rgba(255,255,255,'+a+')')
pen.fillStyle=fall;pen.fillRect(0,0,128,128)
const glow=new T.CanvasTexture(halo)
for(const [x,z,y,size] of [...pools.slice(0,11).map(([x,z,y])=>[x,z,y,1.78]),[17.402,11.438,6.19,4.4]]){
 const sprite=new T.Sprite(new T.SpriteMaterial({map:glow,blending:T.AdditiveBlending,color:0xffb76c,depthWrite:false,toneMapped:false}))
 sprite.scale.setScalar(size)
 sprite.position.set(x,y,z);sprite.userData.base=sprite.position.clone()
 scene.add(sprite);glints.push(sprite)
}
const shaft=new T.ShaderMaterial({transparent:true,blending:T.AdditiveBlending,depthWrite:false,side:T.BackSide,
 uniforms:{evening:night},
 vertexShader:`varying vec2 co;
 void main(){co=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
 fragmentShader:`uniform float evening;varying vec2 co;
 void main(){gl_FragColor=vec4(1.,.78,.43,evening*.235*pow(max(0.,1.-co.y),2.1));}`})
function beacon(o){
 for(const s of [1,-1]){
 const ray=new T.Mesh(new T.CylinderGeometry(.896,.17,6.3,36,1,true),shaft)
 ray.position.x=s*3.84;ray.rotation.z=-s*Math.PI/2;o.add(ray)
 }
}
const choices=[...document.querySelectorAll('#light button')]
let tween
function illuminate(t){
 night.value=t
 key.color.setHex(0xffe4be).lerp(new T.Color(0x96b6ff),t);key.intensity=2.08-1.01*t
 sky.color.setHex(0xdceeff).lerp(new T.Color(0x94b5f5),t);sky.intensity=1.47-.54*t
 sky.groundColor.setHex(0xe1d4c1).lerp(new T.Color(0x52658e),t)
 rim.color.setHex(0xffedd2).lerp(new T.Color(0xffac83),t);rim.intensity=.82-.13*t
 for(const [m,k] of lights){
  if(['wick','lamp'].includes(m.name))m.emissiveIntensity=.31+(k-.31)*t
  if(m.name==='glow')m.emissiveIntensity=k*(1-.42*t)
 }
 glints.forEach(o=>o.material.opacity=t*.53)
 document.querySelector('#twilight').style.opacity=t
}
choices.forEach((b,j)=>b.onclick=()=>{
 cancelAnimationFrame(tween)
 choices.forEach((c,i)=>c.setAttribute('aria-pressed',i===j))
 const start=performance.now(),was=night.value
 function fade(now){
 const f=reduced.matches?1:Math.min((now-start)/1100,1)
 illuminate(was+(j-was)*f*f*(3-2*f));render()
 if(f<1)tween=requestAnimationFrame(fade)
 }
 fade(start)
})


let active=0,frame,ready=false
function render(){if(ready){
 life.value=mix.time*Math.PI/16
 const front=cam.position.clone().sub(ctl.target).normalize()
 for(const o of glints)o.position.copy(o.userData.base).addScaledVector(front,o.scale.x*.16)
 engine.render(scene,cam)
}}
const reduced=matchMedia('(prefers-reduced-motion: reduce)')
const play=document.getElementById('motion')
let running=!reduced.matches, mix, last, tickId
function tick(now){
  if(!ready||!running||document.hidden)return
  if(!last||now-last>=1000/30-1){
    mix.update(last?Math.min((now-last)/1000,.16):0)
    last=now
    render()
  }
  tickId=requestAnimationFrame(tick)
}
function sync(){
 cancelAnimationFrame(tickId);last=0
 play.textContent=running?'暂停动效':'播放动效'
 play.setAttribute('aria-pressed',String(running))
 if(ready&&running&&!document.hidden)tickId=requestAnimationFrame(tick)
}
play.onclick=()=>{running=!running;sync()}
reduced.addEventListener('change',()=>{running=!reduced.matches;sync()})
document.addEventListener('visibilitychange',sync)
sync()
function go(k,snap=false){
 cancelAnimationFrame(frame)
 const [,target,dir,width,height]=presets[k]
 active=k
 document.body.classList.toggle('detail',k!==0&&k!==5)
 buttons.forEach((b,j)=>b.setAttribute('aria-pressed',k===j))
 const start=performance.now(),a=ctl.target.clone(),b=new T.Vector3(...target)
 const f=cam.position.clone().sub(a).normalize(),g=new T.Vector3(...dir).normalize()
 const polarA=new T.Spherical().setFromVector3(f),polarB=new T.Spherical().setFromVector3(g)
 const angle=Math.atan2(Math.sin(polarB.theta-polarA.theta),Math.cos(polarB.theta-polarA.theta))
 const zoom=cam.zoom,to=40/Math.max(width,height*innerWidth/innerHeight)
 const step=now=>{
  const t=snap||matchMedia('(prefers-reduced-motion: reduce)').matches?1:Math.min((now-start)/(Math.abs(angle)>2?1040:740),1)
  const s=t*t*(3-2*t)
  ctl.target.lerpVectors(a,b,s);cam.position.setFromSphericalCoords(54,polarA.phi+s*(polarB.phi-polarA.phi),polarA.theta+s*angle).add(ctl.target)
  cam.zoom=zoom*Math.pow(to/zoom,s);cam.updateProjectionMatrix();ctl.update();if(t===1)render()
  if(t<1)frame=requestAnimationFrame(step)
 }
 step(start)
}
presets.forEach(([title],i)=>{
 const b=document.createElement('button');b.textContent=title;b.onclick=()=>go(i)
 document.querySelector('nav').append(b);buttons.push(b)
})
ctl.addEventListener('start',()=>{cancelAnimationFrame(frame);buttons.forEach(b=>b.setAttribute('aria-pressed','false'))})
ctl.addEventListener('change',render)
function resize(){
 document.querySelector('footer p').textContent=matchMedia('(pointer:coarse)').matches||innerWidth<630?'单指旋转　·　双指缩放或平移':'拖动旋转　·　滚轮缩放　·　右键平移'
 const h=innerHeight/innerWidth*20
 cam.top=h;cam.bottom=-h;engine.setSize(innerWidth,innerHeight);go(active,true)
}
window.addEventListener('resize',resize)
resize()
document.querySelector('#reset').onclick=()=>go(0)
const proxy=document.querySelector('#proxy')
let show=true
proxy.onclick=()=>{
 show=!show;slots.forEach(o=>o.visible=show)
 proxy.setAttribute('aria-pressed',show);proxy.textContent=show?'隐藏机器人':'显示机器人';render()
}
// Vite serves a hashed URL. The single-file offline build embeds the same GLB as bytes.
const loader=new GLTFLoader()
const island=typeof model==='string'?loader.loadAsync(model):loader.parseAsync(model.buffer,'')
island.then(g=>{
 g.scene.traverse(o=>{
  if(o.name.includes('SLOT')){slots.push(o);o.visible=show}
  if(o.isMesh){lightMaterial(o.material);o.castShadow=!o.parent?.name.includes('Sea');o.receiveShadow=true}
 })
 if(slots.length!==9)console.warn('Slots',slots.length)
 const rotor=g.scene.children.flatMap(o=>o.children).find(o=>o.name.includes("Optic")&&!o.isMesh)
 if(!rotor)throw Error("missing beacon")
 beacon(rotor);illuminate(night.value)
 scene.add(g.scene)
 mix=new T.AnimationMixer(g.scene)
 for(const clip of g.animations)mix.clipAction(clip).play()
 mix.update(0)
 if(!g.animations.length)console.error('Missing motion')
 ready=true;loading.remove();go(active,true);sync()
}).catch(()=>{
 loading.textContent='风邮岛加载失败，请检查网络后重试。'
 const retry=document.createElement('button')
 retry.textContent='重新加载'
 retry.style.background='#28494e'
 retry.onclick=()=>location.reload()
 loading.append(retry)
})

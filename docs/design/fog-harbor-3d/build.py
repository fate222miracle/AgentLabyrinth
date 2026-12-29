"""Blender background build. Supply the output directory after --."""
from pathlib import Path
import math
import random
import sys

import bpy
import bmesh
from mathutils import Vector

out = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
out.mkdir(exist_ok=True, parents=True)
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
rng = random.Random(31)
palette = dict(sea="408e98", foam="96cfc5", deep="254b61", stone="839394", cap="c8bb9e",
               green="9cab80", path="e1cbaa", dark="42505a", board="985e42", honey="c59466",
               cream="f1e3be", red="aa5044", blue="4b7085", teal="527d72", brass="d89d4d",
               glass="88b4b0", white="faf0d1", pine="557960", leaf="81a070", slate="616779")
materials = {}
for key, hexcode in palette.items():
    rgb = [int(hexcode[i:i+2], 16)/255 for i in (0,2,4)]
    mat = bpy.data.materials.new(key)
    linear = [v/12.92 if v<.04045 else ((v+.055)/1.055)**2.4 for v in rgb]
    mat.diffuse_color = (*linear,1)
    mat.use_nodes = True
    bs = mat.node_tree.nodes.get("Principled BSDF")
    bs.inputs["Base Color"].default_value=(*linear,1)
    bs.inputs["Roughness"].default_value=.48 if key in ("sea","glass","brass") else .83
    materials[key]=mat

def group(name):
    ob=bpy.data.objects.new(name,None)
    scene.collection.objects.link(ob)
    return ob

root=group("Harbor")
def mesh(name, verts, faces, color, bevel=0):
    data=bpy.data.meshes.new(name)
    data.from_pydata(verts,[],faces);data.update()
    obj=bpy.data.objects.new(name,data);scene.collection.objects.link(obj);obj.parent=root
    data.materials.append(materials[color])
    if bevel:
        mod=obj.modifiers.new("Soft edges","BEVEL");mod.width=bevel;mod.segments=2
        mod=obj.modifiers.new("Weighted corners","WEIGHTED_NORMAL")
    return obj

def loft(name,rings,color,bevel=0):
    n=len(rings[0]); k=len(rings)
    faces=[tuple(reversed(range(n))),tuple(range((k-1)*n,k*n))]
    faces += [(j*n+i,j*n+(i+1)%n,(j+1)*n+(i+1)%n,(j+1)*n+i)
              for j in range(k-1) for i in range(n)]
    return mesh(name,[v for ring in rings for v in ring],faces,color,bevel)

def slab(name, outline, low, high, color, edge=0):
    return loft(name,[[(x,y,z) for x,y in outline] for z in (low,high)],color,edge)

def box(name,x,y,z,w,d,h,color,edge=.025):
    ob=slab(name,[(-w/2,-d/2),(w/2,-d/2),(w/2,d/2),(-w/2,d/2)],-h/2,h/2,color,edge)
    ob.location=(x,y,z);return ob

def roundbody(name,x,y,profile,color,n=20):
    return loft(name,[[(x+r*math.cos(i*math.tau/n),y+r*math.sin(i*math.tau/n),z)
                       for i in range(n)] for z,r in profile],color)

def rod(name,a,b,r,color,n=8):
    a,b=Vector(a),Vector(b);q=(b-a).to_track_quat('Z','Y')
    return loft(name,[[list(p+q@Vector((r*math.cos(i*math.tau/n),r*math.sin(i*math.tau/n),0)))
                       for i in range(n)] for p in (a,b)],color)

outline=[(-10,-5.9),(-9.3,-6.6),(9.3,-6.6),(10,-5.9),(10,6),(9.3,6.7),(-9.3,6.7),(-10,6)]
slab("Deep water cutaway",outline,-1.35,-.58,"deep",.18)
slab("Tidal water",outline,-.65,-.29,"sea",.12)
land=[(-9.8,.65),(-8,.14),(-2,.14),(2,.42),(5.3,.36),(8.1,.6),(9.8,1.3),(9.8,6),(9.2,6.48),(-9.2,6.48),(-9.8,6)]
slab("Quayside rock",land,-.65,.30,"stone",.08)
slab("Quay coping",land,.27,.44,"cap",.055)
slab("Warehouses meadow",[(x*.99,y+.06 if y<2 else y-.05) for x,y in land],.43,.47,"green",.025)
box("Quayside lane",0,1.35,.475,18.5,1.4,.035,"path",.07)
for i in range(45):
    x=rng.uniform(-9.3,9.3);y=rng.uniform(-6,-.7)
    box("Tide ripple",x,y,-.282,rng.uniform(.13,.74),.025,.009,"foam",.004)
for i in range(19):
    x=-8.0+i*.7
    box("Quay ashlar",x,.19 if x<-.7 else .42,.075,.65,.23,.33,"stone" if i%3 else "cap")

def gable(name,x,y,w,d,wall,ridge,color):
    # Ridge runs across the facade; both roof slopes have real eaves.
    for side in (-1,1):
        a=y+side*(d/2+.18); b=y
        ring=[(x-w/2-.14,a,wall),(x+w/2+.14,a,wall),(x+w/2+.14,b,ridge),(x-w/2-.14,b,ridge)]
        if side==1:ring.reverse()
        loft(name,[ring,[(u,v,z+.11) for u,v,z in ring]],color,.023)
        for j in range(1,5):
            t=j/5
            box("Roof course",x,a*(1-t)+b*t,wall*(1-t)+ridge*t+.115,w+.28,.045,.045,color,.014)
    rod("Ridge tile",(x-w/2-.19,y,ridge+.12),(x+w/2+.19,y,ridge+.12),.08,color)
    for end in (-1,1):
        u=x+end*w/2
        mesh("Gable end",[(u,y-d/2,wall),(u,y+d/2,wall),(u,y,ridge)],[(0,1,2),(2,1,0)],"cream")

def barrel(x,y,z,r=.28):
    roundbody("Oak staves",x,y,[(z,r*.82),(z+.12,r),(z+.42,r),(z+.56,r*.84)],"honey",12)
    for h in (.11,.44):roundbody("Iron hoop",x,y,[(z+h,r*1.02),(z+h+.045,r*1.02)],"dark",12)

def window(x,y,z):
    box("Window casing",x,y,z,.7,.12,.76,"cream")
    box("Window panes",x,y-.07,z,.58,.06,.63,"glass")
    box("Mullion",x,y-.115,z,.045,.05,.66,"white")
    box("Transom",x,y-.12,z,.61,.05,.045,"white")
    box("Sill",x,y-.085,z-.4,.82,.24,.09,"honey")

for i,(x,color) in enumerate([(-6.6,"red"),(-2.3,"teal"),(2.0,"blue")]):
    root=group(["GrainExchange","Apothecary","EngineShed"][i]); y=3.94; w=3.45; d=2.65
    box("Stone footings",x,y,.62,w+.22,d+.2,.30,"stone")
    box("Limewashed timber",x,y,1.57,w,d,1.77,"cream")
    gable("Tiled roof",x,y,w,d,2.46,3.38+.12*i,color)
    for dx in (-1.60,0,1.60):box("Timber upright",x+dx,y-d/2-.025,1.60,.1,.10,1.77,"honey")
    for dx in (-1.05,.98):window(x+dx*1.12,y-d/2-.07,1.73)
    box("Door recess",x,y-d/2-.08,1.34,.96,.18,1.40,"dark")
    for j in range(5):box("Painted door plank",x-.36+j*.18,y-d/2-.19,1.36,.17,.07,1.22,color)
    for z in (.86,1.79):box("Door strap",x,y-d/2-.24,z,.86,.08,.077,"honey")
    for j in range(7):
        aw=box("Striped canvas",x-.86+j*.286,2.28,2.27,.289,.78,.08,color if j%2 else "white",.012)
        aw.rotation_euler.x=.16
        box("Canvas valance",x-.86+j*.286,1.9,2.164,.287,.07,.13,color if j%2 else "white")
    for dx in (-.9,.9):rod("Awning finial",(x+dx,1.98,.49),(x+dx,1.98,2.2),.043,"board")
    box("Chimney",x+.95,y+.44,3.08,.35,.46,.95,"stone")
    box("Chimney cap",x+.95,y+.44,3.55,.43,.53,.11,"cream")
    # Maker's mark painted on the roof-facing side of a raised plaque.
    box("Hanging sign",x,2.48,2.74,1.00,.14,.52,"dark")
    if i==0:
        for j in range(3):
            rod("Ear of grain",(x-.22+j*.19,2.387,2.62),(x-.10+j*.19,2.387,2.88),.052,"brass")
    elif i==1:
        box("Medical cross",x,2.38,2.74,.43,.045,.13,"white")
        box("Medical cross",x,2.38,2.74,.13,.045,.38,"white")
    else:
        for j in range(6):
            angle=j*math.pi/3
            rod("Wheel spoke",(x,2.38,2.74),(x+.22*math.cos(angle),2.38,2.74+.20*math.sin(angle)),.041,"brass")
    barrel(x+1.45,2.02,.49)
    box("Back window",x,y+d/2+.035,1.65,1,.10,.56,"glass")
    if i==0:
        for dx,dy in [(-1.38,-.42),(-1.15,-.68)]:
            roundbody("Tied grain sack",x+dx,2.35+dy,[(.49,.17),(.61,.24),(.85,.22),(.94,.085),(1,.11)],"cap",12)
    elif i==1:
        box("Herb trough",x-1.19,2.13,.68,.87,.39,.38,"board")
        for k in range(5):
            roundbody("Herb rosette",x-1.51+k*.15,2.12,[(.85,.07),(1.01,.14),(1.13+k%2*.10,.02)],"leaf",7)
    else:
        for k in range(3):
            rod("Spare iron stock",(x-.9,2.13,.55+.12*k),(x-1.63,2.13,.55+.12*k),.09,"slate")
        roundbody("Workshop vent",x-.82,4.01,[(3.3,.19),(3.76,.19),(3.83,.30),(3.97,.12)],"dark",12)

root=group("TimberPier")
for i in range(19):
    box("Landing plank",-4.55,.54-i*.222,.39,4.4,.211,.19,["honey","honey","board"][i%3],.022)
for x in (-6.64,-2.46):
    for y in (.45,-1.3,-3.48):
        roundbody("Driven pile",x,y,[(-.68,.13),(.62,.14),(.72,.115)],"board")
        roundbody("Mooring collar",x,y,[(.52,.15),(.59,.15)],"dark")
for x in (-5.6,-3.4):box("Underdeck stringer",x,-1.5,.17,.22,4.45,.28,"board")
for radius in (.17,.215,.26):
    for j in range(14):
        a=j*math.tau/14;b=(j+1)*math.tau/14
        rod("Coiled mooring line",(-3.25+radius*math.cos(a),-2.8+radius*math.sin(a),.512),
            (-3.25+radius*math.cos(b),-2.8+radius*math.sin(b),.512),.022,"cream",6)
box("Crane stone plinth",-6.4,.85,.65,.9,.82,.36,"stone")
rod("Crane timber",(-6.4,.85,.75),(-6.4,.85,3.08),.13,"board")
rod("Crane jib",(-6.4,.85,2.98),(-6.4,-.85,2.98),.11,"honey")
rod("Crane knee",(-6.4,.85,1.74),(-6.4,-.63,2.96),.095,"honey")
rod("Hoist cable",(-6.4,-.75,2.98),(-6.4,-.75,1.55),.024,"dark")
barrel(-7.19,.96,.49);barrel(-7.60,1.38,.49)
root=group("Breakwater")
box("Raised causeway",7.05,-.85,.03,2.8,4.3,.85,"stone",.11)
box("Coping stone",7.05,-.85,.44,2.84,4.32,.095,"cap",.06)
box("Light station platform",7.05,-3.2,.04,4.30,2.84,.85,"stone",.15)
box("Platform cap",7.05,-3.2,.465,4.32,2.84,.10,"cap",.08)
for j in range(6):
    for x in (5.65,8.46):box("Cut granite block",x,.25-j*.58,.07,.22,.54,.48,"stone" if j%2 else "cap")
lx,ly=8.12,-2.36
roundbody("Flared foundation",lx,ly,[(.51,.90),(.69,.94),(.84,.73)],"stone",32)
for lo,hi,r,s,col in [(.84,1.72,.72,.63,"cream"),(1.72,2.52,.63,.55,"red"),(2.52,3.46,.55,.47,"cream")]:
    roundbody("Tapered tower",lx,ly,[(lo,r),(hi,s)],col,32)
roundbody("Gallery corbel",lx,ly,[(3.46,.47),(3.55,.74),(3.66,.75)],"dark",28)
for j in range(12):
    a=j*math.tau/12;b=(j+1)*math.tau/12
    p=(lx+.69*math.cos(a),ly+.69*math.sin(a))
    rod("Gallery rail post",(*p,3.65),(*p,3.94),.022,"cream")
    rod("Gallery handrail",(*p,3.94),(lx+.69*math.cos(b),ly+.69*math.sin(b),3.94),.027,"cream")
roundbody("Fresnel lantern",lx,ly,[(3.68,.41),(4.21,.41)],"brass",12)
for j in range(8):
    a=j*math.tau/8;u=lx+.44*math.cos(a);v=ly+.44*math.sin(a)
    rod("Lantern astragal",(u,v,3.66),(u,v,4.23),.031,"dark")
roundbody("Lantern cap",lx,ly,[(4.22,.57),(4.33,.52),(4.69,.075),(4.82,.018)],"slate",24)
for j in range(2):
    x=5.34+j*.83
    roundbody("Watch pedestal",x,-2.10,[(.52,.18),(.66,.16),(1.04,.095)],"dark")
    ob=roundbody("WatchLamp"+str(j+1),x,-2.10,[(1.04,.13),(1.1,.17),(1.36,.14)],"glass")
    roundbody("Watch lantern shade",x,-2.10,[(1.36,.2),(1.49,.07)],"dark")

root=group("Coaster")
hull=[(-2.15,0),(-1.68,-.58),(.82,-.65),(1.58,-.44),(2.14,0),(1.57,.44),(.82,.65),(-1.68,.58)]
loft("Clinker hull", [[(x*k,y*k,z+abs(x)**2*.025) for x,y in hull] for z,k in [(-.51,.63),(-.19,.94),(.14,1),(.27,1.02)]],"board")
slab("Gunwale",hull,.25,.33,"cream",.025)
box("Aft cabin",-1.17,0,.56,.84,.74,.49,"cream");box("Wheelhouse roof",-1.17,0,.83,1,.89,.11,"teal")
box("Cabin porthole",-1.17,-.38,.61,.54,.04,.20,"glass")
rod("Mast",(-.08,0,.27),(-.08,0,3.1),.062,"board")
rod("Boom",(-.08,0,.68),(1.50,0,.84),.049,"honey")
for side,col,end,top in [(1,"white",1.48,2.93),(-1,"red",-1.21,2.63)]:
    vs=[];fs=[]
    for j in range(7):
        t=j/6
        for k in range(8):
            u=k/7;vs.append((-.08+(end+.08)*u*(1-t*.95),-.05-.22*math.sin(u*math.pi)*(1-t),.82+(top-.82)*t))
    for j in range(6):
        for k in range(7):
            a=8*j+k;fs.append((a,a+1,a+9,a+8))
    sail=mesh("Belly of sail",vs,fs,col);mod=sail.modifiers.new("Canvas thickness","SOLIDIFY");mod.thickness=.015
for x in (-1.82,1.89):rod("Standing rigging",(-.08,0,3.03),(x,0,.38),.018,"dark")
root.location=(-4.4,-4.61,0)
root=group("HarborGardens")
for x,y,scale in [(-9,4.7,1),(-8.4,5.8,.83),(-4.4,5.78,1.06),(.0,5.76,.84),(4.56,5.15,1.06),(6,4.98,1.27),(8,5.7,1.04),(9,2.9,.75)]:
    roundbody("Trunk",x,y,[(.47,.13),(.47+scale,.1)],"board",9)
    for k in range(3):
        z=.83+scale*k*.53
        roundbody("Coastal pine",x,y,[(z,.80*scale*(1-.16*k)),(z+scale*1.22,.025)],"pine" if k<2 else "leaf",10)
for i in range(3):
    root=group("Freight"+str(i));x=-5.76+i*.51
    box("Crate",x,-2.97,.70,.43,.46,.43,["brass","teal","blue"][i])
    for dx in (-.15,.15):box("Crate band",x+dx,-2.97,.70,.04,.47,.45,"cream",.008)

# Camera and lighting are kept in the editable project.
cam_data=bpy.data.cameras.new("Harbor overview");camera=bpy.data.objects.new("Harbor overview",cam_data)
scene.collection.objects.link(camera);camera.location=(5,-24,16)
camera.rotation_euler=(Vector((0,0,1.05))-camera.location).to_track_quat('-Z','Y').to_euler()
cam_data.type='ORTHO';cam_data.ortho_scale=24;scene.camera=camera
def area(name,location,energy,size):
    light=bpy.data.lights.new(name,"AREA");light.energy=energy;light.shape="DISK";light.size=size
    obj=bpy.data.objects.new(name,light);scene.collection.objects.link(obj);obj.location=location
    obj.rotation_euler=(-obj.location).to_track_quat('-Z','Y').to_euler()
area("Soft afternoon",(-5,-9,14),2150,9);area("Sea bounce",(9,4,10),1100,10)
scene.world=bpy.data.worlds.new("Sea mist");scene.world.color=(.54,.65,.66)
scene.render.engine='CYCLES';scene.cycles.samples=12;scene.cycles.use_denoising=True
scene.render.resolution_x=1050;scene.render.resolution_y=650;scene.render.resolution_percentage=100
scene.view_settings.view_transform="AgX"
for screen in bpy.data.screens:
    for a in screen.areas:
        if a.type=="VIEW_3D":a.spaces.active.region_3d.view_perspective="CAMERA";a.spaces.active.shading.color_type="MATERIAL"
bpy.ops.wm.save_as_mainfile(filepath=str(out/"FogHarbor.blend"))
# Combine only the web export, by assembly and material. Keep the state-driven lamps independent.
from collections import defaultdict
batches=defaultdict(list)
for obj in list(scene.objects):
    if obj.type=="MESH" and not obj.name.startswith("WatchLamp"):
        batches[(obj.parent.name,obj.data.materials[0].name)].append(obj)
for (assembly,material),parts in batches.items():
    if len(parts)<2:continue
    bpy.ops.object.select_all(action="DESELECT")
    for obj in parts:obj.select_set(True)
    bpy.context.view_layer.objects.active=parts[0]
    bpy.ops.object.convert(target="MESH")
    bpy.ops.object.join()
    bpy.context.object.name=assembly+"."+material
    data=bpy.context.object.data
    bm=bmesh.new();bm.from_mesh(data)
    bmesh.ops.triangulate(bm,faces=list(bm.faces))
    collapsed=[face for face in bm.faces if face.calc_area()<=1e-11]
    if collapsed:bmesh.ops.delete(bm,geom=collapsed,context="FACES")
    bm.to_mesh(data);bm.free()
bpy.ops.export_scene.gltf(filepath=str(out/"fog-harbor.glb"),export_apply=True,export_animations=False)
scene.render.filepath=str(out/"overview.png");bpy.ops.render.render(write_still=True)

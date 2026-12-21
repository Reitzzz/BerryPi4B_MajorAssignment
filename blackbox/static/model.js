import T from './vendor/three.js';
import { $, colors, icon } from './ui.js';

export function createModel(){
const {Scene,Group,Mesh,BoxGeometry,Vector3,OrthographicCamera,WebGLRenderer,MeshStandardMaterial,MeshBasicMaterial,DirectionalLight,HemisphereLight,CanvasTexture,SRGBColorSpace,PlaneGeometry,CylinderGeometry}=T;


const _tempNormal = new Vector3();

function getUv( faceDirVector, normal, uvAxis, projectionAxis, radius, sideLength ) {

	const totArcLength = 2 * Math.PI * radius / 4;

	// length of the planes between the arcs on each axis
	const centerLength = Math.max( sideLength - 2 * radius, 0 );
	const halfArc = Math.PI / 4;

	// Get the vector projected onto the Y plane
	_tempNormal.copy( normal );
	_tempNormal[ projectionAxis ] = 0;
	_tempNormal.normalize();

	// total amount of UV space alloted to a single arc
	const arcUvRatio = 0.5 * totArcLength / ( totArcLength + centerLength );

	// the distance along one arc the point is at
	const arcAngleRatio = 1.0 - ( _tempNormal.angleTo( faceDirVector ) / halfArc );

	if ( Math.sign( _tempNormal[ uvAxis ] ) === 1 ) {

		return arcAngleRatio * arcUvRatio;

	} else {

		// total amount of UV space alloted to the plane between the arcs
		const lenUv = centerLength / ( totArcLength + centerLength );
		return lenUv + arcUvRatio + arcUvRatio * ( 1.0 - arcAngleRatio );

	}

}

class RoundedBoxGeometry extends BoxGeometry {

	constructor( width = 1, height = 1, depth = 1, segments = 2, radius = 0.1 ) {

		// ensure segments is odd so we have a plane connecting the rounded corners
		segments = segments * 2 + 1;

		// ensure radius isn't bigger than shortest side
		radius = Math.min( width / 2, height / 2, depth / 2, radius );

		super( 1, 1, 1, segments, segments, segments );

		// if we just have one segment we're the same as a regular box
		if ( segments === 1 ) return;

		const geometry2 = this.toNonIndexed();

		this.index = null;
		this.attributes.position = geometry2.attributes.position;
		this.attributes.normal = geometry2.attributes.normal;
		this.attributes.uv = geometry2.attributes.uv;

		//

		const position = new Vector3();
		const normal = new Vector3();

		const box = new Vector3( width, height, depth ).divideScalar( 2 ).subScalar( radius );

		const positions = this.attributes.position.array;
		const normals = this.attributes.normal.array;
		const uvs = this.attributes.uv.array;

		const faceTris = positions.length / 6;
		const faceDirVector = new Vector3();
		const halfSegmentSize = 0.5 / segments;

		for ( let i = 0, j = 0; i < positions.length; i += 3, j += 2 ) {

			position.fromArray( positions, i );
			normal.copy( position );
			normal.x -= Math.sign( normal.x ) * halfSegmentSize;
			normal.y -= Math.sign( normal.y ) * halfSegmentSize;
			normal.z -= Math.sign( normal.z ) * halfSegmentSize;
			normal.normalize();

			positions[ i + 0 ] = box.x * Math.sign( position.x ) + normal.x * radius;
			positions[ i + 1 ] = box.y * Math.sign( position.y ) + normal.y * radius;
			positions[ i + 2 ] = box.z * Math.sign( position.z ) + normal.z * radius;

			normals[ i + 0 ] = normal.x;
			normals[ i + 1 ] = normal.y;
			normals[ i + 2 ] = normal.z;

			const side = Math.floor( i / faceTris );

			switch ( side ) {

				case 0: // right

					// generate UVs along Z then Y
					faceDirVector.set( 1, 0, 0 );
					uvs[ j + 0 ] = getUv( faceDirVector, normal, 'z', 'y', radius, depth );
					uvs[ j + 1 ] = 1.0 - getUv( faceDirVector, normal, 'y', 'z', radius, height );
					break;

				case 1: // left

					// generate UVs along Z then Y
					faceDirVector.set( - 1, 0, 0 );
					uvs[ j + 0 ] = 1.0 - getUv( faceDirVector, normal, 'z', 'y', radius, depth );
					uvs[ j + 1 ] = 1.0 - getUv( faceDirVector, normal, 'y', 'z', radius, height );
					break;

				case 2: // top

					// generate UVs along X then Z
					faceDirVector.set( 0, 1, 0 );
					uvs[ j + 0 ] = 1.0 - getUv( faceDirVector, normal, 'x', 'z', radius, width );
					uvs[ j + 1 ] = getUv( faceDirVector, normal, 'z', 'x', radius, depth );
					break;

				case 3: // bottom

					// generate UVs along X then Z
					faceDirVector.set( 0, - 1, 0 );
					uvs[ j + 0 ] = 1.0 - getUv( faceDirVector, normal, 'x', 'z', radius, width );
					uvs[ j + 1 ] = 1.0 - getUv( faceDirVector, normal, 'z', 'x', radius, depth );
					break;

				case 4: // front

					// generate UVs along X then Y
					faceDirVector.set( 0, 0, 1 );
					uvs[ j + 0 ] = 1.0 - getUv( faceDirVector, normal, 'x', 'y', radius, width );
					uvs[ j + 1 ] = 1.0 - getUv( faceDirVector, normal, 'y', 'x', radius, height );
					break;

				case 5: // back

					// generate UVs along X then Y
					faceDirVector.set( 0, 0, - 1 );
					uvs[ j + 0 ] = getUv( faceDirVector, normal, 'x', 'y', radius, width );
					uvs[ j + 1 ] = 1.0 - getUv( faceDirVector, normal, 'y', 'x', radius, height );
					break;

			}

		}

	}

}



const canvas=$('scene'),view=$('viewport'),world=new Scene(),cam=new OrthographicCamera(-4,4,3,-3,0.1,100);
const renderer=new WebGLRenderer({canvas,antialias:true,alpha:true,preserveDrawingBuffer:true});
renderer.setPixelRatio(Math.min(2,window.devicePixelRatio||1));
const group=(p,x=0,y=0,z=0)=>{const m=new Group();m.position.set(x,y,z);p.add(m);return m};
const pivot=group(world),body=group(pivot),lid=group(pivot,0,.44,-1.56),cover=group(lid,0,-.44,1.56),inner=group(pivot);
const mat=(color,metalness=.14,roughness=.62)=>new MeshStandardMaterial({color,metalness,roughness});
const shell=mat(0x36393e),rubber=mat(0x141619),seam=mat(0x08090c),edge=mat(0x44484e),metal=mat(0x85898b,.54,.3),iron=mat(0x595d63,.46,.39),orange=mat(0xff570d,.07,.4),bright=mat(0xff742a),ink=mat(0x202328),foam=mat(0x232629),pcb=mat(0x208367),copper=mat(0xf4aa35);
const geometries=new Map();
function mesh(p,geo,m,x,y,z){
 const ob=new Mesh(geo,m);ob.position.set(x,y,z);p.add(ob);return ob;
}
function box(p,m,x,y,z,w,h,d,r=.025){
 const key=[w,h,d,r].join('/');
 if(!geometries.has(key))geometries.set(key,r?new RoundedBoxGeometry(w,h,d,2,r):new BoxGeometry(w,h,d));
 return mesh(p,geometries.get(key),m,x,y,z);
}
function pin(p,m,x,y,z,r,d,axis='z'){
 const o=mesh(p,new CylinderGeometry(r,r,d,24),m,x,y,z);
 if(axis==='z')o.rotation.x=Math.PI/2;
 if(axis==='x')o.rotation.z=Math.PI/2;
 return o;
}
function decal(p,x,y,z,w,h,face,draw){
 const c=document.createElement('canvas');c.width=1024;c.height=Math.round(1024*h/w);
 const ctx=c.getContext('2d');draw(ctx,c.width,c.height);
 const tex=new CanvasTexture(c);tex.colorSpace=SRGBColorSpace;tex.anisotropy=8;
 const o=mesh(p,new PlaneGeometry(w,h),new MeshBasicMaterial({map:tex,transparent:true,depthWrite:false}),x,y,z);
 if(face==='top')o.rotation.x=-Math.PI/2;
 if(face==='side')o.rotation.y=Math.PI/2;
 return o;
}
// Molded shell with a recessed center panel and continuous seal.
box(body,shell,0,-.31,0,5.25,1.41,3.18,.19);
box(body,ink,0,-.96,0,5.21,.18,3.15,.09);
box(body,ink,0,.32,0,5.39,.16,3.29,.075);
box(body,seam,0,.421,0,5.37,.085,3.27,.04);
box(cover,shell,0,.742,0,5.28,.567,3.2,.16);
box(cover,edge,0,.51,0,5.39,.112,3.28,.056);
box(cover,foam,0,.451,0,4.78,.045,2.7);
box(cover,rubber,0,1.017,0,3.09,.05,2.27,.02);
box(cover,ink,0,1.045,0,3.025,.048,2.205,.023);
box(cover,shell,0,1.067,0,2.96,.024,2.145,.01);
for(const s of [-1,1]){
 for(const j of [-1,1]){
  const x=2.36*s,z=j*1.32;
  box(body,ink,x,-.285,z,.65,1.51,.65,.13);
  box(cover,ink,x,.77,z,.65,.623,.65,.12);
  box(body,rubber,x,-.919,z,.69,.32,.71,.10);
  box(cover,rubber,x,1.008,z,.66,.19,.69,.09);
  box(cover,orange,x,.848,z,.683,.193,.692,.06);
  box(body,orange,x,-.76,z,.686,.125,.697,.042);
  for(const y of [-.53,-.34,-.15,.04])box(body,shell,x,y,1.65*j,.4,.055,.052,.02);
  for(const y of [-.48,-.23,.02])box(body,shell,2.693*s,y,z,.046,.062,.39);
  box(cover,rubber,s*2.17,1.034,j*.95,.35,.147,.31,.065);
  pin(cover,metal,s*2.17,1.11,j*.95,.077,.016,'y');
  pin(cover,rubber,s*2.17,1.123,j*.95,.033,.015,'y');
 }
 for(const x of [1.69,1.93,2.46]){
  box(cover,edge,x*s,1.006,0,.111,.15,x===2.46?2.05:2.85,.053);
 }
 for(const z of [-.83,.83]){
  box(body,ink,2.613*s,-.27,z,.133,1.25,.155,.06);
  box(cover,ink,2.618*s,.765,z,.127,.493,.155,.053);
 }
 for(const z of [-1.18,1.18])box(cover,shell,0,1.025,z,3.11,.085,.11,.04);
 // Hinged catches, fasteners, recessed handle.
 const x=1.49*s;
 box(body,rubber,x,-.142,1.597,.72,1.22,.128,.062);
 box(body,ink,x,.095,1.68,.623,.76,.13,.048);
 box(cover,rubber,x,.672,1.622,.718,.395,.161,.06);
 box(cover,iron,x,.684,1.712,.516,.17,.073);
 pin(cover,metal,x,.689,1.747,.043,.469,'x');
 box(body,iron,x,.231,1.761,.472,.396,.082,.04);
 box(body,rubber,x,.026,1.822,.539,.554,.155,.068);
 box(body,shell,x,.058,1.896,.432,.397,.058);
 box(body,orange,x,.053,1.929,.365,.215,.065);
 for(const k of [-1,0,1])box(body,bright,x+k*.081,.05,1.966,.027,.135,.014);
 pin(body,metal,x,-.239,1.822,.045,.529,'x');
 for(const k of [-1,1])pin(body,metal,x+.18*k,-.466,1.682,.05,.05);
 box(body,ink,.777*s,-.24,1.65,.348,.702,.215,.06);
 box(body,iron,.777*s,-.183,1.803,.226,.331,.234,.05);
 pin(body,metal,.777*s,-.178,1.925,.074,.035);
 box(body,rubber,.777*s,-.41,1.904,.206,.541,.227,.072);
 pin(body,rubber,s*1.54,.425,-1.64,.13,.81,'x');
 pin(body,iron,s*1.54,.425,-1.64,.052,.836,'x');
 box(body,ink,s*2.644,-.209,0,.058,.847,1.34);
}
box(body,rubber,0,-.685,1.908,1.76,.243,.252,.088);
box(body,ink,0,-.682,1.925,1.144,.25,.265,.085);
for(let j=-5;j<=5;j++)box(body,rubber,j*.09,-.684,1.944,.043,.225,.248);
box(body,ink,0,.067,1.627,1.063,.384,.098,.043);
for(let j=-1;j<=1;j++)pin(body,iron,j*.277,.063,1.69,.078,.046);
const led=new MeshBasicMaterial({color:0xffb12a});
pin(body,led,-.277,.063,1.719,.052,.018);
pin(body,metal,0,.063,1.719,.047,.018);
pin(body,rubber,.277,.063,1.719,.054,.018);
decal(cover,0,1.082,0,2.85,1.84,'top',(c,w,h)=>{
 c.fillStyle='#ff6426';
 for(let i=0;i<3;i++){c.save();c.transform(1,0,-.33,1,92+i*65,119);c.fillRect(0,0,47,126);c.restore()}
 c.fillStyle='#eef0ea';c.font='bold 157px Arial';c.fillText('BX-01',315,240);
 c.fillStyle='#ff672c';c.fillRect(61,295,900,8);
 c.fillStyle='#ddded9';c.font='bold 52px Arial';c.fillText('TRANSPORT RECORDER',65,396);
 c.fillStyle='#a6a9ac';c.font='34px Consolas';c.fillText('S/N   EF8E-3B2A     /     01',67,524);
 for(let i=0;i<36;i++)c.fillRect(695+i*7,478,i%3?3:6,66);
});
decal(body,2.677,-.209,0,1.2,.72,'side',(c,w,h)=>{
 c.fillStyle='#e3e6e2';c.font='bold 310px Arial';c.fillText('↑↑',48,288);c.font='bold 82px Arial';c.fillText('THIS SIDE UP',42,486);
 c.fillStyle='#ff692d';c.fillRect(700,65,251,470);c.fillStyle='#202124';c.font='bold 333px Arial';c.fillText('!',766,420);
});
decal(body,-2.63,-.21,0,1.1,.58,'side',(c)=>{c.fillStyle='#ff6827';c.fillRect(35,22,914,18);c.fillStyle='white';c.font='bold 250px Arial';c.fillText('BX-01',32,368)}).rotation.y*=-1;

// Interior is illustrative. Coordinates are local to the case.
const insert=box(body,foam,0,.372,0,4.93,.106,2.917,.05);
box(inner,ink,0,-.56,0,4.87,.14,2.91);
box(inner,iron,.54,-.147,-.35,2.45,.72,1.5,.1);
box(inner,ink,.54,.214,-.35,2.09,.046,1.22);
for(let i=-3;i<=3;i++)box(inner,shell,.53+i*.243,.276,-.35,.125,.131,1.012);
box(inner,pcb,-1.37,.18,-.26,1.42,.08,1.96);
for(let i=0;i<18;i++)pin(inner,copper,-1.987,.276,-1+i*.09,.026,.13,'y');
box(inner,metal,-1.37,.253,-.56,.59,.11,.6);
box(inner,ink,-1.323,.26,.09,.43,.09,.374);
for(let x of [-1.8,-1.27])box(inner,metal,x,.314,.595,.397,.27,.46);
box(inner,pcb,-1.16,.17,1.056,.679,.09,.46);
box(inner,seam,-1.16,.254,1.056,.235,.08,.224);
box(inner,orange,2.096,.2,-.95,.24,.254,.596);
pin(inner,metal,2.096,.212,-.381,.095,.799);
box(inner,copper,1.11,.326,1.247,.763,.05,.272);
box(inner,ink,1.11,.428,1.247,.52,.157,.234);
const anchors=[[-1.16,.33,1.056],[2.096,.212,0],[1.11,.5,1.247]];
$('sensors').innerHTML=['MPU6500','DS18B20','KY-032'].map((v,i)=>'<button class="mark" style="--c:'+colors[[0,2,3][i]]+'" data-channel="'+[0,2,3][i]+'">'+v+'</button>').join('');
const labels=Array.from(document.querySelectorAll('.mark'));
const light=(color,power,x,y,z)=>{const l=new DirectionalLight(color,power);l.position.set(x,y,z);world.add(l)};
world.add(new HemisphereLight(0xe7f1ff,0x888899,1.68));
light(0xfff4e9,2.35,-4,7,5);light(0xd3e4ff,2.45,4,3,-5);light(0xffedde,.8,3,1,5);
const sh=document.createElement('canvas');sh.width=sh.height=256;
const s=sh.getContext('2d'),grad=s.createRadialGradient(128,128,20,128,128,128);
grad.addColorStop(0,'#000e');grad.addColorStop(.55,'#0008');grad.addColorStop(1,'#0000');s.fillStyle=grad;s.fillRect(0,0,256,256);
const shadow=mesh(world,new PlaneGeometry(8.9,5.5),new MeshBasicMaterial({map:new CanvasTexture(sh),transparent:true,depthWrite:false}),0,-1.16,0);
shadow.rotation.x=-Math.PI/2;
let yaw=.58,pitch=.46,zoom=1,xray=false,drag=null,width,height,rot=0,rTarget=0,open=0,oTarget=0,anim=0,prev=0;
function draw(){
 if(!height||!width)return;
 const ratio=width/height,high=Math.max(Math.abs(rot)/1.047,open);
 const span=Math.max((width<550?6.28:xray?6.02:5.16)+high*2.48+open*.25,(width<360?9:width<550?8.43:7.73)/ratio)/zoom;
 cam.top=span/2;cam.bottom=-span/2;cam.left=-span*ratio/2;cam.right=-cam.left;
 cam.position.set(17*Math.sin(yaw)*Math.cos(pitch),17*Math.sin(pitch),17*Math.cos(yaw)*Math.cos(pitch));
 cam.lookAt(0,0,0);cam.updateProjectionMatrix();
 pivot.rotation.z=rot;pivot.position.y=-open*1.26+.04;
 lid.rotation.x=-open*1.45;inner.visible=xray||open>.01;insert.visible=open<.03&&!xray;
 shadow.position.y=-1.16-Math.abs(Math.sin(rot))*2-open*1.26;
 renderer.render(world,cam);
 const a=$('axes').getContext('2d');a.clearRect(0,0,164,152);
 [[1,0,0,'X','#ff865d'],[0,1,0,'Z','#65c9ff'],[0,0,1,'Y','#5ce0b3']].forEach(([x,y,z,k,col])=>{
  const v=new Vector3(x,y,z).applyQuaternion(pivot.quaternion).transformDirection(cam.matrixWorldInverse);
  a.strokeStyle=a.fillStyle=col;a.lineWidth=3;a.beginPath();a.moveTo(79,82);a.lineTo(79+v.x*48,82-v.y*48);a.stroke();
  a.beginPath();a.arc(79+v.x*48,82-v.y*48,4,0,7);a.fill();a.font='bold 20px Consolas';a.textAlign='center';a.fillText(k,79+v.x*68,89-v.y*68);
 });
 if(xray){
  const ctx=$('leaders').getContext('2d');ctx.clearRect(0,0,width,height);
  anchors.forEach((pt,i)=>{
   const v=new Vector3(...pt).applyMatrix4(pivot.matrixWorld).project(cam);
   const x=(1+v.x)*width/2,y=(1-v.y)*height/2;
   const lx=[.16,.78,.69][i]*width,ly=[.42,.29,.76][i]*height;
   const el=labels[i];el.style.left=lx+'px';el.style.top=ly+'px';
   ctx.strokeStyle=ctx.fillStyle=colors[[0,2,3][i]];ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(lx,ly);ctx.stroke();ctx.beginPath();ctx.arc(x,y,3.5,0,7);ctx.fill();
  });
 }
}
function toggle(v){
 xray=v;
 $('xray').classList.toggle('on',v);$('solid').classList.toggle('on',!v);
 inner.visible=v||open>.01;$('sensors').hidden=$('leaders').hidden=!v;
 if(v){pitch=.88;yaw=.43;zoom=1}else{pitch=.46;yaw=.58}
 for(const grp of [body,cover])grp.traverse(o=>{
  if(!o.isMesh)return;
  if(!o.userData.original)o.userData.original=o.material;
  if(!o.userData.ghost){const ghost=o.material.clone();ghost.transparent=true;ghost.opacity=o.geometry.type==='PlaneGeometry'?0:.085;ghost.depthWrite=false;o.userData.ghost=ghost}
  o.material=v?o.userData.ghost:o.userData.original;
 });
 draw();
}
$('solid').onclick=()=>toggle(false);$('xray').onclick=()=>toggle(true);
const changeZoom=d=>{zoom=Math.max(.65,Math.min(2.2,zoom*d));draw()};
$('plus').onclick=()=>changeZoom(1.14);$('minus').onclick=()=>changeZoom(1/1.14);
$('reset').onclick=()=>{zoom=1;toggle(xray)};
$('expand').onclick=()=>{const large=document.body.classList.toggle('expanded');$('expand').innerHTML=icon(large?'Minimize':'Maximize');$('expand').ariaLabel=large?'收起视图':'展开视图'};
canvas.onpointerdown=e=>{drag=[e.clientX,e.clientY,yaw,pitch];canvas.setPointerCapture(e.pointerId)};
canvas.onpointermove=e=>{if(drag){yaw=drag[2]-(e.clientX-drag[0])*.01;pitch=Math.max(-1.35,Math.min(1.48,drag[3]+(e.clientY-drag[1])*.009));draw()}};
canvas.onlostpointercapture=()=>drag=null;
canvas.onkeydown=e=>{if(e.key.startsWith('Arrow')){e.preventDefault();e.stopPropagation();yaw+=e.key==='ArrowLeft'?-.12:e.key==='ArrowRight'?.12:0;pitch=Math.max(-1.35,Math.min(1.48,pitch+(e.key==='ArrowUp'?.1:e.key==='ArrowDown'?-.1:0)));draw()}};
canvas.ondblclick=$('reset').onclick;
toggle(false);
new ResizeObserver(()=>{width=view.clientWidth;height=view.clientHeight;renderer.setSize(width,height,false);$('leaders').width=width;$('leaders').height=height;draw()}).observe(view);
function animate(now){
 const k=Math.min(1,(now-prev)/78);prev=now;
 rot+=(rTarget-rot)*k;open+=(oTarget-open)*k;
 if(Math.abs(rTarget-rot)+Math.abs(oTarget-open)<.005){open=oTarget;rot=rTarget;anim=0}
 else anim=requestAnimationFrame(animate);
 draw();
}
return (f)=>{
 let r=(f.tilt_deg||0)*Math.PI/180,o=+(f.phase.startsWith('OPEN'));
 const color={BLUE:0x49b5ff,GREEN:0x46ffaa,YELLOW:0xffbd3c,RED_FLASH:0xff4938,OFF:0x333333}[f.led];
 const changed=color!==led.color.getHex();led.color.setHex(color);
 if(r===rTarget&&o===oTarget){if(changed)draw();return}
 rTarget=r;oTarget=o;
 if(matchMedia('(prefers-reduced-motion: reduce)').matches){rot=r;open=o;draw()}
 else if(!anim){prev=performance.now();anim=requestAnimationFrame(animate)}
};
}

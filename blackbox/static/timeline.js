import { $, q, all, colors, icon, sec, fixed, names, units, values, lidText, title, eColor, ctxFor, line } from './ui.js';
import { createModel } from './model.js';

const symbols = ['Activity','Axis3d','Thermometer','PackageOpen'];
const chart = $('chart');
const clock = t => String(Math.floor(t/60000)).padStart(2,'0') + ':' + ((t%60000)/1000).toFixed(2).padStart(5,'0');
const percent = (t, start, end) => (t-start)*100/(end-start || 1);
const lamp = {GREEN:['#56dbb0','绿灯'], BLUE:['#65c5ff','蓝灯'], YELLOW:['#ffbf52','黄灯'],
  RED_FLASH:['#ff605a','红灯闪烁'], OFF:['#91959e','熄灭']};
$('values').innerHTML = names.map((n,i)=>`<button class="item" data-channel="${i}" style="--c:${colors[i]}">
  <div><div class="labels">${icon(symbols[i])}${n}</div><div class="value"></div></div>
  <div class="gauge"><canvas></canvas><span></span></div>${icon('ChevronRight')}</button>`).join('');
q('.legend').insertAdjacentHTML('beforeend',['合加速度','倾角','温度','箱盖'].map((n,i)=>
  `<button data-channel="${i}" style="--c:${colors[i]}">${icon(symbols[i])}${n}<small>${units[i]}</small></button>`).join(''));
const gauges=all('.gauge canvas'), nums=all('.value'), caps=all('.gauge span');
const reducedQuery=matchMedia('(prefers-reduced-motion: reduce)');
let frames=[], events=[], cfg, idx=0, playing=false, loop=false, raf, base, temps=[], tilts=[], validTilts=[], series=[];
let first, last, markers=[];
let model=()=>{}, degraded=false;
function enterFallback() {
  degraded=true;
  model=()=>{};
  if (document.body.classList.contains('expanded')) {
    document.body.classList.remove('expanded');
    if ($('expand')) {
      $('expand').innerHTML=icon('Maximize');
      $('expand').ariaLabel='展开视图';
    }
  }
  $('fallback').hidden=false;
  for (const el of all('.mode,.viewtools,#axes,#scene,#sensors,#leaders')) el.hidden=true;
  if(frames.length) refresh(idx,true);
}
try {
  model=createModel({ onLost: enterFallback });
} catch(error) {
  console.warn(error);
  enterFallback();
}
export const modelState = () => degraded ? { degraded: true } : { degraded: false, ...(model.state?.() ?? {}) };
reducedQuery.addEventListener?.('change', () => { if (frames.length) refresh(idx, true); });

export function plot(canvas, points, color, gap=100, range=null) {
  const [ctx,w,h]=ctxFor(canvas);
  trace(ctx,points,color,gap,0,w,h,range);
}
function trace(c,points,color,gap,y,w,h,range) {
  const valid=points.flatMap(([,v])=>v==null ? [] : [v]);
  if (!valid.length) return;
  const [lo,hi] = range ?? [Math.min(...valid),Math.max(...valid)];
  const first=points[0][0], last=points.at(-1)[0];
  let prev=null;
  c.fillStyle=color;
  for (const [t,v] of points) {
    if (v==null) { if (gap<1000) prev=null; continue; }
    const x=percent(t,first,last)*w/100;
    const py=y+h*(hi===lo ? .5 : .88-.76*(v-lo)/(hi-lo));
    if (prev && t-prev.t<=gap) {
      line(c,prev.x,prev.py,x,prev.py,color,1.8);
      line(c,x,prev.py,x,py,color,1.8);
      c.fillStyle=color+'1a'; c.fillRect(prev.x,prev.py,x-prev.x,y+h-prev.py); c.fillStyle=color;
    }
    if (gap>=1000 || !prev || t-prev.t>gap) {
      c.beginPath(); c.arc(x,py,2.1,0,7); c.fill();
    }
    prev={t,x,py};
  }
}

export const current=()=>({frame:frames[idx]??null,temp:temps[idx]??null,frames,events,cfg,first,last});
export function clearWindow(settings,duration=null,eventCount=0) {
  pause();
  frames=[]; events=[]; markers=[]; temps=[]; tilts=[]; validTilts=[]; series=[];
  cfg=settings; idx=0; first=0; last=0;
  ctxFor($('wave'));
  $('flags').replaceChildren();
  for (let ch=0;ch<4;ch++){
    nums[ch].textContent='—';
    ctxFor(gauges[ch]);
    caps[ch].textContent='采样补传中';
  }
  $('clock').textContent='00:00.00';
  $('duration').textContent=duration!=null?'/ '+clock(duration):'/ —';
  $('frame').textContent='采样补传中';
  $('cursor').style.left='0%';
  chart.ariaValueMin='0';
  chart.ariaValueMax='0';
  chart.ariaValueNow='0';
  $('progress').hidden=true;
  $('alert').hidden=true;
  $('hoverline').hidden=true;
  $('risk').textContent='';
  $('led').innerHTML='<i class="dot" style="background:#91959e;box-shadow:none"></i>待同步';
  $('buzz').classList.remove('active');
  $('buzz').innerHTML=icon('VolumeX')+'静音';
  q('#events b').textContent=String(eventCount??0);
  if(degraded){
    if($('fallbackState'))$('fallbackState').textContent='采样补传中 · 行程信息与事件记录可先查阅';
  }else{
    model({t_ms:0,total_g:1,tilt_deg:0,lid_open:false,button_pressed:false,phase:'ARMED',led:'OFF',buzzer:0},true,{cfg:settings,lastTilt:0});
  }
}
export function replaceWindow(data,settings,t,duration) {
  pause();
  frames=data.samples;
  events=data.events;
  cfg=settings;
  first=frames[0].t_ms; last=frames.at(-1).t_ms;
  $('duration').textContent='/ '+clock(duration);
  chart.ariaValueMin=String(first/1000);
  chart.ariaValueMax=String(last/1000);
  markers=[...new Map(events.map(e=>[e.t_ms,e])).values()];
  let temp=data.previous_temperature;
  let lastTilt=0;
  temps=[]; tilts=data.tilt_progress_ms; validTilts=[];
  for (const f of frames) {
    if(f.temp_c!=null) temp=f;
    if(f.tilt_deg!=null) lastTilt=f.tilt_deg;
    temps.push(temp);
    validTilts.push(lastTilt);
  }
  series=values.map(get=>frames.map(f=>[f.t_ms,get(f)]));
  draw();
  refresh(indexAt(t),true);
}
function draw() {
  if(!frames.length) return;
  const [c,w,h]=ctxFor($('wave')), top=q('.legend>div').offsetHeight, row=(h-top)/4;
  c.font='12px Consolas,monospace'; c.fillStyle='#a4aab4';
  const divisions=[1,2,3,4,5,6,8,10,12,15,20].filter(n=>w/n>=85).at(-1)??2;
  for(let i=0;i<=divisions*4;i++) {
    const ratio=i/(divisions*4), x=ratio*w;
    line(c,x,top-(i%4?3:8),x,top,'#838a93');
    if(i%4) continue;
    c.textAlign=i===0?'left':ratio===1?'right':'center';
    c.fillText(+(first/1000+(last-first)/1000*ratio).toFixed(2)+'s',x,top-13);
    line(c,x,top,x,h,'#2a2d31');
  }
  for(let ch=0;ch<4;ch++){
    const y=top+ch*row;
    line(c,0,y,w,y,'#2a2d31');
    trace(c,series[ch],colors[ch],[cfg.max_sample_gap_ms,cfg.max_sample_gap_ms,1500,cfg.switch_max_gap_ms][ch],
      y+row*.05,w,row*.91,ch===3?[0,1]:null);
  }
  $('flags').replaceChildren();
  let right=-1;
  for(const event of markers){
    const x=percent(event.t_ms,first,last)*w/100;
    line(c,x,top,x,h,eColor(event)+'88');
    const b=document.createElement('button');
    b.className='flag'; b.style.setProperty('--c',eColor(event));
    b.dataset.event=event.id;
    b.dataset.tip=b.ariaLabel=sec(event.t_ms)+' · '+title(event);
    b.innerHTML='<span>'+title(event)+'</span>';
    $('flags').append(b);
    const left=Math.max(0,Math.min(w-b.offsetWidth,x-b.offsetWidth/2));
    if(left<right){ b.remove(); continue; }
    b.style.left=left+b.offsetWidth/2+'px'; right=left+b.offsetWidth+5;
  }
  q('#events b').textContent=events.length;
}
function refresh(i,force=false,instant=true) {
  i=Math.max(0,Math.min(i,frames.length-1));
  if(!frames.length || (!force && i===idx))return;
  idx=i;
  const f=frames[i], t=f.t_ms, temp=temps[i], stale=!temp||t-temp.t_ms>1500;
  const dif=temp?.delta_c;
  const context=['阈值 '+cfg.shock_g+' g',f.tilt_deg==null?'动态或未标定':'阈值 '+cfg.tilt_deg+'°',
    stale?'等待有效测温':dif==null?'建立基线':'较基线 '+(dif>0?'+':'')+fixed(dif,1)+' °C',
    ({OPEN:'无许可开盖',OPEN_UNKNOWN:'初始已开',OPEN_OK:'许可已用',AUTHORIZED:'许可有效',ARMED:'已确认合盖'})[f.phase]??'等待确认'];
  for (let ch=0;ch<4;ch++){
    const v=ch===2?(stale?null:temp.temp_c):values[ch](f);
    const num=ch===3?lidText(f):fixed(v,ch?1:2)+'<small>'+units[ch]+'</small>';
    if(force || nums[ch].innerHTML!==num){
      nums[ch].innerHTML=num;
      const [c,w,h]=ctxFor(gauges[ch]);
      const scale=[cfg.shock_g*1.4,90,2*cfg.rise_c,1][ch];
      const value=ch===2?dif:v;
      for(let x=1;x<w;x+=5)line(c,x,h-2,x,x%25===1?3:9,
        value!=null && x/w<=value/scale?colors[ch]:'#41464d',2);
    }
    caps[ch].textContent=context[ch];
  }
  $('clock').textContent=clock(t);
  $('frame').textContent='T + '+t+' ms';
  $('cursor').style.left=percent(t,first,last)+'%';
  chart.ariaValueNow=String(t/1000);
  const event=events.findLast(e=>e.t_ms<=t);
  const elapsed=tilts[i];
  const pending=elapsed!=null && elapsed<cfg.tilt_hold_ms;
  $('progress').hidden=!pending;
  if(pending){
    q('#progress span').textContent='持续倾斜  '+sec(elapsed)+' / '+sec(cfg.tilt_hold_ms);
    $('progress').style.setProperty('--p',elapsed/cfg.tilt_hold_ms*100+'%');
  }
  const [color,label]=lamp[f.led]??lamp.OFF;
  const flashDim=f.led==='RED_FLASH' && !reducedQuery.matches && (Math.floor(t/250)%2===1);
  $('risk').textContent=({RED_FLASH:'高风险',YELLOW:'警告'})[f.led]??'';
  $('risk').style.color=color;
  $('led').innerHTML=`<i class="dot${flashDim?' dim':''}" style="background:${color};box-shadow:none"></i>${label}`;
  $('buzz').classList.toggle('active',Boolean(f.buzzer));
  $('buzz').innerHTML=icon(f.buzzer?'Volume2':'VolumeX')+(f.buzzer?'蜂鸣请求':'静音');
  if(degraded && $('fallbackState')){
    $('fallbackState').textContent=`倾角 ${fixed(f.tilt_deg,1)}° · 箱盖 ${lidText(f)} · ${label} · 读数与审批可用`;
  }
  $('alert').hidden=pending||!event;
  if(event && (force||$('alert').dataset.event!==String(event.id))){
    $('alert').style.setProperty('--c',eColor(event)); $('alert').dataset.event=event.id;
    $('alert').innerHTML=icon(event.level==='INFO'?'CircleCheck':'TriangleAlert')+title(event)+
      '<span class="mono">'+sec(event.t_ms)+'</span>'+icon('ChevronRight');
  }
  for(const flag of all('.flag'))flag.classList.toggle('active',flag.dataset.event===String(event?.id));
  model(f,instant,{cfg,lastTilt:validTilts[i]});
}
function indexAt(t) {
  let lo=0,hi=frames.length;
  while(lo<hi){
    const mid=(lo+hi)>>1;
    if(frames[mid].t_ms<=t)lo=mid+1;else hi=mid;
  }
  return Math.max(0,lo-1);
}
export function pause(){
  playing=false; cancelAnimationFrame(raf);
  $('play').innerHTML=icon('Play'); $('play').ariaLabel=$('play').dataset.tip='播放';
}
function play(){
  if(!frames.length)return;
  pause();
  chart.dispatchEvent(new Event('scrub'));
  if(idx===frames.length-1)refresh(0);
  playing=true;
  $('play').innerHTML=icon('Pause'); $('play').ariaLabel=$('play').dataset.tip='暂停';
  const rate=+$('rate').value;
  base=performance.now()-frames[idx].t_ms/rate;
  function tick(now){
    const pos=(now-base)*rate;
    refresh(indexAt(pos),false,false);
    if(pos>=last){
      if(!loop){pause();return;}
      base=now-first/rate;
    }
    raf=requestAnimationFrame(tick);
  }
  raf=requestAnimationFrame(tick);
}
export function seek(t) {
  if(!frames.length)return;
  pause(); chart.dispatchEvent(new Event('scrub'));
  refresh(indexAt(t),true);
}
function step(d){if(!frames.length)return;seek(frames[idx+d]?.t_ms??(d>0?last:first))}
$('prev').onclick=()=>{if(!frames.length)return;seek(markers.findLast(e=>e.t_ms<frames[idx].t_ms)?.t_ms??first)};
$('next').onclick=()=>{if(!frames.length)return;seek(markers.find(e=>e.t_ms>frames[idx].t_ms)?.t_ms??last)};
$('back').onclick=()=>step(-1); $('fwd').onclick=()=>step(1);
$('play').onclick=()=>playing?pause():play();
$('rate').onchange=()=>{if(playing)play()};
$('loop').onclick=()=>{
  loop=!loop; $('loop').classList.toggle('on',loop); $('loop').ariaPressed=String(loop);
};
for(const region of [chart,$('scene')])region.addEventListener('touchmove',e=>{
  if(e.cancelable&&!e.target.closest('button'))e.preventDefault();
},{passive:false});
const point=e=>{
  const b=chart.getBoundingClientRect();
  return Math.max(0,Math.min(1,(e.clientX-b.left)/b.width));
};
chart.onpointerdown=e=>{
  if(!frames.length||e.target.closest('button'))return;
  e.preventDefault(); chart.focus({preventScroll:true}); chart.setPointerCapture(e.pointerId);
  $('hoverline').hidden=true; seek(first+point(e)*(last-first));
};
chart.onpointermove=e=>{
  if(!frames.length)return;
  const ratio=point(e), t=first+ratio*(last-first);
  if(chart.hasPointerCapture(e.pointerId)){seek(t);return}
  const line=$('hoverline');
  line.hidden=!!e.target.closest('button')||e.pointerType==='touch';
  line.style.left=ratio*100+'%'; line.firstElementChild.textContent=sec(t);
  line.firstElementChild.style.transform='translateX('+(ratio>.88?'-100':ratio<.12?'0':'-50')+'%)';
};
chart.onpointerleave=()=>{$('hoverline').hidden=true};
document.addEventListener('keydown',e=>{
  if($('drawer').open || e.target.matches('select,input'))return;
  if(e.key==='Escape'&&document.body.classList.contains('expanded'))$('expand').click();
  if(!frames.length)return;
  if(e.code==='Space'&&!e.target.closest('button')){e.preventDefault();$('play').click()}
  if(['ArrowRight','ArrowLeft'].includes(e.key)){e.preventDefault();step((e.key==='ArrowRight'?1:-1)*(e.shiftKey?50:1))}
  if(e.target===chart&&['End','Home'].includes(e.key)){e.preventDefault();seek(e.key==='End'?last:first)}
});
new ResizeObserver(()=>{if(!frames.length)return;draw();refresh(idx,true)}).observe(chart);

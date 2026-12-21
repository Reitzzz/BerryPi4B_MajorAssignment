import { $, q, all, colors, icon, sec, fixed, names, units, values, lidText, title, eColor, escape as esc } from './ui.js';
import { current, clearWindow, replaceWindow, pause, seek, plot } from './timeline.js';
import { device } from './device.js';

const drawer=$('drawer'), body=$('detail');
const roles={shipper:'发运人',receiver_a:'收货人',visitor:'访客'};
const sources={manual:'手动仿真',demo:'固定仿真',hardware:'设备实测',experiment:'隔离实验'};
const state={actor:null, demo:null, trip:null, following:false, public:true, cloud:false, sampleState:'READY', revision:0};
const row=(label,v)=>`<div class="line"><span>${esc(label)}</span><strong>${esc(v)}</strong></div>`;
const button=(id,text,cls='')=>`<button id="${id}" class="${cls}">${esc(text)}</button>`;
const eventRow=e=>`<button class="event" data-event="${Number(e.id)}" style="--c:${eColor(e)}">
  ${icon(e.level==='INFO'?'CircleCheck':'TriangleAlert')}<span class="mono">${sec(e.t_ms)}</span>
  <b>${title(e)}<small>#${Number(e.id)} · ${esc(e.level)}</small></b>${icon('ChevronRight')}</button>`;

let toast, panelRevision=0;
let recoveryTimer=null, recoveryBusy=false, recoveryAttempts=0, recoveryToken=0, recoveryPaused=false, recoveryPending=null;
let eventRecoveryTimer=null, eventRecoveryBusy=false, eventRecoveryAttempts=0, eventRecoveryToken=0, eventRecoveryPaused=false, activeEventView=null;
function stopEventRecovery(){
  eventRecoveryToken++;
  if(eventRecoveryTimer!==null){clearTimeout(eventRecoveryTimer);eventRecoveryTimer=null}
  eventRecoveryAttempts=0;
  eventRecoveryPaused=false;
}
function stopRecovery(keepEventView=false){
  recoveryToken++;
  if(recoveryTimer!==null){clearTimeout(recoveryTimer);recoveryTimer=null}
  recoveryAttempts=0;
  recoveryPaused=false;
  recoveryPending=null;
  if(!keepEventView){
    activeEventView=null;
    stopEventRecovery();
  }
}
function setSampleControlsDisabled(disabled){
  for(const id of ['review','lab','play','back','fwd','prev','next','rate','loop']){
    const el=$(id);
    if(el)el.disabled=disabled;
  }
}
function notice(message){
  $('notice').hidden=false; $('notice').textContent=message;
  clearTimeout(toast); toast=setTimeout(()=>$('notice').hidden=true,4000);
}
function show(label,html){
  panelRevision++;
  pause(); $('dtitle').textContent=label;
  body.innerHTML='<p role="alert" class="error"></p>'+html;
  drawer.scrollTop=0;
  if(!drawer.open)drawer.showModal();
  $('close').focus({preventScroll:true});
  return panelRevision;
}
const visible=n=>drawer.open && n===panelRevision;
$('close').onclick=()=>drawer.close();
drawer.onclick=e=>{if(e.target===drawer && e.clientX<drawer.getBoundingClientRect().left)drawer.close()};
drawer.addEventListener('close',()=>{
  activeEventView=null;
  stopEventRecovery();
});
document.addEventListener('visibilitychange',()=>{
  if(document.hidden){
    if(recoveryTimer!==null){clearTimeout(recoveryTimer);recoveryTimer=null;recoveryPaused=true}
    if(eventRecoveryTimer!==null){clearTimeout(eventRecoveryTimer);eventRecoveryTimer=null;eventRecoveryPaused=true}
    return;
  }
  if(recoveryPaused && recoveryPending){
    recoveryPaused=false;
    const p=recoveryPending;
    scheduleSampleRecovery(p.ref,p.t,p.follow,p.span,p.token,0);
  }
  if(eventRecoveryPaused && activeEventView && !activeEventView.framesReady && visible(activeEventView.panel)){
    eventRecoveryPaused=false;
    scheduleEventFrameRecovery(activeEventView,eventRecoveryToken,0);
  }
});
function report(error){
  const slot=q('#detail .error');
  if(drawer.open && slot)slot.textContent=error.message;
  else notice(error.message);
}
const run=fn=>async e=>{try{await fn(e)}catch(error){report(error)}};
function apiError(message, extra={}){
  return Object.assign(Error(message), extra);
}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function api(path, data, method=data?'POST':'GET'){
  const options={method,signal:AbortSignal.timeout(18000),cache:'no-store'};
  if(data){options.body=JSON.stringify(data);options.headers={'Content-Type':'application/json'}}
  let r;
  try { r=await fetch('/api/'+path,options); }
  catch {throw apiError(data?'回执未确认，请先核对当前记录':'连接中断，请重试',{status:0,outcome_unknown:Boolean(data)})}
  if(r.status===401 && state.actor){
    resetSession(null); drawer.close();
  }
  if(!r.headers.get('content-type')?.includes('application/json'))throw apiError('服务暂不可用',{status:r.status,outcome_unknown:Boolean(data)&&r.status>=500});
  const result=await r.json();
  if(!r.ok)throw apiError(result.message||'请求失败',{status:r.status,code:result.code??null,outcome_unknown:Boolean(result.outcome_unknown),data:result});
  return result;
}
const path=(trip,view,args={})=>'trips/'+encodeURIComponent(trip.id)+'/'+view+'?'+
  new URLSearchParams({...args,lab:trip.lab?1:0});
function resetSession(actor){
  stopRecovery();
  state.actor=actor;
  $('account').textContent=roles[actor]??'登录';
  $('sim').hidden=state.public||actor==='visitor';
  $('archive').hidden=state.public||actor==='visitor';
  $('account').hidden=state.public;
  demo();
}
function paint(trip,data,t,follow){
  if(!data.samples.length)throw Error('该时间段没有采样');
  const preserveEvent=Boolean(activeEventView && activeEventView.tripId===trip.id && visible(activeEventView.panel));
  stopRecovery(preserveEvent);
  setSampleControlsDisabled(false);
  state.trip=trip; state.following=follow;
  q('.tripid').textContent=trip.id.slice(0,11)+' · '+(sources[trip.scenario]??'历史');
  q('.source').innerHTML='<b class="dot"></b>'+(trip.demo?'公开样例':follow?(state.cloud?'云端跟随':'跟随现场'):'历史回放');
  const totalMs=trip.total_t_ms??trip.last_t_ms;
  const partial=trip.sync && trip.sync.sample_max_ms!=null && totalMs!=null && trip.sync.sample_max_ms<totalMs;
  state.sampleState=partial?'PARTIAL':'READY';
  $('health').textContent=partial
    ? `云端已同步可回放区间 ${sec(trip.sync.sample_min_ms)} 至 ${sec(trip.sync.sample_max_ms)}（补传中）`
    : (follow?(state.cloud?'云端在线副本':'设备已连接'):'记录的输出命令');
  $('fresh').hidden=follow || trip.status!=='RUNNING';
  $('review').classList.toggle('on',!follow); $('sim').classList.toggle('on',follow);
  $('export').hidden=trip.demo || ![null,'COMPLETED'].includes(trip.status);
  replaceWindow(data,trip.settings,t,totalMs);
  if(preserveEvent && activeEventView && !activeEventView.framesReady){
    const eid=activeEventView.eventId;
    activeEventView=null;
    stopEventRecovery();
    showEvent(eid,trip).catch(()=>{});
  }
}
function scheduleSampleRecovery(ref,t,follow,span,token,delayOverride=null){
  if(!state.cloud || !state.actor || recoveryToken!==token || state.trip?.id!==ref.id || state.sampleState!=='PENDING_SAMPLES')return;
  if(state.trip.status!=='RUNNING' && state.trip.total_t_ms==null)return;
  if(recoveryAttempts>=15){
    recoveryPending=null;
    $('health').textContent='采样仍在补传中，请稍后手动刷新';
    return;
  }
  recoveryPending={ref,t,follow,span,token};
  if(document.hidden){
    recoveryPaused=true;
    return;
  }
  const delay=delayOverride!==null?delayOverride:(recoveryAttempts<5?1200:3000);
  recoveryTimer=setTimeout(async()=>{
    recoveryTimer=null;
    if(document.hidden){recoveryPaused=true;return}
    if(recoveryBusy || !state.actor || recoveryToken!==token || state.trip?.id!==ref.id || state.sampleState!=='PENDING_SAMPLES')return;
    recoveryAttempts++;
    recoveryBusy=true;
    try{
      const detail=await api(path(ref,'detail'));
      if(recoveryToken!==token || state.trip?.id!==ref.id)return;
      if(detail.latest){
        await loadTrip(ref,t,follow,span);
        return;
      }
      if(detail.status!=='RUNNING' && detail.last_t_ms==null){
        recoveryPending=null;
        state.trip={...detail,lab:ref.lab,total_t_ms:null,last_t_ms:null};
        $('health').textContent='该行程无已同步采样，仅可查看元数据与事件';
        return;
      }
    }catch{}
    finally{recoveryBusy=false}
    scheduleSampleRecovery(ref,t,follow,span,token);
  },delay);
}
function scheduleEventFrameRecovery(view,token,delayOverride=null){
  if(!state.cloud || !state.actor || eventRecoveryToken!==token || !activeEventView || activeEventView!==view || view.framesReady || !visible(view.panel))return;
  if(eventRecoveryAttempts>=15){
    const note=q('#detail .muted');
    if(note)note.textContent='关联采样仍在补传中，请稍后手动刷新';
    return;
  }
  if(document.hidden){
    eventRecoveryPaused=true;
    return;
  }
  const delay=delayOverride!==null?delayOverride:(eventRecoveryAttempts<5?1200:3000);
  eventRecoveryTimer=setTimeout(async()=>{
    eventRecoveryTimer=null;
    if(document.hidden){eventRecoveryPaused=true;return}
    if(eventRecoveryBusy || !state.actor || eventRecoveryToken!==token || activeEventView!==view || !visible(view.panel))return;
    eventRecoveryAttempts++;
    eventRecoveryBusy=true;
    try{
      const detail=await api(path(view.ref,'detail'));
      if(eventRecoveryToken!==token || activeEventView!==view || !visible(view.panel))return;
      if(detail.latest){
        const evRes=await api(path(view.ref,'event',{id:view.eventId}));
        if(eventRecoveryToken!==token || activeEventView!==view || !visible(view.panel))return;
        const ev=evRes.event;
        const frames=ev.frames||[];
        const hasTrig=frames.some(f=>f.t_ms===ev.t_ms);
        const hasPk=ev.peak_ms==null || frames.some(f=>f.t_ms===ev.peak_ms);
        if(evRes.frames_ready || (hasTrig && hasPk)){
          activeEventView=null;
          stopEventRecovery();
          await showEvent(view.eventId,view.ref);
          return;
        }
      }
      const syncMax=detail.sync?.sample_max_ms;
      const terminalCaughtUp=detail.status!=='RUNNING' && (
        detail.last_t_ms==null || (syncMax!=null && syncMax>=detail.last_t_ms)
      );
      if(terminalCaughtUp){
        const note=q('#detail .muted');
        if(note)note.textContent='该事件关联采样帧缺失，暂不可显示局部波形与帧定位';
        return;
      }
    }catch{}
    finally{eventRecoveryBusy=false}
    scheduleEventFrameRecovery(view,token);
  },delay);
}
function paintPendingSamples(trip,ref,t,follow,span){
  const preserveEvent=Boolean(activeEventView && activeEventView.tripId===trip.id && visible(activeEventView.panel));
  stopRecovery(preserveEvent);
  const token=recoveryToken;
  state.trip=trip; state.following=false; state.sampleState='PENDING_SAMPLES';
  q('.tripid').textContent=trip.id.slice(0,11)+' · '+(sources[trip.scenario]??'历史');
  q('.source').innerHTML='<b class="dot"></b>云端副本 · 采样补传中';
  const mayRecover=trip.status==='RUNNING' || trip.total_t_ms!=null;
  $('health').textContent=mayRecover?'云端已收到行程元数据与告警，采样补传中…':'该行程无已同步采样，仅可查看元数据与事件';
  $('fresh').hidden=true;
  $('review').classList.remove('on'); $('sim').classList.remove('on');
  $('export').hidden=trip.demo || !(trip.status==='COMPLETED' && trip.sync?.archive_ready);
  const riskCount=(trip.risks||[]).reduce((sum,item)=>sum+(item.count||0),0);
  clearWindow(trip.settings,trip.total_t_ms,riskCount);
  setSampleControlsDisabled(true);
  if(mayRecover)scheduleSampleRecovery(ref,t,follow,span,token);
}
function demo(){
  stopRecovery();
  const d=state.demo; state.revision++;
  paint({...d.meta,demo:true,settings:d.cfg,last_t_ms:d.samples.at(-1).t_ms},d,7200,false);
}
async function loadTrip(ref,t=null,follow=false,span=30000){
  const preserveEvent=Boolean(activeEventView && activeEventView.tripId===ref.id && visible(activeEventView.panel));
  stopRecovery(preserveEvent);
  const n=++state.revision;
  const delays=[120,200,350,500];
  let detail=await api(path(ref,'detail'));
  if(state.revision!==n)return;
  if(!state.cloud){
    for(let i=0;!detail.latest && detail.status==='RUNNING' && i<delays.length;i++){
      $('health').textContent='正在等待首帧采样…';
      notice('正在等待首帧采样…');
      await sleep(delays[i]);
      if(state.revision!==n)return;
      detail=await api(path(ref,'detail'));
      if(state.revision!==n)return;
    }
  }
  const trip={...detail,lab:ref.lab};
  if(!detail.latest){
    if(state.cloud){
      trip.total_t_ms=detail.last_t_ms??null;
      trip.last_t_ms=null;
      paintPendingSamples(trip,ref,t,follow,span);
      return;
    }
    throw apiError(detail.status==='RUNNING'?'首帧采样等待超时，请检查设备采集状态':'尚未收到采样',{status:0});
  }
  trip.total_t_ms=detail.last_t_ms??detail.latest.t_ms;
  trip.last_t_ms=detail.latest.t_ms;
  const minT=trip.sync?.sample_min_ms??0;
  const maxT=trip.last_t_ms;
  const target=Math.max(minT,Math.min(maxT,t??(follow?maxT:minT)));
  const start=Math.max(minT,Math.min(maxT-span,Math.round(target-span/2)));
  const data=await api(path(trip,'window',{start,end:Math.min(start+span,maxT)}));
  if(state.revision!==n)return;
  paint(trip,data,target,follow&&trip.status==='RUNNING');
}
function freeze(){
  state.revision++; state.following=false;
  if(state.trip?.status==='RUNNING' && state.sampleState!=='PENDING_SAMPLES'){
    $('fresh').hidden=false; q('.source').textContent='暂停跟随';
    $('review').classList.add('on'); $('sim').classList.remove('on');
  }
}
$('chart').addEventListener('scrub',freeze);
$('fresh').onclick=run(()=>loadTrip(state.trip,null,true));
$('review').onclick=run(()=>{
  if(!current().frame){notice('采样补传中，暂不可定位回放区间');return}
  if(state.trip.demo){pause();seek(0);return}
  freeze();
  const t=current().frame.t_ms;
  show('回放区间',row('当前帧',sec(t))+row('总时长',sec(state.trip.last_t_ms))+
    '<form id="go"><label>定位时间（秒）<input name="time" type="number" step="0.001" required min="0" max="'+
    state.trip.last_t_ms/1000+'" value="'+t/1000+'"></label><label>窗口<select name="span"><option value="5000">5 秒</option><option selected value="30000">30 秒</option><option value="60000">60 秒</option></select></label><button class="cta">定位</button></form>'+button('preset','返回公开样例'));
  $('go').onsubmit=run(async e=>{
    e.preventDefault(); const form=new FormData(e.target);
    await loadTrip(state.trip,Math.round(+form.get('time')*1000),false,+form.get('span')); drawer.close();
  });
  $('preset').onclick=()=>{drawer.close();demo()};
});
function account(){
  if(state.actor){
    show('账号',row('当前身份',roles[state.actor])+button('logout','退出登录','cta'));
    $('logout').onclick=run(async()=>{await api('session',{},'DELETE');resetSession(null);drawer.close()});
    return;
  }
  show('登录',`<form id="login"><label>身份<select name="actor" autocomplete="username"><option value="shipper">发运人</option>
    <option value="receiver_a">收货人</option><option value="visitor">访客</option></select></label>
    <label>密码<input name="password" type="password" autocomplete="current-password" required></label>
    <button class="cta">登录</button></form>`);
  $('login').onsubmit=run(async e=>{
    e.preventDefault(); const {actor}=await api('session',Object.fromEntries(new FormData(e.target)));
    resetSession(actor);drawer.close();
    if(actor!=='visitor'){
      if(!(await openLinkedTarget()))await live.open();
    }
  });
}
$('account').onclick=account;
const live=device({api,path,state,loadTrip,account,show,visible,row,button,run,notice,esc,drawer,freeze});
$('sim').onclick=run(live.open);

async function listEvents(offset=0){
  freeze();
  const trip=state.trip;
  const n=show('事件记录','正在读取…');
  const list=trip.demo ? [...state.demo.events].reverse() : (await api(path(trip,'events',{offset}))).events;
  if(!visible(n))return;
  show('事件记录',(list.map(eventRow).join('')||'<p>没有事件</p>')+
    (offset?button('newer','前一页'):'')+(list.length===100?button('older','后一页'):''));
  if($('older'))$('older').onclick=run(()=>listEvents(offset+100));
  if($('newer'))$('newer').onclick=run(()=>listEvents(offset-100));
}
$('events').onclick=run(()=>listEvents());
async function showEvent(id,ref=state.trip){
  freeze();
  const n=show('事件详情','正在读取…');
  let event, parents, waveform;
  if(ref.demo){
    const find=id=>state.demo.events.find(e=>e.id===id);
    event=find(id); parents=[find(event.parent1),find(event.parent2)].filter(Boolean);
    const focus=event.peak_ms??event.t_ms;
    waveform={samples:state.demo.samples.filter(f=>f.t_ms>=focus-2000&&f.t_ms<=focus+3000)};
  }else({event,parents,waveform}=await api(path(ref,'event',{id})));
  if(!visible(n))return;
  const evFrames=event.frames||[];
  const hasTrigger=ref.demo || evFrames.some(f=>f.t_ms===event.t_ms);
  const hasPeak=event.peak_ms!=null && (ref.demo || evFrames.some(f=>f.t_ms===event.peak_ms));
  const framesReady=hasTrigger && (event.peak_ms==null || hasPeak);
  const hasWave=(waveform?.samples||[]).length>0;
  const sameTrip=state.trip && state.trip.id===ref.id;
  const permanentlyMissing=state.cloud && !ref.demo && !framesReady && sameTrip && state.trip.status!=='RUNNING' && (
    state.trip.total_t_ms==null || state.sampleState==='READY'
  );
  const missingTip=permanentlyMissing
    ? '该事件关联采样帧缺失，暂不可显示局部波形与帧定位'
    : '关联采样补传中，暂不可显示局部波形与帧定位';
  const detailPanel=show(title(event),row('事件号','#'+event.id)+row('发生时刻',sec(event.t_ms))+row('记录',event.detail)+
    (event.peak_ms==null?'':row('采样峰值',fixed(event.peak_g)+' g · '+sec(event.peak_ms)))+
    (hasWave?'<h3>局部合加速度</h3><canvas id="peak"></canvas>':'')+
    (!framesReady?'<p class="muted">'+missingTip+'</p>':'')+
    (parents.length?'<h3>关联事件 · 按时序</h3>'+parents.map(eventRow).join(''):'')+
    button('locate','跳至事件帧','cta')+(event.peak_ms!=null?button('toPeak','定位峰值'):'')+button('allEvents','返回事件记录'));
  stopEventRecovery();
  if(ref.demo){
    activeEventView=null;
  }else{
    activeEventView={panel:detailPanel,tripId:ref.id,ref,eventId:event.id,framesReady};
    if(state.cloud && !framesReady && !permanentlyMissing){
      scheduleEventFrameRecovery(activeEventView,eventRecoveryToken);
    }
  }
  if(hasWave)plot($('peak'),waveform.samples.map(f=>[f.t_ms,f.total_g]),colors[0]);
  const go=async t=>{if(ref.demo)seek(t);else await loadTrip(ref,t,false,5000);drawer.close()};
  $('locate').disabled=!hasTrigger;
  if(hasTrigger)$('locate').onclick=run(()=>go(event.t_ms));
  if($('toPeak')){
    $('toPeak').disabled=!hasPeak;
    if(hasPeak)$('toPeak').onclick=run(()=>go(event.peak_ms));
  }
  $('allEvents').onclick=run(()=>listEvents());
}
function channel(i){
  if(!current().frame){notice('采样补传中，暂不可查看单帧波形');return}
  freeze();
  const {frame:f,frames,temp,cfg}=current();
  const last=frames.findLast(x=>x.t_ms<=f.t_ms && x.phase!=='LID_UNKNOWN' && x.lid_open!=null);
  const content=[
    ['ax_g','ay_g','az_g'].map(k=>row(k,fixed(f[k],3)+' g')).join('')+row('冲击阈值',cfg.shock_g+' g'),
    row('持续阈值',cfg.tilt_deg+'° · '+sec(cfg.tilt_hold_ms))+row('测量参考','准静态加速度'),
    row('最近测温',sec(temp?.t_ms))+row('上次读数',fixed(temp?.temp_c)+' °C')+row('相对基线',fixed(temp?.delta_c)+' °C')+
      row('温升阈值',cfg.rise_c+' °C'),
    row('消抖状态',lidText(f))+row('原始输入',f.lid_open==null?'缺测':f.lid_open?'开':'合')+
      row('窗口内最近有效观测',sec(last?.t_ms))+row('消抖',cfg.debounce_ms+' ms')+
      row('按钮输入',f.button_pressed==null?'缺测':f.button_pressed?'按下':'松开')
  ];
  show(names[i],row('通道',['MPU6500','MPU6500','DS18B20','KY-032'][i])+row('采样时刻',sec(f.t_ms))+
    row('本帧',i===3?lidText(f):fixed(values[i](f))+' '+units[i])+content[i]+'<canvas id="curve"></canvas>');
  plot($('curve'),frames.map(f=>[f.t_ms,values[i](f)]),colors[i],i===2?1500:i===3?cfg.switch_max_gap_ms:cfg.max_sample_gap_ms);
}
document.addEventListener('click',run(async e=>{
  const target=e.target.closest('button');
  if(target?.dataset.event)await showEvent(+target.dataset.event);
  if(target?.dataset.channel!=null)channel(+target.dataset.channel);
}));
$('export').onclick=()=>{location.href='/api/'+path(state.trip,'evidence')};

async function openTripInfo(){
  freeze();
  const trip=state.trip, cfg=trip.settings;
  const risks=trip.risks||[];
  const n=show('行程信息',row('编号',trip.id)+row('来源',sources[trip.scenario]??trip.source)+
    row('任务',trip.shipment?.task)+row('仪器',trip.shipment?.instrument)+row('备注',trip.shipment?.notes)+
    row('指定收货人',trip.demo?'无':cfg.receiver_id)+
    (risks.length?'<h3>已同步风险摘要</h3>'+risks.map(r=>`<button data-event="${Number(r.id)}">${title(r)} × ${r.count} ${r.peak_g==null?'':fixed(r.peak_g)+' g'}</button>`).join(''):'')+
    (state.cloud && state.sampleState==='PENDING_SAMPLES'?button('refreshSamples','刷新采样状态','cta'):'')+
    '<h3>本趟阈值</h3>'+row('冲击',cfg.shock_g+' g')+row('持续倾斜',cfg.tilt_deg+'° · '+sec(cfg.tilt_hold_ms))+
    row('温升',cfg.rise_c+' °C')+row('消抖',cfg.debounce_ms+' ms')+
    row('开盖许可',sec(cfg.grant_ms))+'<section id="stats"></section>');
  if($('refreshSamples'))$('refreshSamples').onclick=run(async()=>{await loadTrip(trip,null,trip.status==='RUNNING');drawer.close()});
  const stats=trip.demo?state.demo.summary:await api(path(trip,'summary'));
  if(!visible(n))return;
  $('stats').innerHTML='<h3>监测覆盖</h3>'+Object.entries({imu:'加速度',temperature:'温度',button:'按钮',lid:'箱盖'}).map(([k,name])=>{
    const v=stats.sensors[k].coverage;
    return row(name,v==null?'时长不足':fixed(v*100)+'%')+
      (stats.gaps[k].length?row('未覆盖区间',stats.gaps[k].map(([a,b])=>sec(a)+' 至 '+sec(b)).join('、')):'');
  }).join('')+row('采样峰值',fixed(stats.peak_g)+' g')+row('超角度',sec(stats.tilt_ms))+
    row('超温升',sec(stats.rise_ms))+row('超阈积温',fixed(stats.excess_c_min,4)+' °C·min');
}
$('info').onclick=run(openTripInfo);
async function archive(lab=false,offset=0){
  if(!state.actor)return account();
  freeze();
  const n=show(lab?'实验记录':'运输档案',button('preset','公开样例 · 24 秒')+
    (state.actor==='shipper'&&!state.cloud?button('toggle',lab?'正式记录':'隔离实验记录'):'')+'<div id="list">正在读取…</div>');
  $('preset').onclick=()=>{demo();drawer.close()};
  if($('toggle'))$('toggle').onclick=run(()=>archive(!lab));
  const data=await api('trips?lab='+(lab?1:0)+'&offset='+offset);
  if(!visible(n))return;
  const list=$('list');list.textContent=data.total?'':'暂无记录';
  const next=offset+5;
  for(const item of data.trips.slice(0,5)){
    const ref={...item,lab};
    const entry=document.createElement('button');
    entry.className='entry';
    entry.innerHTML=`<b>${esc(item.shipment.task||item.id.slice(0,11))} · ${esc(sources[item.scenario]??item.source)}</b>
      <small>${esc(item.started_utc??item.replayed_utc)} · ${esc(item.status??'历史')}</small>
      <canvas></canvas><small class="extra">读取监测记录…</small>`;
    list.append(entry);
    entry.onclick=run(async()=>{await loadTrip(ref);drawer.close()});
    const extra=entry.querySelector('.extra');
    try{
      const info=await api(path(ref,'preview'));
      if(!visible(n))return;
      plot(entry.querySelector('canvas'),info.points,colors[0],info.gap);
      extra.textContent=[info.risk,info.gaps?'存在盲区':'无记录盲区',info.ready?'可下载':'未归档'].join(' · ');
      if(state.actor==='shipper'&&!state.cloud&&!info.ready&&item.status==='COMPLETED'){
        const retry=document.createElement('button');retry.textContent='重试归档';
        retry.onclick=run(async()=>{
          if(retry.disabled)return;
          retry.disabled=true; retry.textContent='正在归档…';
          try{
            await api('control/end',{trip_id:ref.id});
            if(visible(n))await archive(lab,offset);
          }catch(error){
            if(visible(n)){retry.disabled=false; retry.textContent='重试归档';}
            throw error;
          }
        });
        list.append(retry);
      }
    }catch(error){extra.textContent=error.message}
    if(!visible(n))return;
  }
  if(offset){list.insertAdjacentHTML('beforeend',button('before','前一页'));$('before').onclick=run(()=>archive(lab,offset-5))}
  if(data.total>next){list.insertAdjacentHTML('beforeend',button('after','后一页'));$('after').onclick=run(()=>archive(lab,next))}
}
$('archive').onclick=run(()=>archive());

async function lab(){
  if(!current().frame){notice('采样补传中，暂不可执行实验对照');return}
  freeze();
  const trip=state.trip, {first,last}=current();
  const n=show('实验对照','正在读取…');
  const samples=trip.demo?state.demo.sampling:await api(path(trip,'sampling',{start:first,end:last}));
  if(!visible(n))return;
  const revision=show('实验对照',row('采样区间',sec(first)+' 至 '+sec(last))+
    '<section id="sampling"></section><section id="compare"></section>');
  for(const [k,label,gap] of [['raw','原始采样',100],['one_hz','1 Hz · 偏移 500 ms',1100],['envelope','200 ms 保极值',400]]){
    const values=samples[k].flatMap(([,v])=>v==null?[]:[v]);
    $('sampling').insertAdjacentHTML('beforeend',row(label,values.length?fixed(Math.max(...values))+' g':'无有效值')+'<canvas id="'+k+'"></canvas>');
    plot($(k),samples[k],colors[0],gap,[0,Math.max(1.8,...samples.raw.map(p=>p[1]))]);
  }
  function tracks(result,threshold){
    $('tracks').innerHTML=['original','trial'].map((key,i)=>{
      const data=result[key];
      return '<h3>'+(i?'重判 ':'原记录 ')+(i?threshold:trip.settings.shock_g)+' g</h3><div class="track">'+
        data.map(e=>`<i style="left:${100*e.t_ms/(result.source_trip_ms||1)}%;background:${eColor(e)}"></i>`).join('')+
        '</div>'+data.map(e=>row(sec(e.t_ms),title(e))).join('');
    }).join('');
  }
  if(trip.demo){
    $('compare').innerHTML='<div id="tracks"></div>';
    tracks(state.demo.comparison,2.3);
  }else if(state.actor==='shipper'){
    $('compare').innerHTML='<form id="trial"><label>重判冲击阈值 g<input name="threshold" type="number" min="1.51" max="16" step=".01" value="2.3" required></label><button class="cta">只读重判</button></form><div id="tracks"></div>';
    $('trial').onsubmit=run(async e=>{
      e.preventDefault();const shock_g=+new FormData(e.target).get('threshold');
      const result=await api(path(trip,'compare'),{shock_g});
      if(visible(revision))tracks(result,shock_g);
    });
  }
}
$('lab').onclick=run(lab);
function linkedTripId(){
  return (new URLSearchParams(location.search).get('trip')||'').trim();
}
async function openLinkedTarget(){
  const params=new URLSearchParams(location.search);
  const tid=(params.get('trip')||'').trim();
  if(!tid||!state.actor||state.actor==='visitor')return false;
  const ref={id:tid,lab:false};
  await loadTrip(ref,null,false);
  const eid=(params.get('event')||'').trim();
  if(eid && /^\d+$/.test(eid))await showEvent(+eid,ref);
  else if(state.sampleState==='PENDING_SAMPLES')await openTripInfo();
  return true;
}
async function init(){
  state.demo=await api('demo');
  const mode=await api('mode');
  state.public=mode.public;
  state.cloud=Boolean(mode.cloud);
  const actor=mode.public?null:(await api('session')).actor;
  resetSession(actor);
  if(linkedTripId()){
    if(actor && actor!=='visitor')await openLinkedTarget();
    else if(!state.public)account();
  }
}
run(init)();

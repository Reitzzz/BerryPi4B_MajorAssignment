import { $, q, sec, fixed, title } from './ui.js';

const channels={imu:'MPU6500',temperature:'DS18B20',lid:'KY-032',button:'现场按钮'};
const health={waiting:'等待',missing:'失联',stale:'过期',online:'在线',invalid:'无效'};
const stimuli={shock:'冲击',tilt:'倾斜',warm:'温升',open:'开盖',imu_lost:'加速度失联',temperature_lost:'测温失联',lid_lost:'箱盖失联'};
const id=()=>'TR-'+Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');

export function device({api,path,state,loadTrip,account,show,visible,row,button,run,notice,esc,drawer,freeze}){
  let panel, busy=false, key, lastCommit, changedAt, connection, lastSeen, checking=false, dispatchTripId=null;
  const control=(action,data={})=>api('control/'+action,data);
  const active=()=>visible(panel);
  const shipper=()=>state.actor==='shipper';
  function waiting(message){
    if(active()){
      key=null;
      $('operating').textContent=message;
      $('actions').replaceChildren();
    }
  }
  function idle(status){
    const sim=status.mode==='simulator';
    $('operating').innerHTML=row('设备',sim?'本地仿真':'树莓派 · 硬件')+row('箱盖',status.lid_closed?'确认闭合':'尚未合盖');
    if(!shipper()){key='idle-nonshipper:'+state.actor;$('actions').textContent='暂无待签收任务';return}
    const idleKey='idle:'+status.mode+':'+state.actor;
    if(key===idleKey && $('dispatch'))return;
    key=idleKey;
    dispatchTripId=id();
    $('actions').innerHTML=button('check','设备自检')+'<div id="checkResult"></div>'+
      (sim?button('shut','模拟合盖'):'')+`<form id="dispatch">
      <label>采集方式<select name="scenario">${sim?'<option value="manual">手动仿真</option><option value="demo">固定剧本</option><option value="experiment">隔离实验</option>':'<option value="hardware">实物采集</option>'}</select></label>
      <label>任务编号<input name="task" maxlength="64" required value="${dispatchTripId.slice(0,11)}"></label>
      <label>仪器<input name="instrument" maxlength="96" required value="精密电子仪器"></label>
      <label>备注<input name="notes" maxlength="256"></label>
      <label>收货人<select name="receiver"><option value="receiver_a">收货人 A</option></select></label>
      <div class="row"><label>冲击 g<input name="shock" type="number" step=".01" min="1.51" max="16" required value="1.8"></label>
      <label>倾角 °<input name="tilt" type="number" step=".1" min="30.1" max="180" required value="35"></label>
      <label>温升 °C<input name="rise" type="number" step=".1" min="1.1" max="100" required value="2"></label></div>
      <button class="cta">开始运输</button></form>`;
    $('check').onclick=run(async()=>{
      const result=await control('self_check');
      if(!$('checkResult'))return;
      $('checkResult').innerHTML=row('箱盖',result.lid_closed?'确认闭合':'未确认')+
        (result.simulated?row('模式','仿真自检'):row('MPU6500',result.imu?.join(' / '))+row('DS18B20',result.temp_c??'等待测温')+
          row('KY-032',result.lid_open==null?'未知':result.lid_open?'开':'合')+row('按钮',result.button_pressed==null?'未知':result.button_pressed?'按下':'松开')+
          Object.entries(result.errors).map(([k,v])=>row(k,v)).join(''));
    });
    if(sim)$('shut').onclick=run(()=>submit('set_lid',{trip_id:null,open:false}));
    $('dispatch').onsubmit=run(async e=>{
      e.preventDefault();
      const v=Object.fromEntries(new FormData(e.target));
      await submit('start',{trip_id:dispatchTripId,receiver_id:v.receiver,scenario:v.scenario,
        thresholds:{shock_g:+v.shock,tilt_deg:+v.tilt,rise_c:+v.rise},
        shipment:{task:v.task,instrument:v.instrument,notes:v.notes}});
    });
  }
  function restoreButtons(prevDisabled){
    for(const [b,was] of prevDisabled){
      if(!b.isConnected)continue;
      if(b.id==='grant' && $('ack'))b.disabled=!$('ack').checked;
      else b.disabled=was;
    }
  }
  async function submit(action,data){
    if(busy || !active())return;
    if(performance.now()-lastSeen>2500){waiting('设备信息过期，正在核对');return}
    busy=true;
    const origin=panel;
    q('#detail .error').textContent='';
    $('reply').textContent='等待设备回执…';
    const buttons=[...$('actions').querySelectorAll('button')];
    const prevDisabled=new Map(buttons.map(b=>[b,b.disabled]));
    for(const b of buttons)b.disabled=true;
    try{
      const result=await control(action,data);
      if(!visible(origin))return;
      $('reply').textContent=result.message??'设备已确认';
      if(action==='start'||action==='end'){
        key=null;
        if(action==='start')dispatchTripId=null;
        drawer.close();
        const lab=action==='start'?data.scenario==='experiment':connection.lab;
        await loadTrip({id:data.trip_id,lab},null,action==='start');
        if(action==='end')notice('已结案 · 证据包已生成');
      }else{
        restoreButtons(prevDisabled);
      }
    }catch(error){
      if(visible(origin)){
        $('reply').textContent='';
        restoreButtons(prevDisabled);
        if(action==='start'){
          const ref={id:data.trip_id,lab:data.scenario==='experiment'};
          if(error.code==='trip_id_conflict'){
            dispatchTripId=id();
            throw Object.assign(Error('原行程编号已被占用，已分配新编号，请重新提交'),{status:error.status,code:error.code});
          }
          if(error.outcome_unknown){
            try{
              const st=await control('status');
              if(st.monitoring?.trip_id===data.trip_id){
                key=null; dispatchTripId=null;
                drawer.close();
                await loadTrip(ref,null,true);
                return;
              }
            }catch{}
            try{
              const existing=await api(path(ref,'detail'));
              if(existing && existing.status && existing.status!=='RUNNING'){
                dispatchTripId=id();
                throw Object.assign(Error('上次发运已创建并结束（'+existing.status+'），已分配新编号供重新发运'),{status:0});
              }
            }catch(probeErr){
              if(probeErr.status!==404)throw probeErr;
            }
          }
        }
      }
      throw error;
    }finally{
      busy=false; poll();
    }
  }
  function running(m,trip,ref){
    const {request_ms,risk_ms,last_t_ms,settings,risks}=trip;
    const request=request_ms!=null && request_ms===m.request_ms && risk_ms===m.risk_ms;
    const remaining=request?Math.max(0,request_ms+settings.request_ttl_ms-m.t_ms):0;
    const grant=Math.min(m.grant_remaining_ms,Math.max(0,trip.grant_until_ms-m.t_ms));
    const high=risks.some(r=>r.level==='HIGH');
    $('operating').innerHTML=row('任务',trip.shipment.task||trip.id.slice(0,11))+row('仪器',trip.shipment.instrument)+
      row('来源',({manual:'手动仿真',hardware:'硬件',demo:'固定剧本',experiment:'隔离实验'})[m.scenario])+
      row('最新提交',sec(last_t_ms))+row('最高风险',high?'高风险':risks.length?'警告':'未见风险')+
      row('签收',grant>0?'一次许可剩余 '+sec(grant):remaining>0?'申请剩余 '+sec(remaining):'暂无有效申请');
    $('diagnostics').innerHTML=Object.entries(m.sensors).map(([k,v])=>
      row(channels[k],health[v.state]+' · '+sec(v.last_ms))).join('')+
      row('参考标定',m.reference_samples+' / '+settings.reference_samples)+
      row('温度基线',m.baseline_c==null?m.baseline_samples+' / '+settings.baseline_samples:fixed(m.baseline_c)+' °C')+
      row('倾斜持续',sec(m.tilt_elapsed_ms))+row('采样峰值',fixed(m.peak_g)+' g');
    const version=JSON.stringify([ref.id,request_ms,risk_ms,remaining>0,risks]);
    if(version===key)return;
    key=version;
    const data={trip_id:ref.id};
    const act=(name,action,extra={})=>$(name).onclick=run(()=>submit(action,{...data,...extra}));
    let html=risks.map(r=>`<button data-event="${Number(r.id)}">${title(r)} × ${r.count} ${r.peak_g==null?'':fixed(r.peak_g)+' g'}</button>`).join('');
    if(!shipper()&&remaining>0){
      if(risk_ms!=null)html+='<label><input type="checkbox" id="ack"> 已核对本趟风险</label>';
      html+=button('grant','允许开盖一次 · 30 秒','cta')+button('reject','拒绝本次申请');
    }
    if(shipper()){
      if(m.scenario==='manual')html+=button('request','模拟现场按键')+'<div class="row">'+button('up','模拟开盖')+button('down','模拟合盖')+'</div>';
      if(ref.lab)html+=Object.keys(stimuli).map(k=>button(k,stimuli[k])).join('');
      html+=button('end','结束运输并归档');
    }
    $('actions').innerHTML=html+button('watch','跟随现场',remaining>0?'':'cta');
    $('watch').onclick=run(async()=>{await loadTrip(ref,null,true);drawer.close()});
    if($('grant')){
      if($('ack')){
        $('grant').disabled=true; $('ack').onchange=()=>{$('grant').disabled=!$('ack').checked};
      }
      act('grant','grant',{request_ms,risk_ms});act('reject','reject',{request_ms});
    }
    if($('request')){
      act('request','press_button');act('up','set_lid',{open:true});act('down','set_lid',{open:false});
    }
    if(ref.lab)for(const kind of Object.keys(stimuli))act(kind,'inject',{stimulus:kind});
    if($('end'))act('end','end');
  }
  async function poll(){
    if(busy||checking||(!active()&&!state.following))return;
    checking=true;
    const sent=performance.now();
    const origin=panel;
    const revision=state.revision;
    try{
      const status=await control('status'), m=status.monitoring;
      if(busy||origin!==panel||state.revision!==revision)return;
      if(!m){
        if(performance.now()-sent>2500)throw Error('设备状态已过期');
        if(active()){$('diagnostics').replaceChildren();idle(status)}
        if(state.following)await loadTrip(state.trip,state.trip.last_t_ms,false);
        lastSeen=sent;
        return;
      }
      const ref={id:m.trip_id,lab:m.scenario==='experiment'};
      const trip=await api(path(ref,'detail'));
      if(busy||origin!==panel||state.revision!==revision)return;
      connection=ref;
      const now=performance.now(), stamp=ref.id+'/'+trip.last_t_ms;
      if(lastCommit!==stamp){changedAt=now;lastCommit=stamp}
      if(now-changedAt>2500 || trip.status!=='RUNNING' || !trip.latest || m.t_ms-trip.last_t_ms>2500)throw Error('采集提交停顿，审批已暂停');
      if(now-sent>2500)throw Error('设备状态已过期');
      lastSeen=sent;
      if(active()){
        if(state.trip.id!==ref.id)await loadTrip(ref,null,true);
        if(performance.now()-sent>2500)throw Error('设备状态已过期');
        if(active()&&!busy&&state.trip.id===ref.id)running(m,trip,ref);
      }else if(state.following){
        if(state.trip.id!==ref.id)freeze();
        else await loadTrip(ref,null,true);
      }
    }catch(error){
      if(!busy && origin===panel){
        waiting(error.message);
        if(state.following)$('health').textContent='现场失联 · 等待恢复';
      }
    }finally{checking=false}
  }
  setInterval(()=>{
    if(active()&&!busy&&lastSeen && performance.now()-lastSeen>2500)waiting('数据过期，暂停操作');
    if(state.following && performance.now()-lastSeen>2500)$('health').textContent='现场失联 · 等待恢复';
    poll();
  },900);
  async function open(){
    if(!state.actor)return account();
    key=null; lastSeen=null;
    panel=show(shipper()?'现场监测':'签收任务','<div id="operating">正在连接设备…</div><p role="status" class="accent" id="reply"></p><div id="actions"></div><div id="diagnostics"></div>');
    await poll();
  }
  return {open};
}

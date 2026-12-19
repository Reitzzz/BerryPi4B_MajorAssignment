import icons from './vendor/icons.js';
export const $=id=>document.getElementById(id),q=s=>document.querySelector(s),all=s=>[...document.querySelectorAll(s)];
export const colors=['#65c5ff','#baa2ff','#ffb353','#56dbb0'];
export const icon=n=>icons[n]||'';
all('[data-i]').forEach(el=>el.outerHTML=icon(el.dataset.i));
const tip=$('tip');let tipTimer;
function clearTip(){clearTimeout(tipTimer);tip.hidden=true}
document.addEventListener('pointerover',e=>{
 const b=e.target.closest('[data-tip]');if(!b||e.pointerType!=='mouse')return;
 clearTip();tipTimer=setTimeout(()=>{
  const rect=b.getBoundingClientRect();tip.textContent=b.dataset.tip;tip.hidden=false;
  const p=tip.offsetWidth/2+6;
  tip.style.left=Math.max(p,Math.min(innerWidth-p,rect.x+rect.width/2))+'px';
  tip.style.top=(rect.top>45?rect.top-5:rect.bottom+tip.offsetHeight+5)+'px';
 },380);
});
document.addEventListener('pointerout',clearTip);document.addEventListener('pointerdown',clearTip);

export const sec = t => t == null ? '未知' : (t / 1000).toFixed(2) + ' s';
export const fixed = (v, n=2) => v == null ? '—' : v.toFixed(n);
export const title = e => ({
  SHOCK:'冲击', TILT:'持续倾斜', SHOCK_TILT:'冲击后持续倾斜', OPEN_UNAUTH:'无许可开盖',
  TEMP_RISE:'温升', OPEN_TEMP:'开盖后温升', CLOSE:'确认合盖', LOW_G:'疑似失重',
  OPEN_OBSERVED:'初次观测已开', SIGN_REQUEST:'申请签收', GRANT:'允许开盖',
  GRANT_DENIED:'许可未生效', REJECT:'已拒绝', REQUEST_EXPIRED:'请求到期', OPEN_OK:'许可已使用'
})[e.kind] ?? '其他事件';
export const eColor = e => e.level === 'HIGH' ? '#ff7165' : e.level === 'WARN' ? '#ffb453' : '#60dcb1';
export const lid = f => f.phase.startsWith('OPEN') ? 1 : f.phase === 'LID_UNKNOWN' ? null : 0;
export const lidText = f => ['已闭合','已打开'][lid(f)] || '待确认';
export const values = [f=>f.total_g, f=>f.tilt_deg, f=>f.temp_c, lid];
export const names = ['合加速度','相对倾角','箱内温度','箱盖状态'];
export const units = ['g','°','°C',''];
export function escape(value) {
  const span = document.createElement('span');
  span.textContent = value ?? '—';
  return span.innerHTML.replaceAll('"','&quot;').replaceAll("'",'&#39;');
}
export function ctxFor(canvas) {
  const w = canvas.clientWidth, h = canvas.clientHeight, d = Math.min(2, devicePixelRatio);
  canvas.width = Math.round(w*d);
  canvas.height = Math.round(h*d);
  const c = canvas.getContext('2d');
  c.scale(d,d);
  return [c,w,h];
}
export function line(c,x,y,X,Y,color,width=1) {
  c.strokeStyle=color; c.lineWidth=width;
  c.beginPath(); c.moveTo(x,y); c.lineTo(X,Y); c.stroke();
}

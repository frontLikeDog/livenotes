// 由 app/web/index.html 按功能域切出，逻辑未改。
// 改动请只动本文件；跨模块依赖看下面的 import。

import { $, $$, S, api, emitHost, esc, fmt, notifyParent, post, toast } from './core.js';
import { askConfirm, askText } from './dialog.js';
import { refresh, renderFilters, renderMarksBar, renderTimePresets, updateTimeLabel } from './filters.js';
import { L } from './live.js';
import { loadAudio } from './player.js';
import { paintTitleBar, resumeRun, showSummary } from './summary.js';
const MODE_NAME={tab:'标签页采集',per_uid:'分轨录制',mixed:'混音兜底',direct:'直取直播流',import:'云端导入'};
function dtShort(iso){
  const d=new Date(iso||'');if(isNaN(d))return '';
  const p=n=>String(n).padStart(2,'0');
  return `${p(d.getMonth()+1)}/${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function dayLabel(iso){
  const d=new Date(iso||'');if(isNaN(d))return '其他';
  const now=new Date(),y=new Date();y.setDate(now.getDate()-1);
  const same=(a,b)=>a.getFullYear()===b.getFullYear()&&a.getMonth()===b.getMonth()&&a.getDate()===b.getDate();
  if(same(d,now))return '今天';
  if(same(d,y))return '昨天';
  return `${d.getFullYear()}年${d.getMonth()+1}月${d.getDate()}日`;
}
function paintSessionBtn(){
  const s=S.sessions.find(x=>x.id===S.session)||{};
  $('#sessTitle').textContent=s.title||'没有场次';
  $('#sessMeta').textContent=[s.started_at?dtShort(s.started_at):'',
    s.duration_s?fmt(s.duration_s):'',s.n_utterances!=null?`${s.n_utterances} 条`:'']
    .filter(Boolean).join(' · ');
}
async function renameSession(id){
  if(!id)return;
  let groups=[];
  try{
    // 0 次模型调用：候选来自刚才那次总结，读缓存而已
    const sg=await api('/api/sessions/suggest_title?session_id='+encodeURIComponent(id));
    groups=(sg.groups||[]).filter(g=>g.items&&g.items.length);
  }catch(e){}
  const cur=(S.sessions.find(x=>x.id===id)||{}).title||'';
  const v=await askText({
    title:'给这场起个名字',
    desc:'只改显示名，逐字稿、总结、导出都不动。候选来自这次总结，不会再调一次模型。',
    value:cur,
    placeholder:'例如：大棚菜销路：连麦里问最多的三个坑',
    groups:groups});
  if(v==null)return;
  const name=v.trim();
  if(!name)return;
  try{
    await post('/api/sessions/rename',{session_id:id,title:name});
    const r=await api('/api/sessions');
    S.sessions=r.sessions||[];
    renderSessionMenu();paintSessionBtn();
    if(id===S.session){
      await loadMeta();
      // 人工命名即锁定：标题条改成「当前名」，别再劝你采用
      paintTitleBar({title:name,title_alts:[],title_applied:true,
        title_reason:'你改的名字，之后自动总结不会再覆盖'});
    }
    toast('已改名为「'+name+'」');
  }catch(e){toast('改名失败：'+e.message)}
}
/* 移到回收站是软删除：音频一起进 data/trash，逐字稿和总结保留，
   随时能在文件中心还原。它和下面的「彻底删除」是两个独立入口，文案不能混。 */
async function trashSession(id){
  if(!id)return;
  const s=S.sessions.find(x=>x.id===id)||{};
  const ok=await askConfirm({
    title:'移到回收站？',
    desc:`「${s.title||'这一场'}」的音频会一起移入回收站，逐字稿和总结保留。可以在文件中心还原。`,
    okText:'移到回收站',
    cancelText:'先留着',
    danger:true
  });
  if(!ok)return;
  const wasCurrent=id===S.session;
  try{
    await post('/api/library/trash',{session_id:id});
    if(wasCurrent)S.session='';
    await loadSessions();
    if(wasCurrent){
      // loadSessions 已经按「最好的那一场」填回 S.session；这里再清一次，
      // 让 selectSession 真的跑一轮，正文/播放器才不会停在已移入回收站的场次上。
      const next=S.session;
      S.session='';
      if(next)await selectSession(next);
      else{history.replaceState(null,'','');renderSessionMenu();paintSessionBtn()}
    }
    toast('已移入回收站，可在文件中心还原');
  }catch(e){toast('移入回收站失败：'+e.message)}
}
/* 彻底删除是唯一不可恢复的入口：先软删除落地（服务端会拒绝正在采集的场次），
   再删行和文件。逐字稿与音频会消失，但已经生成的笔记仍然能打开。 */
async function purgeSession(id){
  if(!id)return;
  const s=S.sessions.find(x=>x.id===id)||{};
  const ok=await askConfirm({
    title:'彻底删除这一场？',
    desc:`彻底删除，不可恢复（含逐字稿与音频）。「${s.title||'这一场'}」已经生成的笔记会保留，仍然能打开。`,
    okText:'彻底删除',
    cancelText:'算了',
    danger:true
  });
  if(!ok)return;
  const wasCurrent=id===S.session;
  try{
    await post('/api/library/trash',{session_id:id});
    await post('/api/library/purge',{session_id:id});
    if(wasCurrent)S.session='';
    await loadSessions();
    if(wasCurrent){
      const next=S.session;
      S.session='';
      if(next)await selectSession(next);
      else{history.replaceState(null,'','');renderSessionMenu();paintSessionBtn()}
    }
    toast('已彻底删除，已生成的笔记仍可打开');
  }catch(e){toast('彻底删除失败：'+e.message)}
}
/* 停止采集：只结束这一路的录制，音频正常收尾，场次留着可回放。
   服务端把房间落成 stopped 并拒绝迟到的 live 上报，刷新后不会回弹。 */
async function stopRoomOf(id){
  if(!id)return;
  const s=S.sessions.find(x=>x.id===id)||{};
  if(!s.room_id){toast('这一场没有挂在在听列表里，没有可停止的采集');return}
  if(!canStopRoom(s)){toast('这一场现在没有在采集，不需要再停。');return}
  const ok=await askConfirm({
    title:'停止这一路？',
    desc:`「${s.title||'这一场'}」的录音会正常收尾保存，回放和逐字稿都不受影响。这一路会移到「已停止」，不再出现在「在听」里。`,
    okText:'停止采集',
    cancelText:'继续采集'
  });
  if(!ok)return;
  try{
    await post('/api/rooms/close',{id:s.room_id});
    await loadSessions();
    toast('已停止，录音会正常收尾保存');
  }catch(e){toast('停止失败：'+e.message)}
}
/* 移除房间：只从收听页的在听列表里拿掉，场次、录音、笔记都不动。 */
async function removeRoomOf(id){
  const s=S.sessions.find(x=>x.id===id)||{};
  if(!s.room_id){toast('这一场没有挂在在听列表里');return}
  const ok=await askConfirm({
    title:'移除这一路？',
    desc:'从在听列表移除？已经录下的内容会保留，仍能在工作台找到，已经生成的笔记和逐字稿都不受影响。这里不会移入回收站，也不会彻底删除任何东西。',
    okText:'移除房间',
    cancelText:'先留着',
    danger:true
  });
  if(!ok)return;
  try{
    await post('/api/rooms/remove',{id:s.room_id});
    await loadSessions();
    toast('已从在听列表移除，已录内容会保留');
  }catch(e){toast('移除失败：'+e.message)}
}
/* 这一场现在能不能按「停止采集」：场次正在录制，或者它挂的那一路还在启动中。 */
function canStopRoom(s){
  return !!s.room_id&&(s.audio_state==='live'||s.room_state==='starting');
}
/* 在听列表里的那一路现在是什么状态：停止之后房间还留在列表里，
   但卡片不能再把它说成「在听」。 */
const ROOM_STATE_NAME={live:'采集中',starting:'启动中',pending:'待启动',stopped:'已停止',failed:'采集失败'};
function renderSessionMenu(){
  const q=($('#sessQ').value||'').trim().toLowerCase();
  const list=S.sessions.filter(s=>!q||String(s.title).toLowerCase().includes(q)
    ||String(s.started_at||'').includes(q));
  if(!list.length){$('#sessList').innerHTML='<div class="sess-empty">没有匹配的场次</div>';return}
  const groups=[];
  list.forEach(s=>{
    const k=dayLabel(s.started_at);
    let g=groups.find(x=>x.k===k);
    if(!g){g={k,items:[]};groups.push(g)}
    g.items.push(s);
  });
  $('#sessList').innerHTML=groups.map(g=>
    `<div class="sess-day">${esc(g.k)}</div>`+g.items.map(s=>{
      const ast=s.audio_state||(s.audio_path?'ready':'none');
      const atxt=ast==='ready'?'有录音':ast==='missing'?'录音丢失':ast==='live'?'录制中':'无录音';
      // 正在录制的场次不给回收站/删除入口：先停止采集，再允许清理（docs/28 风险表）。
      // 服务端对这两种请求也会返 409 兜底。
      const canTrash=ast!=='live';
      // 四个动作各自独立：停止只结束录制，移除只移出在听列表，
      // 移入回收站可还原，彻底删除不可恢复——按钮文案和落点都不共用。
      // 不适用的动作置灰而不是隐藏：用户不必猜「是不是少了什么」。
      const inRoom=!!s.room_id;
      const acts=[
        `<button class="sr-act" data-act="stop" data-id="${esc(s.id)}"${inRoom&&canStopRoom(s)?'':' disabled title="这一场现在没有在采集，不需要再停"'}>停止采集</button>`,
        `<button class="sr-act" data-act="remove" data-id="${esc(s.id)}"${inRoom?'':' disabled title="这一场没有挂在在听列表里"'}>移除房间</button>`,
        `<button class="sr-act warn" data-act="trash" data-id="${esc(s.id)}"${canTrash?'':' disabled title="正在录制，先停止采集才能移入回收站"'}>移入回收站</button>`,
        `<button class="sr-act bad" data-act="purge" data-id="${esc(s.id)}"${canTrash?'':' disabled title="正在录制，先停止采集才能彻底删除"'}>彻底删除</button>`];
      // 挂在在听列表里的场次标出那一路的状态：停止之后房间还留在列表里，
      // 但这里要如实写成「已停止」，不能继续暗示它还在听。
      const roomTag=inRoom?'<span class="sep">·</span><span class="sr-room"'
        +' title="这一场挂在收听页的在听列表里">在听列表 · '+(ROOM_STATE_NAME[s.room_state]||'未知状态')+'</span>':'';
      return `
      <div class="sess-row ${s.id===S.session?'on':''}" data-id="${esc(s.id)}" role="button" tabindex="0">
        <span class="sr-top"><b>${esc(s.title)}</b><span class="sr-dur">${fmt(s.duration_s||0)}</span><span class="sr-edit" data-id="${esc(s.id)}" title="重命名这一场">✎</span></span>
        <span class="sr-sub">
          <span>${(dtShort(s.started_at).split(' ')[1])||''}</span><span class="sep">·</span>
          <span>${s.capture_only?'仅录制':(s.n_utterances||0)+' 条'}</span><span class="sep">·</span>
          <span>${s.capture_only?'采集节点':(MODE_NAME[s.source_mode]||(s.is_demo?'演示数据':'未知来源'))}</span>
          <span class="sr-audio ${ast==='ready'?'':'no'}" title="${atxt}">${atxt}</span>
          ${roomTag}
        </span>
        <span class="sr-acts">${acts.join('')}</span>
      </div>`}).join('')).join('');
  $$('#sessList .sess-row').forEach(b=>{
    b.onclick=()=>selectSession(b.dataset.id);
    b.onkeydown=ev=>{
      // 焦点在行内按钮（四个动作 / 改名）上时，Enter 是那个按钮的事，不能顺带切换场次。
      if(ev.target.closest('button,.sr-edit'))return;
      if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();selectSession(b.dataset.id)}
    };
  });
  $$('#sessList .sr-edit').forEach(e=>e.onclick=ev=>{
    ev.stopPropagation();ev.preventDefault();renameSession(e.dataset.id);
  });
  const actOf={stop:stopRoomOf, remove:removeRoomOf, trash:trashSession, purge:purgeSession};
  $$('#sessList .sr-act').forEach(e=>e.onclick=ev=>{
    ev.stopPropagation();ev.preventDefault();
    const fn=actOf[e.dataset.act];
    if(fn)fn(e.dataset.id);
  });
}
function sessOpen(v){
  $('#sess').classList.toggle('open',v);
  if(v){$('#sessQ').value='';renderSessionMenu()}
}
async function selectSession(id){
  if(!id)return;
  if(L.phase==='stopping'){ toast('正在保存上一场，先等它完成'); return }
  sessOpen(false);
  if(id===S.session)return;
  S.session=id;S.hl.clear();S.mode='content';S.sumCache={};
  try{history.replaceState(null,'','?session='+encodeURIComponent(id))}catch(e){}
  $$('#tabs .tab').forEach(x=>x.classList.toggle('on',x.dataset.m==='content'));
  paintSessionBtn();
  await loadMeta();
  loadAudio();
  await refresh();
  await showSummary('content');
  paintSessionBtn();
  notifyParent('ln-session-changed',{session:S.session});
  emitHost('session-change',{session:S.session});
}
async function loadSessions(selectId){
  const {sessions}=await api('/api/sessions');
  S.sessions=sessions||[];
  let id=selectId||S.session;
  if(!id||!S.sessions.some(s=>s.id===id)){
    const best=S.sessions.find(s=>s.audio_state==='ready'&&Number(s.n_utterances)>0)
      ||S.sessions.find(s=>Number(s.n_utterances)>0)||S.sessions[0];
    id=best?best.id:'';
  }
  if(id)S.session=id;
  if(id){try{history.replaceState(null,'','?session='+encodeURIComponent(id))}catch(e){}}
  paintSessionBtn();renderSessionMenu();
  return S.sessions;
}
async function loadMeta(){
  const m=await api('/api/meta?session_id='+encodeURIComponent(S.session));S.meta=m;
  const s=m.session||{};S.duration=Number(s.duration_s)||7200;
  S.tFrom=0;S.tTo=S.duration;S.cats=new Set();S.spks=new Set();S.q='';S.hl.clear();
  ['#tFrom','#tTo','#scrub'].forEach(id=>{$(id).max=S.duration});
  $('#tFrom').value=0;$('#tTo').value=S.duration;$('#q').value='';
  S.playhead=0;
  renderTimePresets();
  const badge=$('#modeBadge');
  badge.textContent=s.capture_only?'仅采集 · 只有录音':
    s.source_mode==='per_uid'?'分轨录制 · 身份已确定':
    s.source_mode==='tab'?'标签页实时采集 · 声纹聚类':
    s.source_mode==='direct'?'直取直播流 · 声纹聚类':
    s.source_mode==='mixed'?'混音兜底 · 说话人为聚类标签':
    s.source_mode==='import'?'云端导入 · 没有说话人声纹':'演示数据';
  badge.className='badge'+(s.capture_only?'':
    s.source_mode==='mixed'?' mixed':
    (s.source_mode==='tab'||s.source_mode==='direct')?' live':'');
  $('#ftsTag').textContent=m.fts_trigram?'全文索引 FTS5 trigram':'全文索引 LIKE 兜底';
  $('#noticeText').textContent=s.capture_only
    ? '仅采集模式：这一场只保存了录音，没有实时字幕、说话人和总结。可在回放里听，或在文件中心导出。'
    : s.source_mode==='per_uid'
    ? '分轨模式：身份由 uid 确定，重叠与分离问题已规避。'
    : s.source_mode==='tab'
    ? '标签页实时采集：只录被选中标签页的音频；说话人由声纹在线聚类，抢话段可能归错，可在左侧改名校正。'
    : s.source_mode==='direct'
    ? '直取直播流：解析流地址后由 ffmpeg 直接拉音频，不加载播放器页面；说话人由声纹在线聚类，抢话段可能归错，可在左侧改名校正。'
    : s.source_mode==='import'
    ? '云端导入：文字来自云端逐字稿，没有保存声纹，不能重新分人；补名只改本场显示，不会注册声纹。'
    : '观众端只有一路混音流；重叠段已标记并剔除，说话人标签需人工校正。点右上「风险与说明」看完整评估。';
  $('#tlHint').textContent=`未转写 ${Math.round((s.untranscribed_seconds||0)/60)} 分 / 重叠 ${Math.round(s.overlap_seconds||0)} 秒`;
  // 人工标记的高价值句：刷新列表时把星标恢复出来，重算高光也不会丢。
  S.manualHl=new Set();
  try{
    const h=await api('/api/highlights?session_id='+encodeURIComponent(S.session));
    (h.highlights||[]).forEach(function(x){
      if(x.kind==='manual'&&x.utterance_id)S.manualHl.add(Number(x.utterance_id));
    });
  }catch(e){}
  renderFilters();updateTimeLabel();renderMarksBar(m.marks||[]);
  resumeRun();
}

export { MODE_NAME, dayLabel, dtShort, loadMeta, loadSessions, paintSessionBtn, purgeSession, removeRoomOf, renameSession, renderSessionMenu, selectSession, sessOpen, stopRoomOf, trashSession };

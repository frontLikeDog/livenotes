// 由 app/web/rooms.html 按功能域切出，逻辑未改。
// 改动请只动本文件；跨模块依赖看下面的 import。

import { $, $$, esc, state, syncScrollLock } from './core.js';
import { fetchReal, postJson } from './data.js';
import { isListening, switchEngineLabel } from './derived.js';
import { closeDetail, openDetail, openDiag } from './detail.js';
import { roomById } from './render.js';
  function toast(msg){
    const t = $("#toast");
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(()=>{ t.hidden=true; }, 2600);
  }
  function handleAction(k,id,el){
    const r = roomById(id);
    if(!r) return;
    if(k==="detail"){ openDetail(id); return; }
    if(k==="diag"){ openDiag(); return; }
    if(k==="listen"){
      if(!r.sessionId){ toast("这一路还没有可听的音频。"); return; }
      if(!window.LiveAudio){ toast("播放器还没加载好，刷新页面再试。"); return; }
      window.LiveAudio.open(r.sessionId,{label:"CH"+r.ch+" "+(r.name||"直播间")});
      return;
    }
    if(k==="live"){
      if(r.sessionId){ location.href="/live?session="+encodeURIComponent(r.sessionId); return; }
      toast("这一路还没有会话，等开始出字后再打开实时字幕。");
      return;
    }
    if(k==="reader"){
      if(r.sessionId){ location.href="/reader?session="+encodeURIComponent(r.sessionId); return; }
      toast("这一场没有可回放的录音。");
      return;
    }
    if(k==="open"){ return; }
    if(k==="retry"){ retryRoom(r); return; }
    if(k==="switch"){ openSwitchConfirm(r); return; }
    if(k==="stop"){ openStopConfirm(r); return; }
    if(k==="cancel"){ cancelRoom(r); return; }
    if(k==="remove" || k==="del"){ openRemoveConfirm(r); return; }
    if(k==="trash"){ openTrashConfirm(r); return; }
    if(k==="restore"){ restoreSession(r); return; }
    if(k==="purge"){ openPurgeConfirm(r); return; }
    if(k==="rename"){ openRename(r); return; }
  }
  async function retryRoom(r){
    if(isListening(r)) return;
    try{
      // 重试 = 重新拉起这一路：先回到 pending，让采集代理重新开浏览器、重新取流。
      await postJson("/api/rooms/state",{id:r.id,state:"pending",error:""});
      state.ackKey = "";
      toast("已重新排队，采集代理会重新拉起这一路（不是断点续传）。");
      await fetchReal(false);
    }catch(e){ toast("重试失败："+e.message); }
  }
  async function switchRoom(r){
    try{
      // 直取失败后不自动切浏览器：这里就是用户点「确认」之后唯一发起的请求。
      await postJson("/api/rooms/switch",{id:r.id});
      state.ackKey = "";
      toast("已确认切换，采集代理会在几秒内改用"+switchEngineLabel(r.switchEngine)+"采集。");
      await fetchReal(false);
    }catch(e){ toast("切换失败："+e.message); }
  }
  async function cancelRoom(r){
    try{
      await postJson("/api/rooms/close",{id:r.id});
      state.ackKey = "";
      toast("已取消这一路。");
      await fetchReal(false);
    }catch(e){ toast("取消失败："+e.message); }
  }
  async function stopRoom(r){
    try{
      await postJson("/api/rooms/close",{id:r.id});
      state.ackKey = "";
      toast("已停止，录音会正常收尾保存。");
      await fetchReal(false);
    }catch(e){ toast("停止失败："+e.message); }
  }
  async function removeRoom(r){
    try{
      // 只从在听列表移除，不动场次：_mark_room_stopped 故意保留 session_id，
      // 所以已经录下的音频和逐字稿仍然能在工作台/回放里找到。
      await postJson("/api/rooms/remove",{id:r.id});
      state.ackKey = "";
      if(state.detailId===r.id) closeDetail();
      toast("已从在听列表移除，已录内容会保留，仍能在工作台找到。");
      await fetchReal(false);
    }catch(e){ toast("移除失败："+e.message); }
  }
  async function trashSession(r){
    try{
      // 软删除：音频进 data/trash，逐字稿和总结都留着，随时能在文件中心还原。
      await postJson("/api/library/trash",{session_id:r.sessionId});
      toast("已移入回收站，卡片上的「还原」或文件中心都能找回。");
      await fetchReal(false);
    }catch(e){ toast("移入回收站失败："+e.message); }
  }
  async function restoreSession(r){
    try{
      // 还原是软删除的反向操作：场次回到工作台，录音从 data/trash 移回来。
      await postJson("/api/library/restore",{session_id:r.sessionId});
      toast("已从回收站还原，录音也移回来了。");
      await fetchReal(false);
    }catch(e){ toast("还原失败："+e.message); }
  }
  async function purgeSession(r){    try{
      // 彻底删除必须先软删除落地（服务端会拒绝正在采集的场次），
      // 所以顺序是 trash → purge：任何一步失败都不会留下半删的数据。
      await postJson("/api/library/trash",{session_id:r.sessionId});
      await postJson("/api/library/purge",{session_id:r.sessionId});
      toast("已彻底删除，这一场不会再出现；已生成的笔记仍可打开。");
      await fetchReal(false);
    }catch(e){ toast("彻底删除失败："+e.message); }
  }
  async function renameRoom(r, name){
    try{
      // 改名是"用户说了算"：服务端会把它标成 name_source=user，采集端
      // 后来从页面读到的名字不会再盖回来。
      const j = await postJson("/api/rooms/rename",{id:r.id,name:name});
      state.ackKey = "";
      toast("已改名为「"+((j.room&&j.room.name)||name)+"」，采集端不会再覆盖。");
      await fetchReal(false);
    }catch(e){ toast("改名失败："+e.message); }
  }

  /* ================================================================ modals */
  function openModal(html){
    const o = $("#modalOverlay");
    o.innerHTML = '<div class="sheet small" role="dialog" aria-modal="true">'+html+'</div>';
    o.hidden = false;
    document.body.classList.add("no-scroll");
    o.onclick = e=>{ if(e.target===o) closeModal(); };
    $$("[data-mclose]", o).forEach(b=>b.onclick=closeModal);
    const f = $("[data-mfocus]", o);
    if(f) f.focus();
  }
  function closeModal(){
    const o = $("#modalOverlay");
    o.hidden = true; o.innerHTML = "";
    syncScrollLock();
  }
  function openSwitchConfirm(r){
    if(!r.switchReady) return;
    const label = switchEngineLabel(r.switchEngine);
    openModal('<div class="sheet-body"><h3 class="modal-title">切换到'+esc(label)+'采集？</h3>'
      + '<p class="modal-text"><b>直取已经失败：</b>'+esc(r.switchReason||r.error||"原因未知")+'</p>'
      + '<p class="modal-text">直取失败后不会自动切换。确认后采集代理会打开'
      + (r.switchEngine==="shared" ? "共享浏览器标签页" : "一个独立的采集浏览器")
      + '继续录这一路。'+(r.sessionId?'已经录下的部分会保留。':'')+'</p>'
      + '<label class="modal-check"><input type="checkbox" id="switchRemember">'
      + '<span>以后直取失败也自动切到浏览器（可在设置里改回来）</span></label>'
      + '<div class="modal-actions"><button class="btn" data-mclose>先不切</button>'
      + '<button class="btn primary" data-mfocus data-confirm="switch">切换到'+esc(label)+'采集</button></div></div>');
    $("[data-confirm='switch']").onclick = async ()=>{
      const remember = $("#switchRemember") && $("#switchRemember").checked;
      if(remember){
        try{ await postJson("/api/settings/prefs",{direct_fallback:"auto"}); }
        catch(e){ toast("自动切换设置没保存上："+e.message); }
      }
      closeModal(); switchRoom(r);
    };
  }
  function openStopConfirm(r){
    if(!(isListening(r) || r.state==="starting")){
      toast("这一路已经停止或还没开始，不需要再停。");
      return;
    }
    openModal('<div class="sheet-body"><h3 class="modal-title">停止「'+esc(r.name)+'」的采集？</h3>'
      + '<p class="modal-text">停止这一路？录音会正常收尾保存，回放和逐字稿都不受影响。'
      + '会关闭这一路的<b>专属采集浏览器</b>。'
      + '这一路会移到「已停止」，不再出现在「在听」里。</p>'
      + '<div class="modal-actions"><button class="btn" data-mclose>继续采集</button>'
      + '<button class="btn danger" data-mfocus data-confirm="stop">停止采集</button></div></div>');
    $("[data-confirm='stop']").onclick = ()=>{ closeModal(); stopRoom(r); };
  }
  function openRename(r){
    // 名字只用来认人，不带任何状态：改坏了再改一次就行，所以不做二次确认。
    const cur = String(r.name||"");
    openModal('<div class="sheet-body"><h3 class="modal-title">给这一路起个名字</h3>'
      + '<p class="modal-text">默认是采集端读到的房间名（平台上的作者名 + 标题）。改成你自己认得出的'
      + '说法（比如「老张的第二场」）也有效，采集端不会再把名字盖回去。</p>'
      + '<input type="text" id="renameInput" maxlength="60" value="'+esc(cur)+'" '
      + 'placeholder="例如：示例主播 · 今晚聊 FDE">'
      + '<div class="modal-actions"><button class="btn" data-mclose>取消</button>'
      + '<button class="btn primary" data-mfocus data-confirm="rename">保存</button></div></div>');
    const input = $("#renameInput");
    const submit = ()=>{
      const v = String(input && input.value || "").trim();
      if(!v){ toast("名字不能是空的。"); if(input) input.focus(); return; }
      closeModal(); renameRoom(r, v);
    };
    $("[data-confirm='rename']").onclick = submit;
    if(input){
      input.onkeydown = e=>{ if(e.key==="Enter"){ e.preventDefault(); submit(); } };
      input.select();
    }
  }
  function openRemoveConfirm(r){
    // 「移除」只处理这一路在听列表里的位置，不碰场次、笔记和音频文件，
    // 所以文案必须和「移入回收站」「彻底删除」明确区分开。
    const busy = isListening(r) || r.state==="starting" || r.state==="pending";
    openModal('<div class="sheet-body"><h3 class="modal-title">移除这一路？</h3>'
      + '<p class="modal-text">从在听列表移除？已经录下的内容会保留，仍能在工作台找到，'
      + '已经生成的笔记和逐字稿都不受影响。'
      + (busy ? '<b>会先停止这一路采集，再移除。</b>' : '')
      + '</p>'
      + '<p class="modal-text muted">这里不会移入回收站，也不会彻底删除任何东西。</p>'
      + '<div class="modal-actions"><button class="btn" data-mclose>先留着</button>'
      + '<button class="btn danger" data-mfocus data-confirm="remove">移除房间</button></div></div>');
    $("[data-confirm='remove']").onclick = ()=>{ closeModal(); removeRoom(r); };
  }
  function openTrashConfirm(r){
    if(!r.sessionId){ toast("这一路还没有场次，没有可移入回收站的东西。"); return; }
    if(r.purged){ toast("这一场已经彻底删除了，笔记还在，但场次没法再移入回收站。"); return; }
    if(r.trashed){ toast("这一场已经在回收站里了，卡片上的「还原」可以直接找回来。"); return; }
    const busy = isListening(r) || r.state==="starting";
    openModal('<div class="sheet-body"><h3 class="modal-title">移到回收站？</h3>'
      + '<p class="modal-text">「'+esc(r.name||"这一场")+'」的音频会一起移到回收站，'
      + '逐字稿和总结保留，卡片上的「还原」或文件中心都能找回来。</p>'
      + (busy ? '<p class="modal-text muted"><b>这一路还在采集，先停止采集才能移入回收站。</b></p>' : '')
      + '<p class="modal-text muted">这里不是彻底删除：笔记和逐字稿都还在。</p>'
      + '<div class="modal-actions"><button class="btn" data-mclose>先留着</button>'
      + '<button class="btn danger" data-mfocus data-confirm="trash"'+(busy?" disabled":"")+'>移到回收站</button></div></div>');
    const b = $("[data-confirm='trash']");
    if(b) b.onclick = ()=>{ if(busy) return; closeModal(); trashSession(r); };
  }
  function openPurgeConfirm(r){
    if(!r.sessionId){ toast("这一路还没有场次，没有可彻底删除的东西。"); return; }
    if(r.purged){ toast("这一场已经彻底删除了，已经生成的笔记仍然可以打开。"); return; }
    const busy = isListening(r) || r.state==="starting";
    openModal('<div class="sheet-body"><h3 class="modal-title">彻底删除这一场？</h3>'
      + '<p class="modal-text">彻底删除，不可恢复（含逐字稿与音频）。'
      + '已经生成的笔记会保留，仍然能打开。</p>'
      + (busy ? '<p class="modal-text muted"><b>这一路还在采集，先停止采集才能删除。</b></p>' : '')
      + '<p class="modal-text muted">想留条后路就用「移到回收站」，那里还能还原。</p>'
      + '<div class="modal-actions"><button class="btn" data-mclose>算了</button>'
      + '<button class="btn danger" data-mfocus data-confirm="purge"'+(busy?" disabled":"")+'>彻底删除</button></div></div>');
    const b = $("[data-confirm='purge']");
    if(b) b.onclick = ()=>{ if(busy) return; closeModal(); purgeSession(r); };
  }

  /* ================================================================ canvas */

export { cancelRoom, closeModal, handleAction, openModal, openPurgeConfirm, openRemoveConfirm, openRename, openStopConfirm, openSwitchConfirm, openTrashConfirm, purgeSession, removeRoom, renameRoom, restoreSession, retryRoom, stopRoom, switchRoom, toast, trashSession };

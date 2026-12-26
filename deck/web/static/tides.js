/* 小鱼协作和记忆星海：仅渲染当前登录用户的公开数据。 */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const sheet = $('fish-dialog'), sea = $('ocean');
  if (!sheet || !sea) return;
  function el(tag, cls, text) {
    const n = document.createElement(tag);
    n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function button(text, cls, fn) {
    const b = el('button', cls, text);
    b.type = 'button'; b.onclick = fn;
    return b;
  }
  function header(d, title) {
    const h = el('header','tide-head');
    const x = button('×','tide-x',()=>d.close());
    h.tabIndex=-1;h.autofocus=true;
    x.setAttribute('aria-label','关闭');
    h.append(el('h2','',title),x);
    d.replaceChildren(h);
    if (!d.open) d.showModal();
    d.scrollTop = 0;
    return h;
  }
  const labels = {running:'执行中', waiting:'限流等待', stopping:'停止中', stopped:'已停止', interrupted:'已中断', failed:'未完成',done:'已完成'};
  const active = r => ['running','waiting','stopping'].includes(r.state);
  let epoch = 0;
  const liveCards = new Map();
  async function api(sid, batch='', before=0) {
    const params = new URLSearchParams({session_id:sid,batch,before});
    const r = await fetch('/api/shoal?'+params,{cache:'no-store'});
    if (!r.ok) throw Error('无法读取协作记录');
    return (await r.json()).items || [];
  }
  function line(r, fn) {
    const b = button('', 'shoal-line', fn);
    b.append(el('span','fish-no','小鱼 '+r.slot),el('span','fish-title',r.title),el('span','fish-state',labels[r.state]+' ›'));
    b.dataset.state = r.state;
    return b;
  }
  function watch(turn,event) {
    const {batch,session_id:sid} = event;
    if (!batch || !sid || sid !== sessionId) return;
    let card = turn.fishCard;
    if (!card) {
      card = turn.fishCard = el('section','shoal-card');
      card.append(el('strong','','小鱼协作 · 分配中'));
      turn.bubble.append(card);
    }
    const token = {};
    liveCards.set(batch,token);
    const valid = () => card.isConnected && sessionId===sid && liveCards.get(batch)===token;
    async function tick() {
      if (!valid()) { if (liveCards.get(batch)===token) liveCards.delete(batch); return; }
      let again = !event.finished;
      try {
        const rows = await api(sid,batch);
        if (!valid()) return;
        if (rows.length) {
          const title = el('strong','',`小鱼协作 · ${rows.length} 条小鱼`);
          card.replaceChildren(title,...rows.reverse().map(r=>line(r,()=>detail(sid,r))));
          again = rows.some(active) && !event.finished;
        } else if (event.finished) card.textContent='这次未能派出小鱼，已交回大肥鱼。';
      } catch {
        if (valid()) card.replaceChildren(button('暂时无法同步 · 查看记录','tide-link',()=>history(sid)));
      }
      if (valid() && again) setTimeout(tick,1500);
      else if (valid()) liveCards.delete(batch);
    }
    tick();
  }
  function history(sid) {
    const id=++epoch;
    header(sheet,'本会话的小鱼');
    const body=el('div','tide-body');sheet.append(body);
    if (!sid) { body.textContent='请先打开一个会话。'; return; }
    async function load(before) {
      const note=el('p','tide-muted','正在读取…');body.append(note);
      try {
        const rows=await api(sid,'',before);
        if (epoch!==id || !sheet.open || sessionId!==sid) return;
        note.remove();
        if (!rows.length) body.append(el('p','tide-muted',before?'已到最早的记录':'还没有协作记录。试试说「派两条小鱼，分别从成本和体验分析这个方案」。'));
        let batch='';
        for (const r of rows) {
          if (batch!==r.batch) body.append(el('small','tide-date',new Date(r.created*1000).toLocaleString('zh-CN')));
          batch=r.batch;
          body.append(line(r,()=>detail(sid,r)));
        }
        if (rows.length===20) body.append(button('更早的记录','tide-link',e=>{e.currentTarget.remove();load(rows.at(-1).cursor);}));
      } catch { note.textContent='无法加载，请重新打开。'; }
    }
    load(0);
  }
  function detail(sid,row) {
    const id=++epoch;
    const h=header(sheet,'小鱼 '+row.slot);
    const status=el('small','fish-state');h.insertBefore(status,h.lastChild);
    const body=el('div','tide-body fish-log');
    const foot=el('div','tide-foot');
    const error=el('small','tide-muted');
    const stop=button('停止小鱼','fish-stop',async()=>{
      stop.disabled=true;
      try {
        const res=await fetch('/api/shoal/stop',{method:'POST',headers:{'Content-Type':'application/json','X-Fish-Action':'1'},body:JSON.stringify({session_id:sid,id:row.id})});
        if (!res.ok) throw Error();
        error.textContent=(await res.json()).ok?'停止中…':'任务已结束';
        await refresh();
      } catch { error.textContent='请刷新后检查状态';stop.disabled=false; }
    });
    foot.append(button('协作记录','tide-link',()=>history(sid)),error,stop);
    sheet.append(body,foot);
    const valid=()=>epoch===id && sheet.open && sid===sessionId;
    let last='',timer,version=0;
    function draw(r) {
      const key=JSON.stringify(r);
      if (last===key) return;
      const bottom=sheet.scrollHeight-sheet.scrollTop-sheet.clientHeight<50;
      const top=sheet.scrollTop;
      status.textContent=labels[r.state];stop.hidden=!active(r);
      if (!active(r)) error.textContent='';
      body.replaceChildren(el('h3','',r.title));
      for (const e of r.events) {
        const block=el('div','fish-'+e.role);
        block.append(el('small','',e.role==='task'?'大肥鱼分配的任务':e.role==='tool'?'工具 · '+e.name:'小鱼回复'),el('p','',e.text));
        body.append(block);
      }
      if (last) sheet.scrollTop=bottom?sheet.scrollHeight:top;
      last=key;
    }
    async function refresh() {
      clearTimeout(timer);
      const v=++version;
      if (!valid()) return;
      try {
        const r=(await api(sid,row.batch)).find(r=>r.id===row.id);
        if (!valid() || version!==v) return;
        if (!r) { sheet.close();return; }
        draw(r);
        if (active(r)) timer=setTimeout(refresh,1100);
      } catch { if (valid()) error.replaceChildren(button('断线 · 重试','tide-link',refresh)); }
    }
    draw(row);if (active(row)) refresh();
  }
  $('fish-history').onclick=()=>{closeSidebar();history(sessionId);};
  sheet.addEventListener('close',()=>{if(!sheet.open){epoch++;sheet.replaceChildren();}});

  const kinds={profile:'偏好与习惯',fact:'事实与项目',task:'跟进事项',diary:'鱼鱼日记'};
  const sources={inferred:'推断 · 待确认',confirmed:'本人已确认',explicit:'你的原话',edited:'本人修订',summary:'日记摘要',legacy:'原有记忆'};
  const bj=ts=>new Date(ts+28800000).toISOString().slice(0,10);
  function record(r) {
    const line=el('article','tide-record');
    line.dataset.basis=r.basis;
    line.append(el('small','',[r.day,kinds[r.kind],sources[r.basis]].filter(Boolean).join(' · ')),el('p','',r.text));
    return line;
  }
  function ocean(old,growth) {
    header(sea,'鱼鱼眼中的你');
    const linked=new Set(growth.profile_ids || []);
    const rows=[...growth.entries,...old.items.map(r=>({...r,kind:linked.has(r.id)?'profile':'fact',basis:'legacy'}))];
    const byKind=k=>rows.filter(r=>r.kind===k);
    const profile=byKind('profile');
    const known=profile.filter(r=>r.basis!=='inferred');
    const today=bj(Date.now());
    const start=Number(me?.created_at);
    const days=start>0?Math.max(1,1+(Date.parse(today)-Date.parse(bj(start*1000)))/86400000):null;
    const hero=el('section','tide-hero');
    const universe=el('section','universe');
    const stats=el('div','tide-stats');
    for(const [n,label] of [[days??'—','相识天数'],[rows.length-byKind('diary').length,'条记忆'],[byKind('diary').length,'篇日记']]) {
      const box=el('div','');box.append(el('b','',n),el('span','',label));stats.append(box);
    }
    hero.append(el('small','',known.length?'关于你，我记得':profile.length?'鱼鱼的初印象 · 待确认':'我们的第一笔记忆'));
    const impression=known.length?known.slice(0,2):profile.slice(0,1);
    hero.append(el('p','',impression.map(r=>r.text).join('\n') || (old.enabled?'还在认识你。下次聊天，告诉我你偏爱的回答方式吧。':'自动记忆已关闭。开启后，从一次新对话开始。')));
    const map=el('div','tide-map');
    const focus=el('div','tide-focus');
    const log=el('div','tide-log');
    const tags=el('div','tide-tags');
    const nav=el('div','tide-tabs');
    const cal=el('section','tide-calendar');
    const page=el('div','tide-body');
    sea.append(universe,page);
    const dust=el('canvas','tide-dust');dust.setAttribute('aria-hidden','true');
    universe.append(stats,map,el('div','tide-invite','记忆星海  ·  轻触行星，探索记忆'));
    page.append(hero,focus);
    const center=button('','tide-you',()=>{hero.hidden=false;focus.hidden=true;map.querySelectorAll('[data-orbit]').forEach(n=>n.setAttribute('aria-pressed','false'));});
    center.setAttribute('aria-label','回到鱼鱼的印象');
    map.append(dust,center);
    function pick(k) {
      hero.hidden=true;focus.hidden=false;
      map.querySelectorAll('[data-orbit]').forEach(n=>n.setAttribute('aria-pressed',String(n.dataset.orbit===k)));
      const items=byKind(k);
      focus.replaceChildren(el('h3','',kinds[k]+' · '+items.length));
      if(!items.length) focus.append(el('p','tide-muted','这里还没有记录。'));
      const put=at=>{
        focus.append(...items.slice(at,at+3).map(record));
        if(items.length>at+3) focus.append(button('再看几条','tide-link',e=>{e.currentTarget.remove();put(at+3);}));
      };
      put(0);
      if (focus.getBoundingClientRect().top > sea.getBoundingClientRect().bottom-140) {
        sea.scrollTop+=focus.getBoundingClientRect().top-sea.getBoundingClientRect().bottom+160;
      }
    }
    Object.entries(kinds).forEach(([k,title])=>{
      const b=button('', 'tide-node',()=>pick(k));b.dataset.orbit=k;
      b.setAttribute('aria-pressed','false');
      const label=el('span','planet-label',title);label.append(el('b','',byKind(k).length));
      b.append(el('span','planet-skin'),label);map.append(b);
    });
    focus.hidden=true;
    starlight(dust,map);
    if(profile.length) {
      page.append(el('h3','','你的标签'),tags);
      const unique=new Set();
      profile.forEach(r=>{
        const phrases=r.text.replace(/^(?:用户|我|你)(?:通常|经常|比较)?/,'').split(/[。，；、：\n]/).filter(Boolean);
        const text=(phrases.find(t=>/偏好|喜欢|倾向|热爱|擅长|习惯/.test(t))||phrases[0]||'').trim();
        if(!text || unique.has(text) || unique.size>=8)return;
        unique.add(text);
        const b=button((r.basis==='inferred'?'待确认 · ':'')+text,'tide-tag',()=>{
          pick('profile');focus.replaceChildren(el('h3','','标签来源'),record(r));focus.scrollIntoView({block:'nearest'});
        });
        b.title=r.text;tags.append(b);
      });
    }
    const dated=rows.filter(r=>r.day).sort((a,b)=>b.day.localeCompare(a.day));
    const counts=new Map();dated.forEach(r=>counts.set(r.day,1+(counts.get(r.day)||0)));
    let month=(dated[0]?.day||today).slice(0,7), chosen='';
    function timeline() {
      const list=chosen?dated.filter(r=>r.day===chosen):dated;
      log.replaceChildren();
      if(!list.length)log.append(el('p','tide-muted','还没有带日期的记忆。'));
      function more(i) {
        log.append(...list.slice(i,i+8).map(record));
        if(i+8<list.length)log.append(button('更早的记忆','tide-link',e=>{e.currentTarget.remove();more(i+8);}));
      }
      more(0);
    }
    function calendar() {
      const dt=new Date(month+'-01T00:00:00Z');
      const move=n=>{dt.setUTCMonth(dt.getUTCMonth()+n);month=dt.toISOString().slice(0,7);chosen='';calendar();timeline();};
      const back=button('‹','tide-link',()=>move(-1));back.setAttribute('aria-label','上个月');
      const next=button('›','tide-link',()=>move(1));next.setAttribute('aria-label','下个月');next.disabled=month>=today.slice(0,7);
      nav.replaceChildren(back,el('strong','',month.replace('-',' 年 ')+' 月'),next);
      cal.replaceChildren(...[...'一二三四五六日'].map(s=>el('span','',s)));
      for(let i=0;i<(dt.getUTCDay()+6)%7;i++)cal.append(el('span',''));
      while(dt.toISOString().startsWith(month)) {
        const date=dt.toISOString().slice(0,10);
        const b=button(dt.getUTCDate(),'tide-day',()=>{chosen=chosen===date?'':date;calendar();timeline();});
        b.disabled=!counts.has(date);b.setAttribute('aria-label',date);b.setAttribute('aria-pressed',String(chosen===date));
        b.title=(counts.get(date)||0)+' 条';cal.append(b);dt.setUTCDate(dt.getUTCDate()+1);
      }
    }
    const top=el('div','tide-tabs');top.append(el('h3','','成长时间线'),button('全部日期','tide-link',()=>{chosen='';calendar();timeline();}));
    page.append(el('h3','','记忆日历'),nav,cal,top,log,el('p','tide-muted','日期按北京时间显示。原有记忆没有日期，不计入日历。返回「我的记忆」可确认或修改。'));
    calendar();timeline();
  }
  // 两个不同倾角的椭圆轨道，带远近星尘。离屏、退出或系统减弱动态时不持续绘制。
  function starlight(canvas,map) {
    const ctx=canvas.getContext('2d');if(!ctx)return;
    const stars=Array.from({length:116},()=>[Math.random(),Math.random(),Math.random()*6,Math.random()]);
    const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
    let dx=0,dy=0,last=-100;
    if(!reduced) map.onpointermove=e=>{
      const box=map.getBoundingClientRect();
      dx=((e.clientX-box.left)/box.width-.5)*10;dy=((e.clientY-box.top)/box.height-.5)*10;
      map.style.setProperty('--pan',dx+'px');map.style.setProperty('--tilt',dy+'px');
    };
    function frame(t){
      if(!canvas.isConnected || !sea.open)return;
      if(!reduced)requestAnimationFrame(frame);
      if(t-last<42 || sea.scrollTop>map.offsetHeight+120)return;
      last=t;
      const w=map.clientWidth,h=map.clientHeight,dpr=Math.min(2,devicePixelRatio||1);
      if(canvas.width!==Math.floor(w*dpr)||canvas.height!==Math.floor(h*dpr)){canvas.width=w*dpr;canvas.height=h*dpr;}
      ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);
      for(const [x,y,a,z] of stars){
        const X=x*w+dx*z,Y=y*h+dy*z;
        ctx.fillStyle=`rgba(218,243,255,${.42+.35*Math.sin(t*.0016+a)})`;
        ctx.beginPath();ctx.arc(X,Y,.25+z*.88,0,2*Math.PI);ctx.fill();
        if(z>.945){ctx.fillRect(X-3,Y-.3,6,.6);ctx.fillRect(X-.3,Y-3,.6,6);}
      }
      for(const [angle,rx,ry,speed] of [[.78,.41,.247,.000105],[-.54,.40,.255,-.00008]]){
        ctx.save();ctx.translate(w*.5,h*.456);ctx.scale(w,h);ctx.rotate(angle);
        ctx.strokeStyle='rgba(192,221,255,.25)';ctx.lineWidth=.68/w;
        ctx.beginPath();ctx.ellipse(0,0,rx,ry,0,0,Math.PI*2);ctx.stroke();
        const ph=t*speed+1.6;ctx.fillStyle='#deffff';ctx.shadowBlur=8;ctx.shadowColor='#70dbff';
        ctx.beginPath();ctx.arc(Math.cos(ph)*rx,Math.sin(ph)*ry,2/w,0,Math.PI*2);ctx.fill();ctx.restore();
      }
    }
    frame(0);
  }
  function clearOcean(){if(sea.open)sea.close();sea.replaceChildren();}
  sea.addEventListener('close',()=>{if(!sea.open)sea.replaceChildren();});
  function hide(){clearOcean();epoch++;if(sheet.open)sheet.close();sheet.replaceChildren();}
  window.addEventListener('pagehide',hide);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)hide();});
  window.Tides={ocean,clearOcean,watch};
})();

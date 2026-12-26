import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_memory_ui import browser, deck  # noqa: E402,F401


@pytest.mark.parametrize(
    "mode",
    [
        "stop",
        "interrupt",
        "late_ack",
        "offline",
        "conflict",
        "other_device",
        "no_done",
        "save_failed",
        "wrong_id",
        "finished",
        "broken",
        "reattach",
        "switched",
        "no_new_id",
        "timed_out",
        "tool_pending",
    ],
)
def test_interrupt(deck, mode):  # noqa: F811
    p, _ = deck
    p.wait_for_load_state("networkidle")
    text = "" if mode in ("stop", "tool_pending") else "改用 Java"
    p.evaluate(
        r"""mode => {
      sessionId='s'; window.calls=[];const old=window.fetch;
      const timeout=window.setTimeout;
      if(mode==='timed_out')window.setTimeout=(fn,ms,...args)=>timeout(fn,ms===30000?5:ms,...args);
      const push = data => pipe.enqueue(new TextEncoder().encode(`data: ${data}\n\n`));
      const stream = () => new Response(new ReadableStream({start(c){window.pipe=c;
        push('{"type":"content","text":"半句话"}');
        if(mode==='tool_pending')push('{"type":"tool_start","name":"read_file","arguments":"{}"}');
      }}),{headers:{'X-Turn-Id':'abc'}});
      window.fetch=async(url,opts)=>{
        if(url.startsWith('/api/chat/live?'))return Response.json({running:true,turn_id:'abc'});
        if(url.startsWith('/api/chat/live/stream?')){
          if(mode==='reattach')return stream();
          return new Response('data: {"type":"stopped","turn_id":"abc","saved":true}\n\ndata: [DONE]\n\n',
            {headers:{'X-Turn-Id':'abc'}});
        }
        if(url==='/api/chat'){
          const body=JSON.parse(opts.body);delete body.thinking;calls.push(body);
          if(calls.length===1)return stream();
          if(mode==='conflict')return Response.json({detail:'已换轮'},{status:409});
          if(mode==='no_new_id')return new Response('data: [DONE]\n\n');
          return new Response('data: [DONE]\n\n',{headers:{'X-Turn-Id':'def'}});
        }
        if(url==='/api/chat/stop'){
          calls.push(JSON.parse(opts.body));
          if(mode==='offline')throw Error('offline');
          if(mode==='broken'){pipe.error(Error('断线'));return Response.json({ok:true})}
          if(mode==='switched')sessionId='different';
          if(mode==='timed_out'){
            timeout(()=>{push('{"type":"stopped","turn_id":"abc","saved":true}');push('[DONE]');pipe.close()},120);
            return Response.json({ok:true});
          }
          if(mode!=='finished')push(JSON.stringify({type:'stopped',turn_id:mode==='wrong_id'?'old':'abc',saved:mode!=='save_failed'}));
          if(mode!=='no_done')push('[DONE]');
          pipe.close();
          if(mode==='late_ack')await new Promise(r=>setTimeout(r,180));
          return Response.json({ok:mode!=='other_device' && mode!=='finished'});
        }
        return old(url,opts);
      };
      if(mode==='reattach')maybeAttachLive('s');else send('写代码',[]);
    }""",
        mode,
    )
    p.fill("#input", text)
    expect(p.locator("#send")).to_have_text("插嘴" if text else "停止", timeout=1200)
    expect(p.locator("#send")).to_have_attribute("aria-label", "插嘴" if text else "停止")
    expect(p.locator("#send")).to_be_enabled(timeout=1500)
    p.evaluate("document.querySelector('#send').click();document.querySelector('#send').click()")
    p.wait_for_function("!sendEl.disabled" if mode == "offline" else "!busy", timeout=3000)
    sent = mode in ("interrupt", "late_ack", "reattach")
    expected = [] if mode == "reattach" else [{"session_id": "s", "message": "写代码"}]
    expected.append({"session_id": "s", "turn_id": "abc"})
    if sent or mode in ("conflict", "no_new_id"):
        expected.append({"session_id": "s", "message": text, "after_turn_id": "abc"})
    assert p.evaluate("calls") == expected
    expect(p.locator("#input")).to_have_value("" if sent else text)
    expect(p.locator("#input")).to_be_editable()
    if mode != "offline":
        expect(p.locator("#send")).to_have_text("发送")
    if mode == "stop":
        expect(p.locator(".agent .content").last).to_have_text("半句话")
        expect(p.locator(".agent .notice").last).to_contain_text("已停止")
    if mode == "tool_pending":
        expect(p.locator(".tool .tstate").last).to_have_text("已中断")
        expect(p.locator(".tool .tool-result").last).to_contain_text("结果未知")

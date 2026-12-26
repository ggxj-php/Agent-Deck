"""手机聊天页，真实 Chromium。用可控的 SSE 和服务端快照模拟另一台设备。"""

from uuid import UUID

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_memory_ui import browser, deck  # noqa: E402,F401


@pytest.fixture()
def chat(deck):  # noqa: F811
    p, _ = deck
    p.wait_for_load_state("networkidle")
    p.set_default_timeout(3000)
    p.evaluate(
        r"""async () => {
          const old = window.fetch;
          window.calls = [];
          window.state = {items:[], running:false, paused:false, turn_id:''};
          window.historyPage = {history:[{id:10,role:'assistant',text:'上一轮'}]};
          window.live = {};
          window.frame = data => pipe.enqueue(new TextEncoder().encode(
            `id: ${seq++}\ndata: ${typeof data==='string' ? data : JSON.stringify(data)}\n\n`));
          window.endTurn = () => {
            state.running=false;
            frame({type:'message_ids',user_id:11,assistant_id:12,memory_count:2});
            frame('[DONE]'); pipe.close();
          };
          window.stream = turn => new Response(new ReadableStream({start(c) {
            window.pipe=c; window.seq=0;
            frame({type:'message_ids',user_id:11,assistant_id:null});
            frame({type:'content',text:'半句话'});
          }}),{headers:{'X-Turn-Id':turn}});
          let next=1;
          window.fetch = async (url, opts={}) => {
            const {pathname:path, searchParams:q}=new URL(url,location.href);
            const body=opts.body ? JSON.parse(opts.body) : {};
            const method=opts.method || 'GET';
            if (path==='/api/chat') {
              calls.push({path,body});
              if(body.after_turn_id) {
                Object.assign(state,{turn_id:'b',running:false});
                return new Response('data: {"type":"message_ids","user_id":13,"assistant_id":null}\n\ndata: [DONE]\n\n',
                  {headers:{'X-Turn-Id':'b'}});
              }
              Object.assign(state,{running:true,turn_id:'a'});
              return stream('a');
            }
            if (path==='/api/chat/stop') {
              calls.push({path,body});
              state.running=false;
              frame({type:'message_ids',user_id:11,assistant_id:12});
              frame({type:'stopped',turn_id:'a',saved:true});
              frame('[DONE]'); pipe.close();
              return Response.json({ok:true});
            }
            if(path==='/api/chat/live') return Response.json(live);
            if(path==='/api/chat/live/stream') {
              calls.push({path,query:Object.fromEntries(q)});
              if(q.get('turn_id')!=='b') return Response.json({detail:'已换轮'},{status:409});
              return new Response('data: {"type":"content","text":"新轮回答"}\n\n' +
                'data: {"type":"message_ids","user_id":13,"assistant_id":14}\n\ndata: [DONE]\n\n',
                {headers:{'X-Turn-Id':'b'}});
            }
            if(path.endsWith('/messages')) {
              if(q.has('anchor')) return Response.json({oldest_id:4,newest_id:5,has_more:true,
                has_newer:true,history:[4,5].map(id=>({id,role:'assistant',text:'相同文字'}))});
              if(q.get('after')==='5') return Response.json({newest_id:6,
                history:[{id:6,role:'user',text:'下一条'}]});
              if(q.get('before')==='4') return Response.json({oldest_id:3,
                history:[{id:3,role:'user',text:'上一条'}]});
              return Response.json(historyPage);
            }
            if(!path.startsWith('/api/sessions/s/queue')) return old(url,opts);
            if(method==='GET') return Response.json(state);
            calls.push({path,method,body,query:Object.fromEntries(q)});
            if(window.loseAck) { window.loseAck=false; throw Error('断线'); }
            if(window.conflict) {
              state.items=[];
              return Response.json({detail:'已发送，无法撤回'},{status:409});
            }
            if(path.endsWith('/resume')) state.paused=false;
            else if(method==='POST') state.items.push({...body,id:next++,version:1});
            else if(method==='PATCH') Object.assign(state.items[0],body,{version:2});
            else if(method==='DELETE') state.items.shift();
            return Response.json(state);
          };
          await switchSession('s');
        }"""
    )
    return p


def start(chat):
    chat.fill("#input", "先回答")
    chat.click("#send")
    expect(chat.locator("#send")).to_have_text("停止", timeout=1500)


def test_queue_add_edit_and_withdraw(chat):
    start(chat)
    chat.fill("#input", "稍后再讲")
    add = chat.locator("#queue-add")
    expect(add).to_have_text("稍后发送", timeout=1200)
    expect(chat.locator("#send")).to_have_text("插嘴")
    expect(chat.locator("#chat-queue")).to_contain_text("离开页面")
    expect(chat.locator("#chat-queue")).to_contain_text("额度")
    add.evaluate("b=>{b.click(); b.click()}")
    row = chat.locator('[data-queue-id="1"]')
    expect(row).to_contain_text("稍后再讲")
    expect(chat.locator("#input")).to_have_value("")
    expect(chat.locator("#send")).to_have_text("停止")
    row.get_by_text("编辑").click()
    row.locator("textarea").fill("改成这个 <b>不会执行</b>")
    row.get_by_text("保存").click()
    expect(row).to_contain_text("改成这个 <b>不会执行</b>")
    assert chat.evaluate("document.documentElement.scrollWidth <= innerWidth")
    row.get_by_text("撤回").click()
    expect(row).to_have_count(0)
    initial, post, patch, delete = chat.evaluate("calls")
    assert initial["path"] == "/api/chat"
    assert post["method"] == "POST" and post["body"]["turn_id"] == "a"
    assert UUID(post["body"]["request_id"]).version == 4
    assert patch["method"] == "PATCH" and patch["path"].endswith("/queue/1")
    assert patch["body"]["version"] == 1
    assert delete["method"] == "DELETE" and delete["query"] == {"version": "2"}


def test_uncertain_enqueue_retry_and_conflict(chat):
    start(chat)
    chat.fill("#input", "同样的内容")
    chat.evaluate("window.loseAck=true")
    chat.click("#queue-add")
    expect(chat.locator("#chat-queue")).to_contain_text("未确认")
    expect(chat.locator("#input")).to_have_value("同样的内容")
    assert chat.evaluate("calls.length") == 2
    chat.click("#queue-add")
    expect(chat.locator("#input")).to_have_value("")
    chat.fill("#input", "同样的内容")
    chat.click("#queue-add")
    rows = chat.locator("[data-queue-id]")
    expect(rows).to_have_count(2)
    _, lost, retry, second = chat.evaluate("calls")
    assert lost == retry
    assert retry["body"]["request_id"] != second["body"]["request_id"]
    chat.evaluate("window.conflict=true")
    rows.first.get_by_text("撤回").click()
    expect(rows).to_have_count(0)
    expect(chat.locator("#chat-queue")).to_contain_text("已发送")


def test_pause_resume_only_on_request(chat):
    chat.evaluate("""async () => {
        state.items=[{id:7,version:1,message:'别忘了'}];
        state.paused=true; state.running=true; state.reason='上一轮已停止';
        await switchSession('s');
    }""")
    panel = chat.locator("#chat-queue")
    expect(panel).to_contain_text("上一轮已停止", timeout=1200)
    expect(chat.locator('#queue-resume')).to_be_disabled(timeout=800)
    chat.evaluate('async () => {state.running=false; await chatQueue.refresh()}')
    expect(chat.locator('#queue-resume')).to_be_enabled()
    assert chat.evaluate("calls") == []
    panel.get_by_text("恢复发送").click()
    expect(panel).not_to_contain_text("上一轮已停止")
    assert chat.evaluate("calls.map(c=>c.path)") == ["/api/sessions/s/queue/resume"]
    assert chat.evaluate("calls[0].body") == {"id": 7, "version": 1}
    chat.evaluate("switchSession('other')")
    expect(panel).to_be_hidden()
    expect(panel).not_to_contain_text("别忘了")


@pytest.mark.parametrize("action", ["queue-add", "send"])
def test_streaming_quote_and_saved_ids(chat, action):
    start(chat)
    expect(chat.locator('.user[data-message-id="11"]')).to_have_count(1, timeout=1200)
    chat.locator(".agent .cv-more").last.click()
    chat.locator("dialog[open] .cv-quote").click()
    chat.fill("#input", "解释一下")
    chat.click("#" + action)
    expect(chat.locator("#input")).to_have_value("")
    expect(chat.locator("#reply-draft")).to_be_hidden()
    body = chat.evaluate("calls.at(-1).body")
    assert body["quote"] == "半句话" and body["reply_turn_id"] == "a"
    assert body["reply_segment"] == 0
    assert "reply_to" not in body
    if action == "send":
        assert body["after_turn_id"] == "a"
        chat.locator('.user[data-message-id="13"] .cv-reference').click()
        expect(chat.locator('.agent.history-target[data-message-id="12"]')).to_be_visible()
    else:
        assert body["turn_id"] == "a"
        chat.evaluate("endTurn()")
    expect(chat.locator('.agent[data-message-id="12"]')).to_contain_text("半句话")


@pytest.mark.parametrize("action", [".continue-btn", ".ask-option"])
def test_quick_actions_keep_the_unrelated_composer_draft(chat, action):
    start(chat)
    chat.evaluate("""() => {
        frame({type:'cut',reason:'连接中断'});
        frame({type:'await_user',options:['选这个']});
    }""")
    shortcut = chat.locator(action)
    shortcut.click()
    expect(shortcut).to_be_enabled()
    assert chat.evaluate("calls.length") == 1
    chat.evaluate("endTurn()")
    expect(chat.locator("#send")).to_have_text("发送")
    chat.locator(".agent .cv-more").first.click()
    chat.locator("dialog[open] .cv-quote").click()
    chat.fill("#input", "还有别的事情")
    chat.evaluate("pendingFiles.push({id:'other',name:'留给草稿.txt'}); renderAttachBar()")
    shortcut.click()
    body = chat.evaluate("calls.at(-1).body")
    assert body["message"] == ("继续" if action == ".continue-btn" else "我选择：选这个")
    assert "reply_to" not in body and "quote" not in body and "files" not in body
    expect(chat.locator("#reply-draft")).to_contain_text("上一轮")
    expect(chat.locator("#attach-bar")).to_contain_text("留给草稿.txt")
    expect(chat.locator("#input")).to_have_value("还有别的事情")
    expect(chat.locator("#queue-add")).to_be_hidden()
    chat.locator(".attach-remove").click()
    expect(chat.locator("#queue-add")).to_be_visible()


def test_reconnect_uses_old_turn_then_reconciles_new_live_turn(chat):
    start(chat)
    chat.fill("#input", "草稿留着")
    chat.evaluate("""() => {
        historyPage.history.push({id:11,role:'user',text:'先回答'},
          {id:12,role:'assistant',text:'保存好的完整回答'}, {id:13,role:'user',text:'下一轮'});
        Object.assign(state,{turn_id:'b',running:true});
        window.live={running:true,turn_id:'b',user_id:13,message:'下一轮'};
        pipe.error(Error('断线'));
    }""")
    expect(chat.locator('.agent[data-message-id="14"]')).to_contain_text("新轮回答", timeout=2400)
    expect(chat.locator('.user[data-message-id="13"]')).to_have_count(1)
    expect(chat.locator('.agent[data-message-id="12"] .content')).to_have_text("保存好的完整回答")
    expect(chat.locator("#input")).to_have_value("草稿留着")
    initial, reconnect, attach = chat.evaluate("calls")
    assert initial["path"] == "/api/chat"
    assert reconnect["query"] == {"since": "2", "session_id": "s", "turn_id": "a"}
    assert attach["query"] == {"since": "0", "session_id": "s", "turn_id": "b"}


@pytest.mark.parametrize('next_running', [False, True])
def test_queued_turn_finishes_between_history_and_probe(chat, next_running):
    start(chat)
    chat.evaluate("""async nextRunning => {
        historyPage.history.push({id:11,role:'user',text:'先回答'}, {id:12,role:'assistant',text:'第一轮'},
          {id:15,role:'user',text:'下一条'});
        Object.assign(state,{turn_id:'middle',running:true});
        await chatQueue.refresh();
        const original=window.fetch;
        window.fetch = async (url,opts={}) => {
          if(url.startsWith('/api/chat/live?')) {
            historyPage.history.push({id:16,role:'assistant',text:'第二轮刚回复好'});
            if(nextRunning) {
              historyPage.history.push({id:13,role:'user',text:'第三条'});
              window.live={turn_id:'b',running:true,user_id:13,message:'第三条'};
            } else window.live={turn_id:'middle',running:false,user_id:15,assistant_id:16};
            Object.assign(state, live);
            window.fetch=original;
          }
          return original(url,opts);
        };
        endTurn(); state.running=true;
    }""", next_running)
    expect(chat.locator('.agent[data-message-id="16"]')).to_contain_text("第二轮刚回复好", timeout=1800)
    if next_running:
        expect(chat.locator('.agent[data-message-id="14"]')).to_contain_text("新轮回答")
    assert chat.evaluate("calls.length") == 1 + int(next_running)


@pytest.mark.parametrize('user_saved', [True, False])
def test_initial_probe_detects_a_queued_turn_after_the_history_snapshot(chat, user_saved):
    chat.evaluate("""async userSaved => {
        historyPage.history.push({id:11,role:'user',text:'第二轮'});
        const original=window.fetch;
        window.fetch=async (url,opts) => {
          if(url.startsWith('/api/chat/live?')) {
            if(!window.live.turn_id) {
              historyPage.history.push({id:12,role:'assistant',text:'刚刚落库'});
              if(userSaved) historyPage.history.push({id:13,role:'user',text:'第三轮'});
              window.live={turn_id:'b',running:true,user_id:userSaved?13:null,message:userSaved?'第三轮':''};
            }
          } else if(url.startsWith('/api/chat/live/stream?')) {
            if(!userSaved) historyPage.history.push({id:13,role:'user',text:'第三轮'});
            historyPage.history.push({id:14,role:'assistant',text:'新轮回答'});
            Object.assign(live,{running:false,user_id:13,assistant_id:14});
            window.fetch=original;
          }
          return original(url,opts);
        };
        await switchSession('s');
    }""", user_saved)
    expect(chat.locator('.agent[data-message-id="14"]')).to_contain_text('新轮回答')
    expect(chat.locator('.agent[data-message-id="12"]')).to_contain_text('刚刚落库', timeout=1000)
    expect(chat.locator('.user[data-message-id="13"]')).to_have_count(1)


def test_replaying_a_partially_saved_answer_does_not_duplicate_the_first_segment(chat):
    chat.evaluate("""async () => {
        historyPage.history.push({id:11,role:'user',text:'问题'}, {id:12,role:'assistant',text:'半句话'});
        window.live={turn_id:'a',running:true,user_id:11,message:'问题'};
        const original=window.fetch;
        window.fetch=async (url,opts)=>{
          if(url.startsWith('/api/chat/live/stream?')) return stream('a');
          return original(url,opts);
        };
        await switchSession('s');
    }""")
    expect(chat.locator('.agent .content').last).to_have_text('半句话')
    chat.evaluate("""() => {
        frame({type:'tool_start',name:'read_file',arguments:'{}'});
        frame({type:'content',text:'另一段'});
    }""")
    expect(chat.locator('.agent .content').last).to_have_text('另一段')
    expect(chat.locator('.agent')).to_have_count(2, timeout=1000)  # 上一轮 + 接回的这一轮
    chat.evaluate("""() => {
        frame({type:'message_ids',user_id:11,assistant_id:13,assistant_ids:[12,13]});
        frame('[DONE]'); pipe.close();
    }""")
    expect(chat.locator('.agent[data-message-id="13"]')).to_contain_text('另一段')
    expect(chat.locator('.agent .content', has_text='半句话')).to_have_count(1)
    assert chat.evaluate('messageById(12) === messageById(13)')


def test_reattached_stream_times_out_and_resumes_with_its_own_offset(chat):
    chat.evaluate("""async () => {
        const original=window.fetch;
        window.fetch=async (url,opts={})=>{
          if(url.startsWith('/api/chat/live/stream?')) {
            window.fetch=original;
            window.signal=opts.signal;
            return new Response(new ReadableStream({start(c){
              c.enqueue(new TextEncoder().encode('id: 0\\ndata: {"type":"content","text":"开头"}\\n\\n'));
              opts.signal?.addEventListener('abort',()=>c.error(Error('静默超时')));
            }}),{headers:{'X-Turn-Id':'b'}});
          }
          return original(url,opts);
        };
        const schedule=window.setInterval;
        window.setInterval=(fn,ms,...args)=>{
          if(ms===3000)window.checkTimeout=fn;
          return schedule(fn,ms,...args);
        };
        window.live={running:true,turn_id:'b',user_id:13,message:'新问题'};
        await switchSession('s');
    }""")
    expect(chat.locator('.agent .content').last).to_have_text('开头')
    assert chat.evaluate("!!window.signal && !!window.checkTimeout")
    chat.evaluate("""() => {
        const now=Date.now; Date.now=()=>now()+200000;
        checkTimeout(); Date.now=now;
    }""")
    expect(chat.locator('.agent[data-message-id="14"]')).to_contain_text("开头新轮回答")
    assert chat.evaluate('calls[0].query') == {"since": "1", "session_id": "s", "turn_id": "b"}


def test_only_the_last_unanswered_question_restores_its_buttons(chat):
    chat.evaluate("""async () => {
        const question = {role:'assistant',text:'选一个',await_user:{question:'选一个',options:['苹果']}};
        historyPage.history=[{...question,id:9},{role:'user',text:'答完',id:10},{...question,id:11}];
        await switchSession('s');
    }""")
    expect(chat.locator('.ask-option')).to_have_count(1, timeout=1200)
    expect(chat.locator('[data-message-id="9"]')).to_contain_text('选一个')
    expect(chat.locator('[data-message-id="11"] .ask-option')).to_have_text('苹果')
    chat.locator('.ask-option').click()
    assert chat.evaluate('calls.at(-1).body.message') == '我选择：苹果'


@pytest.mark.parametrize('boundary', [
    {'type': 'tool_start', 'name': 'read_file', 'arguments': '{}'},
    {'type': 'tool_start', 'name': 'send_sticker'},
    {'type': 'answer_break'},
])
def test_turn_segments_keep_their_individual_ids_and_quotes(chat, boundary):
    start(chat)
    chat.locator('.agent .cv-more').last.click()
    chat.locator('dialog[open] .cv-quote').click()
    chat.evaluate("""boundary => {
        frame(boundary); frame({type:'content',text:'最后一段'});
        frame({type:'message_ids',assistant_id:13,assistant_ids:[12,13],memory_count:2});
        state.running=false; frame('[DONE]'); pipe.close();
    }""", boundary)
    row = chat.locator('.agent[data-message-id="13"]')
    expect(row).to_contain_text('最后一段')
    expect(row).to_contain_text('半句话')
    expect(row.locator('.cv-more')).to_have_count(1)
    expect(row.locator('.cv-trace')).to_have_text('本次带入了 2 条记忆')
    assert chat.evaluate('messageById(12) === messageById(13)')
    assert chat.evaluate('replyDraft().fields.reply_to') == 12
    chat.locator('.agent[data-message-id="13"] .cv-more').click()
    chat.locator('dialog[open] .cv-quote').click()
    expect(chat.locator('#reply-draft')).to_contain_text('最后一段')
    expect(chat.locator('#reply-draft')).not_to_contain_text('半句话')
    assert chat.evaluate('replyDraft().fields.reply_to') == 13


def test_identical_segments_keep_the_newer_reference_while_enqueue_is_pending(chat):
    start(chat)
    chat.evaluate("""() => {
        frame({type:'answer_break'}); frame({type:'content',text:'半句话'});
        const original=window.fetch;
        window.fetch=async (url,opts)=>{
          if(url.endsWith('/queue') && opts?.method==='POST') {
            await new Promise(resolve=>window.releaseAdd=resolve);
          }
          return original(url,opts);
        };
    }""")
    current = chat.locator('.agent').last
    expect(current.locator('.content')).to_have_count(2)
    expect(chat.locator('.agent .cv-more')).to_have_count(2)
    chat.locator('.agent .cv-more').last.click()
    chat.locator('dialog[open] .cv-quote').click()
    chat.fill('#input', '引用第二段')
    chat.click('#queue-add')
    current.locator('.content').first.dispatch_event('pointerdown', {'pointerType': 'touch'})
    chat.locator('dialog[open] .cv-quote').click()
    chat.evaluate("""() => {
        frame({type:'message_ids',user_id:11,assistant_id:13,assistant_ids:[12,13]});
        state.running=false; frame('[DONE]'); pipe.close();
    }""")
    expect(chat.locator('.agent[data-message-id="13"]')).to_have_count(1)
    chat.evaluate('releaseAdd()')
    expect(chat.locator('#queue-items')).to_contain_text('引用第二段')
    assert chat.evaluate('calls.at(-1).body.reply_segment') == 1
    assert chat.evaluate('replyDraft().fields.reply_to') == 12


def test_history_reference_excludes_nested_image_and_attachment_summaries(chat):
    chat.evaluate(r"""async () => {
        historyPage.history=[{id:9,role:'user',text:'这是正文\n\n' +
          '[图片 #abc123 uploads/a.jpg：[状态] 摘要]\n' +
          '[附件 #def456 uploads/b.pdf（附件.pdf，32KB）：[状态] 摘要]'}];
        await switchSession('s');
    }""")
    row = chat.locator('.user[data-message-id="9"]')
    expect(row.locator('.sent-file-name')).to_have_text('附件.pdf')
    expect(row.locator('img[src="/api/uploads/abc123"]')).to_have_count(1)
    expect(row).not_to_contain_text('摘要')
    row.locator('.cv-more').click()
    chat.locator('dialog[open] .cv-quote').click()
    assert chat.evaluate('replyDraft().preview.text') == '这是正文'


def test_sending_from_history_keeps_the_attachment_until_the_request(chat):
    chat.evaluate("""async () => {
        await switchSession('s',5);
        pendingFiles.push({id:'abc123',name:'原文.txt'});
        renderAttachBar();
    }""")
    chat.fill('#input', '阅读原文')
    chat.click('#send')
    expect(chat.locator('[data-message-id="10"]')).to_be_visible()
    chat.wait_for_function('() => calls.length === 1')
    assert chat.evaluate('calls[0].body.files') == [{'id': 'abc123'}]
    expect(chat.locator('#attach-bar')).to_be_hidden()
    chat.evaluate('endTurn()')


@pytest.mark.parametrize('change', ['upload', 'remove', 'quote'])
def test_sending_from_history_requires_an_unchanged_draft(chat, change):
    chat.evaluate("""async () => {
        await switchSession('s',5);
        pendingImages.push('data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==');
        renderAttachBar();
        const original=window.fetch;
        window.fetch=async (url,opts)=>{
          if(url.includes('/messages?')) await new Promise(resolve=>window.resumePage=resolve);
          return original(url,opts);
        };
    }""")
    chat.fill('#input','草稿')
    chat.click('#send')
    if change == 'upload':
        chat.evaluate("pendingFiles.push({id:'later',name:'补充.txt'}); renderAttachBar()")
    elif change == 'remove':
        chat.locator('.attach-remove').click()
    else:
        chat.locator('.agent .cv-more').last.click()
        chat.locator('dialog[open] .cv-quote').click()
    chat.evaluate('resumePage()')
    expect(chat.locator('[data-message-id="10"]')).to_be_visible()
    assert chat.evaluate('calls') == []
    expect(chat.locator('#input')).to_have_value('草稿')
    if change == 'quote':
        expect(chat.locator('#reply-draft')).to_contain_text('相同文字')
    elif change == 'upload':
        expect(chat.locator('#attach-bar')).to_contain_text('补充.txt')


def test_late_create_does_not_replace_another_session(chat):
    chat.evaluate("""async () => {
        const original=window.fetch;
        window.fetch=async (url,opts)=>{
          if(url==='/api/sessions' && opts?.method==='POST') {
            await new Promise(resolve=>window.finishCreate=resolve);
            return Response.json({session:{id:'created'}});
          }
          return original(url,opts);
        };
        document.getElementById('new-chat').click();
        await switchSession('s');
        finishCreate();
    }""")
    chat.fill('#input','要发到刚选的对话')
    chat.click('#send')
    assert chat.evaluate('calls.at(-1).body.session_id') == 's'


@pytest.mark.parametrize('on_save', [False, True])
def test_withdrawn_row_keeps_unsaved_edit_for_copying(chat, on_save):
    chat.evaluate("""async () => {
        state.items=[{id:1,message:'原来的文字',version:1}];
        await chatQueue.refresh();
    }""")
    chat.get_by_text('编辑', exact=True).click()
    chat.locator('#queue-items textarea').fill('更改不能丢')
    chat.fill('#input', '发送框原有草稿')
    if on_save:
        chat.evaluate('window.conflict=true')
        chat.get_by_text('保存', exact=True).click()
    else:
        chat.evaluate('state.items=[]; chatQueue.refresh()')
    expect(chat.locator('#queue-items [data-queue-id]')).to_have_count(0)
    expect(chat.locator('#chat-queue textarea[readonly]')).to_have_value('更改不能丢',timeout=900)
    expect(chat.locator('#input')).to_have_value('发送框原有草稿')


def test_anchor_and_page_both_directions_by_id(chat):
    chat.evaluate("switchSession('s', 5)")
    expect(chat.locator('.history-target[data-message-id="5"]')).to_be_visible(timeout=1300)
    chat.get_by_text("加载更早").click()
    chat.get_by_text("加载更新").click()
    rows = chat.locator("#messages .msg")
    expect(rows).to_have_count(4)
    assert rows.evaluate_all("xs=>xs.map(x=>x.dataset.messageId)") == ["3", "4", "5", "6"]

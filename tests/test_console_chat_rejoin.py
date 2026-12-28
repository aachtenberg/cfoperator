"""A chat page that opens while a turn is running shows it live (CFOP-889).

The Ask panel is the chat page in a frame, and its "full page" control is a
link to ``/console``. Following it throws the frame's document away and loads
the chat page again. That page found its session and drew the stored rows,
and that was all: the turn in flight was known only to the page that started
it, so the full page sat on the question and a few tool rows until the
operator refreshed after the answer had been written. A reload did the same,
and so did every rail click with the panel open.

Now the session route names the turn still running against a transcript, the
worker marks each row it writes with its turn, and the page joins: the stored
rows except that turn's own, then the turn's events from the first one.

Two halves, as in ``test_console_chat_transcript.py``: the routes over a
recording knowledge base, and the page's own script under node.
"""

from repo_paths import REPO_ROOT
import json
import os
import shutil
import subprocess
import threading
import time

import pytest

from test_console_chat_transcript import RecordingKB, _post, _until_done, _wait_for

PAGE = REPO_ROOT / "ui" / "index.html"

SESSION = 21


class TranscriptKB(RecordingKB):
    """RecordingKB that can also be read back, the way the session route
    reads it. ``before_read`` runs after the rows are copied and before they
    are returned: the gap in which the real database read is in flight."""

    def __init__(self):
        super().__init__()
        self.before_read = None
        self.before_write = None

    def append_chat_message(self, session_id, role, content, backend="", model="", extra=None):
        if self.before_write is not None:
            self.before_write(role)
        return super().append_chat_message(session_id, role, content, backend, model, extra)

    def get_chat_session(self, session_id):
        rows = [dict(m) for m in self.messages if m["session_id"] == session_id]
        if self.before_read is not None:
            self.before_read()
        return {"id": session_id, "title": "t", "messages": rows,
                "message_count": len(rows), "llm": None}


def _server(operator):
    """``test_console_chat_transcript._client``, keeping the server: these
    tests look at the turn the route holds in memory."""
    from flask import Flask

    from web_auth import install_auth
    from web_server import WebServer

    server = WebServer.__new__(WebServer)
    server.operator = operator
    server.host, server.port = "localhost", 0
    server.app = Flask(__name__)
    server._chat_sessions = {}
    server._sessions_lock = threading.Lock()
    server.auth_store = None
    server._setup_routes()

    names = ("CFOP_AUTH_DISABLED", "CFOP_SESSION_SECRET", "CFOP_UI_USERNAME",
             "CFOP_UI_PASSWORD_HASH", "CFOP_API_TOKEN")
    prior = {k: os.environ.get(k) for k in names}
    os.environ["CFOP_AUTH_DISABLED"] = "1"
    os.environ["CFOP_SESSION_SECRET"] = "test-session-secret"
    for name in names[2:]:
        os.environ[name] = ""
    try:
        install_auth(server.app, ui_dir="ui", store=None)
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return server, server.app.test_client()


def _operator(kb, stream):
    from unittest.mock import MagicMock

    operator = MagicMock()
    operator.kb = kb
    operator.handle_chat_message_stream.side_effect = stream
    return operator


CALL = {"event": "tool_call", "data": {"tool": "ssh_exec", "args": {"command": "uptime"}}}
RESULT = {"event": "tool_result", "data": {"tool": "ssh_exec", "result": "load average: 0.10"}}
DONE = {"event": "done", "data": {"response": "Load is fine.", "backend": "ollama", "model": "gemma4:26b"}}


def _gated(gate, before=(CALL,), after=(RESULT, DONE)):
    """A turn that runs its first events, then waits to be let go."""
    def stream(*args, **kwargs):
        for evt in before:
            yield evt
        assert gate.wait(5), "the test never released the turn"
        for evt in after:
            yield evt
    return stream


def _whole(*events):
    """A turn that runs straight through. A generator, as the agent's is:
    the worker closes its stream when it is finished with it."""
    def stream(*args, **kwargs):
        yield from events
    return stream


def _active(client, session_id=SESSION):
    resp = client.get(f"/api/chat-sessions/{session_id}")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert "active_chat_id" in body, "the session route does not say whether a turn is running"
    return body["active_chat_id"]


def _settled(server, chat_id):
    with server._sessions_lock:
        return server._chat_sessions[chat_id].get("settled_at") is not None


def _events(client, chat_id):
    return client.get(f"/api/chat/events/{chat_id}")


# --------------------------------------------------------------------------
# the routes
# --------------------------------------------------------------------------

def test_the_session_names_its_running_turn_and_stops_when_it_has_ended():
    """What the page that just loaded needs: which turn to join. Another
    session's page is told nothing, and so is this one once the turn is
    over, when the transcript is the whole story."""
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    try:
        chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
        _wait_for(lambda: any(m["role"] == "tool_call" for m in kb.messages), "the turn never started")

        assert _active(client) == chat_id
        assert _active(client, SESSION + 1) is None, "a turn was offered to another session's page"
    finally:
        gate.set()
    _until_done(client, chat_id)
    _wait_for(lambda: _settled(server, chat_id), "the turn never settled")
    assert _active(client) is None, "a finished turn is still offered as running"


def test_a_turn_with_no_session_is_nobodys_to_join():
    """The MCP server and other callers chat without a transcript. Their
    turn must not surface on a page, whatever session that page shows."""
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    try:
        chat_id = _post(client, {"message": "hi"})
        _wait_for(lambda: len(server._chat_sessions[chat_id]["events"]) == 1, "the turn never started")
        assert _active(client) is None
    finally:
        gate.set()


def test_the_turn_is_running_until_its_last_row_is_written():
    """The final event is appended under the lock and its row is written
    after, outside it. Between the two the events say done and the
    transcript has no answer. A page loading there must still be given the
    turn to join, or it gets neither: nothing running, and no answer."""
    kb = TranscriptKB()
    writing, release = threading.Event(), threading.Event()

    def hold_the_answer(role):
        if role == "assistant":
            writing.set()
            assert release.wait(5), "the test never released the write"

    kb.before_write = hold_the_answer
    server, client = _server(_operator(kb, _whole(CALL, RESULT, DONE)))
    try:
        chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
        assert writing.wait(5), "the answer was never written"
        assert client.get(f"/api/chat/events/{chat_id}").get_json()["done"] is True
        assert not any(m["role"] == "assistant" for m in kb.messages)

        assert _active(client) == chat_id, (
            "the turn is done but its answer is not in the transcript yet, "
            "and the page was told nothing is running")
    finally:
        release.set()
    _wait_for(lambda: _settled(server, chat_id), "the turn never settled")
    assert _active(client) is None
    assert kb.messages[-1]["content"] == "Load is fine."


def test_the_turn_is_looked_up_before_the_transcript_is_read():
    """The two reads cannot happen at one instant. Here the turn finishes
    while the transcript read is in flight, so the rows that come back have
    no answer. Asked in this order the page is given the turn and draws the
    answer from its events. Asked the other way round it would be told
    nothing is running, next to those same rows."""
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
    _wait_for(lambda: any(m["role"] == "tool_call" for m in kb.messages), "the turn never started")

    def finish_the_turn():
        kb.before_read = None
        gate.set()
        _wait_for(lambda: _settled(server, chat_id), "the turn never settled")

    kb.before_read = finish_the_turn
    try:
        body = client.get(f"/api/chat-sessions/{SESSION}").get_json()
    finally:
        gate.set()
    assert not any(m["role"] == "assistant" for m in body["messages"]), "the read was not mid-turn"
    assert body["active_chat_id"] == chat_id


def test_a_turn_that_begins_while_the_transcript_is_read_is_named():
    """The other side of the same read. The question is stored, the read
    starts with no turn running, and /api/chat registers the turn before the
    read is back. Asked only before the read, the answer is "nothing
    running" beside an unanswered question."""
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    kb.append_chat_message(SESSION, "user", "what is the load?")
    started = []

    def start_the_turn():
        kb.before_read = None
        # From its own thread, as a second request is: this one is inside
        # the session route.
        asker = threading.Thread(target=lambda: started.append(
            _post(client, {"message": "what is the load?", "session_id": SESSION})))
        asker.start()
        asker.join(5)

    kb.before_read = start_the_turn
    try:
        body = client.get(f"/api/chat-sessions/{SESSION}").get_json()
        assert len(started) == 1, "the turn was not started during the read"
        assert [m["role"] for m in body["messages"]][:1] == ["user"]
        assert body["active_chat_id"] == started[0]
    finally:
        gate.set()


def test_a_stopped_turn_is_not_offered_again():
    """The worker sees a Stop at its next event, which can be a whole model
    call away. Until then the turn is not done and not settled, and the
    operator has already ended it: the next page they open (the panel
    follows them to it) must not show it running again."""
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    try:
        chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
        _wait_for(lambda: any(m["role"] == "tool_call" for m in kb.messages), "the turn never started")
        assert _active(client) == chat_id

        assert client.post(f"/api/chat/{chat_id}/stop").get_json() == {"status": "stopping"}
        assert not _settled(server, chat_id), "the worker is still inside its call; the test is not mid-stop"
        assert _active(client) is None, "a turn the operator stopped is offered as running"
    finally:
        gate.set()


def test_two_turns_on_one_session_offer_the_newer():
    kb, gate = TranscriptKB(), threading.Event()
    server, client = _server(_operator(kb, _gated(gate)))
    try:
        first = _post(client, {"message": "one", "session_id": SESSION})
        time.sleep(0.02)
        second = _post(client, {"message": "two", "session_id": SESSION})
        assert first != second
        assert _active(client) == second
    finally:
        gate.set()


def test_a_long_turn_is_still_there_for_the_second_page_watching_it():
    """Two pages can watch one turn now. A finished turn used to be deleted
    by the first poll that saw its end more than five minutes after it
    STARTED, so for a long turn the second page asked for the last events
    and got a 404, which the page reports as the agent having restarted."""
    kb = TranscriptKB()
    server, client = _server(_operator(kb, _whole(CALL, RESULT, DONE)))
    chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
    _wait_for(lambda: _settled(server, chat_id), "the turn never settled")
    with server._sessions_lock:
        server._chat_sessions[chat_id]["created"] -= 3600   # an hour-long turn

    first, second = _events(client, chat_id), _events(client, chat_id)
    assert first.status_code == 200 and first.get_json()["done"] is True
    assert second.status_code == 200, "the first page to see the end deleted the turn from under the second"
    assert [e["event"] for e in second.get_json()["events"]] == ["tool_call", "tool_result", "done"]


def test_finished_turns_leave_when_a_later_one_starts():
    """Five minutes after the worker finished, not after the turn started,
    and never a turn that is still running, however old. Removal used to
    ride on a poll that, for any turn shorter than five minutes, never
    came: nothing was ever removed."""
    kb, gate = TranscriptKB(), threading.Event()
    streams = [_whole(DONE), _whole(DONE), _gated(gate), _whole(DONE)]
    server, client = _server(_operator(kb, lambda *a, **k: streams.pop(0)(*a, **k)))
    try:
        old = _post(client, {"message": "one", "session_id": SESSION})
        recent = _post(client, {"message": "two", "session_id": SESSION})
        _wait_for(lambda: _settled(server, old) and _settled(server, recent), "the turns never settled")
        running = _post(client, {"message": "three", "session_id": SESSION})
        with server._sessions_lock:
            server._chat_sessions[old]["settled_at"] -= 400
            server._chat_sessions[running]["created"] -= 3600

        _post(client, {"message": "four"})

        assert _events(client, old).status_code == 404, "a turn that ended long ago is still held"
        assert _events(client, recent).status_code == 200, "a turn that just ended was dropped"
        assert _events(client, running).status_code == 200, "a running turn was dropped for its age"
    finally:
        gate.set()


def test_every_row_the_worker_writes_names_its_turn():
    """How the page tells the running turn's rows from the rest of the
    transcript. Every kind of row, or the one that is missed is drawn twice:
    once from the transcript and once from the events."""
    kb = TranscriptKB()
    turn = _whole(
        CALL, RESULT,
        {"event": "confirm", "data": {"id": "q1", "host": "pi5", "command": "sudo reboot", "reason": "r"}},
        {"event": "confirm_result", "data": {"id": "q1", "decision": "declined", "by": "admin"}},
        DONE,
    )
    server, client = _server(_operator(kb, turn))
    chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
    _wait_for(lambda: _settled(server, chat_id), "the turn never settled")
    assert [m["role"] for m in kb.messages] == [
        "tool_call", "tool_result", "tool_call", "tool_result", "assistant"]
    assert [m.get("chat_id") for m in kb.messages] == [chat_id] * 5

    for ending in ({"event": "error", "data": {"error": "the model refused"}},
                   {"event": "done", "data": {"response": "", "stopped": True}}):
        kb = TranscriptKB()
        server, client = _server(_operator(kb, _whole(ending)))
        chat_id = _post(client, {"message": "what is the load?", "session_id": SESSION})
        _wait_for(lambda: _settled(server, chat_id), "the turn never settled")
        assert [m.get("chat_id") for m in kb.messages] == [chat_id], kb.messages


def test_a_row_written_without_a_turn_carries_no_turn():
    """Absent, not empty: a row is only ever compared against a real id."""
    from web_server import persist_chat_event

    kb = RecordingKB()
    for evt in (CALL, RESULT, DONE, {"event": "error", "data": {"error": "x"}}):
        persist_chat_event(kb, SESSION, evt)
    assert len(kb.messages) == 4
    assert not any("chat_id" in m for m in kb.messages)


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------

_PAGE = r"""
const fs=require('fs'), vm=require('vm');
const html=fs.readFileSync(process.argv[2],'utf8');
const src=html.match(/<script>([\s\S]*?)<\/script>/)[1];
const mode=process.argv[3];

// A small DOM that keeps what was appended, so a row drawn twice is two
// nodes. innerHTML is parsed for its tags, classes and ids only.
function El(tag){
  this.tag=tag||'div'; this.className=''; this.id=''; this._html=''; this.textContent='';
  this.value=''; this.rows=1; this.children=[]; this.style={}; this.dataset={};
  this.parentElement=null; this.disabled=false; this.hidden=false; this.on={};
  this.scrollTop=0; this.scrollHeight=0; this.title='';
  const self=this, extra=new Set();
  this.classList={
    add(c){ extra.add(c); }, remove(c){ extra.delete(c); },
    contains(c){ return extra.has(c) || self.className.split(/\s+/).indexOf(c)>=0; },
    toggle(c){ if (extra.has(c)) extra.delete(c); else extra.add(c); }
  };
}
El.prototype.appendChild=function(n){ n.parentElement=this; this.children.push(n); return n; };
El.prototype.addEventListener=function(t,f){ this.on[t]=f; };
El.prototype.removeEventListener=function(){};
El.prototype.setAttribute=function(){};
El.prototype.removeAttribute=function(){};
El.prototype.getAttribute=function(){ return null; };
El.prototype.closest=function(){ return null; };
El.prototype.focus=function(){};
El.prototype.blur=function(){};
El.prototype.select=function(){};
El.prototype.remove=function(){};
El.prototype.scrollIntoView=function(){};
El.prototype.insertBefore=function(){};
El.prototype.querySelectorAll=function(sel){
  const out=[], byClass=sel[0]==='.', want=byClass?sel.slice(1):sel.toLowerCase();
  (function walk(node){
    for (const ch of node.children){
      if (byClass ? ch.classList.contains(want) : ch.tag===want) out.push(ch);
      walk(ch);
    }
  })(this);
  return out;
};
El.prototype.querySelector=function(sel){ return this.querySelectorAll(sel)[0]||null; };
const VOID={br:1,hr:1,img:1,input:1};
Object.defineProperty(El.prototype,'innerHTML',{
  get(){ return this._html; },
  set(v){
    this._html=String(v);
    this.children=[];
    const stack=[this];
    const re=/<(\/)?([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>/g;
    let m;
    while ((m=re.exec(this._html))){
      const tag=m[2].toLowerCase();
      if (m[1]){ if (stack.length>1) stack.pop(); continue; }
      const node=new El(tag);
      const cls=m[3].match(/class="([^"]*)"/), id=m[3].match(/\bid="([^"]*)"/);
      node.className=cls?cls[1]:''; node.id=id?id[1]:'';
      stack[stack.length-1].appendChild(node);
      if (!VOID[tag] && !/\/\s*$/.test(m[3])) stack.push(node);
    }
  }
});

const els={};
const byId=id=>(els[id]=els[id]||new El());
const container=byId('chat-container');
function find(node, id){
  for (const ch of node.children){
    if (ch.id===id) return ch;
    const deeper=find(ch, id);
    if (deeper) return deeper;
  }
  return null;
}
const doc={
  readyState:'complete', documentElement:new El(), body:new El(),
  addEventListener(){}, removeEventListener(){},
  createElement:t=>new El(t),
  querySelector(){ return new El(); }, querySelectorAll(){ return []; },
  // A card the page appended is found by its id, as in a browser.
  getElementById:id=>find(container, id) || byId(id)
};

// The turn the page is to join. `available` is how far it has got.
const CALL={event:'tool_call', data:{tool:'ssh_exec', args:{command:'uptime'}, iteration:1, max:8}};
const RESULT={event:'tool_result', data:{tool:'ssh_exec', result:'load average: 0.10'}};
const DONE={event:'done', data:{response:'Load is fine.', backend:'ollama', model:'gemma4:26b'}};
const QUESTION={event:'confirm', data:{id:'q1', host:'pi5', tool:'ssh_exec',
  command:'sudo systemctl restart chrony', reason:'clock drift', timeout_s:300}};
let EVENTS=[CALL, RESULT, DONE], available=2;
if (mode==='stopped'){ EVENTS=[CALL, {event:'done', data:{response:'', stopped:true}}]; available=2; }
if (mode==='confirm'){ EVENTS=[QUESTION]; available=1; }

// Session 7 as the server would answer it mid-turn. The first turn is
// finished and its rows carry their own (old) turn id; the second turn's
// rows so far carry c0ffee.
const SENDING_MODES=['sendswitch','sendredraw','sendredrawlock','sendredrawfail','sendredrawrefused','sendswitchrefused','rereadleft','staleread','staleread2'];
const running = mode!=='idle' && SENDING_MODES.indexOf(mode)<0;
const session7={
  id:7, llm:null, active_chat_id: running ? 'c0ffee' : null,
  messages:[
    {role:'user', content:'how full is the disk?'},
    {role:'tool_call', tool:'ssh_exec', args:{command:'df -h'}, chat_id:'deadbeef'},
    {role:'tool_result', tool:'ssh_exec', result:'/dev/sda1 40%', chat_id:'deadbeef'},
    {role:'assistant', content:'Older answer.', backend:'ollama', model:'gemma4:26b', chat_id:'deadbeef'},
    {role:'user', content:'what is the load?'},
    {role:'tool_call', tool:'ssh_exec', args:{command:'uptime'}, chat_id:'c0ffee'},
    {role:'tool_result', tool:'ssh_exec', result:'load average: 0.10', chat_id:'c0ffee'}
  ].concat(mode==='confirm' ? [{role:'tool_call', tool:'confirm',
      args:{host:'pi5', command:'sudo systemctl restart chrony', reason:'clock drift'}, chat_id:'c0ffee'}] : [])
};
const session8={id:8, llm:null, active_chat_id:null, messages:[
  {role:'user', content:'another conversation'},
  {role:'assistant', content:'Another answer.', backend:'ollama', model:'gemma4:26b'}]};

const out={cursors:[], posts:[], atFirstPoll:null, sessionReads:0};
const timers=[];
let heldChat=null, heldPoll=null, heldBody=null, heldRead=null;
// Which read of session 7 is kept on the wire until the test delivers it.
// It carries what the server knew when it was asked, not when it lands.
const HOLD_READ={staleread:1, staleread2:1, rereadleft:3, sendredrawlock:3}[mode]||0;
const ok=body=>Promise.resolve({ok:true, status:200, json:()=>Promise.resolve(JSON.parse(JSON.stringify(body)))});
function fetch(url, opts){
  url=String(url); opts=opts||{};
  const method=(opts.method||'GET').toUpperCase();
  let m;
  if (method==='GET' && url==='/api/chat-sessions/7'){
    out.sessionReads++;
    if (mode==='sendredrawfail' && out.sessionReads===3){
      // The page's own catch-up read, and the session route is failing.
      return Promise.resolve({ok:false, status:500, json:()=>Promise.resolve({error:'db down'})});
    }
    if (out.sessionReads===HOLD_READ){
      const asOfNow=JSON.parse(JSON.stringify(session7));
      return new Promise(resolve=>{ heldRead=()=>resolve({ok:true, status:200,
        json:()=>Promise.resolve(asOfNow)}); });
    }
    return ok(session7);
  }
  if (method==='GET' && url==='/api/chat-sessions/8') return ok(session8);
  if (method==='GET' && url.indexOf('/api/chat-sessions?')===0) return ok({sessions:[]});
  if ((m=url.match(/^\/api\/chat\/events\/([0-9a-f]+)\?cursor=(\d+)$/))){
    const cursor=Number(m[2]);
    out.cursors.push(m[1]+':'+cursor);
    if (out.atFirstPoll===null){
      out.atFirstPoll={inFlight:vm.runInContext('inFlightChatId', box),
        stop:byId('send-button').classList.contains('stop'),
        thinking:byId('thinking').classList.contains('active')};
    }
    const reply={events:EVENTS.slice(cursor, available), cursor:available, done:available===EVENTS.length};
    const body=()=>Promise.resolve(JSON.parse(JSON.stringify(reply)));
    if (mode==='midretry' && out.cursors.length<=5) return Promise.reject(new Error('ECONNREFUSED'));
    if (mode==='midretry' && out.cursors.length===6){
      // The sixth try of the first loop: one more failure is its last.
      return new Promise((resolve, reject)=>{ heldPoll=()=>reject(new Error('ECONNREFUSED')); });
    }
    if (mode==='midflight' && out.cursors.length===1){
      // The first poll's answer is on the wire until the test delivers it.
      return new Promise(resolve=>{ heldPoll=()=>resolve({ok:true, status:200, json:body}); });
    }
    if (mode==='midflight404' && out.cursors.length===1){
      // The same, and what arrives is the server no longer knowing the turn.
      return new Promise(resolve=>{ heldPoll=()=>resolve({ok:false, status:404,
        json:()=>Promise.resolve({error:'Unknown chat_id'})}); });
    }
    if (mode==='midbody' && out.cursors.length===1){
      // The headers are in; the body is still being read.
      return Promise.resolve({ok:true, status:200,
        json:()=>new Promise(resolve=>{ heldBody=()=>resolve(JSON.parse(JSON.stringify(reply))); })});
    }
    return ok(reply);
  }
  if (method==='POST'){
    out.posts.push({url, body:opts.body?JSON.parse(opts.body):null});
    if (url==='/api/chat-sessions') return ok({id:9, llm:null});
    if (url==='/api/chat'){
      // Held until the test lets it go: the window in which the page can
      // draw a session while the POST is out. From then on the server
      // knows the turn, and session 7 names it.
      // The redraw in between was answered from a read made before the
      // question's own row was stored, so only now does session 7 hold it.
      const started=()=>{
        if (mode==='sendredrawrefused' || mode==='sendswitchrefused'){
          return {ok:true, status:200, json:()=>Promise.resolve({error:'the agent refused'})};
        }
        if (mode!=='sendswitch'){
          session7.messages.push({role:'user', content:'and the memory?'});
          // staleread2: the server never names the turn (stopped from
          // another view, say), though it is still there to be polled.
          session7.active_chat_id = mode==='staleread2' ? null : 'feed01';
          available = (mode==='staleread' || mode==='staleread2' || mode==='sendredrawlock') ? 2 : EVENTS.length;
        }
        return {ok:true, status:200, json:()=>Promise.resolve({chat_id:'feed01'})};
      };
      if (mode==='staleread' || mode==='staleread2') return Promise.resolve(started());
      return new Promise(resolve=>{ heldChat=()=>resolve(started()); });
    }
    return ok({status:'approved', by:'a'});
  }
  return ok({});
}

const box={
  console:{log(){}, warn(){}, error(){}},
  JSON, Math, Date, Number, String, Array, Object, Boolean, RegExp, Error, Promise,
  URLSearchParams, Set, Map, encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isNaN,
  // Timers are kept, not run: the test decides when a re-poll fires.
  setTimeout:(fn)=>{ timers.push(fn); return timers.length; }, clearTimeout(){},
  setInterval:()=>0, clearInterval(){},
  location:{pathname:'/console', search:'', hash:'', href:'http://cfop/console'},
  history:{replaceState(){}},
  // The saved session: this is the page the full-page link lands on.
  localStorage:{getItem:k=>k==='cfoperator_chat_session'?'7':null, setItem(){}, removeItem(){}},
  document:doc, navigator:{},
  marked:{parse:s=>s, setOptions(){}},
  renderMarkdown:s=>s, escapeHtmlText:s=>s, toast(){},
  CFOP:{me:()=>Promise.resolve({username:'a', role:'admin'})},
  alert(){}, confirm:()=>true, fetch
};
box.window=box; box.globalThis=box; box.self=box;
vm.createContext(box);

const tick=()=>new Promise(r=>setImmediate(r));
async function settle(){ for (let i=0;i<40;i++) await tick(); }
async function fire(){ const due=timers.splice(0); for (const fn of due) fn(); await settle(); }

function count(node, pred){
  let n=0;
  (function walk(x){ for (const ch of x.children){ if (pred(ch)) n++; walk(ch); } })(node);
  return n;
}
const drawn=text=>count(container, n=>n.classList.contains('message') && n._html.indexOf(text)>=0);
function report(){
  out.toolCards=count(container, n=>n.classList.contains('tool-card'));
  out.uptimeCards=count(container, n=>n.classList.contains('tool-card') && n._html.indexOf('uptime')>=0);
  out.answers=drawn('Load is fine.');
  out.older=drawn('Older answer.');
  out.other=drawn('Another answer.');
  out.stopped=drawn('Stopped.');
  out.lost=drawn('ask again');
  out.refused=drawn('the agent refused');
  out.question=drawn('what is the load?');
  out.asked=drawn('and the memory?');
  out.history=vm.runInContext('chatHistory.map(m=>m.role)', box);
  out.inFlight=vm.runInContext('inFlightChatId', box);
  out.busy=vm.runInContext('chatBusy()', box);
  out.session=vm.runInContext('chatSessionId', box);
  out.stop=byId('send-button').classList.contains('stop');
  out.sendDisabled=byId('send-button').disabled;
  out.thinking=byId('thinking').classList.contains('active');
  console.log(JSON.stringify(out));
}

(async()=>{
  vm.runInContext(src, box);       // the page loads, and finds session 7
  await settle();

  if (mode==='join' || mode==='idle' || mode==='stopped'){
    available=EVENTS.length; await fire();
  } else if (mode==='again'){
    // The same session opened a second time while the first join's re-poll
    // is still waiting. Then both waiting re-polls fire.
    box.loadChatSession(7); await settle();
    available=EVENTS.length; await fire();
  } else if (mode==='midflight' || mode==='midflight404' || mode==='midbody'){
    // The same session opened a second time while the first join's poll
    // is still out. Its answer lands after the second join has drawn.
    box.loadChatSession(7); await settle();
    if (heldPoll) heldPoll();
    if (heldBody) heldBody();
    await settle();
    available=EVENTS.length; await fire();
  } else if (mode==='midretry'){
    // The first join's poll fails five times and its sixth try is out
    // when the session is opened again. Then that sixth try fails too.
    for (let i=0;i<5;i++) await fire();
    out.triesBeforeTheSecondJoin=out.cursors.length;
    box.loadChatSession(7); await settle();
    if (heldPoll) heldPoll();
    await settle();
    available=EVENTS.length; await fire();
  } else if (mode==='leave'){
    box.loadChatSession(8); await settle();
    out.afterLeaving={inFlight:vm.runInContext('inFlightChatId', box),
      stop:byId('send-button').classList.contains('stop'),
      thinking:byId('thinking').classList.contains('active')};
    available=EVENTS.length; await fire();
  } else if (mode==='newchat'){
    box.startNewChat(); await settle();
    available=EVENTS.length; await fire();
  } else if (mode==='confirm'){
    const card=container.querySelector('.host-confirm');
    out.cards=count(container, n=>n.classList.contains('host-confirm'));
    out.cardChat=card ? card.dataset.chatId : null;
    const run=card ? card.querySelector('.hc-run') : null;
    if (run && run.on.click) run.on.click({});
    await settle();
  } else if (['sendswitch','sendswitchrefused','sendredraw','sendredrawlock','sendredrawfail','sendredrawrefused','rereadleft'].indexOf(mode)>=0){
    byId('message-input').value='and the memory?';
    box.sendMessage(); await settle();
    // While the POST is out the page draws a session: another one, or the
    // one the question was asked in (which does not name the turn yet).
    box.loadChatSession(mode.indexOf('sendswitch')===0 ? 8 : 7); await settle();
    if (heldChat) heldChat();
    await settle();
    if (mode==='sendredrawlock'){
      // The page's catch-up read is out. A second Enter, now.
      out.watchingWhileCatchingUp=vm.runInContext('inFlightChatId', box);
      byId('message-input').value='a second question';
      box.sendMessage(); await settle();
      out.chatPostsWhileCatchingUp=out.posts.filter(p=>p.url==='/api/chat').length;
      if (heldRead) heldRead();
      await settle();
      available=EVENTS.length;
    }
    if (mode==='rereadleft'){
      // The page is reading session 7 again by itself. Before that lands,
      // the operator opens another session.
      box.loadChatSession(8); await settle();
      if (heldRead) heldRead();
      await settle();
    }
    await fire();
  } else if (mode==='staleread' || mode==='staleread2'){
    // Page load: the saved session's read is still out when Enter is
    // pressed. The turn starts and is being watched when that read lands,
    // saying what was true before the question.
    byId('message-input').value='and the memory?';
    box.sendMessage(); await settle();
    out.watchingBeforeTheReadLands=vm.runInContext('inFlightChatId', box);
    if (heldRead) heldRead();
    await settle();
    out.watchingAfterTheReadLands=vm.runInContext('inFlightChatId', box);
    available=EVENTS.length; await fire();
  }
  report();
})().catch(e=>{ console.error(e && e.stack || e); process.exit(1); });
"""


def _page(tmp_path_factory, mode):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    stub = tmp_path_factory.mktemp("chatrejoin") / "page.js"
    stub.write_text(_PAGE, encoding="utf-8")
    proc = subprocess.run([node, str(stub), str(PAGE), mode],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def join(tmp_path_factory):
    return _page(tmp_path_factory, "join")


def test_the_page_joins_the_running_turn_from_its_first_event(join):
    """The report itself: the page the full-page link lands on. It finds the
    turn, shows it as running, and asks for its events from the start."""
    assert join["cursors"][:1] == ["c0ffee:0"], (
        f"the page did not ask for the running turn's events: {join['cursors']}")
    at = join["atFirstPoll"]
    assert at["inFlight"] == "c0ffee"
    assert at["stop"], "the turn is running and there is no Stop"
    assert at["thinking"], "the turn is running and nothing says so"
    # From the one answer the page already has. The transcript is every row
    # of the session, and the Ask panel loads this page on every navigation.
    assert join["sessionReads"] == 1, f"the session was read {join['sessionReads']} times to draw it once"


def test_the_answer_arrives_without_a_refresh(join):
    assert join["answers"] == 1, f"the answer was drawn {join['answers']} times"
    assert join["cursors"] == ["c0ffee:0", "c0ffee:2"]
    assert join["inFlight"] is None and not join["stop"] and not join["thinking"]
    # The next question goes out with this turn in its history.
    assert join["history"] == ["user", "assistant", "user", "assistant"]


def test_the_running_turns_rows_are_drawn_once(join):
    """The turn's tool call is in the transcript and in the events. Drawn
    from both it would be there twice."""
    assert join["uptimeCards"] == 1, (
        f"the running turn's tool call was drawn {join['uptimeCards']} times")


def test_an_earlier_turns_rows_are_still_drawn(join):
    """Every stored row carries a turn id now. Only the running turn's are
    left out: leaving out any row with an id would empty the transcript."""
    assert join["toolCards"] == 2
    assert join["older"] == 1
    assert join["question"] == 1


def test_a_session_with_nothing_running_is_only_drawn(tmp_path_factory):
    """No turn, no poll, no Stop. The rows that carry c0ffee are ordinary
    stored rows here and are drawn."""
    idle = _page(tmp_path_factory, "idle")
    assert idle["cursors"] == []
    assert idle["toolCards"] == 2 and idle["uptimeCards"] == 1
    assert idle["inFlight"] is None and not idle["stop"] and not idle["thinking"]


def test_joining_twice_draws_the_turn_once(tmp_path_factory):
    """The session is opened again while the first join is between polls.
    Two loops now want the same turn. Only the newer one may draw, or the
    answer is in the transcript once per loop."""
    again = _page(tmp_path_factory, "again")
    assert again["answers"] == 1, f"the answer was drawn {again['answers']} times"
    assert again["uptimeCards"] == 1
    assert again["cursors"] == ["c0ffee:0", "c0ffee:0", "c0ffee:2"], (
        f"the replaced loop kept polling: {again['cursors']}")


def test_a_poll_answered_after_the_page_joined_again_is_not_drawn(tmp_path_factory):
    """The same, with the first join's request still out. Its answer names
    the turn the page is showing, so the turn id alone cannot tell it is
    stale; which join asked for it can."""
    late = _page(tmp_path_factory, "midflight")
    assert late["uptimeCards"] == 1, (
        f"a replaced poll's events were drawn: {late['uptimeCards']} tool cards")
    assert late["answers"] == 1
    assert late["inFlight"] is None and not late["thinking"]


def test_a_body_read_after_the_page_joined_again_is_not_drawn(tmp_path_factory):
    """Narrower still: the replaced poll's headers arrived before the second
    join and its body after. Checking which join a poll belongs to when the
    headers arrive is not enough (review on #397)."""
    late = _page(tmp_path_factory, "midbody")
    assert late["uptimeCards"] == 1, (
        f"a replaced poll's events were drawn: {late['uptimeCards']} tool cards")
    assert late["answers"] == 1


def test_a_replaced_poll_cannot_declare_the_turn_lost(tmp_path_factory):
    """A 404 on a poll means the turn is gone, and the page says so and
    gives the composer back. From a replaced poll it means nothing: the
    page has joined again and that loop is the one to believe."""
    late = _page(tmp_path_factory, "midflight404")
    assert late["lost"] == 0, "a replaced poll announced a lost turn"
    assert late["answers"] == 1 and late["uptimeCards"] == 1


@pytest.mark.parametrize("mode", ["leave", "newchat"])
def test_leaving_the_session_lets_go_of_its_turn(tmp_path_factory, mode):
    """The turn belongs to the session it was asked in. Another session, or
    a new chat, is not busy because of it and does not get its answer."""
    left = _page(tmp_path_factory, mode)
    assert left["answers"] == 0, "the turn's answer was drawn into another session"
    assert left["uptimeCards"] == 0
    assert left["inFlight"] is None and not left["stop"] and not left["thinking"]
    assert not left["busy"]
    if mode == "leave":
        assert left["afterLeaving"] == {"inFlight": None, "stop": False, "thinking": False}
        assert left["other"] == 1 and left["session"] == 8


@pytest.mark.parametrize("mode", ["staleread", "staleread2"])
def test_an_older_read_cannot_drop_the_turn_the_page_is_watching(tmp_path_factory, mode):
    """Found with a slow session read in a real browser. The saved session
    is asked for at page load; Enter is pressed before it arrives; the turn
    starts and is drawn live; then the read lands, made before the turn
    existed, naming none. Believed, it made the page let go of a running
    turn, which is this issue's bug again.

    The session is read once more. In the ordinary case that read names the
    turn. In the other (staleread2: the server still names none, as for a
    turn stopped from another view) the page watches it to its end anyway,
    and does not go on reading."""
    late = _page(tmp_path_factory, mode)
    assert late["watchingBeforeTheReadLands"] == "feed01"
    assert late["watchingAfterTheReadLands"] == "feed01", "the older read made the page let go of its turn"
    assert late["answers"] == 1, f"the answer was drawn {late['answers']} times"
    assert late["toolCards"] == 3, f"{late['toolCards']} tool cards"
    assert late["asked"] == 1, f"the question is on the page {late['asked']} times"
    assert late["sessionReads"] == 2, f"the session was read {late['sessionReads']} times"
    assert late["inFlight"] is None and not late["busy"]


def test_a_read_the_page_made_by_itself_does_not_pull_the_operator_back(tmp_path_factory):
    """The page reads session 7 again to catch up with a turn. Before that
    lands the operator opens session 8. Nobody asked to go back to 7."""
    left = _page(tmp_path_factory, "rereadleft")
    assert left["session"] == 8 and left["other"] == 1
    assert left["answers"] == 0 and left["toolCards"] == 0, "session 7 was drawn over session 8"
    assert left["inFlight"] is None and not left["busy"]


def test_the_send_lock_holds_while_the_page_catches_up(tmp_path_factory):
    """The page asked, the session was redrawn under the question, and
    /api/chat has answered. The page's own second read of the session is
    out. A second Enter in that round trip must find the turn already in
    flight: with the lock released first and the turn joined only when the
    read landed, it started a second turn (review on #397)."""
    held = _page(tmp_path_factory, "sendredrawlock")
    assert held["watchingWhileCatchingUp"] == "feed01", "nothing held the send lock during the read"
    assert held["chatPostsWhileCatchingUp"] == 1, "a second turn was started under the first"
    assert held["answers"] == 1 and held["toolCards"] == 3


def test_a_failed_catch_up_read_does_not_lose_the_turn(tmp_path_factory):
    """Same place, and the second read fails. The chat_id was handed to
    that read and held nowhere else, so the turn ran unwatched (review on
    #397). It is joined before the read is made."""
    failed = _page(tmp_path_factory, "sendredrawfail")
    assert failed["cursors"][:1] == ["feed01:0"], f"the turn was never watched: {failed['cursors']}"
    assert failed["answers"] == 1
    assert failed["inFlight"] is None and failed["sendDisabled"] is False


def test_a_refusal_that_arrives_after_a_redraw_is_still_shown(tmp_path_factory):
    """No turn started, so there is nothing to join, but the operator is
    still on the session they asked in and has to be told. On another
    session they are not: that is the sendswitch case, which draws nothing."""
    refused = _page(tmp_path_factory, "sendredrawrefused")
    assert refused["refused"] == 1
    assert refused["cursors"] == []
    assert refused["inFlight"] is None and not refused["busy"] and refused["sendDisabled"] is False

    elsewhere = _page(tmp_path_factory, "sendswitchrefused")
    assert elsewhere["session"] == 8 and elsewhere["other"] == 1
    assert elsewhere["refused"] == 0, "a refusal for session 7's question was drawn into session 8"
    assert not elsewhere["busy"] and elsewhere["sendDisabled"] is False


def test_a_replaced_poll_cannot_count_itself_out(tmp_path_factory):
    """A poll that keeps failing gives up after five retries and says the
    turn is lost. A replaced one must not get that far: its last failure
    lands after the page has joined the same turn again, and the
    announcement would end the new loop's turn for it (review on #397)."""
    late = _page(tmp_path_factory, "midretry")
    assert late["triesBeforeTheSecondJoin"] == 6, late["cursors"]
    assert late["lost"] == 0, "a replaced poll announced a lost turn"
    assert late["answers"] == 1 and late["uptimeCards"] == 1
    assert late["inFlight"] is None


def test_a_turn_stopped_from_another_view_says_so(tmp_path_factory):
    """Two views of one turn are possible now. This page's own Stop draws
    the line itself; a Stop pressed elsewhere reaches it as an event."""
    stopped = _page(tmp_path_factory, "stopped")
    assert stopped["stopped"] == 1
    assert stopped["inFlight"] is None and not stopped["stop"]


def test_a_waiting_host_write_question_can_be_answered_after_joining(tmp_path_factory):
    """Before, the question became a plain tool row on the new page and the
    turn sat out the whole confirm window. The card belongs to the turn
    that was joined, and Run answers that turn."""
    q = _page(tmp_path_factory, "confirm")
    assert q["cards"] == 1
    assert q["cardChat"] == "c0ffee"
    answers = [p for p in q["posts"] if p["url"].endswith("/confirm")]
    assert answers == [{"url": "/api/chat/c0ffee/confirm",
                        "body": {"confirm_id": "q1", "approve": True}}]
    # The stored copy of the question is the running turn's row: not drawn.
    assert q["toolCards"] == 1


def test_a_question_asked_just_before_leaving_is_not_drawn_in_the_next_session(tmp_path_factory):
    """/api/chat answers after the operator has opened another session. The
    turn runs and is written to its own transcript; it is not this view's."""
    sent = _page(tmp_path_factory, "sendswitch")
    assert [p["url"] for p in sent["posts"]].count("/api/chat") == 1
    assert sent["cursors"] == [], f"the turn was polled into another session: {sent['cursors']}"
    assert sent["inFlight"] is None and not sent["busy"]
    assert sent["session"] == 8
    assert sent["sendDisabled"] is False, "Send was disabled for the question and never given back"


def test_a_question_asked_while_its_own_session_is_being_drawn_is_still_answered(tmp_path_factory):
    """The page draws the session the question was asked in while /api/chat
    is out: the saved session arriving at page load after a fast Enter, or a
    click on the session already open. That read was made before the turn
    existed, so it joined nothing. Treating it as the operator leaving threw
    the chat_id away and left the turn running unwatched, which is the bug
    this issue is about, by another door (review on #397)."""
    sent = _page(tmp_path_factory, "sendredraw")
    assert sent["cursors"][:1] == ["feed01:0"], (
        f"the turn was started and never watched: {sent['cursors']}")
    assert sent["answers"] == 1, f"the answer was drawn {sent['answers']} times"
    # Two stored tool rows from the session's earlier turns (the rows marked
    # c0ffee are a finished turn here), and the new turn's one, once.
    assert sent["toolCards"] == 3, f"{sent['toolCards']} tool cards"
    assert sent["inFlight"] is None and not sent["busy"] and sent["sendDisabled"] is False
    assert sent["session"] == 7
    # The redraw wiped the question, from a read that predates it. Joining
    # on top of that view would answer a question the page no longer shows;
    # the session is read again, and the question comes back with it.
    assert sent["asked"] == 1, f"the question is on the page {sent['asked']} times"

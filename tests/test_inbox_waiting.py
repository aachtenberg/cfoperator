"""The Inbox asks the server what is waiting; it does not work it out (CFOP-879).

The rail and the Inbox page used to fetch the 80 newest investigations and
decide in the browser which of them were waiting on a human. A row older than
those 80 was never looked at, so on 2026-12-24 both said 0 while 132
investigations, back to August, were waiting. The server decides now
(``investigation_is_waiting``; the query is tested against Postgres in
agent/test_waiting_investigations_pg.py) and these hold the two ends to it:

- the route answers ``?waiting=1`` with the rows and a total that does not
  shrink with ``limit``;
- no console script decides "waiting" from rows it fetched, which is the class
  of the bug: whatever the browser decides, it decides about a window;
- the Inbox page shows the server's total, and can ask for the rows it has not
  drawn.
"""

from repo_paths import REPO_ROOT
import json
import re
import shutil
import subprocess
import threading
from unittest.mock import MagicMock

import pytest

import web_server

UI = REPO_ROOT / "ui"
SCRIPTED = sorted(p for p in list(UI.glob("*.html")) + list(UI.glob("*.js")))


def read(name):
    return (UI / name).read_text(encoding="utf-8")


# --- the route -----------------------------------------------------------

def _server():
    op = MagicMock()
    op.kb.get_waiting_investigations.return_value = ([{"id": 9, "waiting": True}], 132)
    op.kb.get_recent_investigations.return_value = [{"id": 1}, {"id": 2}]
    ws = web_server.WebServer.__new__(web_server.WebServer)
    ws.operator = op
    from flask import Flask
    ws.app = Flask(__name__, static_folder="ui", static_url_path="", root_path=str(REPO_ROOT))
    ws.app.config["TESTING"] = True
    ws._chat_sessions = {}
    ws._sessions_lock = threading.Lock()
    ws._setup_routes()

    class _StubAuth:
        disabled = True

    @ws.app.before_request
    def _grant():
        from flask import g
        g.cfop_auth = _StubAuth()

    return ws.app.test_client(), op


def test_waiting_answers_with_the_rows_and_the_total():
    client, op = _server()
    body = client.get("/api/investigations?waiting=1").get_json()
    assert body == {"investigations": [{"id": 9, "waiting": True}], "count": 1, "total": 132}
    op.kb.get_waiting_investigations.assert_called_once_with(limit=None)
    op.kb.get_recent_investigations.assert_not_called()


@pytest.mark.parametrize("query,limit", [("waiting=1&limit=0", 0), ("waiting=true&limit=25", 25)])
def test_limit_reaches_the_query_and_the_total_is_still_the_total(query, limit):
    """limit=0 is the rail asking for the number alone. The total is the
    query's, never the length of what came back."""
    client, op = _server()
    op.kb.get_waiting_investigations.return_value = ([], 132)
    body = client.get("/api/investigations?" + query).get_json()
    assert body["total"] == 132 and body["count"] == 0
    op.kb.get_waiting_investigations.assert_called_once_with(limit=limit)


@pytest.mark.parametrize("query", ["", "limit=80", "waiting=0&limit=80", "waiting="])
def test_the_plain_list_is_the_list_it_was(query):
    client, op = _server()
    body = client.get("/api/investigations" + ("?" + query if query else "")).get_json()
    assert body == {"investigations": [{"id": 1}, {"id": 2}], "count": 2}
    op.kb.get_waiting_investigations.assert_not_called()


# --- nothing in the browser decides ------------------------------------------

def test_there_are_console_scripts_to_check():
    """A wrong root makes the glob empty and the next test pass over nothing."""
    names = {p.name for p in SCRIPTED}
    assert {"nav.js", "inbox.html", "investigations.html", "common.js"} <= names


#: A filter over fetched rows that reads both fields is the old rule coming
#: back, under whatever name. The statement is one line in every page.
_DECIDES = re.compile(r"needs_action[^\n]*triage_action|triage_action[^\n]*needs_action")


@pytest.mark.parametrize("path", SCRIPTED, ids=lambda p: p.name)
def test_no_console_script_decides_what_is_waiting(path):
    src = path.read_text(encoding="utf-8")
    code = "\n".join(l for l in src.split("\n")
                     if not l.lstrip().startswith(("//", "*", "/*")))
    hit = _DECIDES.search(code)
    assert not hit, (
        f"{path.name} works out which investigations are waiting from the rows it holds "
        f"({hit.group(0)[:80]!r}). It can only see the rows it fetched; ask "
        "/api/investigations?waiting=1, which looks at all of them.")
    assert "needsAction" not in code, f"{path.name} still calls the browser-side rule"


def test_the_rail_and_the_inbox_ask_the_same_question():
    assert "/api/investigations?waiting=1" in read("nav.js")
    assert "/api/investigations?waiting=1" in read("inbox.html")


# --- the Inbox page, under node ----------------------------------------------

_PAGE = r"""
const fs=require('fs'), vm=require('vm');
const common=fs.readFileSync(process.argv[2],'utf8'), html=fs.readFileSync(process.argv[3],'utf8');
const total=Number(process.argv[4]);
// The page's own script: the last inline one.
const inline=html.match(/<script>([\s\S]*?)<\/script>/g).pop().replace(/^<script>|<\/script>$/g,'');
const els={}, handlers={}, asked=[];
function el(id){ return els[id]||(els[id]={id,innerHTML:'',textContent:'',hidden:false,className:'',title:'',
  style:{},attrs:{},setAttribute(k,v){this.attrs[k]=v;},getAttribute(k){return this.attrs[k];},
  addEventListener(){},appendChild(){},querySelector(){return null;},querySelectorAll(){return [];}}); }
const row=i=>({id:i,started_at:'2026-08-10T12:00:00',trigger:'trigger '+i,outcome:'needs_action',
  triage_action:null,provider:'ollama/gemma4:26b',remediation_id:null,remediation_status:null,waiting:true});
function answer(url){
  const m=/^\/api\/investigations\?waiting=1&limit=(\d+)$/.exec(url);
  if(m){ const n=Math.min(Number(m[1]), total), rows=[];
    for(let i=0;i<n;i++) rows.push(row(total-i));
    return {investigations:rows, count:rows.length, total}; }
  // The recent list holds none of the waiting rows: every one of them is
  // older than its window, as on the day this was found.
  if(url==='/api/investigations?limit=80') return {investigations:[{id:9001,outcome:'resolved'},{id:9002,outcome:'monitoring'}]};
  if(url==='/api/remediations?limit=500') return {remediations:[]};
  if(url==='/api/remediation/flags') return {};
  if(url==='/api/sweep-reports?limit=1') return {reports:[]};
  return {};
}
const document={hidden:false,readyState:'complete',body:el('body'),head:el('head'),documentElement:el('html'),
  getElementById:el, createElement:()=>el('new'+Math.random()), querySelector:()=>null, querySelectorAll:()=>[],
  addEventListener:(t,f)=>{ (handlers[t]=handlers[t]||[]).push(f); }};
const box={console, document, URL, Date, JSON, Math, Number, String, Promise, Object, Array,
  window:{location:{href:'http://c/inbox',pathname:'/inbox'},
    CFOP:{me:()=>Promise.resolve({role:'admin'}), refreshStatus(){}}},
  setInterval(){}, setTimeout, clearTimeout,
  getComputedStyle:()=>({getPropertyValue:()=>'#888'}),
  fetch:url=>{ asked.push(url); return Promise.resolve({ok:true,status:200,json:()=>Promise.resolve(answer(url))}); }};
box.window.document=document; box.globalThis=box;
vm.createContext(box); vm.runInContext(common, box); vm.runInContext(inline, box);
const tick=()=>new Promise(r=>setImmediate(r));
const drawn=()=>(els.queue.innerHTML.match(/class="q"/g)||[]).length;
(async()=>{
  for(const f of handlers.DOMContentLoaded||[]) await f();
  for(let i=0;i<8;i++) await tick();
  const first={drawn:drawn(), badge:els['queue-count'].innerHTML, kpis:els.kpis.innerHTML,
    emptyHidden:els['queue-empty'].hidden, queue:els.queue.innerHTML, asked:asked.slice()};
  // Press "Show all".
  const press={target:{closest:sel=>sel==='button[data-all]'?{disabled:false}:null}};
  for(const f of handlers.click||[]) f(press);
  for(let i=0;i<8;i++) await tick();
  console.log(JSON.stringify({first, after:{drawn:drawn(), queue:els.queue.innerHTML,
    asked:asked.slice(first.asked.length)}}));
})();
"""


def _page(tmp_path, total):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    stub = tmp_path / "page.js"
    stub.write_text(_PAGE, encoding="utf-8")
    out = subprocess.run([node, str(stub), str(UI / "common.js"), str(UI / "inbox.html"), str(total)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_inbox_counts_every_waiting_row_not_the_ones_it_drew(tmp_path):
    """132 wait and none of them is among the 80 newest investigations. The
    page draws a first screenful and says 132: in the queue's badge and in the
    tile, which is the number the rail shows beside "Inbox"."""
    r = _page(tmp_path, 132)["first"]
    assert "/api/investigations?waiting=1&limit=25" in r["asked"]
    assert r["drawn"] == 25
    assert ">132<" in r["badge"], r["badge"]
    assert re.search(r'class="n">132<', r["kpis"]), "the tile does not show the server's total"
    assert r["emptyHidden"] is True, "'Nothing is waiting on you' is showing beside a queue"
    assert "Show all 132" in r["queue"]


def test_show_all_asks_for_the_rest(tmp_path):
    """What is left undrawn is the OLDEST of the queue, and the Investigations
    page shows only the newest rows, so a link there would lead to none of
    them. The page asks the server for the rest instead."""
    r = _page(tmp_path, 132)["after"]
    assert r["asked"][0] == "/api/investigations?waiting=1&limit=500"
    assert r["drawn"] == 132
    assert "Show all" not in r["queue"]


def test_a_short_queue_has_nothing_more_to_show(tmp_path):
    r = _page(tmp_path, 3)["first"]
    assert r["drawn"] == 3 and ">3<" in r["badge"]
    assert "Show all" not in r["queue"] and "older ones" not in r["queue"]


def test_an_empty_queue_says_so(tmp_path):
    r = _page(tmp_path, 0)["first"]
    assert r["drawn"] == 0 and r["badge"] == ""
    assert r["emptyHidden"] is False, "the empty state is hidden with nothing waiting"

/**
 * Shared console helpers (CFOP-95).
 *
 * Every console page used to carry its own copy of these — five copies of
 * esc(), four of badge()/color(), five toast()s with three different
 * durations. This is the one copy. Served from /common.js (see web_server.py),
 * same posture as nav.js: no imports, no bundler, no outbound network.
 *
 * Unlike nav.js this is NOT deferred. It touches no DOM at load — the one
 * thing it does there is register the tooltip's listeners on document
 * (CFOP-707, bindTips below) — and the
 * pages' own inline scripts are not deferred either — they call these at top
 * level (trapFocus on the drawer, the first paint() whenever the initial
 * fetch resolves), so it has to be there before the page script runs:
 *
 *     <script src="/common.js"></script>
 *     <script> ...page... </script>
 *
 * test_console_common.py pins that ordering, and that no page grows a local
 * copy of anything defined here again.
 */

// Quotes are escaped too: these values also land inside HTML attributes
// (href, value), where a bare " or ' breaks out of the attribute.
function esc(s){ return (s==null?'':String(s)).replace(/[&<>"']/g,
  c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

// A theme colour by CSS variable name ('--accent'), with a fallback so a
// badge for an unknown state is grey rather than invisible.
function color(v){ return (getComputedStyle(document.documentElement).getPropertyValue(v)||'#888').trim(); }

// A pill tinted from one theme colour (CFOP-696). The colour goes in as
// --tone and console.css derives the tint and the text from it, so a badge
// is one declaration here and one rule there; the resolved value rather than
// var(--x), so an unknown name still lands on the grey fallback.
// tip, when given, is the badge's title: what the state means, for the
// shared tooltip below (CFOP-707). A page passes it from its own vocabulary.
function badge(text, varname, tip){ const c=color(varname);
  return `<span class="badge" style="--tone:${c}"${tip?` title="${esc(tip)}"`:''}>${esc(text)||'—'}</span>`; }

// ---- timestamps (CFOP-412) -------------------------------------------------
// Server stamps come in three shapes: the knowledge base's bare
// "2026-10-15T11:04:51.105391" (UTC, no zone — read as local time if taken
// as it is), the event runtime's zoned "+00:00" (CFOP-215 — appending Z to
// it made an invalid date and a "NaNd" age), and the auth tables' date with
// a space before the time. One parser for all three; null for anything
// else, so a caller can show the raw text rather than "Invalid Date".
const ZONED=/(Z|[+-]\d\d:?\d\d)$/;
function parseTs(iso){
  if(!iso) return null;
  const raw=String(iso).trim();
  if(!/^\d{4}-\d\d-\d\d/.test(raw)) return null;
  const s=raw.replace(/^(\d{4}-\d\d-\d\d) /,'$1T');
  const bare=/\d\d:\d\d/.test(s) && !ZONED.test(s);
  const d=new Date(bare?s+'Z':s);
  return isNaN(d.getTime())?null:d;
}

// Relative age of a stamp: "3h", "2d".
function age(iso){ const d=parseTs(iso); if(!d) return '—'; const s=(Date.now()-d.getTime())/1000;
  if(s<90) return Math.round(s)+'s'; if(s<5400) return Math.round(s/60)+'m';
  if(s<129600) return Math.round(s/3600)+'h'; return Math.round(s/86400)+'d'; }

// The one way a timestamp is shown. The text is the absolute local time —
// the lists used to show "3h" alone, which the operator read as no
// timestamp at all — and the hover title carries the relative age and the
// server's own value, so neither is lost and the microseconds are out of
// the way. Lists show minutes; drawers pass {seconds:true}. {sameDayAs}
// drops the date when it matches that other stamp's, for "started ·
// completed" on one line. A value that does not parse is shown as it came.
function fmtTs(iso, opts){
  const o=opts||{};
  if(!iso) return '';
  const d=parseTs(iso); if(!d) return esc(iso);
  const p=n=>String(n).padStart(2,'0');
  const dayOf=x=>`${x.getFullYear()}-${p(x.getMonth()+1)}-${p(x.getDate())}`;
  const day=dayOf(d);
  let time=`${p(d.getHours())}:${p(d.getMinutes())}`; if(o.seconds) time+=':'+p(d.getSeconds());
  const ref=o.sameDayAs?parseTs(o.sameDayAs):null;
  return `<span class="ts" data-age="${esc(iso)}" title="${esc(ageTitle(iso))}">${ref&&dayOf(ref)===day?time:day+' '+time}</span>`;
}
function ageTitle(iso){ return age(iso)+' ago · '+String(iso); }

// Refresh every stamp's hover age in place. The list pages do not rebuild
// their rows on a poll that brought nothing new (CFOP-95), so the age is
// updated by attribute, not by replacing the row under the pointer.
function refreshAges(){
  if(!document.querySelectorAll) return;
  document.querySelectorAll('[data-age]').forEach(el=>{ el.title=ageTitle(el.getAttribute('data-age')); });
}

// One duration, deliberately not a parameter — a per-call override is how the
// pages drifted to 3200/3800/6000 in the first place. 5 s reads the longest
// message the console emits (error toasts carry the server's reason, e.g.
// "the cockpit bridge is not enabled on this agent (cockpit.bridge_enabled)")
// without the pipeline flag toggles, each of which toasts, stacking up.
const TOAST_MS = 5000;
function toast(msg, type){ const c=document.getElementById('toasts'); if(!c) return;
  const t=document.createElement('div'); t.className='toast '+(type||''); t.textContent=msg; c.appendChild(t);
  setTimeout(()=>{ t.style.opacity='0'; setTimeout(()=>t.remove(),220); }, TOAST_MS); }

// A Save button lit only while there is something to save (CFOP-561). Every
// Admin Save was a primary chip that never changed, so it looked as urgent
// straight after a save as before one. armSave() snapshots the inputs as they
// are when called — pages call it right after rendering from the server, so
// that is what is stored — and keeps the button disabled while every input
// still matches. Values compare trimmed, the way the saves send them, so a
// stray space cannot light a Save that would change nothing. A successful save
// re-renders and re-arms, which greys it; a failed one leaves it lit, because
// the change is still unsaved.
function armSave(btn, inputs){
  if(!btn) return;
  const els=(inputs||[]).filter(Boolean);
  const val=el=>el.type==='checkbox'?el.checked:String(el.value==null?'':el.value).trim();
  const base=els.map(val);
  btn._armed=()=>{ btn.disabled=!!btn._saving||els.every((el,i)=>val(el)===base[i]); };
  els.forEach(el=>{ el.addEventListener('input',btn._armed); el.addEventListener('change',btn._armed); });
  btn._armed();
}

// Run a save with its button held disabled until fn settles, re-render
// included. Without it, an edit made mid-request re-lit the Save through
// armSave, ready for a second submit of the same change.
async function runSave(btn, fn){
  if(!btn) return fn();
  btn._saving=true; btn.disabled=true;
  try { return await fn(); }
  finally { btn._saving=false; if(btn._armed) btn._armed(); else btn.disabled=false; }
}

// Keep Tab inside an open dialog (CFOP-94 follow-up, CFOP-95). The drawer is
// aria-modal, but aria-modal is a promise to assistive tech, not a mechanism:
// without this, Tab from the last control walks out into the page behind the
// backdrop. Wraps at both ends. A Tab something inside already consumed —
// the xterm terminal in the investigations drawer hands Tab to the shell and
// calls preventDefault — is left alone.
const FOCUSABLE='a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
function trapFocus(dialog){
  if(!dialog||!dialog.addEventListener) return;
  dialog.addEventListener('keydown', e=>{
    if(e.key!=='Tab'||e.defaultPrevented) return;
    // A dialog that says it is not modal is not a trap: the investigations
    // pane docks beside its list on a wide screen and lowers aria-modal to
    // "false" while it does (CFOP-696).
    if(dialog.getAttribute && dialog.getAttribute('aria-modal')==='false') return;
    const items=Array.from(dialog.querySelectorAll(FOCUSABLE)).filter(el=>!el.hidden);
    if(!items.length){ e.preventDefault(); return; }
    const first=items[0], last=items[items.length-1], a=document.activeElement;
    const inside=items.indexOf(a)>=0;
    if(e.shiftKey){ if(!inside||a===first){ e.preventDefault(); last.focus(); } }
    else { if(!inside||a===last){ e.preventDefault(); first.focus(); } }
  });
}

// Copy an element's text and say what happened (CFOP-73, CFOP-109).
// navigator.clipboard is a secure-context API, and this console is normally
// reached over plain HTTP on the LAN — so the execCommand path is the one that
// actually runs for most operators here, not a legacy branch. The element the
// operator can see is selected in place rather than an off-screen textarea: a
// detached node is the flakier thing to ask execCommand to copy, and a failed
// copy then leaves the text visibly selected for a manual one.
function copyElementText(el, what){
  const text=el?(el.textContent||''):'';
  if(!text) return;
  const label=what||'text';
  const fallback=()=>{
    let ok=false;
    try{
      const sel=window.getSelection(), range=document.createRange();
      range.selectNodeContents(el); sel.removeAllRanges(); sel.addRange(range);
      ok=document.execCommand('copy');
    }catch(e){ ok=false; }
    toast(ok?label+' copied':'copy failed — select the '+label+' and copy manually', ok?'ok':'err');
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(()=>toast(label+' copied','ok')).catch(fallback);
  } else { fallback(); }
}

// ---- click-to-copy (CFOP-113) ---------------------------------------------
// copyText: the same two paths as copyElementText, for text that is not one
// visible element (a title plus its trigger, a numbered list of steps). The
// fallback puts the text in a textarea appended to the body for the duration
// of the execCommand — attached, so it is the reliable shape, and gone before
// anyone sees it. Resolves true/false and says nothing itself; the caller
// decides what feedback fits.
function copyText(text){
  const s=text==null?'':String(text);
  if(!s) return Promise.resolve(false);
  const fallback=()=>{
    let ok=false, ta=null;
    try{
      ta=document.createElement('textarea'); ta.value=s; ta.setAttribute('readonly','');
      ta.style.position='fixed'; ta.style.top='0'; ta.style.left='-9999px';
      document.body.appendChild(ta); ta.select();
      ok=document.execCommand('copy');
    }catch(e){ ok=false; }
    if(ta&&ta.remove) ta.remove();
    return ok;
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    return navigator.clipboard.writeText(s).then(()=>true).catch(()=>fallback());
  }
  return Promise.resolve(fallback());
}

// The copy icon: a clipboard that becomes a check for a moment. No toast on
// success — the check is the feedback, in place, where the eye already is. A
// failure still toasts, because then the operator has to do something. Text
// comes from data-copy, or from the textContent of the element data-copy-from
// names, so long values (raw JSON) are not doubled into an attribute.
const COPY_ICON='<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="1.5"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
const CHECK_ICON='<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>';
function copyIcon(what, opts){
  const o=opts||{};
  const src=o.from?` data-copy-from="${esc(o.from)}"`:'';
  const txt=o.text!=null?` data-copy="${esc(o.text)}"`:'';
  return `<button type="button" class="cp" aria-label="Copy ${esc(what)}" title="Copy ${esc(what)}"${src}${txt}>${COPY_ICON}</button>`;
}
// One delegated listener per page. The drawers repaint by innerHTML, so a
// listener per button would be gone on the next paint; this one survives. It
// stops the click too: an icon inside a <summary> must not toggle it, and one
// inside a table row must not open the row.
function bindCopyIcons(root){
  const r=root||document;
  if(!r.addEventListener) return;
  r.addEventListener('click', e=>{
    const t=e.target;
    const b=(t&&t.closest)?t.closest('button.cp'):null;
    if(!b) return;
    e.preventDefault(); e.stopPropagation();
    const from=b.getAttribute('data-copy-from');
    const src=from?document.getElementById(from):null;
    const text=b.hasAttribute('data-copy')?b.getAttribute('data-copy'):(src?(src.textContent||''):'');
    copyText(text).then(ok=>{
      if(!ok){ toast('copy failed — select the text and copy manually','err'); return; }
      b.classList.add('done'); b.innerHTML=CHECK_ICON;
      setTimeout(()=>{ b.classList.remove('done'); b.innerHTML=COPY_ICON; }, 1500);
    });
  });
}

// ---- the docked pane (from investigations.html, CFOP-696; shared CFOP-738) --
// A page whose drawer carries class="dock" gets a pane instead: at DOCK_MQ and
// wider the open row sits beside the list (console.css's media query is the
// same width) and the list stays usable, so the dialog must not claim to be
// modal. aria-modal goes to "false" and trapFocus() stops holding Tab.
// Maximized, or run over the list by something that needs the room, it covers
// the page again and is modal again. Without the class none of this applies:
// docked() is false and the drawer is the modal one every page starts with.
//
// MAX and WIDE are var, not let: the console tests read them through the
// page's global scope. Page state, not stored: it survives every repaint of
// the pane but not a reload. Nothing here touches storage, because the
// investigations page must not (test_console_cockpit).
const DOCK_MQ='(min-width: 1280px)';
var MAX=false;   // maximized: the whole viewport, rail included
var WIDE=false;  // the page has run the pane over its list (a terminal, on Investigations)
function docks(){ try{ const d=document.getElementById('detail'); return !!(d && d.classList && d.classList.contains && d.classList.contains('dock')); }catch(e){ return false; } }
function docked(){ try{ return docks() && !!(window.matchMedia && window.matchMedia(DOCK_MQ).matches) && !MAX && !WIDE; }catch(e){ return false; } }
function applyModal(){ const d=document.getElementById('detail'); if(d&&d.setAttribute) d.setAttribute('aria-modal', docked()?'false':'true'); }
try{ const mq=window.matchMedia?window.matchMedia(DOCK_MQ):null; if(mq&&mq.addEventListener) mq.addEventListener('change', applyModal); }catch(e){}
// The open row carries aria-current; moved by attribute so opening a row does
// not rebuild the list under the pointer. Rows are tr#row-<id> on every list.
function markOpenRow(id){
  if(!document.querySelectorAll) return;
  document.querySelectorAll('tr[aria-current]').forEach(tr=>tr.removeAttribute('aria-current'));
  const tr=id==null?null:document.getElementById('row-'+id);
  if(tr&&tr.setAttribute) tr.setAttribute('aria-current','true');
}
// Maximize (CFOP-113). The pane leaves the list visible beside it; a long
// report, the raw payload or a terminal want the room.
const MAX_ICON='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>';
const RESTORE_ICON='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/></svg>';
// The accessible name follows the state along with the title and the icon:
// a screen reader must not hear "maximize" on a control that restores.
function maxLabel(){ return MAX?'Restore panel width':'Maximize panel'; }
function maxButton(){
  return `<button type="button" class="x mx" id="detail-max" onclick="toggleMax()" aria-pressed="${MAX}" aria-label="${maxLabel()}" title="${maxLabel()}">${MAX?RESTORE_ICON:MAX_ICON}</button>`;
}
function applyMax(){
  const d=document.getElementById('detail');
  if(MAX) d.classList.add('max'); else d.classList.remove('max');
  const b=document.getElementById('detail-max');
  if(b){ b.setAttribute('aria-pressed',String(MAX)); b.setAttribute('aria-label',maxLabel()); b.title=maxLabel(); b.innerHTML=MAX?RESTORE_ICON:MAX_ICON; }
}
// refit() is the investigations page's: an open terminal takes the new width.
function toggleMax(){
  MAX=!MAX;
  applyMax(); applyModal();
  if(typeof refit==='function') refit();
}

// ---- the fix (from investigations.html, CFOP-414) -------------------------
// A recommendation's fix as an operator reads it: the risk and what it
// touches, the steps, how to know it worked. The evidence the model read and
// the alternatives it turned down justify the steps but are not the steps, so
// they fold. The shape is agent.py's _FIX_JSON_SCHEMA, and it reaches the
// console twice: as findings.fix on an investigation and, flattened, as the
// payload of the queue row that investigation became. Both drawers call this,
// which is why it is here. Every field is optional: older rows carry fewer.
// The risk badge is the caller's to ask for; a queue row shows its risk in
// the head already.
const RISK_TONE={low:'--accent',med:'--orange',medium:'--orange',high:'--red'};
function fixHtml(fix, opts){
  if(!fix || typeof fix!=='object') return '';
  const o=opts||{};
  const targets=Array.isArray(fix.targets)?fix.targets.filter(t=>t&&typeof t==='object'):[];
  const steps=Array.isArray(fix.steps)?fix.steps.filter(x=>x!=null&&String(x).trim()).map(String):[];
  const observed=Array.isArray(fix.observed)?fix.observed.filter(x=>x&&typeof x==='object'):[];
  const rejected=Array.isArray(fix.rejected)?fix.rejected.filter(x=>x&&typeof x==='object'):[];
  const v=(fix.verify&&typeof fix.verify==='object')?fix.verify:null;
  const meta=[(o.risk!==false&&fix.risk)?badge('risk '+fix.risk, RISK_TONE[String(fix.risk).toLowerCase()]||'--text-muted'):'']
    .concat(targets.map(t=>`<span class="tgt"><span class="k">${esc(t.kind||'target')}</span> ${esc(t.id||'')}${t.repo?' <span class="k">'+esc(t.repo)+'</span>':''}</span>`))
    .filter(Boolean).join('');
  let h='';
  if(meta) h+=`<div class="fix-meta">${meta}</div>`;
  if(steps.length) h+=`<div class="kv"><b>steps</b>${copyIcon('steps',{text:steps.map((x,i)=>(i+1)+'. '+x).join('\n')})}</div>
    <ol class="steps">${steps.map(x=>`<li>${esc(x)}</li>`).join('')}</ol>`;
  if(v&&(v.command||v.expect)) h+=`<div class="kv verify"><b>verify</b> ${v.command?`<code id="verify-cmd">${esc(v.command)}</code>${copyIcon('verify command',{from:'verify-cmd'})}`:''}${v.expect?` <span class="muted">→ expect: ${esc(v.expect)}</span>`:''}</div>`;
  const chk=(fix.observed_check&&typeof fix.observed_check==='object')?fix.observed_check:null;
  if(chk&&chk.status) h+=`<div class="kv"><b title="Whether what the model said it observed was checked against the file it named. Unverified means it could not be checked, not that it is wrong.">observed check</b> ${esc(chk.status)} <span class="muted">${esc(chk.reason||'')}</span></div>`;
  if(observed.length||rejected.length){
    const n=[observed.length?observed.length+' observed':'', rejected.length?rejected.length+' rejected':''].filter(Boolean).join(' · ');
    h+=`<details><summary>Evidence <span class="muted">(${n})</span></summary>`;
    h+=observed.map(x=>`<div class="ev"><div class="src">${esc(x.source||'')}</div><div class="val">${esc(x.value||'')}</div></div>`).join('');
    h+=rejected.map(x=>`<div class="ev"><span class="src">rejected</span> ${esc(x.alternative||'')} <span class="muted">— ${esc(x.why_not||'')}</span></div>`).join('');
    h+=`</details>`;
  }
  return h?`<div class="fix">${h}</div>`:'';
}

// ---- the report and the Ask mark (from investigations.html, CFOP-414) ------
// Both drawers fold the model's own write-up and both hand their row to the
// console chat, so the text that is shown and the icon on that link are here.
//
// The report ends with the protocol tail the agent parses — STATUS:,
// RECOMMENDATION:, FIX: {json}. They are painted above as the outcome badge,
// the recommendation and the fix, so when either of those is present the tail
// is cut from the display. Raw findings keep it verbatim; a report that is
// only a tail is shown whole.
//
// The anchor is stricter than agent.py's (_extract_status takes the last
// "status:" anywhere, any case): here it is the last line-start STATUS: that
// carries one of the prompt's verdicts. A bare "Status:" is what kubectl
// describe prints — "Status: Running" quoted after the verdict would otherwise
// become the cut point, leaving the JSON tail in the report and dropping the
// notes after it.
const VERDICT_LINE=/(?:^|\n)[ \t]*STATUS[ \t]*:[ \t]*(?:resolved|needs[_ -]?action|monitoring|escalated?)\b/ig;
function reportText(f){
  const t=String(f.response||'').trim();
  if(!t || !(f.recommendation||f.fix)) return t;
  let cut=-1, m; VERDICT_LINE.lastIndex=0;
  while((m=VERDICT_LINE.exec(t))) cut=m.index;
  return cut>0 ? t.slice(0,cut).trim() : t;
}
const ASK_MARK='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.35-5.65M20 4v4h-4"/><path d="M12 7.6l1.1 3.3 3.3 1.1-3.3 1.1-1.1 3.3-1.1-3.3-3.3-1.1 3.3-1.1z" fill="currentColor" stroke-width="1"/></svg>';

// ---- markdown (from index.html, CFOP-113) ---------------------------------
// Agent output is LLM text that quotes log and alert lines verbatim, so the
// markdown it contains is untrusted, and marked emits raw HTML by design.
// Parse, then walk the result and drop anything scriptable before it reaches
// innerHTML. marked itself is vendored (ui/vendor); when it is absent — a 404
// on the script, or a page that never loaded it — the text is escaped, never
// dropped. The chat page and the investigations drawer render the same agent
// prose, which is why this is here and not in either of them.
const MD_ALLOWED_TAGS = new Set(['A','B','BLOCKQUOTE','BR','CODE','DEL','DIV','EM','H1','H2',
  'H3','H4','H5','H6','HR','I','LI','OL','P','PRE','SPAN','STRONG','TABLE','TBODY','TD',
  'TH','THEAD','TR','UL']);
const MD_ALLOWED_ATTRS = new Set(['href', 'title', 'class', 'colspan', 'rowspan']);
function sanitizeHtml(html) {
  const doc = new DOMParser().parseFromString(`<div>${html}</div>`, 'text/html');
  const root = doc.body.firstChild;
  for (const el of Array.from(root.querySelectorAll('*'))) {
    if (!MD_ALLOWED_TAGS.has(el.tagName)) {
      el.replaceWith(...el.childNodes);  // keep the text, drop the element
      continue;
    }
    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase();
      if (!MD_ALLOWED_ATTRS.has(name)) { el.removeAttribute(attr.name); continue; }
      // No fragment hrefs: the investigations drawer is hash-routed, so
      // agent markdown like [see](#2272) would swap the open row (or, with the
      // target=_blank below, open another investigation in a new tab).
      if (name === 'href' && !/^(https?:|mailto:|\/)/i.test(attr.value.trim())) {
        el.removeAttribute(attr.name);
      }
    }
    if (el.tagName === 'A') { el.setAttribute('rel', 'noopener noreferrer'); el.setAttribute('target', '_blank'); }
  }
  return root.innerHTML;
}
function renderMarkdown(text) {
  const s = text == null ? '' : String(text);
  if (typeof marked === 'undefined' || !marked || !marked.parse) return esc(s);
  try {
    marked.setOptions({ breaks: true, gfm: true });
    return sanitizeHtml(marked.parse(s));
  } catch (e) {
    return esc(s);
  }
}

// ---- tooltips (CFOP-707) ---------------------------------------------------
// One tooltip for the whole console. A page writes title="..." as it always
// has: that is the accessible description at rest, and it still works if this
// script never runs. What this adds is the presentation. The browser's own
// tooltip waits about a second, never appears for a keyboard user and cannot
// be styled, which is why nobody found out what "reap" does by hovering it.
//
// One element, position:fixed from the anchor's rect, so a card's
// overflow:clip, a table or the drawer's scroll box cannot cut it off. Text
// only: some titles carry what a model wrote (a trigger, a host), and nothing
// here is ever parsed as markup.
//
// While a tip is shown its anchor's title is taken off, so the browser does
// not show a second one, and put back when the tip hides. At rest the DOM is
// exactly what the page wrote.
//
// It installs itself, below: a page that had to remember a bindTips() call
// would, when it forgot, silently keep the slow native tooltip and look fine.
const TIP_SHOW_MS=350;   // long enough that crossing a control does not flash one
const TIP_WARM_MS=450;   // moving from one tip to the next skips the wait
const TIP={el:null, anchor:null, text:'', described:false, byPointer:false,
  pending:null, timer:0, watch:0, hiddenAt:0, x:0, y:0, bound:false};

// The nearest element with a title. A frame's title names it for a screen
// reader and is not a tip: hovering the chat panel must not caption it.
//
// The element whose tip is up has no title for as long as it is up, so it is
// recognised by being the anchor, not by the attribute: without that, moving
// from a switch onto the label inside it finds nothing titled, hides the tip,
// restores the title, and shows it again on the next move. Something titled
// that sits closer than the anchor (a badge inside a titled link) still wins.
function tipTarget(node){
  if(!node||!node.closest) return null;
  const el=node.closest('[title]'), a=TIP.anchor;
  const within=n=>!!(a&&n&&(n===a||(a.contains&&a.contains(n))));
  const hit=(within(node)&&!(el&&el!==a&&within(el)))?a:el;
  return (hit&&hit.tagName!=='IFRAME')?hit:null;
}
function tipText(el){ const t=(el&&el.getAttribute)?el.getAttribute('title'):null; return t==null?'':String(t).trim(); }
// A tip that only repeats what the control visibly says is not shown. The
// rail's links carry their label as a title for the narrow, icons-only rail;
// on the wide rail it would be an echo. innerText, not textContent: a label
// hidden by CSS is not visible text. A cell cut short by an ellipsis is the
// exception, because there the title is the rest of the value.
function tipEchoes(el, text){
  const norm=s=>String(s==null?'':s).replace(/\s+/g,' ').trim().toLowerCase();
  if(norm(el.innerText==null?el.textContent:el.innerText)!==norm(text)) return false;
  return !(el.scrollWidth>el.clientWidth+1);
}
function tipElement(){
  if(TIP.el) return TIP.el;
  const d=document.createElement('div');
  d.id='cfop-tip'; d.className='cfop-tip'; d.hidden=true; d.setAttribute('role','tooltip');
  document.body.appendChild(d);
  return TIP.el=d;
}
// Under the anchor and centred on it; above when there is no room below;
// never off either side.
function tipPlace(){
  const d=TIP.el, a=TIP.anchor;
  if(!d||!a||!a.getBoundingClientRect) return;
  const r=a.getBoundingClientRect(), gap=8, edge=8, w=d.offsetWidth, h=d.offsetHeight;
  const vw=window.innerWidth||0, vh=window.innerHeight||0;
  const left=Math.max(edge, Math.min(r.left+r.width/2-w/2, vw-w-edge));
  const top=(r.bottom+gap+h>vh-edge && r.top-gap-h>=edge)?r.top-gap-h:r.bottom+gap;
  d.style.left=Math.round(left)+'px'; d.style.top=Math.round(top)+'px';
}
function tipShow(el, byPointer){
  const text=tipText(el);
  if(!text||tipEchoes(el,text)) return;
  tipHide();
  const d=tipElement();
  TIP.anchor=el; TIP.text=text; TIP.byPointer=!!byPointer;
  el.removeAttribute('title');
  // The title was the description; while it is off the element, the tip is.
  TIP.described=!el.hasAttribute('aria-describedby');
  if(TIP.described) el.setAttribute('aria-describedby','cfop-tip');
  d.textContent=text; d.hidden=false;
  tipPlace();
  if(typeof setInterval==='function') TIP.watch=setInterval(tipWatch, 400);
}
function tipHide(){
  if(TIP.timer){ clearTimeout(TIP.timer); TIP.timer=0; }
  TIP.pending=null;
  const a=TIP.anchor;
  if(!a) return;
  if(TIP.watch){ clearInterval(TIP.watch); TIP.watch=0; }
  // Put back what was taken, unless the page wrote a newer title meanwhile.
  if(!a.hasAttribute('title')) a.setAttribute('title', TIP.text);
  if(TIP.described && a.getAttribute('aria-describedby')==='cfop-tip') a.removeAttribute('aria-describedby');
  TIP.anchor=null; TIP.described=false;
  if(TIP.el) TIP.el.hidden=true;
  TIP.hiddenAt=Date.now();
}
// While a tip is up. The lists repaint by innerHTML on a poll, so the anchor
// can be replaced under the pointer: the tip moves to whatever is there now
// if it says the same thing, and goes away otherwise. And a page may rewrite
// the title of the element being hovered (a timestamp's age): show the new
// text, and take the attribute off again.
function tipWatch(){
  const a=TIP.anchor;
  if(!a) return;
  if(a.isConnected===false){
    const text=TIP.text, pointed=TIP.byPointer;
    const now=(pointed&&document.elementFromPoint)?tipTarget(document.elementFromPoint(TIP.x,TIP.y)):null;
    // Nothing to restore on an element that is no longer in the page.
    if(TIP.watch){ clearInterval(TIP.watch); TIP.watch=0; }
    TIP.anchor=null; TIP.described=false; TIP.el.hidden=true; TIP.hiddenAt=Date.now();
    if(now&&tipText(now)===text) tipShow(now, true);
    return;
  }
  if(a.hasAttribute('title')){
    const text=tipText(a);
    a.removeAttribute('title');
    if(text){ TIP.text=text; TIP.el.textContent=text; tipPlace(); }
  }
}
function bindTips(){
  if(TIP.bound||typeof document==='undefined'||!document.addEventListener) return;
  TIP.bound=true;
  const quiet={passive:true};
  document.addEventListener('mouseover', e=>{
    TIP.x=e.clientX; TIP.y=e.clientY;
    const el=tipTarget(e.target);
    // Still on the tip's element (or one of its children), or on the one
    // already waiting its turn.
    if(el&&(el===TIP.anchor||el===TIP.pending)) return;
    tipHide();
    if(!el) return;
    TIP.pending=el;
    const wait=(Date.now()-TIP.hiddenAt<TIP_WARM_MS)?0:TIP_SHOW_MS;
    TIP.timer=setTimeout(()=>{ TIP.timer=0; TIP.pending=null; if(el.isConnected!==false) tipShow(el, true); }, wait);
  }, quiet);
  document.addEventListener('mousemove', e=>{ TIP.x=e.clientX; TIP.y=e.clientY; }, quiet);
  // Left the window: there is no element to mouse over on the way out.
  document.addEventListener('mouseout', e=>{ if(!e.relatedTarget) tipHide(); }, quiet);
  // A keyboard user gets the same tip, at once. :focus-visible, so the focus
  // a mouse click leaves behind does not pop one.
  document.addEventListener('focusin', e=>{
    const t=e.target; let keyboard=false;
    try{ keyboard=!!(t&&t.matches&&t.matches(':focus-visible')); }catch(err){ keyboard=false; }
    const el=keyboard?tipTarget(t):null;
    if(el&&el!==TIP.anchor){ tipHide(); tipShow(el, false); }
  });
  document.addEventListener('focusout', ()=>{ if(TIP.anchor&&!TIP.byPointer) tipHide(); });
  // Acting on the control, or moving the page under it, ends the tip.
  ['mousedown','keydown','wheel'].forEach(t=>document.addEventListener(t, tipHide, quiet));
  document.addEventListener('scroll', tipHide, {passive:true, capture:true});
}
// The one thing this file does at load: listeners on document, and no DOM
// read or written until a tip is actually shown.
bindTips();

// ---- what the console's words mean (CFOP-707) ------------------------------
// The console is built from a small vocabulary: pipeline stages, remediation
// statuses and classes, investigation outcomes, triage decisions. Each word
// shows on several pages (a status is a tile, a tab and a badge on
// Remediations, a badge on Inbox, a link on Investigations) and none of them
// said what it meant; that was in docs/REMEDIATION.md and the event-runtime
// docs. One sentence each, here, once, so the pages cannot disagree.
//
// Written from what the code does, not from the label: the stage docstrings
// in agent/agent.py, the queue state machine in docs/REMEDIATION.md, the
// triage actions in docs/event-runtime-quickstart.md. A word the console
// starts showing needs a line here; tests/test_console_tips.py fails a page
// whose list has a word this does not.
const GLOSSARY={
  // The pipeline switches (remediation.queue_* and friends).
  flag:{
    queue_feed:"Turns findings into queue rows: an investigation's recommendation, a sweep finding, the morning summary. Off, nothing new is queued.",
    queue_drain:"Claims queued rows and starts an executor for each. The executor opens a pull request; you still merge it. Off, queued rows wait.",
    queue_reap:"Recovers rows whose executor died. An expired claim goes back to queued, or to needs-human once its attempts are used up.",
    queue_verify:"Follows open pull requests. A merged PR resolves its row; a PR closed without merging rejects it. Off, pr-open rows stay where they are.",
    queue_tracker:"Files needs-human rows that have no PR to the issue tracker and moves them to filed; with re-verify on, only after the row has been re-checked. Rows with a PR get an issue too. A row then follows its issue: done resolves it, cancelled rejects it.",
    queue_reverify:"Re-checks a row against the live system, with read-only tools, before it is filed and again once it is. Closes the ones that fixed themselves or were never true, so they never become an issue. Without a clear verdict a row is filed as usual.",
    node_action_enabled:"Lets host fixes run. A node-action whose change record a human has merged runs its allowlisted commands over SSH. Off, those rows stay queued.",
    model_dedupe:"When the exact-match checks call a new row new, asks a model whether it is the same fix as an open row, reworded. On its own this only records the answer on the row.",
    model_dedupe_fold:"Lets that answer act: the new row is folded into the open row the model named. Needs model-dedupe on."
  },
  // remediation_queue.status, in the order a row moves.
  remediation:{
    queued:"Cleared to run and waiting for the drain stage to claim it: eligible on arrival, or approved by an operator.",
    claimed:"An executor has taken this row and is working on it.",
    executing:"Reserved. Nothing sets this status today; an executor reports straight from claimed.",
    "pr-open":"A pull request is open for this fix. Merging it resolves the row; closing it unmerged rejects it.",
    verifying:"Reserved. Nothing sets this status today; an executor reports straight from claimed.",
    "needs-human":"Parked for a person: not eligible to run on its own, or the executor could not finish it. Approve queues it; Resolve or Reject closes it.",
    filed:"Handed to the issue tracker. The row follows its issue: done there resolves it, cancelled rejects it.",
    resolved:"Closed as done: its PR merged, its host commands ran clean, its tracker issue was completed, or an operator resolved it.",
    failed:"The executor raised an error, or a confirmed host command exited non-zero. Nothing retries it; Reclassify sends it back through the gate.",
    rejected:"Closed as not to be done: an operator rejected it, its PR was closed unmerged, or its tracker issue was cancelled."
  },
  // remediation_class: what kind of change the fix is.
  "class":{
    "gitops-patch":"A change to a manifest in a git repository. The executor opens a pull request.",
    "k8s-action":"A change to a cluster object that can be written as a manifest edit.",
    "k8s-imperative":"A one-off kubectl action, such as deleting a pod or cordoning a node. Nothing runs it automatically; it waits for a person.",
    "node-action":"Commands on a host over SSH. They run only after a human merges the change record that lists them.",
    "data-fix":"A change to a database row. It waits for a person.",
    "external-system":"A change in a system outside the cluster and its hosts. It waits for a person.",
    manual:"Work only a person can do. The executor has nothing to run: reclassify it, or do it by hand and resolve."
  },
  // investigations.outcome: the agent's own conclusion.
  outcome:{
    resolved:"The agent found the problem already fixed, or not a problem.",
    needs_action:"The agent found a real problem and recommends a fix. The remediation beside it is where that recommendation went.",
    monitoring:"No fix recommended: the signal recovered or the evidence was inconclusive, and the agent is watching it.",
    escalated:"The agent could not settle this on its own and escalated it for a person to look at.",
    escalate:"The agent could not settle this on its own and escalated it for a person to look at.",
    failed:"The investigation itself did not finish: a model or a tool failed. It says nothing about the system that was being investigated.",
    in_progress:"Still running.",
    retry:"Set to be investigated again. No conclusion yet."
  },
  // The operator's verdict on an investigation, beside the agent's outcome.
  triage:{
    resolved:"An operator marked this investigation resolved. The agent's own outcome is kept as it was.",
    ack:"An operator acknowledged this investigation: seen, nothing more to do here. The agent's own outcome is kept as it was."
  },
  // The event runtime's triage decision for an alert.
  decision:{
    investigate:"Triage sent this alert to the agent for an investigation.",
    deep_investigate:"Sent to the deep-investigation tier: a forensics job on the host itself.",
    notify:"A one-line notification was sent. No investigation.",
    escalate:"Triage asked for escalation. The deep-investigation tier turns that into a deep investigation or a notification; with that tier off nothing handles it and the alert ends failed.",
    log_only:"Recorded only. No notification and no investigation.",
    suppressed:"Not triaged: dropped as a repeat of a recent alert, or gated out before triage."
  },
  // Where an alert is in the event runtime.
  event:{
    completed:"The decided action ran to its end.",
    failed:"The decided action failed, or nothing could handle the decision.",
    suppressed:"Not triaged: dropped as a repeat of a recent alert, or gated out before triage.",
    logged:"Recorded, with nothing further done.",
    running:"The decided action is running now.",
    queued:"Decided, and waiting for a worker.",
    received:"Arrived. No decision recorded yet."
  }
};
// The sentence for a word, or '' when there is none: an unknown status gets
// no tip rather than a wrong one.
function gloss(kind, key){
  const group=GLOSSARY[kind];
  return (group&&Object.prototype.hasOwnProperty.call(group, key))?group[key]:'';
}
// The same, as a title attribute ready to drop into a tag: ' title="…"' or ''.
function glossAttr(kind, key){ const t=gloss(kind, key); return t?` title="${esc(t)}"`:''; }

// ---- sweep reports that are a document (CFOP-708) -------------------------
// A morning summary is stored as a sweep report: its one "finding" is the
// first 500 characters of a markdown document, and the document itself rides
// in sweep_meta.full_text. The fragment is what both pages that show the
// latest sweep used to print, as text: markdown source on one line, cut
// mid-word. This is the document when the report carries one, else ''; a
// caller that gets one renders it with renderMarkdown inside a .md block
// instead of listing the findings.
function sweepDoc(report){
  const meta=(report&&report.sweep_meta)||{};
  return typeof meta.full_text==='string'?meta.full_text.trim():'';
}

// ---- list kit: sortable headers and search (CFOP-412) ---------------------
// Three list pages (investigations, remediations, events) share one way to
// sort a column and one way to search. The page supplies what each column
// sorts by; the kit owns the header buttons, the aria-sort state, the arrow,
// and remembering the choice. Nothing here runs at load: the page calls
// listKit() once its table exists.

// Pure: a sorted copy of rows. `keys` maps a column name to an accessor
// (a function, or {get}) returning a string, a number or nothing; `state`
// is {key, dir}. Empty values go last whichever way the sort runs — a column
// sorted to find the largest value must not open on a page of blanks — and
// ties keep the incoming order, which is the server's newest-first, so a sort
// by status still reads newest-first within each status. Strings compare
// numerically aware and case-insensitively ("#9" before "#10").
function sortRows(rows, keys, state){
  const get=keyAccessor(keys, state&&state.key);
  if(!get) return rows.slice();
  const dir=(state.dir==='asc')?1:-1;
  const coll=(typeof Intl!=='undefined'&&Intl.Collator)?new Intl.Collator(undefined,{numeric:true,sensitivity:'base'}):null;
  const blank=v=>v==null||v===''||(typeof v==='number'&&isNaN(v));
  const cmp=(a,b)=>{ if(typeof a==='number'&&typeof b==='number') return a-b;
    a=String(a); b=String(b); return coll?coll.compare(a,b):(a<b?-1:a>b?1:0); };
  return rows.map((r,i)=>({r,i,v:get(r)})).sort((x,y)=>{
    const bx=blank(x.v), by=blank(y.v);
    if(bx||by) return bx===by ? x.i-y.i : (bx?1:-1);
    const c=cmp(x.v,y.v);
    return c ? c*dir : x.i-y.i;
  }).map(x=>x.r);
}
function keyAccessor(keys, name){ const k=(keys&&name)?keys[name]:null; if(!k) return null; return typeof k==='function'?k:k.get; }
// A timestamp column sorts by instant, not by text: a bare stamp and a zoned
// one for the same moment are different strings.
function tsKey(iso){ const d=parseTs(iso); return d?d.getTime():null; }

// Client-side search: every word of the query must appear somewhere in the
// row's searchable values, case-insensitively. Words rather than the phrase,
// so "pi4 disk" finds a row whose host is raspberrypi4 and whose trigger
// mentions disk. An empty query matches everything.
function textMatch(q, values){
  const words=String(q||'').toLowerCase().split(/\s+/).filter(Boolean);
  if(!words.length) return true;
  const hay=(Array.isArray(values)?values:[values]).map(v=>v==null?'':String(v)).join('\n').toLowerCase();
  return words.every(w=>hay.indexOf(w)>=0);
}

// Where a page's sort choice is kept: localStorage, per page. It is an
// operator preference rather than a view to paste, and the Events URL
// already carries filters that mean "what the server returns" — a sort there
// would read as a server filter it is not. Nothing is written until a
// header is clicked, so a page sorts the way it always did until then.
const SORT_STORE='cfop.sort.';
// The header buttons inherit the th's type so a sortable header looks like
// the others; the sorted one reads in the primary colour, with an arrow.
const LIST_KIT_CSS='th button.sort{all:unset;cursor:pointer;font:inherit;color:inherit;text-transform:inherit;letter-spacing:inherit}'+
  'th button.sort:hover,th[aria-sort] button.sort{color:var(--text-primary)}'+
  'th button.sort:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}'+
  'th .arrow{font-size:9px}'+
  // A stamp is one token: a narrow column must not break it over two lines.
  '.ts{white-space:nowrap}';
let LIST_KIT_STYLED=false;
function injectListKitCss(){
  if(LIST_KIT_STYLED||!document.createElement||!document.head||!document.head.appendChild) return;
  const st=document.createElement('style'); st.textContent=LIST_KIT_CSS; document.head.appendChild(st); LIST_KIT_STYLED=true;
}

// Wire every <th data-sort="key"> on the page into one sort state.
//   opts.page      name for the remembered choice (cfop.sort.<page>)
//   opts.keys      column name -> accessor, as sortRows takes
//   opts.initial   {key, dir} until the operator chooses
//   opts.dir       first-click direction per key (default asc; a time or id
//                  column says desc so the first click gives newest first)
//   opts.onChange  called after a click; the page paints again
// The page's paint() runs its rows through kit.sort(), so the order holds
// across every repaint — the poll's included — by construction. A header
// naming a key the page did not define throws here, at load, so a typo
// fails the node harness rather than shipping a header that does nothing.
// A page with several header rows naming the same keys shares the one
// state: a click on any of them updates them all.
function listKit(opts){
  const o=opts||{}, keys=o.keys||{}, firstDir=o.dir||{};
  const valid=k=>!!keyAccessor(keys,k);
  const store=SORT_STORE+(o.page||'list');
  let state=null;
  try{ const saved=JSON.parse(localStorage.getItem(store)||'null');
    if(saved&&valid(saved.key)&&(saved.dir==='asc'||saved.dir==='desc')) state={key:saved.key,dir:saved.dir}; }catch(e){ state=null; }
  if(!state){ const i=o.initial||{}; state={key:i.key||null, dir:i.dir==='asc'?'asc':'desc'}; }
  if(state.key&&!valid(state.key)) throw new Error('listKit: unknown sort key '+state.key);
  const heads=document.querySelectorAll?Array.from(document.querySelectorAll('th[data-sort]')):[];
  heads.forEach(th=>{
    const k=th.getAttribute('data-sort');
    if(!valid(k)) throw new Error('listKit: th[data-sort="'+k+'"] names no key');
    th.innerHTML=`<button type="button" class="sort">${esc(th.textContent)}<span class="arrow" aria-hidden="true"></span></button>`;
    th.addEventListener('click', ()=>kit.set(k));
  });
  if(heads.length) injectListKitCss();
  function show(){
    heads.forEach(th=>{
      const on=th.getAttribute('data-sort')===state.key;
      if(on) th.setAttribute('aria-sort', state.dir==='asc'?'ascending':'descending');
      else if(th.removeAttribute) th.removeAttribute('aria-sort');
      const a=th.querySelector?th.querySelector('.arrow'):null;
      if(a) a.textContent=on?(state.dir==='asc'?' ▲':' ▼'):'';
    });
  }
  const kit={
    get state(){ return {key:state.key, dir:state.dir}; },
    sort(rows){ return sortRows(rows, keys, state); },
    // A click on the sorted column reverses it; on another column, that
    // column's first direction.
    set(key, dir){
      if(!valid(key)) throw new Error('listKit: unknown sort key '+key);
      const d=dir||(key===state.key?(state.dir==='asc'?'desc':'asc'):(firstDir[key]||'asc'));
      state={key:key, dir:d};
      try{ localStorage.setItem(store, JSON.stringify(state)); }catch(e){}
      show();
      if(o.onChange) o.onChange(kit.state);
    }
  };
  show();
  return kit;
}

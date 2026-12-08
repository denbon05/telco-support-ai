/* The web chat: the SSE stream of a chat turn and the action card.
 *
 * The backend (api/turn/run.py) sends these events:
 *   {type:"plan", agents:[...]}            the plan: which agents run
 *   {type:"card", pending_id, card}        an action card that waits for a confirmation
 *   {type:"card_answered", pending_id}     a typed message answered that card
 *   {type:"reply", text, sources?}         the final reply
 *   {type:"error", detail}                 the turn failed
 *   {type:"done", trace_id}                the turn ended, its id in the journals
 *
 * A confirmation: POST /api/cards/{pending_id}/decision {"answer":"yes"|"no"}.
 * Leaving the page: DELETE /api/session/{session_id} closes the session.
 */
const BACKEND = 'http://127.0.0.1:8000';

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
// The model replies in markdown: bold and list markers are rendered, the rest is shown as text.
const md = s => esc(s).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/^[-*] /gm, '• ');
const log = $('log');
let sessionId = null;
let busy = false;

function addMsg(cls, text, extra) {
  const div = document.createElement('div');
  div.className = `msg ${cls}`;
  if (cls === 'bot') div.innerHTML = md(text);
  else div.textContent = text;
  if (extra) {
    const src = document.createElement('span');
    src.className = 'src';
    src.textContent = extra;
    div.appendChild(src);
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

function addCard(pendingId, card) {
  const div = document.createElement('div');
  div.className = 'card';
  div.dataset.pendingId = pendingId;
  const rows = Object.entries(card.rows || card)
    .filter(([k, v]) => typeof v !== 'object' && k !== 'action' && k !== 'ttl_sec')
    .map(([k, v]) => `<tr><td>${esc(k)}</td><td><b>${esc(v)}</b></td></tr>`).join('');
  div.innerHTML = `
    <h4>Please confirm</h4>
    <table>${rows}</table>
    <div class="ttl">expires in ${esc(card.ttl_sec || 120)} s · action: ${esc(card.action || '')}</div>
    <div class="btns">
      <button class="yes">Confirm</button>
      <button>Cancel</button>
    </div>`;
  const [yes, no] = div.querySelectorAll('button');
  const decide = async answer => {
    closeCard(pendingId);
    const r = await fetch(`${BACKEND}/api/cards/${pendingId}/decision`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, answer }),
    });
    const data = await r.json();
    addMsg('bot', data.text || `outcome: ${data.outcome || data.detail || '?'}`);
  };
  yes.onclick = () => decide('yes');
  no.onclick = () => decide('no');
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

// An answered card takes no more presses, whether by a button or by a typed answer.
function closeCard(pendingId) {
  const div = log.querySelector(`.card[data-pending-id="${pendingId}"]`);
  if (!div) return;
  div.querySelectorAll('button').forEach(b => b.disabled = true);
  div.classList.add('done');
}

async function openSession() {
  const user = $('user').value;
  const r = await fetch(`${BACKEND}/api/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user }),
  });
  const data = await r.json();
  if (data.error) { addMsg('sys', `couldn't open a session: ${data.error}`); return; }
  sessionId = data.session_id;
  $('session-state').textContent = `session ${sessionId}`;
  $('session-sub').textContent = `${data.name} · ${data.role}`;
  $('text').disabled = false;
  $('send').disabled = false;
  $('tools').innerHTML = `<b>Visible tools (${(data.visible_tools || []).length})</b>` +
    (data.visible_tools || []).map(t => `<div class="t">${esc(t)}</div>`).join('');
  addMsg('sys', `session opened for ${data.name} (${data.role})`);
}

async function send(text) {
  addMsg('user', text);
  busy = true; $('send').disabled = true;
  try {
    const r = await fetch(`${BACKEND}/api/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, message: text }),
    });
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const line = chunk.split('\n').find(l => l.startsWith('data: '));
        if (!line) continue;
        handleEvent(JSON.parse(line.slice(6)));
      }
    }
  } catch (e) {
    addMsg('sys', `network: ${e}`);
  } finally {
    busy = false; $('send').disabled = false;
  }
}

function handleEvent(ev) {
  if (ev.type === 'plan') addMsg('sys', `plan: ${ev.agents.join(' → ')}`);
  else if (ev.type === 'card') addCard(ev.pending_id, ev.card);
  else if (ev.type === 'card_answered') closeCard(ev.pending_id);
  else if (ev.type === 'reply') addMsg('bot', ev.text, ev.sources?.length ? `sources: ${ev.sources.join(', ')}` : null);
  else if (ev.type === 'error') addMsg('sys', `turn failed: ${ev.detail}`);
}

$('form').onsubmit = e => {
  e.preventDefault();
  if (busy || !sessionId) return;
  const text = $('text').value.trim();
  if (!text) return;
  $('text').value = '';
  send(text);
};
$('user').onchange = () => { closeSession(); log.replaceChildren(); openSession(); };
// keepalive lets the request outlive the page; the backend closes a session
// that is left open after an idle timeout anyway.
// Closes the open session on the backend; the backend frees its connections.
function closeSession() {
  if (sessionId === null) return;
  fetch(`${BACKEND}/api/session/${sessionId}`, { method: 'DELETE', keepalive: true });
  sessionId = null;
}

window.addEventListener('pagehide', closeSession);
if (sessionId === null) openSession();

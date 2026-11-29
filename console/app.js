// 机群总控：中心 registry.py 提供的静态页面，没有构建步骤。
// 数据每 5 秒从 api/ 拉一次（相对路径，所以挂在 jarvisx/fleet/ 下也能用）。
import { html, render, useState, useEffect, useMemo, useRef, useCallback } from './vendor/preact-htm.js';
import { marked } from './vendor/marked.js';

// ---- 基础 -------------------------------------------------------------------

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// Agent 写的结果里可能有 HTML，一律当文字显示。链接只放行 http(s)、mailto 和相对地址：
// 先按浏览器的方式解码实体、去掉控制字符再看协议，jav&#x61;script: 这类写法也拦得住。
const decoder = document.createElement('textarea');
function safeUrl(href) {
  decoder.innerHTML = href || '';
  const plain = decoder.value.replace(/[\u0000-\u0020\u007f-\u009f]/g, '');
  const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(plain);
  return !scheme || /^(https?|mailto)$/i.test(scheme[1]);
}
marked.use({
  gfm: true,
  renderer: { html: ({ text }) => esc(text) },
  walkTokens: (token) => { if ((token.type === 'link' || token.type === 'image') && !safeUrl(token.href)) token.href = '#'; },
});
const md = (text) => ({ __html: marked.parse(text || '') });

// 中心设了令牌时，第一次 401 问一次，存在这个浏览器里；同一批请求里别的 401 看到令牌已换就直接重试。
const TOKEN_KEY = 'fleet-token';
async function api(path, { method = 'GET', body, raw } = {}, retried = false) {
  const token = localStorage.getItem(TOKEN_KEY);
  const headers = body && raw === undefined ? { 'Content-Type': 'application/json' } : {};
  if (token) headers.Authorization = 'Bearer ' + token;
  const res = await fetch('api/' + path, {
    method,
    headers,
    body: raw !== undefined ? raw : body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401 && !retried) {
    if (localStorage.getItem(TOKEN_KEY) === token) {
      const typed = window.prompt('这个中心设了令牌，输入令牌（只存在这个浏览器里）');
      if (!typed) throw new Error('没有令牌，看不了');
      localStorage.setItem(TOKEN_KEY, typed.trim());
    }
    return api(path, { method, body, raw }, true);
  }
  if (res.ok && (res.headers.get('Content-Type') || '').startsWith('text/')) return res.text();
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

const STATUS = {
  queued: '排队', running: '在干', blocked: '等审批', done: '完成', failed: '失败', stopped: '已叫停',
};
const STATUS_ORDER = ['running', 'blocked', 'failed', 'done', 'stopped', 'queued'];
const DONE = new Set(['done', 'failed', 'stopped']);
const VIA = { local: '本机', direct: '直连', relay: '中转', runner: '主动连', 'runner-off': 'runner 断' };
// 有 runner 的机器自己来中心取活，不再看中心怎么连它。
const way = (n) => (n.runner ? (n.runner_online ? 'runner' : 'runner-off') : n.via);
const EVENT = {
  join: '加入', leave: '离开', removed: '移出', online: '上线', offline: '离线', ip: 'IP 变化', via: '连法变化',
  queued: '派活', running: '开干', blocked: '等审批', done: '完成', failed: '失败', stopped: '叫停',
  reply: '追问', tidy_failed: '归档失败', kb: '知识中心', runner: 'runner', upgrade: '升级', answer: '审批', note: '备注',
};
const EVENT_TONE = {
  offline: 'bad', failed: 'bad', tidy_failed: 'warn', blocked: 'warn', removed: 'warn', note: 'warn', runner: 'info', answer: 'info',
  done: 'good', online: 'good', join: 'good', running: 'info', queued: 'info', reply: 'info',
};
const LONG_RUN = 60 * 60 * 1000;
const DAY = 24 * 60 * 60 * 1000;
const FROM_CONSOLE = '后台';

let HELP = {};
let OFFSET = 0; // 中心时区（秒）：任务文件里的时间是中心本地时间、不带时区
let SKEW = 0; // 中心时钟 - 浏览器时钟
const serverNow = () => Date.now() + SKEW;

function ts(text) {
  const m = /^(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)$/.exec(text || '');
  return m ? Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]) - OFFSET * 1000 : null;
}
const pad = (n) => String(n).padStart(2, '0');
function clock(ms, seconds = false) {
  if (!ms) return '';
  const d = new Date(ms);
  const sameDay = new Date(serverNow()).toDateString() === d.toDateString();
  return (sameDay ? '' : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} `) + `${pad(d.getHours())}:${pad(d.getMinutes())}` + (seconds ? `:${pad(d.getSeconds())}` : '');
}
function full(ms) {
  if (!ms) return '';
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
function short(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h${Math.floor((sec % 3600) / 60) ? Math.floor((sec % 3600) / 60) + 'm' : ''}`;
  return `${Math.floor(sec / 86400)}d`;
}
function ago(ms) {
  const sec = (serverNow() - ms) / 1000;
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return `${Math.floor(sec / 86400)} 天前`;
}
function taskSpan(t) {
  const start = ts(t.started) || ts(t.created);
  const end = ts(t.finished) || (DONE.has(t.status) ? null : serverNow());
  return start && end ? end - start : null;
}
const kbUrl = (path) => path.split('/').map(encodeURIComponent).join('/');
const agentText = (a) => (a ? (a.backend ? a.backend + ':' : '') + [a.provider, a.model].filter(Boolean).join('/') : '');

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = Object.assign(document.createElement('textarea'), { value: text });
    document.body.append(area);
    area.select();
    document.execCommand('copy');
    area.remove();
  }
  toast('已复制');
}

let toastSink = () => {};
const toast = (text, tone = 'ok') => toastSink({ text, tone, at: Date.now() });

// ---- 路由：#/tasks/12?status=failed ----------------------------------------------

function parseHash() {
  const raw = location.hash.replace(/^#/, '') || '/';
  const [path, q = ''] = raw.split('?');
  const parts = path.split('/').filter(Boolean).map((part) => { try { return decodeURIComponent(part); } catch { return part; } });
  return { parts, query: Object.fromEntries(new URLSearchParams(q)) };
}
function href(path, query = {}) {
  const q = new URLSearchParams(Object.entries(query).filter(([, v]) => v !== undefined && v !== '')).toString();
  return '#' + path + (q ? '?' + q : '');
}
const go = (path, query) => { location.hash = href(path, query); };

function useRoute() {
  const [route, setRoute] = useState(parseHash());
  useEffect(() => {
    const on = () => setRoute(parseHash());
    addEventListener('hashchange', on);
    return () => removeEventListener('hashchange', on);
  }, []);
  return route;
}

// ---- 数据 --------------------------------------------------------------------

function useFleet() {
  const [state, set] = useState({ meta: null, nodes: [], tasks: [], events: [], error: null, at: 0, ready: false });
  const load = useCallback(async () => {
    try {
      const [meta, nodes, tasks, events] = await Promise.all([api('meta'), api('nodes'), api('tasks?limit=5000'), api('events?limit=500')]);
      OFFSET = meta.utc_offset;
      SKEW = meta.now * 1000 - Date.now();
      tasks.sort((a, b) => b.id - a.id);
      set({ meta, nodes, tasks, events, error: null, at: Date.now(), ready: true });
    } catch (error) {
      set((s) => ({ ...s, error: error.message, ready: true }));
    }
  }, []);
  useEffect(() => {
    api('help').then((h) => { HELP = h; }).catch(() => {});
    load();
    const timer = setInterval(() => document.hidden || load(), 5000);
    const wake = () => document.hidden || load();
    document.addEventListener('visibilitychange', wake);
    return () => { clearInterval(timer); document.removeEventListener('visibilitychange', wake); };
  }, []);
  return [state, load];
}

function attention(tasks) {
  const now = serverNow();
  return tasks.filter((t) => {
    if (t.status === 'blocked') return true;
    if (t.status === 'failed') return now - (ts(t.finished) || ts(t.created)) < DAY;
    if (t.status === 'running') return (taskSpan(t) || 0) > LONG_RUN;
    return false;
  });
}

// ---- 小部件 ------------------------------------------------------------------

function Tip({ k }) {
  const [side, setSide] = useState('l');
  if (!HELP[k]) return null;
  const place = (e) => setSide(e.currentTarget.getBoundingClientRect().left > innerWidth - 400 ? 'r' : 'l');
  return html`<span class=${'tip tip-' + side} onMouseEnter=${place}>
    <button type="button" class="tip-btn" aria-label=${'说明：' + k} onFocus=${place}>?</button>
    <span class="tip-pop md" role="tooltip" dangerouslySetInnerHTML=${md(HELP[k])}></span>
  </span>`;
}

const Status = ({ s }) => html`<span class=${'st st-' + s}><i></i>${STATUS[s] || s}</span>`;
const Dot = ({ on }) => html`<i class=${'dot ' + (on ? 'dot-on' : 'dot-off')}></i>`;
const Mono = ({ children, title }) => html`<span class="mono" title=${title}>${children}</span>`;
const Via = ({ via }) => html`<span class=${'via via-' + via}>${VIA[via] || via || '—'}</span>`;

function Panel({ title, tip, count, right, children, flush }) {
  return html`<section class=${'panel' + (flush ? ' panel-flush' : '')}>
    <header class="panel-h">
      <h2>${title}</h2>${count !== undefined && html`<span class="count">${count}</span>`}<${Tip} k=${tip || title} />
      <span class="grow"></span>${right}
    </header>
    ${children}
  </section>`;
}

function Pulse({ node, meta }) {
  const age = serverNow() / 1000 - (node.last_seen || 0);
  const limit = meta?.offline_after || 360;
  const left = Math.max(0, 1 - age / limit);
  const tone = !node.online ? 'off' : age < 150 ? 'ok' : 'late';
  return html`<span class=${'pulse pulse-' + tone} title=${`最近心跳 ${node.last_seen_at || '从未'}；${limit / 60} 分钟没心跳算离线`}>
    <span class="pulse-bar"><span style=${{ transform: `scaleX(${left})` }}></span></span>
    <span class="pulse-age">${node.last_seen ? (node.online ? short(age) : '离线 ' + short(age)) : '从未'}</span>
  </span>`;
}

function Ticks({ tasks }) {
  const last = tasks.slice(0, 10).reverse();
  const empty = 10 - last.length;
  return html`<span class="ticks">
    ${Array.from({ length: empty }, () => html`<span class="tick t-none"></span>`)}
    ${last.map((t) => html`<a class=${'tick t-' + t.status} href=${href('/tasks/' + t.id)} title=${`#${t.id} ${STATUS[t.status]} · ${t.title}`}></a>`)}
  </span>`;
}

function Empty({ children }) {
  return html`<div class="empty">${children}</div>`;
}

function Tabs({ tabs, value, onChange }) {
  return html`<div class="tabs" role="tablist">
    ${tabs.map(([key, label, n]) => html`<button type="button" role="tab" aria-selected=${value === key} class=${'tab' + (value === key ? ' on' : '')} onClick=${() => onChange(key)}>
      ${label}${n ? html`<span class="count">${n}</span>` : ''}
    </button>`)}
  </div>`;
}

function KV({ rows }) {
  return html`<dl class="kv">${rows.filter(Boolean).map(([k, v, tip]) => html`<dt>${k}${tip && html`<${Tip} k=${tip} />`}</dt><dd>${v ?? html`<span class="muted">—</span>`}</dd>`)}</dl>`;
}

// ---- 外框 --------------------------------------------------------------------

function Nav({ route, data }) {
  const need = attention(data.tasks).length;
  const live = data.tasks.filter((t) => !DONE.has(t.status)).length;
  const online = data.nodes.filter((n) => n.online).length;
  const items = [
    ['', '总览', need ? html`<span class="badge badge-warn">${need}</span>` : null],
    ['nodes', '机器', html`<span class="muted">${online}/${data.nodes.length}</span>`],
    ['tasks', '任务', live ? html`<span class="badge">${live}</span>` : null],
    ['events', '事件', null],
    ['kb', '知识中心', null],
  ];
  const here = route.parts[0] || '';
  return html`<nav class="nav">
    <div class="brand"><span class="brand-mark"></span>机群总控</div>
    ${items.map(([key, label, extra]) => html`<a class=${'nav-i' + (here === key ? ' on' : '')} href=${'#/' + key}>${label}<span class="grow"></span>${extra}</a>`)}
    <div class="grow"></div>
    <div class="nav-foot">
      <div>中心 <b>${data.meta?.self || '—'}</b></div>
      <div class="mono muted">${data.meta?.version || ''}</div>
      <div class="mono muted" title="中心数据目录">${data.meta?.home || ''}</div>
    </div>
  </nav>`;
}

function TopBar({ data, onDispatch }) {
  const now = serverNow();
  const t = data.tasks;
  const online = data.nodes.filter((n) => n.online).length;
  const running = t.filter((x) => x.status === 'running' || x.status === 'queued').length;
  const blocked = t.filter((x) => x.status === 'blocked').length;
  const recent = t.filter((x) => DONE.has(x.status) && now - (ts(x.finished) || 0) < DAY);
  const done = recent.filter((x) => x.status === 'done').length;
  const failed = recent.filter((x) => x.status === 'failed').length;
  const [, tick] = useState(0);
  useEffect(() => { const i = setInterval(() => tick((n) => n + 1), 1000); return () => clearInterval(i); }, []);
  const fresh = data.at ? Math.round((Date.now() - data.at) / 1000) : null;
  return html`<header class="top">
    <div class="stats">
      <a class="stat" href="#/nodes"><b class=${online < data.nodes.length ? 'warn' : ''}>${online}<small>/${data.nodes.length}</small></b>在线</a>
      <a class="stat" href=${href('/tasks', { status: 'running' })}><b>${running}</b>在干</a>
      <a class="stat" href=${href('/tasks', { status: 'blocked' })}><b class=${blocked ? 'warn' : ''}>${blocked}</b>等审批</a>
      <span class="stat-sep"></span>
      <span class="stat"><b>${done}</b>24h 完成</span>
      <a class="stat" href=${href('/tasks', { status: 'failed' })}><b class=${failed ? 'bad' : ''}>${failed}</b>24h 失败</a>
    </div>
    <span class="grow"></span>
    ${data.error
      ? html`<span class="conn conn-bad" title=${data.error}>中心连不上 · ${data.error.slice(0, 40)}</span>`
      : html`<span class="conn">${fresh === null ? '加载中' : fresh < 2 ? '刚刷新' : `${fresh} 秒前刷新`}</span>`}
    <button class="btn btn-primary" onClick=${() => onDispatch({})}>派活</button>
  </header>`;
}

// ---- 总览 --------------------------------------------------------------------

function TaskLine({ t, actions, showTo = true }) {
  const span = taskSpan(t);
  return html`<a class="line" href=${href('/tasks/' + t.id)}>
    <${Status} s=${t.status} />
    <${Mono}>#${t.id}<//>
    ${showTo && html`<span class="line-node">${t.to}</span>`}
    <span class="line-title">${t.title}</span>
    <span class="line-meta">${span !== null ? short(span / 1000) : ''}</span>
    ${actions}
  </a>`;
}

function Overview({ data, act }) {
  const need = attention(data.tasks);
  const live = data.tasks.filter((t) => !DONE.has(t.status) && !need.includes(t));
  const byNode = useMemo(() => groupBy(data.tasks, 'to'), [data.tasks]);
  const stop = (e, t) => { e.preventDefault(); act.stop(t); };
  const redo = (e, t) => { e.preventDefault(); act.redo(t); };
  return html`<div class="page">
    <div class="grid-2">
      <${Panel} title="要处理" count=${need.length}>
        ${need.length
          ? need.map((t) => html`<${TaskLine} t=${t} actions=${html`<span class="line-act">
              ${t.status === 'blocked' && html`<span class="hint">${t.backend === 'acp' ? '点开任务审批' : `去 ${t.to} 的 Paseo 里审批`}</span>`}
              ${t.status === 'failed' && html`<button class="btn btn-s" onClick=${(e) => redo(e, t)}>重派</button>`}
              ${t.status === 'running' && html`<button class="btn btn-s" onClick=${(e) => stop(e, t)}>叫停</button>`}
            </span>`} />`)
          : html`<${Empty}>没有要处理的活：没有等审批的，24 小时内没有失败的，也没有跑超过 1 小时的。<//>`}
      <//>
      <${Panel} title="在干" tip="状态" count=${live.length}>
        ${live.length
          ? live.map((t) => html`<${TaskLine} t=${t} actions=${html`<span class="line-act"><button class="btn btn-s" onClick=${(e) => stop(e, t)}>叫停</button></span>`} />`)
          : html`<${Empty}>现在没有在干的活。<//>`}
      <//>
    </div>
    <${Panel} title="机器" count=${data.nodes.length} flush right=${html`<a class="link" href="#/nodes">全部字段 →</a>`}>
      <${NodeTable} nodes=${data.nodes} byNode=${byNode} meta=${data.meta} compact act=${act} />
    <//>
    <div class="grid-2">
      <${Panel} title="最近任务" tip="任务" right=${html`<a class="link" href="#/tasks">全部 →</a>`}>
        ${data.tasks.slice(0, 10).map((t) => html`<${TaskLine} t=${t} />`)}
        ${!data.tasks.length && html`<${Empty}>还没有派过活。<//>`}
      <//>
      <${Panel} title="最近事件" tip="事件" right=${html`<a class="link" href="#/events">全部 →</a>`}>
        <${EventLines} events=${data.events.slice(0, 12)} />
      <//>
    </div>
  </div>`;
}

function groupBy(items, key) {
  const out = {};
  for (const item of items) (out[item[key]] ||= []).push(item);
  return out;
}

// ---- 机器 --------------------------------------------------------------------

function NodeTable({ nodes, byNode, meta, compact, selected, act }) {
  const narrow = Boolean(selected);
  return html`<table class="tbl">
    <thead><tr>
      <th>机器</th>
      <th>连法<${Tip} k="连法" /></th>
      ${!narrow && html`<th>默认 Agent</th>`}
      <th>心跳<${Tip} k="心跳" /></th>
      <th class="num">在跑<${Tip} k="在跑" /></th>
      ${!narrow && html`<th>最近活<${Tip} k="最近活" /></th>`}
      ${!compact && !narrow && html`<th>IP</th><th>标签</th><th>Paseo</th>`}
      ${compact && html`<th>现在在干</th>`}
      ${!narrow && html`<th></th>`}
    </tr></thead>
    <tbody>
      ${nodes.map((n) => {
        const mine = byNode[n.name] || [];
        const doing = mine.find((t) => !DONE.has(t.status));
        return html`<tr class=${(selected === n.name ? 'sel ' : '') + (n.online ? '' : 'is-off')} onClick=${() => go('/nodes/' + n.name)}>
          <td><span class="node-name"><${Dot} on=${n.online} /><b>${n.name}</b><span class="muted plat">${platform(n)}</span></span></td>
          <td><${Via} via=${way(n)} /></td>
          ${!narrow && html`<td><${Mono} title=${n.agent?.mode}>${agentText(n.agent)}<//></td>`}
          <td><${Pulse} node=${n} meta=${meta} /></td>
          <td class="num">${n.running || html`<span class="muted">0</span>`}</td>
          ${!narrow && html`<td><${Ticks} tasks=${mine} /></td>`}
          ${!compact && !narrow && html`
            <td class="mono muted">${(n.ips || []).filter((ip) => !ip.includes(':')).join(' ')}</td>
            <td>${labels(n.labels)}</td>
            <td class="mono muted">${n.paseo_version || ''}</td>`}
          ${compact && html`<td class="ellip">${doing ? html`<a href=${href('/tasks/' + doing.id)} onClick=${(e) => e.stopPropagation()}><${Status} s=${doing.status} /> #${doing.id} ${doing.title}</a>` : html`<span class="muted">空闲</span>`}</td>`}
          ${!narrow && html`<td class="row-act"><button class="btn btn-s btn-ghost" disabled=${!n.online} title=${n.online ? '' : '离线，不能派活'} onClick=${(e) => { e.stopPropagation(); act.dispatch({ to: [n.name] }); }}>派活</button></td>`}
        </tr>`;
      })}
    </tbody>
  </table>`;
}

const platform = (n) => (/darwin/i.test(n.platform || '') ? 'mac' : /linux/i.test(n.platform || '') ? 'linux' : '');
const labels = (obj) => Object.entries(obj || {}).map(([k, v]) => html`<span class="label">${k}=${v}</span>`);

function NodesPage({ data, route, act }) {
  const name = route.parts[1];
  const node = data.nodes.find((n) => n.name === name);
  const byNode = useMemo(() => groupBy(data.tasks, 'to'), [data.tasks]);
  return html`<div class=${'split' + (node ? ' split-open' : '')}>
    <div class="split-list">
      <${Panel} title="机器" count=${data.nodes.length} flush>
        <${NodeTable} nodes=${data.nodes} byNode=${byNode} meta=${data.meta} selected=${node?.name} act=${act} />
      <//>
    </div>
    ${node && html`<${NodeDetail} key=${node.name} node=${node} data=${data} tasks=${byNode[node.name] || []} act=${act} />`}
    ${name && !node && data.ready && html`<div class="split-detail"><${Empty}>机群里没有 ${name}。<//></div>`}
  </div>`;
}

function NodeDetail({ node, data, tasks, act }) {
  const [tab, setTab] = useState('info');
  const [probe, setProbe] = useState(null);
  const events = data.events.filter((e) => e.node === node.name);
  const selfNode = data.nodes.find((n) => n.name === data.meta?.self);
  const hubIp = (selfNode?.ips || []).find((ip) => !ip.includes(':'));
  const a = node.agent || {};
  const joinCmd = `fleet join http://${hubIp || '<中心IP>'}:6780 --name ${node.name} --agent ${agentText(a)}${a.mode ? ' --mode ' + a.mode : ''}${Object.entries(node.labels || {}).map(([k, v]) => ` --label ${k}=${v}`).join('')}`;
  const runProbe = async () => {
    setProbe({ busy: true });
    try { setProbe(await api(`nodes/${node.name}/probe`, { method: 'POST', body: {} })); } catch (e) { setProbe({ ok: false, error: e.message }); }
  };
  const upgrade = async () => {
    try {
      const r = await api(`nodes/${node.name}/upgrade`, { method: 'POST', body: {} });
      toast(r.online ? `${node.name} 的 runner 正在拉最新代码并重启` : `${node.name} 现在没连着，连上后会升级`);
    } catch (e) { toast(e.message, 'bad'); }
  };
  const remove = async () => {
    if (!confirm(`把 ${node.name} 移出机群？\n\n它的心跳会被拒绝，派不了活；在那台机器上重新 fleet join 同一个名字就回来。`)) return;
    try { await api(`nodes/${node.name}/remove`, { method: 'POST', body: {} }); toast(`${node.name} 已移出`); go('/nodes'); act.reload(); } catch (e) { toast(e.message, 'bad'); }
  };
  return html`<aside class="split-detail">
    <header class="detail-h">
      <div class="detail-title">
        <${Dot} on=${node.online} /><h1>${node.name}</h1><${Via} via=${way(node)} />
        <span class="muted">${node.online ? '在线' : '离线'} · ${node.hostname || ''}</span>
        <span class="grow"></span>
        <a class="btn btn-ghost btn-s" href="#/nodes" aria-label="关闭">✕</a>
      </div>
      <div class="actions">
        <button class="btn btn-primary btn-s" disabled=${!node.online} onClick=${() => act.dispatch({ to: [node.name] })}>派活给它</button>
        <button class="btn btn-s" onClick=${runProbe} disabled=${probe?.busy}>${probe?.busy ? '连接中…' : '测连通'}</button><${Tip} k="测连通" />
        <button class="btn btn-s" onClick=${() => copy(joinCmd)} title=${joinCmd}>复制加入命令</button>
        ${node.runner && html`<button class="btn btn-s" onClick=${upgrade}>升级 runner</button><${Tip} k="升级" />`}
        <span class="grow"></span>
        <button class="btn btn-s btn-danger" onClick=${remove}>移出机群</button><${Tip} k="移出机群" />
      </div>
      ${probe && !probe.busy && html`<div class=${'probe ' + (probe.ok ? 'probe-ok' : 'probe-bad')}>
        ${probe.ok
          ? probe.via === 'runner'
            ? html`连上了 · fleet runner ${probe.version} · <b>${probe.ms} ms</b> · Paseo ${probe.paseo_version || '无'} · ${(probe.agents || []).join(' ')}`
            : html`连上了 · ${VIA[probe.via] || probe.via}${probe.fell_back ? '（直连不通，改走中转）' : ''} · <b>${probe.ms} ms</b> · Paseo ${probe.version} · ${(probe.providers || []).join(' ')}`
          : html`连不上：${probe.error}`}
      </div>`}
    </header>
    <${Tabs} value=${tab} onChange=${setTab} tabs=${[['info', '概况'], ['tasks', '任务', tasks.length], ['agents', '实时 Agent'], ['events', '事件', events.length]]} />
    <div class="detail-body">
      ${tab === 'info' && html`
        <div class="hero-row">
          <div><span class="cap">心跳</span><${Pulse} node=${node} meta=${data.meta} /></div>
          <div><span class="cap">在跑</span><b class="big">${node.running || 0}</b></div>
          <div><span class="cap">最近 10 个活</span><${Ticks} tasks=${tasks} /></div>
        </div>
        <${KV} rows=${[
          ['默认 Agent', html`<${Mono}>${agentText(a)}<//>`, '机器'],
          ['权限模式', a.mode && html`<${Mono}>${a.mode}<//>`],
          ['连法', node.runner
            ? html`<${Via} via=${way(node)} /> <span class="mono muted">fleet runner ${node.runner} · ${node.runner_online ? (node.polled_ago != null ? `${node.polled_ago} 秒前来取过活` : '连着') : '最近没来取活'}</span>`
            : html`<${Via} via=${node.via} /> <span class="mono muted">${node.via === 'relay' ? '配对链接（不展示）' : node.endpoint || '本机 daemon'}</span>`, '连法'],
          ['可用 Agent', (node.agents || []).length ? node.agents.map((p) => html`<span class="label">${p}</span>`) : html`<span class="muted">没有 runner 上报</span>`, '可用 Agent'],
          ['Paseo 监听', html`<${Mono}>${node.listen}<//>`],
          ['IP', (node.ips || []).map((ip) => html`<div class="mono">${ip}</div>`)],
          ['平台', node.platform],
          ['主机名', html`<${Mono}>${node.hostname}<//>`],
          ['Paseo 版本', html`<${Mono}>${node.paseo_version}<//>`],
          ['server_id', html`<${Mono}>${node.server_id}<//>`],
          ['可用 CLI', (node.providers || []).length ? node.providers.map((p) => html`<span class="label">${p}</span>`) : html`<span class="muted">心跳里没有（Paseo 没报）</span>`],
          ['标签', labels(node.labels)],
          ['工作目录', html`<${Mono}>${node.cwd}<//>`, '工作目录'],
          ['加入时间', node.joined_at && html`<${Mono}>${full(ts(node.joined_at))}<//>`],
          ['最近心跳', node.last_seen && html`<${Mono}>${full(node.last_seen * 1000)}<//>`],
        ]} />`}
      ${tab === 'tasks' && (tasks.length ? tasks.map((t) => html`<${TaskLine} t=${t} showTo=${false} />`) : html`<${Empty}>还没派过活给它。<//>`)}
      ${tab === 'agents' && html`<${LiveAgents} node=${node} />`}
      ${tab === 'events' && html`<${EventLines} events=${events} hideNode />`}
    </div>
  </aside>`;
}

function LiveAgents({ node }) {
  const [state, setState] = useState({ busy: true });
  const load = async () => {
    setState((s) => ({ ...s, busy: true }));
    try { setState({ items: await api(`nodes/${node.name}/agents`) }); } catch (e) { setState({ error: e.message }); }
  };
  useEffect(() => { load(); }, [node.name]);
  const items = state.items || [];
  const order = { running: 0, idle: 1 };
  items.sort((x, y) => (order[x.status] ?? 2) - (order[y.status] ?? 2));
  return html`<div>
    <div class="subbar">
      <span class="muted">${state.busy ? '正在问 ' + node.name + '…' : state.error ? '' : `${items.length} 个，在跑 ${items.filter((i) => i.status === 'running').length}`}</span>
      <${Tip} k="实时 Agent" /><span class="grow"></span>
      <button class="btn btn-s" onClick=${load} disabled=${state.busy}>刷新</button>
    </div>
    ${state.error && html`<div class="probe probe-bad">${state.error}</div>`}
    <table class="tbl tbl-tight">
      <tbody>${items.map((a) => html`<tr>
        <td><span class=${'st st-' + (a.status === 'running' ? 'running' : a.status === 'idle' ? 'stopped' : 'failed')}><i></i>${a.status}</span></td>
        <td class="ellip" title=${a.name}>${a.labels?.fleet_task ? html`<a href=${href('/tasks/' + a.labels.fleet_task)}>#${a.labels.fleet_task}</a> ` : ''}${a.name}</td>
        <td class="mono muted">${a.provider}</td>
        <td class="mono muted ellip" title=${a.cwd}>${(a.cwd || '').replace(/^\/(home|Users|data00\/home)\/[^/]+/, '~')}</td>
        <td class="muted nowrap">${a.created}</td>
      </tr>`)}</tbody>
    </table>
  </div>`;
}

// ---- 任务 --------------------------------------------------------------------

function TasksPage({ data, route, act }) {
  const id = route.parts[1];
  const q = route.query;
  const setQ = (patch) => go('/tasks' + (id ? '/' + id : ''), { ...q, ...patch });
  const [words, setWords] = useState(q.q || '');
  const [hits, setHits] = useState(null); // 服务端搜到的编号；搜标题、原文、完整结果和往来
  useEffect(() => {
    if (!words.trim()) { setHits(null); return undefined; }
    const timer = setTimeout(() => {
      api(`tasks?limit=100000&q=${encodeURIComponent(words.trim())}`)
        .then((found) => setHits({ words, ids: new Set(found.map((t) => String(t.id))) })).catch(() => {});
    }, 250);
    return () => clearTimeout(timer);
  }, [words, data.tasks.length]);
  const search = useRef();
  useEffect(() => {
    const key = (e) => {
      if (e.key === '/' && !/INPUT|TEXTAREA/.test(document.activeElement?.tagName)) { e.preventDefault(); search.current?.focus(); }
      if (e.key === 'Escape' && id && !/INPUT|TEXTAREA/.test(document.activeElement?.tagName)) go('/tasks', q);
    };
    addEventListener('keydown', key);
    return () => removeEventListener('keydown', key);
  }, [id, q]);

  const scoped = data.tasks.filter((t) => (!q.to || t.to === q.to) && (!q.from || t.from === q.from) && (!q.batch || t.batch === q.batch)
    && (!words.trim() || (hits?.words === words ? hits.ids.has(String(t.id)) : `${t.title} ${t.result}`.toLowerCase().includes(words.trim().toLowerCase()))));
  const counts = groupBy(scoped, 'status');
  const shown = q.status ? counts[q.status] || [] : scoped;
  const froms = [...new Set(data.tasks.map((t) => t.from))].sort();
  const selected = id && data.tasks.find((t) => String(t.id) === id);

  return html`<div class=${'split' + (id ? ' split-open split-3' : '')}>
    <div class="split-list">
      <section class="panel panel-flush">
        <div class="filters">
          <input ref=${search} class="input search" placeholder="搜标题、原文和结果  /" value=${words} onInput=${(e) => setWords(e.target.value)} />
          <select class="input" value=${q.to || ''} onChange=${(e) => setQ({ to: e.target.value })}>
            <option value="">全部机器</option>${data.nodes.map((n) => html`<option value=${n.name}>${n.name}</option>`)}
          </select>
          <select class="input" value=${q.from || ''} onChange=${(e) => setQ({ from: e.target.value })}>
            <option value="">全部发起方</option>${froms.map((f) => html`<option value=${f}>${f}</option>`)}
          </select>
          ${q.batch && html`<button class="chip chip-on" onClick=${() => setQ({ batch: '' })}>批次 ${q.batch} ✕</button>`}
        </div>
        <div class="filters filters-status">
          <button class=${'chip' + (!q.status ? ' chip-on' : '')} onClick=${() => setQ({ status: '' })}>全部 <span class="count">${scoped.length}</span></button>
          ${STATUS_ORDER.map((s) => html`<button class=${'chip chip-' + s + (q.status === s ? ' chip-on' : '')} onClick=${() => setQ({ status: q.status === s ? '' : s })} disabled=${!counts[s]}>
            <i></i>${STATUS[s]} <span class="count">${counts[s]?.length || 0}</span></button>`)}
          <${Tip} k="状态" />
        </div>
        ${id ? html`<div class="rows">${shown.map((t) => html`<${TaskRow} t=${t} on=${String(t.id) === id} query=${q} />`)}</div>`
             : html`<${TaskTable} tasks=${shown} query=${q} setQ=${setQ} />`}
        ${!shown.length && html`<${Empty}>没有符合条件的活。<//>`}
      </section>
    </div>
    ${id && html`<${TaskDetail} key=${id} id=${id} brief=${selected} data=${data} act=${act} back=${() => go('/tasks', q)} />`}
  </div>`;
}

function TaskTable({ tasks, query, setQ }) {
  return html`<table class="tbl">
    <thead><tr><th>编号</th><th>状态</th><th>目标</th><th>任务</th><th>结果</th><th>发起</th><th class="num">轮次</th><th class="num">耗时</th><th>创建</th><th>批次<${Tip} k="批次" /></th></tr></thead>
    <tbody>${tasks.map((t) => {
      const span = taskSpan(t);
      return html`<tr onClick=${() => go('/tasks/' + t.id, query)}>
        <td class="mono">#${t.id}</td>
        <td><${Status} s=${t.status} /></td>
        <td><b>${t.to}</b></td>
        <td class="ellip w-title" title=${t.title}>${t.title}</td>
        <td class="ellip w-result muted" title=${t.result}>${DONE.has(t.status) ? firstLine(t.result) : ''}</td>
        <td class="mono muted nowrap">${t.from}</td>
        <td class="num">${t.rounds > 1 ? t.rounds : html`<span class="muted">1</span>`}</td>
        <td class="num mono">${span !== null ? short(span / 1000) : ''}</td>
        <td class="mono muted nowrap" title=${full(ts(t.created))}>${clock(ts(t.created))}</td>
        <td>${t.batch && html`<button class="label label-btn" onClick=${(e) => { e.stopPropagation(); setQ({ batch: t.batch }); }}>${t.batch}</button>`}</td>
      </tr>`;
    })}</tbody>
  </table>`;
}

const firstLine = (text) => (text || '').replace(/[#*`>|]/g, '').split('\n').map((s) => s.replace(/^\s*([-+]|\d+\.)\s+/, '').trim()).find(Boolean) || '';

function TaskRow({ t, on, query }) {
  const span = taskSpan(t);
  return html`<a class=${'row' + (on ? ' on' : '')} href=${href('/tasks/' + t.id, query)}>
    <div class="row-1"><${Status} s=${t.status} /><${Mono}>#${t.id}<//><span class="ellip">${t.title}</span></div>
    <div class="row-2 muted"><b>${t.to}</b><span>${clock(ts(t.created))}</span>${span !== null && html`<span class="mono">${short(span / 1000)}</span>`}${t.rounds > 1 && html`<span>${t.rounds} 轮</span>`}</div>
  </a>`;
}

function TaskDetail({ id, brief, data, act, back }) {
  const [task, setTask] = useState(null);
  const [error, setError] = useState(null);
  const [tab, setTab] = useState('result');
  const [reply, setReply] = useState('');
  const [sending, setSending] = useState(false);
  const box = useRef();
  const load = useCallback(() => api('tasks/' + id).then((t) => { setTask(t); setError(null); }).catch((e) => setError(e.message)), [id]);
  // 跟着全局轮询刷新：列表里的状态一变，详情也跟上。
  useEffect(() => { load(); }, [id, brief?.status, brief?.rounds, data.at]);
  if (error && !task) return html`<div class="split-detail"><${Empty}>${error}<//></div>`;
  if (!task) return html`<div class="split-detail"><${Empty}>加载中…<//></div>`;

  const done = DONE.has(task.status);
  const canReply = done && Boolean(task.session); // never dispatched → nothing to follow up with
  const ask = (() => { try { return JSON.parse(task.ask || 'null'); } catch { return null; } })();
  const answer = async (option) => {
    try { await api(`tasks/${id}/answer`, { method: 'POST', body: { request: ask.id, option, from: FROM_CONSOLE } }); toast(`#${id} 已审批`); act.reload(); load(); } catch (e) { toast(e.message, 'bad'); }
  };
  const span = taskSpan(task);
  const rounds = (task.history.match(/^### 追问/gm) || []).length;
  const send = async () => {
    if (!reply.trim()) return;
    setSending(true);
    try { await api(`tasks/${id}/reply`, { method: 'POST', body: { prompt: reply, from: FROM_CONSOLE } }); setReply(''); toast(`#${id} 追问已发出`); act.reload(); load(); } catch (e) { toast(e.message, 'bad'); }
    setSending(false);
  };
  return html`<div class="split-detail split-detail-task">
    <div class="task-main">
      <header class="detail-h">
        <div class="detail-title">
          <${Mono}>#${task.id}<//><${Status} s=${task.status} />
          <span class="muted">${task.from} → <a href=${'#/nodes/' + task.to}><b>${task.to}</b></a></span>
          <span class="grow"></span>
          <button class="btn btn-ghost btn-s" onClick=${back} aria-label="关闭" title="Esc">✕</button>
        </div>
        <h1 class="task-title">${task.title}</h1>
        <div class="actions">
          <button class="btn btn-s" disabled=${!canReply} title=${canReply ? '' : done ? '没派出去，不能追问，用「再派一次」' : '还在干的活不能追问，先等或者叫停'} onClick=${() => box.current?.focus()}>追问</button>
          <button class="btn btn-s" disabled=${done} onClick=${() => act.stop(task)}>叫停</button><${Tip} k="叫停" />
          <button class="btn btn-s" onClick=${() => act.redo(task)}>再派一次…</button>
          <button class="btn btn-s" onClick=${() => act.dispatch({ to: [], from_task: task.id, title: '' })}>转派…</button><${Tip} k="转派" />
          <span class="grow"></span>
          <button class="btn btn-s btn-ghost" onClick=${() => copy(`fleet show ${task.id}`)}>复制 fleet show</button>
        </div>
      </header>
      ${task.status === 'blocked' && html`<div class="probe probe-wait">
        ${ask
          ? html`<b>等审批</b> <span class="mono">${ask.title}</span><div class="actions">${ask.options.map((o) => html`<button class=${'btn btn-s' + (/allow|approve/i.test(o.kind + o.id) && !/always|amend/i.test(o.kind + o.id) ? ' btn-primary' : '')} onClick=${() => answer(o.id)}>${o.name}</button>`)}</div>`
          : html`<b>等审批</b> 去 ${task.to} 的 Paseo 里点`}
      </div>`}
      <${Tabs} value=${tab} onChange=${setTab} tabs=${[
        ['result', done ? '结果' : '结果（还没完成）'], ['history', '往来', rounds || ''], ['prompt', '任务原文'], ['logs', '过程'], ['raw', '原始记录'],
      ]} />
      <div class="detail-body">
        ${tab === 'result' && html`<div class="tab-tip"><${Tip} k="结果" /></div>${done || task.result !== '（还没完成）'
          ? html`<article class="md result" dangerouslySetInnerHTML=${md(task.result)}></article>`
          : html`<${Empty}>${task.to} 还在干，干完后对方 Agent 的最后一条消息会出现在这里。可以先看「过程」。<//>`}`}
        ${tab === 'history' && html`<div class="tab-tip"><${Tip} k="往来" /></div>${task.history ? html`<article class="md" dangerouslySetInnerHTML=${md(task.history)}></article>` : html`<${Empty}>没有追问过。<//>`}`}
        ${tab === 'prompt' && html`<article class="md" dangerouslySetInnerHTML=${md(task.prompt)}></article>`}
        ${tab === 'logs' && html`<${TaskLogs} task=${task} />`}
        ${tab === 'raw' && html`<div class="subbar"><span class="mono muted">${task.path}</span><span class="grow"></span><button class="btn btn-s" onClick=${() => copy(task.text)}>复制全文</button></div><pre class="raw">${task.text}</pre>`}
      </div>
      <footer class="composer">
        <textarea ref=${box} class="input" rows="2" placeholder=${canReply ? `追问 ${task.to} 上同一个 Agent（它记得上下文）  ⌘/Ctrl+Enter 发送` : done ? '没派出去，不能追问' : '还在干，干完才能追问'} disabled=${!canReply || sending}
          value=${reply} onInput=${(e) => setReply(e.target.value)} onKeyDown=${(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send(); }}></textarea>
        <div class="composer-side"><${Tip} k="追问" /><button class="btn btn-primary btn-s" disabled=${!canReply || !reply.trim() || sending} onClick=${send}>${sending ? '发送中…' : '发送'}</button></div>
      </footer>
    </div>
    <aside class="props">
      <${KV} rows=${[
        ['状态', html`<${Status} s=${task.status} />`, '状态'],
        ['目标', html`<a href=${'#/nodes/' + task.to}>${task.to}</a>`],
        ['发起', html`<${Mono}>${task.from}<//>`],
        ['Agent', html`<${Mono}>${task.agent}<//>`],
        ['轮次', task.rounds],
        ['耗时', span !== null && html`<${Mono}>${short(span / 1000)}<//>`],
        ['创建', html`<${Mono}>${full(ts(task.created))}<//>`],
        ['开始', task.started && html`<${Mono}>${full(ts(task.started))}<//>`],
        ['结束', task.finished && html`<${Mono}>${full(ts(task.finished))}<//>`],
        task.batch && ['批次', html`<a href=${href('/tasks', { batch: task.batch })}>${task.batch}</a>`, '批次'],
        ['工作目录', html`<${Mono}>${task.cwd}<//>`, '工作目录'],
        ['会话', task.session && html`<span class="mono muted">${task.backend || 'paseo'} · </span><button class="mono linkish" title="复制" onClick=${() => copy(task.session)}>${task.session.slice(0, 8)}</button>`, '归档'],
        task.from_task && ['转派自', html`<a href=${href('/tasks/' + task.from_task)}>#${task.from_task}</a>`, '转派'],
      ]} />
    </aside>
  </div>`;
}

function TaskLogs({ task }) {
  const [state, setState] = useState({ busy: true });
  const [tail, setTail] = useState(200);
  const load = async () => {
    setState((s) => ({ ...s, busy: true }));
    try { setState({ ...(await api(`tasks/${task.id}/logs?tail=${tail}`)) }); } catch (e) { setState({ error: e.message }); }
  };
  useEffect(() => { load(); }, [task.id, tail, task.status]);
  // 还在干就每 5 秒刷一次，看得到它正在做什么。
  useEffect(() => {
    if (DONE.has(task.status)) return undefined;
    const timer = setInterval(() => document.hidden || api(`tasks/${task.id}/logs?tail=${tail}`).then((r) => setState(r)).catch(() => {}), 5000);
    return () => clearInterval(timer);
  }, [task.id, tail, task.status]);
  const items = state.items || [];
  return html`<div class="logs">
    <div class="subbar">
      <span class="muted">${state.busy ? `正在从 ${task.to} 拉日志…` : state.note || `最近 ${items.length} 条`}</span><${Tip} k="过程" />
      <span class="grow"></span>
      <select class="input input-s" value=${tail} onChange=${(e) => setTail(+e.target.value)}>${[100, 200, 500, 2000].map((n) => html`<option value=${n}>最近 ${n} 条</option>`)}</select>
      <button class="btn btn-s" onClick=${load} disabled=${state.busy}>刷新</button>
    </div>
    ${state.error && html`<div class="probe probe-bad">${state.error}</div>`}
    ${items.map((item) => html`<${LogItem} item=${item} />`)}
  </div>`;
}

function LogItem({ item }) {
  if (item.type === 'assistant_message') return html`<div class="log log-say md" dangerouslySetInnerHTML=${md(item.text)}></div>`;
  if (item.type === 'user_message') return html`<div class="log log-user"><span class="cap">发给它</span><div class="md" dangerouslySetInnerHTML=${md(item.text)}></div></div>`;
  if (item.type === 'tool_call') {
    const text = item.detail?.text || item.detail?.command || '';
    const tone = item.error ? 'bad' : item.status === 'completed' ? '' : 'info';
    return html`<details class=${'log log-tool ' + tone}>
      <summary><span class="mono">${item.name || item.detail?.label}</span><span class="ellip muted">${firstLine(item.metadata?.title || text)}</span><span class="muted">${item.error ? '出错' : item.status === 'completed' ? '' : item.status}</span></summary>
      <pre class="raw">${item.error ? JSON.stringify(item.error, null, 2) + '\n\n' : ''}${text || JSON.stringify(item.detail, null, 2)}</pre>
    </details>`;
  }
  if (item.type === 'reasoning' || item.type === 'thought') return html`<details class="log log-tool"><summary><span class="muted">思考</span><span class="ellip muted">${firstLine(item.text)}</span></summary><pre class="raw">${item.text}</pre></details>`;
  return html`<details class="log log-tool"><summary><span class="mono muted">${item.type}</span></summary><pre class="raw">${JSON.stringify(item, null, 2)}</pre></details>`;
}

// ---- 事件 --------------------------------------------------------------------

function EventLines({ events, hideNode }) {
  if (!events.length) return html`<${Empty}>还没有事件。<//>`;
  return html`<div>${events.map((e) => html`<div class="ev">
    <span class="mono muted ev-at" title=${full(e.ts * 1000)}>${clock(e.ts * 1000)}</span>
    <span class=${'ev-kind tone-' + (EVENT_TONE[e.kind] || 'none')}>${EVENT[e.kind] || e.kind}</span>
    ${!hideNode && html`<a class="ev-node" href=${'#/nodes/' + e.node}>${e.node || ''}</a>`}
    ${e.task ? html`<a class="mono" href=${href('/tasks/' + e.task)}>#${e.task}</a>` : html`<span></span>`}
    <span class="ellip muted" title=${e.text}>${firstLine(e.text)}</span>
  </div>`)}</div>`;
}

function EventsPage({ data, route }) {
  const q = route.query;
  const shown = data.events.filter((e) => (!q.node || e.node === q.node) && (!q.kind || e.kind === q.kind));
  const kinds = [...new Set(data.events.map((e) => e.kind))];
  return html`<div class="page">
    <${Panel} title="事件" count=${shown.length} right=${html`
      <select class="input input-s" value=${q.kind || ''} onChange=${(e) => go('/events', { ...q, kind: e.target.value })}>
        <option value="">全部类型</option>${kinds.map((k) => html`<option value=${k}>${EVENT[k] || k}</option>`)}
      </select>
      <select class="input input-s" value=${q.node || ''} onChange=${(e) => go('/events', { ...q, node: e.target.value })}>
        <option value="">全部机器</option>${data.nodes.map((n) => html`<option value=${n.name}>${n.name}</option>`)}
      </select>`}>
      <${EventLines} events=${shown} />
    <//>
  </div>`;
}

// ---- 知识中心 ------------------------------------------------------------------

function KbPage({ route }) {
  const name = route.parts.slice(1).join('/') || 'README.md';
  const [files, setFiles] = useState([]);
  const [text, setText] = useState(null);
  const [error, setError] = useState(null);
  const [draft, setDraft] = useState(null);
  const [saving, setSaving] = useState(false);
  const loadList = () => api('kb').then(setFiles).catch((e) => setError(e.message));
  useEffect(() => { loadList(); }, []);
  useEffect(() => {
    setText(null); setDraft(null); setError(null);
    let live = true;
    api('kb/' + kbUrl(name)).then((t) => live && setText(t)).catch((e) => live && setError(e.message));
    return () => { live = false; };
  }, [name]);
  const leave = (e) => { if (draft !== null && draft !== text && !confirm('有没保存的修改，放弃吗？')) e.preventDefault(); };
  const save = async () => {
    if (saving || draft === null || draft === text) return;
    setSaving(true);
    try {
      await api('kb/' + kbUrl(name), { method: 'PUT', raw: draft });
      setText(draft); setDraft(null); toast(`已保存 kb/${name}`); loadList();
    } catch (e) { toast(e.message, 'bad'); }
    setSaving(false);
  };
  const meta = files.find((f) => f.path === name);
  const groups = groupBy(files.map((f) => ({ ...f, dir: f.path.includes('/') ? f.path.split('/')[0] : '' })), 'dir');
  return html`<div class="split split-open split-kb">
    <div class="split-list">
      <${Panel} title="知识中心" count=${files.length} flush>
        ${Object.keys(groups).sort().map((dir) => html`
          ${dir && html`<div class="kb-dir">${dir}/</div>`}
          ${groups[dir].map((f) => html`<a class=${'kb-file' + (f.path === name ? ' on' : '')} href=${'#/kb/' + kbUrl(f.path)} onClick=${leave}>
            <span class="ellip">${dir ? f.path.slice(dir.length + 1) : f.path}</span><span class="grow"></span><span class="mono muted">${clock(ts(f.modified))}</span>
          </a>`)}`)}
      <//>
    </div>
    <div class="split-detail">
      <header class="detail-h">
        <div class="detail-title">
          <h1 class="mono kb-name">kb/${name}</h1>
          ${meta && html`<span class="muted">${meta.size} B · ${full(ts(meta.modified))}</span>`}
          <span class="grow"></span>
          ${draft === null
            ? html`<button class="btn btn-s" onClick=${() => copy(`fleet kb ${name}`)}>复制 fleet kb</button>
                   <button class="btn btn-s btn-primary" disabled=${text === null} onClick=${() => setDraft(text)}>编辑</button>`
            : html`<button class="btn btn-s" onClick=${() => setDraft(null)}>取消</button>
                   <button class="btn btn-s btn-primary" disabled=${saving || draft === text} onClick=${save}>${saving ? '保存中…' : '保存'}</button>`}
        </div>
      </header>
      <div class="detail-body">
        ${error ? html`<${Empty}>${error}<//>`
          : text === null ? html`<${Empty}>加载中…<//>`
          : draft !== null ? html`<textarea class="input kb-edit" value=${draft} onInput=${(e) => setDraft(e.target.value)}
              onKeyDown=${(e) => { if (e.key === 's' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); save(); } }}></textarea>`
          : html`<article class="md" dangerouslySetInnerHTML=${md(text)}></article>`}
      </div>
    </div>
  </div>`;
}

// ---- 派活 --------------------------------------------------------------------

function Dispatch({ draft, data, onClose, reload }) {
  const dialog = useRef();
  const [to, setTo] = useState(draft.to || []);
  const [title, setTitle] = useState(draft.title || '');
  const [prompt, setPrompt] = useState(draft.prompt || '');
  const [cwd, setCwd] = useState(draft.cwd || '');
  const [agent, setAgent] = useState(draft.agent || '');
  const [mode, setMode] = useState(draft.mode || '');
  const [keep, setKeep] = useState(Boolean(draft.keep));
  const [session, setSession] = useState('');
  const [open, setOpen] = useState(null); // sessions on the one picked machine
  const [openError, setOpenError] = useState('');
  const [more, setMore] = useState(Boolean(draft.cwd || draft.agent || draft.keep));
  const [busy, setBusy] = useState(false);
  const promptBox = useRef();
  useEffect(() => { dialog.current.showModal(); promptBox.current?.focus(); }, []);
  const single = to.length === 1 ? to[0] : '';
  useEffect(() => {
    setSession(''); setOpen(null); setOpenError('');
    if (!single || !more) return;
    let live = true;
    api(`nodes/${single}/agents`).then((items) => live && setOpen(items))
      .catch((e) => { if (live) { setOpen([]); setOpenError(e.message); } });
    return () => { live = false; };
  }, [single, more]);
  const toggle = (name) => setTo((list) => (list.includes(name) ? list.filter((x) => x !== name) : [...list, name]));
  const online = data.nodes.filter((n) => n.online).map((n) => n.name);
  const submit = async (e) => {
    e.preventDefault();
    if (!to.length || (!prompt.trim() && !draft.from_task)) return;
    setBusy(true);
    const body = { to, prompt, from: FROM_CONSOLE };
    if (draft.from_task) body.from_task = draft.from_task;
    if (title.trim()) body.title = title.trim();
    if (cwd.trim() && !session) body.cwd = cwd.trim();
    if (keep) body.keep = true;
    if (session && single) body.session = session;
    if (agent.trim() && !body.session) {
      const m = /^([a-z]+):(.+)$/.exec(agent.trim());
      const [provider, ...model] = (m ? m[2] : agent.trim()).split('/');
      body.agent = { ...(m ? { backend: m[1] } : {}), provider, ...(model.length ? { model: model.join('/') } : {}), ...(mode.trim() ? { mode: mode.trim() } : {}) };
    }
    try {
      const made = await api('tasks', { method: 'POST', body });
      toast(made.length > 1 ? `已派给 ${made.length} 台：#${made.map((t) => t.id).join(' #')}` : `#${made[0].id} 已派给 ${made[0].to}`);
      reload();
      onClose();
      go(made.length > 1 ? '/tasks' : '/tasks/' + made[0].id, made.length > 1 ? { batch: made[0].batch } : {});
    } catch (err) {
      toast(err.message, 'bad');
      setBusy(false);
    }
  };
  return html`<dialog ref=${dialog} class="dialog" onClose=${onClose} onCancel=${onClose}>
    <form onSubmit=${submit}>
      <header class="dialog-h"><h2>${draft.from_task ? `转派 #${draft.from_task}` : '派活'}</h2><${Tip} k=${draft.from_task ? '转派' : '派活'} /><span class="grow"></span><button type="button" class="btn btn-ghost btn-s" onClick=${onClose}>✕</button></header>
      <div class="field">
        <div class="field-h"><label>派给</label><span class="muted">${to.length ? `选了 ${to.length} 台${to.length > 1 ? '，每台一个活，同一批次' : ''}` : '选一台或多台'}</span><span class="grow"></span>
          <button type="button" class="linkish" onClick=${() => setTo(online)}>全选在线</button><button type="button" class="linkish" onClick=${() => setTo([])}>清空</button></div>
        <div class="pick">
          ${data.nodes.map((n) => html`<button type="button" class=${'pick-i' + (to.includes(n.name) ? ' on' : '')} disabled=${!n.online} aria-pressed=${to.includes(n.name)} onClick=${() => toggle(n.name)}>
            <span class="pick-1"><${Dot} on=${n.online} /><b>${n.name}</b><span class="grow"></span>${n.online ? (n.running ? html`<span class="badge">${n.running} 在跑</span>` : html`<span class="muted">空闲</span>`) : html`<span class="muted">离线</span>`}</span>
            <span class="pick-2 muted mono">${agentText(n.agent)}</span>
            <span class="pick-2">${labels(n.labels)}</span>
          </button>`)}
        </div>
      </div>
      <div class="field">
        <div class="field-h"><label>${draft.from_task ? '补充说明' : '任务'}</label><span class="muted">${draft.from_task ? `#${draft.from_task} 的原文、往来和最新结果会一起带过去；这里写接着要做什么（可不填）` : '目标、背景、输入在哪、交付什么、怎么算做完'}</span></div>
        <textarea ref=${promptBox} class="input prompt" rows=${draft.from_task ? 5 : 12} required=${!draft.from_task} value=${prompt} onInput=${(e) => setPrompt(e.target.value)} placeholder="对方看不到你的对话和文件，写到它单独也能干完。支持 Markdown。"></textarea>
      </div>
      <div class="field">
        <div class="field-h"><label>标题</label><span class="muted">${draft.from_task ? '不填就用补充说明第一行' : '不填就用任务第一行'}</span></div>
        <input class="input" value=${title} onInput=${(e) => setTitle(e.target.value)} />
      </div>
      ${more ? html`<div class="field-row">
          <div class="field"><div class="field-h"><label>工作目录</label><${Tip} k="工作目录" /></div><input class="input mono" placeholder=${session ? '用那个会话自己的目录' : '对方机器上的路径，默认 ~/fleet/work'} value=${session ? '' : cwd} disabled=${Boolean(session)} onInput=${(e) => setCwd(e.target.value)} /></div>
          <div class="field"><div class="field-h"><label>换 Agent</label></div><input class="input mono" placeholder=${session ? '用那个会话自己的 Agent' : '[后端:]provider/model，默认用对方的'} value=${session ? '' : agent} disabled=${Boolean(session)} onInput=${(e) => setAgent(e.target.value)} /></div>
          <div class="field"><div class="field-h"><label>权限模式</label></div><input class="input mono" placeholder="换 Agent 时才用" value=${session ? '' : mode} onInput=${(e) => setMode(e.target.value)} disabled=${Boolean(session) || !agent.trim()} /></div>
        </div>
        <div class="field-row">
          <div class="field"><div class="field-h"><label>交给已有会话</label><span class=${openError ? 'bad' : 'muted'}>${openError ? '读不到会话：' + openError.slice(0, 60) : single ? '不选就新开一个' : '只派给一台时才能选'}</span></div>
            <select class="input" value=${session} disabled=${!single || !open} onChange=${(e) => setSession(e.target.value)}>
              <option value="">${single && !open ? '读取中…' : '新开会话'}</option>
              ${(open || []).map((a) => html`<option value=${a.id}>${a.id.slice(0, 8)} · ${a.status} · ${a.name || a.cwd}</option>`)}
            </select></div>
          <div class="field"><div class="field-h"><label>干完后</label></div>
            <label class="muted"><input type="checkbox" checked=${keep || Boolean(session)} disabled=${Boolean(session)} onChange=${(e) => setKeep(e.target.checked)} /> 保留会话，不归档（默认归档；已有会话一律保留）</label></div>
        </div>`
        : html`<button type="button" class="linkish" onClick=${() => setMore(true)}>工作目录、换 Agent、交给已有会话、不归档…</button>`}
      <footer class="dialog-f">
        <span class="muted">记录人：${FROM_CONSOLE}</span><span class="grow"></span>
        <button type="button" class="btn" onClick=${onClose}>取消</button>
        <button class="btn btn-primary" disabled=${busy || !to.length || (!prompt.trim() && !draft.from_task)}>${busy ? '派出中…' : to.length > 1 ? `派给 ${to.length} 台` : '派出去'}</button>
      </footer>
    </form>
  </dialog>`;
}

// ---- 应用 --------------------------------------------------------------------

function Toasts() {
  const [items, setItems] = useState([]);
  useEffect(() => {
    toastSink = (t) => {
      setItems((list) => [...list, t]);
      setTimeout(() => setItems((list) => list.filter((x) => x !== t)), t.tone === 'bad' ? 6000 : 3000);
    };
  }, []);
  return html`<div class="toasts">${items.map((t) => html`<div class=${'toast toast-' + t.tone}>${t.text}</div>`)}</div>`;
}

function App() {
  const route = useRoute();
  const [data, reload] = useFleet();
  const [draft, setDraft] = useState(null);
  const act = {
    reload,
    dispatch: (d) => setDraft(d),
    redo: (t) => api('tasks/' + t.id).then((full) => {
      const node = data.nodes.find((n) => n.name === t.to) || {};
      const [, agent = '', mode = ''] = (full.agent || '').match(/^(\S+)(?: \((.+)\))?$/) || [];
      const own = full.handoff !== 'yes'; // a handed-over session's agent and cwd were the session's, not a choice
      setDraft({
        to: [t.to], prompt: full.prompt, title: t.title,
        cwd: own && full.cwd !== node.cwd ? full.cwd : '',
        agent: own && agent !== agentText(node.agent) ? agent : '', mode: own && agent !== agentText(node.agent) ? mode : '',
        keep: own && full.keep === 'yes',
      });
    }).catch((e) => toast(e.message, 'bad')),
    stop: async (t) => {
      if (!confirm(`叫停 #${t.id}（${t.to}）？\n\n${t.title}\n\n对方 Agent 会被停掉，已经做的改动不会回滚。`)) return;
      try { await api(`tasks/${t.id}/stop`, { method: 'POST', body: {} }); toast(`#${t.id} 已叫停`); reload(); } catch (e) { toast(e.message, 'bad'); }
    },
  };
  const page = route.parts[0] || '';
  return html`<div class="app">
    <${Nav} route=${route} data=${data} />
    <main class="main">
      <${TopBar} data=${data} onDispatch=${act.dispatch} />
      ${!data.ready ? html`<${Empty}>加载中…<//>`
        : page === 'nodes' ? html`<${NodesPage} data=${data} route=${route} act=${act} />`
        : page === 'tasks' ? html`<${TasksPage} data=${data} route=${route} act=${act} />`
        : page === 'events' ? html`<${EventsPage} data=${data} route=${route} />`
        : page === 'kb' ? html`<${KbPage} route=${route} />`
        : html`<${Overview} data=${data} act=${act} />`}
    </main>
    ${draft && html`<${Dispatch} draft=${draft} data=${data} reload=${reload} onClose=${() => setDraft(null)} />`}
    <${Toasts} />
  </div>`;
}

render(html`<${App} />`, document.getElementById('app'));

const $ = id => document.getElementById(id);
const pages = {
  overview: ['总览', '账户权益、持仓与策略运行状态'],
  positions: ['持仓', '查看各标的成本、市值和浮动盈亏'],
  market: ['行情', '自选报价、日内数据与收盘历史'],
  ticket: ['下单', '预览风控结论后提交 Paper 限价单'],
  open: ['当前委托', '跟踪尚未结束的订单与撤单申请'],
  history: ['历史订单', '按代码、方向、状态和日期筛选'],
  fills: ['成交与流水', 'Alpaca 成交明细和本地账户快照'],
  audit: ['操作记录', '查看预览、确认提交和错误原文'],
};

const state = { csrf: '', user: null, page: 'overview', selected: null, preview: null,
  filters: {}, cursor: {}, next: {}, requests: {}, lastOrder: null, signalView: '', strategyBusy: false };
const usd = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 2});
const decimal = new Intl.NumberFormat('en-US', {maximumFractionDigits: 6});
const beijing = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium'});

function el(tag, label, className) {
  const item = document.createElement(tag);
  if (label !== undefined) item.textContent = label;
  if (className) item.className = className;
  return item;
}

function button(label, action, className = 'quiet') {
  const item = el('button', label, className);
  item.type = 'button';
  item.addEventListener('click', action);
  return item;
}

async function api(path, method = 'GET', payload) {
  const headers = {Accept: 'application/json'};
  if (method !== 'GET') {
    headers['X-CSRF-Token'] = state.csrf;
    if (payload !== undefined) headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, {method, headers, body: payload === undefined ? undefined : JSON.stringify(payload)});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = data.error || `请求失败（HTTP ${response.status}）`;
    const error = new Error(data.upstream_status ? `Alpaca HTTP ${data.upstream_status}\n${message}` : message);
    error.data = data;
    error.status = response.status;
    throw error;
  }
  return data;
}

function errorText(error) {
  return error instanceof TypeError ? '连接交易台失败，请检查网络和服务状态。' : error.message;
}

function reportError(message) {
  $('view-error').textContent = message || '';
  $('view-error').hidden = !message;
}

let snackTimer;
function notice(message, warning) {
  $('snackbar').textContent = warning ? `${message} · ${warning}` : message;
  $('snackbar').hidden = false;
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => { $('snackbar').hidden = true; }, 5200);
}

function asNumber(value) {
  return value === null || value === undefined || value === '' ? NaN : Number(value);
}

function format(value, formatter = usd) {
  const number = asNumber(value);
  return Number.isFinite(number) ? formatter.format(number) : '—';
}

function times(value) {
  const date = new Date(value?.replace(/(\.\d{3})\d+/, '$1'));
  return Number.isNaN(+date) ? [] : [date.toISOString().slice(0, 19).replace('T', ' ') + ' UTC', beijing.format(date) + ' 北京'];
}

function timeCell(value) {
  const [utc, local] = times(value);
  const item = el('span', undefined, 'dual-time');
  item.append(el('span', utc || '—'));
  if (local) item.append(el('small', local));
  return item;
}

const direction = value => ({buy: '买入', sell: '卖出', sell_short: '卖空'}[value] || value || '—');
const orderState = value => ({new: '已接收', accepted: '已受理', filled: '全额成交', canceled: '已撤单',
  expired: '已过期', rejected: '已拒绝', pending_cancel: '撤单处理中',
  pending_new: '待受理', partially_filled: '部分成交', cancel_requested: '已请求撤单'}[value] || value || '—');
const blank = message => el('p', message, 'empty');

function table(target, labels, rows, empty = '暂无记录。') {
  if (!rows.length) { $(target).replaceChildren(blank(empty)); return; }
  const wrapper = el('div', undefined, 'scroller');
  const grid = el('table');
  const head = grid.createTHead().insertRow();
  labels.forEach(label => { const cell = el('th', label); cell.scope = 'col'; head.append(cell); });
  const body = grid.createTBody();
  rows.forEach(values => {
    const row = body.insertRow();
    values.forEach(value => {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? '—';
      if (typeof value === 'string' && value.length > 28) cell.className = 'wrap';
    });
  });
  wrapper.append(grid);
  $(target).replaceChildren(wrapper);
}

function metric(label, value, className) {
  const row = el('div', undefined, 'metric');
  row.append(el('span', label), el('b', value, className));
  return row;
}

function svgItem(tag, attributes) {
  const item = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
  return item;
}

function chart(id, rows, valueKey, timeKey) {
  const points = rows.filter(row => Number.isFinite(asNumber(row[valueKey])) && times(row[timeKey]).length);
  if (!points.length) { $(id).replaceChildren(blank('等待读取可用数据。')); return; }
  const width = 530, height = 170, left = 69, right = 16, top = 12, bottom = 29;
  const values = points.map(row => Number(row[valueKey]));
  const low = Math.min(...values), high = Math.max(...values);
  const padding = Math.max((high - low) * 0.14, Math.abs(high) * 0.0004, 0.01);
  const min = low - padding, max = high + padding;
  const coord = values.map((value, index) => [left + (width - left - right) * index / Math.max(1, points.length - 1),
    top + (height - top - bottom) * (max - value) / (max - min)]);
  const svg = svgItem('svg', {viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': `${points.length} 个价格点`});
  for (let i = 0; i <= 3; i++) {
    const y = top + (height - top - bottom) * i / 3;
    svg.append(svgItem('line', {x1: left, x2: width - right, y1: y, y2: y, class: 'grid-line'}));
    const label = svgItem('text', {x: left - 7, y: y + 4, 'text-anchor': 'end', class: 'axis-text'});
    label.textContent = decimal.format(max - (max - min) * i / 3);
    svg.append(label);
  }
  const coords = coord.map(pair => pair.join(',')).join(' ');
  if (coord.length > 1) {
    const baseline = height - bottom;
    svg.append(svgItem('polygon', {points: `${coord[0][0]},${baseline} ${coords} ${coord.at(-1)[0]},${baseline}`, class: 'chart-fill'}),
      svgItem('polyline', {points: coords, class: 'series'}));
  }
  const [x, y] = coord.at(-1);
  const dot = svgItem('circle', {cx: x, cy: y, r: 4, class: 'chart-dot'});
  const title = svgItem('title', {});
  title.textContent = `${format(values.at(-1))} · ${times(points.at(-1)[timeKey]).join(' / ')}`;
  dot.append(title);
  svg.append(dot);
  const indexes = points.length > 1 ? [0, points.length - 1] : [0];
  indexes.forEach((index, i) => {
    const label = svgItem('text', {x: i ? width - right : left, y: height - 6, 'text-anchor': i ? 'end' : 'start', class: 'axis-text'});
    const sameDay = times(points[0][timeKey])[1].slice(0, 10) === times(points.at(-1)[timeKey])[1].slice(0, 10);
    const local = times(points[index][timeKey])[1];
    label.textContent = sameDay ? `${local.slice(5, 16)} 北京` : `${local.slice(0, 10)} 北京`;
    svg.append(label);
  });
  $(id).replaceChildren(svg);
}

function scope(form, callback) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const submit = form.querySelector('[type="submit"], button:not([type])');
    if (submit?.disabled) return;
    if (submit) submit.disabled = true;
    try { await callback(Object.fromEntries(new FormData(form))); }
    finally { if (submit) submit.disabled = false; }
  });
}

function setLogin(session) {
  state.csrf = session.csrf;
  state.user = session.user || null;
  $('login-view').hidden = Boolean(state.user);
  $('desk').hidden = !state.user;
  $('enroll').hidden = Boolean(state.user) || !session.enroll;
  $('enroll-key').hidden = true;
  $('enroll-key-value').textContent = '';
  $('enroll-qr').removeAttribute('src');
  if (state.user) return;
  $('password-form').hidden = Boolean(session.pending);
  $('totp-form').hidden = !session.pending;
  $('login-heading').textContent = session.pending ? (session.enroll ? '绑定认证器' : '验证动态码') : '登录交易台';
  if (session.enroll) $('enroll-qr').src = '/api/auth/qr';
  (session.pending ? $('totp-form').elements.code : $('password-form').elements.username).focus();
}

$('show-enroll-key').addEventListener('click', async () => {
  const trigger = $('show-enroll-key');
  const csrf = state.csrf;
  trigger.disabled = true;
  $('login-error').textContent = '';
  try {
    const data = await api('/api/auth/qr?format=secret');
    if (csrf !== state.csrf || $('enroll').hidden) return;
    $('enroll-key-value').textContent = data.secret;
    $('enroll-key').hidden = false;
  } catch (error) {
    if (csrf === state.csrf && !$('enroll').hidden) $('login-error').textContent = errorText(error);
  } finally {
    trigger.disabled = false;
  }
});

async function bootstrap() {
  try {
    const current = await api('/api/session');
    setLogin(current);
    if (!current.user) return;
    state.config = current;
    $('desk-version').textContent = current.version;
    $('risk-limits').textContent = `单笔 ≤ ${current.max_qty} 股 · 名义金额 ≤ $${current.max_notional} · 买入至少 $${current.min_buy_notional}`;
    $('btc-strip').hidden = $('strategy-panel').hidden = !current.strategies;
    document.querySelectorAll('[data-symbols]').forEach(select => {
      const choices = select.hasAttribute('data-all') ? [['', '全部']] : [];
      for (const symbol of current.symbols) choices.push([symbol, symbol]);
      select.replaceChildren(...choices.map(([value, label]) => new Option(label, value)));
    });
    navigate('overview');
    void refreshHealth();
    void refreshStrategies();
  } catch (error) { $('login-error').textContent = errorText(error); }
}

scope($('password-form'), async payload => {
  $('login-error').textContent = '';
  try {
    const current = await api('/login', 'POST', payload);
    $('password-form').reset();
    setLogin({...current, pending: true});
  } catch (error) { $('login-error').textContent = errorText(error); }
});

scope($('totp-form'), async payload => {
  $('login-error').textContent = '';
  try {
    await api('/login/totp', 'POST', payload);
    $('totp-form').reset();
    await bootstrap();
  } catch (error) { $('login-error').textContent = errorText(error); }
});

async function logout() {
  try {
    await api('/logout', 'POST', {});
    window.location.reload();
  } catch (error) { notice(errorText(error)); }
}
$('logout').addEventListener('click', logout);
$('back-login').addEventListener('click', logout);

function navigate(page) {
  if (page !== 'ticket') clearPreview();
  state.page = page;
  $('page-title').textContent = pages[page][0];
  $('page-subtitle').textContent = pages[page][1];
  document.querySelectorAll('[data-view]').forEach(view => { view.hidden = view.dataset.view !== page; });
  document.querySelectorAll('#navigation [data-page]').forEach(item => {
    if (item.dataset.page === page) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });
  reportError('');
  void refresh(page);
  if (page === 'overview') void refreshStrategies();
}

document.querySelectorAll('[data-page]').forEach(item => item.addEventListener('click', () => navigate(item.dataset.page)));
document.querySelectorAll('[data-refresh]').forEach(item => item.addEventListener('click', () => { void refresh(state.page); }));

async function refreshHealth() {
  if (!state.user || state.healthBusy) return;
  state.healthBusy = true;
  try {
    const data = await api('/api/health');
    $('health-status').textContent = 'Alpaca 已连接';
    $('health-status').className = 'connection online';
    $('key-tail').textContent = `密钥 ····${data.key_last4}`;
  } catch (error) {
    $('health-status').textContent = 'Alpaca 连接异常';
    $('health-status').className = 'connection offline';
    $('key-tail').textContent = error.data?.key_last4 ? `密钥 ····${error.data.key_last4}` : '';
    $('health-status').title = errorText(error);
  } finally { state.healthBusy = false; }
}

function followPosition(symbol) {
  if (!state.config.symbols.includes(symbol)) return;
  const form = $('fills-filter');
  form.reset();
  form.elements.symbol.value = symbol;
  state.filters.fills = Object.fromEntries(new FormData(form));
  state.cursor.fills = null;
  navigate('fills');
}

function showPositions(positions, summary, equity) {
  const records = positions.filter(p => asNumber(p.qty) !== 0);
  table(summary ? 'positions-summary' : 'positions-table', summary ? ['标的', '数量', '市值'] :
    ['标的', '数量', '成本价', '最新价', '市值', '浮动盈亏', '占比'], records.map(p => {
    const code = state.config.symbols.includes(p.symbol) ? button(p.symbol, () => followPosition(p.symbol), 'quiet symbol-button') : p.symbol;
    if (summary) return [code, p.qty, format(p.market_value)];
    const share = Math.abs(asNumber(p.market_value)) / asNumber(equity);
    return [code, p.qty, format(p.avg_entry_price), format(p.current_price), format(p.market_value), format(p.unrealized_pl),
      Number.isFinite(share) && share >= 0 ? `${(share * 100).toFixed(2)}%` : '—'];
  }), '当前没有持仓。');
}

async function overview() {
  const requests = await Promise.allSettled([api('/api/account'), api('/api/positions'), api('/api/history')]);
  const [account, positions, history] = requests;
  if (account.status === 'fulfilled') {
    const row = account.value;
    $('account-summary').replaceChildren(metric('权益', format(row.equity)), metric('现金', format(row.cash)),
      metric('购买力', format(row.buying_power)), metric('持仓市值', format(row.position_value)),
      metric('当日盈亏', format(row.day_pnl), asNumber(row.day_pnl) < 0 ? 'loss' : 'gain'),
      metric('未完成订单', row.open_orders ?? '—'));
    const last = row.last_snapshot;
    const note = last ? `最近快照 · ${times(last.at).join(' / ')}${last.error ? ` · 失败：${last.error}` : ''}` : '等待账户快照';
    $('snapshot-meta').textContent = note;
    if (row.orders_error && state.page === 'overview') reportError(row.orders_error);
  }
  if (positions.status === 'fulfilled') showPositions(positions.value, true);
  if (history.status === 'fulfilled') chart('equity-chart', history.value, 'equity', 'at');
  const errors = requests.filter(r => r.status === 'rejected').map(r => errorText(r.reason));
  if (errors.length) throw new Error(errors.join('\n'));
}

async function positions() {
  const [holdings, account] = await Promise.allSettled([api('/api/positions'), api('/api/account')]);
  if (holdings.status === 'rejected') throw holdings.reason;
  showPositions(holdings.value, false, account.value?.equity);
  if (account.status === 'rejected') throw account.reason;
}

async function loadMarket() {
  const current = (state.requests.market || 0) + 1;
  state.requests.market = current;
  const rows = await api('/api/watchlist');
  if (current !== state.requests.market) return;
  if (!rows.some(row => row.symbol === state.selected)) state.selected = rows[0]?.symbol;
  $('watchlist').replaceChildren(...rows.map(row => {
    const line = el('div', undefined, 'watch-row');
    const pick = button(row.symbol, () => { state.selected = row.symbol; void refresh('market'); });
    pick.setAttribute('aria-current', String(row.symbol === state.selected));
    line.append(pick, button('移除', async () => {
      try { await api(`/api/watchlist/${row.symbol}`, 'DELETE'); await refresh('market'); }
      catch (error) { reportError(errorText(error)); }
    }, 'quiet danger'));
    return line;
  }));
  const symbol = state.selected;
  $('market-symbol').textContent = symbol || '市场行情';
  if (symbol !== state.renderedMarket) {
    $('quote-summary').replaceChildren();
    $('ohlc').replaceChildren();
    $('price-chart').replaceChildren();
    state.renderedMarket = symbol;
  }
  if (!symbol) { $('quote-summary').replaceChildren(blank('添加自选标的后查看报价。')); return; }
  const [quote, bars] = await Promise.allSettled([api(`/api/quotes/${symbol}`), api(`/api/bars/${symbol}`)]);
  if (current !== state.requests.market) return;
  if (quote.status === 'fulfilled') {
    const q = quote.value.quote;
    $('quote-summary').replaceChildren(metric('买一', format(q.bp, decimal)), metric('卖一', format(q.ap, decimal)),
      metric('价差', format(asNumber(q.ap) - asNumber(q.bp), decimal)), el('p', times(q.t).join(' / ')));
    const daily = quote.value.daily;
    table('ohlc', ['日内开盘', '最高', '最低', '最近收盘', '时间'], daily ? [[format(daily.o), format(daily.h),
      format(daily.l), format(daily.c), timeCell(daily.t)]] : [], '行情接口暂未返回当日数据。');
  }
  if (bars.status === 'fulfilled') chart('price-chart', bars.value, 'c', 't');
  const errors = [quote, bars].filter(item => item.status === 'rejected').map(item => errorText(item.reason));
  if (errors.length) throw new Error(errors.join('\n'));
}

scope($('add-watch'), async payload => {
  try { await api('/api/watchlist', 'POST', payload); state.selected = payload.symbol; await refresh('market'); }
  catch (error) { reportError(errorText(error)); }
});

function clearPreview() {
  state.preview = null;
  $('confirm-order').hidden = true;
  $('preview-content').className = 'empty';
  $('preview-content').textContent = '填写订单后，先预览再确认。';
}

$('order-form').addEventListener('input', () => { state.orderEdit = (state.orderEdit || 0) + 1; clearPreview(); });
scope($('order-form'), async payload => {
  const edit = state.orderEdit;
  clearPreview(); reportError('');
  try {
    const preview = await api('/api/orders/preview', 'POST', payload);
    if (edit !== state.orderEdit || state.page !== 'ticket') return;
    const order = preview.order;
    state.preview = preview.preview_id;
    $('preview-content').className = '';
    $('preview-content').replaceChildren(el('p', `${order.symbol} · ${direction(order.side)} · ${order.qty} 股 @ ${format(order.limit_price)}`),
      el('p', `名义金额 ${format(preview.notional)}`), el('p', `${preview.risk} 预览有效期 ${preview.expires_in} 秒。`));
    $('confirm-order').hidden = false;
  } catch (error) { reportError(errorText(error)); }
});

$('confirm-order').addEventListener('click', async () => {
  const id = state.preview;
  if (!id) return;
  clearPreview();
  try {
    const result = await api('/api/orders', 'POST', {preview_id: id, confirm: true});
    state.lastOrder = result.id;
    navigate('open');
    notice(`Alpaca 已接收订单 ${result.id}`, result.snapshot_warning);
  } catch (error) { reportError(errorText(error)); }
});

function showDialog(title, lines, actionLabel, action) {
  $('dialog-title').textContent = title;
  $('dialog-content').replaceChildren(...lines.map(line => el('p', line)));
  $('dialog-error').textContent = '';
  const confirm = $('dialog-confirm');
  confirm.hidden = !action;
  confirm.disabled = false;
  if (action) {
    confirm.textContent = actionLabel;
    confirm.onclick = async () => {
      confirm.disabled = true;
      try { await action(); $('action-dialog').close(); }
      catch (error) { $('dialog-error').textContent = errorText(error); }
      finally { confirm.disabled = false; }
    };
  }
  if (!$('action-dialog').open) $('action-dialog').showModal();
}

async function previewCancel(orderId) {
  try {
    const preview = await api(`/api/orders/${orderId}/cancel/preview`, 'POST', {});
    showDialog('撤单预览', [`订单 ${orderId}`, `${preview.order.symbol} · ${direction(preview.order.side)} · ${preview.order.qty} 股`,
      preview.risk], '确认撤单', async () => {
      const result = await api(`/api/orders/${orderId}/cancel`, 'POST', {preview_id: preview.preview_id, confirm: true});
      notice('已向 Alpaca 请求撤单，列表将继续刷新状态。', result.snapshot_warning);
      await refresh('open');
    });
  } catch (error) { reportError(errorText(error)); }
}

function orderRow(order) {
  return [timeCell(order.submitted_at), order.symbol, direction(order.side), order.qty, format(order.limit_price),
    order.filled_qty, orderState(order.status)];
}

async function openOrders() {
  const data = await api('/api/orders?status=open');
  table('open-orders', ['提交时间', '代码', '方向', '数量', '限价', '已成交', '状态', '操作'],
    data.rows.map(order => [...orderRow(order), order.status === 'pending_cancel' ? '撤单确认中' : button('撤单预览', () => previewCancel(order.id), 'quiet danger')]), '暂无未完成订单。');
  if (!state.lastOrder) return;
  const latest = await api(`/api/orders/${state.lastOrder}`);
  $('last-order').textContent = `最新提交 ${latest.symbol} · ${orderState(latest.status)} · Alpaca 订单号 ${latest.id}`;
  $('last-order').hidden = false;
}

function query(name, extra = {}) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries({...state.filters[name], ...extra, cursor: state.cursor[name]})) {
    if (value) params.set(key, value);
  }
  return params.toString();
}

function pager(name, next) { state.next[name] = next; $(`next-${name}`).hidden = !next; }

async function closedOrders() {
  const data = await api(`/api/orders?${query('history', {status: 'closed'})}`);
  table('closed-orders', ['提交时间', '代码', '方向', '数量', '限价', '已成交', '状态'], data.rows.map(orderRow));
  pager('history', data.next_cursor);
}

async function fillHistory() {
  const [fills, history] = await Promise.allSettled([api(`/api/fills?${query('fills')}`), api(`/api/history?${query('cash')}`)]);
  if (fills.status === 'fulfilled') {
    table('fills-table', ['成交时间', '代码', '方向', '数量', '价格', '订单号'], fills.value.rows.map(item =>
      [timeCell(item.transaction_time), item.symbol, direction(item.side), item.qty, format(item.price, decimal), item.order_id]));
    pager('fills', fills.value.next_cursor);
  }
  if (history.status === 'fulfilled') table('cash-table', ['快照时间', '权益', '现金', '购买力', '来源与状态'],
    [...history.value].reverse().map(item => [timeCell(item.at), format(item.equity), format(item.cash), format(item.buying_power),
      item.error || ({startup: '启动快照', scheduled: '定时快照', after_order: '提交后', after_cancel: '撤单请求后'}[item.reason] || item.reason)]));
  const errors = [fills, history].filter(r => r.status === 'rejected').map(r => errorText(r.reason));
  if (errors.length) throw new Error(errors.join('\n'));
}

async function audit() {
  const data = await api(`/api/audit?${query('audit')}`);
  const actions = {order_preview: '下单预览', order_submit: '确认下单', cancel_preview: '撤单预览',
    cancel_submit: '确认撤单', strategy_review: '策略审批'};
  const outcomes = {passed: '通过', accepted: '已受理', requested: '已请求', failed: '失败', confirmed: '已确认', rejected: '已驳回'};
  table('audit-table', ['时间', '用户', '动作', '代码', '方向', '数量', '限价', '发送到 Alpaca', '结果', '订单号 / 客户端号', 'HTTP / 错误'],
    data.rows.map(row => [timeCell(row.at), row.actor, actions[row.action] || row.action, row.symbol, direction(row.side), row.qty,
      format(row.limit_price), row.submitted ? '是' : '否', outcomes[row.result] || row.result,
      row.order_id || row.client_order_id, [row.http_status, row.error].filter(Boolean).join(' · ') || '—']));
  pager('audit', data.next_cursor);
}

const views = {overview, positions, market: loadMarket, open: openOrders, history: closedOrders, fills: fillHistory, audit};
async function refresh(page) {
  if (!state.user || !views[page]) return;
  const generation = (state.requests[`view-${page}`] || 0) + 1;
  state.requests[`view-${page}`] = generation;
  if (page === state.page) reportError('');
  try { await views[page](); }
  catch (error) {
    if (error.status === 401) { window.location.reload(); return; }
    if (page === state.page && generation === state.requests[`view-${page}`]) reportError(errorText(error));
  }
}

for (const [name, page] of [['history', 'history'], ['fills', 'fills'], ['cash', 'fills']]) {
  scope($(`${name}-filter`), async filters => {
    state.filters[name] = filters;
    state.cursor[name] = null;
    await refresh(page);
  });
}
for (const page of ['history', 'fills', 'audit']) $(`next-${page}`).addEventListener('click', () => {
  state.cursor[page] = state.next[page];
  void refresh(page);
});

function reviewSignal(signal, decision) {
  showDialog(decision === 'confirmed' ? '确认策略信号' : '驳回策略信号',
    [`${signal.symbol} · ${direction(signal.side)} · ${signal.proposal}`, signal.reason,
      '本操作只记录人工审批。BTC 和 ETH 订单由独立的执行范围另行确认。'], '保存审批', async () => {
      await api(`/api/strategies/${encodeURIComponent(signal.id)}/review`, 'POST', {decision});
      notice('策略审批已记录。');
      await refreshStrategies();
    });
}

async function refreshStrategies() {
  if (!state.user || !state.config?.strategies || state.strategyBusy) return;
  state.strategyBusy = true;
  try {
    const {status, signals} = await api('/api/strategies');
    const market = {connecting: '连接中', backfilling: '补齐当小时成交', online: '监听中', retrying: '重连中', disabled: '未启用'}[status.market] || status.market;
    $('btc-state').textContent = market;
    $('btc-state').className = `pill ${status.market === 'online' ? 'online' : 'offline'}`;
    const q = status.quote, t = status.trade;
    const values = [];
    if (q) values.push(`买一 ${format(q.bid, decimal)} / 卖一 ${format(q.ask, decimal)}`);
    if (t) values.push(`最近成交 ${format(t.last, decimal)}`);
    $('btc-quote').textContent = values.join(' · ') || status.error || '等待行情';
    const timestampParts = [];
    if (q) timestampParts.push(`报价 ${times(q.at).join(' / ')}`);
    if (t) timestampParts.push(`成交 ${times(t.at).join(' / ')}`);
    $('btc-timestamp').textContent = timestampParts.join(' · ');
    if (state.page !== 'overview') return;
    $('strategy-state').textContent = `待确认 ${signals.filter(s => s.state === 'pending').length}`;
    const fields = [status.error, status.fills_error];
    if (t) fields.push(`当小时起点 ${format(t.open)} · 最高 ${format(t.high)} · 回撤 ${(Number(t.drawdown) * 100).toFixed(3)}% · 涨幅 ${(Number(t.gain) * 100).toFixed(3)}%`);
    $('strategy-meta').textContent = fields.filter(Boolean).join(' · ');
    const signature = JSON.stringify(signals);
    if (signature === state.signalView) return;
    state.signalView = signature;
    table('strategy-list', ['产生时间', '标的', '方向与建议', '触发依据', '审批状态', '操作'], signals.map(s => {
      const actions = el('div');
      if (s.state === 'pending') actions.append(button('预览审批', () => reviewSignal(s, 'confirmed')),
        button('驳回', () => reviewSignal(s, 'rejected'), 'quiet danger'));
      return [timeCell(s.at), s.symbol, `${direction(s.side)} · ${s.proposal}`, s.reason,
        ({pending: '待确认', confirmed: '已确认', rejected: '已驳回'}[s.state] || s.state), actions];
    }), '暂无达到阈值的策略信号。');
  } catch (error) {
    $('btc-state').textContent = '连接异常';
    $('btc-quote').textContent = errorText(error);
  } finally { state.strategyBusy = false; }
}

void bootstrap();
setInterval(() => { if (state.user) { void refresh(state.page); void refreshHealth(); } }, 15000);
setInterval(() => { void refreshStrategies(); }, 2000);

/* Proxy inventory and user-operated browser windows. */

let inventory = [];
let inventoryLoaded = false;
let inventoryPage = 0;
let inventoryRequest = 0;
const INVENTORY_PAGE_SIZE = 25;
const guidedSessions = new Map();

function clearManagementData(){
  ++inventoryRequest;
  inventory = [];
  inventoryLoaded = false;
  inventoryPage = 0;
  guidedSessions.clear();
  guidedId = '';
  rememberGuidedSessions();
  document.querySelectorAll('dialog.local-dialog[open]').forEach(dialog => dialog.close());
  setSource($('inventoryError'), '');
  $('inventoryInput').value = '';
  $('loginLabel').value = '';
  clearAccountList();
  renderInventory();
  renderGuidedSessions();
}

/* pool.js calls this whenever the account list changes. */
function renderManagementAccountOptions(){
  if ($('tab-proxies').classList.contains('active')) renderInventory();
  renderAssignAccounts();
  renderGuidedAccounts();
}

/* ================= 共用 ================= */
function managementError(message){
  const limit = /^List should have at most (\d+) items/.exec(message);
  if (limit) return `一次最多添加 ${limit[1]} 个代理`;
  return /^Value error, /.test(message) ? '代理地址、用户名或密码格式有误，请逐行检查' : serverText(message);
}

/* Rewriting text the page has already translated would make it flicker and be read out again. */
function setSource(element, value, property = 'textContent'){
  if (element.sourceText === value) return false;
  element.sourceText = value;
  element[property] = value;
  return true;
}

/* Sellers reuse one host:port for many usernames, so the end of the username tells proxies apart. */
function routeHtml(proxy){
  const user = proxy.username || '';
  return '<span class="route mono" data-no-i18n><span title="' + esc(proxy.server) + '">' + esc(proxy.server) + '</span>'
    + (user ? '<span class="route-user" title="' + esc(user) + '">' + esc(user.length > 6 ? '…' + user.slice(-6) : user) + '</span>' : '') + '</span>';
}
const routeKey = proxy => proxy ? proxy.server + '\n' + (proxy.username || '') : '';
function usesProxy(account, item){
  // The server compares passwords too: a proxy it counts as unused only shares the address and username.
  return item.account_count !== 0 && routeKey(account.proxy) === routeKey(item.proxy);
}
function matchesTerm(term, values){
  return !term || values.some(value => String(value || '').toLowerCase().includes(term));
}

/* ================= 代理列表 ================= */
function proxyStateLabel(status){
  const labels = {
    unchecked: '未检测',
    healthy: '连接正常',
    quarantined: '已隔离',
    disabled: '已禁用'
  };
  return labels[status] || status;
}

function assignBlocker(item){
  if (!item.enabled) return '代理已禁用，启用并检测通过后才能分配';
  if (item.status === 'healthy') return '';
  return item.status === 'quarantined' ? '代理无法连通，检测通过后才能分配' : '请先检测代理，通过后才能分配';
}

function nextCheckText(timestamp){
  const minutes = Math.ceil((timestamp - Date.now() / 1000) / 60);
  if (minutes <= 1) return '即将自动检测';
  return minutes < 60 ? `${minutes} 分钟后自动检测` : `${Math.round(minutes / 60)} 小时后自动检测`;
}

function inventoryRowHtml(item, users){
  const color = {healthy: 'ok', quarantined: 'bad', unchecked: 'warn'}[item.status] || 'mute';
  const badge = item.testing ? '<span class="badge info">检测中…</span>'
    : '<span class="badge ' + color + '">' + esc(proxyStateLabel(item.status)) + '</span>';
  const waiting = !item.testing && ['quarantined', 'unchecked'].includes(item.status);
  const reason = waiting && item.error ? '<div class="inv-note bad">' + esc(managementError(item.error)) + '</div>' : '';
  const next = waiting ? '<div class="inv-note" data-next="' + Number(item.next_check_at || 0) + '"></div>' : '';
  const tags = users.slice(0, 2).map(a => '<span class="inv-tag" title="' + esc(a.label) + '">' + esc(a.label) + '</span>').join('')
    + (users.length > 2 ? '<span class="inv-tag" title="' + esc(users.slice(2).map(a => a.label).join('\n')) + '">+' + (users.length - 2) + '</span>' : '');
  const off = text => text ? ' disabled title="' + text + '"' : '';
  const noTest = item.enabled ? '' : '代理已禁用，启用后才能检测';
  const inUse = users.length || Number(item.account_count) || 0;
  const noDelete = inUse ? '仍有账号使用此代理，无法删除' : '';
  const checked = Number(item.checked_at) || 0;
  const latency = item.status === 'healthy' && item.latency_ms != null ? Number(item.latency_ms) + ' ms' : '';
  return `
    <td>${item.name ? `<b class="inv-name" data-no-i18n>${esc(item.name)}</b>` : ''}${routeHtml(item.proxy)}</td>
    <td>${badge}${reason}${next}</td>
    <td class="mono${latency ? '' : ' none'}">${latency || '—'}</td>
    <td class="${tags ? '' : inUse ? 'mono' : 'mono none'}">${tags ? `<div class="inv-tags" data-no-i18n>${tags}</div>` : inUse || '—'}</td>
    <td class="mono${checked ? '' : ' none'}" data-ago="${checked}"${checked ? ` title="${fmtTime(checked)}"` : ''}></td>
    <td><div class="acts">
      <button type="button" class="ghost mini act-btn" data-act="test"${item.testing ? ' aria-disabled="true"' : ''}${off(noTest)}><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg><span>检测</span></button>
      <button type="button" class="ghost mini act-btn" data-act="assign"${off(assignBlocker(item))}><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="20" y1="8" x2="20" y2="14"/><line x1="23" y1="11" x2="17" y2="11"/></svg><span>分配</span></button>
      <div class="more-wrap">
        <button type="button" class="ghost mini more-trigger" data-act="menu" aria-label="更多操作" aria-expanded="false" onclick="toggleRowMenu(event, this)">···</button>
        <div class="more-menu" role="menu">
          <button type="button" role="menuitem" data-act="rename">改名</button>
          <button type="button" role="menuitem" data-act="toggle">${item.enabled ? '禁用' : '启用'}</button>
          <div class="menu-sep"></div>
          <button type="button" role="menuitem" class="danger-item" data-act="remove"${off(noDelete)}>删除</button>
        </div>
      </div>
    </div></td>`;
}

/* Replaces only the rows that changed, so refreshing keeps open menus, focus and scroll position. */
function syncInventoryRows(items, usersOf){
  const body = $('inventoryBody');
  const focused = body.contains(document.activeElement) ? document.activeElement : null;
  const focus = focused && {id: focused.closest('tr').dataset.id, act: focused.dataset.act};
  const current = new Map(Array.from(body.rows, row => [row.dataset.id, row]));
  items.forEach((item, index) => {
    const html = inventoryRowHtml(item, usersOf(item));
    let row = current.get(item.id);
    if (!row || (row.sourceText !== html && !row.querySelector('.more-menu.open'))){
      row = document.createElement('tr');
      row.dataset.id = item.id;
      setSource(row, html, 'innerHTML');
    }
    if (!body.rows[index]) body.append(row);
    else if (body.rows[index] !== row) body.rows[index].replaceWith(row);
    row.querySelectorAll('[data-ago]').forEach(cell => setSource(cell, Number(cell.dataset.ago) ? ago(Number(cell.dataset.ago)) : '—'));
    row.querySelectorAll('[data-next]').forEach(cell => setSource(cell, nextCheckText(Number(cell.dataset.next))));
  });
  while (body.rows.length > items.length) body.rows[items.length].remove();
  if (focus?.act && document.activeElement !== focused) focusInventoryRow(focus.id, focus.act);
}

function focusInventoryRow(id, act = 'menu'){
  const row = Array.from($('inventoryBody').rows).find(tr => tr.dataset.id === id);
  row?.querySelector('[data-act="' + act + '"]')?.focus({preventScroll: true});
}

function renderInventory(reset = false){
  if (reset) inventoryPage = 0;
  const term = $('inventorySearch').value.toLowerCase().trim();
  const state = $('inventoryFilter').value;
  const byRoute = new Map();
  for (const account of accounts.filter(a => a.proxy)){
    const key = routeKey(account.proxy);
    byRoute.set(key, [...(byRoute.get(key) || []), account]);
  }
  const usersOf = item => (byRoute.get(routeKey(item.proxy)) || []).filter(account => usesProxy(account, item));
  const rows = inventory.filter(item => (state === 'all' || item.status === state)
    && matchesTerm(term, [item.name, item.proxy.server, item.proxy.username, ...(term ? usersOf(item).map(a => a.label) : [])]));
  const pages = Math.max(1, Math.ceil(rows.length / INVENTORY_PAGE_SIZE));
  inventoryPage = Math.max(0, Math.min(inventoryPage, pages - 1));

  const empty = inventoryLoaded && !inventory.length;
  const filtered = Boolean(term) || state !== 'all';
  $('inventoryEmpty').hidden = !empty;
  $('inventoryView').hidden = empty;
  $('inventoryReset').hidden = !filtered;
  $('inventoryCount').textContent = filtered ? rows.length + ' / ' + inventory.length : inventory.length;
  if (rows.length) syncInventoryRows(rows.slice(inventoryPage * INVENTORY_PAGE_SIZE, (inventoryPage + 1) * INVENTORY_PAGE_SIZE), usersOf);
  else {
    const message = inventoryLoaded ? '没有符合条件的代理' : $('inventoryError').textContent ? '—' : '加载中…';
    $('inventoryBody').innerHTML = '<tr><td colspan="6" class="empty">' + message + '</td></tr>';
  }

  $('inventoryPager').hidden = pages < 2;
  $('inventoryPrev').disabled = inventoryPage === 0;
  $('inventoryNext').disabled = inventoryPage >= pages - 1;
  setSource($('inventoryPageInfo'), `第 ${inventoryPage + 1} / ${pages} 页，共 ${rows.length} 个代理`);
  const first = Math.max(0, Math.min(inventoryPage - 2, pages - 5));
  setSource($('inventoryPages'), Array.from({length: Math.min(5, pages)}, (_, i) => first + i).map(page =>
    `<button type="button" class="pg-btn${page === inventoryPage ? ' active' : ''}"${page === inventoryPage ? ' aria-current="page"' : ''} onclick="goInventoryPage(${page})">${page + 1}</button>`).join(''), 'innerHTML');
}

function goInventoryPage(page){
  const fromNumber = $('inventoryPages').contains(document.activeElement);
  inventoryPage = page;
  renderInventory();
  if (fromNumber) $('inventoryPages').querySelector('.active')?.focus();
}

function resetInventoryFilters(){
  $('inventorySearch').value = '';
  $('inventoryFilter').value = 'all';
  renderInventory(true);
  $('inventorySearch').focus();
}

async function loadProxyInventory(){
  const attempt = ++inventoryRequest;
  const key = KEY;
  try {
    const result = await api('/admin/proxies');
    if (attempt !== inventoryRequest || key !== KEY) return;
    inventory = Array.isArray(result.proxies) ? result.proxies : [];
    inventoryLoaded = true;
    setSource($('inventoryError'), '');
  } catch (error){
    if (attempt !== inventoryRequest || key !== KEY) return;
    setSource($('inventoryError'), '加载失败：' + managementError(error.message));
  }
  renderInventory();
}

setInterval(() => {
  if ($('tab-proxies').classList.contains('active') && authOK) loadProxyInventory();
}, 15000);

/* ================= 代理操作 ================= */
const proxyPath = (id, action = '') => '/admin/proxies/' + encodeURIComponent(id) + action;

/* Runs one change and reloads the list; reports failure where the user is looking. */
async function changeProxy(path, options, done, errorBox){
  const key = KEY;
  if (errorBox) setSource(errorBox, '');
  try {
    const result = await api(path, options);
    if (key !== KEY) return;
    done?.(result);
    return result;
  } catch (error){
    if (key !== KEY) return;
    if (errorBox) setSource(errorBox, managementError(error.message));
    else toast(managementError(error.message), 'bad');
  } finally {
    if (key === KEY) await Promise.all([loadProxyInventory(), loadPool()]);
  }
}

const INVENTORY_ACTIONS = {
  test(item){
    if (item.testing) return;
    item.testing = true;
    renderInventory();
    return changeProxy(proxyPath(item.id, '/test'), {method: 'POST'});
  },
  assign: item => openAssignProxy(item),
  rename: item => openRenameProxy(item),
  toggle(item){
    if (item.enabled && item.account_count
      && !confirm(`有 ${item.account_count} 个账号正在使用此代理，禁用后这些账号将暂停使用。确定禁用吗？`)) return;
    return changeProxy(proxyPath(item.id), {method: 'PATCH', body: JSON.stringify({enabled: !item.enabled})},
      () => toast(item.enabled ? '已禁用' : '已启用', 'ok'));
  },
  remove(item){
    if (!confirm(`确定删除代理「${item.name || item.proxy.server}」？`)) return;
    return changeProxy(proxyPath(item.id), {method: 'DELETE'}, () => toast('已删除', 'ok'));
  }
};
$('inventoryBody').addEventListener('click', event => {
  const button = event.target.closest('button[data-act]');
  const item = button && inventory.find(proxy => proxy.id === button.closest('tr').dataset.id);
  if (!item || !INVENTORY_ACTIONS[button.dataset.act]) return;
  if (button.closest('.more-menu')){
    closeRowMenus();
    focusInventoryRow(item.id); // The menu item is hidden now; dialogs return focus to the menu button.
  }
  INVENTORY_ACTIONS[button.dataset.act](item);
});

function openAddProxies(){
  setSource($('inventoryAddError'), '');
  $('inventoryAddDialog').showModal();
  $('inventoryInput').focus();
}
async function addInventoryProxies(){
  const protocol = $('inventoryProtocol').value;
  const proxies = $('inventoryInput').value.split(/\r?\n/).map(line => line.trim())
    .filter(line => line && !line.startsWith('#')).map(server => ({server: proxyImportServer(server, protocol)}));
  if (!proxies.length) return setSource($('inventoryAddError'), '请输入代理');
  const known = new Set(inventory.map(item => item.id));
  $('inventoryAdd').disabled = true;
  await changeProxy('/admin/proxies', {method: 'POST', body: JSON.stringify({proxies})}, result => {
    $('inventoryAddDialog').close();
    $('inventoryInput').value = '';
    const saved = result.proxies || [];
    const added = saved.filter(item => !known.has(item.id)).length;
    if (saved.length && !added) toast('这些代理都已在列表中', 'warn');
    else toast(added ? `已添加 ${added} 个代理，稍后自动检测` : '代理已保存', 'ok');
  }, $('inventoryAddError'));
  $('inventoryAdd').disabled = false;
}
$('inventoryAddForm').addEventListener('submit', event => { event.preventDefault(); addInventoryProxies(); });
$('inventoryAddDialog').addEventListener('close', () => $('inventoryAddForm').reset());

let renameProxy = null;
function openRenameProxy(item){
  renameProxy = item;
  $('inventoryRenameProxy').innerHTML = routeHtml(item.proxy);
  $('inventoryName').value = item.name || '';
  setSource($('inventoryRenameError'), '');
  $('inventoryRenameDialog').showModal();
  $('inventoryName').select();
}
$('inventoryRenameForm').addEventListener('submit', async event => {
  event.preventDefault();
  $('inventoryRenameSave').disabled = true;
  await changeProxy(proxyPath(renameProxy.id), {method: 'PATCH', body: JSON.stringify({name: $('inventoryName').value.trim()})},
    () => $('inventoryRenameDialog').close(), $('inventoryRenameError'));
  $('inventoryRenameSave').disabled = false;
});

let assignProxy = null;
const assignSelected = new Set();
function openAssignProxy(item){
  if (assignBlocker(item)) return;
  assignProxy = item;
  assignSelected.clear();
  $('assignSearch').value = '';
  $('assignProxy').innerHTML = (item.name ? '<b data-no-i18n>' + esc(item.name) + '</b>' : '') + routeHtml(item.proxy);
  setSource($('assignError'), '');
  $('assignDialog').showModal();
  renderAssignAccounts();
  $('assignSearch').focus();
}
function renderAssignAccounts(){
  if (!$('assignDialog').open) return;
  const box = $('assignAccounts');
  const term = $('assignSearch').value.toLowerCase().trim();
  const using = account => usesProxy(account, assignProxy);
  const rows = accounts.filter(a => matchesTerm(term, [a.label, a.id, a.proxy?.server, a.proxy?.username]));
  const html = rows.map(a => `<label class="assign-row">
      <input type="checkbox" value="${esc(a.id)}"${using(a) ? ' disabled' : ''}>
      <span class="assign-name" title="${esc(a.id)}" data-no-i18n>${esc(a.label)}</span>
      ${a.enabled ? '' : '<span class="badge mute">已禁用</span>'}
      <span class="assign-now">${using(a) ? '<span class="badge ok">已使用此代理</span>' : a.proxy ? routeHtml(a.proxy) : '默认网络'}</span>
    </label>`).join('') || '<div class="empty">没有符合条件的账号</div>';
  const scroll = box.scrollTop;
  const focused = box.contains(document.activeElement) ? document.activeElement.value : '';
  if (setSource(box, html, 'innerHTML')) box.scrollTop = scroll;
  for (const input of box.querySelectorAll('input')){
    input.checked = input.disabled || assignSelected.has(input.value);
    if (focused && input.value === focused) input.focus({preventScroll: true});
  }
  const selected = accounts.filter(a => assignSelected.has(a.id));
  const replaced = selected.filter(a => a.proxy).length;
  setSource($('assignCount'), `已选择 ${selected.length} 个账号`);
  setSource($('assignReplace'), replaced ? `其中 ${replaced} 个会更换现有代理` : '');
  $('assignShared').classList.toggle('warn', selected.length + accounts.filter(using).length > 1);
  $('assignSave').disabled = !selected.length;
}
$('assignAccounts').addEventListener('change', event => {
  assignSelected[event.target.checked ? 'add' : 'delete'](event.target.value);
  renderAssignAccounts();
});
async function bindInventoryProxy(){
  const account_ids = accounts.map(a => a.id).filter(id => assignSelected.has(id));
  if (!account_ids.length) return;
  $('assignSave').disabled = true;
  await changeProxy(proxyPath(assignProxy.id, '/assign'), {method: 'POST', body: JSON.stringify({account_ids})}, () => {
    $('assignDialog').close();
    toast(`已把代理分配给 ${account_ids.length} 个账号，请重新检测这些账号`, 'ok');
  }, $('assignError'));
  renderAssignAccounts();
}
$('assignForm').addEventListener('submit', event => { event.preventDefault(); bindInventoryProxy(); });
for (const id of ['assignDialog', 'inventoryRenameDialog']) $(id).addEventListener('close', () => {
  // The row may have been redrawn while the dialog was open.
  if (document.activeElement === document.body) focusInventoryRow((id === 'assignDialog' ? assignProxy : renameProxy)?.id, id === 'assignDialog' ? 'assign' : 'menu');
});

/* ================= 浏览器登录 ================= */
let guidedId = '';     // window shown in the dialog
let guidedBusy = '';   // request in progress: start, save or cancel
const GUIDED_STORE = 'muse2api_guided';
const guidedIsOpen = session => ['browser_open', 'cleanup_pending'].includes(session?.status);

/* Reloading the page (or switching language) must not lose a window that is still open. */
function rememberGuidedSessions(){
  sessionStorage.setItem(GUIDED_STORE, JSON.stringify([...guidedSessions.values()].filter(guidedIsOpen)));
}
try {
  for (const session of JSON.parse(sessionStorage.getItem(GUIDED_STORE)) || []) guidedSessions.set(session.session_id, session);
} catch (e) { /* Nothing usable was stored. */ }

function openGuidedLogin(accountId){
  const id = typeof accountId === 'string' ? accountId : '';
  for (const [key, session] of guidedSessions) if (!guidedIsOpen(session)) guidedSessions.delete(key);
  const windows = [...guidedSessions.values()].reverse();
  guidedId = (id ? windows.find(session => session.account_id === id) : windows[0])?.session_id || '';
  $('loginLabel').value = '';
  setSource($('loginError'), '');
  renderGuidedAccounts(id);
  renderGuidedSessions();
  if (!$('loginDialog').open) $('loginDialog').showModal();
  $(guidedId ? 'loginSave' : 'loginAccount').focus();
}

function renderGuidedAccounts(chosen = $('loginAccount').value){
  const select = $('loginAccount');
  setSource(select, '<option value="">新账号</option>' + accounts.map(account =>
    '<option value="' + esc(account.id) + '" data-no-i18n>' + esc(account.label) + '</option>').join(''), 'innerHTML');
  const account = accounts.find(a => a.id === chosen);
  if (select.value !== (account?.id || '')) select.value = account?.id || '';
  $('loginNew').hidden = Boolean(select.value);
  setSource($('loginRoute'), account?.proxy ? '<span>使用该账号的代理：</span> ' + routeHtml(account.proxy) : '使用默认网络，不经过代理。', 'innerHTML');
}
$('loginAccount').addEventListener('change', () => {
  const windowOfAccount = [...guidedSessions.values()].find(session => guidedIsOpen(session) && (session.account_id || '') === $('loginAccount').value);
  guidedId = windowOfAccount?.session_id || '';
  setSource($('loginError'), '');
  renderGuidedAccounts();
  renderGuidedSessions();
});

function guidedStateLabel(status){
  const labels = {
    browser_open: '浏览器已打开，等待手动登录',
    saved: '登录状态已保存，建议现在检测一次账号',
    expired: '等待超时，窗口已关闭，登录状态没有保存',
    closed: '窗口已关闭，登录状态没有保存',
    cancelled: '窗口已关闭，登录状态没有保存',
    cleanup_pending: '正在关闭窗口…',
    failed: '窗口没有正常打开，请重试'
  };
  return labels[status] || status;
}

function renderGuidedSessions(){
  const session = guidedSessions.get(guidedId);
  const open = guidedIsOpen(session);
  const saved = session?.status === 'saved';
  $('loginSteps').hidden = saved;
  $('loginSteps').querySelectorAll('li').forEach((step, index) => {
    step.classList.toggle('done', open && index < 2);
    step.classList.toggle('now', open ? index > 1 : index < 2);
  });
  $('loginChoice').hidden = open;
  $('loginAccount').disabled = $('loginLabel').disabled = Boolean(guidedBusy);

  $('loginState').hidden = !session;
  $('loginState').className = 'login-state ' + (saved ? 'ok' : open ? 'open' : 'bad');
  if (session) {
    $('loginName').textContent = session.label || '';
    setSource($('loginStatus'), guidedBusy === 'save' ? '正在读取登录状态…' : guidedStateLabel(session.status));
  }
  renderGuidedTimer();

  $('loginStart').hidden = open || saved;
  $('loginSave').hidden = $('loginCancel').hidden = !open;
  $('loginTest').hidden = !saved;
  $('loginStart').disabled = $('loginCancel').disabled = Boolean(guidedBusy);
  $('loginSave').disabled = Boolean(guidedBusy) || session?.status !== 'browser_open';
  setSource($('loginStart'), guidedBusy === 'start' ? '正在打开…' : '打开浏览器');
  setSource($('loginDismiss'), saved ? '完成' : open ? '稍后再保存' : '取消');
}
function renderGuidedTimer(){
  const session = guidedSessions.get(guidedId);
  const left = Math.max(0, Math.floor((session?.expires_at || 0) - Date.now() / 1000));
  setSource($('loginTimer'), session?.status === 'browser_open' && session.expires_at
    ? `剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}` : '');
}

async function guidedRequest(action, body){
  if (guidedBusy) return;
  const key = KEY;
  const id = guidedId;
  guidedBusy = action;
  setSource($('loginError'), '');
  renderGuidedSessions();
  try {
    const result = await api('/admin/guided-login/' + action + (body ? '' : '/' + encodeURIComponent(id)),
      {method: 'POST', ...(body && {body: JSON.stringify(body)})});
    if (key !== KEY || authOK === false) return;
    const session = action === 'save' ? {...result.session, session_id: id, status: 'saved', account_id: result.account_id, label: result.label} : result;
    guidedSessions.set(session.session_id, session);
    guidedId = session.session_id;
    rememberGuidedSessions();
    return result;
  } catch (error){
    if (key !== KEY) return;
    if ($('loginDialog').open) setSource($('loginError'), managementError(error.message));
    else toast(managementError(error.message), 'bad');
  } finally {
    guidedBusy = '';
    renderGuidedSessions();
  }
}

async function startGuidedBrowser(){
  const account_id = $('loginAccount').value || null;
  await guidedRequest('start', {account_id, label: account_id ? '' : $('loginLabel').value.trim()});
}
async function cancelGuidedBrowser(){ await guidedRequest('cancel'); }
async function saveGuidedBrowser(){
  const result = await guidedRequest('save');
  if (!result) return pollGuidedSessions(); // The window may have been closed in the meantime.
  toast(result.created ? '已添加新账号' : '已更新账号的登录状态', 'ok');
  await loadPool();
}
function testGuidedAccount(){
  const id = guidedSessions.get(guidedId)?.account_id;
  $('loginDialog').close();
  if (id) testAcc(id);
}

let guidedPolling = false;
async function pollGuidedSessions(){
  const active = [...guidedSessions.values()].filter(guidedIsOpen);
  if (guidedPolling || !authOK || !active.length) return;
  guidedPolling = true;
  try {
    await Promise.all(active.map(async session => {
      let result;
      try { result = await api('/admin/guided-login/status/' + encodeURIComponent(session.session_id)); }
      catch (error){
        if (error.message !== 'Browser session not found.') return;
        result = {...session, status: 'closed'};
      }
      if (guidedSessions.get(session.session_id) === session) guidedSessions.set(session.session_id, result);
    }));
    rememberGuidedSessions();
    renderGuidedSessions();
  } finally { guidedPolling = false; }
}
setInterval(pollGuidedSessions, 3000);
setInterval(() => { if ($('loginDialog').open) renderGuidedTimer(); }, 1000);

renderManagementAccountOptions();
renderGuidedSessions();

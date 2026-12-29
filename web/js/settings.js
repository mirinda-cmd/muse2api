/* ================= 运行设置与连接状态 ================= */
let liveSettings = null;
const settingInputs = () => [...document.querySelectorAll('#liveSettingsForm [name]')];

function renderSettings(d) {
  liveSettings = d;
  for (const el of settingInputs()) {
    const value = d.settings[el.name], own = d.overridden.includes(el.name);
    if (el.type === 'checkbox') el.checked = !!value; else el.value = value;
    el.title = own ? '已在此修改；启动默认值：' + settingText(d.defaults[el.name], el) : '';
  }
  $('liveSettingsReset').style.display = d.overridden.length ? '' : 'none';
  $('noiseMissing').style.display = d.noise_available ? 'none' : '';
}
const settingText = (v, el) => typeof v === 'boolean' ? (v ? '开' : '关') : [...(el.options || [])].find(o => o.value === v)?.text ?? String(v);

async function loadSettings() {
  try { renderSettings(await api('/admin/settings')); } catch (e) { /* 未登录时由顶部横幅提示 */ }
}
async function putSettings(body, done) {
  const button = $('liveSettingsSave'); button.disabled = true;
  try { renderSettings(await api('/admin/settings', { method: 'PUT', body: JSON.stringify(body) })); toast(done, 'ok'); loadStatus(); }
  catch (e) { toast(e.message, 'bad'); }
  finally { button.disabled = false; }
}
function saveSettings() {
  if (!liveSettings) return;
  const changed = {};
  for (const el of settingInputs()) {
    const value = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value;
    if (value === liveSettings.settings[el.name]) continue;
    if (!el.reportValidity()) return;       // 只检查改过的项：环境变量里的值可能超出这里的范围
    changed[el.name] = value;
  }
  if (!Object.keys(changed).length) return toast('没有改动', 'ok');
  if (changed.media_retention_days > 0 &&
      !confirm(`超过 ${changed.media_retention_days} 天的图片和视频会被永久删除，确定吗？`)) return;
  putSettings(changed, '设置已保存并生效');
}
function resetSettings() {
  if (confirm('把这里改过的设置全部恢复为环境变量里的值？'))
    putSettings(Object.fromEntries(liveSettings.overridden.map(k => [k, null])), '已恢复默认');
}

/* 每次刷新总览时更新 */
function renderTransport(t, pool) {
  if (!t) return;
  const direct = t.mode !== 'browser' && t.noise_available;
  $('transportState').textContent = !direct ? '全部通过 Chromium 浏览器'
    : t.noise_paused_sec ? `直连连续失败，暂时改用 Chromium，约 ${Math.ceil(t.noise_paused_sec / 60)} 分钟后重试` : '直连 Muse，不启动浏览器';
  $('transportJobs').textContent = `直连 ${t.jobs.noise} · 浏览器 ${t.jobs.browser} · 直连失败改用浏览器 ${t.jobs.fallback}`;
  $('transportFallback').textContent = t.last_fallback
    ? fmtTime(t.last_fallback.at) + ' · ' + window.t(t.last_fallback.reason) : '—';
  if (pool) $('poolCapacity').textContent = `空闲账号 ${pool.idle} / ${pool.usable} · 视频可用 ${pool.video_idle} · 槽位 ${pool.slots_active} / ${pool.slots}`;
}

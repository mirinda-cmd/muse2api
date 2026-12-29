/** Dependency-free localization test: node tests/test_admin_i18n_vi.mjs */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', 'web/js');
// Same order as index.html: the local dictionary first, then upstream's.
const local = readFileSync(join(root, 'i18n-local.js'), 'utf8');
const source = readFileSync(join(root, 'i18n.js'), 'utf8');
const end = source.indexOf("document.getElementById('langSel').value = LANG;");
assert.ok(end > 0);

function locale(language, stored) {
  const writes = [];
  let reloads = 0;
  const context = vm.createContext({
    navigator: { language },
    localStorage: { getItem: () => stored, setItem: (key, value) => writes.push([key, value]) },
    location: { reload: () => reloads++ },
  });
  const api = vm.runInContext(local + source.slice(0, end) + `
({LANG, t, serverText, setLang, translateTree, I18N_EN, I18N_VI, I18N_LOCAL, I18N_EN_HTML, I18N_VI_HTML,
  I18N_EN_PATTERNS, I18N_VI_PATTERNS, I18N_LOCAL_PATTERNS, I18N_SERVER_ZH})`, context);
  return {...api, writes, reloads: () => reloads};
}

const vi = locale('vi-VN');
assert.equal(vi.LANG, 'vi');
assert.equal(locale('zh-CN').LANG, 'zh');
assert.equal(locale('fr-FR').LANG, 'en');
assert.equal(locale('vi-VN', 'en').LANG, 'en');
assert.equal(locale('en-US', 'vi').LANG, 'vi');
assert.equal(locale('vi-VN', 'zh').LANG, 'zh');
assert.equal(locale('vi-VN', 'invalid').LANG, 'vi');
assert.equal(locale('vi-VN', 'zh').t('账号池'), '账号池');
assert.equal(locale('vi-VN', 'en').t('账号池'), 'Account Pool');
vi.setLang('vi');
assert.deepEqual(vi.writes, [['muse2api_lang', 'vi']]);
assert.equal(vi.reloads(), 1);

const samples = {
  '账号池': 'Tài khoản',
  '运行设置': 'Cài đặt vận hành',
  '代理密码': 'Mật khẩu proxy',
  '已过期': 'Đã hết hạn',
  '  保存  ': '  Lưu  ',
  '成功导入 3 个账号': 'Đã nhập 3 tài khoản',
  '测试失败：未知错误': 'Kiểm tra thất bại: lỗi không rõ',
  '任务 task-01 · 排队中 · 已等待 30 秒': 'Tác vụ task-01 · Đang xếp hàng · đã chờ 30 giây',
  // Names, prompts and Muse's own words stay as they are, even when they equal a dictionary entry.
  '确定删除账号「账号」？此操作不可撤销。': 'Xóa tài khoản “账号”? Không thể hoàn tác.',
  '指定账号 状态 不存在或已禁用': 'Tài khoản 状态 không tồn tại hoặc đã tắt',
  '确定要删除媒体文件「图片」？此操作无法撤销。': 'Xóa tệp “图片”? Không thể hoàn tác.',
  '模型未生成媒体，仅返回文本: 账号': 'Muse không tạo ảnh hay video mà chỉ trả lời: 账号',
  '，账号。过期的账号无法生成，请重新登录一次（约 30 秒）。':
    ': 账号. Tài khoản hết hạn không tạo được nội dung, hãy đăng nhập lại (khoảng 30 giây).',
  'custom-账户名称-123': 'custom-账户名称-123',
  // Notes stored by the server: several parts, several lines, or cut off.
  '⏳ 视频地区受限冷却至 03:58（24h已出 2 条）: 模型未生成媒体，仅返回文本: [MUSE_ERR:REGION] Xin l':
    '⏳ Tạm nghỉ video đến 03:58 do khu vực bị giới hạn (đã tạo 2 video trong 24 giờ): '
    + 'Muse không tạo được (khu vực không được hỗ trợ) Xin l',
  '计划：Free plan\n周限额重置：Jan 5\n额外代币：剩 2B tokens left（已用 0%）':
    'Gói: Miễn phí\nHạn mức tuần đặt lại: Jan 5\nToken bổ sung: còn 2B (đã dùng 0%)',
};
for (const [zh, expected] of Object.entries(samples)) assert.equal(vi.t(zh), expected);
assert.match(vi.t('服务返回网关错误 (HTTP 502)，请稍后重试；持续失败请查看服务器日志'), /HTTP 502/);

// The few English messages of the server become Chinese first, so every language can show them.
for (const [en, zh] of Object.entries(vi.I18N_SERVER_ZH)) {
  assert.equal(vi.serverText(en), zh);
  assert.notEqual(vi.t(zh), zh, 'no Vietnamese text for ' + zh);
  assert.notEqual(locale('en-US').t(zh), zh, 'no English text for ' + zh);
}

assert.deepEqual(Object.keys(vi.I18N_VI_HTML).sort(), Object.keys(vi.I18N_EN_HTML).sort());
const hooks = html => [...html.matchAll(/\b(?:id|href|onclick)="[^"]*"/g)].map(match => match[0]).sort();
for (const key of Object.keys(vi.I18N_EN_HTML)) {
  assert.deepEqual(hooks(vi.I18N_VI_HTML[key]), hooks(vi.I18N_EN_HTML[key]), key);
}
assert.match(vi.I18N_VI_HTML['docs-intro'], /id="dBase"/);
assert.match(vi.I18N_VI_HTML['auth-banner'], /API Key/);
assert.ok(vi.I18N_VI_HTML['extension-upgrade-notice'].includes('href="/admin/extension"'));

const placeholderList = value => [...value.matchAll(/\$\d/g)].map(match => match[0]).sort().join(',');
for (const [zh, translations] of Object.entries(vi.I18N_LOCAL)) {
  assert.ok(translations.length === 2 && translations.every(Boolean), zh);
}
for (const [re, en, translated] of vi.I18N_LOCAL_PATTERNS) {
  assert.equal(placeholderList(translated), placeholderList(en), re);
}
const compiled = ([re, text]) => [new RegExp('^' + re + '$', 's').source, text];
const translatedPatterns = new Map(
  [...vi.I18N_VI_PATTERNS, ...vi.I18N_LOCAL_PATTERNS.map(([re, , text]) => [re, text])].map(compiled));
for (const [{source: re}, en] of vi.I18N_EN_PATTERNS) {
  const translated = translatedPatterns.get(re);
  assert.ok(translated, 'missing Vietnamese pattern ' + re);
  assert.equal(placeholderList(translated), placeholderList(en), re);
}

const markedParent = {tagName: 'SPAN', closest: () => ({})};
const markedText = {nodeType: 3, parentElement: markedParent, nodeValue: '账号'};
vi.translateTree(markedText);
assert.equal(markedText.nodeValue, '账号');
const plainText = {nodeType: 3, parentElement: {tagName: 'SPAN', closest: () => null}, nodeValue: '账号'};
vi.translateTree(plainText);
assert.equal(plainText.nodeValue, 'Tài khoản');

console.log('PASS language selection, UI strings, pattern placeholders, user-data captures, and rich-text IDs');

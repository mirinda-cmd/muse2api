"""Every message the admin page can show must read as one language.

Collects the Chinese source strings from the page and from server errors, runs them
through the page's own t(), and fails when any Chinese is left in English or Vietnamese.
Run directly to list what is missing: python tests/test_admin_i18n_coverage.py
"""
import ast
import json
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
HAN = re.compile(r"[\u3400-\u9fff]")
ATTRS = ("placeholder", "title", "aria-label", "alt")
# Functions whose text ends up on the page: HTTP errors, task errors and account notes.
SERVER_CALLS = {"HTTPException", "ProxyPoolError", "mark", "touch_keepalive"}
SERVER_FILES = ("app.py", "engine.py", "store.py", "proxy.py", "proxy_pool.py", "guided_login.py",
                "noise_client.py", "quota_http.py", "muse_replies.py")

# Pieces the page fills in from a variable: what is shown in full.
SHOWN = {"会话 7d7": "会话 7d · 免密✓", "等 7 个": "acc-1、acc-2 等 7 个"}


class PageText(HTMLParser):
    VOID = {"input", "br", "img", "meta", "link", "hr", "source", "path", "circle", "line",
            "rect", "polyline", "polygon"}

    def __init__(self):
        super().__init__()
        self.stack, self.found = [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        skip = (tag in ("script", "style") or "data-no-i18n" in attrs or "data-i18n" in attrs
                or bool(self.stack and self.stack[-1][1]))
        if not skip or "data-i18n" in attrs:
            self.found += [attrs[a] for a in ATTRS if attrs.get(a)]
        if tag not in self.VOID:
            self.stack.append((tag, skip))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.stack.pop()

    def handle_endtag(self, tag):
        while self.stack and tag not in self.VOID:
            if self.stack.pop()[0] == tag:
                break

    def handle_data(self, data):
        if not (self.stack and self.stack[-1][1]):
            self.found.append(data)


def html_strings(text):
    parser = PageText()
    parser.feed(text)
    return parser.found


def js_strings(source):
    """String literals outside comments as (text, whole message); ${...} becomes a sample value.

    The whole message joins 'a' + value + 'b' the way the page does before showing it.
    """
    out, spans, i, n = [], [], 0, len(source)

    def template(i):
        text = ""
        while i < n and source[i] != "`":
            if source[i] == "\\":
                text += {"n": "\n"}.get(source[i + 1], source[i + 1])
                i += 2
            elif source.startswith("${", i):
                depth, i = 1, i + 2
                while depth:
                    if source[i] in "'\"`":
                        value, i = literal(i)
                        out.append((value, value))
                        continue
                    depth += {"{": 1, "}": -1}.get(source[i], 0)
                    i += 1
                text += "7"
            else:
                text += source[i]
                i += 1
        return text, i + 1

    def literal(i):
        quote = source[i]
        if quote == "`":
            return template(i + 1)
        text, i = "", i + 1
        while source[i] != quote:
            if source[i] == "\\":
                text += {"n": "\n"}.get(source[i + 1], source[i + 1])
                i += 1
            else:
                text += source[i]
            i += 1
        return text, i + 1

    while i < n:
        if source.startswith("//", i):
            i = source.find("\n", i) % (n + 1)
        elif source.startswith("/*", i):
            i = source.index("*/", i) + 2
        elif source[i] == "/" and re.search(r"(?:[=(,:!&|?;{}\n]|return|test)\s*$", source[max(0, i - 12):i]):
            end = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n\[])+/[a-z]*").match(source, i)
            i = end.end() if end else i + 1
        elif source[i] in "'\"`":
            start = i
            value, i = literal(i)
            spans.append((start, i, value))
        else:
            i += 1

    group, message = [], ""
    for k, (start, end, value) in enumerate(spans):
        if not group:
            message = "7" if re.search(r"[\w)\]]\s*\+\s*$", source[max(0, start - 40):start]) else ""
        group.append(value)
        message += value
        between = source[end:spans[k + 1][0]] if k + 1 < len(spans) else ""
        joined = re.fullmatch(r"\s*\+\s*([^'\"`;,?:{}]*\+\s*)?", between)
        if joined:
            message += "7" if joined[1] else ""
        else:
            out += [(text, message) for text in group]
            group = []
    return out


def server_strings(source):
    def text(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) else "7" for v in node.values)
        return None

    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in SERVER_CALLS or re.fullmatch(r"(Muse|GuidedLogin)\w*", name) and name != "MuseEngine":
                for arg in [*node.args, *(k.value for k in node.keywords)]:
                    out += [t for sub in ast.walk(arg) if (t := text(sub)) is not None
                            and not any(isinstance(p, ast.JoinedStr) and sub in p.values for p in ast.walk(arg))]
            out += [t for k in node.keywords if k.arg in ("note", "error") and (t := text(k.value))]
    return out


def collect():
    """Source strings with the file each one is in, and the messages that contain them."""
    found, whole = {}, {}
    pages = [WEB / "index.html", *sorted((WEB / "partials").glob("*.html"))]
    for path in pages:
        for value in html_strings(path.read_text(encoding="utf-8")):
            found.setdefault(value.strip(), path.name)
    for path in sorted((WEB / "js").glob("*.js")):
        if path.name.startswith("i18n"):
            continue
        for value, message in js_strings(path.read_text(encoding="utf-8")):
            texts = [t.strip() for t in (html_strings(message) if "<" in message else [message])]
            for part in html_strings(value) if "<" in value else [value]:
                part = part.strip()
                found.setdefault(part, path.name)
                whole.setdefault(part, set()).update(t for t in texts if part in t)
    for name in SERVER_FILES:
        for value in server_strings((ROOT / name).read_text(encoding="utf-8")):
            found.setdefault(value.strip(), name)
    for part, message in SHOWN.items():
        whole.setdefault(part, set()).add(message)
    return {text: where for text, where in found.items() if HAN.search(text)}, whole


NODE = r"""
const fs = require('fs'), vm = require('vm');
const [local, main] = process.argv.slice(1).map(f => fs.readFileSync(f, 'utf8'));
const code = local + main.slice(0, main.indexOf("document.getElementById('langSel').value = LANG;"));
const strings = JSON.parse(fs.readFileSync(0, 'utf8')), result = {};
for (const lang of ['en', 'vi']) {
  const context = vm.createContext({navigator: {language: lang}, localStorage: {getItem: () => lang}, location: {}});
  const api = vm.runInContext(code + '\n;({t, localText, EN: I18N_EN, VI: I18N_VI, ENP: I18N_EN_PATTERNS, VIP: I18N_VI_PATTERNS, ENH: I18N_EN_HTML, VIH: I18N_VI_HTML})', context);
  result[lang] = strings.map(s => [s, api.t(s)]).filter(([, out]) => /[\u3400-\u9fff]/.test(out));
  if (lang === 'vi') {
    const missing = (a, b) => Object.keys(a).filter(k => !Object.hasOwn(b, k));
    const sources = new Set(api.VIP.map(p => p[0]));
    result.parity = [...missing(api.EN, api.VI).filter(k => api.localText(k) === undefined), ...missing(api.ENH, api.VIH),
      ...api.ENP.map(p => p[0].source.slice(1, -1)).filter(s => !sources.has(s))];
  }
}
process.stdout.write(JSON.stringify(result));
"""


def check():
    node = shutil.which("node")
    assert node, "Node.js is needed to run the page's translation code"
    strings, whole = collect()
    sources = sorted({*strings, *(m for text in strings for m in whole.get(text, ()))})
    run = subprocess.run([node, "-e", NODE, str(WEB / "js/i18n-local.js"), str(WEB / "js/i18n.js")],
                         input=json.dumps(sources), capture_output=True, text=True, encoding="utf-8", check=True)
    result = json.loads(run.stdout)
    for lang in ("en", "vi"):
        left = dict(result[lang])
        result[lang] = [[text, left[text]] for text in strings
                        if text in left and all(m in left for m in whole.get(text, ()))]
    return strings, result


def test_page_reads_as_one_language():
    strings, result = check()
    assert len(strings) > 400, "string collection looks broken"
    assert result == {"en": [], "vi": [], "parity": []}, json.dumps(result, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    strings, result = check()
    print(len(strings), "source strings")
    for lang, rows in result.items():
        print(f"== {lang}: {len(rows)}")
        for row in rows:
            print(json.dumps([strings.get(row[0]), *row] if isinstance(row, list) else row, ensure_ascii=False))
    sys.exit(any(result.values()))

"""Chromium UI checks: provenance, manual updates, lazy video and layout; fixtures only."""
import argparse,base64,os,json,shutil,socket,signal,subprocess,sys,tempfile,threading,time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from cdp import CDP
parser=argparse.ArgumentParser();parser.add_argument('--html',default=str(ROOT/'admin.html'));parser.add_argument('--screenshots',type=Path);parser.add_argument('--probe-only',action='store_true');parser.add_argument('--chromium');args=parser.parse_args()
html=Path(args.html).read_bytes()
VERSION=json.loads((ROOT/'version.json').read_text())['version']
now=int(time.time())
accounts=[{'id':'fixture'+str(i).zfill(5),'label':'Fixture-'+str(i),'enabled':True,'ok':True,'essential_ok':True,'cookie_count':12,
 'proxy':None,'note':'会话有效 · 自动保活 (VM: RUNNING)','last_used':now-43200,'expires_at':now+172800,
 'quota':{'found':True,'plan':'Free plan','weekly_used_pct':29,'extra_left':'1B tokens left','checked_at':now-10000}} for i in range(8)]
events=[]
network=[]
proxies=[{'id':'route'+str(i),'name':'Proxy '+str(i),'enabled':True,'status':'healthy' if i==0 else 'unchecked',
 'proxy':{'server':'http://proxy.example:8000','username':'seller-user-'+format(i,'06x')},'checked_at':now if i==0 else None,'account_count':0} for i in range(31)]
guided={'session_id':'fixture-window','account_id':'fixture00000','label':'Fixture browser','status':'browser_open','expires_at':now+600}
server_state={'mode':'update','signed_in':False}
feature_errors=[]
def check(value,message):
 if not value:feature_errors.append(message)

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_GET(self):
  path=urlsplit(self.path).path
  network.append({'method':'GET','path':path})
  if path in ['/','/admin']:data=html;kind='text/html; charset=utf-8'
  elif path=='/admin/accounts':data={'accounts':accounts,'stats':{'total':8,'healthy':8}};kind='application/json'
  elif path=='/admin/proxies':data={'proxies':proxies};kind='application/json'
  elif path=='/admin/guided-login/status/fixture-window':data=guided;kind='application/json'
  elif path=='/admin/apikey':data={'api_key':'fixture-only'};kind='application/json'
  elif path in ['/admin/update/check','/admin/repo/status']:
   known=server_state['mode']!='unknown'
   data={'repo_url':'https://github.com/czg86389-hub/muse2api','repo_ref':'main','local_version':'1.6.10','remote_version':VERSION if known else '', 'local_sha':'aaaaaaa','remote_sha':'bbbbbbb' if known else '', 'up_to_date':False if known else None,'has_update':known,'check_error':'' if known else 'fixture remote unavailable','managed_deployment':False,'highlights':['fixture update'],'highlights_en':['fixture update'],'recent_commits':[]};kind='application/json'
   if server_state['mode']=='managed-commit':
    data.update(managed_deployment=True,remote_version=data['local_version'])
  elif path=='/admin/media':
   data={'count':2,'media':[{'name':name,'kind':'video','url':'/v1/media/'+name,'thumbnail_url':'/v1/media/'+name+'/thumbnail','bytes':4000,'mtime':now}for name in ['clip-one.mp4','clip-two.mp4']]};kind='application/json'
  elif path=='/admin/tasks':
   data={'tasks':[{'id':'fixture-task','kind':'video','prompt':'fixture task','status':'failed','error':'fixture failure','created_at':now-7,'account':'fixture00000','queue_elapsed':2.0,'elapsed':5.0,'total_elapsed':7.0,'attempt':1}]};kind='application/json'
  elif path.endswith('/thumbnail'):data=thumbnail_bytes;kind='image/jpeg'
  elif path.endswith('.mp4'):data=video_bytes;kind='video/mp4'
  else:data={'browser_running':True,'media_count':2,'status':'ok','generation_queue':{'queue_timeout':3600},'config':{'image_timeout':240,'video_timeout':600}};kind='application/json'
  body=data if isinstance(data,bytes) else json.dumps(data).encode()
  self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_POST(self):
  body=json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))) or b'{}')
  events.append({'method':'POST','path':urlsplit(self.path).path,'body':body})
  path=urlsplit(self.path).path
  status=200
  if path=='/admin/guided-login/start':
   guided['status']='browser_open';result=guided
  elif path=='/admin/guided-login/cancel/fixture-window':
   guided['status']='cancelled';result=guided
  elif path=='/admin/guided-login/save/fixture-window' and not server_state['signed_in']:
   status=409;result={'detail':'尚未检测到登录，请先在打开的窗口中登录 muse.ai'}
  elif path=='/admin/guided-login/save/fixture-window':
   guided['status']='saved';result={'ok':True,'account_id':'fixture00000','label':'Fixture-0','created':False,'session':guided}
  elif path=='/admin/proxies/route0/assign':result={'count':1,'changed':1}
  else:result={'ok':True,'proxy_reachable':True,'session_ok':True,'exit_ip':'198.51.100.7','workspace_status':'assigned','tested_saved_proxy':False}
  data=json.dumps(result).encode()
  self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(data)
server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
with tempfile.TemporaryDirectory(prefix='muse-layout-') as home:
 ffmpeg=shutil.which('ffmpeg')
 assert ffmpeg, 'Install FFmpeg for media UI integration checks'
 clip=Path(home)/'fixture.mp4';thumb=Path(home)/'fixture.jpg'
 subprocess.run([ffmpeg,'-nostdin','-v','error','-f','lavfi','-i','color=c=blue:s=160x90:r=10','-t','1','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-y',str(clip)],check=True)
 subprocess.run([ffmpeg,'-nostdin','-v','error','-i',str(clip),'-frames:v','1','-threads','1','-y',str(thumb)],check=True)
 video_bytes=clip.read_bytes();thumbnail_bytes=thumb.read_bytes()
 log=open(Path(home)/'chrome.log','wb')
 chromium=args.chromium or shutil.which('chromium') or shutil.which('google-chrome')
 assert chromium, 'Provide a Chromium executable with --chromium'
 proc=subprocess.Popen([chromium,'--headless=new','--no-sandbox','--disable-dev-shm-usage','--remote-allow-origins=*',
 '--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run',
 '--remote-debugging-port='+str(port),'--user-data-dir='+str(Path(home)/'browser'),'about:blank'],stdout=log,stderr=log,start_new_session=True)
 page=None
 try:
  import requests
  session=requests.Session();session.trust_env=False
  for _ in range(150):
   try:
    tab=next(x for x in session.get(f'http://127.0.0.1:{port}/json/list',timeout=1).json() if x.get('type')=='page')
    page=CDP(tab['webSocketDebuggerUrl'],timeout=15);break
   except (requests.RequestException,StopIteration):time.sleep(.1)
  assert page
  page.send('Page.enable');page.send('Runtime.enable')
  page.send('Page.addScriptToEvaluateOnNewDocument',{'source':"localStorage.setItem('muse2api_lang',localStorage.getItem('muse2api_lang')||'zh');window.__confirms=[];window.confirm=(m)=>{window.__confirms.push(m);return false};window.__errors=[];window.addEventListener('error',e=>__errors.push(e.message));"})
  page.send('Page.navigate',{'url':f'http://127.0.0.1:{server.server_port}/?key=fixture-only'})
  def wait(expr):
   end=time.monotonic()+15
   while time.monotonic()<end:
    if page.js(expr):return
    time.sleep(.1)
   raise AssertionError('Condition failed: '+expr)
  wait("document.querySelectorAll('#poolBody tr').length===8")
  measure="""(()=>{const s=document.querySelector('aside.sidebar'),m=document.querySelector('main'),w=document.querySelector('#poolBody').closest('.tblwrap'),n=document.querySelector('#poolBody td.ellip'),r=document.querySelector('#poolBody tr:first-child');return {viewport:innerWidth,sidebarWidth:s?s.getBoundingClientRect().width:0,mainWidth:m.getBoundingClientRect().width,bodyWidth:document.documentElement.scrollWidth,tableWidth:w.clientWidth,tableScroll:w.scrollWidth,noteDisplay:getComputedStyle(n).display,noteWhiteSpace:getComputedStyle(n).whiteSpace,buttons:r.querySelectorAll('button').length,visibleActs:r.querySelectorAll('.acts > button, .more-trigger').length,menuItems:r.querySelectorAll('.more-menu [role="menuitem"]').length,hasToggle:!!r.querySelector('input[type="checkbox"]')}})()"""
  for lang in (['zh'] if args.probe_only else ['zh','en']):
   if lang=='en':
    page.js("localStorage.setItem('muse2api_lang','en');location.reload()");wait("typeof LANG !== 'undefined' && LANG==='en' && document.querySelectorAll('#poolBody tr').length===8")
   network.clear()
   server_state['mode']='update'
   page.js("loadRepoStatus(true)",await_promise=True)
   check('1.6.10' in page.js("$('repoBadge').textContent"),lang+': installed version was replaced by remote')
   check(page.js("$('updateBanner').classList.contains('show')"),lang+': update notification banner is hidden')
   check(not any(x['path']=='/admin/update/upgrade' for x in events),lang+': update check posted an upgrade')
   page.js("window.__confirms=[];upgradeNow()")
   wait("window.__confirms.length===1")
   if lang=='en':check('Update and restart' in page.js("window.__confirms[0]"),'en: manual confirmation is not localized')
   check(not any(x['path']=='/admin/update/upgrade' for x in events),lang+': cancelled confirmation still upgraded')
   page.js("goTab('media')")
   wait("document.querySelectorAll('#mediaGrid .tile').length===2")
   check(page.js("document.querySelectorAll('#mediaGrid video').length===0"),lang+': video elements preload in media list')
   check(not any(x['path'].endswith('.mp4') for x in network),lang+': listing downloaded original video')
   page.js("document.querySelector('#mediaGrid [data-play-video]').scrollIntoView({block:'center'})")
   rect=page.js("(()=>{const r=document.querySelector('#mediaGrid [data-play-video]').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
   page.send('Input.dispatchMouseEvent',{'type':'mousePressed','button':'left','clickCount':1,**rect})
   page.send('Input.dispatchMouseEvent',{'type':'mouseReleased','button':'left','clickCount':1,**rect})
   wait("document.querySelectorAll('#mediaPlayer video').length===1")
   page.send('Runtime.evaluate',{'expression':"document.querySelector('#mediaPlayer video').play().catch(()=>{})",'userGesture':True,'awaitPromise':True})
   end=time.monotonic()+4
   while not any(x['path']=='/v1/media/clip-one.mp4' for x in network)and time.monotonic()<end:time.sleep(.1)
   check(any(x['path']=='/v1/media/clip-one.mp4' for x in network),lang+': selected video was not requested')
   check(not any(x['path']=='/v1/media/clip-two.mp4' for x in network),lang+': unselected video was requested')
   page.js("closeMediaPreview()")
   check(page.js("document.querySelectorAll('#mediaPlayer video').length===0"),lang+': preview player not released')
   page.js("goTab('tasks')")
   wait("document.querySelector('#taskBody').textContent.includes('fixture-task')")
   text=page.js("document.querySelector('#tab-tasks tbody').innerText")
   check('Fixture-0' in text,lang+': task account is not visible')
   for word in (['Queue','Generate','Total']if lang=='en'else['排队','生成','总计']):check(word in text,lang+': task duration missing '+word)
   server_state['mode']='managed-commit'
   page.js("loadRepoStatus(true)",await_promise=True)
   check(not page.js("$('updateBanner').classList.contains('show')"),lang+': same release shows an update banner')
   check(not page.js("$('btnRepoTop').classList.contains('updpill-alert')"),lang+': same release highlights update button')
   check('bbbbbbb' in page.js("$('repoStatusDesc').textContent"),lang+': remote commit is hidden')
   server_state['mode']='unknown'
   page.js("loadRepoStatus(true)",await_promise=True)
   badge=page.js("$('repoBadge').textContent")
   check('已是最新'not in badge and'Up to date'not in badge,lang+': unknown remote was reported current')
   if lang=='en':check('unconfirmed'in badge.lower(),'en: unknown state is not localized')
   server_state['mode']='update'
   page.js("loadRepoStatus(true);goTab('pool')")
   print('UI_FEATURE_PROBE',lang,json.dumps({'errors':feature_errors,'original_video_requests':[x['path']for x in network if x['path'].endswith('.mp4')]}),flush=True)
   for width in ([1920] if args.probe_only else [2560,1920,1536,1440,1366,1280,768,390,320]):
    page.send('Emulation.setDeviceMetricsOverride',{'width':width,'height':1080,'deviceScaleFactor':1,'mobile':False})
    time.sleep(.15);m=page.js(measure);print(json.dumps({'lang':lang,**m}),flush=True)
    effective=m['mainWidth']+(m['sidebarWidth'] if width>960 else 0)
    assert effective>=width-24,f'Page does not fill the viewport: {m}'
    assert m['bodyWidth']<=width+1,'Page overflows the viewport'
    if width>=1280:assert m['tableScroll']<=m['tableWidth']+1,'Desktop account controls need horizontal scrolling'
    assert m['noteDisplay']=='table-cell' and m['noteWhiteSpace']=='normal','Notes must retain table-cell layout and wrap'
    assert m['hasToggle'] and m['visibleActs']==4 and m['menuItems']==5 and m['buttons']==9,m
    if width==1920 and not args.probe_only and args.screenshots:
     page.js("document.querySelector('#poolBody').scrollIntoView({block:'end'})")
     image=page.send('Page.captureScreenshot',{'format':'png'})
     args.screenshots.mkdir(parents=True,exist_ok=True)
     (args.screenshots/('layout-'+lang+'.png')).write_bytes(base64.b64decode(image['result']['data']))
   if not args.probe_only:
    page.send('Emulation.setDeviceMetricsOverride',{'width':1280,'height':844,'deviceScaleFactor':1,'mobile':False})
    time.sleep(.1)
    page.js("document.querySelector('#poolBody tr:first-child .more-trigger').click()")
    menu_rect=page.js("(()=>{const m=document.querySelector('#poolBody tr:first-child .more-menu.open');if(!m)return null;const r=m.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,w:innerWidth,h:innerHeight}})()")
    assert menu_rect and menu_rect['left']>=0 and menu_rect['right']<=menu_rect['w']+1 and menu_rect['bottom']<=menu_rect['h']+1,menu_rect
    page.js("closeRowMenus()")
    assert not page.js("document.querySelector('.more-menu.open')")
    page.send('Emulation.setDeviceMetricsOverride',{'width':390,'height':844,'deviceScaleFactor':1,'mobile':False})
    page.js("openProxy('fixture00000');$('proxyMode').value='proxy';updateProxyMode();$('proxyServer').value='socks5://draft:draft-secret@127.0.0.1:1081';$('proxyServer').dispatchEvent(new Event('input',{bubbles:true}))")
    assert page.js("!$('proxyTest').disabled && !document.querySelector('.proxy-auth').open")
    page.js("$('proxyTest').click()");wait("$('proxyResult').innerText.includes('198.51.100.7') && !$('proxyTest').disabled")
    assert events[-1]['body']['proxy']['server']=='socks5://draft:draft-secret@127.0.0.1:1081'
    assert page.js("!accounts[0].proxy && $('proxyDialog').getBoundingClientRect().right<=innerWidth")
    assert all(e['path'].endswith('/proxy/test') for e in events)
    page.js("$('proxyDialog').close()")
    wait("$('proxyServer').value==='' && $('proxyPassword').value===''")
  if not args.probe_only:
   page.js("localStorage.setItem('muse2api_lang','vi');location.reload()")
   wait("typeof LANG !== 'undefined' && LANG==='vi' && document.querySelectorAll('#poolBody tr').length===8")
   accounts.extend({**accounts[0],'id':'extra'+str(i),'label':'Tài khoản '+str(i),
                    'ok':False if i==21 else True} for i in range(22))
   page.js("loadPool()",await_promise=True)
   assert page.js("document.querySelectorAll('#poolBody tr').length===25")
   page.js("$('accountNext').click()")
   assert page.js("document.querySelectorAll('#poolBody tr').length===5")
   page.js("$('accountFilter').value='unavailable';renderAccountPage(true)")
   assert page.js("document.querySelectorAll('#poolBody tr').length===1 && $('poolBody').innerText.includes('Tài khoản 21') && $('poolBody').innerText.includes('Không khả dụng')")
   page.js("$('accountFilter').value='all';$('accountSearch').value='extra21';renderAccountPage(true)")
   assert page.js("document.querySelectorAll('#poolBody tr').length===1 && $('accountNext').disabled")
   page.js("$('accountSearch').value='';renderAccountPage(true);goTab('proxies')")
   wait("document.querySelectorAll('#inventoryBody tr').length===25")
   page.js("$('inventoryNext').click()")
   assert page.js("document.querySelectorAll('#inventoryBody tr').length===6 && $('inventoryNext').disabled && $('inventoryPageInfo').textContent==='Trang 2 / 2, tổng 31 proxy'")
   page.js("$('inventoryFilter').value='healthy';renderInventory(true)")
   assert page.js("document.querySelectorAll('#inventoryBody tr').length===1 && $('inventoryBody').innerText.includes('Hoạt động tốt') && $('inventoryPager').hidden")
   page.js("$('inventoryFilter').value='all';$('inventorySearch').value='00001e';renderInventory(true)")
   assert page.js("document.querySelectorAll('#inventoryBody tr').length===1 && $('inventoryBody').innerText.includes('…00001e') && !!$('inventoryBody').querySelector('[title=\"seller-user-00001e\"]')")
   page.js("resetInventoryFilters()")
   # Rows show who uses a proxy, why it failed and why it cannot be assigned.
   for account in accounts[8:11]:account['proxy']=proxies[1]['proxy']
   proxies[1].update(account_count=3,status='quarantined',error='无法连接代理，或用户名、密码有误',next_check_at=now+600)
   page.js("Promise.all([loadPool(),loadProxyInventory()])",await_promise=True)
   # The page's own refresh may overtake this one, so wait for the redraw.
   wait("$('inventoryBody').rows[1].innerText.includes('Tài khoản 0')")
   used=page.js("$('inventoryBody').rows[1].innerText")
   for text in ('Tài khoản 0','Tài khoản 1','+1','Không kết nối được','Tự động kiểm tra sau'):assert text in used,used
   assert page.js("(()=>{const a=$('inventoryBody').rows[1].querySelector('[data-act=assign]');return a.disabled && a.title.includes('kiểm tra đạt') && !$('inventoryBody').rows[0].querySelector('[data-act=assign]').disabled})()")
   # A background refresh redraws changed rows only; the open menu and keyboard focus stay.
   # Scrolling closes menus, so let the scroll from the previous step finish first.
   page.js("new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)))",await_promise=True)
   page.js("$('inventoryBody').rows[0].querySelector('.more-trigger').click();$('inventoryBody').rows[2].querySelector('[data-act=test]').focus({preventScroll:true})")
   proxies[0]['latency_ms']=55;proxies[2].update(status='healthy',latency_ms=77,checked_at=now)
   page.js("window.__kept=$('inventoryBody').rows[3];loadProxyInventory()",await_promise=True)
   wait("$('inventoryBody').rows[2].innerText.includes('77 ms')")
   assert page.js("!!$('inventoryBody').rows[0].querySelector('.more-menu.open')")
   assert page.js("$('inventoryBody').rows[3]===__kept && document.activeElement===$('inventoryBody').rows[2].querySelector('[data-act=test]')")
   page.js("closeRowMenus()")
   assert page.js("openAddProxies(),$('inventoryAddDialog').open")
   seller='192.0.2.7:29999:fixture:pa:ss@1'
   explicit='http://fixture:explicit@proxy.example:8080'
   mixed=seller+'\n'+explicit+'\n192.0.2.8:8080'
   for protocol in ('http','socks5h'):
    expected=[{'server':protocol+'://'+seller},{'server':explicit},{'server':protocol+'://192.0.2.8:8080'}]
    page.js("$('inventoryInput').value="+json.dumps(mixed)+";$('inventoryProtocol').value="+json.dumps(protocol)+";addInventoryProxies()",await_promise=True)
    assert events[-1]=={'method':'POST','path':'/admin/proxies','body':{'proxies':expected}}
    assert page.js("$('inventoryInput').value===''")
    page.js("$('newProxies').value="+json.dumps(mixed)+";$('accountImportProtocol').value="+json.dumps(protocol))
    assert page.js('accountImportProxies()')==expected
   page.js("$('newProxies').value=''")
   print('PASS: both HTTP/SOCKS5 selectors preserve explicitly specified URLs and accept seller lists')
   page.js("$('inventoryBody').rows[0].querySelector('[data-act=assign]').click()")
   assert page.js("$('assignDialog').open && $('assignSave').disabled && $('assignAccounts').innerText.includes('…000001')")
   page.js("$('assignAccounts').querySelector('input[value=fixture00000]').click();$('assignAccounts').querySelector('input[value=extra0]').click()")
   page.js("loadPool()",await_promise=True)
   assert page.js("$('assignCount').textContent==='Đã chọn 2 tài khoản' && $('assignReplace').textContent.includes('1 tài khoản') && $('assignAccounts').querySelectorAll('input:checked').length===2")
   page.js("$('assignAccounts').querySelector('input[value=extra0]').click();$('assignSave').click()")
   wait("!$('assignDialog').open")
   assert events[-1]=={'method':'POST','path':'/admin/proxies/route0/assign','body':{'account_ids':['fixture00000']}}
   page.js("openGuidedLogin('fixture00000')")
   assert page.js("$('loginDialog').open && $('loginAccount').value==='fixture00000' && $('loginNew').hidden && $('loginSave').hidden")
   page.js("$('loginStart').click()")
   wait("$('loginState').innerText.includes('Đã mở trình duyệt') && $('loginTimer').textContent.startsWith('Còn ')")
   assert events[-1]=={'method':'POST','path':'/admin/guided-login/start','body':{'account_id':'fixture00000','label':''}}
   page.js("$('loginSave').click()")
   wait("$('loginError').textContent.includes('Chưa thấy đăng nhập')")
   assert page.js("$('loginDialog').open && !$('loginSave').disabled && !$('loginCancel').hidden")
   server_state['signed_in']=True
   page.js("$('loginSave').click()")
   wait("$('loginState').innerText.includes('Đã lưu phiên đăng nhập')")
   assert events[-1]=={'method':'POST','path':'/admin/guided-login/save/fixture-window','body':{}}
   assert page.js("$('loginSave').hidden && $('loginCancel').hidden && $('loginError').textContent===''")
   page.js("$('loginTest').click()")
   assert page.js("!$('loginDialog').open")
   end=time.monotonic()+5
   while events[-1]['path']!='/admin/accounts/fixture00000/test' and time.monotonic()<end:time.sleep(.1)
   assert events[-1]['path']=='/admin/accounts/fixture00000/test'
   page.js("openGuidedLogin();startGuidedBrowser()",await_promise=True)
   page.js("$('loginDialog').close();openGuidedLogin()")
   assert page.js("$('loginState').innerText.includes('Đã mở trình duyệt')"),'An open window must be offered again'
   page.js("$('loginCancel').click()")
   wait("$('loginState').innerText.includes('Cửa sổ đã đóng') && !$('loginStart').hidden")
   page.js("$('inventoryInput').value='secret';clearManagementData()")
   assert page.js("!document.querySelector('dialog[open]') && !guidedSessions.size && !inventory.length && $('inventoryInput').value===''")
   page.js("loadPool()",await_promise=True)
   print('PASS: Vietnamese account and proxy filters, pagination, refresh without losing state, explicit binding, guided launch, save and cancellation (fixture API)')
   assert not page.js('window.__errors')
   print('PASS: full-width layout, desktop controls, contained mobile scrolling, Chinese/English and test-without-saving')
   print('FEATURE_ERRORS',json.dumps(feature_errors),flush=True)
   assert not feature_errors,feature_errors
 finally:
  if page:
   try:page.send('Browser.close')
   except Exception:pass
   page.close()
  try:os.killpg(proc.pid,signal.SIGTERM)
  except ProcessLookupError:pass
  try:proc.wait(timeout=8)
  except subprocess.TimeoutExpired:proc.kill();proc.wait()
  try:os.killpg(proc.pid,signal.SIGKILL)
  except ProcessLookupError:pass
  time.sleep(.2);log.close();server.shutdown();server.server_close()

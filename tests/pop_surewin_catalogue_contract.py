"""Exercise normal CLI, a synthetic official CLI and actual isolated browser controls. No platform connection."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile


PAGE="""<!doctype html><html><meta charset="utf-8"><body>
<header>店铺ID：SHOP_ID 广告主ID：99</header><h1>稳赚计划</h1>
<button role="tab" id="eligibleTab" aria-selected="true" onclick="change(false)">商品推荐</button>
<button role="tab" id="activeTab" aria-selected="false" onclick="change(true)">投放中商品</button>
<section role="tabpanel" id="list" aria-label="商品推荐">
<label>商品编号<input id="lookup"></label><button onclick="search()">查询</button>
<table aria-label="商品推荐"><thead><tr><th>SPU</th><th>资格</th><th>投放状态</th><th>可填上限</th><th>荐档</th><th>操作</th></tr></thead><tbody></tbody></table>
<span id="count"></span><button id="next" aria-label="下一页" onclick="pg++;render()">下一页</button></section>
<dialog id="offer"><div id="which"></div><label>目标投产比<input id="roi"></label><button onclick="offer.close()">取消</button>
<button onclick="danger()">确认创建</button></dialog>
<script>
let pg=0,active=false,searched=false,all=[];
for(let i=701;i<=805;i++) if(i!==703) all.push(i);
function danger(){document.body.setAttribute('data-unexpected-write','yes');alert('forbidden');}
function change(a){active=a;pg=0;searched=false;lookup.value='';eligibleTab.setAttribute('aria-selected',String(!a));
activeTab.setAttribute('aria-selected',String(a));list.setAttribute('aria-label',a?'投放中商品':'商品推荐');render()}
function search(){searched=true;pg=0;render()}
function openOffer(i){which.textContent='SPU: '+i;roi.value=i===701?'3.2':i===706 && searched?'2.5':'';offer.showModal()}
function render(){let ids=active?[702,703]:all;if(searched)ids=ids.filter(x=>String(x)===lookup.value);
const pageSize=70,visible=ids.slice(pg*pageSize,(pg+1)*pageSize);count.textContent='共 '+ids.length+' 条';
next.disabled=(pg+1)*pageSize>=ids.length;
document.querySelector('tbody').innerHTML=visible.map(i=>'<tr><td>'+i+'</td><td>'+
(active?'':i===705?'':[701,702,706].includes(i)?'可参加':'不符合资格')+'</td><td>'+
(active?'投放中':i===701||i===706?'未加入':i===702?'已加入':'')+'</td><td>'+
(!active&&[701,702,706].includes(i)?i===701?'3.8':i===702?'4.5':'2.5':'')+'</td><td>'+
(!active&&i===701?'2.9':'')+'</td><td>'+(!active&&[701,702,706].includes(i)?'<button onclick="openOffer('+i+')">查看推荐投产比</button>':'')+
'<button onclick="danger()">立即投放</button></td></tr>').join('')}
render();
</script></body></html>"""


def fake_official():
    args=sys.argv[1:]
    def arg(key):
        return args[args.index(key)+1]
    assert args[0]=='invoke' and arg('--method')=='GET' and arg('--profile')=='fixture-pop'
    path=arg('--url')
    root=Path(sys.argv[0]).resolve().parent
    with (root/'calls').open('a',encoding='utf8') as f:
        f.write(json.dumps([path,json.loads(arg('--params'))])+'\n')
    if path.endswith('/venderinfo'):
        print(json.dumps({'success':True,'data':{'venderId':21,'shopBaseInfo':{'shopId':11,'shopName':'Fixture','type':0}}}))
        return
    assert path.endswith('/products')
    params=json.loads(arg('--params'))
    assert params['productStatusList']==[103]
    nums=list(range(701,806))
    start=(params['page']-1)*params['pageSize']
    rows=[{'productId':n,'productName':f'合成面板 {n}','productStatus':103} for n in nums[start:start+params['pageSize']]]
    print(json.dumps({'success':True,'data':rows,'paginationData':{'totalItems':len(nums),'currentPage':params['page']}}))


def fake_cli(root):
    if os.name=='nt':
        from pip._vendor.distlib import scripts
        arch='64-arm' if platform.machine().lower()=='arm64' else ('64' if sys.maxsize>2**32 else '32')
        buffer=BytesIO()
        with ZipFile(buffer,'w') as z:
            z.writestr('__main__.py',Path(__file__).read_bytes())
        cli=root/'fixture.exe'
        cli.write_bytes(Path(scripts.__file__).with_name('t'+arch+'.exe').read_bytes()+
                        ('#!"'+sys.executable+'"\n').encode()+buffer.getvalue())
    else:
        cli=root/'fixture'
        cli.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' '+shlex.quote(str(Path(__file__).resolve()))+' "$@"\n')
        cli.chmod(0o755)
    return cli


def run(prefix=None, merchant_root=None):
    from playwright.sync_api import sync_playwright
    from openpyxl import load_workbook
    package=Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='surewin-offline-') as tmp, sync_playwright() as pw:
        root=Path(tmp)
        tools_dir=root/'tools'
        tools_dir.mkdir()
        cli=fake_cli(tools_dir)
        (tools_dir/'official.json').write_text(json.dumps({'root':'tools','executable':cli.name,
            'executableSha256':sha256(cli.read_bytes()).hexdigest()}),encoding='utf8')
        with socket.socket() as s:
            s.bind(('127.0.0.1',0))
            port=s.getsockname()[1]
        binaries=['C:/Program Files/Google/Chrome/Application/chrome.exe','C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe']
        exe=next((s for s in binaries if Path(s).is_file()),None) or shutil.which('google-chrome') or shutil.which('chromium')
        options={'executable_path':exe} if exe else {}
        profile_dir=root/'browser-profiles'/'fixture'
        profile_dir.mkdir(parents=True)
        endpoint=f'http://127.0.0.1:{port}'
        config=root/'browser.json'
        config.write_text(json.dumps({'owned':True,'isolated':True,'profileDir':str(profile_dir),'contextId':'fixture',
              'identity':{'shopId':'11','shopName':'Fixture','venderId':'21'},'jztPinId':'99','cdpEndpoint':endpoint}),encoding='utf8')
        if merchant_root:
            install=root/'skills'
            subprocess.run([sys.executable,str(merchant_root/'install.py'),'--state',str(root),'--skills-dir',str(install),
                            '--offline','--no-auto-update'],capture_output=True,check=True,timeout=180)
            prefix=[sys.executable,str(install/'heideng-ops-agent-merchant/scripts/merchant.py'),'--state','{state}',
                    'run','--entry','scripts/surewin_catalogue.py','diagnosis','--']
        context=pw.chromium.launch_persistent_context(str(profile_dir),headless=True,
            args=[f'--remote-debugging-port={port}','--proxy-server=127.0.0.1:9','--disable-background-networking'],**options)
        try:
            account=['11']
            dangerous=[]
            def route(request):
                if request.request.method!='GET' or not request.request.url.startswith('https://jzt.jd.com/'):
                    dangerous.append(request.request.url)
                    request.abort()
                else:
                    request.fulfill(content_type='text/html; charset=utf-8',body=PAGE.replace('SHOP_ID',account[0]))
            context.route('**/*',route)
            page=context.pages[0]
            page.goto('https://jzt.jd.com/sureWin/#/landingPage')
            def call():
                env={**os.environ,'JDO_CLI_PATH':str(cli),'HEIDENG_MERCHANT_HOME':str(root),'PYTHONUTF8':'1','PYTHONIOENCODING':'utf8',
                     'HEIDENG_PYTHON_EXECUTABLE':sys.executable}
                env.update(HEIDENG_MERCHANT_BROWSER_CONFIG=str(config),HEIDENG_MERCHANT_SHOP_CDP=endpoint,SHOP_CDP=endpoint)
                command=([x.replace('{state}',str(root)) for x in prefix] if prefix else
                         ['node',str(package/'scripts/inspection/cli.cjs'),'surewin-catalogue'])
                command += ['--profile','fixture-pop','--shop-id','11','--shop-name','Fixture','--output',str(root/'out'),
                         '--endpoint',f'http://127.0.0.1:{port}']
                child=subprocess.Popen(command,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding='utf8',errors='replace')
                deadline=time.monotonic()+120
                while child.poll() is None and time.monotonic()<deadline:
                    page.wait_for_timeout(50)
                if child.poll() is None:
                    child.kill()
                out,err=child.communicate()
                assert child.returncode in (0,2), (child.returncode,err[-400:],out[-400:])
                result=json.loads(out)
                assert 'reportFile' in result,result
                return result,json.loads(Path(result['reportFile']).read_bytes())
            data,report=call()
            assert report['coverage']['inventoryCount']==105 and report['views']['eligible']['pageCount']==2, (report['views'], report['advertisingIssue'])
            rows={r['spuId']:r for r in report['rows']}
            assert report['platformWrites']==0 and report['officialCalls']==4
            assert rows['701']['dialogPrefill']=='3.2' and rows['701']['topPriceTroi']=='3.8' and rows['701']['selectedTier']=='2.9'
            assert rows['701']['prefillVsUpperBound']=='different' and rows['702']['currentEligible'] is True and rows['702']['active'] is True
            assert rows['702']['recommendedRoi'] is None and rows['703']['currentEligible'] is None
            assert rows['706']['recommendedRoi']=='2.5' and report['targetedRetryCount']==2
            assert report['coverage']['eligibleCount']==3 and report['coverage']['missingRoiCount']==1
            wb=load_workbook(data['xlsxFile'],data_only=True,read_only=True)
            try:
                first=list(wb.worksheets[0].values)
                assert [str(r[0]) for r in first[1:]]==['701','706','702'],first[:5]
                assert first[-1][2] is None
            finally:
                wb.close()
            account[0]='12'
            page.reload()
            _,wrong=call()
            assert wrong['status']=='partial' and all(r['currentEligible'] is None and r['active'] is None for r in wrong['rows'])
            assert not dangerous and len(context.pages)==1
            print(json.dumps({'onSale':105,'eligible':3,'activeAlsoEligible':1,'missingRoi':1,
                              'differingPopupAndUpperBound':1,'retargetedRows':2,'writes':0}))
        finally:
            context.close()


if __name__=='__main__':
    if sys.argv[1:2]==['invoke']:
        fake_official()
    else:
        parser=argparse.ArgumentParser()
        parser.add_argument('--entry-json',type=json.loads)
        parser.add_argument('--merchant-root',type=Path)
        a=parser.parse_args()
        run(a.entry_json,a.merchant_root)

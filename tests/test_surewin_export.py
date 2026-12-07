"""Synthetic workbook and bounded online-export tests. Never contact JoySpace."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from zipfile import ZipFile

from openpyxl import load_workbook

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from surewin_export import export_local
from surewin_joyspace import CellOccupied, Target, VisibleJoySpaceGrid, send_to_sheet


def sample():
    def item(spu,title,r,elig,active,**extra):
        return {'spuId':spu,'title':title,'recommendedRoi':r,'currentEligible':elig,'active':active,**extra}
    return {'shop':{'shopName':'合成店'},'observedAt':'2026-01-01T00:00:00+08:00','status':'partial',
            'coverage':{'inventoryCount':7},
            'rows':[item('001234567890123456789','=1+1','2.50',True,False),
                    item('7','仅上限',None,True,False,topPriceTroi='12'),
                    item('6','已开且当前可参加','2.5',True,True),
                    item('25','已开资格待核','6',None,True),
                    item('92','不适用','7',False,False),item('13','开启状态待核','0',True,None),
                    item('9','最高推荐','8.125',True,False)]}


class FakeClient:
    def __init__(self,target):
        self.target=target
        self.cells={'Z99':('text','保留')}
        self.calls=[]
        self.fresh_calls=0

    def identity(self):
        return self.target.document,self.target.sheet

    def fresh(self):
        self.fresh_calls+=1

    def read(self,addr):
        return self.cells.get(addr,('blank',''))

    def write_if_blank(self,addr,value):
        if self.read(addr)!=('blank',''):raise CellOccupied()
        self.cells[addr]=value
        self.calls.append(addr)


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target=Target.parse('https://joyspace.jd.com/pages/synthetic','合成工作表','B3:D12')

    def test_xlsx_types_ties_and_complete_scope(self):
        report=sample()
        first=export_local(report,self.root)
        with ZipFile(first['xlsxFile']) as f:
            self.assertIn('xl/workbook.xml',f.namelist())
        book=load_workbook(first['xlsxFile'])
        self.addCleanup(book.close)
        tab=book['可参加']
        self.assertEqual([tab.cell(i,1).value for i in range(2,7)],['9','001234567890123456789','6','13','7'])
        self.assertEqual(tab['A3'].data_type,'s')
        self.assertEqual((tab['B3'].value,tab['B3'].data_type),('=1+1','s'))
        self.assertEqual((tab['C2'].value,tab['C2'].data_type),(8.125,'n'))
        self.assertEqual(tab['C5'].value,0)
        self.assertIsNone(tab['C6'].value)
        self.assertEqual(len(list(book['核对明细'].values)),8)
        self.assertIn(('25','待核','是','已取得'),list(book['核对明细'].values))
        self.assertEqual(export_local(report,self.root),first)
        fresh=export_local(report,self.root,scope='new')
        self.assertEqual(fresh['rowCount'],3)
        self.assertNotEqual(fresh['xlsxFile'],first['xlsxFile'])

    def test_local_refuses_duplicate_spu_inf_and_existing_modified_output(self):
        report=sample()
        copy=deepcopy(report)
        copy['rows'].append(dict(copy['rows'][0]))
        with self.assertRaises(ValueError):export_local(copy,self.root)
        copy=deepcopy(report)
        copy['rows'][0]['recommendedRoi']='NaN'
        with self.assertRaises(ValueError):export_local(copy,self.root)
        path=Path(export_local(report,self.root)['xlsxFile'])
        book=load_workbook(path)
        book.active['B2']='新的人工内容'
        book.save(path)
        book.close()
        with self.assertRaises(ValueError):export_local(report,self.root)
        book=load_workbook(path);self.assertEqual(book.active['B2'].value,'新的人工内容');book.close()

    def test_existing_sheet_nonempty_and_missing_authority_have_no_writes(self):
        report=sample();client=FakeClient(self.target)
        self.assertEqual(send_to_sheet(report,self.root,self.target,client=client)['status'],'awaiting-range-authorization')
        self.assertEqual(send_to_sheet(report,self.root,self.target,confirmed=True)['status'],'authorized-sheet-client-required')
        client.cells['D8']=('formula','=""')
        result=send_to_sheet(report,self.root,self.target,confirmed=True,client=client)
        self.assertEqual((result['status'],result['address']),('existing-content-protected','D8'))
        self.assertEqual(client.calls,[])
        client.identity=lambda: (self.target.document,'另一个表')
        self.assertEqual(send_to_sheet(report,self.root,self.target,confirmed=True,client=client)['status'],'target-or-sheet-controls-unavailable')
        self.assertEqual(client.calls,[])
        with self.assertRaises(ValueError):
            send_to_sheet(report,self.root,Target.parse(self.target.document,self.target.sheet,'C5:E6'),confirmed=True,client=client)

    def test_unknown_write_uses_readback_and_does_not_replay(self):
        report=sample();client=FakeClient(self.target);normal=client.write_if_blank
        def lost_ack(addr,value):
            normal(addr,value)
            if addr=='C4':raise TimeoutError()
        client.write_if_blank=lost_ack
        first=send_to_sheet(report,self.root,self.target,confirmed=True,client=client)
        self.assertEqual(first['status'],'awaiting-original-write-readback')
        self.assertTrue(Path(first['xlsxFile']).is_file())
        prior=client.calls.copy()
        client.write_if_blank=normal
        second=send_to_sheet(report,self.root,self.target,confirmed=True,client=client)
        self.assertEqual((second['status'],second['verifiedRows'],second['verifiedCells']),('verified',6,18))
        self.assertEqual(len(client.calls),len(set(client.calls)))
        self.assertEqual(client.calls[:len(prior)],prior)
        self.assertEqual(client.cells['C5'],('text','=1+1'))
        self.assertEqual(client.cells['B5'],('text','001234567890123456789'))
        self.assertEqual(client.cells['D4'],('number','8.125'))
        self.assertEqual(client.cells['Z99'],('text','保留'))
        third=send_to_sheet(report,self.root,self.target,confirmed=True,client=client)
        self.assertEqual(third['onlineWritesAttempted'],0)
        newer=sample();newer['rows'][0]['title']='不同标题'
        self.assertEqual(send_to_sheet(newer,self.root,self.target,confirmed=True,client=client)['status'],'original-range-has-a-different-result')

    def test_pending_blank_and_concurrent_change_are_protected(self):
        report=sample();client=FakeClient(self.target)
        client.write_if_blank=lambda *_: (_ for _ in ()).throw(TimeoutError())
        self.assertEqual(send_to_sheet(report,self.root,self.target,confirmed=True,client=client)['status'],'awaiting-original-write-readback')
        self.assertEqual(send_to_sheet(report,self.root,self.target,confirmed=True,client=client)['onlineWritesAttempted'],0)
        separate=self.root/'race';other=FakeClient(self.target)
        def competing(addr,value):
            other.cells[addr]=('text','同事写入')
            raise CellOccupied()
        other.write_if_blank=competing
        self.assertEqual(send_to_sheet(report,separate,self.target,confirmed=True,client=other)['status'],'existing-content-protected')
        self.assertEqual(other.cells['B3'],('text','同事写入'))

    def test_final_readback_is_required(self):
        report=sample();client=FakeClient(self.target);original=client.fresh
        def refresh():
            original()
            if client.fresh_calls==2:client.cells.pop('D4',None)
        client.fresh=refresh
        result=send_to_sheet(report,self.root,self.target,confirmed=True,client=client)
        self.assertEqual((result['status'],result['address']),('readback-not-confirmed','D4'))
        self.assertNotIn('verifiedRows',result)



    def test_visible_grid_on_local_fixture_reloads_and_verifies_typed_values(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if os.environ.get('SUREWIN_REQUIRE_BROWSER')=='1':
                raise
            self.skipTest('Playwright runtime unavailable')
        # All navigations and reads stay in a fresh, intercepted browser context.
        html = """<!doctype html><button role="tab" aria-selected="true">合成工作表</button>
        <input aria-label="名称框" id="address"><input aria-label="公式栏" id="formula">
        <div role="grid" id="grid"></div><script>
        const addr=document.getElementById('address'), formula=document.getElementById('formula');
        const cells=DATA;
        function show(k){
          const record=cells[k]||['blank','',''];
          const pos=k.match(/^([A-Z]+)([0-9]+)$/);
          document.getElementById('grid').innerHTML='<div role="row" aria-rowindex="'+pos[2]+'"><span role="gridcell" style="display:inline-block;width:100px;height:20px" aria-colindex="'+(pos[1].charCodeAt(0)-64)+'"></span></div>';
          document.querySelector('[role=gridcell]').textContent=record[1];
          formula.value=record[2];
        }
        addr.addEventListener('keydown', e=>{if(e.key==='Enter'){show(addr.value);}});
        formula.addEventListener('keydown', async e=>{
          if(e.key==='Escape'){show(addr.value);return}
          if(e.key==='Enter'){
            const raw=formula.value,rec=raw.startsWith("'")?['text',raw.slice(1),raw]:['number',raw,raw];
            await saveFixture(addr.value,rec); cells[addr.value]=rec; show(addr.value)
          }});
        </script>"""
        stored={'Z99':['text','保留',"'保留"]}
        with sync_playwright() as pw:
            options={}
            executable=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE') or shutil.which('chromium') or shutil.which('google-chrome')
            if not executable:
                executable=next((str(x) for x in (Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'),
                            Path('C:/Program Files/Google/Chrome/Application/chrome.exe')) if x.is_file()),None)
            if executable:options['executable_path']=executable
            try:
                browser=pw.chromium.launch(headless=True,args=['--disable-background-networking'],**options)
            except Exception as exc:
                if os.environ.get('SUREWIN_REQUIRE_BROWSER')=='1':raise
                self.skipTest(f'local browser unavailable ({type(exc).__name__})')
            try:
                page=browser.new_page()
                page.route('**/*',lambda route:route.fulfill(body=html.replace('DATA',json.dumps(stored,ensure_ascii=True)),
                                                           content_type='text/html; charset=utf-8'))
                page.expose_function('saveFixture',lambda address,record:stored.update({address:record}))
                page.goto(self.target.document)
                client=VisibleJoySpaceGrid(page,self.target)
                client.wait_selected(3)
                result=send_to_sheet(sample(),self.root,self.target,confirmed=True,client=client)
                self.assertEqual(result['status'],'verified',result)
                self.assertEqual(stored['C5'],['text','=1+1',"'=1+1"])
                self.assertEqual(stored['B5'],['text','001234567890123456789',"'001234567890123456789"])
                self.assertEqual(stored['D4'][0],'number')
                self.assertNotIn('D8',stored)
                self.assertEqual(stored['Z99'][1],'保留')
            finally:
                browser.close()

if __name__=='__main__': unittest.main()

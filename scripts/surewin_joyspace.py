"""Publish only explicitly authorized cells through a host-supplied sheet client or visible JoySpace UI."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

from openpyxl.utils.cell import column_index_from_string, get_column_letter
from surewin_export import HEADERS, SCOPES, catalogue, export_local, opportunity_rows


class SheetUnavailable(Exception):
    pass


class CellOccupied(Exception):
    pass


def document_key(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.hostname != 'joyspace.jd.com' or parsed.username or parsed.password
            or parsed.port not in (None, 443) or not re.fullmatch(r'/(?:pages|sheets)/[A-Za-z0-9_-]{1,128}/?', parsed.path)):
        raise ValueError('需要明确的 JoySpace HTTPS 工作簿链接')
    return 'https://joyspace.jd.com' + parsed.path.rstrip('/')


def rect(value):
    m = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6}):([A-Z]{1,3})([1-9][0-9]{0,6})',value.upper())
    if not m:
        raise ValueError('请指定完整 A1 范围，例如 B3:D100')
    c1, r1, c2, r2 = column_index_from_string(m[1]), int(m[2]), column_index_from_string(m[3]), int(m[4])
    if not (1<=c1<=c2<=16384 and 1<=r1<=r2<=1048576):
        raise ValueError('工作表范围无效')
    return c1,r1,c2,r2


@dataclass(frozen=True)
class Target:
    document: str
    sheet: str
    area: str

    @classmethod
    def parse(cls, document, sheet, area):
        if not isinstance(sheet,str) or not sheet.strip() or len(sheet)>128 or any(ord(c)<32 for c in sheet):
            raise ValueError('需要明确的工作表名')
        rect(area)
        return cls(document_key(document),sheet,area.upper())


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _persist(path, value):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf8',dir=path.parent,delete=False) as file:
        tmp = Path(file.name)
        try:
            json.dump(value,file,ensure_ascii=False,separators=(',',':'))
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _lock(path):
    with path.open('a+b') as file:
        if not path.stat().st_size:
            file.write(b'0')
            file.flush()
        file.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            raise SheetUnavailable('本目标范围有在途发布，请沿原回执查看') from exc
        try:
            yield
        finally:
            file.seek(0)
            if os.name=='nt':
                msvcrt.locking(file.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(file,fcntl.LOCK_UN)


def _typed(value):
    if value is None: return ('blank','')
    if isinstance(value,Decimal): return ('number',format(value.normalize(),'f'))
    return ('text',value)


def _matches(actual, expected):
    return tuple(actual)==expected


def send_to_sheet(report, output_dir, target, *, scope='eligible', confirmed=False, client=None):
    """A client exposes identity, fresh, read(address) and write_if_blank(address, typed_value).
    A dispatched write without an acknowledgement must be read back on a future run; never replay it.
    """
    target = Target.parse(target.document,target.sheet,target.area)
    local = export_local(report,output_dir,scope=scope)
    rows = [HEADERS,*opportunity_rows(catalogue(report),scope)]
    c1,r1,c2,r2 = rect(target.area)
    if c2-c1+1 < 3 or r2-r1+1 < len(rows):
        raise ValueError('授权范围不足以容纳本次三列结果及表头')
    wanted = {f'{get_column_letter(c1+c)}{r1+r}':_typed(v) for r,record in enumerate(rows) for c,v in enumerate(record)}
    actual_area = f'{get_column_letter(c1)}{r1}:{get_column_letter(c1+2)}{r1+len(rows)-1}'
    envelope = {'document':target.document,'sheet':target.sheet,'authorizedRange':target.area,'dataRange':actual_area}
    base = {**local,**envelope,'onlineWritesAttempted':0}
    if not confirmed:
        return {**base,'status':'awaiting-range-authorization'}
    if client is None:
        return {**base,'status':'authorized-sheet-client-required'}
    folder = Path(output_dir)
    journal = folder/('joyspace-'+_fingerprint(envelope)[:24]+'.json')
    base['journalFile'] = str(journal.resolve())
    signature = _fingerprint(wanted)

    def check_identity():
        if client.identity() != (target.document,target.sheet):
            raise SheetUnavailable('当前文档或工作表与本次授权目标不符')

    def outcome(status, addr=None):
        return {**base,'status':status,**({'address':addr} if addr else {})}

    phase = 'preflight'
    try:
        with _lock(journal.with_suffix('.lock')):
            entry = json.loads(journal.read_bytes()) if journal.exists() else {
                'target':envelope,'cellsSha256':signature,'attempted':[]}
            if entry.get('target')!=envelope or entry.get('cellsSha256')!=signature:
                return outcome('original-range-has-a-different-result')
            attempted = set(entry['attempted'])
            check_identity()
            client.fresh()
            check_identity()
            to_write=[]
            for address,desired in wanted.items():
                seen = client.read(address)
                if _matches(seen,desired):
                    continue
                if tuple(seen)!=('blank',''):
                    return outcome('existing-content-protected', address)
                if address in attempted:
                    return outcome('awaiting-original-write-readback', address)
                to_write.append((address,desired))
            phase = 'dispatch'
            for address,desired in to_write:
                check_identity()
                actual = client.read(address)
                if _matches(actual,desired):
                    continue
                if tuple(actual)!=('blank',''):
                    return outcome('existing-content-protected', address)
                # Record intent before a browser action or service dispatch. A lost response cannot unlock a replay.
                entry['attempted'].append(address)
                _persist(journal,entry)
                try:
                    client.write_if_blank(address,desired)
                except CellOccupied:
                    entry['attempted'].remove(address)
                    _persist(journal,entry)
                    return outcome('existing-content-protected',address)
                except Exception:
                    base['onlineWritesAttempted']+=1
                    return outcome('awaiting-original-write-readback',address)
                base['onlineWritesAttempted']+=1
            phase = 'readback'
            client.fresh()
            check_identity()
            for address,desired in wanted.items():
                if not _matches(client.read(address),desired):
                    return outcome('readback-not-confirmed',address)
            entry['verifiedCells']=len(wanted)
            _persist(journal,entry)
            return {**outcome('verified'),'verifiedRows':len(rows),'verifiedCells':len(wanted)}
    except SheetUnavailable:
        return {**outcome('target-or-sheet-controls-unavailable'),'stage':phase}
    except Exception as exc:
        # Never include auth URLs, SDK payloads or response bodies from an external client.
        return {**outcome('online-receipt-unavailable'),'stage':phase,'errorType':type(exc).__name__}


class VisibleJoySpaceGrid:
    """Use labelled spreadsheet controls only. Unsupported canvas-only or ambiguous layouts stop safely."""
    def __init__(self,page,target):
        self.page,self.target=page,target

    def _one(self,locator):
        if locator.count()!=1 or not locator.first.is_visible():
            raise SheetUnavailable('当前工作表未提供唯一可见的表格控件')
        return locator.first

    def identity(self):
        try:
            book=document_key(self.page.url)
        except ValueError:
            raise SheetUnavailable('当前页尚未打开获授权的 JoySpace 文档') from None
        tab=self._one(self.page.get_by_role('tab',name=self.target.sheet,exact=True))
        if tab.get_attribute('aria-selected')!='true':
            raise SheetUnavailable('需要选中获授权的工作表')
        return book,self.target.sheet

    def fresh(self):
        self.page.reload(wait_until='domcontentloaded',timeout=20000)
        self.page.get_by_role('tab',name=self.target.sheet,exact=True).wait_for(state='visible',timeout=20000)
        self.identity()

    def _cell(self,address):
        if self.identity()!=(self.target.document,self.target.sheet):
            raise SheetUnavailable('目标工作表不符')
        box=self._one(self.page.get_by_role('textbox',name=re.compile(r'^(名称框|单元格地址|Name Box)$',re.I)))
        box.fill(address)
        box.press('Enter')
        if box.input_value().upper().replace('$','')!=address:
            raise SheetUnavailable('无法核实已选单元格的位置')
        m=re.fullmatch(r'([A-Z]+)([0-9]+)',address)
        col=column_index_from_string(m[1])
        grid=self._one(self.page.get_by_role('grid'))
        row=self._one(grid.locator(f'[role="row"][aria-rowindex="{m[2]}"]'))
        display=self._one(row.locator(f'[role="gridcell"][aria-colindex="{col}"]'))
        editor=self._one(self.page.get_by_role('textbox',name=re.compile(r'^(公式栏|编辑栏|Formula Bar)$',re.I)))
        return editor,display,box

    @staticmethod
    def _raw(editor):
        return editor.evaluate("el => typeof el.value === 'string' ? el.value : el.innerText")

    def read(self,address):
        editor,cell,_=self._cell(address)
        raw,display=self._raw(editor),cell.inner_text()
        if not isinstance(raw,str) or not isinstance(display,str):
            raise SheetUnavailable('无法读取所选单元格的编辑值和显示值')
        if raw=='' and display=='':return ('blank','')
        if raw.startswith("'") and raw[1:]==display:return ('text',display)
        if raw.startswith('='):
            return ('text',raw) if display==raw and self._text_format() else ('formula',raw)
        try:
            number=Decimal(raw)
        except (InvalidOperation,ValueError):
            return ('text',raw) if raw==display else ('unverified',display)
        if not number.is_finite():return ('unverified',display)
        # A numeric-looking SPU is text only if the visible format control or explicit formula-bar quote proves it.
        if raw==display and self._text_format():return ('text',raw)
        return ('number',format(number.normalize(),'f'))

    def _text_format(self):
        kind=self.page.get_by_role('combobox',name=re.compile(r'^(数字格式|单元格格式|Number Format)$',re.I))
        if kind.count()!=1 or not kind.first.is_visible():
            return False
        label=kind.first.evaluate("el => el.tagName === 'SELECT' ? el.selectedOptions[0]?.text : (el.value || el.innerText)")
        return str(label).strip().lower() in ('文本','text')

    def wait_selected(self,timeout):
        # Existing host pages can be injected directly. In interactive mode the user may sign in or select the tab.
        if timeout<=0 or timeout>600:
            raise ValueError('等待工作表的时限须为 1–600 秒')
        self.page.get_by_role('tab',name=self.target.sheet,exact=True,selected=True).wait_for(
            state='visible',timeout=timeout*1000)
        return self.identity()

    def write_if_blank(self,address,value):
        editor,cell,box=self._cell(address)
        if self._raw(editor)!='' or cell.inner_text()!='':
            raise CellOccupied()
        kind,text=value
        if kind=='blank':return
        literal=("'"+text) if kind=='text' else text
        # Guard the visible selected address and editable buffer again immediately before committing.
        editor.fill(literal)
        if (self.identity()!=(self.target.document,self.target.sheet)
                or box.input_value().upper().replace('$','')!=address or self._raw(editor)!=literal
                or cell.inner_text() not in ('',text)):
            editor.press('Escape')
            raise SheetUnavailable('编辑控件或选区已变，已退出本次编辑')
        editor.press('Enter')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--report',required=True,type=Path)
    p.add_argument('--output-dir',required=True,type=Path)
    p.add_argument('--document',required=True)
    p.add_argument('--sheet',required=True)
    p.add_argument('--range',required=True,dest='area')
    p.add_argument('--scope',choices=SCOPES,default='eligible')
    p.add_argument('--confirm',choices=['WRITE_SUREWIN_RANGE'])
    p.add_argument('--open-visible-browser',action='store_true')
    p.add_argument('--browser-channel',choices=('chrome','msedge','chromium'),default='chromium')
    p.add_argument('--wait-seconds',type=int,default=120)
    a=p.parse_args();report=json.loads(a.report.read_bytes());target=Target.parse(a.document,a.sheet,a.area)
    confirmed = a.confirm=='WRITE_SUREWIN_RANGE'
    result=send_to_sheet(report,a.output_dir,target,scope=a.scope,confirmed=confirmed)
    if confirmed and a.open_visible_browser:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=False,channel=None if a.browser_channel=='chromium' else a.browser_channel)
                try:
                    page=browser.new_page()
                    page.goto(target.document,wait_until='domcontentloaded',timeout=30000)
                    grid=VisibleJoySpaceGrid(page,target)
                    grid.wait_selected(a.wait_seconds)
                    result=send_to_sheet(report,a.output_dir,target,scope=a.scope,confirmed=True,client=grid)
                finally:
                    browser.close()
        except Exception as exc:
            result.update(status='authorized-sheet-client-required', errorType=type(exc).__name__)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['status']=='verified' else 2


if __name__=='__main__':
    raise SystemExit(main())

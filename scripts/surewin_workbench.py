"""Read a verified seller's official SureWin workbench using visible controls only."""
import json
import os
from pathlib import Path
from hashlib import sha256
import re
import time
from urllib.parse import urlsplit

try:
    from playwright.sync_api import Error as BrowserError, sync_playwright
except ImportError:
    BrowserError=RuntimeError
    sync_playwright=None


LANES = {
    'eligible': ('可新建稳赚推广','可参加稳赚计划','可参与稳赚计划','可推广商品','全部候选商品','商品推荐'),
    'active': ('已开稳赚计划','投放中商品','已参与稳赚计划','已加入商品','已开计划','计划列表'),
}
QUALIFIED = {'可参加','可参与','符合资格','可新建稳赚推广','可参与稳赚','可参加稳赚计划','稳赚'}
INELIGIBLE = {'不符合资格','不满足参与条件','不可参加','不可参与','无资格','暂不符合'}
ACTIVE = {'已开','已开启','已加入','已投放','投放中','推广中','已参与'}
NOT_ACTIVE = {'未开启','未开','尚未加入','未加入','未投放','未创建','未参与'}
SPU = r'(?:SPU(?:\s*ID|编码)?|商品编号|商品编码|商品ID)'
DECIMAL = re.compile(r'[0-9]+(?:\.[0-9]+)?')


class EvidenceGap(ValueError):
    pass


def _url_ok(url):
    parts=urlsplit(url)
    return parts.scheme=='https' and parts.hostname=='jzt.jd.com' and parts.port in (443,None) and not parts.username and not parts.password


def _endpoint(raw):
    value=raw or os.environ.get('SHOP_CDP') or os.environ.get('HEIDENG_MERCHANT_SHOP_CDP')
    if not value:
        raise EvidenceGap('AUTHORIZED_WORKBENCH_REQUIRED')
    url=urlsplit(value)
    if (url.scheme!='http' or url.hostname not in ('127.0.0.1','localhost','::1') or not url.port or url.username
            or url.password or url.path not in ('','/') or url.query or url.fragment):
        raise EvidenceGap('LOCAL_AUTHORIZED_BROWSER_REQUIRED')
    return value.rstrip('/')


def _merchant_account(shop, endpoint):
    name=os.environ.get('HEIDENG_MERCHANT_BROWSER_CONFIG')
    if not name:
        if os.environ.get('HEIDENG_MERCHANT_PACKAGE'):
            raise EvidenceGap('REGISTERED_MERCHANT_BROWSER_REQUIRED')
        return None
    cfg=json.loads(Path(name).read_text(encoding='utf-8-sig'))
    identity=cfg.get('identity') or {}
    profile_dir=Path(cfg.get('profileDir') or '.').resolve()
    base=(Path(os.environ.get('HEIDENG_MERCHANT_HOME') or '.')/'browser-profiles').resolve()
    if (cfg.get('owned') is not True or not (cfg.get('isolated') is True or cfg.get('verifiedReuse') is True)
            or not profile_dir.is_dir() or profile_dir==base or not profile_dir.is_relative_to(base)
            or not cfg.get('contextId') or str(cfg.get('cdpEndpoint','')).rstrip('/')!=endpoint
            or str(identity.get('shopId',''))!=shop['shopId'] or identity.get('shopName')!=shop['shopName']
            or identity.get('venderId') is not None and str(identity['venderId'])!=shop['venderId']):
        raise EvidenceGap('MERCHANT_SESSION_SCOPE_MISMATCH')
    return str(cfg['jztPinId']) if cfg.get('jztPinId') else None


def _visible(locator):
    return [node for node in locator.all() if node.is_visible()]


def _only(locator):
    matches=_visible(locator)
    return matches[0] if len(matches)==1 else None


def _exact(names):
    return re.compile('^(?:'+'|'.join(map(re.escape,names))+')$')


def _identity(page,shop,bound_account):
    if not _url_ok(page.url):
        raise EvidenceGap('OFFICIAL_JZT_PAGE_REQUIRED')
    areas=_visible(page.locator('header,[role="banner"],[aria-label="当前广告账户"],[aria-label="当前店铺"],[aria-label="账户信息"]'))
    text='\n'.join(node.inner_text(timeout=2000) for node in areas)
    stores=set(re.findall(r'店铺(?:\s*ID|编号|编码)\s*[：:]?\s*([0-9]+)(?!\d)',text,re.I))
    users=set(re.findall(r'(?:广告主(?:\s*ID|编号)|账户(?:\s*ID|编号)|投放账号|账户PIN)\s*[：:]?\s*([\w.@-]+)',text,re.I))
    if stores and stores!={shop['shopId']} or len(users)>1 or bound_account and users and users!={bound_account}:
        raise EvidenceGap('AD_ACCOUNT_MISMATCH')
    if stores=={shop['shopId']}:
        account=next(iter(users),None)
        return {'basis':'visible-advertiser-shop-id','shopId':shop['shopId'],
                'accountFingerprint':sha256(account.encode()).hexdigest() if account else None}
    if bound_account and users=={bound_account}:
        return {'basis':'registered-shop-and-visible-ad-account','shopId':shop['shopId'],
                'accountFingerprint':sha256(bound_account.encode()).hexdigest()}
    raise EvidenceGap('AD_ACCOUNT_IDENTITY_UNVERIFIED')


def _click(node):
    node.click(timeout=3500)


def _view(page,lane):
    names=LANES[lane]
    tabs=_visible(page.get_by_role('tab',name=_exact(names)))
    named_tables=_visible(page.get_by_role('table',name=_exact(names)))
    if len(tabs)==1:
        title=tabs[0].inner_text().strip()
        if tabs[0].get_attribute('aria-selected')!='true':
            _click(tabs[0])
        scoped=_only(page.get_by_role('tabpanel',name=title,exact=True))
        if scoped is None:
            scoped=_only(page.locator('[role="tabpanel"]:visible'))
        if scoped is not None:
            table=_only(scoped.get_by_role('table'))
            if table is not None:
                return scoped,table,title
        named_tables=_visible(page.get_by_role('table',name=title,exact=True))
    elif not named_tables:
        # Workbenches may expose a read-only module link instead of a tab widget.
        links=_visible(page.get_by_role('link',name=_exact(names)))
        if len(links)==1:
            from urllib.parse import urljoin
            href=links[0].get_attribute('href')
            if href and _url_ok(urljoin(page.url,href)) and links[0].get_attribute('target') in (None,'','_self'):
                title=links[0].inner_text().strip()
                _click(links[0])
                named_tables=_visible(page.get_by_role('table',name=title,exact=True))
    if len(named_tables)==1:
        table=named_tables[0]
        title=table.get_attribute('aria-label') or table.locator('caption').inner_text()
        # Use a surrounding region when present so pagination cannot click a different list.
        region=_only(page.get_by_role('region',name=title,exact=True))
        return region if region is not None else table,table,title
    raise EvidenceGap('SUREWIN_VIEW_NOT_IDENTIFIED')


def _resolve_columns(table):
    headers=[re.sub(r'\s+','',n.inner_text()).strip() for n in _visible(table.get_by_role('columnheader'))]
    if not headers:
        raise EvidenceGap('VISIBLE_REPORT_COLUMNS_UNVERIFIED')
    return headers


def _cell(cells,headers,labels):
    indices=[i for i,h in enumerate(headers) if h in labels]
    if len(indices)!=1:
        return ''
    index=indices[0]
    return cells[index].strip() if index<len(cells) else ''


def _spu(row,headers,cells=None):
    if cells is None:
        cells=row.get_by_role('cell').all_inner_texts()
    value=_cell(cells,headers,('SPU','SPUID','SPU编码','商品编号','商品编码','商品ID'))
    if re.fullmatch(r'[1-9][0-9]*',value):
        return value
    ids=set(re.findall(SPU+r'\s*[：:#]?\s*([1-9][0-9]*)(?!\d)',row.inner_text(),re.I))
    return ids.pop() if len(ids)==1 else None


def _num(value):
    text=str(value or '').strip()
    return text if DECIMAL.fullmatch(text) and any(c in '123456789' for c in text) else None


def _dialog(page,row,sid,guard):
    # A viewing action or an explicitly labelled dialog opener is safe; never press an enrol/submit action.
    view=_only(row.get_by_role('button',name=_exact(('查看推荐投产比','查看投产建议','查看推荐ROI','查看出价建议'))))
    if view is None:
        view=_only(row.locator('[aria-haspopup="dialog"]').filter(has_text=_exact(('加入稳赚计划','加入稳赚','设置目标投产比','查看详情'))))
    if view is None:
        return {}
    guard()
    _click(view)
    try:
        dialog=page.get_by_role('dialog')
        dialog.first.wait_for(state='visible',timeout=3000)
        node=_only(dialog)
        if node is None:
            raise EvidenceGap('AMBIGUOUS_RECOMMENDATION_DIALOG')
        ids=set(re.findall(SPU+r'\s*[：:#]?\s*([1-9][0-9]*)(?!\d)',node.inner_text(),re.I))
        # Opening a row alone cannot prove a reused popup finished loading that product.
        if ids!={sid}:
            return {}
        field=_only(node.get_by_label(_exact(('目标成交投产比','目标投产比','推荐目标投产比','推荐ROI','目标ROI'))))
        value=_num(field.input_value(timeout=1500)) if field is not None else None
        text=node.inner_text()
        limits=set(re.findall(r'投产比\s*(?:需|须)?\s*(?:≤|小于等于)\s*([0-9]+(?:\.[0-9]+)?)',text))
        tiers=set()
        for choice in _visible(node.get_by_role('radio')):
            label=choice.inner_text() or choice.get_attribute('aria-label') or ''
            match=re.fullmatch(r'\s*([0-9]+(?:\.[0-9]+)?)\s*[（(]?荐[）)]?\s*',label)
            if match:
                tiers.add(match[1])
        guard()
        return {'dialogPrefill':value,'dialogUpperBound':next(iter(limits)) if len(limits)==1 else None,
                'dialogRecommendedTier':next(iter(tiers)) if len(tiers)==1 else None}
    finally:
        dialogs=_visible(page.get_by_role('dialog'))
        if len(dialogs)==1:
            close=_only(dialogs[0].get_by_role('button',name=_exact(('取消','关闭','返回'))))
            if close is not None:
                _click(close)
            else:
                page.keyboard.press('Escape')
        if _visible(page.get_by_role('dialog')):
            raise EvidenceGap('DIALOG_NEEDS_MANUAL_CLOSE')


def _row(page,row,headers,title,lane,guard,inspect_dialog,cells=None):
    if cells is None:
        cells=row.get_by_role('cell').all_inner_texts()
    sid=_spu(row,headers,cells)
    if not sid:
        raise EvidenceGap('AD_ROW_SPU_UNVERIFIED')
    q=_cell(cells,headers,('资格','参与资格','参加资格','稳赚资格','推荐理由','推荐原因'))
    state=_cell(cells,headers,('投放状态','投放情况','参与状态','加入状态','计划状态'))
    qualified=True if q in QUALIFIED else False if q in INELIGIBLE else None
    active=True if state in ACTIVE else False if state in NOT_ACTIVE else None
    if not q and title in ('可新建稳赚推广','可参加稳赚计划','可参与稳赚计划'):
        qualified=True
    if not state and title in ('投放中商品','已开稳赚计划','已加入商品','已参与稳赚计划'):
        active=True
    item={'spuId':sid,'currentEligible':qualified,'active':active,'qualificationText':q,'planStatusText':state,
          'visibleRecommended':_num(_cell(cells,headers,('推荐目标投产比','推荐ROI','推荐投产比'))),
          'topPriceTroi':_num(_cell(cells,headers,('可填上限','投产比上限','最高可填投产比','topPriceTroi'))),
          'selectedTier':_num(_cell(cells,headers,('荐档','系统推荐档','建议投产比（荐）','推荐档位')))}
    if inspect_dialog and qualified is True:
        try:
            item.update(_dialog(page,row,sid,guard))
        except BrowserError:
            # Preserve the visible pool/status evidence if an individual recommendation cannot be read.
            if _visible(page.get_by_role('dialog')):
                raise EvidenceGap('DIALOG_NEEDS_MANUAL_CLOSE') from None
            item['dialogIssue']='PREFILL_NOT_OBSERVED'
    return item


def _rows(table):
    return [r for r in _visible(table.get_by_role('row')) if r.get_by_role('cell').count()]


def _read_lane(page,lane,guard,inventory_ids):
    result={'complete':False,'rows':[],'pageCount':0,'reportedTotal':None}
    seen=set()
    try:
        guard()
        area,table,title=_view(page,lane)
        result['visibleView']=title
        result['coversActiveSpus']=lane=='active' and title in ('投放中商品','已开稳赚计划','已加入商品','已参与稳赚计划')
        for n in range(1,10001):
            guard()
            headers=_resolve_columns(table)
            data=_rows(table)
            total_values=set(re.findall(r'共\s*([0-9][0-9,]*)\s*(?:条|个商品|件商品)',area.inner_text()))
            total=int(total_values.pop().replace(',','')) if len(total_values)==1 else None
            if n==1:
                result['reportedTotal']=total
            elif result['reportedTotal']!=total:
                raise EvidenceGap('AD_TOTAL_CHANGED')
            keys=[]
            for row in data:
                cells=row.get_by_role('cell').all_inner_texts()
                sid=_spu(row,headers,cells)
                if not sid:
                    if total==0 and row.inner_text().strip() in ('暂无数据','暂无商品','暂无计划'):
                        continue
                    raise EvidenceGap('AD_ROW_SPU_UNVERIFIED')
                if sid in keys or sid in seen:
                    result.setdefault('duplicateSpuIds',[]).append(sid)
                    raise EvidenceGap('AD_ROWS_NOT_UNIQUE')
                keys.append(sid)
                item=_row(page,row,headers,title,lane,guard,sid in inventory_ids,cells)
                result['rows'].append(item)
            seen.update(keys)
            result['pageCount']=n
            guard()
            next_page=_only(area.get_by_role('button',name=_exact(('下一页','下页','Next','Next Page'))))
            can_next=next_page is not None and next_page.is_enabled() and next_page.get_attribute('aria-disabled')!='true'
            if not can_next:
                if total is not None and len(seen)==total:
                    result['complete']=True
                else:
                    result['issue']='AD_PAGINATION_COVERAGE_UNVERIFIED'
                break
            if not keys or total is not None and len(seen)>=total:
                raise EvidenceGap('AD_PAGINATION_CONFLICT')
            guard()
            _click(next_page)
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                new=_rows(table)
                if new and _spu(new[0],headers) not in (None,*keys):
                    break
                time.sleep(.1)
            else:
                raise EvidenceGap('AD_PAGE_DID_NOT_ADVANCE')
        else:
            result['issue']='AD_PAGE_LIMIT'
    except (BrowserError,EvidenceGap) as error:
        if isinstance(error,EvidenceGap) and str(error) in ('AD_ACCOUNT_MISMATCH','AD_ACCOUNT_IDENTITY_UNVERIFIED','OFFICIAL_JZT_PAGE_REQUIRED'):
            raise
        result['issue']=str(error) if isinstance(error,EvidenceGap) else 'VISIBLE_VIEW_UNAVAILABLE'
    return result


def _retry(page,ids,guard):
    if not ids:
        return [],0
    found=[]
    attempts=0
    try:
        guard()
        area,table,title=_view(page,'eligible')
        field=_only(area.get_by_role('textbox',name=_exact(('商品编号','商品编码','SPU','SPUID','搜索商品编号'))))
        if field is None:
            return [],0
        search=_only(area.get_by_role('button',name=_exact(('查询','搜索'))))
        if search is None:
            return [],0
        for sid in ids:
            guard()
            attempts+=1
            field.fill(sid)
            _click(search)
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                headers=_resolve_columns(table)
                rows=_rows(table)
                matches=[r for r in rows if _spu(r,headers)==sid]
                if len(matches)==1:
                    found.append(_row(page,matches[0],headers,title,'eligible',guard,True))
                    break
                if len(matches)>1:
                    break
                time.sleep(.1)
    except (BrowserError,EvidenceGap) as exc:
        if isinstance(exc,EvidenceGap) and str(exc) in ('AD_ACCOUNT_MISMATCH','AD_ACCOUNT_IDENTITY_UNVERIFIED','OFFICIAL_JZT_PAGE_REQUIRED'):
            raise
    return found,attempts


def read_workbench(inventory,endpoint=None):
    shop=inventory['shop']
    try:
        if sync_playwright is None:
            raise EvidenceGap('PLAYWRIGHT_NOT_INSTALLED')
        if not endpoint and not os.environ.get('SHOP_CDP') and not os.environ.get('HEIDENG_MERCHANT_SHOP_CDP'):
            config=os.environ.get('HEIDENG_MERCHANT_BROWSER_CONFIG')
            if config:
                endpoint=json.loads(Path(config).read_text(encoding='utf-8-sig')).get('cdpEndpoint')
        endpoint=_endpoint(endpoint)
        bound_account=_merchant_account(shop,endpoint)
        with sync_playwright() as pw:
            browser=pw.chromium.connect_over_cdp(endpoint,timeout=7000)
            pages=[]
            for context in browser.contexts:
                for p in context.pages:
                    if not _url_ok(p.url):
                        continue
                    try:
                        _identity(p,shop,bound_account)
                        pages.append(p)
                    except EvidenceGap:
                        continue
            sure=[p for p in pages if 'surewin' in p.url.lower()]
            selected=sure or pages
            if len(selected)!=1:
                raise EvidenceGap('MATCHING_JZT_WORKBENCH_REQUIRED')
            tab=selected[0].context.new_page()
            try:
                tab.goto('https://jzt.jd.com/sureWin/#/landingPage',wait_until='domcontentloaded',timeout=15000)
                tab.locator('header,[role=banner],[aria-label="当前广告账户"],[aria-label="当前店铺"],[aria-label="账户信息"]').first.wait_for(state='visible',timeout=7000)
                identity=_identity(selected[0],shop,bound_account)
                def guard():
                    observed=_identity(tab,shop,bound_account)
                    if observed!=identity:
                        raise EvidenceGap('AD_ACCOUNT_MISMATCH')
                    return observed
                guard()
                ids={p['spuId'] for p in inventory['rows']}
                eligible=_read_lane(tab,'eligible',guard,ids)
                active=_read_lane(tab,'active',guard,ids)
                missing={r['spuId'] for r in eligible['rows']+active['rows'] if r.get('currentEligible') is True
                         and r['spuId'] in ids and not r.get('dialogPrefill')}
                targeted,count=_retry(tab,sorted(missing),guard)
                guard()
                return {'checkedShop':shop,'identityEvidence':identity,'eligible':eligible,'active':active,
                        'targeted':targeted,'targetedRetryCount':count}
            finally:
                tab.close()
    except (BrowserError,OSError,ValueError,AttributeError,KeyError) as error:
        reason=str(error) if isinstance(error,EvidenceGap) else 'AUTHORIZED_AD_WORKBENCH_UNAVAILABLE'
        return {'issue':reason,'eligible':{'complete':False,'rows':[]},'active':{'complete':False,'rows':[]}}

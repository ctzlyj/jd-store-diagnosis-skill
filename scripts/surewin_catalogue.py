"""Read the authenticated on-sale SPU denominator and compare authorized SureWin screen evidence."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

def read_workbench(inventory, endpoint=None):
    try:
        from surewin_workbench import read_workbench as inspect_page
    except ModuleNotFoundError as error:
        if (error.name or '').split('.')[0] != 'playwright':
            raise
        return {'checkedShop': {}, 'eligible': {'complete': False, 'rows': []},
                'active': {'complete': False, 'rows': []}, 'issue': 'browser-driver-unavailable'}
    return inspect_page(inventory, endpoint)


def number(value):
    if value is None or isinstance(value,bool) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',str(value).strip()):
        return None
    try:
        val=Decimal(str(value).strip())
        if val.is_finite() and val >= 0:
            return format(val.normalize(),'f')
    except InvalidOperation:
        pass
    return None


def _atomic(path, data):
    temp=path.with_name('.'+path.name+'.'+uuid4().hex+'.tmp')
    try:
        temp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


def _flag(records, key):
    values={r[key] for r in records if type(r.get(key)) is bool}
    return (next(iter(values)) if len(values)==1 else None),len(values)>1


def _roi(records, key):
    fields={'topPriceTroi':('topPriceTroi','dialogUpperBound'),'selectedTier':('selectedTier','dialogRecommendedTier')}.get(key,(key,))
    values={v for r in records for field in fields if (v:=number(r.get(field))) is not None}
    return (next(iter(values)) if len(values)==1 else None),len(values)>1


def build_report(inventory, views):
    shop=inventory['shop']
    bound=views.get('checkedShop') or {}
    verified=all(str(bound.get(k,''))==str(shop[k]) for k in ('shopId','venderId','shopName','profile'))
    observed=defaultdict(list)
    for lane in ('eligible','active'):
        lane_data=views.get(lane,{})
        duplicates=set(lane_data.get('duplicateSpuIds',()))
        if verified:
            for r in lane_data.get('rows',[]):
                sid=str(r['spuId'])
                if sid in duplicates:
                    observed[sid].append({'spuId':sid,'view':lane,'issue':'duplicate-list-spu'})
                else:
                    observed[sid].append({**r,'view':lane})
    if verified:
        for r in views.get('targeted',[]):
            observed[str(r['spuId'])].append({**r,'view':'targeted'})
    rows=[]
    for product in inventory['rows']:
        sid=product['spuId']
        facts=observed[sid]
        eligible,qual_conflict=_flag(facts,'currentEligible')
        active,state_conflict=_flag(facts,'active')
        # Only a complete, enumerated active-SPU view can establish absence of an active single-product plan.
        active_view=views.get('active',{})
        if active is None and not state_conflict and verified and active_view.get('complete') and active_view.get('coversActiveSpus'):
            if not any(r['view']=='active' for r in facts):
                active=False
        values={}
        conflicts=[]
        for key in ('dialogPrefill','topPriceTroi','selectedTier','visibleRecommended'):
            values[key],conflict=_roi(facts,key)
            if conflict:
                conflicts.append(key)
        recommended=None
        basis=None
        if eligible is True and 'dialogPrefill' not in conflicts and values['dialogPrefill'] is not None:
            recommended,basis=values['dialogPrefill'],'dialogPrefill'
        comparison='not-observed'
        if values['dialogPrefill'] is not None and values['topPriceTroi'] is not None:
            comparison='same' if values['dialogPrefill']==values['topPriceTroi'] else 'different'
        state=('active' if active is True else 'ineligible' if eligible is False else
               'eligible-not-active' if eligible is True and active is False else 'unknown')
        reasons=[]
        if any(r.get('issue')=='duplicate-list-spu' for r in facts):
            reasons.append('duplicate-list-spu')
        if not verified:
            reasons.append(views.get('issue','ad-account-not-verified'))
        if qual_conflict or state_conflict:
            reasons.append('conflicting-status-evidence')
        if eligible is None:
            reasons.append('eligibility-unverified')
        if eligible is True and recommended is None:
            reasons.append('recommendation-unverified')
        if conflicts:
            reasons.append('conflicting-roi-evidence')
        rows.append({**product,'currentEligible':eligible,'active':active,'eligibility':state,'recommendedRoi':recommended,
                     'roiSource':basis,**values,'prefillVsUpperBound':comparison,'conflictingRoiFields':conflicts,
                     'reason':reasons,'evidence':facts})
    coverage={'inventoryCount':len(rows),'inventoryComplete':inventory['complete'],'inventoryReportedTotal':inventory.get('reportedTotal'),
              'eligibleCount':sum(r['currentEligible'] is True for r in rows),'activeCount':sum(r['active'] is True for r in rows),
              'eligibleNotActiveCount':sum(r['eligibility']=='eligible-not-active' for r in rows),
              'ineligibleCount':sum(r['currentEligible'] is False for r in rows),
              'unknownCount':sum(r['currentEligible'] is None for r in rows),
              'missingRoiCount':sum(r['currentEligible'] is True and not r['recommendedRoi'] for r in rows),
              'prefillDiffersFromUpperBound':sum(r['prefillVsUpperBound']=='different' for r in rows),
              'participationUnknownCount':sum(r['active'] is None for r in rows)}
    scopes={k:{f:v for f,v in views.get(k,{}).items() if f!='rows'} for k in ('eligible','active')}
    complete=(inventory['complete'] and verified and all(s.get('complete') for s in scopes.values())
              and not any(coverage[k] for k in ('unknownCount','missingRoiCount','participationUnknownCount')))
    return {'schemaVersion':1,'status':'complete' if complete else 'partial','shop':shop,
            'observedAt':datetime.now(timezone.utc).isoformat(),'onSaleObservedAt':inventory.get('observedAt'),
            'coverage':coverage,'views':scopes,'advertisingIdentity':views.get('identityEvidence'),
            'advertisingIssue':views.get('issue'),'inventoryIssue':inventory.get('error'),
            'targetedRetryCount':views.get('targetedRetryCount',0),'readOnly':True,'platformWrites':0,
            'officialCalls':inventory['officialCalls'],'rows':rows}


def read_inventory(args):
    command=[os.environ.get('HEIDENG_NODE_EXECUTABLE') or 'node',str(Path(__file__).with_name('surewin_inventory.cjs')),
             args.profile,args.shop_id,args.shop_name]
    proc=subprocess.run(command,capture_output=True,text=True,encoding='utf8',errors='replace')
    if proc.returncode:
        err=proc.stderr.strip()
        raise ValueError(err if re.fullmatch('[A-Z_]+',err) else 'OFFICIAL_INVENTORY_UNAVAILABLE')
    return json.loads(proc.stdout)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile',required=True)
    parser.add_argument('--shop-id',required=True)
    parser.add_argument('--shop-name',required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--endpoint',help='本机已授权且可核店的京准通浏览器 CDP 地址')
    args=parser.parse_args(argv)
    try:
        inventory=read_inventory(args)
        run=args.output.resolve()/('surewin-'+uuid4().hex)
        run.mkdir(parents=True)
        if inventory['rows']:
            views=read_workbench(inventory,args.endpoint)
        else:
            views={'eligible':{'complete':bool(inventory['complete']),'rows':[]},
                   'active':{'complete':bool(inventory['complete']),'rows':[]},
                   'checkedShop':inventory['shop'],'issue':'no-confirmed-on-sale-products'}
        report=build_report(inventory,views)
        _atomic(run/'report.json',report)
        from surewin_export import export_local
        outputs=export_local(report,run)
        print(json.dumps({'status':report['status'],'coverage':report['coverage'],'platformWrites':0,
                          'advertisingIssue':report['advertisingIssue'],'inventoryIssue':report['inventoryIssue'],
                          'viewCoverage':report['views'],'reportFile':str(run/'report.json'),**outputs},ensure_ascii=False))
        return 0 if report['status']=='complete' else 2
    except (ValueError,OSError,RuntimeError) as exc:
        message=str(exc)
        print(json.dumps({'status':'blocked','reason':message if re.fullmatch('[A-Z_]+',message) else 'LOCAL_OPERATION_FAILED',
                          'platformWrites':0},ensure_ascii=False))
        return 2


if __name__=='__main__':
    raise SystemExit(main())

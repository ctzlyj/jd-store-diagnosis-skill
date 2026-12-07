"""Export a SureWin catalogue without changing advertising settings."""
import argparse
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile


HEADERS = ('SPU', '商品标题', '稳赚推荐ROI')
SCOPES = ('eligible', 'new')
EXCEL_ROWS = 1048576
INVALID_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _text(value, field):
    if not isinstance(value, str) or len(value) > 32767 or INVALID_XML.search(value):
        raise ValueError(f'{field} 含 Excel 无法无损保存的内容')
    return value


def _decimal(value):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError('推荐 ROI 需要数值或空值')
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError('推荐 ROI 需要数值或空值') from exc
    if not number.is_finite() or number < 0:
        raise ValueError('推荐 ROI 需要有限的非负数值')
    if number and (len(number.normalize().as_tuple().digits) > 15 or not -307 <= number.adjusted() <= 307):
        raise ValueError('推荐 ROI 的精度或量级超出 Excel 数值范围')
    return number


def catalogue(report):
    if not isinstance(report, dict) or not isinstance(report.get('rows'), list):
        raise ValueError('缺少报告行')
    records = []
    seen = set()
    for raw in report['rows']:
        if not isinstance(raw, dict) or not all(k in raw for k in ('currentEligible', 'active', 'recommendedRoi')):
            raise ValueError('来源报告须分别提供资格、投放状态和推荐 ROI')
        spu = str(raw.get('spuId', ''))
        if not re.fullmatch(r'[0-9]{1,64}', spu) or spu in seen:
            raise ValueError('SPU 编号缺失、重复或格式无效')
        seen.add(spu)
        eligible, active = raw['currentEligible'], raw['active']
        if any(x is not None and type(x) is not bool for x in (eligible, active)):
            raise ValueError('资格和投放状态须为 true、false 或 null')
        records.append((spu, _text(raw.get('title') or '', '标题'), _decimal(raw['recommendedRoi']), eligible, active))
    if len(records) >= EXCEL_ROWS:
        raise ValueError('结果超过单个 Excel 工作表的行数限制')
    return records


def opportunity_rows(records, scope):
    if scope not in SCOPES:
        raise ValueError('未知导表口径')
    selected = [row[:3] for row in records if row[3] is True and (scope == 'eligible' or row[4] is False)]
    # A stable sort retains the source report order for equal and missing ROI.
    return sorted(selected, key=lambda row: (row[2] is None, -row[2] if row[2] is not None else 0))


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')
    return sha256(data).hexdigest()


def _set(cell, value):
    if isinstance(value, str):
        cell.value = value
        cell.data_type = 's'  # Assign explicit literal text even for an input beginning with "=".
        cell.number_format = '@'
    elif value is not None:
        cell.value = value


def _line(sheet, row, values):
    for col, value in enumerate(values, 1):
        _set(sheet.cell(row, col), value)


def _style(sheet, widths, last_row):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    sheet.freeze_panes = 'A2'
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 25
    for idx, width in enumerate(widths, 1):
        cell = sheet.cell(1, idx)
        cell.fill = PatternFill('solid', fgColor='244756')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(vertical='center')
        sheet.column_dimensions[get_column_letter(idx)].width = width
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(widths))}{last_row}'


def export_local(report, output_dir, *, scope='eligible'):
    from openpyxl import Workbook, load_workbook
    records = catalogue(report)
    rows = opportunity_rows(records, scope)
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    digest = _digest({'scope':scope, 'report':report})
    name = '可参加' if scope == 'eligible' else '可新开'
    destination = folder/f'稳赚{name}-{digest[:16]}.xlsx'
    matrix = [HEADERS, *rows]
    checks = [('SPU', '当前资格', '已开启', '推荐ROI观测')]
    for spu, _, value, eligible, active in records:
        checks.append((spu, {True:'可参加',False:'不符合',None:'待核'}[eligible],
                       {True:'是',False:'否',None:'待核'}[active],
                       '已取得' if value is not None else '未取得'))
    shop = report.get('shop') or {}
    coverage = report.get('coverage') or {}
    info = [('项目','值'),('导出范围','所有已确认可参加' if scope=='eligible' else '已确认可参加且未开启'),
            ('来源报告状态',str(report.get('status') or '待核')),('店铺',str(shop.get('shopName') or '')),
            ('观测时间',str(report.get('observedAt') or '')),('报告库存行数',len(records)),
            ('源端库存数量',coverage.get('inventoryCount')),('本表商品行数',len(rows)),
            ('其中未取得推荐ROI',sum(r[2] is None for r in rows)),
            ('已开启但当前资格待核',sum(a is True and e is None for _,_,_,e,a in records)),
            ('排序','推荐ROI降序，同分保持来源次序，缺值排在最后'),('来源摘要',digest)]

    def validate(path):
        try:
            book = load_workbook(path, read_only=True, data_only=False)
            try:
                if book.sheetnames != [name, '覆盖说明', '核对明细']:
                    raise ValueError('已有文件的工作表不符')
                for title, expected in ((name,matrix),('覆盖说明',info),('核对明细',checks)):
                    sheet = book[title]
                    if sheet.max_row != len(expected) or sheet.max_column != len(expected[0]):
                        raise ValueError('已有文件的行列范围不符')
                    for actual, values in zip(sheet.iter_rows(),expected):
                        for cell, value in zip(actual,values):
                            if isinstance(value,Decimal):
                                ok = cell.data_type=='n' and _decimal(cell.value)==value
                            elif isinstance(value,str):
                                ok = cell.value in ('',None) if not value else cell.data_type=='s' and cell.value==value
                            else:
                                ok = cell.value==value
                            if not ok:
                                raise ValueError('已有文件与本次来源数据不一致')
            finally:
                book.close()
        except (OSError, KeyError) as exc:
            raise ValueError('无法核实已有的 Excel 文件') from exc

    if destination.exists():
        validate(destination)
    else:
        book = Workbook()
        sheet = book.active
        sheet.title = name
        for title, data, widths in ((name,matrix,(25,68,20)),('覆盖说明',info,(32,74)),('核对明细',checks,(25,24,18,24))):
            tab = sheet if title==name else book.create_sheet(title)
            for number, values in enumerate(data,1):
                _line(tab,number,values)
            _style(tab,widths,len(data))
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.surewin-', suffix='.xlsx', delete=False) as tmp:
            temporary = Path(tmp.name)
        try:
            book.save(temporary)
            book.close()
            validate(temporary)
            try:
                os.link(temporary, destination)  # Publish the complete workbook without clobbering an existing file.
            except FileExistsError:
                validate(destination)
        finally:
            book.close()
            temporary.unlink(missing_ok=True)
    return {'xlsxFile':str(destination.resolve()), 'scope':scope,'rowCount':len(rows),
            'missingRoiCount':sum(r[2] is None for r in rows),'contentSha256':digest}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--report',type=Path,required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    p.add_argument('--scope',choices=SCOPES,default='eligible')
    args=p.parse_args()
    result=export_local(json.loads(args.report.read_bytes()), args.output_dir,scope=args.scope)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    main()

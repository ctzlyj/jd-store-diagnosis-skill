"""Read-only POP calculations. All identifiers and quantities refer to one verified shop."""
import csv
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
import io
import re
from collections import defaultdict


def label(row, field):
    value = row.get(field)
    if not isinstance(value, str) or not value or value.strip() != value or not value.isprintable():
        raise ValueError(f"缺少有效文本 {field}")
    return value


def identifier(row, field):
    key = label(row, field)
    if not re.fullmatch(r"[0-9]{1,32}", key) or not int(key):
        raise ValueError(f"缺少有效编号 {field}")
    return key


def scope(data):
    if not isinstance(data, dict):
        raise ValueError("须提供单店汇总对象")
    return {key: identifier(data, key) for key in ("shopId", "venderId")}


def rows(data, name="rows"):
    expected = scope(data)
    values = data.get(name)
    if not isinstance(values, list) or not values:
        raise ValueError(f"{name} 需要非空明细")
    for item in values:
        if not isinstance(item, dict) or any(item.get(k, v) != v for k, v in expected.items()):
            raise ValueError("明细所属店铺或主体不一致")
        yield item


def count(value):
    if type(value) is not int or not 0 <= value <= 10**12:
        raise ValueError("件数或天数应为明确的非负整数")
    return value


def number(value, rate=False):
    # Reject binary floats, exponents, formulas and unspecified units.
    if type(value) not in (str, int):
        raise ValueError("金额与比例须使用十进制字符串或整数")
    raw = str(value)
    percent = rate and raw.endswith("%")
    text = raw[:-1] if percent else raw
    if not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,8})?", text):
        raise ValueError("金额或费率应为明确的非负十进制文本")
    return Decimal(text) / (100 if percent else 1)


def window(period):
    if not isinstance(period, list) or len(period) != 2 or any(
            not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in period):
        raise ValueError("须给出起止日期")
    if date.fromisoformat(period[1]) < date.fromisoformat(period[0]):
        raise ValueError("日期区间倒置")
    return period


def check_money_basis(data):
    if not isinstance(data, dict) or data.get("currency", "CNY") not in ("CNY", "RMB", "人民币") or (
            data.get("moneyUnit", "元") not in ("元", "人民币元", "yuan")):
        raise ValueError("请先核对并统一币种和金额单位，当前仅接受人民币元")


def profit(data):
    """A scenario estimate using delivered units, one price and known period spend."""
    result = scope(data)
    check_money_basis(data)
    period = window(data.get("period"))
    if data.get("adPeriod") != period:
        raise ValueError("广告费与成交统计期间不一致")
    units = count(data.get("units"))
    price, cost, extras, spend = (number(data.get(k)) for k in
                                 ("effectivePrice", "unitCost", "unitExtras", "adSpend"))
    rates = [label(data, key) for key in ("returnRate", "feeRate")]
    if not all(r.endswith("%") for r in rates):
        raise ValueError("请用明确百分比提供退货率和费率")
    returns, fee = [number(r, True) for r in rates]
    if max(returns, fee) > 1 or price <= 0:
        raise ValueError("费率超界或到手价无效")
    def money(x):
        return format(x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    with localcontext() as ctx:
        ctx.prec = 72
        retained = units * (1 - returns)
        revenue = retained * price
        deduction = retained * (cost + extras)
        charges = revenue * fee
        return dict(result, spuId=identifier(data, "spuId"), period=period, status="estimate",
                    retainedUnits=format(retained, "f"), estimatedSales=money(revenue),
                    goodsAndExtras=money(deduction), fees=money(charges), adSpend=money(spend),
                    estimatedContribution=money(revenue-deduction-charges-spend),
                    basis="按留存件数、单一到手价、单件成本及附加费、销售扣率和同期实际广告费估算。未计其他损益。")


def product_scope(data):
    return dict(scope(data), productId=identifier(data, "productId"), skuId=identifier(data, "skuId"))


def timestamp(data):
    value = label(data, "asOf")
    if datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError("库存快照时间必须带时区")
    return value


def normalize_stock(data):
    """Validate a host-projected receipt. No credentials or transport are accepted here."""
    ids = product_scope(data)
    source = data.get("source")
    if source not in ("jdo-cli", "bpcli", "warehouse-export"):
        raise ValueError("库存来源不明确")
    if (data.get("status") != "checked" or data.get("readOnly") is not True
            or data.get("complete", source == "jdo-cli") is not True
            or data.get("ok", True) is not True or data.get("error") or data.get("errorList")
            or data.get("success", True) is not True or data.get("partial", False) is not False
            or data.get("storeId") is not None or data.get("paginationData") is not None
            or any(data.get(k, False) is not False for k in ("hasMore", "hasNext", "hasNextPage"))
            or any(k in data for k in ("pageNum", "totalPages", "nextCursor", "cursor"))):
        raise ValueError("仅接受完整的只读库存回执")
    observed = timestamp(data)
    locations = {}
    for row in rows(data, "warehouses"):
        key = identifier(row, "warehouseId")
        if key.startswith("0") or key in locations or row.get("storeId") is not None:
            raise ValueError("仓号重复或混入门店库存")
        if row.get("asOf", observed) != observed:
            raise ValueError("分仓现存量的时间不一致")
        if any(row.get(k, v) != v for k, v in ids.items()):
            raise ValueError("库存商品与所选商品不一致")
        locations[key] = count(row.get("onHand"))
    if "totalItems" in data and count(data["totalItems"]) != len(locations):
        raise ValueError("库存回执仓库行数不完整")
    return dict(ids, source=source, asOf=observed, warehouses=locations)


def bp_stock(request, read_verified_stock):
    """Host injects a fixed, read-only BP adapter that verifies account and exhausts pages.

    The adapter projects the host result onto the shared stock contract. It never
    accepts command names, executable paths or arbitrary BP arguments from the file.
    """
    identity = product_scope(request)
    receipt = read_verified_stock(**identity)
    snapshot = normalize_stock(receipt)
    if snapshot["source"] != "bpcli" or product_scope(snapshot) != identity:
        raise ValueError("宿主库存的来源、主体或商品不符")
    return {**identity, "asOf": snapshot["asOf"], "source": "bpcli", "status": "checked",
            "readOnly": True, "complete": True, "warehouses": [
                {"warehouseId": key, "onHand": units} for key, units in snapshot["warehouses"].items()]}


def replenish(data, stock, pack=1):
    ids = product_scope(data)
    snap = normalize_stock(stock)
    if any(snap[key] != value for key, value in ids.items()) or snap["asOf"] != timestamp(data):
        raise ValueError("商品、店铺或库存快照时间不符")
    style = label(data, "style")
    if style in {"清仓款", "退仓款", "其他款"}:
        return dict(ids, status="skipped", reason="该款型跳过补货")
    days = count(data.get("periodDays"))
    if days not in (1, 7, 14, 30) or not count(pack):
        raise ValueError("出库周期须为 1/7/14/30 天，每包件数必须大于零")
    horizon = count(data.get("turnoverDays")) + count(data.get("shippingDays"))
    planned, seen = [], set()
    with localcontext() as ctx:
        ctx.prec = 50
        for row in rows(data, "warehouses"):
            key = identifier(row, "warehouseId")
            if key in seen or key not in snap["warehouses"] or "onHand" in row:
                raise ValueError("仓库重复、缺失或提供了冲突的库存来源")
            if (row.get("storeId") is not None or row.get("asOf", snap["asOf"]) != snap["asOf"]
                    or count(row.get("periodDays", days)) != days):
                raise ValueError("出库仓库类型、快照时间或周期不一致")
            if any(row.get(k, v) != v for k, v in ids.items()):
                raise ValueError("出库明细的商品与所选商品不一致")
            seen.add(key)
            available = snap["warehouses"][key]
            inbound = count(row.get("inTransit"))
            daily = (Decimal(count(row.get("outbound"))) / days).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            units = int(max(Decimal(0), daily * horizon - available - inbound).to_integral_value(rounding=ROUND_HALF_UP))
            planned.append(dict(warehouseId=key, dailyOutbound=str(daily), onHand=available,
                                inTransit=inbound, suggestedUnits=units, purchaseUnits=((units+pack-1)//pack)*pack))
    if seen != set(snap["warehouses"]):
        raise ValueError("仓库出库与在途明细未覆盖整份库存快照")
    return dict(ids, status="preview", asOf=snap["asOf"], source=snap["source"], pack=pack,
                warehouses=planned, totalUnits=sum(r["suggestedUnits"] for r in planned),
                purchaseUnits=sum(r["purchaseUnits"] for r in planned))


def reviews(data):
    result = scope(data)
    items, seen = [], set()
    actions = {"未申诉": "review-evidence", "审核中": "track-original",
               "申诉成立": "closed", "申诉不成立": "review-outcome"}
    for row in rows(data):
        key = label(row, "reviewId")
        rating, replied, state = row.get("rating"), row.get("replied"), row.get("appeal")
        if (key in seen or type(replied) is not bool or rating not in ("好评", "中评", "差评")
                or not isinstance(state, str) or state not in actions):
            raise ValueError("评价重复，等级、回复或申诉状态不明")
        seen.add(key)
        flags = [name for name in ("hasImage", "followUp") if row.get(name) is True]
        if any(type(row.get(name, False)) is not bool for name in ("hasImage", "followUp")):
            raise ValueError("评价附图和追评状态格式错误")
        sku = identifier(row, "skuId")
        if rating != "好评" or state != "未申诉" or "followUp" in flags:
            items.append(dict(reviewId=key, skuId=sku, rating=rating, flags=flags,
                              replyAction="already-replied" if replied else "draft-only",
                              appealAction=actions[state] if rating != "好评" or state != "未申诉" else "none"))
    return dict(result, status="review-queue", inspected=len(seen), items=items)


def erp(data):
    result = scope(data)
    check_money_basis(data)
    pairs, skus, codes = [], set(), set()
    for row in rows(data):
        sku = identifier(row, "skuId")
        code = label(row, "erpCode")
        if int(sku) in skus or code.casefold() in codes or code[0] in "=+-@":
            raise ValueError("SKU 或 ERP 编码重复、冲突或不适用，组合商品须另核")
        skus.add(int(sku))
        codes.add(code.casefold())
        pair = dict(skuId=sku, erpCode=code)
        check_money_basis(row)
        if "supplyCost" in row:
            pair["supplyCost"] = format(number(row["supplyCost"]), "f")
        if "weight" in row:
            if row.get("weightUnit") not in ("g", "kg") or number(row["weight"]) <= 0:
                raise ValueError("重量必须为正且单位必须明确为 g 或 kg")
            pair.update(weight=format(number(row["weight"]), "f"), weightUnit=row["weightUnit"])
        pairs.append(pair)
    return dict(result, status="mapping-preview", pairs=pairs)


def erp_sheet(text):
    """A combination code is an external identity, not a JD SKU."""
    required = {"组合商品编码", "组合商品名称", "组合成本价", "组合重量"}
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    header = [s.strip() for s in next(reader, [])]
    if len(header) != len(set(header)) or not required.issubset(header):
        raise ValueError("缺少组合商品列或列名重复")
    preview, seen = [], set()
    for values in reader:
        if not values:
            continue
        if len(values) != len(header):
            raise ValueError("组合商品明细列数错误")
        row = dict(zip(header, values))
        code = label(row, "组合商品编码")
        if code.casefold() in seen or code[0] in "=+-@" or number(row["组合重量"]) <= 0:
            raise ValueError("外部组合编码或重量有冲突")
        seen.add(code.casefold())
        label(row, "组合商品名称")
        preview.append(dict(line=reader.line_num, erpCode=code,
                            combinationCost=format(number(row["组合成本价"]), "f"),
                            weight=format(number(row["组合重量"]), "f")))
    if not preview:
        raise ValueError("缺少组合商品明细")
    return {"status": "needs-sku-and-unit", "rows": preview}


def allocate(text):
    required = {"店铺名称", "发生日期", "利润表项目编码", "金额", "摘要"}
    rows = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    header = [v.strip() for v in next(rows, [])]
    if len(set(header)) != len(header) or set(header) - {"序号"} != required:
        raise ValueError("表头不符合分摊模板，请核对字段及重复列")
    seen, duplicates = set(), 0
    totals = defaultdict(int)
    for values in rows:
        if not values:
            continue
        if len(values) != len(header):
            raise ValueError(f"第 {rows.line_num} 行列数错误")
        item = dict(zip(header, (v.strip() for v in values)))
        shop, code = item["店铺名称"], item["利润表项目编码"]
        day, amount = item["发生日期"], item["金额"]
        if not shop or not code or not re.fullmatch(r"[0-9]{4}([/-])[0-9]{1,2}\1[0-9]{1,2}", day):
            raise ValueError(f"第 {rows.line_num} 行店铺、编码或日期无效")
        day = date(*map(int, re.split("[/-]", day))).isoformat()
        if not re.fullmatch(r"[+-]?[0-9]{1,18}(?:\.[0-9]{1,2})?", amount):
            raise ValueError(f"第 {rows.line_num} 行金额须为不超过两位小数的数字")
        whole, _, fraction = amount.lstrip("+-").partition(".")
        cents = (int(whole) * 100 + int(fraction.ljust(2, "0"))) * (-1 if amount[0] == "-" else 1)
        key = (shop, day, code)
        fingerprint = (*key, cents, item["摘要"])
        duplicates += int(fingerprint in seen)
        seen.add(fingerprint)
        totals[key] += cents
    if not seen:
        raise ValueError("没有数据行")
    groups = []
    if not duplicates:
        for (shop, day, code), cents in sorted(totals.items()):
            units, subunits = divmod(abs(cents), 100)
            amount = f"{'-' if cents < 0 else ''}{units}.{subunits:02d}"
            groups.append(dict(shop=shop, date=day, code=code, amount=amount))
    return dict(row_count=len(seen) + duplicates, duplicate_count=duplicates,
                status="review" if duplicates else "ok", groups=groups)


def supplement(text):
    """读取补齐表中的数值，不按店名或货号推断主体，也不推算利润。"""
    required = {"店铺名称", "SPU", "货号", "商品名称", "添加人", "商品成本", "退货率", "京东价", "到手价"}
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    header = [s.strip() for s in next(reader, [])]
    if len(header) != len(set(header)) or not required.issubset(header):
        raise ValueError("商品补齐表缺列或有重复列")

    def number(s, rate=False):
        if s in ("", "--"):
            return None
        percent = rate and s.endswith("%")
        value = s[:-1].strip() if percent else s
        if not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,8})?", value):
            raise ValueError(f"第 {reader.line_num} 行有无效数值")
        x = Decimal(value)
        if rate:
            if x > 100 or (not percent and x == 1):
                raise ValueError(f"第 {reader.line_num} 行退货率超界或存在歧义，请用显式百分号")
            if percent or x > 1:
                x /= 100
        return format(x, "f")

    seen, output = set(), []
    for values in reader:
        if not values:
            continue
        if len(values) != len(header):
            raise ValueError(f"第 {reader.line_num} 行列数错误")
        row = dict(zip(header, (s.strip() for s in values)))
        spu, shop = row["SPU"], row["店铺名称"]
        if not shop or not re.fullmatch(r"[0-9]{1,32}", spu) or not int(spu):
            raise ValueError(f"第 {reader.line_num} 行须有店名和明确 SPU，不能只凭货号归并")
        if (shop, int(spu)) in seen:
            raise ValueError(f"第 {reader.line_num} 行存在同名店同 SPU 多条记录，需核对")
        seen.add((shop, int(spu)))
        output.append(dict(line=reader.line_num, spu=spu, cost=number(row["商品成本"]),
                           returnRate=number(row["退货率"], rate=True),
                           jdPrice=number(row["京东价"]), effectivePrice=number(row["到手价"])))
    if not output:
        raise ValueError("没有商品行")
    return {"status": "needs-shop-binding", "rows": output}

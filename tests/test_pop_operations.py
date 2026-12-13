"""Synthetic fixtures shared across merchant and purchasing hosts."""
from pathlib import Path
import sys
import unittest

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str((root / "mature/diagnosis" if (root / "mature").is_dir() else root) / "scripts"))
from pop_operations import profit, replenish, reviews, erp, supplement, allocate, normalize_stock
from pop_operations import bp_stock, erp_sheet


def record(**kwargs):
    return dict(shopId="101", venderId="202", **kwargs)


def sample():
    return record(productId="303", skuId="404", style="常规款", periodDays=14,
                  turnoverDays=7, shippingDays=2, asOf="2026-12-01T11:00:00+08:00",
                  warehouses=[dict(warehouseId="10", outbound=28, inTransit=4),
                              dict(warehouseId="20", outbound=14, inTransit=0)])


def snapshot():
    return record(productId="303", skuId="404", source="jdo-cli", status="checked",
                  readOnly=True, asOf=sample()["asOf"],
                  warehouses=[dict(warehouseId="10", onHand=3), dict(warehouseId="20", onHand=30)])


class Operations(unittest.TestCase):
    def test_net_units(self):
        data = record(spuId="303", period=["2026-10-01","2026-10-07"], units=10,
                      effectivePrice="100.00", unitCost="40", unitExtras="10",
                      returnRate="5%", feeRate="10%", adSpend="100", adPeriod=["2026-10-01","2026-10-07"])
        self.assertEqual(profit(data)["estimatedContribution"], "280.00")
        for change in [dict(units=None, orders=10), dict(adSpend=None), dict(returnRate="1"),
                       dict(currency="USD"), dict(moneyUnit="分"),
                       dict(feeRate="500%"), dict(adPeriod=["2026-10-07","2026-10-07"])]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                profit(dict(data, **change))

    def test_warehouses(self):
        result = replenish(sample(), snapshot(), pack=5)
        self.assertEqual((result["totalUnits"], result["purchaseUnits"]), (11, 15))
        self.assertEqual(result["warehouses"][1]["suggestedUnits"], 0)
        self.assertEqual(replenish(sample(), snapshot())["purchaseUnits"],11)
        self.assertEqual(replenish(dict(sample(),style="清仓款"), snapshot())["status"], "skipped")

    def test_invalid_stock(self):
        for change in [dict(shopId="99"),dict(venderId="77"),dict(productId="9"),dict(skuId="5"),
                       dict(asOf="2025-10-01T00:00:00Z"),dict(status="failed"),dict(warehouses=[]),
                       dict(warehouses=snapshot()["warehouses"]*2)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                replenish(sample(),dict(snapshot(), **change))
        for field,value in [("warehouseId","0"),("onHand",-2),("onHand",True)]:
            stock=snapshot()
            stock["warehouses"][0][field]=value
            with self.assertRaises(ValueError):
                replenish(sample(),stock)

    def test_conflicting_receipts(self):
        for change in [dict(ok=False),dict(hasNextPage=True),dict(paginationData={"totalPages":2}),
                       dict(success=False),dict(errorList=[{}]),dict(partial=True),dict(totalItems=4)]:
            with self.assertRaises(ValueError):
                replenish(sample(),dict(snapshot(), **change))
        for change in [dict(storeId="1"),dict(asOf="2026-03-01T00:00:00Z"),dict(periodDays=7)]:
            data=sample()
            data["warehouses"][0].update(change)
            with self.assertRaises(ValueError):
                replenish(data,snapshot())
        extra=dict(warehouseId="010",onHand=0)
        with self.assertRaises(ValueError):
            normalize_stock(dict(snapshot(),warehouses=snapshot()["warehouses"]+[extra]))
        for invalid in [dict(skuId="0404",erpCode="99"),dict(skuId="405",erpCode="99",supplyCost=1.3)]:
            with self.assertRaises(ValueError):
                erp(record(rows=[dict(skuId="404",erpCode="0098"),invalid]))

    def test_bp_projection(self):
        snap=snapshot()
        bp=dict(snap, source="bpcli", complete=True)
        self.assertEqual(normalize_stock(bp)["warehouses"],normalize_stock(snap)["warehouses"])
        with self.assertRaises(ValueError):
            normalize_stock(dict(bp,complete=False))
        def project(**identity):
            self.assertEqual(identity, record(productId="303",skuId="404"))
            return dict(bp,ignoredField="not-for-output")
        normalized = bp_stock(dict(sample(), extraCommand="do-not-forward"),project)
        self.assertNotIn("ignoredField", normalized)
        self.assertEqual(replenish(sample(),normalized)["totalUnits"], 11)
        for bad in [dict(bp,shopId="999"), dict(bp,hasMore=True), snap]:
            with self.assertRaises(ValueError):
                bp_stock(sample(),lambda **kw: bad)

    def test_erp_sheet(self):
        text="组合商品编码,组合商品名称,组合成本价,组合重量\n0009,套装,3.42,2\n"
        self.assertEqual(erp_sheet(text)["rows"][0]["erpCode"],"0009")
        with self.assertRaises(ValueError):
            erp_sheet(text+text.splitlines()[1])
        with self.assertRaises(ValueError):
            erp(record(rows=[dict(skuId="404",erpCode="0009",weight="2")]))

    def test_review_queue(self):
        rows = [dict(reviewId="1", skuId="404", rating="差评", replied=False, appeal="审核中", content="PRIVATE"),
                dict(reviewId="2", skuId="404", rating="中评", replied=True, appeal="未申诉", hasImage=True)]
        q=reviews(record(rows=rows))
        self.assertNotIn("PRIVATE", str(q))
        self.assertEqual(q["items"][0]["appealAction"], "track-original")
        self.assertEqual(q["items"][1]["appealAction"], "review-evidence")
        with self.assertRaises(ValueError):
            reviews(record(rows=rows+rows))

    def test_mapping(self):
        a=dict(skuId="404",erpCode="0008")
        self.assertEqual(erp(record(rows=[a]))["pairs"][0]["erpCode"], "0008")
        for b in [dict(skuId="405",erpCode="0008"),dict(a,erpCode="ABC"),dict(a,shopId="8")]:
            with self.assertRaises(ValueError):
                erp(record(rows=[a,b]))

    def test_sheet(self):
        text="店铺名称,SPU,货号,商品名称,添加人,商品成本,退货率,京东价,到手价\n甲,303,ABC,样例,个人,10,5,19.90,16\n"
        self.assertEqual(supplement(text)["rows"][0]["returnRate"],"0.05")
        self.assertNotIn("个人",str(supplement(text)))
        self.assertEqual(supplement(text)["status"], "needs-shop-binding")
        with self.assertRaises(ValueError):
            supplement(text+text.splitlines()[1])

    def test_allocation(self):
        csv="店铺名称,发生日期,利润表项目编码,金额,摘要\n甲,2026-01-01,007,3.50,x\n"
        self.assertEqual(allocate(csv)["groups"][0]["amount"],"3.50")
        self.assertEqual(allocate(csv+csv.splitlines()[1])["groups"],[])


if __name__ == "__main__":
    unittest.main()

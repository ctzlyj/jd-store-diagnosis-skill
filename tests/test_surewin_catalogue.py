from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from surewin_catalogue import build_report


class CatalogueTest(unittest.TestCase):
    def test_explicit_zero_preserved_and_missing_driver_does_not_invent_eligibility(self):
        from unittest.mock import patch
        from surewin_catalogue import number, read_workbench
        from surewin_workbench import _num
        self.assertEqual(number(_num('0.00')), '0')
        self.assertIsNone(number(_num('')))
        original = __import__
        def missing_driver(name, *args, **kwargs):
            if name == 'surewin_workbench':
                raise ModuleNotFoundError('driver unavailable', name='playwright')
            return original(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=missing_driver):
            views = read_workbench({'rows': [{'spuId': '9'}]})
        self.assertFalse(views['eligible']['complete'])
        self.assertEqual(views['issue'], 'browser-driver-unavailable')

    def test_prefill_limit_and_selected_tier_do_not_overwrite_each_other(self):
        inventory={'shop':{'shopId':'11','venderId':'21','shopName':'Fixture','profile':'fixture'},
                   'rows':[{'spuId':str(i),'title':f'产品{i}'} for i in (701,702,703,704,705)],'complete':True,'officialCalls':3}
        def evidence(rows):
            return {'complete':True,'rows':rows,'pageCount':1,'reportedTotal':len(rows)}
        views={'eligible':evidence([{'spuId':'701','currentEligible':True,'active':False,'topPriceTroi':'3.8',
                                     'selectedTier':'2.9','dialogPrefill':'3.2'},
                                    {'spuId':'702','currentEligible':True,'active':True,'topPriceTroi':'4.5',
                                     'visibleRecommended':'4.2','selectedTier':'3.7'},
                                    {'spuId':'704','currentEligible':False}]),
               'active':evidence([{'spuId':'702','active':True},{'spuId':'703','active':True}]),
               'checkedShop':inventory['shop'],'targeted':[]}
        report=build_report(inventory, views)
        rows={r['spuId']:r for r in report['rows']}
        self.assertEqual((rows['701']['recommendedRoi'],rows['701']['topPriceTroi'],rows['701']['selectedTier']),
                         ('3.2','3.8','2.9'))
        self.assertTrue(rows['702']['active'] and rows['702']['currentEligible'])
        self.assertIsNone(rows['702']['recommendedRoi'])
        self.assertIsNone(rows['703']['currentEligible'])
        self.assertFalse(rows['704']['currentEligible'])
        self.assertIsNone(rows['705']['currentEligible'])
        self.assertEqual(report['coverage']['inventoryCount'],5)
        self.assertEqual(report['coverage']['eligibleCount'],2)
        self.assertEqual(report['coverage']['missingRoiCount'],1)

        views['targeted']=[{'spuId':'701','currentEligible':True,'dialogPrefill':'3.8'}]
        conflict=build_report(inventory,views)['rows'][0]
        self.assertIsNone(conflict['recommendedRoi'])
        self.assertIn('dialogPrefill',conflict['conflictingRoiFields'])

        views['checkedShop']={**inventory['shop'],'shopId':'12'}
        wrong=build_report(inventory,views)
        self.assertEqual(wrong['coverage']['unknownCount'],5)
        self.assertFalse(any(r['evidence'] for r in wrong['rows']))

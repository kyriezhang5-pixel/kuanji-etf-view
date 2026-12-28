import datetime as dt
from copy import deepcopy
import json
import unittest
from scripts import refresh as r
from scripts import etf_backup as b

class Backup(unittest.TestCase):
    def setUp(self):
        self.rows=r.read_file(r.LIVE_FILE)['rows']
        self.old=next(row for row in self.rows if row['date']=='2026-12-24')
        self.actual=next(row for row in self.rows if row['date']=='2026-12-25')
        self.empty={k:None for k in r.REQUIRED}
        self.q={'aum':6568.04,'flow':87.07,'previousAum':6524.85,'previousDate':'2026-12-24','count':30}
    def test_match(self):
        q=b.reconcile(self.actual['items'][0],self.q,self.old['items'][0],True)
        self.assertEqual(q['fundAudit']['status'],'matched')
        self.assertNotIn('fundSource',q)
    def test_fallback_and_recovery(self):
        q=b.reconcile(self.empty,self.q,self.old['items'][0],False)
        self.assertEqual(q['fundAudit']['status'],'fallback')
        self.assertEqual(q['fundSource'],'exchange_nav')
        self.assertEqual(q['aum'],self.q['aum'])
        row=deepcopy(self.actual);row['items'][0]=q
        actual=deepcopy(self.actual)
        prior_data=r.merge([actual],[row],actual['date'])
        self.assertEqual(prior_data[0]['items'][0],actual['items'][0])
        result=r.merge([row],[actual],actual['date'])
        self.assertNotIn('fundSource',result[0]['items'][0])
    def test_conflict_prefers_primary(self):
        q=b.reconcile(self.actual['items'][0],dict(self.q,flow=-1),self.old['items'][0],True)
        self.assertEqual(q['fundAudit']['status'],'difference')
        self.assertEqual(q['flow'],87.07)
    def test_wrong_prior_does_not_fill(self):
        q=b.reconcile(self.empty,self.q,{'aum':9999},False)
        self.assertIsNone(q['aum'])
        self.assertEqual(q['fundAudit']['status'],'unverified')
    def test_incomplete_basket(self):
        dates=['2026-12-25','2026-12-24']
        nav={'510300':(4.0,4.0)}
        shares={dates[0]:{'510300':500000},dates[1]:{'510300':400000}}
        self.assertEqual(b.totals([{'510300','510310'}],nav,shares,dates),{})
        q=b.totals([{'510300'}],nav,shares,dates)[0]
        self.assertEqual((q['aum'],q['flow'],q['previousAum']),(200,40,160))
    def test_stale_shares(self):
        raw=json.dumps([{'data':[{'size_date':'2026-12-23','fund_code':'159919','current_size':'123'}]}]).encode()
        with self.assertRaises(ValueError):b.sz_shares(raw,'159919',['2026-12-25','2026-12-24'])
    def test_padded_sz_code_and_dates(self):
        raw=json.dumps([{'data':[{'size_date':'2026-12-28 ', 'fund_code':'159919  ', 'current_size':'2,129,781.66'}]}]).encode()
        self.assertEqual(b.sz_shares(raw,'159919',['2026-12-28']),{'2026-12-28':2129781.66})
        with self.assertRaises(ValueError):b.sz_shares(raw,'159922',['2026-12-28'])
    def test_sz_range_missing_day_exact_retry(self):
        from urllib.parse import urlsplit,parse_qs
        calls=[]
        def getter(addr,ref):
            p=parse_qs(urlsplit(addr).query);start,end=p['txtStart'][0],p['txtEnd'][0]
            calls.append((start,end))
            day='2026-12-25' if start!=end else start
            return json.dumps([{'data':[{'size_date':day,'fund_code':'159919  ','current_size':'100' if day.endswith('25') else '102'}]}]).encode()
        self.assertEqual(b.sz_for_dates('159919',['2026-12-28','2026-12-25'],getter),{'2026-12-25':100,'2026-12-28':102})
        self.assertEqual(calls,[('2026-12-25','2026-12-28'),('2026-12-28','2026-12-28')])
    def test_sz_single_day_wrong_date_not_used(self):
        def getter(addr,ref):
            return json.dumps([{'data':[{'size_date':'2026-12-25','fund_code':'159919  ','current_size':'100'}]}]).encode()
        self.assertEqual(b.sz_for_dates('159919',['2026-12-28','2026-12-25'],getter),{'2026-12-25':100})
    def test_offline_pipeline(self):
        def fail(addr):raise OSError('primary offline')
        prior={row['date']:row for row in self.rows if row['date']<'2026-12-25'}
        q=r.collect(prior,getter=fail,now=dt.datetime(2026,12,25,22,tzinfo=r.CN),backup=lambda _: {'2026-12-25':{0:self.q}})
        self.assertEqual(q[-1]['items'][0]['fundAudit']['status'],'fallback')
        self.assertEqual(q[-1]['items'][0]['aum'],6568.04)
        self.assertIsNone(q[-1]['items'][0]['cap'])
        r.validate(q,'2026-12-25')
    def test_no_yesterday_substitution(self):
        def fail(addr):raise OSError('primary offline')
        prior={row['date']:row for row in self.rows if row['date']<='2026-12-25'}
        q=r.collect(prior,getter=fail,now=dt.datetime(2026,12,28,22,tzinfo=r.CN),backup=lambda _: {'2026-12-25':{0:self.q}})
        self.assertEqual(q[-1]['date'],'2026-12-25')
        self.assertEqual(q[-1]['items'][0]['fundAudit']['status'],'matched')

if __name__=='__main__':unittest.main()

"""Regression tests using saved quotes. No external network is used."""
import datetime as dt
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import refresh as r

BASE = r.read_file(r.LIVE_FILE)
ROWS = [v for v in BASE["rows"] if v["date"] <= "2026-12-25"]
END = "2026-12-25"

def clock(day, hour):
    return dt.datetime(2026, 12, day, hour, 0, tzinfo=r.CN)

def tick(stamp):
    output = []
    for i,code in enumerate(r.CODES):
        last = ROWS[-1]["items"][i]
        before = ROWS[-2]["items"][i]
        cells = ['v_sh'+code+'="1',r.NAMES[i],code,str(last["close"]),str(before["close"])] + [""]*25
        cells.extend([stamp, "", str(last["pct"]), '";'])
        output.append("~".join(cells))
    return "\n".join(output).encode("gb18030")

class Snapshot(unittest.TestCase):
    def test_schedule_and_weekend(self):
        for day,hr,target in [(25,14,24),(25,15,25),(26,15,25),(27,22,25),(28,9,25),(28,15,28)]:
            self.assertEqual(r.target_day(clock(day,hr)),dt.date(2026,12,target))

    def test_scheduled_retries_and_throttle(self):
        now=clock(25,18)
        base={'rows':deepcopy(ROWS),'checkedAt':clock(25,17).isoformat()}
        self.assertFalse(r.scheduled_due(base,now))
        self.assertTrue(r.scheduled_due(base,clock(25,19)))
        self.assertTrue(r.scheduled_due(base,clock(28,15)))
        partial=deepcopy(base)
        partial['rows'][-1]['items'][0]['aum']=None
        self.assertTrue(r.scheduled_due(partial,now))
        partial=deepcopy(base)
        partial['rows'][-1]['amount']=None
        self.assertTrue(r.scheduled_due(partial,now))
        partial=deepcopy(base)
        partial['rows'][-1]['items'][0]['provisional']=True
        self.assertTrue(r.scheduled_due(partial,now))

    def test_ignore_intraday_and_stale(self):
        self.assertFalse(r.read_closes(tick("20261225145959"), END))
        self.assertFalse(r.read_closes(tick("20261224150000"), END))
        self.assertEqual(len(r.read_closes(tick("20261225150000"), END)),3)

    def test_closing_data_arrive_separately(self):
        prior={v["date"]:v for v in ROWS[:-1]}
        def read(addr):
            if addr==r.CLOSE_TICK:return tick("20261225150011")
            raise OSError("Missing report")
        early=r.collect(prior,read,now=clock(25,15))
        self.assertEqual(early[-1]["date"],END)
        self.assertTrue(all(x.get("provisional") for x in early[-1]["items"]))
        self.assertIsNone(r.five_days(early,0))
        late=r.merge(early,[ROWS[-1]],END)
        self.assertEqual(late[-1],ROWS[-1])
        self.assertEqual(r.merge(late,[early[-1]],END)[-1],ROWS[-1])
        self.assertEqual([r.five_days(late,j) for j in range(3)],[416.3,40.24,-1.16])

    def test_stale_long_fund_table_does_not_stop_retry(self):
        calls={n:0 for n in r.NAMES}
        history=ROWS[-21:-1]
        def read(addr):
            for i,name in enumerate(r.NAMES):
                if addr.startswith(r.FUNDS+r.url.quote(name)):
                    calls[name]+=1
                    records=history if calls[name]==1 else [ROWS[-1]]
                    header='<table><tr><th>日期</th><th>指数</th><th>ETF规模(亿)</th><th>变动</th><th>净申购变动(亿)</th></tr>'
                    body=''.join(f"<tr><td>{v['date']}</td><td>{name}</td><td>{v['items'][i]['aum']}</td><td>0</td><td>{v['items'][i]['flow']}</td></tr>" for v in records)
                    return (header+body+'</table>').encode()
            raise OSError('other source unavailable')
        out=r.collect({v['date']:v for v in ROWS[:-1]},read,now=clock(25,18))
        self.assertEqual(out[-1]['date'],END)
        self.assertEqual(list(calls.values()),[2,2,2])
        for i,item in enumerate(out[-1]['items']):
            self.assertEqual(item['aum'],ROWS[-1]['items'][i]['aum'])
            self.assertEqual(item['flow'],ROWS[-1]['items'][i]['flow'])

    def test_invalid_payload(self):
        for key,num in [('cap',0),('flow',float('nan')),('aum',-3),('close',float('inf')),('pct',50)]:
            row=deepcopy(ROWS[-1])
            row["items"][1][key]=num
            with self.assertRaises(ValueError):r.validate([row],END)
        with self.assertRaises(ValueError):r.validate([ROWS[-1],ROWS[-1]],END)
        with self.assertRaises(ValueError):r.validate([ROWS[-1]],"2026-12-24")

    def test_whole_source_failure(self):
        def fail(addr):raise OSError("unavailable")
        with self.assertRaises(ValueError):
            r.collect({v['date']:v for v in ROWS},fail,now=clock(25,22))

    def test_atomic_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'market.json'
            r.write_file(p,BASE)
            old=p.read_bytes()
            with self.assertRaises(ValueError):r.write_file(p,{'rows':[float('nan')]})
            self.assertEqual(p.read_bytes(),old)
            self.assertFalse(p.with_suffix('.json.tmp').exists())

    def test_field_mapping(self):
        html='<table><tr><th>日期</th><th>指数</th><th>ETF规模(亿)</th><th>变动</th><th>净申购变动(亿)</th></tr><tr><td>2026-12-25</td><td>沪深300</td><td>6,568.04</td><td>43.19</td><td>+87.07</td></tr></table>'
        self.assertEqual(r.funds(html.encode(),"沪深300")[END],{"aum":6568.04,"flow":87.07})
        with self.assertRaises(ValueError):
            r.funds(html.replace('ETF规模(亿)','净值').encode(),"沪深300")

    def test_front_end_is_independent(self):
        for name in ["index.html","dashboard.js","dashboard.css","market.json"]:
            txt=(r.ROOT/'public'/name).read_text()
            for banned in ("chatgpt."+"site","OAI-"+"Sites-Authorization","FEED_"+"PUBLISH_SECRET","/api/market","api/ingest","ghp_"):
                self.assertNotIn(banned,txt)
        self.assertIn("./market.json",(r.ROOT/'public'/'dashboard.js').read_text())

if __name__=='__main__':
    unittest.main()

"""Independent ETF totals: exchange clearing shares × published unit NAV.
No paid API/key. Never replace a missing date with the latest available date.
"""
import concurrent.futures as futures
import datetime as dt
from html.parser import HTMLParser
import json
import math
import re
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

NAMES = ('沪深300', '中证500', '中证1000')
CATALOG = 'https://fund.eastmoney.com/js/fundcode_search.js'
NAV = 'https://fund.eastmoney.com/cnjy_dwjz.html'
SSE = 'https://query.sse.com.cn/commonQuery.do'
SZSE = 'https://fund.szse.cn/api/report/ShowReport/data'
EXCLUDED = ('联接', '等权', '价值', '成长', '红利', 'ESG', '现金流', '低波动')
# Abbreviations verified against the fund catalog and published exchange/NAV records.
ALIASES = {1: {'159678'}, 2: {'159685', '561780'}}
MIN_COUNTS = (30, 29, 15)

def get(address, referer):
    for attempt in range(2):
        try:
            with urlopen(Request(address, headers={'User-Agent':'Mozilla/5.0', 'Referer':referer}), timeout=15) as fp:
                raw = fp.read(6_000_001)
            if not raw or len(raw)>6_000_000:
                raise ValueError('unexpected payload size')
            return raw
        except Exception as e:
            if attempt or getattr(e,'code',0) in (400,401,403,404,429):raise
            time.sleep(2)

def number(value, low=0, high=1e10):
    v=float(str(value).replace(',', ''))
    if not math.isfinite(v) or not low<=v<high:
        raise ValueError('invalid source value')
    return v

def fund_groups(raw):
    s=raw.decode('utf-8-sig').strip()
    if not re.match(r'^var\s+r\s*=', s):
        raise ValueError('fund catalog format changed')
    records=json.loads(s.split('=',1)[1].strip().rstrip(';'))
    if len(records)<10000:
        raise ValueError('incomplete fund catalog')
    groups=[set() for _ in NAMES]
    for rec in records:
        code,name,kind=rec[0],rec[2],rec[3]
        if not re.fullmatch(r'(?:15|51|56|58)\d{4}',code) or kind!='指数型-股票':
            continue
        for i,n in enumerate(NAMES):
            if (name.startswith((n+'ETF',n+'增强ETF',n+'指增ETF')) or code in ALIASES.get(i,set())) and not any(x in name for x in EXCLUDED):
                groups[i].add(code)
    if any(len(g)<limit for g,limit in zip(groups,MIN_COUNTS)):
        raise ValueError('fund universe incomplete')
    return groups

class Cells(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cells=[];self.cell=None
    def handle_starttag(self,tag,attrs):
        if tag=='td':self.cell=[]
    def handle_data(self,data):
        if self.cell is not None:self.cell.append(data)
    def handle_endtag(self,tag):
        if tag=='td' and self.cell is not None:
            self.cells.append(''.join(self.cell).strip())
            self.cell=None

def nav_table(raw, codes):
    s=raw.decode('gb18030')
    start=re.search(r'<table[^>]+id=["\']oTable["\'][^>]*>',s)
    if not start:raise ValueError('NAV table missing')
    header=s[start.end():].split('</tr>',2)
    dates=re.findall(r'<nobr>(\d{4}-\d{2}-\d{2})</nobr>',header[0])
    if len(dates)!=2 or dates[0]<=dates[1] or header[1].count('单位净值')!=2:
        raise ValueError('NAV date or column header changed')
    for day in dates:
        if dt.date.fromisoformat(day).weekday()>4:raise ValueError('NAV date invalid')
    result={}
    for match in re.finditer(r'<tr[^>]+id=["\']tr(\d{6})["\'][^>]*>.*?</tr>',header[2],re.S):
        code=match[1]
        if code not in codes:continue
        t=Cells();t.feed(match[0]);r=t.cells
        if len(r)!=14 or r[3]!=code or r[5]!='指数型-股票' or code in result:
            raise ValueError('NAV field mapping changed')
        try:
            current,previous=number(r[6],.00001,10000),number(r[8],.00001,10000)
            # Prevent most fund unit splits and wrong NAV columns from entering flow.
            if not .75<=current/previous<=1.25:continue
            result[code]=(current,previous)
        except ValueError:continue
    return dates,result

def sse_shares(raw, day):
    obj=json.loads(raw)
    rows=obj['result']
    if len(rows)<500 or int(obj['pageHelp']['total'])!=len(rows):
        raise ValueError('incomplete SSE clearing table')
    out={}
    for row in rows:
        code=row['SEC_CODE']
        if row['STAT_DATE']!=day or code in out:raise ValueError('wrong SSE date or duplicate')
        out[code]=number(row['TOT_VOL'])
    return out

def sz_shares(raw, code, dates):
    obj=json.loads(raw)[0]
    rows=obj['data']; out={}
    for r in rows:
        day=r['size_date'].strip()
        # The exchange sometimes pads fixed-width security codes with spaces.
        # Normalize whitespace only; the actual security and trading date remain strict.
        if r['fund_code'].strip()!=code or day not in dates or day in out:
            raise ValueError('wrong SZSE code/date or duplicate')
        out[day]=number(r['current_size'])
    return out


def sz_for_dates(code, dates, getter=get):
    # A date-range response can omit one day even when the exact-day report exists.
    # Never fill from a different date; retry just the missing dates individually.
    base={'SHOWTYPE':'JSON','CATALOGID':'fund_jjgm','TABKEY':'tab1','PAGENO':1,'txtDm':code}
    def query(start,end,wanted):
        params={**base,'txtStart':start,'txtEnd':end}
        return sz_shares(getter(SZSE+'?'+urlencode(params),'https://fund.szse.cn/'),code,wanted)
    try:
        out=query(dates[1],dates[0],dates)
    except Exception as e:
        print('SZSE区间查询待补',code,str(e)[:80])
        out={}
    for day in dates:
        if day in out:continue
        try:out.update(query(day,day,[day]))
        except Exception as e:print('SZSE单日备用源暂缺',code,day,str(e)[:80])
    return out

def totals(groups,nav,shares,dates):
    out={}
    for i,g in enumerate(groups):
        # Fail closed per index rather than silently using an incomplete ETF basket.
        if not g or any(c not in nav or any(c not in shares[d] for d in dates) for c in g):
            print('ETF备用源份额/净值不完整',NAMES[i])
            continue
        current=previous=flow=0.
        for c in g:
            v,w=nav[c]
            q,p=shares[dates[0]][c],shares[dates[1]][c]
            current+=q*v/10000
            previous+=p*w/10000
            flow+=(q-p)*v/10000
        if 0<current<500000 and 0<previous<500000 and abs(flow)<100000:
            out[i]={'aum':round(current,2),'flow':round(flow,2),
                    'previousAum':round(previous,2),'previousDate':dates[1],'count':len(g)}
    return out

def collect(target, getter=get):
    """Return one explicitly dated backup basket, or no data on a source failure."""
    try:
        with futures.ThreadPoolExecutor(2) as pool:
            a=pool.submit(getter,CATALOG,'https://fund.eastmoney.com/')
            b=pool.submit(getter,NAV,'https://fund.eastmoney.com/')
            groups=fund_groups(a.result())
            codes=set.union(*groups)
            dates,nav=nav_table(b.result(),codes)
        day=dates[0]
        if day>target or (dt.date.fromisoformat(target)-dt.date.fromisoformat(day)).days>7:
            raise ValueError('backup NAV date is not recent/eligible')
        def sh(d):
            params={'isPagination':'true','pageHelp.pageSize':'10000','pageHelp.pageNo':'1',
              'pageHelp.beginPage':'1','pageHelp.cacheSize':'1','pageHelp.endPage':'1',
              'sqlId':'COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L','STAT_DATE':d}
            try:return d,sse_shares(getter(SSE+'?'+urlencode(params),'https://www.sse.com.cn/'),d)
            except Exception as e:
                print('SSE备用源暂缺',d,str(e)[:100]);return d,{}
        def sz(code):
            return code,sz_for_dates(code,dates,getter)
        with futures.ThreadPoolExecutor(6) as pool:
            shares=dict(pool.map(sh,dates))
            for code,records in pool.map(sz,sorted(c for c in codes if c.startswith('15'))):
                for d,v in records.items():shares[d][code]=v
        result=totals(groups,nav,shares,dates)
        print('ETF备用源',day,'已重算',[(NAMES[i],q['count'],q['aum'],q['flow']) for i,q in result.items()])
        return {day:result} if result else {}
    except Exception as e:
        print('ETF备用源暂不可用',str(e)[:150])
        return {}

def close_aum(a,b):
    return a is not None and b is not None and abs(a-b)<=max(0.1,0.002*max(abs(a),abs(b)))

def close_flow(a,b):
    return a is not None and b is not None and abs(a-b)<=max(0.1,0.02*max(abs(a),abs(b)))

def reconcile(item, backup, previous, primary_present):
    """Primary wins when present; a validated same-day estimate fills a missing primary."""
    if not backup:return item
    q=dict(item); meta=dict(backup)
    prior_ok=previous is not None and close_aum(previous.get('aum'),backup['previousAum'])
    if primary_present or (q.get('aum') is not None and q.get('flow') is not None and q.get('fundSource')!='exchange_nav'):
        q.pop('fundSource',None)
        meta['status']='matched' if prior_ok and close_aum(q.get('aum'),meta['aum']) and close_flow(q.get('flow'),meta['flow']) else 'difference'
    elif prior_ok:
        q.update(aum=meta['aum'],flow=meta['flow'],fundSource='exchange_nav')
        meta['status']='fallback'
    else:
        # A different/incomplete universe must not silently replace the main series.
        meta['status']='unverified'
    q['fundAudit']=meta
    return q

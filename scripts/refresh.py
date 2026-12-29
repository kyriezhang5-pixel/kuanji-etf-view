"""Read public daily market sources and publish one validated JSON snapshot."""
from pathlib import Path
import argparse
import os
import concurrent.futures as futures
import base64, datetime, io, json, math, re, shutil, struct, subprocess, time
import urllib.request as request
import urllib.parse as url
from html.parser import HTMLParser
if __package__:
    from . import etf_backup
else:
    import etf_backup

NAMES = ("沪深300", "中证500", "中证1000")
CODES = ("000300", "000905", "000852")
FUNDS = "https://db315.ysai.site/etf/table?name="
AMOUNT = "https://db315.ysai.site/metric/?category=amount&name=" + url.quote("同花顺全A(沪深京)")
REPORT = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/researches/files/zh_CN/csiindexdailyreport"
PERF = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CN = datetime.timezone(datetime.timedelta(hours=8))

def get(address):
    for i in range(2):
        try:
            with request.urlopen(request.Request(address,headers={'User-Agent':'Mozilla/5.0'}),timeout=22) as f:
                val=f.read(5000000)
                if val:return val
                raise ValueError('空响应')
        except Exception as e:
            if getattr(e,'code',None)==404 or i==1: raise
            time.sleep(2+i)

class Table(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows=[]; self.row=None; self.cell=None
    def handle_starttag(self,k,attrs):
        if k=='tr':self.row=[]
        if k in ('td','th') and self.row is not None:self.cell=[]
    def handle_data(self,t):
        if self.cell is not None:self.cell.append(t)
    def handle_endtag(self,k):
        if k in ('td','th') and self.cell is not None and self.row is not None:
            self.row.append(''.join(self.cell).strip().replace(',',''))
            self.cell=None
        if k=='tr' and self.row is not None:self.rows.append(self.row);self.row=None

def funds(raw,name):
    table=Table();table.feed(raw.decode())
    if not any(len(r)>4 and r[2]=='ETF规模(亿)' and r[4]=='净申购变动(亿)' for r in table.rows):
        raise ValueError('ETF表结构变化')
    out={}
    for r in table.rows:
        if len(r)<5 or r[1]!=name:continue
        t=datetime.date.fromisoformat(r[0])
        a,n=float(r[2]),float(r[4])
        if not (0<a<500000 and abs(n)<100000 and t.weekday()<5) or r[0] in out:raise ValueError('无效的ETF数据')
        out[r[0]]={'aum':a,'flow':n}
    if not out:raise ValueError('空表')
    return out

def volumes(raw):
    s=raw.decode()
    j=json.loads(re.search(r'<script[^>]+id="chart-data"[^>]*>(.*?)</script>',s,re.S).group(1))
    if j['name']!='同花顺全A(沪深京)' or j['category']!='amount':raise ValueError('成交额口径不匹配')
    series=next(x for x in json.loads(j['fig_json'])['data'] if x.get('name')=='成交额统计')
    y=series['y']
    if isinstance(y,dict):
        y=[v for v, in struct.iter_unpack({'f8':'<d','f4':'<f'}[y['dtype']],base64.b64decode(y['bdata']))]
    if len(y)!=len(series['x']):raise ValueError('数据列长度不匹配')
    return {t[:10]:round(v,2) for t,v in zip(series['x'],y) if v and 0<v<1000000}

def pdf(raw,d):
    if not raw.startswith(b'%PDF'):raise ValueError('无效的日报')
    if shutil.which('pdftotext'):
        s=subprocess.run(['pdftotext','-layout','-f','1','-l','3','-','-'],input=raw,capture_output=True,timeout=20,check=True).stdout.decode()
    else:
        from pypdf import PdfReader
        s='\n'.join(p.extract_text(extraction_mode='layout') for p in PdfReader(io.BytesIO(raw)).pages[:3])
    rx=re.search(r'沪深300指数[（(](\d{4})年(\d+)月(\d+)日',re.sub(r'\s','',s))
    if not rx or datetime.date(*map(int,rx.groups())).isoformat()!=d:raise ValueError('日报日期不匹配')
    if '总市值自由流通市值收盘点位' not in re.sub(r'\s','',s):raise ValueError('市值列标题变化')
    quotes=[]
    for code,name in zip(CODES,NAMES):
        line=next(t for t in s.replace(',','').splitlines() if t.strip().startswith(code+' ') and name in t)
        parts=line.split()
        if parts[1]!=name or parts[2]!='20041231' or parts[4]!='1000' or not parts[8].endswith('%'):
            raise ValueError('行结构变化')
        m,cap,close,pct=map(float,[parts[5],parts[6],parts[7],parts[8][:-1]])
        if not(0<cap<=m and 0<close and abs(pct)<40):raise ValueError('日报数值异常')
        quotes.append({'cap':cap,'close':close,'pct':pct})
    return quotes

CLOSE_TICK = "https://qt.gtimg.cn/q=" + ",".join("sh"+code for code in CODES)

def target_day(now):
    local=now.astimezone(CN)
    end=local.date()
    if local.hour<15:end-=datetime.timedelta(days=1)
    while end.weekday()>4:end-=datetime.timedelta(days=1)
    return end

def read_closes(raw,day):
    """Only timestamped, same-date, post-close index ticks can be used."""
    ticks={}
    for line in raw.decode('gb18030').splitlines():
        fields=line.split('~')
        if len(fields)<33 or fields[2] not in CODES:continue
        code=fields[2]
        if not line.startswith('v_sh'+code+'=') or fields[1]!=NAMES[CODES.index(code)]:continue
        try:
            when=datetime.datetime.strptime(fields[30],'%Y%m%d%H%M%S')
            if when.date().isoformat()!=day or when.hour<15 or when.weekday()>4:continue
            p,prev,pct=map(float,(fields[3],fields[4],fields[32]))
            if not (0<p<1000000 and prev>0 and abs(pct)<40 and abs((p/prev-1)*100-pct)<.03):continue
            ticks[code]={'close':p,'pct':pct,'provisional':True}
        except (ValueError,OverflowError):continue
    return ticks

def add_perf(rows,getter):
    dates=[d for d in rows if any(x.get('close') is None or x.get('provisional') for x in rows[d]['items'])]
    if not dates:return
    start=min(dates).replace('-','');end=max(dates).replace('-','')
    def one(pair):
        i,code=pair
        try:
            raw=getter(f'{PERF}?indexCode={code}&startDate={start}&endDate={end}')
            for rec in json.loads(raw)['data']:
                day=datetime.datetime.strptime(rec['tradeDate'],'%Y%m%d').date().isoformat()
                if day in dates and rec['indexCode']==code and 0<rec['close']<1e6 and abs(rec['changePct'])<40:
                    item=rows[day]['items'][i]
                    if item.get('close') is None or item.get('provisional'):
                        item.update(close=rec['close'],pct=rec['changePct'])
                        item.pop('provisional',None)
        except Exception:print('中证行情暂缺',code)
    with futures.ThreadPoolExecutor(3) as pool:list(pool.map(one,enumerate(CODES)))

def collect(prior,getter=get,snapshot=False,now=None,backup=None):
    now=now or datetime.datetime.now(CN)
    end=target_day(now)
    target=end.isoformat()
    first=max(datetime.date(2026,9,1), (end-datetime.timedelta(days=100)).replace(day=1))
    recent=(end-datetime.timedelta(days=35)).replace(day=1)
    def query(n):
        endpoint=FUNDS+url.quote(n)
        if snapshot:return funds(getter(endpoint),n)
        best={}
        for suffix in [f'&begin={first}&end={end}',f'&begin={recent}&end={end}', '',f'&begin={end-datetime.timedelta(days=32)}&end={end}']:
            try:
                ret=funds(getter(endpoint+suffix),n)
                # A long but stale response is not evidence that today's data is absent.
                # Keep the returned history and try the alternate windows until today is present.
                best.update(ret)
                if target in best:break
            except Exception:continue
        if not best:print(n+' 的ETF数据源暂不可用')
        return best
    with futures.ThreadPoolExecutor(6) as pool:
        independent=pool.submit(backup,target) if backup and not snapshot else None
        tasks=[pool.submit(query,n) for n in NAMES]
        volume=pool.submit(getter,AMOUNT)
        fetch_ticks=not snapshot and end==now.astimezone(CN).date() and any(
            x.get('close') is None or x.get('provisional') for x in prior.get(target,{}).get('items',[{}]))
        tick=pool.submit(getter,CLOSE_TICK) if fetch_ticks else None
        data=[t.result() for t in tasks]
        try:vol=volumes(volume.result())
        except Exception:print('成交额暂缺');vol={}
        try:ticks=read_closes(tick.result(),target) if tick else {}
        except Exception:print('收盘快照暂缺');ticks={}
        try:alternates=independent.result() if independent else {}
        except Exception:print('ETF备用源异常');alternates={}
    # Keep each day's fields independent, even when only one fund table has updated.
    if snapshot:
        days=sorted(set.intersection(*(set(v) for v in data)))
    else:
        known=set(prior)|set(vol)|set(alternates)|set().union(*(set(v) for v in data))
        days={d for d in known if first.isoformat()<=d<=target and datetime.date.fromisoformat(d).weekday()<5}
        if prior and max(prior)<first.isoformat():raise ValueError('历史中断，先补齐缺失交易日')
        # Probe the target even before the first ETF table is released.
        days=sorted(days|{target})[-50:]
        if prior and max(prior)<days[0]:
            raise ValueError('本次窗口与历史没有重叠，请先回补后再发布')
    if not days:raise ValueError('无交易日记录')
    rows={}
    for d in days:
        prev=prior.get(d,{})
        items=[]
        for i in range(3):
            base={'aum':None,'flow':None,'cap':None,'pct':None,'close':None}
            if prev.get('items'):base.update(prev['items'][i])
            primary=data[i].get(d)
            if primary:
                base.update(primary)
                base.pop('fundSource',None)
            independent_item=alternates.get(d,{}).get(i)
            # Re-check a recovered/updated primary against the last exact-date audit.
            if not independent_item and primary and base.get('fundAudit'):
                independent_item={k:v for k,v in base['fundAudit'].items() if k!='status'}
            if independent_item:
                prev_day=independent_item['previousDate']
                prev_row=rows.get(prev_day) or prior.get(prev_day)
                prev_item=prev_row['items'][i] if prev_row else None
                base=etf_backup.reconcile(base,independent_item,prev_item,primary is not None)
            if d==target and (base['close'] is None or base.get('provisional')):
                base.update(ticks.get(CODES[i],{}))
            items.append(base)
        rows[d]={'date':d,'amount':vol.get(d,prev.get('amount')),'items':items}
    reports=set()
    def one(d):
        try:
            q=pdf(getter(REPORT+d.replace('-','')+'.pdf'),d)
            for x,y in zip(rows[d]['items'],q):
                x.update(y)
                x.pop('provisional',None)
            reports.add(d)
        except Exception as e:print('日报待核对',d,str(e)[:70])
    pending=[d for d in days if d in days[-2:] or any(i['cap'] is None for i in rows[d]['items'])]
    with futures.ThreadPoolExecutor(4) as pool:list(pool.map(one,pending))
    add_perf(rows,getter)
    # Empty placeholders are not trading days. Never put a previous close into today's row.
    out=[r for r in rows.values() if r['amount'] is not None or any(
        x['close'] is not None or x['aum'] is not None or x['cap'] is not None for x in r['items'])]
    if not out:raise ValueError('未取得可核实的交易数据')
    if not snapshot:
        if not (any(data) or vol or reports or ticks or alternates or any(r not in prior.values() for r in out)):
            raise ValueError('所有来源均不可用，保留上次核对时间')
        if out[-1]['date']!=target:print('目标日',target,'未见有效收盘记录，休市或尚未披露，保留',out[-1]['date'])
    return out

def five_days(rows,j):
    data=[r['items'][j]['flow'] for r in rows[-5:]]
    return None if len(data)<5 or None in data else round(sum(data),2)

ROOT = Path(__file__).resolve().parents[1]
LIVE_FILE = ROOT / 'public' / 'market.json'
REQUIRED = {'aum', 'flow', 'cap', 'close', 'pct'}

def check(condition, message):
    if not condition:
        raise ValueError(message)

def numeric(value, lower, upper):
    return type(value) in (float, int) and math.isfinite(value) and lower < value < upper

def validate(rows, latest_day):
    """Reject malformed series and require explicit nulls for unavailable data."""
    check(isinstance(rows, list) and len(rows) > 0, '没有可用记录')
    prev = ''
    for r in rows:
        check(set(r) == {'date','amount','items'}, '交易日结构不正确')
        day = datetime.date.fromisoformat(r['date'])
        check(r['date']==day.isoformat() and day.weekday()<5 and prev<r['date']<=latest_day, '日期次序或范围不正确')
        prev = r['date']
        check(r['amount'] is None or numeric(r['amount'],0,1e6),'成交额超出范围')
        check(isinstance(r['items'],list) and len(r['items'])==3,'指数个数不正确')
        has_data = r['amount'] is not None
        for item in r['items']:
            check(REQUIRED<=set(item)<=REQUIRED|{'provisional','fundSource','fundAudit'}, '指标字段有误')
            for key,lo,hi in [('aum',0,500000),('flow',-100000,100000),('cap',0,1e7),('close',0,1e6),('pct',-40,40)]:
                check(item[key] is None or numeric(item[key],lo,hi),'字段超出范围 '+key)
            check(item['cap'] is None or item['aum'] is None or item['cap']>item['aum'],'ETF 规模超过自由流通市值')
            check(isinstance(item.get('provisional',False),bool),'快照标识不正确')
            check(item['close'] is not None or (item['pct'] is None and not item.get('provisional')),'缺少对应收盘点位')
            audit=item.get('fundAudit')
            if audit is not None:
                check(isinstance(audit,dict) and set(audit)=={'status','aum','flow','previousAum','previousDate','count'},'备用源校验结构有误')
                check(audit['status'] in ('matched','difference','fallback','unverified'),'备用源校验状态有误')
                check(numeric(audit['aum'],0,500000) and numeric(audit['previousAum'],0,500000) and numeric(audit['flow'],-100000,100000),'备用源数值超出范围')
                before=datetime.date.fromisoformat(audit['previousDate'])
                check(before<day and before.weekday()<5 and before.isoformat()==audit['previousDate'] and type(audit['count']) is int and 0<audit['count']<300,'备用源日期或数量有误')
            if 'fundSource' in item:
                check(item['fundSource']=='exchange_nav' and audit is not None and audit['status'] in ('fallback','unverified') and item['aum'] is not None and item['flow'] is not None,'备用源标识无效')
                if audit['status']=='fallback':
                    check(item['aum']==audit['aum'] and item['flow']==audit['flow'],'备用源数值与审计不一致')
            elif audit is not None:
                check(audit['status']!='fallback','备用源标识缺失')
            has_data |= any(item[k] is not None for k in REQUIRED)
        check(has_data,'无数据的日期不能发布')
    return rows

def merge(rows, incoming, end):
    """Retain earlier observations, resolving fields by trading day and index."""
    validate(rows,end)
    validate(incoming,end)
    by_date = {r['date']:r for r in rows}
    for r in incoming:
        old = by_date.get(r['date'])
        if old is None:
            by_date[r['date']]=r
            continue
        combined=[]
        for x,y in zip(old['items'],r['items']):
            # Never let a backup overwrite a previously validated primary.
            fund=x if (y['aum'] is None or y['flow'] is None or (y.get('fundSource') and x['aum'] is not None and x['flow'] is not None and not x.get('fundSource'))) else y
            q={k:fund[k] if fund[k] is not None else (y[k] if y[k] is not None else x[k]) for k in ('aum','flow')}
            q['cap']=y['cap'] if y['cap'] is not None else x['cap']
            if fund.get('fundSource'):q['fundSource']=fund['fundSource']
            audit=fund.get('fundAudit')
            if fund is y and y.get('fundAudit') is None and not y.get('fundSource') and x.get('fundAudit') and not x.get('fundSource'):
                # The stored check must not be attached to changed numbers without recalibration.
                if x['aum']==y['aum'] and x['flow']==y['flow']:audit=x['fundAudit']
            if audit:q['fundAudit']=audit
            elif y.get('fundAudit',{}).get('status')=='unverified' and not q.get('fundSource'):q['fundAudit']=y['fundAudit']
            price=x if y['close'] is None or (y.get('provisional') and x['close'] is not None and not x.get('provisional')) else y
            q.update(close=price['close'],pct=price['pct'])
            if price.get('provisional'):q['provisional']=True
            combined.append(q)
        by_date[r['date']]={'date':r['date'],'amount':old['amount'] if r['amount'] is None else r['amount'],'items':combined}
    return validate([by_date[d] for d in sorted(by_date)],end)

def read_file(path):
    data=json.loads(path.read_text(encoding='utf-8'))
    check(set(data)=={'rows','checkedAt'},'文件结构有误')
    datetime.datetime.fromisoformat(data['checkedAt'].replace('Z','+00:00'))
    return data

def write_file(path,feed):
    pending=path.with_suffix('.json.tmp')
    try:
        pending.write_text(json.dumps(feed,separators=(',',':'),ensure_ascii=False,allow_nan=False)+'\n',encoding='utf-8')
        check(read_file(pending)==feed,'写入复核失败')
        os.replace(pending,path)
    finally:
        pending.unlink(missing_ok=True)

def report(rows):
    last=rows[-1]
    print('最新交易日',last['date'],'交易日数',len(rows),'成交额',last['amount'])
    for n,q in enumerate(last['items']):
        pct=round(q['aum']*100/q['cap'],4) if q['cap'] and q['aum'] else '待补'
        print(NAMES[n], '穿透率(%)',pct,'净申购',q['flow'],'近5日',five_days(rows,n))
        missing=sorted(k for k in REQUIRED if q[k] is None)
        if missing:print('待披露字段',', '.join(missing))
        if q.get('fundAudit'):print('ETF交叉校验',q['fundAudit'])
    print('缺少当日分母或规模的交易日数',sum(1 for r in rows if any(not q['cap'] or not q['aum'] for q in r['items'])))

def scheduled_due(base, now):
    """Retry incomplete target days; throttle successful full snapshots for two hours."""
    target=target_day(now).isoformat()
    last=base['rows'][-1]
    if (last['date']!=target or last['amount'] is None or
        any(any(x[k] is None for k in REQUIRED) or x.get('provisional') for x in last['items'])):
        return True
    checked=datetime.datetime.fromisoformat(base['checkedAt'].replace('Z','+00:00'))
    elapsed=now-checked
    return elapsed<datetime.timedelta(0) or elapsed>=datetime.timedelta(hours=2)

def main():
    cli=argparse.ArgumentParser(description='更新并校验宽基观察的收盘数据')
    cli.add_argument('--check',action='store_true',help='只检查现有记录，无须联网')
    cli.add_argument('--scheduled',action='store_true',help='定时任务：缺项立即补抓，完整记录两小时内不重复抓取')
    cli.add_argument('--dry-run',action='store_true',help='抓取和验算，不写入')
    cli.add_argument('--output',type=Path,default=LIVE_FILE)
    opt=cli.parse_args()
    now=datetime.datetime.now(CN)
    end=target_day(now).isoformat()
    base=read_file(LIVE_FILE)
    # An offline historical check also works when the checkout is used in another timezone.
    rows=validate(base['rows'],datetime.date.max.isoformat() if opt.check else end)
    if opt.check:
        report(rows)
        return
    if opt.scheduled and not scheduled_due(base,now):
        print('目标交易日记录完整且两小时内已核对，无需重复抓取。')
        return
    prior={r['date']:r for r in rows}
    # Keep the original file untouched when no source can be read.
    fresh=collect(prior,now=now,backup=etf_backup.collect)
    merged=merge(rows,fresh,end)
    if merged[-1]['date']!=end:
        print('目标日期没有新收盘数据，请按页面实际日期查看。')
    report(merged)
    if not opt.dry_run:
        stamp=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        write_file(opt.output,{'rows':merged,'checkedAt':stamp})
        print('已校验文件',opt.output.name)

if __name__=='__main__':main()

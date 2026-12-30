# -*- coding: utf-8 -*-
"""
股票看板生成器 v1（参考 crcl.seanzhao.ai 的结构）
运行: python update.py
流程: 抓东财行情/财报 -> 计算估值分位/RSI/均线 -> 按 config.json 规则打信号分 -> 回测 -> 生成 dashboard.html
数据全部来自公开接口，不上传任何本地数据。
"""
import json, os, sys, time, math
import requests

BASE = os.path.dirname(os.path.abspath(__file__))
H = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

def get(url, params=None, retries=4, timeout=20):
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, params=params, headers=H, timeout=timeout)
            if r.status_code == 200:
                return r
            last = 'http %d' % r.status_code
        except Exception as e:
            last = repr(e)[:120]
        time.sleep(1.2 * (i + 1))
    raise RuntimeError('FAIL %s %s' % (url, last))

_EM_OK = True  # 东财 push2 行情域名当前是否可用（被限流时自动切腾讯源）

def tx_sym(stock):
    return stock['market'].lower() + stock['code']

# ---------------- 抓取 ----------------

def fetch_kline_tx(sym, fq):
    """腾讯行情K线(备用源)。fq='qfq'前复权 / ''未复权。分页取全历史。"""
    start, all_bars, seen = '1990-01-01', [], set()
    end = ''
    while True:
        r = get('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',
                params={'param': '%s,day,%s,%s,640,%s' % (sym, start, end, fq)})
        d = r.json()
        obj = (d.get('data') or {}).get(sym) or {}
        arr = obj.get('qfqday') if fq else obj.get('day')
        arr = arr or []
        bars = [{'date': b[0], 'open': float(b[1]), 'close': float(b[2]),
                 'high': float(b[3]), 'low': float(b[4]), 'vol': float(b[5]),
                 'amt': 0.0, 'pct': 0.0} for b in arr]
        if not bars:
            break
        new = [b for b in bars if b['date'] not in seen]
        if not new:
            break
        seen.update(b['date'] for b in new)
        all_bars = new + all_bars  # 响应为升序，旧数据插到前面
        if len(bars) < 640:
            break
        end = bars[0]['date']  # 继续往更早翻页
        time.sleep(0.35)
    if not all_bars:
        raise RuntimeError('tencent kline empty ' + sym)
    return all_bars

def fetch_quote_tx(sym):
    """腾讯实时报价(备用源)，GBK 文本协议。"""
    r = get('https://qt.gtimg.cn/q=' + sym)
    f = r.content.decode('gbk', 'ignore').split('~')
    def num(i):
        try:
            v = float(f[i])
            return v
        except Exception:
            return None
    def y(i):  # 亿 -> 元
        v = num(i)
        return None if v is None else v * 1e8
    return {'price': num(3), 'high': num(33), 'low': num(34),
            'open': num(5), 'prev': num(4), 'chg_pct': num(32),
            'shares_total': None, 'shares_float': None,
            'mcap_total': y(45), 'mcap_float': y(44),
            'pe_dyn': num(39), 'pb': num(46), 'roe': None}

def fetch_kline(secid, fqt, stock):
    global _EM_OK
    if _EM_OK:
        try:
            r = get('https://push2his.eastmoney.com/api/qt/stock/kline/get', params={
                'secid': secid, 'fields1': 'f1,f2,f3,f4,f5,f6',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f59',
                'klt': '101', 'fqt': str(fqt), 'beg': '0', 'end': '20500101'}, retries=2)
            d = r.json()['data']
            out = []
            for line in d['klines']:
                p = line.split(',')
                out.append({'date': p[0], 'open': float(p[1]), 'close': float(p[2]),
                            'high': float(p[3]), 'low': float(p[4]), 'vol': float(p[5]),
                            'amt': float(p[6]), 'pct': float(p[7])})
            if out:
                return d['name'], out
        except Exception as e:
            print('  [EM kline fail -> tencent] %s' % repr(e)[:90])
            _EM_OK = False
    return stock['name'], fetch_kline_tx(tx_sym(stock), 'qfq' if fqt else '')

def fetch_quote(secid, stock):
    global _EM_OK
    if _EM_OK:
        try:
            r = get('https://push2.eastmoney.com/api/qt/stock/get', params={
                'secid': secid, 'fields': 'f43,f44,f45,f46,f57,f58,f60,f84,f85,f116,f117,f162,f167,f168,f169,f170,f171,f173'}, retries=2)
            d = r.json()['data']
            if d:
                def num(k, div=1.0):
                    v = d.get(k)
                    return None if v in (None, '-', '') else v / div
                return {'price': num('f43', 100), 'high': num('f44', 100), 'low': num('f45', 100),
                        'open': num('f46', 100), 'prev': num('f60', 100), 'chg_pct': num('f170', 100),
                        'shares_total': num('f84'), 'shares_float': num('f85'),
                        'mcap_total': num('f116'), 'mcap_float': num('f117'),
                        'pe_dyn': num('f162', 100), 'pb': num('f167', 100), 'roe': num('f173', 100)}
        except Exception as e:
            print('  [EM quote fail -> tencent] %s' % repr(e)[:90])
            _EM_OK = False
    return fetch_quote_tx(tx_sym(stock))

def fetch_financials(code):
    """东财F10主要指标, 返回按报告期升序的单季列表。翻页抓全量，限流时耐心重试。"""
    rows = []
    page = 1
    while page <= 30:
        got = False
        res = {}
        for attempt in range(5):
            try:
                r = get('https://datacenter-web.eastmoney.com/api/data/v1/get', params={
                    'reportName': 'RPT_F10_FINANCE_MAINFINADATA', 'columns': 'ALL',
                    'pageSize': '50', 'pageNumber': str(page),
                    'filter': '(SECURITY_CODE="%s")' % code}, timeout=25, retries=2)
                d = r.json()
                res = d.get('result') or {}
                data = res.get('data') or []
                if d.get('success') and data:
                    rows.extend(data)
                    got = True
                    break
                # success=False 多为服务端限流，稍候重试
                print('  [fin page %d attempt %d empty/err] %s' % (page, attempt, str(d.get('message'))[:60]))
                time.sleep(3 + 2 * attempt)
            except Exception as e:
                print('  [fin page %d err] %s' % (page, repr(e)[:80]))
                time.sleep(3)
        if not got:
            print('  [fin stop at page %d, got %d rows]' % (page, len(rows)))
            break
        pages = int(res.get('pages') or 1)
        print('  [fin page %d/%d ok, %d rows]' % (page, pages, len(rows)))
        if page >= pages:
            break
        page += 1
        time.sleep(1.5)
    seen, out = set(), []
    for x in sorted(rows, key=lambda v: (v.get('REPORT_DATE') or '')):
        key = x.get('REPORT_DATE')
        if key in seen:
            continue
        seen.add(key)
        rd = key[:10]
        nd = (x.get('NOTICE_DATE') or rd)[:10]
        out.append({'report': rd, 'notice': nd, 'type': x.get('REPORT_TYPE', ''),
                    'bps': x.get('BPS'), 'eps_cum': x.get('EPSJB'),
                    'rev_cum': x.get('TOTALOPERATEREVE'), 'np_cum': x.get('PARENTNETPROFIT'),
                    'roe': x.get('ROEJQ'), 'gross': x.get('XSMLL'),
                    'rev_yoy': x.get('TOTALOPERATEREVETZ'), 'np_yoy': x.get('PARENTNETPROFITTZ')})
    # 累计数拆单季：单季 = 本期累计 - 同年前一季累计
    prev_cum = {}
    for q in out:
        y, m = q['report'][:4], q['report'][5:7]
        q['quarter'] = '%sQ%s' % (y, {'03': 1, '06': 2, '09': 3, '12': 4}[m])
        pm = {'03': None, '06': '03', '09': '06', '12': '09'}[m]
        base = prev_cum.get('%s-%s' % (y, pm), {}) if pm else {}
        for fld, key in (('rev', 'rev_cum'), ('np', 'np_cum')):
            cum = q.get(key)
            b = base.get(key)
            if cum is None:
                q[fld] = None
            elif pm is None:
                q[fld] = cum
            else:
                q[fld] = (cum - b) if b is not None else None
        prev_cum['%s-%s' % (y, m)] = {'rev_cum': q.get('rev_cum'), 'np_cum': q.get('np_cum')}
    return out

def fetch_cb_snapshot(code):
    """东财可转债实时快照：转股价/转债价/转股价值/溢价率/触发价。"""
    r = get('https://datacenter-web.eastmoney.com/api/data/v1/get', params={
        'reportName': 'RPT_BOND_CB_LIST', 'columns': 'ALL',
        'quoteColumns': 'f2~10~SECURITY_CODE~CURRENT_BOND_PRICE,f235~10~SECURITY_CODE~TRANSFER_PRICE,'
                        'f236~10~SECURITY_CODE~TRANSFER_VALUE,f237~10~SECURITY_CODE~TRANSFER_PREMIUM_RATIO,'
                        'f239~10~SECURITY_CODE~RESALE_TRIG_PRICE,f240~10~SECURITY_CODE~REDEEM_TRIG_PRICE,'
                        'f2~01~CONVERT_STOCK_CODE~CONVERT_STOCK_PRICE',
        'quoteType': '0', 'source': 'WEB', 'client': 'WEB',
        'filter': '(SECURITY_CODE="%s")' % code, 'pageSize': '1', 'pageNumber': '1'})
    d = r.json()
    res = d.get('result') or {}
    data = res.get('data') or []
    if not data or not d.get('success'):
        return None
    return data[0]

def fetch_cb_history(zcode, keep_from=None):
    """东财可转债每日数据（倒序分页）。注意该接口被限速约40秒/页，窗口默认只取近400天，最多6页防止云端超时。"""
    if keep_from is None:
        keep_from = add_days(time.strftime('%Y-%m-%d'), -400)
    rows, page = [], 1
    while page <= 6:
        got = False
        for attempt in range(3):
            try:
                r = get('https://datacenter-web.eastmoney.com/api/data/v1/get', params={
                    'reportName': 'RPTA_WEB_KZZ_LS', 'columns': 'ALL',
                    'pageSize': '50', 'pageNumber': str(page),
                    'filter': '(zcode="%s")' % zcode,
                    'sortColumns': 'DATE', 'sortTypes': '-1'}, timeout=25, retries=2)
                d = r.json()
                res = d.get('result') or {}
                data = res.get('data') or []
                if d.get('success') and data:
                    rows.extend(data)
                    got = True
                    break
                time.sleep(2 + attempt)
            except Exception:
                time.sleep(2)
        if not got:
            break
        if not data or (data[-1].get('DATE') or '')[:10] < keep_from:
            break
        page += 1
        time.sleep(0.8)
    out = []
    for x in sorted(rows, key=lambda v: v.get('DATE') or ''):
        dd = (x.get('DATE') or '')[:10]
        if dd < keep_from:
            continue
        out.append({'date': dd,
                    'close': x.get('FCLOSE'), 'swap_value': x.get('SWAPVALUE'),
                    'pure_bond': x.get('PUREBONDVALUE'), 'premium': x.get('SWAPOR'),
                    'unswap_pct': x.get('USWAPTRATE'), 'remain_yi': x.get('SYFE')})
    return out

def compute_cb(cfgcb, snap, stock_price, history):
    """转债指标与关键价位（全部由当前转股价实时推导，下修后自动重算）。"""
    if not snap:
        return None
    conv = snap.get('TRANSFER_PRICE')          # 当前转股价
    if not conv:
        return None
    bond = snap.get('CURRENT_BOND_PRICE')
    stock_px = stock_price if stock_price else snap.get('CONVERT_STOCK_PRICE')
    mat = cfgcb.get('maturity_price')           # 到期赎回价(含末期利息)
    trig = cfgcb.get('trigger', {})
    swap_value = round(stock_px * 100.0 / conv, 3) if stock_px else None
    premium = round(100 * (bond / swap_value - 1), 2) if (bond and swap_value) else None
    import datetime as _dt
    try:
        expire = _dt.date(*map(int, cfgcb['expire_date'].split('-')))
        days_left = (expire - _dt.date.today()).days
    except Exception:
        days_left = None
    years_left = round(days_left / 365.0, 2) if days_left is not None else None
    mat_gain = round(100 * (mat / bond - 1), 2) if bond else None   # 到期税前总收益%(含息)
    levels = {
        'bond_parity': round(mat * conv / 100.0, 2),                 # 转股价值=107 的正股价(债底平价线)
        'breakeven': round(bond * conv / 100.0, 2) if bond else None, # 转股价值追平当前转债价(回本线)
        'call': snap.get('REDEEM_TRIG_PRICE') or round(conv * trig.get('call', 130) / 100.0, 2),
        'down': round(conv * trig.get('down', 80) / 100.0, 2),
        'put': snap.get('RESALE_TRIG_PRICE') or round(conv * trig.get('put', 70) / 100.0, 2),
    }
    return {
        'code': cfgcb['code'], 'name': cfgcb['name'], 'rating': cfgcb.get('rating'),
        'sym': (cfgcb.get('market') or 'SZ').lower() + cfgcb['code'],
        'expire_date': cfgcb['expire_date'], 'days_left': days_left, 'years_left': years_left,
        'conv_price': conv, 'bond_price': bond, 'stock_price': stock_px,
        'swap_value': swap_value, 'premium_pct': premium,
        'pure_bond': history[-1]['pure_bond'] if history else None,
        'maturity_price': mat, 'mat_gain_pct': mat_gain,
        'mat_gain_annual': round(mat_gain / years_left, 2) if (mat_gain is not None and years_left) else None,
        'levels': levels, 'trigger_note': cfgcb.get('note', ''),
        'unswap_pct': history[-1]['unswap_pct'] if history else None,
        'remain_yi': history[-1]['remain_yi'] / 1e8 if history and history[-1]['remain_yi'] else None,
        'history': history,
    }

# ---------------- 指标 ----------------

def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out

def ma_series(closes, n):
    out, s = [], 0.0
    for i, c in enumerate(closes):
        s += c
        if i >= n:
            s -= closes[i - n]
        out.append(round(s / n, 4) if i >= n - 1 else None)
    return out

def pct_rank(hist, v):
    """v 在 hist 中的分位(0-100)"""
    vals = [x for x in hist if x is not None and x > 0]
    if not vals or v is None or v <= 0:
        return None
    return round(100.0 * sum(1 for x in vals if x <= v) / len(vals), 2)

# ---------------- 估值时间序列 ----------------

def build_valuation(raw, fins):
    """按日计算 PB / PE-TTM（财报按披露日生效，无未来数据）"""
    reports = [f for f in fins if f.get('bps') is not None]
    notices = sorted({f['notice'] for f in reports})
    by_notice = {}
    for f in reports:
        by_notice[f['notice']] = f
    q_sorted = sorted(reports, key=lambda v: v['report'])
    dates, pb, pe, qpb, qpe = [], [], [], [], []
    cur = None
    eps_hist = []  # (report_end, eps_single)
    ni, np_ = 0, None
    hist_pb, hist_pe = [], []
    W = None
    for day in raw:
        d = day['date']
        while ni < len(notices) and notices[ni] <= d:
            cur = by_notice[notices[ni]]
            ni += 1
            eps_hist = []
            acc = 0
            # 重建最近8个单季EPS（用披露日<=当前 的报告）
            known = [x for x in q_sorted if x['notice'] <= notices[ni - 1]]
            # 单季EPS = 累计EPS差（同年内），跨年直接用当年Qn累计-上年同Q? 用净利更好；此处用EPS累计差近似
            last_year_cum = {}
            for x in known:
                y, m = x['report'][:4], x['report'][5:7]
                e = x.get('eps_cum')
                if e is None:
                    continue
                if m == '03':
                    se = e
                else:
                    pm = {'06': '03', '09': '06', '12': '09'}[m]
                    pv = last_year_cum.get('%s-%s' % (y, pm))
                    se = (e - pv) if pv is not None else None
                last_year_cum['%s-%s' % (y, m)] = e
                if se is not None:
                    eps_hist.append(se)
        p = day['close']
        vpb = round(p / cur['bps'], 4) if cur and cur.get('bps') and p > 0 else None
        ttm_eps = sum(eps_hist[-4:]) if len(eps_hist) >= 4 else None
        vpe = round(p / ttm_eps, 4) if ttm_eps and ttm_eps > 0 and p > 0 else None
        dates.append(d); pb.append(vpb); pe.append(vpe)
        hist_pb.append(vpb); hist_pe.append(vpe)
        qpb.append(pct_rank(hist_pb[-2400:], vpb) if len(hist_pb) >= 600 else None)
        qpe.append(pct_rank(hist_pe[-2400:], vpe) if vpe is not None and len(hist_pe) >= 600 else None)
    return {'dates': dates, 'pb': pb, 'pe': pe, 'q_pb': qpb, 'q_pe': qpe}

# ---------------- 信号分 ----------------

def band_lookup(bands, v):
    for hi, sc in bands:
        if v <= hi:
            return sc
    return bands[-1][1]

def compute_signal(stock, val, closes_adj, rsi, adj_dates, manual, mode_note):
    cfgv = stock['valuation']; cfgp = stock['panic']; cfgf = stock['fundamental']
    W = cfgv['window_days']
    n = len(val['dates'])
    if n != len(rsi):
        return None
    idx_now = n - 1
    def q_at(i, arr):
        return arr[i]
    scores, dates_out = [], []
    manual_series = (manual.get('hog_price' if cfgf['type'] == 'ratio_to_cost' else 'r32_price') or {}).get('series') or []
    def fund_score_by(date):
        vals = [x for x in manual_series if x['date'] <= date]
        if not vals:
            return cfgf.get('missing', 0), None, None
        last = vals[-1]
        if cfgf['type'] == 'ratio_to_cost':
            cost = cfgf['cost_line']
            r = last['value'] / cost
            return band_lookup(cfgf['bands'], r), last, r
        else:
            ref = [x for x in vals if x['date'] <= add_days(last['date'], -85)]
            if not ref:
                return 8, last, None
            mom = last['value'] / ref[-1]['value'] - 1
            bl = [(-b, s) for b, s in cfgf['bands']]
            sc = cfgf['bands'][-1][1]
            for hi, s in cfgf['bands']:
                if mom >= hi:
                    sc = s; break
            return sc, last, mom
    # 历史逐日打分
    for i in range(n):
        qp = val['q_pb'][i]
        if qp is None or rsi[i] is None:
            scores.append(None); dates_out.append(val['dates'][i]); continue
        if cfgv['mode'] == 'pb':
            qmix = qp
        else:
            qe = val['q_pe'][i]
            qmix = (cfgv['w_pe'] * qe + cfgv['w_pb'] * qp) if (qe is not None and qp is not None) else qp
        s_val = 0 if qmix >= cfgv['zero_q'] else min(cfgv['max'], cfgv['max'] * (cfgv['zero_q'] - qmix) / (cfgv['zero_q'] - cfgv['full_q']))
        rp = cfgp['rsi_zero']; rf = cfgp['rsi_full']
        s_p = 0 if rsi[i] >= rp else min(cfgp['max'], cfgp['max'] * (rp - rsi[i]) / (rp - rf))
        s_f, mlast, mextra = fund_score_by(val['dates'][i])
        tot = s_val + s_p + s_f
        scores.append(round(tot, 1)); dates_out.append(val['dates'][i])
    # 今日分项
    fs, mlast, mextra = fund_score_by(val['dates'][-1])
    q_now = [x for x in val['q_pb'] if x is not None][-1] if any(x is not None for x in val['q_pb']) else None
    qe_now = [x for x in val['q_pe'] if x is not None]
    qe_now = qe_now[-1] if qe_now else None
    if cfgv['mode'] == 'pb':
        qmix_now = q_now
    else:
        qmix_now = (cfgv['w_pe'] * qe_now + cfgv['w_pb'] * q_now) if (qe_now is not None and q_now is not None) else q_now
    if qmix_now is None:
        s_val_now = None
    else:
        s_val_now = 0 if qmix_now >= cfgv['zero_q'] else min(cfgv['max'], cfgv['max'] * (cfgv['zero_q'] - qmix_now) / (cfgv['zero_q'] - cfgv['full_q']))
    rsi_now = [x for x in rsi if x is not None][-1] if any(x is not None for x in rsi) else None
    s_p_now = None if rsi_now is None else (0 if rsi_now >= cfgp['rsi_zero'] else min(cfgp['max'], cfgp['max'] * (cfgp['rsi_zero'] - rsi_now) / (cfgp['rsi_zero'] - cfgp['rsi_full'])))
    total = None
    if s_val_now is not None and s_p_now is not None:
        total = round(s_val_now + s_p_now + fs, 1)
    # 分区
    zone = ''
    if total is not None:
        for hi, label in stock['zones']:
            if total < hi:
                zone = label; break
    # 回测（用前复权价）
    backtest = []
    px = closes_adj
    for th in stock['backtest_thresholds']:
        days, segs, cur_seg, cost_sum = 0, 0, False, 0.0
        for i in range(n):
            sc = scores[i]
            ok = sc is not None and sc >= th and px[i] is not None and px[i] > 0
            if ok:
                days += 1; cost_sum += px[i]
                if not cur_seg:
                    segs += 1; cur_seg = True
            else:
                cur_seg = False
        if days:
            avg = cost_sum / days
            now = px[-1]
            backtest.append({'th': th, 'days': days, 'segs': segs,
                             'avg_cost': round(avg, 2), 'vs_now': round(100 * (avg / now - 1), 2)})
        else:
            backtest.append({'th': th, 'days': 0, 'segs': 0, 'avg_cost': None, 'vs_now': None})
    # 对照：同期每天都买
    now_px = px[-1]
    all_days = len([x for x in px if x and x > 0])
    all_avg = sum(x for x in px if x and x > 0) / max(1, all_days)
    baseline = {'days': all_days, 'avg_cost': round(all_avg, 2), 'vs_now': round(100 * (all_avg / now_px - 1), 2)}
    return {
        'date': val['dates'][-1], 'score': total, 'zone': zone,
        'layers': {'val': None if s_val_now is None else round(s_val_now, 1),
                   'panic': None if s_p_now is None else round(s_p_now, 1),
                   'fund': fs},
        'detail': {'q_mix': None if qmix_now is None else round(qmix_now, 1),
                   'q_pb': q_now, 'q_pe': qe_now,
                   'rsi': None if rsi_now is None else round(rsi_now, 1),
                   'pb': [x for x in val['pb'] if x is not None][-1] if any(val['pb']) else None,
                   'pe': [x for x in val['pe'] if x is not None][-1] if any(x for x in val['pe'] if x) else None,
                   'manual_last': mlast, 'manual_extra': mextra},
        'history': {'dates': dates_out, 'scores': scores},
        'backtest': backtest, 'baseline': baseline,
        'fund_missing': not manual_series,
    }

def add_days(datestr, delta):
    y, m, d = map(int, datestr.split('-'))
    t = time.mktime((y, m, d, 0, 0, 0, 0, 0, -1)) + delta * 86400
    return time.strftime('%Y-%m-%d', time.localtime(t))

# ---------------- 财报视图 ----------------

def fin_view(fins):
    q = [x for x in fins if x['report'][-5:] in ('03-31', '06-30', '09-30', '12-31')]
    out = []
    for i, x in enumerate(q):
        def yoy(key, span=4):
            if i >= span and x.get(key) and q[i - span].get(key) and q[i - span][key] > 0:
                return round(100 * (x[key] / q[i - span][key] - 1), 2)
            return None
        out.append({'quarter': x['quarter'], 'notice': x['notice'],
                    'rev': x['rev'], 'np': x['np'],
                    'rev_yoy': yoy('rev'), 'np_yoy': yoy('np'),
                    'gross': x['gross'], 'roe': x['roe']})
    return out

# ---------------- 主流程 ----------------

def load_fin_cache(code):
    p = os.path.join(BASE, 'cache_fin_%s.json' % code)
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding='utf-8'))
        except Exception:
            pass
    return []

def save_fin_cache(code, fins):
    if fins and len(fins) >= 8:
        json.dump(fins, open(os.path.join(BASE, 'cache_fin_%s.json' % code), 'w', encoding='utf-8'), ensure_ascii=False)

def main():
    cfg = json.load(open(os.path.join(BASE, 'config.json'), encoding='utf-8'))
    manual = json.load(open(os.path.join(BASE, 'manual_data.json'), encoding='utf-8'))
    prev_path = os.path.join(BASE, 'data.json')
    prev_map = {}
    if os.path.exists(prev_path):
        try:
            prev_map = {s['code']: s for s in (json.load(open(prev_path, encoding='utf-8')).get('stocks') or [])}
        except Exception:
            pass
    stocks_out = []
    for stock in cfg['stocks']:
        code = stock['code']
        print('== %s %s' % (code, stock['name']))
        try:
            data = build_stock(stock, manual)
            stocks_out.append(data)
            print('  score:', data['signal']['score'] if data['signal'] else None)
        except Exception as e:
            print('  [stock build fail] %s' % repr(e)[:120])
            if code in prev_map:
                print('  fallback to previous data.json for', code)
                stocks_out.append(prev_map[code])
    if not stocks_out:
        raise RuntimeError('all stocks failed and no cached data.json available')
    out = {'generated': time.strftime('%Y-%m-%d %H:%M:%S'), 'stocks': stocks_out}
    json.dump(out, open(prev_path, 'w', encoding='utf-8'), ensure_ascii=False)
    render_html(out)

def build_stock(stock, manual):
        code = stock['code']
        adj_name, adj = fetch_kline(stock['secid'], 1, stock)
        print('  adj bars', len(adj))
        _, raw = fetch_kline(stock['secid'], 0, stock)
        print('  raw bars', len(raw))
        # 复权价历史出现 <=0 的极端早年段，从第一个正价开始
        start = next(i for i, x in enumerate(adj) if x['close'] > 0)
        adj = adj[start:]
        # raw 也裁剪到与 adj 同日或之后
        rstart = next(i for i, x in enumerate(raw) if x['date'] >= adj[0]['date'])
        raw = raw[rstart:]
        # 对齐 adj 与 raw 的交易日（腾讯源两序列偶有一天之差）
        common = {x['date'] for x in raw} & {x['date'] for x in adj}
        adj = [x for x in adj if x['date'] in common]
        raw = [x for x in raw if x['date'] in common]
        quote = fetch_quote(stock['secid'], stock)
        fins = fetch_financials(code)
        print('  fin rows', len(fins))
        if len(fins) >= 8:
            save_fin_cache(code, fins)
        else:
            cached = load_fin_cache(code)
            if len(cached) > len(fins):
                print('  use cached fin rows', len(cached))
                fins = cached
        cb = None
        if stock.get('convertible'):
            try:
                snap = fetch_cb_snapshot(stock['convertible']['code'])
                hist_cb = fetch_cb_history(stock['convertible']['code'])
                print('  cb snap %s, hist %d days' % (bool(snap), len(hist_cb)))
                cb = compute_cb(stock['convertible'], snap, quote and quote.get('price'), hist_cb)
            except Exception as e:
                print('  [cb fail]', repr(e)[:100])
        dates = [x['date'] for x in adj]
        closes = [x['close'] for x in adj]
        rsi = rsi_series(closes, 14)
        val = build_valuation(raw, fins)
        # raw 与 adj 长度一致（同一交易日历）
        sig = compute_signal(stock, val, closes, rsi, dates, manual, '')
        # 技术统计
        ath_i = max(range(len(closes)), key=lambda i: closes[i])
        low52 = min(closes[-252:]) if len(closes) >= 252 else min(closes)
        low52_i = len(closes) - 1 - closes[::-1].index(low52)
        tech = {'ma120': ma_series(closes, 120), 'ma200': ma_series(closes, 200),
                'rsi': rsi, 'ath': closes[ath_i], 'ath_date': dates[ath_i],
                'low_ath_pct': round(100 * (closes[-1] / closes[ath_i] - 1), 2),
                'low52': low52, 'low52_date': dates[low52_i],
                'low52_pct': round(100 * (closes[-1] / low52 - 1), 2)}
        # 数据裁剪：图表用全历史+近1000日两条线各自截断即可，价格序列从2015起足够
        keep_from = '2015-01-01'
        ki = next(i for i, d in enumerate(dates) if d >= keep_from)
        data = {
            'code': code, 'name': stock['name'], 'one_liner': stock['one_liner'],
            'ipo_date': stock['ipo_date'], 'updated': time.strftime('%Y-%m-%d %H:%M'),
            'quote': quote,
            'price': {'dates': dates[ki:], 'close': closes[ki:],
                      'ma120': tech['ma120'][ki:], 'ma200': tech['ma200'][ki:], 'rsi': tech['rsi'][ki:]},
            'tech': {k: tech[k] for k in ('ath', 'ath_date', 'low_ath_pct', 'low52', 'low52_date', 'low52_pct')},
            'val': {'dates': val['dates'][ki:], 'pb': val['pb'][ki:], 'pe': val['pe'][ki:],
                    'q_pb': val['q_pb'][ki:], 'q_pe': val['q_pe'][ki:]},
            'fin': fin_view(fins)[-12:],
            'signal': sig,
            'cb': cb,
            'sens': stock.get('sens_assumptions'),
            'manual_series': manual.get('hog_price' if stock['fundamental']['type'] == 'ratio_to_cost' else 'r32_price'),
            'cfg': {'valuation': stock['valuation'], 'panic': stock['panic'],
                    'fundamental': {k: v for k, v in stock['fundamental'].items() if k != 'bands'} | {'bands': stock['fundamental']['bands']},
                    'zones': stock['zones']},
        }
        return data

def render_html(out):
    """把数据与模板合成单文件 HTML（内联 ECharts，上传单个 html 到任何托管都能跑）。"""
    tpl_path = os.path.join(BASE, 'template.html')
    html = open(tpl_path, encoding='utf-8').read()
    html = html.replace('__DATA_JSON__', json.dumps(out, ensure_ascii=False))
    ph = '__ECHARTS_INLINE__'
    if ph in html:
        ec_path = os.path.join(BASE, 'assets', 'echarts.min.js')
        ec_code = open(ec_path, encoding='utf-8').read() if os.path.exists(ec_path) else ''
        inline = '<script>\n' + ec_code.replace('</script>', '<\\/script>') + '\n</script>' if ec_code else '<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>'
        html = html.replace(ph, inline)
    open(os.path.join(BASE, 'dashboard.html'), 'w', encoding='utf-8').write(html)
    # 同步一份到 docs/ 供 GitHub Pages 直接从 /docs 目录发布
    docs_dir = os.path.join(BASE, 'docs')
    os.makedirs(docs_dir, exist_ok=True)
    open(os.path.join(docs_dir, 'index.html'), 'w', encoding='utf-8').write(html)
    open(os.path.join(docs_dir, '.nojekyll'), 'w', encoding='utf-8').write('')
    print('dashboard.html OK, size', os.path.getsize(os.path.join(BASE, 'dashboard.html')))

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    if '--render-only' in sys.argv:
        out = json.load(open(os.path.join(BASE, 'data.json'), encoding='utf-8'))
        render_html(out)
    else:
        main()

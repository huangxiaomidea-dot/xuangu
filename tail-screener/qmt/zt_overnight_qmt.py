#coding:utf-8
"""
涨停隔夜套利 · 标准版 QMT 内置 Python 策略
====================================================================
交易日流程：
  T 日 14:50  对 STOCK_LIST 里的每只票，按 T 日涨停价挂限价买单排队
              （封死=排不到=空仓；14:45-15:00 破板才成交）
  T+1 09:30~10:00  按「止盈 / 止损 / 冲高回落 / 超时强平」条件自动卖出

合规说明（2026-10-23 后 QMT 内置沙箱）：
  · 本策略 **不联网、不读写本地文件、不开 socket**，只用 QMT 自带行情/交易接口
  · 选股由外部 /zt 网站完成（东财涨停池 + 成交概率模型），每天把 TOP1~3 代码
    填进下面的 STOCK_LIST 即可；卖出条件全部在本策略内实时判定执行
  · 本文件不含任何资金账号/密码：账号由 QMT「模型交易」界面绑定后注入

使用方法：
  1. QMT 客户端 → 模型研究 → 新建 Python 模型 → 粘贴本文件
  2. 每天 14:45 前把 /zt 推送的标的代码填入 STOCK_LIST（格式 '代码.市场'）
  3. 先在「模型交易 → 模拟」跑通，再切实盘；实盘需完成程序化交易报备
====================================================================
"""

import datetime

# ── ① 每天只改这里：/zt 网站 14:51 推送的挂单标的 ───────────────
# 格式：'600000.SH' / '000001.SZ' / '300001.SZ' / '688001.SH'
# 例：STOCK_LIST = ['000717.SZ', '605255.SH']
STOCK_LIST = []

# ── ② 买入参数 ───────────────────────────────────────────────
BUY_START = '14:48:00'          # 开始挂单（略早于 14:50，留出报单时间）
BUY_END   = '14:55:00'          # 超过此时间不再补挂
BUDGET_PER_STOCK = 10000.0      # 每只预算（元），按 100 股整数倍向下取整
USE_LIMIT_UP_PRICE = True       # True=按涨停价挂单；False=按最新价

# ── ③ 卖出条件（相对真实成交价，任一满足即卖）──────────────────
SELL_WINDOW_START = '09:30:00'  # 卖出判定开始
SELL_WINDOW_END   = '10:00:00'  # 判定窗口结束
TAKE_PROFIT_PCT   = 3.0         # 止盈：浮盈 >= +3.0% 卖出（设 None 关闭）
STOP_LOSS_PCT     = 2.0         # 止损：浮亏 <= -2.0% 卖出（设 None 关闭）
TRAILING_DRAWDOWN_PCT = None    # 冲高回落：从持仓最高价回撤 >= N% 卖出（默认关闭）
FORCE_SELL_AT_END = True        # 到 SELL_WINDOW_END 仍未触发 → 强制卖出
SELL_PRICE_TYPE   = 5           # 5=最新价(-1)；11=指定价；44/42=对手方最优(市价)

STRATEGY_NAME = 'ZT_OVERNIGHT'
TIMER_NAME    = 'zt_overnight_timer'


class _State(object):
    pass


A = _State()


def _limit_pct(code):
    """按代码判断涨跌幅限制；与 src/zt_factors.py 的 limit_pct 口径一致"""
    c = code.split('.')[0]
    if c.startswith(('300', '301', '688', '689')):
        return 0.20
    if c.startswith(('43', '83', '87', '92')):
        return 0.30
    return 0.10


def _round2(x):
    return float(int(x * 100 + 0.5)) / 100.0


def _to_qmt_code(code):
    """允许只填 6 位数字，自动补市场后缀"""
    c = str(code).strip()
    if '.' in c:
        return c
    if c.startswith(('6', '9')):
        return c + '.SH'
    if c.startswith(('0', '2', '3')):
        return c + '.SZ'
    if c.startswith(('4', '8')):
        return c + '.BJ'
    return c


def _hm(now):
    return now.strftime('%H:%M:%S')


def _position_map(C):
    """读当前持仓：{代码: 可卖数量}"""
    out = {}
    try:
        pos_list = C.get_trade_detail_data(A.acct, 'STOCK', 'POSITION')
        if not pos_list:
            return out
        for p in pos_list:
            code = getattr(p, 'm_strInstrumentID', '')
            vol = int(getattr(p, 'm_nVolume', 0) or 0)
            if code and vol > 0:
                out[code] = out.get(code, 0) + vol
    except Exception as e:
        print('[zt] 读持仓异常:', e)
    return out


def _order_map(C):
    """读当日未成交/部分成交委托，防止重复报单：{代码: 未成交量}"""
    out = {}
    try:
        od_list = C.get_trade_detail_data(A.acct, 'STOCK', 'ORDER')
        if not od_list:
            return out
        for o in od_list:
            code = getattr(o, 'm_strInstrumentID', '')
            rest = int(getattr(o, 'm_nVolumeTotal', 0) or 0)
            st = str(getattr(o, 'm_nOrderStatus', ''))
            # 已撤/已成交/废单的不算在途
            if any(k in st for k in ('已成', '已撤', '废', '拒绝', '5', '6', '9')):
                continue
            if code and rest > 0:
                out[code] = out.get(code, 0) + rest
    except Exception as e:
        print('[zt] 读委托异常:', e)
    return out


def init(ContextInfo):
    """策略启动执行一次；account / accountType 由「模型交易」界面注入"""
    A.acct = account
    A.acct_type = accountType
    A.stocks = [_to_qmt_code(c) for c in STOCK_LIST if str(c).strip()]
    A.buy_date = {}        # code -> 买入交易日 YYYYMMDD
    A.buy_price = {}       # code -> 实际成交价（deal_callback 回填，否则用涨停价）
    A.peak = {}            # code -> 持仓期最高价（冲高回落用）
    A.buy_done_date = ''   # 防止同一天重复挂买单
    A.sell_done = set()    # 本轮已发卖出委托的标的
    A.buy_code = 23 if str(A.acct_type).upper() == 'STOCK' else 33
    A.sell_code = 24 if str(A.acct_type).upper() == 'STOCK' else 34

    print('[zt] 初始化完成 账号={} 标的={} 止盈={}% 止损={}% 窗口={}~{}'.format(
        A.acct, A.stocks, TAKE_PROFIT_PCT, STOP_LOSS_PCT,
        SELL_WINDOW_START, SELL_WINDOW_END))

    # 订阅标的 tick，保证 get_full_tick 有实时数据
    for code in A.stocks:
        try:
            ContextInfo.subscribe_quote(code, period='tick')
        except Exception as e:
            print('[zt] 订阅 {} 失败: {}'.format(code, e))

    # 每 5 秒轮询一次，回调内只处理 1~3 只票，耗时控制在 100ms 内
    ContextInfo.run_time('on_timer', '5nSecond', '2020-01-01 09:00:00')


def deal_callback(ContextInfo, dealInfo):
    """成交回报：用真实成交价覆盖预估买入价，并记录买入日期"""
    try:
        code = getattr(dealInfo, 'm_strInstrumentID', '')
        price = float(getattr(dealInfo, 'm_dPrice', 0) or 0)
        bs = str(getattr(dealInfo, 'm_strOrderBS', ''))
        if code in A.stocks and price > 0:
            if bs in ('48', '买', 'BUY') or '买' in bs:
                A.buy_price[code] = price
                A.buy_date[code] = datetime.datetime.now().strftime('%Y%m%d')
                A.peak[code] = price
                print('[zt] 买入成交 {} @ {:.2f}'.format(code, price))
            elif bs in ('49', '卖', 'SELL') or '卖' in bs:
                print('[zt] 卖出成交 {} @ {:.2f}'.format(code, price))
                A.sell_done.discard(code)
    except Exception as e:
        print('[zt] 成交回调异常:', e)


def on_timer(ContextInfo):
    """定时回调：按时间窗分别执行「14:50 挂单」与「T+1 条件卖出」"""
    try:
        now = datetime.datetime.now()
        hm = _hm(now)
        today = now.strftime('%Y%m%d')
        if not A.stocks:
            return
        ticks = ContextInfo.get_full_tick(A.stocks)
        if not ticks:
            return

        # ── 买入：T 日 14:48~14:55 涨停价挂单排队 ───────────────
        if BUY_START <= hm <= BUY_END and A.buy_done_date != today:
            pending = _order_map(ContextInfo)
            for code in A.stocks:
                if code in pending:
                    continue
                t = ticks.get(code)
                if not t:
                    continue
                last_close = float(t.get('lastClose') or 0)
                last_price = float(t.get('lastPrice') or 0)
                if last_close <= 0:
                    continue
                if USE_LIMIT_UP_PRICE:
                    limit_up = _round2(last_close * (1 + _limit_pct(code)))
                    pr_type, price = 11, limit_up
                else:
                    pr_type, price = 5, -1
                    limit_up = last_price
                vol = int(BUDGET_PER_STOCK / max(price, 0.01) / 100) * 100
                if vol < 100:
                    print('[zt] 预算不足 100 股，跳过 {}'.format(code))
                    continue
                ret = passorder(A.buy_code, 1101, A.acct, code,
                                pr_type, price, vol, STRATEGY_NAME, 2,
                                'zt_buy_' + today + '_' + code, ContextInfo)
                A.buy_price.setdefault(code, limit_up)
                A.buy_date[code] = today
                A.peak[code] = limit_up
                print('[zt] 挂买单 {} {}元 x{}股 ret={} {}'.format(
                    code, price, vol, ret, hm))
            A.buy_done_date = today

        # ── 卖出：T+1 09:30~10:00 条件判定 ───────────────────────
        if SELL_WINDOW_START <= hm <= SELL_WINDOW_END:
            positions = _position_map(ContextInfo)
            pending = _order_map(ContextInfo)
            for code in A.stocks:
                vol = positions.get(code, 0)
                if vol <= 0 or code in pending or code in A.sell_done:
                    continue
                # 只处理「非今日买入」的持仓（隔夜仓）
                bdate = A.buy_date.get(code)
                if bdate == today:
                    continue
                t = ticks.get(code)
                if not t:
                    continue
                last = float(t.get('lastPrice') or 0)
                if last <= 0:
                    continue
                buy = A.buy_price.get(code) or float(t.get('lastClose') or 0)
                if buy <= 0:
                    continue
                ret_pct = (last / buy - 1) * 100
                A.peak[code] = max(A.peak.get(code, buy), last)
                peak = A.peak[code]
                drawdown = (last / peak - 1) * 100 if peak > 0 else 0

                reason = None
                if TAKE_PROFIT_PCT is not None and ret_pct >= TAKE_PROFIT_PCT:
                    reason = '止盈 {:+.2f}% >= +{}%'.format(ret_pct, TAKE_PROFIT_PCT)
                elif STOP_LOSS_PCT is not None and ret_pct <= -STOP_LOSS_PCT:
                    reason = '止损 {:+.2f}% <= -{}%'.format(ret_pct, STOP_LOSS_PCT)
                elif (TRAILING_DRAWDOWN_PCT is not None
                      and peak > buy and drawdown <= -TRAILING_DRAWDOWN_PCT):
                    reason = '冲高回落 {:.2f}%'.format(drawdown)
                elif FORCE_SELL_AT_END and hm >= SELL_WINDOW_END:
                    reason = '窗口结束强平 {:+.2f}%'.format(ret_pct)

                if reason:
                    sell_p = -1 if SELL_PRICE_TYPE == 5 else _round2(last)
                    r = passorder(A.sell_code, 1101, A.acct, code,
                                  SELL_PRICE_TYPE, sell_p, vol, STRATEGY_NAME, 2,
                                  'zt_sell_' + today + '_' + code, ContextInfo)
                    A.sell_done.add(code)
                    print('[zt] 卖出 {} {}股 @{} 原因:{} ret={} {}'.format(
                        code, vol, sell_p, reason, ret_pct, hm))
    except Exception as e:
        print('[zt] 定时回调异常:', e)


def handlebar(ContextInfo):
    """本策略完全由定时回调驱动，handlebar 不做逻辑"""
    pass

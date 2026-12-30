"""
报告生成、飞书推送、Server酱微信推送模块
"""

import os
import requests
import pandas as pd
from datetime import datetime

from . import tracker


def generate_report(top_df: pd.DataFrame, date_str: str = None, newly_settled: list = None) -> str:
    """
    每次运行生成独立报告文件（文件名含运行时间戳），避免同一天多次运行
    （手动点击 + 14:40/14:50 自动运行）互相覆盖，历史记录全部保留
    """
    now = datetime.now()
    if date_str is None:
        date_str = now.strftime("%Y-%m-%d")
    run_id = now.strftime("%Y-%m-%d_%H%M%S")

    notes_dir = os.path.join(os.path.dirname(__file__), "..", "notes")
    os.makedirs(notes_dir, exist_ok=True)
    report_path = os.path.join(notes_dir, f"{run_id}.md")

    now_str = now.strftime("%Y-%m-%d %H:%M")

    lines = [
        f"# 14:40 尾盘选股报告 {date_str}",
        "",
        f"> 生成时间：{now_str}  ",
        "> 原榜按配置筛选并以因子分排序，候选不足时可能放宽条件。V2 另行筛选，见控制台。",
        "",
        "## 🔁 滚动复盘",
        "",
    ]

    top3_stats = tracker.cumulative_stats()
    top1_stats = tracker.cumulative_stats(rank_filter=1)
    lines.append("> 结算规则：次日 9:30-9:35 开盘窗口内 +0.1% 记为触价，毛收益按窗口收盘价计算  ")
    lines.append("")
    if newly_settled:
        lines.append("**最新结算：**")
        lines.append("")
        lines.append("| 排名 | 代码 | 名称 | 选股价 | 结算价 | 毛收益 | 触价 |")
        lines.append("| :--: | :--: | :--: | ----: | ----: | ----: | :--: |")
        for rec in sorted(newly_settled, key=lambda r: r.get("rank", 9)):
            mark = "已触价" if rec["win"] else "未触价"
            tag = "首选" if rec.get("rank") == 1 else str(rec.get("rank", "-"))
            lines.append(
                f"| {tag} | {rec['code']} | {rec['name']} | {rec['pick_price']:.2f} | "
                f"{rec['settle_price']:.2f} | {rec['return_pct']:+.2f}% | {mark} |"
            )
        lines.append("")
    else:
        lines.append("暂无待结算记录。")
        lines.append("")

    if top3_stats["total"] > 0:
        lines.append(
            f"**TOP3累计触价率：{top3_stats['win_rate']}%**（{top3_stats['wins']}/{top3_stats['total']}）"
        )
    else:
        lines.append("TOP3累计触价率：暂无历史数据")

    if top1_stats["total"] > 0:
        lines.append(
            f"**首选累计触价率：{top1_stats['win_rate']}%**（{top1_stats['wins']}/{top1_stats['total']}）"
        )
    else:
        lines.append("首选累计触价率：暂无历史数据")

    lines += [
        "",
        "## TOP3 原榜",
        "",
        "| 排名 | 代码 | 名称 | 当前价 | 涨幅% | 振幅% | 因子分 | 命中因子 |",
        "| :--: | :--: | :--: | -----: | ----: | ----: | -----: | :------- |",
    ]

    if top_df.empty:
        lines.append("| - | - | 今日无满足条件的标的 | - | - | - | - | - |")
    else:
        top3 = top_df.head(3)
        for rank, (_, row) in enumerate(top3.iterrows(), start=1):
            code    = row.get("代码", "-")
            name    = row.get("名称", "-")
            price   = f"{row.get('最新价', 0):.2f}"
            pct     = f"{row.get('涨跌幅', 0):.2f}"
            amp     = f"{row.get('振幅', 0):.2f}"
            score   = f"{row.get('概率分', 0):.1f}"
            factors = row.get("命中因子", "-")
            lines.append(f"| {rank} | {code} | {name} | {price} | {pct} | {amp} | {score} | {factors} |")

    lines += [
        "",
        "## TOP10 完整列表",
        "",
        "| 排名 | 代码 | 名称 | 涨幅% | 量比 | 换手率% | 振幅% | 因子分 |",
        "| :--: | :--: | :--: | ----: | ---: | ------: | ----: | -----: |",
    ]

    if top_df.empty:
        lines.append("| - | - | 暂无数据 | - | - | - | - | - |")
    else:
        for rank, (_, row) in enumerate(top_df.iterrows(), start=1):
            code  = row.get("代码", "-")
            name  = row.get("名称", "-")
            pct   = f"{row.get('涨跌幅', 0):.2f}"
            vr    = f"{row.get('量比', 0):.2f}"
            turn  = f"{row.get('换手率', 0):.2f}"
            amp   = f"{row.get('振幅', 0):.2f}"
            score = f"{row.get('概率分', 0):.1f}"
            lines.append(f"| {rank} | {code} | {name} | {pct} | {vr} | {turn} | {amp} | {score} |")

    lines += [
        "",
        "---",
        "> **免责声明**：本报告仅供学习研究，不构成任何投资建议。股市有风险，投资需谨慎。",
    ]

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"[reporter] 报告已保存：{report_path}")
    return report_path


def push_serverchan(send_key: str, top_df: pd.DataFrame, date_str: str = None, newly_settled: list = None) -> bool:
    """Server酱微信推送（sct.ftqq.com）"""
    if not send_key or send_key.strip() == "":
        print("[reporter] 未配置 SERVERCHAN_KEY，跳过微信推送")
        return False

    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")

    top3 = top_df.head(3) if not top_df.empty else pd.DataFrame()

    title = f"📊 {date_str} 尾盘选股 TOP3 出炉"

    rows = ["### 🔁 滚动复盘（次日9:30-9:35触价线 +0.1%，毛收益按窗口收盘价计算）", ""]
    top3_stats = tracker.cumulative_stats()
    top1_stats = tracker.cumulative_stats(rank_filter=1)
    if newly_settled:
        for rec in sorted(newly_settled, key=lambda r: r.get("rank", 9)):
            mark = "已触价" if rec["win"] else "未触价"
            tag = "【首选】" if rec.get("rank") == 1 else ""
            rows.append(f"{mark} {tag}{rec['name']}（{rec['code']}） {rec['return_pct']:+.2f}%  ")
    else:
        rows.append("暂无待结算记录  ")
    if top3_stats["total"] > 0:
        rows.append(f"**TOP3累计触价率：{top3_stats['win_rate']}%**（{top3_stats['wins']}/{top3_stats['total']}）  ")
    if top1_stats["total"] > 0:
        rows.append(f"**首选累计触价率：{top1_stats['win_rate']}%**（{top1_stats['wins']}/{top1_stats['total']}）  ")
    rows.append("")
    rows.append("### 🎯 原榜候选")
    rows.append("")

    if top3.empty:
        rows.append("今日无满足条件的标的")
    else:
        for rank, (_, row) in enumerate(top3.iterrows(), start=1):
            medal = ["🥇", "🥈", "🥉"][rank - 1]
            code  = row.get("代码", "-")
            name  = row.get("名称", "-")
            pct   = row.get("涨跌幅", 0)
            score = row.get("概率分", 0)
            hits  = row.get("命中因子", "-")
            rows.append(f"{medal} **{name}**（{code}）  ")
            rows.append(f"涨幅 **{pct:.2f}%** · 因子分 **{score:.1f}**  ")
            rows.append(f"命中因子：{hits}  ")
            rows.append("")

    rows.append("> 免责声明：仅供学习，不构成投资建议")
    desp = "\n".join(rows)

    url = f"https://sctapi.ftqq.com/{send_key.strip()}.send"
    try:
        resp = requests.post(url, data={"title": title, "desp": desp}, timeout=15)
        result = resp.json()
        if result.get("code") == 0:
            print("[reporter] Server酱微信推送成功")
            return True
        else:
            print(f"[reporter] Server酱推送失败：{result}")
            return False
    except Exception as e:
        print(f"[reporter] Server酱推送异常：{e}")
        return False


def push_zt_order_list(send_key: str, top_df: pd.DataFrame, run_date: str,
                       budget: float = 10000.0, stats: dict = None) -> bool:
    """
    涨停隔夜套利 · 挂单清单微信推送（**只发信号，不执行任何下单**）

    合规边界：本函数只调 Server酱发一条微信消息。真正的委托由用户在
    平安证券 APP 内用「智能策略交易 → 定时委托/到价委托」自行设定，
    交易指令在券商自有终端内生成，不经任何外部交易接口。

    :param top_df: 主榜 TOP3（可为空 DataFrame，此时推送「今日空仓」）
    :param run_date: 交易日 YYYYMMDD 或 YYYY-MM-DD
    :param budget: 每只标的的委托预算（元），按 100 股整数倍向下取整
    """
    key = (send_key or "").strip()
    if not key:
        print("[reporter] 未配置 SERVERCHAN_KEY，跳过挂单清单推送")
        return False

    ds = str(run_date or "")
    digits = ds.replace("-", "")
    short = (digits[4:6] + "-" + digits[6:8]) if len(digits) >= 8 else ds
    empty = top_df is None or top_df.empty

    title = ("🈳 {} 今日空仓（涨停隔夜套利）".format(short) if empty
             else "📋 {} 14:50 挂单清单（涨停隔夜套利）".format(short))

    rows = ["### ⏰ 执行时间轴（T日14:50挂单 → T+1开盘卖）", ""]
    rows.append("- **14:50 买入**：按下方「挂单价」挂限价买单排队")
    rows.append("  （平安证券APP：交易 → 智能策略交易 → 定时委托，时间 14:50，限价=涨停价）")
    rows.append("- **成交条件**：14:45–15:00 该股破板才排得到；封死 = 没成交 = 空仓，不亏不赚")
    rows.append("- **T+1 09:30 卖出**：开盘卖出（定时委托卖 09:30，或开盘后手动卖）")
    rows.append("")

    if empty:
        rows.append("### 🈳 今日无满足条件的挂单标的")
        rows.append("")
        rows.append("涨停股在 14:50 前已全部封死，挂涨停价也排在队尾、尾盘不会成交。")
        rows.append("**按本策略今日空仓，不要动手。**")
    else:
        rows.append("### 🎯 今日挂单标的（TOP{}）".format(len(top_df)))
        rows.append("")
        medals = ["🥇", "🥈", "🥉"]
        for i, (_, row) in enumerate(top_df.iterrows()):
            medal = medals[i] if i < len(medals) else "{}. ".format(i + 1)
            code = row.get("代码", "-")
            name = row.get("名称", "-")
            try:
                price = float(row.get("最新价") or 0)
            except (TypeError, ValueError):
                price = 0.0
            try:
                fp = float(row.get("成交概率") or 0)
            except (TypeError, ValueError):
                fp = 0.0
            score = row.get("综合分", "-")
            trade = row.get("可成交性", "-")
            shares = int(budget // price // 100) * 100 if price > 0 else 0
            rows.append("{} **{}（{}）** 成交概率 **{:.1f}%** · 综合分 {}".format(
                medal, name, code, fp, score))
            if shares > 0:
                rows.append("   挂单价 **{:.2f} 元** × **{} 股**（约 {:.0f} 元） · {}".format(
                    price, shares, price * shares, trade))
            else:
                rows.append("   挂单价 **{:.2f} 元** · {}".format(price, trade))
            rows.append("")
        rows.append("> 股数按每只预算 {:.0f} 元、100 股整数倍算出，可自行调整。".format(budget))

    if stats and stats.get("total"):
        fr = stats.get("fill_rate")
        ex = stats.get("expectancy")
        rows.append("")
        rows.append("### 📊 滚动复盘（已结算 {} 次）".format(stats["total"]))
        rows.append("挂单成交率 {}% · 组合期望 {:+.3f}%（未成交按空仓计）".format(
            fr, ex if ex is not None else 0))

    rows.append("")
    rows.append("> ⚠️ 本消息只是选股信号，不含自动下单；请本人在平安证券APP核对后设置条件单。")
    rows.append("> 初始回测仅 13 个交易日且为情绪强势期，未扣佣金印花税，不构成投资建议。")

    desp = "\n".join(rows)
    url = "https://sctapi.ftqq.com/{}.send".format(key)
    try:
        resp = requests.post(url, data={"title": title, "desp": desp}, timeout=15)
        result = resp.json()
        if result.get("code") == 0:
            print("[reporter] 挂单清单微信推送成功：{}".format(title))
            return True
        print("[reporter] 挂单清单推送失败：{}".format(result))
        return False
    except Exception as e:
        print("[reporter] 挂单清单推送异常：{}".format(e))
        return False


def push_feishu(webhook_url: str, top_df: pd.DataFrame, date_str: str = None) -> bool:
    if not webhook_url or webhook_url.strip() == "":
        print("[reporter] 未配置飞书 Webhook，跳过推送")
        return False

    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")

    top3 = top_df.head(3) if not top_df.empty else pd.DataFrame()

    lines = [f"📊 {date_str} 14:40 尾盘选股 TOP3\n"]
    if top3.empty:
        lines.append("今日无满足条件的标的")
    else:
        for rank, (_, row) in enumerate(top3.iterrows(), start=1):
            code  = row.get("代码", "-")
            name  = row.get("名称", "-")
            pct   = row.get("涨跌幅", 0)
            score = row.get("概率分", 0)
            hits  = row.get("命中因子", "-")
            lines.append(f"{rank}. {name}（{code}）涨幅{pct:.2f}% 因子分{score:.1f}\n   ▶ {hits}")

    payload = {"msg_type": "text", "content": {"text": "\n".join(lines)}}
    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        if resp.status_code == 200 and resp.json().get("code", -1) == 0:
            print("[reporter] 飞书推送成功")
            return True
        else:
            print(f"[reporter] 飞书推送失败：{resp.status_code} {resp.text}")
            return False
    except Exception as e:
        print(f"[reporter] 飞书推送异常：{e}")
        return False

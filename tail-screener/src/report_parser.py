"""Shared reader for the original Markdown report format."""
from pathlib import Path


def parse_report_md(md_path: str) -> dict:
    """解析 Markdown 报告，提取 TOP3 结构化数据"""
    try:
        text = Path(md_path).read_text(encoding="utf-8")
    except Exception:
        return {}

    run_id = Path(md_path).stem
    # run_id 格式：YYYY-MM-DD_HHMMSS（新版）或 YYYY-MM-DD（旧版兼容）
    if "_" in run_id:
        date_part, time_part = run_id.split("_", 1)
        display_time = f"{date_part} {time_part[:2]}:{time_part[2:4]}"
    else:
        date_part, display_time = run_id, run_id
    date_str = run_id

    # 提取 TOP3 表格行
    top3 = []
    in_top3 = False
    for line in text.splitlines():
        if "## TOP3" in line:
            in_top3 = True
            continue
        if in_top3 and line.startswith("## "):
            break
        if in_top3 and line.startswith("|") and not line.startswith("| :") and not line.startswith("| 排"):
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) >= 7 and cols[0].isdigit():
                top3.append({
                    "rank":    int(cols[0]),
                    "code":    cols[1],
                    "name":    cols[2],
                    "price":   cols[3],
                    "pct":     cols[4],
                    "amp":     cols[5],
                    "score":   cols[6],
                    "factors": cols[7] if len(cols) > 7 else "",
                })

    # 提取 TOP10 表格行
    top10 = []
    in_top10 = False
    for line in text.splitlines():
        if "## TOP10" in line:
            in_top10 = True
            continue
        if in_top10 and line.startswith("## "):
            break
        if in_top10 and line.startswith("|") and not line.startswith("| :") and not line.startswith("| 排"):
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) >= 7 and cols[0].isdigit():
                top10.append({
                    "rank":     int(cols[0]),
                    "code":     cols[1],
                    "name":     cols[2],
                    "pct":      cols[3],
                    "vol_ratio": cols[4],
                    "turnover": cols[5],
                    "amp":      cols[6],
                    "score":    cols[7] if len(cols) > 7 else "",
                })

    return {
        "date": date_str,          # 完整 run_id，用于 API 查询定位
        "date_part": date_part,    # 纯日期部分，用于展示
        "display_time": display_time,  # 友好展示文本，如 "2026-07-16 14:40"
        "top3": top3, "top10": top10, "raw": text,
    }

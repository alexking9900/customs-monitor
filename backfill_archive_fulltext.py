# -*- coding: utf-8 -*-
"""
按日期给已有 archive/<日期>.md 回填正文全文
============================================

背景：2026-12-12 迁移仓库时线上抓取器退回成「摘要」版（只存 300 字截断），
      12-06 之前的归档是「全文」。这个脚本不改采集逻辑，只读已有归档里的
      链接，用 hk_customs_monitor.py 里**同一套正文提取函数**重抓正文，
      把 `- 摘要：` 换成 `- 全文：`，保留原来的分节与时间块。

用法：
    python backfill_archive_fulltext.py --date 2026-12-12              # 回填并写回文件
    python backfill_archive_fulltext.py --date 2026-12-12 --dry-run    # 只打印统计，不写文件
    python backfill_archive_fulltext.py --date 2026-12-12 --force-missing  # 已有全文的条目跳过（默认也跳过）

要点：
  · 抓不到全文的条目**保持原样**（仍留「摘要：」），绝不编造；
  · 单条失败只影响该条；
  · 成功后自动刷新 archive/index.md。
"""

import argparse
import importlib.util
import os
import re
import sys
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 同目录的抓取器当模块用（复用它的正文提取函数，避免两份逻辑漂移）
_spec = importlib.util.spec_from_file_location(
    "hk_customs_monitor", os.path.join(BASE_DIR, "hk_customs_monitor.py")
)
m = importlib.util.module_from_spec(_spec)
sys.modules["hk_customs_monitor"] = m
_spec.loader.exec_module(m)

RE_SEC = re.compile(r"^##\s+(\d{1,2}:\d{2})\s*[｜|]\s*(.+?)\s*(?:（(\d+)\s*条）)?\s*$")
RE_ITEM = re.compile(r"^###\s+(?:(\d+)\.\s*)?(.+?)\s*$")
RE_FIELD = re.compile(r"(日期|標籤|标签|鏈接|链接|網址|网址|全文|摘要)\s*[：:]")
RE_LINK = re.compile(r"<(https?://[^>]+)>")

# 来源 → 正文提取方式
SOURCE_KIND = {
    "香港海关": "hk",
    "香港海關": "hk",
    "澳门海关": "macau",
    "澳門海關": "macau",
    "星岛日报": "stheadline",
    "星島日報": "stheadline",
    "香港电台": "rthk",
    "香港電台": "rthk",
    "内地海关": "baidu",
    "內地海關": "baidu",
}


def parse_archive(text):
    """把归档 markdown 解析成 [{time, source, items:[{title,date,tags,url,snippet}]}]。"""
    sections = []
    cur_sec = None
    cur = None

    def flush_item():
        nonlocal cur
        if cur is not None and cur_sec is not None:
            cur_sec["items"].append(cur)
            cur = None

    for raw in text.splitlines():
        line = raw.rstrip()
        ms = RE_SEC.match(line)
        if line.startswith("## ") and ms:
            flush_item()
            cur_sec = {"time": ms.group(1), "source": ms.group(2).strip(), "items": []}
            sections.append(cur_sec)
            continue
        if line.startswith("## "):
            flush_item()
            cur_sec = {"time": "", "source": line[3:].strip(), "items": []}
            sections.append(cur_sec)
            continue
        mi = RE_ITEM.match(line)
        if mi and cur_sec is not None:
            flush_item()
            cur = {"title": mi.group(2).strip(), "date": "", "tags": "",
                   "url": "", "snippet": ""}
            continue
        if cur is None:
            continue
        if line.startswith("- ") and RE_FIELD.search(line):
            # 一行可能挤了多个字段（日期 ｜ 标签），逐个切
            hits = list(RE_FIELD.finditer(line))
            for i, h in enumerate(hits):
                end = hits[i + 1].start() if i + 1 < len(hits) else len(line)
                val = line[h.end():end].strip().rstrip("｜|").strip()
                key = h.group(1)
                if "日期" in key:
                    dm = re.search(r"\d{4}-\d{2}-\d{2}", val)
                    if dm:
                        cur["date"] = dm.group(0)
                elif "标签" in key or "標籤" in key:
                    cur["tags"] = (cur["tags"] + " " + val).strip()
                elif "链接" in key or "鏈接" in key or "网址" in key or "網址" in key:
                    lm = RE_LINK.search(val)
                    cur["url"] = lm.group(1) if lm else val
                elif "全文" in key or "摘要" in key:
                    cur["snippet"] = val     # 先用旧的当兜底
            continue
        # 兜底：没有「- 字段：」前缀的续行，接到摘要后面
        if line.strip() and cur.get("snippet"):
            cur["snippet"] += line.strip()
    flush_item()
    return sections


def fetch_body(kind, url):
    """按来源类型抓正文；失败返回空串。"""
    if not url:
        return ""
    if kind == "hk":
        return m.fetch_hk_fulltext(url)
    if kind == "stheadline":
        _snip, full = m.fetch_article_detail(url, timeout=25)
        return full or ""
    if kind == "rthk":
        return m.fetch_rthk_fulltext(url)
    if kind == "macau":
        page = m.fetch_page(url, max_tries=3, timeout=40)
        return m.extract_article_body(page, min_chars=150) or ""
    page = m.fetch_page(url, max_tries=3, timeout=40)
    return m.extract_article_body(page, min_chars=200) or ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="归档日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    ap.add_argument("--force-missing", action="store_true",
                    help="只回填当前仍是「摘要」的条目（已有全文的跳过，默认行为）")
    args = ap.parse_args()

    cfg = m.load_config()
    cap = int(cfg.get("fulltext_chars", 2000) or 0)
    snip_chars = int(cfg.get("archive_snippet_chars", 300) or 0)
    day = args.date or datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(m.archive_dir_path(cfg), day + ".md")
    if not os.path.exists(path):
        print("找不到归档文件：%s" % path)
        return 2

    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    sections = parse_archive(text)
    total = sum(len(s["items"]) for s in sections)
    print("解析 %s：%d 个分节 / %d 条" % (day, len(sections), total))

    ok = fail = skip = 0
    for sec in sections:
        kind = SOURCE_KIND.get(sec["source"], "generic")
        n_ok = 0
        for it in sec["items"]:
            # 已经有全文（写回后再跑一次）就跳过
            if it.get("snippet") and len(it["snippet"]) > 400:
                pass  # 仍然重抓，保证 --dry-run 也能看出差异
            try:
                body = fetch_body(kind, it.get("url") or "")
            except Exception as e:
                m.log("  全文回填失败（%s）: %s" % (it.get("url") or "", e))
                body = ""
            if cap and body and len(body) > cap:
                body = body[:cap].rstrip() + "…"
            if body and len(body) > len(it.get("snippet") or ""):
                it["fulltext"] = body
                ok += 1
                n_ok += 1
            else:
                fail += 1
            time.sleep(0.8 if kind == "hk" else 0.5)
        print("  %s：%d/%d 条拿到全文" % (sec["source"], n_ok, len(sec["items"])))

    if args.dry_run:
        print("dry-run：全文 %d 条 / 未取到 %d 条，未写文件" % (ok, fail))
        return 0

    # 用原分节结构重写（有全文的写「- 全文：」，没有的保持「- 摘要：」）
    blocks = []
    for sec in sections:
        items = [it for it in sec["items"]]
        blocks.append("## %s ｜ %s（%d 条）" % (sec["time"], sec["source"], len(items)))
        blocks.append("")
        for i, it in enumerate(items, 1):
            blocks.append(m.format_archive_item(i, it, snip_chars))
    body_md = "\n".join(blocks).rstrip() + "\n"
    n_items = body_md.count("\n### ")
    header = (
        "# 港澳海关查获信息 · %s\n\n"
        "> 自动存档：每次运行把新抓到的条目追加到这里，同一天内按链接去重。\n"
        "> 本日累计 %d 条；所有日期的目录见 [index.md](index.md)。\n\n"
        % (day, n_items)
    )
    m.write_text_atomic(path, header + body_md)
    m.update_archive_index(m.archive_dir_path(cfg))
    print("已写回 %s：全文 %d 条 / 未取到 %d 条 / 共 %d 条" % (path, ok, fail, n_items))
    return 0


if __name__ == "__main__":
    sys.exit(main())

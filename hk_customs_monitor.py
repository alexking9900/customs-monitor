# -*- coding: utf-8 -*-
"""
港澳海关查获信息监控脚本
========================
每天定时抓取：
  1) 香港：search.gov.hk 上「海關」相关的政府新闻公报（关键词过滤查获类）
  2) 澳门：customs.gov.mo 海关新闻（按「執法行動」等分类过滤）
去重后合并推送到个人微信（Server酱 / PushPlus）。

每次运行还会把本次**新发现**的条目按天写成 markdown 存档：
    archive/2026-09-10.md   —— 当天记录（同一天内按链接去重，可反复追加）
    archive/index.md        —— 所有日期的目录索引

用法:
    python hk_customs_monitor.py            # 正常运行（读取 config.json）
    python hk_customs_monitor.py --dry-run  # 只预览将推送的内容，不实际发送、不写存档
    python hk_customs_monitor.py --reset    # 清空已发送记录（seen_urls.json）
"""

import argparse
import email.utils
import html
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "seen_urls.json")
LOG_PATH = os.path.join(BASE_DIR, "monitor.log")
LOCK_PATH = os.path.join(BASE_DIR, "monitor.lock")   # 并发互斥锁（防止重复推送）
ARCHIVE_DIR = os.path.join(BASE_DIR, "archive")      # 每日 markdown 存档目录
ARCHIVE_INDEX = "index.md"                           # 存档目录索引文件名

# ---- 百度新闻（2026-11-07 新增：作为「内地海关」的发现源，跟星岛日报同级）----
# 实测在 GitHub runner 上可用：HTTP 200、无验证码、能拿到全文。
# 注意只能用 www.baidu.com 这个入口；m.baidu.com 会弹验证码。
# rtt=4 = 按时间排序（rtt=1 会返回几个月前的旧闻）。
BAIDU_NEWS_URL = ("https://www.baidu.com/s?tn=news&rtt=4&bsst=1&cl=2"
                  "&wd=%s&medium=0")

SEARCH_URL = (
    "https://www.search.gov.hk/result?ui_lang=zh-hk&proxystylesheet=home_adv_frontend"
    "&output=xml_no_dtd&ui_charset=utf-8&a_submit=true&query=%E6%B5%B7%E5%85%B3"
    "&ie=UTF-8&oe=UTF-8&site=gia_home&tpl_id=OSP&gp=0&gp0=gia_home&gp1=&p_size={num}"
    "&num={num}&doc_type=all&as_filetype=&as_q=&as_epq=&is_epq=&as_oq=%E6%B5%B7%E5%85%B3"
    "&is_oq=1&as_eq=&is_eq=&r_lang=&lr=&web=this&sw=1&txtonly=0&rwd=0&last_mod="
    "&sort=date%3AS%3AS%3Ad1"
)

MACAU_URL = "https://www.customs.gov.mo/cn/news_2.html"

# 澳门页面为全量新闻档案（约 9.6MB，2012 年至今），新闻按最新在前排列，
# 只需下载开头部分即可覆盖最近数周；用 HTTP Range 大幅缩短下载时间。
MACAU_RANGE_BYTES = 600000

# 星岛日报（stheadline.com）：
#   其搜索页 /search 是 JS 动态渲染（抓不到结果），且 robots.txt 明确 Disallow: /search，
#   故改用官方新闻 sitemap —— 含最近约 3 天的全部文章（标题 + 发布时间 + 链接），
#   文章 URL 的 slug 就是标题本身。robots.txt 已声明该 sitemap，属允许抓取范围。
STHEADLINE_SITEMAP = "https://www.stheadline.com/sitemap-index.xml"

# 香港电台（RTHK）：优先走官方「全文搜索 API」，官方 RSS 作为兜底。
#   可达性：RTHK 对大陆出口是全域名阻断的（本机、国内云函数都抓不到），只有境外
#   节点（GitHub Actions）能抓 —— 所以本来源实际只在 Actions 上生效；本机运行时
#   它必然失败，但按「单个来源失败不影响其他来源」的设计，其余来源照常推送。
#
#   为什么改用搜索 API：官方即时新闻 RSS 是**快照式、硬上限 20 条**
#   （实测 2026-10-02 的 c_expressnews_clocal.xml 只有 20 条，仅覆盖约 3.5 小时），
#   一条新闻发布后若没在窗口内被扫到就**永久抓不到**（RSS 不保留旧的）。
#   而 RTHK 官网搜索后端是全量检索，纯 GET 返回 JSON（不需要 JS），能找到任意历史新闻：
#       GET https://websearch.rthk.hk/api/search/page?query=<关键词>&limit=100&lang=tc
#     → {"count":N,"next":"/search/page?...","result":[{title,url,date,body,media_type},...]}
#   实测要点：
#     · 搜索词参数名是 query（用 q= / keyword= 会被忽略，count 变成 10000）
#     · limit 生效，实测最大可用 100；翻页用响应里的 next（或 start= 偏移）
#     · 日期过滤参数（start_date/date_from/from&to/sort/order）**全部无效**
#       → 只能取回后在本地按 result[].date 过滤
#     · 结果里混有电视/电台节目页，需按 URL 只保留新闻站文章（news.rthk.hk + /k2/）
#   官方 RSS 仍保留在 rthk_urls，搜索 API 失败时自动回落，保证不会全挂。
RTHK_SEARCH_URL = "https://websearch.rthk.hk/api/search/page"

RTHK_URLS = [
    "https://rthk.hk/rthk/news/rss/c_expressnews_clocal.xml",   # 即時新聞：本地（兜底）
]

HK_TZ = timezone(timedelta(hours=8))   # RTHK 的 pubDate 按香港时间解释

DEFAULT_CONFIG = {
    # ---- 推送渠道（二选一或都填）----
    # Server酱 Turbo 版 SendKey: 在 https://sct.ftqq.com 登录后获取
    "serverchan_sendkey": "",
    # PushPlus token: 在 https://www.pushplus.plus 登录后获取
    "pushplus_token": "",
    # PushPlus 一对多群组编码（留空则只推给自己）。
    # 用途：让多人订阅同一份推送 —— 在 pushplus 官网「发送消息 → 一对多消息」新建群组，
    # 把「群组编码」填到这里，再把群组二维码发给同事/朋友扫码加入，
    # 之后每次推送群组内所有人都会在自己微信里收到。
    "pushplus_topic": "",
    # 企业微信群机器人 Webhook（留空则不用）。
    # 注意：官方机器人**只能发到企业内部群**，无法发到含微信用户的外部群/普通微信群。
    # 获取方式：企业微信 → 目标群 → 右上角设置 → 群机器人 → 添加 → 复制 Webhook 地址。
    "wecom_webhook": "",
    # ---- 香港海关 ----
    "hk_enabled": True,            # 是否抓取香港海关新闻
    "num_results": 30,             # 每次抓取多少条（网站上限约 30）
    "max_age_days": 2,             # 香港：只保留最近 N 天发布的新闻
    "keywords": [                  # 查获/检获类关键词（标题或摘要命中任一即入选）
        "檢獲", "查獲", "破獲", "偵破", "販毒", "走私", "私煙", "毒品",
        "拘捕", "檢控", "被捕", "截獲", "緝獲", "大麻", "可卡因",
        "冰毒", "海洛英", "搖頭丸", "香煙", "未完稅", "洗黑錢",
    ],
    "max_items": 10,               # 香港单次推送最多多少条
    # ---- 澳门海关 ----
    "macau_enabled": True,         # 是否抓取澳门海关新闻
    "macau_url": MACAU_URL,        # 澳门海关新闻页（news_2.html = 執法行動）
    "macau_range_bytes": 600000,   # 只下载页面开头多少字节（全量约 9.6MB）
    "macau_tags": ["執法行動"],     # 只推送带这些分类标签的新闻（留空 = 不限制）
    "macau_keywords": [],          # 澳门可选的额外关键词过滤（留空 = 仅按标签）
    "macau_max_age_days": 7,       # 澳门：只保留最近 N 天发布的新闻
    "macau_max_items": 10,         # 澳门单次推送最多多少条
    # ---- 星岛日报 ----
    "stheadline_enabled": True,    # 是否抓取星岛日报
    "stheadline_sitemap": STHEADLINE_SITEMAP,   # 官方新闻 sitemap（约覆盖最近 3 天）
    "stheadline_max_items": 10,    # 星岛：单次推送最多多少条
    "stheadline_max_age_days": 3,  # 星岛：只取最近 N 天（sitemap 本身只有约 3 天）
    "stheadline_fetch_summary": True,   # 抓文章页 og:description 作为一句话摘要
    "stheadline_summary_limit": 30,     # 最多为多少篇候选文章抓摘要（控制耗时）
    "stheadline_customs_terms": ["海關", "海关"],   # 判定「海关相关」的主题词
    # ---- 百度新闻（内地海关查发，2026-11-07 新增）----
    "baidu_enabled": True,         # 是否抓取百度新闻
    # rtt=4 是「按时间排序」；这几个词的实测产出最好（后两个更贴近官方通报措辞）
    "baidu_queries": ["海关 查获", "海关 截获", "海关 缉私 查获", "海关 立案 走私"],
    "baidu_max_items": 10,         # 内地海关：单次推送最多多少条
    "baidu_max_age_days": 3,       # 只取最近 N 天
    "baidu_fetch_fulltext": True,  # 抓原文正文（实测多数站点在 runner 上可抓）
    "baidu_fulltext_chars": 3000,  # 单条正文上限
    "baidu_max_fetch_pages": 20,   # 最多打开多少篇原文来确认发布时间
    "baidu_fulltext_limit": 8,     # 兼容旧配置（现已由 baidu_max_fetch_pages 取代）
    # ---- 香港电台（RTHK）----
    "rthk_enabled": True,          # 是否抓取香港电台
    "rthk_search_enabled": True,   # 优先用官方全文搜索 API（全量检索，不受 RSS 20 条快照限制）
    "rthk_search_url": RTHK_SEARCH_URL,   # RTHK 搜索后端
    "rthk_search_limit": 100,      # 每个搜索词取回多少条（实测上限 100）
    "rthk_search_terms": ["海關"],  # 搜索词：只搜「海關」（留空 = 沿用上面的 keywords）
    "rthk_require_terms": ["檢獲", "截獲", "走私"],   # 文章必须含其中之一才收录（滤掉无关新闻）
    "rthk_urls": RTHK_URLS,        # 兜底：官方 RSS 列表（搜索 API 失败时回落）
    "rthk_max_age_days": 2,        # 香港电台：只保留最近 N 天发布的新闻
    "rthk_max_items": 10,          # 香港电台：单次推送最多多少条
    "rthk_snippet_chars": 500,     # 香港电台：正文截取多少字作为摘要
    # ---- 推送行为 ----
    "notify_when_empty": False,    # 本次没有新内容时是否也推送一条「今日无更新」
    "snippet_chars": 100,          # 每条摘要截取多少字
    # ---- 每日 markdown 存档 ----
    "archive_enabled": True,       # 是否把每次新抓到的内容按天写成 archive/YYYY-MM-DD.md
    "archive_dir": "archive",      # 存档目录（相对脚本所在目录；填绝对路径也可以）
    "archive_max_items": 0,        # 每个来源每天最多存档多少条（0 = 不限；推送只显示前 N 条，存档保留全部）
    "archive_snippet_chars": 300,  # 存档里每条摘要截取多少字（比推送长，方便日后回看）
    # ---- 正文全文 ----
    "fulltext_enabled": True,      # 是否抓取并保存正文全文（存档每条给「全文」，抓不到才退回「摘要」）
    "fulltext_chars": 2000,        # 每条全文最多保留多少字（0 = 不限，有多少存多少）
    "fulltext_fetch_limit": 20,    # 每个来源单次最多抓多少条详情页全文（控制耗时；澳门/星岛不耗额外请求）
    "push_fulltext": True,         # 推送里也带全文（有全文就不再给摘要）
    "push_fulltext_chars": 0,      # 推送里每条全文最多多少字（0 = 沿用 fulltext_chars）
    "push_max_bytes": 30000,       # 整条推送的 UTF-8 字节上限（0 = 不限）。Server酱 desp 上限 32KB，留余量
}

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def log(msg):
    """写入日志文件（UTF-8）。"""
    try:
        line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(msg)


def load_config():
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        log("首次运行：已生成配置文件 %s，请填写推送渠道后重试" % CONFIG_PATH)
        sys.exit(0)
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:   # utf-8-sig 兼容记事本保存的 BOM
        cfg = json.load(f)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    # 云端/CI 环境可用环境变量覆盖敏感配置（如 GitHub Actions Secrets），
    # 这样密钥不必写进仓库；本地运行时环境变量不存在，行为不变。
    for key, env_name in (
        ("serverchan_sendkey", "SERVERCHAN_SENDKEY"),
        ("pushplus_token", "PUSHPLUS_TOKEN"),
        ("pushplus_topic", "PUSHPLUS_TOPIC"),
        ("wecom_webhook", "WECOM_WEBHOOK"),
    ):
        val = os.environ.get(env_name)
        if val and val.strip():
            merged[key] = val.strip()
    return merged


def load_seen():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8-sig") as f:
                return set(json.load(f))
        except Exception:
            pass
    return set()


def save_seen(seen):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def acquire_lock(stale_minutes=30):
    """创建锁文件防止并发运行（如开机后两个补跑任务同时触发）。

    用 O_EXCL 原子创建；若锁文件已存在且超过 stale_minutes 未更新
    （说明持有进程已崩溃），则接管。返回 True 表示获得锁。
    """
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("utf-8"))
        os.close(fd)
        return True
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(LOCK_PATH)
        except OSError:
            age = 0
        if age > stale_minutes * 60:
            log("检测到过期锁文件（>%d 分钟），接管运行" % stale_minutes)
            try:
                os.remove(LOCK_PATH)
            except OSError:
                pass
            return acquire_lock(stale_minutes)
        log("检测到另一个实例正在运行，本次跳过（锁文件 %s）" % LOCK_PATH)
        return False


def release_lock():
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def fetch_page(url, max_tries=4, timeout=60):
    """抓取页面（urllib），带重试。"""
    ctx = ssl.create_default_context()
    last_err = None
    for attempt in range(1, max_tries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            )
            resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
            return resp.read().decode("utf-8", "replace")
        except Exception as e:
            last_err = e
            log("  香港抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, e))
            time.sleep(5 * attempt)
    raise RuntimeError("多次抓取失败: %s" % last_err)


def fetch_macau(url, max_tries=3, timeout=60, range_bytes=MACAU_RANGE_BYTES):
    """抓取澳门海关页面（原始 TLS socket + HTTP Range，带重试）。

    澳门网站响应慢且体积大（约 9.6MB 全量新闻内联页），
    urllib 在该站上易超时，故用原生 socket + TLS 实现；
    新闻按最新在前排列，用 Range 只取开头部分即可覆盖最近数周。
    """
    ctx = ssl.create_default_context()
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    path = parsed.path or "/"
    last_err = None
    for attempt in range(1, max_tries + 1):
        try:
            sock = socket.create_connection((host, 443), timeout=timeout)
            tls = ctx.wrap_socket(sock, server_hostname=host)
            tls.settimeout(timeout)
            req = (
                "GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)\r\n"
                "Accept: text/html\r\nRange: bytes=0-%d\r\nConnection: close\r\n\r\n"
                % (path, host, range_bytes)
            )
            tls.sendall(req.encode("utf-8"))
            buf = b""
            while True:
                try:
                    chunk = tls.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
            tls.close()
            idx = buf.find(b"\r\n\r\n")
            body = buf[idx + 4:] if idx >= 0 else buf
            text = body.decode("utf-8", "replace")
            if len(text) < 50000:
                raise RuntimeError("响应体过小 (%d 字节)" % len(text))
            return text
        except Exception as e:
            last_err = e
            log("  澳门抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, e))
            time.sleep(5 * attempt)
    raise RuntimeError("澳门多次抓取失败: %s" % last_err)


def clean_text(s):
    """去掉 HTML 标签、实体、零宽字符，压缩空白。"""
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", s)          # 去标签（<strong> 等）
    s = html.unescape(s)                    # 还原 &amp; &nbsp; 等
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_snippet(s, title):
    """清洗搜索摘要：去掉导航噪音（...| 網頁指南）和重复的标题前缀。"""
    if not s:
        return ""
    # 去掉开头省略号、竖线和「網頁指南」等导航文字
    s = re.sub(r"^\.{2,}", "", s)
    s = re.sub(r"^\s*\|?\s*網頁指南\s*", "", s)
    s = re.sub(r"^\s*\|", "", s).strip()
    # 摘要开头若重复标题（可能多次），去掉
    t = clean_text(title)
    while t and s.startswith(t):
        s = s[len(t):].lstrip(" .|，,。")
    return s.strip()


def hit_keywords(item, keywords):
    """标题或摘要是否命中任一关键词。"""
    hay = item["title"] + " " + item.get("snippet", "")
    return any(k in hay for k in keywords)


# ---------------------------------------------------------------------------
# 香港海关解析
# ---------------------------------------------------------------------------

def parse_results(page):
    """
    从 search.gov.hk HTML 中解析出结果列表。
    每条结果结构：
      <div class="item">
        <div class="title"><a id="waSearchResultTitleN" href="URL">...<span>标题</span>...</a></div>
        <p class="description"><span class="itemDetailsDescription">摘要</span></p>
        <div class="miscHolder"><span class="misc">大小</span><span class="misc">日期</span>...</div>
    """
    results = []
    # 按 <div class="item"> 切块
    blocks = re.split(r'<div class="item">', page)[1:]
    for block in blocks:
        m_url = re.search(r'<a[^>]+id="waSearchResultTitle\d+"[^>]+href="([^"]+)"', block)
        if not m_url:
            continue
        m_title = re.search(r'id="waSearchResultTitle\d+"[^>]*>(.*?)</a>', block, re.S)
        m_desc = re.search(r'<span class="itemDetailsDescription"[^>]*>(.*?)</span>', block, re.S)
        m_date = re.search(r'<span class="misc">(\d{4}-\d{2}-\d{2})</span>', block)
        title = clean_text(m_title.group(1)) if m_title else ""
        desc = clean_snippet(clean_text(m_desc.group(1)) if m_desc else "", title)
        date = m_date.group(1) if m_date else ""
        results.append(
            {"url": m_url.group(1), "title": title, "snippet": desc, "date": date}
        )
    return results


def collect_hk(cfg, seen):
    """抓取、过滤、去重香港海关新闻，返回新内容列表。"""
    url = SEARCH_URL.format(num=cfg.get("num_results", 30))
    page = fetch_page(url)
    results = parse_results(page)
    log("香港: 抓取到 %d 条结果" % len(results))

    keywords = cfg.get("keywords") or DEFAULT_CONFIG["keywords"]
    filtered = [r for r in results if hit_keywords(r, keywords)]
    log("香港: 命中关键词 %d 条" % len(filtered))

    max_age = cfg.get("max_age_days", 2)
    today = datetime.now().date()
    cutoff = today - timedelta(days=max_age)
    dated = []
    for r in filtered:
        try:
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except ValueError:
            d = None
        if d is None or d >= cutoff:
            r["_date_obj"] = d or today
            dated.append(r)
    log("香港: 最近 %d 天内 %d 条" % (max_age, len(dated)))

    dated.sort(key=lambda r: r["_date_obj"], reverse=True)
    new_items = [r for r in dated if r["url"] not in seen]
    log("香港: 未推送过的新内容 %d 条" % len(new_items))
    attach_fulltext(cfg, new_items, "hk")
    return new_items


# ---------------------------------------------------------------------------
# 澳门海关解析
# ---------------------------------------------------------------------------

def parse_macau_date(s):
    """解析 '2026年08月20日' -> date"""
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日", s or "")
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        except ValueError:
            return None
    return None


def parse_macau(page):
    """
    解析澳门海关新闻页内嵌的 JS 数据数组（let arr = [...]）。
    每条新闻对象结构：
      {
        title:`标题`,
        url:`/cn/news_details/article/xxx.html`,
        href:`#`,
        body:`<html>...`.replace(/<[^>]*>/g, ''),
        date:`2026年08月20日`,
        tags:[{name:`執法行動`,...}, ...],
      }
    """
    m_start = re.search(r"let arr = \[", page)
    if not m_start:
        return []
    # 页面可能只下载了开头部分（Range 请求），不要求找到数组结尾
    arr_text = page[m_start.end():]

    # 锚点定位每条新闻（title + url，字段有界，正则安全）
    # 只解析开头最多 MAX 条（新闻按最新在前排列，覆盖最近数月足够）
    MAX_ANCHORS = 500
    anchors = list(
        re.finditer(r"title:`([^`]*)`,\s*url:`([^`]*)`", arr_text)
    )[:MAX_ANCHORS]
    RX_DATE = re.compile(r"date:`([^`]*)`")
    RX_BODY = re.compile(r"body:`(.*?)`\.replace", re.S)

    results = []
    for i, m in enumerate(anchors):
        start = m.start()
        end = anchors[i + 1].start() if i + 1 < len(anchors) else len(arr_text)
        block = arr_text[start:end]
        title, url = m.groups()
        md = RX_DATE.search(block)
        mb = RX_BODY.search(block)
        tags = re.findall(r"name:`([^`]*)`", block)
        body_clean = clean_text(mb.group(1)) if mb else ""
        full_url = url if url.startswith("http") else ("https://www.customs.gov.mo" + url)
        results.append(
            {
                "url": full_url,
                "title": clean_text(title),
                "snippet": body_clean,
                "date": md.group(1) if md else "",
                "tags": tags,
            }
        )
    return results


def collect_macau(cfg, seen):
    """抓取、过滤、去重澳门海关新闻，返回新内容列表。"""
    page = fetch_macau(
        cfg.get("macau_url") or MACAU_URL,
        range_bytes=cfg.get("macau_range_bytes", MACAU_RANGE_BYTES),
    )
    items = parse_macau(page)
    log("澳门: 解析到 %d 条新闻（开头部分）" % len(items))

    tags = cfg.get("macau_tags") or []
    kws = cfg.get("macau_keywords") or []
    max_age = cfg.get("macau_max_age_days", 7)
    today = datetime.now().date()
    cutoff = today - timedelta(days=max_age)

    out = []
    for it in items:
        d = parse_macau_date(it["date"])
        it["_date_obj"] = d or today
        # 新闻按最新在前排列，遇到早于窗口的即可停止
        if d is not None and d < cutoff:
            break
        if tags and not any(t in it.get("tags", []) for t in tags):
            continue
        if kws and not hit_keywords(it, kws):
            continue
        if it["url"] not in seen:
            out.append(it)
    out.sort(key=lambda r: r["_date_obj"], reverse=True)
    log("澳门: 符合标签/日期且未推送过 %d 条" % len(out))
    attach_fulltext(cfg, out, "macau")
    return out


# ---------------------------------------------------------------------------
# 星岛日报解析
# ---------------------------------------------------------------------------

def encode_url(u):
    """把 URL 路径里的原始中文转成百分号编码（sitemap 中的链接是未编码的中文）。"""
    try:
        p = urllib.parse.urlsplit(u)
        return urllib.parse.urlunsplit(
            (p.scheme, p.netloc, urllib.parse.quote(p.path, safe="/%"), p.query, p.fragment)
        )
    except Exception:
        return u


def parse_stheadline_sitemap(xml):
    """解析星岛新闻 sitemap，返回 [{url, title, date, tags}]。"""
    out = []
    for block in re.findall(r"<url>(.*?)</url>", xml, re.S):
        loc = re.search(r"<loc>(.*?)</loc>", block, re.S)
        title = re.search(r"<news:title><!\[CDATA\[(.*?)\]\]></news:title>", block, re.S)
        pub = re.search(r"<news:publication_date>(.*?)</news:publication_date>", block, re.S)
        kw = re.search(r"<news:keywords><!\[CDATA\[(.*?)\]\]></news:keywords>", block, re.S)
        if not (loc and title):
            continue
        date = (pub.group(1).strip()[:10] if pub else "")
        out.append(
            {
                "url": loc.group(1).strip(),
                "title": clean_text(title.group(1)),
                "date": date,
                "tags": clean_text(kw.group(1)) if kw else "",
            }
        )
    return out


def fetch_article_detail(url, timeout=20):
    """抓星岛文章页，返回 (一句话摘要, 正文全文)；失败返回 ("", "")，不影响主流程。

    摘要取 og:description（拿不到再用 <meta name="description">）；
    全文取 JSON-LD 的 articleBody —— 星岛可见的 .content-body 容器只有导语，
    完整正文放在 <script type="application/ld+json"> 的结构化数据里。
    """
    try:
        req = urllib.request.Request(
            encode_url(url),
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept-Language": "zh-HK,zh;q=0.9",
            },
        )
        ctx = ssl.create_default_context()
        r = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        page = r.read().decode("utf-8", "replace")
        m = re.search(r'<meta property="og:description" content="(.*?)"', page, re.S)
        if not m:
            m = re.search(r'<meta name="description" content="(.*?)"', page, re.S)
        summary = clean_text(m.group(1)) if m else ""
        return summary, extract_stheadline_body(page)
    except Exception as e:
        log("  星岛文章页抓取失败（%s）: %s" % (url[-40:], e))
        return "", ""


def fetch_article_summary(url, timeout=20):
    """兼容旧调用：只取一句话摘要。"""
    return fetch_article_detail(url, timeout=timeout)[0]


def collect_stheadline(cfg, seen):
    """抓取星岛日报 sitemap，按「海关主题 + 共用关键词」过滤，返回新内容列表。"""
    sitemap_url = cfg.get("stheadline_sitemap") or STHEADLINE_SITEMAP
    xml = fetch_page(sitemap_url, max_tries=3)
    entries = parse_stheadline_sitemap(xml)
    log("星岛: sitemap 解析到 %d 条文章" % len(entries))

    terms = cfg.get("stheadline_customs_terms") or ["海關", "海关"]
    keywords = cfg.get("keywords") or DEFAULT_CONFIG["keywords"]
    max_age = cfg.get("stheadline_max_age_days", 3)
    today = datetime.now().date()
    cutoff = today - timedelta(days=max_age)

    # 1) 主题范围：标题或标签里提到海关（sitemap 是全部新闻，必须先限定主题）
    candidates = []
    for e in entries:
        hay = e["title"] + " " + e.get("tags", "")
        if not any(t in hay for t in terms):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except ValueError:
            d = None
        if d is not None and d < cutoff:
            continue
        if e["url"] in seen:
            continue
        e["_date_obj"] = d or today
        candidates.append(e)
    log("星岛: 主题为海关且在 %d 天内、未推送过 %d 条" % (max_age, len(candidates)))

    # 2) 标题已命中共用关键词的优先（先抓它们的摘要），再按时间倒序
    def title_hit(e):
        return any(k in e["title"] for k in keywords)

    candidates.sort(key=lambda e: (not title_hit(e), -e["_date_obj"].toordinal()))

    # 3) 抓摘要 + 正文全文（数量有上限，控制耗时），再按「标题 + 摘要」判定关键词
    fetch_summary = cfg.get("stheadline_fetch_summary", True)
    summary_limit = cfg.get("stheadline_summary_limit", 30)
    picked = []
    for i, e in enumerate(candidates):
        if not fetch_summary:
            e["snippet"] = e.get("tags", "")
        elif i < summary_limit:
            # 同一份页面同时取出摘要与全文，不额外增加请求
            e["snippet"], e["_fulltext"] = fetch_article_detail(e["url"])
        else:
            e["snippet"] = ""
        if hit_keywords(e, keywords):
            picked.append(e)

    picked.sort(key=lambda r: r["_date_obj"], reverse=True)
    log("星岛: 命中共用关键词 %d 条" % len(picked))
    attach_fulltext(cfg, picked, "stheadline")
    return picked


# ---------------------------------------------------------------------------
# 香港电台（RTHK）官方 RSS
# ---------------------------------------------------------------------------

def unwrap_cdata(s):
    """去掉 CDATA 包裹并去空白。"""
    s = (s or "").strip()
    m = re.match(r"^<!\[CDATA\[(.*?)\]\]>$", s, re.S)
    return m.group(1).strip() if m else s


def parse_rthk_date(s):
    """RSS 的 pubDate → 'YYYY-MM-DD'（香港时间）。解析不了返回空串。"""
    s = (s or "").strip()
    if not s:
        return ""
    # 常见形式：Fri, 02 Oct 2026 12:35:15 +0800
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=HK_TZ)
            return dt.astimezone(HK_TZ).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        pass
    # 兜底：任何含 2026-10-02 / 2026/10/2 的写法
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return ""


def parse_rthk_rss(xml):
    """解析 RTHK 官方 RSS，返回 [{url, title, snippet, date}]。

    官方 feed 的行内没有 <link>，文章地址放在 <guid> 里（与 RSSHub 的实现一致），
    所以优先取 guid；正文全文在 <description> 里。
    """
    out = []
    for block in re.findall(r"<item[ >](.*?)</item>", xml, re.S):
        m_title = re.search(r"<title>(.*?)</title>", block, re.S)
        m_url = re.search(r"<guid[^>]*>(.*?)</guid>", block, re.S) or \
            re.search(r"<link>(.*?)</link>", block, re.S)
        if not (m_title and m_url):
            continue
        title = clean_text(unwrap_cdata(m_title.group(1)))
        m_desc = re.search(r"<description>(.*?)</description>", block, re.S)
        snippet = clean_snippet(
            clean_text(unwrap_cdata(m_desc.group(1))) if m_desc else "", title
        )
        snippet = re.sub(r"\s*編輯：\S+\s*$", "", snippet)   # 去掉「編輯：xxx」尾注
        m_pub = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
        out.append(
            {
                "url": unwrap_cdata(m_url.group(1)),
                "title": title,
                "snippet": snippet,
                "date": parse_rthk_date(unwrap_cdata(m_pub.group(1))) if m_pub else "",
            }
        )
    return out


def collect_rthk(cfg, seen):
    """抓取香港电台官方 RSS，按共用关键词过滤，返回新内容列表。"""
    urls = cfg.get("rthk_urls") or RTHK_URLS
    keywords = cfg.get("keywords") or DEFAULT_CONFIG["keywords"]
    max_age = cfg.get("rthk_max_age_days", 2)
    snip_chars = cfg.get("rthk_snippet_chars", 500)
    cutoff = datetime.now().date() - timedelta(days=max_age)

    entries = []
    feeds_ok = 0
    for url in urls:
        try:
            xml = fetch_page(url, max_tries=3)
            items = parse_rthk_rss(xml)
            feeds_ok += 1
            log("香港电台: %s 解析到 %d 条" % (url.rsplit("/", 1)[-1], len(items)))
            entries.extend(items)
        except Exception as e:
            log("香港电台: %s 抓取失败: %s" % (url, e))
    if not feeds_ok:
        raise RuntimeError("全部 RSS 均抓取失败")

    # 同一条新闻可能同时出现在多个频道，先按链接去重（保留先出现的）
    uniq = {}
    for e in entries:
        uniq.setdefault(e["url"], e)
    entries = list(uniq.values())
    log("香港电台: 合计 %d 条（按链接去重后）" % len(entries))

    filtered = []
    for e in entries:
        e["_fulltext"] = e["snippet"]        # RSS <description> 即正文全文，先存下（下一行会截断）
        e["snippet"] = e["snippet"][:snip_chars]
        if not hit_keywords(e, keywords):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except ValueError:
            d = None
        if d is not None and d < cutoff:
            continue
        e["_date_obj"] = d or datetime.now().date()
        filtered.append(e)
    log("香港电台: 命中关键词 %d 条" % len(filtered))

    filtered.sort(key=lambda r: r["_date_obj"], reverse=True)
    new_items = [r for r in filtered if r["url"] not in seen]
    log("香港电台: 未推送过的新内容 %d 条" % len(new_items))
    attach_fulltext(cfg, new_items, "rthk")
    return new_items


def parse_rthk_api_date(s):
    """搜索 API 的 date（如 '2026-10-02T13:35:00Z'）→ 'YYYY-MM-DD'。解析不了返回空串。"""
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", (s or "").strip())
    if not m:
        return ""
    return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_rthk_search_json(body):
    """解析 RTHK 搜索 API 的 JSON，返回 [{url, title, snippet, date, media_type}]。

    响应结构：
        {"count":N,"limit":M,"start":K,"next":"/search/page?...",
         "result":[{"title":..,"url":..,"date":..,"body":[..],"media_type":..}, ...]}
    标题含 <span class="highlight"> 高亮标签，需清洗；尾部 " - RTHK" 后缀也去掉。
    """
    try:
        data = json.loads(body)
    except ValueError:
        return []
    out = []
    for it in data.get("result") or []:
        url = (it.get("url") or "").strip()
        if not url:
            continue
        title = clean_text(re.sub(r"<[^>]+>", "", it.get("title") or ""))
        title = re.sub(r"\s*-\s*RTHK\s*$", "", title).strip()
        bodies = it.get("body") or []
        raw_snip = " ".join([b for b in bodies if isinstance(b, str)])
        snippet = clean_snippet(clean_text(raw_snip), title)
        out.append(
            {
                "url": url,
                "title": title,
                "snippet": snippet,
                "date": parse_rthk_api_date(it.get("date")),
                "media_type": (it.get("media_type") or "").lower(),
            }
        )
    return out


def collect_rthk_search(cfg, seen):
    """用 RTHK 官方全文搜索 API 抓取（全量检索，不受 RSS 20 条快照限制）。

    对每个搜索词请求一次 API（默认只搜「海關」）。
    过滤链：只要新闻站文章页 → 有可解析日期且在 N 天内 →
            文章必须含 檢獲/截獲/走私 之一（滤掉拘捕、车祸等无关新闻）→ seen 去重。
    """
    base_url = cfg.get("rthk_search_url") or RTHK_SEARCH_URL
    terms = cfg.get("rthk_search_terms") or cfg.get("keywords") or DEFAULT_CONFIG["keywords"]
    require_terms = cfg.get("rthk_require_terms") or DEFAULT_CONFIG["rthk_require_terms"]
    try:
        limit = int(cfg.get("rthk_search_limit", 100) or 100)
    except (TypeError, ValueError):
        limit = 100
    max_age = cfg.get("rthk_max_age_days", 2)
    snip_chars = cfg.get("rthk_snippet_chars", 500)
    cutoff = datetime.now().date() - timedelta(days=max_age)

    entries = []
    ok = 0
    for term in terms:
        url = "%s?%s" % (
            base_url,
            urllib.parse.urlencode({"query": term, "limit": str(limit), "lang": "tc"}),
        )
        try:
            body = fetch_page(url, max_tries=3, timeout=30)
            items = parse_rthk_search_json(body)
            ok += 1
            log("香港电台(搜索): %s 返回 %d 条" % (term, len(items)))
            entries.extend(items)
        except Exception as e:
            log("香港电台(搜索): %s 请求失败: %s" % (term, e))
        time.sleep(0.5)
    if not ok:
        raise RuntimeError("搜索 API 全部请求失败")

    # 多个搜索词会命中同一篇，先按链接去重
    uniq = {}
    for e in entries:
        uniq.setdefault(e["url"], e)
    entries = list(uniq.values())
    log("香港电台(搜索): 合计 %d 条（按链接去重后）" % len(entries))

    filtered = []
    for e in entries:
        # 只要新闻站的文章页，排除电视/电台节目页与「新闻重温」等归档页
        if "news.rthk.hk" not in e["url"] or "/k2/" not in e["url"]:
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < cutoff:
            continue
        e["_fulltext"] = e["snippet"]        # 搜索 API 的 body 即正文全文，先存下（下一行会截断）
        e["snippet"] = e["snippet"][:snip_chars]
        hay = e["title"] + " " + e.get("snippet", "")
        if not any(t in hay for t in require_terms):
            continue
        e["_date_obj"] = d
        filtered.append(e)
    log("香港电台(搜索): 含「%s」且在 %d 天内 %d 条" % ("/".join(require_terms), max_age, len(filtered)))

    filtered.sort(key=lambda r: r["_date_obj"], reverse=True)
    new_items = [r for r in filtered if r["url"] not in seen]
    log("香港电台(搜索): 未推送过的新内容 %d 条" % len(new_items))
    attach_fulltext(cfg, new_items, "rthk")
    return new_items


def collect_rthk_all(cfg, seen):
    """RTHK 采集入口：优先官方全文搜索 API，失败则回落官方 RSS（快照）。"""
    if cfg.get("rthk_search_enabled", True):
        try:
            return collect_rthk_search(cfg, seen)
        except Exception as e:
            log("香港电台: 搜索 API 失败（%s），回落到官方 RSS" % e)
    return collect_rthk(cfg, seen)


# ---------------------------------------------------------------------------
# 百度新闻（内地海关查发）—— 2026-11-07 新增，跟星岛日报同级
# ---------------------------------------------------------------------------

BAIDU_NAV_NOISE = ("百度一下", "百度首页", "登录", "搜索", "复制", "查看更多",
                   "相关搜索", "展开全文", "百度新闻")

# 百度对 UA/Referer 很敏感：fetch_page 用的是极简 UA，实测返回的页面里
# 一条 h3 结果都没有（解析到 0 条）。必须用完整浏览器头 + Referer。
BAIDU_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")


def fetch_baidu_page(url, timeout=30, tries=2):
    """抓百度搜索页/原文页：完整浏览器头 + Referer，带一次退避重试。"""
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, headers={
            "User-Agent": BAIDU_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://www.baidu.com/",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            for enc in ("utf-8", "gb18030"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", "ignore")
        except Exception as e:
            last = e
            if attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
    raise last


def strip_baidu_nav(text):
    """去掉百度转码页开头的导航噪声。

    实测每篇开头都会带「百度一下百度首页登录搜索复制」这一串，
    不清掉会直接污染存档里的正文。
    """
    t = (text or "").strip()
    # 有些站点（如环球网）正文开头是「4Tulpx6flv6 china.huanqiu.comarticle…」这类
    # 无意义 ID/域名，直接切到第一个中文字符（只在开头一小段全是非中文时才切）
    m = re.search(r"[\u4e00-\u9fff]", t)
    if m and 0 < m.start() <= 60:
        t = t[m.start():]
    changed = True
    while changed:
        changed = False
        for n in BAIDU_NAV_NOISE:
            if t.startswith(n):
                t = t[len(n):].lstrip("：:·|,， -")
                changed = True
    return t.strip()


def parse_baidu_news(page):
    """解析百度新闻结果页：返回 [{title, url, timetext}]（rtt=4 已按时间排序）。"""
    out, seen_title = [], set()
    for m in re.finditer(r"<h3[^>]*>(.*?)</h3>", page, re.S):
        a = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', m.group(1), re.S)
        if not a:
            continue
        href = a.group(1)
        title = clean_text(re.sub(r"<[^>]+>", "", a.group(2)))
        if not title or title in seen_title:
            continue
        seen_title.add(title)
        tail = page[m.end():m.end() + 600]
        tm = re.search(r"(今天|昨天|\d+\s*(?:分钟|小时|天)前|\d{2}:\d{2}"
                       r"|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日)", tail)
        out.append({"title": title, "url": href,
                    "timetext": tm.group(1) if tm else ""})
    return out


def baidu_text_to_date(t):
    """把百度结果里的相对时间（今天/昨天/3天前/10月30日…）转成 date。"""
    today = datetime.now().date()
    if not t:
        return None
    if "今天" in t:
        return today
    if "昨天" in t:
        return today - timedelta(days=1)
    m = re.match(r"(\d+)\s*天前", t)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日", t)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        except ValueError:
            return None
    m = re.match(r"(\d{1,2})月(\d{1,2})日", t)
    if m:
        try:
            return datetime(today.year, int(m.group(1)), int(m.group(2))).date()
        except ValueError:
            return None
    return None


def baidu_page_date(page, url):
    """从原文页面或 URL 里取发布日期，取不到返回 None。"""
    pats = [
        r'property="article:published_time"[^>]*content="([^"]+)"',
        r'content="([^"]+)"[^>]*property="article:published_time"',
        r'name="publishdate"[^>]*content="([^"]+)"',
        r'name="pubdate"[^>]*content="([^"]+)"',
        r'"datePublished"\s*:\s*"([^"]+)"',
    ]
    for p in pats:
        m = re.search(p, page or "", re.I)
        if m:
            d = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", m.group(1))
            if d:
                try:
                    return datetime(int(d.group(1)), int(d.group(2)),
                                    int(d.group(3))).date()
                except ValueError:
                    pass
    d = re.search(r"/(20\d{2})[-/]?(\d{1,2})[-/]?(\d{1,2})/", url or "")
    if d:
        try:
            return datetime(int(d.group(1)), int(d.group(2)), int(d.group(3))).date()
        except ValueError:
            pass
    # 兜底：从页面开头的可见文字里找日期（百家号等页面没有 meta 日期，
    # 但正文开头/信息栏里会写「2026-11-07 12:30」或「2026年11月7日」）
    head = re.sub(r"<[^>]+>", " ", page or "")[:3000]
    today = datetime.now().date()
    for m in re.finditer(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", head):
        try:
            got = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        except ValueError:
            continue
        if today - timedelta(days=400) <= got <= today:
            return got
    return None


def fetch_baidu_fulltext(item, cfg):
    """抓百度条目原文正文；失败就保留摘要（不抛异常）。"""
    url = item.get("url")
    if not url:
        return item
    try:
        page = fetch_baidu_page(url, timeout=25)
    except Exception as e:
        log("百度: 原文抓取失败 %s: %s" % (url[:60], e))
        return item
    d = baidu_page_date(page, url)
    if d:
        item["date"] = d.isoformat()
        item["_date_obj"] = d
    body = strip_baidu_nav(extract_article_body(page, min_chars=120))
    limit = int(cfg.get("baidu_fulltext_chars", 3000) or 0)
    if body and len(body) >= 120:
        if limit and len(body) > limit:
            body = body[:limit].rstrip() + "…"
        item["fulltext"] = body
    return item


def collect_baidu(cfg, seen):
    """百度新闻搜索（按时间排序）→ 内地海关查发条目，尽量带全文。"""
    queries = cfg.get("baidu_queries") or ["海关 查获"]
    max_age = int(cfg.get("baidu_max_age_days", 3) or 3)
    max_items = int(cfg.get("baidu_max_items", 10) or 10)
    keywords = cfg.get("keywords") or DEFAULT_CONFIG["keywords"]
    today = datetime.now().date()
    cutoff = today - timedelta(days=max_age)

    cands, urls = [], set()
    for q in queries:
        url = BAIDU_NEWS_URL % urllib.parse.quote_plus(q)
        try:
            page = fetch_baidu_page(url, timeout=30)
        except Exception as e:
            log("百度: 查询「%s」失败: %s" % (q, e))
            continue
        got = parse_baidu_news(page)
        log("百度: 「%s」解析到 %d 条" % (q, len(got)))
        for g in got:
            u = g["url"]
            if u in seen or u in urls:
                continue
            if not hit_keywords({"title": g["title"]}, keywords):
                continue
            urls.add(u)
            cands.append({"url": u, "title": g["title"],
                          "timetext": g.get("timetext") or ""})
    log("百度: 命中关键词、未推送过 %d 条" % len(cands))

    # ---- 逐条抓页拿「真实发布日期」 ----
    # ⚠️ 2026-11-07 修：早先版本拿不到日期就默认按「今天」，
    # 结果 4 月的旧闻也被标成当天。现在**日期必须能确认**，确认不了就丢弃。
    limit_fetch = int(cfg.get("baidu_max_fetch_pages", 20) or 20)
    fulltext_chars = int(cfg.get("baidu_fulltext_chars", 3000) or 0)
    want_ft = bool(cfg.get("baidu_fetch_fulltext", True))
    verified, undated = [], 0
    for c in cands[:limit_fetch]:
        try:
            page = fetch_baidu_page(c["url"], timeout=25)
        except Exception as e:
            log("百度: 原文抓取失败 %s: %s" % (c["url"][:60], e))
            continue
        d = baidu_page_date(page, c["url"]) or baidu_text_to_date(c.get("timetext"))
        if d is None:
            undated += 1
            continue
        if d < cutoff:
            continue
        c["date"] = d.isoformat()
        c["_date_obj"] = d
        c["tags"] = "内地海关"
        c["snippet"] = ""
        if want_ft:
            body = strip_baidu_nav(extract_article_body(page, min_chars=120))
            if body and len(body) >= 120:
                if fulltext_chars and len(body) > fulltext_chars:
                    body = body[:fulltext_chars].rstrip() + "…"
                c["fulltext"] = body
        verified.append(c)

    if undated:
        log("百度: %d 条无法确认发布日期，已丢弃（避免旧闻混进当日）" % undated)
    log("百度: 在 %d 天内、日期可确认 %d 条" % (max_age, len(verified)))

    # ---- 优先当日；当日没有才退回最近 N 天 ----
    today_items = [x for x in verified if x["_date_obj"] == today]
    verified.sort(key=lambda x: x["_date_obj"], reverse=True)
    if today_items:
        picked = today_items[:max_items]
        log("百度: 当日 %d 条 → 入选 %d 条" % (len(today_items), len(picked)))
    else:
        picked = verified[:max_items]
        log("百度: 当日 0 条，退回近 %d 天 → 入选 %d 条" % (max_age, len(picked)))
    n_ft = sum(1 for it in picked if it.get("fulltext"))
    log("百度: 入选带全文 %d 条" % n_ft)
    return picked


# ---------------------------------------------------------------------------
# 正文全文提取
# ---------------------------------------------------------------------------

def extract_hk_body(page):
    """香港政府新闻公报正文：<span id="pressrelease">…</span>。

    用标签配对取，避免正文里嵌套 <span> 时被非贪婪匹配截断。
    """
    m = re.search(r'<(?P<tag>span)\b[^>]*id="pressrelease"[^>]*>', page, re.I)
    if not m:
        return ""
    return clean_text(re.sub(r"<br\s*/?>", " ", extract_balanced(page, m), flags=re.I))


def extract_jsonld_body(page):
    """从 JSON-LD 结构化数据里取 articleBody。

    ⚠️ 不少站（含星岛）这里放的是**导语/摘要**而非全文，所以只当兜底用。
    """
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                         page, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                body = d.get("articleBody")
                if isinstance(body, str) and body.strip():
                    return clean_text(body)
                stack.extend(list(d.values()))
            elif isinstance(d, list):
                stack.extend(d)
    return ""


def extract_balanced(page, m):
    """从某个起始标签开始，按同名标签配对取到对应的结束标签。

    必须做标签配对，不能用非贪婪 `(.*?)</div>`：正文容器里常有嵌套 div，
    非贪婪会在第一个 `</div>` 就截断 —— 星岛正文曾因此被从 1067 字砍到 272 字。
    """
    tag = m.group("tag")
    start = pos = m.end()
    depth = 1
    pat = re.compile(r"<(/?)%s\b[^>]*>" % tag, re.I)
    while True:
        mm = pat.search(page, pos)
        if not mm:
            return page[start:]
        if mm.group(1) == "/":
            depth -= 1
            if depth == 0:
                return page[start:mm.start()]
        else:
            depth += 1
        pos = mm.end()


def extract_div_body(page, class_name):
    """取 <div class="…class_name…"> 的正文（标签配对，可处理嵌套 div）。"""
    m = re.search(r'<(?P<tag>div)\b[^>]*class="[^"]*\b%s\b[^"]*"[^>]*>'
                  % re.escape(class_name), page, re.I)
    if not m:
        return ""
    return clean_text(re.sub(r"<br\s*/?>", " ", extract_balanced(page, m), flags=re.I))


def extract_tag_body(page, tag):
    """取最外层 <tag>…</tag> 的正文（标签配对）。"""
    m = re.search(r"<(?P<tag>%s)\b[^>]*>" % tag, page, re.I)
    if not m:
        return ""
    return clean_text(re.sub(r"<br\s*/?>", " ", extract_balanced(page, m), flags=re.I))


def extract_p_body(page, min_para=15):
    """汇总所有像正文的 <p> 段落。"""
    paras = []
    for x in re.findall(r"<p\b[^>]*>(.*?)</p>", page, re.S | re.I):
        t = clean_text(x)
        if len(t) >= min_para:
            paras.append(t)
    return " ".join(paras)


# 常见新闻正文容器 class（按优先级尝试）
BODY_CONTAINER_CLASSES = (
    "itemFullText", "article-content", "articleContent", "articleBody",
    "content-body", "post-content", "detailBody", "news-content",
)


def extract_article_body(page, min_chars=200):
    """通用新闻正文抽取：正文容器（标签配对）→ <article> → <p> 汇总 → JSON-LD 兜底。

    顺序有意如此：JSON-LD 的 articleBody 在不少站只是导语，放最后。
    每级都要求「够长才采用」，避免把导航栏/页脚当成正文。
    """
    for cls in BODY_CONTAINER_CLASSES:
        t = extract_div_body(page, cls)
        if len(t) >= min_chars:
            return t
    t = extract_tag_body(page, "article")
    if len(t) >= min_chars:
        return t
    t = extract_p_body(page)
    if len(t) >= min_chars:
        return t
    return extract_jsonld_body(page)


def extract_stheadline_body(page):
    """星岛日报正文。

    ⚠️ 实测（2026-10-16）：星岛 JSON-LD 的 articleBody **只是导语**（约 270 字），
    真正全文在可见容器 `.content-body` / `<article>` 里（约 1000+ 字）。
    因此这里**优先 DOM**，JSON-LD 仅作最后兜底。
    （早期版本反过来优先 JSON-LD，导致推送/存档里只有 270 字的导语。）
    """
    for cls in ("content-body", "article-body"):
        t = extract_div_body(page, cls)
        if len(t) >= 200:
            return t
    t = extract_tag_body(page, "article")
    if len(t) >= 200:
        return t
    t = extract_p_body(page)
    if len(t) >= 200:
        return t
    return extract_jsonld_body(page)


def fetch_hk_fulltext(url):
    """抓香港政府新闻公报详情页并取正文；失败返回空串（不影响主流程）。"""
    if not url:
        return ""
    return extract_hk_body(fetch_page(url, max_tries=2, timeout=30))


def fetch_rthk_fulltext(url):
    """抓 RTHK 新闻文章页取正文；失败返回空串。

    RTHK 搜索 API / RSS 给的 body 本身是**截断摘要**（常以 … 结尾），
    所以必须再抓一次文章页才能拿到真正的全文。
    """
    if not url:
        return ""
    try:
        page = fetch_baidu_page(url, timeout=30)
    except Exception as e:
        log("  RTHK 文章页抓取失败（%s）: %s" % (url[-40:], e))
        return ""
    return extract_article_body(page)


def attach_fulltext(cfg, items, source):
    """给条目补上 item["fulltext"]（正文全文）。

    各来源的全文出处不同：
      · hk         —— 列表页只给搜索摘要，必须再抓一次详情页（info.gov.hk 政府新闻公报）
      · macau      —— 列表页内嵌 JS 的 body 字段本身就是全文，直接沿用（不额外请求）
      · rthk       —— RSS <description> / 搜索 API body 本身就是全文（采集函数已存入 _fulltext）
      · stheadline —— 抓文章页时已顺带取出 JSON-LD articleBody（采集函数已存入 _fulltext）

    设计原则：单条失败只丢该条的全文，绝不影响抓取、去重与推送。
    """
    if not items or not cfg.get("fulltext_enabled", True):
        return
    try:
        cap = int(cfg.get("fulltext_chars", 2000) or 0)
    except (TypeError, ValueError):
        cap = 2000
    try:
        limit = int(cfg.get("fulltext_fetch_limit", 20) or 0)
    except (TypeError, ValueError):
        limit = 20

    got = 0
    fetched = 0
    for it in items:
        try:
            body = ""
            if source == "hk":
                if limit and fetched >= limit:
                    continue
                fetched += 1
                body = fetch_hk_fulltext(it.get("url") or "")
                time.sleep(0.8)          # 政府站礼貌限速
            elif source == "macau":
                body = it.get("snippet") or ""
            elif source == "rthk":
                # 搜索 API / RSS 的 body 只是截断摘要 → 再抓文章页拿真全文；
                # 抓不到或没更长，就退回原来的摘要文本。
                body = it.get("_fulltext") or ""
                if it.get("url") and (not limit or fetched < limit):
                    fetched += 1
                    detail = fetch_rthk_fulltext(it["url"])
                    time.sleep(0.5)
                    if len(detail) > len(body) + 30:
                        body = detail
            else:                        # stheadline
                body = it.get("_fulltext") or ""
            if not body:
                continue
            if cap and len(body) > cap:
                body = body[:cap] + "…"
            it["fulltext"] = body
            got += 1
        except Exception as e:
            log("  全文抓取失败（%s %s）: %s" % (source, (it.get("url") or "")[-40:], e))
    log("全文：%s 取得 %d/%d 条" % (source, got, len(items)))


# ---------------------------------------------------------------------------
# 推送
# ---------------------------------------------------------------------------

def send_serverchan(sendkey, title, content):
    """Server酱 Turbo 版：POST https://sctapi.ftqq.com/{sendkey}.send"""
    if not sendkey:
        return False, "未配置 serverchan_sendkey"
    url = "https://sctapi.ftqq.com/%s.send" % sendkey
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "Mozilla/5.0"})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        body = resp.read().decode("utf-8", "replace")
        ok = '"code":0' in body or '"errno":0' in body or 'success' in body.lower()
        return ok, body[:200]
    except Exception as e:
        return False, str(e)


def send_pushplus(token, title, content, topic=""):
    """PushPlus：POST https://www.pushplus.plus/send

    带上 topic（群组编码）时为一对多推送：该群组内所有订阅者都会收到。
    """
    if not token:
        return False, "未配置 pushplus_token"
    url = "https://www.pushplus.plus/send"
    payload_dict = {"token": token, "title": title, "content": content, "template": "txt"}
    if topic:
        payload_dict["topic"] = topic
    payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        body = resp.read().decode("utf-8", "replace")
        ok = '"code":200' in body or '"success"' in body.lower()
        return ok, body[:200]
    except Exception as e:
        return False, str(e)


def split_for_wecom(content, limit=4000):
    """按行把内容切成若干段，每段 UTF-8 字节数不超过 limit。

    企业微信 markdown 消息单条上限 4096 字节，超长需分段发送。
    """
    chunks = []
    cur = ""
    for line in content.split("\n"):
        candidate = (cur + "\n" + line) if cur else line
        if len(candidate.encode("utf-8")) > limit and cur:
            chunks.append(cur)
            cur = line
        else:
            cur = candidate
    if cur:
        chunks.append(cur)
    return chunks or [content[:1000]]


def send_wecom(webhook, title, content):
    """企业微信群机器人：POST webhook，markdown 消息（超长自动分段）。

    仅适用于企业微信**内部群**；官方机器人无法发到含微信用户的外部群。
    """
    if not webhook:
        return False, "未配置 wecom_webhook"
    text = "### %s\n%s" % (title, content)
    chunks = split_for_wecom(text)
    ok_all = True
    infos = []
    for i, chunk in enumerate(chunks):
        payload = json.dumps(
            {"msgtype": "markdown", "markdown": {"content": chunk}}, ensure_ascii=False
        ).encode("utf-8")
        req = urllib.request.Request(
            webhook, data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            body = resp.read().decode("utf-8", "replace")
            ok = '"errcode":0' in body
            ok_all = ok_all and ok
            infos.append("第%d/%d段:%s" % (i + 1, len(chunks), "成功" if ok else body[:100]))
        except Exception as e:
            ok_all = False
            infos.append("第%d/%d段失败:%s" % (i + 1, len(chunks), e))
        if i < len(chunks) - 1:
            time.sleep(1)   # 机器人限频 20 条/分钟，分段之间稍作间隔
    return ok_all, "; ".join(infos)


def send_all(cfg, title, content):
    """按配置的渠道逐个推送，任一成功即返回 True。"""
    ok_any = False
    if cfg.get("serverchan_sendkey"):
        ok, info = send_serverchan(cfg["serverchan_sendkey"], title, content)
        log("Server酱 推送: %s（%s）" % ("成功" if ok else "失败", info))
        ok_any = ok_any or ok
    if cfg.get("pushplus_token"):
        topic = cfg.get("pushplus_topic") or ""
        ok, info = send_pushplus(cfg["pushplus_token"], title, content, topic)
        label = "PushPlus 群组推送(topic=%s)" % topic if topic else "PushPlus 推送"
        log("%s: %s（%s）" % (label, "成功" if ok else "失败", info))
        ok_any = ok_any or ok
    if cfg.get("wecom_webhook"):
        ok, info = send_wecom(cfg["wecom_webhook"], title, content)
        log("企业微信群机器人 推送: %s（%s）" % ("成功" if ok else "失败", info))
        ok_any = ok_any or ok
    return ok_any


# ---------------------------------------------------------------------------
# 每日 markdown 存档
# ---------------------------------------------------------------------------

def archive_dir_path(cfg):
    """返回存档目录的绝对路径。"""
    d = cfg.get("archive_dir") or ARCHIVE_DIR
    if not os.path.isabs(d):
        d = os.path.join(BASE_DIR, d)
    return d


def write_text_atomic(path, text):
    """先写临时文件再替换，避免中途失败留下半个文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def extract_urls(text):
    """从已有存档文本里提取全部 URL（用于同一天内去重）。"""
    urls = set()
    for m in re.finditer(r"https?://[^\s<>\"'|]+", text or ""):
        urls.add(m.group(0).rstrip(".,;:，。；）)】]》"))
    return urls


def format_tags(tags, limit=120):
    """把 tags（澳门是列表、星岛是字符串）整理成一行显示文本。"""
    if not tags:
        return ""
    if isinstance(tags, (list, tuple)):
        s = "、".join([str(t) for t in tags if t])
    else:
        s = str(tags)
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def format_archive_item(idx, it, snip_chars):
    """把一条新闻渲染成 markdown 片段。"""
    lines = ["### %d. %s" % (idx, (it.get("title") or "(无标题)").strip()), ""]
    meta = []
    if it.get("date"):
        meta.append("日期：%s" % it["date"])
    tags = format_tags(it.get("tags"))
    if tags:
        meta.append("标签：%s" % tags)
    if meta:
        lines.append("- " + " ｜ ".join(meta))
    # 存档里用百分号编码的链接（星岛的文章 URL 带中文，编码后在 markdown 里才能点开）
    lines.append("- 链接：<%s>" % encode_url(it["url"]))
    # 有全文就只给全文，不再重复摘要（摘要本来就是全文的截断版）
    ft = (it.get("fulltext") or "").strip()
    s = (it.get("snippet") or "").strip()
    if ft:
        lines.append("- 全文：%s" % ft)
    elif s:
        if snip_chars and len(s) > snip_chars:
            s = s[:snip_chars] + "…"
        lines.append("- 摘要：%s" % s)
    lines.append("")
    return "\n".join(lines)


def update_archive_index(dir_path):
    """扫描存档目录，重新生成 index.md 目录表。"""
    rows = []
    try:
        names = sorted(os.listdir(dir_path))
    except OSError:
        return
    for fn in names:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", fn)
        if not m:
            continue
        try:
            with open(os.path.join(dir_path, fn), "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        rows.append((m.group(1), text.count("\n### "), fn))
    rows.sort(reverse=True)
    lines = [
        "# 港澳海关查获信息 · 存档目录", "",
        "> 本文件由 hk_customs_monitor.py 自动维护，每次有新内容时刷新。",
        "> 每天一个文件，记录当天**新发现**的查获/检获类信息（同一天内按链接去重）。", "",
        "| 日期 | 条数 | 文件 |", "|---|---:|---|",
    ]
    for day, n, fn in rows:
        lines.append("| %s | %d | [%s](%s) |" % (day, n, fn, fn))
    lines.append("")
    if rows:
        lines.append("共 %d 天、%d 条记录。" % (len(rows), sum(n for _, n, _ in rows)))
    else:
        lines.append("暂无存档记录。")
    lines.append("")
    write_text_atomic(os.path.join(dir_path, ARCHIVE_INDEX), "\n".join(lines))


def write_archive(cfg, sections, now):
    """把本次新抓到的内容追加写入 archive/YYYY-MM-DD.md，返回实际写入条数。

    - 只记录**本次新发现**（未推送过）的条目，推送里被 max_items 截掉的部分也会完整保存；
    - 同一天内按链接去重，所以重复运行 / 推送失败后补跑不会写重；
    - 没有新内容时不动当天文件。
    """
    entries = [(name, items) for name, items in sections if items]
    if not entries:
        return 0

    dir_path = archive_dir_path(cfg)
    os.makedirs(dir_path, exist_ok=True)
    day = now.strftime("%Y-%m-%d")
    path = os.path.join(dir_path, day + ".md")

    old = ""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = ""

    known = extract_urls(old)
    max_items = int(cfg.get("archive_max_items") or 0)
    snip_chars = int(cfg.get("archive_snippet_chars") or 300)

    blocks = []
    written = 0
    for name, items in entries:
        picked = []
        for it in items:
            url = it.get("url") or ""
            if not url:
                continue
            # 原始 URL 与编码后的 URL 都算已知，避免重复写入
            link = encode_url(url)
            if url in known or link in known:
                continue
            known.add(url)
            known.add(link)
            picked.append(it)
            if max_items and len(picked) >= max_items:
                break
        if not picked:
            continue
        blocks.append("## %s ｜ %s（%d 条）" % (now.strftime("%H:%M"), name, len(picked)))
        blocks.append("")
        for i, it in enumerate(picked, 1):
            blocks.append(format_archive_item(i, it, snip_chars))
        written += len(picked)

    if not written:
        log("存档：%s 无新增条目，未修改存档文件" % day)
        return 0

    # 保留已有的正文（从第一个二级标题开始），重新生成头部
    body = ""
    if old:
        idx = old.find("\n## ")
        if idx >= 0:
            body = old[idx + 1:].strip()
    new_block = "\n".join(blocks).rstrip() + "\n"
    body_full = (body + "\n\n" + new_block) if body else new_block
    total = body_full.count("\n### ")
    header = (
        "# 港澳海关查获信息 · %s\n\n"
        "> 自动存档：每次运行把新抓到的条目追加到这里，同一天内按链接去重。\n"
        "> 本日累计 %d 条；所有日期的目录见 [index.md](%s)。\n\n"
        % (day, total, ARCHIVE_INDEX)
    )
    write_text_atomic(path, header + body_full)
    update_archive_index(dir_path)
    log("存档：已写入 %d 条到 %s（本日累计 %d 条）" % (written, path, total))
    return written


def collect_all(cfg):
    """按启用开关采集全部来源（用空 seen → 当前窗口内**全部**条目，不做推送去重）。"""
    sections = []
    for name, en_key, fn in (
        ("香港海关", "hk_enabled", collect_hk),
        ("澳门海关", "macau_enabled", collect_macau),
        ("星岛日报", "stheadline_enabled", collect_stheadline),
        ("香港电台", "rthk_enabled", collect_rthk_all),
        ("内地海关", "baidu_enabled", collect_baidu),
    ):
        if not cfg.get(en_key, True):
            log("%s 已停用，跳过" % name)
            continue
        try:
            items = fn(cfg, set())
        except Exception as e:
            log("%s 采集失败: %s" % (name, e))
            continue
        n_ft = sum(1 for it in items if it.get("fulltext"))
        log("%s 采集 %d 条（带全文 %d 条）" % (name, len(items), n_ft))
        if items:
            sections.append((name, items))
    return sections


def backfill_fulltext(cfg):
    """重新采集「当前抓取窗口内」的全部条目（含正文全文），写入今天的存档。

    用途：给此前已推送过 / 已归档、但存档里还没有「全文」的条目补全文。
    特点：**不推送微信、不修改 seen_urls.json（去重台账）**，只写 archive/。
    """
    log("==== 全文回填开始（不推送、不记 seen）====")
    sections = collect_all(cfg)
    if not sections:
        log("全文回填：没有采集到任何条目，未改动存档")
        return 0

    # 回填是「重新生成今天这一份」：先清掉今天的旧存档，否则旧条目会被按链接跳过，
    # 新格式（有全文就不再重复摘要）就落不了地。
    dir_path = archive_dir_path(cfg)
    path = os.path.join(dir_path, datetime.now().strftime("%Y-%m-%d") + ".md")
    if os.path.exists(path):
        try:
            os.remove(path)
            log("全文回填：已清空今天的旧存档，准备重新生成")
        except OSError as e:
            log("全文回填：清空旧存档失败（继续）: %s" % e)

    total = sum(len(v) for _, v in sections)
    written = write_archive(cfg, sections, datetime.now())
    log("全文回填：采集 %d 条，重新写入存档 %d 条" % (total, written))
    return written


def push_test(cfg):
    """把当前窗口内的条目按推送格式**真发一次**（验证全文排版用）。

    不写 seen_urls.json、不写存档 —— 因此不影响正常去重与归档。
    """
    log("==== 推送测试开始（不记 seen、不写存档）====")
    sections = collect_all(cfg)
    if not sections:
        log("推送测试：没有采集到条目，未推送")
        return False
    now = datetime.now()
    title, content = build_message(
        cfg, sections, now.strftime("%Y-%m-%d %H:%M"), cfg.get("snippet_chars", 100)
    )
    total = sum(len(v) for _, v in sections)
    log("推送测试：采集 %d 条，消息 %d 字符 / %d 字节"
        % (total, len(content), len(content.encode("utf-8"))))
    ok = send_all(cfg, title, content)
    log("推送测试：%s" % ("已发出" if ok else "发送失败（见上方各渠道报错）"))
    return ok


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

# 各来源板块的显示条数上限对应的配置项
SECTION_LIMIT_KEYS = {
    "香港海关": "max_items",
    "澳门海关": "macau_max_items",
    "星岛日报": "stheadline_max_items",
    "香港电台": "rthk_max_items",
    "内地海关": "baidu_max_items",
}


def build_message(cfg, sections, now_str, snip_chars):
    """构造推送消息。sections = [(来源名, [item...]), ...]

    带全文时（push_fulltext）每条给正文，不再重复短摘要。
    整条消息受 push_max_bytes 约束（Server酱 desp 上限 32KB）：超预算就少带几条，
    并在末尾注明，**避免整条推送被服务端直接拒收**。
    """
    push_fulltext = bool(cfg.get("push_fulltext", False))

    def _int(key, default):
        try:
            return int(cfg.get(key, default) or 0)
        except (TypeError, ValueError):
            return default

    ft_chars = _int("push_fulltext_chars", 0) or _int("fulltext_chars", 2000)
    budget = _int("push_max_bytes", 28000)

    lines = ["【海关查获信息】%s" % now_str, ""]
    used = len(("\n".join(lines) + "\n").encode("utf-8"))
    total_shown = 0
    dropped = 0

    # 结尾可能还要追加「另有 N 条未展示」的说明，先留出余量，
    # 保证最终消息不超过 push_max_bytes（Server酱 desp 上限 32KB）。
    limit_bytes = max(0, budget - 400) if budget else 0

    def add_block(block):
        """把一段行加入消息；超出字节预算则不加、返回 False。"""
        nonlocal used
        extra = len(("\n".join(block) + "\n").encode("utf-8"))
        if limit_bytes and used + extra > limit_bytes:
            return False
        lines.extend(block)
        used += extra
        return True

    for name, items in sections:
        limit_key = SECTION_LIMIT_KEYS.get(name, "max_items")
        shown = items[: cfg.get(limit_key, 10)]
        if not shown:
            continue
        if not add_block(["── %s ──" % name]):
            dropped += len(shown)
            continue
        for i, it in enumerate(shown, 1):
            ft = ""
            if push_fulltext:
                ft = (it.get("fulltext") or "").strip()
                if ft and ft_chars and len(ft) > ft_chars:
                    ft = ft[:ft_chars] + "…"
            line = "   (%s)" % it["date"]
            # 有全文就不再重复短摘要
            if not ft and it.get("snippet"):
                s = it["snippet"]
                if len(s) > snip_chars:
                    s = s[:snip_chars] + "…"
                line += " " + s
            block = ["%d. %s" % (i, it["title"]), "   %s" % it["url"], line]
            if ft:
                block.append("   全文：%s" % ft)
            block.append("")
            if not add_block(block):
                dropped += 1
                continue
            total_shown += 1
        if len(items) > len(shown):
            add_block(["（本板块另有 %d 条未展示，见 monitor.log）" % (len(items) - len(shown)), ""])

    if not sections:
        # 开启 notify_when_empty 时，无新内容也推送一条确认消息
        lines.append("今日无新增查获/检获类新闻，任务运行正常。")
        lines.append("")
    elif dropped:
        lines.append("（因推送长度上限，另有 %d 条正文未展示；完整全文见仓库 archive/）" % dropped)
        lines.append("")

    content = "\n".join(lines).rstrip()
    title = "海关查获信息 %s（%d 条）" % (now_str[:10], total_shown)
    return title, content


def main():
    parser = argparse.ArgumentParser(description="港澳海关查获信息监控")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不发送不记录")
    parser.add_argument("--reset", action="store_true", help="清空已发送记录")
    parser.add_argument("--backfill-fulltext", action="store_true",
                        help="把当前窗口内的条目重新采集全文并写入今天的存档（不推送、不记 seen）")
    parser.add_argument("--push-test", action="store_true",
                        help="把当前窗口内的条目按推送格式真发一次（验证排版；不记 seen、不写存档）")
    args = parser.parse_args()

    if args.reset:
        if os.path.exists(STATE_PATH):
            os.remove(STATE_PATH)
            log("已清空 %s" % STATE_PATH)
        return

    if args.backfill_fulltext:
        backfill_fulltext(load_config())
        return

    if args.push_test:
        push_test(load_config())
        return

    cfg = load_config()

    has_channel = bool(
        cfg.get("serverchan_sendkey") or cfg.get("pushplus_token") or cfg.get("wecom_webhook")
    )
    if not args.dry_run and not has_channel:
        log("错误：没有可用的推送渠道（未找到 SendKey / token / 群机器人 Webhook），已中止。")
        log("  · 本地运行：编辑 config.json 填写 serverchan_sendkey（或 pushplus_token、wecom_webhook）")
        log("  · GitHub Actions：到仓库 Settings → Secrets and variables → Actions")
        log("    → New repository secret，名称必须是 SERVERCHAN_SENDKEY（全大写，不能有空格）")
        log("    → 值填 SendKey 本身；添加后重新运行本工作流")
        log("  · 若已添加 Secret 仍报此错：检查 Secret 名称拼写，并确认工作流 env 里引用了 secrets.SERVERCHAN_SENDKEY")
        log("  · 想推送到企业微信群或让多人订阅：见 config.json 里的 pushplus_topic / wecom_webhook 说明")
        sys.exit(1)

    # 真实运行加互斥锁，防止开机补跑时两个任务并发导致重复推送
    if not args.dry_run and not acquire_lock():
        return
    try:
        log("==== 开始抓取（%s）====" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        seen = load_seen()
        all_new = []
        sections = []

        # ---- 香港 ----
        source_total = 0
        source_failed = 0
        if cfg.get("hk_enabled", True):
            source_total += 1
            try:
                hk_new = collect_hk(cfg, seen)
                all_new.extend(hk_new)
                if hk_new:
                    sections.append(("香港海关", hk_new))
            except Exception as e:
                source_failed += 1
                log("香港抓取失败: %s" % e)
        else:
            log("香港海关已停用（hk_enabled=false）")

        # ---- 澳门 ----
        if cfg.get("macau_enabled", True):
            source_total += 1
            try:
                mo_new = collect_macau(cfg, seen)
                all_new.extend(mo_new)
                if mo_new:
                    sections.append(("澳门海关", mo_new))
            except Exception as e:
                source_failed += 1
                log("澳门抓取失败: %s" % e)
        else:
            log("澳门海关已停用（macau_enabled=false）")

        # ---- 星岛日报 ----
        if cfg.get("stheadline_enabled", True):
            source_total += 1
            try:
                st_new = collect_stheadline(cfg, seen)
                all_new.extend(st_new)
                if st_new:
                    sections.append(("星岛日报", st_new))
            except Exception as e:
                source_failed += 1
                log("星岛日报抓取失败: %s" % e)
        else:
            log("星岛日报已停用（stheadline_enabled=false）")

        # ---- 香港电台（RTHK）----
        if cfg.get("rthk_enabled", True):
            source_total += 1
            try:
                rthk_new = collect_rthk_all(cfg, seen)
                all_new.extend(rthk_new)
                if rthk_new:
                    sections.append(("香港电台", rthk_new))
            except Exception as e:
                source_failed += 1
                log("香港电台抓取失败: %s" % e)
        else:
            log("香港电台已停用（rthk_enabled=false）")

        # ---- 百度新闻（内地海关查发，2026-11-07 新增，跟星岛日报同级）----
        if cfg.get("baidu_enabled", True):
            source_total += 1
            try:
                bd_new = collect_baidu(cfg, seen)
                all_new.extend(bd_new)
                if bd_new:
                    sections.append(("内地海关", bd_new))
            except Exception as e:
                source_failed += 1
                log("百度新闻抓取失败: %s" % e)
        else:
            log("百度新闻已停用（baidu_enabled=false）")

        log("合计未推送过的新内容: %d 条" % len(all_new))

        # 所有启用的数据源都失败 → 明确报错退出，避免云端显示"绿色成功"却什么都没抓到
        if source_total and source_failed == source_total:
            log("错误：所有数据源均抓取失败，本次运行判定为失败（请查看上方错误信息）。")
            sys.exit(1)

        now = datetime.now()

        # ---- 每日 markdown 存档 ----
        # 放在推送之前写入：即使推送渠道出问题，当天的抓取结果也已保存下来。
        # 只记录本次新发现的条目（推送里被 max_items 截掉的部分同样会完整存档）。
        if cfg.get("archive_enabled", True) and not args.dry_run:
            try:
                write_archive(cfg, sections, now)
            except Exception as e:
                log("存档写入失败（不影响推送）: %s" % e)
        elif args.dry_run:
            log("预览模式：不写每日存档")

        if not sections and not cfg.get("notify_when_empty"):
            log("无新内容，本次不推送。")
            return

        now_str = now.strftime("%Y-%m-%d %H:%M")
        snip_chars = cfg.get("snippet_chars", 100)
        title, content = build_message(cfg, sections, now_str, snip_chars)

        if args.dry_run:
            print("\n----- 预览消息 -----\n%s\n----- 结束 -----\n" % content)
            return

        # 推送
        ok_any = send_all(cfg, title, content)

        # 发送成功后记录已推送 URL
        if ok_any:
            for r in all_new:
                seen.add(r["url"])
            save_seen(seen)
            log("已记录 %d 个新 URL 到 %s" % (len(all_new), STATE_PATH))
        else:
            log("推送全部失败，本次不记录已读状态（下次运行会重试这些内容）。")

        log("==== 完成 ====")
    finally:
        release_lock()


if __name__ == "__main__":
    main()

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

# 香港电台（RTHK）：官方全文 RSS（繁体）。订阅入口 https://news.rthk.hk/rthk/ch/rss.htm
#   可达性：RTHK 对大陆出口是全域名阻断的（本机、国内云函数都抓不到），只有境外
#   节点（GitHub Actions）能抓 —— 所以本来源实际只在 Actions 上生效；本机运行时
#   它必然失败，但按「单个来源失败不影响其他来源」的设计，其余来源照常推送。
#   窗口：即时新闻频道一次只回约 20 条（约覆盖最近 3 小时），属快照式补充；
#   其余频道可按同样格式自行加进 config.json 的 rthk_urls。
RTHK_URLS = [
    "https://rthk.hk/rthk/news/rss/c_expressnews_clocal.xml",   # 即時新聞：本地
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
    # ---- 香港电台（RTHK）----
    "rthk_enabled": True,          # 是否抓取香港电台官方 RSS
    "rthk_urls": RTHK_URLS,        # 要抓的 RSS 列表（可自行加 greaterchina / cinternational / cfinance）
    "rthk_max_age_days": 2,        # 香港电台：只保留最近 N 天发布的新闻
    "rthk_max_items": 10,          # 香港电台：单次推送最多多少条
    "rthk_snippet_chars": 500,     # 香港电台：从 RSS 正文截取多少字作为摘要
    # ---- 推送行为 ----
    "notify_when_empty": False,    # 本次没有新内容时是否也推送一条「今日无更新」
    "snippet_chars": 100,          # 每条摘要截取多少字
    # ---- 每日 markdown 存档 ----
    "archive_enabled": True,       # 是否把每次新抓到的内容按天写成 archive/YYYY-MM-DD.md
    "archive_dir": "archive",      # 存档目录（相对脚本所在目录；填绝对路径也可以）
    "archive_max_items": 0,        # 每个来源每天最多存档多少条（0 = 不限；推送只显示前 N 条，存档保留全部）
    "archive_snippet_chars": 300,  # 存档里每条摘要截取多少字（比推送长，方便日后回看）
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


def fetch_article_summary(url, timeout=20):
    """抓文章页的 og:description 作为一句话摘要；失败返回空串（不影响主流程）。"""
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
        return clean_text(m.group(1)) if m else ""
    except Exception as e:
        log("  星岛摘要抓取失败（%s）: %s" % (url[-40:], e))
        return ""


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

    # 3) 抓摘要（数量有上限，控制耗时），再按「标题 + 摘要」判定关键词
    fetch_summary = cfg.get("stheadline_fetch_summary", True)
    summary_limit = cfg.get("stheadline_summary_limit", 30)
    picked = []
    for i, e in enumerate(candidates):
        if not fetch_summary:
            e["snippet"] = e.get("tags", "")
        elif i < summary_limit:
            e["snippet"] = fetch_article_summary(e["url"])
        else:
            e["snippet"] = ""
        if hit_keywords(e, keywords):
            picked.append(e)

    picked.sort(key=lambda r: r["_date_obj"], reverse=True)
    log("星岛: 命中共用关键词 %d 条" % len(picked))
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
    return new_items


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
    s = (it.get("snippet") or "").strip()
    if s:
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


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

# 各来源板块的显示条数上限对应的配置项
SECTION_LIMIT_KEYS = {
    "香港海关": "max_items",
    "澳门海关": "macau_max_items",
    "星岛日报": "stheadline_max_items",
    "香港电台": "rthk_max_items",
}


def build_message(cfg, sections, now_str, snip_chars):
    """构造推送消息。sections = [(来源名, [item...]), ...]"""
    lines = ["【海关查获信息】%s" % now_str, ""]
    total_shown = 0
    for name, items in sections:
        limit_key = SECTION_LIMIT_KEYS.get(name, "max_items")
        shown = items[: cfg.get(limit_key, 10)]
        if not shown:
            continue
        total_shown += len(shown)
        lines.append("── %s ──" % name)
        for i, it in enumerate(shown, 1):
            lines.append("%d. %s" % (i, it["title"]))
            lines.append("   %s" % it["url"])
            line = "   (%s)" % it["date"]
            if it.get("snippet"):
                s = it["snippet"]
                if len(s) > snip_chars:
                    s = s[:snip_chars] + "…"
                line += " " + s
            lines.append(line)
            lines.append("")
        if len(items) > len(shown):
            lines.append("（本板块另有 %d 条未展示，见 monitor.log）" % (len(items) - len(shown)))
            lines.append("")
    if not sections:
        # 开启 notify_when_empty 时，无新内容也推送一条确认消息
        lines.append("今日无新增查获/检获类新闻，任务运行正常。")
        lines.append("")
    content = "\n".join(lines).rstrip()
    title = "海关查获信息 %s（%d 条）" % (now_str[:10], total_shown)
    return title, content


def main():
    parser = argparse.ArgumentParser(description="港澳海关查获信息监控")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不发送不记录")
    parser.add_argument("--reset", action="store_true", help="清空已发送记录")
    args = parser.parse_args()

    if args.reset:
        if os.path.exists(STATE_PATH):
            os.remove(STATE_PATH)
            log("已清空 %s" % STATE_PATH)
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
                rthk_new = collect_rthk(cfg, seen)
                all_new.extend(rthk_new)
                if rthk_new:
                    sections.append(("香港电台", rthk_new))
            except Exception as e:
                source_failed += 1
                log("香港电台抓取失败: %s" % e)
        else:
            log("香港电台已停用（rthk_enabled=false）")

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

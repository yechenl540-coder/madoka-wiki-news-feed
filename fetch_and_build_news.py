#!/usr/bin/env python3
r"""多源聚合 + Gemini 智能编审去重 + JSONP 编译脚本（用于 GitHub Actions 自动维护 madoka-wiki-news-feed）。

架构流程：
1. 多源新闻抓取（独立异常隔离，任一源超时或结构改版不影响其他源）：
   - 源 A（官方一手）：魔圆总门户 https://www.madoka-magica.com/news/ 与回天官网 https://www.madoka-magica.com/wr/news/
   - 源 B（Google News 多语种 RSS）：日文 (JP)、繁中/港台 (TW/HK)、英文国际 (US/Global)，标准库 ElementTree 解析
   - 源 C（Wiki 补充）：原版 Puella Magi Wiki (https://wiki.puella-magi.net/w/api.php) News 页面
2. 规则初筛与状态去重（seen_sources.json）：
   - 首次运行（seen_sources.json 为空）自动回溯近 60 天（兜底覆盖 2026-10-15 至今断层）；日常运行默认只看近 14 天；
   - 预过滤 Magia Exedra 日常卡池/活动、柏青哥/老虎机、纯数据库占位页等明显杂讯；
   - 通过 seen_sources.json 记录已处理条目的稳定指纹，避免每天重复请求 Gemini 浪费额度。
3. Gemini 智能编审与多源合并（仅当存在未处理新候选时才读取 GEMINI_API_KEY 调用）：
   - 输入本轮新候选 + 当前 news_zh.md 最近 15 条已有动态；
   - 严格筛选剧场版全球定档/上映、票房里程碑、BD/流媒体上线、主创访谈、漫画/新作动画、大型官方活动与联动；
   - 多家媒体报道同一事件时合并为 1 条最完整的简体中文快讯，附站内 [[词条名]] 双链与句末 [来源](https://...) 外链；
   - 按日期严格倒序增量合并进 news_zh.md（保留顶部 `> 置顶：...` 与全部历史记录）。
4. 编译输出 news_latest.js（JSONP 风格，与离线前端 100% 兼容；内容无变化时跳过重写，避免空提交）。

用法：
  python fetch_and_build_news.py                # 正式抓取 -> AI 编审增量合并 -> 更新 seen_sources.json 与 news_latest.js
  python fetch_and_build_news.py --dry-run      # 试跑预览（抓取 + 初筛 + AI 编审预览，不修改任何本地文件）
  python fetch_and_build_news.py --days 60      # 手动指定回溯天数
  python fetch_and_build_news.py --build-only   # 跳过网络抓取，仅从当前 news_zh.md 编译 news_latest.js
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import getproxies

BASE_DIR = Path(__file__).resolve().parent
NEWS_MD_FILE = BASE_DIR / "news_zh.md"
NEWS_JS_FILE = BASE_DIR / "news_latest.js"
SEEN_SOURCES_FILE = BASE_DIR / "seen_sources.json"

WIKI_API_URL = "https://wiki.puella-magi.net/w/api.php"
OFFICIAL_MAIN_NEWS_URL = "https://www.madoka-magica.com/news/"
OFFICIAL_WR_NEWS_URL = "https://www.madoka-magica.com/wr/news/"

GOOGLE_NEWS_FEEDS: list[tuple[str, str]] = [
    (
        "GoogleNews-JA",
        "https://news.google.com/rss/search?q=%22%E9%AD%94%E6%B3%95%E5%B0%91%E5%A5%B3%E3%81%BE%E3%81%A9%E3%81%8B%E2%98%86%E3%83%9E%E3%82%AE%E3%82%AB%22+OR+%22%E3%83%AF%E3%83%AB%E3%83%97%E3%83%AB%E3%82%AE%E3%82%B9%E3%81%AE%E5%BB%BB%E5%A4%A9%22&hl=ja&gl=JP&ceid=JP:ja",
    ),
    (
        "GoogleNews-ZH",
        "https://news.google.com/rss/search?q=%22%E9%AD%94%E6%B3%95%E5%B0%91%E5%A5%B3%E5%B0%8F%E5%9C%93%22+OR+%22%E9%AD%94%E5%A5%B3%E4%B9%8B%E5%A4%9C%E7%9A%84%E8%BF%B4%E5%A4%A9%22+OR+%22%E7%93%A6%E7%88%BE%E6%99%AE%E5%90%89%E6%96%AF%E7%9A%84%E8%BF%B4%E5%A4%A9%22+OR+%22%E9%AD%94%E6%B3%95%E5%B0%91%E5%A5%B3%E5%B0%8F%E5%9C%86%22+OR+%22%E9%AD%94%E5%A5%B3%E4%B9%8B%E5%A4%9C%E7%9A%84%E5%9B%9E%E5%A4%A9%22&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
    ),
    (
        "GoogleNews-EN",
        "https://news.google.com/rss/search?q=%22Madoka+Magica%22+OR+%22Walpurgisnacht+Rising%22&hl=en-US&gl=US&ceid=US:en",
    ),
]

DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
INITIAL_BACKFILL_FLOOR = date(2026, 10, 15)

NEWS_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

# 规则初筛：剔除明显的日常手游卡池/活动、普通手办/周边抽赏、柏青哥/老虎机、纯数据库占位页
PREFILTER_NOISE_RE = re.compile(
    r"(?:Magia\s*Exedra|まどドラ|マギアレコード|Magia\s*Record|"
    r"[345]✦\s*Kioku|Exclusive\s+[45]✦|Kioku,|fate\s+weave|Event\s+Quest|Heartphial|"
    r"Exedra\s+Crisis|Link\s+Raid|trading\s+token|Score\s+Attack|Tower\s+Event|"
    r"Mirror\s+Ranking|Kimochi|Doppel\s+of\b|限定★5|"
    r"フィギュア|ねんどろいど|黏土人|Nendoroid|S\.H\.Figuarts|POP\s+UP\s+PARADE|PalVerse|\b30MP\b|"
    r"オンラインくじ|一番くじ|ぬいぐるみ|"
    r"パチスロ|パチンコ|スロパチ|SLOT魔法少女|"
    r"\b\d+\s+Dark\s+Anime\b|\b\d+\s+2026\s+Anime\s+Movies\b)",
    re.IGNORECASE,
)

EXISTING_JSONP_RE = re.compile(
    r"window\.__MADOKA_REMOTE_NEWS__\s*=\s*(\{.*\})\s*;\s*if\s*\(",
    re.DOTALL,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("news_feed")


@dataclass
class NewsCandidate:
    fingerprint: str
    pub_date: date
    source: str
    publisher: str
    title: str
    url: str

    @property
    def iso_date(self) -> str:
        return self.pub_date.strftime("%Y-%m-%d")


def _get_proxies() -> dict[str, str] | None:
    """读取代理配置：
    - 优先读取显式环境变量 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY；
    - 在 GitHub Actions 云端环境（GITHUB_ACTIONS=true）且无环境变量时直连；
    - 在本地开发机运行且无环境变量时自动回退读取系统代理，方便本地调试。
    """
    http_p = (os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "").strip()
    https_p = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    all_p = (os.environ.get("ALL_PROXY") or os.environ.get("all_proxy") or "").strip()

    proxies: dict[str, str] = {}
    if http_p:
        proxies["http"] = http_p
    if https_p:
        proxies["https"] = https_p
    if all_p:
        proxies.setdefault("http", all_p)
        proxies.setdefault("https", all_p)

    if not proxies and os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        sys_p = getproxies()
        for k in ("http", "https"):
            if sys_p.get(k):
                proxies[k] = sys_p[k]

    return proxies or None


class HttpFetcher:
    """统一 HTTP 客户端（优先使用 curl_cffi 原生 Chrome TLS 指纹，回退 requests，带退避重试）。"""

    def __init__(self, timeout: float = 25.0, max_retries: int = 3) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self.proxies = _get_proxies()
        self.base_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8,zh-TW;q=0.7,zh-CN;q=0.6",
        }

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | str | bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> bytes:
        last_exc: Exception | None = None
        req_headers = dict(self.base_headers)
        if extra_headers:
            req_headers.update(extra_headers)
        for attempt in range(1, self.max_retries + 1):
            try:
                try:
                    from curl_cffi import requests as curl_requests

                    # 不覆盖 User-Agent，保持 Chrome TLS 指纹与原生 Chrome UA 一致
                    with curl_requests.Session(impersonate="chrome", proxies=self.proxies) as sess:
                        resp = sess.request(
                            method,
                            url,
                            data=data,
                            headers=req_headers,
                            timeout=self.timeout,
                        )
                        if resp.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                            time.sleep(1.8**attempt)
                            continue
                        resp.raise_for_status()
                        return resp.content
                except ImportError:
                    import requests

                    headers = {
                        **req_headers,
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                        ),
                    }
                    resp = requests.request(
                        method,
                        url,
                        data=data,
                        headers=headers,
                        proxies=self.proxies,
                        timeout=self.timeout,
                    )
                    if resp.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                        time.sleep(1.8**attempt)
                        continue
                    resp.raise_for_status()
                    return resp.content
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(1.8**attempt)
        raise RuntimeError(f"HTTP {method} failed ({url}): {last_exc}") from last_exc

    def get_text(self, url: str) -> str:
        return self.request_bytes("GET", url).decode("utf-8", errors="replace")


def _make_fingerprint(source: str, url: str, title: str, pub_date: date) -> str:
    """生成稳定的去重指纹（优先基于规范化链接 ID/路径，回退基于日期+标题）。"""
    u = url.strip()
    if "madoka-magica.com" in u and "id=" in u:
        m = re.search(r"[?&]id=(\d+)", u)
        if m:
            return hashlib.sha1(f"official:{m.group(1)}".encode("utf-8")).hexdigest()[:16]
    if "news.google.com/rss/articles/" in u:
        path = urlparse(u).path.rstrip("/")
        return hashlib.sha1(f"gnews:{path}".encode("utf-8")).hexdigest()[:16]
    norm_t = re.sub(r"\W+", "", title.lower())[:80]
    return hashlib.sha1(f"{source}:{pub_date.isoformat()}:{norm_t}".encode("utf-8")).hexdigest()[:16]


def _strip_html_tags(raw_html: str) -> str:
    s = re.sub(r"<[^>]+>", " ", raw_html)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_dot_date(raw: str) -> date | None:
    m = re.search(r"(20\d{2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})", raw)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# ==================== 源 A：魔圆官方网站 ====================

def fetch_source_official(fetcher: HttpFetcher) -> list[NewsCandidate]:
    """抓取魔圆总门户与〈ワルプルギスの廻天〉官网新闻列表（双站点独立容错）。"""
    results: list[NewsCandidate] = []

    # A1: https://www.madoka-magica.com/news/
    try:
        html_main = fetcher.get_text(OFFICIAL_MAIN_NEWS_URL)
        items = re.findall(r'<li[^>]*class="[^"]*p-news__list-item[^"]*"[^>]*>(.*?)</li>', html_main, flags=re.DOTALL)
        for block in items:
            href_m = re.search(r'href="([^"]+)"', block)
            date_m = re.search(r'p-news_article__date[^>]*>(.*?)</div>', block, flags=re.DOTALL)
            title_m = re.search(r'p-news_article__title[^>]*>(.*?)</h\d>', block, flags=re.DOTALL)
            if not (href_m and date_m and title_m):
                continue
            dt = _parse_dot_date(_strip_html_tags(date_m.group(1)))
            title = _strip_html_tags(title_m.group(1))
            if not dt or not title:
                continue
            badges = [
                _strip_html_tags(b)
                for b in re.findall(r'p-news_article__category-badge[^>]*>(.*?)</div>', block, flags=re.DOTALL)
            ]
            # 若分类徽标明确仅为手游（まどドラ / マギアレコード）且不含剧场版/TV，则直接跳过
            if badges and all(b in {"まどドラ", "マギアレコード"} for b in badges if b):
                continue
            full_url = urljoin(OFFICIAL_MAIN_NEWS_URL, html.unescape(href_m.group(1).strip()))
            fp = _make_fingerprint("official_main", full_url, title, dt)
            results.append(
                NewsCandidate(
                    fingerprint=fp,
                    pub_date=dt,
                    source="Official-Portal",
                    publisher="魔法少女まどか☆マギカ公式ポータル",
                    title=title,
                    url=full_url,
                )
            )
        logger.info("[源 A1] 官网总门户抓取成功：%d 条", len(items))
    except Exception as exc:
        logger.warning("[源 A1] 官网总门户抓取跳过: %s", exc)

    # A2: https://www.madoka-magica.com/wr/news/
    try:
        html_wr = fetcher.get_text(OFFICIAL_WR_NEWS_URL)
        items_wr = re.findall(r'<li[^>]*class="[^"]*news_list__item[^"]*"[^>]*>(.*?)</li>', html_wr, flags=re.DOTALL)
        for block in items_wr:
            href_m = re.search(r'href="([^"]+)"', block)
            date_m = re.search(r'class="-date"[^>]*>(.*?)</p>', block, flags=re.DOTALL)
            title_m = re.search(r'class="-title"[^>]*>(.*?)</p>', block, flags=re.DOTALL)
            if not (href_m and date_m and title_m):
                continue
            dt = _parse_dot_date(_strip_html_tags(date_m.group(1)))
            title = _strip_html_tags(title_m.group(1))
            if not dt or not title:
                continue
            full_url = urljoin(OFFICIAL_WR_NEWS_URL, html.unescape(href_m.group(1).strip()))
            fp = _make_fingerprint("official_wr", full_url, title, dt)
            results.append(
                NewsCandidate(
                    fingerprint=fp,
                    pub_date=dt,
                    source="Official-WR",
                    publisher="劇場版〈ワルプルギスの廻天〉公式サイト",
                    title=f"【劇場版 ワルプルギスの廻天 公式】{title}",
                    url=full_url,
                )
            )
        logger.info("[源 A2] 回天官网抓取成功：%d 条", len(items_wr))
    except Exception as exc:
        logger.warning("[源 A2] 回天官网抓取跳过: %s", exc)

    return results


# ==================== 源 B：Google News 多语种 RSS ====================

def fetch_source_google_rss(fetcher: HttpFetcher) -> list[NewsCandidate]:
    """使用标准库 ElementTree 解析日/繁中/英三路 Google News RSS（各语种独立容错）。"""
    results: list[NewsCandidate] = []

    for feed_tag, feed_url in GOOGLE_NEWS_FEEDS:
        try:
            xml_bytes = fetcher.request_bytes("GET", feed_url)
            root = ET.fromstring(xml_bytes)
            items = root.findall("./channel/item")
            count = 0
            for item in items:
                raw_title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "").strip()
                if not (raw_title and link and pub_raw):
                    continue
                try:
                    dt = parsedate_to_datetime(pub_raw).astimezone(timezone.utc).date()
                except Exception:
                    continue

                src_el = item.find("source")
                publisher = (src_el.text or "").strip() if src_el is not None else ""
                # 去掉 Google News 标题末尾重复的 " - 媒体名"
                clean_title = raw_title
                if publisher and clean_title.endswith(f" - {publisher}"):
                    clean_title = clean_title[: -len(f" - {publisher}")].strip()

                # 过滤无实质新闻的 IMDb / Box Office Mojo 裸词条索引页
                if publisher in {"IMDb", "Box Office Mojo"} and re.fullmatch(
                    r"Puella Magi Madoka Magica[\w\s:()-]*", clean_title, flags=re.IGNORECASE
                ):
                    continue

                fp = _make_fingerprint(feed_tag, link, clean_title, dt)
                results.append(
                    NewsCandidate(
                        fingerprint=fp,
                        pub_date=dt,
                        source=feed_tag,
                        publisher=publisher or feed_tag,
                        title=clean_title,
                        url=link,
                    )
                )
                count += 1
            logger.info("[源 B] %s 抓取成功：%d 条", feed_tag, count)
        except Exception as exc:
            logger.warning("[源 B] %s 抓取跳过: %s", feed_tag, exc)

    return results


# ==================== 源 C：Puella Magi Wiki News ====================

def _wikitext_news_item_to_md(raw_item: str) -> tuple[str, str]:
    """将 MediaWiki News 条目转为干净文本，并提取首个外部链接（如有）。"""
    s = raw_item.lstrip(":").strip()
    ext_m = re.search(r"https?://[^\s\]]+", s)
    first_url = ext_m.group(0) if ext_m else "https://wiki.puella-magi.net/wiki/News"

    s = re.sub(
        r"\{\{\s*Nihongo\s*\|\s*([^|}]+)\|\s*([^|}]+)(?:\|[^}]*)?\}\}",
        r"\1（\2）",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\[\[\s*(?:wikipedia|w)\s*:[^|\]]+\|([^\]]+)\]\]", r"\1", s, flags=re.IGNORECASE)
    s = re.sub(r"\[\[\s*(?:wikipedia|w)\s*:([^\]]+)\]\]", r"\1", s, flags=re.IGNORECASE)
    s = re.sub(r"\[(https?://[^\s\]]+)\s+([^\]]+)\]", r"[\2](\1)", s)
    s = re.sub(r"\[(https?://[^\s\]]+)\]", r"[链接](\1)", s)
    s = re.sub(r"'''''(.+?)'''''", r"**\1**", s)
    s = re.sub(r"'''(.+?)'''", r"**\1**", s)
    s = re.sub(r"''(.+?)''", r"*\1*", s)
    return re.sub(r"\s{2,}", " ", s).strip(), first_url


def _parse_wiki_date(default_year: int, raw_date: str, *, in_explicit_year: bool, today_utc: date) -> date | None:
    m = re.match(r"^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?", raw_date.strip())
    if not m:
        return None
    month = NEWS_MONTH_MAP.get(m.group(1).lower())
    if not month:
        return None
    day = int(m.group(2))
    yr = int(m.group(3)) if m.group(3) else default_year
    try:
        cand = date(yr, month, day)
        if not m.group(3) and not in_explicit_year and cand > today_utc + timedelta(days=7):
            cand = date(yr - 1, month, day)
        return cand
    except ValueError:
        return None


def fetch_source_wiki_news(fetcher: HttpFetcher) -> list[NewsCandidate]:
    """抓取原版 Puella Magi Wiki 的 News 页面（独立容错）。"""
    results: list[NewsCandidate] = []
    try:
        raw_bytes = fetcher.request_bytes(
            "POST",
            WIKI_API_URL,
            data={
                "action": "query",
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "titles": "News",
                "format": "json",
                "formatversion": "2",
            },
        )
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        pages = data.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            return []
        revs = pages[0].get("revisions", [])
        raw_content = revs[0].get("slots", {}).get("main", {}).get("content", "") if revs else ""
        if not raw_content:
            return []

        clean = re.sub(r"<!--.*?-->", "", raw_content, flags=re.DOTALL)
        today_utc = datetime.now(timezone.utc).date()
        cur_year = today_utc.year
        in_explicit_year = False
        cur_dt: date | None = None

        for ln in clean.splitlines():
            s = ln.strip()
            ym = re.match(r"^==\s*(\d{4})\s*==$", s)
            if ym:
                cur_year = int(ym.group(1))
                in_explicit_year = True
                continue
            if s.startswith(";"):
                cur_dt = _parse_wiki_date(cur_year, s[1:], in_explicit_year=in_explicit_year, today_utc=today_utc)
                continue
            if s.startswith(":") and cur_dt is not None:
                raw_item = s[1:].strip()
                if not raw_item:
                    continue
                md_item, first_url = _wikitext_news_item_to_md(raw_item)
                if md_item:
                    fp = _make_fingerprint("wiki_news", "", md_item, cur_dt)
                    results.append(
                        NewsCandidate(
                            fingerprint=fp,
                            pub_date=cur_dt,
                            source="PuellaMagiWiki",
                            publisher="Puella Magi Wiki",
                            title=md_item,
                            url=first_url,
                        )
                    )
        logger.info("[源 C] Puella Magi Wiki News 抓取成功：%d 条", len(results))
    except Exception as exc:
        logger.warning("[源 C] Puella Magi Wiki News 抓取跳过: %s", exc)
    return results


def resolve_google_news_url(fetcher: HttpFetcher, url: str) -> str | None:
    """尝试将 Google News RSS 跳转链解析为原始媒体直链；非跳转链原样返回，失败返回 None。"""
    u = (url or "").strip()
    if not u:
        return None
    parsed = urlparse(u)
    host = (parsed.netloc or "").lower()
    if "news.google.com" not in host or "/articles/" not in parsed.path:
        return u

    art_id = parsed.path.split("/articles/", 1)[-1].strip("/")
    if not art_id:
        return None

    try:
        article_html = fetcher.get_text(f"https://news.google.com/articles/{art_id}")
        sig_m = re.search(r'data-n-a-sg="([^"]+)"', article_html)
        ts_m = re.search(r'data-n-a-ts="([^"]+)"', article_html)
        if not (sig_m and ts_m):
            return None

        payload_inner = json.dumps(
            [
                "garturlreq",
                [
                    ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                    "X",
                    "X",
                    1,
                    [1, 1, 1],
                    1,
                    1,
                    None,
                    0,
                    0,
                    None,
                    0,
                ],
                art_id,
                int(ts_m.group(1)),
                sig_m.group(1),
            ]
        )
        req_body = urlencode({"f.req": json.dumps([[["Fbv4je", payload_inner, None, "generic"]]])})
        raw_resp = fetcher.request_bytes(
            "POST",
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            data=req_body,
            extra_headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
        ).decode("utf-8", errors="replace")

        cleaned = re.sub(r"^\)\]\}'\s*", "", raw_resp.strip())
        for line in cleaned.splitlines():
            s = line.strip()
            if not s.startswith("["):
                continue
            try:
                outer = json.loads(s)
            except Exception:
                continue
            if not isinstance(outer, list):
                continue
            for entry in outer:
                if (
                    isinstance(entry, list)
                    and len(entry) >= 3
                    and entry[0] == "wrb.fr"
                    and entry[1] == "Fbv4je"
                    and isinstance(entry[2], str)
                ):
                    try:
                        inner = json.loads(entry[2])
                    except Exception:
                        continue
                    if (
                        isinstance(inner, list)
                        and len(inner) >= 2
                        and isinstance(inner[1], str)
                    ):
                        resolved = inner[1].strip()
                        r_parsed = urlparse(resolved)
                        if (
                            r_parsed.scheme in {"http", "https"}
                            and r_parsed.netloc
                            and "news.google.com" not in r_parsed.netloc.lower()
                        ):
                            return resolved
        return None
    except Exception as exc:
        logger.warning("解析 Google News 跳转链失败 (%s): %s", art_id[:20], exc)
        return None


# ==================== 状态去重与规则初筛 ====================

def load_seen_sources(path: Path = SEEN_SOURCES_FILE) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return data["items"]
    except Exception as exc:
        logger.warning("读取 %s 失败，将视为空集: %s", path.name, exc)
    return {}


def save_seen_sources(seen_map: dict[str, dict[str, str]], path: Path = SEEN_SOURCES_FILE) -> None:
    """保存去重状态，自动清理超过 180 天的陈旧指纹以保持文件轻量。"""
    cutoff_iso = (datetime.now(timezone.utc).date() - timedelta(days=180)).isoformat()
    pruned = {
        fp: meta
        for fp, meta in sorted(seen_map.items())
        if str(meta.get("date", "9999-99-99")) >= cutoff_iso
    }
    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(pruned),
        "items": pruned,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def filter_candidates(
    all_candidates: list[NewsCandidate],
    seen_map: dict[str, dict[str, str]],
    cutoff_date: date,
) -> tuple[list[NewsCandidate], int, int]:
    """按时间窗口、seen_sources.json 与噪声规则过滤候选集。
    返回: (unseen_valid_candidates, skipped_seen_count, skipped_noise_count)
    """
    unseen: list[NewsCandidate] = []
    seen_Batch_fps: set[str] = set()
    skipped_seen = 0
    skipped_noise = 0

    # 按日期新->旧排序，优先保留官方源
    source_rank = {"Official-Portal": 0, "Official-WR": 1, "PuellaMagiWiki": 2}
    sorted_cands = sorted(
        all_candidates,
        key=lambda c: (-c.pub_date.toordinal(), source_rank.get(c.source, 5), c.fingerprint),
    )

    for cand in sorted_cands:
        if cand.pub_date < cutoff_date:
            continue
        if cand.fingerprint in seen_map or cand.fingerprint in seen_Batch_fps:
            skipped_seen += 1
            continue
        seen_Batch_fps.add(cand.fingerprint)
        if PREFILTER_NOISE_RE.search(cand.title):
            skipped_noise += 1
            continue
        unseen.append(cand)

    return unseen, skipped_seen, skipped_noise


# ==================== news_zh.md 解析与按日期倒序合并 ====================

def parse_structured_news_md(md_text: str) -> tuple[list[str], dict[tuple[int, int, int], list[str]]]:
    """将 news_zh.md 解析为 (置顶行列表, {(Y, M, D): [条目列表]})。"""
    pinned_lines: list[str] = []
    by_ymd: dict[tuple[int, int, int], list[str]] = {}
    cur_ymd: tuple[int, int, int] | None = None

    for ln in md_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith(">") and cur_ymd is None and not by_ymd:
            p = s.lstrip(">").strip()
            if p:
                pinned_lines.append(p)
            continue
        h3_m = re.match(r"^###\s+(\d{4})年(\d{1,2})月(\d{1,2})日\s*$", s)
        if h3_m:
            cur_ymd = (int(h3_m.group(1)), int(h3_m.group(2)), int(h3_m.group(3)))
            by_ymd.setdefault(cur_ymd, [])
            continue
        li_m = re.match(r"^[-*]\s+(.+?)\s*$", s)
        if li_m and cur_ymd is not None:
            item_txt = li_m.group(1).strip()
            if item_txt and item_txt not in by_ymd[cur_ymd]:
                by_ymd[cur_ymd].append(item_txt)

    return pinned_lines, by_ymd


def extract_recent_existing_items(by_ymd: dict[tuple[int, int, int], list[str]], limit: int = 15) -> list[str]:
    """提取现有 news_zh.md 中最近 N 条动态，供 Gemini 做跨期语义去重。"""
    recent: list[str] = []
    for ymd in sorted(by_ymd.keys(), reverse=True):
        yr, mo, dy = ymd
        for it in by_ymd[ymd]:
            recent.append(f"[{yr:04d}-{mo:02d}-{dy:02d}] {it}")
            if len(recent) >= limit:
                return recent
    return recent


def render_structured_news_md(
    pinned_lines: list[str],
    by_ymd: dict[tuple[int, int, int], list[str]],
) -> str:
    """按日期严格倒序重建标准 news_zh.md 文本。"""
    blocks: list[str] = []
    if pinned_lines:
        blocks.append("\n".join(f"> {p}" for p in pinned_lines))
    for yr, mo, dy in sorted(by_ymd.keys(), reverse=True):
        items = by_ymd[(yr, mo, dy)]
        if not items:
            continue
        sec_lines = [f"### {yr}年{mo}月{dy}日", *(f"- {it}" for it in items)]
        blocks.append("\n".join(sec_lines))
    return "\n\n".join(blocks).rstrip() + "\n"


# ==================== Gemini 智能编审与多源去重 ====================

EDITORIAL_SYSTEM_PROMPT = """你是《魔法少女小圆中文 Wiki》的资深新闻主编。
你的任务是从多语种（日/繁中/英）候选新闻池中，全面筛选、合并去重并编译所有具有百科记录价值的**标准简体中文**快讯（不要漏掉任何一个重要国家定档、流媒体上线或主创访谈）。

【必须收录的高价值动态（凡候选池中出现且未在已有动态中覆盖的，均应收录）】
1. 剧场版（特别是《魔女之夜的回天》及前作重映）在各国家/地区的定档、首映礼、公映、大规模追加上映及票房数据（如北美首映与预售、马来西亚/菲律宾/越南等东南亚上映、港澳台、韩国、欧洲、日本追加上映等）；
2. BD/DVD 发售以及在主流流媒体平台（如 Netflix、Crunchyroll 等）的上线或定档消息；
3. 主创团队（新房昭之、虚渊玄、苍树梅、剧团狗咖喱、梶浦由记、岩上敦宏等）专访/续作表态、权威媒体深度特集（如日经特集）、官方主题曲演出（如梶浦由记/FictionJunction 登上 THE FIRST TAKE）；
4. 官方漫画新刊、外传新连载、新作动画企划；
5. 官方大型线下展览、官方主题咖啡厅（如 SMALL WORLDS TOKYO 联动展、横滨迷宫茶会、香港限定店等）及重量级动画/电影跨界联动（如《魔法使之夜》联动 PV 等）。

【严格剔除标准 —— 以下内容一律丢弃】
1. 手游（Magia Exedra / 魔法纪录 / 其他手游联动抽卡）的卡池、角色、活动；
2. 普通单品周边/手办/模型/抽赏宣传、电影观影小特典（仅普通周替小礼品可略过，但追加上映院线可提）、柏青哥/老虎机；
3. 非官方同人、猜测谣言、泛泛的影评/观看顺序科普水文，以及【已有动态列表】已经报道过的同一事件（注意：若已有动态只写了“宣布联动”，而候选是次日公开的“正式联动 PV 或 THE FIRST TAKE 演出”，属于新进展可收录；完全相同的事件则跳过）。

【关键格式与日期铁律】
1. **必须使用 100% 标准简体中文**：严禁残留任何繁体字（如必须写“魔法少女小圆”“剧场版”“魔女之夜的回天”“主办”“开启”“横滨”“迷宫茶会”，严禁出现“圓/劇場/迴天/主辦/開/廳”等繁体字）！
2. **`date` 必须填写该新闻的【报道发布日期】**（即候选条目的 `date` 字段，绝不可填写未来的活动举办日或未来的上映日！例如 2026-12-11 宣布“将于 2027年1月9日 举办北美首映”，`date` 必须填 `"2026-12-11"`，正文写“宣布将于 2027年1月9日……”）。
3. **同一事件多源合并 + `source_id` 引用**：同一事件被多家媒体报道时合并为 **1 条**快讯；在 `source_id` 字段填入最权威的一条候选编号（整数，如官网、Anime News Network、4Gamers、Crunchyroll、AUTOMATON 等），**不要**在 `summary_md` 正文里手写 URL 或 `[13]` 编号（程序会自动根据 `source_id` 在句末附上 `[来源 ↗](url)`）。
4. 提及核心作品、人物或主创时，使用离线百科兼容的 `[[英文词条名|简体中文显示名]]` 双链（竖线左侧必须保持英文原名）：
   - `[[Puella Magi Madoka Magica|《魔法少女小圆》]]`
   - `[[Puella Magi Madoka Magica the Movie Part 1_ Beginnings|《起始的物语》]]`
   - `[[Puella Magi Madoka Magica the Movie Part 2_ Eternal|《永远的物语》]]`
   - `[[Puella Magi Madoka Magica the Movie -Rebellion-|《叛逆的物语》]]`
   - `[[Puella Magi Madoka Magica the Movie -Walpurgisnacht_ Rising-|《魔女之夜的回天》]]`
   - `[[Puella Magi Madoka Magica the Movie -Walpurgisnacht_ Rising- Manga|《魔女之夜的回天》漫画版]]`
   - `[[Akiyuki Shinbō|新房昭之]]`、`[[Gen Urobuchi|虚渊玄]]`、`[[Ume Aoki|苍树梅]]`、`[[Yuki Kajiura|梶浦由记]]`、`[[Gekidan Inu Curry|剧团狗咖喱]]`、`[[Hanokage]]`、`[[FictionJunction]]`、`[[ClariS]]`、`[[Kalafina]]`
   - `[[Madoka Kaname|鹿目圆]]`、`[[Homura Akemi|晓美焰]]`、`[[Sayaka Miki|美树沙耶香]]`、`[[Mami Tomoe|巴麻美]]`、`[[Kyoko Sakura|佐仓杏子]]`、`[[Nagisa Momoe|百江渚]]`、`[[Kyubey|丘比]]`
5. 严格输出 JSON 对象：
   {"events": [{"date": "YYYY-MM-DD", "source_id": 1, "summary_md": "单行简体中文快讯正文（不含句末来源链接与句号外的编号）"}]}
   若全部不符合收录标准或均已覆盖，输出 `{"events": []}`。
"""


# 常见港台繁简兜底纠偏表（防止模型偶发漏转繁中 RSS 词汇）
TRAD_TO_SIMP_PAIRS: list[tuple[str, str]] = [
    ("魔法少女小圓", "魔法少女小圆"),
    ("瓦爾普吉斯的迴天", "魔女之夜的回天"),
    ("魔女之夜的迴天", "魔女之夜的回天"),
    ("劇場版", "剧场版"),
    ("叛逆的物語", "叛逆的物语"),
    ("起始的物語", "起始的物语"),
    ("永遠的物語", "永远的物语"),
    ("鹿目圓", "鹿目圆"),
    ("曉美焰", "晓美焰"),
    ("美樹沙耶香", "美树沙耶香"),
    ("佐倉杏子", "佐仓杏子"),
    ("蒼樹梅", "苍树梅"),
    ("虛淵玄", "虚渊玄"),
    ("梶浦由記", "梶浦由记"),
    ("劇團狗咖哩", "剧团狗咖喱"),
    ("迷宮茶會", "迷宫茶会"),
    ("主題咖啡廳", "主题咖啡厅"),
    ("期間限定", "期间限定"),
    ("主辦", "主办"),
    ("舉辦", "举办"),
    ("橫濱", "横滨"),
    ("開幕", "开幕"),
    ("開跑", "开启"),
    ("聯動", "联动"),
    ("聯名", "联名"),
    ("視覺圖", "视觉图"),
    ("預售", "预售"),
    ("台灣", "台湾"),
    ("馬來西亞", "马来西亚"),
    ("菲律賓", "菲律宾"),
    ("韓國", "韩国"),
    ("法國", "法国"),
    ("德國", "德国"),
    ("繪製", "绘制"),
]


def _normalize_zh_summary(text: str) -> str:
    s = text
    for trad, simp in TRAD_TO_SIMP_PAIRS:
        s = s.replace(trad, simp)
    # 修正模型偶发颠倒的日文姓氏顺序左链
    for wrong, right in (
        ("[[Kaname Madoka|", "[[Madoka Kaname|"),
        ("[[Akemi Homura|", "[[Homura Akemi|"),
        ("[[Miki Sayaka|", "[[Sayaka Miki|"),
        ("[[Tomoe Mami|", "[[Mami Tomoe|"),
        ("[[Sakura Kyoko|", "[[Kyoko Sakura|"),
        ("[[Momoe Nagisa|", "[[Nagisa Momoe|"),
    ):
        s = s.replace(wrong, right)
    # 清理模型偶发自行生成的 news.google.com 跳转链接，保留显示文本
    s = re.sub(r"\[([^\]]+)\]\(https?://news\.google\.com/[^)\s]+\)", r"\1", s, flags=re.IGNORECASE)
    # 清理模型偶发残留的末尾引用编号如 [12]
    s = re.sub(r"\s*\[\d+\]\s*([。！？]?)$", r"\1", s)
    return s.strip()


def curate_candidates_with_gemini(
    candidates: list[NewsCandidate],
    existing_recent: list[str],
    primary_model: str = DEFAULT_MODEL,
    fetcher: HttpFetcher | None = None,
) -> list[tuple[tuple[int, int, int], str]] | None:
    """调用 Gemini 对未处理候选集做编审过滤与多源合并。
    返回:
      - list[(ymd, summary_md)]：编审成功（可能为空列表，表示全部被判定为杂讯/重复）；
      - None：未配置 GEMINI_API_KEY 或 API 调用失败（调用方此时不应将候选写入 seen_sources.json）。
    """
    if not candidates:
        return []

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("未检测到环境变量 GEMINI_API_KEY，跳过 AI 编审（本次不推进 seen_sources.json）。")
        return None

    from google import genai
    from google.genai import types

    today_utc = datetime.now(timezone.utc).date()
    capped = candidates[:100]
    chunk_size = 25
    models_to_try = [primary_model, *(m for m in FALLBACK_MODELS if m != primary_model)]
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=90000))

    curated: list[tuple[tuple[int, int, int], str]] = []
    rolling_existing = list(existing_recent)

    for c_start in range(0, len(capped), chunk_size):
        batch = capped[c_start : c_start + chunk_size]
        cand_lines = [
            f"[{idx}] date={c.iso_date} | source={c.publisher} | title={c.title}"
            for idx, c in enumerate(batch, 1)
        ]
        existing_block = "\n".join(rolling_existing[-25:]) if rolling_existing else "(暂无)"

        user_prompt = (
            f"今天日期：{today_utc.isoformat()}\n\n"
            "【已有动态列表（若候选与之属同一事件或同一地区定档请直接跳过，避免重复）】\n"
            f"{existing_block}\n\n"
            f"【本批待编审候选列表（共 {len(batch)} 条）】\n"
            + "\n".join(cand_lines)
        )

        raw_json_text = ""
        for model_name in models_to_try:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=EDITORIAL_SYSTEM_PROMPT,
                        temperature=0.15,
                        response_mime_type="application/json",
                    ),
                )
                raw_json_text = (resp.text or "").strip()
                if raw_json_text:
                    logger.info(
                        "Gemini (%s) 编审分片 [%d~%d/%d] 完成。",
                        model_name,
                        c_start + 1,
                        c_start + len(batch),
                        len(capped),
                    )
                    break
            except Exception as exc:
                logger.warning("Gemini 模型 %s 调用异常: %s", model_name, exc)

        if not raw_json_text:
            logger.error("所有可用 Gemini 模型均调用失败，中止本次更新。")
            return None

        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json_text.strip(), flags=re.IGNORECASE)
        try:
            parsed = json.loads(cleaned)
        except Exception as exc:
            logger.error("Gemini 返回的 JSON 解析失败 (%s): %s", exc, cleaned[:300])
            return None

        events_raw = parsed.get("events", []) if isinstance(parsed, dict) else []
        if not isinstance(events_raw, list):
            return None

        for ev in events_raw:
            if not isinstance(ev, dict):
                continue
            dt_str = str(ev.get("date", "")).strip()
            summary = re.sub(r"\s+", " ", str(ev.get("summary_md", "")).strip()).lstrip("-* ").strip()
            summary = _normalize_zh_summary(summary)
            if not summary:
                continue

            src_cand: NewsCandidate | None = None
            raw_sid = ev.get("source_id")
            if isinstance(raw_sid, int) and 1 <= raw_sid <= len(batch):
                src_cand = batch[raw_sid - 1]
            elif isinstance(raw_sid, str) and raw_sid.strip().isdigit():
                sid_int = int(raw_sid.strip())
                if 1 <= sid_int <= len(batch):
                    src_cand = batch[sid_int - 1]

            dt_obj: date | None = None
            m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", dt_str)
            if m:
                try:
                    dt_obj = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                except ValueError:
                    dt_obj = None

            # 若模型误填了未来活动日（> 今天），强制纠偏回该新闻源条目的真实发布日期
            if (dt_obj is None or dt_obj > today_utc) and src_cand is not None:
                dt_obj = src_cand.pub_date
            if dt_obj is None or dt_obj > today_utc:
                continue

            # 由程序确定性拼接来源标注：
            # - 尝试将 Google News 跳转链解析为原始媒体直链；解析失败则回退保留原链；
            # - 统一在句末输出为 [来源 ↗](url)，与离线版 .news-src-link 圆角徽章保持一致。
            if src_cand is not None and "](" not in summary:
                summary = re.sub(r"[（(]\s*来源[：:][^）)]*[）)]\s*$", "", summary).rstrip("；; ")
                if not summary.endswith(("。", "！", "？")):
                    summary = f"{summary}。"

                raw_url = (src_cand.url or "").strip()
                final_url = raw_url
                is_google_redirect = (
                    src_cand.source.startswith("GoogleNews")
                    or "news.google.com" in raw_url.lower()
                )
                if raw_url and is_google_redirect and fetcher is not None:
                    resolved = resolve_google_news_url(fetcher, raw_url)
                    if resolved:
                        logger.info("已解析直链 (%s) -> %s", src_cand.publisher, resolved)
                        final_url = resolved
                    else:
                        logger.warning("直链解析未命中，回退保留原链 (%s)", src_cand.publisher)

                if final_url:
                    summary = f"{summary}[来源 ↗]({final_url})"
            elif not summary.endswith(("。", "！", "？")):
                summary = f"{summary}。"

            curated.append(((dt_obj.year, dt_obj.month, dt_obj.day), summary))
            rolling_existing.append(f"[{dt_obj.isoformat()}] {summary}")

    return curated


# ==================== JSONP 编译输出 ====================

def parse_news_md_to_payload(md_text: str) -> dict[str, Any]:
    """解析 news_zh.md 为结构化 JSON 对象（供生成 news_latest.js）。"""
    pinned_lines, by_ymd = parse_structured_news_md(md_text)
    sections = [
        {"date": f"{yr}年{mo}月{dy}日", "items": by_ymd[(yr, mo, dy)]}
        for yr, mo, dy in sorted(by_ymd.keys(), reverse=True)
        if by_ymd[(yr, mo, dy)]
    ]
    return {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "pinned": "\n".join(pinned_lines),
        "sections": sections,
    }


def _read_existing_jsonp_payload(js_path: Path) -> dict[str, Any] | None:
    if not js_path.exists():
        return None
    try:
        raw = js_path.read_text(encoding="utf-8")
        m = EXISTING_JSONP_RE.search(raw)
        if not m:
            return None
        parsed = json.loads(m.group(1))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def write_news_jsonp(
    payload: dict[str, Any],
    out_path: Path = NEWS_JS_FILE,
    *,
    force: bool = False,
) -> bool:
    """写出 JSONP 风格的 news_latest.js（转义 </ 与 U+2028/U+2029，无实质变更时不刷时间戳）。"""
    existing = _read_existing_jsonp_payload(out_path)
    if (
        not force
        and existing is not None
        and existing.get("pinned") == payload.get("pinned")
        and existing.get("sections") == payload.get("sections")
        and existing.get("updated_at")
    ):
        payload = {**payload, "updated_at": existing["updated_at"]}

    json_str = json.dumps(payload, ensure_ascii=False, indent=2)
    json_str = (
        json_str.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    js_content = (
        f"window.__MADOKA_REMOTE_NEWS__ = {json_str};\n"
        'if (typeof window !== "undefined" && typeof window.__onMadokaRemoteNews === "function") {\n'
        "  window.__onMadokaRemoteNews(window.__MADOKA_REMOTE_NEWS__);\n"
        "}\n"
    )

    if out_path.exists() and not force:
        try:
            if out_path.read_text(encoding="utf-8") == js_content:
                logger.info("%s 内容无变化，跳过重写（保持 git 工作区干净）。", out_path.name)
                return False
        except Exception:
            pass

    tmp = out_path.with_suffix(".js.tmp")
    tmp.write_text(js_content, encoding="utf-8")
    tmp.replace(out_path)
    logger.info(
        "已生成 %s（%d 组日期，%.2f KB）。",
        out_path.name,
        len(payload.get("sections", [])),
        out_path.stat().st_size / 1024.0,
    )
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="多源抓取 + Gemini 编审去重 + 编译魔圆 Wiki 中文 News JSONP。")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只读试跑模式：执行多源抓取、初筛与 AI 编审预览，但不写入任何本地文件",
    )
    parser.add_argument(
        "--build-only",
        action="store_true",
        help="跳过网络抓取，仅将当前 news_zh.md 编译为 news_latest.js",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="指定回溯天数（默认：首次运行自动回溯 60 天并覆盖 2026-10-15 至今；日常运行 14 天）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使内容未变也强制刷新 news_latest.js 的 updated_at 时间戳",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"Gemini 编审模型名（默认 {DEFAULT_MODEL}）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    existing_md = NEWS_MD_FILE.read_text(encoding="utf-8", errors="replace") if NEWS_MD_FILE.exists() else ""

    if args.build_only:
        payload = parse_news_md_to_payload(existing_md)
        if args.dry_run:
            logger.info("[DRY-RUN] --build-only 解析完成：%d 组日期。", len(payload.get("sections", [])))
            return 0
        write_news_jsonp(payload, NEWS_JS_FILE, force=args.force)
        return 0

    seen_map = load_seen_sources(SEEN_SOURCES_FILE)
    today_utc = datetime.now(timezone.utc).date()
    if args.days is not None:
        cutoff_date = today_utc - timedelta(days=max(1, args.days))
    elif not seen_map:
        cutoff_date = min(today_utc - timedelta(days=60), INITIAL_BACKFILL_FLOOR)
        logger.info("首次初始化去重状态：自动启用深度回溯窗口（自 %s 起）。", cutoff_date.isoformat())
    else:
        cutoff_date = today_utc - timedelta(days=14)

    fetcher = HttpFetcher()
    all_candidates: list[NewsCandidate] = []
    all_candidates.extend(fetch_source_official(fetcher))
    all_candidates.extend(fetch_source_google_rss(fetcher))
    all_candidates.extend(fetch_source_wiki_news(fetcher))

    unseen_candidates, skipped_seen, skipped_noise = filter_candidates(
        all_candidates,
        seen_map,
        cutoff_date,
    )
    logger.info(
        "多源汇总：共抓取 %d 条 | 窗口 (%s~今) 内跳过已见 %d 条、规则过滤杂讯 %d 条 -> 待编审新候选 %d 条。",
        len(all_candidates),
        cutoff_date.isoformat(),
        skipped_seen,
        skipped_noise,
        len(unseen_candidates),
    )

    pinned_lines, by_ymd = parse_structured_news_md(existing_md)

    if unseen_candidates:
        existing_recent = extract_recent_existing_items(by_ymd, limit=15)
        curated = curate_candidates_with_gemini(
            unseen_candidates,
            existing_recent,
            primary_model=args.model,
            fetcher=fetcher,
        )

        if args.dry_run:
            print("=" * 72)
            print(f"  [DRY-RUN] 多源新闻 AI 编审预览（未写入文件）")
            print(f"  回溯起点: {cutoff_date.isoformat()} | 新候选: {len(unseen_candidates)} 条 -> AI 精选: {0 if curated is None else len(curated)} 条")
            print("=" * 72)
            if curated:
                for (yr, mo, dy), summary in sorted(curated, key=lambda x: x[0], reverse=True):
                    print(f"  ### {yr}年{mo}月{dy}日")
                    print(f"  - {summary}")
            print("=" * 72)
            return 0

        if curated is not None:
            added_count = 0
            for ymd, summary in curated:
                bucket = by_ymd.setdefault(ymd, [])
                if summary not in bucket:
                    bucket.append(summary)
                    added_count += 1

            if added_count > 0:
                updated_md = render_structured_news_md(pinned_lines, by_ymd)
                tmp_md = NEWS_MD_FILE.with_suffix(".md.tmp")
                tmp_md.write_text(updated_md, encoding="utf-8")
                tmp_md.replace(NEWS_MD_FILE)
                existing_md = updated_md
                logger.info("AI 编审新增收录 %d 条重要动态，已按日期倒序写入 %s。", added_count, NEWS_MD_FILE.name)
            else:
                logger.info("本批 %d 条新候选经 AI 编审均为常规杂讯或已覆盖事件，news_zh.md 无需改动。", len(unseen_candidates))

            # 仅在 Gemini 成功完成编审后才将本轮候选记入 seen_sources.json，防止下次重复消耗额度
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            for c in unseen_candidates[:100]:
                seen_map[c.fingerprint] = {
                    "date": c.iso_date,
                    "source": c.source,
                    "title": c.title[:100],
                    "seen_at": now_str,
                }
            save_seen_sources(seen_map, SEEN_SOURCES_FILE)
            logger.info("已更新去重状态库 %s（累计记录 %d 条）。", SEEN_SOURCES_FILE.name, len(seen_map))
    else:
        if args.dry_run:
            logger.info("[DRY-RUN] 无未处理新候选，无需调用 Gemini。")
            return 0
        logger.info("无未处理新候选，跳过 Gemini API 调用。")

    payload = parse_news_md_to_payload(existing_md)
    write_news_jsonp(payload, NEWS_JS_FILE, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())

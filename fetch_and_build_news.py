#!/usr/bin/env python3
r"""云端定时抓译 + JSONP 编译脚本（用于 GitHub Actions 自动维护 madoka-wiki-news-feed）。

功能：
1. 从 https://wiki.puella-magi.net/w/api.php 抓取最新 News 页面源码；
   - 仅当环境变量存在代理（HTTP_PROXY / HTTPS_PROXY / ALL_PROXY）时使用代理，云端 GitHub Actions 默认直连；
   - 使用 curl_cffi(impersonate="chrome") 原生浏览器指纹与配套 UA，避免自定义 UA 触发站点 403 WAF。
2. 过滤常规 Magia Exedra / 魔法纪录日常抽卡与常规活动刷屏消息，保留剧场版、动画、漫画、官方活动、设定集与重要 IP 动态。
3. 与同目录 news_zh.md 比对：仅当原站出现本地尚无的新日期分组时，才读取环境变量 GEMINI_API_KEY
   调用 Gemini（默认 gemini-3.5-flash-lite）翻译为简体中文，并增量插入置顶条之后（完整保留历史手动编辑内容）。
4. 将 news_zh.md 解析并编译为同目录的 news_latest.js（JSONP 风格，零依赖）；
   若内容较已有 news_latest.js 无实质变化，则保持原 updated_at 不变，避免 GitHub Actions 每日产生无意义空提交。

用法：
  python fetch_and_build_news.py                # 抓取原站 -> 增量翻译合并 -> 按需编译 news_latest.js
  python fetch_and_build_news.py --build-only   # 仅从当前 news_zh.md 编译 news_latest.js
  python fetch_and_build_news.py --force        # 强制刷新 news_latest.js 的 updated_at 时间戳
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
NEWS_MD_FILE = BASE_DIR / "news_zh.md"
NEWS_JS_FILE = BASE_DIR / "news_latest.js"
API_URL = "https://wiki.puella-magi.net/w/api.php"
DEFAULT_MODEL = "gemini-3.5-flash-lite"

NEWS_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
NEWS_GACHA_SPAM_RE = re.compile(
    r"(?:[345]✦\s*Kioku|Exclusive\s+[45]✦|Kioku,|fate\s+weave|Event\s+Quest|Heartphial|"
    r"Main\s+Story\s+chapter.*Magia\s+Exedra|Magia\s+Exedra\s+(?:Event|Kioku|Main\s+Quest)|"
    r"questline\s+for\s+\[\[(?:Puella\s+Magi\s+Madoka\s+Magica\s+)?Magia\s+Exedra|"
    r"released\s+in\s+\[\[(?:Puella\s+Magi\s+Madoka\s+Magica\s+)?Magia\s+(?:Exedra|Record)\b|"
    r"Exedra\s+Crisis|Link\s+Raid|trading\s+token|Score\s+Attack|Tower\s+Event|"
    r"Mirror\s+Ranking|Kimochi|Doppel\s+of\b)",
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


def _get_env_proxies() -> dict[str, str] | None:
    """仅当环境变量显式配置了代理时返回代理字典（云端 GitHub Actions 无需代理）。"""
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
    return proxies or None


def fetch_raw_wiki_news(max_retries: int = 3) -> str:
    """从 Puella Magi Wiki 拉取 News 页面原始 Wikitext（优先 curl_cffi 浏览器指纹，带退避重试）。"""
    payload = {
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": "News",
        "format": "json",
        "formatversion": "2",
    }
    base_headers = {
        "Accept": "application/json, text/html, application/xhtml+xml, application/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    }
    proxies = _get_env_proxies()

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            try:
                from curl_cffi import requests as curl_requests

                # 注意：不覆盖 User-Agent，保持 curl_cffi Chrome TLS 指纹与原生 Chrome UA 完全一致，避免触发 403 WAF
                with curl_requests.Session(impersonate="chrome", proxies=proxies) as sess:
                    resp = sess.post(API_URL, data=payload, headers=base_headers, timeout=30)
                    if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_retries:
                        wait_s = 2.0**attempt
                        logger.warning("HTTP %d，%.1fs 后重试 (%d/%d)...", resp.status_code, wait_s, attempt, max_retries)
                        time.sleep(wait_s)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
            except ImportError:
                import requests

                fallback_headers = {
                    **base_headers,
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                }
                resp = requests.post(API_URL, data=payload, headers=fallback_headers, proxies=proxies, timeout=30)
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_retries:
                    wait_s = 2.0**attempt
                    logger.warning("HTTP %d，%.1fs 后重试 (%d/%d)...", resp.status_code, wait_s, attempt, max_retries)
                    time.sleep(wait_s)
                    continue
                resp.raise_for_status()
                data = resp.json()

            if "error" in data:
                raise RuntimeError(f"MediaWiki API error: {data['error']}")
            pages = data.get("query", {}).get("pages", [])
            if not pages or pages[0].get("missing"):
                return ""
            revs = pages[0].get("revisions", [])
            return revs[0].get("slots", {}).get("main", {}).get("content", "") if revs else ""
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                wait_s = 2.0**attempt
                logger.warning("拉取 News 异常 (%s)，%.1fs 后重试 (%d/%d)...", exc, wait_s, attempt, max_retries)
                time.sleep(wait_s)

    raise RuntimeError(f"多次重试后仍无法拉取原站 News: {last_exc}") from last_exc


def _wikitext_news_item_to_md(raw_item: str) -> str:
    """将单条 MediaWiki News 文本转为标准 Markdown（保留 [[...]] 站内双链与外链）。"""
    s = raw_item.lstrip(":").strip()
    # {{Nihongo|English|日本語|...}} -> English（日本語）
    s = re.sub(
        r"\{\{\s*Nihongo\s*\|\s*([^|}]+)\|\s*([^|}]+)(?:\|[^}]*)?\}\}",
        r"\1（\2）",
        s,
        flags=re.IGNORECASE,
    )
    # 跨维基链接 [[wikipedia:Foo|Bar]] -> Bar
    s = re.sub(r"\[\[\s*(?:wikipedia|w)\s*:[^|\]]+\|([^\]]+)\]\]", r"\1", s, flags=re.IGNORECASE)
    s = re.sub(r"\[\[\s*(?:wikipedia|w)\s*:([^\]]+)\]\]", r"\1", s, flags=re.IGNORECASE)
    # 外部链接 [https://... label] -> [label](https://...)，裸外链 [https://...] -> [链接](https://...)
    s = re.sub(r"\[(https?://[^\s\]]+)\s+([^\]]+)\]", r"[\2](\1)", s)
    s = re.sub(r"\[(https?://[^\s\]]+)\]", r"[链接](\1)", s)
    # 粗体与斜体
    s = re.sub(r"'''''(.+?)'''''", r"**\1**", s)
    s = re.sub(r"'''(.+?)'''", r"**\1**", s)
    s = re.sub(r"''(.+?)''", r"*\1*", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _parse_news_date(
    default_year: int,
    raw_date: str,
    *,
    in_explicit_year: bool,
    today_utc: date,
) -> tuple[tuple[int, int, int] | None, str]:
    """解析类似 'October 14th' 的日期，自动处理跨年（1 月初顶栏仍残留上一年 12 月条目）场景。"""
    m = re.match(r"^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?", raw_date.strip())
    if not m:
        return None, ""
    month = NEWS_MONTH_MAP.get(m.group(1).lower())
    if not month:
        return None, ""
    day = int(m.group(2))
    if m.group(3):
        yr = int(m.group(3))
    else:
        yr = default_year
        if not in_explicit_year:
            try:
                cand_date = date(yr, month, day)
                if cand_date > today_utc + timedelta(days=7):
                    yr -= 1
            except ValueError:
                return None, ""
    try:
        date(yr, month, day)
    except ValueError:
        return None, ""
    return (yr, month, day), f"{yr}年{month}月{day}日"


def _extract_existing_news_dates(news_text: str) -> tuple[set[str], tuple[int, int, int] | None]:
    existing_headings: set[str] = set()
    latest_ymd: tuple[int, int, int] | None = None
    for m in re.finditer(r"^###\s+(\d{4})年(\d{1,2})月(\d{1,2})日\s*$", news_text, flags=re.MULTILINE):
        yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        existing_headings.add(f"{yr}年{mo}月{dy}日")
        ymd = (yr, mo, dy)
        if latest_ymd is None or ymd > latest_ymd:
            latest_ymd = ymd
    return existing_headings, latest_ymd


def find_new_wiki_news_sections(
    raw_content: str,
    existing_md: str,
) -> list[tuple[tuple[int, int, int], str, list[str]]]:
    """解析原站 News，过滤手游刷屏消息，返回本地 news_zh.md 尚无的新日期分组。"""
    if not raw_content:
        return []
    existing_headings, latest_ymd = _extract_existing_news_dates(existing_md)
    clean = re.sub(r"<!--.*?-->", "", raw_content, flags=re.DOTALL)

    today_utc = datetime.now(timezone.utc).date()
    cur_year = today_utc.year
    in_explicit_year = False
    cur_ymd: tuple[int, int, int] | None = None
    cur_heading = ""
    grouped: dict[str, tuple[tuple[int, int, int], list[str]]] = {}

    for ln in clean.splitlines():
        s = ln.strip()
        ym = re.match(r"^==\s*(\d{4})\s*==$", s)
        if ym:
            cur_year = int(ym.group(1))
            in_explicit_year = True
            continue
        if s.startswith(";"):
            cur_ymd, cur_heading = _parse_news_date(
                cur_year,
                s[1:],
                in_explicit_year=in_explicit_year,
                today_utc=today_utc,
            )
            continue
        if s.startswith(":") and cur_ymd and cur_heading:
            if cur_heading in existing_headings:
                continue
            if latest_ymd is not None and cur_ymd < latest_ymd:
                continue
            raw_item = s[1:].strip()
            if not raw_item or NEWS_GACHA_SPAM_RE.search(raw_item):
                continue
            md_item = _wikitext_news_item_to_md(raw_item)
            if md_item:
                if cur_heading not in grouped:
                    grouped[cur_heading] = (cur_ymd, [])
                if md_item not in grouped[cur_heading][1]:
                    grouped[cur_heading][1].append(md_item)

    result = [(ymd, heading, items) for heading, (ymd, items) in grouped.items() if items]
    result.sort(key=lambda x: x[0], reverse=True)
    return result


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    m = re.match(r"^```(?:markdown|md)?\s*\r?\n(.*?)\r?\n```\s*$", s, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else s


def translate_news_block(md_block: str, model: str = DEFAULT_MODEL) -> str:
    """仅在存在新增条目时读取 GEMINI_API_KEY 并调用 Gemini 翻译为简体中文。"""
    if not md_block.strip():
        return md_block
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("未检测到环境变量 GEMINI_API_KEY，新增新闻将暂保留英文 Markdown。")
        return md_block

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=60000))
        prompt = (
            "请将以下《魔法少女小圆》Wiki 最新新闻 Markdown 片段翻译为自然流畅的简体中文。\n"
            "严格要求：\n"
            "1. 保留所有 `### YYYY年M月D日` 三级标题与 `- ` 列表结构；\n"
            "2. 严禁修改 `[[Target|Display]]` 双链竖线左侧的英文 Target，仅可翻译右侧 Display；\n"
            "3. 保留所有 `[文字](https://...)` 外链 URL，仅翻译链接文字；\n"
            "4. 专有名词统一：Walpurgisnacht: Rising -> 魔女之夜的回天，Rebellion -> 叛逆的物语，Madoka Magica -> 魔法少女小圆；\n"
            "5. 仅输出译文，不加任何解释或代码块围栏。\n\n"
            + md_block
        )
        resp = client.models.generate_content(model=model, contents=prompt)
        translated = _strip_code_fence(resp.text or "")
        if translated and "### " in translated and "- " in translated:
            logger.info("Gemini (%s) 翻译新增新闻成功。", model)
            return translated
        logger.warning("Gemini 返回格式不符合预期，保留原 Markdown 兜底。")
    except Exception as exc:
        logger.warning("Gemini 翻译失败，将保留英文 Markdown 兜底: %s", exc)
    return md_block


def merge_new_sections_into_md(
    existing_md: str,
    pending_sections: list[tuple[tuple[int, int, int], str, list[str]]],
    model: str = DEFAULT_MODEL,
) -> str:
    """将新增新闻块翻译并插入置顶焦点之后，完整保留原有历史手动编辑内容。"""
    if not pending_sections:
        return existing_md
    new_blocks: list[str] = []
    for _, heading, items in pending_sections:
        lines = [f"### {heading}", *(f"- {it}" for it in items)]
        new_blocks.append("\n".join(lines))

    translated_new_md = translate_news_block("\n\n".join(new_blocks), model=model).strip()
    if not existing_md.strip():
        return translated_new_md + "\n"

    lines = existing_md.splitlines()
    insert_idx = 0
    while insert_idx < len(lines) and (lines[insert_idx].lstrip().startswith(">") or lines[insert_idx].strip() == ""):
        insert_idx += 1
    prefix = "\n".join(lines[:insert_idx]).strip()
    suffix = "\n".join(lines[insert_idx:]).lstrip("\r\n")
    parts = [p for p in (prefix, translated_new_md, suffix) if p]
    return "\n\n".join(parts).rstrip() + "\n"


def parse_news_md_to_payload(md_text: str) -> dict[str, Any]:
    """解析 news_zh.md 为结构化 JSON 对象（供生成 news_latest.js）。"""
    pinned_lines: list[str] = []
    sections: list[dict[str, Any]] = []
    cur_date: str | None = None
    cur_items: list[str] = []

    for ln in md_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith(">") and cur_date is None and not sections:
            p_text = s.lstrip(">").strip()
            if p_text:
                pinned_lines.append(p_text)
            continue
        h3_m = re.match(r"^###\s+(.+?)\s*$", s)
        if h3_m:
            if cur_date is not None and cur_items:
                sections.append({"date": cur_date, "items": cur_items})
            cur_date = h3_m.group(1).strip()
            cur_items = []
            continue
        li_m = re.match(r"^[-*]\s+(.+?)\s*$", s)
        if li_m:
            if cur_date is None:
                cur_date = "最新动态"
            cur_items.append(li_m.group(1).strip())

    if cur_date is not None and cur_items:
        sections.append({"date": cur_date, "items": cur_items})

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
    # 防止任何旧内核浏览器对行分隔符或闭合标签解析异常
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
    parser = argparse.ArgumentParser(description="抓取并编译 Puella Magi Wiki 中文 News JSONP 数据源。")
    parser.add_argument(
        "--build-only",
        action="store_true",
        help="跳过网络抓取，仅将当前 news_zh.md 编译为 news_latest.js",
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
        help=f"Gemini 翻译模型名（默认 {DEFAULT_MODEL}）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    existing_md = NEWS_MD_FILE.read_text(encoding="utf-8", errors="replace") if NEWS_MD_FILE.exists() else ""

    if not args.build_only:
        try:
            raw_wiki = fetch_raw_wiki_news()
            pending = find_new_wiki_news_sections(raw_wiki, existing_md)
            if pending:
                total_new = sum(len(items) for _, _, items in pending)
                logger.info("检测到原站新增 %d 组（共 %d 条）非手游 News，开始增量翻译与合并...", len(pending), total_new)
                updated_md = merge_new_sections_into_md(existing_md, pending, model=args.model)
                tmp_md = NEWS_MD_FILE.with_suffix(".md.tmp")
                tmp_md.write_text(updated_md, encoding="utf-8")
                tmp_md.replace(NEWS_MD_FILE)
                existing_md = updated_md
            else:
                logger.info("原站暂无新增非手游 News，跳过 Gemini 调用并保持 news_zh.md 不变。")
        except Exception as exc:
            logger.error("抓取原站 News 失败: %s（仍将校验本地 news_latest.js）", exc)

    payload = parse_news_md_to_payload(existing_md)
    write_news_jsonp(payload, NEWS_JS_FILE, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())

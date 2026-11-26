"""Сайты конкурентов и упоминания в сети: загрузка страниц, разбор HTML, sitemap.xml, RSS и выдача Яндекса.

Страницы берутся бережно: robots.txt соблюдается, ответ не больше нескольких мегабайт, пауза между запросами к
одному сайту. В заголовках — общее имя клиента, без данных о владельце дашборда.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import quote_plus, urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests

USER_AGENT = "Mozilla/5.0 (compatible; SiteMonitor/1.0)"
PAGE_LIMIT = 3_000_000       # байт страницы
SITEMAP_LIMIT = 30_000_000   # байт sitemap (распакованного)
SITEMAP_URLS = 50_000
SITEMAP_FILES = 30
PAUSE = 1.0                  # секунд между запросами к одному сайту
YANDEX_SEARCH_URL = "https://searchapi.api.cloud.yandex.net/v2/web/search"
MSK = ZoneInfo("Europe/Moscow")  # время в выдаче Яндекса


class WebError(RuntimeError):
    pass


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"})
    return s


def fetch(s: requests.Session, url: str, limit: int = PAGE_LIMIT, timeout: float = 25) -> tuple[int, bytes, str]:
    """Статус, тело (не больше limit байт) и итоговый адрес после редиректов."""
    try:
        with s.get(url, timeout=timeout, stream=True, allow_redirects=True) as resp:
            body = bytearray()
            for chunk in resp.iter_content(65536):
                body += chunk
                if len(body) > limit:
                    break
            return resp.status_code, bytes(body[:limit]), resp.url
    except requests.RequestException as exc:
        raise WebError(f"{urlsplit(url).netloc}: {reason(exc)}") from exc


def reason(exc: requests.RequestException) -> str:
    """Причина сбоя по-русски, без длинных адресов и стека."""
    if isinstance(exc, requests.exceptions.SSLError):
        return "не удалось установить защищённое соединение — сайт недоступен из этой сети или заблокирован"
    if isinstance(exc, requests.exceptions.Timeout):
        return "не ответил вовремя"
    if isinstance(exc, requests.exceptions.TooManyRedirects):
        return "слишком много перенаправлений"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "нет соединения — сайт недоступен из этой сети"
    return type(exc).__name__


def _decode(body: bytes) -> str:
    head = body[:2000].decode("ascii", "ignore").lower()
    m = re.search(r"charset=[\"']?([\w-]+)", head)
    for enc in ([m.group(1)] if m else []) + ["utf-8", "cp1251"]:
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


class Robots:
    """robots.txt по сайтам: что можно забирать нашему клиенту."""

    def __init__(self, s: requests.Session):
        self.s = s
        self.cache: dict[str, RobotFileParser | None] = {}
        self.sitemaps: dict[str, list[str]] = {}

    def _parser(self, url: str) -> RobotFileParser | None:
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self.cache:
            try:
                status, body, _ = fetch(self.s, root + "/robots.txt", limit=500_000, timeout=15)
            except WebError:
                status, body = 0, b""
            if status == 200:
                rp = RobotFileParser()
                lines = _decode(body).splitlines()
                rp.parse(lines)
                self.cache[root] = rp
                self.sitemaps[root] = [ln.split(":", 1)[1].strip() for ln in lines
                                       if ln.lower().startswith("sitemap:") and ":" in ln]
            else:
                self.cache[root] = None  # robots.txt нет — ограничений нет
                self.sitemaps[root] = []
        return self.cache[root]

    def allowed(self, url: str) -> bool:
        rp = self._parser(url)
        return rp is None or rp.can_fetch(USER_AGENT, url)

    def sitemap_urls(self, site: str) -> list[str]:
        self._parser(site)
        parts = urlsplit(site)
        root = f"{parts.scheme}://{parts.netloc}"
        return self.sitemaps.get(root) or [root + "/sitemap.xml"]


# ----- страница -----

BLOCK = {"p", "div", "li", "ul", "ol", "tr", "td", "th", "br", "section", "article", "header", "footer", "nav",
         "h1", "h2", "h3", "h4", "h5", "h6", "table", "form", "main", "aside", "dd", "dt", "option", "button", "label"}
SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}
PRICE = re.compile(r"(\d{1,3}(?:[   ]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:₽|руб\b|руб\.|р\.)", re.IGNORECASE)


@dataclass
class Page:
    status: int
    url: str
    title: str = ""
    description: str = ""
    h1: str = ""
    lines: list[str] = field(default_factory=list)
    links: int = 0
    prices: list[float] = field(default_factory=list)

    @property
    def words(self) -> int:
        return sum(len(x.split()) for x in self.lines)

    @property
    def text_hash(self) -> str:
        return hashlib.sha256("\n".join(self.lines).encode()).hexdigest()


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.in_title = self.in_h1 = False
        self.title, self.h1, self.description = [], [], ""
        self.lines: list[str] = []
        self.cur: list[str] = []
        self.links = 0

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self.cur)).strip()
        self.cur = []
        if len(text) >= 3 and (not self.lines or self.lines[-1] != text):
            self.lines.append(text[:300])

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self.skip += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "h1" and not self.h1:
            self.in_h1 = True
        elif tag == "meta":
            a = dict(attrs)
            if (a.get("name") or "").lower() == "description" and not self.description:
                self.description = re.sub(r"\s+", " ", a.get("content") or "").strip()[:500]
        elif tag == "a" and dict(attrs).get("href"):
            self.links += 1
        if tag in BLOCK:
            self._flush()

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(self.skip - 1, 0)
        elif tag == "title":
            self.in_title = False
        elif tag == "h1":
            self.in_h1 = False
        if tag in BLOCK:
            self._flush()

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_title:
            self.title.append(data)
            return
        if self.in_h1:
            self.h1.append(data)
        self.cur.append(data)


def parse_page(status: int, url: str, body: bytes) -> Page:
    p = _PageParser()
    p.feed(_decode(body))
    p._flush()
    lines = p.lines[:3000]
    prices = sorted({_price(m) for m in PRICE.finditer("\n".join(lines))} - {0.0})[:200]
    return Page(status, url, re.sub(r"\s+", " ", "".join(p.title)).strip()[:500], p.description,
                re.sub(r"\s+", " ", "".join(p.h1)).strip()[:500], lines, p.links, prices)


def _price(m: re.Match) -> float:
    whole = re.sub(r"\D", "", m.group(1))
    return float(f"{whole}.{m.group(2)}" if m.group(2) else whole) if whole else 0.0


# ----- sitemap -----

def _xml(body: bytes) -> ET.Element | None:
    if body[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
                body = gz.read(SITEMAP_LIMIT)
        except OSError:
            return None
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def sitemap(s: requests.Session, robots: Robots, site: str) -> list[str] | None:
    """Адреса страниц из sitemap (с индексами sitemap); None — sitemap нет или не читается."""
    queue, seen_files, urls = list(robots.sitemap_urls(site)), set(), []
    found = False
    while queue and len(seen_files) < SITEMAP_FILES and len(urls) < SITEMAP_URLS:
        url = queue.pop(0)
        if url in seen_files:
            continue
        seen_files.add(url)
        try:
            status, body, _ = fetch(s, url, limit=SITEMAP_LIMIT, timeout=40)
        except WebError:
            continue
        root = _xml(body) if status == 200 else None
        if root is None:
            continue
        found = True
        for loc in root.iter():
            if _local(loc.tag) != "loc" or not (loc.text or "").strip():
                continue
            parent_is_index = _local(root.tag) == "sitemapindex"
            (queue if parent_is_index else urls).append(loc.text.strip())
        time.sleep(PAUSE)
    return sorted(set(urls))[:SITEMAP_URLS] if found else None


# ----- упоминания -----

@dataclass(frozen=True)
class Mention:
    url: str
    title: str
    snippet: str
    published: datetime | None
    source: str


def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def parse_rss(body: bytes, source: str) -> list[Mention]:
    root = _xml(body)
    if root is None or _local(root.tag) not in ("rss", "feed", "RDF"):
        raise WebError(f"{source}: ответ не похож на RSS")
    out = []
    for item in root.iter():
        if _local(item.tag) not in ("item", "entry"):
            continue
        fields = {_local(c.tag): (c.text or "").strip() for c in item}
        link = fields.get("link") or next((c.get("href") for c in item if _local(c.tag) == "link"), "") or ""
        published = None
        for key in ("pubDate", "published", "updated"):
            if fields.get(key):
                try:
                    published = parsedate_to_datetime(fields[key])
                except (TypeError, ValueError):
                    try:
                        published = datetime.fromisoformat(fields[key])
                    except ValueError:
                        published = None
                break
        if link:
            out.append(Mention(link, _strip_tags(fields.get("title", ""))[:300],
                               _strip_tags(fields.get("description") or fields.get("summary", ""))[:500], published, source))
    return out


def google_news(s: requests.Session, query: str) -> list[Mention]:
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ru&gl=RU&ceid=RU:ru"
    status, body, _ = fetch(s, url, limit=5_000_000)
    if status != 200:
        raise WebError(f"Google Новости: HTTP {status}")
    return parse_rss(body, "google_news")


def bing(s: requests.Session, query: str) -> list[Mention]:
    url = f"https://www.bing.com/search?q={quote_plus(query)}&format=rss&setlang=ru&cc=RU&count=50"
    status, body, _ = fetch(s, url, limit=5_000_000)
    if status != 200:
        raise WebError(f"Bing: HTTP {status}")
    return parse_rss(body, "bing")


def parse_yandex_xml(raw: bytes) -> list[Mention]:
    root = _xml(raw)
    if root is None:
        raise WebError("Яндекс: ответ не похож на XML выдачи")
    error = next((e for e in root.iter() if _local(e.tag) == "error"), None)
    if error is not None:
        if (error.get("code") or "") == "15":  # ничего не найдено
            return []
        raise WebError(f"Яндекс: {''.join(error.itertext()).strip()[:200]}")
    out = []
    for doc in root.iter():
        if _local(doc.tag) != "doc":
            continue
        parts = {_local(c.tag): c for c in doc}
        url = (parts["url"].text or "").strip() if "url" in parts else ""
        title = "".join(parts["title"].itertext()).strip() if "title" in parts else ""
        passages = " ".join("".join(p.itertext()).strip() for p in doc.iter() if _local(p.tag) == "passage")
        published = None
        if "modtime" in parts and parts["modtime"].text:
            try:
                published = datetime.strptime(parts["modtime"].text.strip(), "%Y%m%dT%H%M%S").replace(tzinfo=MSK)
            except ValueError:
                published = None
        if url:
            out.append(Mention(url, title[:300], passages[:500], published, "yandex"))
    return out


def yandex(s: requests.Session, api_key: str, folder_id: str, query: str, region: int = 225) -> list[Mention]:
    """Поиск Яндекса через Yandex Search API (тот же ключ и каталог, что у Вордстата), свежие — первыми."""
    headers = {"Authorization": f"Api-Key {api_key}"} if api_key else {}
    body = {
        "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query},
        "sortSpec": {"sortMode": "SORT_MODE_BY_TIME", "sortOrder": "SORT_ORDER_DESC"},
        "groupSpec": {"groupMode": "GROUP_MODE_FLAT", "groupsOnPage": "50", "docsInGroup": "1"},
        "maxPassages": "2", "region": str(region), "l10n": "LOCALIZATION_RU", "folderId": folder_id,
        "responseFormat": "FORMAT_XML",
    }
    try:
        resp = s.post(YANDEX_SEARCH_URL, json=body, headers=headers, timeout=60)
    except requests.RequestException as exc:
        raise WebError(f"Яндекс: {reason(exc)}") from exc
    if resp.status_code != 200:
        hint = " — нужна роль search-api.webSearch.user у ключа" if resp.status_code in (401, 403) else ""
        raise WebError(f"Яндекс: HTTP {resp.status_code}{hint}: {resp.text[:200]}")
    raw = resp.json().get("rawData") or ""
    return parse_yandex_xml(base64.b64decode(raw)) if raw else []


def same_site(url: str, site: str) -> bool:
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    own = urlsplit(site if "//" in site else f"https://{site}").netloc.lower().removeprefix("www.")
    return bool(own) and (host == own or host.endswith("." + own))


def homepage(site: str) -> str:
    site = site.strip()
    if not site:
        return ""
    if "//" not in site:
        site = "https://" + site
    parts = urlsplit(site)
    return f"{parts.scheme}://{parts.netloc}/"


def absolute(base: str, url: str) -> str:
    return urljoin(base, url.strip())

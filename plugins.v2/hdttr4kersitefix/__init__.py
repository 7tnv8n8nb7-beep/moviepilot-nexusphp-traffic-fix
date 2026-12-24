# -*- coding: utf-8 -*-
"""
站点用户数据解析修复（MoviePilot v2.15.x）：
  1) 峨嵋派 empornium.sx —— 魔改 Gazelle，首页 header 统计块 + user.php 用户页 + 做种列表页
  2) 核弹头 hd-torrents.org —— TBDev，首页 Welcome back/Rank/Ratio/↑↓流量/Bonus +
     usercp.php?uid= 用户面板（Uploaded/Downloaded/Joined on/Seed Bonus Points）
  3) Torr9 / TR4KER tr4ker.net —— Laravel SPA，GET /api/me（uploaded/bonus_upload/
     downloaded/bonus_download/money 等），并支持首页 DOM 兜底

实现方式：挂钩 IndexerModule.refresh_userdata，按站点域名分发给对应解析器。
原始 refresh_userdata 保存在 IndexerModule._site_userdata_orig_refresh（类属性），
用于其余站点透传，避免多个插件互相包装或模块 reload 后递归/失效。
"""
import inspect
import json
import re
import sys
import traceback
from datetime import datetime
from typing import Optional
from urllib.parse import urljoin, urlparse

from app.plugins import _PluginBase
from app.utils.string import StringUtils

_LAST_DIAG = {}
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_ORIG_ATTR = "_site_userdata_orig_refresh"
_TR4KER_ALIASES = ("tr4ker.net", "www.tr4ker.net", "tr4cker.net", "www.tr4cker.net")
_TR4KER_CANONS = ("torr9.net", "www.torr9.net")

_UNIT_MULT = {
    "B": 1,
    "KB": 1024, "KIB": 1024,
    "MB": 1024 ** 2, "MIB": 1024 ** 2,
    "GB": 1024 ** 3, "GIB": 1024 ** 3,
    "TB": 1024 ** 4, "TIB": 1024 ** 4,
    "PB": 1024 ** 5, "PIB": 1024 ** 5,
    "EB": 1024 ** 6,
}


def _record(diag: dict):
    global _LAST_DIAG
    _LAST_DIAG = diag
    try:
        from app.log import logger
        logger.info(f"SiteUserDataFix: {diag}")
    except Exception:
        pass


def _lxml_html(text: str):
    try:
        from lxml import etree
        return etree.HTML(text or "")
    except Exception:
        return None


def _text(node) -> str:
    if node is None:
        return ""
    try:
        return " ".join(node.xpath("string(.)").split())
    except Exception:
        return ""


def _fsize_bytes(value) -> Optional[int]:
    """把 '1.085 TiB' / '11.74 GiB' / '1,111.30 GB' / 数值 统一转为字节数（按 1024 进制）。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    s = " ".join(str(value).split())
    if not s:
        return None
    m = re.search(r"([\d,.]+)\s*([KMGTPE]?i?B)?", s, re.I)
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", ""))
    except Exception:
        return None
    unit = (m.group(2) or "B").upper()
    return int(num * _UNIT_MULT.get(unit, 1))


def _to_float(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    s = str(value or "").strip().replace(",", "")
    if not s:
        return 0.0
    if "∞" in s or s.lower() in ("inf", "infini", "infinity"):
        return 0.0
    try:
        return float(s)
    except Exception:
        try:
            return float(StringUtils.str_float(s) or 0.0)
        except Exception:
            return 0.0


def _to_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value or "").strip()
    if not s:
        return 0
    m = re.fullmatch(r"([\d,]+)\s*bytes", s, re.I)
    if m:
        return int(m.group(1).replace(",", ""))
    try:
        return int(float(s.replace(",", "")))
    except Exception:
        try:
            return int(StringUtils.num_filesize(s) or 0)
        except Exception:
            return 0


def _to_int_num(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        try:
            return int(float(s))
        except Exception:
            return 0
    return _fsize_bytes(s) or 0


def _parse_join_at(value) -> Optional[str]:
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%b %d %Y, %H:%M", "%B %d %Y, %H:%M", "%b %d %Y %H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return s


def _http_get_ex(url: str, site: dict, timeout: int = 30, accept: str = None, extra_headers: dict = None,
                 use_proxy: Optional[bool] = None):
    """使用 MP 的 RequestUtils 抓取页面/接口，返回 (status, text, err)。"""
    try:
        from app.utils.http import RequestUtils
        from app.core.config import settings
    except Exception:
        return None, "", "import_error"

    if use_proxy is None:
        use_proxy = bool(site.get("proxy"))
    proxies = getattr(settings, "PROXY", None) if use_proxy else None
    headers = {
        "User-Agent": site.get("ua") or DEFAULT_UA,
        "Accept": accept or "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,fr;q=0.7",
    }
    if extra_headers:
        headers.update(extra_headers)
    try:
        res = RequestUtils(
            cookies=site.get("cookie") or None,
            timeout=timeout,
            proxies=proxies,
            headers=headers,
        ).get_res(url=url)
    except Exception as e:
        return None, "", f"{type(e).__name__}: {str(e)[:180]}"
    if res is None:
        return None, "", "res=None(连接失败/超时/DNS/代理异常，RequestUtils 未返回响应)"
    status = getattr(res, "status_code", None)
    err = None
    if status is None or (isinstance(status, int) and status >= 400):
        try:
            snippet = re.sub(r"\s+", " ", (res.text or ""))[:160]
        except Exception:
            snippet = ""
        err = f"HTTP {status}: {snippet}" if snippet else f"HTTP {status}"
    return status, (res.text or ""), err


def _http_get(url: str, site: dict, timeout: int = 30, accept: str = None, extra_headers: dict = None):
    status, text, _err = _http_get_ex(url, site, timeout=timeout, accept=accept, extra_headers=extra_headers)
    return status, text


# ===========================================================================
# 1) 峨嵋派 empornium.sx（魔改 Gazelle）
# ===========================================================================

def _bytes_from_title(title: Optional[str]) -> Optional[int]:
    if not title:
        return None
    m = re.search(r"([\d,]+)\s*bytes", title, re.I)
    if m:
        return int(m.group(1).replace(",", ""))
    m = re.fullmatch(r"\s*([\d.]+\s*[KMGTPE]?i?B)\s*", title, re.I)
    if m:
        try:
            return int(StringUtils.num_filesize(m.group(1)) or 0)
        except Exception:
            return None
    return None


def _parse_emp_home_page(html_text: str, diag: dict) -> dict:
    out = {}
    html = _lxml_html(html_text)
    if html is None:
        diag["home_error"] = "html parse failed"
        return out

    links = html.xpath('//a[contains(@href,"user.php?id=") and contains(@class,"username")]')
    if not links:
        links = html.xpath('//a[contains(@href,"user.php?id=")]')
    for a in links:
        href = a.get("href") or ""
        m = re.search(r"user\.php\?id=(\d+)", href)
        name = _text(a)
        if m and name:
            out["userid"] = m.group(1)
            out["username"] = name
            break

    def _stat_by_kind(kind: str):
        anchors = html.xpath(
            f'//a[contains(@href,"type={kind}")]/parent::td/following-sibling::td[1]')
        if not anchors:
            return None, None
        cell = anchors[0]
        titles = cell.xpath('.//span/@title')
        if titles:
            b = _bytes_from_title(titles[0])
            if b is not None:
                return b, titles[0]
        txt = _text(cell)
        m = re.search(r"([\d,.]+\s*[KMGTPE]?i?B)", txt)
        if m:
            try:
                return int(StringUtils.num_filesize(m.group(1)) or 0), m.group(0)
            except Exception:
                return None, txt
        return None, txt or None

    up, up_raw = _stat_by_kind("seeding")
    dn, dn_raw = _stat_by_kind("leeching")
    out["upload"] = up
    out["download"] = dn
    diag["home_upload_raw"] = up_raw
    diag["home_download_raw"] = dn_raw

    credits = html.xpath('//span[@id="stats_credits"]/text()')
    if credits:
        out["bonus"] = _to_float(credits[0])
    return out


def _parse_emp_user_page(html_text: str, diag: dict) -> dict:
    out = {}
    html = _lxml_html(html_text)
    if html is None:
        diag["user_error"] = "html parse failed"
        return out
    li_texts = []
    for li in html.xpath("//li"):
        t = _text(li)
        if t:
            li_texts.append(t)
    for t in li_texts:
        if t.startswith("Uploaded:") and out.get("upload") is None:
            m = re.match(r"Uploaded:\s*([\d,.]+\s*[KMGTPE]?i?B)", t, re.I)
            if m:
                try:
                    out["upload"] = int(StringUtils.num_filesize(m.group(1)) or 0)
                except Exception:
                    pass
        elif t.startswith("Downloaded:") and out.get("download") is None:
            m = re.match(r"Downloaded:\s*([\d,.]+\s*[KMGTPE]?i?B)", t, re.I)
            if m:
                try:
                    out["download"] = int(StringUtils.num_filesize(m.group(1)) or 0)
                except Exception:
                    pass
        elif t.startswith("Ratio:") and out.get("ratio") is None:
            m = re.match(r"Ratio:\s*(.+)", t)
            if m:
                val = m.group(1).strip()
                if "∞" in val or "inf" in val.lower():
                    out["ratio"] = None
                else:
                    out["ratio"] = _to_float(val)
        elif t.startswith("Class:") and not out.get("user_level"):
            out["user_level"] = t.split(":", 1)[1].strip()

    joined = html.xpath('//li[starts-with(normalize-space(.),"Joined:")]//span/@title')
    if joined:
        out["join_at"] = _parse_join_at(joined[0])
    else:
        for t in li_texts:
            if t.startswith("Joined:"):
                out["join_at"] = _parse_join_at(t.split(":", 1)[1].strip())
                break
    diag["user_parsed"] = {k: out.get(k) for k in ("upload", "download", "ratio", "user_level", "join_at")}
    return out


def _parse_emp_torrent_count(html_text: str) -> int:
    if not html_text:
        return 0
    if "No torrents found" in html_text:
        return 0
    html = _lxml_html(html_text)
    if html is None:
        return 0
    rows = html.xpath('//table[contains(@id,"torrent")]//tr[position()>1]')
    if not rows:
        rows = html.xpath('//table[contains(@class,"torrent")]//tr[position()>1]')
    return len(rows)


def _is_emp_site(site: dict) -> bool:
    blob = f"{site.get('domain') or ''} {site.get('url') or ''}".lower()
    return "empornium.sx" in blob or "empornium" in blob


def _refresh_empornium(site: dict) -> tuple:
    diag = {"stage": "refresh", "site": site.get("name"), "domain": site.get("domain"),
            "adapter": "empornium", "schema": site.get("schema")}
    base_url = site.get("url") or "https://www.empornium.sx/"
    if not base_url.endswith("/"):
        base_url += "/"
    status, home_html = _http_get(base_url, site)
    diag["home_status"] = status
    diag["home_len"] = len(home_html or "")
    if not home_html:
        diag["error"] = "首页获取失败（Cookie/UA 过期、Cloudflare 或网络问题）"
        return None, diag

    parsed = _parse_emp_home_page(home_html, diag)
    uid = parsed.get("userid")
    if uid:
        try:
            st2, user_html = _http_get(urljoin(base_url, f"user.php?id={uid}"), site)
            diag["user_status"] = st2
            diag["user_len"] = len(user_html or "")
            if user_html:
                detail = _parse_emp_user_page(user_html, diag)
                for k, v in detail.items():
                    if v is not None and (parsed.get(k) is None or k in ("user_level", "join_at")):
                        parsed[k] = v
        except Exception:
            diag["user_error"] = traceback.format_exc()[-500:]

    if not parsed.get("username") and not parsed.get("userid"):
        diag["error"] = "首页未找到登录用户链接（可能 Cookie 失效或页面结构变化）"
        return None, diag

    if uid:
        try:
            _, seed_html = _http_get(urljoin(base_url, f"torrents.php?type=seeding&userid={uid}"), site)
            parsed["seeding"] = _parse_emp_torrent_count(seed_html)
            _, leech_html = _http_get(urljoin(base_url, f"torrents.php?type=leeching&userid={uid}"), site)
            parsed["leeching"] = _parse_emp_torrent_count(leech_html)
        except Exception:
            diag["torrent_count_error"] = traceback.format_exc()[-300:]

    upload = _to_int(parsed.get("upload"))
    download = _to_int(parsed.get("download"))
    ratio = parsed.get("ratio")
    if ratio is None:
        ratio = round(upload / download, 3) if download > 0 else 0.0
    parsed["upload"] = upload
    parsed["download"] = download
    parsed["ratio"] = float(ratio)

    diag["parsed"] = {k: parsed.get(k) for k in (
        "userid", "username", "user_level", "join_at", "upload", "download",
        "ratio", "bonus", "seeding", "leeching")}
    diag["success"] = True
    return _build_site_userdata(site, parsed), diag


# ===========================================================================
# 2) 核弹头 HD-Torrents（TBDev）
# ===========================================================================

def _parse_hdt_home(html_text: str, diag: dict) -> dict:
    out = {}
    html = _lxml_html(html_text)
    if html is None:
        diag["home_error"] = "html parse failed"
        return out
    body_text = " ".join(html.xpath("string(.)").split())

    m = re.search(r"Welcome back,\s*(.+?)\s*\(", body_text)
    if m:
        out["username"] = m.group(1).strip()
    m = re.search(r"usercp\.php\?uid=(\d+)", html_text)
    if m:
        out["userid"] = m.group(1)

    m = re.search(r"Rank:\s*(.+?)\s+Ratio:", body_text)
    if m:
        out["user_level"] = m.group(1).strip()

    m = re.search(r"Ratio:\s*([\d.,]+|∞|inf(?:ini|inity)?)", body_text, re.I)
    if m:
        out["ratio"] = _to_float(m.group(1))

    m = re.search(r"↑\s*([\d.,]+\s*[KMGTPE]?i?B)", body_text, re.I)
    if m:
        out["upload"] = _fsize_bytes(m.group(1))
        diag["home_upload_raw"] = m.group(1)
    else:
        nodes = html.xpath('//td[contains(@class,"hdgreen")]')
        if nodes:
            t = _text(nodes[0]).lstrip("↑ ").strip()
            out["upload"] = _fsize_bytes(t)
            diag["home_upload_raw"] = t
    m = re.search(r"↓\s*([\d.,]+\s*[KMGTPE]?i?B)", body_text, re.I)
    if m:
        out["download"] = _fsize_bytes(m.group(1))
        diag["home_download_raw"] = m.group(1)
    else:
        nodes = html.xpath('//td[contains(@class,"hdred")]')
        if nodes:
            t = _text(nodes[0]).lstrip("↓ ").strip()
            out["download"] = _fsize_bytes(t)
            diag["home_download_raw"] = t

    m = re.search(r'title="Seed"[^>]*>\s*([\d,]+)', html_text)
    if m:
        out["seeding"] = int(m.group(1).replace(",", ""))
    else:
        nodes = html.xpath('//span[@title="Seed"]')
        if nodes:
            out["seeding"] = _to_int_num(_text(nodes[0]))
    m = re.search(r'title="Leech"[^>]*>\s*([\d,]+)', html_text)
    if m:
        out["leeching"] = int(m.group(1).replace(",", ""))
    else:
        nodes = html.xpath('//span[@title="Leech"]')
        if nodes:
            out["leeching"] = _to_int_num(_text(nodes[0]))

    nodes = html.xpath('//a[@href="seedbonus.php"]')
    if nodes:
        out["bonus"] = _to_float(_text(nodes[0]))
    else:
        m = re.search(r"Bonus Points:\s*(?:<[^>]+>\s*)*([\d.,]+)", html_text)
        if m:
            out["bonus"] = _to_float(m.group(1))

    diag["home_parsed"] = {k: out.get(k) for k in (
        "userid", "username", "user_level", "ratio", "upload", "download", "seeding", "leeching", "bonus")}
    return out


def _parse_hdt_usercp(html_text: str, diag: dict) -> dict:
    out = {}
    html = _lxml_html(html_text)
    if html is None:
        diag["usercp_error"] = "html parse failed"
        return out
    for tr in html.xpath("//tr"):
        tds = tr.xpath("./td")
        if len(tds) < 2:
            continue
        label = _text(tds[0]).rstrip(":").strip()
        value = _text(tds[1])
        if not label or not value:
            continue
        if label == "User" and not out.get("username"):
            out["username"] = value
        elif label == "Rank" and not out.get("user_level"):
            out["user_level"] = value
        elif label == "Joined on" and not out.get("join_at"):
            out["join_at"] = _parse_join_at(value)
        elif label == "Downloaded" and out.get("download") is None:
            if re.match(r"^[\d,.]+\s*[KMGTPE]?i?B$", value, re.I):
                out["download"] = _fsize_bytes(value)
                diag["usercp_download_raw"] = value
        elif label == "Uploaded" and out.get("upload") is None:
            if re.match(r"^[\d,.]+\s*[KMGTPE]?i?B$", value, re.I):
                out["upload"] = _fsize_bytes(value)
                diag["usercp_upload_raw"] = value
        elif label == "Ratio" and out.get("ratio") is None:
            out["ratio"] = _to_float(value)
        elif label == "Seed Bonus Points" and out.get("bonus") is None:
            out["bonus"] = _to_float(value)
        elif label == "Last access" and not out.get("last_access"):
            out["last_access"] = value
    diag["usercp_parsed"] = {k: out.get(k) for k in (
        "username", "user_level", "join_at", "download", "upload", "ratio", "bonus")}
    return out


def _is_hdt_site(site: dict) -> bool:
    blob = f"{site.get('domain') or ''} {site.get('url') or ''}".lower()
    return "hd-torrents.org" in blob


def _refresh_hdt(site: dict) -> tuple:
    diag = {"stage": "refresh", "site": site.get("name"), "domain": site.get("domain"), "adapter": "hdt"}
    base_url = site.get("url") or "https://hd-torrents.org/"
    if not base_url.endswith("/"):
        base_url += "/"
    status, home_html = _http_get(base_url, site)
    diag["home_status"] = status
    diag["home_len"] = len(home_html or "")
    if not home_html:
        diag["error"] = "首页获取失败（站点不可达 / Cookie 失效 / 代理异常）"
        return None, diag

    parsed = _parse_hdt_home(home_html, diag)
    if not parsed.get("username"):
        diag["error"] = "首页未识别到登录用户（Cookie 可能已失效）"
        return None, diag

    uid = parsed.get("userid")
    if uid:
        try:
            st2, uhtml = _http_get(urljoin(base_url, f"usercp.php?uid={uid}"), site)
            diag["usercp_status"] = st2
            diag["usercp_len"] = len(uhtml or "")
            if uhtml:
                detail = _parse_hdt_usercp(uhtml, diag)
                for k, v in detail.items():
                    if v is None:
                        continue
                    if k in ("user_level", "join_at", "upload", "download", "bonus"):
                        parsed[k] = v
                    elif not parsed.get(k):
                        parsed[k] = v
        except Exception:
            diag["usercp_error"] = traceback.format_exc()[-500:]

    upload = _to_int_num(parsed.get("upload"))
    download = _to_int_num(parsed.get("download"))
    ratio = parsed.get("ratio")
    if ratio is None:
        ratio = round(upload / download, 3) if download > 0 else 0.0
    parsed["upload"] = upload
    parsed["download"] = download
    parsed["ratio"] = float(ratio)
    parsed["bonus"] = float(parsed.get("bonus") or 0.0)
    parsed["seeding"] = int(parsed.get("seeding") or 0)
    parsed["leeching"] = int(parsed.get("leeching") or 0)

    diag["parsed"] = {k: parsed.get(k) for k in (
        "userid", "username", "user_level", "join_at", "upload", "download",
        "ratio", "bonus", "seeding", "leeching")}
    diag["success"] = True
    return _build_site_userdata(site, parsed), diag


# ===========================================================================
# 3) Torr9 / TR4KER（Laravel SPA，/api/me）
# ===========================================================================

def _is_tr4ker_site(site: dict) -> bool:
    blob = f"{site.get('domain') or ''} {site.get('url') or ''} {site.get('name') or ''}".lower()
    return any(k in blob for k in ("tr4ker", "torr9", "tr4cker"))


def _collect_dicts(obj, depth: int = 0, acc: list = None) -> list:
    if acc is None:
        acc = []
    if not isinstance(obj, dict) or depth > 4:
        return acc
    for key in ("data", "user", "account", "profile", "me", "attributes", "result"):
        val = obj.get(key)
        if isinstance(val, dict):
            _collect_dicts(val, depth + 1, acc)
    acc.append(obj)
    return acc


def _dicts_get(dicts: list, keys: tuple):
    for d in dicts:
        lower = {str(k).lower(): v for k, v in d.items()}
        for k in keys:
            if k in lower and lower[k] is not None:
                return lower[k]
    return None


def _tr4ker_value_to_str(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        for k in ("name", "label", "title", "value", "slug"):
            if isinstance(val.get(k), str) and val[k].strip():
                return val[k].strip()
        return json.dumps(val, ensure_ascii=False)[:60]
    if isinstance(val, list):
        names = []
        for x in val:
            s = _tr4ker_value_to_str(x)
            if s:
                names.append(s)
        return ", ".join(names)[:80] if names else ""
    return str(val)


def _parse_tr4ker_me(payload: dict, diag: dict) -> dict:
    out = {}
    dicts = _collect_dicts(payload)
    diag["me_keys"] = sorted({str(k) for d in dicts for k in d.keys()})[:80]

    out["username"] = _tr4ker_value_to_str(_dicts_get(dicts, (
        "username", "name", "pseudo", "login", "user_name", "display_name", "nickname"))) or None
    uid_val = _dicts_get(dicts, ("user_id", "uid", "id"))
    out["userid"] = _tr4ker_value_to_str(uid_val) or None

    up_base = _dicts_get(dicts, ("uploaded", "upload", "upload_bytes", "total_uploaded", "uploaded_bytes"))
    up_bonus = _dicts_get(dicts, ("bonus_upload", "bonus_uploaded", "upload_bonus", "gift_upload"))
    dn_base = _dicts_get(dicts, ("downloaded", "download", "download_bytes", "total_downloaded", "downloaded_bytes"))
    dn_bonus = _dicts_get(dicts, ("bonus_download", "bonus_downloaded", "download_bonus", "gift_download"))

    upload = _to_int_num(up_base) + _to_int_num(up_bonus)
    download = _to_int_num(dn_base) + _to_int_num(dn_bonus)
    if up_base is not None or up_bonus is not None:
        out["upload"] = upload
    if dn_base is not None or dn_bonus is not None:
        out["download"] = download

    money = _dicts_get(dicts, ("money", "credits", "credit", "tokens", "token", "points", "bonus", "seedbonus", "balance"))
    if money is not None:
        out["bonus"] = _to_float(money)

    ratio = _dicts_get(dicts, ("ratio", "share_ratio"))
    if ratio is not None:
        out["ratio"] = _to_float(ratio)

    joined = _dicts_get(dicts, ("created_at", "joined_at", "join_at", "created", "registered_at", "inscription", "register_at"))
    if joined is not None:
        out["join_at"] = _parse_join_at(joined)

    level = _dicts_get(dicts, ("role", "class", "grade", "rank", "level", "group", "title", "badge", "user_class"))
    lvl_str = _tr4ker_value_to_str(level)
    if lvl_str:
        out["user_level"] = lvl_str

    seeding = _dicts_get(dicts, ("seeding", "seeders", "seeding_count", "active_seeding", "seed_count", "seeds"))
    if seeding is not None:
        out["seeding"] = _to_int_num(seeding)
    leeching = _dicts_get(dicts, ("leeching", "leechers", "leeching_count", "active_leeching", "leech_count", "leeches"))
    if leeching is not None:
        out["leeching"] = _to_int_num(leeching)

    diag["me_parsed"] = {k: out.get(k) for k in (
        "userid", "username", "user_level", "join_at", "upload", "download",
        "ratio", "bonus", "seeding", "leeching")}
    return out


def _parse_tr4ker_dom_fallback(html_text: str, diag: dict) -> dict:
    out = {}
    if not html_text:
        return out
    try:
        text = re.sub(r"<[^>]+>", " ", html_text)
        text = " ".join(text.split())
    except Exception:
        text = html_text
    m = re.search(r"RATIO\s*[:=]?\s*(∞|inf(?:ini|inity)?|\d{1,4}(?:[.,]\d+)?)", text, re.I)
    if m:
        out["ratio"] = _to_float(m.group(1))
    diag["dom_fallback"] = {"ratio": out.get("ratio"), "text_len": len(text)}
    return out


def _tr4ker_base_candidates(site: dict) -> list:
    """TR4KER 域名迁移（tr4ker.net <-> torr9.net）：主域名失败时自动尝试另一个。"""
    raw = str(site.get("url") or "").strip()
    if raw and "://" not in raw:
        raw = "https://" + raw
    if not raw:
        raw = "https://tr4ker.net/"
    if not raw.endswith("/"):
        raw += "/"
    cands = [raw]
    try:
        p = urlparse(raw)
        host = (p.hostname or "").lower()
        alt = None
        if "tr4ker" in host or "tr4cker" in host:
            alt = "torr9.net"
        elif "torr9" in host:
            alt = "tr4ker.net"
        if alt:
            cands.append(f"{p.scheme or 'https'}://{alt}/")
    except Exception:
        pass
    out = []
    for c in cands:
        if c not in out:
            out.append(c)
    return out


def _tr4ker_try_base(base_url: str, site: dict) -> tuple:
    """对单个基地址尝试 GET /api/me，返回 (parsed, info)。代理失败时自动直连重试一次。"""
    info = {"base": base_url}
    api_url = urljoin(base_url, "api/me")
    extra = {"X-Requested-With": "XMLHttpRequest", "Referer": base_url}
    status, body, err = _http_get_ex(
        api_url, site, timeout=20,
        accept="application/json, text/plain, */*", extra_headers=extra,
    )
    if status is None and site.get("proxy"):
        status2, body2, err2 = _http_get_ex(
            api_url, site, timeout=20, use_proxy=False,
            accept="application/json, text/plain, */*", extra_headers=extra,
        )
        info["me_direct_status"] = status2
        info["me_direct_len"] = len(body2 or "")
        if err2:
            info["me_direct_err"] = err2
        if status2 is not None:
            status, body, err = status2, body2, err2
    info["me_status"] = status
    info["me_len"] = len(body or "")
    if err:
        info["me_err"] = err
    payload = None
    if body:
        try:
            payload = json.loads(body)
        except Exception:
            try:
                payload = json.loads(body.strip().lstrip("\ufeff"))
            except Exception:
                payload = None
    parsed = {}
    if isinstance(payload, dict):
        local_diag = {}
        parsed = _parse_tr4ker_me(payload, local_diag)
        info["me_keys"] = local_diag.get("me_keys")
        info["me_parsed"] = local_diag.get("me_parsed")
    elif body:
        info["me_head"] = re.sub(r"\s+", " ", body)[:220]
    return parsed, info


def _tr4ker_meaningful(parsed: dict) -> bool:
    return any(parsed.get(k) is not None for k in ("upload", "download", "ratio", "bonus", "username", "user_level"))


def _refresh_tr4ker(site: dict) -> tuple:
    diag = {"stage": "refresh", "site": site.get("name"), "domain": site.get("domain"), "adapter": "tr4ker"}
    parsed = {}
    attempts = []
    primary_base = None
    for base_url in _tr4ker_base_candidates(site):
        if primary_base is None:
            primary_base = base_url
        try:
            cur_parsed, info = _tr4ker_try_base(base_url, site)
        except Exception:
            cur_parsed, info = {}, {"base": base_url, "error": traceback.format_exc()[-300:]}
        attempts.append(info)
        if _tr4ker_meaningful(cur_parsed):
            parsed = cur_parsed
            break
        if not parsed and cur_parsed:
            parsed = cur_parsed
    diag["attempts"] = attempts
    if attempts:
        first = attempts[0]
        diag["me_status"] = first.get("me_status")
        diag["me_len"] = first.get("me_len")
        if first.get("me_keys"):
            diag["me_keys"] = first.get("me_keys")
        if first.get("me_parsed"):
            diag["me_parsed"] = first.get("me_parsed")
        if first.get("me_head"):
            diag["me_head"] = first.get("me_head")

    if not _tr4ker_meaningful(parsed):
        diag["me_error"] = "GET /api/me 未返回有效 JSON（可能未登录/Cookie 失效或站点不可达）"
        try:
            hst, home_html, herr = _http_get_ex(primary_base, site, timeout=20)
            if hst is None and site.get("proxy"):
                hst2, home_html2, herr2 = _http_get_ex(primary_base, site, timeout=20, use_proxy=False)
                diag["home_direct_status"] = hst2
                if hst2 is not None:
                    hst, home_html, herr = hst2, home_html2, herr2
                elif herr2:
                    diag["home_direct_err"] = herr2
            diag["home_status"] = hst
            diag["home_len"] = len(home_html or "")
            if herr:
                diag["home_err"] = herr
            if home_html:
                parsed = _parse_tr4ker_dom_fallback(home_html, diag) or parsed
        except Exception:
            diag["home_error"] = traceback.format_exc()[-400:]
        if not parsed.get("username") and parsed.get("upload") is None:
            diag["error"] = "未获取到 TR4KER 用户数据（站点不可达或 Cookie 失效）"
            return None, diag

    if not parsed.get("username") and parsed.get("upload") is None and parsed.get("download") is None \
            and parsed.get("bonus") is None and parsed.get("ratio") is None:
        diag["error"] = "解析结果为空"
        return None, diag

    upload = _to_int_num(parsed.get("upload"))
    download = _to_int_num(parsed.get("download"))
    ratio = parsed.get("ratio")
    if ratio is None:
        ratio = round(upload / download, 3) if download > 0 else 0.0
    parsed["upload"] = upload
    parsed["download"] = download
    parsed["ratio"] = float(ratio)
    parsed["bonus"] = float(parsed.get("bonus") or 0.0)
    parsed["seeding"] = int(parsed.get("seeding") or 0)
    parsed["leeching"] = int(parsed.get("leeching") or 0)

    diag["parsed"] = {k: parsed.get(k) for k in (
        "userid", "username", "user_level", "join_at", "upload", "download",
        "ratio", "bonus", "seeding", "leeching")}
    diag["success"] = True
    return _build_site_userdata(site, parsed), diag


# ===========================================================================
# Torr9 域名别名：让 SitesHelper 把 tr4ker.net 识别为支持的站点
# ===========================================================================

def _domain_only(value) -> str:
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        try:
            s = urlparse(s).netloc or s
        except Exception:
            pass
    return s.split("/")[0].split(":")[0].strip(".")


def _is_tr4ker_alias(domain) -> bool:
    return _domain_only(domain) in _TR4KER_ALIASES


def _get_sites_helper_cls():
    try:
        from app.helper.sites import SitesHelper as _SH
        if isinstance(_SH, type):
            return _SH
    except Exception:
        pass
    try:
        for mod in list(sys.modules.values()):
            try:
                cls = getattr(mod, "SitesHelper", None)
            except Exception:
                continue
            if isinstance(cls, type):
                return cls
    except Exception:
        pass
    return None


def _site_db_payload(domain: str) -> dict:
    """读取 MP 数据库中该站点的完整配置（Cookie/UA/代理等），用于合并到别名索引器。"""
    try:
        from app.db.site_oper import SiteOper
        oper = SiteOper()
        rec = None
        for meth in ("get_by_domain", "get_site_by_domain", "get_site"):
            fn = getattr(oper, meth, None)
            if not callable(fn):
                continue
            try:
                rec = fn(domain)
            except TypeError:
                try:
                    rec = fn(domain=domain)
                except Exception:
                    rec = None
            except Exception:
                rec = None
            if rec is not None:
                break
        if rec is None:
            return {}
        for conv in ("model_dump", "dict"):
            fn = getattr(rec, conv, None)
            if callable(fn):
                try:
                    d = dict(fn())
                    if d:
                        return d
                except Exception:
                    pass
        out = {}
        for k in ("name", "domain", "url", "pri", "rss", "cookie", "ua", "apikey", "token",
                  "proxy", "public", "note", "timeout", "limit_interval", "limit_count",
                  "limit_seconds", "is_active", "downloader"):
            try:
                out[k] = getattr(rec, k, None)
            except Exception:
                pass
        return out
    except Exception:
        return {}


def _alias_indexer_entry(base: dict, domain: str) -> dict:
    entry = dict(base) if isinstance(base, dict) else {}
    db = _site_db_payload(domain)
    for k, v in db.items():
        if v is None:
            continue
        if k in ("id", "schema", "parser", "category", "language", "result_num"):
            continue  # 保留索引器定义本身的字段
        if isinstance(v, str) and not v.strip():
            continue
        entry[k] = v
    entry["domain"] = domain
    entry["url"] = db.get("url") or ("https://" + domain + "/")
    entry["name"] = db.get("name") or entry.get("name") or "Torr9"
    entry.setdefault("id", "torr9")
    if not entry.get("schema"):
        entry["schema"] = "Torr9"
    return entry


def _patched_get_indexer(self, domain, *args, **kwargs):
    cls = type(self)
    orig = getattr(cls, "_sitefix_orig_get_indexer", None)
    d = _domain_only(domain)
    if orig is not None and _is_tr4ker_alias(d):
        base = None
        for canon in _TR4KER_CANONS:
            try:
                base = orig(self, canon, *args, **kwargs)
            except Exception:
                base = None
            if isinstance(base, dict):
                break
        try:
            return _alias_indexer_entry(base or {}, d)
        except Exception:
            return base
    if orig is not None:
        return orig(self, domain, *args, **kwargs)
    return None


async def _patched_async_get_indexer(self, domain, *args, **kwargs):
    cls = type(self)
    orig = getattr(cls, "_sitefix_orig_async_get_indexer", None)
    d = _domain_only(domain)
    if orig is not None and _is_tr4ker_alias(d):
        base = None
        for canon in _TR4KER_CANONS:
            try:
                base = orig(self, canon, *args, **kwargs)
                if inspect.isawaitable(base):
                    base = await base
            except Exception:
                base = None
            if isinstance(base, dict):
                break
        try:
            return _alias_indexer_entry(base or {}, d)
        except Exception:
            return base
    if orig is not None:
        res = orig(self, domain, *args, **kwargs)
        if inspect.isawaitable(res):
            res = await res
        return res
    return None


def apply_sites_patch() -> bool:
    """挂钩 SitesHelper.get_indexer / async_get_indexer：tr4ker.net 别名 -> torr9.net 定义 + 本站配置。"""
    sh = _get_sites_helper_cls()
    if sh is None:
        return False
    try:
        cur = getattr(sh, "get_indexer", None)
        if callable(cur):
            if getattr(cur, "_sitefix_wrapper", False):
                orig = getattr(cur, "_sitefix_orig", None)
            else:
                orig = cur
            if orig is not None and orig is not _patched_get_indexer:
                setattr(sh, "_sitefix_orig_get_indexer", orig)
            sh.get_indexer = _patched_get_indexer
            _patched_get_indexer._sitefix_orig = getattr(sh, "_sitefix_orig_get_indexer", None)
        cur_a = getattr(sh, "async_get_indexer", None)
        if callable(cur_a):
            if getattr(cur_a, "_sitefix_wrapper", False):
                orig_a = getattr(cur_a, "_sitefix_orig", None)
            else:
                orig_a = cur_a
            if orig_a is not None and orig_a is not _patched_async_get_indexer:
                setattr(sh, "_sitefix_orig_async_get_indexer", orig_a)
            sh.async_get_indexer = _patched_async_get_indexer
            _patched_async_get_indexer._sitefix_orig = getattr(sh, "_sitefix_orig_async_get_indexer", None)
        _patched_get_indexer._sitefix_wrapper = True
        _patched_async_get_indexer._sitefix_wrapper = True
        return getattr(sh, "get_indexer", None) is _patched_get_indexer
    except Exception:
        try:
            _record({"stage": "sites_patch", "error": traceback.format_exc()[-800:]})
        except Exception:
            pass
        return False


# ===========================================================================
# 通用构建与挂钩
# ===========================================================================

def _build_site_userdata(site: dict, parsed: dict):
    from app.schemas import SiteUserData
    domain = StringUtils.get_url_domain(site.get("url") or site.get("domain") or "")
    return SiteUserData(
        domain=domain,
        userid=str(parsed["userid"]) if parsed.get("userid") is not None else None,
        username=parsed.get("username"),
        user_level=parsed.get("user_level"),
        join_at=parsed.get("join_at"),
        upload=int(parsed.get("upload") or 0),
        download=int(parsed.get("download") or 0),
        ratio=float(parsed.get("ratio") or 0.0),
        bonus=float(parsed.get("bonus") or 0.0),
        seeding=int(parsed.get("seeding") or 0),
        seeding_size=int(parsed.get("seeding_size") or 0),
        seeding_info=[],
        leeching=int(parsed.get("leeching") or 0),
        leeching_size=int(parsed.get("leeching_size") or 0),
        message_unread=0,
        message_unread_contents=[],
        updated_day=datetime.now().strftime("%Y-%m-%d"),
        err_msg=None,
    )


def _call_original(self, site):
    try:
        from app.modules.indexer import IndexerModule
        fn = getattr(IndexerModule, _ORIG_ATTR, None)
        if fn is not None and fn is not _patched_refresh_userdata:
            return fn(self, site)
    except Exception:
        pass
    return None


def _patched_refresh_userdata(self, site):
    """拦截 IndexerModule.refresh_userdata：三站走专用解析，其余站点透传给原始方法。"""
    if isinstance(site, dict):
        try:
            if _is_emp_site(site):
                data, diag = _refresh_empornium(site)
                _record(diag)
                return data
            if _is_hdt_site(site):
                data, diag = _refresh_hdt(site)
                _record(diag)
                return data
            if _is_tr4ker_site(site):
                data, diag = _refresh_tr4ker(site)
                _record(diag)
                return data
        except Exception:
            _record({"stage": "refresh", "error": traceback.format_exc()[-1500:]})
            return None
    return _call_original(self, site)


def _resolve_orig(fn):
    """沿旧包装函数的 __globals__['_ORIG_REFRESH'] 回溯到真正的原始 refresh_userdata。"""
    seen = set()
    cur = fn
    while callable(cur) and id(cur) not in seen:
        seen.add(id(cur))
        g = getattr(cur, "__globals__", None) or {}
        prev = g.get("_ORIG_REFRESH")
        if callable(prev) and prev is not cur:
            cur = prev
            continue
        break
    return cur


def apply_patch() -> bool:
    try:
        from app.modules.indexer import IndexerModule
    except Exception:
        return False
    cur = getattr(IndexerModule, "refresh_userdata", None)
    if cur is None:
        return False
    stored = getattr(IndexerModule, _ORIG_ATTR, None)
    if stored is None:
        setattr(IndexerModule, _ORIG_ATTR, _resolve_orig(cur))
    else:
        fixed = _resolve_orig(stored)
        if fixed is not None and fixed is not stored and fixed is not _patched_refresh_userdata:
            setattr(IndexerModule, _ORIG_ATTR, fixed)
    if IndexerModule.refresh_userdata is not _patched_refresh_userdata:
        IndexerModule.refresh_userdata = _patched_refresh_userdata
    sites_ok = apply_sites_patch()
    try:
        from app.log import logger
        logger.info(f"SiteUserDataFix apply_patch hooked={IndexerModule.refresh_userdata is _patched_refresh_userdata} sites_patched={sites_ok}")
    except Exception:
        pass
    return IndexerModule.refresh_userdata is _patched_refresh_userdata


apply_patch()


class HdtTr4kerSiteFix(_PluginBase):
    plugin_name = "站点用户数据解析修复（峨嵋派/核弹头/Torr9）"
    plugin_desc = "适配峨嵋派、HD-Torrents(核弹头)、TR4KER/Torr9，修复上传/下载/分享率/积分/等级等数据"
    plugin_version = "1.2.1"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "hdttr4kersitefix_"
    plugin_order = 1

    def init_plugin(self, config: dict = None):
        apply_patch()

    def stop_service(self):
        pass

    def get_page(self) -> list:
        return []

    def get_state(self) -> bool:
        return True

    def get_api(self) -> list:
        return [
            {"path": "/status", "endpoint": self.api_status, "methods": ["GET"],
             "auth": "bear", "summary": "查看修复补丁状态"},
        ]

    def get_form(self) -> tuple:
        return [], {}

    def api_status(self) -> dict:
        try:
            from app.modules.indexer import IndexerModule
            hooked = getattr(IndexerModule, "refresh_userdata", None) is _patched_refresh_userdata
            orig = getattr(IndexerModule, _ORIG_ATTR, None)
            orig_name = f"{getattr(orig, '__module__', '')}.{getattr(orig, '__name__', '')}" if orig else None
        except Exception:
            hooked = False
            orig_name = None
        sh = _get_sites_helper_cls()
        sites_patched = bool(sh is not None and getattr(sh, "get_indexer", None) is _patched_get_indexer)
        helper_file = None
        alias_probe = None
        try:
            if sh is not None:
                helper_file = inspect.getsourcefile(sh)
                entry = sh().get_indexer("tr4ker.net")
                if isinstance(entry, dict):
                    alias_probe = {k: entry.get(k) for k in (
                        "id", "name", "domain", "url", "schema", "parser", "public", "proxy")}
                    alias_probe["has_cookie"] = bool(entry.get("cookie"))
                    alias_probe["has_apikey"] = bool(entry.get("apikey"))
                    alias_probe["keys"] = sorted(str(k) for k in entry.keys())[:40]
                else:
                    alias_probe = {"missing": True}
        except Exception:
            alias_probe = {"error": traceback.format_exc()[-500:]}
        return {"patched": hooked, "orig": orig_name, "sites_patched": sites_patched,
                "sites_helper_file": helper_file, "alias_probe": alias_probe,
                "last_diag": _LAST_DIAG}

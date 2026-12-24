# -*- coding: utf-8 -*-
"""
峨嵋派（empornium.sx）站点用户数据解析修复（MoviePilot v2.15.x）。

背景：峨嵋派基于 Gazelle 深度魔改，页面的统计区块（userinfo_stats / info-stat 风格）
与 MP 内置 Gazelle 解析器期望的 DOM（header-uploaded-value、stats_seeding 等）不一致，
导致刷新用户数据时 username / 上传 / 下载 / 分享率全部为空。

方案：挂钩运行时 IndexerModule.refresh_userdata，对 empornium.sx 站点单独抓取
首页（header 统计块）与 user.php?id=<uid> 用户页解析：
- 首页：userid / username / 上传下载（span@title 精确 bytes）/ Credits / 分享率
- 用户页：Class 等级、Joined 注册时间、兜底 Uploaded/Downloaded/Ratio
- 做种/下载列表页：统计 seeding / leeching 数量
解析成功返回 SiteUserData 交给 MP 落库；失败返回 None，避免覆盖已有数据。
"""
import re
import traceback
from datetime import datetime
from typing import Optional
from urllib.parse import urljoin

from app.plugins import _PluginBase
from app.utils.string import StringUtils

_LAST_DIAG = {}
_ORIG_REFRESH = None
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _record(diag: dict):
    global _LAST_DIAG
    _LAST_DIAG = diag
    try:
        from app.log import logger
        logger.info(f"EmporniumSiteFix: {diag}")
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


def _to_int(val) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val or "").strip()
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


def _to_float(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val or "").strip().replace(",", "")
    if not s:
        return 0.0
    try:
        return float(s)
    except Exception:
        try:
            return float(StringUtils.str_float(s) or 0)
        except Exception:
            return 0.0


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


def _parse_join_at(value: str) -> Optional[str]:
    s = (value or "").strip()
    if not s:
        return None
    for fmt in ("%b %d %Y, %H:%M", "%B %d %Y, %H:%M", "%b %d %Y %H:%M",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
    return s


def _parse_home_page(html_text: str, diag: dict) -> dict:
    """解析首页 header 统计块与用户链接。"""
    out = {}
    html = _lxml_html(html_text)
    if html is None:
        diag["home_error"] = "html parse failed"
        return out

    # 当前登录用户：优先 header 中的 a.username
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

    # 上传量 / 下载量：优先取 span@title 的精确字节数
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

    # Credits（对应 MP 的 bonus 魔力值）
    credits = html.xpath('//span[@id="stats_credits"]/text()')
    if credits:
        out["bonus"] = _to_float(credits[0])

    # 分享率兜底（header 的 ratio 显示 ∞ 时按 0 处理）
    return out


def _parse_user_page(html_text: str, diag: dict) -> dict:
    """解析 user.php?id=<uid> 用户页。"""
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


def _parse_torrent_count(html_text: str) -> int:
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


def _http_get(url: str, site: dict, timeout: int = 30):
    """使用 MP 的 RequestUtils 抓取页面，返回 (status, html)。"""
    from app.utils.http import RequestUtils
    from app.core.config import settings

    proxies = getattr(settings, "PROXY", None) if site.get("proxy") else None
    headers = {
        "User-Agent": site.get("ua") or DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    res = RequestUtils(
        cookies=site.get("cookie") or None,
        timeout=timeout,
        proxies=proxies,
        headers=headers,
    ).get_res(url=url)
    if res is None:
        return None, ""
    status = getattr(res, "status_code", None)
    if status not in (200, 500, 403):
        return status, ""
    html = res.text or ""
    try:
        from app.helper.cloudflare import under_challenge
        if under_challenge(html):
            return status, ""
    except Exception:
        pass
    return status, html


def _refresh_empornium(site: dict) -> tuple:
    diag = {
        "stage": "refresh", "site": site.get("name"), "domain": site.get("domain"),
        "schema": site.get("schema"),
    }
    base_url = site.get("url") or "https://www.empornium.sx/"
    if not base_url.endswith("/"):
        base_url += "/"
    status, home_html = _http_get(base_url, site)
    diag["home_status"] = status
    diag["home_len"] = len(home_html or "")
    if not home_html:
        diag["error"] = "首页获取失败（Cookie/UA 过期、Cloudflare 或网络问题）"
        return None, diag

    parsed = _parse_home_page(home_html, diag)
    # 用户页补充等级/加入时间/兜底流量
    uid = parsed.get("userid")
    if uid:
        try:
            st2, user_html = _http_get(urljoin(base_url, f"user.php?id={uid}"), site)
            diag["user_status"] = st2
            diag["user_len"] = len(user_html or "")
            if user_html:
                detail = _parse_user_page(user_html, diag)
                for k, v in detail.items():
                    if v is not None and (parsed.get(k) is None or k in ("user_level", "join_at")):
                        parsed[k] = v
        except Exception:
            diag["user_error"] = traceback.format_exc()[-500:]

    if not parsed.get("username") and not parsed.get("userid"):
        diag["error"] = "首页未找到登录用户链接（可能 Cookie 失效或页面结构变化）"
        return None, diag

    # 做种/下载数量（列表页，轻量）
    if uid:
        try:
            _, seed_html = _http_get(urljoin(base_url, f"torrents.php?type=seeding&userid={uid}"), site)
            parsed["seeding"] = _parse_torrent_count(seed_html)
            _, leech_html = _http_get(urljoin(base_url, f"torrents.php?type=leeching&userid={uid}"), site)
            parsed["leeching"] = _parse_torrent_count(leech_html)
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
    data = _build_site_userdata(site, parsed)
    diag["success"] = True
    return data, diag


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


def _is_target(site: dict) -> bool:
    s = f"{site.get('domain') or ''} {site.get('url') or ''}".lower()
    return "empornium.sx" in s or "empornium" in s


def _patched_refresh_userdata(self, site):
    """拦截 IndexerModule.refresh_userdata：峨嵋派走专用解析，其余站点透传原逻辑。"""
    if isinstance(site, dict) and _is_target(site):
        try:
            data, diag = _refresh_empornium(site)
            _record(diag)
            if data is not None:
                return data
            # 解析失败返回 None，避免把已有数据覆盖成空
            return None
        except Exception:
            _record({"stage": "refresh", "error": traceback.format_exc()[-1500:]})
            return None
    if _ORIG_REFRESH is not None:
        return _ORIG_REFRESH(self, site)
    return None


def apply_patch() -> bool:
    global _ORIG_REFRESH
    try:
        from app.modules.indexer import IndexerModule
    except Exception:
        return False
    cur = getattr(IndexerModule, "refresh_userdata", None)
    if cur is None:
        return False
    if cur is not _patched_refresh_userdata:
        if _ORIG_REFRESH is None:
            _ORIG_REFRESH = cur
        IndexerModule.refresh_userdata = _patched_refresh_userdata
    try:
        from app.log import logger
        logger.info(f"EmporniumSiteFix apply_patch hooked={IndexerModule.refresh_userdata is _patched_refresh_userdata}")
    except Exception:
        pass
    return IndexerModule.refresh_userdata is _patched_refresh_userdata


apply_patch()


class EmporniumSiteFix(_PluginBase):
    plugin_name = "峨嵋派站点数据解析修复"
    plugin_desc = "适配 empornium.sx 魔改 Gazelle 页面，读取上传/下载/分享率/Credits/等级/注册时间"
    plugin_version = "1.0.0"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "emporniumsitefix_"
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
             "auth": "bear", "summary": "查看峨嵋派解析补丁状态"},
            {"path": "/probe", "endpoint": self.api_probe, "methods": ["GET"],
             "auth": "bear", "summary": "探测峨嵋派站点配置"},
        ]

    def get_form(self) -> tuple:
        return [], {}

    def api_status(self) -> dict:
        try:
            from app.modules.indexer import IndexerModule
            hooked = getattr(IndexerModule, "refresh_userdata", None) is _patched_refresh_userdata
        except Exception:
            hooked = False
        return {"patched": hooked, "last_diag": _LAST_DIAG}

    def api_probe(self) -> dict:
        info = {"schema": None, "site": {}}
        try:
            from app.helper.sites import SitesHelper
            idx = SitesHelper().get_indexer("empornium.sx") or {}
            info["site"] = {k: idx.get(k) for k in ("id", "name", "domain", "url", "schema", "proxy") if k in idx}
            info["schema"] = idx.get("schema")
        except Exception:
            info["error"] = traceback.format_exc()[-500:]
        return info

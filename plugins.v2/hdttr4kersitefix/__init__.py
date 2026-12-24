# -*- coding: utf-8 -*-
"""
核弹头（HD-Torrents / hd-torrents.org）与 Torr9（TR4KER / tr4ker.net）站点用户数据解析修复。

1) 核弹头：TBDev 架构，MP 内置解析器把论坛帖里的用户名当成了登录用户，上传/下载/分享率全为 0。
   本插件读取首页的 Welcome back/Rank/Ratio/↑↓ 流量/Seed/Leech/Bonus Points，
   再读取 usercp.php?uid=<uid> 用户面板补齐 Uploaded/Downloaded/Joined on/Seed Bonus Points。

2) Torr9（已合并迁移为 TR4KER）：Laravel SPA，Cookie 为 TR4KER_session。
   站点自身接口 GET /api/me 返回 JSON（uploaded / bonus_upload / downloaded / bonus_download / money 等），
   本插件用站点 Cookie 调用该接口并解析为 SiteUserData。
"""
import json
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
        logger.info(f"HdtTr4kerSiteFix: {diag}")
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
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return s


def _http_get(url: str, site: dict, timeout: int = 30, accept: str = None, extra_headers: dict = None):
    """使用 MP 的 RequestUtils 抓取页面/接口，返回 (status, text)。"""
    from app.utils.http import RequestUtils
    from app.core.config import settings

    proxies = getattr(settings, "PROXY", None) if site.get("proxy") else None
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
    except Exception:
        return None, ""
    if res is None:
        return None, ""
    status = getattr(res, "status_code", None)
    text = res.text or ""
    return status, text


# ---------------------------------------------------------------------------
# 核弹头 HD-Torrents
# ---------------------------------------------------------------------------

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

    # ↑ 上传 / ↓ 下载（首页统计条）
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

    # 做种 / 下载中数量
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

    # Bonus Points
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
                        # 用户面板的统计更完整，优先使用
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


# ---------------------------------------------------------------------------
# Torr9 / TR4KER
# ---------------------------------------------------------------------------

def _is_tr4ker_site(site: dict) -> bool:
    blob = f"{site.get('domain') or ''} {site.get('url') or ''} {site.get('name') or ''}".lower()
    return any(k in blob for k in ("tr4ker", "torr9", "tr4cker"))


def _collect_dicts(obj, depth: int = 0, acc: list = None) -> list:
    if acc is None:
        acc = []
    if not isinstance(obj, dict) or depth > 4:
        return acc
    # 先收集内层 user/data 字典，便于优先取到用户字段
    for key in ("data", "user", "account", "profile", "me", "attributes", "result"):
        val = obj.get(key)
        if isinstance(val, dict):
            _collect_dicts(val, depth + 1, acc)
    acc.append(obj)
    return acc


def _dicts_get(dicts: list, keys: tuple, skip: tuple = ()):
    for d in dicts:
        lower = {str(k).lower(): v for k, v in d.items()}
        for k in keys:
            if k in lower and lower[k] is not None and k not in skip:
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
    """接口不可用时的兜底：从页面文本提取 RATIO 数值等。"""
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


def _refresh_tr4ker(site: dict) -> tuple:
    diag = {"stage": "refresh", "site": site.get("name"), "domain": site.get("domain"), "adapter": "tr4ker"}
    base_url = site.get("url") or "https://tr4ker.net/"
    if not base_url.endswith("/"):
        base_url += "/"

    parsed = {}
    # 1) 站点自身接口 GET /api/me（与前端同源，Cookie 鉴权）
    status, body = _http_get(
        urljoin(base_url, "api/me"), site, timeout=30,
        accept="application/json, text/plain, */*",
        extra_headers={"X-Requested-With": "XMLHttpRequest", "Referer": base_url},
    )
    diag["me_status"] = status
    diag["me_len"] = len(body or "")
    payload = None
    if body:
        try:
            payload = json.loads(body)
        except Exception:
            try:
                # 兼容 JSON 前后夹杂空白/BOM
                payload = json.loads(body.strip().lstrip("\ufeff"))
            except Exception:
                payload = None
    if isinstance(payload, dict):
        parsed = _parse_tr4ker_me(payload, diag)

    # 2) /api/me 不可用时，尝试首页 DOM 兜底（至少保留分享率等信息）
    if not parsed or (parsed.get("upload") is None and parsed.get("bonus") is None and not parsed.get("username")):
        diag["me_error"] = "GET /api/me 未返回有效 JSON（可能未登录/Cookie 失效或站点不可达）"
        try:
            hst, home_html = _http_get(base_url, site)
            diag["home_status"] = hst
            diag["home_len"] = len(home_html or "")
            if home_html:
                parsed = _parse_tr4ker_dom_fallback(home_html, diag) or parsed
        except Exception:
            diag["home_error"] = traceback.format_exc()[-400:]
        if not parsed.get("username") and parsed.get("upload") is None:
            diag["error"] = "未获取到 TR4KER 用户数据（站点不可达或 Cookie 失效）"
            return None, diag

    if not parsed.get("username") and parsed.get("upload") is None and parsed.get("download") is None and parsed.get("bonus") is None and parsed.get("ratio") is None:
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


# ---------------------------------------------------------------------------
# 通用
# ---------------------------------------------------------------------------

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


def _is_hdt_site(site: dict) -> bool:
    blob = f"{site.get('domain') or ''} {site.get('url') or ''}".lower()
    return "hd-torrents.org" in blob


def _patched_refresh_userdata(self, site):
    """拦截 IndexerModule.refresh_userdata：核弹头与 Torr9 走专用解析，其余站点透传原逻辑。"""
    if isinstance(site, dict):
        if _is_hdt_site(site):
            try:
                data, diag = _refresh_hdt(site)
                _record(diag)
                return data
            except Exception:
                _record({"stage": "refresh", "adapter": "hdt", "error": traceback.format_exc()[-1500:]})
                return None
        if _is_tr4ker_site(site):
            try:
                data, diag = _refresh_tr4ker(site)
                _record(diag)
                return data
            except Exception:
                _record({"stage": "refresh", "adapter": "tr4ker", "error": traceback.format_exc()[-1500:]})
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
        if _ORIG_REFRESH is None or getattr(_ORIG_REFRESH, "__name__", "") != "refresh_userdata":
            _ORIG_REFRESH = cur
        IndexerModule.refresh_userdata = _patched_refresh_userdata
    try:
        from app.log import logger
        logger.info(f"HdtTr4kerSiteFix apply_patch hooked={IndexerModule.refresh_userdata is _patched_refresh_userdata}")
    except Exception:
        pass
    return IndexerModule.refresh_userdata is _patched_refresh_userdata


apply_patch()


class HdtTr4kerSiteFix(_PluginBase):
    plugin_name = "核弹头与 Torr9 站点数据解析修复"
    plugin_desc = "适配 HD-Torrents(TBDev) 与 TR4KER/Torr9(Laravel /api/me)，修复上传/下载/分享率/积分等数据"
    plugin_version = "1.0.0"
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
        except Exception:
            hooked = False
        return {"patched": hooked, "last_diag": _LAST_DIAG}

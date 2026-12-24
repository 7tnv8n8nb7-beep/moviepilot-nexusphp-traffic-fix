# -*- coding: utf-8 -*-
"""
NexusPHP 新版统计卡片流量解析修复 V3（适配 MoviePilot v2.15.x）。

根因：MP 的 ModuleHelper.load 会对 parser 子模块执行 importlib.reload，
     使插件在 import 时打在 NexusPhpSiteUserInfo 上的补丁被新类覆盖失效。
修复：挂钩 ModuleHelper.load / load_with_pre_filter，每次 reload 后自动重打补丁；
     同时补首页/详情页新版 info-stat 卡片解析与旧版详情表格兜底。
"""
import re
from typing import Optional

from app.plugins import _PluginBase
from app.utils.string import StringUtils

_LAST_DIAG = {}
_PATCHED_CLASSES = []


def _info_stat_value(html_text: str, label_cls: str, label: str) -> Optional[str]:
    """从新版 info-stat 卡片（字符串 HTML）读取「数值 + 单位」。"""
    if not html_text:
        return None
    pat = (rf'<span class="info-stat-label\s+{re.escape(label_cls)}"[^>]*>\s*{label}\s*</span>'
           rf'\s*<span class="info-stat-value">\s*([\d,.]+)\s*'
           rf'(?:<span class="info-stat-unit">\s*([KMGTPI]i?B)\s*</span>)?')
    m = re.search(pat, html_text, re.I | re.S)
    if not m:
        return None
    return f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)


def _info_stat_value_lxml(html, label_cls: str, label: str) -> Optional[str]:
    """从新版 info-stat 卡片（lxml 元素）读取「数值 + 单位」。"""
    if html is None:
        return None
    nodes = html.xpath(
        '//span[contains(concat(" ", normalize-space(@class), " "), " info-stat-label ") '
        f'and contains(concat(" ", normalize-space(@class), " "), " {label_cls} ")]'
    )
    for node in nodes:
        vals = node.xpath('following-sibling::span[1]')
        if not vals:
            continue
        txt = " ".join(vals[0].xpath("string(.)").split())
        m = re.fullmatch(r"([\d,.]+)\s*([KMGTPI]i?B)?", txt, re.I)
        if m:
            return f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)
    return None


def _traffic_table_value(html, field: str) -> Optional[str]:
    """从旧版详情表格按单元格字段名读取数值，排除“实际”流量。"""
    if html is None:
        return None
    for cell in html.xpath('//tr/td[not(.//td)]'):
        cell_text = " ".join(cell.xpath("string(.)").split())
        field_match = re.fullmatch(rf"{field}\s*[:：]?\s*(.*)", cell_text)
        if not field_match:
            continue
        value = field_match.group(1).strip()
        if not value:
            siblings = cell.xpath('following-sibling::td[1]')
            value = " ".join(siblings[0].xpath("string(.)").split()) if siblings else ""
        value_match = re.fullmatch(r"([\d,.]+(?:\s*[KMGTPI]i?B)?)(?:\s*[（(].*)?", value, re.I)
        if value_match:
            return value_match.group(1)
    return None


def _record_diag(diag: dict):
    global _LAST_DIAG
    _LAST_DIAG = diag
    try:
        from app.log import logger
        logger.info(f"NexusphpTrafficFixV5: {diag}")
    except Exception:
        pass


def _patched_parse_user_traffic_info(self, html_text: str):
    """先走原始解析，再对新版 info-stat 卡片补读上传/下载量。"""
    diag = {"site": getattr(self, "_site_name", ""), "stage": "traffic"}
    self._orig_user_traffic_info(html_text)
    diag["orig"] = [self.upload, self.download, self.ratio]
    if not self.upload:
        up = _info_stat_value(html_text, "color_uploaded", "上传量")
        if up:
            self.upload = self.num_filesize(up)
            diag["card_upload"] = up
    if not self.download:
        dn = _info_stat_value(html_text, "color_downloaded", "下载量")
        if dn:
            self.download = self.num_filesize(dn)
            diag["card_download"] = dn
    diag["final"] = [self.upload, self.download, self.ratio]
    _record_diag(diag)


def _patched_fixup_traffic_info(self, html):
    """详情兜底：新版 info-stat 卡片 + 旧版详情表格双路补读。"""
    up = _info_stat_value_lxml(html, "color_uploaded", "上传量") or _traffic_table_value(html, r"上[传傳]量?")
    dn = _info_stat_value_lxml(html, "color_downloaded", "下载量") or _traffic_table_value(html, r"下[载載]量?")
    diag = {
        "site": getattr(self, "_site_name", ""), "stage": "detail",
        "table_upload": up, "table_download": dn,
        "before": [self.upload, self.download, self.ratio],
    }
    if not self.upload and up is not None:
        self.upload = self.num_filesize(up)
    if not self.download and dn is not None:
        self.download = self.num_filesize(dn)
    if not self.ratio:
        ratio_text = (_info_stat_value_lxml(html, "color_ratio", "分享率")
                      or _traffic_table_value(html, "分享率"))
        if ratio_text is not None:
            self.ratio = StringUtils.str_float(ratio_text)
        else:
            self.ratio = round(self.upload / self.download, 3) if self.download else 0.0
    if not self.bonus:
        bonus_text = html.xpath('//tr/td[text()="魔力值" or text()="猫粮"]/following-sibling::td[1]/text()') if html is not None else []
        if bonus_text:
            self.bonus = StringUtils.str_float(bonus_text[0].strip())
    diag["after"] = [self.upload, self.download, self.ratio]
    _record_diag(diag)


def _patch_class(cls) -> bool:
    """给单个解析器类打幂等补丁。"""
    try:
        if not hasattr(cls, "_orig_user_traffic_info"):
            cls._orig_user_traffic_info = cls._parse_user_traffic_info
            cls._orig_fixup_traffic_info = cls._fixup_traffic_info
        if getattr(cls, "_parse_user_traffic_info", None) is not _patched_parse_user_traffic_info:
            cls._parse_user_traffic_info = _patched_parse_user_traffic_info
        if getattr(cls, "_fixup_traffic_info", None) is not _patched_fixup_traffic_info:
            cls._fixup_traffic_info = _patched_fixup_traffic_info
        cls._traffic_fix_patched = True
        if cls not in _PATCHED_CLASSES:
            _PATCHED_CLASSES.append(cls)
        return True
    except Exception:
        return False


def _is_nexusphp_schema(cls) -> bool:
    try:
        from app.modules.indexer.parser import SiteSchema
        return (getattr(cls, "schema", None) == SiteSchema.NexusPhp
                or "NexusPhp" in getattr(cls, "__name__", ""))
    except Exception:
        return "NexusPhp" in getattr(cls, "__name__", "")


def _install_loader_hook() -> bool:
    """挂钩 ModuleHelper.load，抵消 importlib.reload 造成的补丁丢失。"""
    try:
        from app.helper.module import ModuleHelper
    except Exception:
        return False

    def wrap(fn, attr):
        if getattr(fn, "_nexusphp_fix_hook", False):
            return fn

        def hooked(*args, **kwargs):
            result = fn(*args, **kwargs)
            for obj in result or []:
                if isinstance(obj, type) and _is_nexusphp_schema(obj):
                    _patch_class(obj)
            return result

        hooked._nexusphp_fix_hook = True
        hooked.__name__ = getattr(fn, "__name__", attr)
        return hooked

    for attr in ("load", "load_with_pre_filter"):
        fn = getattr(ModuleHelper, attr, None)
        if fn:
            setattr(ModuleHelper, attr, wrap(fn, attr))
    return bool(getattr(getattr(ModuleHelper, "load", None), "_nexusphp_fix_hook", False))


def _runtime_schemas() -> list:
    """收集当前运行中所有模块实例持有的站点 schema 类。"""
    found = []
    try:
        from app.core.module import ModuleManager
        for mod in (ModuleManager().get_modules() or {}).values():
            for cls in getattr(mod, "_site_schemas", []) or []:
                if isinstance(cls, type) and cls not in found:
                    found.append(cls)
    except Exception:
        pass
    try:
        from app.modules.indexer import IndexerModule
        for cls in getattr(IndexerModule(), "_site_schemas", []) or []:
            if isinstance(cls, type) and cls not in found:
                found.append(cls)
    except Exception:
        pass
    return found


def apply_patch() -> bool:
    hooked = _install_loader_hook()
    ok = False
    try:
        from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo as C
        ok = _patch_class(C)
    except Exception:
        pass
    for cls in _runtime_schemas():
        if _is_nexusphp_schema(cls):
            ok = _patch_class(cls) or ok
    try:
        from app.log import logger
        logger.info(f"NexusphpTrafficFixV5 apply_patch ok={ok} hook={hooked} classes={len(_PATCHED_CLASSES)} schemas={len(_runtime_schemas())}")
    except Exception:
        pass
    return ok or hooked


apply_patch()


class NexusphpTrafficFixV5(_PluginBase):
    plugin_name = "NexusPHP 流量解析修复 V5"
    plugin_desc = "修补运行时 schema 类并挂钩模块重载，适配新版 NexusPHP 统计卡片"
    plugin_version = "1.0.9"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "nexusphptrafficfixv5_"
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
             "auth": "bear", "summary": "查看补丁状态"}
        ]

    def get_form(self) -> tuple:
        return [], {}

    def api_status(self) -> dict:
        info = {"patched": False, "hook": False, "classes": [], "schemas": [], "last_diag": _LAST_DIAG}
        try:
            from app.helper.module import ModuleHelper
            info["hook"] = bool(getattr(getattr(ModuleHelper, "load", None), "_nexusphp_fix_hook", False))
        except Exception:
            pass
        try:
            schemas = _runtime_schemas()
            info["schemas"] = [getattr(c, "__name__", str(c)) for c in schemas]
            for cls in schemas:
                if _is_nexusphp_schema(cls):
                    info["classes"].append({
                        "cls": f"{cls.__module__}.{cls.__name__}",
                        "patched": bool(getattr(cls, "_traffic_fix_patched", False)),
                        "traffic_fn": getattr(getattr(cls, "_parse_user_traffic_info", None), "__name__", ""),
                        "fixup_fn": getattr(getattr(cls, "_fixup_traffic_info", None), "__name__", ""),
                    })
            info["patched"] = bool(info["classes"]) and all(c["patched"] for c in info["classes"])
        except Exception as e:
            info["error"] = str(e)
        return info

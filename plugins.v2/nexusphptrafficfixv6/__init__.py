# -*- coding: utf-8 -*-
"""
NexusPHP 新版统计卡片流量解析修复 V6（适配 MoviePilot v2.15.x）。

根因链：
1. DStudio 改版后首页使用 info-stat 卡片，数值与单位被不同标签包住，
   MP v2 的正则无法跨标签连接，上传/下载量为 0。
2. MP 的 ModuleHelper.load 用 importlib.reload 重载 parser 子模块，
   静态 import 时打的补丁会被新类覆盖。
3. 运行时的 schema 类由 IndexerModule 实例持有，不能靠重新实例化获取。

修复：
- 全局扫描 sys.modules 中所有已加载的类与 _site_schemas 引用，
  给全部 NexusPhp schema 类打幂等补丁；
- 挂钩 ModuleHelper.load / load_with_pre_filter，抵消后续 reload；
- 兼容 info-stat 卡片（字符串 / lxml）与旧版详情表格双路补读；
- 提供 /status 诊断接口。
"""
import re
import sys
from typing import Optional

from app.plugins import _PluginBase
from app.utils.string import StringUtils

_LAST_DIAG = {}
_PATCHED_CLASSES = []
_HOOKED = False


def _info_stat_value(html_text: str, label_cls: str, label: str) -> Optional[str]:
    """从新版 info-stat 卡片（字符串 HTML）读取「数值 + 单位」。"""
    if not html_text or not isinstance(html_text, str):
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
        logger.info(f"NexusphpTrafficFixV6: {diag}")
    except Exception:
        pass


def _patched_parse_user_traffic_info(self, html_text: str):
    """先走原始解析，再对新版 info-stat 卡片补读上传/下载量。"""
    diag = {"site": getattr(self, "_site_name", ""), "stage": "traffic",
            "cls": f"{type(self).__module__}.{type(self).__name__}"}
    orig = getattr(self, "_orig_user_traffic_info", None)
    if orig:
        orig(html_text)
    diag["orig"] = [getattr(self, "upload", None), getattr(self, "download", None), getattr(self, "ratio", None)]
    if not getattr(self, "upload", None):
        up = _info_stat_value(html_text, "color_uploaded", "上传量")
        if up:
            self.upload = self.num_filesize(up)
            diag["card_upload"] = up
    if not getattr(self, "download", None):
        dn = _info_stat_value(html_text, "color_downloaded", "下载量")
        if dn:
            self.download = self.num_filesize(dn)
            diag["card_download"] = dn
    diag["final"] = [getattr(self, "upload", None), getattr(self, "download", None), getattr(self, "ratio", None)]
    _record_diag(diag)


def _patched_fixup_traffic_info(self, html):
    """详情兜底：新版 info-stat 卡片 + 旧版详情表格双路补读。"""
    up = _info_stat_value_lxml(html, "color_uploaded", "上传量") or _traffic_table_value(html, r"上[传傳]量?")
    dn = _info_stat_value_lxml(html, "color_downloaded", "下载量") or _traffic_table_value(html, r"下[载載]量?")
    diag = {
        "site": getattr(self, "_site_name", ""), "stage": "detail",
        "cls": f"{type(self).__module__}.{type(self).__name__}",
        "table_upload": up, "table_download": dn,
        "before": [getattr(self, "upload", None), getattr(self, "download", None), getattr(self, "ratio", None)],
    }
    if not getattr(self, "upload", None) and up is not None:
        self.upload = self.num_filesize(up)
    if not getattr(self, "download", None) and dn is not None:
        self.download = self.num_filesize(dn)
    if not getattr(self, "ratio", None):
        ratio_text = (_info_stat_value_lxml(html, "color_ratio", "分享率")
                      or _traffic_table_value(html, "分享率"))
        if ratio_text is not None:
            self.ratio = StringUtils.str_float(ratio_text)
        else:
            self.ratio = round(self.upload / self.download, 3) if self.download else 0.0
    if not getattr(self, "bonus", None):
        bonus_text = html.xpath('//tr/td[text()="魔力值" or text()="猫粮"]/following-sibling::td[1]/text()') if html is not None else []
        if bonus_text:
            self.bonus = StringUtils.str_float(bonus_text[0].strip())
    diag["after"] = [getattr(self, "upload", None), getattr(self, "download", None), getattr(self, "ratio", None)]
    _record_diag(diag)


def _is_nexusphp_schema(cls) -> bool:
    if not isinstance(cls, type):
        return False
    try:
        from app.modules.indexer.parser import SiteSchema
        if getattr(cls, "schema", None) == SiteSchema.NexusPhp:
            return True
    except Exception:
        pass
    return "NexusPhp" in getattr(cls, "__name__", "")


def _patch_class(cls) -> bool:
    """给单个解析器类打幂等补丁，不依赖具体方法是否存在。"""
    try:
        changed = False
        fn = getattr(cls, "_parse_user_traffic_info", None)
        if fn is not _patched_parse_user_traffic_info:
            if not hasattr(cls, "_orig_user_traffic_info"):
                cls._orig_user_traffic_info = fn
            cls._parse_user_traffic_info = _patched_parse_user_traffic_info
            changed = True
        fixup = getattr(cls, "_fixup_traffic_info", None)
        if fixup is not _patched_fixup_traffic_info:
            if not hasattr(cls, "_orig_fixup_traffic_info"):
                cls._orig_fixup_traffic_info = fixup
            cls._fixup_traffic_info = _patched_fixup_traffic_info
            changed = True
        cls._traffic_fix_patched = True
        if cls not in _PATCHED_CLASSES:
            _PATCHED_CLASSES.append(cls)
        return changed or True
    except Exception:
        return False


def _discover_classes() -> list:
    """全局扫描已加载模块中的 NexusPhp schema 类与运行时 _site_schemas 引用。"""
    found = []

    def add(c):
        if _is_nexusphp_schema(c) and c not in found:
            found.append(c)

    # 1) 扫描 sys.modules 中所有模块顶层类
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        try:
            for obj in list(vars(mod).values()):
                add(obj)
        except Exception:
            pass

    # 2) 扫描任何对象上的 _site_schemas 集合（ModuleManager 单例、模块实例等）
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        try:
            for obj in list(vars(mod).values()):
                schemas = getattr(obj, "_site_schemas", None)
                if isinstance(schemas, (list, tuple, set)):
                    for c in schemas:
                        add(c)
        except Exception:
            pass

    # 3) 兼容 ModuleManager 单例
    try:
        from app.core.module import ModuleManager
        mm = ModuleManager()
        mods = getattr(mm, "get_modules", None)
        if callable(mods):
            for obj in (mods() or {}).values():
                for c in getattr(obj, "_site_schemas", []) or []:
                    add(c)
    except Exception:
        pass
    return found


def _install_loader_hook() -> bool:
    """挂钩 ModuleHelper.load，抵消 importlib.reload 造成的补丁丢失。"""
    global _HOOKED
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
                if _is_nexusphp_schema(obj):
                    _patch_class(obj)
            return result

        hooked._nexusphp_fix_hook = True
        hooked.__name__ = getattr(fn, "__name__", attr)
        return hooked

    for attr in ("load", "load_with_pre_filter"):
        fn = getattr(ModuleHelper, attr, None)
        if fn:
            setattr(ModuleHelper, attr, wrap(fn, attr))
    _HOOKED = bool(getattr(getattr(ModuleHelper, "load", None), "_nexusphp_fix_hook", False))
    return _HOOKED


def apply_patch() -> bool:
    hooked = _install_loader_hook()
    classes = _discover_classes()
    ok = False
    for cls in classes:
        ok = _patch_class(cls) or ok
    try:
        from app.log import logger
        logger.info(f"NexusphpTrafficFixV6 apply_patch ok={ok} hook={hooked} classes={len(classes)}")
    except Exception:
        pass
    return ok and bool(classes)


apply_patch()


class NexusphpTrafficFixV6(_PluginBase):
    plugin_name = "NexusPHP 流量解析修复 V6"
    plugin_desc = "全局修补 NexusPhp schema 并挂钩 reload，适配新版统计卡片"
    plugin_version = "1.1.0"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "nexusphptrafficfixv6_"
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
        info = {"patched": False, "hook": _HOOKED, "classes": [],
                "patched_count": len(_PATCHED_CLASSES), "last_diag": _LAST_DIAG}
        try:
            classes = _discover_classes()
            for cls in classes:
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

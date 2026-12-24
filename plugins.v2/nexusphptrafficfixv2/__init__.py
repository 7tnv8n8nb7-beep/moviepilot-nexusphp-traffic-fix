# -*- coding: utf-8 -*-
"""
NexusPHP 新版统计卡片流量解析修复（适配 MoviePilot v2.15.x）。

DStudio 等站点改版后首页使用 info-stat 卡片，数值与单位被不同标签包住：
  <span class="info-stat-label color_uploaded">上传量</span>
  <span class="info-stat-value">10.550 <span class="info-stat-unit">TB</span></span>
MP v2 的正则无法跨标签把数值和单位连起来，导致上传/下载量为 0。

本插件同时补两处：
1. _parse_user_traffic_info：增加 info-stat 卡片解析（首页即可读到）
2. _fixup_traffic_info：增加详情表格兜底（MP v3 官方方案）
"""
import re
from typing import Optional

from app.plugins import _PluginBase
from app.utils.string import StringUtils


def _info_stat_value(html_text: str, label_cls: str, label: str) -> Optional[str]:
    """从新版 info-stat 卡片读取「数值 + 单位」。"""
    if not html_text:
        return None
    pat = (rf'<span class="info-stat-label\s+{re.escape(label_cls)}"[^>]*>\s*{label}\s*</span>'
           rf'\s*<span class="info-stat-value">\s*([\d,.]+)\s*'
           rf'(?:<span class="info-stat-unit">\s*([KMGTPI]i?B)\s*</span>)?')
    m = re.search(pat, html_text, re.I | re.S)
    if not m:
        return None
    return f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)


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
    try:
        from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo
        NexusPhpSiteUserInfo._LAST_FIXUP_DIAG = diag
        from app.log import logger
        logger.info(f"NexusphpTrafficFix 首页解析: {diag}")
    except Exception:
        pass


def _patched_fixup_traffic_info(self, html):
    """详情表格兜底：补读为零的流量、分享率和魔力值。"""
    up = _traffic_table_value(html, r"上[传傳]量?")
    dn = _traffic_table_value(html, r"下[载載]量?")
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
        ratio_text = _traffic_table_value(html, "分享率")
        if ratio_text is not None:
            self.ratio = StringUtils.str_float(ratio_text)
        else:
            self.ratio = round(self.upload / self.download, 3) if self.download else 0.0
    if not self.bonus:
        bonus_text = html.xpath('//tr/td[text()="魔力值" or text()="猫粮"]/following-sibling::td[1]/text()') if html is not None else []
        if bonus_text:
            self.bonus = StringUtils.str_float(bonus_text[0].strip())
    diag["after"] = [self.upload, self.download, self.ratio]
    try:
        from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo
        NexusPhpSiteUserInfo._LAST_FIXUP_DIAG = diag
        from app.log import logger
        logger.info(f"NexusphpTrafficFix 详情解析: {diag}")
    except Exception:
        pass


def apply_patch() -> bool:
    """给 NexusPhpSiteUserInfo 打上幂等补丁（每次重载都用最新版本覆盖）。"""
    try:
        from app.log import logger
        from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo as C
    except Exception as e:
        try:
            from app.log import logger
            logger.warn(f"NexusphpTrafficFix 导入解析器失败: {e}")
        except Exception:
            pass
        return False
    if not hasattr(C, "_orig_user_traffic_info"):
        C._orig_user_traffic_info = C._parse_user_traffic_info
        C._orig_fixup_traffic_info = C._fixup_traffic_info
    C._parse_user_traffic_info = _patched_parse_user_traffic_info
    C._fixup_traffic_info = _patched_fixup_traffic_info
    C._traffic_fix_patched = True
    logger.info("NexusphpTrafficFix 已修补 NexusPhpSiteUserInfo 流量解析")
    return True


apply_patch()


class NexusphpTrafficFixV2(_PluginBase):
    plugin_name = "NexusPHP 流量解析修复"
    plugin_desc = "适配新版 NexusPHP 统计卡片，补齐上传/下载量"
    plugin_version = "1.0.6"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "nexusphptrafficfixv2_"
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
        info = {"patched": False, "detail": "", "last_diag": None}
        try:
            from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo as C
            fn = getattr(C, "_fixup_traffic_info", None)
            fn2 = getattr(C, "_parse_user_traffic_info", None)
            info["patched"] = bool(getattr(C, "_traffic_fix_patched", False))
            info["detail"] = [getattr(fn, "__name__", ""), getattr(fn2, "__name__", "")]
            info["last_diag"] = getattr(C, "_LAST_FIXUP_DIAG", None)
            info["module"] = getattr(fn, "__module__", "")
            from app.modules.indexer import IndexerModule
            from app.modules.indexer.parser import SiteSchema
            matches = []
            for cls in IndexerModule._site_schemas:
                if getattr(cls, "schema", None) == SiteSchema.NexusPhp:
                    f1 = getattr(cls, "_parse_user_traffic_info", None)
                    f2 = getattr(cls, "_fixup_traffic_info", None)
                    matches.append({
                        "cls": f"{cls.__module__}.{cls.__name__}",
                        "same_class": cls is C,
                        "traffic_fn": f"{getattr(f1, '__module__', '')}.{getattr(f1, '__name__', '')}",
                        "fixup_fn": f"{getattr(f2, '__module__', '')}.{getattr(f2, '__name__', '')}",
                        "patched": getattr(cls, "_traffic_fix_patched", False),
                    })
            info["nexusphp_schemas"] = matches
        except Exception as e:
            info["detail"] = f"import err: {e}"
        return info

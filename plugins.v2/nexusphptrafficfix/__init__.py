# -*- coding: utf-8 -*-
"""
NexusPHP 新版统计卡片流量解析兜底修复（适配 MoviePilot v2.15.x）。

部分 NexusPHP 站点（如 DStudio）改版后，首页使用 info-stat 卡片展示
「上传量 10.550 TB」这种数值与单位分离的结构，MP v2 的 NexusPhpSiteUserInfo
正则无法把数值和单位连起来读，导致上传/下载量始终为 0。

但用户详情页仍保留旧版详情表格：<strong>上传量</strong>: 10.550 TB，
本插件按 MP v3 官方修复方式，在 _fixup_traffic_info 中为 0 的流量字段
从详情表格补读，排除「实际上传量/实际下载量」等干扰字段。
"""
import re
from typing import Optional

from app.plugins import _PluginBase
from app.utils.string import StringUtils


def _traffic_table_value(html, field: str) -> Optional[str]:
    """按单元格字段名读取数值，支持同格或相邻列布局，排除“实际”流量。"""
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


def _patched_fixup_traffic_info(self, html):
    """从详情表格补读为零的流量、分享率和魔力值，非零值保持不变。"""
    if not self.upload:
        upload_text = _traffic_table_value(html, r"上[传傳]量?")
        if upload_text is not None:
            self.upload = self.num_filesize(upload_text)
    if not self.download:
        download_text = _traffic_table_value(html, r"下[载載]量?")
        if download_text is not None:
            self.download = self.num_filesize(download_text)
    if not self.ratio:
        ratio_text = _traffic_table_value(html, "分享率")
        if ratio_text is not None:
            self.ratio = StringUtils.str_float(ratio_text)
        else:
            self.ratio = round(self.upload / self.download, 3) if self.download else 0.0
    # 保留 v2 原有的魔力值兜底
    if not self.bonus:
        bonus_text = html.xpath('//tr/td[text()="魔力值" or text()="猫粮"]/following-sibling::td[1]/text()')
        if bonus_text:
            self.bonus = StringUtils.str_float(bonus_text[0].strip())


def apply_patch() -> bool:
    """给 NexusPhpSiteUserInfo 打上幂等补丁。"""
    try:
        from app.log import logger
        from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo
    except Exception as e:
        try:
            from app.log import logger
            logger.warn(f"NexusphpTrafficFix 导入解析器失败: {e}")
        except Exception:
            pass
        return False
    if getattr(NexusPhpSiteUserInfo, "_traffic_fix_patched", False):
        return True
    NexusPhpSiteUserInfo._fixup_traffic_info = _patched_fixup_traffic_info
    NexusPhpSiteUserInfo._traffic_fix_patched = True
    logger.info("NexusphpTrafficFix 已修补 NexusPhpSiteUserInfo._fixup_traffic_info")
    return True


apply_patch()


class NexusphpTrafficFix(_PluginBase):
    plugin_name = "NexusPHP 流量解析修复"
    plugin_desc = "适配新版 NexusPHP 统计卡片，从用户详情表格补齐上传/下载量"
    plugin_version = "1.0.2"
    plugin_author = "WorkBuddy"
    plugin_config_prefix = "nexusphptrafficfix_"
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
        info = {"patched": False, "detail": ""}
        try:
            from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo
            fn = getattr(NexusPhpSiteUserInfo, "_fixup_traffic_info", None)
            info["patched"] = bool(getattr(NexusPhpSiteUserInfo, "_traffic_fix_patched", False))
            info["detail"] = getattr(fn, "__name__", str(fn))
            info["module"] = getattr(fn, "__module__", "")
        except Exception as e:
            info["detail"] = f"import err: {e}"
        try:
            from app.helper.sites import SitesHelper
            idx = SitesHelper().get_indexer("dstudio.me") or {}
            info["schema"] = idx.get("schema")
        except Exception as e:
            info["schema_err"] = str(e)[:160]
        return info

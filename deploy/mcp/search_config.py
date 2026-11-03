"""Fixed provider destinations; requests cannot supply a host, URL or credential."""
import os

PROVIDERS = {'bing_html': 'www.bing.com', 'bocha': 'api.bocha.cn'}


def provider_name():
    name = os.environ.get('MCP_SEARCH_PROVIDER', 'bing_html').strip()
    if name not in PROVIDERS:
        raise ValueError('不支持的搜索来源，只能配置 bing_html 或 bocha')
    return name


def provider_host():
    return PROVIDERS[provider_name()]

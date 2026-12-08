# -*- coding: utf-8 -*-
"""企业微信客户端内的后台链接自动进入静默登录.

企业微信内点开 ``/odoo/...`` 链接时，未登录请求先重定向到
``/wecom/login``，由该入口按 User-Agent 发起 ``snsapi_base`` 静默授权；
普通浏览器、已登录用户和非 HTML 请求保持 Odoo 原有行为。
"""

import werkzeug.exceptions

from odoo import models
from odoo.http import request

WECOM_CLIENT_MARKER = 'wxwork'
WEB_CLIENT_PATHS = ('/odoo', '/odoo/')


class IrHttp(models.AbstractModel):
    """在 Odoo 路由分发前拦截企业微信客户端的后台入口."""

    _inherit = 'ir.http'

    @classmethod
    def _pre_dispatch(cls, rule, args):
        """路由预分发时按需重定向到企业微信登录入口.

        :return: 无返回值；需要跳转时抛出 werkzeug 响应异常。
        """
        result = super()._pre_dispatch(rule, args)
        response = cls._wecom_auto_login_response()
        if response is not None:
            werkzeug.exceptions.abort(response)
        return result

    @classmethod
    def _wecom_auto_login_response(cls):
        """判断当前请求是否需要自动进入企业微信登录.

        只在同时满足以下条件时重定向：请求方法为 GET/HEAD、请求接受
        HTML、未登录、User-Agent 含 ``wxwork``、路径属于后台
        ``/odoo``，且存在配置齐全、启用登录并开启自动免登录的公司。

        :return: 重定向响应；不需要重定向时返回 ``None``。
        """
        if (request.session.uid
                or request.httprequest.method not in ('GET', 'HEAD')):
            return None
        user_agent = request.httprequest.user_agent.string.lower()
        accept = request.httprequest.headers.get('Accept', '')
        if (WECOM_CLIENT_MARKER not in user_agent
                or 'text/html' not in accept):
            return None
        path = request.httprequest.path
        if not path.startswith(WEB_CLIENT_PATHS):
            return None
        next_path = request.httprequest.full_path
        if next_path.endswith('?'):
            next_path = next_path[:-1]
        entry = request.env['res.company'].sudo()._wecom_login_entry(
            next_path, require_unique=True)
        if not entry:
            return None
        company = request.env['res.company'].sudo().browse(
            entry['company_id'])
        if not company.wecom_sso_auto_login:
            return None
        return request.redirect(entry['url'], 303, local=True)

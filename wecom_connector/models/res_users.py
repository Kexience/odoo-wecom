# -*- coding: utf-8 -*-
"""用户模型上的企业微信身份、同步停用标记与静默登录凭证校验."""

import hmac
import time

from odoo import fields, models
from odoo.exceptions import AccessDenied
from odoo.http import request

WECOM_OAUTH_TOKEN_SESSION_KEY = 'wecom_oauth_token'
WECOM_OAUTH_TOKEN_TTL = 120


class ResUsers(models.Model):
    """给 ``res.users`` 增加企业微信 UserID 和同步停用标记.

    唯一约束按公司范围生效：同一企业微信身份只能对应一家公司内的一个
    Odoo 用户，避免静默登录匹配到多个账号。``wecom_sync_deactivated``
    只标记由人员同步停用的账号，重新入职时据此决定是否反激活，管理员
    手工停用的账号不会被同步误启用。
    """

    _inherit = 'res.users'

    wecom_userid = fields.Char(
        string='企业微信 UserID',
        index=True,
        copy=False,
        help='企业微信通讯录中的成员 UserID；静默登录按该字段查找 Odoo 用户。')
    wecom_sync_deactivated = fields.Boolean(
        string='由企业微信同步停用',
        default=False,
        copy=False,
        help='人员同步因成员退出而停用该账号时置为 True；成员重新入职时'
             '仅反激活此类账号。')

    _wecom_userid_company_uniq = models.Constraint(
        'unique (company_id, wecom_userid)',
        '同一公司内企业微信 UserID 必须唯一。')

    def _check_credentials(self, credential, env):
        """校验企业微信一次性令牌，其余凭证交给 Odoo 原有实现.

        ``wecom_oauth`` 凭证只由静默登录回调在服务端会话中签发：令牌值、
        用户、登录名、公司和签发时间都保存在会话内，URL 与日志中不出现。
        令牌比对成功后立即从会话删除，重复使用、过期、公司越界或员工
        不可用时统一抛出 ``AccessDenied``，保留 Odoo 的 active、登录冷却
        与 MFA 语义。

        :param dict credential: 登录凭证；``type`` 为 ``wecom_oauth`` 时使用
            ``token`` 字段。
        :param dict env: Odoo 传入的交互环境标记；本分支不使用。
        :return: ``auth_info`` 字典，包含 ``uid``、``auth_method`` 和
            ``mfa``。
        :raises AccessDenied: 令牌缺失、不匹配、已使用、过期或用户状态
            不允许登录。
        """
        if credential.get('type') == 'wecom_oauth':
            return self._check_wecom_oauth_credentials(credential)
        return super()._check_credentials(credential, env)

    def _check_wecom_oauth_credentials(self, credential):
        """比对企业微信一次性令牌并校验用户、公司与员工状态.

        :param dict credential: 包含 ``token`` 的登录凭证。
        :return: ``{'uid': ..., 'auth_method': 'wecom_oauth',
            'mfa': 'default'}``。
        :raises AccessDenied: 会话无令牌、令牌不匹配或身份状态不允许登录。
        """
        self.ensure_one()
        if not request:
            raise AccessDenied()
        session = request.session
        payload = session.get(WECOM_OAUTH_TOKEN_SESSION_KEY)
        token = credential.get('token') or ''
        if not isinstance(payload, dict) or not token:
            raise AccessDenied()
        stored_token = payload.get('token') or ''
        if not stored_token or not hmac.compare_digest(
                str(stored_token), str(token)):
            raise AccessDenied()
        # 令牌只能使用一次：比对命中后无论后续校验是否通过都消费掉。
        session.pop(WECOM_OAUTH_TOKEN_SESSION_KEY, None)
        if payload.get('uid') != self.id:
            raise AccessDenied()
        if payload.get('login') != self.login:
            raise AccessDenied()
        try:
            created_at = float(payload.get('created_at'))
            company_id = int(payload.get('company_id'))
        except (TypeError, ValueError):
            raise AccessDenied() from None
        if time.time() - created_at > WECOM_OAUTH_TOKEN_TTL:
            raise AccessDenied()
        if not self.active or not self._is_internal():
            raise AccessDenied()
        if company_id not in (self.company_id | self.company_ids).ids:
            raise AccessDenied()
        company = self.env['res.company'].sudo().browse(company_id).exists()
        if not company or not company.wecom_sso_enabled:
            raise AccessDenied()
        employees = self.env['hr.employee'].sudo().with_context(
            active_test=False).search([
                ('user_id', '=', self.id),
                ('company_id', '=', company_id),
            ])
        if not any(
                employee.active and employee.wecom_status == 1
                for employee in employees):
            raise AccessDenied()
        return {
            'uid': self.id,
            'auth_method': 'wecom_oauth',
            'mfa': 'default',
        }

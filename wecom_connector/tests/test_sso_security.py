# -*- coding: utf-8 -*-
"""企业微信静默登录凭证校验的安全测试.

直接调用 ``res.users._check_credentials`` 的 ``wecom_oauth`` 分支，用假
会话验证一次性令牌、公司范围、用户与员工状态；不访问真实网络或 TOTP。
"""

import time
from types import SimpleNamespace
from unittest import mock

from odoo.exceptions import AccessDenied
from odoo.tests import tagged

from ..models import res_users as wecom_res_users
from ..models.res_users import (
    WECOM_OAUTH_TOKEN_SESSION_KEY,
    WECOM_OAUTH_TOKEN_TTL,
)
from .test_sso import WecomSsoTestBase

TOKEN_VALUE = 'sso-one-time-token'


@tagged('post_install', '-at_install')
class TestWecomOauthCredentials(WecomSsoTestBase):
    """覆盖 5.2 的 ``wecom_oauth`` 凭证分支."""

    def _payload(self, user, company=None, token=TOKEN_VALUE,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                 created_at=None, uid=None, login=None, company_id=None):
        """构造会话中的一次性令牌载荷."""
        company = company or self.company
        return {
            WECOM_OAUTH_TOKEN_SESSION_KEY: {
                'token': token,
                'uid': user.id if uid is None else uid,
                'login': user.login if login is None else login,
                'company_id': (
                    company.id if company_id is None else company_id),
                'created_at': (
                    time.time() if created_at is None else created_at),
            },
        }

    def _check(self, user, payload, token=TOKEN_VALUE):
        """在假会话中调用凭证校验并返回结果与会话内容."""
        fake_request = SimpleNamespace(session=payload)
        with mock.patch.object(wecom_res_users, 'request', fake_request):
            result = user.sudo()._check_credentials({
                'type': 'wecom_oauth',
                'login': user.login,
                'token': token,
            }, {'interactive': True})
        return result, payload

    def test_valid_token_returns_default_mfa_and_consumes(self):
        """正确令牌返回 auth_info、使用默认 MFA 并立即消费."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(user)

        result, session = self._check(user, payload)

        self.assertEqual(result, {
            'uid': user.id,
            'auth_method': 'wecom_oauth',
            'mfa': 'default',
        })
        self.assertNotIn(WECOM_OAUTH_TOKEN_SESSION_KEY, session)

    def test_replayed_token_is_rejected(self):
        """同一会话中的令牌只能使用一次."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(user)
        self._check(user, payload)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_wrong_token_is_rejected_without_consuming(self):
        """不匹配的令牌被拒绝且不删除会话令牌."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(user)

        with self.assertRaises(AccessDenied):
            self._check(user, payload, token='wrong-token')

        self.assertEqual(
            payload[WECOM_OAUTH_TOKEN_SESSION_KEY]['token'], TOKEN_VALUE)

    def test_expired_token_is_rejected(self):
        """超过有效期的令牌被拒绝."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(
            user, created_at=time.time() - WECOM_OAUTH_TOKEN_TTL - 1)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_token_for_other_user_is_rejected(self):
        """会话令牌的 uid 与当前用户不一致时拒绝."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        other, _other_employee = self._create_bound_user(userid='other-user')
        payload = self._payload(user, uid=other.id)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_token_for_other_login_is_rejected(self):
        """会话令牌的登录名与当前用户不一致时拒绝."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(user, login='someone-else@example.com')

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_company_outside_user_scope_is_rejected(self):
        """令牌公司不在用户公司范围内时拒绝."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        other = self._create_company(
            'WeCom SSO 范围公司', 'ww-sso-scope', sso_enabled=True)
        payload = self._payload(user, company_id=other.id)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_inactive_user_is_rejected(self):
        """停用用户即使令牌正确也不能登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(user_active=False)
        payload = self._payload(user)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_archived_employee_is_rejected(self):
        """员工归档后凭证分支拒绝登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(employee_active=False)
        payload = self._payload(user)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_wecom_status_not_active_is_rejected(self):
        """员工企业微信状态不是 1 时拒绝登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(status=5)
        payload = self._payload(user)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_external_user_is_rejected(self):
        """门户等外部用户不能通过企业微信凭证登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(external=True)
        payload = self._payload(user)

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

    def test_sso_disabled_company_is_rejected(self):
        """登录过程中公司关闭 SSO 后令牌失效."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        payload = self._payload(user)
        self.company.write({'wecom_sso_enabled': False})

        with self.assertRaises(AccessDenied):
            self._check(user, payload)

# -*- coding: utf-8 -*-
"""企业微信客户端内后台链接自动进入 SSO 的测试.

只使用真实 HTTP 请求与本地会话，不访问企业微信网络；静默授权本身由
``/wecom/login`` 既有测试覆盖，这里只验证拦截条件与目标地址。
"""

from urllib.parse import parse_qs, urlsplit

from .test_sso import BROWSER_UA, WECOM_CLIENT_UA, WecomSsoTestBase


class TestWecomAutoLogin(WecomSsoTestBase):
    """``/odoo/...`` 链接在企业微信内的自动跳转."""

    def _open(self, path, user_agent=WECOM_CLIENT_UA, accept='text/html'):
        """请求后台路径并禁止自动跟随重定向.

        :param str path: 请求路径。
        :param str user_agent: User-Agent 请求头。
        :param str accept: Accept 请求头。
        :return: HTTP 响应。
        """
        return self.url_open(
            path, allow_redirects=False,
            headers={'User-Agent': user_agent, 'Accept': accept})

    def _assert_wecom_redirect(self, response, next_path):
        """断言响应重定向到带 next 参数的企业微信登录入口."""
        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, '/wecom/login')
        query = parse_qs(location.query)
        self.assertEqual(query['company_id'], [str(self.company.id)])
        self.assertEqual(query['next'], [next_path])

    def test_wecom_client_redirects_to_sso(self):
        """企业微信 UA 未登录访问后台链接时跳到企业微信登录入口."""
        self._enable_sso(auto_login=True)
        self._start_session()
        response = self._open('/odoo/users')
        self._assert_wecom_redirect(response, '/odoo/users')

    def test_auto_login_disabled_keeps_login_page_entry(self):
        """关闭自动免登录时回落到登录页，企业微信入口仍可用."""
        self._enable_sso()
        self._start_session()
        response = self._open('/odoo/users')
        self.assertEqual(response.status_code, 303)
        self.assertTrue(
            response.headers['Location'].startswith('/web/login'))
        self.assertNotIn('/wecom/login', response.headers['Location'])

        page = self.url_open('/web/login')
        self.assertEqual(page.status_code, 200)
        self.assertIn(
            f'/wecom/login?company_id={self.company.id}', page.text)

    def test_multiple_enabled_companies_not_redirected(self):
        """多家公司启用 SSO 时不猜测目标公司."""
        self._enable_sso(auto_login=True)
        self._create_company(
            'WeCom SSO 多公司乙', 'ww-sso-multi', sso_enabled=True)
        self._start_session()
        response = self._open('/odoo/users')
        self.assertEqual(response.status_code, 303)
        self.assertTrue(
            response.headers['Location'].startswith('/web/login'))
        self.assertNotIn('/wecom/login', response.headers['Location'])

    def test_query_string_is_kept(self):
        """重定向保留原路径的查询参数."""
        self._enable_sso(auto_login=True)
        self._start_session()
        response = self._open('/odoo/users?foo=bar&x=1')
        self._assert_wecom_redirect(response, '/odoo/users?foo=bar&x=1')

    def test_normal_browser_keeps_login_redirect(self):
        """普通浏览器仍由 Odoo 跳转到自带登录页."""
        self._enable_sso(auto_login=True)
        self._start_session()
        response = self._open('/odoo/users', user_agent=BROWSER_UA)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(
            response.headers['Location'].startswith('/web/login'))
        self.assertNotIn('/wecom/login', response.headers['Location'])

    def test_non_html_request_not_redirected(self):
        """非 HTML 请求不触发企业微信登录跳转."""
        self._enable_sso(auto_login=True)
        self._start_session()
        response = self._open('/odoo/users', accept='application/json')
        self.assertEqual(response.status_code, 303)
        self.assertNotIn('/wecom/login', response.headers['Location'])

    def test_sso_disabled_not_redirected(self):
        """未启用 SSO 时保持 Odoo 原有登录跳转."""
        self.company.write({
            'wecom_sso_enabled': False,
            'wecom_sso_auto_login': True,
        })
        self._start_session()
        response = self._open('/odoo/users')
        self.assertEqual(response.status_code, 303)
        self.assertNotIn('/wecom/login', response.headers['Location'])

    def test_logged_in_user_not_redirected(self):
        """已登录用户在企业微信内访问后台链接不重新进入 SSO."""
        self._enable_sso(auto_login=True)
        self.authenticate('admin', 'admin')
        response = self._open('/odoo/users')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('/wecom/login', response.headers.get('Location', ''))

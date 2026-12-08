# -*- coding: utf-8 -*-
"""企业微信静默登录的 HTTP 流程测试.

所有企业微信接口都在边界打桩，测试不访问真实网络或真实凭证。会话、state
和一次性令牌通过真实 HTTP 请求与 Odoo 会话存储验证。
"""

import re
import time
from unittest import mock
from urllib.parse import parse_qs, quote, urlsplit

from odoo import http
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged
from odoo.tests.common import HOST, Opener, get_db_name

from ..models.res_users import WECOM_OAUTH_TOKEN_SESSION_KEY
from ..services import wecom_api
from ..services import wecom_user_provisioning

AUTHORIZE_PREFIX = 'https://open.weixin.qq.com/connect/oauth2/authorize?'
QR_LOGIN_PREFIX = 'https://login.work.weixin.qq.com/wwlogin/sso/login?'
WECOM_CLIENT_UA = ('Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) wxwork/4.1.20 MicroMessenger/7.0.1')
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')


@tagged('post_install', '-at_install')
class WecomSsoTestBase(HttpCase):
    """提供公司配置、绑定用户、会话与回调工具."""

    @classmethod
    def setUpClass(cls):
        """准备企业微信公司配置与用户组."""
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({
            'wecom_corp_id': 'ww-sso-test',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'sso-app-secret',
            'wecom_contacts_secret': 'sso-contacts-secret',
            'wecom_sync_root_department_id': 1,
            'wecom_sso_enabled': False,
            'wecom_sso_auto_create_users': False,
        })
        cls.internal_group = cls.env.ref('base.group_user')
        cls.portal_group = cls.env.ref('base.group_portal')

    def _enable_sso(self, company=None, auto_create=False, auto_login=False):
        """启用指定公司的静默登录、可选自动建用户和自动免登录."""
        (company or self.company).write({
            'wecom_sso_enabled': True,
            'wecom_sso_auto_create_users': auto_create,
            'wecom_sso_auto_login': auto_login,
        })

    def _create_company(self, name, corp_id, sso_enabled=False):
        """创建一家带企业微信配置的隔离公司."""
        return self.env['res.company'].create({
            'name': name,
            'wecom_corp_id': corp_id,
            'wecom_agent_id': 1000003,
            'wecom_app_secret': 'sso-isolation-app-secret',
            'wecom_contacts_secret': 'sso-isolation-contacts-secret',
            'wecom_sso_enabled': sso_enabled,
        })

    def _create_bound_user(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self, userid='sso-user', company=None, external=False,
            user_active=True, employee_active=True, status=1,
            with_employee=True):
        """创建企业微信用户并绑定员工，按需设置停用与状态."""
        company = company or self.company
        group = self.portal_group if external else self.internal_group
        user = self.env['res.users'].create({
            'name': f'SSO 用户 {userid}',
            'login': f'{userid}@example.com',
            'company_id': company.id,
            'company_ids': [(6, 0, [company.id])],
            'group_ids': [(6, 0, [group.id])],
            'wecom_userid': userid,
        })
        if not user_active:
            user.write({'active': False})
        employee = self.env['hr.employee'].browse()
        if with_employee:
            employee = self.env['hr.employee'].create({
                'name': f'SSO 员工 {userid}',
                'company_id': company.id,
                'wecom_userid': userid,
                'wecom_status': status,
                'wecom_is_synced': True,
            })
            if not employee_active:
                employee.write({'active': False})
            employee.write({'user_id': user.id})
        return user, employee

    def _create_pending_employee(self, userid='sso-new', company=None,
                                 status=1, synced=True):
        """创建尚未绑定用户的企业微信员工."""
        company = company or self.company
        return self.env['hr.employee'].create({
            'name': f'待开通员工 {userid}',
            'company_id': company.id,
            'wecom_userid': userid,
            'wecom_status': status,
            'wecom_is_synced': synced,
        })

    def _start_session(self, extra=None):
        """创建并保存一个未登录会话，绑定到请求 opener."""
        session = http.root.session_store.new()
        session.update(http.get_default_session(), db=get_db_name())
        session.context['lang'] = http.DEFAULT_LANG
        if extra:
            session.update(extra)
        http.root.session_store.save(session)
        self.session = session
        self.opener = Opener(self)
        self.opener.cookies.set(
            'session_id', session.sid, domain=HOST, path='/')
        return session

    def _login(self, next_path='/odoo', company_id=None, user_agent=WECOM_CLIENT_UA):
        """请求 ``/wecom/login``，不自动跟随重定向.

        :param next_path: ``next`` 参数；None 表示不传。
        :param company_id: 可选公司 ID。
        :param user_agent: 请求头 User-Agent，默认模拟企业微信客户端。
        :return: 响应对象。
        """
        params = {}
        if next_path is not None:
            params['next'] = next_path
        if company_id is not None:
            params['company_id'] = company_id
        return self.url_open(
            '/wecom/login', params=params, allow_redirects=False,
            headers={'User-Agent': user_agent})

    def _callback(self, state, code='sso-code'):
        """请求 ``/wecom/oauth/callback``，不自动跟随重定向."""
        return self.url_open(
            '/wecom/oauth/callback',
            params={'code': code, 'state': state},
            allow_redirects=False)

    def _authorize_query(self, response):
        """解析授权重定向的查询参数."""
        location = response.headers.get('Location') or ''
        return location, parse_qs(urlsplit(location).query)

    def _authorize_state(self, response):
        """从授权重定向中取出 state."""
        _location, query = self._authorize_query(response)
        return query['state'][0]

    def _server_session(self, response=None):
        """按当前会话 cookie 读取服务端会话副本."""
        sid = self.opener.cookies.get('session_id')
        if response is not None and response.cookies.get('session_id'):
            sid = response.cookies['session_id']
        return http.root.session_store.get(sid)

    def _login_with_state(
            self, next_path='/odoo', company_id=None,
            user_agent=WECOM_CLIENT_UA):
        """完成 ``/wecom/login`` 并返回 state 与响应."""
        response = self._login(
            next_path=next_path, company_id=company_id, user_agent=user_agent)
        return self._authorize_state(response), response


class TestWecomSsoRouting(WecomSsoTestBase):
    """覆盖 5.1 的路由声明与授权 URL."""

    def test_routes_are_read_write(self):
        """两条登录路由都显式 readonly=False."""
        routing_map = self.env['ir.http'].routing_map()
        for path in ('/wecom/login', '/wecom/oauth/callback'):
            rules = [
                rule for rule in routing_map.iter_rules()
                if rule.rule == path
            ]
            self.assertEqual(len(rules), 1, path)
            self.assertIs(rules[0].endpoint.routing['readonly'], False)

    def test_authorization_url_parameters(self):
        """授权 URL 携带 appid、agentid、scope、state 与锚点."""
        self._enable_sso()
        self._start_session()
        response = self._login(next_path='/web')
        self.assertEqual(response.status_code, 303)
        location, query = self._authorize_query(response)

        self.assertTrue(location.startswith(AUTHORIZE_PREFIX))
        self.assertEqual(
            query['appid'], [self.company.wecom_corp_id])
        self.assertEqual(
            query['agentid'], [str(self.company.wecom_agent_id)])
        self.assertEqual(query['response_type'], ['code'])
        self.assertEqual(query['scope'], ['snsapi_base'])
        self.assertEqual(
            query['redirect_uri'],
            [self.base_url() + '/wecom/oauth/callback'])
        self.assertIn(
            quote(self.base_url() + '/wecom/oauth/callback', safe=''),
            location)
        self.assertEqual(urlsplit(location).fragment, 'wechat_redirect')
        self.assertRegex(query['state'][0], re.compile(r'^[0-9a-f]{32}$'))

    def test_next_is_stored_server_side_only(self):
        """next 只写入会话，不出现在授权 URL 查询参数中."""
        self._enable_sso()
        session = self._start_session()
        state, response = self._login_with_state(next_path='/web')
        _location, query = self._authorize_query(response)

        self.assertNotIn('next', query)
        stored = self._server_session(response)
        record = stored['wecom_oauth_states'][state]
        self.assertEqual(record['company_id'], self.company.id)
        self.assertEqual(record['next'], '/web')
        self.assertTrue(record['created_at'])
        self.assertEqual(session.sid, stored.sid)


class TestWecomQrLogin(WecomSsoTestBase):
    """浏览器打开登录入口时走企业微信扫码登录."""

    def test_browser_gets_qr_login_url(self):
        """普通浏览器打开时重定向到扫码登录页."""
        self._enable_sso()
        self._start_session()
        response = self._login(next_path='/web', user_agent=BROWSER_UA)

        self.assertEqual(response.status_code, 303)
        location, query = self._authorize_query(response)
        self.assertTrue(location.startswith(QR_LOGIN_PREFIX))
        self.assertEqual(query['login_type'], ['CorpApp'])
        self.assertEqual(query['appid'], [self.company.wecom_corp_id])
        self.assertEqual(query['agentid'], [str(self.company.wecom_agent_id)])
        self.assertEqual(
            query['redirect_uri'],
            [self.base_url() + '/wecom/oauth/callback'])
        self.assertRegex(query['state'][0], re.compile(r'^[0-9a-f]{32}$'))
        self.assertNotIn('scope', query)

    def test_wecom_client_still_uses_silent_authorization(self):
        """企业微信客户端内保持 snsapi_base 静默授权."""
        self._enable_sso()
        self._start_session()
        response = self._login(
            next_path='/web', user_agent=WECOM_CLIENT_UA)

        location, query = self._authorize_query(response)
        self.assertTrue(location.startswith(AUTHORIZE_PREFIX))
        self.assertEqual(query['scope'], ['snsapi_base'])

    def test_qr_login_callback_logs_in_bound_user(self):
        """扫码登录的 code 走同一个回调，能建立会话."""
        self._enable_sso()
        user, _employee = self._create_bound_user(userid='qr-login-user')
        self._start_session()
        state, response = self._login_with_state(
            next_path='/web', user_agent=BROWSER_UA)
        self.assertTrue(
            (response.headers.get('Location') or '').startswith(QR_LOGIN_PREFIX))

        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            callback = self._callback(state=state)

        self.assertEqual(callback.status_code, 303)
        self.assertEqual(
            urlsplit(callback.headers['Location']).path, '/web')
        self.assertEqual(self._server_session(callback).uid, user.id)


class TestWecomLoginEntry(WecomSsoTestBase):
    """Odoo 登录页上的企业微信入口."""

    def test_login_page_shows_entry_when_enabled(self):
        """启用登录且配置齐全时登录页出现带图标的入口."""
        self._enable_sso()
        page = self.url_open('/web/login')

        self.assertEqual(page.status_code, 200)
        self.assertIn('企业微信登录', page.text)
        self.assertIn(
            f'/wecom/login?company_id={self.company.id}', page.text)
        # 与 Passkey 等第三方登录同一套 list-group 样式与图标
        self.assertIn('fa-weixin', page.text)
        self.assertIn('wecom_login_link list-group-item', page.text)
        # 企业微信排在 Passkey 之前
        self.assertLess(
            page.text.index('wecom_login_link'),
            page.text.index('passkey_login_link'))

    def test_login_page_hides_entry_when_disabled(self):
        """未启用登录时不出现企业微信入口."""
        self._enable_sso()
        self.company.wecom_sso_enabled = False
        page = self.url_open('/web/login')

        self.assertNotIn('企业微信登录', page.text)
        self.assertNotIn('wecom_login_link', page.text)

    def test_entry_keeps_only_internal_redirect(self):
        """登录页把站内 redirect 带进入口，站外地址不带."""
        self._enable_sso()
        internal = self.url_open('/web/login?redirect=/web/apps')
        self.assertIn('next=%2Fweb%2Fapps', internal.text)

        external = self.url_open(
            '/web/login?redirect=https%3A%2F%2Fevil.example')
        self.assertNotIn('next=', external.text)


class TestWecomSsoLogin(WecomSsoTestBase):
    """覆盖 5.1 至 5.3 的公司解析、登录成功与拒绝路径."""

    def test_callback_logs_in_bound_user(self):
        """state 匹配且身份可用时建立会话并消费一次性令牌."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        self._start_session()
        state, _response = self._login_with_state(next_path='/web')

        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}) as api:
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(urlsplit(response.headers['Location']).path, '/web')
        api.assert_called_once_with(self.company, 'sso-code')
        session = self._server_session(response)
        self.assertEqual(session.uid, user.id)
        self.assertNotIn(WECOM_OAUTH_TOKEN_SESSION_KEY, session)

    def test_callback_rejects_user_from_other_company(self):
        """state 属于 B 公司时不能用 A 公司绑定的用户建立会话."""
        self._enable_sso()
        other = self._create_company(
            'WeCom SSO 跨公司乙', 'ww-sso-cross', sso_enabled=True)
        user, _employee = self._create_bound_user(
            userid='cross-company-user')
        self._start_session()
        state, _response = self._login_with_state(company_id=other.id)
        record = self._server_session()['wecom_oauth_states'][state]
        self.assertEqual(record['company_id'], other.id)

        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session().uid)
        self.assertEqual(
            self.env['res.users'].with_context(active_test=False).search_count([
                ('login', '=', user.login),
            ]), 1,
            '跨公司回调不得为同一登录名创建第二个用户')

    def test_callback_without_code_is_rejected(self):
        """回调缺少 code 时返回 403 与身份验证失败提示，不调用接口."""
        self._enable_sso()
        self._create_bound_user()
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo') as api:
            response = self._callback(state=state, code='')

        self.assertEqual(response.status_code, 403)
        self.assertIn('暂时无法验证企业微信身份', response.text)
        api.assert_not_called()
        self.assertFalse(self._server_session().uid)

    def test_invalid_company_id_is_logged_without_injection(self):
        """非法 company_id 只以固定占位写入单行日志，不注入日志行."""
        self._start_session()
        with self.assertLogs(
                'odoo.addons.wecom_connector.controllers.wecom_login',
                level='WARNING') as logs:
            response = self._login(company_id='bad\nINJECTED')

        self.assertEqual(response.status_code, 403)
        output = '\n'.join(logs.output)
        self.assertIn('invalid', output)
        self.assertNotIn('INJECTED', output)

    def test_logged_in_user_redirects_directly(self):
        """已登录访问 /wecom/login 直接跳转校验后的 next."""
        self.authenticate('admin', 'admin')
        response = self._login(next_path='/web')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(urlsplit(response.headers['Location']).path, '/web')

        unsafe = self._login(next_path='//evil.com')
        self.assertEqual(unsafe.status_code, 303)
        self.assertEqual(urlsplit(unsafe.headers['Location']).path, '/odoo')

    def test_explicit_company_id_selects_company(self):
        """显式 company_id 在多公司启用时仍选择指定公司."""
        self._enable_sso()
        other = self._create_company(
            'WeCom SSO 第二公司', 'ww-sso-second', sso_enabled=True)
        self._start_session()
        state, _response = self._login_with_state(
            company_id=self.company.id)
        record = self._server_session()['wecom_oauth_states'][state]
        self.assertEqual(record['company_id'], self.company.id)
        self.assertNotEqual(record['company_id'], other.id)

    def test_single_enabled_company_is_selected(self):
        """只有一家公司启用 SSO 时未传 company_id 也能登录."""
        self._enable_sso()
        self._start_session()
        state, _response = self._login_with_state()
        record = self._server_session()['wecom_oauth_states'][state]
        self.assertEqual(record['company_id'], self.company.id)

    def test_no_enabled_company_is_rejected(self):
        """0 家公司启用 SSO 时拒绝并渲染错误页."""
        self._start_session()
        response = self._login()
        self.assertEqual(response.status_code, 403)
        self.assertIn('未找到', response.text)

    def test_multiple_enabled_companies_require_company_id(self):
        """多于一家公司启用 SSO 且未传 company_id 时拒绝."""
        self._enable_sso()
        self._create_company(
            'WeCom SSO 多公司乙', 'ww-sso-multi', sso_enabled=True)
        self._start_session()
        response = self._login()
        self.assertEqual(response.status_code, 403)
        self.assertIn('未找到', response.text)

    def test_explicit_disabled_company_is_rejected(self):
        """显式指定未启用 SSO 的公司时拒绝."""
        self._enable_sso()
        disabled = self._create_company(
            'WeCom SSO 未启用', 'ww-sso-disabled', sso_enabled=False)
        self._start_session()
        response = self._login(company_id=disabled.id)
        self.assertEqual(response.status_code, 403)

    def test_state_mismatch_is_rejected_and_logged(self):
        """不在会话中的 state 被拒绝并记录安全日志."""
        self._enable_sso()
        self._start_session()
        self._login()
        with self.assertLogs(
                'odoo.addons.wecom_connector.controllers.wecom_login',
                level='WARNING') as logs:
            response = self._callback(state='0' * 32)
        self.assertEqual(response.status_code, 403)
        self.assertIn('state', '\n'.join(logs.output))
        self.assertFalse(self._server_session().uid)

    def test_expired_state_is_rejected(self):
        """超过 10 分钟的 state 被拒绝且在会话中删除."""
        self._enable_sso()
        self._start_session()
        state, _response = self._login_with_state()
        stored = self._server_session()
        record = stored['wecom_oauth_states'][state]
        record['created_at'] = time.time() - 601
        http.root.session_store.save(stored)

        response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session(response).uid)
        self.assertNotIn(
            state,
            self._server_session(response).get('wecom_oauth_states') or {})

    def test_used_state_is_rejected_on_replay(self):
        """成功登录后重复使用同一 state 不能再次建立会话."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            first = self._callback(state=state)
        self.assertEqual(first.status_code, 303)
        session_after_first = self._server_session(first)
        self.assertEqual(session_after_first.uid, user.id)

        second = self._callback(state=state)

        self.assertEqual(second.status_code, 403)
        self.assertEqual(self._server_session().uid, user.id)

    def test_api_failure_renders_error_without_internals(self):
        """换取身份失败时渲染固定错误页，不泄露凭证或接口原文."""
        self._enable_sso()
        self._start_session()
        state, _response = self._login_with_state()
        leaked = 'auth-error-token-value'
        error = wecom_api.WecomApiError(
            '/cgi-bin/auth/getuserinfo', 40029,
            f'bad secret access_token={leaked}')
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo', side_effect=error):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.company.wecom_app_secret, response.text)
        self.assertNotIn(self.company.wecom_contacts_secret, response.text)
        self.assertNotIn(leaked, response.text)
        self.assertNotIn('40029', response.text)
        self.assertFalse(self._server_session().uid)

    def test_unknown_user_is_rejected(self):
        """企业微信返回的 UserID 未绑定用户时拒绝."""
        self._enable_sso()
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': 'missing-user'}):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 403)
        self.assertIn('未开通', response.text)
        self.assertFalse(self._server_session().uid)

    def test_inactive_user_is_rejected(self):
        """停用用户不能静默登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(user_active=False)
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session().uid)

    def test_archived_employee_is_rejected(self):
        """员工已归档时用户不能登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(employee_active=False)
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session().uid)

    def test_disabled_wecom_status_is_rejected(self):
        """wecom_status 不为 1 时拒绝登录."""
        self._enable_sso()
        user, _employee = self._create_bound_user(status=2)
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session().uid)

    def test_external_user_is_rejected(self):
        """portal 等外部用户不能静默登录内部系统."""
        self._enable_sso()
        user, _employee = self._create_bound_user(external=True)
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._server_session().uid)

    def test_open_redirect_values_fall_back_to_odoo(self):
        """各种开放重定向与编码反斜杠变体都回退 /odoo."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        cases = [
            '//evil.com',
            '/\\evil.com',
            'https://evil.com',
            '%5C',
            '%255c',
            '/odoo\n',
            'https%3A%2F%2Fevil.com',
        ]
        for value in cases:
            with self.subTest(next=value):
                self._start_session()
                state, _response = self._login_with_state(next_path=value)
                with mock.patch.object(
                        wecom_api, 'auth_getuserinfo',
                        return_value={'userid': user.wecom_userid}):
                    response = self._callback(state=state)
                self.assertEqual(response.status_code, 303)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.path, '/odoo')
                self.assertFalse(location.netloc)


class TestWecomSsoMfa(WecomSsoTestBase):
    """覆盖 5.4 的 MFA 分支."""

    def test_mfa_user_is_not_logged_in_directly(self):
        """存在 MFA 时回调只跳 MFA 入口，不直接跳到 next."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        self._start_session()
        state, _response = self._login_with_state(next_path='/web')
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}), \
                mock.patch.object(
                    self.env.registry['res.users'], '_mfa_url',
                    return_value='/web/login/totp'):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, '/web/login/totp')
        self.assertEqual(parse_qs(location.query)['redirect'], ['/web'])
        session = self._server_session(response)
        self.assertFalse(session.uid)
        self.assertEqual(session['pre_uid'], user.id)

    def test_mfa_completion_reaches_next(self):
        """MFA finalize 后同一会话可以访问 next."""
        self._enable_sso()
        user, _employee = self._create_bound_user()
        self._start_session()
        state, _response = self._login_with_state(
            next_path='/web/webclient/load_menus')
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': user.wecom_userid}), \
                mock.patch.object(
                    self.env.registry['res.users'], '_mfa_url',
                    return_value='/web/login/totp'):
            response = self._callback(state=state)
        self.assertEqual(response.status_code, 303)

        session = self._server_session(response)
        self.assertFalse(session.uid)
        session.finalize(self.env)
        http.root.session_store.save(session)
        self.assertEqual(session.uid, user.id)

        target = self.url_open(
            '/web/webclient/load_menus', allow_redirects=True, timeout=30)
        self.assertEqual(target.status_code, 200)
        self.assertEqual(
            urlsplit(target.url).path, '/web/webclient/load_menus')
        self.assertNotIn('/web/login', target.url)


class TestWecomSsoAutoCreate(WecomSsoTestBase):
    """覆盖 5.5 的 SSO 首次登录自动建用户."""

    def test_switch_off_rejects_unbound_employee(self):
        """自动建用户关闭时不为已同步员工建号."""
        self._enable_sso(auto_create=False)
        employee = self._create_pending_employee()
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': employee.wecom_userid}):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(employee.user_id)
        self.assertFalse(self.env['res.users'].with_context(
            active_test=False).search([
                ('login', '=', employee.wecom_userid),
            ]))

    def test_no_employee_rejects_auto_create(self):
        """开关开启但没有已同步员工时按未开通拒绝."""
        self._enable_sso(auto_create=True)
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': 'no-employee-user'}):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.env['res.users'].with_context(
            active_test=False).search([
                ('login', '=', 'no-employee-user'),
            ]))

    def test_switch_on_creates_internal_user_and_binds(self):
        """开关开启时建号、绑定员工、只授予普通内部权限并完成登录."""
        self._enable_sso(auto_create=True)
        employee = self._create_pending_employee()
        self._start_session()
        state, _response = self._login_with_state(next_path='/web')
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': employee.wecom_userid}):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(urlsplit(response.headers['Location']).path, '/web')
        user = self.env['res.users'].with_context(
            active_test=False).search([
                ('login', '=', employee.wecom_userid),
            ])
        self.assertEqual(len(user), 1)
        employee.invalidate_recordset()
        self.assertEqual(employee.user_id, user)
        self.assertEqual(user.wecom_userid, employee.wecom_userid)
        self.assertEqual(user.company_id, self.company)
        self.assertEqual(user.company_ids, self.company)
        self.assertTrue(user.has_group('base.group_user'))
        self.assertFalse(user.has_group('base.group_system'))
        self.assertFalse(user.has_group('hr.group_hr_manager'))
        self.assertEqual(self._server_session(response).uid, user.id)

    def test_provision_failure_is_rejected_without_partial_user(self):
        """自动建号失败时回滚并渲染未开通错误页."""
        self._enable_sso(auto_create=True)
        employee = self._create_pending_employee()
        self._start_session()
        state, _response = self._login_with_state()
        with mock.patch.object(
                wecom_api, 'auth_getuserinfo',
                return_value={'userid': employee.wecom_userid}), \
                mock.patch.object(
                    wecom_user_provisioning, 'provision_user',
                    side_effect=UserError('建号失败')):
            response = self._callback(state=state)

        self.assertEqual(response.status_code, 403)
        employee.invalidate_recordset()
        self.assertFalse(employee.user_id)
        self.assertFalse(self.env['res.users'].with_context(
            active_test=False).search([
                ('login', '=', employee.wecom_userid),
            ]))
        self.assertFalse(self._server_session().uid)

# -*- coding: utf-8 -*-
"""企业微信 API 客户端的测试.

所有 HTTP 调用都通过 ``unittest.mock`` 打桩，测试不会访问真实企业微信，
也不读取真实凭证。
"""

import time
from unittest import mock

import requests

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_api

APP_SECRET = 'test-app-secret'
CONTACTS_SECRET = 'test-contacts-secret'
APP_TOKEN = 'app-token'
CONTACTS_TOKEN = 'contacts-token'


def _json_response(payload, status_code=200):
    """构造 requests 响应替身.

    :param dict payload: ``response.json()`` 的返回值。
    :param int status_code: HTTP 状态码。
    :return: 模拟响应对象。
    """
    response = mock.Mock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


def _invalid_json_response(status_code):
    """构造响应体不是 JSON 的响应替身.

    :param int status_code: HTTP 状态码。
    :return: 模拟响应对象。
    """
    response = mock.Mock()
    response.status_code = status_code
    response.json.side_effect = ValueError('not json')
    return response


def _token_response(token, expires_in=7200):
    """构造 gettoken 成功响应.

    :param str token: access token。
    :param int expires_in: 有效秒数。
    :return: 模拟响应对象。
    """
    return _json_response({
        'errcode': 0,
        'errmsg': 'ok',
        'access_token': token,
        'expires_in': expires_in,
    })


class WecomApiTestBase(TransactionCase):
    """提供测试公司、假凭证与 token 缓存键的公共准备."""

    @classmethod
    def setUpClass(cls):
        """准备测试公司引用."""
        super().setUpClass()
        cls.company = cls.env.company

    def setUp(self):
        """写入假凭证并清空两个角色的 token 缓存."""
        super().setUp()
        self.company.write({
            'wecom_corp_id': 'test-corp',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': APP_SECRET,
            'wecom_contacts_secret': CONTACTS_SECRET,
        })
        self.params = self.env['ir.config_parameter'].sudo()
        for role in ('app', 'contacts'):
            self._clear_token_cache(role)

    def _clear_token_cache(self, role):
        """清空指定角色的 token、过期时间和凭证指纹缓存."""
        for key in (self._token_key(role), self._expiry_key(role),
                    self._fingerprint_key(role)):
            self.params.set_param(key, False)

    def _token_key(self, role):
        """返回当前公司的 token 缓存键."""
        return f'wecom_connector.access_token.{self.company.id}.{role}'

    def _expiry_key(self, role):
        """返回当前公司的 token 过期时间键."""
        return f'wecom_connector.access_token_expiry.{self.company.id}.{role}'

    def _fingerprint_key(self, role):
        """返回当前公司的 token 凭证指纹键."""
        return (
            f'wecom_connector.access_token_fingerprint.'
            f'{self.company.id}.{role}'
        )


@tagged('post_install', '-at_install')
class TestWecomApiToken(WecomApiTestBase):
    """覆盖 token 取用、缓存隔离、过期刷新和凭证指纹绑定."""

    def test_token_cache_keeps_roles_separate(self):
        """两个角色的 token 各用各的 Secret，互不覆盖."""
        def fake_get(_url, params=None, **_kwargs):
            """按 Secret 返回对应的 token."""
            if params['corpsecret'] == APP_SECRET:
                return _token_response(APP_TOKEN)
            return _token_response(CONTACTS_TOKEN)

        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=fake_get) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), APP_TOKEN)
            self.assertEqual(
                wecom_api.gettoken(self.company, 'contacts'),
                CONTACTS_TOKEN)
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), APP_TOKEN)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args_list[0].kwargs['params']['corpsecret'], APP_SECRET)
        self.assertEqual(
            get.call_args_list[1].kwargs['params']['corpsecret'],
            CONTACTS_SECRET)
        self.assertEqual(
            self.params.get_param(self._token_key('app')), APP_TOKEN)
        self.assertEqual(
            self.params.get_param(self._token_key('contacts')),
            CONTACTS_TOKEN)

    def test_token_cache_isolated_by_company(self):
        """其他公司的缓存键不会命中当前公司."""
        other_id = self.company.id + 1
        self.params.set_param(
            f'wecom_connector.access_token.{other_id}.app', 'other-token')
        self.params.set_param(
            f'wecom_connector.access_token_expiry.{other_id}.app',
            str(time.time() + 3600))
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response(APP_TOKEN)) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), APP_TOKEN)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(
            self.params.get_param(self._token_key('app')), APP_TOKEN)

    def test_token_cache_writes_expiry_and_fingerprint(self):
        """成功取 token 后写入 token、过期时间和凭证指纹."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response(APP_TOKEN, expires_in=600)):
            wecom_api.gettoken(self.company, 'app')
        expires_at = float(self.params.get_param(self._expiry_key('app')))
        self.assertGreater(expires_at, time.time() + 590)
        self.assertLess(expires_at, time.time() + 610)
        fingerprint = self.params.get_param(self._fingerprint_key('app'))
        self.assertRegex(fingerprint, r'^[0-9a-f]{64}$')
        self.assertNotIn(APP_SECRET, fingerprint)
        self.assertNotIn('test-corp', fingerprint)

    def test_token_refreshes_before_expiry(self):
        """距过期不足 5 分钟时重新取 token."""
        self.params.set_param(self._token_key('app'), 'stale-token')
        self.params.set_param(
            self._expiry_key('app'), str(time.time() + 60))
        self.params.set_param(
            self._fingerprint_key('app'),
            wecom_api._credential_fingerprint(self.company, 'app'))
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('fresh-token')) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), 'fresh-token')
        self.assertEqual(get.call_count, 1)
        self.assertEqual(
            self.params.get_param(self._token_key('app')), 'fresh-token')

    def test_token_refreshes_when_fingerprint_missing(self):
        """旧缓存没有凭证指纹时视为失效，重新取 token."""
        self.params.set_param(self._token_key('app'), 'legacy-token')
        self.params.set_param(
            self._expiry_key('app'), str(time.time() + 3600))
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('fresh-token')) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), 'fresh-token')
        self.assertEqual(get.call_count, 1)

    def test_token_refreshes_when_corp_id_changes(self):
        """CorpID 变更后旧 token 不再复用."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('old-token')) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), 'old-token')
        self.company.write({'wecom_corp_id': 'test-corp-rotated'})
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('new-token')) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), 'new-token')
        self.assertEqual(get.call_count, 1)
        self.assertEqual(
            self.params.get_param(self._token_key('app')), 'new-token')

    def test_token_refreshes_when_secret_changes(self):
        """对应角色 Secret 变更后旧 token 不再复用，另一角色不受影响."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('old-token')) as get:
            wecom_api.gettoken(self.company, 'app')
        self.company.write({'wecom_app_secret': 'rotated-app-secret'})
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response('new-token')) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), 'new-token')
            self.assertEqual(
                wecom_api.gettoken(self.company, 'contacts'),
                'new-token')
        self.assertEqual(get.call_count, 2)

    def test_token_refreshes_on_invalid_errcode(self):
        """40014/42001 清理对应角色缓存并重取一次."""
        for errcode in (40014, 42001):
            self._clear_token_cache('app')
            responses = [
                _token_response('token-1'),
                _json_response({
                    'errcode': errcode, 'errmsg': 'invalid token'}),
                _token_response('token-2'),
                _json_response({'errcode': 0, 'department': [{'id': 1}]}),
            ]
            with mock.patch.object(
                    wecom_api.requests, 'get',
                    side_effect=responses) as get:
                departments = wecom_api.department_list(self.company)
            self.assertEqual(departments, [{'id': 1}], errcode)
            self.assertEqual(get.call_count, 4, errcode)
            self.assertEqual(
                self.params.get_param(self._token_key('app')),
                'token-2', errcode)

    def test_business_error_not_retried(self):
        """非 token 错误只调用一次并抛出 WecomApiError."""
        responses = [
            _token_response('token-1'),
            _json_response({
                'errcode': 60011, 'errmsg': 'no privilege'}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=responses) as get:
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.department_list(self.company)
        error = caught.exception
        self.assertEqual(error.endpoint, '/cgi-bin/department/list')
        self.assertEqual(error.errcode, 60011)
        self.assertEqual(error.errmsg, 'no privilege')
        self.assertEqual(get.call_count, 2)


@tagged('post_install', '-at_install')
class TestWecomApiClient(WecomApiTestBase):
    """覆盖接口参数、重试策略和按角色的配置校验."""

    def test_department_list_uses_app_token(self):
        """department/list 使用应用 token."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({
                'errcode': 0, 'department': [{'id': 1, 'name': '总部'}]}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            departments = wecom_api.department_list(self.company)
        self.assertEqual(departments, [{'id': 1, 'name': '总部'}])
        params = get.call_args_list[1].kwargs['params']
        self.assertEqual(params['access_token'], APP_TOKEN)
        self.assertTrue(
            get.call_args_list[1].args[0].endswith(
                '/cgi-bin/department/list'))

    def test_user_list_params_and_app_token(self):
        """user/list 带 department_id、不带 fetch_child，使用应用 token."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({
                'errcode': 0, 'userlist': [{'userid': 'u1'}]}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            users = wecom_api.user_list(self.company, 42)
        self.assertEqual(users, [{'userid': 'u1'}])
        params = get.call_args_list[1].kwargs['params']
        self.assertEqual(params['department_id'], 42)
        self.assertEqual(params['access_token'], APP_TOKEN)
        self.assertNotIn('fetch_child', params)

    def test_auth_getuserinfo_uses_app_token_and_code(self):
        """auth/getuserinfo 使用应用 token，并带 code 参数."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'userid': 'wecom-user'}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            identity = wecom_api.auth_getuserinfo(
                self.company, 'the-code')
        self.assertEqual(identity['userid'], 'wecom-user')
        params = get.call_args_list[1].kwargs['params']
        self.assertEqual(params['code'], 'the-code')
        self.assertEqual(params['access_token'], APP_TOKEN)
        self.assertTrue(
            get.call_args_list[1].args[0].endswith(
                '/cgi-bin/auth/getuserinfo'))

    def test_department_simplelist_uses_contacts_token(self):
        """department/simplelist 使用通讯录 token 并返回子部门 ID."""
        responses = [
            _token_response(CONTACTS_TOKEN),
            _json_response({
                'errcode': 0,
                'department_id': [{'id': 3}, {'id': 4}],
            }),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            department_ids = wecom_api.department_simplelist(
                self.company, 7)
        self.assertEqual(department_ids, [3, 4])
        token_params = get.call_args_list[0].kwargs['params']
        self.assertEqual(token_params['corpsecret'], CONTACTS_SECRET)
        params = get.call_args_list[1].kwargs['params']
        self.assertEqual(params['id'], 7)
        self.assertEqual(params['access_token'], CONTACTS_TOKEN)

    def test_user_list_id_posts_cursor_and_limit(self):
        """user/list_id 用 POST，body 含 cursor 与 limit."""
        payload = {
            'errcode': 0,
            'dept_user': [{'userid': 'u1', 'department': [2]}],
            'next_cursor': 'next-1',
        }
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response(CONTACTS_TOKEN)):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    return_value=_json_response(payload)) as post:
                page = wecom_api.user_list_id(
                    self.company, cursor='', limit=500)
        self.assertEqual(page['next_cursor'], 'next-1')
        self.assertEqual(page['dept_user'], [
            {'userid': 'u1', 'department': [2]}])
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['json'], {
            'cursor': '', 'limit': 500})
        self.assertEqual(
            post.call_args.kwargs['params']['access_token'],
            CONTACTS_TOKEN)

    def test_iter_user_ids_walks_all_pages(self):
        """游标翻页到 next_cursor 为空，重复 userid 保留."""
        first_page = _json_response({
            'errcode': 0,
            'dept_user': [
                {'userid': 'u1', 'department': [2]},
                {'userid': 'u1', 'department': [3]},
            ],
            'next_cursor': 'cursor-1',
        })
        second_page = _json_response({
            'errcode': 0,
            'dept_user': [{'userid': 'u2', 'department': [4]}],
            'next_cursor': '',
        })
        with mock.patch.object(
                wecom_api.requests, 'get',
                return_value=_token_response(CONTACTS_TOKEN)):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=[first_page, second_page]) as post:
                members = list(wecom_api.iter_user_ids(
                    self.company, limit=2))
        self.assertEqual([member['userid'] for member in members], [
            'u1', 'u1', 'u2'])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[0].kwargs['json']['cursor'], '')
        self.assertEqual(
            post.call_args_list[1].kwargs['json']['cursor'], 'cursor-1')

    def test_network_timeout_retried_once(self):
        """网络超时只重试一次，第二次成功即返回."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=[
                    requests.Timeout('first'),
                    _token_response(APP_TOKEN),
                ]) as get:
            self.assertEqual(
                wecom_api.gettoken(self.company, 'app'), APP_TOKEN)
        self.assertEqual(get.call_count, 2)

    def test_network_failure_hides_secrets(self):
        """两次网络失败抛 WecomApiError，消息不含 Secret 或 token."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=[
                    requests.Timeout('first'),
                    requests.Timeout('second'),
                ]) as get:
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.gettoken(self.company, 'app')
        message = str(caught.exception)
        self.assertEqual(get.call_count, 2)
        self.assertIn('/cgi-bin/gettoken', message)
        self.assertNotIn(APP_SECRET, message)
        self.assertNotIn('access_token', message)

    def test_server_error_retried_once(self):
        """5xx 重试一次，第二次成功即返回."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({}, status_code=500),
            _json_response({'errcode': 0, 'department': [{'id': 1}]}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            departments = wecom_api.department_list(self.company)
        self.assertEqual(departments, [{'id': 1}])
        self.assertEqual(get.call_count, 3)

    def test_server_error_raises_after_retry(self):
        """两次 5xx 后抛出带状态码的 WecomApiError."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({}, status_code=503),
            _json_response({}, status_code=503),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.department_list(self.company)
        self.assertEqual(get.call_count, 3)
        self.assertIn('503', str(caught.exception))

    def test_client_error_parses_errcode_without_retry(self):
        """4xx 解析 JSON errcode 抛出，且只请求一次."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({
                'errcode': 60011, 'errmsg': 'no privilege'},
                status_code=403),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.department_list(self.company)
        error = caught.exception
        self.assertEqual(error.endpoint, '/cgi-bin/department/list')
        self.assertEqual(error.errcode, 60011)
        self.assertEqual(error.errmsg, 'no privilege')
        self.assertEqual(get.call_count, 2)

    def test_client_error_without_json_reports_status(self):
        """非 JSON 4xx 只报 HTTP 状态码，不重试."""
        responses = [
            _token_response(APP_TOKEN),
            _invalid_json_response(400),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.department_list(self.company)
        self.assertEqual(caught.exception.errcode, 400)
        self.assertIn('400', str(caught.exception))
        self.assertEqual(get.call_count, 2)

    def test_missing_contacts_secret_raises_before_request(self):
        """缺少通讯录 Secret 时通讯录接口在请求前抛 UserError."""
        self.company.write({'wecom_contacts_secret': False})
        with mock.patch.object(wecom_api.requests, 'get') as get:
            with self.assertRaises(UserError):
                wecom_api.department_simplelist(self.company, 1)
        get.assert_not_called()

    def test_missing_app_secret_raises_before_request(self):
        """缺少应用 Secret 时应用接口在请求前抛 UserError."""
        self.company.write({'wecom_app_secret': False})
        with mock.patch.object(wecom_api.requests, 'get') as get:
            with self.assertRaises(UserError):
                wecom_api.auth_getuserinfo(self.company, 'code')
        get.assert_not_called()

    def test_app_role_does_not_require_contacts_secret(self):
        """应用接口只要求 CorpID、AgentID 和应用 Secret."""
        self.company.write({'wecom_contacts_secret': False})
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'department': [{'id': 1}]}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses):
            departments = wecom_api.department_list(self.company)
        self.assertEqual(departments, [{'id': 1}])

    def test_contacts_role_ignores_app_credentials(self):
        """通讯录接口只要求 CorpID 和通讯录 Secret."""
        self.company.write({
            'wecom_app_secret': False,
            'wecom_agent_id': 0,
        })
        responses = [
            _token_response(CONTACTS_TOKEN),
            _json_response({
                'errcode': 0, 'department_id': [{'id': 2}]}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            department_ids = wecom_api.department_simplelist(
                self.company, 1)
        self.assertEqual(department_ids, [2])
        self.assertEqual(
            get.call_args_list[0].kwargs['params']['corpsecret'],
            CONTACTS_SECRET)


@tagged('post_install', '-at_install')
class TestWecomConnectionTest(WecomApiTestBase):
    """覆盖只读联通测试的两侧计数、去重、错误保留和可见范围检查."""

    def _fake_connection_get(self, **options):
        """构造联通测试的 GET 响应.

        可通过关键字覆盖 ``app_departments``、``app_members``、
        ``department_tree``、``department_error``、``user_list_error`` 和
        ``simplelist_error``。

        :return: 供 ``side_effect`` 使用的函数。
        """
        app_departments = options.get(
            'app_departments',
            [{'id': 1}, {'id': 2}, {'id': 3}, {'id': 4}])
        app_members = options.get('app_members', {
            1: [{'userid': 'u1'}, {'userid': 'u2'}],
            2: [{'userid': 'u2'}, {'userid': 'u3'}],
            3: [{'userid': 'u3'}, {'userid': 'u4'}],
            4: [],
        })
        department_tree = options.get(
            'department_tree', {1: [2, 3], 2: [4], 3: [], 4: []})
        department_error = options.get('department_error')
        user_list_error = options.get('user_list_error')
        simplelist_error = options.get('simplelist_error')

        def fake_get(url, params=None, **_kwargs):
            """按接口路径返回假响应."""
            if url.endswith('/cgi-bin/gettoken'):
                token = APP_TOKEN
                if params['corpsecret'] == CONTACTS_SECRET:
                    token = CONTACTS_TOKEN
                return _token_response(token)
            payload = None
            if url.endswith('/cgi-bin/department/list'):
                payload = department_error or {
                    'errcode': 0, 'department': app_departments}
            elif url.endswith('/cgi-bin/user/list'):
                payload = user_list_error or {
                    'errcode': 0,
                    'userlist': app_members.get(params['department_id'], []),
                }
            elif url.endswith('/cgi-bin/department/simplelist'):
                payload = simplelist_error or {
                    'errcode': 0,
                    'department_id': [
                        {'id': department_id}
                        for department_id in department_tree.get(
                            params['id'], [])
                    ],
                }
            if payload is None:
                raise AssertionError(url)
            return _json_response(payload)
        return fake_get

    def _fake_connection_post(self):
        """构造通讯录游标 POST 响应，u1 在两个部门重复出现."""
        return [
            _json_response({
                'errcode': 0,
                'dept_user': [
                    {'userid': 'u1', 'department': [1]},
                    {'userid': 'u1', 'department': [2]},
                    {'userid': 'u2', 'department': [2]},
                ],
                'next_cursor': 'cursor-1',
            }),
            _json_response({
                'errcode': 0,
                'dept_user': [{'userid': 'u2', 'department': [3]}],
                'next_cursor': '',
            }),
        ]

    def test_connection_success_counts(self):
        """联通测试返回两侧计数且不写业务表."""
        department_model = self.env['hr.department'].sudo()
        employee_model = self.env['hr.employee'].sudo()
        user_model = self.env['res.users'].sudo()
        before = (
            department_model.search_count([]),
            employee_model.search_count([]),
            user_model.search_count([]),
        )
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get()):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 4)
        self.assertEqual(result['app_user_count'], 4)
        self.assertEqual(result['contacts_department_count'], 4)
        self.assertEqual(result['contacts_user_count'], 2)
        self.assertFalse(result['first_error'])
        after = (
            department_model.search_count([]),
            employee_model.search_count([]),
            user_model.search_count([]),
        )
        self.assertEqual(before, after)

    def test_connection_counts_contacts_department_tree(self):
        """通讯录部门数从根部门递归统计并按 ID 去重."""
        app_departments = [{'id': department_id} for department_id in range(
            1, 6)]
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    app_departments=app_departments,
                    department_tree={1: [2], 2: [3], 3: [4], 4: [5], 5: []})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['contacts_department_count'], 5)
        self.assertFalse(result['first_error'])

    def test_connection_dedupes_members_by_userid(self):
        """应用与通讯录两侧成员都按 userid 去重."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    app_departments=[{'id': 1}, {'id': 2}],
                    app_members={
                        1: [{'userid': 'u1'}, {'userid': 'u2'}],
                        2: [{'userid': 'u2'}],
                    },
                    department_tree={1: [2], 2: []})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_user_count'], 2)
        self.assertEqual(result['contacts_user_count'], 2)
        self.assertFalse(result['first_error'])

    def test_connection_reports_department_error(self):
        """department/list 失败时记录第一条错误，通讯录侧仍执行."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    department_error={
                        'errcode': 60011, 'errmsg': 'no privilege'})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 0)
        self.assertEqual(result['app_user_count'], 0)
        self.assertEqual(result['contacts_department_count'], 4)
        self.assertEqual(result['contacts_user_count'], 2)
        self.assertEqual(result['first_error'], {
            'endpoint': '/cgi-bin/department/list',
            'errcode': 60011,
            'errmsg': 'no privilege',
        })

    def test_connection_reports_user_visibility_error(self):
        """user/list 失败时保留部门计数并记录应用可见范围错误."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    user_list_error={
                        'errcode': 60011, 'errmsg': 'no privilege'})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 4)
        self.assertEqual(result['app_user_count'], 0)
        self.assertEqual(result['contacts_department_count'], 4)
        self.assertEqual(result['contacts_user_count'], 2)
        self.assertEqual(
            result['first_error'].get('endpoint'), '/cgi-bin/user/list')

    def test_connection_app_mode_mirrors_app_counts(self):
        """缺通讯录 Secret 时按应用模式处理，不再报配置错误."""
        self.company.write({'wecom_contacts_secret': False})
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get()) as get:
            with mock.patch.object(
                    wecom_api.requests, 'post') as post:
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['contacts_mode'], 'app')
        self.assertEqual(result['app_department_count'], 4)
        self.assertEqual(result['app_user_count'], 4)
        self.assertEqual(
            result['contacts_department_count'],
            result['app_department_count'])
        self.assertEqual(
            result['contacts_user_count'], result['app_user_count'])
        self.assertFalse(result['first_error'])
        self.assertGreater(get.call_count, 0)
        post.assert_not_called()

    def test_connection_still_checks_contacts_without_app_secret(self):
        """缺应用 Secret 时通讯录侧仍执行并返回计数."""
        self.company.write({'wecom_app_secret': False})
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get()):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 0)
        self.assertEqual(result['app_user_count'], 0)
        self.assertEqual(result['contacts_department_count'], 4)
        self.assertEqual(result['contacts_user_count'], 2)
        self.assertEqual(result['first_error'].get('endpoint'), 'config')
        self.assertIn('应用 Secret', result['first_error'].get('errmsg'))

    def test_connection_reports_visibility_gap(self):
        """通讯录部门不在应用可见范围时给出缺失部门提示."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    app_departments=[{'id': 1}],
                    app_members={1: [{'userid': 'u1'}]},
                    department_tree={1: [2, 3], 2: [4], 3: [], 4: []})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    side_effect=self._fake_connection_post()):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 1)
        self.assertEqual(result['contacts_department_count'], 4)
        first_error = result['first_error']
        self.assertEqual(first_error.get('endpoint'),
                         '/cgi-bin/department/list')
        self.assertIn('应用可见范围不足', first_error.get('errmsg'))
        self.assertIn('2,3,4', first_error.get('errmsg'))

    def test_connection_reports_missing_config(self):
        """整体配置缺失时返回第一条配置错误，不发请求."""
        self.company.write({
            'wecom_corp_id': False,
            'wecom_app_secret': False,
            'wecom_contacts_secret': False,
        })
        with mock.patch.object(wecom_api.requests, 'get') as get:
            with mock.patch.object(wecom_api.requests, 'post') as post:
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['app_department_count'], 0)
        self.assertEqual(result['contacts_department_count'], 0)
        self.assertEqual(result['first_error'].get('endpoint'), 'config')
        self.assertIn('CorpID', result['first_error'].get('errmsg'))
        get.assert_not_called()
        post.assert_not_called()

    def test_connection_keeps_first_error(self):
        """应用侧先失败时，通讯录侧失败不覆盖第一条错误."""
        with mock.patch.object(
                wecom_api.requests, 'get',
                side_effect=self._fake_connection_get(
                    department_error={
                        'errcode': 60011, 'errmsg': 'no privilege'})):
            with mock.patch.object(
                    wecom_api.requests, 'post',
                    return_value=_json_response({
                        'errcode': 48009, 'errmsg': 'user list failed'})):
                result = wecom_api.test_connection(self.company)
        self.assertEqual(result['contacts_department_count'], 4)
        self.assertEqual(result['contacts_user_count'], 0)
        first_error = result['first_error']
        self.assertEqual(first_error.get('endpoint'),
                         '/cgi-bin/department/list')
        self.assertEqual(first_error.get('errcode'), 60011)


@tagged('post_install', '-at_install')
class TestWecomApiProxy(WecomApiTestBase):
    """覆盖固定出口代理透传与 60020 可信 IP 错误提示."""

    PROXY_URL = 'http://wecom:test-proxy-password@127.0.0.1:3128'

    def test_no_proxy_configured_passes_none(self):
        """未配置代理时显式传 proxies=None，行为与环境变量一致."""
        self.company.write({
            'wecom_http_proxy_enabled': False,
            'wecom_http_proxy': False,
        })
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'department': []}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            wecom_api.department_list(self.company)
        for call in get.call_args_list:
            self.assertIsNone(call.kwargs['proxies'])

    def test_proxy_is_used_by_token_and_business_calls(self):
        """开关打开时 gettoken 与业务接口都带同一个 proxies."""
        self.company.write({
            'wecom_http_proxy_enabled': True,
            'wecom_http_proxy': self.PROXY_URL,
        })
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'department': []}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            wecom_api.department_list(self.company)
        self.assertEqual(get.call_count, 2)
        for call in get.call_args_list:
            self.assertEqual(call.kwargs['proxies'], {
                'http': self.PROXY_URL,
                'https': self.PROXY_URL,
            })

    def test_proxy_disabled_ignores_configured_url(self):
        """开关关闭时保留代理地址但不走代理，便于临时切回直连."""
        self.company.write({
            'wecom_http_proxy_enabled': False,
            'wecom_http_proxy': self.PROXY_URL,
        })
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'department': []}),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses) as get:
            wecom_api.department_list(self.company)
        for call in get.call_args_list:
            self.assertIsNone(call.kwargs['proxies'])

    def test_ip_not_allowed_error_mentions_trusted_ip(self):
        """60020 错误追加可信 IP 与代理配置提示，方便运维定位."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({
                'errcode': 60020,
                'errmsg': 'not allow to access from your ip',
            }),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses):
            with self.assertRaises(wecom_api.WecomApiError) as caught:
                wecom_api.user_list(self.company, 1)
        error = caught.exception
        self.assertEqual(error.errcode, 60020)
        self.assertIn('可信 IP', str(error))
        self.assertIn('HTTP 代理', str(error))

    def test_sso_identity_survives_contacts_ip_block(self):
        """通讯录接口 60020 时静默登录换取身份仍可用."""
        responses = [
            _token_response(APP_TOKEN),
            _json_response({'errcode': 0, 'userid': 'zhangsan'}),
            _json_response({
                'errcode': 60020,
                'errmsg': 'not allow to access from your ip',
            }),
        ]
        with mock.patch.object(
                wecom_api.requests, 'get', side_effect=responses):
            info = wecom_api.auth_getuserinfo(self.company, 'code')
            with self.assertRaises(wecom_api.WecomApiError):
                wecom_api.user_list(self.company, 1)
        self.assertEqual(info['userid'], 'zhangsan')


@tagged('post_install', '-at_install')
class TestWecomScopeModes(WecomApiTestBase):
    """覆盖双 Secret 模式与应用模式的部门/成员范围读取."""

    def _clear_contacts_secret(self):
        """切换为应用模式：清空通讯录同步 Secret."""
        self.company.write({'wecom_contacts_secret': False})

    def test_contacts_mode_uses_simplelist(self):
        """双 Secret 模式用 department/simplelist 取范围."""
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[2, 3]) as simplelist:
            scope = wecom_api.scope_department_ids(self.company, 24)
        self.assertEqual(scope, {2, 3, 24})
        simplelist.assert_called_once_with(self.company, 24)

    def test_app_mode_expands_visible_subtree(self):
        """应用模式用 department/list 按 parentid 展开根部门子树."""
        self._clear_contacts_secret()
        departments = [
            {'id': 24, 'parentid': 1},
            {'id': 28, 'parentid': 24},
            {'id': 29, 'parentid': 28},
            {'id': 30, 'parentid': 1},
        ]
        with mock.patch.object(
                wecom_api, 'department_list', return_value=departments):
            scope = wecom_api.scope_department_ids(self.company, 24)
        self.assertEqual(scope, {24, 28, 29})

    def test_app_mode_root_one_takes_visible_scope(self):
        """应用模式根部门为 1 时以可见范围全部部门为范围."""
        self._clear_contacts_secret()
        departments = [
            {'id': 24, 'parentid': 1},
            {'id': 28, 'parentid': 24},
        ]
        with mock.patch.object(
                wecom_api, 'department_list', return_value=departments):
            scope = wecom_api.scope_department_ids(self.company, 1)
        self.assertEqual(scope, {1, 24, 28})

    def test_app_mode_root_outside_visibility_raises(self):
        """应用模式根部门不在可见范围时报明确错误."""
        self._clear_contacts_secret()
        with mock.patch.object(
                wecom_api, 'department_list',
                return_value=[{'id': 28, 'parentid': 24}]):
            with self.assertRaises(UserError) as caught:
                wecom_api.scope_department_ids(self.company, 3)
        self.assertIn('可见范围', str(caught.exception))

    def test_app_mode_members_come_with_details(self):
        """应用模式一次 user/list 同时给出部门关系与详情."""
        self._clear_contacts_secret()

        def fake_user_list(_company, department_id):
            """按部门返回成员详情."""
            if department_id == 28:
                return [{'userid': 'u1', 'name': '张三', 'department': [28]}]
            return [{'userid': 'u2', 'name': '李四', 'department': [29]}]

        with mock.patch.object(
                wecom_api, 'user_list', side_effect=fake_user_list) as call:
            authoritative, details = wecom_api.scope_members(
                self.company, {28, 29})
        self.assertEqual(authoritative, {'u1': {28}, 'u2': {29}})
        self.assertEqual(details['u1']['name'], '张三')
        self.assertEqual(call.call_count, 2)

    def test_contacts_mode_members_leave_details_empty(self):
        """双 Secret 模式只给部门关系，详情由调用方另取."""
        def fake_iter(_company):
            """模拟 user/list_id 游标输出."""
            yield {'userid': 'u1', 'department': 28}
            yield {'userid': 'u2', 'department': 99}

        with mock.patch.object(
                wecom_api, 'iter_user_ids', side_effect=fake_iter):
            authoritative, details = wecom_api.scope_members(
                self.company, {28})
        self.assertEqual(authoritative, {'u1': {28}})
        self.assertIsNone(details)

    def test_test_connection_app_mode_has_no_config_error(self):
        """未配置通讯录 Secret 时联通测试不再报配置错误."""
        self._clear_contacts_secret()
        with mock.patch.object(
                wecom_api, 'department_list',
                return_value=[{'id': 28, 'parentid': 24}]), \
                mock.patch.object(
                    wecom_api, 'user_list',
                    return_value=[{'userid': 'u1', 'name': '张三',
                                   'department': [28]}]):
            result = wecom_api.test_connection(self.company)
        self.assertFalse(result['first_error'])
        self.assertEqual(result['contacts_mode'], 'app')
        self.assertEqual(result['app_department_count'], 1)
        self.assertEqual(result['app_user_count'], 1)
        self.assertEqual(result['contacts_department_count'], 1)

# -*- coding: utf-8 -*-
"""企业微信公司配置的测试."""

from unittest import mock

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_api


@tagged('post_install', '-at_install')
class TestWecomConfig(TransactionCase):
    """覆盖配置默认值、读写、字段权限、配置校验和设置页保存."""

    @classmethod
    def setUpClass(cls):
        """准备测试用公司引用与普通内部用户.

        测试库的文件存储配置为对象存储，新建公司会写附件并访问外部服务，
        因此这里直接使用当前公司；每个测试的事务回滚保证互不影响。
        """
        super().setUpClass()
        cls.company = cls.env.company
        cls.internal_group = cls.env.ref('base.group_user')
        cls.internal_user = cls.env['res.users'].create({
            'name': 'WeCom 普通用户',
            'login': 'wecom_internal_user@example.com',
            'group_ids': [(6, 0, cls.internal_group.ids)],
        })
        cls.full_config = {
            'wecom_corp_id': 'ww-corp-test',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'app-secret-test',
            'wecom_contacts_secret': 'contacts-secret-test',
            'wecom_sync_root_department_id': 1,
            'wecom_create_users': False,
            'wecom_sso_enabled': False,
            'wecom_sso_auto_login': False,
            'wecom_sso_auto_create_users': False,
            'wecom_job_number_attr': '工号',
        }

    def _apply_full_config(self):
        """把测试公司写成字段齐全的有效配置."""
        self.company.write(self.full_config)

    def test_company_defaults(self):
        """公司字段默认值符合同步与 SSO 的默认关闭策略."""
        self.assertFalse(self.company.wecom_corp_id)
        self.assertEqual(self.company.wecom_agent_id, 0)
        self.assertFalse(self.company.wecom_app_secret)
        self.assertFalse(self.company.wecom_contacts_secret)
        self.assertEqual(self.company.wecom_sync_root_department_id, 1)
        self.assertFalse(self.company.wecom_create_users)
        self.assertFalse(self.company.wecom_sso_enabled)
        self.assertFalse(self.company.wecom_sso_auto_login)
        self.assertFalse(self.company.wecom_sso_auto_create_users)
        self.assertEqual(self.company.wecom_job_number_attr, '工号')

    def test_company_field_round_trip(self):
        """写入全部配置字段后能按原值读回."""
        values = dict(self.full_config)
        values.update({
            'wecom_sync_root_department_id': 42,
            'wecom_create_users': True,
            'wecom_sso_enabled': True,
            'wecom_sso_auto_login': True,
            'wecom_sso_auto_create_users': True,
            'wecom_job_number_attr': '员工编号',
        })
        self.company.write(values)
        self.company.invalidate_recordset()
        for field_name, expected in values.items():
            self.assertEqual(self.company[field_name], expected, field_name)

    def test_secret_fields_hidden_from_internal_user(self):
        """普通内部用户不能读取 Secret 字段."""
        self._apply_full_config()
        with self.assertRaises(AccessError):
            self.company.with_user(self.internal_user).read(
                ['wecom_app_secret'])
        with self.assertRaises(AccessError):
            self.company.with_user(self.internal_user).read(
                ['wecom_contacts_secret'])

    def test_secret_fields_not_writable_by_internal_user(self):
        """普通内部用户不能写入 Secret 字段."""
        with self.assertRaises(AccessError):
            self.company.with_user(self.internal_user).write(
                {'wecom_app_secret': 'changed-by-internal'})
        with self.assertRaises(AccessError):
            self.company.with_user(self.internal_user).write(
                {'wecom_contacts_secret': 'changed-by-internal'})

    def test_secret_fields_readable_by_system_admin(self):
        """系统管理员可以读写 Secret 字段."""
        self.company.write({
            'wecom_app_secret': 'admin-app-secret',
            'wecom_contacts_secret': 'admin-contacts-secret',
        })
        values = self.company.read(
            ['wecom_app_secret', 'wecom_contacts_secret'])[0]
        self.assertEqual(values['wecom_app_secret'], 'admin-app-secret')
        self.assertEqual(values['wecom_contacts_secret'], 'admin-contacts-secret')

    def test_check_config_accepts_complete_config(self):
        """配置齐全时同步与 SSO 校验都通过."""
        self._apply_full_config()
        self.company._check_wecom_config()

    def test_check_config_reports_missing_field(self):
        """缺少任一必填字段时抛出带字段名的用户错误."""
        cases = [
            ('wecom_corp_id', False, 'CorpID'),
            ('wecom_agent_id', 0, 'AgentID'),
            ('wecom_app_secret', False, '应用 Secret'),
        ]
        for field_name, empty_value, label in cases:
            self._apply_full_config()
            self.company.write({field_name: empty_value})
            with self.assertRaises(UserError) as caught:
                self.company._check_wecom_config()
            self.assertIn(label, str(caught.exception))

    def test_check_config_allows_empty_contacts_secret(self):
        """通讯录同步 Secret 可选：留空时走应用模式，不再报配置缺失."""
        self._apply_full_config()
        self.company.write({'wecom_contacts_secret': False})
        self.company._check_wecom_config()
        self.company._check_wecom_config(role='app')

        self.company.write({'wecom_app_secret': False})
        with self.assertRaises(UserError) as caught:
            self.company._check_wecom_config()
        self.assertIn('应用 Secret', str(caught.exception))

    def test_check_config_app_role_skips_contacts_secret(self):
        """应用角色只校验 CorpID、AgentID 和应用 Secret."""
        self._apply_full_config()
        self.company.write({'wecom_contacts_secret': False})
        self.company._check_wecom_config(role='app')

    def test_check_config_contacts_role_skips_app_credentials(self):
        """通讯录角色只校验 CorpID 和通讯录 Secret."""
        self._apply_full_config()
        self.company.write({
            'wecom_app_secret': False,
            'wecom_agent_id': 0,
        })
        self.company._check_wecom_config(role='contacts')
        with self.assertRaises(UserError) as caught:
            self.company._check_wecom_config(role='app')
        self.assertIn('AgentID', str(caught.exception))

    def test_check_config_rejects_unknown_role(self):
        """未知校验角色直接报编程错误."""
        with self.assertRaises(ValueError):
            self.company._check_wecom_config(role='unknown')

    def test_settings_default_sso_disabled(self):
        """设置页默认关闭 SSO 与自动建用户."""
        settings = self.env['res.config.settings'].create({
            'company_id': self.company.id,
        })
        self.assertFalse(settings.wecom_sso_enabled)
        self.assertFalse(settings.wecom_sso_auto_login)
        self.assertFalse(settings.wecom_sso_auto_create_users)
        self.assertFalse(settings.wecom_create_users)

    def test_settings_save_writes_company(self):
        """设置页保存后配置落到 res.company，而不是全局系统参数."""
        settings = self.env['res.config.settings'].create({
            'company_id': self.company.id,
            'wecom_corp_id': 'ww-settings-corp',
            'wecom_agent_id': 1000010,
            'wecom_app_secret': 'settings-app-secret',
            'wecom_contacts_secret': 'settings-contacts-secret',
            'wecom_sync_root_department_id': 7,
            'wecom_create_users': True,
            'wecom_sso_enabled': True,
            'wecom_sso_auto_login': True,
            'wecom_sso_auto_create_users': True,
            'wecom_job_number_attr': '员工编号',
        })
        settings.execute()

        self.company.invalidate_recordset()
        self.assertEqual(self.company.wecom_corp_id, 'ww-settings-corp')
        self.assertEqual(self.company.wecom_agent_id, 1000010)
        self.assertEqual(self.company.wecom_app_secret, 'settings-app-secret')
        self.assertEqual(
            self.company.wecom_contacts_secret, 'settings-contacts-secret')
        self.assertEqual(self.company.wecom_sync_root_department_id, 7)
        self.assertTrue(self.company.wecom_create_users)
        self.assertTrue(self.company.wecom_sso_enabled)
        self.assertTrue(self.company.wecom_sso_auto_login)
        self.assertTrue(self.company.wecom_sso_auto_create_users)
        self.assertEqual(self.company.wecom_job_number_attr, '员工编号')

    def test_settings_test_connection_shows_counts(self):
        """管理员点击测试连接返回含四类计数的通知."""
        settings = self.env['res.config.settings'].create({
            'company_id': self.company.id,
        })
        result = {
            'app_department_count': 4,
            'app_user_count': 3,
            'contacts_department_count': 5,
            'contacts_user_count': 6,
            'first_error': False,
        }
        with mock.patch.object(
                wecom_api, 'test_connection', return_value=result) as test:
            action = settings.wecom_test_connection()
        test.assert_called_once_with(self.company)
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')
        message = action['params']['message']
        self.assertIn('应用：部门 4 个，成员 3 人', message)
        self.assertIn('通讯录：部门 5 个，成员 6 人', message)
        self.assertIn('首个错误：无', message)

    def test_settings_test_connection_shows_first_error(self):
        """存在首个错误时通知使用危险样式并展示错误信息."""
        settings = self.env['res.config.settings'].create({
            'company_id': self.company.id,
        })
        result = {
            'app_department_count': 1,
            'app_user_count': 2,
            'contacts_department_count': 4,
            'contacts_user_count': 2,
            'first_error': {
                'endpoint': '/cgi-bin/department/list',
                'errcode': None,
                'errmsg': '应用可见范围不足，缺少部门: 2,3',
            },
        }
        with mock.patch.object(
                wecom_api, 'test_connection', return_value=result):
            action = settings.wecom_test_connection()
        self.assertEqual(action['params']['type'], 'danger')
        self.assertTrue(action['params']['sticky'])
        self.assertIn('应用可见范围不足', action['params']['message'])

    def test_settings_test_connection_requires_system_admin(self):
        """普通内部用户直接调用测试连接被拒绝，且不访问接口."""
        settings = self.env['res.config.settings'].create({
            'company_id': self.company.id,
        })
        with mock.patch.object(wecom_api, 'test_connection') as test:
            with self.assertRaises(AccessError):
                settings.with_user(
                    self.internal_user).wecom_test_connection()
        test.assert_not_called()

    def test_settings_view_test_button_is_admin_only(self):
        """设置页测试连接按钮带系统管理员 group."""
        view = self.env.ref('wecom_connector.res_config_settings_view_form')
        arch = etree.fromstring(view.arch.encode())
        buttons = arch.xpath("//button[@name='wecom_test_connection']")
        self.assertEqual(len(buttons), 1)
        groups = (buttons[0].get('groups') or '').split(',')
        self.assertIn('base.group_system', groups)

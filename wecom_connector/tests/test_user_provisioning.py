# -*- coding: utf-8 -*-
# pylint: disable=duplicate-code
"""企业微信用户开通与手工绑定的测试.

覆盖开通条件、登录名冲突、管理组限制、员工绑定，以及用户表单和绑定
向导的公司范围与唯一性校验。所有操作在测试事务内完成，不访问网络。
"""

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_user_provisioning


@tagged('post_install', '-at_install')
class WecomUserProvisioningTestBase(TransactionCase):
    """提供公司、普通内部用户与员工构造工具."""

    @classmethod
    def setUpClass(cls):
        """准备公司配置与基础用户组."""
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({
            'wecom_corp_id': 'ww-user-test',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'user-app-secret',
            'wecom_contacts_secret': 'user-contacts-secret',
            'wecom_sync_root_department_id': 1,
        })
        cls.internal_group = cls.env.ref('base.group_user')
        cls.system_group = cls.env.ref('base.group_system')
        cls.hr_manager_group = cls.env.ref('hr.group_hr_manager')
        cls.admin_user = cls.env.ref('base.user_admin')
        cls.internal_user = cls.env['res.users'].create({
            'name': 'WeCom 普通用户',
            'login': 'wecom_provision_internal@example.com',
            'company_id': cls.company.id,
            'company_ids': [(6, 0, [cls.company.id])],
            'group_ids': [(6, 0, [cls.internal_group.id])],
        })

    def _create_employee(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self, userid='wecom-user', name='张三', status=1,
            synced=True, active=True, company=None):
        """创建一名测试员工，按需归档."""
        company = company or self.company
        employee = self.env['hr.employee'].create({
            'name': name,
            'company_id': company.id,
            'wecom_userid': userid,
            'wecom_status': status,
            'wecom_is_synced': synced,
        })
        if not active:
            employee.write({'active': False})
        return employee

    def _create_user(self, login, company=None, wecom_userid=False):
        """创建普通内部用户."""
        company = company or self.company
        return self.env['res.users'].create({
            'name': login,
            'login': login,
            'company_id': company.id,
            'company_ids': [(6, 0, [company.id])],
            'group_ids': [(6, 0, [self.internal_group.id])],
            'wecom_userid': wecom_userid,
        })

    def _create_company(self, name, corp_id):
        """创建一家带企业微信配置的隔离公司."""
        return self.env['res.company'].create({
            'name': name,
            'wecom_corp_id': corp_id,
            'wecom_agent_id': 1000003,
            'wecom_app_secret': 'isolation-app-secret',
            'wecom_contacts_secret': 'isolation-contacts-secret',
        })

    def _wizard(self, user, userid, company=None):
        """创建绑定向导记录."""
        return self.env['wecom.bind.user.wizard'].create({
            'user_id': user.id,
            'wecom_userid': userid,
            'company_id': (company or self.company).id,
        })


class TestWecomUserProvisioning(WecomUserProvisioningTestBase):
    """覆盖 4.3 的可选用户开通."""

    def test_creates_internal_user_and_binds_employee(self):
        """符合条件的员工创建普通内部用户并绑定 employee.user_id."""
        employee = self._create_employee(userid='provision-ok')
        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertTrue(user)
        self.assertFalse(reason)
        self.assertEqual(user.login, 'provision-ok')
        self.assertEqual(user.name, '张三')
        self.assertEqual(user.wecom_userid, 'provision-ok')
        self.assertEqual(user.company_id, self.company)
        self.assertEqual(user.company_ids, self.company)
        self.assertTrue(user.active)
        self.assertFalse(user.share)
        self.assertTrue(user.has_group('base.group_user'))
        self.assertFalse(user.has_group('base.group_system'))
        self.assertFalse(user.has_group('hr.group_hr_manager'))
        self.assertEqual(employee.user_id, user)

    def test_does_not_create_duplicate_user(self):
        """重复调用不会创建第二个用户，也不覆盖绑定."""
        employee = self._create_employee(userid='provision-dup')
        first, reason = wecom_user_provisioning.provision_user(
            self.company, employee)
        self.assertTrue(first)
        self.assertFalse(reason)

        second, reason = wecom_user_provisioning.provision_user(
            self.company, employee)
        self.assertFalse(second)
        self.assertTrue(reason)
        self.assertEqual(employee.user_id, first)
        self.assertEqual(self.env['res.users'].with_context(
            active_test=False).search_count([
                ('login', '=', 'provision-dup')]), 1)

    def test_login_conflict_is_skipped(self):
        """登录名已被占用时跳过，不覆盖现有用户."""
        conflict = self._create_user('provision-conflict')
        employee = self._create_employee(userid='provision-conflict')

        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertFalse(user)
        self.assertIn('登录名', reason)
        self.assertFalse(employee.user_id)
        self.assertEqual(conflict.login, 'provision-conflict')
        self.assertFalse(conflict.wecom_userid)

    def test_existing_wecom_userid_is_skipped(self):
        """同公司已有绑定该 UserID 的用户时跳过，不覆盖."""
        existing = self._create_user(
            'provision-existing@example.com', wecom_userid='provision-existing')
        employee = self._create_employee(userid='provision-existing')

        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertFalse(user)
        self.assertIn('UserID', reason)
        self.assertFalse(employee.user_id)
        self.assertEqual(existing.wecom_userid, 'provision-existing')

    def test_existing_multi_company_userid_is_skipped(self):
        """其他公司主属但可访问目标公司的同 UserID 用户也会被识别."""
        other_company = self._create_company(
            'WeCom 开通多公司', 'ww-user-multi')
        existing = self.env['res.users'].create({
            'name': '多公司已绑定',
            'login': 'provision-multi@example.com',
            'company_id': other_company.id,
            'company_ids': [(6, 0, [
                other_company.id, self.company.id])],
            'group_ids': [(6, 0, [self.internal_group.id])],
            'wecom_userid': 'provision-multi',
        })
        employee = self._create_employee(userid='provision-multi')

        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertFalse(user)
        self.assertIn('UserID', reason)
        self.assertFalse(employee.user_id)
        self.assertEqual(existing.wecom_userid, 'provision-multi')
        self.assertFalse(self.env['res.users'].with_context(
            active_test=False).search_count([
                ('login', '=', 'provision-multi')]))

    def test_skips_employee_with_user(self):
        """已有 user_id 的员工不再开通."""
        employee = self._create_employee(userid='provision-bound')
        employee.write({'user_id': self.internal_user.id})

        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertFalse(user)
        self.assertTrue(reason)

    def test_skips_employee_without_conditions(self):
        """未激活、未同步、状态非 1 或已归档的员工都不开通."""
        cases = [
            ('status-two', {'status': 2}),
            ('status-four', {'status': 4}),
            ('status-five', {'status': 5}),
            ('not-synced', {'synced': False}),
            ('archived', {'active': False}),
        ]
        for userid, options in cases:
            employee = self._create_employee(userid=userid, **options)
            user, reason = wecom_user_provisioning.provision_user(
                self.company, employee)
            self.assertFalse(user, userid)
            self.assertTrue(reason, userid)
            self.assertFalse(self.env['res.users'].with_context(
                active_test=False).search_count([
                    ('login', '=', userid)]), userid)

    def test_skips_employee_from_other_company(self):
        """员工不属于目标公司时不开通."""
        other_company = self._create_company(
            'WeCom 用户隔离公司', 'ww-user-isolation')
        employee = self._create_employee(
            userid='other-company', company=other_company)

        user, reason = wecom_user_provisioning.provision_user(
            self.company, employee)

        self.assertFalse(user)
        self.assertIn('公司', reason)
        self.assertFalse(employee.user_id)


class TestWecomManualBinding(WecomUserProvisioningTestBase):
    """覆盖 4.4 的已有用户手工绑定."""

    def test_bind_existing_user(self):
        """管理员把已有用户绑定到企业微信 UserID."""
        user = self._create_user('bind-ok@example.com')
        wizard = self._wizard(user, 'bind-ok')

        action = wizard.action_bind()

        self.assertEqual(user.wecom_userid, 'bind-ok')
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')

    def test_same_userid_cannot_bind_second_user(self):
        """同一公司内一个 UserID 不能绑定第二个用户."""
        first = self._create_user('bind-first@example.com')
        second = self._create_user('bind-second@example.com')
        self._wizard(first, 'bind-shared').action_bind()

        with self.assertRaises(UserError) as caught:
            self._wizard(second, 'bind-shared').action_bind()
        self.assertIn('已绑定其他用户', str(caught.exception))
        self.assertFalse(second.wecom_userid)

    def test_multi_company_userid_cannot_bind_second_user(self):
        """主公司不同但都可访问目标公司的用户不能重复绑定同一 UserID."""
        other_company = self._create_company(
            'WeCom 多公司绑定公司', 'ww-bind-multi')
        shared_companies = [(6, 0, [
            other_company.id, self.company.id])]
        first = self.env['res.users'].create({
            'name': '多公司甲',
            'login': 'bind-multi-first@example.com',
            'company_id': other_company.id,
            'company_ids': shared_companies,
            'group_ids': [(6, 0, [self.internal_group.id])],
        })
        second = self.env['res.users'].create({
            'name': '多公司乙',
            'login': 'bind-multi-second@example.com',
            'company_id': other_company.id,
            'company_ids': shared_companies,
            'group_ids': [(6, 0, [self.internal_group.id])],
        })

        self._wizard(first, 'bind-multi').action_bind()
        self.assertEqual(first.wecom_userid, 'bind-multi')

        with self.assertRaises(UserError) as caught:
            self._wizard(second, 'bind-multi').action_bind()
        self.assertIn('已绑定其他用户', str(caught.exception))
        self.assertFalse(second.wecom_userid)

    def test_cross_company_binding_rejected(self):
        """用户不属于向导公司时拒绝绑定."""
        other_company = self._create_company(
            'WeCom 绑定隔离公司', 'ww-bind-isolation')
        user = self._create_user(
            'bind-other@example.com', company=other_company)

        with self.assertRaises(UserError) as caught:
            self._wizard(user, 'bind-other').action_bind()
        self.assertIn('不属于公司', str(caught.exception))
        self.assertFalse(user.wecom_userid)

    def test_different_existing_userid_rejected(self):
        """目标用户已有其他非空 UserID 时拒绝覆盖."""
        user = self._create_user(
            'bind-old@example.com', wecom_userid='old-userid')

        with self.assertRaises(UserError) as caught:
            self._wizard(user, 'new-userid').action_bind()
        self.assertIn('不能覆盖', str(caught.exception))
        self.assertEqual(user.wecom_userid, 'old-userid')

    def test_non_admin_cannot_bind(self):
        """普通内部用户不能创建向导或执行绑定."""
        user = self._create_user('bind-target@example.com')
        with self.assertRaises(AccessError):
            self.env['wecom.bind.user.wizard'].with_user(
                self.internal_user).create({
                    'user_id': user.id,
                    'wecom_userid': 'forbidden',
                    'company_id': self.company.id,
                })
        wizard = self._wizard(user, 'forbidden')
        with self.assertRaises(AccessError):
            wizard.with_user(self.internal_user).action_bind()
        self.assertFalse(user.wecom_userid)

    def test_user_form_and_wizard_views_load(self):
        """用户表单、绑定向导与动作可加载，按钮只对管理员展示."""
        user_view = self.env.ref(
            'wecom_connector.view_users_form_inherit_wecom_connector')
        arch = etree.fromstring(user_view.arch.encode())
        fields = arch.xpath("//field[@name='wecom_userid']")
        self.assertEqual(len(fields), 1)
        buttons = arch.xpath("//button[@string='绑定企业微信']")
        self.assertEqual(len(buttons), 1)
        self.assertIn(
            'base.group_system', (buttons[0].get('groups') or '').split(','))
        self.assertIn(
            'default_user_id', buttons[0].get('context') or '')

        wizard_view = self.env.ref(
            'wecom_connector.wecom_bind_user_wizard_view_form')
        wizard_arch = etree.fromstring(wizard_view.arch.encode())
        wizard_buttons = wizard_arch.xpath("//button[@name='action_bind']")
        self.assertEqual(len(wizard_buttons), 1)
        self.assertIn(
            'base.group_system',
            (wizard_buttons[0].get('groups') or '').split(','))

        action = self.env.ref(
            'wecom_connector.wecom_bind_user_wizard_action')
        self.assertEqual(action.res_model, 'wecom.bind.user.wizard')

    def test_bind_wizard_acl_only_for_system_admin(self):
        """绑定向导 ACL 只授予系统管理员."""
        access = self.env['ir.model.access'].search([
            ('model_id.model', '=', 'wecom.bind.user.wizard'),
        ])
        self.assertTrue(access)
        self.assertEqual(access.group_id, self.system_group)

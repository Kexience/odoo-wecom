# -*- coding: utf-8 -*-
"""企业微信部门同步、唯一约束与手动同步向导的测试.

部门清单与详情接口全部打桩，测试不会访问真实企业微信；同步算法与向导
都只在测试事务内写库。应用详情默认不包含企业微信根部门 1，用来验证
“根部门 1 不创建、也不要求详情”的真实场景。
"""

from unittest import mock

from lxml import etree
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_api
from ..services import wecom_department_sync


@tagged('post_install', '-at_install')
class WecomDepartmentTestBase(TransactionCase):
    """提供测试公司、假凭证、部门详情构造与接口打桩工具."""

    @classmethod
    def setUpClass(cls):
        """准备公司配置与普通内部用户."""
        super().setUpClass()
        cls.company = cls.env.company
        cls.department_model = cls.env['hr.department'].with_context(
            active_test=False)
        cls.company.write({
            'wecom_corp_id': 'ww-department-test',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'department-app-secret',
            'wecom_contacts_secret': 'department-contacts-secret',
            'wecom_sync_root_department_id': 1,
        })
        cls.internal_group = cls.env.ref('base.group_user')
        cls.internal_user = cls.env['res.users'].create({
            'name': 'WeCom 部门同步普通用户',
            'login': 'wecom_department_internal@example.com',
            'group_ids': [(6, 0, cls.internal_group.ids)],
        })

    @staticmethod
    def _detail(department_id, name, parentid=1, order=0):
        """构造一条企业微信部门详情."""
        return {
            'id': department_id,
            'name': name,
            'parentid': parentid,
            'order': order,
        }

    def _create_company(self, name, corp_id):
        """创建一家带完整企业微信配置的隔离公司."""
        return self.env['res.company'].create({
            'name': name,
            'wecom_corp_id': corp_id,
            'wecom_agent_id': 1000003,
            'wecom_app_secret': 'isolation-app-secret',
            'wecom_contacts_secret': 'isolation-contacts-secret',
            'wecom_sync_root_department_id': 1,
        })

    def _sync(self, department_ids, details, company=None):
        """打桩通讯录清单与应用详情后执行一次部门同步."""
        company = company or self.company
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=list(department_ids)), mock.patch.object(
                    wecom_api, 'department_list',
                    return_value=list(details)):
            return wecom_department_sync.sync_departments(company)

    def _department(self, wecom_id, company=None):
        """按企业微信部门 ID 查找部门记录，包含归档记录."""
        company = company or self.company
        return self.department_model.search([
            ('company_id', '=', company.id),
            ('wecom_department_id', '=', str(wecom_id)),
        ], limit=1)

    def _create_department(self, wecom_id, name, company=None, active=True):
        """直接创建一条带企业微信 ID 的部门，用于约束与反归档测试."""
        company = company or self.company
        return self.env['hr.department'].create({
            'name': name,
            'company_id': company.id,
            'wecom_department_id': str(wecom_id),
            'wecom_is_synced': True,
            'active': active,
        })


class TestWecomDepartmentConstraint(WecomDepartmentTestBase):
    """覆盖 3.1 的字段与唯一约束."""

    def test_duplicate_wecom_id_in_same_company_rejected(self):
        """同公司重复企业微信部门 ID 触发数据库唯一约束."""
        self._create_department(2, '研发中心')
        with self.assertRaises(IntegrityError):
            self._create_department(2, '重复的研发中心')

    def test_same_wecom_id_in_two_companies_allowed(self):
        """跨公司允许相同的企业微信部门 ID."""
        other_company = self._create_company(
            'WeCom 部门隔离公司', 'ww-department-isolation')
        first = self._create_department(2, '研发中心')
        second = self._create_department(2, '研发中心', company=other_company)
        self.assertNotEqual(first, second)
        self.assertEqual(first.company_id, self.company)
        self.assertEqual(second.company_id, other_company)

    def test_archived_department_found_with_active_test_false(self):
        """归档部门默认查询不可见，关闭 active_test 后可以找到."""
        archived = self._create_department(2, '已撤销部门', active=False)
        self.assertFalse(self.env['hr.department'].search([
            ('id', '=', archived.id),
        ]))
        self.assertEqual(self.department_model.search([
            ('id', '=', archived.id),
        ]), archived)


class TestWecomDepartmentSync(WecomDepartmentTestBase):
    """覆盖 3.2 的部门同步算法."""

    def test_creates_three_level_tree_and_skips_root(self):
        """三层部门树正确创建，根部门 1 不创建为 Odoo 部门."""
        details = [
            self._detail(2, '研发中心', parentid=1, order=5),
            self._detail(3, '后端组', parentid=2, order=1),
        ]
        stats = self._sync([1, 2, 3], details)

        self.assertEqual(stats, {
            'created': 2, 'updated': 0, 'archived': 0, 'failed': 0})
        self.assertFalse(self._department(1))
        center = self._department(2)
        team = self._department(3)
        self.assertEqual(center.name, '研发中心')
        self.assertEqual(center.wecom_order, 5)
        self.assertFalse(center.parent_id)
        self.assertEqual(center.wecom_parent_id, '1')
        self.assertEqual(team.name, '后端组')
        self.assertEqual(team.parent_id, center)
        self.assertEqual(team.wecom_parent_id, '2')
        self.assertTrue(center.wecom_is_synced)
        self.assertEqual(center.company_id, self.company)

    def test_default_root_one_without_app_detail_is_synced(self):
        """应用详情不含根部门 1 时仍同步其下级，1 不创建也不要求名称."""
        stats = self._sync([1, 2, 3], [
            self._detail(2, '研发中心', parentid=1),
            self._detail(3, '后端组', parentid=2),
        ])

        self.assertEqual(stats['created'], 2)
        self.assertFalse(self._department(1))
        self.assertFalse(self._department(2).parent_id)
        self.assertEqual(
            self._department(3).parent_id, self._department(2))

    def test_non_default_root_department_is_synced_with_tree(self):
        """同步根为 5 时 5 及其子部门都创建，5 的父部门不在清单时为顶级."""
        self.company.write({'wecom_sync_root_department_id': 5})
        stats = self._sync([6, 7], [
            self._detail(5, '华东大区', parentid=1, order=3),
            self._detail(6, '上海分部', parentid=5, order=1),
            self._detail(7, '杭州分部', parentid=5, order=2),
        ])

        self.assertEqual(stats, {
            'created': 3, 'updated': 0, 'archived': 0, 'failed': 0})
        root = self._department(5)
        self.assertEqual(root.name, '华东大区')
        self.assertEqual(root.wecom_order, 3)
        self.assertFalse(root.parent_id)
        self.assertEqual(root.wecom_parent_id, '1')
        self.assertEqual(self._department(6).parent_id, root)
        self.assertEqual(self._department(7).parent_id, root)
        self.assertFalse(self._department(1))

    def test_simplelist_called_once_with_sync_root(self):
        """通讯录清单只按根部门调用一次，不逐节点递归."""
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2]) as simplelist, mock.patch.object(
                    wecom_api, 'department_list',
                    return_value=[self._detail(2, '研发中心')]):
            wecom_department_sync.sync_departments(self.company)
        simplelist.assert_called_once_with(self.company, 1)

    def test_updates_name_and_order_without_duplicates(self):
        """重复同步更新名称和排序，不产生重复记录."""
        self._sync([1, 2], [self._detail(2, '旧名称', order=1)])
        stats = self._sync([1, 2], [
            self._detail(2, '新名称', order=9)])

        self.assertEqual(stats['created'], 0)
        self.assertEqual(stats['updated'], 1)
        department = self._department(2)
        self.assertEqual(department.name, '新名称')
        self.assertEqual(department.wecom_order, 9)
        self.assertEqual(len(self.department_model.search([
            ('company_id', '=', self.company.id),
            ('wecom_department_id', '=', '2'),
        ])), 1)

    def test_parent_arriving_after_child_is_bound(self):
        """详情中父部门后到时仍然正确绑定父子关系."""
        self._sync([1, 2, 3], [
            self._detail(3, '后端组', parentid=2),
            self._detail(2, '研发中心', parentid=1),
        ])
        self.assertEqual(self._department(3).parent_id, self._department(2))

    def test_department_missing_from_list_is_archived(self):
        """本次清单未返回的已同步部门被归档，保留记录."""
        self._sync([1, 2, 3], [
            self._detail(2, '研发中心'),
            self._detail(3, '后端组', parentid=2),
        ])
        stats = self._sync([1, 2], [self._detail(2, '研发中心')])

        self.assertEqual(stats['archived'], 1)
        archived = self._department(3)
        self.assertTrue(archived.exists())
        self.assertFalse(archived.active)

    def test_missing_department_reappearing_is_unarchived(self):
        """归档部门重新出现在清单时反归档并重新同步."""
        self._sync([1, 2, 3], [
            self._detail(2, '研发中心'),
            self._detail(3, '后端组', parentid=2),
        ])
        self._sync([1, 2], [self._detail(2, '研发中心')])
        stats = self._sync([1, 2, 3], [
            self._detail(2, '研发中心'),
            self._detail(3, '平台组', parentid=2),
        ])

        self.assertEqual(stats['updated'], 2)
        department = self._department(3)
        self.assertTrue(department.active)
        self.assertEqual(department.name, '平台组')

    def test_manual_department_missing_from_list_is_not_archived(self):
        """手工创建且未标记同步的部门不在清单时保持启用."""
        manual = self.env['hr.department'].create({
            'name': '手工部门',
            'company_id': self.company.id,
            'wecom_department_id': '9',
            'wecom_is_synced': False,
        })
        stats = self._sync([1, 2], [self._detail(2, '研发中心')])

        self.assertEqual(stats['archived'], 0)
        manual.invalidate_recordset()
        self.assertTrue(manual.active)

    def test_coverage_gap_fails_before_any_write(self):
        """应用详情缺少清单部门时整体失败，已有记录不被修改."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        with self.assertRaises(UserError) as caught:
            self._sync([1, 2, 3], [
                self._detail(2, '不应写入的新名称'),
            ])

        self.assertIn('3', str(caught.exception))
        self.assertEqual(self._department(2).name, '原名称')
        self.assertFalse(self._department(3))

    def test_write_failure_rolls_back_created_and_updated_departments(self):
        """写库中途失败时保存点回滚，不留下新增或修改."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        with mock.patch.object(
                wecom_department_sync, '_bind_parents',
                side_effect=UserError('写库阶段中断')):
            with self.assertRaises(UserError):
                self._sync([1, 2, 3], [
                    self._detail(2, '不应写入的新名称'),
                    self._detail(3, '后端组', parentid=2),
                ])

        self.assertEqual(self._department(2).name, '原名称')
        self.assertFalse(self._department(3))

    def test_repeated_sync_is_idempotent(self):
        """相同清单重复同步不产生重复记录."""
        details = [self._detail(2, '研发中心')]
        self._sync([1, 2], details)
        stats = self._sync([1, 2], details)

        self.assertEqual(stats['created'], 0)
        self.assertEqual(stats['updated'], 1)
        self.assertEqual(len(self.department_model.search([
            ('company_id', '=', self.company.id),
            ('wecom_department_id', '!=', False),
        ])), 1)

    def test_same_wecom_id_isolated_between_companies(self):
        """同 ID 不同公司分别同步，互不覆盖."""
        other_company = self._create_company(
            'WeCom 第二同步公司', 'ww-department-test-2')
        self._sync([1, 2], [self._detail(2, '甲公司部门')])
        self._sync(
            [1, 2],
            [self._detail(2, '乙公司部门')],
            company=other_company)

        self.assertEqual(self._department(2).name, '甲公司部门')
        self.assertEqual(
            self._department(2, company=other_company).name, '乙公司部门')

    def test_company_trees_and_archiving_are_isolated(self):
        """两家公司各自的部门树与归档状态互不影响，公司上下文显式隔离."""
        other_company = self._create_company(
            'WeCom 隔离乙公司', 'ww-department-isolation-2')
        self._sync([1, 2, 3], [
            self._detail(2, '甲公司研发', parentid=1),
            self._detail(3, '甲公司后端', parentid=2),
        ])
        self._sync([1, 2, 3], [
            self._detail(2, '乙公司研发', parentid=1),
            self._detail(3, '乙公司后端', parentid=2),
        ], company=other_company)

        first_center = self._department(2)
        second_center = self._department(2, company=other_company)
        self.assertEqual(first_center.name, '甲公司研发')
        self.assertEqual(second_center.name, '乙公司研发')
        self.assertEqual(first_center.company_id, self.company)
        self.assertEqual(second_center.company_id, other_company)
        self.assertEqual(self._department(3).parent_id, first_center)
        self.assertEqual(
            self._department(3, company=other_company).parent_id,
            second_center)

        self._sync([1, 2], [self._detail(2, '甲公司研发', parentid=1)])

        self.assertFalse(self._department(3).active)
        self.assertTrue(self._department(3, company=other_company).active)
        self.assertTrue(second_center.active)

    def test_archived_record_is_reactivated_by_upsert(self):
        """命中已归档记录时反归档并更新字段."""
        archived = self._create_department(2, '旧名称', active=False)
        stats = self._sync([1, 2], [self._detail(2, '新名称')])

        self.assertEqual(stats['created'], 0)
        self.assertEqual(stats['updated'], 1)
        archived.invalidate_recordset()
        self.assertTrue(archived.active)
        self.assertEqual(archived.name, '新名称')

    def test_empty_non_root_department_name_fails_before_write(self):
        """非 1 部门名称为空时整体失败，不产生任何部分写入."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        with self.assertRaises(UserError) as caught:
            self._sync([1, 2, 3], [
                self._detail(2, '不应写入的新名称'),
                self._detail(3, '   '),
            ])

        self.assertIn('名称', str(caught.exception))
        self.assertEqual(self._department(2).name, '原名称')
        self.assertFalse(self._department(3))


class TestWecomSyncDepartmentWizard(WecomDepartmentTestBase):
    """覆盖 3.3 的手动同步向导."""

    def _create_wizard(self, company=None):
        """以管理员身份创建向导记录."""
        return self.env['wecom.sync.department.wizard'].create({
            'company_id': (company or self.company).id,
        })

    def test_wizard_defaults_to_current_company(self):
        """向导公司字段默认取当前公司."""
        wizard = self.env['wecom.sync.department.wizard'].create({})
        self.assertEqual(wizard.company_id, self.env.company)

    def test_wizard_sync_success_writes_statistics(self):
        """管理员同步成功，统计与通知内容正确."""
        wizard = self._create_wizard()
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2, 3]), mock.patch.object(
                    wecom_api, 'department_list',
                    return_value=[
                        self._detail(2, '研发中心'),
                        self._detail(3, '后端组', parentid=2),
                    ]):
            action = wizard.action_sync()

        self.assertEqual(wizard.created_count, 2)
        self.assertEqual(wizard.updated_count, 0)
        self.assertEqual(wizard.archived_count, 0)
        self.assertEqual(wizard.failed_count, 0)
        self.assertFalse(wizard.error_message)
        self.assertGreaterEqual(wizard.duration, 0)
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('新增 2 个', action['params']['message'])
        self.assertEqual(self._department(3).parent_id, self._department(2))

    def test_wizard_api_failure_shows_error_without_partial_write(self):
        """接口失败时展示错误，且没有留下部分写入."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        wizard = self._create_wizard()
        error = wecom_api.WecomApiError(
            '/cgi-bin/department/list', 60011, 'no privilege to access')
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2, 3]), mock.patch.object(
                    wecom_api, 'department_list', side_effect=error):
            action = wizard.action_sync()

        self.assertEqual(wizard.failed_count, 1)
        self.assertIn('no privilege to access', wizard.error_message)
        self.assertEqual(wizard.created_count, 0)
        self.assertEqual(self._department(2).name, '原名称')
        self.assertFalse(self._department(3))
        self.assertEqual(action['res_model'], 'wecom.sync.department.wizard')
        self.assertEqual(action['res_id'], wizard.id)

    def test_wizard_write_failure_rolls_back_partial_writes(self):
        """写库阶段失败时向导显示错误，数据库没有新增或修改."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        wizard = self._create_wizard()
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2, 3]), mock.patch.object(
                    wecom_api, 'department_list',
                    return_value=[self._detail(2, '不应写入的新名称'),
                                  self._detail(3, '后端组', parentid=2)]), \
                mock.patch.object(
                    wecom_department_sync, '_bind_parents',
                    side_effect=UserError('写库阶段中断')):
            action = wizard.action_sync()

        self.assertEqual(wizard.failed_count, 1)
        self.assertIn('写库阶段中断', wizard.error_message)
        self.assertEqual(wizard.created_count, 0)
        self.assertEqual(self._department(2).name, '原名称')
        self.assertFalse(self._department(3))
        self.assertEqual(action['res_model'], 'wecom.sync.department.wizard')
        self.assertEqual(action['res_id'], wizard.id)

    def test_wizard_coverage_failure_keeps_previous_data(self):
        """覆盖校验失败时向导显示错误且保留原部门."""
        self._sync([1, 2], [self._detail(2, '原名称')])
        wizard = self._create_wizard()
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2, 3]), mock.patch.object(
                    wecom_api, 'department_list',
                    return_value=[self._detail(2, '新名称')]):
            wizard.action_sync()

        self.assertEqual(wizard.failed_count, 1)
        self.assertIn('3', wizard.error_message)
        self.assertEqual(self._department(2).name, '原名称')

    def test_non_admin_cannot_create_or_run_wizard(self):
        """普通内部用户既不能创建向导，也不能调用同步方法."""
        with self.assertRaises(AccessError):
            self.env['wecom.sync.department.wizard'].with_user(
                self.internal_user).create({'company_id': self.company.id})

        wizard = self._create_wizard()
        with mock.patch.object(
                wecom_department_sync, 'sync_departments') as sync:
            with self.assertRaises(AccessError):
                wizard.with_user(self.internal_user).action_sync()
        sync.assert_not_called()

    def test_wizard_view_and_settings_button_load(self):
        """向导视图、动作与设置页按钮可加载且只对管理员展示."""
        view = self.env.ref(
            'wecom_connector.wecom_sync_department_wizard_view_form')
        arch = etree.fromstring(view.arch.encode())
        buttons = arch.xpath("//button[@name='action_sync']")
        self.assertEqual(len(buttons), 1)
        self.assertIn(
            'base.group_system', (buttons[0].get('groups') or '').split(','))

        action = self.env.ref(
            'wecom_connector.wecom_sync_department_wizard_action')
        self.assertEqual(action.res_model, 'wecom.sync.department.wizard')

        settings_view = self.env.ref(
            'wecom_connector.res_config_settings_view_form')
        settings_arch = etree.fromstring(settings_view.arch.encode())
        setting_buttons = settings_arch.xpath(
            "//setting[@id='wecom_sync_department_setting']/button")
        self.assertEqual(len(setting_buttons), 1)
        self.assertEqual(setting_buttons[0].get('type'), 'action')
        self.assertIn(
            'base.group_system',
            (setting_buttons[0].get('groups') or '').split(','))

    def test_wizard_acl_only_for_system_admin(self):
        """向导 ACL 只授予系统管理员."""
        access = self.env['ir.model.access'].search([
            ('model_id.model', '=', 'wecom.sync.department.wizard'),
        ])
        self.assertTrue(access)
        self.assertEqual(
            access.group_id, self.env.ref('base.group_system'))

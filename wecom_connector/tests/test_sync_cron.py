# -*- coding: utf-8 -*-
"""企业微信人员同步日志与每日 cron 的测试.

cron 入口按公司隔离：单公司失败只回滚该公司业务写入，失败日志在回滚后
单独写入；测试通过打桩 ``sync_employees`` 模拟成功与失败，不访问网络。
"""

from unittest import mock

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_employee_sync


@tagged('post_install', '-at_install')
class WecomSyncCronTestBase(TransactionCase):
    """提供多公司与同步统计构造工具."""

    @classmethod
    def setUpClass(cls):
        """准备主公司企业微信配置."""
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({
            'wecom_corp_id': 'ww-cron-main',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'cron-app-secret',
            'wecom_contacts_secret': 'cron-contacts-secret',
            'wecom_sync_root_department_id': 1,
        })
        cls.log_model = cls.env['wecom.sync.log']

    def _create_company(self, name, corp_id):
        """创建一家带企业微信 CorpID 的隔离公司."""
        return self.env['res.company'].create({
            'name': name,
            'wecom_corp_id': corp_id,
            'wecom_agent_id': 1000003,
            'wecom_app_secret': 'cron-isolation-app-secret',
            'wecom_contacts_secret': 'cron-isolation-contacts-secret',
        })

    @staticmethod
    def _stats(created=0, updated=0, archived=0, provisioned=0, skipped=0):
        """构造同步统计字典."""
        return {
            'created': created,
            'updated': updated,
            'archived': archived,
            'provisioned': provisioned,
            'skipped': skipped,
            'failed': 0,
        }

    def _run_cron(self):
        """调用 cron 入口方法."""
        self.env['res.company']._cron_wecom_sync_employees()


class TestWecomSyncLog(WecomSyncCronTestBase):
    """覆盖 4.5 的日志模型与 cron 数据."""

    def test_log_fields_and_defaults(self):
        """日志模型包含约定字段并按开始时间倒序."""
        log = self.log_model.create({
            'company_id': self.company.id,
            'result': 'success',
        })
        self.assertEqual(self.log_model._order, 'started_at desc, id desc')
        self.assertTrue(log.started_at)
        self.assertEqual(log.created_count, 0)
        self.assertEqual(log.updated_count, 0)
        self.assertEqual(log.archived_count, 0)
        self.assertEqual(log.provisioned_count, 0)
        self.assertEqual(log.skipped_count, 0)
        for field_name in (
                'started_at', 'finished_at', 'result', 'error_summary'):
            self.assertIn(field_name, self.log_model._fields)

    def test_cron_is_disabled_by_default(self):
        """每日人员同步 cron 默认停用，频率为每天一次."""
        cron = self.env.ref('wecom_connector.ir_cron_wecom_sync_employees')
        self.assertFalse(cron.active)
        self.assertEqual(cron.interval_number, 1)
        self.assertEqual(cron.interval_type, 'days')
        self.assertEqual(cron.model_id.model, 'res.company')
        self.assertIn('_cron_wecom_sync_employees', cron.code)

    def test_log_acl_only_for_system_admin(self):
        """同步日志 ACL 只授予系统管理员."""
        access = self.env['ir.model.access'].search([
            ('model_id.model', '=', 'wecom.sync.log'),
        ])
        self.assertTrue(access)
        self.assertEqual(
            access.group_id, self.env.ref('base.group_system'))


class TestWecomSyncCron(WecomSyncCronTestBase):
    """覆盖 4.5 的多公司 cron 隔离与失败日志."""

    def test_single_company_failure_does_not_stop_others(self):
        """一家公司失败不影响其他公司，成功公司日志统计正确."""
        other_company = self._create_company(
            'WeCom Cron 第二公司', 'ww-cron-second')

        def fake_sync(company):
            if company.id == self.company.id:
                raise UserError(self.env._('应用接口失败'))
            return self._stats(created=2, updated=1, archived=1,
                               provisioned=1, skipped=1)

        with mock.patch.object(
                wecom_employee_sync, 'sync_employees',
                side_effect=fake_sync):
            self._run_cron()

        failed = self.log_model.search([
            ('company_id', '=', self.company.id),
        ])
        succeeded = self.log_model.search([
            ('company_id', '=', other_company.id),
        ])
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed.result, 'failed')
        self.assertIn('应用接口失败', failed.error_summary)
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(succeeded.result, 'success')
        self.assertEqual(succeeded.created_count, 2)
        self.assertEqual(succeeded.updated_count, 1)
        self.assertEqual(succeeded.archived_count, 1)
        self.assertEqual(succeeded.provisioned_count, 1)
        self.assertEqual(succeeded.skipped_count, 1)
        self.assertFalse(succeeded.error_summary)
        self.assertTrue(succeeded.finished_at)

    def test_failed_company_business_writes_are_rolled_back_and_logged(self):
        """业务保存点回滚后仍写入失败日志."""
        def fake_sync(company):
            self.env['hr.employee'].create({
                'name': '应被回滚的员工',
                'company_id': company.id,
            })
            raise UserError(self.env._('写库阶段失败'))

        with mock.patch.object(
                wecom_employee_sync, 'sync_employees',
                side_effect=fake_sync):
            self._run_cron()

        self.assertFalse(self.env['hr.employee'].with_context(
            active_test=False).search([
                ('name', '=', '应被回滚的员工'),
            ]))
        log = self.log_model.search([
            ('company_id', '=', self.company.id),
        ])
        self.assertEqual(len(log), 1)
        self.assertEqual(log.result, 'failed')
        self.assertIn('写库阶段失败', log.error_summary)

    def test_multiple_companies_log_correct_company_id(self):
        """多公司成功日志分别记录正确公司 ID 与统计."""
        second = self._create_company(
            'WeCom Cron 多公司甲', 'ww-cron-multi-a')
        third = self._create_company(
            'WeCom Cron 多公司乙', 'ww-cron-multi-b')
        counts = {
            self.company.id: 1,
            second.id: 2,
            third.id: 3,
        }

        def fake_sync(company):
            return self._stats(created=counts[company.id])

        with mock.patch.object(
                wecom_employee_sync, 'sync_employees',
                side_effect=fake_sync):
            self._run_cron()

        for company_id, created in counts.items():
            log = self.log_model.search([
                ('company_id', '=', company_id),
            ])
            self.assertEqual(len(log), 1)
            self.assertEqual(log.company_id.id, company_id)
            self.assertEqual(log.result, 'success')
            self.assertEqual(log.created_count, created)

    def test_skips_company_without_corp_id(self):
        """未配置 CorpID 的公司不参与定时同步."""
        without_corp = self.env['res.company'].create({
            'name': 'WeCom 无 CorpID 公司',
        })
        other_company = self._create_company(
            'WeCom Cron 有 CorpID 公司', 'ww-cron-with-corp')

        with mock.patch.object(
                wecom_employee_sync, 'sync_employees',
                return_value=self._stats()) as sync:
            self._run_cron()

        synced_ids = {
            call.args[0].id for call in sync.call_args_list
        }
        self.assertIn(self.company.id, synced_ids)
        self.assertIn(other_company.id, synced_ids)
        self.assertNotIn(without_corp.id, synced_ids)

    def test_error_summary_excludes_secrets_and_tokens(self):
        """失败摘要剔除 Secret/token，并在 500 字符处截断."""
        app_secret = self.company.wecom_app_secret
        contacts_secret = self.company.wecom_contacts_secret
        token_value = 'cron-unit-token-value'
        contacts_token_value = 'cron-unit-contacts-token'
        message = (
            f'access_token={token_value} corpsecret={contacts_token_value} '
            + 'x' * 480
            + f' {app_secret} {contacts_secret}')
        self.assertGreater(len(message), 500)
        self.assertGreater(message.index(app_secret), 500)
        self.assertGreater(message.index(contacts_secret), 500)

        def fake_sync(_company):
            raise UserError(message)

        with mock.patch.object(
                wecom_employee_sync, 'sync_employees',
                side_effect=fake_sync):
            self._run_cron()

        log = self.log_model.search([
            ('company_id', '=', self.company.id),
        ])
        self.assertEqual(len(log), 1)
        self.assertEqual(log.result, 'failed')
        self.assertEqual(len(log.error_summary), 500)
        self.assertNotIn(app_secret, log.error_summary)
        self.assertNotIn(contacts_secret, log.error_summary)
        self.assertNotIn(token_value, log.error_summary)
        self.assertNotIn(contacts_token_value, log.error_summary)
        self.assertIn('access_token=***', log.error_summary)
        self.assertIn('corpsecret=***', log.error_summary)

    def test_sync_log_views_and_menus_load(self):
        """同步日志列表/搜索与同步菜单加载且只对系统管理员开放."""
        list_view = self.env.ref('wecom_connector.wecom_sync_log_view_list')
        search_view = self.env.ref(
            'wecom_connector.wecom_sync_log_view_search')
        self.assertIn('started_at', list_view.arch)
        self.assertIn('result', search_view.arch)
        action = self.env.ref('wecom_connector.wecom_sync_log_action')
        self.assertEqual(action.res_model, 'wecom.sync.log')
        self.assertEqual(action.view_mode, 'list,form')

        system_group = self.env.ref('base.group_system')
        root_menu = self.env.ref('wecom_connector.wecom_menu_root')
        self.assertIn(system_group, root_menu.group_ids)
        menu_actions = {
            'wecom_menu_sync_department':
                'wecom_sync_department_wizard_action',
            'wecom_menu_sync_employee':
                'wecom_sync_employee_wizard_action',
            'wecom_menu_sync_log': 'wecom_sync_log_action',
        }
        for menu_xmlid, action_xmlid in menu_actions.items():
            menu = self.env.ref(f'wecom_connector.{menu_xmlid}')
            self.assertEqual(menu.parent_id, root_menu)
            self.assertEqual(
                menu.action,
                self.env.ref(f'wecom_connector.{action_xmlid}'))
            self.assertIn(system_group, menu.group_ids)

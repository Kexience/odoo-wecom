# -*- coding: utf-8 -*-
# pylint: disable=duplicate-code
"""企业微信人员同步、字段约束与手动同步向导的测试.

成员清单与详情接口全部打桩，测试不会访问真实企业微信；同步算法只在
测试事务内写库。测试覆盖新增/更新/调岗、敏感字段保留与清空、工号映射、
退出归档、重新入职、整体失败回滚以及跨公司隔离。
"""

from unittest import mock

from lxml import etree
from psycopg2 import IntegrityError

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..services import wecom_api
from ..services import wecom_employee_sync


@tagged('post_install', '-at_install')
class WecomEmployeeTestBase(TransactionCase):
    """提供测试公司、部门、成员详情构造与接口打桩工具."""

    @classmethod
    def setUpClass(cls):
        """准备公司配置、同步范围内的部门与普通内部用户."""
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({
            'wecom_corp_id': 'ww-employee-test',
            'wecom_agent_id': 1000002,
            'wecom_app_secret': 'employee-app-secret',
            'wecom_contacts_secret': 'employee-contacts-secret',
            'wecom_sync_root_department_id': 1,
            'wecom_create_users': False,
            'wecom_job_number_attr': '工号',
        })
        cls.department_model = cls.env['hr.department'].with_context(
            active_test=False)
        cls.employee_model = cls.env['hr.employee'].with_context(
            active_test=False)
        cls.user_model = cls.env['res.users'].with_context(
            active_test=False)
        cls.internal_group = cls.env.ref('base.group_user')
        cls.department_2 = cls._create_department(2, '研发中心')
        cls.department_3 = cls._create_department(3, '后端组')
        cls.department_4 = cls._create_department(4, '产品部')

    @classmethod
    def _create_department(cls, wecom_id, name):
        """创建一条带企业微信 ID 的同步部门."""
        return cls.env['hr.department'].create({
            'name': name,
            'company_id': cls.company.id,
            'wecom_department_id': str(wecom_id),
            'wecom_is_synced': True,
        })

    def _create_company(self, name, corp_id, create_users=False):
        """创建一家带完整企业微信配置的隔离公司."""
        return self.env['res.company'].create({
            'name': name,
            'wecom_corp_id': corp_id,
            'wecom_agent_id': 1000003,
            'wecom_app_secret': 'isolation-app-secret',
            'wecom_contacts_secret': 'isolation-contacts-secret',
            'wecom_sync_root_department_id': 1,
            'wecom_create_users': create_users,
            'wecom_job_number_attr': '工号',
        })

    @staticmethod
    def _record(userid, department=2):
        """构造一条通讯录权威清单记录（真实形状：department 为整数）."""
        return {'userid': userid, 'department': department}

    @staticmethod
    def _detail(userid, name='张三', departments=(2,), main_department=2,
                status=1, **extra):
        """构造一条企业微信成员详情."""
        detail = {
            'userid': userid,
            'name': name,
            'department': list(departments),
            'main_department': main_department,
            'status': status,
        }
        detail.update(extra)
        return detail

    def _sync(self, records, details_by_department, company=None,
              scope=(1, 2, 3, 4)):
        """打桩通讯录清单与成员详情后执行一次人员同步."""
        company = company or self.company
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=list(scope)), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter(records)), mock.patch.object(
                        wecom_api, 'user_list',
                        side_effect=lambda _company, department_id: list(
                            details_by_department.get(department_id, []))):
            return wecom_employee_sync.sync_employees(company)

    def _sync_app_mode(self, departments, details_by_department,
                       company=None):
        """清空通讯录 Secret 后按应用模式执行一次人员同步.

        :param list departments: ``department/list`` 返回的部门字典列表。
        :param dict details_by_department: ``{企业微信部门 ID: [成员详情]}``。
        :param company: 目标公司；默认测试公司。
        :return: ``sync_employees`` 的统计字典。
        """
        company = company or self.company
        original_secret = company.wecom_contacts_secret
        company.write({'wecom_contacts_secret': False})
        self.addCleanup(
            company.write, {'wecom_contacts_secret': original_secret})
        with mock.patch.object(
                wecom_api, 'department_list', return_value=list(departments)
        ), mock.patch.object(
                wecom_api, 'user_list',
                side_effect=lambda _company, department_id: list(
                    details_by_department.get(department_id, []))):
            return wecom_employee_sync.sync_employees(company)

    def _employee(self, userid, company=None):
        """按企业微信 UserID 查找员工，包含归档记录."""
        company = company or self.company
        return self.employee_model.search([
            ('company_id', '=', company.id),
            ('wecom_userid', '=', userid),
        ], limit=1)

    def _create_user(self, login, company=None, wecom_userid=False):
        """创建普通内部用户，用于绑定与停用测试."""
        company = company or self.company
        return self.env['res.users'].create({
            'name': login,
            'login': login,
            'company_id': company.id,
            'company_ids': [(6, 0, [company.id])],
            'group_ids': [(6, 0, [self.internal_group.id])],
            'wecom_userid': wecom_userid,
        })

    def _bind_user(self, employee, user):
        """把员工绑定到指定用户."""
        employee.write({'user_id': user.id})
        return employee


class TestWecomEmployeeConstraint(WecomEmployeeTestBase):
    """覆盖 4.1 的字段与唯一约束."""

    def test_duplicate_employee_userid_in_same_company_rejected(self):
        """同公司重复企业微信 UserID 触发数据库唯一约束."""
        self.env['hr.employee'].create({
            'name': '张三',
            'company_id': self.company.id,
            'wecom_userid': 'dup-user',
        })
        with self.assertRaises(IntegrityError):
            self.env['hr.employee'].create({
                'name': '李四',
                'company_id': self.company.id,
                'wecom_userid': 'dup-user',
            })

    def test_duplicate_user_userid_in_same_company_rejected(self):
        """同公司重复企业微信 UserID 的用户触发唯一约束."""
        self._create_user('dup-user-1@example.com', wecom_userid='dup-user')
        with self.assertRaises(IntegrityError):
            self._create_user(
                'dup-user-2@example.com', wecom_userid='dup-user')

    def test_same_userid_in_two_companies_allowed(self):
        """跨公司允许相同的企业微信 UserID."""
        other_company = self._create_company(
            'WeCom 人员隔离公司', 'ww-employee-isolation')
        first = self.env['hr.employee'].create({
            'name': '张三',
            'company_id': self.company.id,
            'wecom_userid': 'same-user',
        })
        second = self.env['hr.employee'].create({
            'name': '张三',
            'company_id': other_company.id,
            'wecom_userid': 'same-user',
        })
        self.assertNotEqual(first, second)
        self.assertEqual(first.company_id, self.company)
        self.assertEqual(second.company_id, other_company)

    def test_archived_employee_found_with_active_test_false(self):
        """归档员工默认查询不可见，关闭 active_test 后可以找到."""
        employee = self.env['hr.employee'].create({
            'name': '已归档员工',
            'company_id': self.company.id,
            'wecom_userid': 'archived-user',
        })
        employee.write({'active': False})
        self.assertFalse(self.env['hr.employee'].search([
            ('id', '=', employee.id),
        ]))
        self.assertEqual(self.employee_model.search([
            ('id', '=', employee.id),
        ]), employee)


class TestWecomEmployeeSync(WecomEmployeeTestBase):  # pylint: disable=too-many-public-methods
    """覆盖 4.2 的人员同步算法."""

    def test_creates_employee_with_mapped_fields(self):
        """新增员工映射姓名、手机、邮箱、性别、职位、部门、工号与状态."""
        detail = self._detail(
            'zhangsan', name='张三', departments=(2, 3), main_department=2,
            mobile='13800000000', biz_mail='zhangsan@example.com',
            email='old@example.com', gender=1, position='工程师',
            extattr={'attrs': [
                {'name': '工号', 'type': 0, 'text': {'value': 'E001'}}]})
        stats = self._sync(
            [self._record('zhangsan', 2), self._record('zhangsan', 3)],
            {2: [detail], 3: [detail]})

        self.assertEqual(stats['created'], 1)
        employee = self._employee('zhangsan')
        self.assertEqual(employee.name, '张三')
        self.assertEqual(employee.mobile_phone, '13800000000')
        self.assertEqual(employee.work_email, 'zhangsan@example.com')
        self.assertEqual(employee.sex, 'male')
        self.assertEqual(employee.job_title, '工程师')
        self.assertEqual(employee.department_id, self.department_2)
        self.assertEqual(
            employee.wecom_department_ids,
            self.department_2 | self.department_3)
        self.assertEqual(employee.wecom_employee_no, 'E001')
        self.assertEqual(employee.wecom_status, 1)
        self.assertTrue(employee.wecom_is_synced)
        self.assertEqual(employee.company_id, self.company)
        self.assertFalse(employee.barcode)

    def test_email_falls_back_to_email_key(self):
        """biz_mail 为空时回退 email 字段."""
        detail = self._detail(
            'lisi', name='李四', biz_mail='', email='lisi@example.com')
        self._sync([self._record('lisi', 2)], {2: [detail]})
        self.assertEqual(self._employee('lisi').work_email, 'lisi@example.com')

    def test_main_department_outside_scope_falls_back_to_first(self):
        """主部门不在范围时使用详情中的第一个范围内部门."""
        detail = self._detail(
            'wangwu', name='王五', departments=(3, 2), main_department=99)
        self._sync([self._record('wangwu', 3),
                    self._record('wangwu', 2)], {3: [detail]})
        employee = self._employee('wangwu')
        self.assertEqual(employee.department_id, self.department_3)
        self.assertEqual(
            employee.wecom_department_ids,
            self.department_2 | self.department_3)

    def test_duplicate_userid_records_are_merged(self):
        """通讯录同一 UserID 的多条部门记录只生成一个员工."""
        detail = self._detail(
            'zhaoliu', name='赵六', departments=(2, 3), main_department=2)
        stats = self._sync(
            [self._record('zhaoliu', 2),
             self._record('zhaoliu', 3)],
            {2: [detail], 3: [detail]})
        self.assertEqual(stats['created'], 1)
        self.assertEqual(len(self.employee_model.search([
            ('company_id', '=', self.company.id),
            ('wecom_userid', '=', 'zhaoliu'),
        ])), 1)
        self.assertEqual(
            self._employee('zhaoliu').wecom_department_ids,
            self.department_2 | self.department_3)

    def test_update_keeps_missing_sensitive_fields(self):
        """重复同步更新姓名与部门，接口未返回的敏感字段保留原值."""
        self._sync([self._record('sunqi', 2)], {2: [self._detail(
            'sunqi', name='孙七', mobile='13900000000',
            biz_mail='sunqi@example.com', gender=2, position='产品经理',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': 'E007'}}]})]})
        stats = self._sync(
            [self._record('sunqi', 3)],
            {3: [self._detail('sunqi', name='孙七改', departments=(3,),
                              main_department=3)]})

        self.assertEqual(stats['updated'], 1)
        employee = self._employee('sunqi')
        self.assertEqual(employee.name, '孙七改')
        self.assertEqual(employee.department_id, self.department_3)
        self.assertEqual(employee.mobile_phone, '13900000000')
        self.assertEqual(employee.work_email, 'sunqi@example.com')
        self.assertEqual(employee.sex, 'female')
        self.assertEqual(employee.job_title, '产品经理')
        self.assertEqual(employee.wecom_employee_no, 'E007')

    def test_empty_sensitive_fields_clear_values(self):
        """手机/邮箱/性别/职位空值清空，工号空值保留原值."""
        self._sync([self._record('zhouba', 2)], {2: [self._detail(
            'zhouba', name='周八', mobile='13700000000',
            biz_mail='zhouba@example.com', gender=1, position='专员',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': 'E008'}}]})]})
        self._sync([self._record('zhouba', 2)], {2: [self._detail(
            'zhouba', name='周八', mobile='', biz_mail='', gender=0,
            position='', extattr={'attrs': [
                {'name': '工号', 'text': {'value': ''}}]})]})

        employee = self._employee('zhouba')
        self.assertFalse(employee.mobile_phone)
        self.assertFalse(employee.work_email)
        self.assertFalse(employee.sex)
        self.assertFalse(employee.job_title)
        self.assertEqual(employee.wecom_employee_no, 'E008')

    def test_sync_provisions_users_when_switch_enabled(self):
        """同步级开关开启时开通用户、绑定员工并计入 provisioned."""
        self.company.write({'wecom_create_users': True})
        detail = self._detail('sync-provision', name='同步开通')
        stats = self._sync(
            [self._record('sync-provision', 2)], {2: [detail]})

        employee = self._employee('sync-provision')
        self.assertEqual(stats['created'], 1)
        self.assertEqual(stats['provisioned'], 1)
        self.assertEqual(stats['skipped'], 0)
        self.assertTrue(employee.user_id)
        self.assertEqual(employee.user_id.login, 'sync-provision')
        self.assertEqual(employee.user_id.wecom_userid, 'sync-provision')
        self.assertTrue(employee.user_id.has_group('base.group_user'))
        self.assertFalse(employee.user_id.has_group('base.group_system'))

    def test_sync_does_not_provision_users_when_switch_disabled(self):
        """同步级开关关闭时不创建用户，员工保持未绑定."""
        self.company.write({'wecom_create_users': False})
        detail = self._detail('sync-noprovision', name='同步不开通')
        stats = self._sync(
            [self._record('sync-noprovision', 2)], {2: [detail]})

        employee = self._employee('sync-noprovision')
        self.assertEqual(stats['created'], 1)
        self.assertEqual(stats['provisioned'], 0)
        self.assertEqual(stats['skipped'], 0)
        self.assertFalse(employee.user_id)
        self.assertFalse(self.user_model.search([
            ('login', '=', 'sync-noprovision'),
        ]))

    def test_job_number_attribute_is_configurable(self):
        """工号属性名按公司配置读取，其他属性忽略."""
        self.company.write({'wecom_job_number_attr': '员工编号'})
        detail = self._detail(
            'wujiu', name='吴九',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': 'IGNORED'}},
                {'name': '员工编号', 'text': {'value': 'N009'}},
            ]})
        self._sync([self._record('wujiu', 2)], {2: [detail]})
        self.assertEqual(self._employee('wujiu').wecom_employee_no, 'N009')

    def test_non_ascii_job_number_is_written_without_barcode(self):
        """非 ASCII 工号写入 wecom_employee_no，不写 barcode."""
        detail = self._detail(
            'nonascii-no', name='非 ASCII 工号',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': '工号-甲-001'}}]})
        stats = self._sync(
            [self._record('nonascii-no', 2)], {2: [detail]})

        employee = self._employee('nonascii-no')
        self.assertEqual(stats['created'], 1)
        self.assertEqual(stats['failed'], 0)
        self.assertEqual(employee.wecom_employee_no, '工号-甲-001')
        self.assertFalse(employee.barcode)

    def test_long_job_number_keeps_existing_barcode(self):
        """超过 18 字符的工号照常写入，原有 barcode 保持不变."""
        existing = self.employee_model.create({
            'name': '长工号员工',
            'company_id': self.company.id,
            'wecom_userid': 'long-no',
            'barcode': 'KEEP-01',
        })
        long_number = 'X' * 20
        detail = self._detail(
            'long-no', name='长工号员工',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': long_number}}]})
        stats = self._sync([self._record('long-no', 2)], {2: [detail]})

        existing.invalidate_recordset()
        self.assertEqual(stats['updated'], 1)
        self.assertEqual(stats['failed'], 0)
        self.assertEqual(existing.wecom_employee_no, long_number)
        self.assertEqual(existing.barcode, 'KEEP-01')

    def test_duplicate_job_numbers_do_not_fail_sync(self):
        """同公司重复工号分别写入，不触发 barcode 唯一性错误."""
        details = [
            self._detail(
                'dup-no-a', name='重复工号甲',
                extattr={'attrs': [
                    {'name': '工号', 'text': {'value': 'DUP-001'}}]}),
            self._detail(
                'dup-no-b', name='重复工号乙',
                extattr={'attrs': [
                    {'name': '工号', 'text': {'value': 'DUP-001'}}]}),
        ]
        stats = self._sync(
            [self._record('dup-no-a', 2), self._record('dup-no-b', 2)],
            {2: details})

        self.assertEqual(stats['created'], 2)
        self.assertEqual(stats['failed'], 0)
        for userid in ('dup-no-a', 'dup-no-b'):
            employee = self._employee(userid)
            self.assertEqual(employee.wecom_employee_no, 'DUP-001')
            self.assertFalse(employee.barcode)

    def test_empty_job_number_keeps_existing_value(self):
        """扩展属性工号为空或缺失时保留 Odoo 原工号."""
        self._sync([self._record('empty-no', 2)], {2: [self._detail(
            'empty-no', name='空工号',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': 'E010'}}]})]})
        self._sync([self._record('empty-no', 2)], {2: [self._detail(
            'empty-no', name='空工号',
            extattr={'attrs': [
                {'name': '工号', 'text': {'value': ''}}]})]})
        self.assertEqual(self._employee('empty-no').wecom_employee_no, 'E010')

        self._sync([self._record('empty-no', 2)], {2: [self._detail(
            'empty-no', name='空工号')]})
        self.assertEqual(self._employee('empty-no').wecom_employee_no, 'E010')

    def test_repeated_sync_is_idempotent(self):
        """相同清单重复同步不产生重复员工."""
        detail = self._detail('idem', name='幂等')
        self._sync([self._record('idem', 2)], {2: [detail]})
        stats = self._sync([self._record('idem', 2)], {2: [detail]})
        self.assertEqual(stats['created'], 0)
        self.assertEqual(stats['updated'], 1)
        self.assertEqual(len(self.employee_model.search([
            ('company_id', '=', self.company.id),
            ('wecom_userid', '=', 'idem'),
        ])), 1)

    def test_root_department_one_is_not_created(self):
        """企业微信根部门 1 不创建为 Odoo 部门."""
        self._sync([self._record('rootuser', 2)],
                   {2: [self._detail('rootuser')]})
        self.assertFalse(self.department_model.search([
            ('company_id', '=', self.company.id),
            ('wecom_department_id', '=', '1'),
        ]))

    def test_authoritative_department_integer_shape(self):
        """权威清单使用真实形状：department 是单个整数."""
        detail = self._detail('int-shape', name='整数部门')
        stats = self._sync(
            [{'userid': 'int-shape', 'department': 2}], {2: [detail]})
        self.assertEqual(stats['created'], 1)
        self.assertEqual(self._employee('int-shape').name, '整数部门')

    def test_authoritative_department_list_shape_compatible(self):
        """兼容 department 为数组的接口变体，不重复建员工."""
        detail = self._detail(
            'list-shape', name='数组部门', departments=(2, 3))
        stats = self._sync(
            [{'userid': 'list-shape', 'department': [2, 3]}],
            {2: [detail], 3: [detail]})
        self.assertEqual(stats['created'], 1)
        self.assertEqual(
            self._employee('list-shape').wecom_department_ids,
            self.department_2 | self.department_3)

    def test_user_list_skips_root_department_one(self):
        """详情接口不调用根部门 1，避免应用可见范围无权限."""
        departments = []

        def fake_user_list(_company, department_id):
            departments.append(department_id)
            if department_id == 2:
                return [self._detail('skip-root', name='跳过根部门')]
            return []

        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2]), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter([self._record('skip-root', 2)])), \
                mock.patch.object(
                    wecom_api, 'user_list', side_effect=fake_user_list):
            stats = wecom_employee_sync.sync_employees(self.company)

        self.assertEqual(stats['created'], 1)
        self.assertNotIn(1, departments)
        self.assertEqual(departments, [2])

    def test_non_root_sync_department_is_fetched(self):
        """同步根部门不是 1 时照常读取该部门详情."""
        self._create_department(5, '五号根部门')
        self.company.write({'wecom_sync_root_department_id': 5})
        departments = []

        def fake_user_list(_company, department_id):
            departments.append(department_id)
            return [self._detail(
                'root-five', name='五号根成员',
                departments=(5,), main_department=5)]

        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[5]), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter([
                        self._record('root-five', 5)])), mock.patch.object(
                        wecom_api, 'user_list', side_effect=fake_user_list):
            stats = wecom_employee_sync.sync_employees(self.company)

        self.assertEqual(stats['created'], 1)
        self.assertEqual(departments, [5])
        self.assertEqual(self._employee('root-five').name, '五号根成员')

    def test_root_only_member_missing_detail_fails(self):
        """只属于根部门 1 的成员没有详情时仍整体失败，不静默删除."""
        with self.assertRaises(UserError) as caught:
            self._sync(
                [{'userid': 'root-only', 'department': 1}],
                {2: [self._detail('other', name='其他成员')]},
                scope=(1, 2))
        self.assertIn('root-only', str(caught.exception))
        self.assertFalse(self._employee('root-only'))

    def test_missing_department_fails_before_write(self):
        """同步范围内部门尚未同步到 Odoo 时整体失败，不写员工."""
        with self.assertRaises(UserError) as caught:
            self._sync([self._record('nodept', 2)],
                       {2: [self._detail('nodept')]},
                       scope=(1, 2, 5))
        self.assertIn('5', str(caught.exception))
        self.assertIn('请先同步部门', str(caught.exception))
        self.assertFalse(self._employee('nodept'))

    def test_missing_detail_fails_before_write(self):
        """权威清单成员缺少详情时整体失败，不创建任何员工."""
        with self.assertRaises(UserError) as caught:
            self._sync(
                [self._record('real', 2), self._record('ghost', 2)],
                {2: [self._detail('real', name='真实')]})
        self.assertIn('ghost', str(caught.exception))
        self.assertFalse(self._employee('real'))
        self.assertFalse(self._employee('ghost'))

    def test_empty_name_fails_before_write(self):
        """成员姓名为空时整体失败，不创建空姓名员工."""
        with self.assertRaises(UserError) as caught:
            self._sync([self._record('noname', 2)],
                       {2: [self._detail('noname', name='   ')]})
        self.assertIn('noname', str(caught.exception))
        self.assertFalse(self._employee('noname'))

    def test_write_failure_rolls_back_created_and_updated(self):
        """写库中途失败时保存点回滚，不留下新增或修改."""
        self._sync([self._record('rollback', 2)],
                   {2: [self._detail('rollback', name='原姓名')]})
        with mock.patch.object(
                wecom_employee_sync, '_archive_missing_employees',
                side_effect=UserError('写库阶段中断')):
            with self.assertRaises(UserError):
                self._sync(
                    [self._record('rollback', 2),
                     self._record('newrollback', 2)],
                    {2: [self._detail('rollback', name='不应写入'),
                         self._detail('newrollback', name='新员工')]})

        self.assertEqual(self._employee('rollback').name, '原姓名')
        self.assertFalse(self._employee('newrollback'))

    def test_status_five_archives_employee_and_user(self):
        """成员退出时归档员工并停用用户，标记为同步停用."""
        self._sync([self._record('left', 2)],
                   {2: [self._detail('left', name='离职员工')]})
        employee = self._employee('left')
        user = self._create_user('left@example.com')
        self._bind_user(employee, user)

        stats = self._sync(
            [self._record('left', 2)],
            {2: [self._detail('left', name='离职员工', status=5)]})

        self.assertEqual(stats['archived'], 1)
        employee.invalidate_recordset()
        self.assertFalse(employee.active)
        self.assertEqual(employee.wecom_status, 5)
        self.assertFalse(user.active)
        self.assertTrue(user.wecom_sync_deactivated)

    def test_missing_from_list_archives_employee(self):
        """权威清单缺失的已同步员工被归档，保留记录."""
        self._sync([self._record('missing', 2)],
                   {2: [self._detail('missing', name='缺失员工')]})
        employee = self._employee('missing')
        user = self._create_user('missing@example.com')
        self._bind_user(employee, user)

        stats = self._sync([], {})

        self.assertEqual(stats['archived'], 1)
        employee.invalidate_recordset()
        self.assertFalse(employee.active)
        self.assertTrue(employee.exists())
        self.assertFalse(user.active)
        self.assertTrue(user.wecom_sync_deactivated)

    def test_archive_keeps_system_admin_active(self):
        """系统管理员账号不因员工归档而被停用."""
        self._sync([self._record('sync-admin', 2)],
                   {2: [self._detail('sync-admin', name='管理员员工')]})
        employee = self._employee('sync-admin')
        admin = self.env['res.users'].create({
            'name': '同步管理员',
            'login': 'sync-admin@example.com',
            'company_id': self.company.id,
            'company_ids': [(6, 0, [self.company.id])],
            'group_ids': [(6, 0, [
                self.env.ref('base.group_system').id])],
        })
        self._bind_user(employee, admin)

        stats = self._sync([], {})

        self.assertEqual(stats['archived'], 1)
        employee.invalidate_recordset()
        self.assertFalse(employee.active)
        admin.invalidate_recordset()
        self.assertTrue(admin.active)
        self.assertFalse(admin.wecom_sync_deactivated)

    def test_archive_keeps_cross_company_shared_user_active(self):
        """跨公司共享用户不因一家公司的员工归档而被停用."""
        other_company = self._create_company(
            'WeCom 归档共享公司', 'ww-archive-shared')
        user = self.env['res.users'].create({
            'name': '共享用户',
            'login': 'archive-shared@example.com',
            'company_id': self.company.id,
            'company_ids': [(6, 0, [
                self.company.id, other_company.id])],
            'group_ids': [(6, 0, [self.internal_group.id])],
        })
        self._sync([self._record('shared-user', 2)],
                   {2: [self._detail('shared-user', name='共享员工')]})
        employee = self._employee('shared-user')
        self._bind_user(employee, user)

        stats = self._sync([], {})

        self.assertEqual(stats['archived'], 1)
        employee.invalidate_recordset()
        self.assertFalse(employee.active)
        user.invalidate_recordset()
        self.assertTrue(user.active)
        self.assertFalse(user.wecom_sync_deactivated)

    def test_reappearing_employee_is_unarchived_and_user_reactivated(self):
        """成员重新出现时反归档员工，并反激活由同步停用的用户."""
        self._sync([self._record('return', 2)],
                   {2: [self._detail('return', name='回归员工')]})
        employee = self._employee('return')
        user = self._create_user('return@example.com')
        self._bind_user(employee, user)
        self._sync([], {})
        self.assertFalse(employee.active)

        stats = self._sync(
            [self._record('return', 2)],
            {2: [self._detail('return', name='回归员工')]})

        self.assertEqual(stats['updated'], 1)
        employee.invalidate_recordset()
        self.assertTrue(employee.active)
        self.assertTrue(user.active)
        self.assertFalse(user.wecom_sync_deactivated)

    def test_manually_deactivated_user_stays_inactive(self):
        """管理员手工停用的用户不会被重新入职同步误激活."""
        self._sync([self._record('manual', 2)],
                   {2: [self._detail('manual', name='手工停用')]})
        employee = self._employee('manual')
        user = self._create_user('manual@example.com')
        self._bind_user(employee, user)
        user.write({'active': False})
        self.assertFalse(user.wecom_sync_deactivated)

        self._sync([], {})
        self._sync([self._record('manual', 2)],
                   {2: [self._detail('manual', name='手工停用')]})

        employee.invalidate_recordset()
        self.assertTrue(employee.active)
        self.assertFalse(user.active)
        self.assertFalse(user.wecom_sync_deactivated)

    def test_disabled_status_keeps_employee_active(self):
        """状态 2/4 保留员工启用并记录状态，供后续 SSO 拒绝."""
        self._sync([self._record('disabled', 2)],
                   {2: [self._detail('disabled', name='禁用成员',
                                     status=2)]})
        employee = self._employee('disabled')
        self.assertTrue(employee.active)
        self.assertEqual(employee.wecom_status, 2)

        self._sync([self._record('disabled', 2)],
                   {2: [self._detail('disabled', name='禁用成员',
                                     status=4)]})
        employee.invalidate_recordset()
        self.assertTrue(employee.active)
        self.assertEqual(employee.wecom_status, 4)

    def test_same_userid_isolated_between_companies(self):
        """同 UserID 在不同公司分别同步，互不覆盖."""
        other_company = self._create_company(
            'WeCom 人员第二公司', 'ww-employee-test-2')
        self.env['hr.department'].create({
            'name': '乙公司研发',
            'company_id': other_company.id,
            'wecom_department_id': '2',
            'wecom_is_synced': True,
        })
        self._sync([self._record('shared', 2)],
                   {2: [self._detail('shared', name='甲公司员工')]},
                   scope=(1, 2))
        self._sync([self._record('shared', 2)],
                   {2: [self._detail('shared', name='乙公司员工')]},
                   company=other_company, scope=(1, 2))

        self.assertEqual(self._employee('shared').name, '甲公司员工')
        self.assertEqual(
            self._employee('shared', company=other_company).name,
            '乙公司员工')

    def test_archiving_is_isolated_between_companies(self):
        """一家公司清单缺失只归档本公司员工."""
        other_company = self._create_company(
            'WeCom 人员隔离乙公司', 'ww-employee-isolation-2')
        self.env['hr.department'].create({
            'name': '乙公司研发',
            'company_id': other_company.id,
            'wecom_department_id': '2',
            'wecom_is_synced': True,
        })
        self._sync([self._record('keep', 2)],
                   {2: [self._detail('keep', name='甲公司员工')]},
                   scope=(1, 2))
        self._sync([self._record('keep', 2)],
                   {2: [self._detail('keep', name='乙公司员工')]},
                   company=other_company, scope=(1, 2))

        self._sync([], {}, scope=(1, 2))

        self.assertFalse(self._employee('keep').active)
        self.assertTrue(self._employee('keep', company=other_company).active)


class TestWecomSyncEmployeeWizard(WecomEmployeeTestBase):
    """覆盖 4.5 的手动人员同步向导."""

    def _create_wizard(self, company=None):
        """以管理员身份创建人员同步向导记录."""
        return self.env['wecom.sync.employee.wizard'].create({
            'company_id': (company or self.company).id,
        })

    def test_wizard_defaults_to_current_company(self):
        """向导公司字段默认取当前公司."""
        wizard = self.env['wecom.sync.employee.wizard'].create({})
        self.assertEqual(wizard.company_id, self.env.company)

    def test_wizard_sync_success_writes_statistics(self):
        """管理员同步成功，统计与通知内容正确."""
        wizard = self._create_wizard()
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2]), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter([self._record('wiz', 2)])), \
                mock.patch.object(
                    wecom_api, 'user_list',
                    return_value=[self._detail('wiz', name='向导员工')]):
            action = wizard.action_sync()

        self.assertEqual(wizard.created_count, 1)
        self.assertEqual(wizard.updated_count, 0)
        self.assertEqual(wizard.archived_count, 0)
        self.assertEqual(wizard.provisioned_count, 0)
        self.assertEqual(wizard.skipped_count, 0)
        self.assertEqual(wizard.failed_count, 0)
        self.assertFalse(wizard.error_message)
        self.assertGreaterEqual(wizard.duration, 0)
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('新增 1 人', action['params']['message'])
        self.assertEqual(self._employee('wiz').name, '向导员工')

    def test_wizard_failure_shows_error_without_partial_write(self):
        """接口失败时展示错误，且没有留下部分写入."""
        wizard = self._create_wizard()
        error = wecom_api.WecomApiError(
            '/cgi-bin/user/list', 60011, 'no privilege to access')
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2]), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter([self._record('fail', 2)])), \
                mock.patch.object(
                    wecom_api, 'user_list', side_effect=error):
            action = wizard.action_sync()

        self.assertEqual(wizard.failed_count, 1)
        self.assertIn('no privilege to access', wizard.error_message)
        self.assertEqual(wizard.created_count, 0)
        self.assertFalse(self._employee('fail'))
        self.assertEqual(action['res_model'], 'wecom.sync.employee.wizard')
        self.assertEqual(action['res_id'], wizard.id)

    def test_wizard_failure_redacts_secrets_and_tokens(self):
        """手动同步失败摘要与 cron 一样剔除 Secret 与 token."""
        wizard = self._create_wizard()
        app_secret = self.company.wecom_app_secret
        contacts_secret = self.company.wecom_contacts_secret
        token_value = 'wizard-token-value'
        error = wecom_api.WecomApiError(
            '/cgi-bin/user/list', 60011,
            f'no privilege app={app_secret} contacts={contacts_secret} '
            f'access_token={token_value} corpsecret={token_value}')
        with mock.patch.object(
                wecom_api, 'department_simplelist',
                return_value=[1, 2]), mock.patch.object(
                    wecom_api, 'iter_user_ids',
                    return_value=iter([self._record('redact', 2)])), \
                mock.patch.object(
                    wecom_api, 'user_list', side_effect=error):
            wizard.action_sync()

        self.assertEqual(wizard.failed_count, 1)
        self.assertNotIn(app_secret, wizard.error_message)
        self.assertNotIn(contacts_secret, wizard.error_message)
        self.assertNotIn(token_value, wizard.error_message)
        self.assertIn('access_token=***', wizard.error_message)
        self.assertIn('corpsecret=***', wizard.error_message)
        self.assertIn('no privilege', wizard.error_message)

    def test_wizard_view_and_settings_button_load(self):
        """向导视图、动作与设置页按钮可加载且只对管理员展示."""
        view = self.env.ref(
            'wecom_connector.wecom_sync_employee_wizard_view_form')
        self.assertIn('action_sync', view.arch)
        action = self.env.ref(
            'wecom_connector.wecom_sync_employee_wizard_action')
        self.assertEqual(action.res_model, 'wecom.sync.employee.wizard')
        settings_view = self.env.ref(
            'wecom_connector.res_config_settings_view_form')
        settings_arch = etree.fromstring(settings_view.arch.encode())
        setting_buttons = settings_arch.xpath(
            "//setting[@id='wecom_sync_employee_setting']/button")
        self.assertEqual(len(setting_buttons), 1)
        self.assertEqual(setting_buttons[0].get('type'), 'action')
        self.assertIn(
            'base.group_system',
            (setting_buttons[0].get('groups') or '').split(','))


@tagged('post_install', '-at_install')
class TestWecomEmployeeAppMode(WecomEmployeeTestBase):
    """覆盖未配置通讯录同步 Secret 时的应用模式人员同步."""

    def test_app_mode_creates_member_from_app_detail(self):
        """应用模式用 department/list + user/list 建员工."""
        departments = [
            {'id': 1, 'parentid': 0, 'name': '根'},
            {'id': 2, 'parentid': 1, 'name': '研发中心'},
            {'id': 3, 'parentid': 2, 'name': '后端组'},
        ]
        details = {2: [self._detail('u-app', name='应用模式员工')]}
        stats = self._sync_app_mode(departments, details)
        self.assertEqual(stats['created'], 1)
        employee = self._employee('u-app')
        self.assertEqual(employee.name, '应用模式员工')
        self.assertEqual(employee.department_id, self.department_2)

    def test_app_mode_archives_member_missing_from_visible_scope(self):
        """应用模式下成员不在可见范围清单里时归档."""
        departments = [
            {'id': 1, 'parentid': 0},
            {'id': 2, 'parentid': 1},
        ]
        self._sync_app_mode(
            departments, {2: [self._detail('u-leave', name='待归档')]})
        stats = self._sync_app_mode(departments, {})
        self.assertEqual(stats['archived'], 1)
        self.assertFalse(self._employee('u-leave').active)

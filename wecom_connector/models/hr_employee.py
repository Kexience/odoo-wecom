# -*- coding: utf-8 -*-
"""员工模型上的企业微信身份、状态与同步标记字段."""

from odoo import fields, models


class HrEmployee(models.Model):
    """给 ``hr.employee`` 增加企业微信 UserID、状态和所属部门映射.

    企业微信 UserID 在同一公司内唯一，跨公司允许相同值；员工按
    ``(company_id, wecom_userid)`` 幂等 upsert，归档记录也参与匹配，
    避免重新入职时撞唯一约束。``department_id``、``job_title``、``sex``
    在 Odoo 19 中定义于 ``hr.version``，由 ``_inherits`` 透传到员工，
    同步时仍按员工字段写入。
    """

    _inherit = 'hr.employee'

    wecom_userid = fields.Char(
        string='企业微信 UserID',
        index=True,
        copy=False,
        help='企业微信通讯录中的成员 UserID；同步与静默登录按该字段匹配。')
    wecom_status = fields.Integer(
        string='企业微信状态',
        default=0,
        help='企业微信成员状态：1 已激活、2 已禁用、4 未激活、5 已退出；'
             '0 表示尚未同步。')
    wecom_department_ids = fields.Many2many(
        'hr.department',
        relation='hr_employee_wecom_department_rel',
        column1='employee_id',
        column2='department_id',
        string='企业微信所属部门',
        copy=False,
        help='企业微信成员详情中的 department 与本次同步范围内 Odoo 部门的交集。')
    wecom_employee_no = fields.Char(
        string='企业微信工号',
        copy=False,
        help='企业微信扩展属性中的工号值；不写入 Odoo 的 Badge ID（barcode）。')
    wecom_is_synced = fields.Boolean(
        string='企业微信已同步',
        default=False,
        copy=False,
        help='由企业微信人员同步写入的员工为 True；清单中缺失时据此归档，'
             '不物理删除。')

    _wecom_userid_company_uniq = models.Constraint(
        'unique (company_id, wecom_userid)',
        '同一公司内企业微信 UserID 必须唯一。')

# -*- coding: utf-8 -*-
"""部门模型上的企业微信映射字段与唯一约束."""

from odoo import fields, models


class HrDepartment(models.Model):
    """给 ``hr.department`` 增加企业微信部门 ID、父部门、排序和同步标记.

    同步算法按 ``(company_id, wecom_department_id)`` 幂等 upsert，因此
    同一公司内企业微信部门 ID 必须唯一；跨公司允许相同 ID 共存。
    """

    _inherit = 'hr.department'

    wecom_department_id = fields.Char(
        string='企业微信部门 ID',
        index=True,
        copy=False,
        help='企业微信部门 ID；接口返回整数时统一转换为字符串存储。')
    wecom_parent_id = fields.Char(
        string='企业微信父部门 ID',
        copy=False,
        help='企业微信接口返回的父部门 ID，用于排查层级差异；'
             '根部门或无父部门时为空。')
    wecom_order = fields.Integer(
        string='企业微信排序',
        default=0,
        copy=False,
        help='企业微信部门详情中的 order 值，用于保持与上游一致的排序。')
    wecom_is_synced = fields.Boolean(
        string='企业微信已同步',
        default=False,
        copy=False,
        help='由企业微信同步写入的部门为 True；清单中缺失时据此归档，'
             '不物理删除。')

    _wecom_department_id_company_uniq = models.Constraint(
        'unique (company_id, wecom_department_id)',
        '同一公司内企业微信部门 ID 必须唯一。')

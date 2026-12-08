# -*- coding: utf-8 -*-
"""设置页中的企业微信公司配置项."""

from odoo import fields, models
from odoo.exceptions import AccessError

from ..services import wecom_api


class ResConfigSettings(models.TransientModel):
    """把企业微信配置挂到「设置 → 企业微信」，保存时写入当前公司。"""

    _inherit = 'res.config.settings'

    wecom_corp_id = fields.Char(
        related='company_id.wecom_corp_id', readonly=False)
    wecom_agent_id = fields.Integer(
        related='company_id.wecom_agent_id', readonly=False)
    wecom_app_secret = fields.Char(
        related='company_id.wecom_app_secret', readonly=False,
        groups='base.group_system')
    wecom_contacts_secret = fields.Char(
        related='company_id.wecom_contacts_secret', readonly=False,
        groups='base.group_system')
    wecom_http_proxy_enabled = fields.Boolean(
        related='company_id.wecom_http_proxy_enabled', readonly=False,
        groups='base.group_system')
    wecom_http_proxy = fields.Char(
        related='company_id.wecom_http_proxy', readonly=False,
        groups='base.group_system')
    wecom_sync_root_department_id = fields.Integer(
        related='company_id.wecom_sync_root_department_id', readonly=False)
    wecom_create_users = fields.Boolean(
        related='company_id.wecom_create_users', readonly=False)
    wecom_sso_enabled = fields.Boolean(
        related='company_id.wecom_sso_enabled', readonly=False)
    wecom_sso_auto_login = fields.Boolean(
        related='company_id.wecom_sso_auto_login', readonly=False)
    wecom_sso_auto_create_users = fields.Boolean(
        related='company_id.wecom_sso_auto_create_users', readonly=False)
    wecom_job_number_attr = fields.Char(
        related='company_id.wecom_job_number_attr', readonly=False)

    def wecom_test_connection(self):
        """管理员手动触发只读联通测试并返回通知动作.

        方法内再次校验 ``base.group_system``，不依赖视图隐藏；测试只读取
        企业微信接口，不写部门、员工或用户等业务数据。

        :return: ``display_notification`` 客户端动作，展示应用与通讯录两侧
            计数和首个错误。
        :raises AccessError: 当前用户不是系统管理员。
        """
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(
                self.env._('只有系统管理员可以执行企业微信联通测试。'))
        company = self.company_id or self.env.company
        result = wecom_api.test_connection(company)
        first_error = result['first_error']
        if first_error:
            error_text = (
                f'{first_error.get("endpoint") or ""} '
                f'{first_error.get("errmsg") or ""}'
            ).strip()
        else:
            error_text = self.env._('无')
        if result.get('contacts_mode') == 'app':
            contacts_text = self.env._(
                '未配置通讯录同步 Secret，当前为应用模式'
                '（范围由应用可见范围决定，企业微信后台通讯录可编辑）')
        else:
            contacts_text = self.env._(
                '部门 %(contacts_department_count)s 个，成员 '
                '%(contacts_user_count)s 人',
                contacts_department_count=result['contacts_department_count'],
                contacts_user_count=result['contacts_user_count'])
        message = self.env._(
            '应用：部门 %(app_department_count)s 个，成员 '
            '%(app_user_count)s 人；通讯录：%(contacts)s；首个错误：%(error)s',
            app_department_count=result['app_department_count'],
            app_user_count=result['app_user_count'],
            contacts=contacts_text,
            error=error_text)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('企业微信联通测试'),
                'message': message,
                'type': 'danger' if first_error else 'success',
                'sticky': bool(first_error),
            },
        }

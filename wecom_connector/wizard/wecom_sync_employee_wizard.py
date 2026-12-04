# -*- coding: utf-8 -*-
# pylint: disable=duplicate-code
"""企业微信人员手动同步向导."""

import time

from odoo import fields, models
from odoo.exceptions import AccessError, UserError

from ..services import wecom_employee_sync


class WecomSyncEmployeeWizard(models.TransientModel):
    """管理员手动选择公司并触发人员同步，展示统计与错误信息."""

    _name = 'wecom.sync.employee.wizard'
    _description = '企业微信人员同步向导'

    company_id = fields.Many2one(
        'res.company',
        string='公司',
        required=True,
        default=lambda self: self.env.company,
        help='要同步企业微信人员的公司；使用该公司的企业微信配置。')
    created_count = fields.Integer(
        string='新增员工', readonly=True, default=0)
    updated_count = fields.Integer(
        string='更新员工', readonly=True, default=0)
    archived_count = fields.Integer(
        string='归档员工', readonly=True, default=0)
    provisioned_count = fields.Integer(
        string='开通用户', readonly=True, default=0)
    skipped_count = fields.Integer(
        string='跳过开通', readonly=True, default=0)
    failed_count = fields.Integer(
        string='失败', readonly=True, default=0)
    duration = fields.Float(
        string='耗时（秒）', readonly=True, default=0.0)
    error_message = fields.Text(
        string='错误信息', readonly=True)

    def action_sync(self):
        """执行人员同步并记录结果.

        只有系统管理员可以调用；同步服务内部使用保存点，接口失败或校验
        失败时不会留下部分员工写入。失败时把错误写入 ``error_message``
        并重新打开向导，让管理员在表单内看到原因。

        :return: 成功时为 ``display_notification`` 客户端动作，失败时为重新
            打开当前向导的窗口动作。
        :raises AccessError: 当前用户不是系统管理员。
        """
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(
                self.env._('只有系统管理员可以执行企业微信人员同步。'))
        started = time.monotonic()
        try:
            stats = wecom_employee_sync.sync_employees(self.company_id)
        except UserError as error:
            self.write({
                'created_count': 0,
                'updated_count': 0,
                'archived_count': 0,
                'provisioned_count': 0,
                'skipped_count': 0,
                'failed_count': 1,
                'duration': round(time.monotonic() - started, 2),
                'error_message': self.company_id._wecom_error_summary(error),
            })
            return self._reload_wizard()
        self.write({
            'created_count': stats['created'],
            'updated_count': stats['updated'],
            'archived_count': stats['archived'],
            'provisioned_count': stats['provisioned'],
            'skipped_count': stats['skipped'],
            'failed_count': stats['failed'],
            'duration': round(time.monotonic() - started, 2),
            'error_message': False,
        })
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('人员同步完成'),
                'message': self.env._(
                    '新增 %(created)s 人，更新 %(updated)s 人，'
                    '归档 %(archived)s 人，开通用户 %(provisioned)s 个，'
                    '跳过开通 %(skipped)s 个，耗时 %(duration)s 秒。',
                    created=self.created_count,
                    updated=self.updated_count,
                    archived=self.archived_count,
                    provisioned=self.provisioned_count,
                    skipped=self.skipped_count,
                    duration=f'{self.duration:.2f}'),
                'type': 'success',
                'sticky': False,
            },
        }

    def _reload_wizard(self):
        """重新打开当前向导，展示同步失败原因.

        :return: 指向当前 TransientModel 记录的 ``act_window`` 动作。
        """
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('同步企业微信人员'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

# -*- coding: utf-8 -*-
"""企业微信部门手动同步向导."""

import time

from odoo import fields, models
from odoo.exceptions import AccessError, UserError

from ..services import wecom_department_sync


class WecomSyncDepartmentWizard(models.TransientModel):
    """管理员手动选择公司并触发部门同步，展示统计与错误信息."""

    _name = 'wecom.sync.department.wizard'
    _description = '企业微信部门同步向导'

    company_id = fields.Many2one(
        'res.company',
        string='公司',
        required=True,
        default=lambda self: self.env.company,
        help='要同步企业微信部门的公司；使用该公司的企业微信配置。')
    created_count = fields.Integer(
        string='新增部门', readonly=True, default=0)
    updated_count = fields.Integer(
        string='更新部门', readonly=True, default=0)
    archived_count = fields.Integer(
        string='归档部门', readonly=True, default=0)
    failed_count = fields.Integer(
        string='失败', readonly=True, default=0)
    duration = fields.Float(
        string='耗时（秒）', readonly=True, default=0.0)
    error_message = fields.Text(
        string='错误信息', readonly=True)

    def action_sync(self):
        """执行部门同步并记录结果.

        只有系统管理员可以调用；同步服务内部使用保存点，接口失败或覆盖
        校验失败时不会留下部分部门写入。失败时把错误写入 ``error_message``
        并重新打开向导，让管理员在表单内看到原因。

        :return: 成功时为 ``display_notification`` 客户端动作，失败时为重新
            打开当前向导的窗口动作。
        :raises AccessError: 当前用户不是系统管理员。
        """
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(
                self.env._('只有系统管理员可以执行企业微信部门同步。'))
        started = time.monotonic()
        try:
            stats = wecom_department_sync.sync_departments(self.company_id)
        except UserError as error:
            self.write({
                'created_count': 0,
                'updated_count': 0,
                'archived_count': 0,
                'failed_count': 1,
                'duration': round(time.monotonic() - started, 2),
                'error_message': str(error),
            })
            return self._reload_wizard()
        self.write({
            'created_count': stats['created'],
            'updated_count': stats['updated'],
            'archived_count': stats['archived'],
            'failed_count': stats['failed'],
            'duration': round(time.monotonic() - started, 2),
            'error_message': False,
        })
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('部门同步完成'),
                'message': self.env._(
                    '新增 %(created)s 个，更新 %(updated)s 个，'
                    '归档 %(archived)s 个，耗时 %(duration)s 秒。',
                    created=self.created_count,
                    updated=self.updated_count,
                    archived=self.archived_count,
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
            'name': self.env._('同步企业微信部门'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

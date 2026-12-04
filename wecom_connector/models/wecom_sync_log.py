# -*- coding: utf-8 -*-
"""企业微信人员同步日志模型."""

from odoo import fields, models


class WecomSyncLog(models.Model):
    """记录每次定时人员同步的公司、时间、结果和统计.

    日志只保存可读错误摘要，不保存 Secret、access token 或完整请求 URL；
    定时任务按公司独立保存点执行，失败公司的日志在业务回滚后单独写入。
    """

    _name = 'wecom.sync.log'
    _description = '企业微信同步日志'
    _order = 'started_at desc, id desc'

    company_id = fields.Many2one(
        'res.company',
        string='公司',
        required=True,
        ondelete='cascade',
        index=True,
        help='本次同步对应的公司。')
    started_at = fields.Datetime(
        string='开始时间',
        required=True,
        default=fields.Datetime.now)
    finished_at = fields.Datetime(
        string='结束时间',
        help='本次同步结束或失败的时间。')
    result = fields.Selection(
        [('success', '成功'), ('failed', '失败')],
        string='结果',
        required=True,
        help='成功表示公司本次同步完整提交；失败表示已回滚该公司写入。')
    created_count = fields.Integer(string='新增员工', default=0)
    updated_count = fields.Integer(string='更新员工', default=0)
    archived_count = fields.Integer(string='归档员工', default=0)
    provisioned_count = fields.Integer(string='开通用户', default=0)
    skipped_count = fields.Integer(string='跳过开通', default=0)
    error_summary = fields.Text(
        string='错误摘要',
        help='失败原因摘要，已截断并剔除 Secret 与 access token。')

# -*- coding: utf-8 -*-
# pylint: disable=duplicate-code
"""已有 Odoo 用户绑定企业微信 UserID 的向导."""

from odoo import fields, models
from odoo.exceptions import AccessError, UserError


class WecomBindUserWizard(models.TransientModel):
    """把已有 ``res.users`` 绑定到企业微信 UserID.

    绑定只允许系统管理员执行；同一公司内一个 UserID 只能绑定一个用户，
    目标用户已有其他非空 UserID 时拒绝覆盖。
    """

    _name = 'wecom.bind.user.wizard'
    _description = '企业微信用户绑定向导'

    user_id = fields.Many2one(
        'res.users',
        string='Odoo 用户',
        required=True,
        help='要绑定企业微信身份的用户。')
    wecom_userid = fields.Char(
        string='企业微信 UserID',
        required=True,
        help='企业微信通讯录中的成员 UserID。')
    company_id = fields.Many2one(
        'res.company',
        string='公司',
        required=True,
        default=lambda self: self.env.company,
        help='绑定生效的公司；用户必须属于该公司。')

    def action_bind(self):
        """校验公司范围与唯一性后写入用户的企业微信 UserID.

        :return: ``display_notification`` 客户端动作，展示绑定结果。
        :raises AccessError: 当前用户不是系统管理员。
        :raises UserError: 用户不属于公司、UserID 已被占用或目标用户已有
            其他非空 UserID。
        """
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(
                self.env._('只有系统管理员可以绑定企业微信用户。'))
        company = self.company_id
        user = self.user_id.sudo()
        userid = (self.wecom_userid or '').strip()
        if not userid:
            raise UserError(self.env._('企业微信 UserID 不能为空。'))
        if company.id not in (user.company_id | user.company_ids).ids:
            raise UserError(self.env._(
                '用户 %(user)s 不属于公司 %(company)s，不能绑定。',
                user=user.name, company=company.name))
        other = self.env['res.users'].sudo().with_context(
            active_test=False).search([
                '|',
                ('company_id', '=', company.id),
                ('company_ids', 'in', [company.id]),
                ('wecom_userid', '=', userid),
                ('id', '!=', user.id),
            ], limit=1)
        if other:
            raise UserError(self.env._(
                '企业微信 UserID %(userid)s 已绑定其他用户 %(user)s。',
                userid=userid, user=other.name))
        if user.wecom_userid and user.wecom_userid != userid:
            raise UserError(self.env._(
                '用户 %s 已绑定其他企业微信 UserID，不能覆盖。', user.name))
        user.write({'wecom_userid': userid})
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('企业微信绑定完成'),
                'message': self.env._(
                    '用户 %(user)s 已绑定企业微信 UserID %(userid)s。',
                    user=user.name, userid=userid),
                'type': 'success',
                'sticky': False,
            },
        }

# -*- coding: utf-8 -*-
"""公司级企业微信配置与配置校验."""

from odoo import fields, models
from odoo.exceptions import UserError


class ResCompany(models.Model):
    """保存企业微信同步与静默登录所需的公司级配置."""

    _inherit = 'res.company'

    wecom_corp_id = fields.Char(
        string='企业微信 CorpID',
        help='企业微信管理后台「我的企业」页面中的企业 ID。')
    wecom_agent_id = fields.Integer(
        string='应用 AgentID',
        help='企业微信自建应用的 AgentID。')
    wecom_app_secret = fields.Char(
        string='应用 Secret',
        groups='base.group_system',
        help='自建应用 Secret，用于读取应用可见范围内的部门与成员详情，'
             '以及静默登录时用 code 换取成员身份。')
    wecom_contacts_secret = fields.Char(
        string='通讯录同步 Secret',
        groups='base.group_system',
        help='通讯录同步 Secret，仅用于读取全量部门 ID 和成员 UserID 清单。')
    wecom_sync_root_department_id = fields.Integer(
        string='同步根部门 ID',
        default=1,
        help='同步只处理该企业微信部门及其下级；默认 1 为企业微信根部门。')
    wecom_create_users = fields.Boolean(
        string='同步时创建 Odoo 用户',
        default=False,
        help='启用后，人员同步会为没有 Odoo 账号的已激活员工创建普通内部用户。')
    wecom_sso_enabled = fields.Boolean(
        string='启用企业微信静默登录',
        default=False,
        help='启用后允许在企业微信内打开 /wecom/login 免密登录 Odoo。')
    wecom_sso_auto_create_users = fields.Boolean(
        string='SSO 首次登录自动建用户',
        default=False,
        help='启用后，企业微信用户首次静默登录时为其创建普通内部用户。')
    wecom_job_number_attr = fields.Char(
        string='工号属性名',
        default='工号',
        help='企业微信成员扩展属性中保存工号的属性名。')

    def _check_wecom_config(self, require_sso=False, role=None):
        """校验企业微信必填配置，不访问企业微信接口。

        同步与静默登录在发起外部请求前调用本方法，避免用空凭证访问
        企业微信。校验只检查当前公司的字段值。

        :param bool require_sso: 为 True 时按静默登录场景校验，只要求
            CorpID、AgentID 和应用 Secret；为 False 时额外要求通讯录同步
            Secret。传入 ``role`` 时忽略本参数，由角色决定字段要求。
        :param str role: 可选，``app`` 只校验应用接口所需的 CorpID、
            AgentID、应用 Secret；``contacts`` 只校验通讯录接口所需的
            CorpID、通讯录同步 Secret。为 None 时沿用全量校验。
        :return: 无返回值，校验通过时正常返回。
        :raises UserError: 存在缺失字段，错误消息列出全部缺失字段。
        :raises ValueError: ``role`` 不是支持的取值。
        """
        self.ensure_one()
        if role not in (None, 'app', 'contacts'):
            raise ValueError(f'不支持的配置校验角色: {role}')
        missing = []
        if not (self.wecom_corp_id or '').strip():
            missing.append(self.env._('CorpID'))
        if role == 'contacts':
            if not (self.wecom_contacts_secret or '').strip():
                missing.append(self.env._('通讯录同步 Secret'))
        elif role == 'app':
            if not self.wecom_agent_id:
                missing.append(self.env._('AgentID'))
            if not (self.wecom_app_secret or '').strip():
                missing.append(self.env._('应用 Secret'))
        else:
            if not self.wecom_agent_id:
                missing.append(self.env._('AgentID'))
            if not (self.wecom_app_secret or '').strip():
                missing.append(self.env._('应用 Secret'))
            if not require_sso and not (
                    self.wecom_contacts_secret or '').strip():
                missing.append(self.env._('通讯录同步 Secret'))
        if missing:
            raise UserError(self.env._(
                '企业微信配置不完整，缺少：%s', '、'.join(missing)))

# -*- coding: utf-8 -*-
"""公司级企业微信配置、配置校验与每日人员同步入口."""

import logging
import re
from urllib.parse import urlencode

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..services import wecom_employee_sync

_logger = logging.getLogger(__name__)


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
    wecom_http_proxy_enabled = fields.Boolean(
        string='启用固定出口代理',
        default=False,
        help='勾选后企业微信接口请求走下方 HTTP 代理；取消勾选时即使已填写'
             '代理地址也直连，便于临时关闭代理而不丢配置。')
    wecom_http_proxy = fields.Char(
        string='企业微信 HTTP 代理',
        groups='base.group_system',
        help='企业微信通讯录接口只允许可信 IP 调用。办公网络出口 IP 会变化时，'
             '在此填写固定出口的 HTTP 代理（包含账号密码的完整地址），'
             '例如 http://用户名:密码@代理地址:端口；留空表示直连。'
             '代理只作用于企业微信接口，不影响其他出网请求。')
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
    wecom_sso_auto_login = fields.Boolean(
        string='企业微信内自动免登录',
        default=False,
        help='启用后，企业微信客户端打开 /odoo 后台链接时自动跳转企业微信'
             '静默登录；关闭后不自动跳转，用户需在 Odoo 登录页点击'
             '「企业微信登录」。需先启用企业微信静默登录。')
    wecom_sso_auto_create_users = fields.Boolean(
        string='SSO 首次登录自动建用户',
        default=False,
        help='启用后，企业微信用户首次静默登录时为其创建普通内部用户。')
    wecom_job_number_attr = fields.Char(
        string='工号属性名',
        default='工号',
        help='企业微信成员扩展属性中保存工号的属性名。')

    def _wecom_error_summary(self, error):
        """生成不含 Secret 与 access token 的同步错误摘要.

        cron 与手动同步向导共用本方法，保证两条错误展示路径的脱敏与截断
        规则一致。Secret 与 ``access_token`` / ``corpsecret`` 的参数值先
        替换为 ``***``，再截断到 500 字符。

        :param error: 捕获到的异常。
        :return: 脱敏后截断到 500 字符的字符串；``str(error)`` 为空时使用
            异常类名。
        """
        self.ensure_one()
        summary = str(error) or error.__class__.__name__
        for secret in (self.wecom_app_secret, self.wecom_contacts_secret):
            if secret:
                summary = summary.replace(secret, '***')
        summary = re.sub(r'(access_token=)[^\s&]+', r'\1***', summary)
        summary = re.sub(r'(corpsecret=)[^\s&]+', r'\1***', summary)
        return summary[:500]

    def _check_wecom_config(self, role=None):
        """校验企业微信必填配置，不访问企业微信接口。

        同步与静默登录在发起外部请求前调用本方法，避免用空凭证访问
        企业微信。校验只检查当前公司的字段值。

        :param str role: 可选，``app`` 或 ``None`` 只校验应用接口所需的
            CorpID、AgentID、应用 Secret；``contacts`` 只校验通讯录接口所需的
            CorpID、通讯录同步 Secret。通讯录同步 Secret 是可选的：留空时
            同步走应用模式，只用应用可见范围。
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
        if missing:
            raise UserError(self.env._(
                '企业微信配置不完整，缺少：%s', '、'.join(missing)))

    @api.model
    def _wecom_login_entry(self, next_path=None, require_unique=False):
        """返回登录页可用的企业微信入口信息.

        ``web.login`` 模板调用本方法决定是否显示「企业微信扫码登录」按钮。
        只有存在启用静默登录、且 CorpID、AgentID、应用 Secret 齐全的公司时
        才返回入口；``next`` 只接受站内绝对路径，其余值交给控制器回退默认页。

        :param str next_path: 登录成功后的站内路径，可为空。
        :param bool require_unique: 为真时要求恰好一家公司可用，用于没有
            ``company_id`` 可传的自动跳转，避免多家公司时猜测目标公司。
        :return: 含 ``url`` 与 ``company_id`` 的字典；未启用时返回 False。
        """
        companies = self.sudo().search(
            [('wecom_sso_enabled', '=', True)], order='id')
        eligible = companies.filtered(
            lambda company: (company.wecom_corp_id or '').strip()
            and company.wecom_agent_id
            and (company.wecom_app_secret or '').strip())
        if not eligible:
            return False
        if require_unique and len(eligible) > 1:
            return False
        company = eligible[0]
        params = {'company_id': company.id}
        next_path = (next_path or '').strip()
        if (next_path.startswith('/')
                and not next_path.startswith('//')
                and '\\' not in next_path):
            params['next'] = next_path
        return {
            'company_id': company.id,
            'url': f'/wecom/login?{urlencode(params)}',
        }

    @api.model
    def _cron_wecom_sync_employees(self):
        """定时同步所有已配置 CorpID 公司的人员.

        每家公司使用独立保存点：失败只回滚当前公司的业务写入，后续公司
        继续执行。失败日志在保存点回滚后单独写入，保证失败公司仍有记录；
        错误摘要已截断并剔除 Secret、access token。

        :return: 无返回值。
        """
        companies = self.sudo().search([('wecom_corp_id', '!=', False)])
        for company in companies:
            if not (company.wecom_corp_id or '').strip():
                continue
            started_at = fields.Datetime.now()
            try:
                with self.env.cr.savepoint():
                    stats = wecom_employee_sync.sync_employees(company)
            except UserError as error:
                self._create_wecom_sync_log(
                    company, started_at, 'failed', {}, error)
                continue
            except Exception as error:  # pylint: disable=broad-except
                _logger.exception(
                    '企业微信人员同步失败，公司 ID：%s', company.id)
                self._create_wecom_sync_log(
                    company, started_at, 'failed', {}, error)
                continue
            self._create_wecom_sync_log(
                company, started_at, 'success', stats)

    def _create_wecom_sync_log(self, company, started_at, result, stats,
                               error=None):
        """写入一条人员同步日志.

        :param company: 本次同步的 ``res.company`` 记录。
        :param started_at: 同步开始时间。
        :param str result: ``success`` 或 ``failed``。
        :param dict stats: ``sync_employees`` 返回的统计；失败时传空字典。
        :param error: 失败时的异常；成功时为 None。
        :return: 无返回值。
        """
        self.env['wecom.sync.log'].sudo().create({
            'company_id': company.id,
            'started_at': started_at,
            'finished_at': fields.Datetime.now(),
            'result': result,
            'created_count': stats.get('created', 0),
            'updated_count': stats.get('updated', 0),
            'archived_count': stats.get('archived', 0),
            'provisioned_count': stats.get('provisioned', 0),
            'skipped_count': stats.get('skipped', 0),
            'error_summary': (
                company._wecom_error_summary(error) if error else False),
        })

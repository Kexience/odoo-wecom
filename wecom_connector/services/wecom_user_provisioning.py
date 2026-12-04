# -*- coding: utf-8 -*-
"""企业微信可选用户开通.

只为“已激活、已同步、active、状态 1、无 user_id”的员工创建普通内部
Odoo 用户。登录名使用企业微信 UserID，授予 ``base.group_user``，随机
不可用密码；不授予任何管理组，也不创建 portal 用户。已有同 UserID 用户
或登录名冲突时返回跳过原因，不覆盖现有账号、不中断整次人员同步。
"""

import secrets


def provision_user(company, employee):  # pylint: disable=too-many-return-statements
    """为一名员工创建并绑定普通内部用户.

    :param company: ``res.company`` 记录，提供目标公司。
    :param employee: ``hr.employee`` 记录，必须属于目标公司且满足开通条件。
    :return: ``(user, False)`` 表示创建并绑定成功；``(None, reason)`` 表示
        不满足条件、UserID 已占用或登录名冲突，``reason`` 为中文说明。
    :raises UserError: 创建用户时 Odoo 业务校验失败；调用方负责回滚。
    """
    company.ensure_one()
    if not employee.active or not employee.wecom_is_synced:
        return None, '员工未激活或未由企业微信同步'
    if employee.wecom_status != 1:
        return None, '员工企业微信状态不是已激活'
    if employee.user_id:
        return None, '员工已绑定 Odoo 用户'
    if employee.company_id.id != company.id:
        return None, '员工不属于目标公司'
    userid = (employee.wecom_userid or '').strip()
    if not userid:
        return None, '员工缺少企业微信 UserID'

    users = company.env['res.users'].sudo().with_context(
        active_test=False)
    existing = users.search([
        '|',
        ('company_id', '=', company.id),
        ('company_ids', 'in', [company.id]),
        ('wecom_userid', '=', userid),
    ], limit=1)
    if existing:
        return None, '同公司已存在绑定该 UserID 的用户'
    login_conflict = users.search([('login', '=', userid)], limit=1)
    if login_conflict:
        return None, '登录名已被其他用户占用'

    user = users.with_company(company).create({
        'login': userid,
        'name': employee.name,
        'company_id': company.id,
        'company_ids': [(6, 0, [company.id])],
        'group_ids': [(6, 0, [company.env.ref('base.group_user').id])],
        'password': secrets.token_urlsafe(32),
        'wecom_userid': userid,
        'active': True,
    })
    employee.sudo().write({'user_id': user.id})
    return user, False

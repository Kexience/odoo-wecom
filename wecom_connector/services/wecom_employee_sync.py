# -*- coding: utf-8 -*-
"""企业微信人员同步算法.

同步分三步：先用通讯录 token 的 ``user/list_id`` 拉取同步范围内的权威
UserID 清单，再用应用 token 的 ``user/list`` 逐部门读取成员详情，最后在
校验通过后写库。权威清单中每个 UserID 都必须有详情且姓名非空，否则在
任何写库之前整体失败，避免把“应用不可见”误判成“成员已退出”。

手机、邮箱、性别、职位和工号只在接口返回对应键时写入；键缺失时保留
Odoo 原值。工号只写 ``wecom_employee_no``，绝不写 ``hr.employee.barcode``：
Odoo 19 的条码全局唯一且限制为 1~18 个 ASCII 可见字符，企业微信工号可能
不满足，写入会导致整次同步回滚。
"""

from odoo.exceptions import UserError

from . import wecom_api
from . import wecom_user_provisioning

ROOT_DEPARTMENT_ID = 1
STATUS_ACTIVE = 1
STATUS_LEFT = 5
GENDER_MAPPING = {1: 'male', 2: 'female'}


def sync_employees(company):
    """把一家公司的企业微信成员同步到 ``hr.employee``.

    调用顺序固定为“取范围、取权威清单、取详情、校验、解析部门、写库”。
    写库（含可选用户开通）包在一个保存点内，任何异常都会回滚本次写入并
    向调用方重新抛出，因此手动向导或 cron 不会留下半套员工数据。

    :param company: ``res.company`` 记录，提供企业微信配置与同步根部门。
    :return: 统计字典，包含 ``created``、``updated``、``archived``、
        ``provisioned``、``skipped``、``failed``；成功时 ``failed`` 为 0。
    :raises UserError: 配置不完整、接口返回错误、清单成员缺少详情或姓名、
        或同步范围内部门尚未在 Odoo 建立。
    """
    company.ensure_one()
    root_id = company.wecom_sync_root_department_id or ROOT_DEPARTMENT_ID
    scope_ids = _collect_scope_department_ids(company, root_id)
    authoritative = _collect_authoritative_users(company, scope_ids)
    details = _collect_user_details(company, scope_ids)
    _validate_user_details(company, authoritative, details)
    departments = _resolve_departments(company, scope_ids)

    with company.env.cr.savepoint():
        stats = _write_employees(
            company, authoritative, details, departments)
        if company.wecom_create_users:
            _provision_users(company, stats)
    return stats


def _collect_scope_department_ids(company, root_id):
    """读取同步根部门子树的部门 ID 清单.

    企业微信 ``department/simplelist`` 的 ``id`` 参数本身返回整棵子树，
    因此只调用一次；根部门自身无条件补入，0 视为无效部门丢弃。

    :param company: ``res.company`` 记录。
    :param root_id: 企业微信同步根部门 ID。
    :return: 部门 ID 整数集合，包含同步根部门自身。
    :raises UserError: 配置不完整或企业微信接口返回错误。
    """
    department_ids = {
        int(item) for item in wecom_api.department_simplelist(
            company, root_id)
    }
    department_ids.add(int(root_id))
    department_ids.discard(0)
    return department_ids


def _department_items(value):
    """把成员部门字段归一化为可迭代的部门值.

    ``user/list_id`` 返回单个整数，``user/list`` 返回数组，调用方统一用
    本函数遍历。

    :param value: 企业微信接口返回的 ``department`` 值，可能是 ``None``、
        整数、字符串或列表。
    :return: 元组；``None`` 返回空元组，其他标量包成单元素元组。
    """
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        return tuple(value)
    return (value,)


def _collect_authoritative_users(company, scope_ids):
    """按 UserID 去重读取同步范围内的权威成员清单.

    ``user/list_id`` 的 ``dept_user[].department`` 是**单个整数**，同一
    成员属于多个部门时会出现多条记录，这里合并部门关系；同时兼容数组
    形状，避免接口变体导致遍历整数报错。只保留至少有一个部门落在同步
    范围内的成员。

    :param company: ``res.company`` 记录。
    :param set scope_ids: 同步范围内的企业微信部门 ID。
    :return: ``{userid: {部门 ID, ...}}``，仅包含范围内成员。
    :raises UserError: 配置不完整或企业微信接口返回错误。
    """
    users = {}
    for member in wecom_api.iter_user_ids(company):
        userid = _text(member.get('userid'))
        if not userid:
            continue
        departments = users.setdefault(userid, set())
        for item in _department_items(member.get('department')):
            department_id = _to_int(item)
            if department_id is not None:
                departments.add(department_id)
    return {
        userid: departments
        for userid, departments in users.items()
        if departments & scope_ids
    }


def _collect_user_details(company, scope_ids):
    """逐部门读取成员详情并按 UserID 去重.

    ``user/list`` 没有 ``fetch_child``，必须遍历范围内每个部门；同一成员
    出现在多个部门时只保留第一次读取的详情。根部门 1 不作为应用可见
    范围内的普通部门，调用它会因无权限导致整次同步失败，因此跳过；配置
    的同步根部门不是 1 时照常读取。

    :param company: ``res.company`` 记录。
    :param set scope_ids: 同步范围内的企业微信部门 ID。
    :return: ``{userid: 企业微信成员详情字典}``。
    :raises UserError: 配置不完整或企业微信接口返回错误。
    """
    details = {}
    for department_id in sorted(scope_ids):
        if department_id == ROOT_DEPARTMENT_ID:
            continue
        for member in wecom_api.user_list(company, department_id):
            userid = _text(member.get('userid'))
            if userid and userid not in details:
                details[userid] = member
    return details


def _validate_user_details(company, authoritative, details):
    """校验权威清单中的每个成员都有详情且姓名非空.

    :param company: ``res.company`` 记录，用于翻译错误信息。
    :param dict authoritative: ``_collect_authoritative_users`` 的返回值。
    :param dict details: ``_collect_user_details`` 的返回值。
    :return: 无返回值，校验通过时正常返回。
    :raises UserError: 存在缺失详情或空姓名，错误信息列出对应 UserID。
    """
    missing = sorted(set(authoritative) - set(details))
    if missing:
        raise UserError(company.env._(
            '企业微信成员详情缺失，已取消同步：%s', ','.join(missing)))
    unnamed = sorted(
        userid for userid in authoritative
        if not _text(details[userid].get('name')))
    if unnamed:
        raise UserError(company.env._(
            '企业微信成员缺少姓名，已取消同步：%s', ','.join(unnamed)))


def _resolve_departments(company, scope_ids):
    """把同步范围内的企业微信部门解析为 Odoo 部门记录.

    企业微信根部门 1 只作为组织锚点，不要求也不创建 Odoo 部门；其余范围
    部门必须已由部门同步建立，否则无法安全映射员工部门。

    :param company: ``res.company`` 记录。
    :param set scope_ids: 同步范围内的企业微信部门 ID。
    :return: ``{企业微信部门 ID: hr.department 记录}``，不含根部门 1。
    :raises UserError: 存在尚未同步到 Odoo 的部门，错误信息列出部门 ID。
    """
    target_ids = sorted(
        department_id for department_id in scope_ids
        if department_id != ROOT_DEPARTMENT_ID)
    department_model = company.env['hr.department'].sudo().with_company(
        company).with_context(active_test=False)
    records = department_model.search([
        ('company_id', '=', company.id),
        ('wecom_department_id', 'in', [str(item) for item in target_ids]),
    ])
    departments = {}
    for record in records:
        department_id = _to_int(record.wecom_department_id)
        if department_id is not None:
            departments[department_id] = record
    missing = [item for item in target_ids if item not in departments]
    if missing:
        raise UserError(company.env._(
            '企业微信部门尚未同步到 Odoo，请先同步部门：%s',
            ','.join(str(item) for item in missing)))
    return departments


def _write_employees(company, authoritative, details, departments):
    """按 UserID upsert 员工、处理状态并归档缺失成员.

    :param company: ``res.company`` 记录。
    :param dict authoritative: 权威成员清单。
    :param dict details: 成员详情。
    :param dict departments: ``_resolve_departments`` 的返回值。
    :return: 统计字典，``provisioned``、``skipped`` 由调用方累计。
    """
    stats = {
        'created': 0,
        'updated': 0,
        'archived': 0,
        'provisioned': 0,
        'skipped': 0,
        'failed': 0,
    }
    employee_model = company.env['hr.employee'].sudo().with_company(
        company).with_context(active_test=False)
    for userid in sorted(authoritative):
        detail = details[userid]
        status = _to_int(detail.get('status')) or 0
        record = employee_model.search([
            ('company_id', '=', company.id),
            ('wecom_userid', '=', userid),
        ], limit=1)
        if status == STATUS_LEFT:
            if record:
                _archive_employee(company, record, stats, status=status)
            continue
        values = _employee_values(
            company, userid, detail, status, departments)
        if record:
            if not record.active:
                values['active'] = True
            record.write(values)
            stats['updated'] += 1
            _reactivate_user(record)
        else:
            values['active'] = True
            employee_model.create(values)
            stats['created'] += 1
    _archive_missing_employees(company, employee_model, authoritative, stats)
    return stats


def _employee_values(company, userid, detail, status, departments):
    """构造单个员工的写入值，敏感字段按接口返回的键决定是否写入.

    :param company: ``res.company`` 记录。
    :param str userid: 企业微信 UserID。
    :param dict detail: 企业微信成员详情。
    :param int status: 企业微信成员状态。
    :param dict departments: ``_resolve_departments`` 的返回值。
    :return: 可直接传给 ``create``/``write`` 的字典。
    """
    values = {
        'name': _text(detail.get('name')),
        'wecom_userid': userid,
        'wecom_status': status,
        'wecom_is_synced': True,
        'company_id': company.id,
    }
    if 'mobile' in detail:
        values['mobile_phone'] = _text(detail.get('mobile')) or False
    if 'biz_mail' in detail or 'email' in detail:
        email = _text(detail.get('biz_mail')) or _text(detail.get('email'))
        values['work_email'] = email or False
    if 'gender' in detail:
        values['sex'] = GENDER_MAPPING.get(
            _to_int(detail.get('gender')), False)
    if 'position' in detail:
        values['job_title'] = _text(detail.get('position')) or False
    employee_no = _job_number(company, detail)
    if employee_no:
        values['wecom_employee_no'] = employee_no
    department_ids = _detail_department_ids(detail)
    in_scope = [
        department_id for department_id in department_ids
        if department_id in departments]
    values['wecom_department_ids'] = [
        (6, 0, [departments[item].id for item in in_scope])]
    main_department = _to_int(detail.get('main_department'))
    main_record = departments.get(main_department)
    if not main_record and in_scope:
        main_record = departments[in_scope[0]]
    values['department_id'] = main_record.id if main_record else False
    return values


def _detail_department_ids(detail):
    """读取详情中的部门列表，去重并保持接口返回顺序.

    :param dict detail: 企业微信成员详情。
    :return: 部门 ID 整数列表。
    """
    department_ids = []
    for item in detail.get('department') or []:
        department_id = _to_int(item)
        if department_id is not None and department_id not in department_ids:
            department_ids.append(department_id)
    return department_ids


def _job_number(company, detail):
    """从 ``extattr.attrs`` 读取配置名称对应的工号值.

    企业微信文本型扩展属性的值在 ``attr['text']['value']``，不是平铺的
    ``attr['value']``。属性不存在或文本为空时返回空串，调用方保留 Odoo
    原值，避免同步把已有工号清空。

    :param company: ``res.company`` 记录，提供工号属性名。
    :param dict detail: 企业微信成员详情。
    :return: 去空白后的工号字符串；未命中或值为空时返回空串。
    """
    attr_name = _text(company.wecom_job_number_attr) or '工号'
    extattr = detail.get('extattr')
    if not isinstance(extattr, dict):
        return ''
    attrs = extattr.get('attrs')
    if not isinstance(attrs, list):
        return ''
    for attr in attrs:
        if not isinstance(attr, dict):
            continue
        if _text(attr.get('name')) != attr_name:
            continue
        text = attr.get('text')
        if not isinstance(text, dict):
            return ''
        return _text(text.get('value'))
    return ''


def _archive_missing_employees(company, employee_model, authoritative, stats):
    """归档本次权威清单未返回的已同步员工.

    只处理 ``wecom_is_synced=True`` 且当前启用的员工；管理员手工创建或
    未标记同步的员工不在归档范围内。

    :param company: ``res.company`` 记录。
    :param employee_model: 已带公司上下文和 sudo 的 ``hr.employee`` 模型。
    :param dict authoritative: 权威成员清单。
    :param dict stats: 当前同步统计，函数内原地累加。
    :return: 无返回值。
    """
    stale = employee_model.search([
        ('company_id', '=', company.id),
        ('wecom_is_synced', '=', True),
        ('active', '=', True),
    ])
    for employee in stale:
        if not employee.wecom_userid:
            continue
        if employee.wecom_userid in authoritative:
            continue
        _archive_employee(company, employee, stats)


def _archive_employee(company, employee, stats, status=None):
    """归档员工，并停用由同步管理的 Odoo 用户.

    员工本身始终按同步规则归档；用户只在“当前公司独占”时停用，避免
    停用系统管理员、跨公司共享账号或其他公司的用户。管理员组账号无论
    公司范围如何都保持启用。

    :param company: ``res.company`` 记录，本次同步的目标公司。
    :param employee: ``hr.employee`` 记录。
    :param dict stats: 当前同步统计，函数内原地累加。
    :param int status: 可选，成员退出时写入的状态值。
    :return: 无返回值。
    """
    values = {}
    if status is not None:
        values['wecom_status'] = status
        values['wecom_is_synced'] = True
    if employee.active:
        values['active'] = False
        stats['archived'] += 1
    if values:
        employee.write(values)
    user = employee.user_id
    if user and user.active and _can_deactivate_user(company, user):
        user.write({'active': False, 'wecom_sync_deactivated': True})


def _can_deactivate_user(company, user):
    """判断同步是否可以停用该用户.

    :param company: ``res.company`` 记录，本次同步的目标公司。
    :param user: ``res.users`` 记录，员工当前绑定的用户。
    :return: 仅当用户属于目标公司、只属于目标公司且不是系统管理员时
        返回 True。
    """
    if user.has_group('base.group_system'):
        return False
    if company.id not in (user.company_id | user.company_ids).ids:
        return False
    return set(user.company_ids.ids) == {company.id}


def _reactivate_user(employee):
    """反归档员工后，只反激活由同步停用的用户.

    管理员手工停用的账号没有 ``wecom_sync_deactivated`` 标记，保持停用。

    :param employee: ``hr.employee`` 记录。
    :return: 无返回值。
    """
    user = employee.user_id
    if user and user.wecom_sync_deactivated:
        user.write({'active': True, 'wecom_sync_deactivated': False})


def _provision_users(company, stats):
    """为符合条件的员工开通 Odoo 用户并累计统计.

    :param company: ``res.company`` 记录。
    :param dict stats: 当前同步统计，函数内原地累加。
    :return: 无返回值。
    """
    employee_model = company.env['hr.employee'].sudo().with_company(company)
    employees = employee_model.search([
        ('company_id', '=', company.id),
        ('wecom_is_synced', '=', True),
        ('wecom_status', '=', STATUS_ACTIVE),
        ('active', '=', True),
        ('user_id', '=', False),
    ])
    for employee in employees:
        user, _reason = wecom_user_provisioning.provision_user(
            company, employee)
        if user:
            stats['provisioned'] += 1
        else:
            stats['skipped'] += 1


def _to_int(value):
    """把接口值转换为整数，无法转换时返回 None.

    :param value: 企业微信接口返回的 ID、状态或性别值。
    :return: 整数或 None。
    """
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value):
    """把接口值转换为去首尾空白的字符串，空值返回空串.

    :param value: 企业微信接口返回值。
    :return: 字符串。
    """
    if value is None:
        return ''
    return str(value).strip()

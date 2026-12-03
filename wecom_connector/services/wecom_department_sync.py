# -*- coding: utf-8 -*-
"""企业微信部门同步算法.

同步分两步：先用通讯录 token 的 ``department/simplelist`` 取得同步根部门
子树的权威部门 ID 清单，再用应用 token 的 ``department/list`` 取名称、父部门
和排序详情。详情必须覆盖清单中除企业微信根部门 1 以外的每个部门，否则在
任何写库之前整体失败，避免把“应用不可见”误判成“部门已删除”。

企业微信根部门 1 只作为组织层级的锚点：它不创建为 Odoo 部门，因此也不要求
应用 ``department/list`` 返回它的详情或名称。配置了非 1 的同步根部门时，该
部门与普通部门一样参与同步。
"""

from odoo.exceptions import UserError

from . import wecom_api

ROOT_DEPARTMENT_ID = 1


def sync_departments(company):
    """把一家公司的企业微信部门同步到 ``hr.department``.

    调用顺序固定为“先取清单、再取详情、校验覆盖、最后写库”。写库阶段包在
    保存点内，任何异常都会回滚本次部门写入并向调用方重新抛出，因此调用方
    （手动向导或后续 cron）不会留下半套数据。

    :param company: ``res.company`` 记录，提供企业微信配置与同步根部门。
    :return: 统计字典，包含 ``created``、``updated``、``archived``、
        ``failed`` 四个整数；成功时 ``failed`` 为 0。
    :raises UserError: 配置不完整、接口返回错误、应用可见范围未覆盖清单，
        或待写入部门缺少名称。
    """
    company.ensure_one()
    root_id = company.wecom_sync_root_department_id or ROOT_DEPARTMENT_ID
    department_ids = _collect_department_ids(company, root_id)
    details = _index_details(wecom_api.department_list(company))
    target_ids = _validate_coverage(company, department_ids, details)
    return _write_departments(company, target_ids, details)


def _collect_department_ids(company, root_id):
    """读取同步根部门子树的部门 ID 清单.

    企业微信 ``department/simplelist`` 的 ``id`` 参数本身递归返回整棵子树，
    因此只调用一次，不逐节点递归。通讯录接口不保证把根部门自身放进返回
    清单，这里无条件补上根部门：它的详情由应用 ``department/list`` 提供，
    用于绑定子部门与读取排序。根部门 1 会在覆盖校验时被排除，不写入 Odoo。

    :param company: ``res.company`` 记录。
    :param root_id: 企业微信同步根部门 ID。
    :return: 部门 ID 整数集合，包含同步根部门自身。
    :raises UserError: 配置不完整或企业微信接口返回错误。
    """
    department_ids = set(wecom_api.department_simplelist(company, root_id))
    department_ids.add(root_id)
    department_ids.discard(0)
    return department_ids


def _index_details(departments):
    """把应用部门详情整理为以部门 ID 为键的字典.

    :param departments: ``department/list`` 返回的部门字典列表。
    :return: ``{部门 ID: {'name': str, 'parentid': int, 'order': int}}``。
    """
    details = {}
    for department in departments:
        department_id = department.get('id')
        if department_id is None:
            continue
        details[int(department_id)] = {
            'name': (department.get('name') or '').strip(),
            'parentid': int(department.get('parentid') or 0),
            'order': int(department.get('order') or 0),
        }
    return details


def _validate_coverage(company, department_ids, details):
    """校验应用详情覆盖待写入部门，且每个待写入部门都有名称.

    根部门 1 不创建为 Odoo 部门，因此不要求应用详情返回它，也不校验它的
    名称；其余部门（含配置为同步根的非 1 部门）必须同时有详情和非空名称。

    :param company: ``res.company`` 记录，用于翻译错误信息。
    :param department_ids: 通讯录返回的部门 ID 集合。
    :param details: ``_index_details`` 的返回值。
    :return: 按部门 ID 升序排列的待写入 ID 列表，已排除根部门 1。
    :raises UserError: 存在缺失详情或空名称，错误信息列出对应部门 ID。
    """
    target_ids = sorted(department_ids - {ROOT_DEPARTMENT_ID})
    missing = [item for item in target_ids if item not in details]
    if missing:
        raise UserError(company.env._(
            '企业微信应用可见范围未覆盖以下部门，已取消同步：%s',
            ','.join(str(item) for item in missing)))
    unnamed = [
        item for item in target_ids if not details[item]['name']]
    if unnamed:
        raise UserError(company.env._(
            '企业微信部门详情缺少名称，已取消同步：%s',
            ','.join(str(item) for item in unnamed)))
    return target_ids


def _write_departments(company, target_ids, details):
    """按企业微信 ID upsert 部门、绑定父子关系并归档缺失部门.

    第一遍写入名称、排序和同步标记，全部记录就绪后再第二遍绑定
    ``parent_id``，因此父部门在清单中后到也能正确挂接。父部门不在本次写入
    范围（含根部门 1）时清空父部门，形成 Odoo 侧的顶级部门。

    :param company: ``res.company`` 记录。
    :param target_ids: ``_validate_coverage`` 返回的待写入部门 ID 列表。
    :param details: ``_index_details`` 的返回值。
    :return: 统计字典，包含 ``created``、``updated``、``archived``、
        ``failed``。
    :raises UserError: 写库阶段违反业务约束或访问权限。
    """
    stats = {'created': 0, 'updated': 0, 'archived': 0, 'failed': 0}
    department_model = company.env['hr.department'].with_company(company)

    with company.env.cr.savepoint():
        records = {}
        for department_id in target_ids:
            records[department_id] = _upsert_department(
                company, department_model, department_id,
                details[department_id], stats)
        _bind_parents(company, records, details)
        stats['archived'] = _archive_missing_departments(
            company, department_model,
            {str(department_id) for department_id in target_ids})
    return stats


def _upsert_department(company, department_model, department_id, detail,
                       stats):
    """创建或更新单个部门，并累计创建/更新统计.

    :param company: ``res.company`` 记录。
    :param department_model: 已带公司上下文的 ``hr.department`` 模型。
    :param department_id: 企业微信部门 ID 整数。
    :param detail: ``_index_details`` 中的部门详情。
    :param dict stats: 当前同步统计，函数内原地累加。
    :return: 写入后的 ``hr.department`` 记录。
    """
    wecom_key = str(department_id)
    record = department_model.with_context(active_test=False).search([
        ('company_id', '=', company.id),
        ('wecom_department_id', '=', wecom_key),
    ], limit=1)
    values = {
        'name': detail['name'],
        'wecom_department_id': wecom_key,
        'wecom_parent_id': (
            str(detail['parentid']) if detail['parentid'] else False),
        'wecom_order': detail['order'],
        'wecom_is_synced': True,
        'company_id': company.id,
        'active': True,
    }
    if record:
        record.write(values)
        stats['updated'] += 1
        return record
    stats['created'] += 1
    return department_model.create(values)


def _bind_parents(company, records, details):
    """第二遍绑定父子关系，只使用本次写入范围内的父部门记录.

    :param company: ``res.company`` 记录。
    :param records: ``{企业微信部门 ID: hr.department 记录}``。
    :param details: ``_index_details`` 的返回值。
    :return: 无返回值。
    """
    for department_id, record in records.items():
        parent_record = records.get(details[department_id]['parentid'])
        parent_id = parent_record.id if parent_record else False
        if record.parent_id.id == parent_id:
            continue
        record.write({
            'parent_id': parent_id,
            'company_id': company.id,
        })


def _archive_missing_departments(company, department_model, synced_ids):
    """归档本次清单未返回的已同步部门，不做物理删除.

    只归档 ``wecom_is_synced=True`` 的记录：管理员手工创建或尚未被同步
    标记的部门不在归档范围内，避免误停用业务自建组织。

    :param company: ``res.company`` 记录。
    :param department_model: 已带公司上下文的 ``hr.department`` 模型。
    :param set synced_ids: 本次同步到的企业微信部门 ID 字符串集合。
    :return: 本次归档的部门数量。
    """
    stale = department_model.with_context(active_test=False).search([
        ('company_id', '=', company.id),
        ('wecom_is_synced', '=', True),
        ('active', '=', True),
    ]).filtered(
        lambda department: department.wecom_department_id
        and department.wecom_department_id not in synced_ids)
    if not stale:
        return 0
    stale.write({'active': False})
    return len(stale)

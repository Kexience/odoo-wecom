# -*- coding: utf-8 -*-
"""企业微信 HTTP 接口客户端与 access token 缓存.

本模块只处理企业微信接口调用、token 缓存和响应解析，不写部门、员工或
用户等业务数据。同步算法与静默登录按需调用这里的函数。

企业微信 access token 与应用绑定：应用 token 用于 ``department/list``、
``user/list``、``auth/getuserinfo``；通讯录同步 token 用于
``department/simplelist``、``user/list_id``。两个角色分别按公司缓存，
不能互换。
"""

import hashlib
import time

import requests

from odoo.exceptions import UserError

BASE_URL = 'https://qyapi.weixin.qq.com'
ROLE_APP = 'app'
ROLE_CONTACTS = 'contacts'
ROOT_DEPARTMENT_ID = 1
TIMEOUT = 10
TOKEN_REFRESH_MARGIN = 300
TOKEN_DEFAULT_EXPIRES = 7200
TOKEN_INVALID_ERRCODES = (40014, 42001)
TOKEN_CACHE_PREFIX = 'wecom_connector.access_token'
TOKEN_EXPIRY_PREFIX = 'wecom_connector.access_token_expiry'
TOKEN_FINGERPRINT_PREFIX = 'wecom_connector.access_token_fingerprint'
ERRCODE_IP_NOT_ALLOWED = 60020
ERRCODE_HINTS = {
    ERRCODE_IP_NOT_ALLOWED: (
        '当前出口 IP 不在企业微信可信 IP 列表。企业微信通讯录接口只允许'
        '可信 IP 调用：请在「自建应用 → 企业可信 IP」和「管理工具 →'
        '通讯录同步 → 企业可信 IP」中都加入同一出口 IP，或配置'
        '固定出口代理（公司设置中的「企业微信 HTTP 代理」）。'),
}


class WecomApiError(UserError):
    """企业微信接口调用失败.

    :param str endpoint: 失败的接口路径，例如 ``/cgi-bin/user/list``。
    :param errcode: 企业微信 errcode；网络错误或非企业微信响应时为 None。
    :param str errmsg: 可读错误说明，不包含 Secret 或 access token。
    """

    def __init__(self, endpoint, errcode, errmsg):
        self.endpoint = endpoint
        self.errcode = errcode
        self.errmsg = errmsg
        message = (
            f'企业微信接口 {endpoint} 调用失败'
            f'（errcode: {errcode}）：{errmsg}')
        hint = ERRCODE_HINTS.get(errcode)
        if hint:
            message = f'{message}。{hint}'
        super().__init__(message)


def _role_secret(company, role):
    """返回指定角色使用的 Secret.

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: Secret 字符串。
    """
    if role == ROLE_APP:
        return (company.wecom_app_secret or '').strip()
    return (company.wecom_contacts_secret or '').strip()


def _credential_fingerprint(company, role):
    """返回 CorpID 与对应角色 Secret 的 SHA-256 指纹.

    token 与应用强绑定，缓存必须同时记录凭证指纹；凭证明细变更后旧
    token 立即作废。指纹只存哈希，不缓存明文 Secret。

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: 十六进制 SHA-256 字符串。
    """
    raw = (
        f'{(company.wecom_corp_id or "").strip()}\n'
        f'{_role_secret(company, role)}'
    )
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _token_keys(company, role):
    """返回指定公司与角色的 token 缓存键、过期时间键和凭证指纹键.

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: ``(token 键, 过期时间键, 凭证指纹键)`` 三元组。
    """
    suffix = f'{company.id}.{role}'
    return (
        f'{TOKEN_CACHE_PREFIX}.{suffix}',
        f'{TOKEN_EXPIRY_PREFIX}.{suffix}',
        f'{TOKEN_FINGERPRINT_PREFIX}.{suffix}',
    )


def _store_token(company, role, token, expires_in):
    """把 token、过期时间与凭证指纹写入系统参数缓存.

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :param str token: access token。
    :param expires_in: 企业微信返回的有效秒数。
    :return: 无返回值。
    """
    token_key, expiry_key, fingerprint_key = _token_keys(company, role)
    params = company.env['ir.config_parameter'].sudo()
    params.set_param(token_key, token)
    params.set_param(expiry_key, str(time.time() + int(expires_in)))
    params.set_param(fingerprint_key, _credential_fingerprint(company, role))


def _clear_token(company, role):
    """删除指定公司与角色的 token 缓存.

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: 无返回值。
    """
    token_key, expiry_key, fingerprint_key = _token_keys(company, role)
    params = company.env['ir.config_parameter'].sudo()
    params.set_param(token_key, False)
    params.set_param(expiry_key, False)
    params.set_param(fingerprint_key, False)


def _proxies(company):
    """返回企业微信请求使用的 HTTP 代理配置.

    企业微信通讯录接口要求可信 IP，办公网络出口 IP 会变化时，通过固定
    出口代理把请求从可信 IP 发出。代理只作用于企业微信域名，不影响
    Odoo 其他出网请求（例如对象存储上传）。开关关闭时保留已填写的
    代理地址但不走代理，便于临时切回直连。

    :param company: 企业微信公司配置记录。
    :return: ``requests`` 的 proxies 字典；未启用代理或未填写地址时
        返回 None，交给 ``requests`` 按环境变量处理。
    """
    if not company.wecom_http_proxy_enabled:
        return None
    proxy_url = (company.wecom_http_proxy or '').strip()
    if not proxy_url:
        return None
    return {'http': proxy_url, 'https': proxy_url}


def _http(company, method, endpoint, params=None, body=None):
    """发起一次企业微信 HTTP 请求，网络错误与 5xx 各重试一次.

    4xx 是调用方参数或权限错误，重试只会放大问题，因此解析响应 JSON 的
    ``errcode`` 后立即抛出，不重试；响应不是 JSON 时只报 HTTP 状态码。
    异常信息只保留接口路径与状态码，不拼接请求 URL，避免 access token
    或 Secret 进入日志和界面。

    :param company: 企业微信公司配置记录，用于读取 HTTP 代理配置。
    :param str method: ``GET`` 或 ``POST``。
    :param str endpoint: 接口路径，例如 ``/cgi-bin/gettoken``。
    :param dict params: 查询参数。
    :param dict body: JSON 请求体，仅 POST 使用。
    :return: 解析后的 JSON 字典。
    :raises WecomApiError: 两次请求都失败、4xx 被拒绝或响应不是合法 JSON。
    """
    url = BASE_URL + endpoint
    proxies = _proxies(company)
    last_error = '网络请求失败'
    for _attempt in range(2):
        try:
            if method == 'POST':
                response = requests.post(
                    url, params=params, json=body, timeout=TIMEOUT,
                    proxies=proxies)
            else:
                response = requests.get(
                    url, params=params, timeout=TIMEOUT, proxies=proxies)
        except requests.RequestException:
            continue
        if response.status_code >= 500:
            last_error = f'HTTP 状态码 {response.status_code}'
            continue
        if response.status_code >= 400:
            raise _client_error(endpoint, response)
        try:
            return response.json()
        except ValueError as error:
            raise WecomApiError(
                endpoint, None, '响应不是合法 JSON') from error
    raise WecomApiError(endpoint, None, last_error)


def _client_error(endpoint, response):
    """把 4xx 响应转换为不重试的接口错误.

    企业微信在权限不足、参数错误时也返回 4xx，响应体可能带 ``errcode``
    和 ``errmsg``；能解析时保留企业微信错误码，解析不了时只报 HTTP 状态。

    :param str endpoint: 接口路径。
    :param response: ``requests`` 响应对象。
    :return: 待抛出的 ``WecomApiError`` 实例。
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get('errcode'):
        return WecomApiError(
            endpoint, payload['errcode'], payload.get('errmsg') or '')
    return WecomApiError(
        endpoint, response.status_code,
        f'HTTP 状态码 {response.status_code}')


def _fetch_token(company, role):
    """调用 ``gettoken`` 获取新 token 并写入缓存.

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: access token 字符串。
    :raises WecomApiError: 企业微信返回错误或响应缺少 token。
    """
    endpoint = '/cgi-bin/gettoken'
    data = _http(company, 'GET', endpoint, params={
        'corpid': (company.wecom_corp_id or '').strip(),
        'corpsecret': _role_secret(company, role),
    })
    if data.get('errcode', 0) != 0:
        raise WecomApiError(
            endpoint, data.get('errcode'), data.get('errmsg') or '')
    token = data.get('access_token')
    if not token:
        raise WecomApiError(endpoint, None, '响应缺少 access_token')
    _store_token(company, role, token, data.get('expires_in')
                 or TOKEN_DEFAULT_EXPIRES)
    return token


def gettoken(company, role):
    """返回指定公司与角色的 access token，必要时刷新缓存.

    缓存命中条件为 token 存在、距过期时间超过 5 分钟，且缓存的凭证指纹
    与当前 CorpID、对应角色 Secret 的指纹一致；缓存缺失、过期、指纹缺失
    或不一致时重新调用 ``gettoken`` 接口。

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :return: access token 字符串。
    :raises UserError: 该公司缺少对应场景的必填配置。
    :raises WecomApiError: 企业微信返回错误。
    """
    company.ensure_one()
    if role not in (ROLE_APP, ROLE_CONTACTS):
        raise ValueError(f'不支持的 token 角色: {role}')
    company._check_wecom_config(role=role)
    token_key, expiry_key, fingerprint_key = _token_keys(company, role)
    params = company.env['ir.config_parameter'].sudo()
    token = params.get_param(token_key)
    expires_at = params.get_param(expiry_key)
    fingerprint = params.get_param(fingerprint_key)
    if token and expires_at and fingerprint == _credential_fingerprint(
            company, role):
        try:
            expires_at_value = float(expires_at)
        except ValueError:
            expires_at_value = 0
        if expires_at_value - TOKEN_REFRESH_MARGIN > time.time():
            return token
    return _fetch_token(company, role)


def _request(company, role, method, endpoint, *,  # pylint: disable=too-many-arguments
             params=None, body=None):
    """带 token 调用企业微信接口并校验 errcode.

    收到 40014（token 无效）或 42001（token 过期）时清理对应角色缓存并
    重取一次；其他业务错误直接抛出，不重试。

    :param company: 企业微信公司配置记录。
    :param str role: ``app`` 或 ``contacts``。
    :param str method: ``GET`` 或 ``POST``。
    :param str endpoint: 接口路径。
    :param dict params: 查询参数。
    :param dict body: JSON 请求体。
    :return: 解析后的 JSON 字典。
    :raises WecomApiError: 企业微信返回非零 errcode。
    """
    query = dict(params or {})
    query['access_token'] = gettoken(company, role)
    data = _http(company, method, endpoint, params=query, body=body)
    errcode = data.get('errcode', 0)
    if errcode in TOKEN_INVALID_ERRCODES:
        _clear_token(company, role)
        query['access_token'] = gettoken(company, role)
        data = _http(company, method, endpoint, params=query, body=body)
        errcode = data.get('errcode', 0)
    if errcode != 0:
        raise WecomApiError(endpoint, errcode, data.get('errmsg') or '')
    return data


def department_list(company):
    """读取应用可见范围内的部门详情.

    使用应用 token 调用 ``GET /cgi-bin/department/list``。

    :param company: 企业微信公司配置记录。
    :return: 企业微信 ``department`` 列表。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    company._check_wecom_config(role=ROLE_APP)
    data = _request(company, ROLE_APP, 'GET', '/cgi-bin/department/list')
    return data.get('department') or []


def user_list(company, department_id):
    """读取指定部门的成员详情.

    使用应用 token 调用 ``GET /cgi-bin/user/list``。该接口不支持
    ``fetch_child``，调用方必须逐部门遍历。

    :param company: 企业微信公司配置记录。
    :param department_id: 企业微信部门 ID。
    :return: 企业微信 ``userlist`` 列表。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    company._check_wecom_config(role=ROLE_APP)
    data = _request(
        company, ROLE_APP, 'GET', '/cgi-bin/user/list',
        params={'department_id': department_id})
    return data.get('userlist') or []


def auth_getuserinfo(company, code):
    """用 OAuth2 授权 code 换取成员身份.

    使用应用 token 调用 ``GET /cgi-bin/auth/getuserinfo``；静默登录只能
    使用发起授权公司的应用 token，不能使用通讯录 token。

    :param company: 企业微信公司配置记录。
    :param str code: 企业微信回调带回的授权 code。
    :return: 企业微信响应字典，包含 ``userid`` 等身份字段。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    company._check_wecom_config(role=ROLE_APP)
    return _request(
        company, ROLE_APP, 'GET', '/cgi-bin/auth/getuserinfo',
        params={'code': code})


def department_simplelist(company, department_id):
    """读取指定部门的子部门 ID 清单.

    使用通讯录同步 token 调用 ``GET /cgi-bin/department/simplelist``，
    只返回部门 ID，不包含名称等详情。

    :param company: 企业微信公司配置记录。
    :param department_id: 父部门 ID。
    :return: 子部门 ID 整数列表。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    company._check_wecom_config(role=ROLE_CONTACTS)
    data = _request(
        company, ROLE_CONTACTS, 'GET', '/cgi-bin/department/simplelist',
        params={'id': department_id})
    return [item['id'] for item in data.get('department_id') or []]


def user_list_id(company, cursor=None, limit=10000):
    """读取一页通讯录成员 ID 与部门关系.

    使用通讯录同步 token 调用 ``POST /cgi-bin/user/list_id``；同一个人
    属于多个部门时会出现多条记录，调用方负责按 userid 去重。

    :param company: 企业微信公司配置记录。
    :param str cursor: 上一页返回的 ``next_cursor``；首页传 None 或空串。
    :param int limit: 每页数量。
    :return: ``{'dept_user': [...], 'next_cursor': str}``。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    company._check_wecom_config(role=ROLE_CONTACTS)
    data = _request(
        company, ROLE_CONTACTS, 'POST', '/cgi-bin/user/list_id',
        body={'cursor': cursor or '', 'limit': limit})
    return {
        'dept_user': data.get('dept_user') or [],
        'next_cursor': data.get('next_cursor') or '',
    }


def iter_user_ids(company, limit=10000):
    """按游标分页逐条产出通讯录成员记录.

    每次产出一条 ``{'userid': ..., 'department': [...]}``，直到
    ``next_cursor`` 为空。同一成员属于多个部门时会被重复产出；本函数
    不做去重，调用方负责按 ``userid`` 去重。

    :param company: 企业微信公司配置记录。
    :param int limit: 每页数量。
    :return: 成员记录生成器。
    :raises UserError: 公司配置不完整。
    :raises WecomApiError: 企业微信返回错误。
    """
    cursor = ''
    while True:
        page = user_list_id(company, cursor=cursor, limit=limit)
        yield from page['dept_user']
        cursor = page['next_cursor']
        if not cursor:
            break


def has_contacts_role(company):
    """返回该公司是否配置了通讯录同步 Secret.

    配置了通讯录同步 Secret 时走「双 Secret 模式」：``department/simplelist``
    与 ``user/list_id`` 能看到应用可见范围之外的部门与成员，请求数也少。
    未配置时走「应用模式」：只用应用 Secret 的 ``department/list`` 和
    ``user/list``，范围等于应用可见范围，企业微信后台通讯录因此可以保持
    可编辑。

    :param company: 企业微信公司配置记录。
    :return: 配置了通讯录同步 Secret 时返回 True，否则返回 False。
    """
    return bool(_role_secret(company, ROLE_CONTACTS))


def _to_int(value):
    """把企业微信返回的部门 ID 转为整数.

    :param value: 接口返回的 ID，可能是整数、字符串、空值。
    :return: 整数 ID；无法转换时返回 None。
    """
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def department_values(value):
    """把成员记录里的部门字段归一化为整数可迭代对象.

    ``user/list_id`` 的 ``dept_user[].department`` 是单个整数，
    ``user/list`` 的 ``department`` 是数组；两种形状都要兼容。

    :param value: 接口返回的部门字段。
    :return: 部门 ID 整数元组，非法值被丢弃。
    """
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = (value,)
    result = []
    for item in items:
        department_id = _to_int(item)
        if department_id is not None:
            result.append(department_id)
    return tuple(result)


def scope_department_ids(company, root_id):
    """返回同步范围内的企业微信部门 ID 集合.

    双 Secret 模式用 ``department/simplelist`` 一次取回整棵子树；应用模式
    用 ``department/list``，按 ``parentid`` 从根部门向下展开，根部门不在
    应用可见范围时报错，避免静默同步出一套空组织。

    :param company: 企业微信公司配置记录。
    :param root_id: 企业微信同步根部门 ID。
    :return: 部门 ID 整数集合，包含根部门自身。
    :raises UserError: 配置不完整、接口返回错误，或应用可见范围未覆盖根部门。
    """
    root_id = _to_int(root_id) or ROOT_DEPARTMENT_ID
    if has_contacts_role(company):
        department_ids = {
            department_id
            for department_id in (
                _to_int(item)
                for item in department_simplelist(company, root_id))
            if department_id is not None
        }
    else:
        children = _children_by_parent(department_list(company))
        department_ids = _subtree_ids(company, children, root_id)
    department_ids.add(root_id)
    department_ids.discard(0)
    return department_ids


def _children_by_parent(departments):
    """把 ``department/list`` 结果整理为父部门到子部门列表的映射.

    :param departments: ``department/list`` 返回的部门字典列表。
    :return: ``{父部门 ID: [子部门 ID, ...]}``。
    """
    children = {}
    for department in departments:
        department_id = _to_int(department.get('id'))
        if department_id is None:
            continue
        parent_id = _to_int(department.get('parentid'))
        children.setdefault(parent_id, []).append(department_id)
    return children


def _subtree_ids(company, children, root_id):
    """按父部门映射展开根部门子树.

    ``department/list`` 只返回应用可见范围内的部门，所以：根部门为 1 时
    直接以可见范围全部部门作为同步范围；配置了非 1 的根部门且它不在可见
    范围时无法安全推断范围，直接报错。

    :param company: 企业微信公司配置记录，用于翻译错误信息。
    :param dict children: ``_children_by_parent`` 的返回值。
    :param int root_id: 企业微信同步根部门 ID。
    :return: 部门 ID 整数集合。
    :raises UserError: 根部门不在应用可见范围内。
    """
    visible_ids = {
        department_id
        for department_ids in children.values()
        for department_id in department_ids
    }
    if root_id == ROOT_DEPARTMENT_ID:
        return set(visible_ids)
    if root_id not in visible_ids:
        raise UserError(company.env._(
            '企业微信同步根部门 %s 不在应用可见范围内，请先调整应用可见范围。',
            root_id))
    found = {root_id}
    pending = [root_id]
    while pending:
        current = pending.pop()
        for child_id in children.get(current, []):
            if child_id in found:
                continue
            found.add(child_id)
            pending.append(child_id)
    return found


def scope_members(company, scope_ids):
    """读取同步范围内的成员及其部门关系.

    双 Secret 模式用 ``user/list_id`` 游标拉全量再按范围过滤，详情留给应用
    ``user/list`` 补齐（返回值的第二项为 None）；应用模式直接逐部门
    ``user/list``，返回的成员记录本身就是详情，避免同一次同步重复调用接口。

    :param company: 企业微信公司配置记录。
    :param scope_ids: 同步范围内的企业微信部门 ID 集合。
    :return: ``(authoritative, details)`` 二元组。``authoritative`` 为
        ``{userid: {部门 ID, ...}}``，只含至少一个部门落在范围内的成员；
        ``details`` 在应用模式下为 ``{userid: 成员详情}``，双 Secret 模式下
        为 None。
    :raises UserError: 配置不完整或接口返回错误。
    """
    scope_ids = set(scope_ids)
    authoritative = {}
    details = None
    if has_contacts_role(company):
        for member in iter_user_ids(company):
            userid = (member.get('userid') or '').strip()
            if not userid:
                continue
            authoritative.setdefault(userid, set()).update(
                department_values(member.get('department')))
    else:
        details = {}
        for department_id in sorted(scope_ids):
            if department_id == ROOT_DEPARTMENT_ID:
                continue
            for member in user_list(company, department_id):
                userid = (member.get('userid') or '').strip()
                if not userid:
                    continue
                authoritative.setdefault(userid, set()).update(
                    department_values(member.get('department')))
                details.setdefault(userid, member)
    authoritative = {
        userid: departments
        for userid, departments in authoritative.items()
        if departments & scope_ids
    }
    if details is not None:
        details = {
            userid: details[userid]
            for userid in authoritative
            if userid in details
        }
    return authoritative, details


def _error_info(error, default_endpoint):
    """把异常整理为联通测试的第一条错误信息.

    :param error: ``WecomApiError`` 或 ``UserError``。
    :param str default_endpoint: 非接口异常时使用的接口路径。
    :return: 包含 ``endpoint``、``errcode``、``errmsg`` 的字典。
    """
    if isinstance(error, WecomApiError):
        return {
            'endpoint': error.endpoint,
            'errcode': error.errcode,
            'errmsg': error.errmsg,
        }
    return {
        'endpoint': default_endpoint,
        'errcode': None,
        'errmsg': str(error),
    }


def _app_user_count(company, departments):
    """统计应用侧可见成员数，成员按 userid 去重.

    :param company: 企业微信公司配置记录。
    :param departments: ``department_list`` 返回的部门列表。
    :return: 去重后的成员数。
    :raises UserError: 企业微信返回错误。
    """
    userids = set()
    for department in departments:
        for member in user_list(company, department['id']):
            userid = member.get('userid')
            if userid:
                userids.add(userid)
    return len(userids)


def _contacts_department_ids(company, root_id):
    """从同步根部门递归读取通讯录部门 ID，按部门 ID 去重.

    根部门自身计入集合，因为应用详情必须覆盖它才能绑定下级部门的父级。
    ``department/simplelist`` 只返回直接下级，因此逐层递归；循环保护用
    已见 ID 集合完成。

    :param company: 企业微信公司配置记录。
    :param root_id: 同步根部门 ID。
    :return: 部门 ID 集合。
    :raises UserError: 配置不完整或企业微信返回错误。
    """
    seen = {root_id}
    pending = [root_id]
    while pending:
        parent_id = pending.pop()
        for department_id in department_simplelist(company, parent_id):
            if department_id in seen:
                continue
            seen.add(department_id)
            pending.append(department_id)
    return seen


def _contacts_user_count(company):
    """统计通讯录成员数，按 userid 去重.

    :param company: 企业微信公司配置记录。
    :return: 去重后的成员数。
    :raises UserError: 配置不完整或企业微信返回错误。
    """
    userids = set()
    for member in iter_user_ids(company):
        userid = member.get('userid')
        if userid:
            userids.add(userid)
    return len(userids)


def test_connection(company):
    """执行只读连通测试，统计应用与通讯录两侧的可见数量.

    应用侧与通讯录侧分别校验配置、分别调用接口、分别捕获错误：任意一侧
    失败不影响另一侧，结果保留最先出现的错误。两侧都成功时比较通讯录
    部门 ID 与应用 ``department/list`` 返回的部门 ID，应用可见范围没有
    覆盖时在 ``first_error`` 中列出缺失部门。本函数不写部门、员工或用户
    等业务数据，也不抛未捕获异常。

    :param company: 企业微信公司配置记录。
    :return: 包含 ``app_department_count``、``app_user_count``、
        ``contacts_department_count``、``contacts_user_count``、
        ``contacts_mode``（``contacts`` 或 ``app``）和 ``first_error`` 的
        字典；全部成功时 ``first_error`` 为 False。
    """
    company.ensure_one()
    result = {
        'app_department_count': 0,
        'app_user_count': 0,
        'contacts_department_count': 0,
        'contacts_user_count': 0,
        'contacts_mode': (
            'contacts' if has_contacts_role(company) else 'app'),
        'first_error': False,
    }

    app_departments = []
    try:
        company._check_wecom_config(role=ROLE_APP)
        app_departments = department_list(company)
        result['app_department_count'] = len(app_departments)
        result['app_user_count'] = _app_user_count(company, app_departments)
    except UserError as error:
        result['first_error'] = _error_info(error, 'config')

    contacts_department_ids = set()
    if result['contacts_mode'] == 'app':
        # 应用模式下通讯录侧没有独立数据源，范围与数量与应用侧同源。
        result['contacts_department_count'] = result['app_department_count']
        result['contacts_user_count'] = result['app_user_count']
    else:
        try:
            root_id = company.wecom_sync_root_department_id or 1
            contacts_department_ids = _contacts_department_ids(
                company, root_id)
            result['contacts_department_count'] = len(contacts_department_ids)
            result['contacts_user_count'] = _contacts_user_count(company)
        except UserError as error:
            if not result['first_error']:
                result['first_error'] = _error_info(error, 'config')

    if not result['first_error'] and contacts_department_ids:
        app_department_ids = {
            department['id'] for department in app_departments
            if department.get('id') is not None
        }
        missing = sorted(contacts_department_ids - app_department_ids)
        if missing:
            result['first_error'] = {
                'endpoint': '/cgi-bin/department/list',
                'errcode': None,
                'errmsg': (
                    f'应用可见范围不足，缺少部门: '
                    f'{",".join(str(item) for item in missing)}'
                ),
            }
    return result

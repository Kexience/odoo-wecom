# -*- coding: utf-8 -*-
"""企业微信静默登录控制器.

``/wecom/login`` 生成企业微信 OAuth2 授权地址，``/wecom/oauth/callback``
用授权 code 换取成员 UserID 并建立 Odoo 会话。两条路由都使用
``auth='none'`` 且显式 ``readonly=False``：登录前没有 UID，且回调必须能
写会话、消费 state 和一次性令牌。

安全边界：``next`` 与 ``state`` 只保存在服务端会话；``next`` 只允许站内
绝对路径；一次性令牌只进会话、不进 URL 和日志；错误页只显示固定中文
提示，不暴露 Secret、access token 或企业微信原始响应。
"""

import logging
import secrets
import time
from urllib.parse import unquote, urlencode, urlsplit

from odoo import SUPERUSER_ID, http  # pylint: disable=no-name-in-module
from odoo.addons.web.controllers.utils import (  # pylint: disable=no-name-in-module,import-error
    _get_login_redirect_url,
)
from odoo.exceptions import AccessDenied, UserError
from odoo.http import request

from ..models.res_users import WECOM_OAUTH_TOKEN_SESSION_KEY
from ..services import wecom_api
from ..services import wecom_user_provisioning

_logger = logging.getLogger(__name__)

AUTHORIZE_URL = 'https://open.weixin.qq.com/connect/oauth2/authorize'
QR_LOGIN_URL = 'https://login.work.weixin.qq.com/wwlogin/sso/login'
QR_LOGIN_TYPE = 'CorpApp'
CALLBACK_PATH = '/wecom/oauth/callback'
STATE_SESSION_KEY = 'wecom_oauth_states'
STATE_TTL = 600
DEFAULT_NEXT = '/odoo'
ERROR_TEMPLATE = 'wecom_connector.wecom_login_error'
STATE_ERROR_MESSAGE = '登录请求已失效，请从企业微信重新进入。'
COMPANY_ERROR_MESSAGE = '未找到可用的企业微信登录配置，请联系管理员。'
CONFIG_ERROR_MESSAGE = '企业微信登录配置不完整，请联系管理员。'
ACCOUNT_ERROR_MESSAGE = '账号未开通、已停用或已退出，请从企业微信重新进入或联系管理员。'
AUTH_ERROR_MESSAGE = '暂时无法验证企业微信身份，请稍后重试。'
LOGIN_ERROR_MESSAGE = '登录验证失败，请从企业微信重新进入。'


def _render_error(message):
    """渲染不含敏感信息的登录错误页.

    :param str message: 面向用户的固定中文提示。
    :return: HTTP 403 响应。
    """
    response = request.render(ERROR_TEMPLATE, {'message': message})
    response.status_code = 403
    return response


def _safe_next(value):  # pylint: disable=too-many-return-statements
    """校验并返回仅限站内绝对路径的登录后跳转地址.

    拒绝带 scheme/netloc、``//`` 开头、含反斜杠或控制字符的地址；对原值
    以及最多两次 URL 解码后的值分别检查，覆盖 ``%5c``、``%255c`` 等编码
    反斜杠变体。非法或缺失时回退 ``/odoo``。

    :param value: 查询参数中的 ``next``。
    :return: 可安全重定向的站内路径。
    """
    if not isinstance(value, str) or not value:
        return DEFAULT_NEXT
    candidates = [value]
    decoded = value
    for _turn in range(2):
        decoded = unquote(decoded)
        candidates.append(decoded)
    for candidate in candidates:
        if not candidate.startswith('/'):
            return DEFAULT_NEXT
        if candidate.startswith('//'):
            return DEFAULT_NEXT
        if '\\' in candidate:
            return DEFAULT_NEXT
        if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
            return DEFAULT_NEXT
        parsed = urlsplit(candidate)
        if parsed.scheme or parsed.netloc:
            return DEFAULT_NEXT
    return value


def _company_log_value(company_id):
    """把 URL 中的公司参数转换为可安全写入单行日志的值.

    ``company_id`` 来自查询参数，可能包含换行等控制字符；直接写入日志
    会伪造日志行。能解析为整数时记录整数，否则统一记录固定占位符。

    :param company_id: 查询参数中的公司 ID，可为任意值。
    :return: 可解析时返回整数，否则返回字符串 ``invalid``。
    """
    try:
        return int(company_id)
    except (TypeError, ValueError):
        return 'invalid'


def _resolve_company(company_id):
    """解析登录目标公司.

    显式传入 ``company_id`` 时只接受已启用 SSO 的公司；未传入时只有
    恰好一家公司启用 SSO 才自动选择，0 家或多于 1 家都拒绝，避免在
    ``auth='none'`` 下依赖空的 ``request.env.company``。

    :param company_id: 查询参数中的公司 ID，可为空。
    :return: ``(公司记录, None)`` 或 ``(None, 错误原因)``。
    """
    companies = request.env['res.company'].sudo()
    if company_id:
        try:
            parsed_id = int(company_id)
        except (TypeError, ValueError):
            return None, '公司 ID 格式不正确'
        company = companies.browse(parsed_id).exists()
        if not company or not company.wecom_sso_enabled:
            return None, '公司不存在或未启用企业微信静默登录'
        return company, None
    enabled = companies.search([('wecom_sso_enabled', '=', True)])
    if len(enabled) == 1:
        return enabled, None
    if not enabled:
        return None, '没有公司启用企业微信静默登录'
    return None, '多家公司启用企业微信静默登录且未指定公司'


def _absolute_callback_url():
    """返回当前请求下的绝对回调地址.

    :return: 以当前站点根地址拼接 ``/wecom/oauth/callback`` 的绝对 URL。
    """
    return request.httprequest.url_root.rstrip('/') + CALLBACK_PATH


def _authorize_url(company, state):
    """构造企业微信网页授权地址.

    仅在企业微信客户端内可用：``snsapi_base`` 静默授权必须由企微内核
    发起，外部浏览器打开会提示“请在微信客户端中打开链接”。

    :param company: 已启用 SSO 的 ``res.company`` 记录。
    :param str state: 一次性随机 state。
    :return: 含 ``agentid`` 与 ``#wechat_redirect`` 的授权 URL。
    """
    query = urlencode({
        'appid': (company.wecom_corp_id or '').strip(),
        'redirect_uri': _absolute_callback_url(),
        'response_type': 'code',
        'scope': 'snsapi_base',
        'state': state,
        'agentid': company.wecom_agent_id,
    })
    return f'{AUTHORIZE_URL}?{query}#wechat_redirect'


def _is_wecom_client():
    """判断当前请求是否来自企业微信客户端.

    企业微信 PC 端与手机端打开网页时 User-Agent 都包含 ``wxwork``；
    普通浏览器（Chrome、Safari、微信内置浏览器）不含该标记。

    :return: 请求头 User-Agent 包含 ``wxwork`` 时为 True。
    """
    user_agent = request.httprequest.headers.get('User-Agent', '')
    return 'wxwork' in user_agent.lower()


def _qr_login_url(company, state):
    """构造企业微信扫码登录地址.

    浏览器打开 ``/wecom/login`` 时用它：页面在企业微信侧渲染二维码，
    成员用手机企业微信扫码后回调到同一个 ``/wecom/oauth/callback``。
    扫码登录同样要求可信域名包含当前站点域名。

    :param company: 已启用 SSO 的 ``res.company`` 记录。
    :param str state: 一次性随机 state。
    :return: ``login.work.weixin.qq.com`` 上的扫码登录 URL。
    """
    query = urlencode({
        'login_type': QR_LOGIN_TYPE,
        'appid': (company.wecom_corp_id or '').strip(),
        'agentid': company.wecom_agent_id,
        'redirect_uri': _absolute_callback_url(),
        'state': state,
    })
    return f'{QR_LOGIN_URL}?{query}'


def _store_state(session, state, company_id, next_path):
    """把 state 关联的公司与 ``next`` 写入服务端会话并清理过期项.

    :param session: 当前 HTTP 会话。
    :param str state: 新生成的 state。
    :param int company_id: 目标公司 ID。
    :param str next_path: 已校验的登录后路径。
    :return: 无返回值。
    """
    now = time.time()
    stored_states = session.get(STATE_SESSION_KEY)
    if not isinstance(stored_states, dict):
        stored_states = {}
    states = {}
    for key, value in stored_states.items():
        if not isinstance(value, dict):
            continue
        try:
            created_at = float(value.get('created_at'))
        except (TypeError, ValueError):
            continue
        if now - created_at <= STATE_TTL:
            states[key] = value
    states[state] = {
        'company_id': company_id,
        'next': next_path,
        'created_at': now,
    }
    session[STATE_SESSION_KEY] = states


def _consume_state(session, state):
    """取出并删除会话中的 state，校验存在性与有效期.

    无论校验是否通过都立即删除请求携带的 state，防止重放；不匹配的
    state 本来就不在会话中，删除无副作用。

    :param session: 当前 HTTP 会话。
    :param str state: 回调参数中的 state。
    :return: ``(记录, None)`` 或 ``(记录或 None, 失败原因)``。
    """
    stored_states = session.get(STATE_SESSION_KEY)
    states = dict(stored_states) if isinstance(stored_states, dict) else {}
    record = states.pop(state, None) if state else None
    session[STATE_SESSION_KEY] = states
    if not isinstance(record, dict):
        return None, 'state 不存在或已被使用'
    try:
        created_at = float(record.get('created_at'))
    except (TypeError, ValueError):
        return record, 'state 记录无效'
    if time.time() - created_at > STATE_TTL:
        return record, 'state 已过期'
    return record, None


def _find_user(company, userid):  # pylint: disable=too-many-return-statements
    """按企业微信 UserID 和公司范围查找可登录用户.

    查找包含归档用户；用户必须启用、属于内部用户，且在同公司存在启用
    的企业微信员工（``wecom_status == 1``）。未开通、停用、退出或外部
    用户都返回失败原因。

    :param company: 目标 ``res.company`` 记录。
    :param str userid: 企业微信服务端返回的 UserID。
    :return: ``(用户记录, None)`` 或 ``(None, 失败原因)``。
    """
    users = request.env['res.users'].sudo().with_context(
        active_test=False).search([
            ('wecom_userid', '=', userid),
            '|',
            ('company_id', '=', company.id),
            ('company_ids', 'in', [company.id]),
        ])
    if not users:
        return None, '未找到绑定该 UserID 的用户'
    if len(users) > 1:
        return None, '同一公司存在多个绑定该 UserID 的用户'
    user = users
    if not user.active:
        return None, '用户已停用'
    if not user._is_internal():
        return None, '用户不是内部用户'
    employees = request.env['hr.employee'].sudo().with_context(
        active_test=False).search([
            ('user_id', '=', user.id),
            ('company_id', '=', company.id),
        ])
    if not employees:
        return None, '用户没有对应员工'
    if not any(
            employee.active and employee.wecom_status == 1
            for employee in employees):
        return None, '员工已归档或企业微信状态不可用'
    return user, None


def _auto_create_user(company, userid):
    """按 SSO 自动建用户开关为已同步员工创建账号.

    只在开关开启、存在已激活且已同步、状态为 1、尚未绑定用户的员工时
    复用人员同步的开通逻辑；只授予普通内部权限，不绕过公司范围。

    :param company: 目标 ``res.company`` 记录。
    :param str userid: 企业微信服务端返回的 UserID。
    :return: ``(用户记录, None)`` 或 ``(None, 失败原因)``。
    :raises UserError: 建号时 Odoo 业务校验失败，调用方负责回滚。
    """
    employee = request.env['hr.employee'].sudo().with_context(
        active_test=False).search([
            ('company_id', '=', company.id),
            ('wecom_userid', '=', userid),
            ('active', '=', True),
            ('wecom_is_synced', '=', True),
            ('wecom_status', '=', 1),
            ('user_id', '=', False),
        ], limit=1)
    if not employee:
        return None, '没有可自动开通的已同步员工'
    # auth='none' 的 request.env 没有登录用户，建号会触发依赖 env.user 的
    # 默认值（例如头像附件权限校验），因此临时把请求环境切到超级用户；
    # 事务刷新也使用这个默认环境，避免在空用户环境下计算字段权限。
    request.update_env(user=SUPERUSER_ID)
    company = company.with_env(request.env)
    employee = employee.with_env(request.env)
    user, reason = wecom_user_provisioning.provision_user(company, employee)
    if not user:
        return None, reason
    return user, None


def _issue_one_time_token(session, user, company):
    """生成一次性登录令牌并只写入服务端会话.

    :param session: 当前 HTTP 会话。
    :param user: 待登录的 ``res.users`` 记录。
    :param company: 目标 ``res.company`` 记录。
    :return: 一次性令牌字符串。
    """
    token = secrets.token_urlsafe(32)
    session[WECOM_OAUTH_TOKEN_SESSION_KEY] = {
        'token': token,
        'uid': user.id,
        'login': user.login,
        'company_id': company.id,
        'created_at': time.time(),
    }
    return token


class WecomLoginController(http.Controller):
    """企业微信静默登录入口与回调."""

    @http.route('/wecom/login', type='http', auth='none', methods=['GET'],
                readonly=False, save_session=True)
    def wecom_login(self, next=None, company_id=None, **_kwargs):  # pylint: disable=redefined-builtin
        """跳转到企业微信授权页，或在已登录时直接回到 ``next``.

        按 User-Agent 分流：企业微信客户端内用 ``snsapi_base`` 静默授权，
        普通浏览器转到企业微信扫码登录页；两条路径的 state 与回调完全一致。

        :param next: 登录成功后的站内路径；非法值回退 ``/odoo``。
        :param company_id: 可选目标公司 ID。
        :return: 授权页/扫码页重定向或错误页。
        """
        if request.session.uid:
            return request.redirect(_safe_next(next), 303, local=True)
        company, error = _resolve_company(company_id)
        if not company:
            _logger.warning(
                '企业微信静默登录公司解析失败，公司参数：%s，原因：%s',
                _company_log_value(company_id), error)
            return _render_error(COMPANY_ERROR_MESSAGE)
        try:
            company._check_wecom_config(role='app')
        except UserError as error:
            _logger.warning(
                '企业微信静默登录配置不完整，公司 ID：%s，原因：%s',
                company.id, error)
            return _render_error(CONFIG_ERROR_MESSAGE)
        state = secrets.token_hex(16)
        _store_state(request.session, state, company.id, _safe_next(next))
        if _is_wecom_client():
            return request.redirect(
                _authorize_url(company, state), 303, local=False)
        return request.redirect(_qr_login_url(company, state), 303, local=False)

    @http.route(CALLBACK_PATH, type='http', auth='none', methods=['GET'],
                readonly=False, save_session=True)
    def wecom_callback(self, code=None, state=None, **_kwargs):  # pylint: disable=too-many-branches,too-many-return-statements
        """校验 state、换取企业微信 UserID 并建立 Odoo 会话.

        :param code: 企业微信授权 code。
        :param state: ``/wecom/login`` 写入会话的一次性 state。
        :return: 登录后重定向、MFA 入口重定向或错误页。
        """
        record, reason = _consume_state(request.session, state)
        if reason:
            _logger.warning(
                '企业微信静默登录 state 校验失败，公司 ID：%s，原因：%s',
                (record or {}).get('company_id'), reason)
            return _render_error(STATE_ERROR_MESSAGE)
        company = request.env['res.company'].sudo().browse(
            record.get('company_id')).exists()
        if not company or not company.wecom_sso_enabled:
            _logger.warning(
                '企业微信静默登录目标公司不可用，公司 ID：%s',
                record.get('company_id'))
            return _render_error(COMPANY_ERROR_MESSAGE)
        try:
            company._check_wecom_config(role='app')
        except UserError as error:
            _logger.warning(
                '企业微信静默登录配置不完整，公司 ID：%s，原因：%s',
                company.id, error)
            return _render_error(CONFIG_ERROR_MESSAGE)
        if not code:
            _logger.warning(
                '企业微信静默登录缺少 code，公司 ID：%s', company.id)
            return _render_error(AUTH_ERROR_MESSAGE)
        try:
            identity = wecom_api.auth_getuserinfo(company, code)
        except UserError as error:
            _logger.warning(
                '企业微信静默登录换取身份失败，公司 ID：%s，接口：%s，'
                'errcode：%s',
                company.id, '/cgi-bin/auth/getuserinfo',
                getattr(error, 'errcode', None))
            return _render_error(AUTH_ERROR_MESSAGE)
        userid = str(identity.get('userid') or '').strip()
        if not userid:
            _logger.warning(
                '企业微信静默登录响应缺少 UserID，公司 ID：%s', company.id)
            return _render_error(AUTH_ERROR_MESSAGE)
        user, reason = _find_user(company, userid)
        if not user and company.wecom_sso_auto_create_users:
            try:
                with request.env.cr.savepoint():
                    user, reason = _auto_create_user(company, userid)
            except UserError as error:
                _logger.warning(
                    '企业微信静默登录自动建号失败，公司 ID：%s，原因：%s',
                    company.id, error)
                return _render_error(ACCOUNT_ERROR_MESSAGE)
            if user:
                user, reason = _find_user(company, userid)
        if not user:
            _logger.warning(
                '企业微信静默登录账号不可用，公司 ID：%s，原因：%s',
                company.id, reason)
            return _render_error(ACCOUNT_ERROR_MESSAGE)
        next_path = _safe_next(record.get('next'))
        token = _issue_one_time_token(request.session, user, company)
        try:
            auth_info = request.session.authenticate(request.env, {
                'type': 'wecom_oauth',
                'login': user.login,
                'token': token,
            })
        except AccessDenied:
            _logger.warning(
                '企业微信静默登录凭证校验失败，公司 ID：%s，用户 ID：%s',
                company.id, user.id)
            return _render_error(LOGIN_ERROR_MESSAGE)
        if not request.session.uid:
            if auth_info.get('uid'):
                return request.redirect(
                    _get_login_redirect_url(auth_info['uid'], next_path), 303)
            _logger.warning(
                '企业微信静默登录未建立会话，公司 ID：%s，用户 ID：%s',
                company.id, user.id)
            return _render_error(LOGIN_ERROR_MESSAGE)
        return request.redirect(next_path, 303, local=True)

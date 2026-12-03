================
WeCom Connector
================

企业微信（WeCom）与 Odoo 19 的连接模块。

本模块当前范围
==============

目前实现公司级配置、设置页、只读 API 客户端与部门同步：

- 在 ``res.company`` 增加企业微信 CorpID、应用 AgentID、应用 Secret、
  通讯录同步 Secret、同步根部门 ID、创建用户开关、SSO 开关、
  SSO 自动建用户开关和工号属性名；
- 提供公司级校验方法 ``_check_wecom_config(require_sso=False, role=None)``，
  可按应用或通讯录角色分别检查必填配置，不访问网络；
- 在「设置 → 通用设置 → 企业微信」按公司维护上述配置，并提供仅系统管理员
  可见、可用的「测试连接」按钮；
- ``services/wecom_api.py`` 提供应用与通讯录两类 access token 缓存，以及
  部门、成员、OAuth 身份的只读接口调用和 ``test_connection(company)``
  只读联通测试；该测试不写部门、员工或用户数据；
- 在 ``hr.department`` 增加企业微信部门 ID、父 ID、排序与同步标记，由
  ``services/wecom_department_sync.py`` 按公司同步部门树；设置页提供仅
  系统管理员可见、可用的「同步部门」向导。

尚未实现
========

- 人员同步、用户开通与手工绑定；
- ``/wecom/login``、``/wecom/oauth/callback`` 静默登录；
- 定时任务、同步日志。

安装
====

1. 把包含本模块的目录加入 ``odoo.conf`` 的 ``addons_path``，例如在开发环境
   追加 ``/path/to/odoo-wecom``；
2. 首次安装：

   .. code-block:: bash

      python odoo/odoo-bin -c odoo.conf -d <数据库> -i wecom_connector --stop-after-init

3. 后续升级：

   .. code-block:: bash

      python odoo/odoo-bin -c odoo.conf -d <数据库> -u wecom_connector --stop-after-init

配置字段
========

在「设置 → 通用设置 → 企业微信」中按公司填写：

- ``wecom_corp_id``：企业微信 CorpID，默认空；
- ``wecom_agent_id``：自建应用 AgentID，默认 0；
- ``wecom_app_secret``：应用 Secret，默认空，仅系统管理员可见；
- ``wecom_contacts_secret``：通讯录同步 Secret，默认空，仅系统管理员可见；
- ``wecom_sync_root_department_id``：同步根部门 ID，默认 1（企业微信根部门）；
- ``wecom_create_users``：人员同步时为已激活员工创建 Odoo 用户，默认关闭；
- ``wecom_sso_enabled``：启用企业微信静默登录，默认关闭；
- ``wecom_sso_auto_create_users``：首次静默登录时自动创建 Odoo 用户，默认关闭；
- ``wecom_job_number_attr``：扩展属性中的工号属性名，默认 ``工号``。

API 客户端
==========

``services/wecom_api.py`` 使用 ``requests`` 调用企业微信，超时 10 秒：

- ``gettoken(company, role)``：``role`` 为 ``app`` 或 ``contacts``；
- ``department_list(company)``、``user_list(company, department_id)``：
  应用 token；
- ``auth_getuserinfo(company, code)``：应用 token，供静默登录使用；
- ``department_simplelist(company, department_id)``、
  ``user_list_id(company, cursor=None, limit=10000)``、
  ``iter_user_ids(company, limit=10000)``：通讯录同步 token；
- ``test_connection(company)``：只读联通测试，返回
  ``app_department_count``、``app_user_count``、
  ``contacts_department_count``、``contacts_user_count`` 和
  ``first_error``；通讯录部门数从同步根部门递归统计，成员按 ``userid``
  去重；应用侧与通讯录侧分别执行、分别记录错误，并检查应用可见范围是否
  覆盖通讯录部门。

access token 按公司与角色缓存在 ``ir.config_parameter``：
``wecom_connector.access_token.<company_id>.<role>`` 保存 token，
``wecom_connector.access_token_expiry.<company_id>.<role>`` 保存过期时间，
``wecom_connector.access_token_fingerprint.<company_id>.<role>`` 保存
CorpID 与对应 Secret 的 SHA-256 指纹，凭证明细变更后旧 token 自动失效；
提前 5 分钟刷新。网络错误与 5xx 各重试一次；4xx 解析 JSON ``errcode``
后立即失败、不重试；40014/42001 清理对应角色缓存后重取一次。

部门同步
========

部门同步按公司执行，入口为系统管理员在「设置 → 通用设置 → 企业微信」
点击「同步部门」：

- 通讯录 ``department/simplelist`` 以 ``wecom_sync_root_department_id``
  （默认 1）建立部门 ID 清单；企业微信该接口的 ``id`` 参数本身返回子树，
  因此只调用一次；
- 应用 ``department/list`` 读取名称、父部门和排序；清单内每个待写入部门
  都必须在详情中，否则在写库前整次失败；
- 企业微信根部门 1 不创建；非 1 的同步根部门会正常创建，其子部门保持层级；
- 按 ``(company_id, wecom_department_id)`` upsert，归档记录会被反归档；
  先写入名称、排序和同步标记，全部写入后再绑定 ``parent_id``；
- 本次清单缺失且 ``wecom_is_synced=True`` 的部门归档，不物理删除；手工
  创建或未同步的部门不会被归档；
- 每家公司使用 ``with_company`` 并显式写 ``company_id``，多公司数据隔离；
  接口失败或覆盖校验失败时整次回滚。

校验规则
========

``_check_wecom_config()`` 在公司缺少 CorpID、AgentID、应用 Secret 或
通讯录同步 Secret 时抛出 ``UserError``，消息列出缺失字段；
``_check_wecom_config(require_sso=True)`` 用于静默登录，只要求 CorpID、
AgentID 和应用 Secret；``_check_wecom_config(role='app')`` 只要求应用接口
所需字段，``_check_wecom_config(role='contacts')`` 只要求 CorpID 和通讯录
同步 Secret。

安全
====

应用 Secret 与通讯录同步 Secret 的字段权限限定为 ``base.group_system``，
普通内部用户不可见、不可写；设置页的企业微信配置同样只对系统管理员显示。
Secret 以明文保存在 ``res.company``，本模块不提供数据库加密。

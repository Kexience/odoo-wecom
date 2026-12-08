================
WeCom Connector
================

企业微信（WeCom）与 Odoo 19 的连接模块。

本模块当前范围
==============

目前实现公司级配置、设置页、只读 API 客户端、部门同步、人员同步、
用户开通与手工绑定、同步日志和默认停用的每日 cron：

- 在 ``res.company`` 增加企业微信 CorpID、应用 AgentID、应用 Secret、
  通讯录同步 Secret、同步根部门 ID、创建用户开关、SSO 开关、
  自动免登录开关、SSO 自动建用户开关和工号属性名；
- 提供公司级校验方法 ``_check_wecom_config(require_sso=False, role=None)``，
  可按应用或通讯录角色分别检查必填配置，不访问网络；
- 在「设置 → 通用设置 → 企业微信」按公司维护上述配置，并提供仅系统管理员
  可见、可用的「测试连接」按钮；
- ``services/wecom_api.py`` 提供应用与通讯录两类 access token 缓存，以及
  部门、成员、OAuth 身份的只读接口调用和 ``test_connection(company)``
  只读联通测试；该测试不写部门、员工或用户数据；
- 在 ``hr.department`` 增加企业微信部门 ID、父 ID、排序与同步标记，由
  ``services/wecom_department_sync.py`` 按公司同步部门树；设置页提供仅
  系统管理员可见、可用的「同步部门」向导；
- 在 ``hr.employee`` 增加企业微信 UserID、状态、所属部门、工号与同步
  标记，在 ``res.users`` 增加企业微信 UserID 与同步停用标记；人员同步由
  ``services/wecom_employee_sync.py`` 按公司 upsert，退出或清单缺失时
  归档员工并停用用户；
- ``services/wecom_user_provisioning.py`` 可为符合条件且没有账号的员工
  创建普通内部用户；用户表单提供仅系统管理员可见的企业微信 UserID 和
  「绑定企业微信」向导，用于绑定已有用户；
- 新增 ``wecom.sync.log`` 记录定时同步结果，``data/ir_cron.xml`` 提供
  每日一次、默认停用的人员同步 cron；
- 提供 ``/wecom/login``、``/wecom/oauth/callback`` 静默登录、SSO 首次
  登录自动建用户，以及 ``res.users._check_credentials`` 的一次性
  ``wecom_oauth`` 凭证分支；MFA 仍按 Odoo 策略生效。

尚未实现
========

- 真实企业微信凭证、可信 IP、可信域名与网页授权域名的部署侧联调
  （tasks 7.3）；
- 按 OpenSpec 流程归档本次 change（tasks 7.4）。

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
- ``wecom_sso_auto_login``：企业微信客户端内打开 ``/odoo/...`` 时自动免登录，
  默认关闭；关闭后仍可通过 Odoo 登录页的企业微信入口登录；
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

人员同步
========

人员同步按公司执行，入口为系统管理员在「设置 → 通用设置 → 企业微信」
点击「同步人员」，或由默认停用的每日 cron 触发：

- 通讯录 ``user/list_id`` 游标拉取全量 UserID/部门关系，按 UserID 去重并
  只保留任一部门落在 ``wecom_sync_root_department_id`` 子树内的成员；
- 应用 ``user/list`` 逐部门读取详情并按 UserID 去重；权威清单中每个成员
  都必须有详情且姓名非空，否则在写库前整次失败；
- 同步范围内非 1 的部门必须已由部门同步建立，否则提示先同步部门；根部门
  1 不创建为 Odoo 部门；
- 按 ``(company_id, wecom_userid)`` upsert，归档记录也参与匹配；员工映射
  姓名、手机、工作邮箱（优先 ``biz_mail``，回退 ``email``）、性别、职位、
  主部门、所属部门多对多和 ``wecom_status``；
- 手机、邮箱、性别、职位只在企业微信返回对应键时写入；键缺失时保留
  Odoo 原值，接口返回空值时清空为 ``False``，不写占位字符串；工号只在
  扩展属性返回非空值时写入，返回空值或属性缺失时保留 Odoo 原值；
- 工号写入 ``wecom_employee_no``，**绝不写 ``hr.employee.barcode``**：
  Odoo 19 的条码全局唯一且限制为 1~18 个 ASCII 可见字符，企业微信工号
  可能不满足，写入会导致整次同步回滚；
- 状态 5 或权威清单缺失时归档员工；员工有用户且用户启用时停用用户并写
  ``wecom_sync_deactivated=True``；重新出现时反归档员工，仅反激活由同步
  停用的用户，管理员手工停用的账号保持停用；
- 状态 2/4 保留员工启用并记录状态，供后续 SSO 拒绝；
- 写库（含可选用户开通）包在一个保存点内，接口与校验全部在写库前完成，
  失败整次回滚；每家公司使用 ``with_company`` 并显式写 ``company_id``。

用户开通与手工绑定
==================

``company.wecom_create_users`` 默认关闭。启用后，人员同步会为“已激活、
已同步、active、``wecom_status=1``、没有 ``user_id``”的员工创建普通内部
用户：

- ``login`` 与 ``wecom_userid`` 都使用企业微信 UserID；
- 只授予 ``base.group_user``，不加入 ``base.group_system``、
  ``hr.group_hr_manager`` 等管理组，也不创建 portal 用户；
- 使用 ``secrets`` 生成随机不可用密码，随后写 ``employee.user_id``；
- 同公司已有绑定该 UserID 的用户或登录名冲突时跳过，不覆盖现有账号，也
  不中断整次同步。

已有用户可在用户表单「访问权限」页点击「绑定企业微信」打开向导，填写
企业微信 UserID 后绑定。绑定只允许系统管理员执行，校验用户属于所选公司、
同一公司内该 UserID 未绑定其他用户、目标用户没有其他非空 UserID；员工
绑定由人员同步或用户开通负责，不要求手工绑定时同时绑定员工。

静默登录（SSO）
===============

企业微信内打开 Odoo 的入口为::

    http://<odoo-host>/wecom/login?next=/odoo&company_id=<公司 ID>

同一个入口按 User-Agent 自动分流，不需要两套地址：

- 企业微信客户端内直接打开 ``/odoo/...`` 后台链接时，若公司开启「企业微信内
  自动免登录」，未登录请求自动重定向到 ``/wecom/login?next=...``，不必先
  经过登录页；关闭时保持 Odoo 原有登录跳转，用户可在登录页点击
  「企业微信登录」进入静默授权；普通浏览器、已登录用户和非 HTML 请求保持
  原行为；
- 企业微信客户端内打开（UA 含 ``wxwork``）跳转 ``snsapi_base`` 静默授权，
  不出现授权确认页，直接进入 Odoo；
- 普通浏览器打开（Chrome、Edge、微信内置浏览器等）跳转企业微信扫码登录
  页 ``login.work.weixin.qq.com/wwlogin/sso/login``，手机企业微信扫码后
  回调到同一个 ``/wecom/oauth/callback``；
- 扫码登录与静默授权共用 ``state``、回调、身份映射、MFA 与错误页；扫码
  登录同样要求可信域名已包含当前站点域名；
- 启用 SSO 且 CorpID、AgentID、应用 Secret 齐全时，Odoo 登录页
  ``/web/login`` 会在第三方登录按钮列表里多出「企业微信登录」（带企业微信
  图标，样式与 Passkey 等一致），并把站内 ``redirect`` 带进入口。

- ``wecom_sso_enabled`` 默认关闭，按公司开启；``wecom_sso_auto_login`` 默认
  关闭，开启后自动跳转静默登录；``wecom_sso_auto_create_users`` 默认关闭，
  开启后只对“已同步、``wecom_status=1``、无 ``user_id``”的员工建普通内部
  用户，绝不授予管理员或人事管理组；
- ``next`` 只接受站内绝对路径并保存在服务端会话，非法值回退 ``/odoo``；
- ``company_id`` 可选；不传时只有恰好一家公司启用 SSO 才自动选择，0 家
  或多于一家都返回 403；
- 入口校验 CorpID、AgentID 与应用 Secret 后生成一次性 ``state``，企业微信
  客户端内跳转网页授权、浏览器跳转扫码登录；回调只信任服务端
  ``auth/getuserinfo`` 返回的 UserID，不接受查询参数中的身份；
- 登录要求 ``res.users.wecom_userid`` 已绑定、用户启用且为内部用户、同公司
  存在启用且 ``wecom_status=1`` 的员工；未开通、停用、退出或跨公司都返回
  403 和固定中文提示，不建立会话；
- ``state`` 10 分钟过期且一次性，失败、过期、重放、跨公司都只记录不含
  code/token 的安全日志；
- MFA 未完成时不会直接进入 ``next``，而是跳转 Odoo 二次验证页面；免密
  登录不绕过 MFA、登录冷却或用户启用状态。

企业微信后台配置
----------------

1. 在「我的企业」记录 CorpID，填入 ``wecom_corp_id``；
2. 在「应用管理 → 自建」创建应用，记录 AgentID 填入 ``wecom_agent_id``；
   应用 Secret 填入 ``wecom_app_secret``，用于读取应用可见范围内的部门
   与成员详情，以及静默登录时用 code 换取成员身份；
3. 在应用的「可见范围」中选中需要同步的部门（按部门选，不要按人选，
   并勾选「包含子部门」）；应用模式下的同步范围就等于应用可见范围；
4. 在应用的「企业可信 IP」填出口 IP；与服务端出口不一致时接口返回
   ``errcode 60020``。走双 Secret 模式时，「管理工具 → 通讯录同步 →
   企业可信 IP」还要填同一个 IP；
5. 可选：在「管理工具 → 通讯录同步」获取 Secret 填入
   ``wecom_contacts_secret``，见下方「同步模式」；
6. 在应用的「网页授权及 JS-SDK」中填写可信域名（与 Odoo 同域，例如
   ``odoo.example.com``），完成域名所有权校验，并确保回调
   ``/wecom/oauth/callback`` 在该域名下可访问；
7. 反向代理部署时确认外部访问协议为 HTTPS 且 ``url_root`` 与可信域名
   一致，否则授权 ``redirect_uri`` 校验失败；

同步模式
--------

模块支持两种取数方式，按「通讯录同步 Secret」是否填写自动选择：

- 双 Secret 模式（填了 Secret）：``department/simplelist`` 与
  ``user/list_id`` 读取全量部门 ID 和成员 UserID，能看到应用可见范围之外
  的组织，请求数少（``user/list_id`` 一次最多 1 万人）。代价是企业微信
  「管理工具 → 通讯录同步 → API 接口同步」必须开启，后台通讯录因此变成
  只读（提示「正通过API管理通讯录，无法编辑」）。
- 应用模式（Secret 留空）：只用应用 Secret 的 ``department/list`` 与
  逐部门 ``user/list``。范围等于应用可见范围，只能遍历可见范围内的部门；
  传可见范围外的部门 ID 会返回 ``errcode 60011``。好处是不需要开启
  「API 接口同步」，后台通讯录保持可编辑。

切换只需改配置，不改代码：上线后组织变大、觉得请求数太多时，填入通讯录
Secret 即切到双 Secret 模式；想恢复后台可编辑则清空它。

固定出口 IP（可选）
--------------------

企业微信通讯录相关接口（``department/list``、``user/list``、
``department/simplelist``、``user/list_id``）只允许「企业可信 IP」调用，
出口 IP 变化时返回 ``errcode 60020``。若 Odoo 部署在出口 IP 会变的网络
（例如动态拨号宽带）后面，可在「设置 → 企业微信 → 固定出口代理」填写一个
固定出口的 HTTP 代理，例如 ``http://用户名:密码@代理主机:3128``：

- 代理只作用于企业微信接口，不影响对象存储等其他出网请求；
- 「启用固定出口代理」开关控制是否生效：代理地址可以一直保留，取消勾选
  即直连，不需要删除配置；
- 企业微信后台「自建应用 → 企业可信 IP」与「管理工具 → 通讯录同步 →
  企业可信 IP」都要填该代理的出口 IP；
- 开关关闭且未填写地址时直连，行为由 ``requests`` 按环境变量决定；
- 静默登录用的 ``auth/getuserinfo`` 不要求可信 IP，通讯录接口因 60020
  失败时 SSO 仍可用，不阻塞员工登录。

同步日志与定时任务
==================

「企业微信」菜单（仅系统管理员可见）提供「同步部门」「同步人员」和
「同步日志」入口；同步动作也保留在「设置 → 通用设置 → 企业微信」页。

``wecom.sync.log`` 记录定时同步的公司、开始/结束时间、结果、新增/更新/
归档/开通/跳过数量和错误摘要；列表与搜索视图不展示 Secret 或 access
token。``data/ir_cron.xml`` 的每日人员同步 cron
（``wecom_connector.ir_cron_wecom_sync_employees``）默认停用，可在
「设置 → 技术 → 自动化 → 定时操作」中启用；启用后每家公司独立保存点
执行，单公司失败只回滚该公司并继续后续公司，失败日志在业务回滚后单独
写入。错误摘要由 ``res.company._wecom_error_summary(error)`` 统一生成，
截断到 500 字符并剔除 Secret、access token 与 corpsecret，cron 和手动
同步向导共用同一规则。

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
普通内部用户不可见、不可写；设置页的企业微信配置同样只对系统管理员显示，
同步日志与菜单也只对系统管理员开放。Secret 以明文保存在 ``res.company``，
本模块不提供数据库加密。

部署限制
========

- 客户端内仅用 ``snsapi_base`` 静默登录，不弹出授权页，也不获取头像或
  昵称；浏览器用扫码登录，扫码后同样只拿身份，不获取资料；
- MFA 仍按 Odoo 策略生效：静默登录只替代密码，不绕过二次验证、登录冷却
  或用户启用状态；
- 新部署可能同步不到手机、邮箱或性别：只有企业微信接口返回对应键时才
  写入，键缺失时保留 Odoo 原值，接口返回空值才清空；
- v1 只做单向同步：不向企业微信写数据、不发消息、不处理企业微信事件回调
  （消息与通讯录变更通知）；
- 多库部署必须配置 ``dbfilter`` 或使用单库；``auth='none'`` 的模块路由
  不在选库流程内，浏览器未选择数据库时登录入口可能返回 404；
- 本模块依赖 ``hr`` 与 ``web``，不新增 Python 依赖，也不修改 ``odoo.conf``。

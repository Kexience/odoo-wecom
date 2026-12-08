# WeCom Connector

企业微信（WeCom）与 Odoo 19 的连接模块。本仓库当前包含一个模块，源码位于 [`wecom_connector/`](wecom_connector/)。

- 技术名：`wecom_connector`
- 版本：`19.0.1.0.0`
- 依赖：`hr`、`web`
- 作者：lusheng

完整的实现说明、接口细节和边界条件见 [wecom_connector/README.rst](wecom_connector/README.rst)。

## 功能范围

- **公司级配置**：在 `res.company` 上维护 CorpID、AgentID、应用 Secret、通讯录同步 Secret、同步根部门、用户开通与 SSO 开关、工号属性名。
- **设置页**：「设置 → 通用设置 → 企业微信」按公司维护配置，并提供仅系统管理员可用的「测试连接」。
- **只读 API 客户端**：`services/wecom_api.py` 封装应用与通讯录两类 token、部门/成员/OAuth 身份查询和只读联通测试。
- **部门同步**：按公司同步企业微信部门树到 `hr.department`，缺失部门归档而不物理删除。
- **人员同步**：按公司 upsert `hr.employee`，同步姓名、手机、邮箱、性别、职位、部门、工号与状态；退出或清单缺失时归档员工并停用用户。
- **用户开通与绑定**：可为符合条件的员工创建普通内部用户；已有用户可在用户表单通过「绑定企业微信」向导绑定 UserID。
- **静默登录 / 扫码登录**：`/wecom/login` 按 User-Agent 自动分流，客户端内静默授权，普通浏览器扫码登录；MFA 仍按 Odoo 策略生效。
- **同步日志与 cron**：`wecom.sync.log` 记录每次同步结果；每日人员同步 cron 默认停用。
- **固定出口代理**：可选，仅作用于企业微信接口，用于出口 IP 不固定的部署。

## 安装

把模块所在仓库根目录加入 `odoo.conf` 的 `addons_path`：

```ini
addons_path = ...,/path/to/odoo-wecom
```

首次安装：

```bash
python odoo/odoo-bin -c odoo.conf -d <数据库> -i wecom_connector --stop-after-init
```

升级：

```bash
python odoo/odoo-bin -c odoo.conf -d <数据库> -u wecom_connector --stop-after-init
```

## 配置

在「设置 → 通用设置 → 企业微信」中按公司填写：

| 字段 | 说明 | 默认 |
|---|---|---|
| `wecom_corp_id` | 企业微信 CorpID | 空 |
| `wecom_agent_id` | 自建应用 AgentID | 0 |
| `wecom_app_secret` | 应用 Secret，仅系统管理员可见 | 空 |
| `wecom_contacts_secret` | 通讯录同步 Secret，仅系统管理员可见 | 空 |
| `wecom_sync_root_department_id` | 同步根部门 ID | 1 |
| `wecom_create_users` | 同步时为已激活员工创建 Odoo 用户 | 关闭 |
| `wecom_sso_enabled` | 启用企业微信登录 | 关闭 |
| `wecom_sso_auto_create_users` | 首次登录自动创建用户 | 关闭 |
| `wecom_job_number_attr` | 扩展属性中的工号属性名 | `工号` |

配置校验入口：`res.company._check_wecom_config(require_sso=False, role=None)`，只校验字段、不访问网络。

## 企业微信后台

1. 「我的企业」记录 CorpID。
2. 「应用管理 → 自建」创建应用，记录 AgentID 和应用 Secret。
3. 应用「可见范围」按部门选择并勾选「包含子部门」；应用模式下同步范围就是可见范围。
4. 应用「企业可信 IP」填写服务端出口 IP；不一致会返回 `errcode 60020`。
5. 需要全量同步时，在「管理工具 → 通讯录同步」获取 Secret 填入 `wecom_contacts_secret`，同时给通讯录同步配置可信 IP。
6. 应用「网页授权及 JS-SDK」填写与 Odoo 同域的可信域名，并完成域名校验；确认 `/wecom/oauth/callback` 可访问。
7. 反向代理部署使用 HTTPS，且 `url_root` 与可信域名一致。

## 同步模式

| 模式 | 条件 | 取数接口 | 特点 |
|---|---|---|---|
| 应用模式 | 通讯录 Secret 留空 | `department/list` + 逐部门 `user/list` | 后台通讯录保持可编辑，范围等于应用可见范围 |
| 双 Secret 模式 | 填写通讯录 Secret | `department/simplelist` + `user/list_id` | 可读取可见范围外的组织，请求少；企业微信后台通讯录变为只读 |

切换只改配置，不改代码。双 Secret 模式需要开启企业微信「管理工具 → 通讯录同步 → API 接口同步」。

## 同步行为

### 部门

- 入口：设置页「同步部门」。
- 按 `(company_id, wecom_department_id)` upsert；先写名称、排序和同步标记，再绑定 `parent_id`。
- 企业微信根部门 1 不创建；非 1 的同步根部门会正常创建。
- 清单缺失且 `wecom_is_synced=True` 的部门归档；手工部门不动。
- 详情缺失或覆盖校验失败时整次回滚。

### 人员

- 入口：设置页「同步人员」，或默认停用的每日 cron。
- 按 `(company_id, wecom_userid)` upsert，归档员工也参与匹配。
- 手机、邮箱、性别、职位只在企业微信返回对应键时写入；键缺失保留 Odoo 原值。
- 工号写入 `wecom_employee_no`，**不写 `hr.employee.barcode`**（条码有全局唯一和 1~18 个 ASCII 可见字符限制）。
- 状态 5 或权威清单缺失时归档员工；同步停用的用户写 `wecom_sync_deactivated=True`，重新出现时只恢复由同步停用的账号。
- 状态 2/4 保留员工启用并记录状态，供 SSO 拒绝。
- 接口与校验全部在写库前完成，写库在单个保存点内，失败整次回滚。

## 登录（SSO）

入口：

```text
http://<odoo-host>/wecom/login?next=/odoo&company_id=<公司 ID>
```

- 企业微信客户端内（UA 含 `wxwork`）：`snsapi_base` 静默授权，无授权确认页。
- 普通浏览器：跳转企业微信扫码登录页，扫码后回调 `/wecom/oauth/callback`。
- `company_id` 不传时，只有恰好一家公司启用 SSO 才自动选择，否则返回 403。
- `next` 只接受站内绝对路径并保存在服务端会话，非法值回退 `/odoo`。
- 身份只信任 `auth/getuserinfo` 返回的 UserID；`state` 10 分钟过期且一次性。
- 登录要求用户已绑定、启用、为内部用户，且同公司存在启用且 `wecom_status=1` 的员工。
- MFA 未完成时跳转 Odoo 二次验证页，不绕过 MFA、登录冷却或用户启用状态。
- SSO 配置齐全时，`/web/login` 的第三方登录按钮列表会出现「企业微信登录」。

## 同步日志与定时任务

- 「企业微信」菜单（仅系统管理员）提供「同步部门」「同步人员」「同步日志」入口。
- `wecom.sync.log` 记录公司、开始/结束时间、结果、新增/更新/归档/开通/跳过数量和错误摘要。
- cron：`wecom_connector.ir_cron_wecom_sync_employees`，每日一次，默认停用；在「设置 → 技术 → 自动化 → 定时操作」启用。
- cron 按公司独立保存点执行，单公司失败只回滚该公司；错误摘要截断到 500 字符并剔除 Secret/token。

## 安全

- 应用 Secret 与通讯录 Secret 仅 `base.group_system` 可读写。
- 设置页、同步日志和菜单仅系统管理员可见。
- Secret 以明文保存在 `res.company`，本模块不提供数据库加密。
- 同步日志不展示 Secret 或 access token。

## 已知限制

- v1 只做单向同步：不向企业微信写数据、不发消息、不处理事件回调。
- 仅使用静默/扫码登录获取身份，不获取头像或昵称。
- 新部署可能同步不到手机、邮箱或性别，取决于企业微信接口返回的字段。
- 多库部署必须配置 `dbfilter` 或使用单库；`auth='none'` 路由不在选库流程内。
- 不新增 Python 依赖，不修改 `odoo.conf`。

## 测试

```bash
python odoo/odoo-bin -c odoo.conf -d <数据库> -u wecom_connector --test-tags /wecom_connector --stop-after-init
```

测试覆盖配置校验、API 客户端、部门/人员同步、用户开通、SSO 与安全分支；外部企业微信接口在边界打桩，不访问真实网络。

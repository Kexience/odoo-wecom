# -*- coding: utf-8 -*-
# pylint: disable=missing-module-docstring,manifest-superfluous-key
# 企业微信连接模块的清单定义。

{
    'name': 'WeCom Connector',
    'version': '19.0.1.0.0',
    'category': 'Human Resources',
    'summary': '企业微信公司配置、通讯录同步与静默登录',
    'author': 'lusheng',
    'depends': ['hr', 'web'],
    'data': [
        'security/ir.model.access.csv',
        'views/wecom_bind_user_wizard_views.xml',
        'views/wecom_sync_department_wizard_views.xml',
        'views/wecom_sync_employee_wizard_views.xml',
        'views/res_users_views.xml',
        'views/res_config_settings_views.xml',
        'views/wecom_login_error_templates.xml',
        'views/wecom_login_views.xml',
        'views/wecom_sync_log_views.xml',
        'data/ir_cron.xml',
    ],
    'license': 'LGPL-3',
    'installable': True,
    'application': False,
}

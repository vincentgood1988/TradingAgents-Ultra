"""运营端服务层：参数取值、超管记录、口令与验证码等安全原语。

依赖方向固定为 ``admin/`` → ``fusion/config``、``fusion/db``、``api/database``、
``api/services/auth_service``；反向依赖一律不允许。
"""

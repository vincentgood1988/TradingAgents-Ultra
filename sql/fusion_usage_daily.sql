-- 免费期每日配额计数表（MySQL 8.4）。
-- 与 admin/quota_store.py 的运行时建表语句同一结构：库表由运行时按需创建，
-- 本文件是同一张表的 MySQL 建库形态，供 DBA 与建库流程直接执行（可重复执行）。
-- 计数按北京自然日：usage_date 存 YYYY-MM-DD，跨日不需要任何清零语句。

CREATE TABLE IF NOT EXISTS `fusion_usage_daily` (
  `user_id`    VARCHAR(36) NOT NULL,
  `usage_date` VARCHAR(10) NOT NULL,
  `kind`       VARCHAR(16) NOT NULL,
  `used`       INTEGER     NOT NULL DEFAULT 0,
  UNIQUE KEY `uk_usage` (`user_id`, `usage_date`, `kind`)
)DEFAULT CHARSET=utf8mb4;

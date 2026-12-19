-- 投研库建库脚本：MySQL 8.x，表字符集一律 utf8mb4，字符序取库默认值。
-- 由 scripts/gen_sql_init.py 从 ORM 表定义与各模块建表语句导出。
-- 建表带 IF NOT EXISTS，种子行幂等，整份脚本可重复导入。

SET NAMES utf8mb4;

-- ── 底座：报告、用户与自选 ──

CREATE TABLE IF NOT EXISTS email_verification_codes (
	id VARCHAR(36) NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	code_hash VARCHAR(255) NOT NULL, 
	purpose VARCHAR(50) NOT NULL, 
	expires_at DATETIME(6) NOT NULL, 
	consumed_at DATETIME(6), 
	created_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_email_verification_codes_email` (`email`),
  KEY `ix_email_verification_codes_id` (`id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS feedbacks (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64) NOT NULL, 
	user_email VARCHAR(255) NOT NULL, 
	subject VARCHAR(200) NOT NULL, 
	content TEXT NOT NULL, 
	admin_reply TEXT, 
	replied_at DATETIME(6), 
	is_read BOOL NOT NULL, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_feedbacks_id` (`id`),
  KEY `ix_feedbacks_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_picker_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date VARCHAR(10) NOT NULL,
	symbol VARCHAR(10) NOT NULL,
	name VARCHAR(80),
	industry TEXT,
	price FLOAT,
	pe FLOAT,
	pb FLOAT,
	market_cap FLOAT,
	amount FLOAT,
	pct_chg_5d FLOAT,
	is_st BOOL NOT NULL,
	is_star BOOL NOT NULL,
	is_bse BOOL NOT NULL,
	revenue_yoy FLOAT,
	profit_yoy FLOAT,
	debt_ratio FLOAT,
	dividend_yield FLOAT,
	fund_flow FLOAT,
	created_at DATETIME(6) NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_picker_snapshot_symbol_day UNIQUE (symbol, trade_date),
  KEY `idx_picker_snapshot_day` (`trade_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS imported_portfolio_positions (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64) NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	security_name VARCHAR(80), 
	current_position FLOAT, 
	available_position FLOAT, 
	average_cost FLOAT, 
	market_value FLOAT, 
	current_position_pct FLOAT, 
	trade_points_json JSON, 
	trade_points_count INTEGER NOT NULL, 
	latest_trade_at VARCHAR(32), 
	latest_trade_action VARCHAR(16), 
	last_imported_at DATETIME(6), 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_imported_portfolio_user_source_symbol UNIQUE (user_id, source, symbol),
  KEY `ix_imported_portfolio_positions_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS portfolio_analysis_runs (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	trade_date VARCHAR(10) NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	job_id VARCHAR(36), 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_portfolio_run_user_symbol_date UNIQUE (user_id, symbol, trade_date)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS reports (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64), 
	symbol VARCHAR(20) NOT NULL, 
	trade_date VARCHAR(10) NOT NULL, 
	status VARCHAR(20), 
	error TEXT, 
	decision VARCHAR(50), 
	direction VARCHAR(50), 
	confidence INTEGER, 
	target_price FLOAT, 
	stop_loss_price FLOAT, 
	result_data JSON, 
	risk_items JSON, 
	key_metrics JSON, 
	analyst_traces JSON, 
	market_report TEXT, 
	sentiment_report TEXT, 
	news_report TEXT, 
	fundamentals_report TEXT, 
	macro_report TEXT, 
	smart_money_report TEXT, 
	volume_price_report TEXT, 
	game_theory_report TEXT, 
	investment_plan TEXT, 
	trader_investment_plan TEXT, 
	final_trade_decision TEXT, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_reports_id` (`id`),
  KEY `ix_reports_status` (`status`),
  KEY `ix_reports_symbol` (`symbol`),
  KEY `ix_reports_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS scheduled_analyses (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	horizon VARCHAR(10), 
	trigger_time VARCHAR(5), 
	is_active BOOL, 
	last_run_date VARCHAR(10), 
	last_run_status VARCHAR(10), 
	last_report_id VARCHAR(36), 
	consecutive_failures INTEGER, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_scheduled_user_symbol UNIQUE (user_id, symbol),
  KEY `ix_scheduled_analyses_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sponsors (
	id VARCHAR(36) NOT NULL, 
	sponsor_type VARCHAR(20) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	github VARCHAR(100), 
	avatar VARCHAR(500), 
	email VARCHAR(255), 
	provider VARCHAR(100), 
	amount FLOAT, 
	date VARCHAR(10) NOT NULL, 
	sort_order INTEGER, 
	is_visible BOOL NOT NULL, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_sponsors_id` (`id`),
  KEY `ix_sponsors_sponsor_type` (`sponsor_type`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_llm_configs (
	user_id VARCHAR(36) NOT NULL, 
	llm_provider VARCHAR(50), 
	backend_url VARCHAR(500), 
	quick_think_llm VARCHAR(255), 
	deep_think_llm VARCHAR(255), 
	max_debate_rounds INTEGER, 
	max_risk_discuss_rounds INTEGER, 
	api_key_encrypted TEXT, 
	wecom_webhook_encrypted TEXT, 
	dingtalk_webhook_encrypted TEXT, 
	feishu_webhook_encrypted TEXT, 
	default_analysts TEXT, 
	custom_prompt TEXT, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	PRIMARY KEY (user_id),
  KEY `ix_user_llm_configs_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_tokens (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	name VARCHAR(50) NOT NULL, 
	token VARCHAR(128) NOT NULL, 
	token_hint VARCHAR(8), 
	is_active BOOL NOT NULL, 
	last_used_at DATETIME(6), 
	created_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_user_tokens_id` (`id`),
  UNIQUE KEY `ix_user_tokens_token` (`token`),
  KEY `ix_user_tokens_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS users (
	id VARCHAR(36) NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	is_active BOOL NOT NULL, 
	created_at DATETIME(6), 
	updated_at DATETIME(6), 
	last_login_at DATETIME(6), 
	last_login_ip VARCHAR(45), 
	email_report_enabled BOOL NOT NULL DEFAULT '1', 
	wecom_report_enabled BOOL NOT NULL DEFAULT '1', 
	phone VARCHAR(32), 
	nickname VARCHAR(64), 
	`role` VARCHAR(20) NOT NULL DEFAULT 'user', 
	permissions TEXT, 
	is_deleted BOOL NOT NULL DEFAULT '0', 
	password_hash VARCHAR(255), 
	password_updated_at TEXT, 
	must_change_password BOOL NOT NULL DEFAULT '0', 
	failed_login_count INTEGER NOT NULL DEFAULT '0', 
	locked_until TEXT, 
	totp_secret_encrypted TEXT, 
	totp_enabled BOOL NOT NULL DEFAULT '0', 
	token_version INTEGER NOT NULL DEFAULT '0', 
	invite_code VARCHAR(16), 
	inviter_user_id VARCHAR(36), 
	registered_at TEXT, 
	register_channel VARCHAR(20), 
	commission_ratio_bp_override INTEGER, 
	PRIMARY KEY (id),
  KEY `idx_users_inviter` (`inviter_user_id`),
  KEY `idx_users_role` (`role`, `is_active`, `is_deleted`),
  UNIQUE KEY `ix_users_email` (`email`),
  KEY `ix_users_id` (`id`),
  UNIQUE KEY `uk_users_invite_code` (`invite_code`),
  UNIQUE KEY `uk_users_phone` (`phone`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS version_stats (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	version VARCHAR(50), 
	nonce VARCHAR(64), 
	remote_ip VARCHAR(45), 
	created_at DATETIME(6), 
	PRIMARY KEY (id),
  KEY `ix_version_stats_remote_ip` (`remote_ip`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS watchlist_items (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(64) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	sort_order INTEGER, 
	created_at DATETIME(6), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_watchlist_user_symbol UNIQUE (user_id, symbol),
  KEY `ix_watchlist_items_user_id` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

-- ── 运营端基础与配置 ──
CREATE TABLE IF NOT EXISTS admin_config (
	`key` VARCHAR(191) NOT NULL,
	`value` TEXT,
	is_secret INTEGER NOT NULL DEFAULT 0,
	updated_at TEXT NOT NULL,
	updated_by TEXT,
	PRIMARY KEY (`key`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS admin_audit_log (
	id INTEGER NOT NULL AUTO_INCREMENT,
	actor TEXT,
	action TEXT NOT NULL,
	target TEXT,
	before_json TEXT,
	after_json TEXT,
	ip TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_admin_audit_log_created` (`created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS admin_login_log (
	id INTEGER NOT NULL AUTO_INCREMENT,
	email VARCHAR(191),
	ip TEXT,
	ua TEXT,
	result TEXT NOT NULL,
	reason TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_admin_login_log_email` (`email`, `created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS admin_captcha (
	id VARCHAR(191) NOT NULL,
	answer TEXT NOT NULL,
	expires_at VARCHAR(191) NOT NULL,
	used INTEGER NOT NULL DEFAULT 0,
	created_at TEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_admin_captcha_expires` (`expires_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS admin_accounts (
	id INTEGER NOT NULL AUTO_INCREMENT,
	email VARCHAR(191) NOT NULL,
	role TEXT NOT NULL,
	permissions JSON,
	password_hash TEXT,
	totp_secret TEXT,
	totp_enabled INTEGER NOT NULL DEFAULT 0,
	must_change_password INTEGER NOT NULL DEFAULT 0,
	failed_count INTEGER NOT NULL DEFAULT 0,
	locked_until TEXT,
	token_version INTEGER NOT NULL DEFAULT 0,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (id),
  UNIQUE KEY `uk_admin_accounts_email` (`email`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS subscription_plan (
	id VARCHAR(191) NOT NULL,
	name TEXT NOT NULL,
	period_unit TEXT NOT NULL,
	period_count INTEGER NOT NULL DEFAULT 1,
	price_cents INTEGER NOT NULL,
	sort_order INTEGER NOT NULL DEFAULT 0,
	enabled INTEGER NOT NULL DEFAULT 1,
	description TEXT,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_plan_enabled_sort` (`enabled`, `sort_order`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_subscription (
	id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	plan_id TEXT NOT NULL,
	status VARCHAR(191) NOT NULL,
	source TEXT NOT NULL,
	started_at TEXT NOT NULL,
	expires_at VARCHAR(191) NOT NULL,
	revoked_at TEXT,
	created_at TEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_sub_user` (`user_id`),
  KEY `idx_sub_status` (`status`, `expires_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS payment_order (
	id VARCHAR(191) NOT NULL,
	trade_id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	plan_id TEXT,
	channel_code TEXT NOT NULL,
	channel_txn_id TEXT,
	amount_cents INTEGER NOT NULL,
	currency VARCHAR(191) NOT NULL DEFAULT 'CNY',
	status VARCHAR(191) NOT NULL,
	expires_at VARCHAR(191) NOT NULL DEFAULT '1970-01-01T00:00:00.000000+00:00',
	paid_at TEXT,
	refunded_at TEXT,
	raw_payload LONGTEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  UNIQUE KEY `uk_order_idem` (`trade_id`, `user_id`, `amount_cents`),
  KEY `idx_order_user` (`user_id`),
  KEY `idx_order_status` (`status`, `created_at`),
  KEY `idx_order_expiry` (`status`, `expires_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS invite_record (
	id VARCHAR(191) NOT NULL,
	inviter_user_id VARCHAR(191) NOT NULL,
	invitee_user_id VARCHAR(191) NOT NULL,
	bound_at TEXT NOT NULL,
	first_paid_at TEXT,
	is_effective INTEGER NOT NULL DEFAULT 0,
	created_at TEXT NOT NULL,
	PRIMARY KEY (id),
  UNIQUE KEY `uk_invitee` (`invitee_user_id`),
  KEY `idx_inviter` (`inviter_user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS commission_profile (
	user_id VARCHAR(191) NOT NULL,
	locked_tier INTEGER NOT NULL DEFAULT 0,
	effective_invitee INTEGER NOT NULL DEFAULT 0,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (user_id)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS commission_record (
	id VARCHAR(191) NOT NULL,
	inviter_user_id VARCHAR(191) NOT NULL,
	invitee_user_id TEXT NOT NULL,
	order_id VARCHAR(191) NOT NULL,
	order_amount_cents INTEGER NOT NULL,
	ratio_bp INTEGER NOT NULL,
	amount_cents INTEGER NOT NULL,
	status VARCHAR(191) NOT NULL,
	unlock_at TEXT,
	settled_at TEXT,
	created_at TEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_comm_inviter` (`inviter_user_id`, `status`),
  UNIQUE KEY `uk_comm_order` (`order_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS wallet_account (
	user_id VARCHAR(191) NOT NULL,
	balance_cents INTEGER NOT NULL DEFAULT 0,
	frozen_cents INTEGER NOT NULL DEFAULT 0,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (user_id)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS wallet_ledger (
	id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	kind VARCHAR(191) NOT NULL,
	amount_cents INTEGER NOT NULL,
	balance_after_cents INTEGER NOT NULL,
	ref_id VARCHAR(191),
	remark TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE KEY uk_ledger_kind_ref (kind, ref_id),
  KEY `idx_ledger_user` (`user_id`, `created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS withdraw_bank_card (
	id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	holder_name_enc TEXT NOT NULL,
	card_no_enc TEXT NOT NULL,
	card_tail TEXT NOT NULL,
	bank_name TEXT,
	created_at TEXT NOT NULL,
	PRIMARY KEY (id),
  UNIQUE KEY `uk_card_user` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS withdraw_request (
	id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	amount_cents INTEGER NOT NULL,
	card_id TEXT NOT NULL,
	status VARCHAR(191) NOT NULL,
	reviewer_id TEXT,
	large_reviewer_id TEXT,
	reject_reason TEXT,
	voucher_path TEXT,
	created_at VARCHAR(191) NOT NULL,
	reviewed_at TEXT,
	paid_at TEXT,
	PRIMARY KEY (id),
  KEY `idx_withdraw_status` (`status`, `created_at`),
  KEY `idx_withdraw_user` (`user_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS realname_verification (
	id VARCHAR(191) NOT NULL,
	user_id VARCHAR(191) NOT NULL,
	real_name_enc TEXT NOT NULL,
	id_card_no_enc TEXT NOT NULL,
	id_card_no_hmac VARCHAR(191) NOT NULL,
	id_card_tail TEXT NOT NULL,
	status VARCHAR(191) NOT NULL,
	reject_reason TEXT,
	reviewer_id TEXT,
	reviewed_at TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  UNIQUE KEY `uk_realname_user` (`user_id`),
  UNIQUE KEY `uk_realname_hmac` (`id_card_no_hmac`),
  KEY `idx_realname_status` (`status`, `created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS platform_task_schedule (
	task_type VARCHAR(191) NOT NULL,
	enabled INTEGER NOT NULL DEFAULT 1,
	time_window TEXT,
	interval_sec INTEGER,
	trading_day_only INTEGER NOT NULL DEFAULT 1,
	updated_at TEXT NOT NULL,
	updated_by TEXT,
	PRIMARY KEY (task_type)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS platform_task_run (
	id VARCHAR(191) NOT NULL,
	task_type VARCHAR(191) NOT NULL,
	status VARCHAR(191) NOT NULL,
	started_at VARCHAR(191) NOT NULL,
	finished_at TEXT,
	duration_ms INTEGER,
	message TEXT,
	PRIMARY KEY (id),
  KEY `idx_run_type` (`task_type`, `started_at`),
  KEY `idx_run_status` (`status`, `started_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS system_log (
	id VARCHAR(191) NOT NULL,
	level VARCHAR(191) NOT NULL,
	source VARCHAR(191) NOT NULL,
	message TEXT NOT NULL,
	detail TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_syslog_level` (`level`, `created_at`),
  KEY `idx_syslog_source` (`source`, `created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS maintenance_state (
	id INTEGER NOT NULL CHECK (id = 1),
	enabled INTEGER NOT NULL DEFAULT 0,
	started_at TEXT,
	expected_end TEXT,
	scope TEXT,
	allow_list TEXT,
	notice TEXT,
	updated_at TEXT NOT NULL,
	updated_by TEXT,
	PRIMARY KEY (id)
)DEFAULT CHARSET=utf8mb4;

-- ── 融合层投研 ──
CREATE TABLE IF NOT EXISTS fusion_config (
	id INTEGER NOT NULL AUTO_INCREMENT,
	`key` VARCHAR(191) NOT NULL,
	`value` TEXT,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (`key`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_longhubang (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL,
	name TEXT,
	seat VARCHAR(191),
	buy_amt REAL,
	sell_amt REAL,
	net_amt REAL,
	reason TEXT,
	source VARCHAR(32),
	updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	UNIQUE(trade_date, symbol, seat),
	PRIMARY KEY (id),
  KEY `idx_fusion_lhb_symbol` (`symbol`),
  KEY `idx_fusion_lhb_day` (`trade_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_longhubang_score (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL,
	score REAL,
	`rank` INTEGER,
	detail_json TEXT,
	created_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
  UNIQUE KEY `uq_fusion_lhb_score_day_symbol` (`trade_date`, `symbol`),
  KEY `idx_fusion_lhb_score_rank` (`trade_date`, `rank`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_stock_pool (
	id INTEGER NOT NULL AUTO_INCREMENT,
	strategy_id VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL,
	name TEXT NOT NULL,
	score REAL,
	match_reason TEXT,
	buy_condition TEXT,
	sell_condition TEXT,
	trade_win_rate REAL,
	extra_json TEXT,
	source TEXT,
	snapshot_json TEXT,
	report_id TEXT,
	analyzed_at TIMESTAMP(6),
	created_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
	UNIQUE(strategy_id, symbol, created_at),
	PRIMARY KEY (id),
  KEY `idx_fusion_pool_symbol` (`symbol`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_picker_runs (
	id INTEGER NOT NULL AUTO_INCREMENT,
	strategy_id VARCHAR(191) NOT NULL,
	status TEXT NOT NULL,
	result_count INTEGER,
	error_msg TEXT,
	started_at TIMESTAMP(6),
	finished_at TIMESTAMP(6),
	PRIMARY KEY (id)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_industry_board (
	board_name VARCHAR(64) NOT NULL,
	board_code VARCHAR(32) NOT NULL,
	PRIMARY KEY (board_name)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_industry_member (
	board_name VARCHAR(64) NOT NULL,
	symbol VARCHAR(10) NOT NULL,
	PRIMARY KEY (board_name, symbol)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_usage_daily (
	user_id VARCHAR(36) NOT NULL,
	usage_date VARCHAR(10) NOT NULL,
	kind VARCHAR(16) NOT NULL,
	used INTEGER NOT NULL DEFAULT 0,
	CONSTRAINT uk_usage UNIQUE (user_id, usage_date, kind)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_usage_hourly (
	user_id VARCHAR(36) NOT NULL,
	usage_hour VARCHAR(13) NOT NULL,
	kind VARCHAR(16) NOT NULL,
	used INTEGER NOT NULL DEFAULT 0,
	CONSTRAINT uk_usage_hour UNIQUE (user_id, usage_hour, kind)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_review_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(153) NOT NULL,
	period_start VARCHAR(153) NOT NULL,
	period_end VARCHAR(153) NOT NULL,
	scope VARCHAR(153) DEFAULT 'all',
	scope_key VARCHAR(153),
	trade_count INTEGER DEFAULT 0,
	win_count INTEGER DEFAULT 0,
	win_rate REAL,
	avg_return_pct REAL,
	profit_loss_ratio REAL,
	max_win REAL,
	max_loss REAL,
	avg_holding_days REAL,
	metrics_json TEXT,
	summary TEXT,
	generated_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
	UNIQUE(user_id, period_start, period_end, scope, scope_key),
	PRIMARY KEY (id),
  KEY `idx_review_period` (`user_id`, `period_end`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_attribution (
	id INTEGER NOT NULL AUTO_INCREMENT,
	snapshot_id INTEGER NOT NULL,
	trade_id INTEGER NOT NULL,
	report_id TEXT,
	pool_id INTEGER,
	expected TEXT,
	actual TEXT,
	verdict TEXT NOT NULL,
	reason TEXT,
	analyst_json TEXT,
	manual_edited INTEGER DEFAULT 0,
	created_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
	UNIQUE(snapshot_id, trade_id),
	PRIMARY KEY (id),
  KEY `idx_attribution_trade` (`trade_id`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_portfolio_job (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(191) NOT NULL,
	schedule_cron VARCHAR(191) NOT NULL,
	last_run_at TEXT,
	last_status TEXT,
	last_message TEXT,
	enabled INTEGER DEFAULT 0,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	UNIQUE(user_id, schedule_cron),
	PRIMARY KEY (id)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_position (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL,
	name TEXT,
	quantity INTEGER NOT NULL DEFAULT 0,
	can_sell INTEGER NOT NULL DEFAULT 0,
	cost_price REAL,
	current_price REAL,
	profit_loss REAL,
	profit_loss_pct REAL,
	holding_days INTEGER DEFAULT 0,
	buy_date TEXT,
	stop_loss_price REAL,
	take_profit_price REAL,
	watch_id INTEGER,
	last_check_time TEXT,
	status VARCHAR(191) DEFAULT 'holding',
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	closed_at TEXT,
	UNIQUE(user_id, symbol),
	PRIMARY KEY (id),
  KEY `idx_fusion_position_status` (`user_id`, `status`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_sector_signal (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date VARCHAR(191) NOT NULL,
	sector_code VARCHAR(191) NOT NULL,
	sector_name TEXT,
	direction TEXT,
	heat REAL,
	rotation_score REAL,
	change_pct REAL,
	net_inflow REAL,
	net_inflow_5d REAL,
	turnover REAL,
	breadth REAL,
	concentration REAL,
	`rank` INTEGER,
	prev_rank INTEGER,
	rotation_state TEXT,
	detail_json TEXT,
	source TEXT,
	created_at TEXT,
	UNIQUE(trade_date, sector_code),
	PRIMARY KEY (id),
  KEY `idx_fusion_sector_signal_day` (`trade_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_trade_log (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(191) NOT NULL,
	symbol TEXT NOT NULL,
	side TEXT NOT NULL,
	qty INTEGER NOT NULL,
	price REAL,
	price_type TEXT,
	amount REAL,
	status TEXT NOT NULL,
	order_id TEXT,
	is_sim INTEGER DEFAULT 1,
	watch_id INTEGER,
	event_id INTEGER,
	source TEXT,
	profit_loss REAL,
	report_id TEXT,
	pool_id INTEGER,
	confirm_token VARCHAR(191),
	gate_snapshot TEXT,
	error_msg TEXT,
	created_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_fusion_trade_log_user` (`user_id`, `created_at`),
  KEY `idx_fusion_trade_log_watch` (`watch_id`, `created_at`),
  UNIQUE KEY `uk_trade_confirm_token` (`confirm_token`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_sim_account (
	user_id VARCHAR(191) NOT NULL,
	initial_cash REAL DEFAULT 1000000,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (user_id)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_activity_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	scope VARCHAR(191) NOT NULL DEFAULT 'market',
	trade_date VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL DEFAULT '',
	limit_up_count INTEGER,
	limit_down_count INTEGER,
	lianban_dist TEXT,
	margin_balance REAL,
	short_balance REAL,
	margin_change_pct REAL,
	turnover_rate REAL,
	turnover_ma5 REAL,
	stale INTEGER DEFAULT 0,
	created_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	UNIQUE(scope, trade_date, symbol),
  KEY `idx_activity_date` (`scope`, `trade_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_monitor_watch (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(191) NOT NULL,
	symbol VARCHAR(191) NOT NULL,
	entry_low REAL,
	entry_high REAL,
	take_profit REAL,
	stop_loss REAL,
	enabled INTEGER DEFAULT 1,
	auto_execute INTEGER DEFAULT 0,
	position_size_pct REAL DEFAULT 20,
	conditions_json TEXT,
	last_price REAL,
	last_notified_at TEXT,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	UNIQUE(user_id, symbol),
	PRIMARY KEY (id),
  KEY `idx_fusion_monitor_watch_user` (`user_id`, `enabled`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_monitor_event (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(191) NOT NULL,
	watch_id INTEGER,
	symbol TEXT NOT NULL,
	trigger_type TEXT NOT NULL,
	condition_code TEXT,
	price REAL,
	ai_note TEXT,
	notified INTEGER DEFAULT 0,
	channels TEXT,
	position_ref TEXT,
	auto_execute INTEGER DEFAULT 0,
	auto_note TEXT,
	triggered_at VARCHAR(191) NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_fusion_monitor_event_watch` (`watch_id`, `triggered_at`),
  KEY `idx_fusion_monitor_event_user` (`user_id`, `triggered_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_news_raw (
	id INTEGER NOT NULL AUTO_INCREMENT,
	platform VARCHAR(191) NOT NULL,
	category TEXT,
	title TEXT NOT NULL,
	url TEXT,
	hot_value REAL,
	weight REAL,
	stance REAL,
	content_hash VARCHAR(191) NOT NULL,
	fetched_at VARCHAR(191),
	UNIQUE(content_hash),
	PRIMARY KEY (id),
  KEY `idx_fusion_news_raw_platform` (`platform`),
  KEY `idx_fusion_news_raw_fetched` (`fetched_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_news_topic (
	id INTEGER NOT NULL AUTO_INCREMENT,
	topic VARCHAR(191) NOT NULL,
	keywords_json TEXT,
	weighted_heat REAL,
	heat REAL,
	freq INTEGER,
	platform_count INTEGER,
	sentiment REAL,
	`rank` INTEGER,
	created_at VARCHAR(191) NOT NULL,
	UNIQUE(topic, created_at),
	PRIMARY KEY (id),
  KEY `idx_fusion_news_topic_created` (`created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_news_alert (
	id INTEGER NOT NULL AUTO_INCREMENT,
	topic_id INTEGER,
	topic VARCHAR(191),
	alert_type VARCHAR(191) NOT NULL,
	level TEXT,
	confidence REAL,
	channels TEXT,
	pushed_at TEXT,
	created_at VARCHAR(191) NOT NULL,
	UNIQUE(topic, alert_type, created_at),
	PRIMARY KEY (id),
  KEY `idx_fusion_news_alert_created` (`created_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_news_sentiment_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date TEXT NOT NULL,
	computed_at VARCHAR(191) NOT NULL,
	total_items INTEGER NOT NULL DEFAULT 0,
	payload_json LONGTEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_fusion_news_sentiment_computed` (`computed_at`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_macro_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	snapshot_date VARCHAR(191) NOT NULL,
	data_date TEXT,
	kondratiev TEXT,
	clock_quadrant TEXT,
	policy TEXT,
	indicators_json TEXT,
	industry_map_json TEXT,
	raw_json LONGTEXT,
	source TEXT,
	stale INTEGER NOT NULL DEFAULT 0,
	updated_at TEXT,
	UNIQUE(snapshot_date),
	PRIMARY KEY (id),
  KEY `idx_fusion_macro_snapshot_date` (`snapshot_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_macro_stat_snapshot (
	id INTEGER NOT NULL AUTO_INCREMENT,
	trade_date TEXT NOT NULL,
	computed_at VARCHAR(191) NOT NULL,
	source TEXT,
	total_rows INTEGER NOT NULL DEFAULT 0,
	payload_json LONGTEXT NOT NULL,
	PRIMARY KEY (id),
  KEY `idx_fusion_macro_stat_computed` (`computed_at`)
)DEFAULT CHARSET=utf8mb4;

-- ── 日线行情本地化（三年回补；当日同步见后续卡） ──
CREATE TABLE IF NOT EXISTS fusion_daily_kline (
	id INTEGER NOT NULL AUTO_INCREMENT,
	symbol VARCHAR(10) NOT NULL,
	trade_date VARCHAR(10) NOT NULL,
	open_price REAL,
	high_price REAL,
	low_price REAL,
	close_price REAL,
	prev_close REAL,
	pct_chg REAL,
	volume REAL,
	amount REAL,
	turnover_rate REAL,
	source VARCHAR(32),
	updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	UNIQUE KEY `uq_fusion_daily_kline_symbol_day` (`symbol`, `trade_date`),
	KEY `idx_fusion_daily_kline_day` (`trade_date`)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_daily_backfill_shard (
	shard_key VARCHAR(191) NOT NULL,
	status VARCHAR(16) NOT NULL,
	row_count INTEGER NOT NULL DEFAULT 0,
	failed_count INTEGER NOT NULL DEFAULT 0,
	failed_symbols TEXT,
	started_at VARCHAR(191),
	finished_at VARCHAR(191),
	PRIMARY KEY (shard_key)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_fund_flow_snapshot (
	symbol VARCHAR(10) NOT NULL,
	trade_date VARCHAR(10) NOT NULL,
	net_inflow REAL,
	source VARCHAR(32),
	updated_at TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
	CONSTRAINT uq_fusion_fund_flow_symbol_day UNIQUE (symbol, trade_date)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_performance_snapshot (
	symbol VARCHAR(10) NOT NULL,
	report_period VARCHAR(8) NOT NULL,
	revenue_yoy REAL,
	profit_yoy REAL,
	source VARCHAR(32),
	updated_at TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
	CONSTRAINT uq_fusion_performance_symbol_period UNIQUE (symbol, report_period)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fusion_ratio_snapshot (
	symbol VARCHAR(10) NOT NULL,
	report_period VARCHAR(8) NOT NULL,
	dividend REAL,
	debt_ratio REAL,
	source VARCHAR(32),
	updated_at TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
	CONSTRAINT uq_fusion_ratio_symbol_period UNIQUE (symbol, report_period)
)DEFAULT CHARSET=utf8mb4;

-- ── 调度与用户层开关 ──
CREATE TABLE IF NOT EXISTS fusion_task_state (
	task_type VARCHAR(191) NOT NULL,
	last_run_at TEXT,
	last_status TEXT,
	last_message TEXT,
	updated_at TEXT NOT NULL,
	PRIMARY KEY (task_type)
)DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_fusion_prefs (
	user_id VARCHAR(191) NOT NULL,
	`key` VARCHAR(191) NOT NULL,
	enabled INTEGER NOT NULL DEFAULT 0,
	updated_at TIMESTAMP(6),
	PRIMARY KEY (user_id, `key`)
)DEFAULT CHARSET=utf8mb4;

-- ── 种子：配置类必需行 ──
-- 维护模式单行状态（固定 id=1，运行期由运营端改写；updated_at 取导入那一刻的 UTC 时刻）
INSERT INTO maintenance_state (id, enabled, updated_at) VALUES (1, 0, DATE_FORMAT(UTC_TIMESTAMP(6), '%Y-%m-%dT%H:%i:%s.%f+00:00')) ON DUPLICATE KEY UPDATE enabled = enabled;

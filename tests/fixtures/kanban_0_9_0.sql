-- A real agent-kanban-pm 0.9.0 database (Alembic head 0003), dumped with sqlite3 iterdump.
-- Created by the 0.9.0 release code: one project, three tasks, a comment, an agent
-- with one finished session, one approval and one activity. tests/test_db_upgrade.py
-- upgrades it to the current schema. Do not regenerate it from current code.
BEGIN TRANSACTION;
CREATE TABLE activity_summaries (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	task_id INTEGER,
	agent_id INTEGER,
	summary TEXT NOT NULL,
	from_activity_id INTEGER,
	to_activity_id INTEGER,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE SET NULL,
	FOREIGN KEY(from_activity_id) REFERENCES agent_activities (id) ON DELETE SET NULL,
	FOREIGN KEY(to_activity_id) REFERENCES agent_activities (id) ON DELETE SET NULL
);
CREATE TABLE agent_activities (
	id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	session_id INTEGER,
	project_id INTEGER,
	task_id INTEGER,
	activity_type VARCHAR(11) NOT NULL,
	source VARCHAR(100),
	message TEXT NOT NULL,
	payload_json TEXT,
	workspace_path TEXT,
	file_path TEXT,
	command TEXT,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(session_id) REFERENCES agent_sessions (id) ON DELETE SET NULL,
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL
);
INSERT INTO "agent_activities" VALUES(1,2,1,1,1,'ACTION',NULL,'did a thing',NULL,NULL,NULL,NULL,'2026-12-24 01:35:32.175585');
CREATE TABLE agent_approvals (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	task_id INTEGER,
	session_id INTEGER,
	agent_id INTEGER NOT NULL,
	approval_type VARCHAR(15) NOT NULL,
	title VARCHAR(255) NOT NULL,
	message TEXT NOT NULL,
	command TEXT,
	diff_content TEXT,
	payload_json TEXT,
	status VARCHAR(9) NOT NULL,
	update_version INTEGER NOT NULL,
	requested_at DATETIME NOT NULL,
	resolved_at DATETIME,
	resolved_by_entity_id INTEGER,
	response_message TEXT,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	FOREIGN KEY(session_id) REFERENCES agent_sessions (id) ON DELETE SET NULL,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(resolved_by_entity_id) REFERENCES entities (id) ON DELETE SET NULL
);
INSERT INTO "agent_approvals" VALUES(1,1,1,1,2,'SHELL_COMMAND','Run ls','Allow ls?','ls',NULL,NULL,'APPROVED',0,'2026-12-24 01:35:32.174927',NULL,NULL,NULL);
CREATE TABLE agent_checkpoints (
	id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	task_id INTEGER NOT NULL,
	session_id INTEGER,
	workspace_path TEXT,
	summary TEXT NOT NULL,
	terminal_tail TEXT,
	payload_json TEXT,
	created_at DATETIME,
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
	FOREIGN KEY(session_id) REFERENCES agent_sessions (id) ON DELETE SET NULL
);
CREATE TABLE agent_connections (
	id INTEGER NOT NULL,
	entity_id INTEGER,
	protocol VARCHAR(9) NOT NULL,
	config TEXT,
	subscribed_events TEXT,
	subscribed_projects TEXT,
	status VARCHAR(7),
	last_seen DATETIME,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(entity_id) REFERENCES entities (id) ON DELETE CASCADE
);
CREATE TABLE agent_heartbeats (
	id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	task_id INTEGER,
	status_type VARCHAR(8) NOT NULL,
	message TEXT,
	updated_at DATETIME,
	PRIMARY KEY (id),
	UNIQUE (agent_id),
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL
);
CREATE TABLE agent_sessions (
	id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	task_id INTEGER,
	workspace_path TEXT NOT NULL,
	assigned_role VARCHAR(100),
	run_token VARCHAR(64),
	launch_request_id INTEGER,
	launch_spec_json TEXT,
	source_session_id INTEGER,
	work_revision VARCHAR(64),
	review_base_revision VARCHAR(64),
	handoff_outputs_json TEXT,
	handoff_artifacts_json TEXT,
	handoff_state VARCHAR(32),
	handoff_summary TEXT,
	handoff_received_at DATETIME,
	status VARCHAR(8) NOT NULL,
	command TEXT,
	model VARCHAR(255),
	resolved_model VARCHAR(255),
	mode VARCHAR(50),
	started_at DATETIME,
	ended_at DATETIME,
	exit_code INTEGER,
	last_seen_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	UNIQUE (launch_request_id)
);
INSERT INTO "agent_sessions" VALUES(1,2,1,1,'/tmp/legacy-090',NULL,'tok',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'DONE',NULL,'sonnet',NULL,NULL,'2026-12-24 01:35:32.174518','2026-12-24 01:35:32.173568',NULL,'2026-12-24 01:35:32.174520');
CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL,
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);
INSERT INTO "alembic_version" VALUES('0003');
CREATE TABLE comments (
	id INTEGER NOT NULL,
	content TEXT NOT NULL,
	task_id INTEGER,
	author_id INTEGER,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
	FOREIGN KEY(author_id) REFERENCES entities (id)
);
INSERT INTO "comments" VALUES(1,'a legacy comment',1,1,'2026-12-24 01:35:17.569312');
CREATE TABLE diff_reviews (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	task_id INTEGER,
	reviewer_id INTEGER,
	requester_id INTEGER,
	work_revision VARCHAR(64),
	base_revision VARCHAR(64),
	diff_sha256 VARCHAR(64),
	diff_content TEXT NOT NULL,
	summary TEXT,
	file_paths TEXT,
	status VARCHAR(17) NOT NULL,
	review_notes TEXT,
	is_critical BOOLEAN NOT NULL,
	created_at DATETIME,
	reviewed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	FOREIGN KEY(reviewer_id) REFERENCES entities (id) ON DELETE SET NULL,
	FOREIGN KEY(requester_id) REFERENCES entities (id) ON DELETE SET NULL
);
CREATE TABLE entities (
	id INTEGER NOT NULL,
	name VARCHAR(255) NOT NULL,
	entity_type VARCHAR(5) NOT NULL,
	email VARCHAR(255),
	hashed_password VARCHAR(255),
	skills TEXT,
	role VARCHAR(7) NOT NULL,
	is_active BOOLEAN,
	created_at DATETIME,
	PRIMARY KEY (id),
	UNIQUE (email)
);
INSERT INTO "entities" VALUES(1,'Local Human','HUMAN',NULL,NULL,NULL,'OWNER',1,'2026-12-24 01:35:17.351459');
INSERT INTO "entities" VALUES(2,'claude','AGENT',NULL,NULL,NULL,'WORKER',1,'2026-12-24 01:35:32.173129');
CREATE TABLE launch_requests (
	id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	actor_id INTEGER,
	task_id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	role VARCHAR(100),
	source_session_id INTEGER,
	stage_id INTEGER,
	override_reason TEXT,
	status VARCHAR(32) NOT NULL,
	attempts INTEGER NOT NULL,
	retry_at DATETIME,
	last_error TEXT,
	session_id INTEGER,
	created_at DATETIME NOT NULL,
	claimed_at DATETIME,
	claim_token VARCHAR(64),
	archived_at DATETIME,
	PRIMARY KEY (id),
	UNIQUE (event_id),
	FOREIGN KEY(actor_id) REFERENCES entities (id) ON DELETE SET NULL,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE
);
CREATE TABLE orchestration_decisions (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	manager_agent_id INTEGER,
	decision_type VARCHAR(16) NOT NULL,
	input_summary TEXT,
	rationale TEXT NOT NULL,
	affected_task_ids TEXT,
	affected_agent_ids TEXT,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(manager_agent_id) REFERENCES entities (id) ON DELETE SET NULL
);
CREATE TABLE outbox_deliveries (
	id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	channel VARCHAR(255) NOT NULL,
	delivered_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_outbox_delivery_channel UNIQUE (event_id, channel),
	FOREIGN KEY(event_id) REFERENCES outbox_events (id) ON DELETE CASCADE
);
INSERT INTO "outbox_deliveries" VALUES(1,1,'websocket','2026-12-24 01:35:17.628818');
INSERT INTO "outbox_deliveries" VALUES(2,1,'mcp_queue','2026-12-24 01:35:17.632143');
INSERT INTO "outbox_deliveries" VALUES(3,1,'subscriber:agent_kanban_pm.adapters.handle_event_for_adapters','2026-12-24 01:35:17.632533');
INSERT INTO "outbox_deliveries" VALUES(4,2,'websocket','2026-12-24 01:35:17.711026');
INSERT INTO "outbox_deliveries" VALUES(5,2,'mcp_queue','2026-12-24 01:35:17.714973');
INSERT INTO "outbox_deliveries" VALUES(6,2,'subscriber:agent_kanban_pm.adapters.handle_event_for_adapters','2026-12-24 01:35:17.714775');
INSERT INTO "outbox_deliveries" VALUES(7,3,'websocket','2026-12-24 01:35:17.764058');
INSERT INTO "outbox_deliveries" VALUES(8,3,'subscriber:agent_kanban_pm.adapters.handle_event_for_adapters','2026-12-24 01:35:17.767051');
INSERT INTO "outbox_deliveries" VALUES(9,3,'mcp_queue','2026-12-24 01:35:17.767164');
INSERT INTO "outbox_deliveries" VALUES(10,4,'websocket','2026-12-24 01:35:17.831483');
INSERT INTO "outbox_deliveries" VALUES(11,4,'subscriber:agent_kanban_pm.adapters.handle_event_for_adapters','2026-12-24 01:35:17.834587');
INSERT INTO "outbox_deliveries" VALUES(12,4,'mcp_queue','2026-12-24 01:35:17.834787');
INSERT INTO "outbox_deliveries" VALUES(13,5,'websocket','2026-12-24 01:35:17.906590');
INSERT INTO "outbox_deliveries" VALUES(14,5,'subscriber:agent_kanban_pm.adapters.handle_event_for_adapters','2026-12-24 01:35:17.909393');
INSERT INTO "outbox_deliveries" VALUES(15,5,'mcp_queue','2026-12-24 01:35:17.909727');
CREATE TABLE outbox_events (
	id INTEGER NOT NULL,
	payload TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	delivered_at DATETIME,
	attempts INTEGER NOT NULL,
	retry_at DATETIME,
	last_error TEXT,
	claimed_at DATETIME,
	claim_token VARCHAR(64),
	PRIMARY KEY (id)
);
INSERT INTO "outbox_events" VALUES(1,'{"event_type": "project_created", "timestamp": "2026-12-24T01:35:17.456724+00:00", "project_id": 1, "entity_id": 1, "data": {"project_id": 1, "name": "Legacy 0.9.0 project"}}','2026-12-24 01:35:17.457130','2026-12-24 01:35:17.680166',1,NULL,NULL,NULL,NULL);
INSERT INTO "outbox_events" VALUES(2,'{"event_type": "task_created", "timestamp": "2026-12-24T01:35:17.491920+00:00", "project_id": 1, "entity_id": 1, "data": {"task_id": 1, "title": "Legacy task 0"}}','2026-12-24 01:35:17.492091','2026-12-24 01:35:17.739707',1,NULL,NULL,NULL,NULL);
INSERT INTO "outbox_events" VALUES(3,'{"event_type": "task_created", "timestamp": "2026-12-24T01:35:17.521814+00:00", "project_id": 1, "entity_id": 1, "data": {"task_id": 2, "title": "Legacy task 1"}}','2026-12-24 01:35:17.522009','2026-12-24 01:35:17.806531',1,NULL,NULL,NULL,NULL);
INSERT INTO "outbox_events" VALUES(4,'{"event_type": "task_created", "timestamp": "2026-12-24T01:35:17.543798+00:00", "project_id": 1, "entity_id": 1, "data": {"task_id": 3, "title": "Legacy task 2"}}','2026-12-24 01:35:17.543994','2026-12-24 01:35:17.883836',1,NULL,NULL,NULL,NULL);
INSERT INTO "outbox_events" VALUES(5,'{"event_type": "task_commented", "timestamp": "2026-12-24T01:35:17.569610+00:00", "project_id": 1, "entity_id": 1, "data": {"task_id": 1, "comment": "a legacy comment"}}','2026-12-24 01:35:17.569741','2026-12-24 01:35:17.933923',1,NULL,NULL,NULL,NULL);
CREATE TABLE pending_events (
	id INTEGER NOT NULL,
	outbox_event_id INTEGER,
	agent_id INTEGER,
	event_type VARCHAR(100) NOT NULL,
	payload TEXT NOT NULL,
	project_id INTEGER,
	created_at DATETIME,
	consumed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(outbox_event_id) REFERENCES outbox_events (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE
);
CREATE TABLE project_workspaces (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	root_path TEXT NOT NULL,
	label VARCHAR(255),
	is_primary BOOLEAN NOT NULL,
	allowed_patterns TEXT,
	blocked_patterns TEXT,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
INSERT INTO "project_workspaces" VALUES(1,1,'/tmp/legacy-090','Primary workspace',1,NULL,NULL,'2026-12-24 01:35:17.450690');
CREATE TABLE projects (
	id INTEGER NOT NULL,
	name VARCHAR(255) NOT NULL,
	description TEXT,
	path TEXT,
	creator_id INTEGER,
	approval_status VARCHAR(8),
	is_demo BOOLEAN DEFAULT 0 NOT NULL,
	created_at DATETIME,
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(creator_id) REFERENCES entities (id)
);
INSERT INTO "projects" VALUES(1,'Legacy 0.9.0 project','made by 0.9.0','/tmp/legacy-090',1,'APPROVED',0,'2026-12-24 01:35:17.449557','2026-12-24 01:35:17.449559');
CREATE TABLE quota_snapshots (
	id INTEGER NOT NULL,
	agent_id INTEGER,
	cli VARCHAR(100) NOT NULL,
	plan_type VARCHAR(100),
	window VARCHAR(50) NOT NULL,
	used_percent FLOAT NOT NULL,
	window_minutes INTEGER,
	resets_at DATETIME,
	source VARCHAR(32) NOT NULL,
	observed_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE SET NULL
);
CREATE TABLE stage_policies (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	stage_id INTEGER NOT NULL,
	stage_key VARCHAR(100) NOT NULL,
	on_enter_roles_json TEXT,
	required_outputs_json TEXT,
	review_mode VARCHAR(28),
	allow_parallel BOOLEAN NOT NULL,
	requires_orchestrator_move BOOLEAN NOT NULL,
	created_at DATETIME,
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(stage_id) REFERENCES stages (id) ON DELETE CASCADE
);
INSERT INTO "stage_policies" VALUES(1,1,1,'backlog','["orchestrator"]','["task_split", "role_hints"]','NONE',0,1,'2026-12-24 01:35:17.455566','2026-12-24 01:35:17.455568');
INSERT INTO "stage_policies" VALUES(2,1,2,'to_do','["architecture", "test"]','["implementation_plan", "acceptance_criteria", "test_plan"]','NONE',1,1,'2026-12-24 01:35:17.455569','2026-12-24 01:35:17.455570');
INSERT INTO "stage_policies" VALUES(3,1,3,'in_progress','["worker"]','["code_changes", "status_summary"]','NONE',0,1,'2026-12-24 01:35:17.455570','2026-12-24 01:35:17.455570');
INSERT INTO "stage_policies" VALUES(4,1,4,'review','["diff_review", "test", "git_pr"]','["test_result", "diff_review_result", "final_summary"]','AUTO_THEN_HUMAN_FOR_CRITICAL',1,1,'2026-12-24 01:35:17.455571','2026-12-24 01:35:17.455571');
INSERT INTO "stage_policies" VALUES(5,1,5,'done','[]','[]','NONE',0,1,'2026-12-24 01:35:17.455571','2026-12-24 01:35:17.455571');
CREATE TABLE stages (
	id INTEGER NOT NULL,
	name VARCHAR(255) NOT NULL,
	workflow_key VARCHAR(255),
	description TEXT,
	"order" INTEGER NOT NULL,
	project_id INTEGER,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
INSERT INTO "stages" VALUES(1,'Backlog','backlog','Tasks to be done',1,1,'2026-12-24 01:35:17.451410');
INSERT INTO "stages" VALUES(2,'To Do','to_do','Ready to start',2,1,'2026-12-24 01:35:17.451415');
INSERT INTO "stages" VALUES(3,'In Progress','in_progress','Currently being worked on',3,1,'2026-12-24 01:35:17.451418');
INSERT INTO "stages" VALUES(4,'Review','review','Awaiting review',4,1,'2026-12-24 01:35:17.451420');
INSERT INTO "stages" VALUES(5,'Done','done','Completed tasks',5,1,'2026-12-24 01:35:17.451422');
CREATE TABLE task_assignments (
	task_id INTEGER,
	entity_id INTEGER,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
	FOREIGN KEY(entity_id) REFERENCES entities (id) ON DELETE CASCADE
);
CREATE TABLE task_leases (
	id INTEGER NOT NULL,
	task_id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	session_id INTEGER,
	status VARCHAR(8) NOT NULL,
	expires_at DATETIME NOT NULL,
	created_at DATETIME,
	released_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE,
	FOREIGN KEY(session_id) REFERENCES agent_sessions (id) ON DELETE SET NULL
);
CREATE TABLE task_logs (
	id INTEGER NOT NULL,
	task_id INTEGER,
	message TEXT NOT NULL,
	log_type VARCHAR(50),
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE
);
INSERT INTO "task_logs" VALUES(1,1,'Task created by Local Human','action','2026-12-24 01:35:17.492536');
INSERT INTO "task_logs" VALUES(2,2,'Task created by Local Human','action','2026-12-24 01:35:17.522249');
INSERT INTO "task_logs" VALUES(3,3,'Task created by Local Human','action','2026-12-24 01:35:17.544244');
INSERT INTO "task_logs" VALUES(4,1,'legacy log','info','2026-12-24 01:35:32.177113');
CREATE TABLE tasks (
	id INTEGER NOT NULL,
	title VARCHAR(255) NOT NULL,
	description TEXT,
	status VARCHAR(11),
	project_id INTEGER,
	stage_id INTEGER,
	parent_task_id INTEGER,
	required_skills TEXT,
	priority INTEGER,
	sequence_order INTEGER,
	created_by INTEGER,
	version INTEGER NOT NULL,
	created_at DATETIME,
	updated_at DATETIME,
	completed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(stage_id) REFERENCES stages (id) ON DELETE SET NULL,
	FOREIGN KEY(parent_task_id) REFERENCES tasks (id),
	FOREIGN KEY(created_by) REFERENCES entities (id)
);
INSERT INTO "tasks" VALUES(1,'Legacy task 0','must survive','PENDING',1,1,NULL,NULL,0,NULL,1,0,'2026-12-24 01:35:17.491453','2026-12-24 01:35:17.491456',NULL);
INSERT INTO "tasks" VALUES(2,'Legacy task 1','must survive','PENDING',1,2,NULL,NULL,0,NULL,1,0,'2026-12-24 01:35:17.521336','2026-12-24 01:35:17.521339',NULL);
INSERT INTO "tasks" VALUES(3,'Legacy task 2','must survive','PENDING',1,3,NULL,NULL,0,NULL,1,0,'2026-12-24 01:35:17.543332','2026-12-24 01:35:17.543335',NULL);
CREATE TABLE usage_records (
	id INTEGER NOT NULL,
	session_id INTEGER NOT NULL,
	task_id INTEGER,
	project_id INTEGER NOT NULL,
	agent_id INTEGER NOT NULL,
	role VARCHAR(100),
	cli VARCHAR(100) NOT NULL,
	model VARCHAR(255),
	provider VARCHAR(100),
	input_tokens INTEGER,
	output_tokens INTEGER,
	cache_read_tokens INTEGER,
	cache_write_tokens INTEGER,
	reasoning_tokens INTEGER,
	cost_usd FLOAT,
	cost_source VARCHAR(32),
	source VARCHAR(32) NOT NULL,
	external_session_id VARCHAR(255) NOT NULL,
	attribution VARCHAR(32) NOT NULL,
	captured_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_usage_record_source_session UNIQUE (session_id, source, external_session_id),
	FOREIGN KEY(session_id) REFERENCES agent_sessions (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES entities (id) ON DELETE CASCADE
);
CREATE TABLE user_contributions (
	id INTEGER NOT NULL,
	project_id INTEGER NOT NULL,
	entity_id INTEGER,
	contribution_type VARCHAR(12) NOT NULL,
	provider VARCHAR(50) NOT NULL,
	external_id VARCHAR(255),
	title TEXT NOT NULL,
	url TEXT,
	status VARCHAR(50),
	created_at_external DATETIME,
	updated_at_external DATETIME,
	recorded_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	FOREIGN KEY(entity_id) REFERENCES entities (id) ON DELETE SET NULL
);
CREATE INDEX ix_entities_id ON entities (id);
CREATE INDEX ix_outbox_events_claimed_at ON outbox_events (claimed_at);
CREATE INDEX ix_outbox_events_delivered_at ON outbox_events (delivered_at);
CREATE INDEX ix_projects_id ON projects (id);
CREATE INDEX ix_quota_snapshots_agent_id ON quota_snapshots (agent_id);
CREATE INDEX ix_quota_cli_window_observed ON quota_snapshots (cli, window, observed_at);
CREATE INDEX ix_quota_snapshots_cli ON quota_snapshots (cli);
CREATE INDEX ix_pending_events_id ON pending_events (id);
CREATE INDEX ix_pending_events_agent_id ON pending_events (agent_id);
CREATE INDEX ix_pending_events_consumed_at ON pending_events (consumed_at);
CREATE UNIQUE INDEX uq_pending_event_outbox_agent ON pending_events (outbox_event_id, agent_id) WHERE outbox_event_id IS NOT NULL;
CREATE INDEX ix_outbox_deliveries_event_id ON outbox_deliveries (event_id);
CREATE INDEX ix_stages_id ON stages (id);
CREATE INDEX ix_project_workspaces_project_id ON project_workspaces (project_id);
CREATE INDEX ix_orchestration_decisions_project_id ON orchestration_decisions (project_id);
CREATE INDEX ix_orchestration_decisions_manager_agent_id ON orchestration_decisions (manager_agent_id);
CREATE INDEX ix_user_contributions_project_id ON user_contributions (project_id);
CREATE INDEX ix_user_contributions_entity_id ON user_contributions (entity_id);
CREATE INDEX ix_tasks_id ON tasks (id);
CREATE INDEX ix_stage_policies_project_id ON stage_policies (project_id);
CREATE INDEX ix_stage_policies_stage_id ON stage_policies (stage_id);
CREATE UNIQUE INDEX uq_stage_policies_project_stage ON stage_policies (project_id, stage_id);
CREATE INDEX ix_stage_policies_id ON stage_policies (id);
CREATE UNIQUE INDEX uq_task_assignments_task_entity ON task_assignments (task_id, entity_id);
CREATE INDEX ix_task_logs_id ON task_logs (id);
CREATE UNIQUE INDEX uq_session_launch_request ON agent_sessions (launch_request_id);
CREATE INDEX ix_agent_sessions_source_session_id ON agent_sessions (source_session_id);
CREATE INDEX ix_agent_sessions_project_id ON agent_sessions (project_id);
CREATE UNIQUE INDEX uq_agent_sessions_open_assignment ON agent_sessions (agent_id, task_id) WHERE ended_at IS NULL;
CREATE INDEX ix_agent_sessions_agent_id ON agent_sessions (agent_id);
CREATE INDEX ix_agent_sessions_task_id ON agent_sessions (task_id);
CREATE INDEX ix_diff_reviews_task_id ON diff_reviews (task_id);
CREATE INDEX ix_diff_reviews_id ON diff_reviews (id);
CREATE INDEX ix_diff_reviews_project_id ON diff_reviews (project_id);
CREATE INDEX ix_diff_reviews_reviewer_id ON diff_reviews (reviewer_id);
CREATE INDEX ix_comments_id ON comments (id);
CREATE INDEX ix_launch_requests_archived_at ON launch_requests (archived_at);
CREATE INDEX ix_launch_requests_task_id ON launch_requests (task_id);
CREATE INDEX ix_launch_requests_session_id ON launch_requests (session_id);
CREATE INDEX ix_launch_requests_claimed_at ON launch_requests (claimed_at);
CREATE INDEX ix_launch_requests_status ON launch_requests (status);
CREATE INDEX ix_launch_requests_agent_id ON launch_requests (agent_id);
CREATE INDEX ix_usage_records_project_id ON usage_records (project_id);
CREATE INDEX ix_usage_records_cli ON usage_records (cli);
CREATE INDEX ix_usage_records_task_id ON usage_records (task_id);
CREATE INDEX ix_usage_records_agent_id ON usage_records (agent_id);
CREATE INDEX ix_usage_records_session_id ON usage_records (session_id);
CREATE INDEX ix_task_leases_task_id ON task_leases (task_id);
CREATE INDEX ix_task_leases_session_id ON task_leases (session_id);
CREATE UNIQUE INDEX uq_task_leases_active_assignment ON task_leases (task_id, agent_id) WHERE status = 'ACTIVE';
CREATE INDEX ix_task_leases_agent_id ON task_leases (agent_id);
CREATE INDEX ix_agent_checkpoints_session_id ON agent_checkpoints (session_id);
CREATE INDEX ix_agent_checkpoints_agent_id ON agent_checkpoints (agent_id);
CREATE INDEX ix_agent_checkpoints_task_id ON agent_checkpoints (task_id);
CREATE INDEX ix_agent_checkpoints_project_id ON agent_checkpoints (project_id);
CREATE INDEX ix_agent_activities_project_id ON agent_activities (project_id);
CREATE INDEX ix_agent_activities_session_id ON agent_activities (session_id);
CREATE INDEX ix_agent_activities_task_id ON agent_activities (task_id);
CREATE INDEX ix_agent_activities_agent_id ON agent_activities (agent_id);
CREATE INDEX ix_agent_activities_id ON agent_activities (id);
CREATE INDEX ix_agent_approvals_project_id ON agent_approvals (project_id);
CREATE INDEX ix_agent_approvals_task_id ON agent_approvals (task_id);
CREATE INDEX ix_agent_approvals_agent_id ON agent_approvals (agent_id);
CREATE INDEX ix_agent_approvals_status ON agent_approvals (status);
CREATE INDEX ix_agent_approvals_session_id ON agent_approvals (session_id);
CREATE INDEX ix_activity_summaries_agent_id ON activity_summaries (agent_id);
CREATE INDEX ix_activity_summaries_project_id ON activity_summaries (project_id);
CREATE INDEX ix_activity_summaries_task_id ON activity_summaries (task_id);
COMMIT;

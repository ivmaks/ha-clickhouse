-- Home Assistant recorder SQLite schema (HA 2026.11/2026.12, SCHEMA_VERSION 53).
-- Generated from a database created by Home Assistant Core 2026.12.2; used by
-- scripts/export_clickhouse_sqlite.py for reverse migration to the stock recorder.

-- table: event_data
CREATE TABLE event_data (
	data_id INTEGER NOT NULL, 
	hash BIGINT, 
	shared_data TEXT, 
	PRIMARY KEY (data_id)
);

-- table: event_types
CREATE TABLE event_types (
	event_type_id INTEGER NOT NULL, 
	event_type VARCHAR(64), 
	PRIMARY KEY (event_type_id)
);

-- table: events
CREATE TABLE events (
	event_id INTEGER NOT NULL, 
	event_type CHAR(0), 
	event_data CHAR(0), 
	origin CHAR(0), 
	origin_idx SMALLINT, 
	time_fired CHAR(0), 
	time_fired_ts FLOAT, 
	context_id CHAR(0), 
	context_user_id CHAR(0), 
	context_parent_id CHAR(0), 
	data_id INTEGER, 
	context_id_bin BLOB, 
	context_user_id_bin BLOB, 
	context_parent_id_bin BLOB, 
	event_type_id INTEGER, 
	PRIMARY KEY (event_id), 
	FOREIGN KEY(data_id) REFERENCES event_data (data_id), 
	FOREIGN KEY(event_type_id) REFERENCES event_types (event_type_id)
);

-- table: migration_changes
CREATE TABLE migration_changes (
	migration_id VARCHAR(255) NOT NULL, 
	version SMALLINT NOT NULL, 
	PRIMARY KEY (migration_id)
);

-- table: recorder_runs
CREATE TABLE recorder_runs (
	run_id INTEGER NOT NULL, 
	start DATETIME NOT NULL, 
	"end" DATETIME, 
	closed_incorrect BOOLEAN NOT NULL, 
	created DATETIME NOT NULL, 
	PRIMARY KEY (run_id)
);

-- table: schema_changes
CREATE TABLE schema_changes (
	change_id INTEGER NOT NULL, 
	schema_version INTEGER, 
	changed DATETIME NOT NULL, 
	PRIMARY KEY (change_id)
);

-- table: state_attributes
CREATE TABLE state_attributes (
	attributes_id INTEGER NOT NULL, 
	hash BIGINT, 
	shared_attrs TEXT, 
	PRIMARY KEY (attributes_id)
);

-- table: states
CREATE TABLE states (
	state_id INTEGER NOT NULL, 
	entity_id CHAR(0), 
	state VARCHAR(255), 
	attributes CHAR(0), 
	event_id SMALLINT, 
	last_changed CHAR(0), 
	last_changed_ts FLOAT, 
	last_reported_ts FLOAT, 
	last_updated CHAR(0), 
	last_updated_ts FLOAT, 
	old_state_id INTEGER, 
	attributes_id INTEGER, 
	context_id CHAR(0), 
	context_user_id CHAR(0), 
	context_parent_id CHAR(0), 
	origin_idx SMALLINT, 
	context_id_bin BLOB, 
	context_user_id_bin BLOB, 
	context_parent_id_bin BLOB, 
	metadata_id INTEGER, 
	PRIMARY KEY (state_id), 
	FOREIGN KEY(old_state_id) REFERENCES states (state_id), 
	FOREIGN KEY(attributes_id) REFERENCES state_attributes (attributes_id), 
	FOREIGN KEY(metadata_id) REFERENCES states_meta (metadata_id)
);

-- table: states_meta
CREATE TABLE states_meta (
	metadata_id INTEGER NOT NULL, 
	entity_id VARCHAR(255), 
	PRIMARY KEY (metadata_id)
);

-- table: statistics
CREATE TABLE statistics (
	id INTEGER NOT NULL, 
	created CHAR(0), 
	created_ts FLOAT, 
	metadata_id INTEGER, 
	start CHAR(0), 
	start_ts FLOAT, 
	mean FLOAT, 
	mean_weight FLOAT, 
	min FLOAT, 
	max FLOAT, 
	last_reset CHAR(0), 
	last_reset_ts FLOAT, 
	state FLOAT, 
	sum FLOAT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(metadata_id) REFERENCES statistics_meta (id) ON DELETE CASCADE
);

-- table: statistics_meta
CREATE TABLE statistics_meta (
	id INTEGER NOT NULL, 
	statistic_id VARCHAR(255), 
	source VARCHAR(32), 
	unit_of_measurement VARCHAR(255), 
	unit_class VARCHAR(255), 
	has_mean BOOLEAN, 
	has_sum BOOLEAN, 
	name VARCHAR(255), 
	mean_type SMALLINT NOT NULL, 
	PRIMARY KEY (id)
);

-- table: statistics_runs
CREATE TABLE statistics_runs (
	run_id INTEGER NOT NULL, 
	start DATETIME NOT NULL, 
	PRIMARY KEY (run_id)
);

-- table: statistics_short_term
CREATE TABLE statistics_short_term (
	id INTEGER NOT NULL, 
	created CHAR(0), 
	created_ts FLOAT, 
	metadata_id INTEGER, 
	start CHAR(0), 
	start_ts FLOAT, 
	mean FLOAT, 
	mean_weight FLOAT, 
	min FLOAT, 
	max FLOAT, 
	last_reset CHAR(0), 
	last_reset_ts FLOAT, 
	state FLOAT, 
	sum FLOAT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(metadata_id) REFERENCES statistics_meta (id) ON DELETE CASCADE
);

-- index: ix_event_data_hash
CREATE INDEX ix_event_data_hash ON event_data (hash);

-- index: ix_event_types_event_type
CREATE UNIQUE INDEX ix_event_types_event_type ON event_types (event_type);

-- index: ix_events_context_id_bin
CREATE INDEX ix_events_context_id_bin ON events (context_id_bin);

-- index: ix_events_data_id
CREATE INDEX ix_events_data_id ON events (data_id);

-- index: ix_events_event_type_id_time_fired_ts
CREATE INDEX ix_events_event_type_id_time_fired_ts ON events (event_type_id, time_fired_ts);

-- index: ix_events_time_fired_ts
CREATE INDEX ix_events_time_fired_ts ON events (time_fired_ts);

-- index: ix_recorder_runs_start_end
CREATE INDEX ix_recorder_runs_start_end ON recorder_runs (start, "end");

-- index: ix_state_attributes_hash
CREATE INDEX ix_state_attributes_hash ON state_attributes (hash);

-- index: ix_states_attributes_id
CREATE INDEX ix_states_attributes_id ON states (attributes_id);

-- index: ix_states_context_id_bin
CREATE INDEX ix_states_context_id_bin ON states (context_id_bin);

-- index: ix_states_last_updated_ts
CREATE INDEX ix_states_last_updated_ts ON states (last_updated_ts);

-- index: ix_states_meta_entity_id
CREATE UNIQUE INDEX ix_states_meta_entity_id ON states_meta (entity_id);

-- index: ix_states_metadata_id_last_updated_ts
CREATE INDEX ix_states_metadata_id_last_updated_ts ON states (metadata_id, last_updated_ts);

-- index: ix_states_old_state_id
CREATE INDEX ix_states_old_state_id ON states (old_state_id);

-- index: ix_statistics_meta_statistic_id
CREATE UNIQUE INDEX ix_statistics_meta_statistic_id ON statistics_meta (statistic_id);

-- index: ix_statistics_runs_start
CREATE INDEX ix_statistics_runs_start ON statistics_runs (start);

-- index: ix_statistics_short_term_start_ts
CREATE INDEX ix_statistics_short_term_start_ts ON statistics_short_term (start_ts);

-- index: ix_statistics_short_term_statistic_id_start_ts
CREATE UNIQUE INDEX ix_statistics_short_term_statistic_id_start_ts ON statistics_short_term (metadata_id, start_ts);

-- index: ix_statistics_start_ts
CREATE INDEX ix_statistics_start_ts ON statistics (start_ts);

-- index: ix_statistics_statistic_id_start_ts
CREATE UNIQUE INDEX ix_statistics_statistic_id_start_ts ON statistics (metadata_id, start_ts);

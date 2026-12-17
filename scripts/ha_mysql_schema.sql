-- Home Assistant recorder MySQL schema (HA 2026.11/2026.12, schema version 53).
-- Generated from a database created by Home Assistant Core 2026.12.2;
-- used by scripts/export_clickhouse_sql.py (MySQL target) and round-trip tests.

SET FOREIGN_KEY_CHECKS=0;

CREATE TABLE `event_data` (
  `data_id` bigint NOT NULL AUTO_INCREMENT,
  `hash` int unsigned DEFAULT NULL,
  `shared_data` longtext COLLATE utf8mb4_bin,
  PRIMARY KEY (`data_id`),
  KEY `ix_event_data_hash` (`hash`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `event_types` (
  `event_type_id` bigint NOT NULL AUTO_INCREMENT,
  `event_type` varchar(64) COLLATE utf8mb4_bin DEFAULT NULL,
  PRIMARY KEY (`event_type_id`),
  UNIQUE KEY `ix_event_types_event_type` (`event_type`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `events` (
  `event_id` bigint NOT NULL AUTO_INCREMENT,
  `event_type` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `event_data` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `origin` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `origin_idx` smallint DEFAULT NULL,
  `time_fired` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `time_fired_ts` double DEFAULT NULL,
  `context_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `context_user_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `context_parent_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `data_id` bigint DEFAULT NULL,
  `context_id_bin` tinyblob,
  `context_user_id_bin` tinyblob,
  `context_parent_id_bin` tinyblob,
  `event_type_id` bigint DEFAULT NULL,
  PRIMARY KEY (`event_id`),
  KEY `ix_events_time_fired_ts` (`time_fired_ts`),
  KEY `ix_events_context_id_bin` (`context_id_bin`(16)),
  KEY `ix_events_data_id` (`data_id`),
  KEY `ix_events_event_type_id_time_fired_ts` (`event_type_id`,`time_fired_ts`),
  CONSTRAINT `events_ibfk_1` FOREIGN KEY (`data_id`) REFERENCES `event_data` (`data_id`),
  CONSTRAINT `events_ibfk_2` FOREIGN KEY (`event_type_id`) REFERENCES `event_types` (`event_type_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `migration_changes` (
  `migration_id` varchar(255) COLLATE utf8mb4_bin NOT NULL,
  `version` smallint NOT NULL,
  PRIMARY KEY (`migration_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `recorder_runs` (
  `run_id` bigint NOT NULL AUTO_INCREMENT,
  `start` datetime(6) NOT NULL,
  `end` datetime(6) DEFAULT NULL,
  `closed_incorrect` tinyint(1) NOT NULL,
  `created` datetime(6) NOT NULL,
  PRIMARY KEY (`run_id`),
  KEY `ix_recorder_runs_start_end` (`start`,`end`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `schema_changes` (
  `change_id` bigint NOT NULL AUTO_INCREMENT,
  `schema_version` int DEFAULT NULL,
  `changed` datetime(6) NOT NULL,
  PRIMARY KEY (`change_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `state_attributes` (
  `attributes_id` bigint NOT NULL AUTO_INCREMENT,
  `hash` int unsigned DEFAULT NULL,
  `shared_attrs` longtext COLLATE utf8mb4_bin,
  PRIMARY KEY (`attributes_id`),
  KEY `ix_state_attributes_hash` (`hash`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `states` (
  `state_id` bigint NOT NULL AUTO_INCREMENT,
  `entity_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `state` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `attributes` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `event_id` smallint DEFAULT NULL,
  `last_changed` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `last_changed_ts` double DEFAULT NULL,
  `last_reported_ts` double DEFAULT NULL,
  `last_updated` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `last_updated_ts` double DEFAULT NULL,
  `old_state_id` bigint DEFAULT NULL,
  `attributes_id` bigint DEFAULT NULL,
  `context_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `context_user_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `context_parent_id` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `origin_idx` smallint DEFAULT NULL,
  `context_id_bin` tinyblob,
  `context_user_id_bin` tinyblob,
  `context_parent_id_bin` tinyblob,
  `metadata_id` bigint DEFAULT NULL,
  PRIMARY KEY (`state_id`),
  KEY `ix_states_attributes_id` (`attributes_id`),
  KEY `ix_states_last_updated_ts` (`last_updated_ts`),
  KEY `ix_states_context_id_bin` (`context_id_bin`(16)),
  KEY `ix_states_metadata_id_last_updated_ts` (`metadata_id`,`last_updated_ts`),
  KEY `ix_states_old_state_id` (`old_state_id`),
  CONSTRAINT `states_ibfk_1` FOREIGN KEY (`old_state_id`) REFERENCES `states` (`state_id`),
  CONSTRAINT `states_ibfk_2` FOREIGN KEY (`attributes_id`) REFERENCES `state_attributes` (`attributes_id`),
  CONSTRAINT `states_ibfk_3` FOREIGN KEY (`metadata_id`) REFERENCES `states_meta` (`metadata_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `states_meta` (
  `metadata_id` bigint NOT NULL AUTO_INCREMENT,
  `entity_id` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  PRIMARY KEY (`metadata_id`),
  UNIQUE KEY `ix_states_meta_entity_id` (`entity_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `statistics` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `created` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `created_ts` double DEFAULT NULL,
  `metadata_id` bigint DEFAULT NULL,
  `start` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `start_ts` double DEFAULT NULL,
  `mean` double DEFAULT NULL,
  `mean_weight` double DEFAULT NULL,
  `min` double DEFAULT NULL,
  `max` double DEFAULT NULL,
  `last_reset` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `last_reset_ts` double DEFAULT NULL,
  `state` double DEFAULT NULL,
  `sum` double DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `ix_statistics_statistic_id_start_ts` (`metadata_id`,`start_ts`),
  KEY `ix_statistics_start_ts` (`start_ts`),
  CONSTRAINT `statistics_ibfk_1` FOREIGN KEY (`metadata_id`) REFERENCES `statistics_meta` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `statistics_meta` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `statistic_id` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `source` varchar(32) COLLATE utf8mb4_bin DEFAULT NULL,
  `unit_of_measurement` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `unit_class` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `has_mean` tinyint(1) DEFAULT NULL,
  `has_sum` tinyint(1) DEFAULT NULL,
  `name` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `mean_type` smallint NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `ix_statistics_meta_statistic_id` (`statistic_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `statistics_runs` (
  `run_id` bigint NOT NULL AUTO_INCREMENT,
  `start` datetime(6) NOT NULL,
  PRIMARY KEY (`run_id`),
  KEY `ix_statistics_runs_start` (`start`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE `statistics_short_term` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `created` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `created_ts` double DEFAULT NULL,
  `metadata_id` bigint DEFAULT NULL,
  `start` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `start_ts` double DEFAULT NULL,
  `mean` double DEFAULT NULL,
  `mean_weight` double DEFAULT NULL,
  `min` double DEFAULT NULL,
  `max` double DEFAULT NULL,
  `last_reset` char(0) COLLATE utf8mb4_bin DEFAULT NULL,
  `last_reset_ts` double DEFAULT NULL,
  `state` double DEFAULT NULL,
  `sum` double DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `ix_statistics_short_term_statistic_id_start_ts` (`metadata_id`,`start_ts`),
  KEY `ix_statistics_short_term_start_ts` (`start_ts`),
  CONSTRAINT `statistics_short_term_ibfk_1` FOREIGN KEY (`metadata_id`) REFERENCES `statistics_meta` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

SET FOREIGN_KEY_CHECKS=1;

from __future__ import annotations

import sqlite3

from magic_glass_box.db import Database


def drop_baseline_review(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        DROP TABLE IF EXISTS baseline_policy_pins;
        DROP TABLE IF EXISTS baseline_deferred_targets;
        DROP TABLE IF EXISTS baseline_amendment_decisions;
        DROP TABLE IF EXISTS baseline_amendments;
        DROP TABLE IF EXISTS baseline_dispositions;
    """)


def drop_baseline_dispatch(connection: sqlite3.Connection) -> None:
    """Restore the schema 67 selection key before seeding a historical database."""
    drop_baseline_review(connection)
    connection.executescript("""
        DROP TABLE IF EXISTS baseline_acknowledgements;
        DROP TABLE IF EXISTS baseline_notices;
        DROP VIEW IF EXISTS baseline_notice_targets;
        DROP VIEW IF EXISTS baseline_run_sources;
        DROP VIEW IF EXISTS baseline_changes;
        DROP INDEX IF EXISTS baseline_change_history;
        DROP INDEX IF EXISTS work_planning_selection_exact;
        CREATE UNIQUE INDEX work_planning_selection_exact
            ON work_planning_selections(
                work_item_version_id, context_version_id, source_revision,
                planner_profile_version_id, configuration_version_id, thread_generation
            );
    """)


def drop_krab_recovery(connection: sqlite3.Connection) -> None:
    """Remove v66 and later objects before a fixture rewinds the schema version."""
    drop_baseline_dispatch(connection)
    connection.executescript("""
        DROP TABLE IF EXISTS project_recovery_activations;
        DROP TABLE IF EXISTS krab_interaction_replies;
        DROP TABLE IF EXISTS krab_reply_holds;
        DROP TABLE IF EXISTS krab_receipts;
        DROP TABLE IF EXISTS krab_operations;
        DROP TABLE IF EXISTS krab_claim_uses;
        DROP TABLE IF EXISTS krab_inventories;
    """)


class LegacyProjectWriter(Database):
    """Seed pre-v65 fixtures with the old single-scope project lookup.

    TEMP views belong only to the writer connection. The migration sees the
    original schema on a fresh connection, without any compatibility objects.
    """

    def connect(self) -> sqlite3.Connection:
        connection = super().connect()
        connection.execute(
            "CREATE TEMP VIEW current_projects AS "
            "SELECT *, id AS public_id, 1 AS scope_generation FROM projects"
        )
        return connection


def downgrade_workflow_policy_activation(connection: sqlite3.Connection) -> None:
    work_planning = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
        "AND name = 'work_planning_selections'"
    ).fetchone()
    if work_planning is not None:
        drop_krab_recovery(connection)
        connection.executescript(
            """
            DROP TRIGGER IF EXISTS project_first_generation;
            DROP VIEW IF EXISTS frozen_projects;
            DROP TABLE IF EXISTS project_recovery_confirmations;
            DROP TABLE IF EXISTS project_recovery_events;
            DROP TABLE IF EXISTS recovery_authority_versions;
            DROP TABLE IF EXISTS project_generations;
            DROP TABLE IF EXISTS baseline_decisions;
            DROP TABLE IF EXISTS baseline_authority_versions;
            DROP TABLE IF EXISTS project_observations;
            DROP TABLE IF EXISTS workflow_plan_bindings;
            DROP INDEX IF EXISTS supervisor_action_planning;
            DROP TRIGGER IF EXISTS work_planning_extension_immutable_delete;
            DROP TRIGGER IF EXISTS work_planning_extension_immutable_update;
            DROP TRIGGER IF EXISTS work_planning_ruling_no_delete;
            DROP TRIGGER IF EXISTS work_planning_ruling_resolved_immutable;
            DROP TRIGGER IF EXISTS work_planning_ruling_identity_immutable;
            DROP TRIGGER IF EXISTS work_planning_run_binding_immutable_delete;
            DROP TRIGGER IF EXISTS work_planning_run_binding_immutable_update;
            DROP TABLE IF EXISTS work_planning_correction_extensions;
            DROP TABLE IF EXISTS work_planning_rulings;
            DROP TABLE IF EXISTS work_planning_run_bindings;
            DROP TRIGGER IF EXISTS work_planning_event_immutable_delete;
            DROP TRIGGER IF EXISTS work_planning_event_immutable_update;
            DROP TRIGGER IF EXISTS work_plan_disposition_immutable_delete;
            DROP TRIGGER IF EXISTS work_plan_disposition_immutable_update;
            DROP TRIGGER IF EXISTS work_plan_immutable_delete;
            DROP TRIGGER IF EXISTS work_plan_immutable_update;
            DROP TRIGGER IF EXISTS work_readiness_immutable_delete;
            DROP TRIGGER IF EXISTS work_readiness_immutable_update;
            DROP TRIGGER IF EXISTS work_planning_selection_no_delete;
            DROP TRIGGER IF EXISTS work_planning_selection_identity_immutable;
            DROP TRIGGER IF EXISTS work_planning_authority_immutable_delete;
            DROP TRIGGER IF EXISTS work_planning_authority_immutable_update;
            DROP TABLE IF EXISTS work_planning_events;
            DROP TABLE IF EXISTS work_plan_dispositions;
            DROP TABLE IF EXISTS work_plans;
            DROP TABLE IF EXISTS work_readiness_assessments;
            DROP TABLE IF EXISTS work_planning_selections;
            DROP TABLE IF EXISTS work_planning_authority_versions;
            """
        )
    worker_storage = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
        "AND name = 'worker_storage_pools'"
    ).fetchone()
    if worker_storage is not None:
        connection.executescript(
            """
            DROP TRIGGER IF EXISTS worker_storage_reservation_event_immutable_delete;
            DROP TRIGGER IF EXISTS worker_storage_reservation_event_immutable_update;
            DROP TRIGGER IF EXISTS worker_storage_pool_event_immutable_delete;
            DROP TRIGGER IF EXISTS worker_storage_pool_event_immutable_update;
            DROP TRIGGER IF EXISTS worker_storage_reservation_identity_immutable;
            DROP TRIGGER IF EXISTS worker_storage_pool_identity_immutable;
            DROP INDEX IF EXISTS worker_storage_reservation_pool_state;
            DROP TABLE IF EXISTS worker_storage_reservation_events;
            DROP TABLE IF EXISTS worker_storage_reservations;
            DROP TABLE IF EXISTS worker_storage_pool_events;
            DROP TABLE IF EXISTS worker_storage_pools;
            """
        )
    krab_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(krab_instances)")
    }
    if "schema_contract" in krab_columns:
        connection.executescript(
            """
            DROP TRIGGER IF EXISTS krab_instance_contract_event_immutable_delete;
            DROP TRIGGER IF EXISTS krab_instance_contract_event_immutable_update;
            DROP TABLE IF EXISTS krab_instance_contract_events;
            ALTER TABLE krab_instances DROP COLUMN contract_version;
            ALTER TABLE krab_instances DROP COLUMN schema_contract;
            """
        )
    attempt_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(run_attempts)")
    }
    if "failure_class" in attempt_columns:
        connection.execute("ALTER TABLE run_attempts DROP COLUMN failure_class")
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(workflow_executions)")
    }
    if "workflow_activation_version_id" not in columns:
        return
    connection.executescript(
        """
        PRAGMA foreign_keys = OFF;
        DROP TRIGGER IF EXISTS workflow_correction_ceiling_extension_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_correction_ceiling_extension_immutable_update;
        DROP INDEX IF EXISTS workflow_correction_ceiling_execution;
        DROP TABLE IF EXISTS workflow_correction_ceiling_extensions;
        DROP TRIGGER IF EXISTS workflow_closeout_proof_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_closeout_proof_immutable_update;
        DROP TRIGGER IF EXISTS workflow_closeout_obligation_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_closeout_obligation_transition;
        DROP TRIGGER IF EXISTS workflow_closeout_obligation_identity_immutable;
        DROP TRIGGER IF EXISTS workflow_closeout_declaration_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_closeout_declaration_immutable_update;
        DROP INDEX IF EXISTS workflow_closeout_obligation_execution;
        DROP INDEX IF EXISTS workflow_closeout_obligation_state_deadline;
        DROP TABLE IF EXISTS workflow_closeout_proofs;
        DROP TABLE IF EXISTS workflow_closeout_obligations;
        DROP TABLE IF EXISTS workflow_closeout_declarations;
        DROP TRIGGER IF EXISTS workflow_provider_target_origin_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_provider_target_origin_immutable_update;
        DROP TRIGGER IF EXISTS workflow_provider_effect_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_provider_effect_identity_immutable;
        DROP TRIGGER IF EXISTS workflow_provider_intent_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_provider_intent_immutable_update;
        DROP TRIGGER IF EXISTS integration_target_hold_immutable_delete;
        DROP TRIGGER IF EXISTS integration_target_hold_identity_immutable;
        DROP TRIGGER IF EXISTS workflow_provider_landing_proof_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_provider_landing_proof_immutable_update;
        DROP INDEX IF EXISTS integration_target_hold_execution;
        DROP INDEX IF EXISTS integration_target_one_open_hold;
        DROP INDEX IF EXISTS workflow_provider_landing_proof_status;
        DROP INDEX IF EXISTS workflow_provider_effect_state;
        DROP TABLE IF EXISTS workflow_provider_target_origins;
        DROP TABLE IF EXISTS workflow_provider_effects;
        DROP TABLE IF EXISTS workflow_provider_intents;
        DROP TABLE IF EXISTS integration_target_holds;
        DROP TABLE IF EXISTS workflow_provider_landing_proofs;
        DROP TRIGGER IF EXISTS workflow_reviewer_measurement_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_reviewer_measurement_immutable_update;
        DROP INDEX IF EXISTS workflow_reviewer_measurement_attempt;
        DROP INDEX IF EXISTS workflow_reviewer_measurement_policy;
        DROP TABLE IF EXISTS workflow_reviewer_measurements;
        DROP TRIGGER IF EXISTS workflow_wake_availability_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_wake_availability_immutable_update;
        DROP INDEX IF EXISTS workflow_wake_availability_latest;
        DROP TABLE IF EXISTS workflow_wake_availability_observations;
        DROP TRIGGER IF EXISTS workflow_manual_wake_event_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_manual_wake_event_immutable_update;
        DROP TRIGGER IF EXISTS workflow_manual_wake_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_manual_wake_identity_immutable;
        DROP INDEX IF EXISTS workflow_manual_wake_recipient_state;
        DROP INDEX IF EXISTS workflow_manual_wake_activation;
        DROP INDEX IF EXISTS workflow_manual_wake_execution;
        DROP TABLE IF EXISTS workflow_manual_wake_events;
        DROP TABLE IF EXISTS workflow_manual_wakes;
        DROP TRIGGER IF EXISTS workflow_execution_activation_immutable;
        DROP INDEX IF EXISTS workflow_execution_activation;
        ALTER TABLE workflow_executions
            DROP COLUMN workflow_activation_version_id;
        DROP TRIGGER IF EXISTS workflow_activation_capability_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_activation_capability_immutable_update;
        DROP TRIGGER IF EXISTS workflow_activation_version_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_activation_version_immutable_update;
        DROP TRIGGER IF EXISTS workflow_activation_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_activation_identity_immutable;
        DROP TRIGGER IF EXISTS workflow_policy_immutable_delete;
        DROP TRIGGER IF EXISTS workflow_policy_immutable_update;
        DROP TABLE workflow_activation_capability_bindings;
        DROP TABLE workflow_activation_versions;
        DROP TABLE workflow_activations;
        DROP TABLE workflow_policies;
        PRAGMA foreign_keys = ON;
        """
    )

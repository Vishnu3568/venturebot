"""Comprehensive test suite for Adapter Gating & Local Dispatch Boundary Foundation.

Step 90.16.10A Implementation Verification:
- Section 1: SAFE_MODE Enforcement & Lowest-Level Blocking
- Section 2: Operator Session & RBAC Role Authorization
- Section 3: Durable Intent State & Replay / Duplicate Prevention
- Section 4: Capability Cryptographic Verification & Expiration
- Section 5: Exact Request Parameter Binding Enforcement
- Section 6: Deployment Tier & Budget Guardrails
- Section 7: Concurrent Execution Reservation & Mutual Exclusion
- Section 8: Financial Ledger & External Network Boundary Invariants
"""

from __future__ import annotations

import os
import secrets
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Generator
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from venturebot.database.connection import init_db
from venturebot.database.models import (
    Base,
    CapitalTransactionORM,
    ExperimentORM,
    MutationCapabilityORM,
    MutationIntentLedgerORM,
    OperatorORM,
    OpportunityORM,
)
from venturebot.env import is_safe_mode
from venturebot.security.auth import (
    bootstrap_initial_admin,
    create_operator,
)
from venturebot.security.capability import (
    CapabilityRequest,
    issue_capability,
)
from venturebot.security.crypto import generate_sha256_digest
from venturebot.security.dispatch_gate import (
    MAX_DISPATCH_BUDGET,
    REJECTION_ACCOUNT_INACTIVE,
    REJECTION_BINDING_MISMATCH,
    REJECTION_CAPABILITY_EXPIRED,
    REJECTION_CAPABILITY_NOT_CONSUMED,
    REJECTION_CAPABILITY_NOT_FOUND,
    REJECTION_DUPLICATE_AUTHORIZATION,
    REJECTION_INTENT_NOT_FOUND,
    REJECTION_INVALID_BUDGET,
    REJECTION_INVALID_INTENT_STATE,
    REJECTION_INVALID_SESSION,
    REJECTION_INVALID_SIGNATURE,
    REJECTION_OPERATOR_MISMATCH,
    REJECTION_SAFE_MODE,
    REJECTION_TICKET_INTENT_MISMATCH,
    REJECTION_UNAUTHORIZED_ROLE,
    REJECTION_UNSUPPORTED_TIER,
    DispatchBindingMismatchError,
    DispatchGateDecision,
    DispatchGateError,
    DispatchGateRejectionError,
    DispatchGateRequest,
    DuplicateDispatchAuthorizationError,
    SafeModeBlockedError,
    authorize_dispatch,
    evaluate_dispatch_gate,
)
from venturebot.security.intent import (
    INTENT_STATE_APPROVAL_CONSUMED,
    INTENT_STATE_MUTATION_CONFIRMED,
    INTENT_STATE_MUTATION_DISPATCHING,
    create_mutation_intent,
    transition_to_dispatching,
)
from venturebot.security.rbac import (
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
)
from venturebot.security.session import create_session, revoke_session


@pytest.fixture
def test_signing_key() -> bytes:
    """Generate an ephemeral 256-bit symmetric signing key."""
    return secrets.token_bytes(32)


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated, file-free in-memory SQLite database session."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def test_environment(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Bootstrap admin, create operator, viewer, opportunity, and experiment."""
    bootstrap_token = "valid_bootstrap_token_12345"
    monkeypatch.setenv("VENTUREBOT_BOOTSTRAP_TOKEN", bootstrap_token)

    admin = bootstrap_initial_admin(
        db_session,
        username="sec_admin",
        password="AdminPassword123!",
        bootstrap_token=bootstrap_token,
    )

    operator = create_operator(
        db_session,
        username="pilot_operator",
        password="OperatorPassword123!",
        creator_operator=admin,
        role=ROLE_OPERATOR,
    )

    viewer = create_operator(
        db_session,
        username="read_viewer",
        password="ViewerPassword123!",
        creator_operator=admin,
        role=ROLE_VIEWER,
    )

    opportunity = OpportunityORM(
        title="Dispatch Gate Test Opportunity",
        description="Opportunity for dispatch boundary testing",
        category="digital",
    )
    db_session.add(opportunity)
    db_session.flush()

    experiment = ExperimentORM(
        opportunity_id=opportunity.id,
        hypothesis="H_gate",
        objective="O_gate",
        channel="meta",
        monetization_method="direct",
        allocated_budget=Decimal("200.00"),
        max_allowed_spend=Decimal("200.00"),
        success_criteria="C_gate",
        failure_criteria="F_gate",
    )
    db_session.add(experiment)
    db_session.commit()

    _, op_token = create_session(db_session, operator)
    _, admin_token = create_session(db_session, admin)
    _, viewer_token = create_session(db_session, viewer)

    return {
        "admin": admin,
        "operator": operator,
        "viewer": viewer,
        "operator_token": op_token,
        "admin_token": admin_token,
        "viewer_token": viewer_token,
        "operator_password": "OperatorPassword123!",
        "experiment": experiment,
    }


def make_standard_setup(
    db_session: Session,
    env: dict[str, Any],
    signing_key: bytes,
    *,
    tier: str = "ADSET",
    op: str = "DEPLOY_RECOVERY_ADSET_DORMANT",
    body: bytes = b'{"name":"VB-EXP-1-ADSET-v2","status":"PAUSED"}',
    budget: Decimal = Decimal("200.00"),
) -> tuple[MutationIntentLedgerORM, str, DispatchGateRequest]:
    """Helper to set up a valid intent and corresponding DispatchGateRequest."""
    digest = generate_sha256_digest(body)
    req = CapabilityRequest(
        experiment_id=env["experiment"].id,
        target_tier=tier,
        exact_operation=op,
        expected_parent_id="120252176243860380",
        replacement_name="VB-EXP-1-ADSET-v2",
        target_endpoint="/act_12345/adsets",
        http_method="POST",
        parameters_digest=digest,
        budget_ceiling_amount=budget,
        budget_ceiling_currency="INR",
        validity_duration_seconds=300,
    )
    cap_orm, signed_ticket = issue_capability(
        db_session,
        env["operator_token"],
        env["operator_password"],
        req,
        signing_key=signing_key,
    )
    intent = create_mutation_intent(
        db_session,
        signed_ticket,
        signing_key=signing_key,
        initial_state=INTENT_STATE_APPROVAL_CONSUMED,
    )

    gate_request = DispatchGateRequest(
        session_token=env["operator_token"],
        intent_id=intent.id,
        signed_ticket=signed_ticket,
        experiment_id=env["experiment"].id,
        target_tier=tier,
        exact_operation=op,
        target_endpoint="/act_12345/adsets",
        http_method="POST",
        request_body=body,
        proposed_budget=budget,
    )
    return intent, signed_ticket, gate_request


# ==============================================================================
# SECTION 1: SAFE_MODE ENFORCEMENT
# ==============================================================================

class TestDispatchGateSafeMode:
    """Verify that SAFE_MODE blocks dispatch authorization unconditionally."""

    def test_safe_mode_evaluates_to_rejection(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """When SAFE_MODE is active, evaluate_dispatch_gate returns is_authorized=False."""
        assert is_safe_mode() is True
        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)

        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_SAFE_MODE
        assert "VENTUREBOT_SAFE_MODE=true is active" in decision.reason
        assert decision.intent_id == intent.id

        # Intent state MUST remain 'APPROVAL_CONSUMED', not DISPATCHING!
        db_session.refresh(intent)
        assert intent.state == INTENT_STATE_APPROVAL_CONSUMED

    def test_safe_mode_raises_safe_mode_blocked_error(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """authorize_dispatch raises SafeModeBlockedError when SAFE_MODE is active."""
        assert is_safe_mode() is True
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        with pytest.raises(SafeModeBlockedError, match="SAFE_MODE_ENFORCED"):
            authorize_dispatch(db_session, gate_req, signing_key=test_signing_key)

    def test_safe_mode_false_allows_authorization(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """When SAFE_MODE is mocked to False, all other checks pass and reservation succeeds."""
        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        with patch("venturebot.security.dispatch_gate.is_safe_mode", return_value=False):
            decision = authorize_dispatch(db_session, gate_req, signing_key=test_signing_key)

        assert decision.is_authorized is True
        assert decision.rejection_code is None
        assert "authorized for local adapter dispatch boundary" in decision.reason

        # Intent must now be durably transitioned to 'MUTATION_DISPATCHING'
        db_session.refresh(intent)
        assert intent.state == INTENT_STATE_MUTATION_DISPATCHING


# ==============================================================================
# SECTION 2: OPERATOR SESSION & RBAC AUTHORIZATION
# ==============================================================================

class TestDispatchGateOperatorAuthorization:
    """Verify session, operator identity, and role constraints."""

    def test_invalid_session_token_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Bogus session token is rejected with INVALID_SESSION."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        bad_req = DispatchGateRequest(
            session_token="non_existent_session_token_xyz",
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, bad_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_SESSION

    def test_revoked_session_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Revoked session token is rejected with INVALID_SESSION."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        revoke_session(db_session, test_environment["operator_token"])

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_SESSION

    def test_unauthorized_role_viewer_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """ROLE_VIEWER lacks PERM_MUTATION_EXECUTE and is rejected with UNAUTHORIZED_ROLE."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        viewer_req = DispatchGateRequest(
            session_token=test_environment["viewer_token"],
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, viewer_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_UNAUTHORIZED_ROLE

    def test_unauthorized_role_admin_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """ROLE_ADMIN lacks PERM_MUTATION_EXECUTE and is rejected with UNAUTHORIZED_ROLE."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        admin_req = DispatchGateRequest(
            session_token=test_environment["admin_token"],
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, admin_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_UNAUTHORIZED_ROLE

    def test_inactive_operator_account_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Disabled operator account is rejected with ACCOUNT_INACTIVE."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        op: OperatorORM = test_environment["operator"]
        op.is_active = False
        db_session.commit()

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_ACCOUNT_INACTIVE

    def test_operator_identity_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Operator A attempting to dispatch a ticket issued for Operator B is rejected."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        # Create second operator
        op2 = create_operator(
            db_session,
            username="second_operator",
            password="Password123!",
            creator_operator=test_environment["admin"],
            role=ROLE_OPERATOR,
        )
        _, op2_token = create_session(db_session, op2)

        op2_req = DispatchGateRequest(
            session_token=op2_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, op2_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_OPERATOR_MISMATCH


# ==============================================================================
# SECTION 3: DURABLE INTENT STATE & DUPLICATE PREVENTION
# ==============================================================================

class TestDispatchGateIntentState:
    """Verify intent lookup, state validation, and duplicate authorization rejection."""

    def test_missing_intent_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Non-existent intent ID is rejected with INTENT_NOT_FOUND."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        missing_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=uuid.uuid4(),
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, missing_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INTENT_NOT_FOUND

    def test_intent_already_dispatching_rejected_duplicate(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Intent already in MUTATION_DISPATCHING is rejected with DUPLICATE_AUTHORIZATION."""
        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        transition_to_dispatching(db_session, intent.id)

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_DUPLICATE_AUTHORIZATION

    def test_intent_in_terminal_state_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Intent in MUTATION_CONFIRMED is rejected with INVALID_INTENT_STATE."""
        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        intent.state = INTENT_STATE_MUTATION_CONFIRMED
        db_session.commit()

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_INTENT_STATE


# ==============================================================================
# SECTION 4: CAPABILITY CRYPTOGRAPHY & RESTING STATE
# ==============================================================================

class TestDispatchGateCapabilityValidation:
    """Verify ticket cryptographic signature, resting state, and expiration."""

    def test_tampered_ticket_signature_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Tampered ticket signature is rejected with INVALID_SIGNATURE."""
        _, signed_ticket, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        payload_part, sig_part = signed_ticket.split(".")
        tampered_sig = ("0" if sig_part[0] != "0" else "1") + sig_part[1:]
        tampered_ticket = f"{payload_part}.{tampered_sig}"

        tampered_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=tampered_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, tampered_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_SIGNATURE

    def test_expired_ticket_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Capability past its expires_at is rejected with CAPABILITY_EXPIRED."""
        past_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        now = datetime.now(timezone.utc)
        body = b'{"name":"VB-EXP-1-ADSET-v2","status":"PAUSED"}'
        digest = generate_sha256_digest(body)
        req = CapabilityRequest(
            experiment_id=test_environment["experiment"].id,
            target_tier="ADSET",
            exact_operation="DEPLOY_RECOVERY_ADSET_DORMANT",
            expected_parent_id="120252176243860380",
            replacement_name="VB-EXP-1-ADSET-v2",
            target_endpoint="/act_12345/adsets",
            http_method="POST",
            parameters_digest=digest,
            budget_ceiling_amount=Decimal("200.00"),
            budget_ceiling_currency="INR",
            validity_duration_seconds=300,
        )
        _, signed_ticket = issue_capability(
            db_session,
            test_environment["operator_token"],
            test_environment["operator_password"],
            req,
            signing_key=test_signing_key,
            now=past_time,
        )
        intent = create_mutation_intent(
            db_session,
            signed_ticket,
            signing_key=test_signing_key,
            initial_state=INTENT_STATE_APPROVAL_CONSUMED,
            now=past_time,
        )
        gate_req = DispatchGateRequest(
            session_token=test_environment["operator_token"],
            intent_id=intent.id,
            signed_ticket=signed_ticket,
            experiment_id=test_environment["experiment"].id,
            target_tier="ADSET",
            exact_operation="DEPLOY_RECOVERY_ADSET_DORMANT",
            target_endpoint="/act_12345/adsets",
            http_method="POST",
            request_body=body,
            proposed_budget=Decimal("200.00"),
        )
        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key, now=now)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_CAPABILITY_EXPIRED

    def test_ticket_not_consumed_in_db_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """If capability record is somehow still 'ISSUED' in resting state, gate rejects."""
        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        cap = db_session.get(MutationCapabilityORM, intent.ticket_id)
        assert cap is not None
        cap.status = "ISSUED"
        db_session.commit()

        decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_CAPABILITY_NOT_CONSUMED


# ==============================================================================
# SECTION 5: EXACT PARAMETER BINDINGS
# ==============================================================================

class TestDispatchGateParameterBindings:
    """Verify that all mutable request fields match the signed capability ticket bindings."""

    def test_experiment_id_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Mismatched experiment_id is rejected with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=uuid.uuid4(),
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH

    def test_target_tier_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Mismatched target_tier is rejected with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier="AD",
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH

    def test_operation_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Mismatched exact_operation is rejected with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation="UNAUTHORIZED_OPERATION",
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH

    def test_endpoint_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Mismatched target_endpoint is rejected with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint="/act_different_account/adsets",
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH

    def test_http_method_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Mismatched http_method is rejected with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method="DELETE",
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH

    def test_request_body_digest_mismatch_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Altered request_body payload fails body digest check with BINDING_MISMATCH."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        altered_body = b'{"name":"VB-EXP-1-ADSET-v2","status":"ACTIVE"}'  # Attempt to sneak ACTIVE status
        mismatch_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=altered_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, mismatch_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_BINDING_MISMATCH


# ==============================================================================
# SECTION 6: DEPLOYMENT TIER & BUDGET GUARDRAILS
# ==============================================================================

class TestDispatchGateGuardrails:
    """Verify tier whitelisting and budget ceiling guardrails."""

    def test_unsupported_deployment_tier_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Arbitrary or unsupported deployment tier is rejected with UNSUPPORTED_TIER."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        bad_tier_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier="UNSUPPORTED_TIER_NAME",
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=gate_req.proposed_budget,
        )

        decision = evaluate_dispatch_gate(db_session, bad_tier_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_UNSUPPORTED_TIER

    def test_negative_budget_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Negative budget is rejected with INVALID_BUDGET."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        bad_budget_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=Decimal("-50.00"),
        )

        decision = evaluate_dispatch_gate(db_session, bad_budget_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_BUDGET

    def test_zero_budget_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Zero budget is rejected with INVALID_BUDGET."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        zero_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=Decimal("0.00"),
        )

        decision = evaluate_dispatch_gate(db_session, zero_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_BUDGET

    def test_excessive_budget_rejected(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Budget exceeding maximum ₹200.00 ceiling is rejected with INVALID_BUDGET."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)
        excess_req = DispatchGateRequest(
            session_token=gate_req.session_token,
            intent_id=gate_req.intent_id,
            signed_ticket=gate_req.signed_ticket,
            experiment_id=gate_req.experiment_id,
            target_tier=gate_req.target_tier,
            exact_operation=gate_req.exact_operation,
            target_endpoint=gate_req.target_endpoint,
            http_method=gate_req.http_method,
            request_body=gate_req.request_body,
            proposed_budget=Decimal("200.01"),
        )

        decision = evaluate_dispatch_gate(db_session, excess_req, signing_key=test_signing_key)
        assert decision.is_authorized is False
        assert decision.rejection_code == REJECTION_INVALID_BUDGET


# ==============================================================================
# SECTION 7: CONCURRENT EXECUTION RESERVATION
# ==============================================================================

class TestDispatchGateConcurrency:
    """Verify mutual exclusion across racing callers attempting execution authorization."""

    def test_concurrent_dispatch_authorization_mutual_exclusion(
        self, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Multiple threads race to authorize dispatch for the same intent; exactly ONE succeeds."""
        tmp_dir = tempfile.mkdtemp()
        db_path = os.path.join(tmp_dir, "test_gate_concurrency.db")
        engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 30.0})
        init_db(engine)
        session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        init_sess = session_factory()
        bootstrap_token = "valid_bootstrap_token_12345"
        os.environ["VENTUREBOT_BOOTSTRAP_TOKEN"] = bootstrap_token
        admin = bootstrap_initial_admin(init_sess, "admin", "AdminPass123!", bootstrap_token=bootstrap_token)
        op = create_operator(init_sess, "test_op", "OpPass123!", creator_operator=admin, role=ROLE_OPERATOR)
        opp = OpportunityORM(title="T", description="D", category="c")
        init_sess.add(opp)
        init_sess.flush()
        exp = ExperimentORM(
            opportunity_id=opp.id,
            hypothesis="H",
            objective="O",
            channel="meta",
            monetization_method="direct",
            allocated_budget=Decimal("200.00"),
            max_allowed_spend=Decimal("200.00"),
            success_criteria="S",
            failure_criteria="F",
        )
        init_sess.add(exp)
        init_sess.commit()
        _, op_token = create_session(init_sess, op)

        body = b'{"name":"VB-EXP-1-ADSET-v2"}'
        req = CapabilityRequest(
            experiment_id=exp.id,
            target_tier="ADSET",
            exact_operation="DEPLOY_ADSET",
            expected_parent_id="12345",
            replacement_name="rep",
            target_endpoint="/ep",
            http_method="POST",
            parameters_digest=generate_sha256_digest(body),
            budget_ceiling_amount=Decimal("200.00"),
            budget_ceiling_currency="INR",
            validity_duration_seconds=300,
        )
        cap_orm, signed_ticket = issue_capability(init_sess, op_token, "OpPass123!", req, signing_key=test_signing_key)
        intent = create_mutation_intent(init_sess, signed_ticket, signing_key=test_signing_key)
        intent_id = intent.id
        init_sess.close()

        gate_req = DispatchGateRequest(
            session_token=op_token,
            intent_id=intent_id,
            signed_ticket=signed_ticket,
            experiment_id=exp.id,
            target_tier="ADSET",
            exact_operation="DEPLOY_ADSET",
            target_endpoint="/ep",
            http_method="POST",
            request_body=body,
            proposed_budget=Decimal("200.00"),
        )

        num_threads = 5
        barrier = threading.Barrier(num_threads)
        results: list[dict[str, Any]] = []

        def worker(thread_idx: int) -> None:
            sess = session_factory()
            try:
                barrier.wait(timeout=5.0)
                with patch("venturebot.security.dispatch_gate.is_safe_mode", return_value=False):
                    decision = evaluate_dispatch_gate(sess, gate_req, signing_key=test_signing_key)
                    results.append({
                        "status": "AUTHORIZED" if decision.is_authorized else "REJECTED",
                        "code": decision.rejection_code,
                        "thread": thread_idx,
                    })
            except Exception as err:
                results.append({"status": "ERROR", "error": type(err).__name__, "thread": thread_idx})
            finally:
                sess.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        authorized = [r for r in results if r["status"] == "AUTHORIZED"]
        rejected = [r for r in results if r["status"] == "REJECTED"]

        # Exactly ONE thread got authorized; all other 4 threads got rejected
        assert len(authorized) == 1
        assert len(rejected) == 4

        # All rejected threads report DUPLICATE_AUTHORIZATION
        for r in rejected:
            assert r["code"] == REJECTION_DUPLICATE_AUTHORIZATION

        # Verify DB state: intent is now in MUTATION_DISPATCHING
        verify_sess = session_factory()
        res_intent = verify_sess.get(MutationIntentLedgerORM, intent_id)
        assert res_intent is not None
        assert res_intent.state == INTENT_STATE_MUTATION_DISPATCHING
        verify_sess.close()
        engine.dispose()


# ==============================================================================
# SECTION 8: FINANCIAL LEDGER & NETWORK INVARIANTS
# ==============================================================================

class TestDispatchGateInvariants:
    """Verify zero financial mutations and zero external network execution."""

    def test_zero_capital_transactions_created(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Evaluating the dispatch gate creates zero CapitalTransactionORM rows."""
        _, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        with patch("venturebot.security.dispatch_gate.is_safe_mode", return_value=False):
            evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)

        transactions = db_session.execute(select(CapitalTransactionORM)).scalars().all()
        assert len(transactions) == 0

    def test_no_socket_connections_or_http_requests(
        self, db_session: Session, test_environment: dict[str, Any], test_signing_key: bytes
    ) -> None:
        """Dispatch gate execution makes zero socket or HTTP connections."""
        import socket
        import urllib.request

        intent, _, gate_req = make_standard_setup(db_session, test_environment, test_signing_key)

        with patch.object(socket, "socket", side_effect=AssertionError("Socket opened!")) as mock_socket:
            with patch.object(urllib.request, "urlopen", side_effect=AssertionError("urlopen called!")) as mock_urlopen:
                with patch("venturebot.security.dispatch_gate.is_safe_mode", return_value=False):
                    decision = evaluate_dispatch_gate(db_session, gate_req, signing_key=test_signing_key)

        assert decision.is_authorized is True
        mock_socket.assert_not_called()
        mock_urlopen.assert_not_called()

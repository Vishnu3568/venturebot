"""Adapter Gating and Local Dispatch Boundary Foundation.

Step 90.16.10A Implementation per Step 90.16.5B Security Design:
- Establishes the local security boundary between approved mutation intent and external adapters.
- Evaluates 9 mandatory criteria before an operation may cross the adapter boundary:
  1. Active operator session authorization and RBAC role permissions.
  2. Cryptographically valid capability ticket and resting consumed status.
  3. Operator identity binding (ticket operator == session operator).
  4. Durable mutation intent existence in 'APPROVAL_CONSUMED' state.
  5. Exact parameter bindings (experiment, tier, operation, endpoint, method, body digest).
  6. Deployment tier restrictions (approved tiers: 'CAMPAIGN', 'ADSET', 'CREATIVE', 'AD').
  7. Budget ceiling guardrails (<= ₹200.00, non-negative, finite).
  8. Lowest-level SAFE_MODE enforcement (blocks dispatch when active).
  9. Durable single-use execution reservation preventing duplicate authorization.
- STRICTLY LOCAL & NON-NETWORKING: Zero HTTP requests, zero socket connections, zero Meta API calls.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from venturebot.database.models import (
    MutationCapabilityORM,
    MutationIntentLedgerORM,
    OperatorORM,
)
from venturebot.env import is_safe_mode
from venturebot.security.capability import (
    CapabilityBindingMismatchError,
    CapabilityError,
    CapabilityExpiredError,
    CapabilityInvalidError,
    CapabilityNotFoundError,
    CapabilitySignatureError,
    validate_capability_ticket,
)
from venturebot.security.crypto import (
    AMOUNT_REGEX,
    VALID_TICKET_TIERS,
    generate_sha256_digest,
)
from venturebot.security.intent import (
    INTENT_STATE_APPROVAL_CONSUMED,
    INTENT_STATE_MUTATION_DISPATCHING,
)
from venturebot.security.rbac import (
    AccountInactiveError,
    PERM_MUTATION_EXECUTE,
    ROLE_OPERATOR,
    AuthorizationError,
    SecurityError,
    SessionError,
    has_permission,
)
from venturebot.security.session import validate_session

logger = logging.getLogger(__name__)

# Budget Constants (Step 90.16.5B §5.1 & §8)
MAX_DISPATCH_BUDGET: Final[Decimal] = Decimal("200.00")

# Rejection Codes
REJECTION_SAFE_MODE: Final[str] = "SAFE_MODE_ENFORCED"
REJECTION_INVALID_SESSION: Final[str] = "INVALID_SESSION"
REJECTION_ACCOUNT_INACTIVE: Final[str] = "ACCOUNT_INACTIVE"
REJECTION_UNAUTHORIZED_ROLE: Final[str] = "UNAUTHORIZED_ROLE"
REJECTION_OPERATOR_MISMATCH: Final[str] = "OPERATOR_MISMATCH"
REJECTION_UNSUPPORTED_TIER: Final[str] = "UNSUPPORTED_TIER"
REJECTION_INVALID_BUDGET: Final[str] = "INVALID_BUDGET"
REJECTION_INTENT_NOT_FOUND: Final[str] = "INTENT_NOT_FOUND"
REJECTION_INVALID_INTENT_STATE: Final[str] = "INVALID_INTENT_STATE"
REJECTION_CAPABILITY_NOT_FOUND: Final[str] = "CAPABILITY_NOT_FOUND"
REJECTION_CAPABILITY_NOT_CONSUMED: Final[str] = "CAPABILITY_NOT_CONSUMED"
REJECTION_TICKET_INTENT_MISMATCH: Final[str] = "TICKET_INTENT_MISMATCH"
REJECTION_INVALID_SIGNATURE: Final[str] = "INVALID_SIGNATURE"
REJECTION_CAPABILITY_EXPIRED: Final[str] = "CAPABILITY_EXPIRED"
REJECTION_BINDING_MISMATCH: Final[str] = "BINDING_MISMATCH"
REJECTION_DUPLICATE_AUTHORIZATION: Final[str] = "DUPLICATE_AUTHORIZATION"
REJECTION_DATABASE_ERROR: Final[str] = "DATABASE_ERROR"


# --- Exception Hierarchy ---

class DispatchGateError(SecurityError):
    """Base exception for all dispatch-gate operations."""


class DispatchGateRejectionError(DispatchGateError, AuthorizationError):
    """Raised when an operation is rejected by the dispatch gate."""

    def __init__(self, code: str, reason: str, **context: Any) -> None:
        super().__init__(f"[{code}] {reason}")
        self.code = code
        self.reason = reason
        self.context = context


class SafeModeBlockedError(DispatchGateRejectionError):
    """Raised when dispatch authorization is blocked by SAFE_MODE."""


class DuplicateDispatchAuthorizationError(DispatchGateRejectionError):
    """Raised when an intent has already been authorized or is already dispatching."""


class DispatchBindingMismatchError(DispatchGateRejectionError):
    """Raised when request parameters fail to match signed capability ticket bindings."""


# --- Data Structures ---

@dataclass(frozen=True)
class DispatchGateRequest:
    """Explicit parameters submitted to the dispatch gate for execution boundary authorization.

    All parameters are strictly validated against operator session, signed ticket, and durable intent.
    """

    session_token: str
    intent_id: uuid.UUID | str
    signed_ticket: str
    experiment_id: uuid.UUID | str
    target_tier: str
    exact_operation: str
    target_endpoint: str
    http_method: str
    request_body: bytes
    proposed_budget: Decimal | str


@dataclass(frozen=True)
class DispatchGateDecision:
    """Structured, immutable dispatch authorization decision.

    Communicates whether an operation is authorized to cross the adapter boundary.
    Crucially: This decision DOES NOT claim that any network dispatch or remote mutation has occurred.
    """

    is_authorized: bool
    rejection_code: str | None
    reason: str
    intent_id: uuid.UUID | None = None
    ticket_id: uuid.UUID | None = None
    operator_id: uuid.UUID | None = None
    experiment_id: uuid.UUID | None = None
    target_tier: str | None = None
    exact_operation: str | None = None
    target_endpoint: str | None = None
    http_method: str | None = None
    parameters_digest: str | None = None
    authorized_budget: Decimal | None = None
    decided_at: datetime | None = None


# --- Helper Functions ---

def _as_utc(dt: datetime | None) -> datetime | None:
    """Normalize datetime to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_uuid(val: uuid.UUID | str, param_name: str = "id") -> uuid.UUID:
    """Safely parse UUID string or instance."""
    if isinstance(val, uuid.UUID):
        return val
    if not isinstance(val, str) or not val.strip():
        raise DispatchGateRejectionError("INVALID_UUID", f"Invalid {param_name}: must be a non-empty UUID string.")
    try:
        return uuid.UUID(val.strip())
    except ValueError as err:
        raise DispatchGateRejectionError(
            "INVALID_UUID", f"Invalid {param_name} format {val!r}: must be a valid UUID."
        ) from err


# --- Dispatch Gate Evaluation & Authorization Engine ---

def evaluate_dispatch_gate(
    db_session: Session,
    request: DispatchGateRequest,
    *,
    signing_key: bytes | None = None,
    now: datetime | None = None,
) -> DispatchGateDecision:
    """Evaluate whether an operation is eligible to cross the local dispatch boundary.

    Validates all 9 security criteria fail-closed:
    1. Operator Session & RBAC Permissions.
    2. Deployment Tier Guardrails.
    3. Budget Ceiling Guardrails.
    4. Durable Intent Existence & State.
    5. Capability Cryptographic Validity & Resting State.
    6. Operator Identity Binding.
    7. Exact Request Parameter Bindings.
    8. SAFE_MODE Enforcement.
    9. Durable Single-Use Execution Reservation.

    Args:
        db_session: Active SQLAlchemy session.
        request: Explicit DispatchGateRequest envelope.
        signing_key: Optional explicit 256-bit symmetric signing key bytes.
        now: Optional current UTC datetime override.

    Returns:
        DispatchGateDecision: Structured, immutable authorization decision.
    """
    current_time = _as_utc(now) or datetime.now(timezone.utc)

    # 1. Operator Session & Role Validation
    try:
        session_record, operator = validate_session(db_session, request.session_token, now=current_time)
    except AccountInactiveError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_ACCOUNT_INACTIVE,
            reason=f"Operator account is disabled or inactive: {err}",
            decided_at=current_time,
        )
    except (SessionError, AuthorizationError) as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_SESSION,
            reason=f"Operator session validation failed: {err}",
            decided_at=current_time,
        )

    if not operator.is_active:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_ACCOUNT_INACTIVE,
            reason="Operator account is disabled or inactive.",
            decided_at=current_time,
        )

    if not has_permission(operator.role, PERM_MUTATION_EXECUTE):
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_UNAUTHORIZED_ROLE,
            reason=f"Role {operator.role!r} lacks required permission '{PERM_MUTATION_EXECUTE}'.",
            operator_id=operator.id,
            decided_at=current_time,
        )

    # 2. Deployment Tier Validation
    clean_tier = request.target_tier.strip().upper() if request.target_tier else ""
    if clean_tier not in VALID_TICKET_TIERS:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_UNSUPPORTED_TIER,
            reason=f"Target tier {request.target_tier!r} is unsupported. Allowed tiers: {sorted(VALID_TICKET_TIERS)}.",
            operator_id=operator.id,
            decided_at=current_time,
        )

    # 3. Budget Guardrails Validation
    try:
        budget_decimal = Decimal(str(request.proposed_budget))
        if budget_decimal.is_nan() or budget_decimal.is_infinite():
            raise InvalidOperation("Non-finite decimal")
    except (InvalidOperation, ValueError):
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_BUDGET,
            reason=f"Invalid proposed budget: {request.proposed_budget!r}. Must be a valid numeric value.",
            operator_id=operator.id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    if budget_decimal <= Decimal("0.00"):
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_BUDGET,
            reason=f"Proposed budget must be strictly positive (> 0.00), got ₹{budget_decimal:.2f}.",
            operator_id=operator.id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    if budget_decimal > MAX_DISPATCH_BUDGET:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_BUDGET,
            reason=f"Proposed budget ₹{budget_decimal:.2f} exceeds system maximum ceiling of ₹{MAX_DISPATCH_BUDGET:.2f}.",
            operator_id=operator.id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    # 4. Intent Ledger Lookup & State Validation
    try:
        intent_id = _parse_uuid(request.intent_id, "intent_id")
        intent = db_session.get(MutationIntentLedgerORM, intent_id)
    except DispatchGateRejectionError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=err.code,
            reason=err.reason,
            operator_id=operator.id,
            decided_at=current_time,
        )
    except SQLAlchemyError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_DATABASE_ERROR,
            reason=f"Database error querying intent: {err}",
            operator_id=operator.id,
            decided_at=current_time,
        )

    if intent is None:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INTENT_NOT_FOUND,
            reason=f"Mutation intent {request.intent_id} not found in ledger.",
            operator_id=operator.id,
            decided_at=current_time,
        )

    if intent.state == INTENT_STATE_MUTATION_DISPATCHING:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_DUPLICATE_AUTHORIZATION,
            reason=f"Intent {intent.id} is already in 'MUTATION_DISPATCHING' state. Duplicate authorization rejected.",
            intent_id=intent.id,
            ticket_id=intent.ticket_id,
            operator_id=operator.id,
            experiment_id=intent.experiment_id,
            target_tier=intent.tier,
            decided_at=current_time,
        )

    if intent.state != INTENT_STATE_APPROVAL_CONSUMED:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_INTENT_STATE,
            reason=f"Intent {intent.id} is in state {intent.state!r}. Only 'APPROVAL_CONSUMED' intents may be authorized for dispatch.",
            intent_id=intent.id,
            ticket_id=intent.ticket_id,
            operator_id=operator.id,
            experiment_id=intent.experiment_id,
            target_tier=intent.tier,
            decided_at=current_time,
        )

    # 5. Capability Ticket Cryptographic Validation
    try:
        ticket_payload = validate_capability_ticket(
            request.signed_ticket,
            signing_key=signing_key,
            now=current_time,
        )
    except CapabilitySignatureError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_INVALID_SIGNATURE,
            reason=f"Capability ticket signature verification failed: {err}",
            intent_id=intent.id,
            operator_id=operator.id,
            decided_at=current_time,
        )
    except CapabilityExpiredError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_CAPABILITY_EXPIRED,
            reason=f"Capability ticket is expired: {err}",
            intent_id=intent.id,
            operator_id=operator.id,
            decided_at=current_time,
        )
    except CapabilityError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Capability ticket validation failed: {err}",
            intent_id=intent.id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    ticket_id = uuid.UUID(ticket_payload["ticket_id"])
    if ticket_id != intent.ticket_id:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_TICKET_INTENT_MISMATCH,
            reason=f"Signed ticket {ticket_id} does not match intent ticket {intent.ticket_id}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    capability = db_session.get(MutationCapabilityORM, ticket_id)
    if capability is None:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_CAPABILITY_NOT_FOUND,
            reason=f"Capability ticket {ticket_id} not found in database resting state.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    if capability.status != "CONSUMED":
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_CAPABILITY_NOT_CONSUMED,
            reason=f"Capability ticket {ticket_id} is in status {capability.status!r} (expected 'CONSUMED' upon intent registration).",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    # 6. Operator Identity Binding
    if str(operator.id) != ticket_payload["operator_id"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_OPERATOR_MISMATCH,
            reason=(
                f"Operator identity mismatch: active session operator {operator.id} "
                f"does not match authorized ticket operator {ticket_payload['operator_id']}."
            ),
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    # 7. Exact Request Parameter Bindings
    try:
        req_exp_id = _parse_uuid(request.experiment_id, "experiment_id")
    except DispatchGateRejectionError as err:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=err.code,
            reason=err.reason,
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    if req_exp_id != intent.experiment_id or str(req_exp_id) != ticket_payload["experiment_id"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Experiment binding mismatch: request={req_exp_id}, intent={intent.experiment_id}, ticket={ticket_payload['experiment_id']}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            decided_at=current_time,
        )

    if clean_tier != intent.tier or clean_tier != ticket_payload["target_tier"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Tier binding mismatch: request={clean_tier}, intent={intent.tier}, ticket={ticket_payload['target_tier']}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    if request.exact_operation.strip() != ticket_payload["exact_operation"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Operation binding mismatch: request={request.exact_operation!r}, ticket={ticket_payload['exact_operation']!r}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    if request.target_endpoint.strip() != ticket_payload["target_endpoint"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Endpoint binding mismatch: request={request.target_endpoint!r}, ticket={ticket_payload['target_endpoint']!r}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    clean_http_method = request.http_method.strip().upper()
    if clean_http_method != ticket_payload["http_method"]:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"HTTP method binding mismatch: request={clean_http_method!r}, ticket={ticket_payload['http_method']!r}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    body_digest = generate_sha256_digest(request.request_body)
    if body_digest != ticket_payload["parameters_digest"] or body_digest != intent.parameters_digest:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Request body digest mismatch: computed={body_digest!r}, ticket={ticket_payload['parameters_digest']!r}, intent={intent.parameters_digest!r}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    ticket_ceiling = Decimal(ticket_payload["budget_ceiling_amount"])
    if budget_decimal > ticket_ceiling:
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_BINDING_MISMATCH,
            reason=f"Proposed budget ₹{budget_decimal:.2f} exceeds ticket authorized ceiling of ₹{ticket_ceiling:.2f}.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            decided_at=current_time,
        )

    # 8. Lowest-Level SAFE_MODE Enforcement
    if is_safe_mode():
        logger.warning(
            "Dispatch Gate blocked execution: VENTUREBOT_SAFE_MODE=true is active. (intent=%s, exp=%s, tier=%s)",
            intent.id,
            req_exp_id,
            clean_tier,
        )
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_SAFE_MODE,
            reason="VENTUREBOT_SAFE_MODE=true is active. External network dispatch is unconditionally blocked.",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            experiment_id=req_exp_id,
            target_tier=clean_tier,
            exact_operation=ticket_payload["exact_operation"],
            target_endpoint=ticket_payload["target_endpoint"],
            http_method=clean_http_method,
            parameters_digest=body_digest,
            authorized_budget=budget_decimal,
            decided_at=current_time,
        )

    # 9. Atomic Single-Use Execution Reservation (SAFE_MODE is False)
    stmt = (
        update(MutationIntentLedgerORM)
        .where(
            MutationIntentLedgerORM.id == intent.id,
            MutationIntentLedgerORM.state == INTENT_STATE_APPROVAL_CONSUMED,
        )
        .values(
            state=INTENT_STATE_MUTATION_DISPATCHING,
            updated_at=current_time,
        )
    )

    try:
        result = db_session.execute(stmt)
        if result.rowcount == 0:
            db_session.rollback()
            return DispatchGateDecision(
                is_authorized=False,
                rejection_code=REJECTION_DUPLICATE_AUTHORIZATION,
                reason="Concurrent modification detected on intent during execution reservation. Duplicate authorization rejected.",
                intent_id=intent.id,
                ticket_id=ticket_id,
                operator_id=operator.id,
                experiment_id=req_exp_id,
                target_tier=clean_tier,
                decided_at=current_time,
            )
        db_session.commit()
    except SQLAlchemyError as err:
        db_session.rollback()
        logger.error("Database error during execution reservation for intent %s: %s", intent.id, err)
        return DispatchGateDecision(
            is_authorized=False,
            rejection_code=REJECTION_DATABASE_ERROR,
            reason=f"Database failure during execution reservation: {err}",
            intent_id=intent.id,
            ticket_id=ticket_id,
            operator_id=operator.id,
            decided_at=current_time,
        )

    logger.info(
        "Dispatch gate authorized local boundary execution: intent=%s, ticket=%s, tier=%s, budget=₹%s",
        intent.id,
        ticket_id,
        clean_tier,
        budget_decimal,
    )

    return DispatchGateDecision(
        is_authorized=True,
        rejection_code=None,
        reason="Operation authorized for local adapter dispatch boundary.",
        intent_id=intent.id,
        ticket_id=ticket_id,
        operator_id=operator.id,
        experiment_id=req_exp_id,
        target_tier=clean_tier,
        exact_operation=ticket_payload["exact_operation"],
        target_endpoint=ticket_payload["target_endpoint"],
        http_method=clean_http_method,
        parameters_digest=body_digest,
        authorized_budget=budget_decimal,
        decided_at=current_time,
    )


def authorize_dispatch(
    db_session: Session,
    request: DispatchGateRequest,
    *,
    signing_key: bytes | None = None,
    now: datetime | None = None,
) -> DispatchGateDecision:
    """Enforce dispatch gate evaluation, raising explicit domain exceptions on rejection.

    Args:
        db_session: Active SQLAlchemy session.
        request: Explicit DispatchGateRequest envelope.
        signing_key: Optional explicit 256-bit symmetric signing key bytes.
        now: Optional current UTC datetime override.

    Returns:
        DispatchGateDecision: Authorized decision if all criteria are satisfied.

    Raises:
        SafeModeBlockedError: If SAFE_MODE is active.
        DuplicateDispatchAuthorizationError: If intent is already authorized or in DISPATCHING.
        DispatchBindingMismatchError: If bindings or parameters mismatch.
        DispatchGateRejectionError: On any other authorization rejection.
    """
    decision = evaluate_dispatch_gate(
        db_session,
        request,
        signing_key=signing_key,
        now=now,
    )

    if not decision.is_authorized:
        code = decision.rejection_code or "REJECTED"
        if code == REJECTION_SAFE_MODE:
            raise SafeModeBlockedError(code, decision.reason)
        if code == REJECTION_DUPLICATE_AUTHORIZATION:
            raise DuplicateDispatchAuthorizationError(code, decision.reason)
        if code == REJECTION_BINDING_MISMATCH:
            raise DispatchBindingMismatchError(code, decision.reason)
        raise DispatchGateRejectionError(code, decision.reason)

    return decision

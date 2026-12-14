# VentureBot

VentureBot is a controlled experimentation platform for researching, evaluating, and measuring potential revenue opportunities under explicit human approval and strict safety constraints.

## Current project status

The repository is actively developed in small, verified increments. The detailed implementation record is maintained in [VENTUREBOT_PROJECT_STATE.md](VENTUREBOT_PROJECT_STATE.md).

Important current limitations and safeguards:

- No real capital has been disbursed and no revenue has been generated.
- Financial examples and test ledger values are synthetic; they must not be interpreted as real transactions.
- Live Meta Marketing API mutations remain blocked while `VENTUREBOT_SAFE_MODE=true`.
- The project does not currently provide a cryptographic operator identity provider or a complete OAuth/RBAC authorization system. A caller-supplied boolean or operator identifier is not proof of identity.
- Recovery and execution capabilities must remain subject to the documented authorization and safety gates.

## Engineering focus

- Evidence-driven opportunity research and experiment design.
- Auditable capital allocation and ledger boundaries.
- Controlled execution with explicit human approval.
- Idempotency, concurrency control, recovery, and fail-closed safety checks.
- Hermetic tests for critical execution boundaries.

## Repository layout

The codebase is organized around the Python backend, execution and integration services, tests, and project documentation. See the repository tree and the project-state document for the current module-level structure.

## Development

Python 3.11 or newer is required. Install the backend in editable mode with development dependencies:

```bash
python -m pip install -e "backend[dev]"
```

Run the backend test suite from the repository root:

```bash
python -m pytest
```

Use the project's documented environment configuration for local development. Never commit credentials, access tokens, or local environment files.

## Safety principles

1. No autonomous spending: financial actions require explicit human approval.
2. Fail closed: missing or untrusted authorization must block external mutations.
3. SAFE_MODE remains enabled unless a separately reviewed and authorized change explicitly permits otherwise.
4. Test data is not production financial data.
5. Every material execution decision should remain auditable.

## License

See the repository license file, if present.

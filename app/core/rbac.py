"""Module-level access roles (Hierarchical model).

Single source of truth for which roles may access each restricted module.
Mirror of the frontend `lib/rbac.ts`.

    Module        CEO  CFO  Mgr  Exec  Coord
    Agents         ✓    ✓    ✓    –     –
    Services       ✓    ✓    ✓    –     –   (edit; every role lists active services)
    Projects       ✓    ✓    ✓    –     –   (edit and send work orders; every role views)
    Banks          ✓    ✓    ✓    –     –   (add and edit; every role lists active banks)
    Taxation       ✓    ✓    ✓    –     –
    Approvals      ✓    ✓    ✓    –     –
    Audit Trail    ✓    –    –    –     –
    PI approval    ✓    ✓    –    –     ✓   (approve a proforma, which sends it to the client)
    Cash record    ✓    ✓    ✓    ✓     –   (record cash receipts, payouts, handovers; upload slips)
    Cash history   ✓    ✓    ✓    –     –   (void, correct, confirm historical agent rate, verify slips)
    Reconcile      –    ✓    ✓    –     –   (settlement Draft to Reconciled)
    Finalize       ✓    ✓    –    –     –   (settlement Reconciled to Finalized)
    Reopen         ✓    –    –    –     –   (settlement Finalized back to Draft)
    Agent change   ✓    –    –    –     –   (change a project's agent after cash activity)
    (everything else: every authenticated role; the Coordinator only reads)
"""

from app.models import UserRole

# Everyone except the Finance Executive.
NON_EXEC = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER)

# Leadership only.
CEO_ONLY = (UserRole.ADMIN_CEO,)

# Approving a proforma sends it to the client for confirmation (the coordinator's job).
PI_APPROVER_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.COORDINATOR)

# Record cash receipts, payouts and handovers, and upload slips.
CASH_RECORD_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER, UserRole.FINANCE_EXECUTIVE)

# Change financial history: void, correct older receipts, confirm historical agent rates, verify slips.
HISTORY_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER)

# Settlement transitions.
RECONCILE_ROLES = (UserRole.CFO, UserRole.FINANCE_MANAGER)
FINALIZE_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO)
REOPEN_ROLES = (UserRole.ADMIN_CEO,)
AGENT_CHANGE_ROLES = (UserRole.ADMIN_CEO,)

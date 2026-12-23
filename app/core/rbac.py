"""Module-level access roles, from the "User Access" section of the requirements sheet.

Single source of truth for which roles may act in each module. Mirror of the frontend `lib/rbac.ts`.
Every role also sees the Dashboard. Reads that other pages need for their dropdowns stay open to
every signed-in role; these groups guard the pages' own actions.

    Module                   Admin CFO  HO   CM   OM   Ops  Exec
    Projects, Vendors,         ✓    ✓    -    -    -    -    ✓   (create and edit)
      Invoices, Clients
    Raise a vendor payout      ✓    ✓    -    -    -    -    ✓
    Cash (record)              ✓    ✓    -    -    ✓    ✓    -
    Cash agents tab            ✓    ✓    -    -    ✓    -    -
    Cash history               ✓    ✓    -    -    ✓    -    -   (correct, verify slips)
    Banks                      ✓    ✓    ✓    ✓    ✓    -    -
    Taxation                   ✓    ✓    -    ✓    -    -    -
    Verification               ✓    ✓    ✓    -    ✓    -    -   (ledger confirmation)
    Approvals                  ✓    ✓    ✓    ✓    ✓    -    -   (sign stages; see services/approval.py)
    Mark a payout paid         ✓    ✓    ✓    -    ✓    -    -
    Agents, Services, Reports  ✓    ✓    -    -    -    -    -
    PI approval, issue TI      ✓    ✓    -    -    -    -    -
    Reconcile, Finalize        ✓    ✓    -    -    -    -    -
    Void, Reopen, Agent change ✓    -    -    -    -    -    -
    Admin (team), Audit Trail  ✓    -    -    -    -    -    -
"""

from app.models import UserRole

LEADERS = (UserRole.ADMIN_CEO, UserRole.CFO)
# Backwards-compatible name: the roles that run the whole business.
NON_EXEC = LEADERS

# Projects, Vendors, Invoices and Clients: create and edit.
WORK_ROLES = LEADERS + (UserRole.FINANCE_EXECUTIVE,)
PAYOUT_RAISE_ROLES = WORK_ROLES

# Payout approvers who are not leaders: OM, CM and Head of Finance sign the first stages.
STAGE_ONLY_APPROVERS = (UserRole.COORDINATOR, UserRole.COMPLIANCE_MANAGER, UserRole.FINANCE_MANAGER)
APPROVALS_VIEW_ROLES = LEADERS + STAGE_ONLY_APPROVERS
# "Abhay will check the approval and mark the payment as done."
RELEASE_ROLES = LEADERS + (UserRole.FINANCE_MANAGER, UserRole.COORDINATOR)

TAXATION_ROLES = LEADERS + (UserRole.COMPLIANCE_MANAGER,)
BANK_ROLES = LEADERS + (UserRole.COORDINATOR, UserRole.COMPLIANCE_MANAGER, UserRole.FINANCE_MANAGER)
VERIFICATION_ROLES = LEADERS + (UserRole.COORDINATOR, UserRole.FINANCE_MANAGER)

# Leadership only.
CEO_ONLY = (UserRole.ADMIN_CEO,)

# Approving a proforma sends it to the client for confirmation.
PI_APPROVER_ROLES = LEADERS

# Record cash receipts, payouts and handovers, and upload slips.
CASH_RECORD_ROLES = LEADERS + (UserRole.COORDINATOR, UserRole.OPERATIONS)
# The Agents tab on Cash: add and edit cash agents. Ops records cash without it.
CASH_AGENT_ROLES = LEADERS + (UserRole.COORDINATOR,)

# Change cash history: correct older receipts, verify slips.
HISTORY_ROLES = LEADERS + (UserRole.COORDINATOR,)

# Void a cash entry or an agent cash handover: Admin only.
VOID_ROLES = (UserRole.ADMIN_CEO,)

# Settlement transitions.
RECONCILE_ROLES = LEADERS
FINALIZE_ROLES = LEADERS
REOPEN_ROLES = (UserRole.ADMIN_CEO,)
AGENT_CHANGE_ROLES = (UserRole.ADMIN_CEO,)

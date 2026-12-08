from decimal import Decimal
from types import SimpleNamespace as NS

from app.services.bill_allocation import (
    BASIS_BILL_PROJECT,
    BASIS_LINES,
    NEEDS_RECONCILIATION,
    allocate_bill,
    commission_shares,
    split_paise,
)

ON = {10, 20, 30}  # projects the bill's vendor is assigned to


def _line(id, amount, project_id):
    return NS(id=id, amount=amount, assignment=NS(project_vendor=NS(project_id=project_id)))


def _bill(lines, taxable, gst, tds, project_id=None, project_exists=True):
    project = NS(id=project_id) if project_id is not None and project_exists else None
    return NS(id=1, invoice_number="B-1", lines=lines, invoice_amount=taxable, gst_amount=gst, tds_amount=tds,
              project_id=project_id, project=project)


def test_split_adds_up_exactly_and_breaks_ties_by_lower_id():
    parts = split_paise(100, [(7, 1), (3, 1), (5, 1)])
    assert sum(parts.values()) == 100
    assert parts == {3: 34, 5: 33, 7: 33}


def test_split_gives_leftover_paise_to_the_largest_remainders():
    assert split_paise(1001, [(1, 6000), (2, 4000)]) == {1: 601, 2: 400}  # 600.6 and 400.4 paise


def test_split_of_zero_is_all_zero():
    assert split_paise(0, [(1, 50), (2, 50)]) == {1: 0, 2: 0}


def test_sixty_forty_over_two_projects():
    a = allocate_bill(_bill([_line(1, 60.0, 10), _line(2, 40.0, 20)], taxable=100.0, gst=18.0, tds=2.0), ON)
    assert a.problem is None and a.basis == BASIS_LINES
    assert (a.per_project[10].taxable, a.per_project[10].gst, a.per_project[10].tds) == (Decimal("60.00"), Decimal("10.80"), Decimal("1.20"))
    assert (a.per_project[20].taxable, a.per_project[20].gst, a.per_project[20].tds) == (Decimal("40.00"), Decimal("7.20"), Decimal("0.80"))


def test_three_way_remainder_totals_stay_exact():
    a = allocate_bill(_bill([_line(1, 33.33, 10), _line(2, 33.33, 20), _line(3, 33.34, 30)], taxable=100.0, gst=18.01, tds=2.01), ON)
    assert sum(p.gst for p in a.per_project.values()) == Decimal("18.01")
    assert sum(p.tds for p in a.per_project.values()) == Decimal("2.01")


def test_lines_on_one_project_are_summed():
    a = allocate_bill(_bill([_line(1, 50.0, 10), _line(2, 50.0, 10)], taxable=100.0, gst=18.0, tds=2.0), ON)
    assert list(a.per_project) == [10] and a.per_project[10].gst == Decimal("18.00")


def test_bill_without_lines_goes_wholly_to_its_project_and_records_the_basis():
    a = allocate_bill(_bill([], taxable=100.0, gst=18.0, tds=2.0, project_id=10), ON)
    assert a.problem is None and a.basis == BASIS_BILL_PROJECT
    assert (a.per_project[10].taxable, a.per_project[10].gst, a.per_project[10].tds) == (Decimal("100.00"), Decimal("18.00"), Decimal("2.00"))


def test_bill_without_lines_and_without_a_valid_project_is_a_problem():
    for bill in (_bill([], 100.0, 18.0, 2.0), _bill([], 100.0, 18.0, 2.0, project_id=10, project_exists=False)):
        a = allocate_bill(bill, ON)
        assert a.per_project == {} and a.basis == NEEDS_RECONCILIATION
        assert a.problem == "Bill B-1 has no lines and no valid project."


def test_bill_project_the_vendor_is_not_on_is_a_problem():
    a = allocate_bill(_bill([], 100.0, 18.0, 2.0, project_id=99), ON)
    assert a.basis == NEEDS_RECONCILIATION and a.problem == "Bill B-1 has no lines and no valid project."


def test_mismatched_lines_show_the_discrepancy():
    a = allocate_bill(_bill([_line(1, 60.0, 10), _line(2, 30.0, 20)], taxable=100.0, gst=18.0, tds=2.0), ON)
    assert a.per_project == {}
    assert a.problem == "Bill B-1: lines total ₹90.00 but taxable value is ₹100.00 (difference ₹10.00)."


def test_negative_line_is_a_problem():
    a = allocate_bill(_bill([_line(1, -5.0, 10), _line(2, 105.0, 20)], taxable=100.0, gst=18.0, tds=2.0), ON)
    assert a.problem == "Bill B-1: line #1 has a negative amount (₹-5.00)."


def test_zero_value_lines_split_nothing_or_flag_tax_they_cannot_split():
    a = allocate_bill(_bill([_line(1, 0.0, 10), _line(2, 0.0, 20)], taxable=0.0, gst=0.0, tds=0.0), ON)
    assert a.problem is None and a.basis == BASIS_LINES
    assert {p: s.gst for p, s in a.per_project.items()} == {10: Decimal("0.00"), 20: Decimal("0.00")}
    b = allocate_bill(_bill([_line(1, 0.0, 10)], taxable=0.0, gst=1.0, tds=0.0), ON)
    assert b.basis == NEEDS_RECONCILIATION and b.per_project == {}


def test_commission_follows_the_taxable_share_exactly():
    bill = _bill([_line(1, 60.0, 10), _line(2, 40.0, 20)], taxable=100.0, gst=18.0, tds=2.0)
    bill.commission_amount = 3.33
    assert commission_shares(bill, allocate_bill(bill, ON)) == {10: Decimal("2.00"), 20: Decimal("1.33")}


def test_commission_of_a_single_project_bill_goes_wholly_to_it():
    bill = _bill([], taxable=100.0, gst=18.0, tds=2.0, project_id=10)
    bill.commission_amount = 5.0
    assert commission_shares(bill, allocate_bill(bill, ON)) == {10: Decimal("5.00")}


def test_a_problem_bill_shares_no_commission():
    bill = _bill([_line(1, 30.0, 10)], taxable=100.0, gst=18.0, tds=2.0)
    bill.commission_amount = 5.0
    assert commission_shares(bill, allocate_bill(bill, ON)) == {}

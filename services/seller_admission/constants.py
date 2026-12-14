"""Numbers ADR-033 holds as named constants."""

#: Amendment 3 item 2 (owner, 2026-11-29): marking the stored rows of one exclusion stops for review above this
#: many rows (seed rows, offers and catalog products together). The amendment says the code holds the number as
#: ONE named constant and that changing it is a change to the amendment, so nothing else spells 10,000: the dry
#: run reports `over_backmark_cap` against it, and phase 3's marking job imports it from here.
BACKMARK_CAP_ROWS = 10_000

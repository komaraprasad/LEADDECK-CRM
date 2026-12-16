# Testing

Run everything: `python -m pytest -q` (offline, no real RocketReach lookups).

## When a new data problem is found

1. Add one made-up case for it to `tests/test_contact_quality.py`. Never use a real person's name, email or phone.
2. Run the tests and see the new case **fail**.
3. Fix the rule in `backend/contact_quality.py`, and nowhere else.
4. Run all the tests again.

`test_every_screen_and_export_gives_the_same_numbers` builds the 60 leads in `tests/fixtures/synthetic_leads.json` and fails if the campaign
boxes, Analytics, Leads filters, CRM, CSV and Excel Summary disagree on any number. `test_rules_live_in_one_module_only` fails if a contact
rule is copied into another file.

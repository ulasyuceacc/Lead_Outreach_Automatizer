---
name: creating-apollo-links
description: Builds ready-to-use Apollo.io People Search filter URLs for B2B lead generation and LeadMash CSV extraction. Use when the user asks to create an Apollo search link, configure Apollo filters (locations, employee ranges, industries, job titles, verified emails), or prepare a URL for LeadMash.
---

# Apollo Link Creator

Generates valid, exact-encoded `https://app.apollo.io/#/people?...` filter URLs so users can preview lead counts in a free Apollo.io account and export them via LeadMash (`$3 / 1,000 leads`) or process them with `lead_engine`.

## Workflow Checklist
- [ ] Confirm target **Locations** (e.g., `"Istanbul, Turkey"`, `"Ankara, Turkey"`, or `"United States"`).
- [ ] Confirm **Employee Headcount Ranges** (e.g., `11,20`, `21,50`, `51,100`, `101,200`).
- [ ] Confirm **Industries** (map to Apollo Industry Tag IDs or supply extra tag IDs).
- [ ] Confirm **Decision-Maker Job Titles** (e.g., Founder, CEO, General Manager, IT Manager, Purchasing Manager).
- [ ] Confirm **Email Status** (default: `verified`).
- [ ] Run `scripts/build_apollo_url.py` to generate the exact URL.
- [ ] Instruct user to paste the URL in Apollo.io, verify the lead count, and pass the final URL to LeadMash.

## Generating the Apollo URL

Run the bundled URL builder script (run `--help` if unsure of options):

```bash
python .agent/skills/creating-apollo-links/scripts/build_apollo_url.py \
  --locations "Istanbul, Turkey;Ankara, Turkey;Kocaeli, Turkey;Bursa, Turkey" \
  --employees "11,20;21,50;51,100;101,200" \
  --industries "construction,civil_engineering,mechanical_industrial_engineering,electrical_electronic_manufacturing" \
  --titles "Kurucu;Founder;Co-Founder;Ortak;Genel Müdür;General Manager;CEO;Genel Müdür Yardımcısı;IT Müdürü;IT Manager;Satın Alma Müdürü;Purchasing Manager;Procurement Manager" \
  --email-status verified
```

### Supported Built-in Industry Keys
- `construction` (`5567cd4773696439dd350000`)
- `civil_engineering` (`5567e13a73696418756e0200`)
- `mechanical_industrial_engineering` (`5567ce2673696453d95c0000`)
- `electrical_electronic_manufacturing` (`5567cd4c73696439c9030000`)

For additional Apollo industries not listed above (e.g., `Machinery`, `Renewables & Environment`, `Mining & Metals`):
1. Have the user select those industries once in Apollo's left filter panel, OR pass `--tag-ids "<id1>,<id2>"` from the resulting browser URL (`organizationIndustryTagIds[]=...`).

## Critical Apollo URL Rules
- **Keep `[]` unencoded** in query keys (`organizationLocations[]=...`, `personTitles[]=...`).
- **Encode spaces as `%20` and commas as `%2C`** (not `+`), matching Apollo's SPA hash router (`#/people?...`).
- **Small towns caveat**: Apollo's location autocomplete omits some smaller provincial cities (e.g., `Karabük, Turkey`). For those, supplement with `lead_engine` Google Maps discovery.
- **Next step with LeadMash**: Once the user confirms the count in Apollo, they paste the URL into `https://www.leadmash.io/` to download the CSV, then run:

```bash
python -m lead_engine.run --from-apollo-csv "lead_engine/input/leads.csv" --batch-name "my_batch"
```

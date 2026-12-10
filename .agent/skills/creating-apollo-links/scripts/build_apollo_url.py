"""Deterministic Apollo.io People Search URL Builder for LeadMash & Lead_Outreach_Automatizer."""

from __future__ import annotations

import argparse
from urllib.parse import quote


INDUSTRY_TAG_IDS = {
    "construction": "5567cd4773696439dd350000",
    "civil_engineering": "5567e13a73696418756e0200",
    "mechanical_industrial_engineering": "5567ce2673696453d95c0000",
    "electrical_electronic_manufacturing": "5567cd4c73696439c9030000",
}


def build_apollo_url(
    *,
    locations: list[str],
    employees: list[str],
    industries: list[str],
    extra_tag_ids: list[str],
    titles: list[str],
    email_status: str = "verified",
    page: int = 1,
) -> str:
    parts = [f"page={page}"]
    if email_status:
        parts.append(f"contactEmailStatusV2[]={quote(email_status)}")

    for rng in employees:
        r = rng.strip()
        if r:
            parts.append("organizationNumEmployeesRanges[]=" + quote(r))

    for loc in locations:
        l = loc.strip()
        if l:
            parts.append("organizationLocations[]=" + quote(l))

    seen_tags: set[str] = set()
    for ind in industries:
        key = ind.strip().lower()
        tag = INDUSTRY_TAG_IDS.get(key)
        if tag and tag not in seen_tags:
            seen_tags.add(tag)
            parts.append("organizationIndustryTagIds[]=" + tag)

    for tid in extra_tag_ids:
        t = tid.strip()
        if t and t not in seen_tags:
            seen_tags.add(t)
            parts.append("organizationIndustryTagIds[]=" + quote(t))

    for title in titles:
        t = title.strip()
        if t:
            parts.append("personTitles[]=" + quote(t))

    return "https://app.apollo.io/#/people?" + "&".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an Apollo.io People Search URL for LeadMash")
    parser.add_argument("--locations", required=True, help="Semicolon-separated locations (e.g. 'Istanbul, Turkey;Ankara, Turkey')")
    parser.add_argument("--employees", default="11,20;21,50;51,100;101,200", help="Semicolon-separated employee ranges")
    parser.add_argument("--industries", default="", help="Comma-separated built-in industry keys")
    parser.add_argument("--tag-ids", default="", help="Comma-separated raw Apollo organizationIndustryTagIds")
    parser.add_argument("--titles", default="", help="Semicolon-separated job titles")
    parser.add_argument("--email-status", default="verified", help="verified | unverified | likely_to_engage")
    parser.add_argument("--page", type=int, default=1)
    args = parser.parse_args()

    url = build_apollo_url(
        locations=[x for x in args.locations.split(";") if x.strip()],
        employees=[x for x in args.employees.split(";") if x.strip()],
        industries=[x for x in args.industries.split(",") if x.strip()],
        extra_tag_ids=[x for x in args.tag_ids.split(",") if x.strip()],
        titles=[x for x in args.titles.split(";") if x.strip()],
        email_status=args.email_status,
        page=args.page,
    )
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Universities whose own website says they restrict applicants from a country.

Added by hand after reading each page. Every crawl re-opens the page and checks the wording is
still there, so the site never hides a course because of a notice that has been taken down.
Not complete: a university missing here has not been confirmed as accepting applicants.

effect: "closed" = the notice covers the listing, "check" = it may affect it.
when (first rule that matches a listing wins; {} matches any listing of that university):
  named   - the word must be in the listing's title or address
  level   - the listing has this level
  year    - the listing's start year
  intake  - the listing's intake, "YYYY-MM" ("" = intake not stated)
"""
import re

NOTICES = [
    {"country": "Nigeria", "university": "Keele University", "match": "Keele",
     "url": "https://www.keele.ac.uk/study/internationalstudents/yourcountry/africa/nigeria/",
     "summary": "Not currently accepting applications from Nigeria for 2027 start dates.",
     "pattern": r"not currently accepting applications from Nigeria for 2027",
     "rules": [
         {"when": {"year": "2027"}, "effect": "closed", "label": "Not accepting applications from Nigeria for 2027"},
         {"when": {"intake": ""}, "effect": "check", "label": "Not accepting applications from Nigeria for 2027"}]},
    {"country": "Nigeria", "university": "University of Lancashire (UCLan)",
     "match": "Central Lancashire|University of Lancashire",
     "url": "https://www.lancashire.ac.uk/international-students/country/nigeria",
     "summary": "Can't process MRes applications from students domiciled in Nigeria.",
     "pattern": r"unable to process applications for MRes programmes from students domiciled in Nigeria",
     "rules": [
         {"when": {"named": "MRes"}, "effect": "closed", "label": "Not processing MRes applications from Nigeria"},
         {"when": {"level": "MRes"}, "effect": "check", "label": "Nigeria: MRes closed, ask about this course"}]},
    {"country": "Nigeria", "university": "University of Kent", "match": "University of Kent|Kent, University",
     "url": "https://www.kent.ac.uk/international/countries/nigeria",
     "summary": "January 2027 intake: no longer accepting applications from the Osun and Imo regions.",
     "pattern": r"no longer accepting applications from the Osun and Imo",
     "rules": [
         {"when": {"intake": "2027-01"}, "effect": "check", "label": "Nigeria: Osun and Imo closed for January 2027"},
         {"when": {"intake": ""}, "effect": "check", "label": "Nigeria: Osun and Imo closed for January 2027"}]},
    {"country": "Nigeria", "university": "Wrexham University", "match": "Wrexham",
     "url": "https://wrexham.ac.uk/international-students/your-country-or-region/nigeria/",
     "summary": "No direct applications from Nigeria. Apply through one of its authorised representatives.",
     "pattern": r"unable to accept direct applications from your country",
     "rules": [{"when": {}, "effect": "check", "label": "Nigeria: apply through an authorised agent"}]},
    {"country": "Nigeria", "university": "Middlesex University", "match": "Middlesex University",
     "url": "https://www.mdx.ac.uk/international/support-in-your-countries-and-regions/nigeria/",
     "summary": "Not accepting applicants from Nigeria on Pre-Sessional and International Foundation courses.",
     "pattern": r"not accepting applicants from Nigeria to our Pre-Sessional",
     "rules": [{"when": {}, "effect": "check", "label": "Nigeria: pre-sessional English closed"}]},
]


def check_notices(fetcher, old: list, today: str, to_text) -> list:
    """status: "shown" = wording found on the page on `checked`; "changed" = page opened but wording gone.
    If the page can't be opened, the previous status and date are kept."""
    before = {n["url"]: n for n in old}
    out = []
    for n in NOTICES:
        prev = before.get(n["url"], {})
        status, checked = prev.get("status", "changed"), prev.get("checked", "")
        r = fetcher.get(n["url"])
        if r is not None:
            text = re.sub(r"\s+", " ", to_text(r.content))
            status = "shown" if re.search(n["pattern"], text, re.I) else "changed"
            checked = today
        item = {k: v for k, v in n.items() if k != "pattern"}
        out.append({**item, "status": status, "checked": checked})
    return out

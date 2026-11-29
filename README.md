# EduFinder: UK MRes, MPhil & PhD finder

A GitHub Pages site listing **MRes**, **MPhil** and **PhD** courses and studentships at UK universities, funded and self-funded. A GitHub Actions job crawls the web every 2 hours, all day, and commits fresh data, so nothing has to run on your own computer.

## How it works

| Part | File | What it does |
|---|---|---|
| Web page | `index.html` | Tabs for MRes, MPhil, PhD and Everything, a "Funded only" switch that works on every tab, plus search, university and type filters. Sort by deadline or newest. |
| Data | `data/positions.json` | Written by the crawler and read by the page. |
| Crawler | `crawler/crawl.py` | Fetches the listings (see Sources). |
| University list | `crawler/universities.py` | About 130 UK universities. Add or fix hosts here. |
| Schedule | `.github/workflows/crawl.yml` | Runs about every 2 hours in two ways: GitHub's schedule (17 minutes past every second hour), and a backup chain where each run started with **Run workflow** waits about 90 minutes, then starts the next one. |
| Memory between runs | `state/` | Caches, so each run only fetches new pages. |

### Sources
1. **jobs.ac.uk** (every run). The crawler reads the public sitemap, opens each new studentship advert, and takes the title, university, department, closing date and stipend from the advert's structured data. Adverts are dropped once their closing date passes.
2. **University websites** (spread across runs, so each university is revisited about once a day). The crawler reads the sitemaps listed in each site's robots.txt and keeps pages whose address looks like an MRes, MSc/MA by Research or research master's course. If the sitemap doesn't cover the courses, it also follows a few links from the homepage and postgraduate pages.

The crawler obeys robots.txt, waits 1 second between requests to the same site and sends an identifying User-Agent. **FindAPhD and FindAMasters are not crawled**: they block bots with a Cloudflare challenge, and this project does not try to get around that.

### Known gaps
- Some universities only load their course lists with JavaScript (for example Manchester and Edinburgh), so the crawler can't see them. Their studentships still come in through jobs.ac.uk. `data/crawl_report.json` shows what was found for each university.
- "Funded" and the MRes/PhD labels come from keywords in the text. Always check the original page.
- **Dates**: jobs.ac.uk gives closing dates. For university course pages, the crawler reads a closing date or start month only when the page writes one after words like "application deadline" or "start date".
- **Tuition fees**: the site shows the international full-time fee per year, read from course pages (e.g. "Overseas: full-time £25,500"). Some universities load fees separately (for example Warwick and Newcastle), so those courses have no fee.
- **Intakes**: start months are grouped into the usual UK intakes: September (Aug–Dec starts), January (Jan–Mar) and May (Apr–Jul). Closing dates are filtered with simple choices (within 2 weeks, a month, 3 months or 6 months).
- **Dependants** (UK Student visa): since January 2024, international students can only bring dependants on a PhD or other doctorate, or on a research-based master's where research is the larger part of the course. Each listing is labelled *stated yes* or *stated no* when the page says so, otherwise *likely* (doctorate, MSc/MA by Research, or listed as a research degree) or *unlikely* (listed as a taught course, or research is 50% or less). These labels are estimates, so people should confirm with the university. See https://www.gov.uk/student-visa/family-members.

- **Country notices**: `crawler/notices.py` lists universities whose own website restricts applicants from Nigeria. They were found by hand; each crawl re-opens those pages and drops a label if the wording is gone (`data/notices.json`). The crawler doesn't find new ones, so the list is not complete.

## Set up (once)

1. Create a new **public** repository on GitHub, e.g. `edufinder`.
2. Push these files to it:
   ```
   git init -b main
   git add .
   git commit -m "UK MRes finder"
   git remote add origin https://github.com/Diniverse/edufinder.git
   git push -u origin main
   ```
3. In the repository, go to **Settings → Pages**. Set **Source: Deploy from a branch**, branch `main`, folder `/ (root)`.
4. Go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**, so the bot can commit data.
5. Go to **Actions → Crawl MRes / PhD listings → Run workflow** to start the first crawl now instead of waiting for the next scheduled one.

The site will be at https://diniverse.github.io/edufinder/.

Notes: GitHub's schedule is best effort. It can be late, skipped, or slow to start on a new repository, which is why the backup chain exists. If updates ever stop, go to **Actions → Crawl MRes / PhD listings → Run workflow** once to restart the chain. To stop all crawling, open that workflow, click **…** and choose **Disable workflow**.

## App
The **Get the app** button installs EduFinder where the browser allows it, or shows the steps for the visitor's device. On iPhone: Safari, **Share**, **Add to Home Screen**. It opens full screen and shows the last saved listings when offline (`manifest.webmanifest`, `sw.js`, `icons/`). Online, it always tries to load the newest listings first. Pages it links to still need a connection.

## Run locally
```
pip install -r crawler/requirements.txt
python crawler/crawl.py                    # full run
python crawler/crawl.py --skip-unis        # jobs.ac.uk only
python crawler/crawl.py --skip-jobs --only leeds   # one university
python -m http.server 8000                 # then open http://localhost:8000
```

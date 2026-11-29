# Job Tracker

A personal job-search agent. It collects new jobs every day, scores them against my resume,
sends me the best three on Telegram, and gives me a dashboard to track applications and send
AI-written application emails with my resume attached.

Built for my own search for software engineering internships and new-grad roles in India and remote.

```
Collect ─▶ Dedupe ─▶ Find contact ─▶ Score (rules + LLM) ─▶ Store ─▶ Telegram top 3
                                                               │
                                                     Dashboard: track, write, send
```

## Features

- **Daily job collection** from LinkedIn (India, entry level) and Y Combinator's job board, with
  de-duplication across runs so each job only shows up once.
- **Scoring against my profile.** Fast rule-based scoring (role, skills, location, recency, salary,
  seniority filter) followed by an LLM review of ambiguous jobs that reads my resume and the job
  description and explains its concerns.
- **Top 3 matches on Telegram** after every run, the same idea as a recruiter sending
  three curated jobs each morning.
- **Dashboard** (`python3 cli.py web`) to track each job through
  New → Shortlisted → Applied → Interviewing → Offer / Rejected, keep notes, fix contact emails and
  send applications.
- **Application emails written from my resume.** The LLM only uses facts from `profile.md`, I
  review and edit every email, and my resume PDF is attached. Nothing is sent without my approval.
- **Safe by default.** Emails with leftover placeholders are blocked, a job is never emailed twice,
  sending is rate limited, and the dashboard only listens on `127.0.0.1`.

## Tech stack

| Part | Technology |
|---|---|
| Language | Python 3.11+ |
| LLM | Groq API (`openai/gpt-oss-120b`), or Ollama locally |
| Dashboard | FastAPI + a single vanilla-JS page |
| Storage | SQLite + CSV |
| Scraping | httpx, BeautifulSoup, Playwright |
| Email / alerts | Gmail SMTP, Telegram Bot API |
| CLI | Typer + Rich |
| Tests | pytest |

## Getting started

```bash
git clone https://github.com/arpitKakran/job_tracker.git
cd job_tracker

python3 -m venv venv
source venv/bin/activate
pip install -e .
playwright install chromium

cp .env.example .env      # then fill it in (see below)
```

Then put your resume, as plain text or markdown, in `profile.md` at the project root
(it's gitignored). The LLM writes emails from it and judges fit against it.

### Configure `.env`

| Setting | What it's for |
|---|---|
| `GROQ_API_KEY` | Free key from https://console.groq.com/keys |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | Gmail address + 16-character [app password](https://myaccount.google.com/apppasswords) |
| `YOUR_NAME`, `YOUR_TITLE`, `YOUR_SKILLS`, `YOUR_LINKEDIN`, `YOUR_GITHUB`, `YOUR_PORTFOLIO` | Your profile |
| `YOUR_RESUME` | Full path to the resume PDF attached to emails |
| `TARGET_ROLES`, `PREFERRED_LOCATIONS`, `EXCLUDE_ROLE_KEYWORDS` | What to look for, and titles to skip (e.g. `Senior,Lead,Staff`) |
| `ENABLED_COLLECTORS` | e.g. `linkedin,ycombinator` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Optional, for the daily top 3 (see below) |

### Telegram setup (optional, 5 minutes)

1. In Telegram, message **@BotFather**, send `/newbot`, and copy the token it gives you.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number in `"chat":{"id": ...}`.
4. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` to `.env`.

## Usage

```bash
python3 cli.py run --dry-run      # collect + score, no emails sent
python3 cli.py web                # dashboard at http://127.0.0.1:8000
python3 cli.py rescore            # re-score saved jobs after changing your profile/preferences
python3 cli.py rescore --telegram # ...and send the top 3 to Telegram
python3 cli.py run                # collect + score, then asks before each application email
```

Run it every morning with cron to get your three matches on Telegram:

```
0 8 * * * cd /path/to/job_tracker && ./venv/bin/python3 cli.py run --dry-run >> logs/cron.log 2>&1
```

(`--dry-run` here only skips email sending from the terminal; you send applications from the dashboard.)

## How scoring works

1. **Rules (0–100):** role match 30, skills in the description 20, company stage 15, location 10,
   recency 15, salary 10. Titles containing an excluded word (Senior, Lead, …) score 0.
2. **LLM review:** jobs in the uncertain band are checked by the LLM against `profile.md`.
   It can lower the score with reasons and concerns, or raise it by 10. If there's no description
   or the LLM is unavailable, the rule score stands.
3. **Decision:** ≥75 Apply, ≥50 Apply later, ≥30 Watch, otherwise Skip.

## Project layout

```
cli.py                 CLI: run, web, rescore, stats, ...
config.py              settings from .env
collectors/            LinkedIn, Y Combinator (+ GitHub, Naukri, Wellfound: currently not working)
intelligence/          rule scorer, LLM client (Groq/Ollama), decider
enrichment/            contact email finder, profile report
outreach/              email composer + sender, resume attachment, Telegram notifier
storage/               CSV + SQLite stores, job_repo (shared read/update/rescore)
core/engine.py         pipeline: collect → dedupe → enrich → score → store → Telegram
web/                   dashboard (FastAPI server + static page)
tests/                 pytest tests
```

## Tests

```bash
python -m pytest tests -q
```

## What I added

- Groq support (no 5 GB local model needed), with retry on rate limits.
- Scoring fixes: missing descriptions no longer turn every job into a Skip, a seniority filter,
  and LLM fit checks against my real resume.
- De-duplication fix (LinkedIn tracking parameters made every job look new) and a rewritten
  Y Combinator collector.
- Application emails written by the LLM from my resume, with placeholder checks and full preview.
- The web dashboard for tracking applications, notes, contacts and sending emails.
- `rescore` command and Telegram delivery of the top 3 matches after rescore and each daily run.
- Tests for the Telegram notifier.

## Credits

Started from the open-source [job_agentic](https://github.com/algsoch/job_agentic) pipeline,
then reworked and extended as described above.

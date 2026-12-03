# eGazette Tracker (GitHub version)

Every 15 minutes this checks **https://egazette.gov.in/RecentUploads.aspx?Category=6**. When it finds a new notification from one of your ministries, it reads the PDF, asks OpenAI to summarise it, and emails you the summary with the PDF.

No server, no Apify and no Make. It runs free on GitHub.

---

## What you need before starting (about 30 minutes, one time)

| Thing | Where to get it | Cost |
|---|---|---|
| A GitHub account | https://github.com/signup | Free |
| An OpenAI API key | https://platform.openai.com/api-keys (and add a little credit under *Billing*) | A fraction of a rupee per notification with `gpt-4o-mini` |
| A Gmail **App Password** (so the tracker can send email) | Step 5 below | Free |

---

## Step 1 – Create the repository

1. Log in to GitHub, click the **+** (top right) and choose **New repository**.
2. **Repository name:** `egazette-tracker`
3. Choose **Public**. GitHub only runs schedules for free on public repositories; a private one would run out of free minutes in about 3 weeks. Your keys and passwords stay hidden (Step 6) even in a public repository. Only the code and a list of gazette IDs are visible.
4. Tick **Add a README file**, then click **Create repository**.

## Step 2 – Upload the code files

1. In your new repository, click **Add file → Upload files**.
2. Drag in these three files: `egazette_tracker.py`, `requirements.txt` and `README.md`. The new README replaces the empty one.
3. Click **Commit changes**.

## Step 3 – Add the timer (the 15-minute schedule)

Folders whose names start with a dot often don't upload properly, so create this file by hand:

1. Click **Add file → Create new file**.
2. In the file-name box, type exactly: `.github/workflows/egazette.yml`
   (Each time you type `/`, GitHub makes a folder. That's expected.)
3. Open `egazette.yml` from the files you downloaded, copy **everything** in it and paste it into the big box.
4. Click **Commit changes…** and then **Commit changes** again.

## Step 4 – Get your OpenAI key

1. Go to https://platform.openai.com/api-keys, click **Create new secret key** and copy the key (it starts with `sk-`).
2. Under **Settings → Billing**, add some credit (for example $5). Without credit, the summaries will fail.

## Step 5 – Get a Gmail App Password

The tracker sends email through Gmail. Google won't let it use your normal password, so it needs an "App Password":

1. Go to https://myaccount.google.com/security and make sure **2-Step Verification** is **On**.
2. Go to https://myaccount.google.com/apppasswords, type the name `egazette` and click **Create**.
3. Copy the 16-letter password it shows (spaces don't matter).

> **If you use a company Google account (for example @taxsutra.com) and the App Passwords page says "not available",** your IT admin has switched it off. Either ask IT to allow it, or use a personal Gmail account as the **sender** and keep your work address as the **recipient** (Step 6).

## Step 6 – Store the keys safely in GitHub ("Secrets")

1. In your repository, go to **Settings → Secrets and variables → Actions**.
2. Click **New repository secret** four times and create:

| Name (type exactly) | Value |
|---|---|
| `OPENAI_API_KEY` | your `sk-...` key from Step 4 |
| `SMTP_USER` | the Gmail address that **sends** the email |
| `SMTP_PASSWORD` | the 16-letter App Password from Step 5 |
| `EMAIL_TO` | where alerts should go, e.g. `anjor.khopade@taxsutra.com` (for several people, separate the addresses with commas) |

Once saved, nobody can see secrets, including you. You can only replace them.

## Step 7 – Let the tracker save its memory

The tracker remembers which gazettes it has already emailed in a file called `state.json`, so it never emails you twice. It needs permission to save that file:

1. Go to **Settings → Actions → General**.
2. Scroll to **Workflow permissions**, choose **Read and write permissions** and click **Save**.

## Step 8 – Test it

1. Click the **Actions** tab. If GitHub asks, click **I understand my workflows, go ahead and enable them**.
2. Click **eGazette Tracker** on the left, then **Run workflow → Run workflow**.
3. Wait 1–2 minutes and refresh. A **green tick** means it worked. Click the run, then **track → Check eGazette and email new notifications** to see what it found, for example:
   ```
   Found 120 gazettes in the recent uploads list
   9 new gazettes match your ministries
   Processing CG-DL-E-03122026-268001 (Ministry of Corporate Affairs | ...)
     emailed
   ```
4. Check your inbox (and the spam folder the first time).

**The first run** sends at most 8 emails, then catches up 8 at a time every 15 minutes until it has covered everything matching in the recent list. After that, you only get genuinely new notifications.

That's it. From now on it runs on its own every 15 minutes.

## Step 9 – Switch off the old setup

Run the Make scenario and this tracker side by side for a day or two. Once you're happy, turn off the Make scenario and the Apify actors.

---

## Everyday changes (no coding needed)

To change anything, open `egazette_tracker.py` on GitHub, click the **pencil icon** (Edit), make the change and click **Commit changes**.

* **Add or remove a ministry:** edit the `MINISTRY_KEYWORDS` list near the top. Keep the quotes and the comma, e.g. `"ministry of textiles",`. Matching ignores capital letters and treats `&` and `and` the same.
* **Change what the AI writes:** edit the text inside `ANALYSIS_PROMPT`.
* **Use a smarter (more expensive) OpenAI model:** go to **Settings → Secrets and variables → Actions → Variables tab → New repository variable**, set Name `OPENAI_MODEL` and Value e.g. `gpt-4o`.
* **Add more recipients:** update the `EMAIL_TO` secret with comma-separated addresses.
* **Pause the tracker:** **Actions → eGazette Tracker → "…" menu → Disable workflow**.
* **Non-Gmail email (e.g. Outlook / Office 365):** add the repository variables `SMTP_HOST` = `smtp.office365.com` and `SMTP_PORT` = `587`.

## How it avoids missing anything

* Each run reads the first **5 pages** of the recent-uploads list, not just the newest few items. If GitHub starts a run late, or the site is down for a while, the next run still catches up.
* A gazette is only marked "done" **after the email is actually sent**. If sending fails, it is retried on the next run.
* If the PDF or the AI fails, the tracker retries for up to 3 runs. After that, it emails you anyway, without the summary, so you still get the alert.
* If the eGazette website can't be read for **1 hour in a row**, you get an email saying so, and another when it's working again.

## Troubleshooting

| What you see | What to do |
|---|---|
| Red ✗ on a run, log says `SMTP` / `Username and Password not accepted` | Wrong App Password or `SMTP_USER`. Redo Step 5 and update the secrets. |
| Log says `OpenAI error 401` | Wrong `OPENAI_API_KEY`. |
| Log says `OpenAI error 429` / `insufficient_quota` | Add credit to your OpenAI account. |
| Log says `no gazette table was found` | The eGazette website changed its layout. Open the run, download **debug-page** at the bottom, and send it to whoever helps you with this (or to Claude) to update the code. |
| Email alert "cannot read the eGazette site" | Usually the government site is down. It retries automatically, so do nothing unless it lasts more than a day. |
| Push failed / `Permission denied` in the last step | Redo Step 7. |
| Runs stop after a couple of months | GitHub pauses schedules on repositories with no activity. The tracker updates `state.json` daily to prevent this. If it ever happens, go to the Actions tab and click **Enable workflow**. |

**Note on timing:** GitHub starts scheduled runs "as close as possible" to every 15 minutes. At busy times, a run can start 5–20 minutes late. Thanks to the catch-up design above, that delays an email but doesn't lose it.

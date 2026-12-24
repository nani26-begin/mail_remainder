# Mail -> WhatsApp Reminder Bot (100% free)

Checks your Gmail every 5 minutes (read-only) and reads the full text of each new email.
- **Important job updates** (interview invites, shortlisting, offers, tests, rejections): you get a WhatsApp message
  right away, like "Hi Ajit, you have a new email update: ...".
- **Anything with a date and time**: you also get a reminder about **5 hours** and **1 hour** before.

## What is free, and what to watch

| Part | Cost | Notes |
|---|---|---|
| Gmail API | Free | Read-only. No card needed. |
| WhatsApp Cloud API test number | Free | Sends to up to 5 numbers you verify (yours is enough). |
| Reading the emails | Free | `rules` = fully offline and private but basic. `gemini` = free tier, more accurate, but Google may use free-tier prompts to improve its products, so your email text is seen by Google. |
| Hosting | Free | GitHub Actions on a **public** repo (no server), or your own computer. |

Things that are not perfect on a free setup:
- GitHub's shortest schedule is every 5 minutes, and it often runs late (sometimes 10 minutes or more when GitHub is busy), so a new-mail message can arrive a few minutes after the email. Reminders are sent up to 10 minutes early to cover that, so they say "in about 5 hours".
- The bot reads the text of the email, not attachments or images. If an interview time is only in a PDF or an image, it will not be found.
- On the very first run it saves your recent emails quietly, so you are not flooded with messages about old mail. At most 8 update messages are sent per check.
- GitHub switches off scheduled jobs in a public repo after 60 days with no repository activity. The workflow re-enables itself every run, but if reminders stop, open the Actions tab and click **Enable workflow**. Check it once a month.
- Free tiers can change. Re-check the Gemini model name (Google AI Studio) and Meta's test-number limits if something stops working.

## Setup (about 45 minutes, once)

### 1. Gmail (read-only login)
1. https://console.cloud.google.com > create a project > APIs & Services > Library > enable **Gmail API**.
2. OAuth consent screen: External, add your Gmail as a test user, then click **Publish app** (In production).
   If you leave it in Testing, Google expires your login every 7 days.
3. Credentials > Create credentials > OAuth client ID > **Desktop app**. Download it as `credentials.json` into this folder.
4. On your computer: `pip install -r requirements.txt`, then `python app.py`. Sign in in the browser (choose
   Advanced > continue on the "unverified app" screen: it is your own app). This creates `token.json`. Stop with Ctrl+C.

### 2. WhatsApp (official Cloud API, free test number)
1. https://developers.facebook.com > create an app (Business) > add **WhatsApp**.
2. WhatsApp > API Setup: add **your own WhatsApp number** as the recipient and verify it. Copy the **Phone number ID**.
3. Create a permanent token: Business settings > Users > System users > add one, give it your app with the
   `whatsapp_business_messaging` and `whatsapp_business_management` permissions, generate a token.
   (The temporary token on the API Setup page expires within about a day.)
4. Create **two** templates in WhatsApp Manager > Message templates (category **Utility**, language English).
   WhatsApp rejects templates that start or end with a variable, so keep the plain words at the end:
   - Name `mail_update`, body: `Hi {{1}}, you have a new email update: {{2}} (from {{3}}). {{4}} Please check your inbox for the full email.`
   - Name `interview_reminder`, body: `Reminder: {{1}} is at {{2}} IST ({{3}}). Link: {{4}} Please be ready on time.`
   Wait until both show **Approved**. Why templates: WhatsApp only allows free text within 24 hours of your last message
   to the number, and these messages are sent by the bot at any time.
   If Meta will not let you create templates on the test number, set `TEMPLATE_NAME` and `UPDATE_TEMPLATE` to empty to
   send plain text, then send any message to the test number each morning to keep the 24-hour window open.
5. Test it: put the values in `.env` (copy `.env.example`) and run `python app.py test`. You should get "hello_world" on WhatsApp.

### 3. Free AI key (optional, more accurate)
Skip this if you want the fully offline `rules` version. Otherwise get a free key at https://aistudio.google.com and use
`EXTRACTOR=gemini`. Always check the first few reminders against your real emails.

### 4A. Run it free on GitHub (no server)
1. Create a **public** repo named `mail-reminder` and push this folder (see "Publish to GitHub" below).
2. Make an encryption key for the saved state, and copy the output:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
3. Repo > Settings > Secrets and variables > Actions > **New repository secret**. Add these:
   - `GOOGLE_TOKEN_JSON` = the full contents of your `token.json` file
   - `STATE_KEY` = the key from step 2
   - `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `MY_WHATSAPP_NUMBER`
   - `GEMINI_API_KEY` (only if you use gemini; otherwise edit the workflow to `EXTRACTOR: rules`)
4. Actions tab > **Mail reminder** > **Run workflow**. Open the run and read the log. After this it runs every 5 minutes by itself.

Secrets are hidden and never appear in a public repo. The saved list of events is encrypted with `STATE_KEY`, so nobody can read it.

### 4B. Or run it on your own computer
`python app.py` and keep the computer on and awake. To start it automatically on a Linux machine, use
`mail-reminder.service` (edit the user and paths, copy it to `/etc/systemd/system/`, then
`sudo systemctl enable --now mail-reminder`).

## Commands
```
python app.py          # keep running on your computer
python app.py once     # one check, then exit (GitHub Actions uses this, every 5 minutes)
python app.py list     # see saved upcoming events
python app.py test     # send a test WhatsApp message
```

## Publish to GitHub
Create an empty public repository on github.com (do not tick "Add a README"), then:
```
git init
git add .
git status        # CHECK: .env, token.json, credentials.json, reminders.db, state.enc must NOT be listed
git commit -m "Mail to WhatsApp reminder bot"
git branch -M main
git remote add origin https://github.com/<your-username>/mail-reminder.git
git push -u origin main
```
If a secret is ever pushed by mistake, deleting the file is not enough: revoke the key or token immediately
(Meta system user, Google account permissions, AI Studio key) and make a new one.

## Safety
- Gmail access is **read-only**: the bot cannot send, delete or change emails.
- Never share or upload `.env`, `token.json` or `credentials.json`. Treat `token.json` like a password.
- Email text is only read by the bot. The `rules` version keeps it on your side. The `gemini` version sends email text to Google.
- The bot can misread an unusual email. Do not rely on it alone for anything critical.

# How to Stop or Pause Darwin Event Finder

> **Note:** The "ask first" email feature (weekly email with *Add to Google Calendar*
> buttons) has **not been built yet**. Right now the program adds matching events
> straight to Google Calendar. The only emails you get today are GitHub's
> notifications about workflow runs (see section 4).
> Everything below works now and will still work once email is added.

---

## 1. Pause it (recommended, easy to undo)

Pausing stops **everything**: no websites fetched, no Gemini calls, no calendar
changes and, once it's built, no emails. It stays paused until you turn it back on.

### On GitHub (the automatic Wednesday run)
1. Open the repo on GitHub → **Settings** → **Secrets and variables** → **Actions**
2. Open the **Variables** tab (not Secrets)
3. **New repository variable** → Name: `PAUSED`, Value: `true` → **Add variable**

**To resume:** edit `PAUSED` to `false`, or delete the variable.

The workflow still starts each Wednesday but exits within seconds, with the log message
`Darwin Event Finder is PAUSED`. It finishes successfully, so GitHub sends no failure emails.

### On your Mac
Edit the last line of `.env`:

```
PAUSED=true
```

Change it back to `PAUSED=false` to resume.

`true`, `yes`, `on` and `1` all mean paused (any capitalisation). Anything else,
including an empty value, means it runs.

---

## 2. Turn off the weekly schedule completely

This stops GitHub from starting the job at all.

1. GitHub repo → **Actions** tab
2. Click **Darwin Event Finder** in the left sidebar
3. Click **⋯** (top right) → **Disable workflow**

**To turn it back on:** same place → **Enable workflow**.

> GitHub also disables scheduled workflows on its own if the repo has no activity
> for 60 days. If it stops running unexpectedly, check here.

---

## 3. Remove events it already added

The program never deletes anything from your calendar. To remove an event, open it in
Google Calendar → 🗑️ **Delete**. It won't be added again, because it's recorded
in `seen_events.json`.

Every event it creates includes the line *"Added by Darwin Event Finder"* in its
description. Search your calendar for that text to find all of them.

---

## 4. Stop GitHub notification emails

GitHub emails you when a scheduled run fails.

1. GitHub (top-right avatar) → **Settings** → **Notifications**
2. Under **System → Actions**, untick **Email** (or untick
   *Only notify for failed workflows*)

---

## 5. Shut it down permanently

Do these if you never want it to run again, or if you think a key has leaked:

| Step | Where |
|---|---|
| Disable the workflow | Section 2 above |
| Delete the Gemini API key | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) → 🗑️ |
| Remove calendar access | Google Calendar → calendar **Settings and sharing** → *Share with specific people* → remove `darwin-event@darwin-events.iam.gserviceaccount.com` |
| Delete the service account key | Google Cloud Console → IAM & Admin → Service Accounts → `darwin-event` → **Keys** → 🗑️ |
| Delete the GitHub secrets | Repo → Settings → Secrets and variables → Actions → delete the 3 secrets |
| *(Once email exists)* Revoke the Gmail App Password | Google Account → Security → App passwords → 🗑️ |
| Delete local secrets | Delete `.env` and the downloaded service-account `.json` file |

After the calendar access and keys are removed, the program can't add anything
even if it does run.

---

## Quick reference

| I want to… | Do this |
|---|---|
| Pause for now, resume later | `PAUSED=true` (section 1) |
| Stop the weekly schedule | Disable workflow (section 2) |
| Undo an event it added | Delete it in Google Calendar |
| Stop GitHub emails | GitHub notification settings (section 4) |
| Kill it for good | Section 5 |

# StoryMap Snapshot app: setup guide

Students submit ArcGIS StoryMap links in Canvas, then can keep editing them after the deadline. This app saves a PDF of each student's story into a folder you choose, such as your course's SharePoint folder, so you keep the version they submitted. Save them with one click when you start grading, or let the app save them automatically just after each deadline.

It takes about 10 minutes to set up. No technical knowledge is needed.

**Student information stays with you.** Names, sections, links and the PDFs go only from Canvas and ArcGIS to your computer and the folder you choose. Nothing is sent to the app's developer, to GitHub, to an AI service or anywhere else, and the app has no analytics or tracking. GitHub only hosts the public code and the downloads.

**Before you start, you need:**
- A Mac (2020 or newer, Apple chip) or a Windows PC
- Google Chrome or Microsoft Edge (every Windows PC already has Edge)
- Instructor or TF access to the course in Canvas

**Jump to:** [Setup](#1-download-and-open-the-app) · [Saving the PDFs](#6-save-the-pdfs) · [**Reading the results**](#reading-the-results) · [Before grading: check for changes](#before-grading-check-for-changes) · [If something goes wrong](#if-something-goes-wrong)

---

## 1. Download and open the app

Download the zip for your computer from the **[download page](https://augusta2022.github.io/storymap-snapshot-app/download.html)**, then double-click it to unzip it.

**Mac**
1. In Finder, drag **StoryMap Snapshot** into your **Applications** folder. (This matters: automatic saving can't run from Downloads.)
2. Double-click it. The first time, macOS says it can't check the app for malicious software. Click **Done**, then open **System Settings → Privacy & Security**. Scroll down and click **Open Anyway** next to "StoryMap Snapshot", and confirm.
3. If macOS later asks to let StoryMap Snapshot **"update or delete other applications"** (or shows it under **Privacy & Security → App Management**), click **Don't Allow** and leave it switched off. The app doesn't need it.

**Windows**
1. Move the unzipped **StoryMap Snapshot** folder into **Documents**. (Not Downloads.)
2. Open the folder and double-click **StoryMap Snapshot.exe**. If a blue "Windows protected your PC" box appears, click **More info → Run anyway**.

> **Windows is less tested.** The Windows version is built from the same code as the Mac one, but it hasn't been tried on a real Windows PC yet. Before you rely on it, try it well before the deadline: make a test PDF (step 6). If you use automatic saving, turn it on and check that the page lists the next save time. Windows also doesn't show the "Saved N PDFs" pop-up, so check **Status** or the PDF folder instead. If something doesn't work, send the **Activity log** (or the file *%APPDATA%\StoryMap Snapshot\log.txt*) to whoever shared the app with you.

The app opens a settings page in your web browser. Everything below happens on that page.

> **About these warnings.** Apple and Microsoft show them for any app that isn't signed with a paid developer certificate, and this one isn't. Clicking past them means you're trusting where you got it from. Only download it from the official download page or the project's GitHub release. If your IT team wants to check a download, the release page explains how to confirm it was built from the published code.

## 2. Connect to Canvas

1. In Canvas, click **Account → Settings**, scroll to **Approved Integrations**, and click **+ New Access Token**.
2. Purpose: "StoryMap snapshots". Expires: a date after the end of term. Click **Generate Token** and copy it.
3. Paste it into the app and click **Connect**.

**Know what a token is:** it can do anything *you* can do in Canvas, in every course you're in. The app only uses it to read your courses, assignments, sections and submissions. To limit the risk:

- Set the expiry date to the end of term, and delete the token in Canvas when you no longer need it (Account → Settings → Approved Integrations).
- The app keeps the token in your Mac's Keychain (Windows: Credential Manager), not in a plain file, and only ever sends it to the Canvas address shown in the app, over HTTPS.

## 3. Choose the assignments

Pick your course, then tick each assignment where students submit a StoryMap link. You can add assignments from more than one course.

The app reads each assignment's deadline from Canvas, and each student's own deadline if they have an extension entered in Canvas.

## 4. Choose where the PDFs go

To save straight into SharePoint, connect the SharePoint folder to your computer once:

1. Open the SharePoint folder in your web browser.
2. Click **Sync** (or **Add shortcut to My files**) in the toolbar. OneDrive may ask you to sign in.
3. Back in the app, click **Choose…** and select that folder. On a Mac, it's under **OneDrive** in Finder's sidebar; on Windows, it's in File Explorer's sidebar under your school's name.

The app makes a subfolder for each course and assignment. It names files **Jane-Doe_103.pdf** (student name, then section). Drafts saved before the deadline go into a **Drafts** folder inside it. Each assignment folder also gets a spreadsheet, `_manifest.csv`; see "Reading the results" below.

Also set **Minutes after the deadline**. Automatic saving (step 6) waits this long after the deadline, so a student who submits at the last second is included.

## 5. Sign in to ArcGIS (if stories aren't public)

If students share their stories only with Harvard, rather than with everyone, the app needs to sign in as you to see them.

Click **Sign in to ArcGIS**. A browser window opens; sign in with HarvardKey as usual. The window closes by itself when you're done. The sign-in is saved encrypted on your computer.

The app only ever opens **ArcGIS links**. If a student submits some other kind of link, the app doesn't open it. It lists the student as `not_arcgis` in the spreadsheet so you can check that one by hand.

**The sign-in lasts about two weeks.** Do it again the day before each deadline.

**Tell your students:** share the story with the Harvard organization (or with everyone), and share the maps inside it the same way. Maps shared only with the student come out blank.

## 6. Save the PDFs

There are two ways. Use either or both.

### Save unsaved now (by hand)

Click **Save unsaved now**. The app saves a PDF of every submitted story that hasn't been saved yet. It takes about a minute per 20 students.

- **After a student's deadline**, this is their real copy, saved in the assignment folder. Use the button after the deadline, and again later for late submissions and students with extensions.
- **Before a student's deadline**, it saves a **draft** instead, in the **Drafts** folder. Drafts don't count: the student still needs saving after the deadline.

Saving by hand some time after the deadline is fine. Students can edit in between, so the PDF shows the story when you clicked. The spreadsheet marks anyone who edited after the deadline (**edited_after_deadline = YES**, with the time).

### Automatic saving at the deadline (optional)

Click **Turn on automatic saving**. The page lists the next save times. A few minutes after each assignment's deadline (the minutes from step 4), the computer saves everyone who submitted. Nothing runs in between, and you can close the page with **Close app**.

- **The computer has to be on around the deadline.** If it was asleep or off, the app saves as soon as it's back, and the spreadsheet flags anyone who edited in between. For a laptop: plugged in, lid open.
- **Each deadline is saved once.** Late submissions and students with a later deadline aren't saved automatically: use **Save unsaved now** for them.
- **If a deadline changes in Canvas,** open the app once so it picks up the new time.

### Try it first

Under **Test one StoryMap link**, paste any StoryMap link and click **Make test PDF**. The PDF opens when it's ready.

---

## Reading the results

Open `_manifest.csv` in each assignment folder (it opens in Excel). One row per student:

| Column | What it tells you |
|---|---|
| **status** | `captured`: saved. `draft_saved`: only a draft so far (the **note** column names the file). `waiting_for_deadline`: the student's deadline hasn't passed. `no_link`: the student hasn't submitted a link. `no_access`: the story is private or deleted; once the student fixes the sharing, click **Save unsaved now** again. `not_arcgis`: the student submitted a non-ArcGIS link, which the app doesn't open; check it by hand. |
| **edited_after_deadline** | **YES** means the student republished the story after the deadline. **no** means the PDF matches the story as it stood at the deadline. |
| **changed_since_snapshot** | Filled in by **Check for changes** (below). **YES** means the live story differs from the saved PDF. |
| **updated_file** | The PDF of the newer version, saved next to the deadline PDF |
| **captured_at** | When the PDF was made (UTC: Boston time + 5 hours in winter, + 4 in summer) |
| **late_submission** | Canvas marked the submission late |

Every PDF page also has a small header with the capture time and the link.

## Before grading: check for changes

In the app, click **Check for changes**. For every student already saved, the app looks at the live StoryMap. If the student republished it after their PDF was made, the app:

- saves the new version as an extra PDF, `Jane-Doe_103_updated-<date>.pdf`, and keeps the deadline PDF unchanged
- marks the student **YES** under `changed_since_snapshot` and `edited_after_deadline` in the spreadsheet.

Graders can read the live stories in ArcGIS as usual. Only for students marked **YES** do they need the deadline PDF, which is the version to grade. Run it just before grading; it takes about a minute per 20 students.

### Why not just use "Date modified" in ArcGIS?

ArcGIS lists a **Date modified** for each story, and that's the same date the app reads. But your ArcGIS content list only shows stories that are shared with you or with one of your groups, so some submissions are missing there. The app reads the date through each student's submitted link instead, so it covers every student whose story it can open.

A **YES** can also come from a small change, such as a new title or cover image, not just new content. Compare the two PDFs before deciding.

## Files are never overwritten

The app never replaces a saved PDF. If a student submits a different link after their PDF was made, the app saves the new one too, with `_resubmitted` in the name. Drafts have the date and time in their name, so each one is kept.

## Changing things later

### Updating to a new version

Your settings, sign-ins and saved PDFs are kept when you update. Don't update during the hour after a deadline, while the app may be saving PDFs.

Versions before December 10, 2026 checked every hour. If you had that turned on, the new version replaces it with automatic saving at each deadline when you first open it.

**Mac**
1. Open the app and click **Close app**.
2. Download the new zip from the [download page](https://augusta2022.github.io/storymap-snapshot-app/download.html) and double-click it to unzip.
3. In Finder, drag the new **StoryMap Snapshot** into **Applications**. When asked, click **Replace**.
4. Open it from Applications. If macOS warns about the app again, follow step 1 above. If it asks about the Keychain, enter your Mac password and click **Always Allow**.
5. If you use automatic saving, check that step 5 on the settings page lists the next save time.

**Windows**
1. Open the app and click **Close app**.
2. Download the new zip from the [download page](https://augusta2022.github.io/storymap-snapshot-app/download.html), right-click it and choose **Extract All…**
3. In **Documents**, delete the old **StoryMap Snapshot** folder, then move the new one there. Keep the same name and place: automatic saving looks for the app there.
4. Open **StoryMap Snapshot.exe**. If Windows shows the blue warning again, click **More info → Run anyway**.
5. If you use automatic saving, check that step 5 on the settings page lists the next save time.

### Changing settings

Open the app again: double-click it as in step 1. You can then:
- add or remove assignments
- change the folder
- sign in to ArcGIS again
- turn automatic saving on or off

## If something goes wrong

- **macOS asks whether StoryMap Snapshot may use "confidential information" stored in your keychain:** click **Always Allow**. This is the app reading your saved Canvas token. It can happen again after you install a new version, so open the app once after updating, rather than letting the first ask come at the deadline.

- **The status shows "no access" for many students:** your ArcGIS sign-in has probably expired. Sign in again (step 5), then click **Save unsaved now**.
- **Some maps are blank in a PDF:** the student shared those maps only with themselves. 3D scenes can also come out blank.
- **Nothing happened at the deadline:** check that automatic saving was on and the computer was on. Open the app (it catches up when opened) and look at **Status → Activity log**. You can always click **Save unsaved now**.
- **Something fails on Windows:** the Windows version hasn't been tested much yet (see step 1). Copy the **Activity log**, or the file *%APPDATA%\StoryMap Snapshot\log.txt*, and send it to whoever shared the app with you.
- **macOS asks to let the app "update or delete other applications":** click **Don't Allow**. The app doesn't need it. The request most likely comes from Chrome's own updater, which wakes up when the app uses Chrome to make PDFs.

To remove the app completely: open it, turn automatic saving off, then delete it. On a Mac, also delete the folder *~/Library/Application Support/StoryMap Snapshot*. On Windows, delete *%APPDATA%\StoryMap Snapshot*.

# StoryMap Snapshot

A desktop app for Mac and Windows for instructors whose students submit ArcGIS StoryMap links in Canvas.

Shortly after each student's deadline, it saves their StoryMap as a PDF (`Jane-Doe_103.pdf`) into a folder you choose, such as a SharePoint folder synced with OneDrive. You keep the version they submitted, even if they edit the story later. Before grading, **Check for changes** finds anyone who republished after their snapshot, saves the newer version as an extra PDF, and flags them in a spreadsheet.

## Download

**[Latest Mac and Windows downloads](../../releases/tag/app)**

Setup takes about 10 minutes; see the **[setup guide](APP-GUIDE.md)**. The same guide is inside the app.

## What's here

| File | What it is |
|---|---|
| `app.py` | The app: a settings page in your browser, plus an hourly background check |
| `snapshot.py` | The capture engine: reads Canvas, opens each StoryMap, saves PDFs |
| `APP-GUIDE.md` | Setup guide for users |
| `download.html` | A download page you can host anywhere |
| `.github/workflows/build-app.yml` | Builds the Mac and Windows apps and publishes them to the `app` release |

This repository holds code only, no course or student data. Each person's settings, Canvas token and PDFs stay on their own computer.

## Building

Run **Actions → Build desktop app → Run workflow**. The zips are attached to the `app` release about ten minutes later.

To run from source: `pip install -r requirements.txt`, then `python app.py`.

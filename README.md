# StoryMap Snapshot

A desktop app for Mac and Windows for instructors whose students submit ArcGIS StoryMap links in Canvas.

With one click, or automatically just after each deadline, it saves every student's StoryMap as a PDF (`Jane-Doe_103.pdf`) into a folder you choose, such as a SharePoint folder synced with OneDrive. You keep the version they submitted, even if they edit the story later. Before grading, **Check for changes** finds anyone who republished after their snapshot, saves the newer version as an extra PDF, and flags them in a spreadsheet.

## Download

**[Download page](https://augusta2022.github.io/storymap-snapshot-app/download.html)**. You can also get the zips straight from the [latest release](https://github.com/augusta2022/storymap-snapshot-app/releases/tag/app).

Setup takes about 10 minutes; see the **[setup guide](https://github.com/augusta2022/storymap-snapshot-app/blob/main/APP-GUIDE.md)**. The same guide is inside the app.

## What's here

| File | What it is |
|---|---|
| `app.py` | The app: a settings page in your browser, plus optional timers that save just after each deadline |
| `snapshot.py` | The capture engine: reads Canvas, opens each StoryMap, saves PDFs |
| `APP-GUIDE.md` | Setup guide for users |
| `download.html` | A download page you can host anywhere |
| `.github/workflows/build-app.yml` | Builds the Mac and Windows apps, attests their provenance, and publishes them to the `app` release |
| `tests/` | Checks for the link allow-list, Canvas token safety and redirect blocking |

This repository holds code only, no course or student data. Each person's settings and PDFs stay on their own computer. Their Canvas token is kept in the Mac Keychain or Windows Credential Manager, and their ArcGIS sign-in is stored encrypted.

**Status:** a personal tool, not an officially approved Harvard or Canvas integration. Each user supplies their own Canvas token.

## Checking a download

The apps aren't signed with Apple or Microsoft developer certificates. Each release lists SHA-256 checksums, and each zip has a GitHub build-provenance attestation:

```
gh attestation verify StoryMap-Snapshot-Mac.zip -R augusta2022/storymap-snapshot-app
```

## Building

Run **Actions → Build desktop app → Run workflow**. The zips are attached to the `app` release about ten minutes later.

To run from source: `pip install -r requirements.txt`, then `python app.py`.

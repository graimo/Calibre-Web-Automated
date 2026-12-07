# Calibre-Web Automated _(formerly Calibre-Web Automator)_

![Calibre-Web Automated](README_images/CWA-banner.png "Calibre-Web Automated")

## Making Calibre-Web your _dream_, all-in-one self-hosted digital library solution.

![Docker Pulls](https://img.shields.io/docker/pulls/crocodilestick/calibre-web-automated)
![GitHub Release](https://img.shields.io/github/v/release/crocodilestick/calibre-web-automated)
![GitHub commits since latest release](https://img.shields.io/github/commits-since/crocodilestick/calibre-web-automated/latest)
![OAuth 2.0 + OIDC](https://img.shields.io/badge/OAuth-2.0%20%2B%20OIDC-blue?style=flat&logo=oauth)

# Supporting the Project ❤️

CWA is and always will be free and open source. If it makes your library life easier and you're able to support development, contributions go directly to:
- Testing hardware (ereader devices & tablets ect.)
- Development tools and infrastructure
- Coffee ☕ (lots of coffee)

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/crocodilestick)

## _Quick Access_

- [**Fork customizations**](#fork-customizations) 🍴 — _what this fork changes vs. upstream CWA_
- [Features](#features) 🪄
- [Releases](https://github.com/crocodilestick/Calibre-Web-Automated/releases) 🆕
- [Roadmap](#features-currently-under-active-development-and-on-our-roadmap-️️) 🛣️
- [How to Install](#how-to-install-): 📖
  - [Quick Install](#quick-install-) 🚀
  - [Docker-Compose](#using-docker-compose-recommended) 🐋⭐(Recommended)
  - [Users Migrating from stock Calibre Web](#users-migrating-from-stock-calibre-web) 🔄
  - [Post-Install Tasks](#post-install-tasks) 🏁
    - [Default Login Credentials 🔑](#default-admin-login)
- [Usage](#usage-) 🔧
  - [Adding Books to Your Library](#adding-books-to-your-library)
  - [KOReader Syncing (KOSync)](#koreader-syncing-kosync-) 📖⚡
  - [OAuth Authentication Setup](#enhanced-oauth-20oidc-authentication-) 🔐
- [For Developers](#for-developers---building-custom-docker-image) 🚀
- [Further Development](#further-development-️) 🏗️

## Fork Customizations

> 🍴 **This is a personal fork of [Calibre-Web-Automated](https://github.com/crocodilestick/Calibre-Web-Automated)**, published as the Docker image `graimo/calibre-web-automated:synology` and tuned for a **multi-user Synology (x86_64)** deployment. Everything below is layered *on top of* upstream CWA; all original CWA features remain. This section documents only what differs from upstream.

### 👥 Per-user book ownership (isolated libraries)

A single physical Calibre library is shared by everyone, but each book records its **owners** so users only see their own books.

- Ownership is stored as stable **user IDs** in a hidden, multi-value custom column `#owner`. A book can have **several owners** (sharing).
- **Opt-in toggle** *"Per-user book ownership"* in **CWA Settings** (off by default). When on, **every** user — admins included — sees only the books they own. Admins are isolated by default too, but get a **"Books view" toggle** in the top bar to reveal the whole library on demand (per session), so they keep full oversight/management without seeing everyone's books all the time. Turning the setting off restores the shared-library behaviour.
- **Automatic assignment on ingest:** a book dropped in the per-user folder `/cwa-book-ingest/<username>/` is assigned to that user. Per-user drop folders are created automatically when a user is created and removed (if empty) when the account is deleted.
- **Sharing:** an owner (or an admin) can share a book with other users via a **Share** button on the book page. Each owner keeps their **own** reading progress, bookmarks and shelves for the same book (all per-user state stays keyed on the book id in `app.db`).
- **Owner-aware delete:** when a shared book is "deleted" by one of several owners, only that user's ownership (and their per-user state for it) is dropped — the file survives for the remaining owners. The book is physically removed only when the **last** owner deletes it.
- Implemented additively: it reuses CWA's existing restricted-custom-column visibility filter, so no existing per-user feature is affected. The `#owner` column is created automatically at container start (no Calibre binaries required).

### 🔎 Native, Calibre-free metadata fetching

- Removed the Calibre-desktop-based metadata provider (it relied on QtWebEngine, which crashes on older kernels such as Synology's 4.4).
- Added native **Google Books** (optional API key) and **Open Library** providers, with **confidence-scored best-match selection** (title/author/cover/description) so only a good match is applied.
- The Google Books API key is configurable directly in **CWA Settings**.

### 📖 Automatic chapter TOC generation

- On ingest, EPUB/KEPUB files that lack a usable table of contents get one generated **natively** (a chapter per section, built from headings) so readers can show chapter navigation and time-left-in-chapter.
- Only runs when a TOC is missing, never duplicates an existing one, and does not modify the content documents. Toggle in **CWA Settings**.

### 📱 Per-user device profiles

- Each user can select their device type(s) — **Kindle / Kobo / KOReader / generic** — and settings that don't apply to their devices are hidden, decluttering the UI.

### 🎨 UI refresh

- The redesigned dark theme is applied **across the whole app** (not only the CWA settings page), with an improved settings action bar.

### 🐛 Bug fixes vs. upstream

- Fixed `no such table: book_format_checksums` errors that occurred when KOReader sync was disabled (checksum writes are now gated behind the KOReader-sync setting).
- Fixed metadata-fetch timeouts / empty results by replacing the unreliable Calibre provider (see above).
- Fixed duplicate navigation entries so the CWA reader shows a proper chapter index.

### 📦 Packaging

- A GitHub Actions workflow builds and publishes the image to Docker Hub as `graimo/calibre-web-automated:synology` (plus `latest`) for `linux/amd64`, so it can be pulled directly from the Synology Container Manager GUI.

---

## Why does it exist? 🔓

Calibre, while a fantastic tool for its age, has several problems when containerised, including its reliance on a KasmVNC server instance for the UI, which is near impossible to use on mobile and is relatively resource-heavy if you're running a small, lower power server like I am.

For many, Calibre-Web has really swooped in to save the day, offering an alternative to a containerised Calibre instance that's resource-light and with a much more modern UI to boot.

However, when compared to full-fat Calibre, it unfortunately lacks a few core features leading many to run both services in parallel, each serving to fill in where the other lacks, resulting in an often clunky, imperfect solution.

## Goal of the Project 🎯

Calibre-Web Automated aims to be an all-in-one solution, combining the modern lightweight web UI from Calibre-Web with the robust, versatile feature set of Calibre, with a slew of extra features and automations thrown in on top.

![Calibre-Web Automated Example Homepage](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/CWA-Homepage.png?raw=true)
![Calibre-Web Automated Example Book Page](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/new-book-details-page.png?raw=true)
<p style="text-align:center;"><i>CWA allows you to keep your ebook library accessible & organised and looks good while doing it</i> 😎🦚</p>

## _Affiliated Projects_ 👬

### Shelfmark: Book Downloader

- An intuitive web interface for searching and requesting book downloads, designed to work seamlessly with Calibre-Web-Automated. This project streamlines the process of downloading books and preparing them for integration into your Calibre library

> [!IMPORTANT]  
> CWA does not approve of or support piracy of copyrighted materials and is not responsible for user behaviour

[<img src="https://raw.githubusercontent.com/vadret/android/master/assets/get-github.png" alt="Get it on GitHub" height="80">](https://github.com/calibrain/shelfmark)

___

### Calibre-Web Companion

- Built with **Flutter** and using **Material You**, [**Calibre Web Companion**](https://github.com/doen1el/calibre-web-companion) is an **unofficial companion application** for **Calibre Web** & **Calibre Web Automated** that allows you to browse your book collection and download books directly on your device, providing a much **more modern, mobile-friendly UX** than either service can currently provide on its own

<br>

[![Calibre Web Companion Preview](README_images/cw-companion-screenshots.png)](https://github.com/doen1el/calibre-web-companion)

[<img src="README_images/google-play.png" alt="Get it on Google Play" height="80">](https://play.google.com/store/apps/details?id=de.doen1el.calibreWebCompanion)
[<img src="https://fdroid.gitlab.io/artwork/badge/get-it-on.png" alt="Get it on F-Droid" height="80">](https://f-droid.org/en/packages/de.doen1el.calibreWebCompanion/)
[<img src="https://raw.githubusercontent.com/vadret/android/master/assets/get-github.png" alt="Get it on GitHub" height="80">](https://github.com/doen1el/calibre-web-companion)

## Join our Community! ❤️

- I want to say a **big thanks** 🙏 to all the members of this community that have taken the time to participate in the testing and development of this project and we encourage anyone who would like to to contribute in some way. Anyone of any level is welcome and every little helps!
- **For anyone that wish to contribute to this project in some way**, please reach out on our Discord Server and see how you can best get involved:\
    \
    [![](https://dcbadge.limes.pink/api/server/https://discord.gg/EjgSeek94R)](https://discord.gg/EjgSeek94R)

- Or alternatively make your own companion project, come hang out and or come get help if you're facing issues :)

## 🚨 Deploying on Network Shares (NFS/SMB) 🚨

- CWA now supports network-share deployments via `NETWORK_SHARE_MODE=true`
  - This disables SQLite WAL on `metadata.db` and `app.db` to prevent locking issues
  - Skips recursive ownership changes that often fail on NFS/SMB
  - Switches ingest/metadata watchers to a polling-based watcher for reliability
- Network shares are still slower than local disks, but are now fully supported with this mode enabled

### Network shares and SQLite WAL mode

- CWA optimizes SQLite concurrency by enabling Write-Ahead Logging (WAL) on local disks.
- Some network filesystems (NFS/SMB) do not fully support WAL or reliable file locking, which can cause intermittent "database is locked" errors or corruption risks.
- If you are deploying on a network share, set the following environment variable to disable WAL:

  - `NETWORK_SHARE_MODE=true`

This tells CWA to avoid enabling WAL on the Calibre `metadata.db` and the `app.db` settings database. It also disables recursive ownership changes (`chown`) performed by init/maintenance scripts to avoid permission issues on network filesystems. Default is `false` (WAL enabled) for better performance on local disks.

#### File watching on network shares

- By default, CWA uses Linux `inotify` (via `inotifywait`) to detect new files in the ingest folder with minimal latency and overhead.
- On network shares (NFS/SMB), filesystem events can be unreliable or unavailable. When `NETWORK_SHARE_MODE=true` is set, CWA switches the ingest and metadata watcher services to a polling-based watcher that periodically scans for changes. This improves reliability on NAS/network mounts at the cost of slightly higher I/O and up to a few seconds of latency.
- On Docker Desktop (Windows/macOS), the container runs on a LinuxKit/WSL2 VM and host-mounted paths may not propagate `inotify` events reliably. CWA auto-detects Docker Desktop at startup and prefers the same polling watcher for reliability.
- Advanced: You can also force polling regardless of share mode by setting `CWA_WATCH_MODE=poll`.

### Running behind multiple proxies (Cloudflare Tunnel, reverse proxy)

- CWA uses Werkzeug's ProxyFix middleware to properly handle `X-Forwarded-For`, `X-Forwarded-Proto`, and other proxy headers.
- By default, it trusts **1 proxy** in the chain. If you have multiple proxies (e.g., Cloudflare Tunnel → nginx → CWA), set:

  - `TRUSTED_PROXY_COUNT=2` (or the total number of proxies in your chain)

- **Why this matters**: Session protection validates requests based on the client's IP address. If ProxyFix doesn't trust enough proxies, it may see different IPs between requests, causing "Session protection triggered" warnings and forcing re-login.
- **Troubleshooting**: If you see frequent session protection warnings in logs, check your proxy chain depth and adjust this variable accordingly.

## **_Features:_**

### CWA supports all Stock CW Features:
| | | |
|     :---:    |     :---:      |     :---:     |
| Modern & responsive Bootstrap 3 HTML5 interface | Comprehensive user management with per-user permissions | OPDS feed for ereader apps |
| eBook metadata editing and deletion support | Metadata download from various sources (extensible via plugins) | eBook download restriction to logged-in users |
| Public user registration support | Send eBooks to E-Readers with a single click | Sync Kobo devices with your Calibre library |
| In-browser eBook reading support for multiple formats | Content hiding based on categories and Custom Column content per user | "Magic Link" login for easy access on eReaders |
| Enhanced OAuth 2.0/OIDC authentication with auto-discovery | Advanced search and filtering options | Multilingual user interface supporting 20+ [languages](https://github.com/janeczku/calibre-web/wiki/Translation-Status) |

## Plus these _**CWA Specific Features**_ on top:

#### Click a feature below to read about it in more detail:

| | | |
|     :---:    |     :---:      |     :---:     |
| [Automatic Ingest Service ✨](#automatic-ingest-service-) | [Automatic Conversion Service 🔃](#automatic-conversion-service-) | [Automatic Enforcement of Covers & Metadata 👀📔](#automatic-enforcement-of-changes-made-to-covers--metadata-through-the-calibre-web-ui-) |
| [Batch Editing & Deletion 🗂️](#batch-editing--deletion-️️) | [Automated Back Up Service 🔒](#automated-back-up-service-) | [Automated Setup Experience for New Users 🦮](#library-auto-detect-️) |
| [Automatic EPUB Fixer Service 🔨](#automatic-epub-fixer-service-) | [Multi-Format Conversion Service 🌌](#simple-to-use-multi-format-conversion-service-) | [Library Auto-Detect 📚🕵️](#library-auto-detect-️) |
| [Smart Duplicate Detection & Management 🔍](#smart-duplicate-detection--management-) | [Magic Shelves 🪄📚](#magic-shelves-) | [Auto-Send to eReader 📧⚡](#auto-send-to-ereader-) |
| [Automatic Metadata Fetch on Ingest 🏷️🤖](#automatic-metadata-fetch-on-ingest-) | [Deep Stats & Analytics 📊✨](#deep-stats--analytics-) | [Easy Dark/ Light Mode Switching ☀️🌙](#easy-dark-light-mode-switching-️) |
| [Internal Update Notification System 🛎️](#internal-update-notification-system-️) | [Auto-Compression of Backed Up Files 🤐](#auto-compression-of-backed-up-files-) | [Additional Metadata Providers 🗃️](#additional-metadata-providers-️) |
| [KOReader Syncing (KOSync) 📖⚡](#koreader-syncing-kosync-) | [Enhanced OAuth 2.0/OIDC Authentication 🔐](#enhanced-oauth-20oidc-authentication-) | [EPUB Fixer 2.0 📧✅](#epub-fixer-20-) |
| [Automatic Hardcover ID Fetch 💜🤖](#automatic-hardcover-id-fetch-) | [Server Stats Tracking Page 📍](#server-stats-tracking-page-) | [Enhanced Send-to-eReader Modal ✉️](#enhanced-send-to-ereader-modal-) |

#### **Automatic Ingest Service** ✨
- CWA currently supports automatic ingest of 27 different popular ebook formats
- Users can configure the services behavior to ignore and/or have certain formats automatically converted to other formats in the Admin Panel

#### **Automatic Conversion Service** 🔃
- On by default though can be toggled off in the CWA Settings page, with EPUB as the default target format
  - _Available target formats include:_ **EPUB**, **MOBI**, **AZW3**, **KEPUB** & **PDF**
- Upon detecting new files in the Ingest Directory, if any of the files are in formats the user has configured CWA to auto-convert to the current target format,
- The following **28 file types are currently supported:**
  - _.acsm, .azw, .azw3, .azw4, .mobi, .cbz, .cbr, .cb7, .cbc, .chm, .djvu, .docx, .epub, .fb2, .fbz, .html, .htmlz, .lit, .lrf, .odt, .pdf, .prc, .pdb, .pml, .rb, .rtf, .snb, .tcr, .txtz_
  - _Note: .acsm requires an additional Calibre plugin_

#### **Automatic Enforcement of Changes made to Covers & Metadata through the Calibre-Web UI!** 👀📔
- In stock Calibre-Web, any changes made to a book's **Cover and/or Metadata** are only applied to how the book appears in the Calibre-Web UI, changing nothing in the ebook's files like you would expect
- This results in a frustrating situation for many CW users who utilise CW's Send-To-Kindle function, and are disappointed to find that the High-Quality Covers they picked out and carefully chosen Metadata they sourced are completely absent on all their other devices! UGH!
- CWA's **Automatic Cover & Metadata Enforcement Feature** makes it so that **WHATEVER** you changes you make to **YOUR** books, **_are made to the books themselves_**, as well as in the Web UI, **making what you see, what you get.**

#### **Automated Back Up Service** 🔒
- Worried what will happen if something goes wrong during one of CWA's automated functions? Don't be!
- By default, the originals all files processed by CWA are stored in `/config/processed_books` though this can be toggled in the CWA Settings panel

#### **Smart Duplicate Detection System & Management** 🔍
- Hybrid SQL + fuzzy matching detects duplicates missed by traditional scans
- Post-ingest checks and scheduled incremental scans
- One-click merge, batch operations, and optional auto-resolution
- Configurable matching rules, thresholds, and format awareness

![](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/duplicate-detection-system.gif?raw=true)

#### **Magic Shelves** 🪄📚
- Dynamic, rules-based shelves with rich filters and AND/OR logic
- Pre-built templates (Recent, Highly Rated, No Cover, Incomplete Series, etc.)
- Real-time updates with cached counts and tooltips
- Kobo sync support and optional tag-based syncing

![](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/magic-shelf-showcase.gif?raw=true)

#### **Auto-Send to eReader** 📧⚡
- Automatically email new books after ingest
- Configurable delay to allow metadata/enforcement/EPUB fixes first
- Format selection and multi-recipient sending
- Works with per-user settings and optional custom email subjects

#### **Automatic Metadata Fetch on Ingest** 🏷️🤖
- Optionally fetch and apply metadata automatically during ingest
- Provider hierarchy is respected with smart fallback
- Choose whether to overwrite existing fields or only fill missing data
- Works seamlessly with Auto-Send and EPUB Fixer workflows

#### **Deep Stats & Analytics** 📊✨
- Full analytics center with user activity, library, API usage, and time-based insights
- Export sections to CSV for offline analysis
- User-specific filtering and custom date ranges
- Interactive charts with dark-mode styling

![](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/cwa-stats-showcse.gif?raw=true)

#### **Enhanced Send-to-eReader Modal** ✉️
- Send to multiple devices at once
- Ad-hoc email addresses supported for sharing with friends, family or even temporary devices

![](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/new-send-to-ereader-modal.png?raw=true)

#### **Automatic EPUB Fixer Service** 📧✅
- Ever had it where you're super excited to start reading your next book but for some reason, Amazon's Send-to-Kindle service just keeps rejecting it? Well no more!

- Originally developed by [innocenat](https://github.com/innocenat/kindle-epub-fix), this tool corrects the following potential issues for every EPUB processed by CWA:
  - Fixes UTF-8 encoding problem by adding UTF-8 declaration if no encoding is specified
  - Fixes hyperlink problem (result in Amazon rejecting the EPUB) when NCX table of content link to `<body>` with ID hash.
  - Detect invalid and/or missing language tag in metadata, and prompt user to select new language.
  - Remove stray `<img>` tags with no source field.
  - Resolves several EPUB compatibility issues, such as UTF-8 encoding, hyperlink problems, invalid/missing language tags, and stray image tags.
  - Repairs malformed language tags, XML declarations, and UTF-8 headers
  - Cleans invalid NCX links, broken CSS/fonts, and stray image tags
- This **ensures maximum comparability** for each EPUB file with the Amazon **Send-to-Kindle** service and for those who don't use Amazon devices, has the side benefit of cleaning up your lower quality files!
- Enabled by default, with per-run backups in `/config/processed_books`
- Bulk processing of whole library with progress tracking available in the Admin Panel

![CWA EPUB Fixer Service Web UI](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/README_images/CWA-new-process-ui.gif?raw=true)

#### **Simple to use Multi-Format Conversion Service** 🌌
- This utility gives the user the option to either keep a copy of the original of all converted files in `/config/processed_books` or to trust the process and have CWA simply convert and replace those files (not recommended)
- Full usage details can be found [here](#the-convert-library-tool)

#### **Additional Metadata Providers** 🗃️
- Users can now make use of [isbndb.com](https://isbndb.com/)'s huge database when fetching metadata for the books in their library!
- Access is being provided via [ibdb.dev](https://ibdb.dev/) thanks to a generous donation to the community by [@chad3814](https://www.github.com/chad3814)
- [Hardcover](https://hardcover.app/) and Kobo metadata providers are supported, alongside new LitRes support

#### **KOReader Syncing (KOSync)** 📖⚡
Built-in KOReader progress sync with automatic book identification:
- **Book Identification:** Auto-generates KOReader-compatible partial MD5 checksums for all books
- **Unified Progress:** Syncs KOReader → CWA reading status → Kobo devices
- **Zero Config:** Checksums generated on startup and import, no manual setup
- **Modern Auth:** RFC 7617 HTTP Basic Auth with existing CWA accounts
- **Plugin Available:** Download from `/kosync` endpoint on your CWA instance

#### **Enhanced OAuth 2.0/OIDC Authentication** 🔐
- **Auto-Discovery:** Automatic endpoint configuration via OIDC metadata URLs for seamless setup with providers like Keycloak, Authentik, Google, and Azure AD
- **Manual Override:** Full manual control over OAuth endpoints when auto-discovery isn't available
- **Field Mapping:** Configurable JWT field extraction for usernames and emails to work with any provider's token structure
- **Group-Based Roles:** Automatic admin role assignment based on OAuth provider groups
- **Testing Tools:** Built-in connection testing and validation to ensure your configuration works before going live
- **Enterprise Ready:** Support for custom scopes, multiple authentication methods, and comprehensive troubleshooting
- **📖 [Full OAuth Configuration Guide](https://github.com/crocodilestick/Calibre-Web-Automated/wiki/OAuth-Configuration)** for detailed setup instructions

#### **Automatic Hardcover ID Fetch** 💜🤖
- Background task auto-populates missing Hardcover IDs
- Configurable scheduling with progress tracking in Tasks
- Graceful handling of invalid tokens

#### **Library Auto-Detect** 📚🕵️
  - Made to **MASSIVELY** simplify the setup process for both **new and existing users** alike
  - **New Users without existing Libraries:** 🆕
    - **No library? No problem!**
    - New users without existing Calibre Libraries no longer need to copy and paste `metadata.db` files and point to their location in the Web UI, CWA will now automatically detect the lack of Library in your given bind and automatically create a new one for you! It will even automatically register it with the Web UI so you can really hit the ground running
  - **New or Existing Users with Existing Libraries:**
    - Simply bind a directory containing your Calibre Library (search is done recursively so it doesn't matter how deep in the directory it is) and CWA will now automatically find it and mount it to the Web UI
    - Should you bind a directory with more than 1 Calibre Library in it, CWA will intelligently compare the disk sizes of all discovered libraries and mount the largest one
      - _CWA supports only one library per instance though support for multiple libraries is being investigated for future releases_
      - _In the meantime, users with multiple libraries who don't want to consolidate them are advised to run multiple, parallel instances_

<!-- #### **Easy Dark/ Light Mode Switching** ☀️🌙
  - **Switch between Light & Dark Modes in just one click from anywhere in the Web UI!**
  - Simply click/tap the 🕶️ icon on the  Web UI's navbar and switch between themes at your leisure -->

#### **Internal Update Notification System** 🛎️
  - Users will now be automatically notified of the availability of new updates from within the Web UI
  - Automatically triggered by a difference between the version number of the most recent GitHub release and the version installed
  - Set to only show once per calendar day until updated as to not be annoying
  - _Visible to Admin users only_

#### **Manual Library Refresh** ♻️
  - Ever had books get stuck in the ingest folder after an unexpected power-cut ect.? Well say goodbye to having to manually copy the books to be ingested back in and out of the ingest folder, simply press the `Refresh Library` button on the navbar of the Web UI and anything still sitting in the ingest folder will be automatically ingested!

#### **Auto-Compression of Backed Up Files** 🤐
  - Just before midnight each day, the CWA-Auto-Zipper service will automatically zip together all files processed that day.
  - Minimises disk space usage and helps keep back up files as organised as possible
  - __Enabled by default but can be disabled in the CWA Settings page in the Admin panel__

#### **Batch Editing & Deletion!** 🗂️🗄️
- Say goodbye to clicking that edit button again, and again, and again just to remove or edit a single series!
- To use, simply navigate to the `Books List`page on the left hand side of the Web UI, select the books you wish to edit/ delete and use the buttons either above the table or within the headers to do whatever you need!
- _Courtesy of [@jmarmstrong1207](https://github.com/jmarmstrong1207)_

![](/README_images/cwa-bulk-editting-diagram.png)

# Features Currently Under Active Development and on our Roadmap 🏗️🛣️

#### High Priority 🚨

- New Svelte-based frontend for a modern, faster UI
- New web reader (successor to epub.js) with better performance and features
- More robust, cross-device progress syncing (single source of truth)
- Full Text Search across the library
- Support for Calibre plugins (e.g., DeDRM)
- Split Libraries (metadata and books on separate paths)
- Integration with the Friendliest & Warmest Place on the Internet 🐭🧀

#### Lower Priority 🌱

- Notification system integrations (Telegram, Gotify, ntfy)

Please suggest any ideas or wishes you might have! we're open to anything!

# How To Install 📖

## Quick Install 🚀

1. Download the Docker Compose template file using the command below:

```
curl -OL https://raw.githubusercontent.com/crocodilestick/calibre-web-automated/main/docker-compose.yml
```

2. Move the compose file to an empty folder (e.g. ~/docker/calibre-web-automated/docker-compose.yml). This will be used to store the server data and library

3. Edit the compose file using the comments to help, filling in your Timezone (optional) and desired binds

4. Navigate to where you downloaded the Compose file using `cd` and run:

```
docker compose up -d
```

And that's you off to the races! 🥳 HOWEVER to avoid potential problems and ensure maximum functionality, we recommend carrying out these [Post-Install Tasks Here](#post-install-tasks).

---
## Using Docker Compose 🐋⭐(Recommended)

### 1. Setup the container using the Docker Compose template below: 🐋📜

~~~ bash
---
services:
  calibre-web-automated:
    image: crocodilestick/calibre-web-automated:latest
    container_name: calibre-web-automated
    environment:
      # Only change these if you know what you're doing
      - PUID=1000
      - PGID=1000
      # Edit to match your current timezone e.g. Europe/London, America/New_York - https://en.wikipedia.org/wiki/List_of_tz_database_time_zones
      - TZ=Europe/London
      # Hardcover API Key required for Hardcover as a Metadata Provider, get one here: https://docs.hardcover.app/api/getting-started/
      - HARDCOVER_TOKEN=your_hardcover_api_key_here
      # If your library is on a network share (e.g., NFS/SMB), disable WAL to reduce locking issues
      # Accepts: true/false (default: false)
      - NETWORK_SHARE_MODE=false
      # Override the default port (8083) for the web server.
      # Accepts any valid port number.
      - CWA_PORT_OVERRIDE=8083
      # Multi-library is opt-in. Never enable it without the persistent bind below.
      - MULTI_LIBRARY_ENABLED=false
      - CALIBRE_LIBRARIES_ROOT=/calibre-libraries
    volumes:
      # CW users migrating should stop their existing CW instance, make a copy of the config folder, and bind that here to carry over all of their user settings ect.
      - /path/to/config/folder:/config
      # This is an ingest dir, NOT a library one. Anything added here will be automatically added to your library according to the settings you have configured in CWA Settings page. All files placed here are REMOVED AFTER PROCESSING
      - /path/to/the/folder/you/want/to/use/for/book/ingest:/cwa-book-ingest
      # If you don't have an existing library, CWA will automatically create one at the bind provided here
      - /path/to/your/calibre/library:/calibre-library
      # Required before setting MULTI_LIBRARY_ENABLED=true. Stores managed personal libraries.
      - /path/to/your/personal/calibre/libraries:/calibre-libraries
      # If you use calibre plugins, you can bind your plugins folder here to have CWA attempt to add them to its workflow (WIP)
      # If you are starting with a fresh install, you also need to copy customize.py.json to the Calibre config volume above, in /path/to/config/folder/.config/calibre/customize.py.json, see the note below for more info
      - /path/to/your/calibre/plugins/folder:/config/.config/calibre/plugins
    ports:
      # Change the first number to change the port you want to access the Web UI, not the second
      - 8083:8083
    # If you set CWA_PORT_OVERRIDE to a port below 1024, you may need to uncomment the following line:
    # cap_add:
    #   - NET_BIND_SERVICE
    restart: unless-stopped
~~~

### Explanation of the Container Bindings:

Please make sure all 3 of the main volume bindings are separate directories, errors can occur when binds are made within other binds.

- `/config` - This is used to store logs and other miscellaneous files that keep CWA running
  -  **New Users** - Use any empty folder (if you run into any issues, make sure the ownership of said folder isn't `root:root` in your main os)
  -  **Existing/ CW Users** - Those with existing Calibre-Web setups, map this to your existing `/config` directory containing `app.db` to ensure settings and users are pulled in
- `/cwa-book-ingest` - **ATTENTION** ⚠️ - All files within this folder will be **DELETED** after being processed. This folder should only be used to dump new books into for import and automatic conversion
- `/calibre-library` - This should be bound to your Calibre library folder where the `metadata.db` & book(s) files reside.
  - **New Users** - Use any empty folder (if you run into any issues, make sure the ownership of said folder isn't `root:root` in your main os)
  - **Existing/ CW Users** - If there are multiple libraries in the mounted directory, CWA will automatically find and mount the largest one - check the logs for more details on which `metadata.db` was utilised
- `/calibre-libraries` - Persistent root for managed personal libraries. This separate bind is mandatory before setting `MULTI_LIBRARY_ENABLED=true`; its host directory must be writable by `PUID`/`PGID`. Never place it on the container's ephemeral filesystem.
- `/config/.config/calibre/plugins` - This should be bound to a directory containing a copy of your existing Calibre plugins. Configuration will be retained. (There is currently no way to configure plugins via CWA.)
  - In order for plugins to be registered and work, you must also copy the `customize.py.json` file from the Calibre plugins' parent directory to the correct config folder above, e.g. `/path/to/config/folder/.config/calibre/customize.py.json`. See the section below if you don't know where to find this file.
<!-- - `/books` _(Optional)_ Utilise if you have a separate collection of book files somewhere and want to be able to access within the container. For the majority of users, this is not required and mounting`/calibre-library' is sufficient -->
- `/app/calibre-web-automated/gmail.json` _(Optional)_ - This is used to setup Calibre-Web and/or CWA with your gmail account for sending books via email. Follow the guide [here](https://github.com/janeczku/calibre-web/wiki/Setup-Mailserver#gmail) if this is something you're interested in but be warned it can be a very fiddly process, I would personally recommend a simple SMTP Server

### Where can I find `customize.py.json`:

- On macOS, this file is typically found at `~/Library/Preferences/calibre/customize.py.json`.
- On Linux, it is usually located at `~/.config/calibre/customize.py.json`.
- On Windows, it is usually located at `%APPDATA%\calibre\customize.py.json` (typically `C:\Users\<YourUsername>\AppData\Roaming\calibre\customize.py.json`). Older installations might have it in `C:\Program Files\Calibre\customize.py.json` or `C:\Program Files\Calibre2\customize.py.json`.

**Note:** If you can't find this file, it means you haven't configured any Calibre plugins yet. You can skip the plugins volume binding if you don't use Calibre plugins.


And just like that, Calibre-Web Automated should be up and running! **HOWEVER** to avoid potential problems and ensure maximum functionality,we recommend carrying out these [Post-Install Tasks Here](#post-install-tasks).

# Users migrating from stock Calibre-Web

- CWA has been designed to make switching over as easy as possible. To migrate your CW instance to CWA, simply:
  1. Stop your instance of CW if it's still running
  2. Whatever your `/books` bind was in Calibre-Web, should be your `/calibre-library` bind for CWA
  2. Mount the same `/config` folder in your Docker Compose that you were using for CW (or a copy of it to be extra safe)
  3. Mount the same folder containing your Calibre Library (the Docker Compose for the Linuxserver image of Calibre Web has this as `/books` by default)
- And then you're done! All of your users, settings ect. should be automatically carried over into your new CWA instance! Enjoy!
- If you run into an issue where the Web UI won't load, trying using the same port as you did for CW and then reconfiguring if you want to once you've got everything set up

# Post-Install Tasks:

## _Calibre-Web Quick Start Guide_

1. Open your browser and navigate to http://localhost:8083 or http://localhost:8083/opds for the OPDS catalog
2. Log in with the default admin credentials (_below_)
3. Configure your Calibre-Web Automated instance via the Admin Page
  - If you need help with any of the settings, consult the CWA Wiki [here](https://github.com/crocodilestick/Calibre-Web-Automated/wiki)
  - Make sure `Enable Uploads` is enabled in `Settings -> Basic Configuration -> Feature Configuration`
4. Configure CWA to behave as you would like it to in the CWA Settings panel
  - Here you can turn certain features on and off, set your Target Format, which file formats should be ignored and which should be auto-converted ect.
6. Drop a book into your ingest folder to check everything is working and enjoy!

## Default Admin Login:

> **Username:** admin\
> **Password:** admin123

# Usage 🔧

## Adding Books to Your Library

- Simply move your newly downloaded or existing eBook files to the ingest folder which is `/cwa-book-ingest`
- Anything you place in this folder will be automatically analysed, converted if necessary and then imported into your Calibre-Web library if not in a format you have told CWA to ignore in the CWA Settings Panel
  - **⚠️ ATTENTION ⚠️**
    - _Downloading files directly into `/cwa-book-ingest` is not supported. It can cause duplicate imports and potentially a corrupt database. It is recommended to first download the books completely, then transfer them to `/cwa-book-ingest` to avoid any issues_
    - Be sure that the books you are transferring to `/cwa-book-ingest` are owned by your user rather than root. Otherwise, permission errors may occur and may result in incomplete importing.
    - In the event you're expecting a book to be ingested and it hasn't been, use the "Library Refresh" button on the Upper Navbar to manually trigger the ingest process

## KOReader Syncing (KOSync) 📖⚡

CWA now includes built-in KOReader syncing functionality, allowing you to sync your reading progress across devices using KOReader. This feature provides a modern, secure alternative to traditional KOReader sync servers. Navigate to `http://your-cwa-instance:8083/kosync` in your browser where you'll find download links and installation instructions for the CWA KOReader plugin.

In KOReader, choose **CWA Progress Sync → Browse CWA catalog** to view your library before downloading. Dimmed rows marked **Not downloaded** open a book preview. Choose **Download** to transfer just that EPUB. The previously fetched catalog and book previews are available offline. Refresh the catalog to pick up changes from CWA.

Tap the magnifying glass in KOReader or SimpleUI. Choose **Local books** to search CWA books with a copy on this Kindle, or **Highlights** to search passages and notes stored on it. Both work in airplane mode and keep the query on the device even with Wi-Fi on. With Wi-Fi connected and a CWA account configured, choose **Ask AI** to let the reading assistant search across sources, or **Z-Library** to search that catalog directly through CWA. The selected mode is marked with a check. If Wi-Fi disconnects, the online buttons dim and the text stays in the search box.

For books downloaded by CWA Sync, the read tag is synchronized between CWA and KOReader, including SimpleUI, when the Kindle reconnects, starts KOReader, or syncs the library. Position and annotations have their own sync. Update both CWA and the KOReader plugin for read and shelf edits.

Library sync automatically recognizes existing EPUBs using the current and previous CWA checksums. Matched files stay in place with their existing KOReader settings and can sync their read tag. Library sync only replaces or removes files it downloaded itself.

Open **Library** in the bottom bar of SimpleUI to browse the full CWA catalog. Tap **Download** on a remote EPUB to start a background transfer. Hold a CWA book to preview it, mark it read or unread, or edit its CWA shelves while connected.

After updating CWA and the plugin, open **CWA Progress Sync → Reading statistics** in KOReader. Enable **Sync reading statistics automatically** to import the existing KOReader history while connected and send new activity in the background. **Sync reading statistics now** also works as a one-time upload. In CWA, **My Reading** shows time and pages by day and book, sessions and reading streaks for your account. Interrupted uploads resume from the last confirmed batch, and importing the same KOReader history twice does not double the totals.

On the web and Kindle, use the **Language** and **Format** filters in Z-Library search. EPUB is selected by default. Clear the format selection to search every format. Z-Library results show covers and edition information when available. Use the Kindle results menu to edit the search or switch to the compact list. Tap a book for its synopsis and edition details.

In Z-Library search results, choose **Download into CWA** in the browser or **Download** on the Kindle to import an EPUB edition. Results in other formats are available for preview. KOReader waits for CWA to finish processing the EPUB and publish it in the catalog before downloading it. Update both CWA and CWASync to use this flow. Your CWA account needs upload permission to import it and download permission to receive it on the Kindle.

SimpleUI’s **Library** shows your CWA catalog. It opens the Kindle copy when an EPUB matches a catalog title and shows **Download** for downloadable titles held only in CWA. Use the Library filter icon to combine **To Be Read**, **CWA shelves**, **Availability**, and **Shared by**. The sheet shows how many books match before you tap **Apply filters**. **View and sort** opens SimpleUI’s controls for mosaics, lists, covers, sorting and items per page. The magnifier opens separate search results.

When you return to the Library while connected, it refreshes a catalog that is at least five minutes old. It also checks on wake and reconnection while the Library is open. When CWA confirms a Z-Library import started on the Kindle, CWASync fetches the updated catalog right away. You can also tap **Refresh library** in the filter sheet.

**CWA shelves** lists the shelves of the CWA account connected to CWASync. **To Be Read** shows titles with the **New** badge, using the reading state on the Kindle and in CWA. Library sync keeps the automatic entries in the KOReader **To Be Read** collection aligned with that status and preserves manual entries.

Received books show the sender on their cover in CWA and in the SimpleUI mosaic. In the Kindle list, look for **Shared by** beside the book.

On the Kindle, use the SimpleUI magnifier → **Highlights** to search local passages, or open **CWA Progress Sync → Reading Notebook → Browse highlights** to choose a book and chapter. **Book passages** opens the same view for the book you are reading. Tap a result to jump to it or hold it to read the full passage and your note. These views work offline.

On CWA’s sidebar, **Reading Notebook** collects your backed-up highlights and notes and lets you filter by book, chapter, or favorites. To send existing annotations, choose **CWA Progress Sync → Reading Notebook → Back up existing highlights now** in KOReader.

To use Ollama for **By concept** search in the web notebook, run Ollama on a host reachable from the CWA container and install the multilingual model with `ollama pull bge-m3`. Set `CWA_NOTEBOOK_OLLAMA_URL` to the base URL of that Ollama service and restart CWA. Set `CWA_NOTEBOOK_OLLAMA_MODEL` only if you use a different embedding model. Choose a private Ollama service you control because CWA sends excerpts, notes and search phrases to it. The first search builds your private index in the background. Use **Check again** to see the results.

#### Reading assistant with Bedrock and private SynoAI

The Synology fork integrates CWA **v4.0.8**. `CWA_UPSTREAM_VERSION` records this base release separately from the image's `CUSTOM-<commit>` identifier. Update notices compare the integrated release with the latest official stable release, so a custom build alone does not trigger the banner. Update the base-release file only when integrating a newer upstream release.

When Bedrock is configured, type a title or question in the browser search bar, open **Reading assistant**, or choose **Ask about this book** on a book page. On Kindle select **Ask AI** in the SimpleUI magnifier, open a CWA book’s details, or select text in the reader and tap **Ask about this passage**. Follow up in the same conversation. A question can combine your catalog, shelves, shared books, similar titles, personal notes and reading statistics. Numbered sources lead back to the book or passage. **Read through** grants access to completed sections of the selected EPUB edition for this discussion. With no section selected, the assistant uses metadata or the passage you selected. In the browser’s **Auto** or the Kindle’s **Ask AI**, the assistant selects the sources and checks your CWA catalog before looking for missing titles or further suggestions on Z-Library. In the browser, use **My library**, **Highlights** or **Z-Library** to restrict the assistant’s search. These sources can be combined and changed for a follow-up. External searches send bibliographic terms through CWA. A new search term suggested by the model is derived separately from the question and bibliographic records. Import an EPUB from its source card and wait for CWA to process it before sending it to Kindle. On Kindle the conversation stays open while CWA prepares its reply. Tap **Reply** to continue or **Sources** to inspect a citation. After closing the chat or waking the Kindle, choose **Resume conversation** in the search dialog.


The default agent runtime is **Strands**, inside the same CWA container. It preserves native model/tool conversations and opaque reasoning blocks between authorized turns. Reader-specific rights, selected sources, read-through boundaries and edition checks remain enforced by CWA. The administrator's connection test now checks that the model calls a tool and consumes its result. The runtime uses one common model configuration, with the saved output limit or 8,192 tokens when automatic; it adds no model-specific reasoning or temperature settings. Set `CWA_AGENT_RUNTIME=legacy` and recreate the container to roll back to the previous loop. A configured legacy inference service (`CWA_INFERENCE_TOKEN_FILE`) continues to use the legacy runtime. The effective runtime is shown in Reading assistant settings.

Reading procedures are versioned in `cps/reader_skills/`: discovery, book discussion, personal annotations and statistics. The agent loads the relevant procedure rather than relying on a single long prompt. Each request has bounded model/tool calls, elapsed time, output tokens and retained context. Native conversation state stays in the existing reader-scoped CWA database and never appears in browser, Kindle or connector responses. It is discarded if book access, catalog scope, selected sources, model or procedure version no longer match. No external memory service is needed.

Configure native agent call limits in **Reading assistant settings → Agent call limits**. Save applies to the next question without restarting the container. Use `0` to disable an individual limit or reserve. **Restore defaults** removes the saved UI overrides and uses the container settings below, or built-in defaults. The model choice and output-token limit are saved independently. Container environment variables remain optional deployment defaults:

| Variable | Default | Meaning |
| --- | ---: | --- |
| `CWA_AGENT_MAX_MODEL_CALLS` | `14` | Total model calls per question, including isolated public-query planning. `0` removes this call limit. |
| `CWA_AGENT_MAX_TOOL_CALLS` | `30` | Total tool calls per question, including loading procedures, verification and final submission. `0` removes this call limit. |
| `CWA_AGENT_RESERVE_MODEL_CALLS` | `4` | Remaining model calls at which exploration stops so the agent can verify candidates and answer. `0` disables this reserve. |
| `CWA_AGENT_RESERVE_TOOL_CALLS` | `6` | Remaining tool calls at which exploration stops. `0` disables this reserve. |

For example, `CWA_AGENT_MAX_MODEL_CALLS=40` and `CWA_AGENT_MAX_TOOL_CALLS=80` allow longer exploration. These values must be non-negative integers. Reserves apply only when their corresponding call limit is enabled; very small limits start the closing phase after the first call. Time (300 seconds), output-token and context bounds still apply independently. This configuration does not change the legacy runtime. Logs grouped by the error reference distinguish main model calls from public-query planning and count tool outcomes such as repeated searches, missing procedure loads, errors and required revisions. They do not log query text, tool arguments or retrieved content. Call counts alone do not establish whether a model is using tools correctly.

With external sources enabled, `search_books` explores the existing Open Library, Google Books and Hardcover metadata providers by topic, title, author or ISBN, with pagination. Google and Open Library also support language and publication sorting; unsupported Hardcover filters are reported explicitly. Global and reader metadata preferences still apply. Hardcover reuses its configured reader/global token; Google Books reuses its API key. Exploration does not immediately search Z-Library. The agent selects up to three retrieved works and calls `prepare_recommendations`; CWA checks each on Z-Library, including owned works unless the reader requests discoveries outside their library. Submitting an unprepared recommendation triggers server verification and requires a revised answer. Only real editions create the existing browser/Kindle tiles; import remains a reader action. Missing editions and connection failures are reported separately. Edition language/format preferences are independent of catalog discovery filters.

To search backed-up annotations on the Kindle, open **CWA Progress Sync → Reading Notebook → Search highlights → Ask my CWA highlights** while connected to your HTTPS CWA server. Back up annotations to CWA first. CWA retains the latest search per reader and client. Choose **Last CWA result** after a disconnect or standby. Tap a numbered source to preview the passage. Exact matching works without an AI provider. Bedrock adds concept matching and a short answer with numbered sources.

**Single-container setup on Synology.** In Container Manager, download `graimo/calibre-web-automated:synology`. Recreate the existing CWA container with its current volumes and ports and the following runtime environment variables. CWA calls Amazon Bedrock directly. This setup requires no Compose project, service token, SynoAI files or additional container.

| Variable | Value |
| --- | --- |
| `AWS_BEARER_TOKEN_BEDROCK` | The API key from the Amazon Bedrock console, copied in full as the value |
| `CWA_AWS_REGION` | Bedrock region, for example `eu-central-1` |
| `CWA_CHAT_MODEL` | Optional server default. With only the region and API key set, choose a model in CWA settings |
| `CWA_CHAT_MODELS` | Optional restriction to these comma-separated chat model or profile IDs plus the server default. Leave unset to browse the regional catalog |

If upgrading from the direct IAM setup, replace the assistant’s `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` variables with `AWS_BEARER_TOKEN_BEDROCK`. Enter only the key value, without a `Bearer ` prefix. The key needs `bedrock:InvokeModel` for the chosen chat model (or its inference profile and backing models) and `amazon.titan-embed-text-v2:0` for semantic highlight search. Keep the key in the container environment. Replace it when it expires. Keep the CWA container isolated from private SynoAI networks, volumes and credentials. When migrating from the two-container setup, remove `CWA_INFERENCE_TOKEN_FILE` from CWA to select direct access. Existing installations with a service token continue to use their isolated inference service.

In **Admin → CWA Settings → Reading assistant settings**, CWA uses `bedrock:ListFoundationModels` and `bedrock:ListInferenceProfiles` to list regional text models and active profiles. Grant these catalog permissions on `*` to the identity behind the Bedrock API key. Select a model by name or profile ID. For direct Bedrock access, set **Maximum output tokens per Bedrock call** or leave it blank for the automatic limit. **Save settings** tests the selected values with a short tool request before applying them to web and Kindle. **Test connection** previews the same settings without saving. **Use server default** follows `CWA_CHAT_MODEL`. To test your library, open **Reading assistant → My library** and ask for two unread books. On the Kindle enable **KOReader Sync (CWA Plugin)** on the server, then choose **Ask AI** in the SimpleUI magnifier while online. To check embeddings, search for a concept from a backed-up highlight in **Reading Notebook → By concept**.

In **Reading assistant settings → Search inside EPUBs**, enable **Index the full text of every EPUB** to send passages to the configured embedding provider. CWA stores the resulting full-text indexes in `reader-epub-index/` beside `app.db`. One background worker checks the local library on startup and every 15 minutes, skips pending imports and resumes partial editions after a restart. Set the EPUB vector cache in MiB (default 16). At 0 MiB searches stream vectors from disk. The limit covers retained EPUB vectors per CWA process. Highlight search has its own persistent index. In a general library conversation the assistant can search the text of finished titles. For a book in progress, open its discussion and select **Read through** to set the spoiler boundary.

CWA sends Bedrock the reader’s question, recent conversation context and results from up to five authorized lookups. These may include metadata, reading activity, personal notes and EPUB passages within the selected reading boundary. Semantic indexing sends the reader’s backed-up highlights to Titan. By default each reader can start 30 questions per hour across clients. Set `CWA_READER_QUESTIONS_PER_HOUR` to change the limit.

For private SynoAI chat, create a key in **Reading assistant → SynoAI access**. Set `CWA_CONNECTOR_URL` to the CWA HTTPS base URL and `CWA_CONNECTOR_USERS_FILE` to a private, read-only JSON file on the SynoAI host. Use an entry such as `{"reader-id":{"assistant":"personal-assistant-key","notebook":"optional-personal-notebook-key"}}`. Restart the private agent. In a normal chat, try `/cwa Which unread book should I try next?` and `/cwa Why the second one?`. Book discovery can continue on Z-Library when the CWA library does not satisfy the request. Sources identify books by number. Use `/cwa libro 42 indice` for the table of contents of book 42 and `/cwa libro 42 fino alla sezione 3: Come cambia il protagonista?` to discuss the first three sections. Each reader can revoke either key independently. Existing string-valued keys continue to serve the dedicated `Cerca nelle mie sottolineature: …` command. Only explicit reading questions and an opaque conversation identifier cross from the private chat to CWA.


While reading a shared EPUB in KOReader, open **CWA Progress Sync → Shared highlights**. Choose **Share my highlights for this book** to publish your highlighted passages to your co-readers. **Show co-readers’ highlights** adds gray underlines and a small speech bubble to the page. **Browse shared passages** lists their authors and jumps to the selected passage. Sharing requires the same EPUB edition and can be turned off for each book. Personal notes stay private.

To enable **Search Z-Library**, sign in to CWA as an administrator and open **Admin → CWA Settings → Z-Library account**. Enter the HTTPS address, email and password you use for Z-Library, then choose **Connect**. CWA saves the encrypted session. Signed-in CWA users share it for searches on the web and in KOReader. If it expires, return to the same page and sign in again.

For container-based configuration, set `CWA_ZLIBRARY_URL`, `CWA_ZLIBRARY_USER_ID` and `CWA_ZLIBRARY_USER_KEY` privately. A session saved in the UI takes priority over these values.

---

## Local Development Setup

1. **Build the image**
   Edit and run [`build.sh`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/build.sh) to build a local Docker image of Calibre-Web-Automated.  See the script itself for usage details.

2. **Edit [`docker-compose.yml.dev`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/docker-compose.yml.dev)**
   Update at minimum:
   - `image:` → your image tag from step 1
   - `volumes mounts` → paths for config, ingest, library, plugins

 To have the app refresh dynamically in response to code changes, see comments in the  [`docker-compose.yml.dev`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/main/docker-compose.yml.dev)** for details and examples on "live-edit" mounts.

3. **Start the service**
```
$ docker compose -f docker-compose.yml.dev up -d
```

4. **Log in & configure**
   - Sign in with the [default admin login](https://github.com/crocodilestick/Calibre-Web-Automated?tab=readme-ov-file#default-admin-login)
   - Optionally follow [Post-Install Tasks](https://github.com/crocodilestick/Calibre-Web-Automated?tab=readme-ov-file#post-install-tasks)-

---

# Further Development 🏗️

- CWA is really lucky to have a very passionate and active community of people that really help shape CWA into what it is today
- If you have any ideas or want to contribute to the project, you're more than welcome to! We accept anyone regardless of skill level of expertise!
- If you've got a good idea or want to simply suggest improvements, simply get in touch with us on the Discord Server [here](https://discord.gg/EjgSeek94R)!

# Supporting the Project ❤️

CWA is and always will be free and open source. If it makes your library life easier and you're able to support development, contributions go directly to:
- Testing hardware (ereader devices & tablets ect.)
- Development tools and infrastructure
- Coffee ☕ (lots of coffee)

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/crocodilestick)

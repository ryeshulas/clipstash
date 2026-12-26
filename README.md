# Clipstash

Save Instagram, TikTok and Reddit videos and photos straight to your NAS from your phone.
In the Instagram or TikTok app, tap **Share → Clipstash**. The post downloads on the NAS in the background.

- Installs on Android as an app (PWA) and shows up in the share sheet
- **Videos** via **yt-dlp**
- **Photos** via **gallery-dl**: Instagram photo posts and carousels (including mixed photo + video), TikTok photo slideshows, X and Threads photos
- **Reddit**: videos (with sound), image posts and galleries. Share links from the Reddit app (`reddit.com/r/…/s/…`, `v.redd.it`) are followed to the full post automatically
- **IMDb**: trailers and clips (video links), the photo you're viewing (photo gallery links), or the poster or headshot when you share a title or person page. Saved in `IMDb/`. IMDb's bot check often blocks automated downloads. When it does, share the photo itself (long-press, then save or share) or the trailer's YouTube link instead
- **Phone photos and videos**: share pictures from your Gallery or any app (or use *Upload* in the app). They go to `Phone/<date>/`
- Saves H.264 MP4s that play everywhere (Plex, phones, TVs), with title and uploader embedded
- Organizes files as `Instagram/<user>/2026-12-20 <caption> [id].mp4` (or one flat folder)
- Never saves the same post twice (archive in `/config`)
- PIN-protected, with job history and retry
- Updates yt-dlp on every container start, because Instagram and TikTok break downloaders often
- Also works for YouTube Shorts, X, Facebook, Threads and anything else yt-dlp supports

## 1. Publish the image (one time)

1. Create the GitHub repo `ryeshulas/clipstash` and push these files to `main`.
2. GitHub Actions builds `ghcr.io/ryeshulas/clipstash:latest` (amd64 + arm64).
3. In GitHub → your profile → Packages → clipstash → Package settings, set visibility to **Public**, or run `docker login ghcr.io` on the NAS.

To release an update, bump `VERSION` and push. The version shows in the app header.

## 2. Deploy on the Synology (Dockhand)

Create the folders first, owned by your user, so the container can write to them:

```bash
sudo mkdir -p /volume1/docker/clipstash/config /volume1/video/Social
sudo chown -R 1026:100 /volume1/docker/clipstash /volume1/video/Social
```

Paste `docker-compose.yml` into a new Dockhand stack. Change the `/downloads` path if you want the videos somewhere else. Set `APP_PIN` as a secret or environment variable, then deploy. The app runs on port **8790**.

| Variable | Default | What it does |
|---|---|---|
| `APP_PIN` | *(none)* | PIN to unlock the app. Leave empty for no PIN (not recommended) |
| `ORGANIZE` | `platform` | `platform` = `Instagram/<user>/…`, `flat` = everything in one folder |
| `MAX_ITEMS` | `20` | Max items saved from one carousel or slideshow |
| `AUTO_UPDATE` | `true` | Update yt-dlp and gallery-dl each time the container starts |
| `DOWNLOAD_PATH` | `/volume1/video/Social` | NAS folder to save into. Used for the volume and to show each saved file's full path in the app |

## 3. Add HTTPS (required for the share-sheet app)

Android only lets an installed web app join the share sheet over HTTPS. In Nginx Proxy Manager, add a proxy host such as
`clipstash.home.yeshulas.com` → `http://<synology-ip>:8790`, with your SSL certificate, *Force SSL* and *Websockets* turned on.

## 4. Install on your phone

1. Open `https://clipstash.home.yeshulas.com` in **Chrome** and enter your PIN.
2. Chrome menu (⋮) → **Add to Home screen** → **Install**.
3. Open Instagram or TikTok → **Share** → **Clipstash**. On Instagram it may be under *Share to…* or the **⋯ More** row. Long-press it there to pin it near the top.

The app shows "Got it – saving to your NAS", and you can go straight back to scrolling.

To save a photo from your phone itself, share it from the Gallery (or any app that shares the image) → **Clipstash**.

> **Updating from 1.0?** Photo sharing changes the app's share settings. If Clipstash doesn't show up when you share a photo from your Gallery, remove the app from your home screen and add it again from Chrome.
You can also paste a link into the app manually.

## Instagram login (cookies)

Public TikToks and most public reels work without logging in. Instagram increasingly blocks anonymous downloads, and **photo posts, carousels** and stories usually need a login. Without cookies, Clipstash still saves a carousel's video and shows a note that the photos need cookies. If you see a "login required" or "rate-limit" error:

1. On a computer, log in to instagram.com (and tiktok.com if needed) in Chrome or Firefox.
2. Export cookies with an extension like **Get cookies.txt LOCALLY** (Netscape format).
3. Save the file as `/volume1/docker/clipstash/config/cookies.txt`. It is picked up on the next download, with no restart needed. The footer shows "cookies loaded".

Tip: use a secondary Instagram account for this. Heavy automated downloading can get an account flagged.

**"This content isn't available to everyone"** means the post is age- or audience-restricted. It needs cookies from a logged-in 18+ account. If you already have cookies, they've probably expired, so export a fresh copy. Posts limited to another country won't download even with cookies.

**X (Twitter)** hides most posts from logged-out visitors, and all sensitive or protected ones. If an X post fails with *"X post unavailable without login"*, export cookies while logged in to **x.com** and add them to the end of the same `cookies.txt`. One file can hold cookies for Instagram, TikTok and X together.

**Reddit** works without logging in for most posts. NSFW posts need a login, and Reddit sometimes limits logged-out downloads. If you see *"Reddit refused this one"*, add reddit.com cookies to the same `cookies.txt`.

## If downloads start failing

Restart the container. That pulls the newest yt-dlp, which fixes most failures within a day or two of Instagram or TikTok changing something.

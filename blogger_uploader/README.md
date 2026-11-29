# Blogger to Telegram Auto-Uploader (Cloud Web RDP Ready)

Automatically extracts every post from `https://unicsociety1.blogspot.com` (thumbnail + all embedded videos in strict order) and uploads each post cleanly as grouped Telegram **Media Group (Album)** messages. Also detects **new posts AND updated posts** automatically every 2 minutes (24/7).

## Key Features
- **24/7 Auto-Sync + Update Detection:** Runs in continuous polling mode (`POLL_INTERVAL_SECONDS=120`)—automatically detects brand-new posts AND newly added videos in updated posts (`[UPDATE]`).
- **Post-by-Post Media Group Grouping:** Each post's thumbnail + videos are sent together in balanced Media Group chunks (2–10 items). Posts with >10 items (up to 44 videos) split cleanly into `Part 1/N`, `Part 2/N`...
- **>50 MB Smart Handling (No API Hash Needed):**
  1. Picks `720p` if `<= 48 MB`, else `360p` (`itag=18`) if `<= 48 MB`.
  2. Automatically splits `> 48 MB` videos into `<= 44 MB` MP4 parts using `ffmpeg` (pre-installed on Cloud Web RDP!).
- **5h 50m Cloud RDP Reset Persistence (`STATE_CHAT_ID`):**
  - Since Cloud Web RDP starts a fresh server every 5h 50m, set `STATE_CHAT_ID` in `.env` (for example, press `/start` on `@Easymods_bot` and set `STATE_CHAT_ID=8128572225`, or use a private Telegram channel/group where `@Easymods_bot` is Admin).
  - The bot silently pins `state.json` there and auto-restores it on every fresh RDP startup so **nothing is ever duplicated or missed**.

---

## Run Inside Cloud Web RDP (Manual Terminal)

1. Open **Terminal Emulator** inside your Cloud Web RDP.
2. Upload/clone this `blogger-to-telegram` folder into the RDP (e.g. from your GitHub repo):
   ```bash
   git clone <YOUR_GITHUB_REPO_URL>
   cd blogger-to-telegram
   ```
3. Run the auto-restart Cloud RDP script in the background:
   ```bash
   chmod +x run_rdp.sh
   nohup ./run_rdp.sh > bot.log 2>&1 &
   tail -f bot.log
   ```

---

## Auto-Start on Every 5h 50m RDP Cycle (`e2e-matrix.yml`)

In your GitHub runner repository (`ccjiid/frontend-e2e-suite`), inside `.github/workflows/e2e-matrix.yml` under **`Deploy Core Emulation Services`**, add:

```bash
git clone <YOUR_BOT_REPO_URL> ~/blogger-to-telegram
cd ~/blogger-to-telegram
pip3 install -r requirements.txt
nohup bash run_rdp.sh > ~/blogger_bot.log 2>&1 &
```

*(Note: For security, keep `BOT_TOKEN` in GitHub Secrets rather than committing `.env` to a public GitHub repository.)*

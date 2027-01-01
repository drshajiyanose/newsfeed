# News on the phone

A phone news app that does not need your PC. GitHub collects the news every hour, locks it with your
passphrase, and GitHub Pages serves it. The desktop news feed is separate and unchanged.

## What is public and what is not
- Public: this code, the run log (counts only), and one locked file (`data.json`).
- Locked: the stories, your topics, your sources, and which sources fail.
- On GitHub as secrets: your topic list and passphrase.
- On your phone only: saved stories, ratings, what you have read.

Anyone can download the locked file and guess at it, so use a long passphrase: five or six unrelated words.
Do not add your topics.toml to this repository.

## Set up (once)
1. On github.com make a new **public** repository, for example `news-phone`. Tick **Add a README**.
2. Settings > Secrets and variables > Actions > New repository secret:
   - `NEWS_TOPICS`: paste everything in `20-Build\newsfeed\topics.toml`
   - `NEWS_PASSPHRASE`: your long passphrase (16 characters or more)
3. Settings > Pages > Source: **GitHub Actions**.
4. Add file > Upload files: drag in everything inside this folder, including `site`. Commit.
   Then Add file > Create new file, name it `.github/workflows/news.yml`, paste everything from
   `news-workflow.txt`, and commit.
5. Actions tab: wait for the run "News" to turn green (a few minutes).
6. On the phone open `https://YOUR-NAME.github.io/news-phone/`, type the passphrase, then add it to the
   Home Screen (iPhone: Safari > Share > Add to Home Screen. Android: Chrome menu > Add to Home screen).

## Later
- **Change topics or sources:** update the `NEWS_TOPICS` secret, then Actions > News > Run workflow.
- **News stopped updating:** GitHub switches off scheduled runs after 60 days with no change to the
  repository. Actions > News > Enable.
- **Change passphrase:** update the secret, run the workflow, type the new one on the phone.

## Passphrase not accepted
- Check capitals and spaces between words ("Show what I type").
- Update the `NEWS_PASSPHRASE` secret, run the workflow, wait for green, reload the phone page.

## In the app
- Tabs are grouped: tap a group, then a topic.
- **New**: stories that were not there at your last visit (30 minutes away starts a new visit).
- **Search** looks through the stories now in the app and your saved ones.
- **My topics**: hide topics or move them within a group. Kept on the phone.

## Limits
- News is as fresh as the last run. The app picks up the latest run when you open it or switch back to it.
- Ranking is simpler than on the PC (no local AI model): newest first, adjusted by your ratings.
- Ratings do not sync with the desktop feed.

## Credits
Idea of "scheduled Actions job + Pages" is common in open-source readers such as osmosfeed (MIT).
No code was copied from them. Feed reading uses feedparser; locking uses the `cryptography` package.

## Test
`pip install --require-hashes -r requirements.txt` then `python -m unittest test_build`

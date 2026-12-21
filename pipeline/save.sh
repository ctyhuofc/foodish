#!/usr/bin/env bash
# Save what this run changed to GitHub: the data/ and site/ folders, nothing else.
# The workflow (.github/workflows/daily.yml) uses it twice: after the deals are read, and after the alerts go out.
#
#   TOKEN=<the run's GitHub token> bash pipeline/save.sh "Daily deals update"
#
# GitHub sets GITHUB_REPOSITORY and GITHUB_REF_NAME itself. SAVE_TO is only for tests/test_save.py:
# it points the save at a practice copy instead of GitHub.
set -e
MESSAGE="${1:?say what this save is, e.g. \"Daily deals update\"}"
# the repo's address with the token, used only for the pull and push below (never saved to .git/config)
REPO="${SAVE_TO:-https://x-access-token:${TOKEN}@github.com/${GITHUB_REPOSITORY}}"
BRANCH="${GITHUB_REF_NAME:-main}"
git config user.name "foodish-bot"
git config user.email "bot@foodish.ca"
git add -A data site   # each city's data, plus the generated pages and sitemap under site/
git diff --cached --quiet || git commit -m "$MESSAGE $(date -u +%F)"
# The repo may have changed while this ran (a merged pull request, another run's data).
# Replay this run on top. Where both changed the same data file, this run's copy is the newer
# read, so it wins ("-X theirs" means this run's commit during a rebase). Code changes from
# others are kept: this only commits data/ and site/.
if ! git pull --rebase -X theirs -q "$REPO" "$BRANCH"; then
  git rebase --abort || true
  echo "::error title=Couldn't save this run's data::Another change conflicts with it. Nothing was published; the next run will redo it."
  exit 1
fi
git push -q "$REPO" "HEAD:$BRANCH"

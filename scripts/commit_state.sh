#!/usr/bin/env bash
# Commit state/ (Telegram offset, pending reviews, uploaded list) back to the repository.
set -u
git config user.name "superautovid-bot"
git config user.email "superautovid-bot@users.noreply.github.com"
git add -A state
[ -f scripts.json ] && git add scripts.json
if git diff --cached --quiet; then
  echo "No state changes to commit"; exit 0
fi
git commit -q -m "superautovid: state update [skip ci]"
BR="${GITHUB_REF_NAME:-main}"
for attempt in 1 2 3 4 5; do
  git fetch -q origin "$BR"
  if ! git rebase -q "origin/$BR"; then
    # Both sides changed state files: keep ours (the newest bot state).
    git checkout --theirs state 2>/dev/null; git add -A state
    GIT_EDITOR=true git rebase --continue || { git rebase --abort; exit 1; }
  fi
  git push -q origin "HEAD:$BR" && exit 0
  echo "push attempt $attempt failed, retrying"; sleep 5
done
exit 1

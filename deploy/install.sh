#!/usr/bin/env bash
# Install or update errata-bot on this machine. Run as root from a checkout of the repo:
#   deploy/install.sh
# Safe to re-run: it updates the code, the Python deps and the Claude Code image, then
# restarts the service if it is running. Configuration in /etc/errata-bot/ is untouched.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$SRC/.."

id errata >/dev/null 2>&1 || useradd --system --home-dir /var/lib/errata-bot --shell /usr/sbin/nologin errata
install -d -m 750 -g errata /etc/errata-bot
install -d /opt/errata-bot
# First what can fail, so that the running bot never gets half an update (it reads prompt.md at every mention).
[ -x /opt/errata-bot/venv/bin/pip ] || python3 -m venv /opt/errata-bot/venv
/opt/errata-bot/venv/bin/pip install -q --upgrade slack_sdk 'pyjwt[crypto]' pyyaml tabulate
docker build -q -t errata-claude -f "$SRC/Dockerfile.claude" "$SRC" >/dev/null
# Images replaced over a week ago, 2 GB and more each. Newer ones stay: Docker may keep its build cache among them.
docker image prune -f --filter until=168h >/dev/null
install -m 644 "$ROOT/bot.py" "$ROOT/auth_proxy.py" "$ROOT/errata_bot.py" \
  "$ROOT/adversarial.py" "$ROOT/invite_watch.py" "$ROOT/model_watch.py" "$ROOT/prompt.md" "$ROOT/prompt_self.md" "$ROOT/prompt_slides.md" "$ROOT/verdict.schema.json" \
  "$ROOT/attack.md" "$ROOT/attack.schema.json" /opt/errata-bot/
install -m 644 "$SRC/errata.slice" "$SRC/errata-bot.service" /etc/systemd/system/

# Claude has a shell, and its scratch copy lives under runs/: give that a filesystem of
# its own, so a runaway run fills 6 GB rather than the machine's disk.
RUNS=/var/lib/errata-bot/runs
IMG=/var/lib/errata-bot-runs.img
[ -f "$IMG" ] || { fallocate -l 6G "$IMG"; mkfs.ext4 -q -F "$IMG"; }
UNIT="$(systemd-escape -p --suffix=mount "$RUNS")"
printf '%s\n' "# Size-capped filesystem for errata-bot's per-run copies (written by install.sh)." \
  "[Mount]" "What=$IMG" "Where=$RUNS" "Type=ext4" "Options=loop,nodev,nosuid" \
  "" "[Install]" "WantedBy=multi-user.target" > "/etc/systemd/system/$UNIT"
systemctl daemon-reload
mkdir -p "$RUNS"
systemctl enable -q --now "$UNIT"
chown errata:errata "$RUNS"

systemctl try-restart errata-bot
echo "Installed. Config: /etc/errata-bot/env and /etc/errata-bot/app.pem; then: systemctl enable --now errata-bot"

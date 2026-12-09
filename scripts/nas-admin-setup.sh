#!/bin/sh
# One-time root setup on the Synology NAS. Run from the Mac with:
#   ssh -t mohamed@192.168.8.159 'sudo sh /volume1/docker/aws-billes/scripts/nas-admin-setup.sh'
# 1. Lets user "mohamed" run docker with sudo without a password
#    (only /usr/local/bin/docker; everything else still asks).
# 2. Turns off SSH password login, so only SSH keys work.
#    DSM updates can reset this; run the script again after one.
set -e
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
USER_NAME=${USER_NAME:-mohamed}

# --- 1. passwordless sudo for docker only
RULE=/etc/sudoers.d/$USER_NAME-docker
mkdir -p /etc/sudoers.d
printf '%s ALL=(root) NOPASSWD: /usr/local/bin/docker\n' "$USER_NAME" > "$RULE.tmp"
chmod 0440 "$RULE.tmp"
mv "$RULE.tmp" "$RULE"
if ! sudo -l -U "$USER_NAME" >/dev/null 2>&1; then
  rm -f "$RULE"; echo "sudoers rule rejected, removed it"; exit 1
fi
grep -q '^#includedir /etc/sudoers.d\|^@includedir /etc/sudoers.d' /etc/sudoers ||
  echo "WARNING: /etc/sudoers does not include /etc/sudoers.d"
echo "OK: $USER_NAME can run 'sudo /usr/local/bin/docker' without a password"

# --- 2. SSH: keys only
CFG=/etc/ssh/sshd_config
cp -p "$CFG" "$CFG.bak-aws-billes"
sed -i 's/^#\{0,1\}PasswordAuthentication .*/PasswordAuthentication no/' "$CFG"
grep -q '^PasswordAuthentication no' "$CFG" || echo 'PasswordAuthentication no' >> "$CFG"
if /usr/bin/sshd -t 2>/dev/null || /usr/sbin/sshd -t; then
  systemctl restart sshd 2>/dev/null || systemctl restart ssh-shell 2>/dev/null || synosystemctl restart sshd
  echo "OK: SSH password login is off (backup: $CFG.bak-aws-billes)"
else
  cp -p "$CFG.bak-aws-billes" "$CFG"; echo "sshd config test failed, restored the original"; exit 1
fi

#!/bin/zsh
# Adds the dashboard password and the AWS billing keys to the NAS .env.
# Run on the Mac. You type the password; the AWS keys are read from the
# Mac's "serviceamx-billing" profile. Secrets travel over SSH stdin only.
set -e
NAS=${NAS:-mohamed@192.168.8.159}
DIR=${DIR:-/volume1/docker/aws-billes}
PROFILE=${PROFILE:-serviceamx-billing}

KEY_ID=$(aws configure get aws_access_key_id --profile "$PROFILE")
SECRET=$(aws configure get aws_secret_access_key --profile "$PROFILE")
[[ -n $KEY_ID && -n $SECRET ]] || { echo "No access keys in AWS profile $PROFILE"; exit 1; }

while true; do
  read -rs "PW?New dashboard password (12+ characters): "; echo
  read -rs "PW2?Repeat it: "; echo
  [[ $PW == "$PW2" && ${#PW} -ge 12 ]] && break
  echo "Passwords differ or are shorter than 12 characters, try again."
done

printf 'ADMIN_PASSWORD=%s\nAWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\n' "$PW" "$KEY_ID" "$SECRET" |
  ssh "$NAS" "cd $DIR && umask 077 && grep -vE '^(ADMIN_PASSWORD|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY)=' .env > .env.new; cat >> .env.new && mv .env.new .env && chmod 600 .env"
echo "Saved to $NAS:$DIR/.env (login user: admin)"

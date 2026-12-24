#!/bin/bash
# coturn TURN relay boot script. WebrtcStack prepends:
#   AUTO_HEAL_EIP          — this instance's Elastic IP (authoritative public IP;
#                            reading IMDS public-ipv4 at boot raced the EIP association)
#   AUTO_HEAL_TURN_SECRET  — Secrets Manager name of the TURN credential
#                            ({"username": ..., "password": ...}); no literal creds here
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq coturn awscli jq

TOKEN=$(curl -s -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
imds() { curl -s -H "X-aws-ec2-metadata-token: $TOKEN" "http://169.254.169.254/latest/meta-data/$1"; }
REGION=$(imds placement/region)
PRIVATE_IP=$(imds local-ipv4)
PUBLIC_IP="${AUTO_HEAL_EIP:-$(imds public-ipv4)}"

# TURN credential from Secrets Manager (fail closed: no credential -> no relay).
CRED=$(aws secretsmanager get-secret-value --region "$REGION" \
  --secret-id "${AUTO_HEAL_TURN_SECRET:-auto-heal/turn-credentials}" --query SecretString --output text)
TURN_USER=$(echo "$CRED" | jq -r .username)
TURN_PASS=$(echo "$CRED" | jq -r .password)
[ -n "$TURN_USER" ] && [ -n "$TURN_PASS" ] && [ "$TURN_PASS" != "null" ]

umask 077
cat > /etc/turnserver.conf << CONF
listening-port=3478
listening-ip=${PRIVATE_IP}
external-ip=${PUBLIC_IP}/${PRIVATE_IP}
min-port=49152
max-port=49252
lt-cred-mech
user=${TURN_USER}:${TURN_PASS}
realm=auto-heal
fingerprint
no-tls
no-dtls
verbose
log-file=stdout
no-multicast-peers
allowed-peer-ip=0.0.0.0-255.255.255.255
CONF
chown root:turnserver /etc/turnserver.conf 2>/dev/null || true
chmod 640 /etc/turnserver.conf

echo 'TURNSERVER_ENABLED=1' > /etc/default/coturn
systemctl enable coturn
systemctl restart coturn

# Self-register the relay's public IP for the robot + frame-server viewer
# (previously this step was missing and the parameter was set by hand).
aws ssm put-parameter --region "$REGION" --name /auto-heal/coturn/public-ip \
  --type String --value "$PUBLIC_IP" --overwrite
echo "coturn ready: ${PUBLIC_IP}:3478 (registered in SSM)"

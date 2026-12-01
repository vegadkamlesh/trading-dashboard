#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

: "${PUBLIC_IP:?}" "${PRIVATE_IP:?}" "${REGION:?}" "${USER_POOL_ID:?}"
: "${CLIENT_ID:?}" "${LOGIN_DOMAIN:?}" "${SYSTEM_LOG_GROUP:?}" "${SECRET_PARAMETER:?}"

[[ "$PUBLIC_IP" =~ ^[0-9.]+$ && "$PRIVATE_IP" =~ ^[0-9.]+$ ]]
[[ "$REGION" =~ ^[a-z0-9-]+$ && "$USER_POOL_ID" =~ ^[a-zA-Z0-9_-]+$ ]]
[[ "$CLIENT_ID" =~ ^[a-zA-Z0-9]+$ && "$LOGIN_DOMAIN" =~ ^[a-z0-9.-]+$ ]]
[[ "$SYSTEM_LOG_GROUP" =~ ^[a-zA-Z0-9/_.-]+$ && "$SECRET_PARAMETER" =~ ^/[a-zA-Z0-9/_.-]+$ ]]

if [[ -e /etc/trading-remote/installed ]]; then
    echo "Remote access is already installed; refusing to overwrite it." >&2
    exit 1
fi

render() {
    sed -e "s|__PUBLIC_IP__|$PUBLIC_IP|g" \
        -e "s|__PRIVATE_IP__|$PRIVATE_IP|g" \
        -e "s|__REGION__|$REGION|g" \
        -e "s|__USER_POOL_ID__|$USER_POOL_ID|g" \
        -e "s|__CLIENT_ID__|$CLIENT_ID|g" \
        -e "s|__LOGIN_DOMAIN__|$LOGIN_DOMAIN|g" \
        -e "s|__SYSTEM_LOG_GROUP__|$SYSTEM_LOG_GROUP|g" "$1" > "$2"
}

install -d -m 0755 /opt/trading-remote /var/lib/trading-remote/acme /var/log/trading-remote
install -d -m 0750 /etc/trading-remote
if ! id trading-remote > /dev/null 2>&1; then
    useradd --system --no-create-home --shell /sbin/nologin trading-remote
fi
chown root:trading-remote /etc/trading-remote
touch /var/log/trading-remote/access.log /var/log/trading-remote/oauth.log /var/log/trading-remote/renew.log
chmod 0644 /var/log/trading-remote/access.log /var/log/trading-remote/oauth.log /var/log/trading-remote/renew.log

if [[ ! -x /usr/local/bin/trading-oauth2-proxy ]]; then
    archive="$(mktemp /var/tmp/trading-oauth.XXXXXX)"
    binary="$(mktemp /var/tmp/trading-oauth-bin.XXXXXX)"
    trap 'rm -f -- "$archive" "$binary"' EXIT
    curl --fail --silent --show-error --location --max-time 120 \
        https://github.com/oauth2-proxy/oauth2-proxy/releases/download/v7.15.6/oauth2-proxy-v7.15.6.linux-amd64.tar.gz \
        -o "$archive"
    printf '%s  %s\n' 91b3e86d9c2de679a516e6696704e3fd1acf67e8b8f7be77b618f086f72fb1f0 "$archive" | sha256sum --check
    tar -xzf "$archive" -O oauth2-proxy-v7.15.6.linux-amd64/oauth2-proxy > "$binary"
    install -m 0755 "$binary" /usr/local/bin/trading-oauth2-proxy
    rm -f -- "$archive" "$binary"
    trap - EXIT
fi

if [[ ! -x /opt/trading-remote/certbot/bin/certbot ]]; then
    python3.11 -m venv /opt/trading-remote/certbot
    /opt/trading-remote/certbot/bin/pip install --disable-pip-version-check \
        -r ./remote-cert-requirements.txt
fi

render ./remote-nginx.conf /etc/trading-remote/nginx.conf
render ./remote-https.conf /etc/trading-remote/https.conf.pending
render ./remote-oauth2-proxy.cfg /etc/trading-remote/oauth2-proxy.cfg
render ./remote-cert-check.sh /usr/local/sbin/trading-remote-cert-check
render ./remote-cloudwatch.json /etc/trading-remote/remote-cloudwatch.json
: > /etc/trading-remote/https.conf
printf 'owner\n' > /etc/trading-remote/allowed-users
secret="$(aws ssm get-parameter --region "$REGION" --name "$SECRET_PARAMETER" \
    --with-decryption --query Parameter.Value --output text)"
test -n "$secret"
printf '%s' "$secret" > /etc/trading-remote/client-secret
unset secret
if [[ ! -s /etc/trading-remote/cookie-secret ]]; then
    openssl rand 32 > /etc/trading-remote/cookie-secret
fi
chown root:trading-remote /etc/trading-remote/oauth2-proxy.cfg \
    /etc/trading-remote/allowed-users /etc/trading-remote/client-secret /etc/trading-remote/cookie-secret
chmod 0640 /etc/trading-remote/oauth2-proxy.cfg \
    /etc/trading-remote/allowed-users /etc/trading-remote/client-secret /etc/trading-remote/cookie-secret
chmod 0644 /etc/trading-remote/nginx.conf /etc/trading-remote/https.conf \
    /etc/trading-remote/https.conf.pending /etc/trading-remote/remote-cloudwatch.json
chmod 0755 /usr/local/sbin/trading-remote-cert-check

for unit in trading-remote-oauth.service trading-remote-nginx.service \
        trading-remote-cert.service trading-remote-cert.timer; do
    install -m 0644 "./$unit" "/etc/systemd/system/$unit"
done
install -d -m 0755 /run/trading-remote
/usr/sbin/nginx -t -c /etc/trading-remote/nginx.conf
if ! runuser -u trading-remote -- /usr/local/bin/trading-oauth2-proxy \
        --config=/etc/trading-remote/oauth2-proxy.cfg --config-test \
        >> /var/log/trading-remote/oauth.log 2>&1; then
    echo "OAuth configuration test failed; inspect remote-auth log." >&2
    exit 1
fi
systemctl daemon-reload
systemctl enable --now trading-remote-oauth.service trading-remote-nginx.service
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a append-config -m ec2 -c file:/etc/trading-remote/remote-cloudwatch.json -s
systemctl is-active --quiet nginx.service
systemctl is-active --quiet trading-dashboard.service
systemctl is-active --quiet trading-remote-oauth.service
systemctl is-active --quiet trading-remote-nginx.service
touch /etc/trading-remote/installed
echo "Remote identity and HTTP challenge listener installed; HTTPS remains closed."

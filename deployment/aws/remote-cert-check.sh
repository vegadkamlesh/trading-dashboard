#!/usr/bin/env bash
set -Eeuo pipefail

fail() {
    printf '%s REMOTE_CERT_FAILURE: %s\n' "$(date -Is)" "$1" |
        tee -a /var/log/nginx/error.log /var/log/trading-remote/renew.log >&2
    exit 1
}

if ! /opt/trading-remote/certbot/bin/certbot renew --cert-name __PUBLIC_IP__ \
        --non-interactive --quiet >> /var/log/trading-remote/renew.log 2>&1; then
    fail "certificate renewal failed"
fi
if ! openssl x509 -in /etc/letsencrypt/live/__PUBLIC_IP__/fullchain.pem \
        -noout -checkend 86400 > /dev/null 2>&1; then
    fail "certificate is missing or expires within 24 hours"
fi
if ! /usr/sbin/nginx -t -c /etc/trading-remote/nginx.conf >> /var/log/trading-remote/renew.log 2>&1; then
    fail "remote nginx configuration test failed"
fi
if ! systemctl reload-or-restart trading-remote-nginx.service; then
    fail "remote nginx reload failed"
fi
if ! status="$(curl --silent --show-error --max-time 10 --noproxy '*' \
        --connect-to '__PUBLIC_IP__:443:__PRIVATE_IP__:443' \
        -o /dev/null -w '%{http_code}' 'https://__PUBLIC_IP__/api/health')"; then
    fail "remote HTTPS health check failed"
fi
if [[ "$status" != "401" ]]; then
    fail "remote HTTPS did not require authentication (HTTP $status)"
fi

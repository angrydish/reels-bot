FROM caddy:2-builder AS builder
RUN xcaddy build --with github.com/caddy-dns/duckdns@v0.5.0

FROM caddy:2-alpine
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
CMD ["sh", "-ec", "export DUCKDNS_API_TOKEN=\"$(cat /run/secrets/duckdns)\"; test -n \"$DUCKDNS_API_TOKEN\"; exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile"]

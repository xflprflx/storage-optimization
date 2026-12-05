#!/bin/sh
# Deploy do Slotta na VPS (chamado pelo GitHub Actions, de dentro de ~/slotta, depois do login no GHCR).
# Na primeira vez também: cria o .env, emite o certificado do Let's Encrypt e agenda o backup diário.
#
# Variáveis:
#   SLOTTA_DOMAIN          domínio do site. Vazio: <ip-da-vps>.sslip.io (aponta para o próprio IP; sem comprar domínio)
#   VPS_HOST               o host do GitHub; se for um IP, é o usado no sslip.io
#   SLOTTA_ADMIN_PASSWORD  senha do admin, usada só para criar o .env (primeira vez)
#   LETSENCRYPT_EMAIL      opcional: e-mail para avisos do Let's Encrypt
#   SLOTTA_SKIP_PULL=1     não baixa as imagens (teste local)
set -e
cd "$(dirname "$0")/.."
HERE=$(pwd)
C="docker compose -f docker-compose.yml -f docker-compose.prod.yml"

if [ -z "$SLOTTA_DOMAIN" ]; then
  # IP da VPS: o VPS_HOST do GitHub (se for um IP), senão o da rota de saída, senão o primeiro do hostname -I
  IP=$(echo "$VPS_HOST" | grep -Eo '^[0-9]+([.][0-9]+){3}$' || true)
  [ -n "$IP" ] || IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit }}')
  [ -n "$IP" ] || IP=$(hostname -I 2>/dev/null | awk '{print $1}')
  [ -n "$IP" ] || { echo "Não encontrei o IP da VPS: defina a variable SLOTTA_DOMAIN no GitHub."; exit 1; }
  SLOTTA_DOMAIN="$(echo "$IP" | tr . -).sslip.io"
fi
echo "Domínio: $SLOTTA_DOMAIN"

# .env só na VPS: a senha do banco é gerada aqui e nunca sai da VPS
if [ ! -f .env ]; then
  [ -n "$SLOTTA_ADMIN_PASSWORD" ] || { echo "Defina o secret SLOTTA_ADMIN_PASSWORD no GitHub."; exit 1; }
  ( umask 077
    printf 'POSTGRES_PASSWORD=%s\nSLOTTA_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)" "$SLOTTA_ADMIN_PASSWORD" > .env )
fi

# nginx: o http vale sempre; o https só entra depois de conferido o certificado do domínio atual
mkdir -p nginx-sites
render() { sed "s/__DOMAIN__/$SLOTTA_DOMAIN/g" "deploy/nginx/$1" > "nginx-sites/$1"; }
render slotta-http.conf
rm -f nginx-sites/slotta-https.conf

[ -n "$SLOTTA_SKIP_PULL" ] || $C pull app nginx certbot
$C up -d --no-build --remove-orphans

reload() { $C exec -T nginx nginx -t && $C exec -T nginx nginx -s reload; }
for i in $(seq 1 30); do $C exec -T nginx true 2>/dev/null && break; sleep 1; done
reload

if ! $C exec -T nginx test -f "/etc/letsencrypt/live/$SLOTTA_DOMAIN/fullchain.pem"; then
  if [ -n "$LETSENCRYPT_EMAIL" ]; then WHO="-m $LETSENCRYPT_EMAIL"; else WHO="--register-unsafely-without-email"; fi
  # shellcheck disable=SC2086
  $C run --rm --entrypoint certbot certbot certonly --webroot -w /var/www/certbot -d "$SLOTTA_DOMAIN" \
      -n --agree-tos $WHO || {
    echo "Certificado não emitido para $SLOTTA_DOMAIN: confira se o nome aponta para o IP desta VPS e se as"
    echo "portas 80 e 443 estão abertas no firewall da Hostinger."
    exit 1; }
fi
render slotta-https.conf
reload || { rm -f nginx-sites/slotta-https.conf; reload; echo "O nginx recusou o site https."; exit 1; }

# backup diário do banco (cron idempotente)
mkdir -p "$HOME/backups"
( crontab -l 2>/dev/null | grep -v 'slotta/deploy/backup.sh' || true
  echo "0 3 * * * $HERE/deploy/backup.sh >> $HOME/backups/slotta.log 2>&1" ) | crontab -

for i in $(seq 1 36); do
  code=$(curl -ksS -o /dev/null -w '%{http_code}' --resolve "$SLOTTA_DOMAIN:443:127.0.0.1" "https://$SLOTTA_DOMAIN/login" || true)
  [ "$code" = "200" ] && echo "OK: https://$SLOTTA_DOMAIN" && exit 0
  echo "Tentativa $i: HTTP $code"; sleep 5
done
$C logs --tail 80 app
exit 1

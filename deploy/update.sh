#!/usr/bin/env bash
# ============================================================================
# Met à jour le déploiement MoodIT : sauvegarde BD -> git pull -> rebuild ->
# health check, avec rollback du code si le build/démarrage échoue.
#
# Usage :
#   ./deploy/update.sh          # ne fait rien s'il n'y a pas de nouveau commit
#   ./deploy/update.sh --force  # rebuild/redéploie même sans nouveau commit
#
# Sortie VISUELLE : les étapes sont annoncées en couleur et la sortie du build
# et du démarrage est STREAMÉE à l'écran (et copiée dans update.log). Désactive
# les couleurs avec NO_COLOR=1 ou hors terminal (cron : log brut, pas d'ANSI).
#
# Idempotent, sûr à lancer en cron. Journalise dans ~/moodit/update.log.
# ============================================================================
set -euo pipefail
SECONDS=0   # chrono total (builtin bash)

# --- Se placer à la racine du repo (le script vit dans deploy/) -------------
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$(pwd)"

COMPOSE="docker compose --env-file .env.docker -f docker-compose-hetzner.yml"
LOG="$REPO_DIR/update.log"
BACKUP_DIR="$REPO_DIR/backups"
KEEP_BACKUPS=7
HEALTH_URL="https://moodit.ca"
FORCE="${1:-}"

# --- Thème « matrix » (vert). Désactivé hors terminal, en cron, ou si NO_COLOR -
shopt -s extglob
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  RST=$'\033[0m'
  GB=$'\033[1;32m'          # vert vif  (titres, ✔, cadres forts)
  G=$'\033[32m'             # vert      (bordures de boîte)
  GD=$'\033[2;32m'          # vert sombre (détails, horodatage, pluie)
  RED=$'\033[1;31m'; YEL=$'\033[1;33m'
else
  RST=''; GB=''; G=''; GD=''; RED=''; YEL=''
fi
# Alias de compatibilité (le reste du script utilise ces noms) :
BOLD="$GB"; DIM="$GD"; BLU="$GB"; CYA="$G"; GRN="$GB"
COLS="$(tput cols 2>/dev/null || echo 60)"; [ -z "$COLS" ] && COLS=60; (( COLS > 64 )) && COLS=64

# Ligne de « pluie » façon Matrix — ASCII pur pour un alignement parfait.
matrix_line() {
  [ -z "$GD" ] && return 0
  local w="${1:-$COLS}" s='' i set='01001011010<>|/\=+*.01'
  for ((i=0;i<w;i++)); do s+="${set:RANDOM%${#set}:1}"; done
  printf '%s%s%s\n' "$GD" "$s" "$RST"
}

# Journalise : fichier en BRUT (horodaté), console en COULEUR.
log()  { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >>"$LOG"
         printf '%s%s%s %s\n' "$DIM" "$(date '+%H:%M:%S')" "$RST" "$*"; }
ok()   { printf '[%s] OK : %s\n' "$(date '+%F %T')" "$*" >>"$LOG"
         printf '   %s✔%s %s\n' "$GRN" "$RST" "$*"; }
warn() { printf '[%s] AVERTISSEMENT : %s\n' "$(date '+%F %T')" "$*" >>"$LOG"
         printf '   %s⚠%s %s\n' "$YEL" "$RST" "$*"; }
step() { printf '\n[%s] ===== %s =====\n' "$(date '+%F %T')" "$*" >>"$LOG"
         printf '\n%s%s▶ %s%s\n' "$BOLD" "$BLU" "$*" "$RST"; }
fail() { printf '[%s] ÉCHEC : %s\n' "$(date '+%F %T')" "$*" >>"$LOG"
         printf '\n%s✖ ÉCHEC : %s%s\n' "$RED" "$*" "$RST"; exit 1; }

SERVICES_UP="moodit_caddy moodit_postgres moodit_frontend moodit_gateway moodit_core moodit_auth moodit_permission moodit_mcp moodit_execution"
BOX_H="${BOX_H:-14}"   # hauteur (lignes) de la boîte de sortie du build

# Répète un caractère n fois (gère l'UTF-8 des bordures).
_rep() { local n="$1" c="$2" s='' i; for ((i=0;i<n;i++)); do s+="$c"; done; printf '%s' "$s"; }

# Largeur d'AFFICHAGE d'une chaîne (points de code UTF-8, 1 colonne/caractère) —
# indépendante de la locale, pour aligner les bordures malgré les accents / ✔.
_dw() { local LC_ALL=C s="$1" i n=0 b
  for ((i=0;i<${#s};i++)); do printf -v b '%d' "'${s:i:1}"; (( (b & 192) != 128 )) && ((n++)); done
  printf '%s' "$n"; }

# Affiche les dernières lignes de stdin dans une BOÎTE à hauteur fixe qui se
# redessine en place (au lieu de dérouler tout l'écran). Le flux complet est
# déjà écrit dans le log en amont (tee) ; ici on ne fait que l'AFFICHER.
# Nettoie une ligne pour un alignement fiable : retire les codes ANSI (largeur 0),
# convertit les tabulations et supprime les autres caractères de contrôle.
_clean() {
  local s="$1" esc=$'\033'
  s="${s//$'\r'/}"
  s="${s//$'\t'/    }"
  s="${s//${esc}\[*([0-9;:<=>?])*([ -\/])[@-~]/}"      # séquences CSI (ESC[…m, etc.)
  s="${s//${esc}\][^${esc}]*${esc}\\/}"                # séquences OSC (ESC]…ST)
  s="${s//[$'\001'-$'\010'$'\013'-$'\037']/}"          # autres contrôles
  printf '%s' "$s"
}

box_tail() {
  local title="$1" H="${2:-14}"
  local W; W="$(tput cols 2>/dev/null || echo 100)"
  [ -z "$W" ] && W=100; [ "$W" -gt 118 ] && W=118; [ "$W" -lt 48 ] && W=48
  local inner=$((W-2)) usable=$((W-4))
  local -a buf=(); local drawn=0
  local t=" ${title} "; (( ${#t} > inner-2 )) && t="${t:0:inner-2}"
  local fill=$(( inner - 1 - ${#t} )); (( fill < 0 )) && fill=0
  local topb="┌─${t}$(_rep "$fill" '─')┐"
  local botb="└$(_rep "$inner" '─')┘"
  redraw() {
    (( drawn )) && printf '\033[%dA' $((H+2)); drawn=1
    printf '\r\033[2K%s%s%s\n' "$G" "$topb" "$RST"
    local n=${#buf[@]} start=0 i idx ln pad
    (( n > H )) && start=$((n-H))
    for ((i=0;i<H;i++)); do
      idx=$((start+i)); ln=''; (( idx < n )) && ln="${buf[idx]}"
      (( ${#ln} > usable )) && ln="${ln:0:usable}"
      printf -v pad '%*s' "$(( usable - ${#ln} ))" ''
      printf '\r\033[2K%s│%s %s%s %s│%s\n' "$G" "$RST" "$ln" "$pad" "$G" "$RST"
    done
    printf '\r\033[2K%s%s%s\n' "$G" "$botb" "$RST"
  }
  redraw
  while IFS= read -r line; do buf+=("$(_clean "$line")"); redraw; done
}

# Boîte à double bordure, largeur calculée sur le contenu (barre droite alignée).
dbox() {
  local color="$1"; shift
  local -a lines=("$@"); local l w=0 dwl pad rule
  for l in "${lines[@]}"; do dwl="$(_dw "$l")"; (( dwl > w )) && w=$dwl; done
  (( w < 34 )) && w=34
  rule="$(_rep $((w+2)) '═')"
  printf '%s╔%s╗%s\n' "$color" "$rule" "$RST"
  for l in "${lines[@]}"; do
    printf -v pad '%*s' "$(( w - $(_dw "$l") ))" ''
    printf '%s║%s %s%s %s║%s\n' "$color" "$RST" "$l" "$pad" "$color" "$RST"
  done
  printf '%s╚%s╝%s\n' "$color" "$rule" "$RST"
}

# Exécute une commande longue. En terminal : sortie confinée dans une BOÎTE à
# hauteur fixe ($BOX_H dernières lignes). Hors terminal/cron : flux brut. Le log
# reçoit TOUT dans les deux cas. pipefail fait remonter l'échec malgré le tee.
stream() {
  local title="$1"; shift
  printf '[%s] $ %s\n' "$(date '+%F %T')" "$*" >>"$LOG"
  if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    "$@" 2>&1 | tee -a "$LOG" | box_tail "$title" "$BOX_H"
  else
    printf '   $ %s\n' "$*"
    "$@" 2>&1 | tee -a "$LOG"
  fi
}

# Health check par service : HTTPS public + état de chaque conteneur (running,
# + statut de santé Docker s'il existe, ex. postgres). Renvoie 0 si tout est OK.
hcheck() {
  local allok=1 name st health code
  code="$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || echo 000)"
  if [ "$code" = "200" ]; then
    printf '   %s✔%s %-14s %shttps %s%s\n' "$GRN" "$RST" "moodit.ca" "$DIM" "$code" "$RST"
    printf '[%s] health HTTPS -> %s\n' "$(date '+%F %T')" "$code" >>"$LOG"
  else
    printf '   %s✖%s %-14s %shttps %s%s\n' "$RED" "$RST" "moodit.ca" "$YEL" "$code" "$RST"
    printf '[%s] health HTTPS -> %s (KO)\n' "$(date '+%F %T')" "$code" >>"$LOG"; allok=0
  fi
  for name in $SERVICES_UP; do
    st="$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null || echo absent)"
    health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$name" 2>/dev/null || true)"
    if [ "$st" = "running" ] && { [ -z "$health" ] || [ "$health" = "healthy" ]; }; then
      printf '   %s✔%s %-14s %srunning%s%s\n' "$GRN" "$RST" "${name#moodit_}" "$DIM" "${health:+ ($health)}" "$RST"
      printf '[%s] health %s: running%s\n' "$(date '+%F %T')" "$name" "${health:+ ($health)}" >>"$LOG"
    else
      printf '   %s✖%s %-14s %s%s%s%s\n' "$RED" "$RST" "${name#moodit_}" "$YEL" "$st" "${health:+ ($health)}" "$RST"
      printf '[%s] health %s: %s%s (KO)\n' "$(date '+%F %T')" "$name" "$st" "${health:+ ($health)}" >>"$LOG"; allok=0
    fi
  done
  st="$(docker inspect -f '{{.State.Status}}' moodit_db_migrate 2>/dev/null || echo absent)"
  health="$(docker inspect -f '{{.State.ExitCode}}' moodit_db_migrate 2>/dev/null || echo '?')"
  printf '   %s·%s %-14s %s%s (exit %s, one-shot)%s\n' "$DIM" "$RST" "db_migrate" "$DIM" "$st" "$health" "$RST"
  # Migration en échec : les services ne démarrent pas, on le signale ici aussi.
  [ "$st" = "absent" ] || [ "$health" = "0" ] || allok=0
  return $(( allok ? 0 : 1 ))
}

banner() {
  matrix_line
  dbox "$GB" "MoodIT :: mise à jour du déploiement"
  matrix_line
}

# --- Verrou : pas deux updates en parallèle (cron + lancement manuel) -------
exec 9>"$REPO_DIR/.update.lock"
if ! flock -n 9; then
  log "Une mise à jour est déjà en cours — abandon."
  exit 0
fi

banner

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
step "Vérification des mises à jour ($BRANCH)"
git fetch --quiet origin "$BRANCH" || fail "git fetch impossible"
LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse "origin/$BRANCH")"

if [ "$LOCAL" = "$REMOTE" ] && [ "$FORCE" != "--force" ]; then
  ok "À jour (${LOCAL:0:8}) sur '$BRANCH' — rien à faire."
  printf '   %s(utilise --force pour rebuild quand même)%s\n' "$DIM" "$RST"
  exit 0
fi

log "Cible : ${LOCAL:0:8} -> ${REMOTE:0:8}  (force=${FORCE:-non})"

# --- 1. Sauvegarde de la base AVANT toute modif -----------------------------
step "1/5 · Sauvegarde de la base"
mkdir -p "$BACKUP_DIR"
PGUSER="$(grep -E '^POSTGRES_USER=' .env.docker | cut -d= -f2-)"
PGDB="$(grep -E '^POSTGRES_DB=' .env.docker | cut -d= -f2-)"
BACKUP_FILE="$BACKUP_DIR/db-$(date '+%Y%m%d-%H%M%S').sql.gz"
if docker ps --format '{{.Names}}' | grep -q '^moodit_postgres$'; then
  if docker exec moodit_postgres pg_dump -U "$PGUSER" "$PGDB" | gzip > "$BACKUP_FILE"; then
    ok "Sauvegarde : $BACKUP_FILE ($(du -h "$BACKUP_FILE" | cut -f1))"
  else
    rm -f "$BACKUP_FILE"; fail "pg_dump a échoué — mise à jour annulée."
  fi
  # Rotation : ne garder que les KEEP_BACKUPS plus récentes
  ls -1t "$BACKUP_DIR"/db-*.sql.gz 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f
else
  warn "Conteneur postgres absent, pas de sauvegarde."
fi

# --- 2. Aligner le code sur le dépôt distant (résiste aux dérives locales) ---
# origin/$BRANCH est déjà récupéré (git fetch plus haut). reset --hard ne touche
# QUE les fichiers suivis → .env.docker (ignoré par git) est préservé. Immunise
# contre les « local changes would be overwritten » si un fichier suivi a dérivé
# sur le serveur.
step "2/5 · Récupération du code"
if ! git reset --hard "origin/$BRANCH"; then
  fail "git reset --hard origin/$BRANCH impossible — aucun changement appliqué."
fi
ok "Code aligné sur origin/$BRANCH (${REMOTE:0:8})"
# Images runner taguées par COMMIT, lues par execution-service via SANDBOX_IMAGE_TAG (compose) :
# le service et le superviseur ne se parlent sans version de format que s'ils viennent du même
# commit. Construire les nouvelles images ne touche donc plus celles du service encore en place.
# Le commit retenu est le DERNIER qui touche l'un des deux : le commit déployé changeait à chaque
# mise à jour, et compose recréait execution-service — corrections en cours coupées — même pour
# un déploiement du seul frontend.
runner_tag() {
  local c
  c="$(git log -1 --format=%H "$1" -- docker/runners execution-service 2>/dev/null)"
  c="${c:-$1}"
  printf '%s' "${c:0:12}"
}
NEW_RUNNER_TAG="$(runner_tag "$REMOTE")"
OLD_RUNNER_TAG="$(runner_tag "$LOCAL")"
export MOODIT_RUNNER_TAG="$NEW_RUNNER_TAG"
log "Résumé des changements :"
git --no-pager log --oneline --no-decorate "${LOCAL}..${REMOTE}" 2>/dev/null | head -n 15 | sed 's/^/     /' || true

# --- 2b. Migrations de schéma : Flyway (#96) ------------------------------------
# Le conteneur one-shot `db-migrate` applique les versions de db/migration pas encore
# enregistrées dans flyway_schema_history, chacune dans sa transaction (une migration qui
# échoue est annulée, les précédentes restent). Lancé ICI, avant le build : une migration
# en échec arrête la mise à jour avant de toucher aux services. `up -d` le relance ensuite
# (les services en dépendent), sans effet puisque tout est déjà appliqué. La première fois
# (base existante sans historique), Flyway la marque à la version 2 sans rien rejouer.
step "3/5 · Migrations de base de données (Flyway)"
if docker ps --format '{{.Names}}' | grep -q '^moodit_postgres$'; then
  if ! stream "Migrations Flyway" $COMPOSE run --rm --no-deps db-migrate; then
    fail "Migration Flyway échouée — déploiement interrompu (BD sauvegardée : $BACKUP_FILE). Corrige la migration (nouvelle version) puis relance."
  fi
  ok "Schéma à jour."
else
  warn "Conteneur postgres absent : les migrations s'appliqueront au démarrage (compose up)."
fi

# --- 3. Rebuild + redéploiement (rollback du code si échec) -----------------
rollback() {
  warn "Rollback du code vers ${LOCAL:0:8}…"
  git reset --hard "$LOCAL" >/dev/null 2>&1 || true
  # Images runner de l'ANCIENNE version : sans elles, l'ancien service tournerait avec celles
  # du commit refusé. `latest` d'abord (un ancien compose ne lit que lui), puis le tag du commit.
  export MOODIT_RUNNER_TAG="$OLD_RUNNER_TAG"
  # Rien à construire si l'ancienne version est d'avant #116 (pas de docker/runners/).
  if [ -f docker/runners/build.sh ]; then
    MOODIT_RUNNER_TAG=latest bash docker/runners/build.sh >>"$LOG" 2>&1 \
      || warn "Rollback : images runner (latest) non reconstruites."
    bash docker/runners/build.sh >>"$LOG" 2>&1 \
      || warn "Rollback : images runner (${MOODIT_RUNNER_TAG}) non reconstruites."
  fi
  $COMPOSE up -d --build >>"$LOG" 2>&1 || warn "Rollback : échec du redémarrage de l'ancienne version."
  fail "Build/déploiement de la nouvelle version échoué — ancienne version restaurée."
}

step "4/5 · Build des images"
printf '   %sPatiente : les services Java compilent — c'\''est normal que ce soit long.%s\n' "$DIM" "$RST"
if ! stream "Build des images" $COMPOSE build --progress=plain; then rollback; fi
# Images du RUNNER (#116), dont dépend TOUTE exécution (compilés, interprétés, SQL, vues) —
# en cache Docker, rapide quand rien n'a changé.
# Seulement si la version déployée en a : un retour à une version d'avant #116 (revert de la
# fusion) n'a pas `docker/runners/`, et exiger son build faisait annuler ce retour à chaque fois.
if [ -f docker/runners/build.sh ]; then
  if ! stream "Build des 10 images runner (notation des compilés + mode exec)" bash docker/runners/build.sh; then rollback; fi
else
  warn "Pas de docker/runners/ dans cette version : images runner non construites (version d'avant #116)."
fi
ok "Images construites."

# Mode exec (interprétés, SQL, vues) : noteur et code soumis y partagent l'UID, et seul
# kernel.yama.ptrace_scope ≥ 1 empêche le code soumis de lire la mémoire du noteur (cf.
# execution-service/ISOLATION.md, « Résiduel connu »). Les conteneurs héritent de la valeur de
# l'hôte. Avertissement, pas un échec : les six langages compilés ne dépendent pas de ce réglage.
PTRACE_SCOPE="$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null || echo absent)"
case "$PTRACE_SCOPE" in
  1|2|3) : ;;
  *) warn "kernel.yama.ptrace_scope = ${PTRACE_SCOPE} sur l'hôte : la note des langages INTERPRÉTÉS est falsifiable. Corriger : « sysctl -w kernel.yama.ptrace_scope=1 », et le rendre durable dans /etc/sysctl.d/." ;;
esac

step "5/5 · Redémarrage des services"
# --remove-orphans : retire les conteneurs des services disparus du compose (ex. piston,
# piston-init après #116) — sinon ils restent (piston redémarre indéfiniment :
# restart: unless-stopped ; piston-init, arrêté, reste conservé).
if ! stream "Démarrage des services" $COMPOSE up -d --remove-orphans; then rollback; fi
ok "Services démarrés."

# Le Caddyfile est monté comme fichier seul : `up -d` ne recrée pas Caddy quand seul ce fichier
# change, et `restart` ne suffit pas non plus. git remplace le fichier par un nouveau, alors que
# le montage du conteneur reste sur l'ancien (#241). Seule la recréation du conteneur relit le
# fichier ; sans elle, Caddy garderait l'ancienne configuration (en-têtes, redirections, domaines).
# On compare le fichier vu par le conteneur à celui du dépôt plutôt que les commits : un Caddyfile
# resté périmé après une mise à jour précédente est ainsi rattrapé, `--force` compris.
# `--no-deps` : Caddy SEUL. Sans lui, compose reprend aussi la chaîne de ses dépendances
# (frontend → gateway → core → execution-service) ; lancée à la main sans MOODIT_RUNNER_TAG, la
# commande affichée recréait execution-service sur `latest` (configuration différente du tag
# par commit) et perdait les corrections en cours.
if ! docker exec moodit_caddy cat /etc/caddy/Caddyfile 2>/dev/null | cmp -s - deploy/Caddyfile; then
  if stream "Recréation de Caddy (Caddyfile modifié)" $COMPOSE up -d --no-deps --force-recreate caddy; then
    ok "Caddy recréé avec le nouveau Caddyfile."
  else
    warn "Recréation de Caddy échouée : lancer « $COMPOSE up -d --no-deps --force-recreate caddy » à la main."
  fi
fi

# --- 4. Nettoyage des images orphelines -------------------------------------
docker image prune -f >/dev/null 2>&1 || true
# Images runner des commits ANTÉRIEURS : on garde latest, la version déployée et la précédente
# (rollback à la main). Une image encore utilisée par un conteneur n'est pas supprimée.
# `latest` porte TOUJOURS les images de ce déploiement : un retour arrière à la main doit
# exporter MOODIT_RUNNER_TAG=<tag de la version restaurée> avant `docker compose up`, sans quoi
# l'ancien service tournerait avec les nouvelles images (recette : DEPLOY.md, « Retour arrière »).
docker images --format '{{.Repository}}:{{.Tag}}' | grep '^moodit-runner-' | while read -r image; do
  case "${image##*:}" in
    latest|"$NEW_RUNNER_TAG"|"$OLD_RUNNER_TAG") ;;
    *) docker rmi "$image" >/dev/null 2>&1 || true ;;
  esac
done

# --- 5. Health check --------------------------------------------------------
step "Vérification de santé"
printf '   %sAttente du démarrage des services (8 s)…%s\n' "$DIM" "$RST"
sleep 8

ELAPSED="$((SECONDS / 60))m$((SECONDS % 60))s"
echo
if hcheck; then
  echo
  matrix_line
  dbox "$GB" "✔ DÉPLOIEMENT RÉUSSI" "version ${REMOTE:0:8}  ·  durée $ELAPSED"
  matrix_line
  log "OK : déployé ${REMOTE:0:8} — tous les services up.  (durée $ELAPSED)"
else
  echo
  dbox "$YEL" "⚠ DÉPLOYÉ — AU MOINS UN SERVICE KO" "durée $ELAPSED  ·  voir le détail ci-dessus"
  warn "post-déploiement : au moins un service KO.  (durée $ELAPSED)"
  printf '   Inspecte : %sdocker compose -f docker-compose-hetzner.yml logs -f <service>%s\n' "$GB" "$RST"
fi
log "=== FIN ($ELAPSED) ==="

# syntax=docker/dockerfile:1

# Build stage
FROM node:24-alpine AS builder
WORKDIR /app
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build

# Run stage
FROM nginx:alpine
# L'image nginx:alpine n'est reconstruite qu'à son rythme : un correctif de sécurité d'Alpine peut
# être publié des jours avant elle. On applique donc les mises à jour des paquets à la construction,
# sinon Trivy bloque sur une CVE critique déjà corrigée en amont.
RUN apk upgrade --no-cache
COPY --from=builder /app/dist /usr/share/nginx/html
# En-têtes de sécurité (CSP, X-Frame-Options, Permissions-Policy…), inclus par default.conf.
COPY nginx/security-headers.conf /etc/nginx/security-headers.conf

# Config nginx (statiques + reverse proxy vers le gateway) écrite inline.
# "gateway" = nom du service docker-compose, joignable sur le réseau "internal".
COPY <<'EOF' /etc/nginx/conf.d/default.conf
server {
    listen 5173;

    # Anti fuite de version : masque "nginx/x.y.z" dans l'en-tête Server et les
    # pages d'erreur. Caddy retire de toute façon l'en-tête Server côté public,
    # ceci couvre les réponses internes / défense en profondeur.
    server_tokens off;

    # En-têtes de sécurité de toutes les réponses (statiques, SPA, proxy, erreurs).
    # add_header_inherit merge (nginx >= 1.29.3) : une location qui pose ses propres add_header
    # (ex. Cache-Control) hérite quand même de ceux-ci, au lieu de les perdre (défaut de nginx).
    add_header_inherit merge;
    include /etc/nginx/security-headers.conf;

    # Pages (index.html et pages statiques de public/) : revalidées à chaque chargement (304 si
    # rien n'a changé). Sans Cache-Control, le navigateur les garde en cache par heuristique et
    # réaffiche une ancienne page : après un déploiement, elle référence des /assets/ disparus ;
    # sur www.moodit.ca, redirigé depuis (#238), ses appels à l'API sont bloqués par la CSP (#242).
    location / {
        root /usr/share/nginx/html;
        index index.html;
        add_header Cache-Control "no-cache" always;
        try_files $uri $uri/ /index.html;
    }

    # Fichiers produits par Vite (JS, CSS, polices woff2…) : leur nom contient un hachage du
    # contenu, il change à chaque modification. On peut donc les garder en cache un an sans
    # revalider. Un fichier absent répond 404 au lieu de retomber sur index.html.
    location /assets/ {
        root /usr/share/nginx/html;
        add_header Cache-Control "public, max-age=31536000, immutable";
        try_files $uri =404;
    }

    location /api/ {
        proxy_pass http://gateway:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # Enregistrer un quiz PUBLIÉ sonde ses harnais (#116, QuizHarnessGuard) : la requête
        # attend jusqu'à 240 s (QuizHarnessGuard.PUBLISH_WAIT_MS), au-delà du défaut de 60 s.
        # Core répond AVANT ce délai (503 « en cours », rien d'écrit) ; sinon un 504 était suivi
        # d'une écriture tardive.
        proxy_read_timeout 300s;
    }

    location /mcp/ {
        proxy_pass http://gateway:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /exec/ {
        proxy_pass http://gateway:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # « Tester » est SYNCHRONE : le defaut nginx de 60 s coupait l'appel en plein vol —
        # 504 au prof pendant que l'evaluation continuait, puis 429 au nouvel essai
        # (EXEC_MAX_PER_USER). Le pire cas public n'est PAS le mur compile (240 s + collecte) :
        # c'est le chemin INTERPRETE, dont le budget de 240 s n'est consulte qu'AVANT chaque
        # harnais — celui deja parti va au bout, et un SQL de modification compte DEUX unites.
        # Avec la FILE DE PROD (EXEC_QUEUE_WAIT_MS=15000 dans docker-compose-hetzner.yml, pas
        # les 5 s par defaut) : 240 + 2 × (15 file + 75 mur + 60 temps limite + ~30 collecte)
        # = 600 s tout juste, HORS creation/copie/suppression des conteneurs. 600s etait donc
        # exactement sur la ligne. Marge reelle au-dessus du modele :
        proxy_read_timeout 720s;
    }

    location /auth/ {
        proxy_pass http://gateway:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /gateway/ {
        proxy_pass http://gateway:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    # Sans slash final : le client se connecte sur /ws (path exact, + ?token=...).
    # Un "location /ws/" ne matcherait pas /ws et tomberait dans le SPA (catch-all).
    location /ws {
        proxy_pass http://gateway:8080;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        # Sans ça, nginx ferme une WebSocket inactive au bout de 60 s (défaut) → reconnexion
        # + resync → la vue quiz se recharge toute seule (« stutter »). On tolère de longues
        # périodes sans message (un quiz ouvert et inactif est normal).
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
EOF

EXPOSE 5173
CMD ["nginx", "-g", "daemon off;"]

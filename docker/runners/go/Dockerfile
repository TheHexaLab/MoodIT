# Runner de notation Go (#116) : toolchain Go (go build) + superviseur.
# Lancé jetable par execution-service : réseau coupé, écritures confinées aux tmpfs bornés
# /box, /tmp et /dev/shm (les répertoires monde-inscriptibles de l'image sont verrouillés ci-dessous).
# cgo est coupé par le SUPERVISEUR (CGO_ENABLED=0 dans base_env et student_build_env) pour toute
# compilation qu'il lance — le code soumis compile sous l'UID étudiant, le noteur sous root : un
# préambule cgo pouvait inclure le noteur. L'ENV ci-dessous ne survit pas à l'env= de Popen ;
# il ne sert qu'aux commandes lancées à la main dans l'image (docker run … go build).
FROM golang:1.23-bookworm@sha256:167053a2bb901972bf2c1611f8f52c44d5fe7e762e5cab213708d82c421614db

ENV CGO_ENABLED=0

# Trois tentatives pour la mise a jour des index, comme pour npm dans execution-service/Dockerfile :
# une panne DNS passagere du runner vide la liste des paquets (cette image tire de
# deb.debian.org ; le cas d'archive.ubuntu.com, a grosse reponse DNS, ne concerne que les
# images java et csharp, qui basculent sur un miroir dedie).
# `Error-Mode=any` est indispensable : sans lui, `apt-get update` rend 0 alors
# qu'il n'a RIEN telecharge, le repli ne se declenche jamais, et l'echec ressort plus loin
# en « Unable to locate package » — un message qui accuse le paquet au lieu du reseau.
RUN (apt-get -o APT::Update::Error-Mode=any update || (sleep 5 && apt-get -o APT::Update::Error-Mode=any update) || (sleep 15 && apt-get -o APT::Update::Error-Mode=any update)) \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1300 --no-create-home --shell /usr/sbin/nologin student && chmod 755 /var/tmp /run/lock && chmod -R go-w /go

# Point de montage du tmpfs du NOTEUR (DockerSandbox.GRADER_FS) sous un parent FERMÉ, root 0700 :
# l'UID étudiant ne le traverse pas, donc ni stat(2) ni statfs(2) du tmpfs (monté à la racine,
# statfs("/noteur") lui donnait l'occupation du noteur). Le superviseur passe ensuite le parent en
# root:<gid du noteur> 0710 (grader_fs_ready) : ce gid est tiré au sort par conteneur.
RUN mkdir -p -m 0700 /opt/moodit/prive && chmod 0700 /opt/moodit/prive \
 && mkdir -m 0700 /opt/moodit/prive/noteur

COPY common/supervisor.py /opt/moodit/supervisor.py
# Inventaire go/types de l'API du code soumis (go_api, compilé ici) et runtime du transport
# (go_rt.go, copié par le superviseur dans les modules du noteur et du serveur).
COPY common/go_rt.go /opt/moodit/go_rt.go
COPY common/go_api.go /tmp/go_api/go_api.go
# Sans -trimpath : l'importeur « source » de go_api trouve la bibliothèque standard par la
# racine GOROOT inscrite au binaire (l'environnement des cas ne définit pas GOROOT).
RUN cd /tmp/go_api && go build -o /opt/moodit/go_api go_api.go \
 && rm -rf /tmp/go_api /root/.cache/go-build

CMD ["python3", "/opt/moodit/supervisor.py"]

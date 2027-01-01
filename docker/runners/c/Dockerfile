# Une seule image pour les deux langages (même toolchain).
# Lancé jetable par execution-service : réseau coupé, écritures confinées aux tmpfs bornés
# /box, /tmp et /dev/shm (les répertoires monde-inscriptibles de l'image sont verrouillés ci-dessous).
FROM gcc:14-bookworm@sha256:5e927c284bf55a7dc796262e311a0703344f62f41f5621eb56843111b1d37e15

# Trois tentatives pour la mise a jour des index, comme pour npm dans execution-service/Dockerfile :
# une panne DNS passagere du runner vide la liste des paquets (cette image tire de
# deb.debian.org ; le cas d'archive.ubuntu.com, a grosse reponse DNS, ne concerne que les
# images java et csharp, qui basculent sur un miroir dedie).
# `Error-Mode=any` est indispensable : sans lui, `apt-get update` rend 0 alors
# qu'il n'a RIEN telecharge, le repli ne se declenche jamais, et l'echec ressort plus loin
# en « Unable to locate package » — un message qui accuse le paquet au lieu du reseau.
RUN (apt-get -o APT::Update::Error-Mode=any update || (sleep 5 && apt-get -o APT::Update::Error-Mode=any update) || (sleep 15 && apt-get -o APT::Update::Error-Mode=any update)) \
 && apt-get install -y --no-install-recommends python3 python3-clang-19 libclang1-19 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1300 --no-create-home --shell /usr/sbin/nologin student && chmod 755 /var/tmp /run/lock

# Point de montage du tmpfs du NOTEUR (DockerSandbox.GRADER_FS) sous un parent FERMÉ, root 0700 :
# l'UID étudiant ne le traverse pas, donc ni stat(2) ni statfs(2) du tmpfs (monté à la racine,
# statfs("/noteur") lui donnait l'occupation du noteur). Le superviseur passe ensuite le parent en
# root:<gid du noteur> 0710 (grader_fs_ready) : ce gid est tiré au sort par conteneur.
RUN mkdir -p -m 0700 /opt/moodit/prive && chmod 0700 /opt/moodit/prive \
 && mkdir -m 0700 /opt/moodit/prive/noteur

COPY common/supervisor.py /opt/moodit/supervisor.py
# Inventaire de l'API C/C++ par clang (#116) : libclang lit le code soumis (hiérarchie, templates,
# surcharges, valeurs par défaut) au lieu d'une lecture du texte. Seulement pour l'analyse :
# g++ reste le compilateur.
COPY common/cpp_api.py /opt/moodit/cpp_api.py

CMD ["python3", "/opt/moodit/supervisor.py"]

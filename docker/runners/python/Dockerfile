# Runner Python (#116, mode exec) : interprète + libs promises par le gabarit
# (numpy, pandas, scipy, sympy). Exécute les programmes assemblés (RPC 2-processus à nonce)
# et le bouton « Exécuter ». Réseau coupé, tout tourne sous l'UID étudiant.
FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

# Versions ET empreintes imposées (requirements.txt, --require-hashes) : voir ce fichier
# pour la procédure de mise à jour.
COPY python/requirements.txt /opt/moodit/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /opt/moodit/requirements.txt \
 && useradd --uid 1300 --no-create-home --shell /usr/sbin/nologin student && chmod 755 /var/tmp /run/lock

# Point de montage du tmpfs du NOTEUR (DockerSandbox.GRADER_FS) sous un parent FERMÉ, root 0700 :
# l'UID étudiant ne le traverse pas, donc ni stat(2) ni statfs(2) du tmpfs (monté à la racine,
# statfs("/noteur") lui donnait l'occupation du noteur). Le superviseur passe ensuite le parent en
# root:<gid du noteur> 0710 (grader_fs_ready) : ce gid est tiré au sort par conteneur.
RUN mkdir -p -m 0700 /opt/moodit/prive && chmod 0700 /opt/moodit/prive \
 && mkdir -m 0700 /opt/moodit/prive/noteur

COPY common/supervisor.py /opt/moodit/supervisor.py

CMD ["python3", "/opt/moodit/supervisor.py"]
